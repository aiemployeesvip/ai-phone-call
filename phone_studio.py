#!/usr/bin/env python3
"""AI Phone Studio: the control panel for AI Phone Call. Run it, then open http://127.0.0.1:8095

    python phone_studio.py

  Chat       talk to the brain: type, or use your microphone, and hear the answers out loud
  Servers    brain, voice (text-to-speech), ears (speech-to-text) and the phone bridge: status, start, stop, logs
  Brain      search Hugging Face for any GGUF model, download it, use it
  Voice      Qwen3-TTS (built in, clones voices), any Piper voice from Hugging Face, or your own server
  Ears       Nemotron (built in), any faster-whisper model from Hugging Face, or your own server
  Tools      what the brain may use while chatting (time, web search, read a website, calculator, desktop tasks)
  Header     "Connected to TextNow" switch: answer texts and calls, or not
"""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import custom_tools
import model_finder
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Server(ThreadingHTTPServer):
    allow_reuse_address = True   # restart right away, even with old connections still closing
    allow_reuse_port = True      # (the built-in ears use SO_REUSEPORT, so their leftover connections need it too)
    daemon_threads = True

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PHONE_STUDIO_PORT", "8095"))
MODELS = os.environ.get("MODELS", os.path.join(os.path.expanduser("~"), "models"))
BRAINS = os.path.join(MODELS, "brains")
VOICES = os.path.join(HERE, "voices")              # cloned Qwen voices (name.wav + name.txt)
PIPER = os.path.join(HERE, "voices-piper")         # downloaded Piper voices
ENV_FILE = os.path.join(HERE, "watcher.env")
ENGINES = os.path.join(HERE, "engines.json")
STATE = os.path.join(HERE, "studio.json")
LOGS = os.path.join(os.path.expanduser("~"), ".cache", "ai-models")
TEXTNOW_DIR = os.environ.get("TEXTNOW_DIR") or os.path.join(os.path.expanduser("~"), ".local", "share", "textnow-app")
BRAIN = "http://127.0.0.1:8082"
SERVERS = {"brain": 8082, "voice": 8083, "ears": 8084}
MAX_CLONE_SECS = 20
downloads = {}                                     # id -> {name, done, total, state, error}
tool_log = []


# ------------------------------------------------------------------ small helpers
def http(method, url, data=None, headers=None, timeout=10):
    req = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": "ai-phone-call", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read(), r.headers.get("Content-Type", "")


def jpost(url, obj, timeout=180):
    return http("POST", url, json.dumps(obj).encode(), {"Content-Type": "application/json"}, timeout)


def jget(url, timeout=15):
    return json.loads(http("GET", url, timeout=timeout)[1])


def up(url):
    try:
        return http("GET", url, timeout=2)[0] < 500
    except urllib.error.HTTPError as e:
        return e.code < 500
    except (urllib.error.URLError, OSError):
        return False


def load(path, default):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return default


def save(path, obj):
    json.dump(obj, open(path, "w"), indent=1)


def read_env():
    env = {}
    try:
        for line in open(ENV_FILE):
            m = re.match(r"\s*([A-Z_][A-Z0-9_]*)=(.*)", line)
            if m:
                env[m.group(1)] = m.group(2).strip()
    except OSError:
        pass
    return env


def set_env(key, value):
    """value None = remove the line (use the built-in default)."""
    lines = open(ENV_FILE).read().splitlines() if os.path.exists(ENV_FILE) else []
    out = [l for l in lines if not re.match(rf"\s*{key}=", l)]
    if value is not None:
        out.append(f"{key}={value}")
    open(ENV_FILE, "w").write("\n".join(out) + "\n")


def restart_watcher():
    open(os.path.join(HERE, "restart"), "w").close()


def watcher_alive():
    try:
        return time.time() - os.path.getmtime(os.path.join(HERE, "watcher.alive")) < 15
    except OSError:
        return False


def ffmpeg_exe():
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        raise ValueError("ffmpeg is missing: pip install imageio-ffmpeg")


def pip_install(*pkgs):
    """Install what an engine needs into this Python (the one start_models.py and the bridge use)."""
    missing = [p for p in pkgs if subprocess.run([sys.executable, "-c", f"import {p.replace('-', '_').split('[')[0]}"],
                                                 capture_output=True).returncode != 0]
    if missing:
        names = [{"piper": "piper-tts", "faster_whisper": "faster-whisper"}.get(p, p) for p in missing]
        r = subprocess.run([sys.executable, "-m", "pip", "install", *names], capture_output=True, text=True)
        if r.returncode != 0:
            raise ValueError("Couldn't install " + ", ".join(names) + ": " + r.stderr[-300:])


def models_cmd(*args, env=None):
    return subprocess.run([sys.executable, os.path.join(HERE, "start_models.py"), *args], capture_output=True, text=True,
                          env={**os.environ, **(env or {})}, timeout=900).stdout


def server_action(name, action):
    """start / stop / restart one server. The phone bridge is run.py."""
    if name == "phone":
        if action in ("stop", "restart"):
            open(os.path.join(HERE, "stop"), "w").close()
            for _ in range(15):
                if not watcher_alive():
                    break
                time.sleep(1)
        if action in ("start", "restart"):
            time.sleep(1)
            kw = {"cwd": HERE, "stdin": subprocess.DEVNULL, "stdout": open(os.path.join(HERE, "run.log"), "a"), "stderr": subprocess.STDOUT}
            kw.update({"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True})
            subprocess.Popen([sys.executable, os.path.join(HERE, "run.py")], **kw)
        return f"phone bridge {action}ed"
    out = ""
    if action in ("stop", "restart"):
        out += models_cmd("--stop", name)
        time.sleep(2)
    if action in ("start", "restart"):
        out += models_cmd(name)
    return out.strip() or "done"


# ------------------------------------------------------------------ status
def engines():
    return load(ENGINES, {})


def server_info():
    e, env = engines(), read_env()
    v, ears = e.get("voice", {}), e.get("ears", {})
    def model_of(port):
        try:
            d = jget(f"http://127.0.0.1:{port}/v1/models", 2)
            return os.path.basename(str((d.get("data") or d.get("models") or [{}])[0].get("id", "")))
        except Exception:
            return ""
    out = {
        "brain": {"port": 8082, "up": up(f"{BRAIN}/health"), "model": model_of(8082) or os.path.basename(e.get("brain", {}).get("model", ""))},
        "voice": {"port": 8083, "up": up("http://127.0.0.1:8083/health") if v.get("engine") != "custom" else up(v.get("url", "")),
                  "model": {"piper": os.path.basename(v.get("model", "")), "custom": v.get("url", "")}.get(v.get("engine"), "Qwen3-TTS" + (" (clone mode)" if v.get("mode") == "clone" else ""))},
        "ears": {"port": 8084, "up": up("http://127.0.0.1:8084/") if ears.get("engine") != "custom" else True,
                 "model": {"whisper": ears.get("model", ""), "custom": ears.get("url", "")}.get(ears.get("engine"), "Nemotron Speech 0.6B")},
        "phone": {"port": 9222, "up": watcher_alive(), "model": "TextNow + watcher"},
        "sfx": {"port": 8089, "up": up("http://127.0.0.1:8089/v1/audio/voices"), "model": "Chatterbox Turbo (laughs, sighs…)",
                "on": bool(e.get("sfx", {}).get("on"))},
    }
    for k in ("brain", "voice", "ears", "sfx"):   # CPU or GPU, as picked in the Servers tab
        out[k]["device"] = e.get(k, {}).get("device") or {"brain": "gpu", "voice": "auto", "ears": "cpu", "sfx": "cpu"}[k]
    out["brain"]["ngl"] = e.get("brain", {}).get("ngl") or 99
    try:
        used, total = subprocess.run(["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
                                     capture_output=True, text=True, timeout=5).stdout.split(",")[:2]
        out["gpu"] = {"used": int(used), "total": int(total)}
    except Exception:
        out["gpu"] = None
    return out


def voice_info():
    try:
        model = json.dumps(jget("http://127.0.0.1:8083/v1/models", 3)).lower()
        v = jget("http://127.0.0.1:8083/v1/audio/voices", 3)
        items = (v.get("voices", v.get("data", [])) if isinstance(v, dict) else v) or []
        names = sorted({(x.get("name") or x.get("id") or "") if isinstance(x, dict) else str(x) for x in items} - {""})
        return {"can_clone": "base" in model and "customvoice" not in model, "voices": names}
    except Exception:
        return {"can_clone": False, "voices": []}


def saved_clones():
    os.makedirs(VOICES, exist_ok=True)
    out = []
    for f in sorted(os.listdir(VOICES)):
        if f.endswith(".wav"):
            txt = os.path.join(VOICES, f[:-4] + ".txt")
            out.append({"name": f[:-4], "text": open(txt).read().strip() if os.path.exists(txt) else ""})
    return out


# ------------------------------------------------------------------ Hugging Face search + downloads
def hf_search(q, kind):
    if kind == "brain":
        url = "https://huggingface.co/api/models?" + urllib.parse.urlencode({"search": q, "filter": "gguf", "sort": "downloads", "limit": 25})
    elif kind == "qwen":     # Qwen3-TTS GGUFs (qwentts.cpp)
        url = "https://huggingface.co/api/models?" + urllib.parse.urlencode({"search": ("qwen3-tts " + q).strip(), "filter": "gguf", "sort": "downloads", "limit": 25})
    elif kind == "nemo":     # NVIDIA speech GGUFs (nemo-speech.cpp)
        terms = q.strip() or "nemotron speech"
        url = "https://huggingface.co/api/models?" + urllib.parse.urlencode({"search": terms, "filter": "gguf", "sort": "downloads", "limit": 25})
    else:   # whisper
        url = "https://huggingface.co/api/models?" + urllib.parse.urlencode({"search": ("faster-whisper " + q).strip(), "sort": "downloads", "limit": 25})
    return [{"id": m["id"], "downloads": m.get("downloads", 0), "likes": m.get("likes", 0)} for m in jget(url)]


def hf_files(repo, kind="brain"):
    files = jget(f"https://huggingface.co/api/models/{repo}/tree/main?recursive=1")
    if kind in ("qwen", "nemo"):
        return [{"file": f["path"], "gb": round(f.get("size", 0) / 1e9, 2)} for f in files if f.get("type") == "file" and f["path"].endswith(".gguf")]
    return [{"file": f["path"], "gb": round(f.get("size", 0) / 1e9, 2), "lora": "lora" in f["path"].lower()} for f in files
            if f.get("type") == "file" and f["path"].endswith(".gguf") and "mmproj" not in f["path"].lower()]


_piper_index = {}


def piper_search(q):
    global _piper_index
    if not _piper_index:
        _piper_index = jget("https://huggingface.co/rhasspy/piper-voices/resolve/main/voices.json", 30)
    alias = {"british": "great britain", "uk": "great britain", "american": "united states", "us": "united states",
             "australian": "australia", "spanish": "spanish", "mexican": "mexico"}
    words = [alias.get(w, w) for w in q.lower().split()]
    out = []
    for key, v in _piper_index.items():
        lang = v.get("language", {})
        hay = f"{key} {lang.get('name_english', '')} {lang.get('country_english', '')} {v.get('quality', '')}".lower()
        if all(w in hay for w in words):
            onnx = next((f for f in v.get("files", {}) if f.endswith(".onnx")), None)
            size = v.get("files", {}).get(onnx, {}).get("size_bytes", 0)
            out.append({"key": key, "lang": f"{lang.get('name_english', '')} ({lang.get('country_english', '')})", "quality": v.get("quality"),
                        "mb": round(size / 1e6), "onnx": onnx, "have": os.path.exists(os.path.join(PIPER, key + ".onnx"))})
    return sorted(out, key=lambda x: x["key"])[:40]


DL_DIR = os.path.join(HERE, "downloads")


def fetch(url, dest, job, save_progress=lambda: None):
    """Download with progress, resuming a partial file."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    part = dest + ".part"
    have = os.path.getsize(part) if os.path.exists(part) else 0
    req = urllib.request.Request(url, headers={"User-Agent": "ai-phone-studio", **({"Range": f"bytes={have}-"} if have else {})})
    with urllib.request.urlopen(req, timeout=60) as r, open(part, "ab" if have else "wb") as f:
        job["total"] = have + int(r.headers.get("Content-Length") or 0)
        job["done"] = have
        last = 0
        while chunk := r.read(1 << 20):
            f.write(chunk)
            job["done"] += len(chunk)
            if time.time() - last > 1:
                save_progress()
                last = time.time()
    os.replace(part, dest)


def run_download(job_file):
    """The download itself, in its own process (started by start_download) so it keeps going if AI Phone Studio restarts."""
    job = json.load(open(job_file))
    save_progress = lambda: json.dump(job, open(job_file, "w"))
    try:
        kind = job["kind"]
        if kind == "brain":
            dest = os.path.join(BRAINS, job["repo"].replace("/", "__"), os.path.basename(job["file"]))
            fetch(f"https://huggingface.co/{job['repo']}/resolve/main/{urllib.parse.quote(job['file'])}", dest, job, save_progress)
            job["path"] = dest
        elif kind in ("qwen", "nemo"):   # a Qwen3-TTS talker/codec or an NVIDIA speech model (.gguf)
            folder = os.path.expanduser("~/qwentts.cpp/models" if kind == "qwen" else "~/nemo-speech.cpp/models")
            dest = os.path.join(folder, os.path.basename(job["file"]))
            fetch(f"https://huggingface.co/{job['repo']}/resolve/main/{urllib.parse.quote(job['file'])}", dest, job, save_progress)
            job["path"] = dest
        elif kind == "piper":
            base = "https://huggingface.co/rhasspy/piper-voices/resolve/main/"
            fetch(base + job["onnx"], os.path.join(PIPER, job["key"] + ".onnx"), job, save_progress)
            fetch(base + job["onnx"] + ".json", os.path.join(PIPER, job["key"] + ".onnx.json"), {"done": 0, "total": 0})
            job["path"] = os.path.join(PIPER, job["key"] + ".onnx")
        elif kind == "whisper":
            job["state"] = "installing faster-whisper"; save_progress()
            pip_install("faster_whisper")
            job["state"] = "downloading"; save_progress()
            subprocess.run([sys.executable, "-c", "import sys; from faster_whisper import WhisperModel; WhisperModel(sys.argv[1], device='cpu', compute_type='int8')",
                            job["repo"]], check=True, capture_output=True, timeout=3600)
            job["path"] = job["repo"]
            job["done"] = job["total"] = 1
        job["state"] = "done"
    except Exception as e:
        job.update(state="error", error=str(e)[:300])
    save_progress()


def start_download(kind, **kw):
    os.makedirs(DL_DIR, exist_ok=True)
    jid = uuid.uuid4().hex[:8]
    if kind == "piper":
        v = next((x for x in piper_search(kw["key"]) if x["key"] == kw["key"]), None)
        if not v:
            raise ValueError("That Piper voice wasn't found.")
        kw["onnx"] = v["onnx"]
    job = {"id": jid, "kind": kind, "name": kw.get("file") or kw.get("key") or kw.get("repo"), "done": 0, "total": 0,
           "state": "downloading", "started": time.time(), **kw}
    path = os.path.join(DL_DIR, jid + ".json")
    json.dump(job, open(path, "w"))
    kwp = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    kwp.update({"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {"start_new_session": True})
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "--download", path], **kwp)
    return job


def list_downloads():
    out = []
    if os.path.isdir(DL_DIR):
        for f in os.listdir(DL_DIR):
            if f.endswith(".json"):
                try:
                    j = json.load(open(os.path.join(DL_DIR, f)))
                except (OSError, ValueError):
                    continue
                if j["state"] != "downloading" and time.time() - j.get("started", 0) > 86400:
                    os.unlink(os.path.join(DL_DIR, f))   # forget finished ones after a day
                    continue
                out.append(j)
    return sorted(out, key=lambda j: j.get("started", 0))[-8:]


def local_loras():
    """LoRA adapters (.gguf with "lora" in the name) under the models folder."""
    out = []
    for root, _, files in os.walk(MODELS):
        for f in files:
            if f.endswith(".gguf") and "lora" in f.lower():
                p = os.path.join(root, f)
                out.append({"path": p, "name": f, "mb": round(os.path.getsize(p) / 1e6, 1), "folder": root})
    return sorted(out, key=lambda x: x["name"])


def local_brains():
    out = []
    for root, _, files in os.walk(MODELS):
        for f in files:
            if f.endswith(".gguf") and "mmproj" not in f.lower() and "lora" not in f.lower() and "gui-owl" not in root.lower() \
                    and not f.lower().startswith(("qwen-talker", "qwen-tokenizer")) and not re.search(r"nemotron|parakeet|canary", f.lower()):
                p = os.path.join(root, f)
                out.append({"path": p, "name": f, "gb": round(os.path.getsize(p) / 1e9, 2)})
    return sorted(out, key=lambda x: x["name"])


# ------------------------------------------------------------------ using an engine
def use_engine(role, b):
    e = engines()
    if role == "brain":   # keep the GPU settings; LoRAs belong to a brain, so they're cleared when the brain changes
        old = e.get("brain", {})
        e["brain"] = {k: v for k, v in old.items() if k in ("ngl", "device", "ctx")}
        e["brain"]["model"] = b["model"]
        if old.get("model") == b["model"]:
            e["brain"]["loras"] = old.get("loras", [])
    elif role == "voice":
        eng = b.get("engine", "qwen")
        if eng == "piper":
            pip_install("piper")
            model = b["model"] if os.path.isabs(b["model"]) else os.path.join(HERE, b["model"])
            e["voice"] = {"engine": "piper", "model": model}
            set_env("VOICE_URL", None)
        elif eng == "custom":
            e["voice"] = {"engine": "custom", "url": b["url"].rstrip("/")}
            set_env("VOICE_URL", b["url"].rstrip("/") + "/v1/audio/speech")
        else:
            e["voice"] = {"engine": "qwen", "mode": "clone" if b.get("mode") == "clone" else "builtin"}
            set_env("VOICE_URL", None)
    elif role == "ears":
        eng = b.get("engine", "nemo")
        if eng == "whisper":
            pip_install("faster_whisper")
            e["ears"] = {"engine": "whisper", "model": b["model"]}
            set_env("EARS_URL", None)
        elif eng == "custom":
            e["ears"] = {"engine": "custom", "url": b["url"].rstrip("/")}
            set_env("EARS_URL", re.sub(r"^http", "ws", b["url"].rstrip("/")) + "/v1/audio/transcriptions/realtime")
        else:
            e["ears"] = {"engine": "nemo"}
            set_env("EARS_URL", None)
    save(ENGINES, e)
    name = role
    if e.get(name, {}).get("engine") == "custom":
        models_cmd("--stop", name)
        out = "using your server"
    else:
        out = server_action(name, "restart")
    if role in ("voice", "ears"):
        restart_watcher()
    return out


# ------------------------------------------------------------------ voice: clone, speak, listen
def clone(name, audio, transcript):
    name = re.sub(r"[^a-z0-9_-]", "", name.lower().replace(" ", "_"))[:32]
    if not name:
        raise ValueError("Give the voice a name (letters and numbers).")
    os.makedirs(VOICES, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
        f.write(audio)
        src = f.name
    wav = os.path.join(VOICES, name + ".wav")
    r = subprocess.run([ffmpeg_exe(), "-y", "-loglevel", "error", "-i", src, "-t", str(MAX_CLONE_SECS), "-ac", "1", "-ar", "24000",
                        "-af", "silenceremove=start_periods=1:start_threshold=-45dB", wav], capture_output=True, text=True)
    os.unlink(src)
    if r.returncode != 0:
        raise ValueError("Couldn't read that audio file: " + r.stderr.strip()[-200:])
    if not transcript:
        try:
            transcript = listen_file(open(wav, "rb").read())
        except Exception:
            transcript = ""
    open(os.path.join(VOICES, name + ".txt"), "w").write(transcript)
    register(name)
    return {"name": name, "text": transcript}


def register(name):
    wav, txt = os.path.join(VOICES, name + ".wav"), os.path.join(VOICES, name + ".txt")
    jpost("http://127.0.0.1:8083/v1/audio/voices", {"name": name, "wav_b64": base64.b64encode(open(wav, "rb").read()).decode(),
                                                     "ref_text": open(txt).read().strip() if os.path.exists(txt) else ""})


def keep_alive():
    """If a server that was running dies (e.g. the GPU ran out of memory), start it again."""
    was = {}
    while True:
        time.sleep(10)
        try:
            info = server_info()
        except Exception:
            continue
        for name in ("brain", "voice", "ears", "sfx"):
            up_now = info[name]["up"]
            if name == "sfx" and not info["sfx"].get("on"):
                was[name] = up_now
                continue
            if was.get(name) and not up_now and engines().get(name, {}).get("engine") != "custom":
                print(f"{name} stopped by itself: restarting it", flush=True)
                try:
                    server_action(name, "start")
                    up_now = server_info()[name]["up"]
                except Exception as e:
                    print(f"couldn't restart {name}: {e}", flush=True)
            was[name] = up_now


def keep_registered():
    while True:
        info = voice_info()
        if info["can_clone"]:
            for v in saved_clones():
                if v["name"] not in info["voices"]:
                    try:
                        register(v["name"])
                    except Exception:
                        pass
        time.sleep(15)


def voice_url():
    v = engines().get("voice", {})
    return (v["url"] + "/v1/audio/speech") if v.get("engine") == "custom" else "http://127.0.0.1:8083/v1/audio/speech"


SOUND_TAG = re.compile(r"\[(laugh|laughs|chuckle|chuckles|giggle|giggles|sigh|sighs|gasp|gasps|cough|sniff|groan|shush|clear throat)\]", re.I)


def sfx_on():
    return bool(engines().get("sfx", {}).get("on"))


def speak(text, voice=None):
    """Text -> WAV. A sentence with a sound tag ([laugh], [sigh]...) is performed by the sound-effects voice (Chatterbox)
    when it's switched on; otherwise the tags are dropped so they're never read out."""
    if SOUND_TAG.search(text):
        cfg = engines().get("sfx", {})
        if cfg.get("on") and up("http://127.0.0.1:8089/v1/audio/voices"):
            try:
                return jpost("http://127.0.0.1:8089/v1/audio/speech", {"input": text, "voice": cfg.get("voice") or voice or ""}, 300)[1]
            except Exception:
                pass
        text = SOUND_TAG.sub("", text).strip() or "Ha!"
    return speak_main(text, voice)


def speak_main(text, voice=None):
    # cap the length (~twice normal speaking time, 12 codec frames a second): short lines can otherwise run on
    frames = int((len(text) / 12 * 2 + 2) * 12)
    # ask for streamed PCM (decoded in small pieces, like phone calls) and wrap it as WAV here: a one-shot "wav"
    # request decodes the whole sentence at once, which needs up to ~1 GB of GPU memory for a long sentence
    pcm = jpost(voice_url(), {"input": text, "voice": voice or read_env().get("VOICE_NAME") or "ryan", "language": "English",
                              "response_format": "pcm", "max_new_tokens": min(900, max(48, frames)),
                              # same seed + a bit less randomness for every sentence, so the voice doesn't drift between sentences
                              "seed": int(os.environ.get("VOICE_SEED", "1234")), "temperature": 0.6})[1]
    import io, wave
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(24000); w.writeframes(pcm)
    return b.getvalue()


def listen_file(audio):
    """Any audio -> text with the current ears."""
    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
        f.write(audio)
        src = f.name
    wav = src + ".wav"
    # pad with silence before and after: streaming ears miss very short words ("Bye!") at the edges of a clip
    subprocess.run([ffmpeg_exe(), "-y", "-loglevel", "error", "-i", src, "-ac", "1", "-ar", "16000",
                    "-af", "adelay=400:all=1,apad=pad_dur=0.8", wav], check=True, capture_output=True)
    import array
    with open(wav, "rb") as f:   # too quiet to be speech: don't ask the ears (models invent words from silence)
        pcm = array.array("h", f.read()[44:])
    if len(pcm) and (sum(x * x for x in pcm[::4]) / len(pcm[::4])) ** 0.5 < 120:
        os.unlink(src); os.unlink(wav)
        return ""
    ears = engines().get("ears", {})
    base = ears["url"] if ears.get("engine") == "custom" else "http://127.0.0.1:8084"
    url = base + "/v1/audio/transcriptions"
    try:   # use the server's own model name (the built-in ears reject "whisper-1")
        model = (jget(base + "/v1/models", 3).get("data") or [{}])[0].get("id") or "whisper-1"
    except Exception:
        model = "whisper-1"
    bnd = uuid.uuid4().hex
    body = (f"--{bnd}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\n{model}\r\n"
            f"--{bnd}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"clip.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode()
    body += open(wav, "rb").read() + f"\r\n--{bnd}--\r\n".encode()
    os.unlink(src); os.unlink(wav)
    return json.loads(http("POST", url, body, {"Content-Type": f"multipart/form-data; boundary={bnd}"}, 120)[1]).get("text", "").strip()


# ------------------------------------------------------------------ tools the brain can use
def t_time(_):
    return time.strftime("%A %B %d %Y, %I:%M %p")


def t_calc(a):
    expr = str(a.get("expression", ""))
    if not re.fullmatch(r"[0-9+\-*/(). %]+", expr):
        return "Only numbers and + - * / ( ) % are allowed."
    return str(eval(expr, {"__builtins__": {}}, {}))


def t_search(a):
    q = urllib.parse.quote(str(a.get("query", "")))
    html = http("GET", f"https://html.duckduckgo.com/html/?q={q}", timeout=15)[1].decode("utf-8", "replace")
    out = []
    for m in re.finditer(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>.*?class="result__snippet"[^>]*>(.*?)</a>', html, re.S):
        link = urllib.parse.unquote(re.sub(r".*uddg=([^&]+).*", r"\1", m.group(1)))
        clean = lambda s: re.sub(r"<[^>]+>", "", s).strip()
        out.append(f"- {clean(m.group(2))} ({link}): {clean(m.group(3))}")
        if len(out) >= 5:
            break
    return "\n".join(out) or "No results."


def t_read(a):
    html = http("GET", str(a.get("url", "")), timeout=15)[1].decode("utf-8", "replace")
    text = re.sub(r"(?s)<(script|style).*?</\1>", " ", html)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:3000]


def t_desktop(a):
    agent = os.environ.get("OWL_AGENT") or next((p for p in [os.path.expanduser("~/gui-owl-agent/owl_agent.py"),
                                                             os.path.expanduser("~/Desktop/GUI-Owl-Zoom/owl_agent.py")] if os.path.exists(p)), None)
    if not agent:
        return "GUI-Owl Agent isn't installed (github.com/aiemployeesvip/gui-owl-agent)."
    r = subprocess.run([sys.executable, agent, str(a.get("task", ""))], capture_output=True, text=True, timeout=600)
    return (r.stdout or r.stderr)[-1500:]


TOOLS = {
    "get_time": (t_time, "Get the current date and time.", {}),
    "calculator": (t_calc, "Do arithmetic exactly.", {"expression": {"type": "string", "description": "e.g. (12.5*4)+3"}}),
    "web_search": (t_search, "Search the web and get the top results.", {"query": {"type": "string"}}),
    "read_website": (t_read, "Read the text of a web page.", {"url": {"type": "string"}}),
    "desktop_task": (t_desktop, "Do a task on this computer's screen with the mouse and keyboard (GUI-Owl Agent).",
                     {"task": {"type": "string", "description": "e.g. open firefox then search weather"}}),
}
TOOL_DEFAULTS = {"get_time": True, "calculator": True, "web_search": True, "read_website": True, "desktop_task": False}


def tools_enabled():
    return {**TOOL_DEFAULTS, **load(STATE, {}).get("tools", {})}


def text_log(n=60):
    """Recent texts/calls (from the watcher's events.jsonl) merged with custom-tool runs, newest first."""
    rows = []
    try:
        with open(os.path.join(TEXTNOW_DIR, "events.jsonl"), errors="replace") as f:
            lines = f.readlines()[-200:]
        for l in lines:
            try:
                e = json.loads(l)
            except ValueError:
                continue
            kind = e.get("type")
            if kind == "text":
                rows.append({"at": e.get("time", "")[:19].replace("T", " "), "kind": "in", "who": e.get("from", ""), "text": e.get("text", "")})
            elif kind == "sent":
                rows.append({"at": e.get("time", "")[:19].replace("T", " "), "kind": "out", "who": e.get("to", ""), "text": e.get("text", "")})
            elif kind in ("call", "call_ended"):
                rows.append({"at": e.get("time", "")[:19].replace("T", " "), "kind": "call", "who": e.get("from", ""), "text": e.get("detail") or e.get("why") or "call"})
    except OSError:
        pass
    for r in custom_tools.recent(100):
        rows.append({"at": r["at"], "kind": "tool", "who": r.get("who") or r.get("via"), "text": f"{r['tool']}({r['input']}) -> {r['output']}", "ok": r["ok"]})
    return sorted(rows, key=lambda r: r["at"], reverse=True)[:n]


def chat(messages, use_tools=True, think=False):
    messages = trim(messages)
    last = (messages[-1].get("content") if messages else "") or ""
    tool, arg = custom_tools.match(last)
    if tool:   # your own trigger typed in the chat: run the script directly
        ok, out = custom_tools.run(tool, arg, "chat", via="chat")
        used = [{"name": tool["name"], "args": json.dumps({"input": arg}), "result": out[:400]}]
        tool_log.append({"at": time.strftime("%H:%M:%S"), **used[0]})
        return {"reply": out, "tools": used}
    on = [n for n, v in tools_enabled().items() if v] if use_tools else []
    specs = [{"type": "function", "function": {"name": n, "description": TOOLS[n][1],
              "parameters": {"type": "object", "properties": TOOLS[n][2], "required": list(TOOLS[n][2])}}} for n in on]
    mine = [t for t in custom_tools.load() if t.get("enabled")] if use_tools else []
    for t in mine:   # your own tools, offered to the brain as "my_<name>"
        specs.append({"type": "function", "function": {"name": "my_" + t["name"], "description": t["description"] or f"Run the {t['name']} script.",
                      "parameters": {"type": "object", "properties": {"input": {"type": "string", "description": "what to pass to the script"}}, "required": []}}})
    mine = {"my_" + t["name"]: t for t in mine}
    msgs = [{"role": "system", "content": system_prompt()}] + list(messages)
    used = []
    for rnd in range(7):
        last = rnd == 6
        body = {"messages": msgs + ([{"role": "user", "content": "That's enough research: answer my question now with what you found."}] if last else []),
                "max_tokens": 2000, "temperature": 0.7, "chat_template_kwargs": {"enable_thinking": bool(think)}}
        if specs and not last:   # the last round has no tools, so it always ends with an answer
            body["tools"] = specs
        m = json.loads(jpost(f"{BRAIN}/v1/chat/completions", body, 300)[1])["choices"][0]["message"]
        calls = m.get("tool_calls") or []
        if not calls:
            return {"reply": (m.get("content") or "").strip(), "tools": used}
        msgs.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": calls})
        for c in calls:
            name = c["function"]["name"]
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
                if name in mine:
                    result = custom_tools.run(mine[name], str(args.get("input", "")), "brain", via="brain")[1]
                else:
                    result = TOOLS[name][0](args) if name in on else "That tool is turned off."
            except Exception as e:
                result = f"Error: {e}"
            used.append({"name": name, "args": c["function"].get("arguments"), "result": str(result)[:400]})
            tool_log.append({"at": time.strftime("%H:%M:%S"), **used[-1]})
            del tool_log[:-100]
            msgs.append({"role": "tool", "tool_call_id": c.get("id", name), "content": str(result)})
    return {"reply": "(no answer)", "tools": used}


DEFAULT_SYSTEM = "You are a helpful, friendly assistant. Answer as fully as the question needs: a story gets a real story, a quick question gets a quick answer. Use natural spoken sentences (your answers may be read out loud). Use tools only when they help, then answer."


def system_prompt():
    base = load(STATE, {}).get("system") or DEFAULT_SYSTEM
    if sfx_on():
        base += " You can add sound cues like [laugh], [chuckle], [sigh] or [gasp] where they fit naturally; they're performed, not read."
    return base


FILLER_RE = re.compile(r"^\W*(i|i'?m|uh+|um+|hmm+|mm+|ah+|oh+|eh|huh|you|so|and|the|a|thank you|thanks for watching)\W*$", re.I)


def clean(messages):
    """Drop broken bits that make the brain copy them: tiny replies like "I'm" and filler-only messages like "Uh" or "You"
    (noise the mic picked up). Keeps the latest message no matter what."""
    msgs = list(messages)
    out = []
    for i, m in enumerate(msgs):
        text = str(m.get("content") or "").strip()
        last = i == len(msgs) - 1
        if not last and m.get("role") == "assistant" and len(text) < 12:
            continue
        if not last and m.get("role") == "user" and FILLER_RE.match(text):
            continue
        out.append(m)
    while len(out) > 1 and out[0].get("role") == "assistant":   # a chat should start with something the person said
        out.pop(0)
    return out


def trim(messages, budget_chars=12000):
    """Drop the oldest messages so the chat stays inside the brain's window (~3k tokens of history); always keep the latest."""
    messages = clean(messages)
    out, used = [], 0
    for m in reversed(list(messages)):
        n = len(str(m.get("content") or ""))
        if out and used + n > budget_chars:
            break
        out.append(m)
        used += n
    return out[::-1]


def chat_stream(messages, use_tools=True, think=False):
    messages = trim(messages)
    """Like chat(), but yields events as they happen: {"type": "tool"|"delta"|"done"|"error", ...}.
    The brain's words stream out token by token (so the page can start speaking the first sentence right away)."""
    last = (messages[-1].get("content") if messages else "") or ""
    tool, arg = custom_tools.match(last)
    if tool:
        ok, out = custom_tools.run(tool, arg, "chat", via="chat")
        yield {"type": "tool", "name": tool["name"], "args": json.dumps({"input": arg}), "result": out[:400]}
        yield {"type": "delta", "text": out}
        yield {"type": "done"}
        return
    on = [n for n, v in tools_enabled().items() if v] if use_tools else []
    specs = [{"type": "function", "function": {"name": n, "description": TOOLS[n][1],
              "parameters": {"type": "object", "properties": TOOLS[n][2], "required": list(TOOLS[n][2])}}} for n in on]
    mine = [t for t in custom_tools.load() if t.get("enabled")] if use_tools else []
    for t in mine:
        specs.append({"type": "function", "function": {"name": "my_" + t["name"], "description": t["description"] or f"Run the {t['name']} script.",
                      "parameters": {"type": "object", "properties": {"input": {"type": "string"}}, "required": []}}})
    mine = {"my_" + t["name"]: t for t in mine}
    msgs = [{"role": "system", "content": system_prompt()}] + list(messages)
    for rnd in range(7):
        final = rnd == 6
        body = {"messages": msgs + ([{"role": "user", "content": "That's enough research: answer now with what you found."}] if final else []),
                "max_tokens": 2000, "temperature": 0.7, "stream": True,
                "chat_template_kwargs": {"enable_thinking": bool(think)}}   # thinking off = it starts answering right away
        if specs and not final:
            body["tools"] = specs
        req = urllib.request.Request(f"{BRAIN}/v1/chat/completions", json.dumps(body).encode(), {"Content-Type": "application/json"})
        text, calls = "", {}
        with urllib.request.urlopen(req, timeout=300) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:") or line == "data: [DONE]":
                    continue
                try:
                    d = json.loads(line[5:]).get("choices", [{}])[0].get("delta", {})
                except ValueError:
                    continue
                if d.get("content"):
                    text += d["content"]
                    yield {"type": "delta", "text": d["content"]}
                for tc in d.get("tool_calls") or []:   # tool calls arrive in pieces: put them back together
                    c = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "arguments": ""})
                    c["id"] = tc.get("id") or c["id"]
                    f = tc.get("function") or {}
                    c["name"] += f.get("name") or ""
                    c["arguments"] += f.get("arguments") or ""
        if not calls:
            yield {"type": "done"}
            return
        tcs = [{"id": c["id"] or f"call{i}", "type": "function", "function": {"name": c["name"], "arguments": c["arguments"] or "{}"}} for i, c in sorted(calls.items())]
        msgs.append({"role": "assistant", "content": text, "tool_calls": tcs})
        for c in tcs:
            name = c["function"]["name"]
            try:
                args = json.loads(c["function"]["arguments"] or "{}")
                if name in mine:
                    result = custom_tools.run(mine[name], str(args.get("input", "")), "brain", via="brain")[1]
                else:
                    result = TOOLS[name][0](args) if name in on else "That tool is turned off."
            except Exception as e:
                result = f"Error: {e}"
            ev = {"name": name, "args": c["function"]["arguments"], "result": str(result)[:400]}
            tool_log.append({"at": time.strftime("%H:%M:%S"), **ev})
            del tool_log[:-100]
            yield {"type": "tool", **ev}
            msgs.append({"role": "tool", "tool_call_id": c["id"], "content": str(result)})
    yield {"type": "done"}


# ------------------------------------------------------------------ texts (TextNow)
def read_events(limit=2000):
    try:
        with open(os.path.join(TEXTNOW_DIR, "events.jsonl"), errors="replace") as f:
            lines = f.readlines()[-limit:]
    except OSError:
        return []
    out = []
    for l in lines:
        try:
            out.append(json.loads(l))
        except ValueError:
            pass
    return out


def conversations():
    """Texts grouped by person, newest conversation first."""
    convos = {}
    for e in read_events():
        kind = e.get("type")
        if kind not in ("text", "sent"):
            continue
        who = (e.get("from") if kind == "text" else e.get("to")) or "?"
        c = convos.setdefault(who, {"who": who, "messages": []})
        c["messages"].append({"at": (e.get("time") or "")[:19].replace("T", " "), "dir": "in" if kind == "text" else "out", "text": e.get("text", "")})
    out = sorted(convos.values(), key=lambda c: c["messages"][-1]["at"], reverse=True)
    for c in out:
        c["messages"] = c["messages"][-80:]
        c["last"] = c["messages"][-1]
    return out


def captcha_state():
    on, held = False, 0
    for e in read_events(400):
        if e.get("type") == "captcha":
            on = e.get("state") == "on"
    return {"on": on and watcher_alive()}


def show_textnow():
    """Bring the TextNow window up (e.g. to do TextNow's press-and-hold check)."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.connect_over_cdp("http://127.0.0.1:9222", timeout=10_000)
        page = next(p for c in b.contexts for p in c.pages if "textnow" in p.url)
        cdp = page.context.new_cdp_session(page)
        wid = cdp.send("Browser.getWindowForTarget")["windowId"]
        cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}})
        page.bring_to_front()
    return True


# ------------------------------------------------------------------ web server
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, obj, code=200, ctype="application/json"):
        body = obj if isinstance(obj, bytes) else (obj.encode() if isinstance(obj, str) else json.dumps(obj).encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def raw(self):
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def q(self):
        return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))

    def route(self):
        return urllib.parse.urlparse(self.path).path

    def do_GET(self):
        p, q = self.route(), self.q()
        try:
            if p == "/":   # always the latest page (no stale copy after an update)
                body = PAGE.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if p == "/api/status":
                env = read_env()
                return self.send({"servers": server_info(), "textnow": env.get("TEXTNOW_BOT") == "1", "captcha": captcha_state()["on"], "calls": env.get("CALLS_ON") == "1",
                                  "current_voice": env.get("VOICE_NAME") or "ryan", "engines": engines(), **voice_info(),
                                  "clones": saved_clones(), "downloads": list_downloads()})
            if p == "/api/log":
                name = q.get("name", "brain")
                f = os.path.join(HERE, "watcher.log") if name == "phone" else os.path.join(LOGS, f"{name}.log")
                try:
                    return self.send({"text": open(f, errors="replace").read()[-6000:]})
                except OSError:
                    return self.send({"text": "(no log yet)"})
            if p == "/api/hf/search":
                return self.send(hf_search(q.get("q", ""), q.get("kind", "brain")))
            if p == "/api/hf/files":
                return self.send(hf_files(q["repo"], q.get("kind", "brain")))
            if p == "/api/piper/search":
                return self.send(piper_search(q.get("q", "en_US")))
            if p == "/api/brains":
                return self.send(local_brains())
            if p == "/api/loras":
                b0 = engines().get("brain", {})
                return self.send({"loras": local_loras(), "using": b0.get("loras", []), "brain": b0.get("model", "")})
            if p == "/api/piper/local":
                return self.send(sorted(f[:-5] for f in os.listdir(PIPER) if f.endswith(".onnx")) if os.path.isdir(PIPER) else [])
            if p == "/api/tools":
                return self.send({"tools": [{"name": n, "about": TOOLS[n][1], "on": v} for n, v in tools_enabled().items()], "log": tool_log[-40:],
                                  "mine": custom_tools.load(), "allowed": read_env().get("TOOL_ALLOWED", "")})
            if p == "/api/system":
                return self.send({"system": system_prompt(), "default": DEFAULT_SYSTEM})
            if p == "/api/models":
                found = model_finder.find(force=q.get("refresh") == "1")
                e = engines()
                return self.send({**found, "using": {"voice": e.get("voice", {}), "ears": e.get("ears", {}), "sfx": e.get("sfx", {})}})
            if p == "/api/texts":
                env = read_env()
                return self.send({"convos": conversations(), "captcha": captcha_state(), "settings": {
                    "bot": env.get("TEXTNOW_BOT") == "1", "calls": env.get("CALLS_ON") == "1",
                    "system": (env.get("LLM_SYSTEM") or "").strip('"'), "max_tokens": int(env.get("LLM_MAX_TOKENS") or 200)}})
            if p == "/api/textlog":
                return self.send(text_log())
        except Exception as e:
            return self.send({"error": str(e)[:300]}, 500)
        self.send({"error": "not found"}, 404)

    def do_POST(self):
        p, q = self.route(), self.q()
        try:
            if p == "/api/clone":
                return self.send(clone(q.get("name", ""), self.raw(), q.get("text", "").strip()))
            if p == "/api/listen":
                raw = self.raw()
                heard = listen_file(raw)
                print(f"[listen] heard {len(heard.split())} words", flush=True)
                return self.send({"text": heard})
            b = json.loads(self.raw() or b"{}")
            if p == "/api/chat":
                return self.send(chat(b.get("messages", []), b.get("tools", True), b.get("think", False)))
            if p == "/api/chat/stream":   # newline-delimited JSON events, sent as they happen
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                msgs = b.get("messages", [])
                print(f"[chat] {len(msgs)} messages", flush=True)
                reply = ""
                try:
                    for ev in chat_stream(msgs, b.get("tools", True), b.get("think", False)):
                        if ev.get("type") == "delta":
                            reply += ev.get("text", "")
                        self.wfile.write((json.dumps(ev) + "\n").encode())
                        self.wfile.flush()
                except Exception as e:
                    print(f"[chat] stream ended early: {e.__class__.__name__}: {e}", flush=True)
                    try:
                        self.wfile.write((json.dumps({"type": "error", "message": str(e)[:300]}) + "\n").encode())
                    except Exception:
                        pass
                print(f"[chat] reply: {len(reply)} chars", flush=True)
                self.close_connection = True
                return
            if p == "/api/speak":
                return self.send(speak(b.get("text") or "Hi, thanks for calling. How can I help you today?", b.get("name")), ctype="audio/wav")
            if p == "/api/textnow":
                on = "1" if b.get("on") else "0"
                set_env("TEXTNOW_BOT", on)
                set_env("CALLS_ON", on)
                restart_watcher()
                return self.send({"ok": True, "on": on == "1"})
            if p == "/api/device":   # move a server between CPU and GPU (and the brain's GPU layers), then restart it
                e = engines()
                cfg = e.setdefault(b["name"], {})
                cfg["device"] = b["device"]
                if b.get("ngl") is not None:
                    cfg["ngl"] = max(0, min(99, int(b["ngl"])))
                save(ENGINES, e)
                return self.send({"ok": True, "out": server_action(b["name"], "restart")})
            if p == "/api/loras":   # attach LoRA adapters to the brain, then restart it
                e = engines()
                e.setdefault("brain", {})["loras"] = [{"path": l["path"], "scale": max(0.0, min(2.0, float(l.get("scale", 1.0))))}
                                                       for l in b.get("loras", []) if str(l.get("path", "")).endswith(".gguf")]
                save(ENGINES, e)
                return self.send({"ok": True, "out": server_action("brain", "restart")})
            if p == "/api/brain/delete":   # delete a downloaded brain (never the one in use)
                path = os.path.realpath(str(b.get("path", "")))
                if not path.startswith(os.path.realpath(MODELS) + os.sep) or not path.endswith(".gguf") or not os.path.isfile(path):
                    raise ValueError("That isn't a brain file in your models folder.")
                in_use = os.path.realpath(engines().get("brain", {}).get("model", "") or "/none") == path or \
                    server_info()["brain"]["model"] == os.path.basename(path)
                if in_use and not b.get("force"):
                    raise ValueError("That brain is in use. Switch to another one first, then delete this one.")
                if in_use:   # asked to delete the running brain: stop it first and forget it
                    server_action("brain", "stop")
                    e = engines()
                    e.get("brain", {}).pop("model", None)
                    save(ENGINES, e)
                gb = round(os.path.getsize(path) / 1e9, 2)
                os.unlink(path)
                parent = os.path.dirname(path)
                if parent.startswith(os.path.realpath(BRAINS)) and not os.listdir(parent):
                    os.rmdir(parent)
                return self.send({"ok": True, "freed_gb": gb})
            if p == "/api/server":
                return self.send({"ok": True, "out": server_action(b["name"], b["action"])})
            if p == "/api/download":
                return self.send(start_download(b["kind"], **{k: v for k, v in b.items() if k != "kind"}))
            if p == "/api/use":
                return self.send({"ok": True, "out": use_engine(b["role"], b)})
            if p == "/api/use-voice":
                set_env("VOICE_NAME", b["name"])
                restart_watcher()
                return self.send({"ok": True})
            if p == "/api/delete-clone":
                name = re.sub(r"[^a-z0-9_-]", "", b.get("name", ""))
                for ext in (".wav", ".txt"):
                    f = os.path.join(VOICES, name + ext)
                    if os.path.exists(f):
                        os.unlink(f)
                try:
                    http("DELETE", f"http://127.0.0.1:8083/v1/audio/voices/{name}")
                except Exception:
                    pass
                return self.send({"ok": True})
            if p == "/api/system":
                st = load(STATE, {})
                st["system"] = str(b.get("system", "")).strip()
                save(STATE, st)
                return self.send({"ok": True})
            if p == "/api/texts/send":   # the watcher picks these up from outbox.jsonl and sends them through TextNow
                to, text = str(b.get("to", "")).strip(), str(b.get("text", "")).strip()
                if not to or not text:
                    raise ValueError("Pick a conversation and write a message.")
                if not watcher_alive():
                    raise ValueError("The phone bridge isn't running (Servers tab).")
                with open(os.path.join(HERE, "outbox.jsonl"), "a") as f:
                    f.write(json.dumps({"to": to, "text": text[:1500]}) + "\n")
                return self.send({"ok": True})
            if p == "/api/texts/settings":
                set_env("TEXTNOW_BOT", "1" if b.get("bot") else "0")
                set_env("CALLS_ON", "1" if b.get("calls") else "0")
                if b.get("system") is not None:
                    set_env("LLM_SYSTEM", json.dumps(str(b["system"]).replace("\n", " ").strip()) if str(b["system"]).strip() else None)
                if b.get("max_tokens"):
                    set_env("LLM_MAX_TOKENS", str(max(20, min(2000, int(b["max_tokens"])))))
                restart_watcher()
                return self.send({"ok": True})
            if p == "/api/models/use":
                role, eng = b["role"], b["engine"]
                if role == "voice" and eng == "qwen":
                    low = os.path.basename(b["path"]).lower()
                    e = engines(); e["voice"] = {**e.get("voice", {}), "engine": "qwen", "model": b["path"], "mode": "clone" if "base" in low else "builtin"}
                    save(ENGINES, e)
                    out = server_action("voice", "restart"); restart_watcher()
                    return self.send({"ok": True, "out": out})
                if role == "ears" and eng == "nemo":
                    e = engines(); e["ears"] = {**e.get("ears", {}), "engine": "nemo", "model": b["path"]}
                    save(ENGINES, e)
                    out = server_action("ears", "restart"); restart_watcher()
                    return self.send({"ok": True, "out": out})
                return self.send({"ok": True, "out": use_engine(role, {"engine": eng, "model": b.get("model") or b.get("path")})})
            if p == "/api/models/delete":
                path = os.path.realpath(str(b.get("path", "")))
                home = os.path.realpath(os.path.expanduser("~"))
                if not path.startswith(home + os.sep) or not os.path.exists(path):
                    raise ValueError("That model isn't in your home folder.")
                e = engines()
                used = {os.path.realpath(str(e.get(r, {}).get("model") or "")) for r in ("voice", "ears")}
                if path in used or any(path in u for u in used if u):
                    raise ValueError("That model is in use. Switch to another one first.")
                if os.path.isdir(path):   # a Whisper model in the Hugging Face cache
                    if "models--" not in path or "whisper" not in path.lower():
                        raise ValueError("Only Whisper model folders can be deleted this way.")
                    shutil.rmtree(path)
                elif path.endswith((".gguf", ".onnx")):
                    os.unlink(path)
                    if os.path.exists(path + ".json"):
                        os.unlink(path + ".json")
                else:
                    raise ValueError("That isn't a model file.")
                model_finder.find(force=True)
                return self.send({"ok": True})
            if p == "/api/sfx":
                e = engines()
                cfg = e.setdefault("sfx", {})
                for k in ("on", "voice", "device"):
                    if k in b:
                        cfg[k] = b[k]
                save(ENGINES, e)
                out = server_action("sfx", "restart" if cfg.get("on") else "stop")
                return self.send({"ok": True, "out": out})
            if p == "/api/textnow/show":
                return self.send({"ok": show_textnow()})
            if p == "/api/mytool/save":
                return self.send(custom_tools.save(b))
            if p == "/api/mytool/delete":
                custom_tools.delete(b["name"])
                return self.send({"ok": True})
            if p == "/api/mytool/test":
                t = custom_tools.save(b) if b.get("code") is not None else next(x for x in custom_tools.load() if x["name"] == b["name"])
                ok, out = custom_tools.run(t, str(b.get("input", "")), "test", via="test")
                return self.send({"ok": ok, "output": out})
            if p == "/api/mytool/allowed":
                v = re.sub(r"[^0-9,+ a-zA-Z()-]", "", str(b.get("value", ""))).strip()
                set_env("TOOL_ALLOWED", v or None)
                restart_watcher()
                return self.send({"ok": True})
            if p == "/api/tools":
                st = load(STATE, {})
                st.setdefault("tools", {})[b["name"]] = bool(b["on"])
                save(STATE, st)
                return self.send({"ok": True})
        except urllib.error.HTTPError as e:
            return self.send({"error": f"The server said: {e.read().decode(errors='replace')[:300]}"}, 502)
        except (urllib.error.URLError, OSError) as e:
            return self.send({"error": f"Couldn't reach it ({e}). Is that server running? See the Servers tab."}, 502)
        except (ValueError, KeyError, StopIteration) as e:
            return self.send({"error": str(e) or "bad request"}, 400)
        self.send({"error": "not found"}, 404)


PAGE = open(os.path.join(HERE, "phone_studio.html"), encoding="utf-8").read() if os.path.exists(os.path.join(HERE, "phone_studio.html")) else "<p>phone_studio.html is missing</p>"

if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--download":
        run_download(sys.argv[2])
        sys.exit(0)
    threading.Thread(target=keep_registered, daemon=True).start()
    threading.Thread(target=keep_alive, daemon=True).start()
    print(f"AI Phone Studio: http://127.0.0.1:{PORT}")
    Server(("127.0.0.1", PORT), H).serve_forever()
