#!/usr/bin/env bash
# One-command tour of the taught points at grasp height: auto_heights.sh [A1 B1 ...]; output kept in logs/heights.log
for a in "$@"; do [[ "$a" =~ ^[A-Za-z0-9_]+$ ]] || { echo "用法：auto_heights.sh [A1 B1 Place_L ...]"; exit 2; }; done
exec script -qf "$HOME/project_a_arm/logs/heights.log" -c "bash -c 'source $HOME/project_a_arm/env.sh && python3 $HOME/project_a_arm/auto_heights.py $*'"
