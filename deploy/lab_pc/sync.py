#!/usr/bin/env python3
"""Update this PC's Jarvis from ~/jarvis_repo without losing changes made here.

  python3 ~/jarvis_lab_v3/sync.py --check    pull, merge in a scratch folder, report; changes nothing that runs
  python3 ~/jarvis_lab_v3/sync.py            the same, then stop Jarvis, install the merged files, stage1, doctor

Three-way merge per file: base = what GitHub had last time (upstream_base/), ours = the files in use here,
theirs = GitHub now. If both sides changed the same lines nothing is stopped and nothing is written.
Only pulls; never writes to ~/jarvis_repo. Does not touch the arm node (that is `lab.sh arm-install`).
"""
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOME = Path.home()
REPO, ROOT = HOME / "jarvis_repo", HOME / "jarvis_lab_v3"
LIVE, BASE = ROOT / "jarvis_lab_allinone", ROOT / "upstream_base"
DIRS = ("src", "scripts", "config", "scenarios", "docs", "deploy")


def upstream():
    """{path inside jarvis_lab_allinone: file} as GitHub has it."""
    root, files = REPO, {}
    for name in DIRS:
        for path in (root / name).rglob("*"):
            if path.is_file() and not path.is_symlink() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                files[Path("TM-LLM-Robot") / path.relative_to(root)] = path
    files[Path("lab.sh")] = root / "deploy/allinone/lab.sh"
    return files


def content(path):
    """Text with plain line endings (the zip has Windows ones, GitHub does not); binary files unchanged."""
    data = path.read_bytes()
    return data if b"\0" in data[:8000] else data.replace(b"\r\n", b"\n")


def merge(ours, base, theirs):
    with tempfile.TemporaryDirectory() as tmp:
        names = []
        for name, data in (("ours", ours), ("base", base), ("theirs", theirs)):
            Path(tmp, name).write_bytes(data)
            names.append(str(Path(tmp, name)))
        result = subprocess.run(["git", "merge-file", "-p", *names], capture_output=True)
    return result.stdout if result.returncode == 0 else None


def plan():
    updates, kept, merged, conflicts = {}, [], [], []
    for rel, source in sorted(upstream().items()):
        live, old, new = LIVE / rel, BASE / rel, content(source)
        if not live.exists():
            updates[rel] = new
            continue
        ours, base = content(live), content(old) if old.exists() else None
        if ours == new:
            continue
        if base is None:
            conflicts.append(rel)  # both sides added it, differently
        elif ours == base:
            updates[rel] = new
        elif new == base:
            kept.append(rel)
        else:
            both = None if b"\0" in ours[:8000] + new[:8000] else merge(ours, base, new)
            if both is None:
                conflicts.append(rel)
            else:
                updates[rel] = both
                merged.append(rel)
    return updates, kept, merged, conflicts


def save_base():
    fresh = BASE.with_name("upstream_base.new")
    shutil.rmtree(fresh, ignore_errors=True)
    for rel, source in upstream().items():
        (fresh / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, fresh / rel)
    shutil.rmtree(BASE, ignore_errors=True)
    fresh.rename(BASE)


def broken(updates):
    """Syntax errors in what would be installed."""
    bad = []
    for rel, data in updates.items():
        if rel.suffix == ".py":
            try:
                compile(data, str(rel), "exec")
            except (SyntaxError, ValueError) as error:
                bad.append(f"{rel}: {error}")
        elif rel.suffix == ".sh" and subprocess.run(["bash", "-n"], input=data, capture_output=True).returncode:
            bad.append(f"{rel}: bash 語法錯誤")
    return bad


def main():
    check = "--check" in sys.argv
    if "--no-pull" not in sys.argv:
        subprocess.run(["git", "-C", str(REPO), "pull", "--ff-only"], check=True)
    print("GitHub：" + subprocess.run(["git", "-C", str(REPO), "log", "--oneline", "-1"], capture_output=True,
                                      text=True, check=True).stdout.strip())
    updates, kept, merged, conflicts = plan()
    print(f"要更新 {len(updates)} 個檔；保留這台電腦的修改 {len(kept)} 個；兩邊都有改、已自動合併 {len(merged)} 個")
    for rel in kept:
        print("  保留", rel)
    for rel in merged:
        print("  合併", rel)
    problems = [f"{rel}：兩邊改到同一段" for rel in conflicts] + broken(updates)
    if problems:
        print("[停止] 沒有動到正在跑的 Jarvis。需要先處理：\n  " + "\n  ".join(problems))
        return 1
    if check:
        return 0
    if not updates:
        save_base()
        print("已經是最新，不用重啟。")
        return 0
    backup = ROOT / "backups" / time.strftime("%Y%m%d_%H%M%S")
    subprocess.run(["bash", "lab.sh", "stop"], cwd=LIVE, check=True)
    for rel, data in updates.items():
        target = LIVE / rel
        if target.exists():
            (backup / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup / rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = target.stat().st_mode if target.exists() else None
        target.write_bytes(data)
        if mode:
            target.chmod(mode)
    save_base()
    print(f"已更新。舊檔備份在 {backup}")
    for step in ("stage1", "doctor"):
        if subprocess.run(["bash", "lab.sh", step], cwd=LIVE).returncode:
            print(f"[FAIL] {step} 沒過。要退回：把 {backup} 裡的檔案複製回 {LIVE}，再跑 bash lab.sh stage1")
            return 1
    print("如果之前接著真手臂，請再執行一次：bash lab.sh use-real")
    return 0


if __name__ == "__main__":
    sys.exit(main())
