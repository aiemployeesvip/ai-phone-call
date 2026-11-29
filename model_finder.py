"""model_finder.py - find every voice (TTS) and ears (STT) model already on this computer, so AI Phone Studio can list
them in the right tab without the user pointing at anything.

  voice:  Qwen3-TTS talkers (qwen-talker-*.gguf, used by qwentts.cpp), Piper voices (*.onnx + .onnx.json),
          Chatterbox Turbo (the sound-effects voice: laughs, sighs...) if its server and Python are set up
  ears:   NVIDIA speech models for nemo-speech.cpp (nemotron / parakeet / canary *.gguf),
          faster-whisper models (in the Hugging Face cache or any folder with model.bin + config.json)
"""
import os
import re
import time

HOME = os.path.expanduser("~")
SKIP = {"node_modules", ".git", "__pycache__", "site-packages", "dist-packages", ".npm", ".cargo", ".rustup", "proc", "snap",
        "Trash", ".local/share/Trash", "ComfyUI", ".mozilla", ".config", "Photos", "Pictures", "Videos", "Music"}
_cache = {"t": 0, "data": None}


def _walk(roots, max_depth=6):
    for root in roots:
        root = os.path.expanduser(root)
        if not os.path.isdir(root):
            continue
        base = root.rstrip(os.sep).count(os.sep)
        for d, dirs, files in os.walk(root):
            if d.count(os.sep) - base >= max_depth:
                dirs[:] = []
            dirs[:] = [x for x in dirs if x not in SKIP and not (x.startswith(".") and x not in (".cache", ".local"))]
            yield d, dirs, files


def find(force=False):
    if not force and _cache["data"] and time.time() - _cache["t"] < 60:
        return _cache["data"]
    voice, ears, seen = [], [], set()
    roots = ["~"]
    for d, dirs, files in _walk(roots):
        for f in files:
            p = os.path.join(d, f)
            if p in seen:
                continue
            low = f.lower()
            try:
                size = os.path.getsize(p)
            except OSError:
                continue
            if low.startswith("qwen-talker") and low.endswith(".gguf"):
                seen.add(p)
                voice.append({"engine": "qwen", "name": f, "path": p, "mb": round(size / 1e6),
                              "kind": "clone (Base)" if "base" in low else "named voices (CustomVoice)" if "customvoice" in low else "voice design"})
            elif low.endswith(".onnx") and os.path.exists(p + ".json"):
                seen.add(p)
                voice.append({"engine": "piper", "name": f[:-5], "path": p, "mb": round(size / 1e6), "kind": "Piper voice"})
            elif low.endswith(".gguf") and re.search(r"nemotron|parakeet|canary|fastconformer", low) and "speech" in low or \
                    (low.endswith(".gguf") and re.search(r"parakeet|canary", low)):
                seen.add(p)
                ears.append({"engine": "nemo", "name": f, "path": p, "mb": round(size / 1e6), "kind": "NVIDIA speech (nemo-speech.cpp)"})
        if "model.bin" in files and "config.json" in files and re.search(r"whisper", d, re.I):
            # a faster-whisper (CTranslate2) model folder, e.g. the Hugging Face cache snapshot
            repo = re.search(r"models--([^/\\\\]+)--([^/\\\\]+)", d)
            name = f"{repo.group(1)}/{repo.group(2)}" if repo else os.path.basename(d)
            if name not in seen:
                seen.add(name)
                size = sum(os.path.getsize(os.path.join(d, x)) for x in files if os.path.isfile(os.path.join(d, x)))
                top = d[: d.index("models--")] + f"models--{repo.group(1)}--{repo.group(2)}" if repo else d
                ears.append({"engine": "whisper", "name": name, "path": top, "model": name if repo else d, "mb": round(size / 1e6), "kind": "Whisper (faster-whisper)"})
    sfx = None
    cb = os.environ.get("CHATTERBOX_DIR") or os.path.join(HOME, ".local", "share", "ai-staff", "chatterbox")
    for py in (os.path.join(cb, "venv", "bin", "python"), os.path.join(cb, "venv", "Scripts", "python.exe")):
        if os.path.exists(py):
            vdir = os.path.join(cb, "voices")
            sfx = {"engine": "chatterbox", "name": "Chatterbox Turbo", "python": py, "dir": cb,
                   "voices": sorted(f[:-4] for f in os.listdir(vdir) if f.endswith(".wav")) if os.path.isdir(vdir) else []}
            break
    data = {"voice": sorted(voice, key=lambda x: x["name"]), "ears": sorted(ears, key=lambda x: x["name"]), "sfx": sfx}
    _cache.update(t=time.time(), data=data)
    return data


if __name__ == "__main__":
    import json
    t = time.time()
    d = find(True)
    print(json.dumps(d, indent=1)[:3000])
    print(f"scan took {time.time() - t:.1f}s")
