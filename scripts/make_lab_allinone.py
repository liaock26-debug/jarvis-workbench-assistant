#!/usr/bin/env python3
"""Build dist/jarvis_lab_allinone.zip: the WHOLE Jarvis system for one native Ubuntu 22.04 + ROS 2 Humble lab PC.

  python3 scripts/make_lab_allinone.py            # build + secret scan; refuses to write the zip if a scan fails

The zip becomes PUBLIC.  It never contains .env files, keys, saved /keys values, voiceprint enrolments, recorded
audio, run logs, videos, reference/, build/install/log folders or the user's personal paths.  The scan at the end
prints counts only (never the matched text).
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
NAME = "jarvis_lab_allinone"
OUT = DIST / NAME
ZIP = DIST / f"{NAME}.zip"
VOICE_DETECT = ROOT.parent / "voice-detect"

PACKAGES = ["project_a_llm", "project_a_arm_node", "workbench_interfaces"]
SKIP_DIRS = {"__pycache__", ".pytest_cache", "build", "install", "log", "runs", "run", ".git", ".venv",
             ".venv-audio", "node_modules", "reference", "evidence", "video", "voice_samples", "enrollments",
             "enrolments", "voiceprints", "recordings"}
SKIP_SUFFIX = {".pyc", ".wav", ".mp3", ".flac", ".ogg", ".webm", ".m4a", ".mp4", ".mkv", ".avi", ".mov",
               ".sqlite3", ".sqlite", ".db", ".npy", ".npz", ".pt", ".onnx", ".pdf", ".log"}
SKIP_NAMES = {".env", ".env.local", "keys.env", "arm_token"}
TEXT_SUFFIX = {".py", ".sh", ".md", ".txt", ".json", ".html", ".xml", ".cfg", ".toml", ".yaml", ".yml", ".svg",
               ".js", ".mjs", ".css", ".ini", ".cmd", ".ps1", ""}
SCRIPT_SKIP = re.compile(r"^(make_demo_video.*|make_lab_allinone\.py)$")
PERSONAL = [(re.compile(r"[A-Za-z]:\\\\?Users\\\\?jacob", re.I), r"C:\\Users\\<user>"),
            (re.compile(r"/mnt/c/Users/jacob", re.I), "/mnt/c/Users/<user>"),
            (re.compile(r"/home/jacob\b"), "/home/<user>"),
            (re.compile(r"C:/Users/jacob", re.I), "C:/Users/<user>")]
SCANS = {
    "Gemini/Google API key (AIza…)": re.compile(rb"AIza[0-9A-Za-z_\-]{35}"),
    "Discord bot token": re.compile(rb"[MNO][A-Za-z\d_\-]{23,26}\.[A-Za-z\d_\-]{6}\.[A-Za-z\d_\-]{27,38}"),
    "OpenAI-style key (sk-…)": re.compile(rb"\bsk-[A-Za-z0-9]{20,}"),
    "filled GEMINI_API_KEY= line": re.compile(rb"GEMINI_API_KEYS?=[\"']?[A-Za-z0-9_\-]{20,}"),
    "filled DISCORD_BOT_TOKEN= line": re.compile(rb"DISCORD_BOT_TOKEN=[\"']?[A-Za-z0-9_.\-]{20,}"),
    "private key block": re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "e-mail address": re.compile(rb"[A-Za-z0-9._%+\-]+@(gmail|ntu\.edu\.tw|g\.ntu\.edu\.tw|yahoo|hotmail|outlook)\.[A-Za-z.]+"),
    "user's name / home folder": re.compile(rb"(?i)\bjacob\b|andy\.yang|andy yang"),
}


SYNTHETIC_AUDIO = "test/data/tail_phrases/"  # synthetic TTS clips (test_capture_tail.py); the voice self-check needs one


def skip(path: Path) -> bool:
    if SYNTHETIC_AUDIO in path.as_posix() and path.suffix.lower() == ".wav":
        return False
    return (any(p in SKIP_DIRS for p in path.parts) or path.suffix.lower() in SKIP_SUFFIX
            or path.name in SKIP_NAMES or path.name.startswith(".env"))


def copy_tree(src: Path, dst: Path, name_filter=None):
    for f in sorted(src.rglob("*")):
        rel = f.relative_to(src)
        if not f.is_file() or skip(rel) or (name_filter and not name_filter(rel)):
            continue
        copy_file(f, dst / rel)


def copy_file(src: Path, dst: Path):
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.suffix.lower() in TEXT_SUFFIX:
        try:
            text = src.read_bytes().decode("utf-8-sig")
        except UnicodeDecodeError:
            shutil.copy2(src, dst)
            return
        for pattern, repl in PERSONAL:
            text = pattern.sub(repl, text)
        if src.suffix in (".sh", "") or src.name in ("lab.sh",):
            text = text.replace("\r\n", "\n")
        dst.write_bytes(text.encode("utf-8"))
        if src.suffix == ".sh":
            dst.chmod(0o755)
    else:
        shutil.copy2(src, dst)


def scan(root: Path):
    counts = {k: 0 for k in SCANS}
    for f in root.rglob("*"):
        if f.is_file():
            data = f.read_bytes()
            for k, rx in SCANS.items():
                counts[k] += len(rx.findall(data))
    forbidden = [str(f.relative_to(root)) for f in root.rglob("*") if f.is_file() and skip(f.relative_to(root))]
    return counts, forbidden


def main():
    t0 = time.time()
    subprocess.run([sys.executable, str(ROOT / "scripts" / "make_lab_bundle.py")], check=True, stdout=subprocess.DEVNULL)
    if OUT.exists():
        shutil.rmtree(OUT)
    repo = OUT / "TM-LLM-Robot"
    for pkg in PACKAGES:
        copy_tree(ROOT / "src" / pkg, repo / "src" / pkg)
    copy_tree(ROOT / "scripts", repo / "scripts", lambda rel: not SCRIPT_SKIP.match(rel.name))
    for sub in ("config", "scenarios", "deploy/lab_pc"):
        copy_tree(ROOT / sub, repo / sub)
    for doc in sorted((ROOT / "docs").glob("*.md")):
        copy_file(doc, repo / "docs" / doc.name)
    copy_file(ROOT / "README.md", repo / "README.md")
    copy_tree(DIST / "arm_lab_bundle", OUT / "arm_lab_bundle")
    shipped_voice = False
    manifest = VOICE_DETECT / "SHIP_MANIFEST.txt"  # written by the voice team: one relative path per line
    if manifest.is_file():
        for line in manifest.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                src = VOICE_DETECT / line
                if src.is_dir():
                    copy_tree(src, OUT / "voice-detect" / line)
                elif src.is_file() and not skip(Path(line)):
                    copy_file(src, OUT / "voice-detect" / line)
        shipped_voice = True
    for f in ("lab.sh", "LAB_AGENT_PROMPT.md", "README.txt"):
        copy_file(ROOT / "deploy" / "allinone" / f, OUT / f)
    (OUT / "lab.sh").chmod(0o755)

    counts, forbidden = scan(OUT)
    bad = {k: v for k, v in counts.items() if v}
    print("secret scan (counts only):", json.dumps(counts, ensure_ascii=False))
    if forbidden:
        print("forbidden files:", len(forbidden))
    if bad or forbidden:
        print("REFUSED: the public zip would contain the items above; nothing written to", ZIP)
        sys.exit(1)

    files = sorted(f for f in OUT.rglob("*") if f.is_file())
    if ZIP.exists():
        ZIP.unlink()
    with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in files:
            info = zipfile.ZipInfo(str(Path(NAME) / f.relative_to(OUT)).replace(os.sep, "/"), time.localtime(f.stat().st_mtime)[:6])
            info.external_attr = ((0o755 if f.suffix == ".sh" else 0o644) | 0o100000) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, f.read_bytes())
    digest = hashlib.sha256(ZIP.read_bytes()).hexdigest()
    (DIST / f"{NAME}.zip.sha256").write_text(f"{digest}  {NAME}.zip\n", encoding="utf-8")
    shutil.copy2(OUT / "LAB_AGENT_PROMPT.md", DIST / "LAB_AGENT_PROMPT.md")
    print(f"zip: {ZIP} ({ZIP.stat().st_size} bytes, {len(files)} files, voice-detect shipped={shipped_voice})")
    print(f"sha256: {digest}")
    print(f"built in {time.time() - t0:.1f} s")


if __name__ == "__main__":
    main()
