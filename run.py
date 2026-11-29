#!/usr/bin/env python3
"""run.py - start the phone engine on Windows, macOS or Linux and keep it running.

    python run.py              TextNow in its own Chrome window + the watcher (texts and calls), restarted if they stop
    python run.py --no-chrome  only the watcher (Chrome is already open with --remote-debugging-port=9222)

Settings come from watcher.env (same folder), reread every time the watcher starts. AI Phone Studio restarts the
watcher by creating a file named "restart" here. Logs: watcher.log and chrome.log.
"""
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("TEXTNOW_DIR") or (Path.home() / ".local/share/textnow-app"))
URL = os.environ.get("TEXTNOW_URL", "https://www.textnow.com/messaging")
SYSTEM = platform.system()
ALIVE = HERE / "watcher.alive"
RESTART = HERE / "restart"
STOP = HERE / "stop"          # AI Phone Studio's Servers tab: stop the phone bridge


def chrome_path():
    if os.environ.get("CHROME"):
        return os.environ["CHROME"]
    if SYSTEM == "Windows":
        for base in (os.environ.get("PROGRAMFILES", r"C:\Program Files"), os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                     os.environ.get("LOCALAPPDATA", "")):
            p = Path(base) / "Google/Chrome/Application/chrome.exe"
            if p.exists():
                return str(p)
    if SYSTEM == "Darwin":
        p = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if p.exists():
            return str(p)
    for name in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser", "chrome"):
        if shutil.which(name):
            return shutil.which(name)
    return None


def cdp_up():
    try:
        urllib.request.urlopen("http://127.0.0.1:9222/json/version", timeout=2)
        return True
    except OSError:
        return False


def read_env():
    env = dict(os.environ)
    try:
        for line in (HERE / "watcher.env").read_text().splitlines():
            m = re.match(r"\s*([A-Z_][A-Z0-9_]*)=(.*)", line)
            if m and m.group(2).strip():   # empty lines keep the built-in default
                env[m.group(1)] = m.group(2).strip().strip('"')
    except OSError:
        pass
    env.setdefault("TEXTNOW_DIR", str(DATA))
    return env


def keep_chrome():
    chrome = chrome_path()
    if not chrome:
        print("Google Chrome isn't installed (or set CHROME=/path/to/chrome).", flush=True)
        return
    extra_env = {}
    if SYSTEM == "Linux" and (HERE / "call-audio-setup.sh").exists():
        if subprocess.run(["bash", str(HERE / "call-audio-setup.sh")], capture_output=True).returncode == 0:
            extra_env = {"PULSE_SINK": "tn_call_out", "PULSE_SOURCE": "tn_bot_mic"}   # calls: route TextNow's audio to the AI
    log = open(HERE / "chrome.log", "a")
    while True:
        if not cdp_up():
            print("starting TextNow in Chrome", flush=True)
            subprocess.Popen([chrome, f"--user-data-dir={DATA / 'profile'}", "--remote-debugging-port=9222", f"--app={URL}",
                              "--no-first-run", "--disable-background-timer-throttling", "--disable-renderer-backgrounding",
                              "--autoplay-policy=no-user-gesture-required"],
                             stdout=log, stderr=log, env={**os.environ, **extra_env})
            for _ in range(30):
                if cdp_up():
                    break
                time.sleep(1)
        time.sleep(10)


def keep_watcher():
    log = open(HERE / "watcher.log", "a")
    STOP.unlink(missing_ok=True)
    while True:
        RESTART.unlink(missing_ok=True)
        env = read_env()
        print(f"starting the watcher (voice: {env.get('VOICE_NAME', 'ryan')}, calls: {'on' if env.get('CALLS_ON') == '1' else 'off'})", flush=True)
        p = subprocess.Popen([sys.executable, "-u", str(HERE / "textnow_watcher.py")], stdout=log, stderr=log, env=env, cwd=HERE)
        while p.poll() is None:
            ALIVE.write_text(str(time.time()))
            if STOP.exists():
                print("stopping (asked by AI Phone Studio)", flush=True)
                p.terminate()
                ALIVE.unlink(missing_ok=True)
                STOP.unlink(missing_ok=True)
                return
            if RESTART.exists():
                print("restarting the watcher (settings changed)", flush=True)
                p.terminate()
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    p.kill()
                break
            time.sleep(2)
        else:
            print(f"the watcher stopped ({p.returncode}), starting it again in 5 s", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    DATA.mkdir(parents=True, exist_ok=True)
    if "--no-chrome" not in sys.argv:
        threading.Thread(target=keep_chrome, daemon=True).start()
        time.sleep(3)
    try:
        keep_watcher()
    except KeyboardInterrupt:
        ALIVE.unlink(missing_ok=True)
