# Bonsai Phone Engine

A local AI receptionist for a **real phone number**: it reads and **answers texts** and **picks up phone calls**
on [TextNow](https://www.textnow.com) and talks back in a natural voice. The brain, ears and voice all run on your own computer.

> **Low VRAM by design.** Everything here runs locally on one gaming laptop: **RTX 4070 Laptop GPU (8 GB VRAM) + 32 GB RAM**. No cloud, no API bills.

## Phone Studio: clone any voice by drag and drop

```
python phone_studio.py        # then open http://127.0.0.1:8095
```
- **Status:** shows whether the brain, ears, voice and phone watcher are running.
- **Clone a voice:** drop a 5–20 second clip of one person talking (WAV, MP3, M4A, OGG or WebM) and give it a name.
  It converts the clip and writes down what's said with the ears (or type it yourself), then clones the voice.
  Cloning takes a few seconds.
- **Your voices:** **Test** speaks any sentence in that voice. **Use for calls** makes it the voice that answers the phone
  (it restarts the watcher with the new voice).

Cloned voices are saved in `voices/` and put back automatically when the voice server restarts. Cloning needs the Qwen3-TTS
**Base** talker, so start the models with `TTS_VOICE_MODE=clone ./start_models.sh`. The default model has built-in voices only.
Only clone voices you have permission to use.

## The pipeline

```
TextNow (Chrome, --remote-debugging-port=9222)
   texts ──► textnow_watcher.py ──► Bonsai brain (llama.cpp :8082) ──► reply typed back into TextNow
   calls ──► caller audio → virtual speaker tn_call_out
                └► STT "ears": NVIDIA nemo-speech.cpp + Nemotron Speech Streaming 0.6B (:8084)
                     └► Bonsai brain (short, speakable answer)
                          └► TTS "voice": qwentts.cpp + Qwen3-TTS 0.6B Q4_K_M (:8083)
                               └► virtual mic tn_bot_mic → the caller hears it
```

| Part | Model | Where |
|---|---|---|
| Brain | **Ternary-Bonsai-2.5-27B**, 1-bit PTQ1_0 GGUF (16K context) | [PrismML llama.cpp](https://github.com/PrismML-Eng/llama.cpp) |
| Ears (STT) | nemotron-speech-streaming-en-0.6b q8_0 | [NVIDIA nemo-speech.cpp](https://github.com/NVIDIA/nemo-speech.cpp) |
| Voice (TTS) | Qwen3-TTS talker 0.6B Q4_K_M + 12 Hz codec | [qwentts.cpp](https://github.com/ServeurpersoCom/qwentts.cpp) + `patches/qwentts-talker-ctx.patch` |

The brain, ears and voice fit on one 8 GB GPU together. `start_models.sh` checks free VRAM, backs off GPU layers if needed,
and moves the voice to the CPU (performance cores only) when the GPU is full.

## What it's good at

- Answering customers by text and phone 24/7 from a free TextNow number, with no Twilio bill.
- Natural turn-taking on calls (`CALL_TURN_GAP_MS`), short spoken replies, and the call audio mirrored to your speakers so you can listen in.
- Reading picture, voice and video attachments, and running desktop tasks by text (with GUI-Owl Agent).
- Restarting itself: the launchers keep TextNow and the watcher alive across crashes and reboots.

## Install: everything you need (Linux, about 9 GB of downloads)

### 1. System packages
```bash
sudo apt install git cmake ninja-build build-essential python3-venv python3-pip \
     libsentencepiece-dev pulseaudio-utils google-chrome-stable   # Chrome: from google.com/chrome if apt can't find it
# NVIDIA driver + CUDA toolkit 12.x (nvcc) for GPU builds
pip install -U "huggingface_hub[cli]"                              # gives the `hf` download command
```

### 2. Build the three engines (all go in your home folder)
```bash
# Brain: PrismML's llama.cpp (needed for Bonsai's 1-bit PTQ1_0 format)
git clone https://github.com/PrismML-Eng/llama.cpp ~/llama.cpp
cmake -S ~/llama.cpp -B ~/llama.cpp/build -DGGML_CUDA=ON -DCMAKE_BUILD_TYPE=Release
cmake --build ~/llama.cpp/build -j --target llama-server

# Ears (speech-to-text): NVIDIA nemo-speech.cpp. Runs on the CPU, so it uses no VRAM
git clone https://github.com/NVIDIA/nemo-speech.cpp ~/nemo-speech.cpp && cd ~/nemo-speech.cpp
git submodule update --init llama.cpp third_party/cpp-httplib
scripts/configure.sh cuda-server && cmake --build --preset cuda-server

# Voice (text-to-speech): qwentts.cpp + our patch (sets the talker's context with QWENTTS_CTX to save VRAM)
git clone https://github.com/ServeurpersoCom/qwentts.cpp ~/qwentts.cpp && cd ~/qwentts.cpp
git apply /path/to/bonsai-phone-engine/patches/qwentts-talker-ctx.patch
./buildcuda.sh
```

### 3. Download the models
| What | File | Size | Command |
|---|---|---|---|
| Brain | Ternary-Bonsai-2.5-27B-PTQ1_0.gguf | 5.99 GB | `hf download prism-ml/Ternary-Bonsai-2.5-27B-GGUF Ternary-Bonsai-2.5-27B-PTQ1_0.gguf --local-dir ~/models/bonsai` |
| Ears | nemotron-speech-streaming-en-0.6b.q8_0.gguf | 0.70 GB | `hf download onemira/nemotron-speech-streaming-en-0.6b-gguf nemotron-speech-streaming-en-0.6b.q8_0.gguf --local-dir ~/nemo-speech.cpp/models` |
| Voice | qwen-talker-0.6b-customvoice-Q4_K_M.gguf | 0.60 GB | `hf download Serveurperso/Qwen3-TTS-GGUF qwen-talker-0.6b-customvoice-Q4_K_M.gguf --local-dir ~/qwentts.cpp/models` |
| Voice, for cloning | qwen-talker-0.6b-base-Q4_K_M.gguf | 0.63 GB | `hf download Serveurperso/Qwen3-TTS-GGUF qwen-talker-0.6b-base-Q4_K_M.gguf --local-dir ~/qwentts.cpp/models` |
| Voice codec | qwen-tokenizer-12hz-Q4_K_M.gguf | 0.25 GB | `hf download Serveurperso/Qwen3-TTS-GGUF qwen-tokenizer-12hz-Q4_K_M.gguf --local-dir ~/qwentts.cpp/models` |
| Eyes (optional, for desktop tasks by text) | GUI-Owl-1.5-2B-Instruct.i1-Q4_K_M.gguf + mmproj-Q8_0 | 1.56 GB | see [GUI-Owl Agent](https://github.com/aiemployeesvip/gui-owl-agent) |

`start_models.sh` uses Bonsai 2.5 from `~/models/bonsai/` (or any Bonsai 2 file already there; set `BONSAI_MODEL=` to use another).

### 4. Start the models
```bash
./start_models.sh        # Bonsai :8082 (GPU), voice :8083 (GPU, or CPU if VRAM is full), ears :8084 (CPU)
curl -s 127.0.0.1:8082/health
```

### 5. Install and start the phone engine
```bash
mkdir -p ~/.local/share/textnow-app && cp -r ./* ~/.local/share/textnow-app/ && cd ~/.local/share/textnow-app
python3 -m venv venv && venv/bin/pip install -r requirements.txt && venv/bin/playwright install chromium
chmod +x *.sh && ./call-audio-setup.sh     # virtual speaker + mic for calls (safe to rerun)
./textnow-launcher.sh &                     # opens TextNow in its own Chrome window: sign in or sign up once
cp watcher.env.example watcher.env          # then edit: TEXTNOW_BOT=1  CALLS_ON=1
./watcher-launcher.sh &                     # the engine: reads texts, answers them, picks up calls
python3 phone_studio.py &                   # Phone Studio (status + voice cloning): http://127.0.0.1:8095
tail -f watcher.log                         # watch it work
```
Text your TextNow number from another phone and it should answer within seconds. Call it and it picks up and talks.
To start everything at login, add `textnow-launcher.sh` and `watcher-launcher.sh` to your desktop's Startup Applications.

### Settings (`watcher.env`)
| Setting | Meaning |
|---|---|
| `TEXTNOW_BOT=1` | answer texts with Bonsai |
| `CALLS_ON=1` | pick up phone calls and talk |
| `CALL_TURN_GAP_MS` | how long a pause means the caller finished talking |
| `LLM_SYSTEM` | the receptionist's instructions (business name, hours, what to say) |
| `LLM_MAX_TOKENS`, `LLM_HISTORY` | reply length / how many past messages it remembers |
| `OWL_ALLOWED`, `TEXTNOW_OWL_TASKS` | who may run desktop tasks by text (via GUI-Owl Agent) |
| `TEXTNOW_WEBHOOK` | also POST every event to this URL (AI Staff uses this) |

### Troubleshooting
- **No reply:** check `curl 127.0.0.1:8082/health` and `watcher.log`. Bonsai must be running.
- **Out of GPU memory:** close other GPU apps. `start_models.sh` already backs off layers and moves the voice to the CPU.
- **Caller can't hear the bot:** rerun `call-audio-setup.sh`, then restart `textnow-launcher.sh` so Chrome picks up the virtual mic.

Use it within TextNow's terms and your local laws on automated calls and texts, and tell callers they're talking to an AI.

## Licence
AGPL-3.0 for this code. The engines and models keep their own licences.
