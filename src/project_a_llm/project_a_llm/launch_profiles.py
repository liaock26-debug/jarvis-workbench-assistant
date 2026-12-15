"""Local, named snapshots of the console's managed nodes and Jarvis settings."""
import json
import os
from pathlib import Path
import re
import threading
import time

from project_a_llm import voice_capture
from project_a_llm.jarvis_tts import load_tts_settings, save_tts_settings, validate_tts_settings
from project_a_llm.voice_detect_launch import live_paths, resolve_geometry_path, save_config


def profile_dir():
    return voice_capture.settings_path().parent / "launch"


def profile_path(name):
    if not isinstance(name, str) or not re.fullmatch(r"[\w -]{1,48}", name) or not name.strip():
        raise ValueError("請用中文、英數、空格、底線或連字號命名（最多 48 字）")
    return profile_dir() / (name + ".json")


def voice_options(raw):
    if not isinstance(raw, dict):
        raise ValueError("請先開啟 Jarvis 對話頁")
    name = raw.get("wake_name", "Jarvis")
    threshold = raw.get("wake_threshold", .25)
    mic = raw.get("microphone", "")
    if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z]+(?: [A-Za-z]+){0,3}", name)
            or not 3 <= len(name) <= 40 or type(threshold) not in (int, float)
            or not .01 <= threshold <= .99 or not isinstance(mic, str) or len(mic) > 512
            or any(type(raw.get(k, False)) is not bool for k in ("think", "always_listen", "start_voice"))):
        raise ValueError("請檢查喚醒詞、門檻與麥克風設定")
    actor = raw.get("user_id", "")
    if actor not in ("", "U_A", "U_B"):
        raise ValueError("無效的手動使用者")
    return dict(user_id=actor, wake_name=name, wake_threshold=threshold, microphone=mic,
                think=raw.get("think", False), always_listen=raw.get("always_listen", False),
                start_voice=raw.get("start_voice", False))


def live_snapshot():
    root, path = live_paths()
    if not path.is_file():
        return None
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    array = resolve_geometry_path(root, config.get("array_config") or "config/array_level.json")
    geometry = json.loads(array.read_text(encoding="utf-8-sig")) if array.is_file() else None
    if geometry is not None:
        config.pop("array_config", None)  # geometry is embedded, independent of the working filename
    return dict(config=config, geometry=geometry)


def restore_live(snapshot):
    root, path = live_paths()
    config = dict(snapshot["config"])
    if snapshot["geometry"] is not None:
        # Never write to a destination supplied by a profile.
        target = path.with_name(path.stem + "_array.json")
        if path.is_relative_to(root):
            config["array_config"] = str(target.relative_to(root))
        else:
            import subprocess
            config["array_config"] = subprocess.check_output(["wslpath", "-w", str(target)], text=True).strip()
        save_config(target, snapshot["geometry"])
    save_config(path, config)


def database(node):
    return "demo" if os.getenv("PROJECT_A_DEMO_COPY") == "1" else str(node.db_path.resolve())


def summary(name, p):
    return dict(name=name, nodes=p["nodes"], source=p["source"], voice=p["voice"],
                arm=p["arm"], database=p["database"], model=p["model"], capture=p["capture"])


class Profiles:
    def __init__(self, node):
        self.node = node
        self.lock = threading.Lock()

    def list(self):
        items, errors = [], []
        for path in sorted(profile_dir().glob("*.json")):
            try:
                items.append(summary(path.stem, self.read(path.stem)))
            except (ValueError, KeyError, OSError, TypeError):
                errors.append(path.name)
        return dict(profiles=items, errors=errors, database=database(self.node))

    def read(self, name):
        p = json.loads(profile_path(name).read_text(encoding="utf-8"))
        if not isinstance(p, dict) or p.get("version") != 1:
            raise ValueError("不支援的設定檔版本")
        p["voice"] = voice_options(p["voice"])
        voice_capture.validate(p["capture"])
        validate_tts_settings(p["tts"])
        arm = p["arm"]
        if not isinstance(arm, dict) or arm.get("backend") not in ("lan", "sim_3d") or not isinstance(arm.get("remote_url"), str):
            raise ValueError("手臂設定無效")
        keys = p["nodes"]
        if (not isinstance(keys, dict) or not set(keys) <= self.node.report()["nodes"].keys()
                or "state" not in keys or ("chat" in keys) == ("agent" in keys)
                or {"voice_detect", "mock_speaker"} <= keys.keys() or {"arm_sim", "arm_lan"} <= keys.keys()
                or keys["state"] not in ("normal", "simulation", "arm_simulation")
                or p["source"] not in ("auto", "manual", "mock", "voice_detect")):
            raise ValueError("節點組合有衝突")
        return p

    def save(self, data):
        name = data["name"]
        path = profile_path(name)
        with self.lock:
            if path.exists() and data.get("overwrite") is not True:
                raise ValueError("已有同名設定檔，請勾選覆寫或換個名稱")
            node = self.node
            report = node.report()
            nodes = {k: v["mode"] for k, v in report["nodes"].items() if v["managed"]}
            if "state" not in nodes or not ("chat" in nodes or "agent" in nodes):
                raise ValueError("請先從主控台啟動 state 和 Jarvis 或舊版 Agent")
            bridge = report["arm_bridge"]
            p = dict(version=1, nodes=nodes, database=database(node),
                     source=report["speaker"]["source"], mock=report["speaker"]["config"],
                     arm={k: bridge[k] for k in ("remote_url", "backend", "enabled")},
                     voice=voice_options(data["voice"]), capture=voice_capture.load_settings(),
                     tts=load_tts_settings(), live=live_snapshot(),
                     model=node.chat_model)
            save_config(path, p)
            return dict(path=str(path), **summary(name, p))

    def apply(self, data):
        if not self.lock.acquire(blocking=False):
            raise ValueError("正在處理其他設定檔")
        try:
            return self.launch(data)
        finally:
            self.lock.release()

    def launch(self, data):
        name = data["name"]
        p = self.read(name)
        node = self.node
        modes = p["nodes"]
        if p["database"] != database(node):
            raise ValueError("資料庫模式或路徑不同，請使用相同的主控台啟動方式")
        if p["model"] != node.chat_model and node.report()["nodes"]["chat"]["managed"]:
            raise ValueError("請以 PROJECT_A_CHAT_MODEL=" + p["model"] + " 啟動主控台")
        report = node.report()
        active = {k for k, v in report["nodes"].items() if v["managed"]}
        conflict = [k for k, v in report["nodes"].items() if
                    (v["online"] and not v["managed"]) or
                    (k in active and (k not in modes or v["mode"] != modes[k]))]
        if conflict:
            raise ValueError("請先在主控台或原終端停止衝突節點：" + ", ".join(conflict))
        if "arm_lan" in modes and data.get("confirm_url") != p["arm"]["remote_url"]:
            raise ValueError("請先確認跨機手臂網址")
        if not isinstance(p["model"], str) or not re.fullmatch(r"[a-zA-Z0-9._:/-]{1,180}", p["model"]):
            raise ValueError("模型名稱格式不符")
        if p["source"] == "voice_detect" and "voice_detect" not in modes:
            raise ValueError("設定檔未啟用指定的聲紋節點")
        if "voice_detect" in modes:
            if not p["live"]:
                raise ValueError("缺少聲紋校正設定")
            if p["live"] != live_snapshot():
                if "voice_detect" in active:
                    raise ValueError("請先停止聲紋節點才能更換校正設定")
                restore_live(p["live"])
        voice_capture.save_settings(p["capture"])
        save_tts_settings(p["tts"])
        node.configure_speaker(p["mock"])
        node.chat_model = p["model"]
        if not ({"arm_lan", "arm_sim"} & (active | modes.keys())):
            with node.lock:
                if p["arm"]["remote_url"] != node.arm_bridge.get("remote_url"):
                    node.arm_bridge["auth_token"] = ""
                node.arm_bridge.update(backend=p["arm"]["backend"], remote_url=p["arm"]["remote_url"])
        started = []
        try:
            for key in ("state", "mock_speaker", "voice_detect", "arm_sim", "arm_lan",
                        "chat", "agent", "monitor", "mock_speech", "microphone", "speaker"):
                if key == "chat":
                    node.set_speaker_source(p["source"])
                if key not in modes or key in active:
                    continue
                if key == "arm_lan":
                    node.handle_arm_bridge(dict(action="set_linkage", enabled=True, backend="lan",
                                                remote_url=p["arm"]["remote_url"]))
                else:
                    node.control(key, "start", modes[key], accept_legacy=modes[key] == "legacy")
                started.append(key)
            deadline = time.monotonic() + 35
            while True:
                status = node.report()["nodes"]
                pending = [k for k in modes if not status[k]["online"] or not status[k]["managed"]]
                if not pending:
                    return summary(name, p)
                if time.monotonic() > deadline or any(not status[k]["managed"] for k in pending):
                    raise ValueError("節點未就緒，請查看主控台日誌：" + ", ".join(pending))
                time.sleep(.25)
        except Exception:
            for key in reversed(started):
                if node.report()["nodes"][key]["managed"]:
                    node.control(key, "stop", None)
            raise
