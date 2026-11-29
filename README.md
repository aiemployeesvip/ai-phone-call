# AI Phone Studio

**A local AI receptionist for a real phone number.** It reads and answers texts and picks up phone calls on a free
[TextNow](https://www.textnow.com) number, and talks back in a natural voice, including one you clone by drag and drop.
The brain, ears and voice all run on your own computer.

![License: PolyForm Noncommercial 1.0.0](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-orange)
![Windows | macOS | Linux](https://img.shields.io/badge/runs%20on-Windows%20%7C%20macOS%20%7C%20Linux-informational)
![8 GB VRAM](https://img.shields.io/badge/GPU-8%20GB%20VRAM-success)

> **Low VRAM by design.** Built and tested on an **RTX 4070 Laptop GPU (8 GB VRAM) with 32 GB RAM**. No cloud, no Twilio bill.

![AI Phone Studio: chatting with the brain, which searched the web and read two recipe pages by itself](docs/chat.png)

## What it's good at

- **Never missing a customer:** answers texts and calls 24/7 from a free number.
- **Sounding like your business:** clone any voice from a 5–20 second clip, then pick it with one click.
- **Natural calls:** it waits for the caller to finish (`CALL_TURN_GAP_MS`), keeps spoken answers short, and you can listen in.
- **Reading what people send:** pictures, voice messages and videos are understood, not ignored.
- **Running itself:** `run.py` keeps TextNow and the watcher alive across crashes and reboots.
- **Your choice of AI:** pick any brain, voice or ears from Hugging Face inside AI Phone Studio, like LM Studio. You're not stuck with ours.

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
git clone https://github.com/aiemployeesvip/ai-phone-studio
cd ai-phone-studio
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

Optional, saves VRAM: inside qwentts.cpp, `git apply <path to ai-phone-call>/patches/qwentts-talker-ctx.patch` before building (adds `QWENTTS_CTX`).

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

## AI Phone Studio: the control panel

`python phone_studio.py`, then open **http://127.0.0.1:8095**. The header shows the four servers and the
**Connected to TextNow** switch: on means the AI answers your texts and calls; off leaves them for you.

| Tab | What you can do |
|---|---|
| 💬 **Chat** | Talk to the brain. Type, or turn on **🎙 Voice mode**: it listens all the time, sends when you pause, and **speaks the answer while it's still being written** (sentence by sentence). It uses tools by itself. |
| 💬 **Texts** | Your TextNow conversations in their own area: read them, reply yourself, and set how the AI answers texts (on/off, style, length). |
| 🖥 **Servers** | Brain, voice, ears and the phone bridge: running or not, port, model, **CPU / GPU switch** for each, the brain's **GPU layers**, GPU memory used, **Start / Stop / Restart**, and each one's log. |
| 🧠 **Brain** | Your GGUF models, and **search Hugging Face** for any other (Qwen, Llama, Gemma, Bonsai…). Download with a progress bar, **Use** it, **Delete** old ones, and attach **LoRA adapters** with a strength slider. |
| 🔊 **Voice** | Every voice model already on your computer is found and listed (Use / Delete). Add Qwen3-TTS or Piper voices from Hugging Face, clone voices, and switch on a **sound-effects voice** (Chatterbox Turbo) that really laughs and sighs at `[laugh]` / `[sigh]`. |
 Qwen3-TTS named voices or clone mode, **any Piper voice** from Hugging Face (hundreds, 40+ languages), or your own OpenAI-style server. Drag-and-drop **voice cloning**, **Test** and **Use for calls**. |
| 👂 **Ears** | Every speech-to-text model on your computer is listed (Use / Delete): NVIDIA Nemotron, Parakeet or Canary (search Hugging Face for more), Whisper, or your own server. |
| 🛠 **Tools** | **Make your own tools:** a Python or shell script started by any trigger you pick (`/weather`, `...`, `*`, `!todo`…). Plus the built-in tools, and a **text log** of every text, call and tool run. |

| Servers | Brain from Hugging Face |
|---|---|
| ![Servers tab](docs/servers.png) | ![Brain tab](docs/brain.png) |

| Voice mode (listening, then speaking) | Your own tools + text log |
|---|---|
| ![Voice mode](docs/voice-mode.png) | ![Tools tab](docs/tools.png) |

### Fastest voice chat on an 8 GB card
Put the **brain and the voice on the GPU** and the **ears on the CPU** (Servers tab), keep **🧠 Think first** off, and give the brain as
many GPU layers as still leave room for the voice (63 of 64 for Bonsai 27B on an RTX 4070 Laptop). Measured: the voice makes
speech 6× faster than real time, and the answer starts playing about 3 s after you stop talking.

### TextNow runs out of sight
Once you're signed in, the TextNow window **minimizes itself** and keeps working (the page is laid out virtually, so it reads and
sends texts while minimized). If TextNow asks you to prove you're human, the window pops up, AI Phone Studio shows a **red alert
banner with a sound**, and you get a desktop notification. Texts wait until you've done the check, then go out.

### Sound-effects voice (laughs, sighs)
Like Motion Studio: switch on **Voice → Sound effects voice** and the brain may add `[laugh]`, `[chuckle]`, `[sigh]` or `[gasp]`.
Those sentences are performed by **Chatterbox Turbo** in a cloned voice; everything else stays on the main voice. It needs a
Python with `pip install chatterbox-tts` (set `CHATTERBOX_DIR`, or it uses `~/.local/share/ai-staff/chatterbox/venv`), runs on the
CPU by default (about 2× real time), and loads on the first sound.

### Your own tools (text a trigger, run a script)

In **Tools → Make your own tool**, give it a name, a **trigger**, a one-line description and a script. A text that starts with the
trigger runs it: `/weather Denver` runs the `/weather` tool with `Denver` as its input, and whatever the script prints is texted back.
The input is on stdin and in `$INPUT`; `$SENDER` is the number that texted. The same trigger works in the chat, and the brain can
use your tools on its own (it reads the description). **Test** runs it right away.

Tools run code on your computer, so **by text they only run for numbers you allow** (*Who can start your tools by text*, saved as
`TOOL_ALLOWED`). Empty means nobody by text; `anyone` opens them to every texter, so only do that for harmless tools.

Piper voices and Whisper ears run through `voice_bridge.py`, which serves the same API as the built-in engines, so
calls work the same whichever you pick. AI Phone Studio installs `piper-tts` or `faster-whisper` the first time you choose
one. Your picks are saved in `engines.json`, and `start_models.py` starts whatever you picked.

**Cloning a voice:** switch the voice to *Qwen3-TTS, clone mode*, then drop a 5–20 second clip of one person talking. It
writes down what's said with the ears (or you type it), and the clone is ready in a few seconds. Cloned voices are saved in
`voices/` and loaded back whenever the voice starts. Only clone voices you have permission to use.

## Settings (`watcher.env`)

| Setting | What it does |
|---|---|
| `TEXTNOW_BOT=1` | answer texts with the brain |
| `CALLS_ON=1` | pick up phone calls and talk |
| `VOICE_NAME` | the voice for calls (AI Phone Studio sets it) |
| `LLM_SYSTEM` | the receptionist's instructions: business name, hours, what to say |
| `LLM_MAX_TOKENS`, `LLM_HISTORY` | reply length / how many past messages it remembers |
| `CALL_TURN_GAP_MS` | how long a pause means the caller has finished talking |
| `CALL_SINK`, `BOT_SINK` | call audio devices (see above) |
| `OWL_ALLOWED`, `TEXTNOW_OWL_TASKS` | who may run desktop tasks by text (with [Automate Anything](https://github.com/aiemployeesvip/automate-anything)) |
| `TEXTNOW_WEBHOOK` | also POST every event to this URL ([Social Media Manager](https://github.com/aiemployeesvip/social-media-manager) uses this) |
| `TOOL_ALLOWED` | numbers allowed to start your tools by text (or `anyone`); empty = nobody |
| `MORGAN_ON` | `1` = hand normal texts to Social Media Manager first (falls back to the brain if it isn't running); `0` = the brain answers |

## Files

| File | What it is |
|---|---|
| `run.py` | starts TextNow in Chrome and keeps the watcher running (any OS) |
| `textnow_watcher.py` | the engine: reads texts, answers them, takes calls |
| `phone_studio.py` + `.html` | the control panel: chat, servers, brain/voice/ears from Hugging Face, tools, TextNow switch |
| `voice_bridge.py` | runs Piper voices and Whisper ears behind the built-in engines' API |
| `custom_tools.py` | your own trigger-started tools (stored in `custom_tools/`) |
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
[Social Media Manager](https://github.com/aiemployeesvip/social-media-manager) ·
[Automate Anything](https://github.com/aiemployeesvip/automate-anything) ·
[Motion Studio](https://github.com/aiemployeesvip/motion-studio)

## Licence
**PolyForm Noncommercial License 1.0.0** (see `LICENSE`).

- **Free for noncommercial use:** personal projects, hobbies, study, research, teaching, and use by charities, schools,
  public research groups and government bodies. You can change it and share your changes under the same licence.
- **No commercial use.** Using it to make money, in a business, or in a paid product or service needs a separate
  commercial licence from us: ask by opening an issue on this repository.
- Copies downloaded before 28 November 2026 were released under AGPL-3.0 and stay under AGPL-3.0; this licence applies
  from that date on.

The engines and models keep their own licences. `patches/qwentts-talker-ctx.patch` changes qwentts.cpp (MIT licence).
