#!/usr/bin/env python3
"""start_models.py - start the local AI model servers on Windows, macOS or Linux.

    python start_models.py                    # what this project needs (see DEFAULT below)
    python start_models.py brain eyes         # pick: brain (:8082)  eyes (:8081)  voice (:8083)  ears (:8084)
    python start_models.py --status           # what's running
    python start_models.py --stop             # stop everything this script started

  brain  Ternary-Bonsai-2.5-27B (1-bit) in llama-server. All layers on the GPU, fewer if it runs out of memory.
  eyes   GUI-Owl-1.5-2B in llama-server, on the CPU so the GPU stays free for the brain.
  voice  Qwen3-TTS 0.6B in qwentts.cpp's tts-server. GPU, or the CPU if the GPU is full. VOICE_MODE=clone = Base talker.
  ears   Nemotron Speech Streaming 0.6B in nemo-speech.cpp, on the CPU.

Where things are (override any of them with an environment variable of the same name):
  LLAMA_SERVER  ~/llama.cpp/prebuilt/ (from setup_models.py) or ~/llama.cpp/build/bin/llama-server(.exe)   MODELS ~/models
  TTS_SERVER    ~/qwentts.cpp/build/tts-server(.exe)            EARS_SERVER ~/nemo-speech.cpp/build/cuda-server/bin/nemo-speech
Logs go to ~/.cache/ai-models/<name>.log. Cloned voices in VOICE_DIR are loaded into the voice after it starts.
"""
import base64
import glob
import json
import os
import platform
import shutil
import subprocess
import sys
import time
import urllib.request

HOME = os.path.expanduser("~")
EXE = ".exe" if platform.system() == "Windows" else ""
DEFAULT = ["brain", "voice", "ears"]              # this project's needs
LOGS = os.path.join(HOME, ".cache", "ai-models")
STATE = os.path.join(LOGS, "pids.json")
MODELS = os.environ.get("MODELS", os.path.join(HOME, "models"))
PORTS = {"eyes": 8081, "brain": 8082, "voice": 8083, "ears": 8084, "sfx": 8089}


def env(name, default):
    return os.environ.get(name) or default


def first(*paths):
    for p in paths:
        for hit in sorted(glob.glob(os.path.expanduser(p))):
            if os.path.isfile(hit):
                return hit
    return None


def llama_server():
    return env("LLAMA_SERVER", None) or first(f"~/llama.cpp/build/bin/llama-server{EXE}", f"~/llama.cpp/build/bin/Release/llama-server{EXE}",
                                              f"~/llama.cpp/prebuilt/llama-server{EXE}", f"~/llama.cpp/prebuilt/*/llama-server{EXE}",
                                              f"~/llama.cpp/prebuilt/*/bin/llama-server{EXE}") or shutil.which("llama-server")


def answers(port):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2)
        return True
    except urllib.error.HTTPError as e:
        return e.code < 500 or e.code == 503   # 503 = still loading, but it's there
    except OSError:
        return False


def healthy(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


def port_free(port):
    import socket
    with socket.socket() as sk:
        return sk.connect_ex(("127.0.0.1", port)) != 0


def pids():
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


def save_pid(name, pid):
    p = pids()
    p[name] = pid
    os.makedirs(LOGS, exist_ok=True)
    json.dump(p, open(STATE, "w"))


def launch(name, args, extra_env=None):
    """Start a server in the background (it keeps running after this script ends)."""
    os.makedirs(LOGS, exist_ok=True)
    path = os.path.join(LOGS, f"{name}.log")
    if os.path.exists(path):   # keep the last run's log (handy after a crash)
        os.replace(path, os.path.join(LOGS, f"{name}.prev.log"))
    log = open(path, "w")
    kw = {"stdout": log, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL, "env": {**os.environ, **(extra_env or {})}}
    if platform.system() == "Windows":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        kw["start_new_session"] = True
    p = subprocess.Popen(args, **kw)
    save_pid(name, p.pid)
    return p


def out_of_memory(name):
    try:
        text = open(os.path.join(LOGS, f"{name}.log"), errors="replace").read().lower()
    except OSError:
        return False
    return any(w in text for w in ("out of memory", "failed to allocate", "cudamalloc", "unable to allocate"))


def wait(p, port, secs, need_healthy=True):
    for _ in range(secs):
        if (healthy if need_healthy else answers)(port):
            return True
        if p.poll() is not None:
            return False
        time.sleep(1)
    return False


def stop(p):
    try:
        p.terminate()
        p.wait(10)
    except Exception:
        pass


ENGINES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "engines.json")


def engines():
    """What AI Phone Studio picked: {"brain": {"model": path}, "voice": {"engine": ..., "model": ...}, "ears": {...}}."""
    try:
        return json.load(open(ENGINES_FILE))
    except (OSError, ValueError):
        return {}


def start_bridge(role, name, port):
    """Piper voices / Whisper ears, served by voice_bridge.py with the same API as the built-in engines."""
    e = engines().get(name, {})
    bridge = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voice_bridge.py")
    p = launch(name, [sys.executable, bridge, role, "--engine", e["engine"], "--model", e["model"], "--port", str(port)],
               {"STT_DEVICE": "cuda" if e.get("device") == "gpu" else "cpu"})
    return f"up ({e['engine']}: {os.path.basename(e['model'])})" if wait(p, port, 300) else "didn't start, see " + os.path.join(LOGS, f"{name}.log")


def lora_args(be):
    """LoRA adapters picked in AI Phone Studio's Brain tab: [{"path": ..., "scale": 1.0}, ...] -> --lora-scaled."""
    ok = [l for l in be.get("loras") or [] if os.path.exists(l.get("path", ""))]
    return ["--lora-scaled", ",".join(f"{l['path']}:{float(l.get('scale', 1.0))}" for l in ok)] if ok else []


def start_brain():
    server = llama_server()
    model = env("BONSAI_MODEL", None) or engines().get("brain", {}).get("model") or first(f"{MODELS}/bonsai/Ternary-Bonsai-2.5-27B-PTQ1_0.gguf", f"{MODELS}/bonsai/Ternary-Bonsai-2*-PTQ1_0.gguf")
    if not server or not model:
        return f"skipped: need llama-server ({server or 'not found'}) and Bonsai in {MODELS}/bonsai ({model or 'not found'})"
    be = engines().get("brain", {})
    cpu = be.get("device") == "cpu"
    ngl = 0 if cpu else int(env("BONSAI_NGL", str(be.get("ngl") or 99)))
    while ngl >= 0:
        p = launch("brain", [server, "-m", model, "--host", "127.0.0.1", "--port", "8082", "-ngl", str(ngl),
                             "-c", env("BONSAI_CTX", str(engines().get("brain", {}).get("ctx") or 8192)), "-np", "1", "-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0",
                             # a long chat drops its oldest part instead of failing, and reuses the cached rest (KV shifting)
                             "--context-shift", "--cache-reuse", "256"] + lora_args(be),
                   {"CUDA_VISIBLE_DEVICES": ""} if cpu else None)
        if wait(p, 8082, 300):
            lo = len(lora_args(be)) and len(be.get("loras") or [])
            return f"up ({os.path.basename(model)}{f' + {lo} LoRA' if lo else ''}, {'on the CPU' if cpu else f'{ngl} GPU layers'})"
        stop(p)
        if cpu or not out_of_memory("brain"):
            return "didn't start, see " + os.path.join(LOGS, "brain.log")
        ngl = min(ngl, 64) - 4
    return "doesn't fit on this GPU, see " + os.path.join(LOGS, "brain.log")


def start_eyes():
    server = llama_server()
    model = env("OWL_MODEL", None) or first(f"{MODELS}/gui-owl/GUI-Owl-1.5-2B-Instruct*Q4_K_M.gguf")
    mmproj = env("OWL_MMPROJ", None) or first(f"{MODELS}/gui-owl/GUI-Owl-1.5-2B-Instruct*mmproj*.gguf")
    if not server or not model or not mmproj:
        return f"skipped: need llama-server and GUI-Owl + its mmproj in {MODELS}/gui-owl"
    gpu = env("OWL_NGL", "0")
    p = launch("eyes", [server, "-m", model, "--mmproj", mmproj, "-ngl", gpu, "-np", "1", "--ctx-size", "8192", "-fa", "on",
                        "-ctk", "q8_0", "-ctv", "q8_0", "--host", "127.0.0.1", "--port", "8081",
                        "--image-min-tokens", "1024", "--image-max-tokens", "4096"] + (["--no-mmproj-offload"] if gpu == "0" else []),
               {"CUDA_VISIBLE_DEVICES": ""} if gpu == "0" else None)
    return "up (on the CPU)" if wait(p, 8081, 240) else "didn't start, see " + os.path.join(LOGS, "eyes.log")


def free_vram_mib():
    """Free GPU memory in MiB (0 if there's no NVIDIA GPU)."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10).stdout
        return int(out.split()[0])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return 0


def start_voice():
    e = engines().get("voice", {})
    if e.get("engine") == "custom":
        return f"using your server at {e.get('url')}"
    if e.get("engine") == "piper":
        return start_bridge("tts", "voice", 8083)
    server = env("TTS_SERVER", None) or first(f"~/qwentts.cpp/build/tts-server{EXE}", f"~/qwentts.cpp/build/Release/tts-server{EXE}")
    mdir = os.path.join(HOME, "qwentts.cpp", "models")
    clone = env("VOICE_MODE", env("TTS_VOICE_MODE", "")) == "clone" or e.get("mode") == "clone"
    model = env("TTS_MODEL", None) or (e.get("model") if e.get("engine") == "qwen" and e.get("model") and os.path.exists(e.get("model")) else None) \
        or first(*([f"{mdir}/qwen-talker-0.6b-base-Q4_K_M.gguf"] if clone else
                                               [f"{mdir}/qwen-talker-0.6b-customvoice-Q4_K_M.gguf", f"{mdir}/qwen-talker-0.6b-base-Q4_K_M.gguf"]))
    codec = env("TTS_CODEC", None) or first(f"{mdir}/qwen-tokenizer-12hz-Q4_K_M.gguf")
    if not server or not model or not codec:
        return f"skipped: need qwentts.cpp's tts-server and its models in {mdir}"
    want = e.get("device", "auto")
    if want == "cpu":
        devices = ("CPU",)
    elif want == "gpu":
        devices = ("CUDA0", "CPU")   # GPU, and the CPU only if the GPU fails
    else:
        devices = ("CUDA0", "CPU") if free_vram_mib() >= int(env("VOICE_GPU_MIN_FREE", "1800")) else ("CPU",)   # it needs room to decode
    for device in devices:
        p = launch("voice", [server, "--model", model, "--codec", codec, "--device", device, "--host", "127.0.0.1", "--port", "8083",
                             "--lang", "English"], {"QWENTTS_CTX": env("TTS_CTX", "1024")})
        if wait(p, 8083, 120, need_healthy=False):
            load_cloned_voices()
            return f"up on the {'GPU' if device == 'CUDA0' else 'CPU'} ({os.path.basename(model)})"
        stop(p)
    return "didn't start, see " + os.path.join(LOGS, "voice.log")


def load_cloned_voices():
    here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "voices")   # AI Phone Studio saves them next to itself
    vdir = os.path.expanduser(env("VOICE_DIR", here if os.path.isdir(here) else "~/.local/share/textnow-app/voices"))
    for wav in glob.glob(os.path.join(vdir, "*.wav")):
        txt = wav[:-4] + ".txt"
        body = {"name": os.path.basename(wav)[:-4], "wav_b64": base64.b64encode(open(wav, "rb").read()).decode(),
                "ref_text": open(txt).read().strip() if os.path.exists(txt) else ""}
        try:
            urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8083/v1/audio/voices", json.dumps(body).encode(),
                                                          {"Content-Type": "application/json"}), timeout=120)
            print(f"  loaded cloned voice {body['name']!r}")
        except OSError:
            pass


def start_ears():
    e = engines().get("ears", {})
    if e.get("engine") == "custom":
        return f"using your server at {e.get('url')}"
    if e.get("engine") == "whisper":
        return start_bridge("stt", "ears", 8084)
    server = env("EARS_SERVER", None) or first(f"~/nemo-speech.cpp/build/cuda-server/bin/nemo-speech{EXE}",
                                               f"~/nemo-speech.cpp/build/*/bin/nemo-speech{EXE}",
                                               f"~/nemo-speech.cpp/prebuilt/*/bin/nemo-speech{EXE}") or shutil.which("nemo-speech")
    model = env("EARS_MODEL", None) or (e.get("model") if e.get("engine", "nemo") == "nemo" and e.get("model") and os.path.exists(e.get("model")) else None) \
        or first("~/nemo-speech.cpp/models/nemotron-speech-streaming-en-0.6b*.gguf")
    if not server or not model:
        return "skipped: need nemo-speech.cpp and the Nemotron speech model in ~/nemo-speech.cpp/models"
    dev = "cuda" if e.get("device") == "gpu" else "cpu"
    p = launch("ears", [server, "serve", "--asr-model", model, "--device", dev, "--host", "127.0.0.1", "--port", "8084", "--no-ui"])
    return f"up (on the {'GPU' if dev == 'cuda' else 'CPU'})" if wait(p, 8084, 180, need_healthy=False) else "didn't start, see " + os.path.join(LOGS, "ears.log")


def start_sfx():
    """The sound-effects voice: Chatterbox Turbo performs [laugh] [sigh] [gasp]... in a cloned voice (port 8089)."""
    e = engines().get("sfx", {})
    cb = os.environ.get("CHATTERBOX_DIR") or os.path.join(HOME, ".local", "share", "ai-staff", "chatterbox")
    py = e.get("python") or first(os.path.join(cb, "venv", "bin", "python"), os.path.join(cb, "venv", "Scripts", "python.exe"))
    here = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(here, "chatterbox_server.py")
    if not py or not os.path.exists(script):
        return "skipped: set up Chatterbox Turbo first (a Python with: pip install chatterbox-tts) - see the README"
    voices = os.pathsep.join([os.path.join(here, "voices"), os.path.join(cb, "voices")])
    extra = {"PORT": "8089", "CHATTERBOX_VOICES": voices}
    if e.get("device", "cpu") == "cpu":
        extra["CUDA_VISIBLE_DEVICES"] = ""
    p = launch("sfx", [py, script], extra)
    return f"up (on the {'CPU' if e.get('device', 'cpu') == 'cpu' else 'GPU'}; the model loads on the first sound)" \
        if wait(p, 8089, 120, need_healthy=False) else "didn't start, see " + os.path.join(LOGS, "sfx.log")


STARTERS = {"brain": start_brain, "eyes": start_eyes, "voice": start_voice, "ears": start_ears, "sfx": start_sfx}


def main():
    args = [a.lower() for a in sys.argv[1:]]
    if "--status" in args:
        for n, port in PORTS.items():
            print(f"{n:6} :{port}  {'up' if answers(port) else 'off'}")
        return 0
    if "--stop" in args:
        only = [a for a in args if a in STARTERS]
        for n, pid in pids().items():
            if only and n not in only:
                continue
            try:
                os.kill(pid, 15)
                print(f"stopped {n}")
            except OSError:
                pass
            for _ in range(30):   # some servers take a few seconds to let go of their port
                if not answers(PORTS[n]) and port_free(PORTS[n]):
                    break
                time.sleep(0.5)
        keep = {n: pid for n, pid in pids().items() if only and n not in only}
        json.dump(keep, open(STATE, "w")) if os.path.exists(STATE) else None
        return 0
    want = [a for a in args if a in STARTERS] or DEFAULT
    explicit = [a for a in args if a in STARTERS]
    if not explicit and engines().get("sfx", {}).get("on"):
        want = list(want) + ["sfx"]   # the sound-effects voice starts with the rest once it's switched on
    for name in ("brain", "voice", "eyes", "ears", "sfx"):   # brain first: it needs the most GPU memory
        if name not in want:
            continue
        if answers(PORTS[name]) or not port_free(PORTS[name]):
            print(f"{name:6} :{PORTS[name]}  already running (or still starting)")
            continue
        print(f"{name:6} :{PORTS[name]}  starting...", flush=True)
        print(f"{name:6} :{PORTS[name]}  {STARTERS[name]()}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
