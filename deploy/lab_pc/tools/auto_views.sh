#!/usr/bin/env bash
# One-command empty-bench photos for all views (or: auto_views.sh view_A view_W); output kept in logs/views.log
exec script -qf "$HOME/project_a_arm/logs/views.log" -c "bash -c 'source $HOME/project_a_arm/env.sh && python3 $HOME/project_a_arm/auto_views.py $*'"
