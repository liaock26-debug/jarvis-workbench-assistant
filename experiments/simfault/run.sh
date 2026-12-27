#!/bin/bash
# run.sh <code repository> <processes> <carries per fault>      the report used: run.sh <repository> 12 40   (about 5 minutes)
cd "$(dirname "$0")"; mkdir -p out
export PYTHONDONTWRITEBYTECODE=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
for i in $(seq 0 $(($2-1))); do python3 sim_faults.py "$1/src/project_a_arm_node" "$1/deploy/lab_pc/site" $i $2 $3 out/r$i.json & done; wait
python3 count_faults.py
