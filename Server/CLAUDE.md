# ACE-AI: project instructions for Claude Code

Talk to the user in **Russian**. The user is a student. Explain what you measured and why
you changed something in simple words, with numbers.

## Goal

A **local** LLM on this Raspberry Pi 5 answers questions about Ace Combat lore.
**Every answer must finish in <= 10 seconds (ideally <= 5 s), and the first word must
appear within ~2 s, without becoming less correct.** You are the optimization agent:
measure, change one thing, measure again, and keep what helps.

## Project map

- `ace_agent.py`: the agent (router, answer cache, BM25 retrieval over `knowledge/`,
  streaming client for llama-server; it also has a Claude API backend).
- `start_server.sh`: starts llama-server (llama.cpp) with speed flags. It reads `tuning.env`.
- `tune.py`: the benchmark. It asks `tuning/questions.json`, checks the expected keywords, and
  writes `tuning/results.md` and `tuning/results.json`. `--apply` saves the winner to `tuning.env`.
- `bench.sh`: raw llama-bench numbers (pp = prompt reading, tg = generation).
- `setup.sh`: builds llama.cpp and downloads models into `~/models`
  (`MODEL=qwen35-2b ./setup.sh` downloads another model).
- `knowledge/*.md`: lore notes, one `##` section per fact topic.
- `tests/`: mock servers, so you can test code changes without a model.

## How to measure (always before AND after a change)

```bash
python3 tune.py --server http://127.0.0.1:8080          # quick: running server, agent presets
sudo systemctl stop ace-llm 2>/dev/null; python3 tune.py --sweep --threads 3,4   # full sweep
python3 tune.py --sweep --apply                          # save the best settings
./bench.sh                                               # raw model speed
vcgencmd get_throttled; vcgencmd measure_temp            # 0x0 = no throttling
```

Report the results as a table: median and max answer time, first-word time, tok/s, correct count.

## Where the time goes on a Pi 5

- **Generation** is memory-bandwidth bound: tok/s ≈ ~13 GB/s ÷ model file size.
  A smaller model or quantization gives faster answers. Q4_K_M / Q4_0 are the sweet spot.
- **First word** = reading the prompt (prefill, compute bound). Fewer and shorter notes and a
  short, fixed system prompt make it appear sooner (the system prompt is reused via `--cache-reuse`).
- **Answer length**: `--max-tokens` and the "1-3 sentences" instruction. Shorter answers finish sooner.
- **Thinking tokens** must stay off (`--reasoning-budget 0`, `enable_thinking: false`).
- **Thermals**: without the Active Cooler the CPU throttles and everything slows down.

Levers to try, roughly in order of impact: model choice (0.8B vs 2B), quantization (Q4_0 vs
Q4_K_M; Q4_0 may be faster on ARM thanks to weight repacking), threads (3 vs 4), notes budget
(`ACE_TOP_K`, `ACE_MAX_NOTE_WORDS`), `ACE_MAX_TOKENS`, llama.cpp build up to date
(`git pull` + rebuild), batch sizes (`-b`/`-ub`), flash attention (`-fa on`), CPU governor.

## Rules

- Change one thing at a time and keep a short log of what you tried in `tuning/LOG.md`.
- Correctness counts: don't accept a config that answers fewer test questions correctly
  unless the user agrees to the trade-off.
- **Ask the user first** before: overclocking or editing `/boot/firmware/config.txt`, installing
  system packages, deleting models or files, downloading large models (>2 GB), or editing
  lore facts in `knowledge/`.
- Never print, log or commit `~/.config/ace-ai/env` (it holds the API key).
- After editing Python: `python3 -m py_compile ace_agent.py tune.py`. Then run against the mocks
  (`python3 tests/mock_llama_server.py --port 18080 &` then
  `python3 ace_agent.py --server http://127.0.0.1:18080 --ask "Who is Pixy?"`).
- Keep `ace_agent.py` standard-library only (no pip installs needed on the Pi).
