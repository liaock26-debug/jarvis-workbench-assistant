#!/usr/bin/env python3
"""Build the USB deploy bundle for the LAB PC (robot_node + real TM5 driver + arm_teach + arm_check).

  python3 scripts/make_lab_bundle.py [output_dir]      # default: dist/arm_lab_bundle (+ .zip next to it)

Contents: install.sh, start.sh, README.txt (deploy/lab_pc) and src/project_a_arm_node without tests or
caches, plus docs/ARM_BRINGUP.md.  Runtime deps on the lab PC: ROS 2 (rclpy, std_msgs, sensor_msgs), tm_msgs
from the TA's Techman driver workspace, Python standard library; numpy only for the optional camera checks
(perception levels verify / areas).  Nothing is downloaded.
"""
import shutil
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {"__pycache__", "test", "build", "install", "log", ".pytest_cache"}


def main():
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "dist" / "arm_lab_bundle"
    if out.exists():  # OneDrive may briefly lock folders on Windows: delete files, tolerate empty dirs
        for path in sorted(out.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            else:
                try:
                    path.rmdir()
                except OSError:
                    pass
    (out / "src").mkdir(parents=True, exist_ok=True)
    for name in ("install.sh", "start.sh", "README.txt"):
        shutil.copy(ROOT / "deploy" / "lab_pc" / name, out / name)
    (out / "docs").mkdir(exist_ok=True)
    shutil.copy(ROOT / "docs" / "ARM_BRINGUP.md", out / "docs" / "ARM_BRINGUP.md")
    src = ROOT / "src" / "project_a_arm_node"

    def ignore(folder, names):
        return [n for n in names if n in SKIP_DIRS or n.endswith((".pyc", ".bak"))]

    shutil.copytree(src, out / "src" / "project_a_arm_node", ignore=ignore, dirs_exist_ok=True)
    for path in out.rglob("*"):  # LF line endings for bash / python on Linux
        if path.suffix in (".sh", ".py", ".txt", ".json", ".xml", ".cfg", ".html", ".md") and path.is_file():
            data = path.read_bytes().replace(b"\r\n", b"\n")
            path.write_bytes(data)
    zip_path = out.with_suffix(".zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(out.rglob("*")):
            info = zipfile.ZipInfo(str(Path(out.name) / path.relative_to(out)).replace("\\", "/"))
            if path.is_dir():
                continue
            info.external_attr = (0o755 if path.suffix == ".sh" else 0o644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, path.read_bytes())
    files = sum(1 for p in out.rglob("*") if p.is_file())
    print(f"bundle: {out} ({files} files)\nzip:    {zip_path} ({zip_path.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
