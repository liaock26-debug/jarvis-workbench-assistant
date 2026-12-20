#!/usr/bin/env bash
# One-command acceptance run of the `areas` level: auto_areas.sh [A1 Workbrench B2 Place_L]; appended to logs/areas.log
for a in "$@"; do [[ "$a" =~ ^[A-Za-z0-9_]+$ ]] || { echo "用法：auto_areas.sh [A1 Workbrench B2 Place_L]"; exit 2; }; done
exec script -aqf "$HOME/project_a_arm/logs/areas.log" -c "bash -c 'source $HOME/project_a_arm/env.sh && python3 $HOME/project_a_arm/auto_areas.py $*'"
