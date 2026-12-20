"""List, resolve, and pre-test the audio inputs used by the Jarvis capture subprocess."""
import array
import base64
import io
import math
import os
import shutil
import subprocess
import threading
import time
import wave
from pathlib import Path

from project_a_llm.voice_detect_launch import live_paths, windows_inputs


_NATIVE_SEEN = {}


def native_linux():
    """True on a plain Linux PC (no Windows interop): PROJECT_A_PLATFORM=native|wsl forces it,
    otherwise it is native exactly when powershell.exe is not on PATH. On WSL nothing changes."""
    forced = os.getenv('PROJECT_A_PLATFORM', '').strip().lower()
    if forced in ('native', 'linux'):
        return True
    if forced == 'wsl':
        return False
    key = (os.environ.get('PATH', ''), shutil.which)  # one PATH scan per process (38 ms on WSL)
    if key not in _NATIVE_SEEN:
        _NATIVE_SEEN[key] = shutil.which('powershell.exe') is None
    return _NATIVE_SEEN[key]


def default_source_name():
    """The capture device used when none is chosen: WSLg's RDPSource on WSL, the system default
    (PulseAudio or PipeWire) on a native Linux PC."""
    return '@DEFAULT_SOURCE@' if native_linux() else 'RDPSource'


def configured_source():
    """PROJECT_A_VOICE_SOURCE, else the platform default. A WSL-era "RDPSource" left in the
    environment (scripts/dev_env.sh sets it) on a native PC without that device means the default."""
    source = os.getenv('PROJECT_A_VOICE_SOURCE', default_source_name())
    if source == 'RDPSource' and native_linux():
        try:
            if 'RDPSource' not in pulse_inputs():
                return '@DEFAULT_SOURCE@'
        except (OSError, subprocess.SubprocessError):
            return '@DEFAULT_SOURCE@'
    return source


def pulse_inputs():
    result = subprocess.check_output(['pactl', 'list', 'short', 'sources'], encoding='utf-8', timeout=5)
    return [line.split('\t')[1] for line in result.splitlines() if '\t' in line]


def microphone_options():
    pulse, windows, warnings = [], [], []
    native = native_linux()
    try:
        pulse = [dict(id='pulse:' + name, label=('Linux · ' if native else 'WSL · ') + name)
                 for name in pulse_inputs() if not name.endswith('.monitor')]
    except (OSError, subprocess.SubprocessError):
        warnings.append('無法列出 Linux 音訊輸入（pactl）' if native else '無法列出 WSL 音訊輸入')
    try:
        if native:  # no Windows on this PC: only PulseAudio/PipeWire inputs
            raise LookupError
        windows = [dict(id='wasapi:' + str(device['id']), label='Windows · ' + device['name'])
                   for device in windows_inputs()]
    except LookupError:
        pass
    except (OSError, ValueError):
        warnings.append('Windows 裝置清單不可用，請確認 voice-detect 環境')
    source = configured_source()
    return dict(devices=[dict(id='', label='目前預設 · ' + source + '（推薦）'), *pulse, *windows], warnings=warnings)


TESTWAV_PACER = r'''
# Test-WAV pacer, paced by the wall clock like the test runners that schedule the lines. ffmpeg -re
# was paced by WSL's monotonic clock instead, which ran 6.4 % slow after the 2026-12-19 reboot
# (Windows steps the wall clock forward ~2 s every ~30 s), so the test audio fell ever further
# behind the runner. After a clock step the pacer catches up at once (no words lost); only after a
# real stall of more than 4 s is old audio dropped, as a live microphone would.
import os, struct, subprocess, sys, time
from array import array
wav, delay = sys.argv[1], float(sys.argv[2])
out, CHUNK, t0 = sys.stdout.buffer, 3200, time.time()
lead, n, done = int(delay * 10), 0, False


def pcm_wav(path):
    """(file positioned at the samples, decimation factor) for a 16-bit mono PCM WAV at a multiple of
    16 kHz, else None. Read directly, such a file may still be growing (a test runner appending to
    it): the pacer then waits for more data instead of taking the current end for the end of input."""
    try:
        f = open(path, "rb")
        if f.read(4) != b"RIFF" or f.read(8)[4:] != b"WAVE":
            return None
        fmt = None
        while True:
            head = f.read(8)
            if len(head) < 8:
                return None
            size = struct.unpack("<I", head[4:])[0]
            if head[:4] == b"fmt ":
                fmt = struct.unpack("<HHIIHH", f.read(size)[:16])
            elif head[:4] == b"data":
                break
            else:
                f.seek(size + (size & 1), 1)
        if not fmt or fmt[0] != 1 or fmt[1] != 1 or fmt[5] != 16 or fmt[2] % 16000:
            return None
        return f, fmt[2] // 16000
    except (OSError, struct.error):
        return None


direct = pcm_wav(wav)
if direct:
    f, k = direct
    last_size, grew_at, buf = os.fstat(f.fileno()).st_size, None, b""

    def read_raw(need):
        global grew_at, buf, last_size
        give_up = time.time() + 0.05  # a little slack for the writer, then keep pace
        while len(buf) < need:
            more = f.read(need - len(buf))
            if more:
                buf += more
                continue
            size = os.fstat(f.fileno()).st_size
            if size != last_size:  # someone is appending to the file
                last_size, grew_at = size, time.time()
                continue
            if grew_at is None or time.time() - grew_at > 3.0 or time.time() > give_up:
                break  # a finished file / the writer stopped / late: send what there is, keep pace
            time.sleep(0.01)
        take, buf = buf[:need], buf[need:]
        return take

    def source():
        global done
        if n < lead or done:
            return b"\0" * CHUNK
        raw = read_raw(CHUNK * k)
        if not raw and (grew_at is None or time.time() - grew_at > 3.0):
            done = True
        samples = array("h")
        samples.frombytes(raw[:len(raw) // 2 * 2])
        if k > 1:  # 48 kHz -> 16 kHz: average each group (a simple low-pass before decimating)
            samples = array("h", (sum(samples[i:i + k]) // k for i in range(0, len(samples) - k + 1, k)))
        b = samples.tobytes()
        return b + b"\0" * (CHUNK - len(b)) if len(b) < CHUNK else b[:CHUNK]
else:
    dec = subprocess.Popen(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", wav, "-f", "s16le", "-ac", "1",
                            "-ar", "16000", "-"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)

    def source():
        global done
        if n < lead or done:
            return b"\0" * CHUNK
        b = dec.stdout.read(CHUNK)
        if len(b) < CHUNK:
            done = len(b) == 0 or done
            b += b"\0" * (CHUNK - len(b))
        return b
while True:
    while (time.time() - t0) / 0.1 - n > 40:   # stalled for more than 4 s: drop the old audio
        source(); n += 1
    wait = t0 + n * 0.1 - time.time()
    if wait > 0:
        time.sleep(wait)
    try:
        out.write(source()); out.flush()
    except BrokenPipeError:
        break
    n += 1
'''


def capture_input(source_id):
    """Return the Pulse source, display label and optional Windows capture command."""
    if source_id == '':
        source = configured_source()
        return source, source, None
    if not isinstance(source_id, str):
        raise ValueError('無效的 Jarvis 麥克風')
    scheme, _, identifier = source_id.partition(':')
    if scheme == 'testwav' and os.getenv('PROJECT_A_VOICE_TEST') == '1':
        # Regression hook (off unless the env flag is set): a recorded clip stands in for the
        # microphone, paced in real time and followed by silence.
        if not Path(identifier).is_file():
            raise ValueError('測試音檔不存在')
        return '', 'test-wav', ['python3', '-c', TESTWAV_PACER, identifier,
                                os.getenv('PROJECT_A_VOICE_TEST_DELAY', '1.5')]
    if scheme == 'pulse':
        if identifier not in pulse_inputs() or identifier.endswith('.monitor'):
            raise ValueError('所選 Linux 麥克風已離線，請重新掃描' if native_linux() else '所選 WSL 麥克風已離線，請重新掃描')
        return identifier, identifier, None
    if scheme == 'wasapi' and native_linux():
        raise ValueError('這台電腦沒有 Windows，請改選 Linux 麥克風或目前預設')
    if scheme != 'wasapi' or not identifier.isascii() or not identifier.isdecimal() or len(identifier) > 6:
        raise ValueError('無效的 Jarvis 麥克風')
    device = next((device for device in windows_inputs() if str(device['id']) == identifier), None)
    if device is None:
        raise ValueError('所選 Windows 麥克風已離線，請重新掃描')
    root, _ = live_paths()
    script = Path(__file__).with_name('jarvis_wasapi.py').resolve()
    windows_script = subprocess.check_output(['wslpath', '-w', str(script)], encoding='utf-8').strip()
    python = root / '.venv-audio/Scripts/python.exe'
    return '', 'Windows · ' + device['name'], [str(python), '-X', 'utf8', '-u', windows_script, identifier]


def test_microphone(source_id='', duration_sec=3.0):
    """Record a short 16 kHz mono sample from the selected microphone and return diagnostics + WAV playback."""
    duration_sec = max(1.0, min(5.0, float(duration_sec)))
    source, label, cmd = capture_input(source_id)
    cmd = cmd or [
        'parec', '--raw', '--latency-msec=100', '--format=s16le', '--channels=1', '--rate=16000', '--device', source
    ]
    target_bytes = int(16000 * 2 * duration_sec)
    t0 = time.monotonic()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    chunks = []
    total_bytes = 0
    first_chunk_sec = None
    done_evt = threading.Event()

    def _reader():
        nonlocal total_bytes, first_chunk_sec
        try:
            while total_bytes < target_bytes:
                piece = proc.stdout.read(min(3200, target_bytes - total_bytes))
                if not piece:
                    break
                if first_chunk_sec is None:
                    first_chunk_sec = round(time.monotonic() - t0, 2)
                chunks.append(piece)
                total_bytes += len(piece)
        finally:
            done_evt.set()

    threading.Thread(target=_reader, daemon=True).start()
    # Allow up to 8s cold start (Windows WASAPI over WSL) + recording duration
    done_evt.wait(timeout=8.0 + duration_sec)
    proc.terminate()
    stderr_txt = ''
    try:
        _, err = proc.communicate(timeout=2)
        stderr_txt = (err or b'').decode('utf-8', errors='replace').strip()
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()

    raw = b''.join(chunks)
    even_raw = raw[: len(raw) // 2 * 2]
    if len(even_raw) < 1600:
        return {
            'ok': False,
            'verdict': 'no_stream',
            'microphone': source_id,
            'label': label,
            'recorded_sec': 0.0,
            'first_chunk_sec': first_chunk_sec,
            'rms': 0.0,
            'peak': 0.0,
            'rms_dbfs': -80.0,
            'peak_dbfs': -80.0,
            'message': f'❌ 無法從「{label}」取得音訊串流' + (f'（{stderr_txt[:120]}）' if stderr_txt else '，請改選「目前預設 · ' + default_source_name() + '（推薦）」或檢查裝置是否被獨佔。'),
            'audio_wav_b64': '',
        }

    pcm = array.array('h')
    pcm.frombytes(even_raw)
    if os.sys.byteorder != 'little':
        pcm.byteswap()
    n = len(pcm)
    sum_sq = 0.0
    max_abs = 0
    for s in pcm:
        a = abs(s)
        if a > max_abs:
            max_abs = a
        sum_sq += (s / 32768.0) ** 2
    rms = math.sqrt(sum_sq / n)
    peak = max_abs / 32768.0
    rms_dbfs = round(max(-80.0, 20.0 * math.log10(max(rms, 1e-4))), 1)
    peak_dbfs = round(max(-80.0, 20.0 * math.log10(max(peak, 1e-4))), 1)
    rec_sec = round(n / 16000.0, 2)

    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(even_raw)
    wav_b64 = base64.b64encode(buf.getvalue()).decode('ascii')

    if peak < 0.0001:
        verdict = 'silent'
        ok = False
        msg = f'❌ 偵測到「{label}」全為 0 靜音（無任何聲音訊號）！此裝置可能已靜音或為虛擬空裝置，請改選「目前預設 · ' + default_source_name() + '（推薦）」再測一次。'
    elif peak < 0.006:
        verdict = 'quiet'
        ok = True
        msg = f'⚠️ 「{label}」有收音但音量偏小（最大峰值 {peak_dbfs} dBFS · 平均 {rms_dbfs} dBFS）。請點下方播放確認是否聽得到你的聲音，或調高系統麥克風音量。'
    else:
        verdict = 'ok'
        ok = True
        msg = f'✅ 「{label}」收音正常！（最大峰值 {peak_dbfs} dBFS · 平均 {rms_dbfs} dBFS · 啟動 {first_chunk_sec}s）可點下方播放剛才錄下的聲音確認，沒問題即可啟動連續對話！'

    return {
        'ok': ok,
        'verdict': verdict,
        'microphone': source_id,
        'label': label,
        'recorded_sec': rec_sec,
        'first_chunk_sec': first_chunk_sec,
        'rms': round(rms, 6),
        'peak': round(peak, 6),
        'rms_dbfs': rms_dbfs,
        'peak_dbfs': peak_dbfs,
        'message': msg,
        'audio_wav_b64': wav_b64,
    }
