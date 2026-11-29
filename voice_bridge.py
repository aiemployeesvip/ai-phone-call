#!/usr/bin/env python3
"""voice_bridge.py - run other speech engines behind the same API the phone engine uses, so you can swap them in.

    python voice_bridge.py tts --engine piper   --model voices/en_US-amy-medium.onnx      --port 8083
    python voice_bridge.py stt --engine whisper --model Systran/faster-whisper-small.en   --port 8084

Text-to-speech (the AI's voice)  POST /v1/audio/speech {input, voice, response_format: "pcm"|"wav"}
                                 -> 24 kHz 16-bit mono (pcm streams as it's made), GET /v1/audio/voices, GET /health
Speech-to-text (the AI's ears)   POST /v1/audio/transcriptions (a file)                -> {"text": ...}
                                 WebSocket /v1/audio/transcriptions/realtime (calls): send 16 kHz 16-bit mono audio,
                                 get "...transcription.delta" and "...transcription.completed" events after each pause.
Needs: piper-tts (tts) or faster-whisper (stt), numpy. AI Phone Studio installs them for you.
"""
import argparse
import base64
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Server(ThreadingHTTPServer):
    allow_reuse_address = True   # restart right away, even with old connections still closing
    allow_reuse_port = True      # (the built-in ears use SO_REUSEPORT, so their leftover connections need it too)
    daemon_threads = True

import numpy as np

RATE_OUT = 24000   # what the phone engine plays
RATE_IN = 16000    # what the phone engine sends


# ------------------------------------------------------------------ engines
class PiperTTS:
    def __init__(self, model):
        from piper import PiperVoice
        self.voice = PiperVoice.load(model)
        self.name = os.path.basename(model).rsplit(".onnx", 1)[0]
        self.rate = self.voice.config.sample_rate

    def stream(self, text):
        """Yields 24 kHz 16-bit mono PCM, sentence by sentence."""
        if hasattr(self.voice, "synthesize") and not hasattr(self.voice, "synthesize_stream_raw"):
            for chunk in self.voice.synthesize(text):   # piper-tts 1.3+
                yield resample(np.frombuffer(chunk.audio_int16_bytes, np.int16), chunk.sample_rate)
        else:
            for raw in self.voice.synthesize_stream_raw(text):
                yield resample(np.frombuffer(raw, np.int16), self.rate)


class WhisperSTT:
    def __init__(self, model):
        from faster_whisper import WhisperModel
        device = os.environ.get("STT_DEVICE", "cpu")   # the CPU by default: the GPU belongs to the brain
        self.model = WhisperModel(model, device=device, compute_type="int8" if device == "cpu" else "float16")

    def text(self, audio_f32):
        segments, _ = self.model.transcribe(audio_f32, beam_size=1, vad_filter=False, condition_on_previous_text=False)
        return " ".join(s.text.strip() for s in segments).strip()


def resample(x, rate):
    if rate == RATE_OUT or len(x) == 0:
        return x.astype(np.int16).tobytes()
    n = int(len(x) * RATE_OUT / rate)
    y = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x.astype(np.float32))
    return y.astype(np.int16).tobytes()


def decode_any(data):
    """Any audio file -> 16 kHz mono float32 (via ffmpeg, or the copy in imageio-ffmpeg)."""
    exe = shutil.which("ffmpeg")
    if not exe:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
    p = subprocess.run([exe, "-loglevel", "error", "-i", "pipe:0", "-ac", "1", "-ar", str(RATE_IN), "-f", "s16le", "pipe:1"],
                       input=data, capture_output=True, timeout=60)
    return np.frombuffer(p.stdout, np.int16).astype(np.float32) / 32768


def wav_bytes(pcm, rate=RATE_OUT):
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(pcm)
    return b.getvalue()


# ------------------------------------------------------------------ tiny WebSocket (server side)
def ws_handshake(h):
    key = h.headers.get("Sec-WebSocket-Key", "")
    acc = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
    h.send_response(101)
    h.send_header("Upgrade", "websocket"); h.send_header("Connection", "Upgrade"); h.send_header("Sec-WebSocket-Accept", acc)
    h.end_headers()


def ws_recv(f):
    """One message: (opcode, payload) or (None, None) when closed."""
    data, op0 = b"", None
    while True:
        head = f.read(2)
        if len(head) < 2:
            return None, None
        fin, op, masked, n = head[0] & 0x80, head[0] & 0x0F, head[1] & 0x80, head[1] & 0x7F
        if n == 126:
            n = struct.unpack(">H", f.read(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", f.read(8))[0]
        mask = f.read(4) if masked else b"\0\0\0\0"
        body = bytearray(f.read(n))
        for i in range(len(body)):
            body[i] ^= mask[i % 4]
        if op == 8:
            return None, None
        if op in (9, 10):
            continue
        op0 = op0 or op
        data += bytes(body)
        if fin:
            return op0, data


def ws_send_text(w, text):
    b = text.encode()
    n = len(b)
    head = bytes([0x81, n]) if n < 126 else bytes([0x81, 126]) + struct.pack(">H", n) if n < 65536 else bytes([0x81, 127]) + struct.pack(">Q", n)
    w.write(head + b)
    w.flush()


# ------------------------------------------------------------------ server
def make_handler(role, engine, name):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def send_json(self, obj, code=200):
            b = json.dumps(obj).encode()
            self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b)))
            self.end_headers(); self.wfile.write(b)

        def do_GET(self):
            if self.path == "/health":
                return self.send_json({"status": "ok", "engine": name})
            if self.path == "/v1/models":
                return self.send_json({"object": "list", "data": [{"id": name, "object": "model"}]})
            if role == "tts" and self.path == "/v1/audio/voices":
                return self.send_json({"voices": [{"name": engine.name, "kind": "piper"}]})
            if role == "stt" and self.path.startswith("/v1/audio/transcriptions/realtime"):
                return self.realtime()
            self.send_json({"error": "not found"}, 404)

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if role == "tts" and self.path == "/v1/audio/speech":
                req = json.loads(body or b"{}")
                text = str(req.get("input", "")).strip()
                if req.get("response_format", "pcm") == "wav":
                    pcm = b"".join(engine.stream(text))
                    out = wav_bytes(pcm)
                    self.send_response(200); self.send_header("Content-Type", "audio/wav"); self.send_header("Content-Length", str(len(out)))
                    self.end_headers(); self.wfile.write(out)
                    return
                self.send_response(200); self.send_header("Content-Type", "audio/pcm"); self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for pcm in engine.stream(text):
                    self.wfile.write(f"{len(pcm):X}\r\n".encode() + pcm + b"\r\n"); self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                return
            if role == "stt" and self.path.startswith("/v1/audio/transcriptions"):
                ctype = self.headers.get("Content-Type", "")
                audio = body
                if "multipart/form-data" in ctype:   # pull the file part out
                    bnd = ctype.split("boundary=")[-1].strip('"').encode()
                    for part in body.split(b"--" + bnd):
                        if b'name="file"' in part:
                            audio = part.split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0]
                return self.send_json({"text": engine.text(decode_any(audio))})
            self.send_json({"error": "not found"}, 404)

        def realtime(self):
            """Calls: audio in, text out after each pause (endpointing_ms from session.update, default 500 ms)."""
            ws_handshake(self)
            w, r = self.wfile, self.rfile
            ws_send_text(w, json.dumps({"type": "session.created"}))
            gap_ms, buf, speech, quiet = 500, bytearray(), False, 0.0
            while True:
                op, data = ws_recv(r)
                if op is None:
                    break
                if op == 1:
                    try:
                        ev = json.loads(data)
                        gap_ms = int(ev.get("session", {}).get("endpointing_ms") or gap_ms)
                    except ValueError:
                        pass
                    continue
                x = np.frombuffer(data[: len(data) // 2 * 2], np.int16)
                if not len(x):
                    continue
                loud = float(np.sqrt(np.mean(x.astype(np.float32) ** 2))) > 400
                buf += x.tobytes() if (speech or loud) else b""
                if loud:
                    speech, quiet = True, 0.0
                elif speech:
                    quiet += len(x) / RATE_IN * 1000
                    if quiet >= gap_ms:
                        audio = np.frombuffer(bytes(buf), np.int16).astype(np.float32) / 32768
                        buf, speech, quiet = bytearray(), False, 0.0
                        text = engine.text(audio) if len(audio) > RATE_IN * 0.3 else ""
                        if text:
                            ws_send_text(w, json.dumps({"type": "conversation.item.input_audio_transcription.delta", "delta": text}))
                            ws_send_text(w, json.dumps({"type": "conversation.item.input_audio_transcription.completed", "transcript": text}))
            self.close_connection = True
    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("role", choices=["tts", "stt"])
    ap.add_argument("--engine", required=True, choices=["piper", "whisper"])
    ap.add_argument("--model", required=True)
    ap.add_argument("--port", type=int, required=True)
    a = ap.parse_args()
    engine = PiperTTS(a.model) if a.engine == "piper" else WhisperSTT(a.model)
    name = os.path.basename(a.model)
    print(f"{a.role} ({a.engine}: {name}) on http://127.0.0.1:{a.port}", flush=True)
    Server(("127.0.0.1", a.port), make_handler(a.role, engine, name)).serve_forever()


if __name__ == "__main__":
    main()
