#!/usr/bin/env bash
# One-command trial grasp of a crooked item: auto_grasp.sh [A1..B4]; output appended to logs/grasp.log
A="${1:-A1}"; [[ "$A" =~ ^[A-Za-z0-9_]+$ ]] || { echo "用法：auto_grasp.sh A1"; exit 2; }
exec script -aqf "$HOME/project_a_arm/logs/grasp.log" -c "bash -c 'source $HOME/project_a_arm/env.sh && python3 $HOME/project_a_arm/auto_grasp.py $A'"
