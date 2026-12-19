"""Configurable fast Windows TTS (default) + optional Kokoro v1.1 neural TTS + loudness normalization."""
import base64
from collections import OrderedDict
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading

from project_a_llm.workbench_layout import DEMO_OBJECTS, DEMO_USERS

DEFAULT_ASR_PYTHON = (
    "/home/ktliu/MakeNTU/emotion_robot_controller/"
    "voice_stt_remote/windows_desktop_server_bundle/.venv/bin/python"
)

MALE_SPEAKER_PRESETS = [
    {"id": 58, "label": "#58 沉穩管家男聲（Kokoro）"},
    {"id": 65, "label": "#65 清亮俐落男聲（Kokoro）"},
    {"id": 70, "label": "#70 溫和自然男聲（Kokoro）"},
    {"id": 80, "label": "#80 低沉渾厚男聲（Kokoro）"},
    {"id": 90, "label": "#90 穩重播報男聲（Kokoro）"},
    {"id": 98, "label": "#98 明快青年男聲（Kokoro）"},
]

DEFAULT_SAMPLE_TEXT = f"{DEMO_USERS[0][1]}，請試聽工作台物品播報，{DEMO_OBJECTS[0][1]}和{DEMO_OBJECTS[1][1]}。"

DEFAULT_TTS_SETTINGS = {
    "engine": "windows",
    "speaker_id": 58,
    "speed": 1.25,
    "loudnorm": True,
    "target_lufs": -13.5,
    "gain_db": 0.0,
    "split_clauses": False,
}

WINDOWS_PERSISTENT_WORKER_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

$useWinRt = $false
$synth = $null
$sapi = $null
$voiceName = ''

try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $null = [Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media, ContentType = WindowsRuntime]
    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]
    function Await($WinRtTask, $ResultType) {
        $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
        $netTask.Wait(-1) | Out-Null
        return $netTask.Result
    }
    $synth = New-Object Windows.Media.SpeechSynthesis.SpeechSynthesizer
    $all = @([Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices)
    $voice = $all | Where-Object { $_.DisplayName -match 'Zhiwei' } | Select-Object -First 1
    if (-not $voice) { $voice = $all | Where-Object { $_.Language -eq 'zh-TW' -and $_.Gender -eq 'Male' } | Select-Object -First 1 }
    if (-not $voice) { $voice = $all | Where-Object { $_.Language -eq 'zh-TW' } | Select-Object -First 1 }
    if (-not $voice) { $voice = $all | Where-Object { $_.Language -like 'zh*' } | Select-Object -First 1 }
    if ($voice) {
        $synth.Voice = $voice
        $voiceName = $voice.DisplayName
        $useWinRt = $true
    }
} catch {}

if (-not $useWinRt) {
    Add-Type -AssemblyName System.Speech
    $sapi = New-Object System.Speech.Synthesis.SpeechSynthesizer
    $voices = @($sapi.GetInstalledVoices() | Where-Object Enabled)
    $chinese = @($voices | Where-Object { $_.VoiceInfo.Culture.Name -eq 'zh-TW' })
    if (-not $chinese.Count) { $chinese = @($voices | Where-Object { $_.VoiceInfo.Culture.TwoLetterISOLanguageName -eq 'zh' }) }
    if (-not $chinese.Count) {
        [Console]::Out.WriteLine((@{phase='error'; error='Windows Chinese TTS voice not installed'} | ConvertTo-Json -Compress))
        exit 1
    }
    $sapi.SelectVoice($chinese[0].VoiceInfo.Name)
    $voiceName = $chinese[0].VoiceInfo.Name
}

[Console]::Out.WriteLine((@{phase='ready'; voice=$voiceName; backend=($(if ($useWinRt) {'winrt'} else {'sapi'}))} | ConvertTo-Json -Compress))
[Console]::Out.Flush()

try {
    while ($null -ne ($line = [Console]::In.ReadLine())) {
        if (-not $line.Trim()) { continue }
        try {
            $req = $line | ConvertFrom-Json
            $rate = [Math]::Max(0.5, [Math]::Min(2.5, [double]$req.speed))
            if ($useWinRt) {
                $synth.Options.SpeakingRate = $rate
                $stream = Await ($synth.SynthesizeTextToStreamAsync([string]$req.text)) ([Windows.Media.SpeechSynthesis.SpeechSynthesisStream])
                $reader = New-Object Windows.Storage.Streams.DataReader($stream.GetInputStreamAt(0))
                $null = Await ($reader.LoadAsync([uint32]$stream.Size)) ([uint32])
                $bytes = New-Object byte[] ($stream.Size)
                $reader.ReadBytes($bytes)
                [System.IO.File]::WriteAllBytes([string]$req.path, $bytes)
                $reader.Dispose()
                $stream.Dispose()
            } else {
                $sapiRate = [int][Math]::Round(($rate - 1.0) * 10.0)
                $sapi.Rate = [Math]::Max(-10, [Math]::Min(10, $sapiRate))
                $sapi.SetOutputToWaveFile([string]$req.path)
                $sapi.Speak([string]$req.text)
            }
            [Console]::Out.WriteLine((@{id=$req.id; ok=$true; voice=$voiceName} | ConvertTo-Json -Compress))
            [Console]::Out.Flush()
        } catch {
            [Console]::Out.WriteLine((@{ok=$false; error=$_.Exception.Message} | ConvertTo-Json -Compress))
            [Console]::Out.Flush()
        }
    }
} finally {
    if ($synth) { $synth.Dispose() }
    if ($sapi) { $sapi.Dispose() }
}
'''

WINDOWS_WINRT_SPEAK_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
$request = [Console]::In.ReadToEnd() | ConvertFrom-Json
try {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $null = [Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media, ContentType = WindowsRuntime]
    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]
    function Await($WinRtTask, $ResultType) {
        $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
        $netTask.Wait(-1) | Out-Null
        return $netTask.Result
    }
    $synth = New-Object Windows.Media.SpeechSynthesis.SpeechSynthesizer
    try {
        $all = @([Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices)
        $voice = $all | Where-Object { $_.DisplayName -match 'Zhiwei' } | Select-Object -First 1
        if (-not $voice) { $voice = $all | Where-Object { $_.Language -eq 'zh-TW' -and $_.Gender -eq 'Male' } | Select-Object -First 1 }
        if (-not $voice) { $voice = $all | Where-Object { $_.Language -eq 'zh-TW' } | Select-Object -First 1 }
        if (-not $voice) { $voice = $all | Where-Object { $_.Language -like 'zh*' } | Select-Object -First 1 }
        if (-not $voice) { throw 'No Windows Chinese WinRT voice installed' }
        $synth.Voice = $voice
        $rate = [Math]::Max(0.5, [Math]::Min(2.5, [double]$request.speed))
        $synth.Options.SpeakingRate = $rate
        $stream = Await ($synth.SynthesizeTextToStreamAsync([string]$request.text)) ([Windows.Media.SpeechSynthesis.SpeechSynthesisStream])
        $reader = New-Object Windows.Storage.Streams.DataReader($stream.GetInputStreamAt(0))
        $null = Await ($reader.LoadAsync([uint32]$stream.Size)) ([uint32])
        $bytes = New-Object byte[] ($stream.Size)
        $reader.ReadBytes($bytes)
        [System.IO.File]::WriteAllBytes([string]$request.path, $bytes)
        $reader.Dispose()
        $stream.Dispose()
        exit 0
    } finally { $synth.Dispose() }
} catch {
    Add-Type -AssemblyName System.Speech
    $voice = New-Object System.Speech.Synthesis.SpeechSynthesizer
    try {
        $voices = @($voice.GetInstalledVoices() | Where-Object Enabled)
        $chinese = @($voices | Where-Object { $_.VoiceInfo.Culture.Name -eq 'zh-TW' })
        if (-not $chinese.Count) { $chinese = @($voices | Where-Object { $_.VoiceInfo.Culture.TwoLetterISOLanguageName -eq 'zh' }) }
        if (-not $chinese.Count) { throw 'Windows Chinese TTS voice not installed' }
        $voice.SelectVoice($chinese[0].VoiceInfo.Name)
        $sapiRate = [int][Math]::Round(([double]$request.speed - 1.0) * 10.0)
        $voice.Rate = [Math]::Max(-10, [Math]::Min(10, $sapiRate))
        $voice.SetOutputToWaveFile([string]$request.path)
        $voice.Speak([string]$request.text)
    } finally { $voice.Dispose() }
}
'''


def tts_config_path() -> Path:
    explicit = os.getenv("PROJECT_A_TTS_CONFIG", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    base = Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config"))
    return base / "project_a/tts_settings.json"


def env_defaults() -> dict:
    defaults = dict(DEFAULT_TTS_SETTINGS)
    if os.getenv("PROJECT_A_TTS_ENGINE"):
        defaults["engine"] = os.environ["PROJECT_A_TTS_ENGINE"].strip().lower()
    if os.getenv("PROJECT_A_TTS_SPEAKER_ID"):
        defaults["speaker_id"] = int(os.environ["PROJECT_A_TTS_SPEAKER_ID"])
    if os.getenv("PROJECT_A_TTS_SPEED"):
        defaults["speed"] = float(os.environ["PROJECT_A_TTS_SPEED"])
    if os.getenv("PROJECT_A_TTS_LOUDNORM"):
        defaults["loudnorm"] = os.environ["PROJECT_A_TTS_LOUDNORM"].strip().lower() not in ("0", "false", "no")
    if os.getenv("PROJECT_A_TTS_TARGET_LUFS"):
        defaults["target_lufs"] = float(os.environ["PROJECT_A_TTS_TARGET_LUFS"])
    if os.getenv("PROJECT_A_TTS_GAIN_DB"):
        defaults["gain_db"] = float(os.environ["PROJECT_A_TTS_GAIN_DB"])
    if os.getenv("PROJECT_A_TTS_SPLIT_CLAUSES"):
        defaults["split_clauses"] = os.environ["PROJECT_A_TTS_SPLIT_CLAUSES"].strip().lower() not in ("0", "false", "no")
    return defaults


def validate_tts_settings(raw: dict, base: dict | None = None) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("TTS 設定須為 JSON 物件")
    merged = dict(env_defaults() if base is None else base)
    for key in DEFAULT_TTS_SETTINGS:
        if key in raw and raw[key] is not None:
            merged[key] = raw[key]

    engine = str(merged["engine"]).strip().lower()
    if engine not in ("windows", "kokoro"):
        raise ValueError("語音引擎僅支援 windows 或 kokoro")

    speaker_id = merged["speaker_id"]
    if isinstance(speaker_id, bool) or not isinstance(speaker_id, (int, float)) or int(speaker_id) != speaker_id:
        raise ValueError("音色編號須為整數")
    speaker_id = int(speaker_id)
    if not 0 <= speaker_id <= 102:
        raise ValueError("Kokoro 音色編號須介於 0 與 102（男聲為 58–102）")

    speed = merged["speed"]
    if isinstance(speed, bool) or not isinstance(speed, (int, float)):
        raise ValueError("語速須為數值")
    speed = round(float(speed), 2)
    if not 0.7 <= speed <= 2.0:
        raise ValueError("語速須介於 0.70 與 2.00 倍")

    loudnorm = merged["loudnorm"]
    if not isinstance(loudnorm, bool):
        raise ValueError("loudnorm 須為布林值")

    target_lufs = merged["target_lufs"]
    if isinstance(target_lufs, bool) or not isinstance(target_lufs, (int, float)):
        raise ValueError("目標響度須為數值")
    target_lufs = round(float(target_lufs), 1)
    if not -24.0 <= target_lufs <= -10.0:
        raise ValueError("目標響度須介於 -24.0 與 -10.0 LUFS")

    gain_db = merged["gain_db"]
    if isinstance(gain_db, bool) or not isinstance(gain_db, (int, float)):
        raise ValueError("額外增益須為數值")
    gain_db = round(float(gain_db), 1)
    if not -12.0 <= gain_db <= 12.0:
        raise ValueError("額外增益須介於 -12.0 與 +12.0 dB")

    split_clauses = merged["split_clauses"]
    if not isinstance(split_clauses, bool):
        raise ValueError("split_clauses 須為布林值")

    return {
        "engine": engine,
        "speaker_id": speaker_id,
        "speed": speed,
        "loudnorm": loudnorm,
        "target_lufs": target_lufs,
        "gain_db": gain_db,
        "split_clauses": split_clauses,
    }


def load_tts_settings() -> dict:
    base = env_defaults()
    path = tts_config_path()
    if not path.is_file():
        return validate_tts_settings({}, base)
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
        return validate_tts_settings(stored, base)
    except (OSError, ValueError, TypeError):
        return validate_tts_settings({}, base)


def save_tts_settings(updates: dict) -> dict:
    current = load_tts_settings()
    validated = validate_tts_settings(updates, current)
    path = tts_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(validated, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return validated


def kokoro_model_status() -> dict:
    explicit = os.getenv("PROJECT_A_TTS_MODEL_DIR", "").strip()
    candidates = [Path(explicit).expanduser()] if explicit else [
        Path.home() / ".cache/project_a/tts/kokoro-multi-lang-v1_1",
        Path.home() / ".cache/project_a/tts/kokoro-int8-multi-lang-v1_1",
    ]
    python = os.getenv("PROJECT_A_ASR_PYTHON", DEFAULT_ASR_PYTHON)
    python_ok = Path(python).is_file()
    for candidate in candidates:
        if (candidate / "voices.bin").is_file():
            weight = "model.onnx" if (candidate / "model.onnx").is_file() else "model.int8.onnx"
            return {
                "installed": python_ok and (candidate / weight).is_file(),
                "variant": candidate.name,
                "weights": weight,
                "path": str(candidate),
                "python_ready": python_ok,
            }
    return {
        "installed": False,
        "variant": None,
        "weights": None,
        "path": None,
        "python_ready": python_ok,
    }


def clean_spoken_text(text: str, wake_name: str = "", introducing: bool = False) -> str:
    """Strip UI-only prefixes, markdown, and raw DB IDs so speech sounds natural."""
    spoken = str(text or "").strip()
    spoken = re.sub(r"^模擬執行結果（未搬動實體手臂）：\s*", "", spoken)
    spoken = re.sub(r"^模擬執行結果：\s*", "", spoken)
    for oid, obj_name, _, _ in DEMO_OBJECTS:
        # Remove redundant ID right after its Chinese name, e.g. "筆（P01）" or "筆 P01"
        spoken = re.sub(rf"{re.escape(obj_name)}\s*[（(]?\s*{re.escape(oid)}\s*[）)]?", obj_name, spoken, flags=re.I)
        spoken = re.sub(rf"(?<![A-Za-z0-9]){re.escape(oid)}(?![A-Za-z0-9])", obj_name, spoken, flags=re.I)
    for uid, user_name, _ in DEMO_USERS:
        spoken = re.sub(rf"{re.escape(user_name)}\s*[（(]?\s*{re.escape(uid)}\s*[）)]?", user_name, spoken, flags=re.I)
        spoken = re.sub(rf"(?<![A-Za-z0-9_]){re.escape(uid)}(?![A-Za-z0-9_])", user_name, spoken, flags=re.I)
    if not introducing:
        spoken = re.sub(r"jarvis|賈維斯|賈維思", "助理", spoken, flags=re.I)
        if wake_name:
            spoken = re.sub(re.escape(wake_name), "助理", spoken, flags=re.I)
    # Location codes and tool/parameter names are for the system, not for listeners.
    for code, said in (("Workbrench", "桌面"), ("Place_L", "左交付區"), ("Place_R", "右交付區")):
        spoken = re.sub(rf"[`「]?(?<![A-Za-z0-9_]){code}(?![A-Za-z0-9_])[`」]?", said, spoken, flags=re.I)
    spoken = re.sub(r"[`「]?(?<![A-Za-z0-9_])(?:workbench_action|robot_control|permission_reply|presence_update|inventory)(?![A-Za-z0-9_])[`」]?\s*(?:工具)?",
                    "", spoken, flags=re.I)
    spoken = re.sub(r"[*#`]", "", spoken)
    return re.sub(r"\s+", " ", spoken).strip()


def split_speech_segments(text: str, enabled: bool = True) -> list[str]:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return []
    if not enabled or len(cleaned) <= 20:
        return [cleaned]
    parts = [p.strip() for p in re.split(r"(?<=[。！？!?；;\n])", cleaned) if p.strip()]
    if len(parts) == 1 and len(cleaned) > 30:
        parts = [p.strip() for p in re.split(r"(?<=[，,、：:])", cleaned) if p.strip()]
    segments = []
    buf = ""
    for part in parts:
        if not buf:
            buf = part
        elif len(buf) < 10 or (len(buf) + len(part) <= 22 and not re.search(r"[。！？!?]$", buf)):
            buf += part
        else:
            segments.append(buf)
            buf = part
    if buf:
        if segments and len(buf) < 5:
            segments[-1] += buf
        else:
            segments.append(buf)
    return segments or [cleaned]


def postprocess_wav(src_wav: Path, dst_wav: Path, settings: dict) -> None:
    if not shutil.which("ffmpeg"):
        if src_wav != dst_wav:
            shutil.copy2(src_wav, dst_wav)
        return
    filters = []
    if settings.get("loudnorm", True):
        lufs = float(settings.get("target_lufs", -13.5))
        filters.append(f"loudnorm=I={lufs:.1f}:TP=-1.0:LRA=7")
    gain = float(settings.get("gain_db", 0.0))
    if abs(gain) >= 0.05:
        filters.append(f"volume={gain:.1f}dB")
    if filters:
        filters.append("alimiter=limit=0.96:level=disabled")
    af = ",".join(filters) if filters else "anull"
    tmp_out = dst_wav.with_name(dst_wav.stem + "_norm.wav")
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src_wav),
            "-af", af,
            "-ac", "1", "-ar", "24000", "-sample_fmt", "s16",
            str(tmp_out),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 44:
        tmp_out.replace(dst_wav)
    else:
        tmp_out.unlink(missing_ok=True)
        if src_wav != dst_wav:
            shutil.copy2(src_wav, dst_wav)


class TtsSynthesizer:
    """Thread-safe TTS synthesizer with persistent fast Windows worker + optional Kokoro worker."""

    def __init__(self):
        self.lock = threading.Lock()
        self.worker = None
        self.win_worker = None
        self.win_workdir = None
        self.win_workdir_host = None
        self.win_voice_name = "Microsoft Zhiwei"
        self.req_seq = 0
        self.worker_info = {}
        self.last_fallback_warning = ""
        uid = os.getuid() if hasattr(os, "getuid") else "win"
        self.cache_dir = Path(tempfile.gettempdir()) / f"project_a_tts_cache_{uid}"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache_index: OrderedDict[str, Path] = OrderedDict()
        self.max_cache_items = 32

    def status(self) -> dict:
        settings = load_tts_settings()
        model = kokoro_model_status()
        win_ready = bool(self.win_worker and self.win_worker.poll() is None)
        kokoro_ready = bool(self.worker and self.worker.poll() is None)
        return {
            "settings": settings,
            "presets": MALE_SPEAKER_PRESETS,
            "kokoro": model,
            "windows_voice": self.win_voice_name,
            "worker_ready": win_ready if settings["engine"] == "windows" else kokoro_ready,
            "worker_info": dict(self.worker_info),
            "warning": self.last_fallback_warning,
        }

    def _start_windows_worker_locked(self) -> bool:
        if self.win_worker and self.win_worker.poll() is None:
            return True
        self._stop_windows_worker_locked()
        if not shutil.which("powershell.exe") or not shutil.which("wslpath"):
            return False
        uid = os.getuid() if hasattr(os, "getuid") else "win"
        self.win_workdir = Path(tempfile.gettempdir()) / f"project_a_win_tts_{uid}_{os.getpid()}"
        self.win_workdir.mkdir(parents=True, exist_ok=True)
        self.win_workdir_host = subprocess.check_output(
            ["wslpath", "-w", str(self.win_workdir)], text=True
        ).strip()
        encoded = base64.b64encode(WINDOWS_PERSISTENT_WORKER_SCRIPT.encode("utf-16-le")).decode("ascii")
        proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        line = proc.stdout.readline()
        if not line:
            proc.kill()
            proc.wait()
            return False
        event = json.loads(line)
        if event.get("phase") != "ready":
            proc.kill()
            proc.wait()
            return False
        self.win_worker = proc
        if event.get("voice"):
            self.win_voice_name = event["voice"]
        return True

    def _stop_windows_worker_locked(self) -> None:
        proc = self.win_worker
        self.win_worker = None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                proc.kill()
                proc.wait()
        if self.win_workdir and self.win_workdir.is_dir():
            shutil.rmtree(self.win_workdir, ignore_errors=True)
        self.win_workdir = None
        self.win_workdir_host = None

    def _start_worker_locked(self) -> bool:
        if self.worker and self.worker.poll() is None:
            return True
        self._stop_worker_locked()
        model = kokoro_model_status()
        if not model["installed"]:
            return False
        python = os.getenv("PROJECT_A_ASR_PYTHON", DEFAULT_ASR_PYTHON)
        worker_script = Path(__file__).with_name("jarvis_tts_worker.py")
        proc = subprocess.Popen(
            [python, "-u", str(worker_script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        line = proc.stdout.readline()
        if not line:
            err = proc.stderr.read(400) if proc.stderr else ""
            proc.kill()
            proc.wait()
            raise RuntimeError(f"Kokoro TTS worker 啟動失敗：{err.strip()}")
        event = json.loads(line)
        if event.get("phase") != "ready":
            proc.kill()
            proc.wait()
            raise RuntimeError(event.get("error", "Kokoro TTS 初始化失敗"))
        self.worker = proc
        self.worker_info = {k: v for k, v in event.items() if k != "phase"}
        return True

    def _stop_worker_locked(self) -> None:
        proc = self.worker
        self.worker = None
        self.worker_info = {}
        if proc and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=2)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    proc.kill()
                proc.wait()

    def warm_up(self) -> None:
        settings = load_tts_settings()
        with self.lock:
            try:
                if settings["engine"] == "windows":
                    self._stop_worker_locked()
                    self._start_windows_worker_locked()
                else:
                    self._start_worker_locked()
            except Exception as error:
                self.last_fallback_warning = str(error)

    def close(self) -> None:
        with self.lock:
            self._stop_worker_locked()
            self._stop_windows_worker_locked()

    def _cache_key(self, text: str, settings: dict) -> str:
        payload = json.dumps({"t": text, "s": settings}, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]

    def _synthesize_windows_oneshot(self, text: str, raw_wav: Path, settings: dict) -> None:
        win_path = subprocess.check_output(["wslpath", "-w", str(raw_wav)], text=True).strip()
        cmd = [
            "powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand",
            base64.b64encode(WINDOWS_WINRT_SPEAK_SCRIPT.encode("utf-16-le")).decode("ascii"),
        ]
        payload = json.dumps(
            {"text": text, "path": win_path, "speed": settings["speed"]},
            ensure_ascii=False,
        ).encode("utf-8")
        proc = subprocess.run(cmd, input=payload, capture_output=True, timeout=45, check=False)
        if proc.returncode != 0 or not raw_wav.is_file():
            detail = proc.stderr.decode("utf-8", errors="replace")[-300:]
            raise RuntimeError(f"Windows 語音合成失敗：{detail}")

    def _synthesize_windows(self, text: str, raw_wav: Path, settings: dict) -> None:
        if self._start_windows_worker_locked() and self.win_workdir and self.win_workdir_host:
            self.req_seq += 1
            fname = f"win_{self.req_seq}.wav"
            wsl_file = self.win_workdir / fname
            win_file = self.win_workdir_host.rstrip("\\") + "\\" + fname
            try:
                req = {"id": self.req_seq, "text": text, "path": win_file, "speed": settings["speed"]}
                self.win_worker.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
                self.win_worker.stdin.flush()
                resp_line = self.win_worker.stdout.readline()
                if resp_line:
                    resp = json.loads(resp_line)
                    if resp.get("ok") and wsl_file.is_file():
                        shutil.move(str(wsl_file), str(raw_wav))
                        return
                self._stop_windows_worker_locked()
            except Exception:
                self._stop_windows_worker_locked()
            finally:
                wsl_file.unlink(missing_ok=True)
        self._synthesize_windows_oneshot(text, raw_wav, settings)

    def synthesize_to_file(self, text: str, out_wav: Path, overrides: dict | None = None) -> dict:
        cleaned = re.sub(r"\s+", " ", str(text)).strip()
        if not cleaned or not re.search(r"[\w\u4e00-\u9fff]", cleaned):
            cleaned = "好。"
        base = load_tts_settings()
        settings = validate_tts_settings(overrides or {}, base)
        key = self._cache_key(cleaned, settings)

        with self.lock:
            cached = self.cache_index.get(key)
            if cached and cached.is_file():
                self.cache_index.move_to_end(key)
                shutil.copy2(cached, out_wav)
                return {"engine_used": settings["engine"], "cached": True, "settings": settings}

            with tempfile.TemporaryDirectory(prefix="jarvis-synth-") as tmpdir:
                raw_wav = Path(tmpdir) / "raw.wav"
                engine_used = settings["engine"]
                if settings["engine"] == "kokoro":
                    try:
                        if not self._start_worker_locked():
                            raise RuntimeError("Kokoro 模型未就緒，自動改用 Windows 語音")
                        self.req_seq += 1
                        req = {
                            "id": self.req_seq,
                            "text": cleaned,
                            "path": str(raw_wav),
                            "speaker_id": settings["speaker_id"],
                            "speed": settings["speed"],
                        }
                        self.worker.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
                        self.worker.stdin.flush()
                        resp_line = self.worker.stdout.readline()
                        if not resp_line:
                            self._stop_worker_locked()
                            raise RuntimeError("Kokoro worker 中斷，自動改用 Windows 語音")
                        resp = json.loads(resp_line)
                        if not resp.get("ok"):
                            raise RuntimeError(resp.get("error", "Kokoro 合成失敗"))
                        self.last_fallback_warning = ""
                    except Exception as error:
                        self.last_fallback_warning = str(error)
                        engine_used = "windows"
                        self._synthesize_windows(cleaned, raw_wav, settings)
                else:
                    self.last_fallback_warning = ""
                    self._synthesize_windows(cleaned, raw_wav, settings)

                postprocess_wav(raw_wav, out_wav, settings)
                cache_file = self.cache_dir / f"{key}.wav"
                try:
                    shutil.copy2(out_wav, cache_file)
                    self.cache_index[key] = cache_file
                    self.cache_index.move_to_end(key)
                    while len(self.cache_index) > self.max_cache_items:
                        _, oldest = self.cache_index.popitem(last=False)
                        oldest.unlink(missing_ok=True)
                except OSError:
                    pass
                return {"engine_used": engine_used, "cached": False, "settings": settings}

    def preview_wav_bytes(self, text: str, overrides: dict | None = None) -> bytes:
        sample = (text or "").strip() or DEFAULT_SAMPLE_TEXT
        if len(sample) > 300:
            raise ValueError("試聽文字請在 300 字以內")
        with tempfile.TemporaryDirectory(prefix="jarvis-preview-") as tmpdir:
            wav = Path(tmpdir) / "preview.wav"
            self.synthesize_to_file(sample, wav, overrides)
            return wav.read_bytes()
