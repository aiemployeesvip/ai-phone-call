"""Chatterbox Turbo voice server (:8089) — same API shape as the Qwen TTS server, so Motion Studio can use either.

  GET  /v1/audio/voices                      -> {"voices": ["pinkie", ...]}   (reference clips in ./voices/*.wav)
  POST /v1/audio/voices  {name, wav_b64}     -> register a voice from a 5-15 s reference clip
  POST /v1/audio/speech  {input, voice}      -> audio/wav   ([laugh] [chuckle] [sigh] [gasp] ... are performed, not read)
  POST /v1/audio/transcriptions  (multipart "file", or raw WAV body) -> {"text": ...}   local Whisper on the CPU

The model loads on the first request (so it doesn't hold GPU memory until it's actually used).
"""
import base64, io, json, os, sys, threading, time, wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
# reference clips: CHATTERBOX_VOICES = folders separated by os.pathsep (AI Phone Studio's cloned voices + Motion Studio's)
VOICE_DIRS = [Path(p).expanduser() for p in os.environ.get("CHATTERBOX_VOICES", str(HERE / "voices")).split(os.pathsep) if p]
VOICES = VOICE_DIRS[0]
VOICES.mkdir(parents=True, exist_ok=True)


def voice_file(name):
    for d in VOICE_DIRS:
        if (d / f"{name}.wav").exists():
            return d / f"{name}.wav"
    return None


def all_voices():
    return sorted({f.stem for d in VOICE_DIRS if d.is_dir() for f in d.glob("*.wav")})
PORT = int(os.environ.get("PORT", "8089"))

_model = None
_lock = threading.Lock()
_voice_ready = None  # which reference clip the model is currently conditioned on


def model():
    global _model
    if _model is None:
        import torch
        from chatterbox.tts_turbo import ChatterboxTurboTTS
        device = "cuda" if torch.cuda.is_available() else "cpu"
        t = time.time()
        _model = ChatterboxTurboTTS.from_pretrained(device=device)
        print(f"[chatterbox] model ready on {device} in {time.time() - t:.1f}s", flush=True)
    return _model


_whisper = None
_wlock = threading.Lock()


def transcribe(audio_bytes, language=None):
    """Speech -> text with faster-whisper on the CPU (keeps the GPU free for voices)."""
    global _whisper
    from faster_whisper import WhisperModel
    import tempfile
    with _wlock:
        if _whisper is None:
            t = time.time()
            _whisper = WhisperModel(os.environ.get("WHISPER_MODEL", "base.en"), device="cpu", compute_type="int8")
            print(f"[whisper] ready in {time.time() - t:.1f}s", flush=True)
        with tempfile.NamedTemporaryFile(suffix=".audio") as f:
            f.write(audio_bytes); f.flush()
            segs, _ = _whisper.transcribe(f.name, language=language or None, vad_filter=True, beam_size=1)
            return " ".join(s.text.strip() for s in segs).strip()


def multipart_file(body, ctype):
    """Pull the 'file' part (and 'language') out of a multipart/form-data body."""
    import re
    m = re.search(r'boundary=("?)([^";]+)\1', ctype or "")
    if not m:
        return body, None
    out, lang = None, None
    for part in body.split(("--" + m.group(2)).encode()):
        head, _, data = part.partition(b"\r\n\r\n")
        data = data[:-2] if data.endswith(b"\r\n") else data
        if b'name="file"' in head:
            out = data
        elif b'name="language"' in head:
            lang = data.decode(errors="ignore").strip() or None
    return out, lang


def unload():
    global _model, _voice_ready
    with _lock:
        if _model is None:
            return False
        _model = None; _voice_ready = None
        import gc, torch
        gc.collect(); torch.cuda.empty_cache()
        print("[chatterbox] model unloaded (GPU freed)", flush=True)
        return True


def to_wav(samples, sr):
    """float tensor/array (-1..1) -> 16-bit mono WAV bytes"""
    import numpy as np
    a = samples.detach().cpu().numpy() if hasattr(samples, "detach") else np.asarray(samples)
    a = np.clip(a.reshape(-1), -1, 1)
    pcm = (a * 32767).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(int(sr)); w.writeframes(pcm)
    return buf.getvalue()


def safe(name):
    return "".join(c for c in str(name) if c.isalnum() or c in "-_ ").strip()[:60] or "voice"


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        self.send_header("access-control-allow-origin", "*")
        self.send_header("access-control-allow-headers", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(204, b"")

    def do_GET(self):
        if self.path.startswith("/v1/audio/voices"):
            return self._send(200, {"voices": all_voices()})
        if self.path.startswith("/health"):
            return self._send(200, {"ok": True, "loaded": _model is not None})
        if self.path.startswith("/load"):  # warm the model up now (so the first line isn't slow)
            with _lock:
                model()
            return self._send(200, {"ok": True, "loaded": True})
        if self.path.startswith("/unload"):  # free the GPU for another engine (reloads on the next request)
            return self._send(200, {"ok": True, "unloaded": unload()})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        try:
            n = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(n)
            if self.path.startswith("/v1/audio/transcriptions"):
                ctype = self.headers.get("content-type", "")
                audio, lang = multipart_file(raw, ctype) if "multipart" in ctype else (raw, None)
                if not audio:
                    return self._send(400, {"error": "no audio"})
                t = time.time()
                text = transcribe(audio, lang)
                print(f"[whisper] {time.time() - t:.2f}s {text[:60]!r}", flush=True)
                return self._send(200, {"text": text})
            req = json.loads(raw or b"{}")
            if self.path.startswith("/v1/audio/voices"):
                name = safe(req.get("name"))
                (VOICES / f"{name}.wav").write_bytes(base64.b64decode(req["wav_b64"]))
                return self._send(200, {"ok": True, "name": name})
            if self.path.startswith("/v1/audio/speech"):
                text = str(req.get("input", "")).strip()
                voice = safe(req.get("voice") or "")
                ref = voice_file(voice) or (VOICES / f"{voice}.wav")
                if not text:
                    return self._send(400, {"error": "empty input"})
                global _voice_ready
                with _lock:  # one generation at a time on the GPU
                    m = model()
                    t = time.time()
                    kw = {}
                    if ref.exists() and _voice_ready != str(ref):  # prepare the voice once, reuse it
                        m.prepare_conditionals(str(ref))
                        _voice_ready = str(ref)
                    wav = m.generate(text, **kw)
                data = to_wav(wav, m.sr)
                print(f"[chatterbox] {time.time() - t:.2f}s voice={voice or '-'} text={text[:60]!r}", flush=True)
                return self._send(200, data, "audio/wav")
            self._send(404, {"error": "not found"})
        except Exception as e:  # report, never crash the server
            print("[chatterbox] error:", repr(e), file=sys.stderr, flush=True)
            self._send(500, {"error": str(e)})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"chatterbox server on :{PORT} (voices in {VOICES})", flush=True)
    if os.environ.get("PRELOAD"):
        model()
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
