# Bonsai Phone Engine

**A local AI receptionist for a real phone number.** It reads and answers texts and picks up phone calls on a free
[TextNow](https://www.textnow.com) number, and talks back in a natural voice, including one you clone by drag and drop.
The brain, ears and voice all run on your own computer.

![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue)
![Windows | macOS | Linux](https://img.shields.io/badge/runs%20on-Windows%20%7C%20macOS%20%7C%20Linux-informational)
![8 GB VRAM](https://img.shields.io/badge/GPU-8%20GB%20VRAM-success)

> **Low VRAM by design.** Built and tested on an **RTX 4070 Laptop GPU (8 GB VRAM) with 32 GB RAM**. No cloud, no Twilio bill.

![Phone Studio: all four parts running, and a cloned voice answering calls](docs/phone-studio.png)

## What it's good at

- **Never missing a customer:** answers texts and calls 24/7 from a free number.
- **Sounding like your business:** clone any voice from a 5–20 second clip, then pick it with one click.
- **Natural calls:** it waits for the caller to finish (`CALL_TURN_GAP_MS`), keeps spoken answers short, and you can listen in.
- **Reading what people send:** pictures, voice messages and videos are understood, not ignored.
- **Running itself:** `run.py` keeps TextNow and the watcher alive across crashes and reboots.

## How it works

```
TextNow (in Chrome, remote debugging on :9222)
   texts ─► textnow_watcher.py ─► Brain: Bonsai 2.5 27B (:8082) ─► reply typed back into TextNow
   calls ─► caller's audio ─► Ears: Nemotron Speech 0.6B (:8084)
                                └► Brain (a short, speakable answer)
                                     └► Voice: Qwen3-TTS 0.6B (:8083) ─► the caller hears it
```

| Part | Model | Engine | Runs on |
|---|---|---|---|
| Brain | [Ternary-Bonsai-2.5-27B](https://huggingface.co/prism-ml/Ternary-Bonsai-2.5-27B-GGUF) 1-bit PTQ1_0 | [PrismML llama.cpp](https://github.com/PrismML-Eng/llama.cpp) | GPU |
| Ears | Nemotron Speech Streaming 0.6B q8_0 | [NVIDIA nemo-speech.cpp](https://github.com/NVIDIA/nemo-speech.cpp) | CPU |
| Voice | Qwen3-TTS 0.6B Q4_K_M (+ Base talker for cloning) | [qwentts.cpp](https://github.com/ServeurpersoCom/qwentts.cpp) | GPU, or CPU when the GPU is full |

## Quick start

You need **Python 3.10+**, **Google Chrome**, and an **NVIDIA GPU with 8 GB** for the brain (Macs use Metal).

```bash
git clone https://github.com/aiemployeesvip/bonsai-phone-engine
cd bonsai-phone-engine
python -m venv .venv
```

| | Windows (PowerShell) | macOS / Linux |
|---|---|---|
| Activate | `.venv\Scripts\Activate.ps1` | `source .venv/bin/activate` |

```bash
pip install -r requirements.txt
playwright install chromium
```

**Build the voice engine once, before downloading the models** (qwentts.cpp has no prebuilt downloads):

| Windows | macOS | Linux |
|---|---|---|
| `git clone --recurse-submodules https://github.com/ServeurpersoCom/qwentts.cpp %USERPROFILE%\qwentts.cpp`, then run `buildcuda.cmd` (NVIDIA) or `buildvulkan.cmd` in it | `git clone --recurse-submodules https://github.com/ServeurpersoCom/qwentts.cpp ~/qwentts.cpp && cd ~/qwentts.cpp && ./buildcpu.sh` (Metal is used automatically) | same clone, then `./buildcuda.sh` |

Optional, saves VRAM: inside qwentts.cpp, `git apply <path to bonsai-phone-engine>/patches/qwentts-talker-ctx.patch` before building (adds `QWENTTS_CTX`).

Then download everything else:
```bash
python setup_models.py        # llama.cpp + nemo-speech for your OS, Bonsai 2.5, Nemotron and the Qwen3-TTS models (~9 GB)
```

**Run it:**
```bash
python start_models.py        # brain :8082, voice :8083, ears :8084  (VOICE_MODE=clone to clone voices)
cp watcher.env.example watcher.env   # then set TEXTNOW_BOT=1 and CALLS_ON=1   (Windows: copy)
python run.py                 # opens TextNow in Chrome (sign in once) and starts answering
python phone_studio.py        # status + voice cloning: http://127.0.0.1:8095
```
Text your TextNow number from another phone and it answers within seconds.

## Phone calls: route the audio (one-time)

The AI has to hear the caller and speak into TextNow's microphone, so the call audio goes through two virtual audio devices.

| | How |
|---|---|
| **Linux** | Automatic. `run.py` runs `call-audio-setup.sh` (PulseAudio/PipeWire) and points TextNow at it. |
| **Windows** | Install [VB-CABLE](https://vb-audio.com/Cable/) **and** VB-CABLE A+B. In *Settings → System → Sound → Volume mixer*, set Chrome's output to **CABLE Input**. In TextNow (Chrome site settings), set the microphone to **CABLE-A Output**. |
| **macOS** | Install [BlackHole](https://existential.audio/blackhole/) **2ch** and **16ch**. Send Chrome's sound to **BlackHole 2ch** (a Multi-Output Device in *Audio MIDI Setup* lets you hear it too). In TextNow, set the microphone to **BlackHole 16ch**. |

The device names can be changed with `CALL_SINK` (where the caller is heard) and `BOT_SINK` (where the AI speaks);
`python call_audio.py list` shows yours. Calls are tested on Linux; the Windows and macOS routes are new, so please open an
issue if your setup differs.

## Phone Studio: clone a voice

`python phone_studio.py`, then open **http://127.0.0.1:8095**:

- **Status:** shows whether the brain, ears, voice and phone watcher are running.
- **Clone a voice:** drop a 5–20 second clip of one person talking (WAV, MP3, M4A, OGG or WebM) and give it a name.
  It writes down what's said with the ears (or you type it), and the clone is ready in a few seconds.
- **Your voices:** **Test** speaks any sentence. **Use for calls** makes it the voice that answers the phone; the
  watcher restarts with it.

Cloned voices are saved in `voices/` and loaded back whenever the voice starts. Cloning needs the Base talker:
`VOICE_MODE=clone python start_models.py` (PowerShell: `$env:VOICE_MODE="clone"; python start_models.py`).
Only clone voices you have permission to use.

## Settings (`watcher.env`)

| Setting | What it does |
|---|---|
| `TEXTNOW_BOT=1` | answer texts with the brain |
| `CALLS_ON=1` | pick up phone calls and talk |
| `VOICE_NAME` | the voice for calls (Phone Studio sets it) |
| `LLM_SYSTEM` | the receptionist's instructions: business name, hours, what to say |
| `LLM_MAX_TOKENS`, `LLM_HISTORY` | reply length / how many past messages it remembers |
| `CALL_TURN_GAP_MS` | how long a pause means the caller has finished talking |
| `CALL_SINK`, `BOT_SINK` | call audio devices (see above) |
| `OWL_ALLOWED`, `TEXTNOW_OWL_TASKS` | who may run desktop tasks by text (with [GUI-Owl Agent](https://github.com/aiemployeesvip/gui-owl-agent)) |
| `TEXTNOW_WEBHOOK` | also POST every event to this URL ([AI Staff](https://github.com/aiemployeesvip/ai-staff-app) uses this) |

## Files

| File | What it is |
|---|---|
| `run.py` | starts TextNow in Chrome and keeps the watcher running (any OS) |
| `textnow_watcher.py` | the engine: reads texts, answers them, takes calls |
| `phone_studio.py` | status page and drag-and-drop voice cloning |
| `call_audio.py` | call audio in/out on Windows and macOS (Linux uses PulseAudio) |
| `call-audio-setup.sh` | Linux virtual audio devices for calls |
| `setup_models.py` / `start_models.py` | download / start the model servers on any OS |

## Troubleshooting

- **No reply to texts:** `python start_models.py --status`, then check `watcher.log`. The brain must be running.
- **TextNow asks you to prove you're human:** texting pauses and a desktop alert pops up; do the press-and-hold check in its window.
- **Out of GPU memory:** close other GPU apps. The brain backs off GPU layers and the voice moves to the CPU by itself.
- **The caller can't hear the AI:** check the audio routing above, then restart `run.py` so Chrome picks up the devices.

Use it within TextNow's terms and your local laws on automated calls and texts, and tell callers they're talking to an AI.

## Related projects
[AI Staff](https://github.com/aiemployeesvip/ai-staff-app) ·
[GUI-Owl Agent](https://github.com/aiemployeesvip/gui-owl-agent) ·
[Motion Studio](https://github.com/aiemployeesvip/motion-studio)

## Licence
AGPL-3.0 for this code. The engines and models keep their own licences.
