# Z.O.E. — AI-Powered Tabletop Robotic Aircraft

Z.O.E. is a stationary robotic aircraft inspired by the Z.O.E. concept from the Ace Combat series. It listens to the commander, answers by voice, recognises other aircraft with its camera, moves its canards and changes its engine lights on command. Everything runs on a Raspberry Pi 5 inside a custom 3D-printed airframe and console.

**Project website:** https://zoe-kbtu-ace.netlify.app/

> The aircraft is a tabletop robot. It does not fly.

## What it can do

| Function | How it works |
|---|---|
| Conversation | Claude Haiku 5.5 answers as ZOE. It uses the team's Ace Combat lore notes first and can also chat freely. |
| Voice input | Jabra Speak2 55 microphone, speech to text with whisper.cpp on the Pi. Recording stops by itself when you stop talking. |
| Voice output | Fish Audio text to speech, played through the Jabra speaker. |
| Aircraft recognition | YOLO11n trained on our own photos of 3D-printed models: Darkstar, SU-57, F-22, F-35. |
| Target lock | When the same aircraft stays in view for 1.5 s, ZOE reports LOCK and plays a lock tone. |
| Canards | Two SG90 servos. Every movement order is checked in Python before a servo moves. |
| Engine lights | Two RGB LEDs with colour commands. |
| Web console | A page served by the Pi with chat, microphone button, live camera view and system status. |

Example orders: "rotate wing one to 90 degrees", "set the lights to purple", "turn on the camera", "what do you see?", "who is Mister X?".

## How it works

```mermaid
flowchart LR
    U["Commander<br/>voice or text"] --> W["Web console<br/>browser"]
    W --> S["FastAPI server<br/>server.py on Raspberry Pi 5"]
    M["Jabra microphone"] --> WH["whisper.cpp<br/>speech to text"] --> S
    S --> R{"Kind of request"}
    R -->|movement, lights, camera| V["Python validation<br/>wing_control, light_control, camera"]
    V --> H["SG90 servos<br/>RGB LEDs"]
    R -->|question or chat| A["ace_agent.py<br/>lore notes + Claude Haiku 5.5"]
    C["IMX500 camera"] --> Y["YOLO11n (NCNN)<br/>detection and lock"] --> S
    A --> T["Fish Audio<br/>text to speech"]
    V --> T
    T --> SP["Jabra speaker"]
```

**The language model never drives hardware directly.** Movement and light orders are parsed and validated by Python code (allowed device, allowed angle range) and only then executed. Questions go to the language model together with the lore notes and a short note about what the camera sees at that moment.

## Repository layout

| Folder | Contents |
|---|---|
| `WebServer/` | The main program: FastAPI server, voice input and output, camera with detection, servo and light control, and the web page in `static/`. |
| `Server/` | The language agent: `ace_agent.py` (Claude client, lore search, answer cache), lore notes in `knowledge/`, tools for the optional local model. |
| `Model/` | Trained YOLO11n weights (`zoe3_v2/weights/best.pt`) with training curves and confusion matrix. |
| `Code/` | Earlier stand-alone scripts from the first prototype. |
| `Hardware/` | Hardware notes and wiring documentation. |
| `3D models/` | Fusion 360 sources and printable parts for the aircraft and the console box. |

## Hardware

| Part | Role | Connection |
|---|---|---|
| Raspberry Pi 5, 8 GB | Main computer | |
| Raspberry Pi AI Camera (Sony IMX500) | Video for detection | CSI camera port |
| Jabra Speak2 55 MS | Microphone and speaker | USB |
| SG90 servo 1 | Canard | GPIO17 (physical pin 11) |
| SG90 servo 2 | Canard | GPIO27 (physical pin 13) |
| RGB LED 1 | Engine light | R GPIO5, G GPIO26, B GPIO22 |
| RGB LED 2 | Engine light | R GPIO12, G GPIO6, B GPIO16 |

GPIO numbers are BCM numbers, not physical pin numbers. The airframe and console were printed on a Bambu Lab A1 in PLA, with TPU feet for the console box.

## Aircraft recognition model

- Model: YOLO11n (Ultralytics), fine-tuned from `yolo11n.pt`, 100 epochs, image size 640
- Classes: Darkstar, SU-57, F-22, F-35
- Data: frames extracted from our own videos of the 3D-printed models, labelled with YOLO-World and checked by hand. The last 20% of every video is used for validation.
- Validation results after the final epoch (`Model/zoe3_v2/results.csv`): precision 0.98, recall 0.93, mAP50 0.97, mAP50-95 0.80

The model works best on plain light backgrounds, because most training videos were filmed that way. On the Pi it runs in NCNN format. Create it from the weights with:

```bash
yolo export model=Model/zoe3_v2/weights/best.pt format=ncnn imgsz=640
```

## Setup on Raspberry Pi 5

Tested on Raspberry Pi OS (64-bit).

```bash
sudo apt update
sudo apt install -y python3-picamera2 python3-lgpio alsa-utils ffmpeg git
git clone https://github.com/LOGAN3000GTX/Z.O.E.-project-LLM.git
cd Z.O.E.-project-LLM
python3 -m venv --system-site-packages venv
source venv/bin/activate
pip install fastapi uvicorn pydantic gpiozero ultralytics ncnn fish-audio-sdk
```

Speech recognition needs [whisper.cpp](https://github.com/ggerganov/whisper.cpp) built on the Pi with a model file. Set `ZOE_WHISPER` and `ZOE_WMODEL` if it is not in `~/zoe/whisper.cpp`.

### API keys

Keys are **not** stored in this repository. Create a file `WebServer/.env` on the Pi (it is listed in `.gitignore`):

```
ANTHROPIC_API_KEY=your_claude_key
FISH_API_KEY=your_fish_audio_key
```

### Run

```bash
cd WebServer
export ZOE_ACE_DIR=../Server
export ZOE_YOLO=../Model/zoe3_v2/weights/best_ncnn_model
python3 server.py
```

Open `http://<address of the Pi>:8000` in a browser on the same network. To try the software without servos connected: `ZOE_SERVO_DRY_RUN=1 python3 server.py`.

### Main settings

| Variable | Default | Meaning |
|---|---|---|
| `ZOE_ACE_DIR` | `~/zoe/ace-combat-pi-llm` | Folder with `ace_agent.py` and `knowledge/` |
| `ZOE_YOLO` | `~/zoe/best_ncnn_model` | NCNN model folder or a `.pt` file |
| `ZOE_YOLO_CONF` | `0.5` | Minimum detection confidence |
| `ZOE_LANG` | `auto` | Speech language: `auto`, `ru` or `en` |
| `ZOE_MIC`, `ZOE_SPEAKER` | `plughw:CARD=MS,DEV=0` | ALSA devices of the Jabra (see `arecord -l`, `aplay -l`) |
| `ZOE_VOICE_ON` | `pi` | Where the voice plays: `pi` or `browser` |
| `ZOE_LOCK_SOUND` | `1` | Lock tone: `pi`, `browser` or `0` |
| `ZOE_WIKI` | `0` | `1` lets ZOE look things up on the Ace Combat wiki (web search, extra cost) |
| `ACE_CLAUDE_MODEL` | `claude-haiku-5-5` | Claude model |

Without `ANTHROPIC_API_KEY` the agent falls back to a local model served by llama.cpp. See `Server/README.md`.

## Limitations

- Conversation and the ZOE voice need an internet connection (Claude API and Fish Audio). Speech recognition and aircraft detection run on the Pi.
- The detector knows only the four trained aircraft and is less reliable on busy or dark backgrounds.
- A spoken confirmation reports that a command was accepted and sent. The servo shaft position is not measured.
- The public website is a showcase. Real servos and lights are controlled from the web console served by the Pi.

## Acknowledgements

Ace Combat and Z.O.E. are the property of Bandai Namco Entertainment. This is a non-commercial student project and is not affiliated with or endorsed by Bandai Namco.
