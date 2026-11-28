#!/usr/bin/env python3
"""setup_models.py - download the AI engines and models this project needs, for Windows, macOS or Linux.

    python setup_models.py                  # what this project needs (see DEFAULT below)
    python setup_models.py brain eyes voice ears
    python setup_models.py --list           # show what would be downloaded, and the sizes

  engine   llama.cpp (PrismML build, needed for Bonsai's 1-bit format): the prebuilt download for your system and GPU
  brain    Ternary-Bonsai-2.5-27B PTQ1_0                            ~6.0 GB   -> ~/models/bonsai
  eyes     GUI-Owl-1.5-2B Q4_K_M + vision (mmproj)                  ~1.6 GB   -> ~/models/gui-owl
  ears     NVIDIA nemo-speech (prebuilt) + Nemotron Speech 0.6B     ~0.9 GB   -> ~/nemo-speech.cpp
  voice    Qwen3-TTS 0.6B talkers + codec (the tts-server engine itself is built from source, see the README)  ~1.5 GB

Needs: pip install huggingface_hub   (used for the model downloads; resumes if interrupted)
"""
import json
import os
import platform
import shutil
import sys
import tarfile
import urllib.request
import zipfile

HOME = os.path.expanduser("~")
MODELS = os.environ.get("MODELS", os.path.join(HOME, "models"))
DEFAULT = ["engine", "brain", "ears", "voice"]
SYSTEM, MACHINE = platform.system(), platform.machine().lower()
ARM = MACHINE in ("arm64", "aarch64")
NVIDIA = shutil.which("nvidia-smi") is not None

HF = {   # what: [(repo, file, folder, GB)]
    "brain": [("prism-ml/Ternary-Bonsai-2.5-27B-GGUF", "Ternary-Bonsai-2.5-27B-PTQ1_0.gguf", f"{MODELS}/bonsai", 5.99)],
    "eyes": [("mradermacher/GUI-Owl-1.5-2B-Instruct-i1-GGUF", "GUI-Owl-1.5-2B-Instruct.i1-Q4_K_M.gguf", f"{MODELS}/gui-owl", 1.11),
             ("mradermacher/GUI-Owl-1.5-2B-Instruct-GGUF", "GUI-Owl-1.5-2B-Instruct.mmproj-Q8_0.gguf", f"{MODELS}/gui-owl", 0.45)],
    "ears": [("onemira/nemotron-speech-streaming-en-0.6b-gguf", "nemotron-speech-streaming-en-0.6b.q8_0.gguf", f"{HOME}/nemo-speech.cpp/models", 0.70)],
    "voice": [("Serveurperso/Qwen3-TTS-GGUF", f, f"{HOME}/qwentts.cpp/models", gb) for f, gb in
              (("qwen-talker-0.6b-customvoice-Q4_K_M.gguf", 0.60), ("qwen-talker-0.6b-base-Q4_K_M.gguf", 0.63),
               ("qwen-tokenizer-12hz-Q4_K_M.gguf", 0.25))],
}


def latest_assets(repo):
    with urllib.request.urlopen(f"https://api.github.com/repos/{repo}/releases/latest", timeout=30) as r:
        return {a["name"]: a["browser_download_url"] for a in json.load(r)["assets"]}


def pick(assets, *wanted):
    for w in wanted:
        hit = [n for n in assets if w in n and not n.endswith(".sha256")]
        if hit:
            return hit[0]
    return None


def fetch_and_unpack(url, dest):
    os.makedirs(dest, exist_ok=True)
    name = url.rsplit("/", 1)[-1]
    tmp = os.path.join(dest, name)
    print(f"   downloading {name} ...", flush=True)
    with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    if name.endswith(".zip"):
        with zipfile.ZipFile(tmp) as z:
            z.extractall(dest)
    else:
        with tarfile.open(tmp) as t:
            t.extractall(dest, filter="data") if hasattr(tarfile, "data_filter") else t.extractall(dest)
    os.unlink(tmp)
    if SYSTEM != "Windows":   # keep the programs runnable
        for root, _, files in os.walk(dest):
            for f in files:
                if "." not in f or f.endswith((".so", ".dylib")) or ".so." in f:
                    p = os.path.join(root, f)
                    os.chmod(p, os.stat(p).st_mode | 0o111)


def engine_assets():
    """The PrismML llama.cpp download(s) for this system."""
    a = latest_assets("PrismML-Eng/llama.cpp")
    if SYSTEM == "Windows":
        if NVIDIA:
            return [pick(a, "bin-win-cuda-12.4-x64"), pick(a, "cudart-llama-bin-win-cuda-12.4-x64")], a
        return [pick(a, "bin-win-cpu-arm64" if ARM else "bin-win-vulkan-x64")], a
    if SYSTEM == "Darwin":
        return [pick(a, "bin-macos-arm64.tar" if ARM else "bin-macos-x64")], a
    if ARM:
        return [pick(a, "bin-ubuntu-arm64")], a
    return [pick(a, "bin-linux-cuda-12.8-x64") if NVIDIA else pick(a, "bin-ubuntu-vulkan-x64")], a


def ears_asset():
    a = latest_assets("NVIDIA/nemo-speech.cpp")
    want = {"Windows": "windows-aarch64-cuda" if ARM else "windows-x86_64-cpu",
            "Darwin": "macos-aarch64-cpu" if ARM else "macos-x86_64-cpu",
            "Linux": "linux-aarch64-cpu" if ARM else "linux-x86_64-cpu"}[SYSTEM]
    return pick(a, want), a


def hf_download(items):
    try:
        from huggingface_hub import hf_hub_download
    except ImportError:
        sys.exit("Install the downloader first:  pip install huggingface_hub")
    for repo, f, folder, gb in items:
        if os.path.exists(os.path.join(folder, f)):
            print(f"   {f} is already there")
            continue
        print(f"   {f} ({gb} GB) ...", flush=True)
        hf_hub_download(repo, f, local_dir=folder)


def main():
    args = [a.lower() for a in sys.argv[1:]]
    want = [a for a in args if a in ("engine", "brain", "eyes", "ears", "voice")] or DEFAULT
    print(f"System: {SYSTEM} {MACHINE}, NVIDIA GPU: {'yes' if NVIDIA else 'no'}")
    if "--list" in args:
        for w in want:
            if w == "engine":
                names, _ = engine_assets()
                print(f"engine: {', '.join(n for n in names if n)}  -> ~/llama.cpp/prebuilt")
            else:
                for repo, f, folder, gb in HF[w]:
                    print(f"{w}: {f} ({gb} GB) from huggingface.co/{repo}  -> {folder}")
        return 0
    if "engine" in want:
        print("engine: llama.cpp (PrismML)")
        names, assets = engine_assets()
        for n in names:
            if n:
                fetch_and_unpack(assets[n], os.path.join(HOME, "llama.cpp", "prebuilt"))
    if "ears" in want:
        print("ears: nemo-speech + Nemotron Speech")
        n, assets = ears_asset()
        if n:
            fetch_and_unpack(assets[n], os.path.join(HOME, "nemo-speech.cpp", "prebuilt"))
        hf_download(HF["ears"])
    for w in ("brain", "eyes", "voice"):
        if w in want:
            print(f"{w}:")
            hf_download(HF[w])
    if "voice" in want:
        print("voice: the models are in place. Build the tts-server engine once: see 'Voice engine' in the README.")
    print("Done. Start everything with:  python start_models.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
