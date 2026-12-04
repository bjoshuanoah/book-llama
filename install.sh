#!/bin/bash
# Book Llama — one-shot setup for macOS (Apple Silicon)
# Installs Ollama + models, TTS engines, the Qwen3-TTS voice-design venv,
# and the Python server dependencies. Safe to re-run.
set -u

cd "$(dirname "$0")"
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; CYAN='\033[0;36m'; NC='\033[0m'
step() { printf "\n${CYAN}▸ %s${NC}\n" "$1"; }
ok()   { printf "${GREEN}  ✓ %s${NC}\n" "$1"; }
warn() { printf "${YELLOW}  ! %s${NC}\n" "$1"; }
fail() { printf "${RED}  ✗ %s${NC}\n" "$1"; }

ARCH="$(uname -m)"
OS_NAME="$(uname -s)"
if [ "$OS_NAME" != "Darwin" ]; then
  ok "Linux detected — Qwen3-TTS will use CUDA (NVIDIA GPU) if available, else CPU. Ollama voices work everywhere."
elif [ "$ARCH" != "arm64" ]; then
  warn "Intel Mac detected — Qwen3-TTS voice design falls back to CPU (slower); Ollama voices work fine."
fi

# ---------------------------------------------------------------- Ollama
step "Ollama (runtime for lfm3-audio, phonon, and the director LLM)"
if command -v ollama >/dev/null 2>&1; then
  ok "already installed: $(ollama --version 2>/dev/null)"
elif command -v apt-get >/dev/null 2>&1 && [ "$(uname -s)" = "Linux" ]; then
  curl -fsSL https://ollama.com/install.sh | sh
  ok "Ollama installed via ollama.com script"
elif command -v dnf >/dev/null 2>&1 && [ "$(uname -s)" = "Linux" ]; then
  curl -fsSL https://ollama.com/install.sh | sh
  ok "Ollama installed via ollama.com script"
elif [ "$(uname -s)" = "Linux" ]; then
  curl -fsSL https://ollama.com/install.sh | sh
  ok "Ollama installed via ollama.com script"
elif command -v brew >/dev/null 2>&1; then
  brew install ollama
  ok "Ollama installed via Homebrew"
else
  warn "No Homebrew found — installing Homebrew first (requires password)"
  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
  brew install ollama
  ok "Ollama installed via Homebrew"
fi

# Have Ollama serve (it must be reachable at 127.0.0.1:11434)
if ! curl -s -m 2 "http://127.0.0.1:11434/api/tags" >/dev/null 2>&1; then
  step "Starting Ollama service"
  (ollama serve >/dev/null 2>&1 &)
  sleep 3
fi
curl -s -m 2 "http://127.0.0.1:11434/api/tags" >/dev/null 2>&1 \
  && ok "Ollama service is up on 127.0.0.1:11434" \
  || fail "Ollama service unreachable — start it manually with 'ollama serve'"

# ---------------------------------------------------------------- Models
pull() {
  if ollama list 2>/dev/null | grep -q "^$1 "; then
    ok "model already present: $1  ($(ollama list 2>/dev/null | awk -v m="$1" '$1==m {print $3, $4}'))"
  else
    printf "  pulling %s (this can take a while)…\n" "$1"
    ollama pull "$1" && ok "pulled $1" || fail "could not pull $1"
  fi
}
step "Speech + director models"
pull "lfm3-audio"      # main speech engine
pull "phonon:40m-en"   # secondary speech engine
pull "ornith-1.5:9b"   # director LLM (attribution / dossiers)

# ------------------------------------------------- Python server deps
step "Server venv (.venv) and requirements"
if [[ ! -x ".venv/bin/python" ]]; then
  python3 -m venv .venv
fi
ok "venv present"
".venv/bin/pip" install --upgrade pip -q
if ".venv/bin/pip" install -r requirements.txt -q; then
  ok "server dependencies installed"
else
  fail "requirements.txt install failed — see pip output above"
fi

# ------------------------------------------------- Qwen3-TTS (optional)
step "Qwen3-TTS voice-design venv (qwen_tts_venv, ~2 GB torch)"
read -r -p "Install Qwen3-TTS for designed voices? [y/N] " yn
if [[ "$yn" =~ ^[Yy] ]]; then
  if [[ ! -x "qwen_tts_venv/bin/python" ]]; then
    python3 -m venv qwen_tts_venv
  fi
  ok "venv present"
  printf "  installing qwen-tts, torch, torchaudio, soundfile…\n"
  if qwen_tts_venv/bin/pip install -q qwen-tts torch torchaudio soundfile; then
    ok "Qwen3-TTS installed — weights download on first use"
  else
    fail "Qwen3-TTS install failed"
  fi
else
  warn "Skipping Qwen3-TTS (the engine option stays hidden; Ollama voices work fine)"
fi

# ---------------------------------------------------------------- finish
step "Done"
printf "Start the studio:\n"
printf "  ${GREEN}.venv/bin/python server/serve.py --port 8000${NC}\n"
printf "then open http://localhost:8000/create and drop an EPUB.\n"
