"""ZOE HMI: browser -> FastAPI -> lore notes Claude .
 
Same web page, microphone (Jabra) and Fish Audio voice as before.
Movement orders ("поверни крыло 1 на 90") go to wing_control.py, which validates them
before any servo moves. Everything else goes to the lore agent.
 
Backend choice: Claude if ANTHROPIC_API_KEY is set (in the environment or in the ace-ai env file),
otherwise the local llama-server.
 
Start order on the Pi:
  1) cd ~/zoe/ace-combat-pi-llm && ./start_server.sh      (only if you use the local model)
  2) python3 server.py                                     (web page on :8000)
 
Testing without servo hardware:  ZOE_SERVO_DRY_RUN=1 python3 server.py
"""
 
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
import asyncio
import json
import mimetypes
import os
import subprocess
import sys
import tempfile
import threading
import time
 
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
 
HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
 
# voice_io.py lives in the parent folder (python_code/), next to Zoe_voice_betty_rpi.py.
sys.path.insert(0, str(HERE.parent))
from voice_io import record_and_transcribe, tts_wav  # noqa: E402
 
# The agent project. Default: ~/zoe/ace-combat-pi-llm  (change with ZOE_ACE_DIR=...)
ACE_DIR = Path(os.getenv("ZOE_ACE_DIR", str(Path.home() / "zoe" / "ace-combat-pi-llm"))).expanduser()
sys.path.insert(0, str(ACE_DIR))
import ace_agent as A  # noqa: E402
 
import wing_control as W  # noqa: E402
import light_control as L
from servo_control import ServoController  # noqa: E402
from engine import close_rgb as rgb_close

try:
    import laser_control as LC
except Exception as error:   # no laser module or no laser hardware: ZOE still works
    LC = None
    print(f"[warning] laser is off: {error}", flush=True)

from camera import camera, handle_camera
 
# server.py does not run ace_agent's main(), so load the API key files here.
A.load_env_file(Path.home() / ".config" / "ace-ai" / "env", ACE_DIR / ".env", HERE / ".env")
 
LLM_URL = os.getenv("ZOE_LLM_URL", "http://127.0.0.1:8080")
# Where ZOE's voice plays: "pi" = Jabra/speaker on the Raspberry Pi (aplay), "browser" = the device with the web page.
VOICE_ON = os.getenv("ZOE_VOICE_ON", "pi").strip().lower()
SPEAKER = os.getenv("ZOE_SPEAKER", "plughw:CARD=MS,DEV=0")   # see `aplay -l`; same device as engine.py
MAX_TOKENS = int(os.getenv("ZOE_MAX_TOKENS", "160"))
SERVO_DRY_RUN = os.getenv("ZOE_SERVO_DRY_RUN") == "1"
 
# Short and fixed, so llama-server can cache it. Facts live in knowledge/*.md, not here.
ZOE_PROMPT = (
    "You are ZOE, the onboard AI of a tabletop robotic aircraft project inspired by Ace Combat. "
    "Speak like a calm, friendly flight AI talking to the commander. "
    "Answer using the lore notes given with the question. "
    "If the notes do not contain the answer, say you have no data on that yet. "
    "Answer in the same language as the question (English or Russian), "
    "in 1-3 short sentences, with no preamble."
)
# Used with Claude. The lore notes are appended to this prompt (and cached by Anthropic).
ZOE_CLAUDE_PROMPT = (
    "You are ZOE, the onboard AI of a tabletop robotic aircraft project inspired by Ace Combat. "
    "You run on a Raspberry Pi; your answers are spoken aloud. "
    "Speak like a calm, friendly flight AI talking to the commander.\n"
    "- The lore notes are the commander's own verified notes about Ace Combat and this project: "
    "use them first, and prefer them when they disagree with what you remember.\n"
    "- If the notes don't cover an Ace Combat question, answer from your own knowledge of the series and "
    "say briefly when you are not sure. Your own knowledge ends in mid-2026, so for later games (such as "
    "the story of Ace Combat 8: Wings of Theve) rely on the notes and say so if they lack the answer.\n"
    "- A note like [Camera right now: F-22 (91%)] comes from your own camera and lists the aircraft "
    "models in front of you. Use it when the commander asks about 'this aircraft' or what you see; "
    "otherwise ignore it. Never read the brackets or the percentages aloud.\n"
    "- You may also talk freely about any other topic, like a helpful companion: small talk, "
    "explanations, advice. Stay in character as ZOE.\n"
    "- Answer in the same language as the commander, in 1-4 short sentences, plain text with no lists, "
    "no markdown and no preamble."
)
# ZOE_WIKI=1 lets Claude search the Ace Combat wiki (Acepedia) when notes and memory are not enough.
WIKI_DOMAINS = [d.strip() for d in os.getenv("ZOE_WIKI_DOMAINS", "acecombat.fandom.com").split(",") if d.strip()]

WIKI_ON = os.getenv("ZOE_WIKI", "0").strip() == "1"

ZOE_WIKI_PROMPT = (
    "\n- You have a web_search tool that searches only the Ace Combat wiki (Acepedia). Use it only for "
    "Ace Combat questions when the notes and your own knowledge are not enough, or when you are unsure "
    "of a specific fact such as a name, date or number. Do not search for small talk or other topics. "
    "Never say that you are searching and write nothing before the search: give only the final answer. "
    "When you used the wiki, end with a short source note: 'Source: Acepedia.' or 'Источник: Acepedia.'"
)
IDENTITY_RE = A.re.compile(r"^\s*(who are you|what are you|кто ты|ты кто|что ты такое)\b[\s?!.]*$", A.re.I)
 
IDENTITY_ANSWER = ("I am ZOE, the onboard AI of this Ace Combat-inspired tabletop aircraft project. "
                   "I run on a Raspberry Pi and answer from my lore notes.")
 
IDENTITY_ANSWER_RU = ("Я ZOE, бортовой ИИ этого настольного проекта самолёта по мотивам Ace Combat. "
                      "Я работаю на Raspberry Pi и отвечаю по своим заметкам.")
 
A.NO_LORE_ANSWER = "I have no data on that yet, commander. Add it to my lore notes and ask again."
A.NO_LORE_ANSWER_RU = "У меня пока нет данных об этом, командир. Добавь это в мои заметки и спроси снова."

A.GREETING_ANSWER = "ZOE online. Standing by, commander. Ask me about Ace Combat or our project."
A.GREETING_ANSWER_RU = "ZOE на связи. Жду приказов, командир. Спрашивай про Ace Combat или наш проект."
 
 
class SpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    turn: int = 0   # one number per answer (newer answer = bigger number)
    seq: int = 0    # sentence number inside the answer: 0, 1, 2...
 
 
class PiSpeaker:
    """Plays sentences on the Pi in the right order, even though Fish Audio makes them in parallel."""
 
    def __init__(self, device: str):
        self.device = device
        self.cond = threading.Condition()
        self.turn = 0
        self.next_seq = 0
        self.proc = None
 
    def _start_turn_if_newer(self, turn):
        if turn > self.turn:                      # a new answer: forget and silence the old one
            self.turn, self.next_seq = turn, 0
            self._kill()
            self.cond.notify_all()
 
    def _kill(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
 
    def stop(self, turn: int = 0):
        """Silence older answers. `turn` is the page's new answer number (0 = just stop)."""
        with self.cond:
            new_turn = turn if turn else self.turn + 1
            if new_turn > self.turn:               # everything queued for older turns is dropped
                self.turn, self.next_seq = new_turn, 0
            self._kill()
            self.cond.notify_all()
 
    def play(self, turn: int, seq: int, wav: Path | None):
        """wav=None means synthesis failed: just give the next sentence its turn."""
        with self.cond:
            self._start_turn_if_newer(turn)
            ok = self.cond.wait_for(lambda: turn != self.turn or seq <= self.next_seq, timeout=60)
            if turn != self.turn or not ok:
                return False
            if wav is not None:
                self.proc = subprocess.Popen(["aplay", "-q", "-D", self.device, str(wav)],
                                             stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
                proc = self.proc
            else:
                proc = None
        played = True
        if proc is not None:
            try:
                _, err = proc.communicate(timeout=60)
                if proc.returncode not in (0, -9):
                    print(f"aplay error: {err.decode(errors='replace').strip()}", flush=True)
                    played = False
            except subprocess.TimeoutExpired:
                proc.kill()
        with self.cond:
            if turn == self.turn and seq == self.next_seq:
                self.next_seq += 1
                self.cond.notify_all()
        return played
 
 
class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=12000)
 
 
class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=4000)
    history: list[Message] = Field(default_factory=list, max_length=12)
    stream: bool = False
 
    @field_validator("message")
    @classmethod
    def meaningful_message(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Message cannot be blank.")
        return value
 
    @model_validator(mode="after")
    def valid_history(self):
        if len(self.history) % 2:
            raise ValueError("History must contain complete user/assistant pairs.")
        return self
 
 
def make_agent() -> A.AceAgent:
    if os.environ.get("ANTHROPIC_API_KEY"):
        client = A.ClaudeClient(model=os.getenv("ACE_CLAUDE_MODEL", "claude-haiku-5-5"))
        prompt = ZOE_CLAUDE_PROMPT
        if WIKI_ON:
            client.web_domains = WIKI_DOMAINS
            prompt += ZOE_WIKI_PROMPT
        strict = False        # no instant "no data" reply: Claude may use its own knowledge
        notes = A.LoreIndex(ACE_DIR / "knowledge").notes
        kb_chars = sum(len(n["text"]) + len(n["title"]) for n in notes)
        kb_mode = "full" if kb_chars / 3 < 80_000 else "rag"   # ~3 chars per token; stay under 100K
    else:
        client = A.LlamaClient(LLM_URL)
        prompt, strict, kb_mode = ZOE_PROMPT, True, "rag"
    return A.AceAgent(
        kb_dir=ACE_DIR / "knowledge",
        client=client,
        max_tokens=MAX_TOKENS,
        system_prompt=prompt,
        strict=strict,
        kb_mode=kb_mode,
        cache_path=ACE_DIR / ".answer_cache_zoe.json",
    )
 
 
def create_app():
    agent = make_agent()
    speaker = PiSpeaker(SPEAKER)
    servos = ServoController(dry_run=SERVO_DRY_RUN)   # opens no GPIO until the first move
    angles = {sid: None for sid in servos.config}     # last commanded angle; None = unknown
 
    def llm_complete(system, user):
        """Non-streaming call for the servo planner, built on the streaming client."""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        return "".join(agent.client.stream_chat(messages, max_tokens=200, temperature=0.0))
 
    @asynccontextmanager
    async def lifespan(app):
        app.state.generation_lock = asyncio.Lock()
        # Pre-load the fixed prompt into the model's cache, so the first answer is fast too.
        try:
            await asyncio.to_thread(agent.warmup)
        except A.LLMServerError as error:
            print(f"[warning] warmup failed: {error}", flush=True)
        yield
        camera.stop()
        servos.close()
        rgb_close()
 
    app = FastAPI(title="ZOE HMI", version="0.4.0", lifespan=lifespan)
 
    @app.middleware("http")
    async def local_browser_requests(request: Request, call_next):
        if request.method == "POST" and request.url.path == "/api/chat":
            origin = request.headers.get("origin")
            expected = f"{request.url.scheme}://{request.url.netloc}"
            if origin and origin != expected:
                return JSONResponse({"detail": "Requests from another website are not allowed."}, status_code=403)
            if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                return JSONResponse({"detail": "A JSON request is required."}, status_code=415)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        elif request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response
 
    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, _error):
        return JSONResponse({"detail": "Check your message (1-4000 characters), or start a new conversation."},
                            status_code=422)
 
    @app.get("/", include_in_schema=False)
    async def index():
        return FileResponse(STATIC / "index.html")
 
    @app.get("/api/status")
    async def status(request: Request):
        # Field names kept as before ("ollama_connected") so the page needs no changes.
        if request.app.state.generation_lock.locked():
            ok = True    # an answer is streaming right now: the model is clearly alive, don't disturb it
        else:
            ok = await asyncio.to_thread(agent.client.healthy)
        model = await asyncio.to_thread(agent.client.model_name) if ok else "llama-server"
        return {
            "ready": ok, "ollama_connected": ok, "model": model, "timeout_seconds": 60, "voice": VOICE_ON,
            "message": (f"ZOE is ready. {len(agent.index.notes)} lore notes loaded." if ok else
                        "The language model is not responding. Check the Claude key or ./start_server.sh."),
        }
 
    def run_agent(body: ChatRequest, loop, queue):
 
        def put(event):
            loop.call_soon_threadsafe(queue.put_nowait, event)
        started = time.monotonic()
        
        try:
 
            camera_reply = handle_camera(body.message)
            if camera_reply is not None:
                put({"type": "token", "text": camera_reply})
                put({"type": "done", "model": "ZOE", "truncated": False,
                     "elapsed_seconds": round(time.monotonic() - started, 1), "sources": []})
                return
 
            laser_reply = LC.handle_laser(body.message) if LC else None
            if laser_reply is not None:
                put({"type": "token", "text": laser_reply})
                put({"type": "done", "model": "ZOE", "truncated": False,
                     "elapsed_seconds": round(time.monotonic() - started, 1), "sources": []})
                return 
 
            light_reply = L.handle_light(body.message)
            if light_reply is not None:
                put({"type": "token", "text": light_reply})
                put({"type": "done", "model": "ZOE", "truncated": False,
                     "elapsed_seconds": round(time.monotonic() - started, 1), "sources": []})
                return
 
            # Movement orders go to the servo planner, not to the lore agent.
            if W.looks_like_motion(body.message):
                reply = W.plan_and_move(body.message, servos, angles, llm_complete)
                put({"type": "token", "text": reply})
                put({"type": "done", "model": "ZOE", "truncated": False,
                     "elapsed_seconds": round(time.monotonic() - started, 1), "sources": []})
                return
 
            # The page sends the conversation; the agent only needs the last exchange for follow-ups.
            if len(body.history) >= 2:
                agent.history = [(body.history[-2].content, body.history[-1].content)]
            else:
                agent.history = []
            if IDENTITY_RE.match(body.message):        # "who are you?" has no searchable words
                put({"type": "token", "text": IDENTITY_ANSWER_RU if A.is_russian(body.message) else IDENTITY_ANSWER})
                put({"type": "done", "model": "ZOE", "truncated": False, "elapsed_seconds": 0.0, "sources": []})
                return
            free_chat = (isinstance(agent.client, A.ClaudeClient) and agent.kb_mode == "full"
                         and not A._GREETING_RE.match(body.message))
            if free_chat:
                messages = [{"role": "system", "content": agent.system_prompt}]
                messages += [{"role": m.role, "content": m.content} for m in body.history]
                question = body.message
                seen = camera.seen() if hasattr(camera, "seen") else []   # aircraft the camera sees now
                if seen:
                    question += "\n\n[Camera right now: " + ", ".join(seen) + "]"
                messages.append({"role": "user", "content": question})
                for piece in agent.client.stream_chat(messages, MAX_TOKENS, web=WIKI_ON):
                    put({"type": "token", "text": piece})
                put({"type": "done", "model": agent.client.model_name(), "truncated": False,
                     "elapsed_seconds": round(time.monotonic() - started, 1), "sources": []})
                return
            for piece in agent.ask_stream(body.message, use_history=True):
                put({"type": "token", "text": piece})
            put({"type": "done", "model": agent.client.model_name(), "truncated": False,
                 "elapsed_seconds": round(time.monotonic() - started, 1),
                 "sources": agent.last.get("sources", [])})
        except A.LLMServerError as error:
            put({"type": "error", "status": 503, "detail": str(error)})
        except Exception as error:  # never leave the page waiting
            put({"type": "error", "status": 502, "detail": f"ZOE agent error: {error}"})
        finally:
            put(None)
 
    async def events(body: ChatRequest):
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        threading.Thread(target=run_agent, args=(body, loop, queue), daemon=True).start()
        while True:
            event = await queue.get()
            if event is None:
                return
            yield event
 
    @app.post("/api/chat")
    async def chat(body: ChatRequest, request: Request):
        lock = request.app.state.generation_lock
        if lock.locked():
            raise HTTPException(429, "ZOE is answering another request. Please try again shortly.")
        await lock.acquire()
 
        if body.stream:
            async def stream_events():
                try:
                    async for event in events(body):
                        yield json.dumps(event, ensure_ascii=False) + "\n"
                finally:
                    lock.release()
            return StreamingResponse(stream_events(), media_type="application/x-ndjson")
 
        try:
            chunks = []
            async for event in events(body):
                if event["type"] == "token":
                    chunks.append(event["text"])
                elif event["type"] == "error":
                    raise HTTPException(event["status"], event["detail"])
            return {"reply": "".join(chunks).strip(), "model": "ZOE", "truncated": False}
        finally:
            lock.release()
 
    @app.post("/api/listen")
    async def listen():
        try:
            text = await asyncio.to_thread(record_and_transcribe)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            raise HTTPException(500, "Не удалось записать с микрофона Pi. Проверь Jabra и ZOE_MIC.") from error
        return {"text": text}
 
    @app.post("/api/speak")
    async def speak(body: SpeakRequest):
        if VOICE_ON == "pi":
            def work_on_pi():
                with tempfile.TemporaryDirectory(prefix="zoe-pi-tts-") as folder:
                    try:
                        wav = tts_wav(body.text, Path(folder) / "reply.wav")
                    except Exception as error:
                        speaker.play(body.turn, body.seq, None)   # don't block the next sentences
                        raise error
                    return speaker.play(body.turn, body.seq, wav)
            try:
                played = await asyncio.to_thread(work_on_pi)
            except Exception as error:
                raise HTTPException(502, "Fish Audio не ответила. Проверь ключ и интернет на Pi.") from error
            return {"played_on": "pi", "played": played}
 
        def work():
            with tempfile.TemporaryDirectory(prefix="zoe-web-tts-") as folder:
                return tts_wav(body.text, Path(folder) / "reply.wav").read_bytes()
        try:
            wav = await asyncio.to_thread(work)
        except Exception as error:
            raise HTTPException(502, "Fish Audio не ответила. Проверь ключ и интернет на Pi.") from error
        return Response(content=wav, media_type="audio/wav")
 
    @app.post("/api/speak/stop")
    async def speak_stop(request: Request):
        try:
            turn = int((await request.json()).get("turn", 0))
        except Exception:
            turn = 0
        speaker.stop(turn)
        return {"stopped": True}
 
    @app.get("/api/camera/status")
    async def camera_status():
        return {"on": camera.is_on, "error": camera.error}
 
    @app.get("/api/camera/stream")
    def camera_stream():
        if not camera.is_on:
            raise HTTPException(409, "Camera is off. Say 'turn on camera'.")
        return StreamingResponse(camera.mjpeg(), media_type="multipart/x-mixed-replace; boundary=frame")
 
    mimetypes.add_type("text/javascript", ".js")
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
 
 
app = create_app()
 
 
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
 