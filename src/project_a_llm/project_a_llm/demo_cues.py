"""Operator cue list for the on-site demo (GET /cue, GET /api/cues).

The cue file (config/demo_cues.json by default) is re-read on every request so the team can change
lines on site without touching code. Loading never raises: a broken file comes back as
dict(ok=False, errors=[...]) so the cue page can show what is wrong instead of a blank page.

File shape:
{
  "title": "…",
  "speakers": {"U_A": "員工A", "U_B": "員工B"},
  "acts": [{"name": "第一幕 …", "cues": [
      {"key": "1", "speaker": "U_A", "say": "我的筆在哪裡", "label": "A 問筆", "expect": "…"},
      {"key": "Q", "type": "owner_reply", "decision": "deny", "object": "LEAD01", "speaker": "U_B", "label": "…"},
      {"key": "T", "type": "arm", "command": "stop", "label": "停！"}]}],
  "fallbacks": [{"key": "B", "speaker": "U_B", "say": "我回來了，立可帶可以借給員工A", "label": "…"}]
}
Cue types: "say" (default; one typed turn as that speaker), "owner_reply" (the absent owner answers
in the messaging app: on the mock channel the page injects it, on Discord it waits for the phone),
"arm" (stop / resume / abort, the same as the emergency keys), "presence" ({"speaker": "U_B",
"away": true}: mark someone away / back, the same as the presence chip on /demo), "twin_drop"
({"drop": "剪刀"}: put an unregistered object on the 3D twin's desk for the 3D version of the vision act;
does nothing while Jarvis uses the real arm). A say cue may carry "drop" too: sent by key on the twin,
the object is put on the twin desk first unless it is already there or registered. "twin_scatter"
({"scatter": ["E01"]}: move registered items onto the 3D twin's desk without telling Jarvis, to stage
"the item is not where the database says"; skipped for items already on the desk; real arm: nothing).
A say cue may carry "scatter" too (applied before the line is sent by key, on the twin only).
Other cue sets live beside it as config/demo_cues_<name>.json (GET /api/cues?set=<name>), e.g. the
offline set used when Gemini is down.
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

# Keys the cue page keeps for itself (emergency legend and navigation); cues may not use them.
RESERVED_KEYS = {
    "ESCAPE": "暫停手臂", "C": "繼續", "X": "放棄並放回（按兩下）", "L": "重送上一句",
    "Z": "工作台重設（按兩下）", "A": "手動覆寫：同意（按兩下）",
    "D": "手動覆寫：拒絕（按兩下）", "V": "語音／按鍵模式切換", "S": "朗讀回覆開關",
    "O": "正常版／離線版台詞切換", "M": "聲音切換：線上曉臻 ↔ Windows 男聲（按兩下）",
    "ENTER": "送出下一句", "ARROWRIGHT": "送出下一句", "ARROWUP": "上一句", "ARROWDOWN": "下一句",
    "?": "說明",
}
CUE_KEY = re.compile(r"^[0-9A-Z]$")
SPEAKER_ID = re.compile(r"^U_[A-Z]$")
TYPES = {"say", "owner_reply", "arm", "presence", "twin_drop", "twin_scatter"}
CUE_SET = re.compile(r"^[a-z0-9_]{1,20}$")
ARM_COMMANDS = {"stop", "resume", "abort"}
OBJECT_ID = re.compile(r"^[A-Z][A-Z0-9_]{0,15}$")
MAX_TEXT = 200


def default_path(env=os.environ):
    """config/demo_cues.json in the repository (PROJECT_A_CUES_FILE overrides)."""
    if env.get("PROJECT_A_CUES_FILE"):
        return Path(env["PROJECT_A_CUES_FILE"])
    if env.get("PROJECT_A_ROOT"):
        return Path(env["PROJECT_A_ROOT"]) / "config" / "demo_cues.json"
    for base in Path(__file__).resolve().parents:
        candidate = base / "config" / "demo_cues.json"
        if candidate.is_file():
            return candidate
    return Path.cwd() / "config" / "demo_cues.json"


def _text(value, field, where, errors, required=True):
    if value is None or value == "":
        if required:
            errors.append(f"{where}：缺少「{field}」")
        return ""
    if not isinstance(value, str):
        errors.append(f"{where}：「{field}」必須是文字")
        return ""
    value = value.strip()
    if len(value) > MAX_TEXT:
        errors.append(f"{where}：「{field}」超過 {MAX_TEXT} 字")
    return value


def _cue(raw, where, speakers, errors, fallback=False):
    if not isinstance(raw, dict):
        errors.append(f"{where}：每一句必須是 {{…}} 物件")
        return None
    kind = raw.get("type", "say")
    if kind not in TYPES:
        errors.append(f"{where}：未知的 type「{kind}」（可用 say / owner_reply / arm / presence / twin_drop / twin_scatter）")
        return None
    if fallback and kind not in ("say", "twin_drop", "twin_scatter"):
        errors.append(f"{where}：備援句只能是 say、twin_drop 或 twin_scatter")
        return None
    key = raw.get("key")
    key = key.strip().upper() if isinstance(key, str) else ""
    if not key:
        errors.append(f"{where}：缺少「key」")
    elif key in RESERVED_KEYS:
        errors.append(f"{where}：按鍵「{key}」保留給「{RESERVED_KEYS[key]}」，請換一個")
    elif not CUE_KEY.match(key):
        errors.append(f"{where}：按鍵「{key}」只能是一個數字或英文字母")
    cue = dict(key=key, type=kind, label=_text(raw.get("label"), "label", where, errors),
               expect=_text(raw.get("expect"), "expect", where, errors, required=False),
               note=_text(raw.get("note"), "note", where, errors, required=False))
    speaker = raw.get("speaker", "")
    if kind in ("say", "owner_reply", "presence") or speaker:
        if speaker not in speakers:
            known = "、".join(f"{k}（{v}）" for k, v in speakers.items()) or "無"
            errors.append(f"{where}：未知的說話者「{speaker}」；可用：{known}")
        cue["speaker"] = speaker if isinstance(speaker, str) else ""
        cue["speaker_name"] = speakers.get(cue["speaker"], cue["speaker"])
    if kind in ("say", "twin_drop") and (kind == "twin_drop" or "drop" in raw):
        drop = raw.get("drop")
        if not isinstance(drop, str) or not drop.strip() or len(drop.strip()) > 20:
            errors.append(f"{where}：「drop」必須是 1–20 字的物品名稱，例如 \"剪刀\"")
        cue["drop"] = drop.strip() if isinstance(drop, str) else ""
    if kind in ("say", "twin_scatter") and (kind == "twin_scatter" or "scatter" in raw):
        ids = raw.get("scatter")
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 12
                or not all(isinstance(o, str) and OBJECT_ID.match(o) for o in ids)):
            errors.append(f"{where}：「scatter」必須是 1–12 個物品代號的清單，例如 [\"E01\"]")
            ids = []
        cue["scatter"] = list(ids)
    if kind == "say":
        cue["say"] = _text(raw.get("say"), "say", where, errors)
    elif kind in ("twin_drop", "twin_scatter"):
        pass
    elif kind == "owner_reply":
        decision = raw.get("decision")
        if decision not in ("approve", "deny"):
            errors.append(f"{where}：owner_reply 的 decision 必須是 approve 或 deny")
        cue["decision"] = decision if decision in ("approve", "deny") else ""
        cue["object"] = _text(raw.get("object"), "object", where, errors, required=False)
    elif kind == "presence":
        if not isinstance(raw.get("away"), bool):
            errors.append(f"{where}：presence 的 away 必須是 true（離開）或 false（回來）")
        cue["away"] = bool(raw.get("away"))
    elif kind == "arm":
        command = raw.get("command")
        if command not in ARM_COMMANDS:
            errors.append(f"{where}：arm 的 command 必須是 stop / resume / abort")
        cue["command"] = command if command in ARM_COMMANDS else ""
    return cue


def validate(data):
    """Return (config, errors) for parsed JSON. config is None when the shape is unusable."""
    errors = []
    if not isinstance(data, dict):
        return None, ["整個檔案必須是一個 {…} 物件"]
    speakers = data.get("speakers")
    if not isinstance(speakers, dict) or not speakers:
        errors.append("缺少「speakers」，例如 {\"U_A\": \"員工A\", \"U_B\": \"員工B\"}")
        speakers = {}
    for user_id, name in list(speakers.items()):
        if not SPEAKER_ID.match(str(user_id)) or not isinstance(name, str) or not name.strip():
            errors.append(f"speakers：「{user_id}」格式錯誤（代號要像 U_A，名字不能空白）")
            speakers.pop(user_id)
    acts = data.get("acts")
    if not isinstance(acts, list) or not acts:
        errors.append("缺少「acts」（每一幕一組台詞）")
        acts = []
    config = dict(title=str(data.get("title") or "展示提示詞"), speakers=speakers, acts=[], fallbacks=[])
    seen, number = {}, 0
    for a, act in enumerate(acts, 1):
        if not isinstance(act, dict) or not isinstance(act.get("cues"), list):
            errors.append(f"第 {a} 幕：必須有 name 與 cues 清單")
            continue
        name = _text(act.get("name"), "name", f"第 {a} 幕", errors)
        out = dict(name=name, cues=[])
        for c, raw in enumerate(act["cues"], 1):
            number += 1
            where = f"第 {number} 句（{name or f'第 {a} 幕'}）"
            cue = _cue(raw, where, speakers, errors)
            if cue is None:
                continue
            cue.update(index=number, act=name)
            if cue["key"]:
                if cue["key"] in seen:
                    errors.append(f"{where}：按鍵「{cue['key']}」和{seen[cue['key']]}重複")
                seen.setdefault(cue["key"], where)
            out["cues"].append(cue)
        config["acts"].append(out)
    for f, raw in enumerate(data.get("fallbacks") or [], 1):
        where = f"備援句 {f}"
        cue = _cue(raw, where, speakers, errors, fallback=True)
        if cue is None:
            continue
        cue.update(index=0, act="備援")
        if cue["key"]:
            if cue["key"] in seen:
                errors.append(f"{where}：按鍵「{cue['key']}」和{seen[cue['key']]}重複")
            seen.setdefault(cue["key"], where)
        config["fallbacks"].append(cue)
    if number == 0 and not errors:
        errors.append("沒有任何台詞")
    return config, errors


def set_path(name):
    """config/demo_cues_<name>.json next to the default file; "" means the default file."""
    if not name:
        return default_path()
    if not CUE_SET.match(name):
        raise ValueError("台詞組名稱只能用小寫英文、數字與底線")
    base = default_path()
    return base.with_name(f"{base.stem}_{name}{base.suffix}")


def load(path=None, cue_set=""):
    """Read and validate the cue file. Never raises; errors are listed in Traditional Chinese."""
    try:
        path = Path(path) if path else set_path(cue_set)
    except ValueError as error:
        return dict(ok=False, path="", errors=[str(error)], title="", speakers={}, acts=[], fallbacks=[],
                    reserved=RESERVED_KEYS, mtime=None, set=cue_set)
    result = dict(ok=False, path=str(path), errors=[], title="", speakers={}, acts=[], fallbacks=[],
                  reserved=RESERVED_KEYS, mtime=None, set=cue_set)
    try:
        raw = path.read_text(encoding="utf-8-sig")
        result["mtime"] = path.stat().st_mtime
    except FileNotFoundError:
        result["errors"] = [f"找不到提示詞檔案：{path}"]
        return result
    except (OSError, UnicodeDecodeError) as error:
        result["errors"] = [f"無法讀取提示詞檔案：{error}"]
        return result
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        line = raw.splitlines()[error.lineno - 1] if 0 < error.lineno <= len(raw.splitlines()) else ""
        result["errors"] = [f"JSON 格式錯誤：第 {error.lineno} 行第 {error.colno} 字（{error.msg}）"
                            + (f"：{line.strip()[:80]}" if line.strip() else "")
                            + "。常見原因：少了逗號、多了最後一個逗號、引號沒有成對。"]
        return result
    config, errors = validate(data)
    if config:
        result.update(config)
    result["errors"] = errors
    result["ok"] = not errors
    return result


def arm_port():
    """Port of the 3D twin (arm_sim) in this stack: env, then the run directory's stack.json, then 8768."""
    if os.getenv("PROJECT_A_ARM_PORT", "").strip().isdigit():
        return int(os.environ["PROJECT_A_ARM_PORT"])
    ws = Path(os.getenv("PROJECT_A_WS", str(Path.home() / "project_a_build")))
    run = Path(os.getenv("PROJECT_A_RUN_DIR", str(ws / "run")))
    try:
        return int(json.loads((run / "stack.json").read_text())["arm_port"])
    except (OSError, ValueError, KeyError, TypeError):
        return 8768


def _twin(method, path, port, body=None, timeout=3):
    from urllib.request import ProxyHandler, Request, build_opener
    request = Request(f"http://127.0.0.1:{port}{path}", method=method,
                      data=None if body is None else json.dumps(body, ensure_ascii=False).encode(),
                      headers={"Content-Type": "application/json", "X-Arm-Sim": "1"})
    with build_opener(ProxyHandler({})).open(request, timeout=timeout) as response:
        return json.loads(response.read() or b"{}")


def twin_drop(arm, label, only_if_missing=False, port=None):
    """Put `label` on the 3D twin's desk (POST /api/desk {"drop": ...} on the arm port).

    `arm` is the chat node's arm snapshot. Nothing is done unless Jarvis is talking to that very twin
    (online, simulated, same boot_id): with the real arm the audience sees the real desk, so the page
    must never fake one. Returns dict(ok, dropped, reason, message)."""
    label = str(label or "").strip()
    if not label or len(label) > 20:
        raise ValueError("drop 需要 1–20 字的物品名稱")
    if not arm.get("online"):
        return dict(ok=False, dropped=False, reason="arm_offline", message="手臂離線，沒有放東西")
    if not arm.get("simulated", False):
        return dict(ok=True, dropped=False, reason="real_arm",
                    message="現在接的是真實手臂：不在 3D 桌上放東西（把真的物品放到桌上）")
    port = port or arm_port()
    try:
        state = _twin("GET", "/api/state", port)
    except (OSError, ValueError) as error:
        return dict(ok=False, dropped=False, reason="twin_unreachable", message=f"連不到 3D 手臂（埠 {port}）：{error}")
    if not state.get("boot_id") or state.get("boot_id") != arm.get("boot_id"):
        return dict(ok=False, dropped=False, reason="twin_mismatch",
                    message=f"埠 {port} 的 3D 手臂不是 Jarvis 正在用的那一隻，沒有放東西")
    if only_if_missing:
        strangers = {s.get("label") for s in (state.get("desk") or {}).get("strangers") or []}
        names = {(info or {}).get("name") for info in (state.get("object_info") or {}).values()}
        if label in strangers or label in names:
            return dict(ok=True, dropped=False, reason="already", message=f"3D 桌上已經有{label}（或已登記），不再放")
    try:
        result = _twin("POST", "/api/desk", port, {"drop": {"label": label}})
    except (OSError, ValueError) as error:
        return dict(ok=False, dropped=False, reason="drop_failed", message=f"3D 桌面放不上去：{error}")
    return dict(ok=True, dropped=True, reason="", message=f"3D 桌上放好{label}了", twin=result.get("dropped"))


def _twin_ready(arm, port):
    """(state, None) when Jarvis is talking to the twin on `port`, else (None, refusal dict)."""
    if not arm.get("online"):
        return None, dict(ok=False, reason="arm_offline", message="手臂離線，3D 桌面沒有動")
    if not arm.get("simulated", False):
        return None, dict(ok=True, reason="real_arm", message="現在接的是真實手臂：3D 桌面不動（請照腳本擺實物）")
    try:
        state = _twin("GET", "/api/state", port)
    except (OSError, ValueError) as error:
        return None, dict(ok=False, reason="twin_unreachable", message=f"連不到 3D 手臂（埠 {port}）：{error}")
    if not state.get("boot_id") or state.get("boot_id") != arm.get("boot_id"):
        return None, dict(ok=False, reason="twin_mismatch",
                          message=f"埠 {port} 的 3D 手臂不是 Jarvis 正在用的那一隻，3D 桌面沒有動")
    return state, None


def twin_scatter(arm, ids, port=None):
    """Move registered items onto the 3D twin's desk (POST /api/desk {"scatter": [...]}); the database
    is not told, so Jarvis later finds the home slot empty. Same twin check as twin_drop; items already on
    the desk are skipped, so pressing the key twice changes nothing. Returns dict(ok, moved, already, ...)."""
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 12
            or not all(isinstance(o, str) and OBJECT_ID.match(o) for o in ids)):
        raise ValueError("scatter 需要 1–12 個物品代號，例如 [\"E01\"]")
    state, refusal = _twin_ready(arm, port or arm_port())
    if refusal:
        return dict(refusal, moved=[], already=[])
    objects = state.get("objects") or {}
    unknown = [o for o in ids if o not in objects]
    already = [o for o in ids if objects.get(o) == "Workbrench"]
    todo = [o for o in ids if o in objects and o not in already]
    if unknown:
        return dict(ok=False, moved=[], already=already, reason="unknown",
                    message="3D 世界裡沒有 " + "、".join(unknown) + "（代號打錯，或還沒重設？）")
    if not todo:
        return dict(ok=True, moved=[], already=already, reason="already",
                    message="、".join(already) + " 已經在 3D 桌上了，不再移")
    if state.get("active_request_id") or state.get("held_object"):
        return dict(ok=False, moved=[], already=already, reason="arm_busy",
                    message="3D 手臂正在動：等它停好再移")
    try:
        result = _twin("POST", "/api/desk", port or arm_port(), {"scatter": todo})
    except (OSError, ValueError) as error:
        return dict(ok=False, moved=[], already=already, reason="scatter_failed",
                    message=f"3D 桌面移不過去：{error}")
    moved = [str(o) for o in result.get("scattered") or []]
    if not moved:
        return dict(ok=False, moved=[], already=already, reason="desk_full", message="3D 桌面沒有空位了")
    return dict(ok=True, moved=moved, already=already, reason="",
                message="3D 桌上：" + "、".join(moved) + " 已移到桌面（資料庫沒改）")


class ResetJob:
    """Cue-page "reset the workbench" (key Z twice): runs the same reset as `run_demo.sh reset`.

    That is scripts/scenario_test.py --reset-only: chat runtime, database rows and the 3D world back
    to the starting layout, then the real notifier again. Runs in a thread; one at a time.
    """

    def __init__(self, runner=None):
        self.lock = threading.Lock()
        self.runner = runner or self._run
        self.state = dict(state="idle", ok=None, started=None, finished=None, output="")

    @staticmethod
    def _run(timeout=180):
        root = Path(os.environ.get("PROJECT_A_ROOT") or default_path().parents[1])
        done = subprocess.run([sys.executable, str(root / "scripts" / "scenario_test.py"), "--reset-only"],
                              capture_output=True, text=True, timeout=timeout, cwd=str(root))
        return done.returncode == 0, (done.stdout + done.stderr).strip()[-600:]

    def start(self):
        with self.lock:
            if self.state["state"] == "running":
                raise ValueError("重設已在進行中，請稍候")
            self.state = dict(state="running", ok=None, started=time.time(), finished=None, output="")
        threading.Thread(target=self._work, daemon=True).start()
        return self.status()

    def _work(self):
        try:
            ok, output = self.runner()
        except subprocess.TimeoutExpired:
            ok, output = False, "重設超過 3 分鐘沒有完成（手臂可能還在動，或服務卡住）"
        except Exception as error:  # report, never crash the chat node
            ok, output = False, f"重設失敗：{error}"
        with self.lock:
            self.state.update(state="done", ok=ok, finished=time.time(), output=output)

    def status(self):
        with self.lock:
            return dict(self.state)


RESET = ResetJob()
