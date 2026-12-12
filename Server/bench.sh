#!/usr/bin/env bash
# Measures prompt-processing (pp) and generation (tg) speed for every model in ~/models
# with 3 and 4 threads. Use it to pick the fastest model / thread count.
#   pp256 = how fast the prompt (lore notes + question) is read  -> time to first word
#   tg64  = how fast the answer is written                        -> words per second
set -euo pipefail
LLAMA_DIR="${LLAMA_DIR:-$HOME/llama.cpp}"
MODELS_DIR="${MODELS_DIR:-$HOME/models}"

echo "CPU temp before: $(vcgencmd measure_temp 2>/dev/null || echo n/a)"
for m in "$MODELS_DIR"/*.gguf; do
  [ "$(basename "$m")" = "current.gguf" ] && continue
  echo "=== $(basename "$m")"
  "$LLAMA_DIR/build/bin/llama-bench" -m "$m" -t 3,4 -p 256 -n 64 -r 3
done
echo "CPU temp after:  $(vcgencmd measure_temp 2>/dev/null || echo n/a)"
echo "Throttling flags (0x0 = never throttled): $(vcgencmd get_throttled 2>/dev/null || echo n/a)"
