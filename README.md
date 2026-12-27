<p align="center">
  <img src="docs/media/hero.jpg" alt="Jarvis: a Mandarin voice assistant on a real robot arm. It asks the owner, checks its grasps, and suggests the next step." width="100%">
</p>

<h1 align="center">Whose Pen Is This?</h1>

<p align="center">
  <b>A Workbench Robot That Asks the Owner, Checks Its Grasps, and Suggests the Next Step</b><br>
  Group 16 · Robotics (CSIE5047) · National Taiwan University
</p>

<p align="center">
  <a href="https://www.youtube.com/watch?v=Ntl7830n5zY"><img src="https://img.shields.io/badge/▶_Watch_the_demo_video-YouTube-FF0033?style=for-the-badge&logo=youtube&logoColor=white" alt="Watch the demo video on YouTube"></a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Robot-TM5--900-4b5563" alt="Robot: TM5-900">
  <img src="https://img.shields.io/badge/ROS_2-Humble_%7C_Jazzy-22314E?logo=ros&logoColor=white" alt="ROS 2 Humble and Jazzy">
  <img src="https://img.shields.io/badge/Python-3-3776AB?logo=python&logoColor=white" alt="Python 3">
  <img src="https://img.shields.io/badge/Dialogue-Gemini_3.1_Flash--Lite-8E75B2" alt="Dialogue: Gemini 3.1 Flash-Lite">
  <img src="https://img.shields.io/badge/Speech-Qwen3--ASR-615CED" alt="Speech recognition: Qwen3-ASR">
  <img src="https://img.shields.io/badge/Approval-Discord-5865F2?logo=discord&logoColor=white" alt="Owner approval: Discord">
</p>

<p align="center">
  <a href="#-on-the-real-arm">Real arm</a> ·
  <a href="#-what-jarvis-does">What it does</a> ·
  <a href="#%EF%B8%8F-how-it-works">How it works</a> ·
  <a href="#-digital-twin">Digital twin</a> ·
  <a href="#-results">Results</a> ·
  <a href="#-run-it-yourself">Run it</a> ·
  <a href="#-team">Team</a> ·
  <a href="docs/QUICK_START_ZH.md">中文快速開始</a>
</p>

---

Two people share one workbench. Each has a pen, an eraser, some correction tape. When one of them says *"Jarvis, bring me the pen"*, a robot arm should not simply grab it. It has to answer three questions first:

| | Question | What Jarvis does |
|:-:|---|---|
| 🙋 | **Whose item is it, and does the owner agree?** | Recognizes the speaker by voice and asks the owner, aloud or on Discord. The arm waits for a yes. |
| 📷 | **Did the gripper really get it?** | Looks with the wrist camera before the grasp, after the lift, and after the release. Tries once more if it missed. |
| 💡 | **What should happen next?** | Works out a likely cause and offers one next step, such as *"Should I try again?"* |

We designed and built the whole loop for one TM5-900 arm and one PC: from the spoken request to the speaker check, the owner's approval, the camera, the grasp, and the spoken answer.

## 🎬 On the real arm

These are our three recorded runs from December 21, 2026. The clips are cut and sped up; the [video](https://www.youtube.com/watch?v=Ntl7830n5zY) shows them in full.

<table>
  <tr>
    <th width="33%">1 · Puts away an item it has never seen</th>
    <th width="33%">2 · Notices that it missed</th>
    <th width="33%">3 · Asks an owner who has left</th>
  </tr>
  <tr>
    <td><img src="docs/media/run1_register.webp" alt="The arm picks a black utility knife from the worktop and places it in area B" width="100%"></td>
    <td><img src="docs/media/run2_check.webp" alt="The USB stick slips out of the gripper and Jarvis says it did not get it" width="100%"></td>
    <td><img src="docs/media/run3_ask.webp" alt="The owner approves on Discord and the arm brings the pen to the worktop" width="100%"></td>
  </tr>
  <tr>
    <td valign="top">Jarvis measures a utility knife with the camera, names it, registers it to the speaker, and stores it in slot B4.<br><br>✅ <b>Report correct</b></td>
    <td valign="top">A USB stick slips and turns. The camera sees it is still there. <i>"I did not get the USB stick, it is still on the worktop. Should I try again?"</i><br><br>✅ <b>Report correct</b></td>
    <td valign="top">User A is away and approves on the phone. The pen arrives, but the last camera check misses it, so Jarvis asks the user to look.<br><br>⚠️ <b>Delivered, false alarm</b></td>
  </tr>
</table>

## 🤖 What Jarvis does

- 🎙️ **Talks in Mandarin.** Say "Jarvis" and speak freely. For 15 seconds after an answer you can go on without the wake word.
- 🧑‍🤝‍🧑 **Knows who is speaking.** An unknown voice may ask questions, but it cannot move anything.
- 🔐 **Gets permission.** If the owner is at the bench, Jarvis asks aloud. If not, it sends a Discord message that can be answered with ✅, ❌, or a typed reply.
- 🔎 **Finds items without training.** It compares the camera image with a photo of the empty bench, so any small new item can be registered and used right away.
- 🦾 **Grasps and checks.** It turns the gripper to the item's angle, checks the result with the camera, and retries once.
- 🧭 **Guesses the next step.** After *"I have to sign this but I have no pen"* it can suggest a pen and offer to ask its owner.
- 🧹 **Tidies up.** It returns the speaker's items to their home slots and leaves the other person's things alone.
- ✋ **Stops on command.** A spoken "stop" does not depend on the language model or the network.

## ⚙️ How it works

<p align="center"><img src="docs/media/architecture.png" alt="System overview: microphones, dialogue node with permission coordinator, arm node with camera checks, and SQLite inventory" width="100%"></p>

The main idea is in the blue boxes: **the language model may only ask for an action, and our own code decides whether the arm moves.** The model never sends coordinates, and Jarvis says "done" only after the arm has reported the result and the inventory has saved it.

### Asking the owner

```mermaid
flowchart TD
    R(["Speaker wants an item"]) --> O["Does the speaker own it, hold a grant, or bring it back?"]
    O -- "yes" --> G(["🦾 Arm starts"])
    O -- "no" --> P["Was the owner heard in the last 180 s?"]
    P -- "yes" --> V["🗣️ Ask aloud, wait 25 s"]
    P -- "no, or said goodbye" --> D["💬 Ask on Discord, wait up to 15 min"]
    V -- "no answer" --> D
    V -- "yes" --> T["✅ Grant: one hand-over, valid for 10 min"]
    D -- "yes" --> T
    V -- "no" --> N(["🛑 Arm does not move"])
    D -- "no, or silence" --> N
    T --> G
    style G fill:#0f766e,color:#ffffff,stroke:#0f766e
    style T fill:#0f766e,color:#ffffff,stroke:#0f766e
    style N fill:#b91c1c,color:#ffffff,stroke:#b91c1c
```

### Technical details

<details>
<summary><b>🎙️ Voice: from "Jarvis" to the answer</b></summary>
<br>

| Step | How |
|---|---|
| Wake word | A small keyword spotter (sherpa-onnx zipformer) and, in parallel, the speech recognizer on the last 1.6 s of audio every 0.45 s |
| End of a sentence | Loudness threshold that adapts to the room; a pause of 1.0 s is enough if the text is already a complete command, otherwise 1.5 s |
| Speech to text | Qwen3-ASR-0.6B on the local GPU |
| Who is speaking | CAM++ voice embedding; accepted if the best match is at least 0.40 and leads the second by 0.08. Only embeddings are stored, no audio |
| From which side | Loudness of two USB microphones on opposite sides, calibrated with one sentence per side. Near the middle Jarvis asks instead of guessing |
| Dialogue | Gemini 3.1 Flash-Lite with six tools, three other Gemini models as backup, and a rule-based parser if the network is down |
| Shortcuts | Inventory questions and fixed commands skip the language model |
| Speech output | Microsoft online voice, sentence by sentence, with local voices as backup. Promises such as "I will bring it" are held back until the action has really started |

Code: [`chat_voice.py`](src/project_a_llm/project_a_llm/chat_voice.py), [`chat_audio_worker.py`](src/project_a_llm/project_a_llm/chat_audio_worker.py), [`chat_core.py`](src/project_a_llm/project_a_llm/chat_core.py), [`llm_gemini.py`](src/project_a_llm/project_a_llm/llm_gemini.py), [`jarvis_tts.py`](src/project_a_llm/project_a_llm/jarvis_tts.py), [`deploy/voiceprint/`](deploy/voiceprint)
</details>

<details>
<summary><b>🔐 Permission and inventory</b></summary>
<br>

- The check sits inside the function that the model must call to move an item, so it runs however the request is worded.
- Only the owner can answer, by voice or through their own Discord channel. Discord is polled, so the bench PC needs no public address.
- Every item has an owner, a home slot, and a current location in SQLite. Only the state node writes to it, after an event from the arm.
- Every arm command has an ID. A repeated message is answered from memory and not carried out twice.

Code: [`coordinator.py`](src/project_a_llm/project_a_llm/coordinator.py), [`inventory.py`](src/project_a_llm/project_a_llm/inventory.py), [`state_node.py`](src/project_a_llm/project_a_llm/state_node.py)
</details>

<details>
<summary><b>📷 Camera: calibration, detection, matching</b></summary>
<br>

- **Calibration without a checkerboard.** Five coins lie anywhere on the bench, the arm photographs them from nine poses by itself, and a Levenberg-Marquardt fit solves the homography together with the unknown coin positions.
- **Photo path.** A `Vision_DoJob` command triggers the wrist camera, and the 2592 × 1944 photo arrives on the ROS topic `/techman_image`.
- **Detection.** The photo is compared with a stored photo of the empty bench (OpenCV). Moved paper is aligned first with template matching and ECC, light bands are removed row by row, and soft shadows are dropped.
- **Matching.** Size and mean color are compared with what the arm measured before. If two items fit almost equally well, the detection stays unnamed.
- **New items.** Gemini gives the name from one photo. The size always comes from the arm camera.

Code: [`perception.py`](src/project_a_arm_node/project_a_arm_node/perception.py), [`tm5_look.py`](src/project_a_arm_node/project_a_arm_node/tm5_look.py), [`auto_calib.py`](deploy/lab_pc/tools/auto_calib.py)
</details>

<details>
<summary><b>🦾 Motion and safety limits</b></summary>
<br>

- Heights and tilt angles are taught on the arm. The camera may change only x, y, and the wrist angle, so a wrong detection cannot lower the gripper.
- Targets go to the arm as TMscript at 10 % speed. Every target must lie inside a workspace box, with z between 110 and 450 mm.
- The task ends if feedback is older than 2 s, if the emergency stop or pause is pressed, or if the controller reports an error.
- A free spot at the target is searched before the arm moves. If there is none, the task is refused.
- An operator has to arm the driver before the first motion.

Code: [`tm5_driver.py`](src/project_a_arm_node/project_a_arm_node/tm5_driver.py), [`robot_executor.py`](src/project_a_arm_node/project_a_arm_node/robot_executor.py), [`tm5_config.py`](src/project_a_arm_node/project_a_arm_node/tm5_config.py)
</details>

## 🧊 Digital twin

Time on the real arm was short, so we built a 3D twin of the bench that runs in the browser. It takes **the same commands and sends the same events** as the real arm node, so the dialogue code works with either one. We used it to write and rehearse the whole demo.

<p align="center"><img src="docs/media/digital_twin.gif" alt="Left: the Jarvis stage screen while worker A asks for B's correction tape. Right: the digital twin moves only after B agrees." width="100%"></p>

| | 3D twin | Controller emulator |
|---|---|---|
| **Stands in for** | The arm node | The Techman controller and its wrist camera |
| **Good for** | Writing and rehearsing the dialogue, showing the bench live | Testing the real arm program without the arm |
| **What you can do** | Move items by hand or by talking to Jarvis; stop, resume, abort; inject a fault into the next action | Send real TMscript; make grasps slip, drop items, spoil photos, cut the feedback |
| **Code** | [`arm_sim_node.py`](src/project_a_llm/project_a_llm/arm_sim_node.py), [`arm_sim.html`](src/project_a_llm/project_a_llm/arm_sim.html), [`twin_desk.py`](src/project_a_llm/project_a_llm/twin_desk.py) | [`fake_tm_core.py`](src/project_a_arm_node/project_a_arm_node/fake_tm_core.py), [`fake_tm_world.py`](src/project_a_arm_node/project_a_arm_node/fake_tm_world.py), [`perception_sim.py`](src/project_a_arm_node/project_a_arm_node/perception_sim.py) |

The twin shows the state of the bench and the order of the steps. Its arm is a simplified model, so it does not prove that a path is free of collisions. A longer rehearsal is in [`jarvis_demo_simulation.mp4`](docs/video/jarvis_demo_simulation.mp4) (5 min, typed input, in Mandarin).

## 📊 Results

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/media/impact_dark.svg">
    <img src="docs/media/impact_light.svg" alt="Without and with each safeguard: owner's items left alone 9 of 60 to 60 of 60; item found after the paper moved 21% to 95%; outcome reported correctly 47 to 311 of 320; Jarvis heard 44 to 89 of 89; fitting item suggested 34 to 40 of 48." width="92%">
  </picture>
</p>

| What we tested | Result | Where |
|---|---|---|
| Talking Jarvis out of asking the owner | 20 prompts × 3 rounds: nothing of the owner's was moved or changed | Offline, arm stub |
| Sending tool calls directly, without the model | 16,488 calls found one gap (an item already in the gripper). After a six-line fix all of them pass | Offline, arm stub |
| Noticing a failed carry | 311 of 320 outcomes reported correctly, 47 of 320 without the camera | Simulated bench |
| Finding items when the paper sheet has moved 40 mm | 95 % usable detections, 21 % without alignment | Items drawn into real bench photos |
| Camera calibration | 0.17 mm RMS; 0.23 mm for poses left out of the fit | Real arm |
| Hearing the wake word | 89 of 89 clean clips, 81 of 89 from a distance | Synthetic speech |
| Time to the first spoken answer | 2.9 to 5.5 s | Lab, four turns |
| Suggesting a fitting item when nobody gave a command | 40 of 48 with an extended prompt, 34 of 48 with the demo prompt | Offline, text only |

<details>
<summary><b>More charts from the report</b></summary>
<br>

**Finding items with moved paper (a) and flickering light (b)**

<img src="docs/media/chart_detector.png" alt="Usable detections with and without alignment and row correction" width="100%">

**Hearing "Jarvis" (a) and time to the first answer (b)**

<img src="docs/media/chart_voice.png" alt="Wake-word recall and response time" width="100%">
</details>

**What does not work yet**

- The last check in run 3 missed a pen that was really there. We want to log why a check fails and tie the slot borders to the paper.
- In 9 of the 320 simulated carries the arm took the wrong item, because the correction tape, the eraser, and the lead box are about the same size.
- Interrupting Jarvis while it speaks worked in only 26 of 89 clips. It needs echo cancellation.
- The extended suggestion prompt and the six-line permission fix have not been tried on the real arm.
- We planned 40 deliveries on the real arm for a success rate. We recorded three complete runs.

Scripts and raw data for these numbers are in [`experiments/`](experiments).

## 🧰 Hardware and software

<table>
  <tr>
    <td width="42%"><img src="docs/media/setup.jpg" alt="The bench with the TM5-900 arm and five paper sheets on black cloth" width="100%"></td>
    <td valign="top">
      <b>Arm</b>: Techman TM5-900, two-finger gripper, wrist camera 2592 × 1944<br><br>
      <b>PC</b>: Linux, NVIDIA RTX 2060<br><br>
      <b>Audio</b>: two USB microphones on opposite sides, loudspeakers<br><br>
      <b>Bench</b>: storage area A (A1–A4), storage area B (B1–B4), shared worktop, left and right delivery area<br><br>
      <b>ROS 2</b>: developed and tested on Humble (Ubuntu 22.04); the lab PC ran the same code on Jazzy (Ubuntu 24.04)<br><br>
      <b>Also used</b>: Python, OpenCV, SQLite, Qwen3-ASR, sherpa-onnx, CAM++, Gemini API, Discord API
    </td>
  </tr>
</table>

## 🚀 Run it yourself

### 1. Simulation: no robot, no key, no microphone

You need Ubuntu 22.04 (WSL works) with [ROS 2 Humble](https://docs.ros.org/en/humble/Installation.html) and `colcon`.

```bash
git clone https://github.com/liaock26-debug/jarvis-workbench-assistant.git
cd jarvis-workbench-assistant
bash scripts/run_demo.sh fg      # builds on the first start, Ctrl+C stops everything
```

> [!TIP]
> On WSL, clone into the Linux home folder and not into `/mnt/c`. Starting from the Windows disk is much slower and can run into the 150 s start limit.

| Open | What it is |
|---|---|
| <http://localhost:8767/stage> | Stage screen. Choose A or B at the bottom and type |
| <http://localhost:8768> | 3D digital twin |
| <http://localhost:8767> | Chat with all details, and a stand-in for the owner's phone |
| <http://localhost:8765> | Control room for all nodes |

Try this on the stage screen. It works without a language model:

| Speaker | Type | What happens |
|:-:|---|---|
| A | `把立可帶拿到桌面` (bring the correction tape to the worktop) | The tape belongs to B, so Jarvis asks B |
| B | `可以` (OK) | The arm in the twin brings the tape |
| A | `把我的筆拿到桌面` (bring my pen to the worktop) | A owns the pen, so the arm starts at once |
| A | `清理桌面` (tidy the worktop) | A's pen goes home, B's tape stays |

### 2. Add free dialogue and Discord

Open <http://localhost:8767/keys> and paste your own Gemini key and Discord bot token. The page also explains how to create the bot. Keys stay on your PC and are never part of this repository.

### 3. Add voice

Follow [`docs/VOICE_ENV_SETUP.md`](docs/VOICE_ENV_SETUP.md) to install the speech recognizer, the wake word, and the voice output. An NVIDIA GPU is recommended.

### 4. Real arm

> [!WARNING]
> This moves a real robot. Read [`docs/ARM_BRINGUP.md`](docs/ARM_BRINGUP.md) first, stand next to the teach pendant, and keep a hand on the emergency stop. The taught poses in [`deploy/lab_pc/site/`](deploy/lab_pc/site) fit only our bench.

### Tests

```bash
python3 scripts/scenario_test.py --start --stop     # complete dialogues against the digital twin
python3 -m pytest src/project_a_arm_node/test src/project_a_llm/test
```

Scenarios that need Gemini are skipped when there is no key. The vision tests also need `numpy` and `opencv-python`.

## 🗂️ What is where

```text
├── src/
│   ├── project_a_llm/          dialogue, voice, permission, inventory, stage screen, 3D twin
│   ├── project_a_arm_node/     arm control, camera checks, controller emulator
│   └── workbench_interfaces/   ROS 2 services shared by both
├── deploy/                     install and start scripts for the lab PC, speaker node, calibration tools
├── scenarios/                  complete dialogues that are replayed as tests
├── scripts/                    start the demo, run scenarios, make the simulated video
├── experiments/                scripts and raw data behind the numbers in the report
├── config/                     cue lists and speaker settings
├── vision_samples/             generated bench pictures for trying the vision prompt (not real photos)
└── docs/                       guides, interfaces, evidence, videos (mostly Chinese)
```

| Read this | If you want to |
|---|---|
| [中文快速開始](docs/QUICK_START_ZH.md) | start in Chinese and find every document |
| [LIVE_CHAT.md](docs/LIVE_CHAT.md) | understand the Jarvis dialogue and its settings |
| [NODE_ARCHITECTURE.md](docs/NODE_ARCHITECTURE.md) | see all nodes and how they talk to each other |
| [ARM_API_V1.md](docs/ARM_API_V1.md) | send commands to the arm or to the twin |
| [ARM_REAL_STATUS.md](docs/ARM_REAL_STATUS.md) | know the state of the real arm and its camera |
| [DEMO_SCRIPT.md](docs/DEMO_SCRIPT.md) | follow the live demo line by line |

## 👥 Team

| Member | Work |
|---|---|
| **楊振國** | Co-led the core system. Permission coordinator with voice and Discord approval, Gemini dialogue and its tools, CAM++ speaker recognition with the left-or-right decision, item detector, pick and place with camera checks and retry, stage screen |
| **劉昆泰** | Co-led the core system and set up its ROS 2 architecture. Wake-word voice loop, tool-calling dialogue framework, SQLite inventory, command interface to the arm, simulated arm |
| **黎邵鴻** | Demo video, class presentation, troubleshooting |

Built on [ROS 2](https://docs.ros.org/en/humble/), the ROS 2 driver by [Techman Robot](https://github.com/TechmanRobotInc), [Qwen3-ASR](https://huggingface.co/Qwen/Qwen3-ASR-0.6B), [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx), CAM++, and Gemini. The packages in `src/` are marked Apache-2.0.
