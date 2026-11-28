#!/usr/bin/env python3
"""call_audio.py - raw 16-bit mono audio in/out for phone calls on Windows and macOS (Linux uses PulseAudio's pacat/parec).

    python call_audio.py record --device "CABLE Output" --rate 16000   > raw PCM on stdout  (what the caller says)
    python call_audio.py play   --device "CABLE-B Input" --rate 24000  < raw PCM on stdin   (the AI's voice)
    python call_audio.py list                                           show the audio devices and their names

The watcher runs these itself. --device matches part of a device name (case doesn't matter).
"""
import argparse
import sys

import sounddevice as sd


def find(name, kind):
    if not name:
        return None
    for i, d in enumerate(sd.query_devices()):
        if name.lower() in d["name"].lower() and d[f"max_{kind}_channels"] > 0:
            return i
    sys.exit(f"No {kind} audio device matching {name!r}. Run: python call_audio.py list")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["record", "play", "list"])
    ap.add_argument("--device", default="")
    ap.add_argument("--rate", type=int, default=16000)
    a = ap.parse_args()
    if a.what == "list":
        for i, d in enumerate(sd.query_devices()):
            print(f"{i:3}  in:{d['max_input_channels']:2}  out:{d['max_output_channels']:2}  {d['name']}")
        return
    block = a.rate // 20   # 50 ms
    if a.what == "record":
        with sd.RawInputStream(samplerate=a.rate, channels=1, dtype="int16", device=find(a.device, "input"), blocksize=block) as s:
            out = sys.stdout.buffer
            while True:
                data, _ = s.read(block)
                out.write(bytes(data))
                out.flush()
    else:
        with sd.RawOutputStream(samplerate=a.rate, channels=1, dtype="int16", device=find(a.device, "output"), blocksize=block) as s:
            src = sys.stdin.buffer
            while True:
                data = src.read(block * 2)
                if not data:
                    break
                s.write(data[: len(data) // 2 * 2])


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, BrokenPipeError):
        pass
