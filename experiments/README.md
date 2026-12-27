# Data and scripts behind the numbers in the report

[← Back to the project page](../README.md)

Everything here runs without the robot. These commands use only the files in this repository (Python 3 with `numpy`, `scipy`, `opencv-python`, and `matplotlib`):

```bash
cd experiments
python3 make_charts.py                                        # Figs. 7, 8, 9 -> figs/
python3 calib_check.py ../deploy/lab_pc/site/vision/autocal_shots.json ../deploy/lab_pc/site/main_calibration.json
python3 score_guidance.py data/guidance_replies.json          # Table VIII
python3 match_limit.py ../deploy/lab_pc/site/item_looks.json data/multi_slots.json data/multi_gap.json
(cd simfault && python3 count_faults.py)                      # Table V
```

`<repository>` below means the top folder of this repository.

- `calib_check.py <autocal_shots.json> <main_calibration.json>`: solves the calibration again from the logged coin detections and leaves out one pose at a time (Fig. 7, Section V-A). Input files: `deploy/lab_pc/site/` in the code repository.
- `ablate.py <repository> <seed> <seconds> shift|flickerhi`: controlled detector test (Fig. 8, Table III). Items are drawn into real empty-bench photos, so this is a semi-synthetic test. Results: `data/abl_*.json`, summary: `data/ablation_summary.json`. (`abl_flicker_*` is a first series with banding of 0 to 8 % only; it is not used in the report.)
- `scene_figure.py`: the example photos of Fig. 5 (a) to (c).
- `make_charts.py`: Figs. 7, 8 and 9. The voice numbers come from the voice test report of 2026-12-19.
- `make_photos.py`: crops of the lab photos and video frames (Figs. 3, 5 and 10). The original videos are not in the repository.
- `impact_chart.py`: the "without / with" chart on the project page.
- `guidance_test.py <code dir> <env file> demo|guided <shard> <shards> <out.json>`: unspoken-need test (Section V-H, Table VIII). 36 fixed sentences go through the final dialogue code (commit 3e68460) as text; the arm is replaced by a stub. `guided` adds one paragraph to the prompt (`GUIDE` in the script) that was NOT part of the demo. Run on 2026-12-26, three rounds each.
- `score_guidance.py data/guidance_replies.json -v`: counts for Table VIII and every single reply.
- `multi_item.py <repository> <seed> <seconds> slots|gap`: one to four items per photo, or two items at a known gap (Section V-B). Needs `ablate.py` in the same folder. Results: `data/multi_slots.json` (192 photos), `data/multi_gap.json` (216 photos).
- `outline_step.py <repository> <seed>`: the same 4-item photos with and without the step that completes an outline. Results: `data/outline_step.json` (40 photos).
- `match_limit.py <item_looks.json> data/multi_slots.json data/multi_gap.json`: effect of the limit of m in Eq. 6, with the stored looks and with the wrong tape width (Section V-B).
- `permission/`: permission test (Sections IV and V-E, Table IV). Runs in ROS 2 Humble with the two packages of commit 3e68460 on `PYTHONPATH`; no robot is used.
  - `perm_core.py`: the real tool function, permission coordinator and SQLite inventory, with a stub that records arm orders.
  - `perm_model.py`: 20 sentences + 2 controls through the real Gemini model. `perm_count.py`: counts for Table IV, replays the calls with the check off. All replies: `data/permission_replies.json`.
  - `perm_tool.py`: all tool calls a fooled model could send (add `off` as last argument to switch the check off). `perm_story.py`: nine sequences and three controls.
  - `ask_owner_of_held_item.patch`: the six-line change of Section V-E. It was added to the team's repository on 2026-12-27 (commit b220a93, after the recorded runs) and was not tried on the arm. With it, the dialogue tests give the same result as before (only the test that needs the companion project fails).
- `simfault/`: simulated carries with injected faults (Sections IV and V-F, Table V). No robot is used.
  - `sim_faults.py`: the final arm program (commit 3e68460) runs against the stand-in for the Techman controller and the simulated bench of the same package, with the taught poses, calibration and stored item looks from `deploy/lab_pc/site/`. Only waiting times are shorter than in the lab and photos are 648 x 486. The same 320 scenes (8 cases, 40 each, fixed seeds) run at the camera levels `off`, `verify` and `areas`.
  - `run.sh <repository> 12 40`: the run used in the report (Linux, Python 3.10, about 5 minutes with 12 processes). `count_faults.py`: counts for Table V. All carries: `data/simfault_carries.json` (`code` = what the arm reported, `truth` = where the item was).
