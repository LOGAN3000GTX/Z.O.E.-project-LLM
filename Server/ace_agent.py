#!/usr/bin/env python3
"""
ACE-AI: an Ace Combat lore agent for Raspberry Pi 5.

Pure Python standard library - nothing to pip install. Two "brains":
  * Claude (Anthropic API, over the internet) - smartest, knows the series, answers in your language
  * a local model via llama-server (llama.cpp) - fully offline
The backend is picked automatically: Claude if ANTHROPIC_API_KEY is set, otherwise local.

What happens to every question (fastest path first):
  1. router         greetings -> instant canned reply, no LLM
  2. answer cache   same question asked before -> instant answer from disk
  3. retrieval      BM25 search finds the most relevant lore notes (~1 ms)
  4. guard          no lore note matches -> "not in my notes" instantly (no hallucination)
  5. small prompt   fixed system prompt (KV-cached by llama-server) + few notes + question
  6. streaming      words are printed as soon as the model produces them

Usage:
  python3 ace_agent.py                      interactive chat
  python3 ace_agent.py --ask "Who is Pixy?" one question, then exit
  python3 ace_agent.py --search "stonehenge" test retrieval only (no LLM)
  python3 ace_agent.py --serve --port 8000  HTTP API for the rest of your project
  python3 ace_agent.py --backend llama      force the local model

From your own Python code:
  from ace_agent import AceAgent
  agent = AceAgent()
  for piece in agent.ask_stream("Who is Yellow 13?"):
      print(piece, end="", flush=True)
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import math
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent

# Keep this short and NEVER change it per question: llama-server caches the
# processed system prompt, so only the notes + question have to be read each time.
SYSTEM_PROMPT = (
    "You are ACE-AI, an expert on the Ace Combat video game series and its world, Strangereal. "
    "Answer ONLY using the lore notes given with the question. "
    "If the notes do not contain the answer, say that it is not in your lore notes. "
    "Answer in the same language as the question (English or Russian), in 1-3 short sentences, with no preamble."
)
# Claude knows the series well by itself, so it may fill gaps - but notes come first.
CLAUDE_SYSTEM_PROMPT = (
    "You are ACE-AI, an expert on the Ace Combat video game series and its fictional world, Strangereal. "
    "You run inside a Raspberry Pi project, and your answers are read on a small screen or spoken aloud.\n"
    "- The lore notes are the user's own verified notes: use them first, and prefer them when they "
    "disagree with what you remember.\n"
    "- If the notes don't cover the question, answer from your own knowledge of the series and say briefly "
    "when you are not sure. Your own knowledge ends in mid-2026, so for later games (such as the story of "
    "Ace Combat 8: Wings of Theve) rely on the notes and say so if they lack the answer.\n"
    "- For questions unrelated to Ace Combat, say in one sentence that you only cover Ace Combat lore.\n"
    "- Answer in the same language as the question, in 1-4 short sentences, plain text, no preamble."
)
CLAUDE_NOTES_ONLY_PROMPT = (
    "You are ACE-AI, an expert on the Ace Combat video game series and its fictional world, Strangereal. "
    "Answer ONLY using the lore notes. If they don't contain the answer, say that it's not in your lore notes. "
    "Answer in the same language as the question, in 1-4 short sentences, plain text, no preamble."
)
NO_LORE_ANSWER = "That's not in my lore notes. Add it to the knowledge/ folder and ask again."
NO_LORE_ANSWER_RU = "Этого нет в моих заметках о лоре. Добавь заметку в папку knowledge/ и спроси ещё раз."
GREETING_ANSWER = "Hi, pilot! Ask me anything about Ace Combat lore - aces, wars, superweapons, Strangereal history."
GREETING_ANSWER_RU = "Привет, пилот! Спрашивай что угодно о лоре Ace Combat: асы, войны, супероружие, история Strangereal."
_CYRILLIC_RE = re.compile(r"[а-яё]", re.I)


def is_russian(text: str) -> bool:
    return bool(_CYRILLIC_RE.search(text))

# ----------------------------------------------------------------------------- text utils

STOPWORDS = set("""
a an and are as at be but by did do does for from had has have he her him his how i if in into is it its
me my of on or s she so tell than that the their them then there these they this to was we were what
when where which who whom whose why will with you your about please know explain describe give
""".split())

# Russian words that carry no meaning for search (checked before stemming).
RU_STOPWORDS = set("""
а без бы был была были было в во вам вас весь все всё вы где да для до его ее её если есть еще ещё же за
и из или им их к как какая какие какой когда кто ли либо мне мой можешь можно мы на над не нет ни но
ну о об объясни он она они оно от о по под пожалуйста почему про расскажи с скажи со так такая такие
такое такой там тебе то тоже ты у уже чем что чтобы это эта эти этот я сколько который которая
""".split())

# Russian word stems -> English search words, so a Russian question finds the English notes.
RU_ALIASES = {
    "триг": "trigger", "мист": "mihaly mr x sirin", "икс": "mihaly mr x", "миха": "mihaly sirin",
    "сири": "mihaly sirin", "пикс": "pixy larry foulke", "сайф": "cipher", "моби": "mobius",
    "мёби": "mobius", "желт": "yellow", "блей": "blaze", "эдж": "edge", "чопп": "chopper",
    "разг": "razgriz", "вард": "wardog", "тали": "talisman", "шемр": "shamrock", "стоу": "stonehenge",
    "белк": "belka belkan", "осе": "osea", "эруз": "erusea", "юкто": "yuktobania", "улис": "ulysses",
    "лайт": "lighthouse", "маяк": "lighthouse", "эйс": "ace combat", "асе": "ace combat",
    "комб": "ace combat", "игр": "games game", "сери": "games series", "част": "games",
    "спин": "spin", "само": "aircraft", "истр": "aircraft fighter", "супе": "superweapon",
    "оруж": "superweapon weapon", "стра": "strangereal", "хрон": "timeline", "сюже": "story",
    "дрон": "drone", "дро": "drone", "нова": "newest latest", "посл": "newest latest",
    "перв": "first", "лучш": "best", "ядер": "nuclear", "бомб": "nuclear",
    "зоя": "zoe", "зои": "zoe", "зое": "zoe", "грюн": "grunder",
}


def ru_stem(word: str) -> str:
    """Very small Russian stemmer: 'триггера' -> 'триг', 'серий' -> 'сери', 'игры' -> 'игр'."""
    if len(word) >= 5:
        return word[:4]
    if len(word) == 4:
        return word[:3]
    return word


# Canonical game tags -> extra search words (only added to the query side).
ALIASES = {
    "aczero": "zero belkan war", "ac04": "shattered skies usean continental war",
    "ac5": "unsung war circum pacific", "ac6": "fires liberation emmeria estovakia",
    "ac7": "skies unknown lighthouse war", "ac8": "wings theve sotoans",
    "ac3": "electrosphere", "acx": "skies deception",
    "pixy": "larry foulke", "foulke": "pixy", "mihaly": "mr x sirin", "sirin": "mihaly",
    "razgriz": "wardog", "wardog": "razgriz", "nuke": "nuclear", "nuked": "nuclear",
    "railgun": "stonehenge chandelier",
}

_GAME_RE = re.compile(r"\b(?:ace\s+combat|ac)\s*[-:]?\s*(zero|x|0?\d)\b")
_TOKEN_RE = re.compile(r"[a-z0-9]+|[а-я]+")
_FOLLOWUP_RE = re.compile(r"\b(he|she|they|him|her|his|hers|their|them|it|its|that|those|this one)\b", re.I)
_GREETING_RE = re.compile(r"^\s*(hi|hello|hey|yo|good (morning|evening|afternoon)|privet|salem|salam|"
                          r"привет|здравствуй(те)?|салем|салам|хай|добрый (день|вечер))\b[\s!.?]*$", re.I)


def _canon_game(m: re.Match) -> str:
    g = m.group(1)
    if g in ("zero", "0"):
        return "aczero"
    if g in ("4", "04"):
        return "ac04"
    return "ac" + g.lstrip("0")


def tokenize(text: str) -> list[str]:
    text = text.lower().replace("ё", "е")
    text = re.sub(r"(эйс|асе)\s+комбат", "ace combat", text)
    text = re.sub(r"z\.\s*o\.\s*e\.?", "zoe", text)
    text = _GAME_RE.sub(_canon_game, text)
    out = []
    for tok in _TOKEN_RE.findall(text):
        if tok in STOPWORDS or tok in RU_STOPWORDS:
            continue
        if tok[0] >= "а":                 # Cyrillic word: stem it, keep it as a search word
            out.append(ru_stem(tok))
            continue
        if len(tok) > 4 and tok.endswith("s") and not tok.endswith("ss"):
            tok = tok[:-1]  # tiny plural stemmer: "railguns" -> "railgun"
        out.append(tok)
    return out


def normalize_question(q: str) -> str:
    return " ".join(_TOKEN_RE.findall(q.lower()))


# ----------------------------------------------------------------------------- knowledge base

class LoreIndex:
    """Splits knowledge/*.md into small notes and searches them with BM25.

    File format:  "# Document title"  then  "## Section"  blocks of text.
    Each section becomes one note (long sections are split ~120 words).
    """

    MAX_NOTE_WORDS = 120
    K1, B = 1.5, 0.75

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.notes: list[dict] = []
        self.df: Counter = Counter()
        self.avgdl = 1.0
        self.fingerprint = ""
        self.load()

    def load(self) -> None:
        files = sorted(list(self.folder.glob("**/*.md")) + list(self.folder.glob("**/*.txt")))
        h = hashlib.sha1()
        notes = []
        for path in files:
            raw = path.read_text(encoding="utf-8", errors="replace")
            h.update(path.name.encode())
            h.update(raw.encode())
            raw = re.sub(r"<!--.*?-->", "", raw, flags=re.S)   # comments are notes-to-self, not lore
            notes.extend(self._parse(path, raw))
        self.notes = notes
        self.fingerprint = h.hexdigest()[:16]
        self.df = Counter()
        for n in notes:
            self.df.update(n["tf"].keys())
        self.avgdl = (sum(n["len"] for n in notes) / len(notes)) if notes else 1.0

    def _parse(self, path: Path, raw: str) -> list[dict]:
        doc_title = path.stem.replace("_", " ")
        sections: list[tuple[str, list[str], str]] = []
        current, lines, keywords = "", [], ""
        for line in raw.splitlines():
            s = line.strip()
            if s.startswith("# ") and not s.startswith("## "):
                doc_title = s[2:].strip()
            elif s.startswith("## "):
                if lines:
                    sections.append((current, lines, keywords))
                current, lines, keywords = s[3:].strip(), [], ""
            elif s.lower().startswith(("keywords:", "ключевые слова:")):
                keywords += " " + s.split(":", 1)[1]     # search-only words (e.g. Russian names)
            elif s:
                lines.append(s)
        if lines:
            sections.append((current, lines, keywords))

        notes = []
        for section, body, keywords in sections:
            text = " ".join(body)
            for piece in self._split(text):
                title = f"{doc_title} > {section}" if section else doc_title
                # Title and keyword words count twice: "Stonehenge" should hit the Stonehenge section first.
                toks = (tokenize(title) + tokenize(keywords)) * 2 + tokenize(piece)
                notes.append({
                    "source": f"{path.name}#{section}" if section else path.name,
                    "title": title, "text": piece, "tf": Counter(toks), "len": len(toks),
                })
        return notes

    def _split(self, text: str) -> list[str]:
        words = text.split()
        if len(words) <= self.MAX_NOTE_WORDS:
            return [text]
        sentences = re.split(r"(?<=[.!?])\s+", text)
        pieces, cur = [], []
        for sent in sentences:
            if cur and len(" ".join(cur + [sent]).split()) > self.MAX_NOTE_WORDS:
                pieces.append(" ".join(cur))
                cur = []
            cur.append(sent)
        if cur:
            pieces.append(" ".join(cur))
        return pieces

    def search(self, query: str, k: int = 3, min_score: float = 1.2, rel_cutoff: float = 0.45):
        q_tokens = tokenize(query)
        expanded = list(q_tokens)
        for t in q_tokens:
            if t in ALIASES:
                expanded += tokenize(ALIASES[t])
            elif t in RU_ALIASES:
                expanded += tokenize(RU_ALIASES[t])
        if not expanded or not self.notes:
            return []
        N = len(self.notes)
        q_counts = Counter(expanded)
        scored = []
        for note in self.notes:
            tf, dl = note["tf"], note["len"]
            score = 0.0
            for term, qn in q_counts.items():
                f = tf.get(term)
                if not f:
                    continue
                df = self.df[term]
                idf = math.log(1 + (N - df + 0.5) / (df + 0.5))
                weight = 1.0 if term in q_tokens else 0.5  # alias words count half
                score += weight * idf * f * (self.K1 + 1) / (f + self.K1 * (1 - self.B + self.B * dl / self.avgdl))
            if score > 0:
                scored.append((score, note))
        scored.sort(key=lambda x: x[0], reverse=True)
        if not scored or scored[0][0] < min_score:
            return []
        best = scored[0][0]
        # Drop weak matches: every extra note costs prompt-reading time on the Pi.
        return [(s, n) for s, n in scored[:k] if s >= best * rel_cutoff]


# ----------------------------------------------------------------------------- LLM client

class LLMServerError(RuntimeError):
    pass


class LlamaClient:
    """Minimal streaming client for llama-server's /v1/chat/completions (also works with Ollama)."""

    def __init__(self, base_url: str = "http://127.0.0.1:8080", model: str = "local", timeout: float = 180):
        self.base_url = base_url.rstrip("/")
        self.model = model  # llama-server ignores it; Ollama needs the real model name
        self.timeout = timeout
        self.last_timings: dict = {}
        # Never route local LLM traffic through a system proxy.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _get(self, path: str, timeout: float = 3):
        with self._opener.open(self.base_url + path, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8") or "{}")

    def healthy(self) -> bool:
        for path in ("/health", "/v1/models"):   # llama-server has /health, Ollama only /v1/models
            try:
                self._get(path)
                return True
            except Exception:
                continue
        return False

    def wait_until_ready(self, seconds: float = 90) -> bool:
        end = time.time() + seconds
        while time.time() < end:
            if self.healthy():
                return True
            time.sleep(1)
        return False

    def model_name(self) -> str:
        try:
            data = self._get("/v1/models").get("data") or []
            return os.path.basename(data[0].get("id", "?")) if data else "?"
        except Exception:
            return "?"

    def stream_chat(self, messages, max_tokens=200, temperature=0.2):
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "top_p": 0.9,
            "top_k": 20,
            "repeat_penalty": 1.1,
            "cache_prompt": True,                                  # reuse KV cache of the shared prefix
            "chat_template_kwargs": {"enable_thinking": False},    # no slow "thinking" tokens
        }
        req = urllib.request.Request(
            self.base_url + "/v1/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        )
        self.last_timings = {}
        try:
            resp = self._opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            raise LLMServerError(f"LLM server error {e.code}: {e.read()[:300]!r}") from e
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            raise LLMServerError(
                f"Can't reach the LLM server at {self.base_url} ({e}). Start it with ./start_server.sh"
            ) from e
        with resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if obj.get("timings"):
                    self.last_timings = obj["timings"]
                choices = obj.get("choices") or []
                if choices:
                    piece = (choices[0].get("delta") or {}).get("content")
                    if piece:
                        yield piece


# ----------------------------------------------------------------------------- Claude client

# USD per million tokens (prompts under 100K tokens). Used only for the cost estimate in the stats line.
CLAUDE_PRICES = {
    "claude-haiku-5-5": {"in": 0.10, "out": 0.50, "cache_write": 0.125, "cache_read": 0.01},
    "claude-sonnet-5-5": {"in": 2.00, "out": 10.00, "cache_write": 2.50, "cache_read": 0.10},
    "claude-opus-5-5": {"in": 4.00, "out": 20.00, "cache_write": 5.00, "cache_read": 0.20},
}


def claude_speed_params(model: str) -> dict:
    """Fastest settings per model: thinking off (or minimal) and low effort."""
    if model.startswith("claude-haiku-5"):
        return {"thinking": {"type": "disabled"}, "output_config": {"effort": "low"}}
    if model.startswith("claude-sonnet-5-5"):
        return {"thinking": {"type": "between_tools"}, "output_config": {"effort": "low"}}
    return {"output_config": {"effort": "low"}}


class ClaudeClient:
    """Streams answers from the Claude API (Messages API) using only the standard library.

    Speed details:
      * one persistent HTTPS connection (no new TLS handshake for every question)
      * the system prompt (+ lore notes in "full" mode) is prompt-cached on Anthropic's side
      * thinking disabled / minimal, low effort, short max_tokens
    """

    API_VERSION = "2026-10-21"

    def __init__(self, model: str = "claude-haiku-5-5", api_key: str | None = None,
                 base_url: str | None = None, workspace_id: str | None = None, timeout: float = 60):
        self.model = model
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        u = urlparse(base_url or os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com"))
        self.scheme, self.host = u.scheme, u.hostname
        self.port = u.port or (443 if u.scheme == "https" else 80)
        self.workspace_id = workspace_id or os.environ.get("ANTHROPIC_WORKSPACE_ID")
        self.timeout = timeout
        self.last_timings: dict = {}
        self._conn = None
        # Web search (off by default). Set e.g. ACE_WEB_DOMAINS=acecombat.fandom.com to let Claude
        # look things up on those sites only. Each search costs about $0.01 and adds a few seconds.
        self.web_domains = [d.strip() for d in os.environ.get("ACE_WEB_DOMAINS", "").split(",") if d.strip()]
        self.web_max_uses = int(os.environ.get("ACE_WEB_MAX_USES", "2"))
        self._web_ok = True

    # --- connection ------------------------------------------------------------
    def _connect(self):
        if self.scheme != "https":
            return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        ctx = ssl.create_default_context()
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        if proxy:
            pu = urlparse(proxy if "://" in proxy else "http://" + proxy)
            conn = http.client.HTTPSConnection(pu.hostname, pu.port or 8080, timeout=self.timeout, context=ctx)
            headers = {}
            if pu.username:
                cred = f"{pu.username}:{pu.password or ''}".encode()
                headers["Proxy-Authorization"] = "Basic " + base64.b64encode(cred).decode()
            conn.set_tunnel(self.host, self.port, headers=headers)
            return conn
        return http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout, context=ctx)

    def _headers(self) -> dict:
        h = {"Authorization": f"Bearer {self.api_key}", "anthropic-version": self.API_VERSION,
             "content-type": "application/json"}
        if self.workspace_id:
            h["anthropic-workspace-id"] = self.workspace_id
        return h

    def _open(self, method: str, path: str, body: dict | None = None):
        """Sends a request on the kept-alive connection; reconnects once if the server closed it."""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        for attempt in (1, 2):
            if self._conn is None:
                self._conn = self._connect()
            try:
                self._conn.request(method, path, body=data, headers=self._headers())
                return self._conn.getresponse()
            except (http.client.HTTPException, OSError) as e:
                self._conn.close()
                self._conn = None
                if attempt == 2:
                    raise LLMServerError(f"Can't reach the Claude API ({e}). Check the Pi's internet connection.") from e

    @staticmethod
    def _error_text(status: int, raw: bytes) -> str:
        try:
            msg = json.loads(raw).get("error", {}).get("message", "")
        except Exception:
            msg = raw[:200].decode("utf-8", "replace")
        hints = {
            401: "API key rejected - check ANTHROPIC_API_KEY.",
            403: "Access denied - check the key's permissions and that your country is supported.",
            404: "Model or workspace not found - check --claude-model / ANTHROPIC_WORKSPACE_ID.",
            429: "Rate limit or spending limit reached - wait a bit or check billing in the Claude Console.",
            529: "Claude is overloaded right now - try again in a moment.",
        }
        return f"Claude API error {status}: {msg} {hints.get(status, '')}".strip()

    # --- same interface as LlamaClient ----------------------------------------
    def healthy(self) -> bool:
        if not self.api_key:
            return False
        try:
            resp = self._open("GET", f"/v1/models/{self.model}")
            resp.read()
            return resp.status == 200
        except LLMServerError:
            return False

    def wait_until_ready(self, seconds: float = 90) -> bool:
        if not self.api_key:
            raise LLMServerError("ANTHROPIC_API_KEY is not set. Create a key at platform.claude.com/settings/keys")
        end = time.time() + seconds
        while True:
            try:
                resp = self._open("GET", f"/v1/models/{self.model}")
                raw = resp.read()
                if resp.status == 200:
                    return True
                if resp.status in (400, 401, 403, 404):
                    raise LLMServerError(self._error_text(resp.status, raw))
            except LLMServerError:
                if time.time() > end:
                    raise
            if time.time() > end:
                return False
            time.sleep(2)   # e.g. Wi-Fi not up yet right after boot

    def model_name(self) -> str:
        return self.model

    def stream_chat(self, messages, max_tokens=200, temperature=None, web=False):
        # temperature is ignored: API version 2026-10-21 removed temperature/top_p/top_k.
        # web=True lets Claude search the sites in self.web_domains for this question.
        use_web = bool(web and self.web_domains and self._web_ok)
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        body = {
            "model": self.model,
            "max_tokens": max(max_tokens, 400) if use_web else max_tokens,   # room for the search query
            "stream": True,
            # cache_control: Anthropic caches this prefix, so the notes aren't re-read each time
            # (needs >= 512 tokens on Haiku/Sonnet 5.5; shorter prompts just aren't cached).
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"],
            **claude_speed_params(self.model),
        }
        if use_web:
            body["tools"] = [{"type": "web_search_20250305", "name": "web_search",
                              "max_uses": self.web_max_uses, "allowed_domains": self.web_domains}]
        self.last_timings = {}
        t_send = time.perf_counter()
        resp = self._open("POST", "/v1/messages", body)
        if use_web and resp.status == 400:
            # Web search is not available for this model/organization: answer without it from now on.
            reason = self._error_text(400, resp.read())
            print(f"[warning] web search switched off: {reason}", file=sys.stderr, flush=True)
            self._web_ok = False
            body.pop("tools")
            body["max_tokens"] = max_tokens
            resp = self._open("POST", "/v1/messages", body)
        if resp.status in (429, 500, 503, 529):          # one quick retry for temporary errors
            resp.read()
            time.sleep(1.5)
            resp = self._open("POST", "/v1/messages", body)
        if resp.status != 200:
            raise LLMServerError(self._error_text(resp.status, resp.read()))

        usage, t_first = {}, None
        for raw in resp:                    # read to the end so the connection can be reused
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            try:
                ev = json.loads(line[5:].strip())
            except json.JSONDecodeError:
                continue
            kind = ev.get("type")
            if kind == "message_start":
                usage.update((ev.get("message") or {}).get("usage") or {})
            elif kind == "content_block_delta":
                delta = ev.get("delta") or {}
                if delta.get("type") == "text_delta" and delta.get("text"):
                    if t_first is None:
                        t_first = time.perf_counter()
                    yield delta["text"]
            elif kind == "message_delta":
                usage.update(ev.get("usage") or {})   # cumulative counts
            elif kind == "error":
                err = ev.get("error") or {}
                raise LLMServerError(f"Claude stream error: {err.get('type')}: {err.get('message')}")
        t_end = time.perf_counter()

        out_n = usage.get("output_tokens") or 0
        gen_time = t_end - (t_first or t_send)
        self.last_timings = {
            "prompt_n": usage.get("input_tokens"),
            "cache_n": usage.get("cache_read_input_tokens") or 0,
            "cache_write_n": usage.get("cache_creation_input_tokens") or 0,
            "predicted_n": out_n,
            "predicted_per_second": out_n / gen_time if gen_time > 0.05 else 0,
            "web_searches": (usage.get("server_tool_use") or {}).get("web_search_requests") or 0,
        }
        price = CLAUDE_PRICES.get(self.model)
        if price:
            t = self.last_timings
            self.last_timings["cost_usd"] = (
                (t["prompt_n"] or 0) * price["in"] + t["cache_n"] * price["cache_read"]
                + t["cache_write_n"] * price["cache_write"] + out_n * price["out"]
            ) / 1e6 + t["web_searches"] * 0.01


# ----------------------------------------------------------------------------- the agent

class AceAgent:
    def __init__(
        self,
        kb_dir: Path | str = HERE / "knowledge",
        client: LlamaClient | ClaudeClient | None = None,
        top_k: int = 3,
        max_note_words: int = 220,
        max_tokens: int = 200,
        temperature: float = 0.2,
        strict: bool = True,
        cache_path: Path | str | None = HERE / ".answer_cache.json",
        cache_size: int = 500,
        system_prompt: str = SYSTEM_PROMPT,
        kb_mode: str = "rag",
    ):
        """kb_mode="rag": send only the best-matching notes with each question (needed for small local models).
        kb_mode="full": put ALL notes in the (prompt-cached) system prompt - best with Claude while the
        knowledge base is small enough (no retrieval misses, Claude can connect facts across games)."""
        self.index = LoreIndex(Path(kb_dir))
        self.client = client or LlamaClient()
        self.base_prompt, self.kb_mode = system_prompt, kb_mode
        self.top_k, self.max_note_words = top_k, max_note_words
        self.max_tokens, self.temperature, self.strict = max_tokens, temperature, strict
        self.cache_path = Path(cache_path) if cache_path else None
        self.cache_size = cache_size
        self.cache: OrderedDict[str, str] = OrderedDict()
        self.history: list[tuple[str, str]] = []   # last (question, answer) for follow-ups
        self.last: dict = {}
        self._lock = threading.Lock()
        self._build_system()
        self._load_cache()

    def _build_system(self):
        self.system_prompt = self.base_prompt
        if self.kb_mode == "full":
            notes = "\n\n".join(f"[{n['source']}] {n['title']}\n{n['text']}" for n in self.index.notes)
            self.system_prompt += f"\n\n<lore_notes>\n{notes}\n</lore_notes>"
        c = self.client
        self.cache_tag = f"{self.index.fingerprint}:{type(c).__name__}:{getattr(c, 'model', '')}:{self.kb_mode}"

    # --- cache ---------------------------------------------------------------
    def _load_cache(self):
        if not self.cache_path or not self.cache_path.exists():
            return
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if data.get("kb") == self.cache_tag:   # notes or model changed -> old answers dropped
                self.cache = OrderedDict(data.get("answers", {}))
        except Exception:
            self.cache = OrderedDict()

    def _save_cache(self):
        if not self.cache_path:
            return
        try:
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"kb": self.cache_tag, "answers": self.cache}, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(self.cache_path)
        except OSError:
            pass

    def reload(self):
        with self._lock:
            self.index.load()
            self._build_system()
            self.cache.clear()
            self._save_cache()

    def reset(self):
        self.history.clear()

    # --- prompt building -------------------------------------------------------
    def _notes_block(self, hits) -> tuple[str, list[str]]:
        parts, sources, used = [], [], 0
        for i, (_, note) in enumerate(hits, 1):
            words = note["text"].split()
            room = self.max_note_words - used
            if room <= 0:
                break
            if len(words) > room:
                if parts:
                    break
                words = words[:room]
            parts.append(f"[{i}] {note['title']}\n{' '.join(words)}")
            sources.append(note["source"])
            used += len(words)
        return "\n\n".join(parts), sources

    def warmup(self):
        """Pre-process the fixed system prompt so the first real question is fast."""
        user = "Question: ready?" if self.kb_mode == "full" else "Lore notes:\n(none)\n\nQuestion: ready?"
        msgs = [{"role": "system", "content": self.system_prompt}, {"role": "user", "content": user}]
        for _ in self.client.stream_chat(msgs, max_tokens=1, temperature=0.0):
            pass

    # --- main entry points -----------------------------------------------------
    def ask_stream(self, question: str, use_history: bool = True):
        """Yields answer text pieces. Details of the last answer are in self.last."""
        with self._lock:
            yield from self._ask_stream(question, use_history)

    def ask(self, question: str, use_history: bool = False) -> dict:
        answer = "".join(self.ask_stream(question, use_history=use_history)).strip()
        return {"answer": answer, **self.last}

    def _finish(self, q, answer, t0, route, sources=(), ttft=None, timings=None):
        self.last = {
            "route": route, "sources": list(sources),
            "ttft_ms": round((ttft if ttft is not None else time.perf_counter() - t0) * 1000),
            "total_ms": round((time.perf_counter() - t0) * 1000),
        }
        if timings:
            self.last.update({
                "prompt_tokens": timings.get("prompt_n"),
                "cached_prompt_tokens": timings.get("cache_n"),
                "answer_tokens": timings.get("predicted_n"),
                "tokens_per_s": round(timings.get("predicted_per_second") or 0, 1),
            })
            if timings.get("cache_write_n"):
                self.last["cache_write_tokens"] = timings["cache_write_n"]
            if "cost_usd" in timings:
                self.last["cost_usd"] = round(timings["cost_usd"], 6)
        self.history = [(q, answer)]

    def _ask_stream(self, question: str, use_history: bool):
        t0 = time.perf_counter()
        q = question.strip()
        if not q:
            return

        # 1. router: trivial messages never touch the LLM
        if _GREETING_RE.match(q):
            answer = GREETING_ANSWER_RU if is_russian(q) else GREETING_ANSWER
            self._finish(q, answer, t0, "greeting")
            yield answer
            return

        followup = bool(use_history and self.history and _FOLLOWUP_RE.search(q) and len(q.split()) <= 14)
        key = normalize_question(q)

        # 2. answer cache (not for follow-ups: their meaning depends on the previous question)
        if not followup and key in self.cache:
            answer = self.cache[key]
            self.cache.move_to_end(key)
            self._finish(q, answer, t0, "cache")
            yield answer
            return

        messages = [{"role": "system", "content": self.system_prompt}]
        if followup:
            prev_q, prev_a = self.history[-1]
            messages += [{"role": "user", "content": prev_q}, {"role": "assistant", "content": prev_a}]

        if self.kb_mode == "full":
            # all notes are already in the cached system prompt - no retrieval needed
            sources = []
            messages.append({"role": "user", "content": f"Question: {q}"})
        else:
            # 3. retrieval (a follow-up also searches with the previous question's words)
            search_q = f"{q} {self.history[-1][0]}" if followup else q
            hits = self.index.search(search_q, k=self.top_k)

            # 4. guard: nothing relevant -> refuse instantly instead of inventing lore
            if not hits and self.strict:
                answer = NO_LORE_ANSWER_RU if is_russian(q) else NO_LORE_ANSWER
                self._finish(q, answer, t0, "no-lore")
                yield answer
                return

            notes, sources = self._notes_block(hits) if hits else ("(none)", [])
            messages.append({"role": "user", "content": f"Lore notes:\n{notes}\n\nQuestion: {q}"})

        # 5. stream the answer
        pieces, ttft = [], None
        for piece in self.client.stream_chat(messages, self.max_tokens, self.temperature):
            if ttft is None:
                ttft = time.perf_counter() - t0
                piece = piece.lstrip()
            pieces.append(piece)
            yield piece
        answer = "".join(pieces).strip()
        self._finish(q, answer, t0, "llm", sources, ttft, self.client.last_timings)

        if answer and not followup:
            self.cache[key] = answer
            while len(self.cache) > self.cache_size:
                self.cache.popitem(last=False)
            self._save_cache()


# ----------------------------------------------------------------------------- CLI

def format_stats(last: dict) -> str:
    route = last.get("route")
    if route != "llm":
        return f"[{route}: {last.get('total_ms', 0)} ms]"
    s = f"[first word {last['ttft_ms'] / 1000:.2f} s | total {last['total_ms'] / 1000:.2f} s"
    if last.get("tokens_per_s"):
        s += f" | {last['tokens_per_s']} tok/s"
    if last.get("prompt_tokens") is not None:
        s += f" | prompt {last['prompt_tokens']} tok"
        if last.get("cached_prompt_tokens"):
            s += f" (+{last['cached_prompt_tokens']} cached)"
        if last.get("cache_write_tokens"):
            s += f" (+{last['cache_write_tokens']} written to cache)"
    if last.get("cost_usd") is not None:
        s += f" | ~${last['cost_usd']:.5f}"
    if last.get("sources"):
        s += " | notes: " + ", ".join(last["sources"])
    return s + "]"


def run_chat(agent: AceAgent, show_stats: bool):
    dim, reset = ("\033[2m", "\033[0m") if sys.stdout.isatty() else ("", "")
    brain = "Claude API" if isinstance(agent.client, ClaudeClient) else "local llama-server"
    print(f"ACE-AI ready - {brain}, model: {agent.client.model_name()} - "
          f"{len(agent.index.notes)} lore notes ({agent.kb_mode} mode).")
    print("Commands: /reset (forget conversation)  /reload (re-read knowledge/)  /stats  /quit\n")
    while True:
        try:
            q = input("You> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not q:
            continue
        if q in ("/quit", "/exit", "/q"):
            return
        if q == "/reset":
            agent.reset()
            print("(conversation cleared)")
            continue
        if q == "/reload":
            agent.reload()
            print(f"(reloaded: {len(agent.index.notes)} lore notes, answer cache cleared)")
            continue
        if q == "/stats":
            print(json.dumps(agent.last, indent=2))
            continue
        print("ACE-AI> ", end="", flush=True)
        try:
            for piece in agent.ask_stream(q):
                print(piece, end="", flush=True)
            print()
            if show_stats:
                print(f"{dim}{format_stats(agent.last)}{reset}")
        except LLMServerError as e:
            print(f"\n[error] {e}")


def run_server(agent: AceAgent, host: str, port: int):
    token = os.environ.get("ACE_API_TOKEN", "")   # set it when the API is reachable from your network

    class Handler(BaseHTTPRequestHandler):
        def _authorized(self) -> bool:
            if not token:
                return True
            qs = parse_qs(urlparse(self.path).query)
            if self.headers.get("Authorization") == f"Bearer {token}" or (qs.get("token") or [""])[0] == token:
                return True
            self._json(401, {"error": "missing or wrong token (Authorization: Bearer <ACE_API_TOKEN>)"})
            return False

        def _json(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _answer(self, question, stream):
            if not question:
                return self._json(400, {"error": "missing question"})
            try:
                if not stream:
                    return self._json(200, agent.ask(question))
                pieces = agent.ask_stream(question, use_history=False)
                first = next(pieces, "")          # connection errors surface here, before headers are sent
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                if first:
                    self.wfile.write(first.encode("utf-8"))
                    self.wfile.flush()
                for piece in pieces:
                    self.wfile.write(piece.encode("utf-8"))
                    self.wfile.flush()
            except LLMServerError as e:
                self._json(503, {"error": str(e)})

        def do_GET(self):
            url = urlparse(self.path)
            if url.path != "/health" and not self._authorized():
                return
            if url.path == "/health":
                return self._json(200, {"ok": True, "llm": agent.client.healthy(), "notes": len(agent.index.notes)})
            if url.path == "/ask":
                qs = parse_qs(url.query)
                return self._answer((qs.get("q") or [""])[0], (qs.get("stream") or ["0"])[0] == "1")
            self._json(404, {"error": "use GET /ask?q=... or POST /ask"})

        def do_POST(self):
            if not self._authorized():
                return
            if urlparse(self.path).path == "/reload":
                agent.reload()
                return self._json(200, {"ok": True, "notes": len(agent.index.notes)})
            if urlparse(self.path).path != "/ask":
                return self._json(404, {"error": "POST /ask"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return self._json(400, {"error": "body must be JSON"})
            self._answer(str(body.get("question", "")).strip(), bool(body.get("stream")))

        def log_message(self, fmt, *args):
            sys.stderr.write("[api] " + fmt % args + "\n")

    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"ACE-AI API on http://{host}:{port}  (POST /ask {{\"question\": ...}}, GET /ask?q=..., GET /health)")
    if host not in ("127.0.0.1", "localhost") and not token:
        print("[warning] API is open to your network without a token. Set ACE_API_TOKEN to protect your Claude credits.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def load_env_file(*paths: Path):
    """Reads KEY=VALUE lines (e.g. ANTHROPIC_API_KEY) from a private file, without overriding real env vars."""
    for path in paths:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip().removeprefix("export ").strip(), v.strip().strip('"').strip("'"))


def main(argv=None):
    load_env_file(Path.home() / ".config" / "ace-ai" / "env", HERE / ".env", HERE / "tuning.env")
    env_int = lambda k, d: int(os.environ.get(k, d))  # noqa: E731  (tuning.env from tune.py --apply)
    p = argparse.ArgumentParser(description="Ace Combat lore agent for Raspberry Pi 5")
    p.add_argument("--backend", choices=["auto", "claude", "llama"], default=os.environ.get("ACE_BACKEND", "auto"),
                   help="auto = Claude if ANTHROPIC_API_KEY is set, else the local llama-server")
    p.add_argument("--claude-model", default=os.environ.get("ACE_CLAUDE_MODEL", "claude-haiku-5-5"),
                   help="claude-haiku-5-5 (fastest, cheapest) or claude-sonnet-5-5 (smarter)")
    p.add_argument("--kb-mode", choices=["auto", "rag", "full"], default="auto",
                   help="full = all notes in Claude's cached prompt; rag = best notes per question")
    p.add_argument("--strict", action="store_true", help="refuse instantly when no lore note matches")
    p.add_argument("--notes-only", action="store_true",
                   help="Claude: answer only from your notes, never from its own knowledge")
    p.add_argument("--server", default=os.environ.get("ACE_LLM_URL", "http://127.0.0.1:8080"),
                   help="llama-server base URL")
    p.add_argument("--model", default=os.environ.get("ACE_LLM_MODEL", "local"),
                   help="model name (only needed for Ollama, e.g. the name shown by 'ollama list')")
    p.add_argument("--kb", default=str(HERE / "knowledge"), help="folder with lore .md/.txt files")
    p.add_argument("--top-k", type=int, default=env_int("ACE_TOP_K", 3), help="max lore notes per question")
    p.add_argument("--max-note-words", type=int, default=env_int("ACE_MAX_NOTE_WORDS", 220),
                   help="word budget for notes in the prompt")
    p.add_argument("--max-tokens", type=int, default=env_int("ACE_MAX_TOKENS", 200), help="max answer length in tokens")
    p.add_argument("--temperature", type=float, default=0.2)
    p.add_argument("--no-strict", action="store_true", help="let the model answer even when no note matches")
    p.add_argument("--no-cache", action="store_true", help="disable the answer cache")
    p.add_argument("--no-warmup", action="store_true")
    p.add_argument("--no-stats", action="store_true", help="hide the timing line after answers")
    p.add_argument("--ask", help="ask one question and exit")
    p.add_argument("--search", help="show which lore notes match a query (no LLM needed)")
    p.add_argument("--serve", action="store_true", help="run the HTTP API")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    a = p.parse_args(argv)

    backend = a.backend
    if backend == "auto":
        backend = "claude" if os.environ.get("ANTHROPIC_API_KEY") else "llama"

    if backend == "claude":
        client = ClaudeClient(model=a.claude_model)
        base_prompt = CLAUDE_NOTES_ONLY_PROMPT if a.notes_only else CLAUDE_SYSTEM_PROMPT
        strict = a.strict                                            # Claude may use its own knowledge
    else:
        client = LlamaClient(a.server, a.model)
        base_prompt, strict = SYSTEM_PROMPT, a.strict or not a.no_strict

    kb_mode = a.kb_mode
    if kb_mode == "auto":
        kb_mode = "rag"
        if backend == "claude":
            kb_chars = sum(len(n["text"]) + len(n["title"]) for n in LoreIndex(Path(a.kb)).notes)
            kb_mode = "full" if kb_chars / 3 < 80_000 else "rag"   # ~3 chars per token; stay < 100K tier

    agent = AceAgent(
        kb_dir=a.kb, client=client, top_k=a.top_k, max_note_words=a.max_note_words,
        max_tokens=a.max_tokens, temperature=a.temperature, strict=strict,
        cache_path=None if a.no_cache else HERE / ".answer_cache.json",
        system_prompt=base_prompt, kb_mode=kb_mode,
    )

    if a.search:
        hits = agent.index.search(a.search, k=a.top_k)
        if not hits:
            print("no matching notes")
        for score, note in hits:
            print(f"{score:6.2f}  {note['title']}\n        {note['text'][:110]}...")
        return 0

    try:
        ready = agent.client.wait_until_ready(90)
    except LLMServerError as e:
        print(f"[error] {e}", file=sys.stderr)
        return 1
    if not ready:
        where = "the Claude API" if backend == "claude" else f"the LLM server at {a.server}"
        hint = "Check the internet connection." if backend == "claude" else "Start it with ./start_server.sh"
        print(f"[error] {where} is not responding. {hint}", file=sys.stderr)
        return 1
    if not a.no_warmup:
        try:
            agent.warmup()
        except LLMServerError as e:
            print(f"[warning] warmup failed: {e}", file=sys.stderr)

    if a.ask:
        try:
            for piece in agent.ask_stream(a.ask):
                print(piece, end="", flush=True)
        except LLMServerError as e:
            print(f"[error] {e}", file=sys.stderr)
            return 1
        print()
        if not a.no_stats:
            print(format_stats(agent.last), file=sys.stderr)
        return 0
    if a.serve:
        run_server(agent, a.host, a.port)
        return 0
    run_chat(agent, show_stats=not a.no_stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
