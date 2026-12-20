"""Jarvis speech output: Microsoft online neural voice (edge), fast Windows voice, optional Kokoro,
all through the same loudness normalization so they play at the same level."""
import asyncio
import base64
from collections import OrderedDict, deque
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time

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
    # The user's choice (2026-12-19): Microsoft's online voice 曉臻 (zh-TW-HsiaoChenNeural). A
    # sentence that is not back within 3 s is spoken by the Windows female voice (Yating) instead.
    "engine": "edge",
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
$femaleName = ''
$maleVoice = $null
$femaleVoice = $null
$sapiMale = ''
$sapiFemale = ''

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
        $maleVoice = $voice
        $femaleVoice = $all | Where-Object { $_.DisplayName -match 'Yating' } | Select-Object -First 1
        if (-not $femaleVoice) { $femaleVoice = $all | Where-Object { $_.DisplayName -match 'Hanhan' } | Select-Object -First 1 }
        if (-not $femaleVoice) { $femaleVoice = $all | Where-Object { $_.Language -eq 'zh-TW' -and $_.Gender -eq 'Female' } | Select-Object -First 1 }
        if ($femaleVoice) { $femaleName = $femaleVoice.DisplayName }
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
    $sapiMale = $voiceName
    $f = @($chinese | Where-Object { $_.VoiceInfo.Name -match 'Yating' }) + @($chinese | Where-Object { $_.VoiceInfo.Name -match 'Hanhan' }) + @($chinese | Where-Object { $_.VoiceInfo.Gender -eq 'Female' })
    if ($f.Count) { $sapiFemale = $f[0].VoiceInfo.Name; $femaleName = $sapiFemale }
}

[Console]::Out.WriteLine((@{phase='ready'; voice=$voiceName; female_voice=$femaleName; backend=($(if ($useWinRt) {'winrt'} else {'sapi'}))} | ConvertTo-Json -Compress))
[Console]::Out.Flush()

try {
    while ($null -ne ($line = [Console]::In.ReadLine())) {
        if (-not $line.Trim()) { continue }
        try {
            $req = $line | ConvertFrom-Json
            $rate = [Math]::Max(0.5, [Math]::Min(2.5, [double]$req.speed))
            $wantFemale = ([string]$req.voice -eq 'female')
            $used = $voiceName
            if ($useWinRt) {
                if ($wantFemale -and $femaleVoice) { $synth.Voice = $femaleVoice; $used = $femaleName } else { $synth.Voice = $maleVoice }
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
                if ($wantFemale -and $sapiFemale) { $sapi.SelectVoice($sapiFemale); $used = $sapiFemale } else { $sapi.SelectVoice($sapiMale) }
                $sapiRate = [int][Math]::Round(($rate - 1.0) * 10.0)
                $sapi.Rate = [Math]::Max(-10, [Math]::Min(10, $sapiRate))
                $sapi.SetOutputToWaveFile([string]$req.path)
                $sapi.Speak([string]$req.text)
            }
            [Console]::Out.WriteLine((@{id=$req.id; ok=$true; voice=$used} | ConvertTo-Json -Compress))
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
        $voice = $null
        if ([string]$request.voice -eq 'female') {
            $voice = $all | Where-Object { $_.DisplayName -match 'Yating' } | Select-Object -First 1
            if (-not $voice) { $voice = $all | Where-Object { $_.DisplayName -match 'Hanhan' } | Select-Object -First 1 }
        }
        if (-not $voice) { $voice = $all | Where-Object { $_.DisplayName -match 'Zhiwei' } | Select-Object -First 1 }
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


_NATIVE_SEEN = {}


def native_linux() -> bool:
    """True on a plain Linux PC (no Windows interop): PROJECT_A_PLATFORM=native|wsl forces it,
    otherwise it is native exactly when powershell.exe is not on PATH. On WSL nothing changes."""
    forced = os.getenv("PROJECT_A_PLATFORM", "").strip().lower()
    if forced in ("native", "linux"):
        return True
    if forced == "wsl":
        return False
    key = (os.environ.get("PATH", ""), shutil.which)  # one PATH scan per process (38 ms on WSL)
    if key not in _NATIVE_SEEN:
        _NATIVE_SEEN[key] = shutil.which("powershell.exe") is None
    return _NATIVE_SEEN[key]


# No Windows voices on a native Linux PC: a sentence the online voice cannot deliver in time is
# spoken by the offline Kokoro voice instead (a female speaker for the female online voice 曉臻),
# else by espeak-ng. Kokoro v1.1: speakers 3-57 are Mandarin female (zf_*), 58-102 male (zm_*).
NATIVE_FEMALE_SPEAKER = 3
NATIVE_MALE_SPEAKER = 58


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


# ---- online neural voice (Edge read-aloud service via the edge-tts package) --------------------
# Only the sentence text, the voice name and the rate are sent; the service is unofficial and may
# stop working at any time, so every sentence has a Windows-voice fallback and a time budget.
# The user's choice (2026-12-19): 曉臻, a female voice, so Jarvis stands apart from the two male
# employees. At +0 % she is about 10 % slower than the Zhiwei pace the team is used to (default
# speed 1.25x), so the default speed maps to +10 %; every 0.05x step moves the rate by 4 %.
EDGE_VOICE_DEFAULT = "zh-TW-HsiaoChenNeural"
EDGE_RATE_AT_DEFAULT_SPEED = 10
# Windows Yating at the same speed setting is about 20 % faster than HsiaoChen at +0 %: a
# fallback sentence is slowed a little so the two female voices keep a similar pace.
FEMALE_FALLBACK_SPEED_FACTOR = 0.9
FEMALE_EDGE_VOICES = ("HsiaoChen", "HsiaoYu", "Xiaoxiao", "Xiaoyi", "HiuGaai", "HiuMaan")


def edge_voice() -> str:
    return os.getenv("PROJECT_A_TTS_EDGE_VOICE", "").strip() or EDGE_VOICE_DEFAULT


def edge_fallback_voice() -> str:
    """Which Windows voice speaks a sentence the online voice could not deliver in time: the
    female one (Yating, else Hanhan) for a female online voice, never Zhiwei then."""
    explicit = os.getenv("PROJECT_A_TTS_EDGE_FALLBACK", "").strip().lower()
    if explicit in ("female", "male"):
        return explicit
    return "female" if any(name in edge_voice() for name in FEMALE_EDGE_VOICES) else "male"


def edge_rate(speed: float) -> str:
    explicit = os.getenv("PROJECT_A_TTS_EDGE_RATE", "").strip()
    if re.fullmatch(r"[+-]\d{1,2}%", explicit):
        return explicit
    percent = EDGE_RATE_AT_DEFAULT_SPEED + round((float(speed) / DEFAULT_TTS_SETTINGS["speed"] - 1) * 100)
    percent = max(-50, min(50, percent))
    return f"{percent:+d}%"


def env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def edge_cache_dir() -> Path:
    explicit = os.getenv("PROJECT_A_TTS_CACHE_DIR", "").strip()
    base = Path(explicit).expanduser() if explicit else Path(
        os.getenv("XDG_CACHE_HOME", Path.home() / ".cache")) / "project_a" / "tts_edge"
    base.mkdir(parents=True, exist_ok=True)
    return base


def sentence_segments(text: str) -> list[str]:
    """Split at sentence ends only (no commas): one cache entry per sentence, and the first
    sentence can play while the next is still being fetched."""
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return []
    parts = [p.strip() for p in re.split(r"(?<=[。！？!?；;\n])", cleaned) if p.strip()]
    segments = []
    for part in parts:
        if segments and len(re.sub(r"[\W_]", "", part)) < 2:
            segments[-1] += part  # a stray 「。」 or 「嗎？」 tail joins the sentence before it
        else:
            segments.append(part)
    return segments or [cleaned]


def speech_segments(text: str, settings: dict) -> list[str]:
    if settings.get("engine") in ("edge", "kokoro"):
        return sentence_segments(text)
    return split_speech_segments(text, enabled=settings.get("split_clauses", True))


class EdgeFailure(RuntimeError):
    def __init__(self, reason: str, hard: bool = False):
        super().__init__(reason)
        self.hard = hard  # the network itself is unreachable (as opposed to a slow or empty answer)


def _edge_communicate(text: str, voice: str, rate: str):
    import edge_tts  # imported lazily: a missing package only disables this engine
    return edge_tts.Communicate(text, voice, rate=rate)


class EdgeEngine:
    """Hedged requests, a circuit breaker, and statistics for the online voice."""

    def __init__(self, communicate=None, clock=time.monotonic):
        self.communicate = communicate  # None: the real service, looked up at call time
        self.clock = clock
        self.lock = threading.Lock()
        self.fail_streak = 0
        self.open_until = 0.0
        self.open_reason = ""
        self.open_hard = False
        self.live = 0  # live sentences being fetched right now; pre-warm yields to them
        self.stats = dict(edge=0, cached=0, fallback=0, last=None)

    _installed = None

    @staticmethod
    def installed() -> bool:
        # find_spec does not import the package (importing aiohttp takes 1-3 s); checked once.
        if EdgeEngine._installed is None:
            import importlib.util
            try:
                EdgeEngine._installed = importlib.util.find_spec("edge_tts") is not None
            except (ImportError, ValueError):
                EdgeEngine._installed = False
        return EdgeEngine._installed

    def breaker_open(self) -> bool:
        return self.clock() < self.open_until

    def record(self, ok: bool, hard: bool = False, reason: str = "") -> None:
        with self.lock:
            if ok:
                self.fail_streak, self.open_until, self.open_reason = 0, 0.0, ""
                return
            self.fail_streak += 1
            # A dead network trips at once for 30 s; slow answers (common for this voice) only pause
            # live use for 8 s after two sentences in a row, while late answers are still collected.
            if hard or self.fail_streak >= 2:
                cooldown = (env_float("PROJECT_A_TTS_EDGE_COOLDOWN", 30.0) if hard
                            else env_float("PROJECT_A_TTS_EDGE_SLOW_COOLDOWN", 8.0))
                self.open_until = self.clock() + cooldown
                self.open_reason = reason
                self.open_hard = hard

    async def _one(self, text, voice, rate, got_audio):
        data = bytearray()
        async for chunk in (self.communicate or _edge_communicate)(text, voice, rate).stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                got_audio.set()
                data += chunk["data"]
        if not data:
            raise EdgeFailure("線上語音沒有傳回聲音")
        return bytes(data)

    async def _race(self, text, voice, rate, parallel, first_audio, total):
        loop = asyncio.get_running_loop()
        got_audio = asyncio.Event()
        tasks = [asyncio.ensure_future(self._one(text, voice, rate, got_audio)) for _ in range(parallel)]
        started, errors = loop.time(), []
        pending = set(tasks)
        try:
            while pending:
                budget = (total if got_audio.is_set() else first_audio) - (loop.time() - started)
                if budget <= 0:
                    break
                done, pending = await asyncio.wait(pending, timeout=min(budget, 0.05),
                                                   return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if task.exception() is None:
                        return task.result()  # the first request that delivered audio wins
                    errors.append(task.exception())
        finally:
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        if errors and len(errors) == len(tasks):
            hard = all(isinstance(e, OSError) for e in errors)  # aiohttp connect errors are OSErrors
            raise EdgeFailure(("連不上線上語音服務：" if hard else "線上語音失敗：")
                              + type(errors[0]).__name__, hard=hard)
        raise EdgeFailure(f"線上語音超過 {first_audio:.1f} 秒沒有聲音" if not got_audio.is_set()
                          else "線上語音傳到一半中斷")

    def fetch(self, text, voice, rate, *, parallel=2, first_audio=None, total=None) -> bytes:
        # Measured 2026-12-19 on a quiet machine, HsiaoChen: 24/24 answered, first audio median
        # 0.82 s, slowest 2.26 s; 3 s covers them all while a dead service still falls back fast.
        first_audio = first_audio if first_audio is not None else env_float("PROJECT_A_TTS_EDGE_TIMEOUT", 3.0)
        total = total if total is not None else max(first_audio, env_float("PROJECT_A_TTS_EDGE_TOTAL", 8.0))
        try:
            return asyncio.run(self._race(text, voice, rate, parallel, first_audio, total))
        except EdgeFailure:
            raise
        except Exception as error:  # anything unexpected is a failure of this engine, never of the caller
            raise EdgeFailure("線上語音錯誤：" + type(error).__name__, hard=isinstance(error, OSError)) from error


# ---- offline neural voice (Kokoro v1.1 through sherpa-onnx, in the ASR virtualenv) ---------------
# Threads for the live worker: measured 2026-12-19 on the 16-core demo PC (see the voice fork's
# report); the background pre-warm worker uses few threads at the lowest CPU priority.
KOKORO_LIVE_THREADS = 8
KOKORO_PREWARM_THREADS = 2


def kokoro_cache_dir() -> Path:
    explicit = os.getenv("PROJECT_A_TTS_KOKORO_CACHE_DIR", "").strip()
    if explicit:
        base = Path(explicit).expanduser()
    elif os.getenv("PROJECT_A_TTS_CACHE_DIR", "").strip():
        base = Path(os.environ["PROJECT_A_TTS_CACHE_DIR"]).expanduser() / "kokoro"
    else:
        base = Path(os.getenv("XDG_CACHE_HOME", Path.home() / ".cache")) / "project_a" / "tts_kokoro"
    base.mkdir(parents=True, exist_ok=True)
    return base


def kokoro_timeout(text: str) -> float:
    """Longest wait for one sentence before the Windows voice takes over (a warm short sentence
    takes about 1 s; this only catches a hung or badly starved worker)."""
    return env_float("PROJECT_A_TTS_KOKORO_TIMEOUT", 6.0) + 0.12 * len(text)


def measure_lufs(path: Path) -> float | None:
    if not shutil.which("ffmpeg"):
        return None
    proc = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128", "-f", "null", "-"],
                          capture_output=True, text=True, check=False)
    found = re.findall(r"I:\s+(-?\d+(?:\.\d+)?) LUFS", proc.stderr)
    return float(found[-1]) if found else None


KOKORO_CALIBRATION_TEXT = "好的，我現在去拿筆。筆已經拿到桌面了，還需要什麼嗎？"


class KokoroFailure(RuntimeError):
    pass


class KokoroWorker:
    """One persistent jarvis_tts_worker.py process. Requests are serialized by its own lock;
    stdout and stderr are read by threads so a reply can be awaited with a timeout and a chatty
    worker can never block on a full pipe."""

    def __init__(self, threads: int, nice: int = 0, name: str = "live", popen=subprocess.Popen):
        self.threads, self.nice, self.name, self.popen = threads, nice, name, popen
        self.lock = threading.Lock()
        self.proc = None
        self.info = {}
        self.seq = 0
        self.lines = None
        self.err_tail = deque(maxlen=30)

    def alive(self) -> bool:
        return bool(self.proc and self.proc.poll() is None)

    def _read(self, stream, sink):
        try:
            for line in iter(stream.readline, ""):
                sink(line)
        except (OSError, ValueError):
            pass
        finally:
            if sink is not self.err_tail.append:
                sink(None)  # end of stdout: the worker exited

    def start_locked(self, ready_timeout: float = 90.0) -> bool:
        if self.alive():
            return True
        self.stop_locked()
        model = kokoro_model_status()
        if not model["installed"]:
            return False
        python = os.getenv("PROJECT_A_ASR_PYTHON", DEFAULT_ASR_PYTHON)
        env = dict(os.environ, PROJECT_A_TTS_THREADS=str(self.threads), PROJECT_A_TTS_NICE=str(self.nice),
                   PYTHONUNBUFFERED="1")
        proc = self.popen(
            [python, "-u", str(Path(__file__).with_name("jarvis_tts_worker.py"))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", start_new_session=True, env=env,
        )
        lines = queue.Queue()
        self.err_tail.clear()
        threading.Thread(target=self._read, args=(proc.stdout, lines.put), daemon=True,
                         name=f"kokoro-{self.name}-out").start()
        threading.Thread(target=self._read, args=(proc.stderr, self.err_tail.append), daemon=True,
                         name=f"kokoro-{self.name}-err").start()
        try:
            line = lines.get(timeout=ready_timeout)
        except queue.Empty:
            line = None
        event = {}
        if line:
            try:
                event = json.loads(line)
            except ValueError:
                event = {}
        if event.get("phase") != "ready":
            self.proc = proc
            self.stop_locked()
            detail = event.get("error") or " ".join(x.strip() for x in list(self.err_tail)[-3:])
            raise KokoroFailure(f"Kokoro 語音啟動失敗：{detail[:200] or '沒有回應'}")
        self.proc, self.lines = proc, lines
        self.info = {k: v for k, v in event.items() if k != "phase"}
        return True

    def request(self, text: str, path: Path, speaker_id: int, speed: float, timeout: float,
                gain_db: float | None = None) -> dict:
        with self.lock:
            if not self.start_locked():
                raise KokoroFailure("Kokoro 模型未安裝")
            self.seq += 1
            req = dict(id=self.seq, text=text, path=str(path), speaker_id=speaker_id, speed=speed)
            if gain_db is not None:
                req["gain_db"] = round(gain_db, 2)
            try:
                self.proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
                self.proc.stdin.flush()
            except (OSError, ValueError):
                self.stop_locked()
                raise KokoroFailure("Kokoro 語音程式中斷")
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                try:
                    line = self.lines.get(timeout=max(0.01, left))
                except queue.Empty:
                    self.stop_locked()  # a hung or starved worker is restarted on the next sentence
                    raise KokoroFailure(f"Kokoro 超過 {timeout:.0f} 秒沒有完成")
                if line is None:
                    self.stop_locked()
                    raise KokoroFailure("Kokoro 語音程式中斷")
                try:
                    resp = json.loads(line)
                except ValueError:
                    continue
                if resp.get("id") != self.seq:
                    continue  # a late answer to an earlier request
                if not resp.get("ok"):
                    raise KokoroFailure(resp.get("error", "Kokoro 合成失敗"))
                return resp

    def stop_locked(self) -> None:
        proc, self.proc, self.info, self.lines = self.proc, None, {}, None
        if proc and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=2)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    proc.kill()
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass

    def stop(self) -> None:
        with self.lock:
            self.stop_locked()


def validate_tts_settings(raw: dict, base: dict | None = None) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("TTS 設定須為 JSON 物件")
    merged = dict(env_defaults() if base is None else base)
    for key in DEFAULT_TTS_SETTINGS:
        if key in raw and raw[key] is not None:
            merged[key] = raw[key]

    engine = str(merged["engine"]).strip().lower()
    if engine not in ("windows", "kokoro", "edge"):
        raise ValueError("語音引擎僅支援 edge、windows 或 kokoro")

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


def loudness_filters(settings: dict) -> str:
    filters = []
    if settings.get("loudnorm", True):
        lufs = float(settings.get("target_lufs", -13.5))
        filters.append(f"loudnorm=I={lufs:.1f}:TP=-1.0:LRA=7")
    gain = float(settings.get("gain_db", 0.0))
    if abs(gain) >= 0.05:
        filters.append(f"volume={gain:.1f}dB")
    if filters:
        filters.append("alimiter=limit=0.96:level=disabled")
    return ",".join(filters) if filters else "anull"


def trim_filters() -> str:
    """The online voice pads every sentence with ~0.2 s of silence before and ~0.75 s after
    (measured 2026-12-20), which is heard as a long stop between sentences. Keep 0.02 s / 0.12 s.
    PROJECT_A_TTS_TRIM=0: off."""
    if os.getenv("PROJECT_A_TTS_TRIM", "1").strip().lower() in ("0", "false", "no"):
        return ""
    edge = "silenceremove=start_periods=1:start_threshold=-45dB:start_silence={keep}"
    return ",".join([edge.format(keep="0.02"), "areverse", edge.format(keep="0.12"), "areverse"]) + ","


def render_audio(src: Path, dst_wav: Path, settings: dict) -> None:
    """Decode any audio (the online voice is MP3) to the same normalized 24 kHz WAV as the Windows path."""
    tmp_out = dst_wav.with_name(dst_wav.stem + f"_{os.getpid()}_{threading.get_ident()}.tmp.wav")
    proc = subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
         "-af", trim_filters() + loudness_filters(settings),
         "-ac", "1", "-ar", "24000", "-sample_fmt", "s16", str(tmp_out)],
        capture_output=True, text=True, check=False, timeout=30)
    if proc.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size <= 44:
        tmp_out.unlink(missing_ok=True)
        raise RuntimeError("線上語音解碼失敗：" + (proc.stderr or "")[-160:])
    tmp_out.replace(dst_wav)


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
        self.kokoro = KokoroWorker(int(env_float("PROJECT_A_TTS_THREADS", KOKORO_LIVE_THREADS)), name="live")
        self.kokoro_live = 0
        self.kokoro_down_until = 0.0
        self.kokoro_stats = dict(kokoro=0, cached=0, fallback=0, last=None)
        self.kokoro_dir = None
        self.gain_lock = threading.Lock()
        self.win_worker = None
        self.win_workdir = None
        self.win_workdir_host = None
        self.win_voice_name = "Microsoft Zhiwei"
        self.win_female_name = ""
        self.win_last_voice = ""
        self.req_seq = 0
        self.last_fallback_warning = ""
        uid = os.getuid() if hasattr(os, "getuid") else "win"
        self.cache_dir = Path(tempfile.gettempdir()) / f"project_a_tts_cache_{uid}"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache_index: OrderedDict[str, Path] = OrderedDict()
        self.max_cache_items = 32
        self.edge = EdgeEngine()
        self.edge_dir = None
        self.prewarm_state = dict(running=False, total=0, done=0, fetched=0, failed=0)
        self.prewarm_thread = None
        self.prewarm_stop = False
        self.backfill_items = []  # sentences that fell back: fetched later so the next time is instant
        self.backfill_lock = threading.Lock()
        self.backfill_thread = None

    @property
    def worker(self):
        return self.kokoro.proc

    @property
    def worker_info(self) -> dict:
        return self.kokoro.info

    def status(self) -> dict:
        settings = load_tts_settings()
        model = kokoro_model_status()
        win_ready = bool(self.win_worker and self.win_worker.poll() is None)
        kokoro_ready = bool(self.worker and self.worker.poll() is None)
        edge = self.edge
        return {
            "settings": settings,
            "presets": MALE_SPEAKER_PRESETS,
            "kokoro": model,
            "windows_voice": self.win_voice_name,
            "windows_female_voice": self.win_female_name,
            "windows_last_voice": self.win_last_voice,
            "edge": dict(voice=edge_voice(), rate=edge_rate(settings["speed"]), installed=edge.installed(),
                         fallback_voice=edge_fallback_voice(),
                         breaker_open=edge.breaker_open(), breaker_reason=edge.open_reason,
                         stats=dict(edge.stats), prewarm=dict(self.prewarm_state)),
            "kokoro_runtime": dict(threads=self.kokoro.threads, ready=kokoro_ready, stats=dict(self.kokoro_stats),
                                   prewarm=dict(self.prewarm_state)),
            "worker_ready": kokoro_ready if settings["engine"] == "kokoro" else win_ready,
            "worker_info": dict(self.worker_info),
            "warning": self.last_fallback_warning,
            "native_linux": native_linux(),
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
        try:
            event = json.loads(line)
        except ValueError:
            event = {}
        if not isinstance(event, dict) or event.get("phase") != "ready":
            proc.kill()
            proc.wait()
            return False
        self.win_worker = proc
        if event.get("voice"):
            self.win_voice_name = event["voice"]
        self.win_female_name = event.get("female_voice", "")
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
        with self.kokoro.lock:
            return self.kokoro.start_locked()

    def _stop_worker_locked(self) -> None:
        self.kokoro.stop()

    def warm_up(self) -> None:
        settings = load_tts_settings()
        native = native_linux()
        if native and settings["engine"] in ("windows", "edge"):
            def start_fallback():  # no Windows voice here: offline Kokoro is the warm fallback instead
                try:
                    self._start_worker_locked()
                except Exception as error:
                    self.last_fallback_warning = str(error)
            threading.Thread(target=start_fallback, daemon=True, name="kokoro-fallback-start").start()
        with self.lock:
            try:
                if native:
                    pass
                elif settings["engine"] in ("windows", "edge"):  # edge keeps Windows warm as its fallback
                    self._stop_worker_locked()
                    self._start_windows_worker_locked()
                else:  # kokoro, with the Windows voice warm as its fallback
                    self._start_windows_worker_locked()
            except Exception as error:
                self.last_fallback_warning = str(error)
        if settings["engine"] == "kokoro":
            try:
                if self._start_worker_locked():
                    self.kokoro_gain(settings)  # once per speaker, before the first live sentence
            except Exception as error:
                self.last_fallback_warning = str(error)
        if settings["engine"] in ("edge", "kokoro"):
            if settings["engine"] == "edge":
                try:  # import now (1-3 s), not inside the first live sentence's time budget
                    import edge_tts  # noqa: F401
                except Exception:
                    pass
            try:
                from project_a_llm.tts_phrases import fixed_sentences
                self.prewarm(fixed_sentences(), settings)
            except Exception as error:  # pre-warming is an optimisation only
                self.last_fallback_warning = "語音預載失敗：" + str(error)[:120]

    def close(self) -> None:
        self.prewarm_stop = True
        self._stop_worker_locked()
        with self.lock:
            self._stop_windows_worker_locked()

    def _cache_key(self, text: str, settings: dict) -> str:
        payload = json.dumps({"t": text, "s": settings}, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]

    def _synthesize_windows_oneshot(self, text: str, raw_wav: Path, settings: dict, voice: str = "male") -> None:
        win_path = subprocess.check_output(["wslpath", "-w", str(raw_wav)], text=True).strip()
        cmd = [
            "powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand",
            base64.b64encode(WINDOWS_WINRT_SPEAK_SCRIPT.encode("utf-16-le")).decode("ascii"),
        ]
        payload = json.dumps(
            {"text": text, "path": win_path, "speed": settings["speed"], "voice": voice},
            ensure_ascii=False,
        ).encode("utf-8")
        proc = subprocess.run(cmd, input=payload, capture_output=True, timeout=45, check=False)
        if proc.returncode != 0 or not raw_wav.is_file():
            detail = proc.stderr.decode("utf-8", errors="replace")[-300:]
            raise RuntimeError(f"Windows 語音合成失敗：{detail}")

    def _synthesize_native(self, text: str, raw_wav: Path, settings: dict, voice: str = "male") -> None:
        """The fallback voice on a native Linux PC: offline Kokoro, else espeak-ng."""
        errors = []
        if kokoro_model_status()["installed"] and time.monotonic() >= self.kokoro_down_until:
            default = NATIVE_FEMALE_SPEAKER if voice == "female" else NATIVE_MALE_SPEAKER
            speaker = int(env_float("PROJECT_A_TTS_NATIVE_SPEAKER", default))
            try:
                self.kokoro.request(text, raw_wav, speaker, settings["speed"], kokoro_timeout(text))
                if raw_wav.is_file():
                    self.win_last_voice = f"Kokoro #{speaker}"
                    return
                errors.append("Kokoro 沒有輸出")
            except Exception as error:
                errors.append(str(error)[:120])
                self.kokoro_down_until = time.monotonic() + env_float("PROJECT_A_TTS_KOKORO_COOLDOWN", 20.0)
        espeak = shutil.which("espeak-ng")
        if espeak:
            wpm = max(80, min(400, int(175 * float(settings.get("speed", 1.0)))))
            proc = subprocess.run([espeak, "-v", "cmn", "-s", str(wpm), "-w", str(raw_wav), text],
                                  capture_output=True, timeout=30, check=False)
            if proc.returncode == 0 and raw_wav.is_file() and raw_wav.stat().st_size > 44:
                self.win_last_voice = "espeak-ng"
                return
            errors.append("espeak-ng 失敗")
        raise RuntimeError("沒有可用的離線語音：" + ("；".join(errors) or
                           "請安裝 Kokoro 模型（scripts/setup_jarvis_voice.py）或 espeak-ng"))

    def _synthesize_windows(self, text: str, raw_wav: Path, settings: dict, voice: str = "male") -> None:
        if native_linux():
            return self._synthesize_native(text, raw_wav, settings, voice)
        if self._start_windows_worker_locked() and self.win_workdir and self.win_workdir_host:
            self.req_seq += 1
            fname = f"win_{self.req_seq}.wav"
            wsl_file = self.win_workdir / fname
            win_file = self.win_workdir_host.rstrip("\\") + "\\" + fname
            try:
                req = {"id": self.req_seq, "text": text, "path": win_file, "speed": settings["speed"], "voice": voice}
                self.win_worker.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
                self.win_worker.stdin.flush()
                resp_line = self.win_worker.stdout.readline()
                if resp_line:
                    resp = json.loads(resp_line)
                    if resp.get("ok") and wsl_file.is_file():
                        shutil.move(str(wsl_file), str(raw_wav))
                        self.win_last_voice = resp.get("voice", "")
                        return
                self._stop_windows_worker_locked()
            except Exception:
                self._stop_windows_worker_locked()
            finally:
                wsl_file.unlink(missing_ok=True)
        self._synthesize_windows_oneshot(text, raw_wav, settings, voice)

    # ---- online voice: disk cache, hedged fetch, Windows fallback ---------------------------------
    def _edge_paths(self, text: str, voice: str, rate: str, settings: dict) -> tuple[Path, Path]:
        if self.edge_dir is None:
            self.edge_dir = edge_cache_dir()
        audio_key = hashlib.sha256(f"{text}\x00{voice}\x00{rate}".encode("utf-8")).hexdigest()[:32]
        level = f"{settings['loudnorm']}|{settings['target_lufs']}|{settings['gain_db']}"
        if trim_filters():
            level += "|trim1"  # sentences rendered before the silence trim are rendered again from the MP3
        wav_key = hashlib.sha256(f"{audio_key}|{level}".encode("utf-8")).hexdigest()[:32]
        return self.edge_dir / f"{audio_key}.mp3", self.edge_dir / f"{wav_key}.wav"

    def _edge_store(self, data: bytes, mp3: Path, wav: Path, settings: dict) -> None:
        tmp = mp3.with_name(mp3.stem + f"_{os.getpid()}_{threading.get_ident()}.tmp")
        tmp.write_bytes(data)
        tmp.replace(mp3)  # atomic: pre-warm and live speech may write the same sentence
        render_audio(mp3, wav, settings)

    def _synthesize_edge(self, text: str, out_wav: Path, settings: dict) -> dict:
        voice, rate = edge_voice(), edge_rate(settings["speed"])
        started = time.monotonic()
        reason = ""
        try:
            mp3, wav = self._edge_paths(text, voice, rate, settings)
            if wav.is_file():
                shutil.copy2(wav, out_wav)
                self.edge.stats["cached"] += 1
                self.edge.stats["last"] = dict(engine="edge", cached=True, ms=0, text=text[:30])
                return {"engine_used": "edge", "cached": True, "settings": settings}
            if not mp3.is_file():
                if not self.edge.installed():
                    raise EdgeFailure("沒有安裝 edge-tts")
                if self.edge.breaker_open():
                    raise EdgeFailure("線上語音暫停使用：" + (self.edge.open_reason or "剛才連續失敗"))
                self.edge.live += 1
                try:
                    data = self.edge.fetch(text, voice, rate)
                except EdgeFailure as error:
                    self.edge.record(False, error.hard, str(error))
                    raise
                finally:
                    self.edge.live -= 1
                self.edge.record(True)
                self._edge_store(data, mp3, wav, settings)
            else:
                render_audio(mp3, wav, settings)  # cached audio, new loudness settings
            shutil.copy2(wav, out_wav)
            ms = round((time.monotonic() - started) * 1000)
            self.edge.stats["edge"] += 1
            self.edge.stats["last"] = dict(engine="edge", cached=False, ms=ms, text=text[:30])
            return {"engine_used": "edge", "cached": False, "ms": ms, "settings": settings}
        except Exception as error:  # never block or fail the reply: this sentence uses the Windows voice
            reason = str(error)[:160]
        with self.lock, tempfile.TemporaryDirectory(prefix="jarvis-synth-") as tmpdir:
            raw_wav = Path(tmpdir) / "raw.wav"
            fallback = edge_fallback_voice()
            pace = dict(settings, speed=round(settings["speed"] * env_float(
                "PROJECT_A_TTS_FEMALE_FALLBACK_SPEED", FEMALE_FALLBACK_SPEED_FACTOR), 3)) if fallback == "female" else settings
            self._synthesize_windows(text, raw_wav, pace, voice=fallback)
            postprocess_wav(raw_wav, out_wav, settings)
        ms = round((time.monotonic() - started) * 1000)
        self.edge.stats["fallback"] += 1
        self.edge.stats["last"] = dict(engine="windows", fallback=True, ms=ms, reason=reason, text=text[:30])
        self.last_fallback_warning = reason
        self.backfill(text, settings)
        return {"engine_used": "windows", "fallback": True, "reason": reason, "ms": ms, "settings": settings}

    def _kokoro_path(self, text: str, settings: dict) -> Path:
        if self.kokoro_dir is None:
            self.kokoro_dir = kokoro_cache_dir()
        model = kokoro_model_status()
        key = "\x00".join([text, str(model.get("variant")), str(model.get("weights")), str(settings["speaker_id"]),
                           f"{settings['speed']:.3f}", f"{settings['loudnorm']}|{settings['target_lufs']}|{settings['gain_db']}"])
        return self.kokoro_dir / (hashlib.sha256(key.encode("utf-8")).hexdigest()[:32] + ".wav")

    def _gain_key(self, settings: dict) -> str:
        model = kokoro_model_status()
        return "|".join([str(model.get("variant")), str(model.get("weights")), str(settings["speaker_id"]),
                         f"{settings['speed']:.3f}", f"{settings['loudnorm']}", f"{settings['target_lufs']}",
                         f"{settings['gain_db']}"])

    def kokoro_gain(self, settings: dict, worker: KokoroWorker | None = None, calibrate: bool = True) -> float | None:
        """Gain (dB) that brings this speaker to the level our ffmpeg loudness filter produces, so
        Kokoro sentences skip that filter yet match Windows/online sentences. Measured once per
        speaker/speed/loudness setting and kept on disk."""
        if self.kokoro_dir is None:
            self.kokoro_dir = kokoro_cache_dir()
        store = self.kokoro_dir / "gains.json"
        key = self._gain_key(settings)

        def read():
            try:
                return json.loads(store.read_text(encoding="utf-8")) if store.is_file() else {}
            except (OSError, ValueError):
                return {}
        if key in read() or not calibrate:  # never wait for a calibration in progress
            return read().get(key)
        with self.gain_lock:
            gains = read()
            if key in gains:
                return gains[key]
            with tempfile.TemporaryDirectory(prefix="jarvis-gain-") as tmpdir:
                raw, done = Path(tmpdir) / "raw.wav", Path(tmpdir) / "done.wav"
                (worker or self.kokoro).request(KOKORO_CALIBRATION_TEXT, raw, settings["speaker_id"],
                                                settings["speed"], 60.0)
                postprocess_wav(raw, done, settings)
                before, after = measure_lufs(raw), measure_lufs(done)
            if before is None or after is None:
                return None
            gains[key] = round(after - before, 2)
            tmp = store.with_name(f"gains_{os.getpid()}.tmp")
            tmp.write_text(json.dumps(gains, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(store)
            return gains[key]

    def _kokoro_render(self, worker: KokoroWorker, text: str, path: Path, settings: dict, timeout: float) -> dict:
        """Synthesize one sentence with ``worker`` into the disk cache (atomic, at the common level)."""
        gain = self.kokoro_gain(settings, calibrate=False)
        with tempfile.TemporaryDirectory(prefix="jarvis-kokoro-") as tmpdir:
            raw, done = Path(tmpdir) / "raw.wav", Path(tmpdir) / "done.wav"
            resp = worker.request(text, raw, settings["speaker_id"], settings["speed"], timeout, gain_db=gain)
            if gain is None:  # not calibrated yet: the ffmpeg filter as for the other voices
                postprocess_wav(raw, done, settings)
            else:
                done = raw
            tmp = path.with_name(path.stem + f"_{os.getpid()}_{threading.get_ident()}.tmp")
            shutil.copy2(done, tmp)
            tmp.replace(path)  # live speech and pre-warm may write the same sentence
        return resp

    def _synthesize_kokoro(self, text: str, out_wav: Path, settings: dict) -> dict:
        started = time.monotonic()
        stats = self.kokoro_stats
        try:
            path = self._kokoro_path(text, settings)
            if path.is_file():
                shutil.copy2(path, out_wav)
                stats["cached"] += 1
                stats["last"] = dict(engine="kokoro", cached=True, ms=0, text=text[:30])
                return {"engine_used": "kokoro", "cached": True, "settings": settings}
            if time.monotonic() < self.kokoro_down_until:
                raise KokoroFailure("Kokoro 剛才失敗，暫時改用 Windows 語音")
            self.kokoro_live += 1
            try:
                resp = self._kokoro_render(self.kokoro, text, path, settings, kokoro_timeout(text))
            finally:
                self.kokoro_live -= 1
            shutil.copy2(path, out_wav)
            ms = round((time.monotonic() - started) * 1000)
            stats["kokoro"] += 1
            stats["last"] = dict(engine="kokoro", cached=False, ms=ms, synth_ms=resp.get("synth_ms"), text=text[:30])
            self.last_fallback_warning = ""
            return {"engine_used": "kokoro", "cached": False, "ms": ms, "settings": settings}
        except Exception as error:  # never fail the reply: this sentence uses the Windows voice
            reason = str(error)[:160]
            if not isinstance(error, KokoroFailure) or "剛才失敗" not in reason:
                self.kokoro_down_until = time.monotonic() + env_float("PROJECT_A_TTS_KOKORO_COOLDOWN", 20.0)
        with self.lock, tempfile.TemporaryDirectory(prefix="jarvis-synth-") as tmpdir:
            raw_wav = Path(tmpdir) / "raw.wav"
            self._synthesize_windows(text, raw_wav, settings,
                                     voice="male" if settings["speaker_id"] >= 58 else "female")
            postprocess_wav(raw_wav, out_wav, settings)
        ms = round((time.monotonic() - started) * 1000)
        stats["fallback"] += 1
        stats["last"] = dict(engine="windows", fallback=True, ms=ms, reason=reason, text=text[:30])
        self.last_fallback_warning = reason
        return {"engine_used": "windows", "fallback": True, "reason": reason, "ms": ms, "settings": settings}

    def _prewarm_kokoro(self, sentences, settings: dict) -> None:
        if not kokoro_model_status()["installed"]:
            return
        todo = []
        for sentence in dict.fromkeys(s for text in sentences for s in sentence_segments(clean_spoken_text(text))):
            path = self._kokoro_path(sentence, settings)
            if not path.is_file():
                todo.append((sentence, path))
        state = self.prewarm_state
        state.update(running=bool(todo), total=len(todo), done=0, fetched=0, failed=0, engine="kokoro")
        if not todo:
            return
        self.prewarm_stop = False

        def run():
            # A second, low-priority worker: live sentences never wait behind the pre-warm, and
            # speech recognition gets the CPU first while the user is talking.
            worker = KokoroWorker(int(env_float("PROJECT_A_TTS_PREWARM_THREADS", KOKORO_PREWARM_THREADS)),
                                  nice=int(env_float("PROJECT_A_TTS_PREWARM_NICE", 19)), name="prewarm")
            try:
                for sentence, path in todo:
                    if self.prewarm_stop:
                        break
                    for attempt in range(2):
                        while self.kokoro_live > 0 and not self.prewarm_stop:
                            time.sleep(0.2)  # a live sentence is being made: give it the CPU
                        try:
                            if not path.is_file():
                                self._kokoro_render(worker, sentence, path, settings, 60.0)
                                state["fetched"] += 1
                            break
                        except Exception:
                            time.sleep(1.0)
                    else:
                        state["failed"] += 1
                    state["done"] += 1
                    time.sleep(env_float("PROJECT_A_TTS_PREWARM_GAP", 0.2))
            finally:
                worker.stop()
                state["running"] = False

        self.prewarm_thread = threading.Thread(target=run, daemon=True, name="tts-prewarm-kokoro")
        self.prewarm_thread.start()

    def backfill(self, text: str, settings: dict) -> None:
        """Fetch a sentence that just fell back, without a deadline, so it is cached for next time."""
        if not self.edge.installed():
            return
        with self.backfill_lock:
            if text in (item[0] for item in self.backfill_items) or len(self.backfill_items) > 50:
                return
            self.backfill_items.append((text, settings))
            if self.backfill_thread and self.backfill_thread.is_alive():
                return

            def run():
                while True:
                    with self.backfill_lock:
                        if not self.backfill_items:
                            return
                        sentence, conf = self.backfill_items[0]
                    voice, rate = edge_voice(), edge_rate(conf["speed"])
                    mp3, wav = self._edge_paths(sentence, voice, rate, conf)
                    for attempt in range(3):
                        waited = time.monotonic()
                        while (self.edge.live > 0 or (self.edge.breaker_open() and self.edge.open_hard)) \
                                and time.monotonic() - waited < 120:
                            time.sleep(0.3)
                        try:
                            if not wav.is_file():
                                data = self.edge.fetch(sentence, voice, rate, parallel=1, first_audio=12.0, total=20.0)
                                self._edge_store(data, mp3, wav, conf)
                            self.edge.stats["backfilled"] = self.edge.stats.get("backfilled", 0) + 1
                            break
                        except Exception:
                            time.sleep(1.0 + attempt)
                    with self.backfill_lock:
                        self.backfill_items.pop(0)

            self.backfill_thread = threading.Thread(target=run, daemon=True, name="tts-backfill")
            self.backfill_thread.start()

    def prewarm(self, sentences, settings: dict | None = None) -> None:
        """Fetch fixed sentences into the disk cache in the background (2 at a time, retried quietly,
        pausing while Jarvis is fetching a live sentence). Never blocks the caller."""
        if self.prewarm_thread and self.prewarm_thread.is_alive():
            return
        settings = settings or load_tts_settings()
        if settings["engine"] == "kokoro":
            self._prewarm_kokoro(sentences, settings)
            return
        if settings["engine"] != "edge" or not self.edge.installed():
            return
        voice, rate = edge_voice(), edge_rate(settings["speed"])
        todo = []
        for sentence in dict.fromkeys(s for text in sentences for s in sentence_segments(clean_spoken_text(text))):
            mp3, wav = self._edge_paths(sentence, voice, rate, settings)
            if not wav.is_file():
                todo.append((sentence, mp3, wav))
        state = self.prewarm_state
        state.update(running=bool(todo), total=len(todo), done=0, fetched=0, failed=0)
        if not todo:
            return

        def work(queue_lock, items):
            while True:
                with queue_lock:
                    if not items:
                        return
                    sentence, mp3, wav = items.pop(0)
                for attempt in range(3):
                    while self.edge.live > 0 or (self.edge.breaker_open() and self.edge.open_hard):
                        time.sleep(0.3)  # live speech first; a dead network is not hammered
                    try:
                        if not mp3.is_file():
                            data = self.edge.fetch(sentence, voice, rate, parallel=1, first_audio=8.0, total=15.0)
                            self._edge_store(data, mp3, wav, settings)
                            state["fetched"] += 1
                        else:
                            render_audio(mp3, wav, settings)
                        break
                    except Exception:
                        time.sleep(1.5 * (attempt + 1))
                else:
                    state["failed"] += 1
                state["done"] += 1
                time.sleep(env_float("PROJECT_A_TTS_PREWARM_GAP", 0.2))

        def run():
            lock, items = threading.Lock(), list(todo)
            workers = [threading.Thread(target=work, args=(lock, items), daemon=True)
                       for _ in range(int(env_float("PROJECT_A_TTS_PREWARM_PARALLEL", 2)))]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
            state["running"] = False

        self.prewarm_thread = threading.Thread(target=run, daemon=True, name="tts-prewarm")
        self.prewarm_thread.start()

    def synthesize_to_file(self, text: str, out_wav: Path, overrides: dict | None = None) -> dict:
        cleaned = re.sub(r"\s+", " ", str(text)).strip()
        if not cleaned or not re.search(r"[\w\u4e00-\u9fff]", cleaned):
            cleaned = "好。"
        base = load_tts_settings()
        settings = validate_tts_settings(overrides or {}, base)
        if settings["engine"] == "edge":
            return self._synthesize_edge(cleaned, out_wav, settings)
        if settings["engine"] == "kokoro":
            return self._synthesize_kokoro(cleaned, out_wav, settings)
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
