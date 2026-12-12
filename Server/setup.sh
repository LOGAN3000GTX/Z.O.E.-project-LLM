#!/usr/bin/env bash
# One-time setup on a Raspberry Pi 5 (64-bit Raspberry Pi OS, Bookworm or Trixie).
# Builds llama.cpp from source (fastest CPU engine on the Pi) and downloads a small model.
#
#   chmod +x setup.sh && ./setup.sh
#
# Pick a different model:  MODEL=qwen35-2b ./setup.sh
set -euo pipefail

LLAMA_DIR="${LLAMA_DIR:-$HOME/llama.cpp}"
MODELS_DIR="${MODELS_DIR:-$HOME/models}"
MODEL="${MODEL:-qwen35-0.8b}"

# name -> Hugging Face repo + file. If a download 404s, open the repo page
# and copy the exact .gguf file name - repos sometimes rename files.
case "$MODEL" in
  qwen35-0.8b) REPO="unsloth/Qwen3.5-0.8B-GGUF"; FILE="Qwen3.5-0.8B-Q4_K_M.gguf" ;;   # fastest, ~0.5 GB
  qwen35-2b)   REPO="unsloth/Qwen3.5-2B-GGUF";   FILE="Qwen3.5-2B-Q4_K_M.gguf"   ;;   # smarter, ~1.3 GB, ~2x slower
  qwen3-0.6b)  REPO="unsloth/Qwen3-0.6B-GGUF";   FILE="Qwen3-0.6B-Q4_K_M.gguf"   ;;   # older, plain transformer
  qwen3-1.7b)  REPO="unsloth/Qwen3-1.7B-GGUF";   FILE="Qwen3-1.7B-Q4_K_M.gguf"   ;;
  *) echo "Unknown MODEL=$MODEL"; exit 1 ;;
esac

echo "==> Installing build tools"
sudo apt-get update
sudo apt-get install -y git cmake build-essential libcurl4-openssl-dev libssl-dev python3 wget

echo "==> Getting llama.cpp"
if [ -d "$LLAMA_DIR/.git" ]; then
  git -C "$LLAMA_DIR" pull --ff-only
else
  git clone --depth 1 https://github.com/ggml-org/llama.cpp "$LLAMA_DIR"
fi

echo "==> Building llama.cpp (Release, native ARM optimisations: NEON + dotprod)"
cmake -S "$LLAMA_DIR" -B "$LLAMA_DIR/build" -DCMAKE_BUILD_TYPE=Release -DGGML_NATIVE=ON
cmake --build "$LLAMA_DIR/build" --config Release -j4 --target llama-server llama-bench llama-cli

echo "==> Downloading model $REPO / $FILE"
mkdir -p "$MODELS_DIR"
if [ ! -f "$MODELS_DIR/$FILE" ]; then
  wget -c -O "$MODELS_DIR/$FILE.part" "https://huggingface.co/$REPO/resolve/main/$FILE"
  mv "$MODELS_DIR/$FILE.part" "$MODELS_DIR/$FILE"
fi
ln -sf "$MODELS_DIR/$FILE" "$MODELS_DIR/current.gguf"

echo
echo "Done. Model linked as $MODELS_DIR/current.gguf"
echo "Next:  ./bench.sh          (measure speed)"
echo "       ./start_server.sh   (start the LLM server)"
echo "       python3 ace_agent.py"
