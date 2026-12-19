"""List, resolve, and pre-test the audio inputs used by the Jarvis capture subprocess."""
import array
import base64
import io
import math
import os
import subprocess
import threading
import time
import wave
from pathlib import Path

from project_a_llm.voice_detect_launch import live_paths, windows_inputs


def pulse_inputs():
    result = subprocess.check_output(['pactl', 'list', 'short', 'sources'], encoding='utf-8', timeout=5)
    return [line.split('\t')[1] for line in result.splitlines() if '\t' in line]


def microphone_options():
    pulse, windows, warnings = [], [], []
    try:
        pulse = [dict(id='pulse:' + name, label='WSL · ' + name)
                 for name in pulse_inputs() if not name.endswith('.monitor')]
    except (OSError, subprocess.SubprocessError):
        warnings.append('無法列出 WSL 音訊輸入')
    try:
        windows = [dict(id='wasapi:' + str(device['id']), label='Windows · ' + device['name'])
                   for device in windows_inputs()]
    except (OSError, ValueError):
        warnings.append('Windows 裝置清單不可用，請確認 voice-detect 環境')
    source = os.getenv('PROJECT_A_VOICE_SOURCE', 'RDPSource')
    return dict(devices=[dict(id='', label='目前預設 · ' + source + '（推薦）'), *pulse, *windows], warnings=warnings)


def capture_input(source_id):
    """Return the Pulse source, display label and optional Windows capture command."""
    if source_id == '':
        source = os.getenv('PROJECT_A_VOICE_SOURCE', 'RDPSource')
        return source, source, None
    if not isinstance(source_id, str):
        raise ValueError('無效的 Jarvis 麥克風')
    scheme, _, identifier = source_id.partition(':')
    if scheme == 'testwav' and os.getenv('PROJECT_A_VOICE_TEST') == '1':
        # Regression hook (off unless the env flag is set): a recorded clip stands in for the
        # microphone, paced in real time and followed by silence.
        if not Path(identifier).is_file():
            raise ValueError('測試音檔不存在')
        return '', 'test-wav', [
            'ffmpeg', '-nostdin', '-loglevel', 'error', '-re', '-f', 'lavfi', '-t', os.getenv('PROJECT_A_VOICE_TEST_DELAY', '1.5'), '-i', 'anullsrc=r=16000:cl=mono',
            '-re', '-i', identifier, '-re', '-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=mono',
            '-filter_complex', '[0:a][1:a][2:a]concat=n=3:v=0:a=1,aresample=16000', '-ac', '1', '-f', 's16le', '-']
    if scheme == 'pulse':
        if identifier not in pulse_inputs() or identifier.endswith('.monitor'):
            raise ValueError('所選 WSL 麥克風已離線，請重新掃描')
        return identifier, identifier, None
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
            'message': f'❌ 無法從「{label}」取得音訊串流' + (f'（{stderr_txt[:120]}）' if stderr_txt else '，請改選「目前預設 · RDPSource（推薦）」或檢查裝置是否被獨佔。'),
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
        msg = f'❌ 偵測到「{label}」全為 0 靜音（無任何聲音訊號）！此裝置可能已靜音或為虛擬空裝置，請改選「目前預設 · RDPSource（推薦）」再測一次。'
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
