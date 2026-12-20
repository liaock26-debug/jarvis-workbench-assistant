#!/usr/bin/env bash
# One-command gripper-angle calibration with a pen at A1; output kept in logs/yaw.log
exec script -qf "$HOME/project_a_arm/logs/yaw.log" -c "bash -c 'source $HOME/project_a_arm/env.sh && python3 $HOME/project_a_arm/auto_yaw.py'"
