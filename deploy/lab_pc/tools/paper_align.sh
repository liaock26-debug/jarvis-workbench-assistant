#!/usr/bin/env bash
# 紙張定位校正（選用）：手臂鏡頭看 5 張紙，人推紙對準空桌參考照；紀錄在 logs/paper_align.log
#   bash ~/project_a_arm/paper_align.sh            真的手臂（手臂節點要先關；start_demo.sh --align 會幫你關）
#   bash ~/project_a_arm/paper_align.sh --replay   不動手臂，用存下來的照片試用畫面
# -e: pass the tool's exit code on (start_demo.sh reads it)
mkdir -p "$HOME/project_a_arm/logs"
exec script -qef "$HOME/project_a_arm/logs/paper_align.log" -c "bash -c 'source $HOME/project_a_arm/env.sh && python3 $HOME/project_a_arm/paper_align.py $*'"
