# ACE-AI: a fast Ace Combat lore agent on Raspberry Pi 5

A Pi 5 agent that answers questions about Ace Combat lore, tuned for the shortest possible wait.
It has two interchangeable "brains":

- **Claude (Anthropic API)**: smartest option, knows the series, answers in your language. Needs internet + an API key.
  **Setup guide in Russian: [CLAUDE_RU.md](CLAUDE_RU.md).**
- **A local model (llama.cpp)**: fully offline. The rest of this README covers it.

The agent picks Claude automatically when `ANTHROPIC_API_KEY` is set (`--backend llama` forces local).

**Optimizing the local LLM with Claude Code as the agent** (answers in <= 10 s):
see **[OPTIMIZE_RU.md](OPTIMIZE_RU.md)** (Russian). `CLAUDE.md` gives Claude Code the goal and rules,
and `tune.py` is the speed benchmark / auto-tuner.

```
 your question
      |
      v
 [1] router ........ "hi" etc. -> instant reply, no LLM
 [2] answer cache .. asked before? -> instant (0 ms)
 [3] retrieval ..... BM25 search in knowledge/*.md -> 1-3 lore notes (~1 ms)
 [4] guard ......... nothing relevant? -> "not in my lore notes" (no made-up lore)
 [5] llama-server .. small model reads system prompt (cached) + notes + question
      |
      v
 answer streamed word by word
```

**Why it works like this:** a tiny model (0.8B-2B) can't remember a whole game series and
will invent lore if you ask it from memory. It also can't know anything newer than its
training data (for example Ace Combat 8, released October 2026). So the agent *looks the facts
up* in your notes and the model only phrases a short answer. This is called RAG
(retrieval-augmented generation). It is far more accurate, and the knowledge base is
just text files you can edit.

---

## 1. Hardware

| Part | Recommendation |
|---|---|
| Board | Pi 5 **8 GB** (4 GB is fine for the 0.8B model) |
| Cooling | **Active Cooler** is essential. Without it the CPU throttles and answers slow down |
| Power | Official 27 W USB-C supply |
| OS | **Raspberry Pi OS Lite 64-bit** (no desktop = more free RAM and CPU) |
| Storage | NVMe SSD speeds up model *loading* only. Speed after loading is the same |
| AI HAT+ 2 | **Not worth buying for this.** Reviews found the Pi's own CPU runs LLMs faster than its Hailo-10H chip |

## 2. Quick start

```bash
# on the Pi
unzip ace-combat-pi-llm.zip && cd ace-combat-pi-llm
chmod +x *.sh
./setup.sh                 # builds llama.cpp + downloads Qwen3.5-0.8B (~15 min)
./bench.sh                 # optional: measure speed
./start_server.sh          # terminal 1: LLM server on :8080
python3 ace_agent.py       # terminal 2: chat
```

Example session (illustrative numbers - yours will differ):

```
You> Who is Pixy?
ACE-AI> Pixy is Larry Foulke, Cipher's wingman in Galm Team during the Belkan War...
[first word 1.8 s | total 4.1 s | 17.5 tok/s | prompt 210 tok (+62 cached) | notes: 01_ac_zero...]
```

The timing line shows where the time goes: **first word** = reading the prompt,
**tok/s** = writing speed.

Start automatically at boot, with the model always loaded (no cold start):

```bash
sudo cp systemd/ace-llm.service systemd/ace-agent.service /etc/systemd/system/
sudo sed -i "s#/home/pi#$HOME#g; s#User=pi#User=$USER#" /etc/systemd/system/ace-*.service
sudo systemctl daemon-reload && sudo systemctl enable --now ace-llm ace-agent
```

## 3. Choosing the model

On the Pi the writing speed is limited by **memory bandwidth** (~12-14 GB/s): every new
word means reading the whole model from RAM once. So:
**tokens/s ≈ 13 GB/s ÷ model file size.** A smaller file means faster answers.

| `MODEL=` for setup.sh | File | Rough speed* | Use when |
|---|---|---|---|
| `qwen35-0.8b` (default) | ~0.5 GB | ~15-22 tok/s | fastest, good with RAG |
| `qwen35-2b` | ~1.3 GB | ~6-9 tok/s | answers sound better, 2-3x slower |
| `qwen3-0.6b` / `qwen3-1.7b` | 0.4 / 1.1 GB | similar | older alternatives to compare |

\*Estimates from the bandwidth formula and published Pi 5 benchmarks. **Run `./bench.sh` for your real numbers.**
Install another model: `MODEL=qwen35-2b ./setup.sh` (it re-links `~/models/current.gguf`).

Stay at 4-bit quantization (Q4_K_M or Q4_0). Q8 is ~2x slower. Below 4-bit, small models get noticeably worse.

## 4. Speed checklist (biggest effect first)

1. **Small model + 4-bit quant.** This is the biggest factor (see the table).
2. **No "thinking" mode.** Already off (`--reasoning-budget 0` + `enable_thinking: false`). Thinking adds hundreds of hidden tokens.
3. **Short prompts.** Reading the prompt is what delays the *first word* on a Pi. The agent sends at most 220 words of notes.
   For an even faster first word: `python3 ace_agent.py --top-k 2 --max-note-words 120`.
4. **Short answers.** `--max-tokens 200` and the system prompt asks for 1-3 sentences. Try `--max-tokens 120`.
5. **Fixed system prompt + `--cache-reuse`.** It is processed once and reused for every question.
6. **Keep the model in RAM.** `--mlock`, the systemd service, and a warm-up request at start.
7. **Answer cache.** Repeated questions are answered in 0 ms (`.answer_cache.json`, cleared automatically when notes change).
8. **Streaming.** You read while it writes, so it *feels* 2-3x faster.
9. **CPU governor `performance`, Lite OS, good cooling.** Check `vcgencmd get_throttled` returns `0x0`.
10. Optional overclock (`arm_freq=2800` in `/boot/firmware/config.txt`) gives roughly 10-15% more, at your own risk. Test stability.

## 5. Adding lore (the most important part for answer quality)

Put `.md` files in `knowledge/`. Format:

```markdown
# Ace Combat 7: Skies Unknown (2019)

## Arsenal Bird
One section = one fact topic, 40-120 words. Put the key names in the heading.
```

- One topic per `##` section. Short, specific sections retrieve best.
- Use the names fans actually type: "Mobius 1", "Yellow 13", "Stonehenge".
- Text inside `<!-- -->` is ignored (for your own TODO notes).
- Test retrieval without the LLM: `python3 ace_agent.py --search "who flies the Morgan"`
- After editing, type `/reload` in chat (or `POST /reload` to the API).
- The included notes are a **starter set** written for testing. Check them and expand them.
  Acepedia (acecombat.fandom.com) is a big source. Its text is CC BY-SA, so you can reuse it
  if you credit it. Rewriting it into short notes in your own words works best.

## 6. Integrating into your project

**From Python** (same folder or on `sys.path`):

```python
from ace_agent import AceAgent
agent = AceAgent()                                # connects to llama-server on :8080
print(agent.ask("Who is Yellow 13?")["answer"])    # full answer + timings + sources
for piece in agent.ask_stream("What is Stonehenge?"):
    print(piece, end="", flush=True)               # streaming
```

**Over HTTP** (`python3 ace_agent.py --serve --host 0.0.0.0 --port 8000`):

```bash
curl -X POST http://raspberrypi.local:8000/ask -H 'Content-Type: application/json' \
     -d '{"question": "Who is Mr. X?"}'
# {"answer": "...", "route": "llm", "sources": [...], "ttft_ms": 1650, "tokens_per_s": 18.2, ...}

curl -N "http://raspberrypi.local:8000/ask?q=Who%20is%20Cipher&stream=1"   # streams plain text
curl http://raspberrypi.local:8000/health
```

This works from any language, an ESP32, a Discord bot, a web page or a voice assistant.
The LLM server itself is also an OpenAI-compatible API on `:8080/v1` if you ever want raw access.
To use **Ollama** instead of llama.cpp: `python3 ace_agent.py --server http://127.0.0.1:11434 --model <name from ollama list>`
(llama.cpp is usually a bit faster on the Pi).

## 7. "Creating" your own LLM: fine-tuning (optional)

Training an LLM from scratch is not realistic. It needs billions of words and big GPUs,
and the result would be worse than existing models. What you *can* do is
**fine-tune** an existing small model with LoRA, so it answers in your style and learns to
stick to the notes:

```bash
python3 finetune/build_dataset.py     # qa_pairs.jsonl + your notes -> finetune/train.jsonl
# then on a PC with an NVIDIA GPU or in Google Colab (not on the Pi):
pip install unsloth && python3 finetune/train_unsloth.py
# copy the resulting .gguf to the Pi:
scp ace-lora-gguf/*.gguf pi@raspberrypi.local:~/models/
ln -sf ~/models/<that-file>.gguf ~/models/current.gguf && sudo systemctl restart ace-llm
```

- The dataset uses the **same prompt format and retriever** as the agent, plus "distractor"
  examples (wrong notes → "That's not in my lore notes.") that teach it not to invent lore.
- Write 200-500 good Q&A pairs in `finetune/qa_pairs.jsonl` before training. 17 examples are included as a template.
- Fine-tuning does **not** replace the notes. Keep RAG on. Fine-tuning improves style and reliability. The notes provide the facts.
- Fine-tuning doesn't change speed (same size model). Speed comes from section 4.

## 8. Testing without a Pi or model

```bash
python3 tests/mock_llama_server.py --port 8080 &   # fake LLM server
python3 ace_agent.py                               # agent runs normally against it
```

For the Claude backend:

```bash
python3 tests/mock_claude_server.py --port 18090 &
ANTHROPIC_API_KEY=test ANTHROPIC_BASE_URL=http://127.0.0.1:18090 python3 ace_agent.py
```

## 9. Troubleshooting

| Problem | Fix |
|---|---|
| `Can't reach the LLM server` | Start `./start_server.sh` (or `systemctl status ace-llm`) |
| Download 404 in setup.sh | The repo renamed the file. Open the Hugging Face repo page, copy the exact `.gguf` name into setup.sh |
| Slow first word (>5 s) | Lower `--max-note-words` / `--top-k`. Check that `+N cached` appears in the timing line |
| Slows down after a minute | Thermal throttling. Check the cooler and `vcgencmd measure_temp` |
| Answers "not in my lore notes" too often | Add notes, or check `--search "your question"`. Use `--no-strict` to let the model try anyway |
| Model invents facts | Keep strict mode, add the missing note, lower `--temperature` to 0.1 |
| `mlock` warning | Use the systemd service (`LimitMEMLOCK=infinity`), or ignore it: it still works |
