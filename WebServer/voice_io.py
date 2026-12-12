"""ZOE voice: microphone -> text (whisper.cpp on the Pi) and text -> speech (Fish Audio).
 
Settings (environment variables, all optional):
  ZOE_LANG=auto|ru|en     language you speak to ZOE (auto = whisper guesses; set it for best accuracy)
  ZOE_MIC=...             ALSA microphone, see `arecord -L`
  ZOE_MIC_MODE=auto|fixed auto = stop when you stop talking; fixed = always record 5 seconds
  ZOE_MIC_MAX=12          longest recording in seconds (auto mode)
  ZOE_WMODEL=...          whisper model file (ggml-base.bin is fast, ggml-small.bin is more accurate)
  ZOE_WHISPER_PROMPT=...  words whisper should expect (names from Ace Combat, your commands)
"""
 
import array
import math
import os
import re
import subprocess
import tempfile
import wave
from collections import deque
from pathlib import Path
 
from fishaudio import FishAudio
from fishaudio.types import TTSConfig
from fishaudio.utils import save
 
HOME = Path.home()
WHISPER = os.getenv("ZOE_WHISPER", str(HOME / "zoe/whisper.cpp/build/bin/whisper-cli"))
WMODEL = os.getenv("ZOE_WMODEL", str(HOME / "zoe/whisper.cpp/models/ggml-base.bin"))
VOICE_ID = "e9b940d92ce24f3fbb3919b273132b34"
TTS_MODEL = os.getenv("FISH_TTS_MODEL", "s2.1-pro-free")
MIC = os.getenv("ZOE_MIC", "plughw:CARD=MS,DEV=0")
 
LANG = os.getenv("ZOE_LANG", "auto").strip().lower() or "auto"
MIC_MODE = os.getenv("ZOE_MIC_MODE", "auto").strip().lower()
MIC_MAX_SECONDS = float(os.getenv("ZOE_MIC_MAX", "12"))
# Whisper spells these words correctly more often when it has seen them in the prompt.
WHISPER_PROMPT = os.getenv(
    "ZOE_WHISPER_PROMPT",
    "ZOE, Ace Combat, Strangereal, Darkstar, Falken, Su-57, F-22, F-35, J-20, Pixy, Cipher, Mobius, "
    "Trigger, Razgriz, Belka, Osea, Erusea, Stonehenge. Зои, Эйс Комбат, крыло, серво, лазер, камера, двигатели.",
)
 
RATE = 48000                 # the Jabra records best at its own rate; ffmpeg converts to 16 kHz for whisper
CHUNK_SECONDS = 0.05
CHUNK_BYTES = int(RATE * CHUNK_SECONDS) * 2
 
 
def to_whisper_wav(src: Path) -> Path:
    dst = src.with_name(src.stem + "-16k.wav")
    subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-i", str(src), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(dst)],
        check=True, capture_output=True, text=True, timeout=60,
    )
    return dst
 
 
def clean_transcript(text: str) -> str:
    """Remove whisper's notes such as [BLANK_AUDIO] or (music) and join the lines."""
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*", " ", text)
    return " ".join(text.split())
 
 
def transcribe_file(wav: Path) -> str:
    prefix = wav.with_suffix("")
    base = [WHISPER, "-m", WMODEL, "-f", str(wav), "-nt", "-l", LANG, "-otxt", "-of", str(prefix)]
    attempts = [base + ["--prompt", WHISPER_PROMPT], base] if WHISPER_PROMPT else [base]
    for number, command in enumerate(attempts, start=1):
        try:
            subprocess.run(command, check=True, capture_output=True, text=True, timeout=120)
            break
        except subprocess.CalledProcessError:
            if number == len(attempts):      # an old whisper build may not know --prompt: retried without it
                raise
    return clean_transcript(Path(f"{prefix}.txt").read_text(encoding="utf-8"))
 
 
def tts_wav(text: str, out: Path) -> Path:
    tts = FishAudio(api_key=os.environ["FISH_API_KEY"].strip())
    audio = tts.tts.convert(
        text=text, reference_id=VOICE_ID, model=TTS_MODEL,
        config=TTSConfig(format="wav", sample_rate=44100),
    )
    save(audio, str(out))
    return out
 
 
def _loudness(chunk: bytes) -> float:
    samples = array.array("h")
    samples.frombytes(chunk[: len(chunk) // 2 * 2])
    samples = samples[::4]                     # every 4th sample is enough to measure loudness
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))
 
 
def capture_until_silence(chunks, chunk_seconds=CHUNK_SECONDS, max_seconds=MIC_MAX_SECONDS,
                          start_timeout=5.0, end_silence=1.0, min_threshold=250.0, preroll_seconds=2.0):
    """Keeps audio from the moment recording starts until ~1 s after you stop talking.
 
    `chunks` is an iterator of raw 16-bit mono audio pieces. Returns (audio bytes, spoke?).
    Nothing said before the loud part is thrown away (up to 2 s is kept), so quiet first words survive.
    The noise level is tracked all the time (the quietest recent moment), so it is right even
    when you start talking at once; a click shorter than 0.3 s does not count as speech.
    """
    preroll = deque(maxlen=max(1, int(preroll_seconds / chunk_seconds)))
    kept, floor = [], None
    speaking, silence, loud, elapsed = False, 0.0, 0.0, 0.0
    for chunk in chunks:
        elapsed += chunk_seconds
        level = _loudness(chunk)
        floor = level if floor is None else min(floor * 1.01, level)
        floor = max(floor, 20.0)
        threshold = min(max(min_threshold, 3.0 * floor), 1500.0)
        if not speaking:
            preroll.append(chunk)
            if level > threshold:
                speaking, silence, loud = True, 0.0, chunk_seconds
                kept = list(preroll)
            elif elapsed >= start_timeout:
                break
        else:
            kept.append(chunk)
            if level > threshold:
                silence = 0.0
                loud += chunk_seconds
            else:
                silence += chunk_seconds
                if silence >= end_silence:
                    if loud >= 0.3:
                        break
                    speaking = False            # it was only a click or a bump: keep listening
                    preroll.clear()
                    preroll.extend(kept[-preroll.maxlen:])
                    kept = []
        if elapsed >= max_seconds:
            break
    return b"".join(kept), speaking and loud >= 0.3
 
 
def _record_auto(raw: Path) -> bool:
    command = ["arecord", "-q", "-D", MIC, "-t", "raw", "-f", "S16_LE", "-r", str(RATE), "-c", "1"]
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    got_audio = False
 
    def chunks():
        nonlocal got_audio
        while True:
            data = proc.stdout.read(CHUNK_BYTES)
            if len(data) < CHUNK_BYTES:
                return
            got_audio = True
            yield data
 
    try:
        audio, spoke = capture_until_silence(chunks())
    finally:
        proc.terminate()
        try:
            _, error = proc.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            _, error = proc.communicate()
    if not got_audio:                # the microphone did not open: wrong ZOE_MIC or the Jabra is busy
        raise subprocess.CalledProcessError(proc.returncode or 1, command, stderr=error)
    if not spoke:
        return False
    with wave.open(str(raw), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(audio)
    return True
 
 
def _record_fixed(raw: Path, seconds: int) -> bool:
    subprocess.run(
        ["arecord", "-q", "-D", MIC, "-t", "wav", "-f", "S16_LE",
         "-r", str(RATE), "-c", "1", "-d", str(seconds), str(raw)],
        check=True, capture_output=True, text=True, timeout=seconds + 15,
    )
    return True
 
 
def record_and_transcribe(seconds: int = 5) -> str:
    """Record from the microphone attached to the Pi (e.g. Jabra) and return the text.
 
    Auto mode stops by itself about a second after you finish talking. Returns "" if nobody spoke.
    """
    with tempfile.TemporaryDirectory(prefix="zoe-mic-") as folder:
        raw = Path(folder) / "mic.wav"
        spoke = _record_fixed(raw, seconds) if MIC_MODE == "fixed" else _record_auto(raw)
        if not spoke:
            return ""
        return transcribe_file(to_whisper_wav(raw))
 