#!/bin/bash
# Kept for older notes: the voice install now lives in scripts/voice_native.sh (no sudo; prints the apt line).
exec bash "$(dirname "${BASH_SOURCE[0]}")/voice_native.sh" install "$@"
