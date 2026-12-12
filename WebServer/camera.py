"""ZOE camera: Raspberry Pi AI Camera (IMX500 used as a normal camera) + your YOLO model.

Used by server.py:
    camera.is_on, camera.error, camera.mjpeg(), camera.stop(), camera.seen()
    handle_camera(text) -> reply text for camera orders, or None for anything else

Voice / text orders:
    "включи камеру" / "turn on the camera"      start the camera and the detector
    "выключи камеру" / "turn off the camera"    stop
    "что ты видишь?" / "what do you see?"       list the aircraft in view

Settings (environment variables, all optional):
    ZOE_YOLO=~/zoe/best_ncnn_model   exported model folder (or a .pt file)
    ZOE_YOLO_CONF=0.5                minimum confidence
    ZOE_YOLO_IMGSZ=640               must match the size used at export
    ZOE_CAM_SIZE=1280x720            camera picture size
    ZOE_LOCK_SOUND=1                 0 = no target sounds
    ZOE_SPEAKER=plughw:CARD=MS,DEV=0 where the sounds play (same device as ZOE's voice)
"""

import math
import os
import re
import struct
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path

MODEL_PATH = Path(os.getenv("ZOE_YOLO", str(Path.home() / "zoe" / "best_ncnn_model"))).expanduser()
CONF = float(os.getenv("ZOE_YOLO_CONF", "0.5"))
IMGSZ = int(os.getenv("ZOE_YOLO_IMGSZ", "640"))
WIDTH, HEIGHT = (int(v) for v in os.getenv("ZOE_CAM_SIZE", "1280x720").lower().split("x"))
LOCK_SECONDS = 1.5          # the same aircraft held in view this long = "LOCK"
GREEN, RED = (80, 255, 120), (60, 60, 255)   # BGR
LOST_SECONDS = 0.6          # the target may vanish this long (blur, one bad frame) without losing the lock
SOUND_ON = os.getenv("ZOE_LOCK_SOUND", "1").strip() != "0"
SPEAKER = os.getenv("ZOE_SPEAKER", "plughw:CARD=MS,DEV=0")

# Sounds are made here from plain tones: (frequency in Hz, seconds); 0 Hz = silence.
SOUNDS = {
    "scan": [(880, 0.07)],                                               # a target appeared
    "lock": [(1320, 0.07), (0, 0.05)] * 3 + [(1760, 0.45)],              # target locked
}
_sound_files = {}


def _sound_file(name: str) -> str:
    if name not in _sound_files:
        rate, frames = 44100, bytearray()
        for frequency, seconds in SOUNDS[name]:
            count = int(rate * seconds)
            for i in range(count):
                fade = min(1.0, i / 200, (count - i) / 200)       # soft edges: no clicks
                value = math.sin(2 * math.pi * frequency * i / rate) * fade if frequency else 0.0
                frames += struct.pack("<h", int(value * 14000))
        path = Path(tempfile.gettempdir()) / f"zoe-{name}.wav"
        with wave.open(str(path), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(rate)
            out.writeframes(bytes(frames))
        _sound_files[name] = str(path)
    return _sound_files[name]


def play_sound(name: str):
    """Plays a short tone on the Pi without waiting. Skipped while ZOE is talking (the speaker is busy)."""
    if not SOUND_ON:
        return
    try:
        if subprocess.run(["pgrep", "-x", "aplay"], capture_output=True).returncode == 0:
            return
        subprocess.Popen(["aplay", "-q", "-D", SPEAKER, _sound_file(name)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as error:      # sound is a decoration: never let it stop the camera
        print(f"[warning] target sound failed: {error}", flush=True)


class Camera:
    def __init__(self):
        self.is_on = False
        self.error = None
        self._thread = None
        self._picam = None
        self._model = None
        self._model_state = "not loaded"      # not loaded / loading / ready / failed: ...
        self._frame_ready = threading.Condition()
        self._jpeg = None
        self._frame_id = 0
        self._seen = []                        # [(name, confidence)], best first
        self._seen_at = 0.0
        self._lock_name, self._lock_since = None, 0.0
        self._target_seen_at, self._lock_sounded, self._scan_sound_at = 0.0, False, 0.0

    # ------------------------------------------------------------------ control
    def start(self) -> bool:
        if self.is_on:
            return True
        self.error = None
        try:
            from picamera2 import Picamera2
            self._picam = Picamera2()
            # "RGB888" gives frames in the colour order OpenCV and YOLO expect.
            self._picam.configure(self._picam.create_preview_configuration(
                main={"format": "RGB888", "size": (WIDTH, HEIGHT)}))
            self._picam.start()
        except Exception as error:
            self.error = f"camera did not start: {error}"
            self._close_camera()
            return False
        self.is_on = True
        if self._model is None and self._model_state != "loading":
            self._model_state = "loading"
            threading.Thread(target=self._load_model, daemon=True).start()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self.is_on = False
        thread, self._thread = self._thread, None
        if thread and thread is not threading.current_thread():
            thread.join(timeout=3)
        self._close_camera()
        with self._frame_ready:
            self._jpeg, self._seen = None, []
            self._frame_ready.notify_all()

    def _close_camera(self):
        picam, self._picam = self._picam, None
        if picam is not None:
            for action in (picam.stop, picam.close):
                try:
                    action()
                except Exception:
                    pass

    def _load_model(self):
        """Loading takes several seconds on the Pi, so the video starts first and boxes appear later."""
        try:
            if not MODEL_PATH.exists():
                raise FileNotFoundError(f"{MODEL_PATH} not found (set ZOE_YOLO)")
            from ultralytics import YOLO
            self._model = YOLO(str(MODEL_PATH), task="detect")
            self._model_state = "ready"
        except Exception as error:
            self._model_state = f"failed: {error}"
            print(f"[warning] YOLO model is off: {error}", flush=True)

    # ------------------------------------------------------------------ frames
    def _loop(self):
        import cv2
        while self.is_on:
            try:
                frame = self._picam.capture_array()
            except Exception as error:
                self.error = f"camera stopped: {error}"
                self.is_on = False
                break
            seen = []
            model = self._model
            if model is not None:
                try:
                    result = model.predict(frame, conf=CONF, imgsz=IMGSZ, verbose=False)[0]
                    boxes = sorted(result.boxes, key=lambda b: float(b.conf[0]), reverse=True)
                    for box in boxes:
                        name = result.names[int(box.cls[0])]
                        confidence = float(box.conf[0])
                        seen.append((name, confidence))
                    self._update_lock(seen)
                    for box in boxes:
                        self._draw(cv2, frame, box, result.names)
                except Exception as error:
                    self._model, self._model_state = None, f"failed: {error}"
                    print(f"[warning] YOLO stopped: {error}", flush=True)
            else:
                note = "DETECTOR LOADING..." if self._model_state == "loading" else "DETECTOR OFF"
                cv2.putText(frame, note, (16, 36), cv2.FONT_HERSHEY_SIMPLEX, 0.8, GREEN, 2)
            ok, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
            if not ok:
                continue
            with self._frame_ready:
                self._jpeg = jpeg.tobytes()
                self._frame_id += 1
                self._seen, self._seen_at = seen, time.time()
                self._frame_ready.notify_all()

    def _update_lock(self, seen):
        now = time.time()
        top = seen[0][0] if seen else None
        if top is not None and top == self._lock_name:
            self._target_seen_at = now                      # still tracking the same aircraft
        elif top is None:
            if self._lock_name and now - self._target_seen_at > LOST_SECONDS:
                self._lock_name, self._lock_sounded = None, False        # target lost
        else:                                               # a new aircraft
            self._lock_name, self._lock_since, self._target_seen_at = top, now, now
            self._lock_sounded = False
            if now - self._scan_sound_at > 3.0:
                self._scan_sound_at = now
                play_sound("scan")
        if self.locked() and not self._lock_sounded:
            self._lock_sounded = True
            play_sound("lock")

    def locked(self):
        """Name of the aircraft held in view long enough, or None."""
        if self._lock_name and time.time() - self._lock_since >= LOCK_SECONDS:
            return self._lock_name
        return None

    def _draw(self, cv2, frame, box, names):
        x1, y1, x2, y2 = (int(v) for v in box.xyxy[0].tolist())
        name = names[int(box.cls[0])]
        locked = name == self.locked()
        colour = RED if locked else GREEN
        cv2.rectangle(frame, (x1, y1), (x2, y2), colour, 2)
        label = f"{name} {float(box.conf[0]) * 100:.0f}%" + ("  LOCK" if locked else "")
        (text_w, text_h), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.7, 2)
        top = max(y1 - 10, text_h + 6)
        cv2.rectangle(frame, (x1, top - text_h - 6), (x1 + text_w + 8, top + 4), (0, 0, 0), -1)
        cv2.putText(frame, label, (x1 + 4, top), cv2.FONT_HERSHEY_SIMPLEX, 0.7, colour, 2)

    def mjpeg(self):
        """Video stream for the web page: sends each new frame once."""
        last = -1
        while self.is_on:
            with self._frame_ready:
                self._frame_ready.wait_for(lambda: self._frame_id != last or not self.is_on, timeout=2)
                if not self.is_on:
                    return
                if self._frame_id == last or self._jpeg is None:
                    continue
                last, jpeg = self._frame_id, self._jpeg
            yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"

    # ------------------------------------------------------------------ for the LLM
    def seen(self, max_age: float = 2.0) -> list[str]:
        """What is in view right now, e.g. ["F-22 (91%)"]. Empty when the camera is off or sees nothing."""
        if not self.is_on or time.time() - self._seen_at > max_age:
            return []
        best = {}
        for name, confidence in self._seen:
            best[name] = max(best.get(name, 0.0), confidence)
        return [f"{name} ({confidence * 100:.0f}%)" for name, confidence in best.items()]

    def detector_note(self) -> str:
        return self._model_state


camera = Camera()

_OFF_RE = re.compile(r"(выключи|отключи|останови|закрой|убери)\w*\s.{0,20}камер|"
                     r"\b(turn off|switch off|stop|close|disable)\b.{0,20}\bcamera|\bcamera off\b", re.I)
_ON_RE = re.compile(r"(включи|запусти|открой|активируй|покажи)\w*\s.{0,20}камер|"
                    r"\b(turn on|switch on|start|open|enable|show)\b.{0,20}\bcamera|\bcamera on\b", re.I)
_SEE_RE = re.compile(r"(что|кого)\s.{0,20}(видишь|видно|наблюдаешь)|кто перед тобой|(есть|видишь)\s.{0,10}цел|"
                     r"\bwhat (do|can) you see\b|\bwhat is in front\b|\bany targets?\b|\bdo you see\b", re.I)


def handle_camera(text: str):
    """Answers camera orders. Returns None when the message is not about the camera."""
    russian = bool(re.search(r"[а-яё]", text, re.I))
    if _OFF_RE.search(text):
        camera.stop()
        return "Камера выключена, командир." if russian else "Camera off, commander."
    if _ON_RE.search(text):
        if camera.start():
            return ("Камера включена. Сканирую воздушное пространство." if russian
                    else "Camera on. Scanning the airspace.")
        return (f"Камера не запустилась: {camera.error}" if russian
                else f"The camera did not start: {camera.error}")
    if _SEE_RE.search(text):
        if not camera.is_on:
            return ("Камера выключена. Скажи «включи камеру»." if russian
                    else "The camera is off. Say 'turn on the camera'.")
        if camera.detector_note() != "ready":
            return ("Детектор ещё загружается, подожди несколько секунд." if russian and camera.detector_note() == "loading"
                    else "The detector is still loading, give me a few seconds." if camera.detector_note() == "loading"
                    else ("Детектор не работает: " if russian else "The detector is off: ") + camera.detector_note())
        seen = camera.seen()
        if not seen:
            return "Целей не вижу, командир." if russian else "No targets in sight, commander."
        locked = camera.locked()
        if russian:
            return "Вижу: " + ", ".join(seen) + "." + (f" Цель {locked} захвачена." if locked else "")
        return "I see: " + ", ".join(seen) + "." + (f" Target {locked} locked." if locked else "")
    return None
