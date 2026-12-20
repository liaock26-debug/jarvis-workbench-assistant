#!/usr/bin/env python3
"""Venue preflight: is the demo ready? Read-only checks against the running stack (stdlib only, WSL).

  bash scripts/preflight.sh            # one line per item: PASS / WARN / FAIL + measured + 修正方法
  bash scripts/preflight.sh --json     # machine-readable (e.g. for the cue page's health lights)
  bash scripts/preflight.sh --quick    # Gemini keys checked with the model list (no generation quota)
  scripts\\run_demo.cmd check          # same, from Windows

Never changes the stack: no reset, no session, no chat turn, no Discord message. Each check has its
own timeout; a missing optional part is a WARN with the reason, never a crash. Secrets are masked.
"""
import argparse
import concurrent.futures as futures
import json
import os
import platform
import re
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import time
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
WS = Path(os.getenv("PROJECT_A_WS", str(Path.home() / "project_a_build")))
RUN_DIR = Path(os.getenv("PROJECT_A_RUN_DIR", str(WS / "run")))
DEFAULT_MODELS = "gemini-3.1-flash-lite,gemini-3.5-flash-lite,gemini-3-flash-preview,gemini-helium"
DIRECT = build_opener(ProxyHandler({}))      # local services: never through a proxy
NET = build_opener()                         # internet: honour a proxy if the venue needs one
PASS, WARN, FAIL = "PASS", "WARN", "FAIL"
SHARED = {}                                  # facts one check leaves for another (e.g. HTTP Date)


def mask(secret):
    secret = secret or ""
    return (secret[:4] + "…" + secret[-4:]) if len(secret) > 10 else "…"


def read_env(path):
    values = {}
    try:
        for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return values


def env_value(ctx, name):
    """Real environment first (as the stack sees it), then the .env file."""
    if name in os.environ:  # set (even blank) in this shell: the stack started from it sees the same
        return os.environ[name].strip()
    return (ctx["env"].get(name) or "").strip()


def http_json(url, timeout=4, headers=None, opener=DIRECT, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode()
    request = Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    with opener.open(request, timeout=timeout) as response:
        raw = response.read()
        return response.status, (json.loads(raw) if raw else None), dict(response.headers)


def chat(ctx, path, timeout=4):
    return http_json(f"http://localhost:{ctx['chat_port']}{path}", timeout)[1]


def result(name, status, measured, fix=""):
    return dict(name=name, status=status, measured=measured, fix=fix if status != PASS else "")


# ---------------------------------------------------------------------------------------------
# Checks: each returns one result dict or a list of them.
def check_wsl_ros(ctx):
    release = platform.release().lower()
    wsl = "microsoft" in release or "wsl" in release
    distro = os.getenv("ROS_DISTRO", "")
    ros2 = shutil.which("ros2")
    built = (WS / "install" / "setup.bash").is_file()
    measured = f"WSL={'是' if wsl else '否'} · ROS={distro or '未載入'} · ros2={'有' if ros2 else '無'} · 建置={'有' if built else '無'}"
    if not wsl:
        return result("WSL／ROS", FAIL, measured, "請在 WSL Ubuntu-22.04 裡執行（Windows 用 scripts\\run_demo.cmd check）。")
    if not distro or not ros2:
        return result("WSL／ROS", FAIL, measured, "ROS 沒有載入：先執行 source scripts/dev_env.sh，或改用 scripts\\run_demo.cmd check。")
    if not built:
        return result("WSL／ROS", FAIL, measured, "還沒建置：執行 scripts\\run_demo.cmd start，第一次會自動建置（1–2 分鐘）。")
    return result("WSL／ROS", PASS, measured)


def check_stack(ctx):
    info = ctx["info"]
    if not info:
        return result("示範服務", FAIL, f"找不到 {RUN_DIR / 'stack.json'}（服務沒有在跑）",
                      "啟動服務：scripts\\run_demo.cmd start --voiceprint（約 1–2 分鐘）。")
    alive = pid_alive(info.get("pid"))
    mode = (RUN_DIR / "demo.mode").read_text().strip() if (RUN_DIR / "demo.mode").is_file() else "?"
    vp = pid_alive((RUN_DIR / "voiceprint.pid").read_text().strip()) if (RUN_DIR / "voiceprint.pid").is_file() else False
    age = int((time.time() - float(info.get("started", time.time()))) // 60)
    measured = (f"pid {info.get('pid')} {'運行中' if alive else '已結束'} · 模式 {mode} · 聲紋節點 {'運行中' if vp else '沒有'}"
                f" · ROS_DOMAIN {info.get('ros_domain_id')} · 已啟動 {age} 分鐘")
    if not alive:
        return result("示範服務", FAIL, measured, "服務已結束：scripts\\run_demo.cmd start --voiceprint。")
    if mode != "voiceprint" or not vp:
        return result("示範服務", WARN, measured, "目前不是聲紋模式：要靠聲音認人就先 run_demo.cmd stop 再 run_demo.cmd start --voiceprint；只用按鍵／打字可以維持現狀。")
    return result("示範服務", PASS, measured)


def check_services(ctx):
    info = ctx["info"] or {}
    out = []
    probes = [("控制室", info.get("admin_port", 8765), "/"), ("Jarvis", info.get("chat_port", 8767), "/api/coordinator"),
              ("3D 手臂", info.get("arm_port", 8768), "/api/state")]
    for label, port, path in probes:
        started = time.monotonic()
        try:
            request = Request(f"http://localhost:{port}{path}", headers={"X-Arm-Sim": "1"} if "手臂" in label else {})
            with DIRECT.open(request, timeout=3) as response:
                code = response.status
            ms = int((time.monotonic() - started) * 1000)
            out.append(f"{label} {port} OK {ms}ms" if code == 200 else f"{label} {port} HTTP {code}")
        except (URLError, OSError) as error:
            out.append(f"{label} {port} 無回應（{type(error).__name__}）")
    bad = [o for o in out if "OK" not in o]
    if bad:
        return result("三個服務", FAIL, " · ".join(out), "重啟服務：scripts\\run_demo.cmd restart --voiceprint（約 1–2 分鐘）。")
    slow = [o for o in out if int(re.search(r"(\d+)ms", o).group(1)) > 1500]
    if slow:
        return result("三個服務", WARN, " · ".join(out), "回應很慢：關掉其他吃 CPU 的程式（例如訓練工作）。")
    return result("三個服務", PASS, " · ".join(out))


def rows(path, table, columns):
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=3) as db:
        return {r[0]: tuple(r[1:]) for r in db.execute(f"SELECT {','.join(columns)} FROM {table}")}


def check_database(ctx):
    info = ctx["info"]
    if not info:
        return result("工作台初始擺放", WARN, "服務沒在跑，無法比對", "先啟動服務。")
    live, template = info.get("db"), info.get("source_db") or str(WS / "data" / "demo_template.sqlite3")
    columns = ("object_id", "name", "owner", "location", "home_location")
    now, start = rows(live, "objects", columns), rows(template, "objects", columns)
    diffs = []
    for oid in sorted(set(now) | set(start)):
        a, b = now.get(oid), start.get(oid)
        if a == b:
            continue
        if a is None:
            diffs.append(f"{b[0]} 不見了")
        elif b is None:
            diffs.append(f"多了 {a[0]}（{a[2]}）")
        else:
            change = []
            if a[2] != b[2]:
                change.append(f"在 {a[2]}（應為 {b[2]}）")
            if a[3] != b[3]:
                change.append(f"歸位格 {a[3]}（應為 {b[3]}）")
            if a[1] != b[1]:
                change.append(f"物主 {a[1]}（應為 {b[1]}）")
            diffs.append(f"{a[0]} " + "、".join(change))
    layout = "、".join(f"{v[0]}@{v[2]}" for _, v in sorted(now.items()))
    pending = []
    try:
        requests = (chat(ctx, "/api/coordinator") or {}).get("requests", [])
        pending = [r for r in requests if r.get("state") == "pending"]
    except (URLError, OSError, ValueError):
        pass
    if diffs or pending:
        extra = f"；還有 {len(pending)} 筆待回覆的借用請求" if pending else ""
        return result("工作台初始擺放", WARN, "不是初始狀態：" + "；".join(diffs) + extra,
                      "正式開始前執行 scripts\\run_demo.cmd reset（或在 /cue 按兩下 Z）。preflight 不會自動重設。")
    return result("工作台初始擺放", PASS, f"與初始資料庫一致（{layout}）")


def check_internet(ctx):
    parts, ok = [], 0
    try:
        started = time.monotonic()
        socket.getaddrinfo("generativelanguage.googleapis.com", 443)
        parts.append(f"DNS OK {int((time.monotonic() - started) * 1000)}ms")
        ok += 1
    except OSError as error:
        parts.append(f"DNS 失敗（{error}）")
    try:
        started = time.monotonic()
        request = Request("https://www.google.com/generate_204", method="GET")
        with NET.open(request, timeout=5) as response:
            SHARED["date"] = response.headers.get("Date")
            parts.append(f"HTTPS {response.status} {int((time.monotonic() - started) * 1000)}ms")
            ok += 1
    except (URLError, OSError, ssl.SSLError) as error:
        parts.append(f"HTTPS 失敗（{getattr(error, 'reason', error)}）")
    if ok < 2:
        return result("網路", FAIL, " · ".join(parts),
                      "換手機熱點後再跑一次 check。沒有網路時只有固定說法的指令能用（見 ONSITE_SETUP.md 備援階梯）。")
    slow = int(re.search(r"HTTPS \d+ (\d+)ms", " ".join(parts)).group(1))
    if slow > 1500:
        return result("網路", WARN, " · ".join(parts), "網路很慢：Jarvis 回覆會變慢，可改用手機熱點。")
    return result("網路", PASS, " · ".join(parts))


def gemini_keys(ctx):
    keys = [k.strip() for k in env_value(ctx, "GEMINI_API_KEYS").split(",") if k.strip()]
    labels = env_value(ctx, "GEMINI_API_KEY_LABELS").split(",")
    single = env_value(ctx, "GEMINI_API_KEY") or env_value(ctx, "GOOGLE_API_KEY")
    if single and single not in keys:
        keys.append(single)
    return [(labels[i].strip() if i < len(labels) and labels[i].strip() else f"金鑰{i + 1}", key)
            for i, key in enumerate(keys)]


def check_gemini(ctx, quick=False):
    keys = gemini_keys(ctx)
    if not keys:
        return result("Gemini 金鑰", FAIL, f"{ctx['env_file']} 裡沒有金鑰",
                      "到 http://localhost:8767/keys 加入金鑰（畫面上只顯示遮罩）。")
    models = [m.strip() for m in env_value(ctx, "PROJECT_A_GEMINI_MODELS").split(",") if m.strip()] or DEFAULT_MODELS.split(",")
    out = [None] * len(keys)

    def one(index, label, key):
        name = f"Gemini 金鑰 {index + 1}/{len(keys)}「{label}」{mask(key)}"
        headers = {"x-goog-api-key": key}
        if quick:
            try:
                http_json("https://generativelanguage.googleapis.com/v1beta/models?pageSize=5", 6, headers, NET)
                return result(name, PASS, "金鑰有效（只查模型清單，沒有測生成額度）")
            except HTTPError as error:
                return result(name, FAIL, f"Google 回應 {error.code}", "這把金鑰無效：到 /keys 停用或換一把。")
            except (URLError, OSError) as error:
                return result(name, FAIL, f"連不上 Google（{getattr(error, 'reason', error)}）", "先修好網路。")
        last = ""
        for model in models:
            body = {"contents": [{"role": "user", "parts": [{"text": "回覆 OK"}]}],
                    "generationConfig": {"maxOutputTokens": 8, "temperature": 0}}
            started = time.monotonic()
            try:
                http_json(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                          12, headers, NET, "POST", body)
                ms = int((time.monotonic() - started) * 1000)
                status = PASS if ms < 6000 else WARN
                return result(name, status, f"{model} 回應 {ms}ms",
                              "" if status == PASS else "回應很慢：網路或 Google 壅塞，Jarvis 會比較慢。")
            except HTTPError as error:
                code = error.code
                if code in (400, 401, 403) and "API key" in error.read().decode("utf-8", "replace"):
                    return result(name, FAIL, f"金鑰被拒（HTTP {code}）", "這把金鑰無效或被撤銷：到 /keys 停用它，換一把新的。")
                last = f"{model} HTTP {code}"
                if code == 429:
                    last = f"{model} 額度用完（429）"
                continue  # 404 / 429 / 5xx: try the next model like the stack does
            except (URLError, OSError, ValueError) as error:
                return result(name, FAIL, f"連不上 Google（{getattr(error, 'reason', error)}）", "先修好網路（換手機熱點）。")
        return result(name, WARN if "429" in last else FAIL, f"所有模型都失敗；最後：{last}",
                      "這把今天的免費額度可能用完了：其他金鑰會自動接手；全部用完時只剩固定說法的指令能用。")

    with futures.ThreadPoolExecutor(max_workers=len(keys)) as pool:
        jobs = {pool.submit(one, i, label, key): i for i, (label, key) in enumerate(keys)}
        for job in futures.as_completed(jobs, timeout=30):
            out[jobs[job]] = job.result()
    usable = sum(1 for r in out if r and r["status"] != FAIL)
    summary = result("Gemini 總結", PASS if usable == len(keys) else WARN if usable else FAIL,
                     f"{usable}/{len(keys)} 把可用（每把只送 1 次極短請求）" if not quick else f"{usable}/{len(keys)} 把有效",
                     "至少要有一把可用；額度用完時改走備援階梯「Gemini 掛了」那一列。" if usable else
                     "所有金鑰都不能用：檢查網路，或到 /keys 換新金鑰。")
    return [r for r in out if r] + [summary]


def check_discord(ctx):
    token = env_value(ctx, "DISCORD_BOT_TOKEN")
    channel = env_value(ctx, "DISCORD_CHANNEL_ID")
    user_b = env_value(ctx, "DISCORD_USER_U_B")
    node_channel = "?"
    try:
        node_channel = ((chat(ctx, "/api/coordinator") or {}).get("notifier") or {}).get("channel", "?")
    except (URLError, OSError, ValueError):
        pass
    if not token or not channel:
        return result("Discord", WARN, f"沒有設定（服務使用：{node_channel}）",
                      "第四幕改用畫面上的模擬訊息，或在 /cue 用 B（當面同意）／兩下 A、D（手動覆寫）。要用 Discord 請到 /keys 設定。")
    headers = {"Authorization": "Bot " + token, "User-Agent": "DiscordBot (workbench-preflight, 1.0)"}
    try:
        _, me, _ = http_json("https://discord.com/api/v10/users/@me", 6, headers, NET)
        _, chan, _ = http_json(f"https://discord.com/api/v10/channels/{channel}", 6, headers, NET)
    except HTTPError as error:
        return result("Discord", FAIL, f"Discord 回應 {error.code}（token {mask(token)}）",
                      "Bot token 失效或 bot 不在這個頻道：到 /keys 重新貼 token 並按驗證。")
    except (URLError, OSError, ValueError) as error:
        return result("Discord", FAIL, f"連不上 Discord（{getattr(error, 'reason', error)}）",
                      "網路擋 Discord：換手機熱點；不行就用 /cue 的 B 或手動覆寫。")
    measured = (f"bot {me.get('username')} · 頻道 #{chan.get('name')} · 員工B ID "
                f"{'已設定 …' + user_b[-4:] if user_b else '未設定'} · 服務使用 {node_channel}")
    fixes = []
    if node_channel == "mock":
        fixes.append("設定正確但服務目前用模擬訊息（例如剛跑過回歸測試）：到 http://localhost:8767/keys 按「驗證」即可切回。")
    if not user_b:
        fixes.append("沒填員工B 的 Discord 使用者 ID：頻道裡任何人按 ✅ 都算數。到 /keys 填上。")
    return result("Discord", WARN if fixes else PASS, measured, " ".join(fixes))


def voice_detect_dir():
    return Path(os.getenv("PROJECT_A_VOICE_DETECT_DIR") or ROOT.parent / "voice-detect")


MIC_CODE = r"""
import json, sounddevice as sd
hosts = sd.query_hostapis()
wasapi = next(i for i, h in enumerate(hosts) if h["name"] == "Windows WASAPI")
default = hosts[wasapi]["default_input_device"]
devs = sd.query_devices()
print(json.dumps(dict(default=devs[default]["name"] if default >= 0 else "",
    inputs=[d["name"] for d in devs if d["hostapi"] == wasapi and d["max_input_channels"] > 0])))
"""


def check_microphones(ctx):
    vd = voice_detect_dir()
    python = vd / ".venv-audio" / "Scripts" / "python.exe"
    if not python.is_file():
        return result("麥克風", WARN, f"找不到 voice-detect 的 Windows Python（{python}）",
                      "聲紋麥克風無法檢查：在 Windows 執行 voice-detect\\setup.cmd；只用按鍵模式可以忽略。")
    try:
        out = subprocess.run([str(python), "-X", "utf8", "-c", MIC_CODE], capture_output=True, text=True,
                             timeout=20, cwd=str(vd))
        data = json.loads(out.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as error:
        return result("麥克風", WARN, f"無法列出 Windows 錄音裝置（{type(error).__name__}）", "到 Windows 音效設定手動確認三支麥克風都在。")
    inputs, default = data["inputs"], data["default"]
    pair = {}
    try:
        pair = json.loads((vd / "data" / "two_mic.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    usb = [(side, (pair.get(side) or {}).get("name", "")) for side in ("left", "right")]
    builtin = [n for n in inputs if "array" in n.lower() or "陣列" in n]
    missing = [f"{side}「{name}」" for side, name in usb if name and name not in inputs]
    zone = {"left": "B", "right": "A"}
    measured = (f"內建 {'、'.join(builtin) or '沒找到'} · USB " +
                "、".join(f"{side}→員工{zone[side]}「{name}」{'✓' if name in inputs else '✗'}" for side, name in usb if name)
                + f" · Windows 預設錄音：{default or '未知'}")
    if missing or not builtin:
        return result("麥克風", FAIL, measured,
                      "有麥克風沒接上：重新插 USB（插同一個孔），再執行 voice-detect 的 voice.cmd pair-mics；內建麥克風沒找到就到音效設定啟用。")
    if "usb" in default.lower() or "array" not in default.lower():
        return result("麥克風", WARN, measured,
                      "Windows 預設錄音裝置應該是筆電內建的 Microphone Array：設定 → 系統 → 音效 → 輸入 改回來。")
    return result("麥克風", PASS, measured)


def check_voiceprints(ctx):
    path = voice_detect_dir() / "data" / "speakers.json"
    try:
        speakers = json.loads(path.read_text(encoding="utf-8")).get("speakers", {})
    except (OSError, ValueError) as error:
        return result("聲紋註冊", WARN, f"讀不到 {path}（{type(error).__name__}）",
                      "聲紋模式無法認人：重新註冊（voice-detect\\voice.cmd），或全程用按鍵／身分欄指定說話者。")
    have = [u for u in ("U_A", "U_B") if isinstance(speakers.get(u), dict) and speakers[u].get("template")]
    measured = f"已註冊：{'、'.join(have) or '無'}（{path.name}）"
    if len(have) < 2:
        return result("聲紋註冊", FAIL, measured, "兩位使用者都要註冊聲紋：用 voice-detect\\voice.cmd 註冊缺的人，再 run_demo.cmd speaker-node restart。")
    return result("聲紋註冊", PASS, measured)


def check_tts(ctx):
    try:
        tts = chat(ctx, "/api/tts", timeout=6) or {}
    except (URLError, OSError, ValueError) as error:
        return result("語音輸出（TTS）", WARN, f"讀不到 TTS 狀態（{type(error).__name__}）", "Jarvis 服務沒回應：先處理「三個服務」。")
    settings, edge = tts.get("settings", {}), tts.get("edge", {})
    engine = settings.get("engine", "?")
    cache_dir = Path(os.getenv("PROJECT_A_TTS_CACHE_DIR") or Path(os.getenv("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "project_a" / "tts_edge")
    cached = sum(1 for p in cache_dir.glob("**/*") if p.is_file()) if cache_dir.is_dir() else 0
    try:
        sys.path.insert(0, str(ROOT / "src" / "project_a_llm"))
        from project_a_llm.tts_phrases import fixed_sentences
        total = len(set(fixed_sentences()))
    except Exception:
        total = "?"
    reach = "可連線"
    try:
        socket.create_connection(("speech.platform.bing.com", 443), timeout=4).close()
    except OSError:
        reach = "連不上"
    female = tts.get("windows_female_voice") or ""
    male = tts.get("windows_voice") or ""
    prewarm = edge.get("prewarm") or {}
    stats = edge.get("stats") or {}
    if engine == "edge":
        active = f"線上 {edge.get('voice', '?')}（{edge.get('rate', '')}）"
        fallback = edge.get("fallback_voice") or ""
        backup = "備用 Windows " + (female or ("女聲雅婷（Yating）" if fallback in ("", "female") else fallback))
    else:
        active = f"Windows {male or tts.get('windows_last_voice') or '?'}" if engine == "windows" else engine
        backup = "（離線聲音，不需要網路）"
    warm = ""
    if prewarm.get("running"):
        warm = f" · 固定句預熱中 {prewarm.get('done', 0)}/{prewarm.get('total', '?')}"
    elif prewarm.get("total"):
        warm = f" · 預熱完成 {prewarm.get('done', 0)}/{prewarm.get('total')}（失敗 {prewarm.get('failed', 0)}）"
    last_fallback = stats.get("fallback", 0)
    measured = (f"使用 {active} · {backup} · 線上語音{reach}"
                f"{' · 斷路器開啟（全部改用備用聲音）：' + str(edge.get('breaker_reason', '')) if edge.get('breaker_open') else ''}"
                f" · 已快取 {cached} 個音檔（固定句 {total} 句）{warm}"
                f"{f' · 已改用備用聲音 {last_fallback} 次' if last_fallback else ''}")
    if engine == "edge" and (reach != "可連線" or edge.get("breaker_open")):
        return result("語音輸出（TTS）", WARN, measured, "線上語音不通，每句會改用 Windows 備用聲音（音色不同），展示仍可進行。")
    if engine == "edge" and prewarm.get("running"):
        return result("語音輸出（TTS）", WARN, measured, "固定句還在預熱（全部約 2–3 分鐘）：等它跑完再開始，第一次說這些句子才不會慢。")
    if not (female or male) and not (tts.get("kokoro") or {}).get("installed"):
        return result("語音輸出（TTS）", WARN, measured, "沒有任何本機備用聲音：網路斷線時 Jarvis 會沒有聲音（畫面文字仍正常）。")
    return result("語音輸出（TTS）", PASS, measured)


TWIN_FIX = "回到 3D 模擬（一行指令，約 10–60 秒）：.\\scripts\\run_demo.cmd restart --voiceprint，投影改看 /stage 或 3D 手臂。"


def arm_token(url):
    """X-Arm-Token as the admin console would use it (env, else ~/.config/project_a/arm_endpoint.json)."""
    if os.getenv("PROJECT_A_ARM_TOKEN"):
        return os.environ["PROJECT_A_ARM_TOKEN"].strip()
    path = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config") / "project_a" / "arm_endpoint.json"
    try:
        endpoint = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(endpoint.get("auth_token") or "") if str(endpoint.get("remote_url", "")).rstrip("/") == url else ""


def check_arm_gateway(ctx):
    """Laptop side of the real arm: lab-PC gateway URL reachable, executor online, real or simulated."""
    info = ctx["info"] or {}
    name = "手臂閘道（實驗室電腦）"
    try:
        bridge = http_json(f"http://localhost:{info.get('admin_port', 8765)}/api/arm-bridge", 4)[1] or {}
    except (URLError, OSError, ValueError) as error:
        return result(name, WARN, f"讀不到控制室的手臂串聯設定（{type(error).__name__}）", "先處理「三個服務」。")
    SHARED["bridge"] = bridge
    url = str(bridge.get("remote_url") or "").rstrip("/")
    backend = "真實手臂（LAN）" if bridge.get("backend") == "lan" and bridge.get("enabled") else "3D 模擬"
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if not parts.hostname or parts.hostname in ("127.0.0.1", "localhost"):
        return result(name, WARN, f"目前使用 {backend}；還沒設定實驗室電腦的網址（{url or '空白'}）",
                      "要接真實手臂：照 docs/ARM_BRINGUP.md，在控制室 http://localhost:8765 填實驗室電腦網址（埠 8769）。"
                      "只用 3D 模擬可以忽略。")
    port = parts.port or 80
    started = time.monotonic()
    try:
        socket.create_connection((parts.hostname, port), timeout=3).close()
    except OSError as error:
        status = FAIL if bridge.get("backend") == "lan" and bridge.get("enabled") else WARN
        return result(name, status, f"{url} 連不上（{error}）· 目前使用 {backend}",
                      "檢查網路線／交換器、兩台電腦同網段、實驗室電腦的手臂節點有開；在 PowerShell 跑 "
                      f"Test-NetConnection {parts.hostname} -Port {port}。救不回來：" + TWIN_FIX)
    ms = int((time.monotonic() - started) * 1000)
    token = arm_token(url)
    try:
        health = http_json(url + "/api/arm/v1/health", 4, {"X-Arm-Token": token} if token else {})[1] or {}
    except HTTPError as error:
        return result(name, FAIL if error.code == 401 else WARN, f"{url} 可連（{ms}ms）但 health 回 {error.code}"
                      + ("（token 不對或沒填）" if error.code == 401 else ""),
                      "在控制室重新填兩端約定的 token（畫面上不會顯示）。救不回來：" + TWIN_FIX)
    except (URLError, OSError, ValueError) as error:
        return result(name, WARN, f"{url} 可連（{ms}ms）但 health 讀不到（{type(error).__name__}）", "確認實驗室電腦上的手臂節點正常。")
    age = round(time.time() - float(health.get("server_time") or time.time()), 1)
    measured = (f"{url} 可連 {ms}ms · 模式 {health.get('mode', '?')} · 執行器 {'在線' if health.get('executor_online') else '離線'}"
                f" · 狀態 {health.get('state') or '?'} · 兩台電腦時間差 {age:+.1f}s · 筆電目前使用 {backend}")
    if not health.get("executor_online"):
        return result(name, FAIL, measured, "閘道有開但手臂執行器沒上線：在實驗室電腦重開 TM driver 與手臂節點（docs/ARM_BRINGUP.md）。救不回來：" + TWIN_FIX)
    if backend == "3D 模擬":
        return result(name, WARN, measured, "實驗室電腦已就緒，但筆電還在用 3D 模擬：到控制室切換到 LAN（docs/ARM_BRINGUP.md）。")
    return result(name, PASS, measured)


ARM_CODE = r"""
import json, sys, time, rclpy
from rclpy.qos import QoSProfile, DurabilityPolicy
from std_msgs.msg import String
rclpy.init()
node = rclpy.create_node("preflight_arm_probe")
seen = []
node.create_subscription(String, "/project_a/arm/v1/state", lambda m: seen.append((time.time(), m.data)),
                         QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))
end = time.time() + float(sys.argv[1])
while time.time() < end and len(seen) < 3:
    rclpy.spin_once(node, timeout_sec=0.2)
gap = round(seen[-1][0] - seen[-2][0], 2) if len(seen) > 1 else None
print(json.dumps(dict(count=len(seen), gap=gap, last=json.loads(seen[-1][1]) if seen else None)))
"""


def check_arm(ctx):
    info = ctx["info"]
    if not info:
        return result("手臂連線", WARN, "服務沒在跑", "先啟動服務。")
    env = dict(os.environ, ROS_DOMAIN_ID=str(info.get("ros_domain_id", "88")))
    try:
        out = subprocess.run([sys.executable, "-c", ARM_CODE, "4"], capture_output=True, text=True, timeout=12, env=env)
        data = json.loads(out.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as error:
        return result("手臂連線", WARN, f"無法讀取手臂狀態主題（{type(error).__name__}）", "到 /demo 看手臂狀態燈。")
    last = data.get("last") or {}
    if not data["count"]:
        return result("手臂連線", FAIL, "4 秒內沒有收到 /project_a/arm/v1/state（手臂離線）",
                      "真實手臂：照 docs/ARM_BRINGUP.md 檢查實驗室電腦與網路線。" + TWIN_FIX)
    kind = "3D 模擬（數位孿生）" if last.get("simulated", True) else f"真實手臂（{last.get('physical_driver') or last.get('driver') or '?'}）"
    stamp = last.get("timestamp")
    beat = f" · 最後心跳 {max(0.0, time.time() - float(stamp)):.1f}s 前" if isinstance(stamp, (int, float)) else ""
    measured = (f"{kind} · 狀態 {last.get('state', '?')}{beat} · 心跳間隔 {data.get('gap') if data.get('gap') is not None else '只收到 1 次'}s"
                f"{' · 錯誤 ' + str(last.get('error')) if last.get('error') else ''}")
    if last.get("state") in ("FAULT", "ESTOP") or last.get("error"):
        return result("手臂連線", FAIL, measured, "手臂在錯誤狀態：先排除（或 run_demo.cmd reset），再從該幕第一句重來。真實手臂救不回來：" + TWIN_FIX)
    if data["count"] < 2:
        return result("手臂連線", WARN, measured, "心跳很稀疏：確認手臂節點沒有卡住。")
    if last.get("simulated", True):
        return result("手臂連線", WARN, measured, "目前是 3D 模擬（展示可以用它投影）。要接真實 TM5 照 docs/ARM_BRINGUP.md。")
    return result("手臂連線", PASS, measured)


def check_camera(ctx):
    try:
        cam = chat(ctx, "/api/camera") or {}
    except (URLError, OSError, ValueError) as error:
        return result("相機（加分幕）", WARN, f"讀不到相機狀態（{type(error).__name__}）", "只影響「看一下桌上有什麼」加分幕。")
    vision = cam.get("vision") or {}
    age = cam.get("age_sec") if cam.get("age_sec") is not None else cam.get("age")
    picture = f"最後一張 {round(float(age))} 秒前（{cam.get('source', '?')}）" if cam.get("available") and age is not None else "沒有收到過照片"
    calib = "校正已載入" if vision.get("calibrated") else ("校正錯誤：" + vision.get("calibration_error") if vision.get("calibration_error") else "沒有校正檔")
    measured = f"{picture} · {calib}"
    if not cam.get("available") or not vision.get("calibrated"):
        return result("相機（加分幕）", WARN, measured, "加分幕才需要：放好 config/vision_calibration.json 並確認手臂相機會傳照片；不做加分幕可忽略。")
    return result("相機（加分幕）", PASS, measured)


def check_cpu(ctx):
    load = None
    try:
        out = subprocess.run(["powershell.exe", "-NoProfile", "-Command",
                              "$v = 1..3 | ForEach-Object { (Get-CimInstance Win32_Processor | Measure-Object -Property "
                              "LoadPercentage -Average).Average; Start-Sleep -Milliseconds 600 }; "
                              "($v | Sort-Object)[1]"],
                             capture_output=True, text=True, timeout=15, cwd="/mnt/c" if Path("/mnt/c").is_dir() else None)
        load = float(out.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        pass
    one = os.getloadavg()[0] / max(1, os.cpu_count() or 1) * 100
    measured = f"Windows CPU {load:.0f}%（3 次取中位數）" if load is not None else "Windows CPU 讀不到"
    measured += f" · WSL 負載 {one:.0f}%"
    worst = max(load or 0, one)
    if worst > 60:
        return result("CPU 負載", WARN, measured, "CPU 太忙（例如訓練工作）會讓一切慢 2–4 倍：關掉其他程式，筆電接上電源並用高效能模式。")
    return result("CPU 負載", PASS, measured)


def check_disk(ctx):
    parts, low = [], []
    for label, path in (("WSL", Path.home()), ("C:", Path("/mnt/c"))):
        if path.exists():
            free = shutil.disk_usage(path).free / 1e9
            parts.append(f"{label} 剩 {free:.1f} GB")
            if free < 2:
                low.append(label)
    if low:
        return result("磁碟空間", WARN, " · ".join(parts), "空間不足 2 GB：清掉下載或錄影檔，錄備援影片會需要空間。")
    return result("磁碟空間", PASS, " · ".join(parts))


def check_clock(ctx, deadline):
    while "date" not in SHARED and time.monotonic() < deadline:
        time.sleep(0.2)
    if not SHARED.get("date"):
        return result("時鐘", WARN, f"本機時間 {time.strftime('%Y-%m-%d %H:%M:%S')}（無網路可比對）", "連上網路後再確認。")
    skew = time.time() - parsedate_to_datetime(SHARED["date"]).timestamp()
    measured = f"本機時間 {time.strftime('%Y-%m-%d %H:%M:%S')} · 與網路差 {skew:+.0f} 秒"
    if abs(skew) > 120:
        return result("時鐘", WARN, measured, "時間差太多（可能是 WSL 睡眠後沒校時）：" + WSL_SHUTDOWN_FIX)
    return result("時鐘", PASS, measured)


WSL_SHUTDOWN_FIX = "關閉所有服務後在 PowerShell 執行 wsl --shutdown，再重新啟動服務（會停掉所有服務；只在開場前做，不要在展示中做）。"


def windows_seconds():
    """Windows wall-clock seconds since midnight, read with cmd.exe; returns (seconds, WSL monotonic midpoint, call length)."""
    before = time.monotonic()
    out = subprocess.run(["cmd.exe", "/d", "/c", "echo %time%"], capture_output=True, text=True, timeout=5,
                         cwd="/mnt/c" if Path("/mnt/c").is_dir() else None)
    after = time.monotonic()
    found = re.search(r"(\d{1,2}):(\d{2}):(\d{2})[.,](\d{1,2})", out.stdout or "")
    if not found:
        raise ValueError("讀不到 Windows 時間：" + (out.stdout or out.stderr or "").strip()[:40])
    h, m, sec, frac = found.groups()
    return int(h) * 3600 + int(m) * 60 + int(sec) + int(frac) / 10 ** len(frac), (before + after) / 2, after - before


def best_sample(tries=2):
    samples = [windows_seconds() for _ in range(tries)]
    return min(samples, key=lambda item: item[2])   # the quickest call has the smallest timing error


def check_wsl_clock(ctx):
    # After some reboots WSL's monotonic clock runs a few percent slow against Windows (2026-12-19: about 7 %),
    # which stretches every timer in the stack. Compare a ~6 s WSL interval with Windows wall time.
    name = "WSL 時鐘速度"
    try:
        w1, m1, d1 = best_sample()
        time.sleep(6)
        w2, m2, d2 = best_sample()
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return result(name, WARN, f"量不到（{str(error)[:60]}）", "這一項請手動確認：在 WSL 裡 sleep 30，用手機碼表比對。")
    windows = w2 - w1 + (86400 if w2 < w1 else 0)
    wsl = m2 - m1
    off = (windows / wsl - 1) * 100            # > 0: WSL time runs slow (a WSL second lasts longer)
    error = ((d1 + d2) / 2 + 0.02) / wsl * 100
    measured = f"WSL {wsl:.2f} 秒 = Windows {windows:.2f} 秒 · WSL {'慢' if off > 0 else '快'} {abs(off):.1f}%（誤差約 ±{error:.1f}%）"
    if abs(off) > 2 and abs(off) > error:
        return result(name, WARN, measured,
                      "WSL 時間跑得不準，會拉長所有計時（手臂、語音、逾時）：" + WSL_SHUTDOWN_FIX)
    return result(name, PASS, measured)


def check_voice_lag(ctx):
    # Telemetry from the speech worker: how far the captured audio lags real time (/demo shows 「⚠收音晚 N 秒」 above 1.5 s).
    name = "收音延遲（語音）"
    try:
        active = chat(ctx, "/api/active-session")
    except (OSError, ValueError, HTTPError, URLError) as error:
        return result(name, WARN, f"讀不到 Jarvis 服務（{str(error)[:60]}）", "先啟動服務（見「三個服務」）。")
    if not active.get("voice_active") or not active.get("session_id"):
        return result(name, PASS, "語音沒開，不檢查（開語音後再跑一次 check --only 收音）")
    state = chat(ctx, "/api/state?session_id=" + active["session_id"])
    voice = state.get("voice") or {}
    diag = voice.get("diagnostics") or {}
    lag, age = diag.get("stream_behind_s"), diag.get("age_seconds")
    muted = "（麥克風靜音中）" if voice.get("muted") else ""
    if lag is None:
        return result(name, WARN, f"語音開著但還沒有收音資料{muted} · 狀態 {voice.get('phase') or '?'}",
                      "模型可能還在載入：等 20 秒再跑一次；一直沒有就在 /cue 按 V 改用按鍵。")
    measured = f"收音比實際時間晚 {max(0.0, float(lag)):.1f} 秒 · 資料 {age if age is not None else '?'} 秒前更新{muted}"
    if float(lag) < -0.5:   # audio "ahead" of the clock: the WSL clock is running slow (2026-12-19: drifts ~0.08 s/s)
        measured += f"（量到 {float(lag):.1f} 秒，負值 = WSL 時鐘不準，見「WSL 時鐘速度」）"
    if age is not None and age > 3 and not voice.get("muted"):
        return result(name, WARN, measured, "收音資料停了：語音迴圈可能卡住。/cue 按 V 改用按鍵繼續，中場沒人說話時再重啟服務。")
    if float(lag) > 1.5:
        return result(name, WARN, measured,
                      "收音落後（/demo 會顯示「⚠收音晚 N 秒」）：/cue 按 V 改用按鍵繼續；中場沒人說話時再重啟服務。")
    return result(name, PASS, measured)


# ---------------------------------------------------------------------------------------------
def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def load_context(args):
    info = None
    try:
        info = json.loads((RUN_DIR / "stack.json").read_text())
    except (OSError, ValueError):
        info = None
    env_file = args.env_file or os.getenv("PROJECT_A_ENV_FILE") or str(ROOT.parent / ".env")
    return dict(info=info, chat_port=(info or {}).get("chat_port", 8767), env=read_env(env_file), env_file=env_file)


CHECKS = [("WSL／ROS", check_wsl_ros, 5), ("示範服務", check_stack, 5), ("三個服務", check_services, 12),
          ("工作台初始擺放", check_database, 8), ("網路", check_internet, 12), ("Gemini 金鑰", check_gemini, 35),
          ("Discord", check_discord, 15), ("麥克風", check_microphones, 25), ("聲紋註冊", check_voiceprints, 5),
          ("語音輸出（TTS）", check_tts, 12), ("手臂閘道（實驗室電腦）", check_arm_gateway, 14), ("手臂連線", check_arm, 15), ("相機（加分幕）", check_camera, 6),
          ("收音延遲（語音）", check_voice_lag, 6),
          ("CPU 負載", check_cpu, 18), ("磁碟空間", check_disk, 5), ("時鐘", check_clock, 15), ("WSL 時鐘速度", check_wsl_clock, 16)]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true", help="print JSON instead of text")
    parser.add_argument("--quick", action="store_true", help="Gemini: model list only (no generation quota)")
    parser.add_argument("--env-file", help="read keys/tokens from this .env instead of PROJECT_A_ENV_FILE")
    parser.add_argument("--skip", default="", help="comma-separated check names to skip (e.g. 麥克風,CPU 負載)")
    parser.add_argument("--only", default="", help="run only checks whose name contains one of these words (e.g. 手臂)")
    args = parser.parse_args()
    ctx = load_context(args)
    skip = {s.strip() for s in args.skip.split(",") if s.strip()}
    started = time.monotonic()
    pool = futures.ThreadPoolExecutor(max_workers=len(CHECKS))
    jobs = []
    for name, fn, timeout in CHECKS:
        if name in skip:
            continue
        only = [w.strip() for w in args.only.split(",") if w.strip()]
        if only and not any(w in name for w in only):
            continue
        if fn is check_gemini:
            job = pool.submit(fn, ctx, args.quick)
        elif fn is check_clock:
            job = pool.submit(fn, ctx, time.monotonic() + timeout - 2)
        else:
            job = pool.submit(fn, ctx)
        jobs.append((name, job, timeout))
    results = []
    for name, job, timeout in jobs:
        left = max(0.5, timeout - (time.monotonic() - started))
        try:
            out = job.result(timeout=left)
        except futures.TimeoutError:
            out = result(name, WARN, f"檢查超過 {timeout} 秒沒有完成，已略過", "這一項請手動確認。")
        except Exception as error:  # a broken check must never hide the others
            out = result(name, WARN, f"檢查本身出錯：{type(error).__name__}: {str(error)[:120]}", "這一項請手動確認。")
        results.extend(out if isinstance(out, list) else [out])
        if not args.json:
            for item in (out if isinstance(out, list) else [out]):
                print_line(item)
    fails = [r for r in results if r["status"] == FAIL]
    warns = [r for r in results if r["status"] == WARN]
    seconds = round(time.monotonic() - started, 1)
    verdict = ("NOT READY" if fails else "READY WITH WARNINGS" if warns else "READY")
    if args.json:
        print(json.dumps(dict(verdict=verdict, seconds=seconds, results=results), ensure_ascii=False, indent=1))
    else:
        print("─" * 60)
        if fails:
            print(f"結論：還不能開始（{len(fails)} 項 FAIL、{len(warns)} 項 WARN，{seconds} 秒）")
            summary_failed = any(f["name"] == "Gemini 總結" for f in fails)
            for item in fails:
                if summary_failed and item["name"].startswith("Gemini 金鑰"):
                    continue  # one line for "no usable key" is enough under stress
                print(f"  ✗ {item['name']}：{item['fix']}")
        elif warns:
            print(f"結論：可以開始，但有 {len(warns)} 項 WARN 請看一下（{seconds} 秒）")
        else:
            print(f"結論：全部通過，可以開始（{seconds} 秒）")
    sys.stdout.flush()
    os._exit(1 if fails else 0)  # do not wait for a stuck check thread


def print_line(item):
    mark = {PASS: "PASS", WARN: "WARN", FAIL: "FAIL"}[item["status"]]
    print(f"[{mark}] {item['name']}：{item['measured']}")
    if item["fix"]:
        print(f"       → {item['fix']}")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
