#!/usr/bin/env bash
# One-command hands-free camera calibration; the terminal output is kept in logs/autocal.log
exec script -qf "$HOME/project_a_arm/logs/autocal.log" -c "bash -c 'source $HOME/project_a_arm/env.sh && python3 $HOME/project_a_arm/auto_calib.py'"
