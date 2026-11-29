"""custom_tools.py - tools you write yourself, started by a trigger at the start of a text (or in the chat).

Each tool is custom_tools/<name>.json: {name, trigger, description, lang: "python"|"shell", code, enabled}.
  - A text that starts with the trigger runs the tool; the rest of the text is its input. Whatever the script
    prints is texted back.  e.g. trigger "/weather", text "/weather Denver" -> input "Denver".
  - Triggers can be anything: "/", "...", "*", "!todo", "#", a word...  The longest matching trigger wins.
  - The input arrives on stdin and in the INPUT environment variable; SENDER has the number that texted.
  - The brain can also use enabled tools in the chat (it sees the name and description).
Who may start tools BY TEXT: TOOL_ALLOWED in watcher.env (comma-separated numbers, or "anyone"). Empty = nobody.
In AI Phone Studio's chat, on your own computer, they always work. Every run is logged in custom_tools/log.jsonl.
"""
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DIR = os.path.join(HERE, "custom_tools")
LOG = os.path.join(DIR, "log.jsonl")
TIMEOUT = int(os.environ.get("TOOL_TIMEOUT", "60"))
MAX_OUT = 1500


def slug(name):
    return re.sub(r"[^a-z0-9_]+", "_", str(name).strip().lower()).strip("_")[:40]


def load():
    os.makedirs(DIR, exist_ok=True)
    out = []
    for f in sorted(os.listdir(DIR)):
        if f.endswith(".json"):
            try:
                out.append(json.load(open(os.path.join(DIR, f))))
            except (OSError, ValueError):
                pass
    return out


def save(tool):
    name = slug(tool.get("name"))
    if not name:
        raise ValueError("Give the tool a name.")
    trig = str(tool.get("trigger", "")).strip()
    if not trig:
        raise ValueError("Give the tool a trigger, like /weather or ... or *")
    t = {"name": name, "trigger": trig, "description": str(tool.get("description", "")).strip()[:300],
         "lang": "shell" if tool.get("lang") == "shell" else "python", "code": str(tool.get("code", "")),
         "enabled": bool(tool.get("enabled", True))}
    os.makedirs(DIR, exist_ok=True)
    json.dump(t, open(os.path.join(DIR, name + ".json"), "w"), indent=1)
    return t


def delete(name):
    p = os.path.join(DIR, slug(name) + ".json")
    if os.path.exists(p):
        os.unlink(p)


def match(text):
    """(tool, input) for the enabled tool whose trigger starts this text, else (None, None)."""
    low = (text or "").lstrip().lower()
    hits = [t for t in load() if t.get("enabled") and low.startswith(t["trigger"].lower())]
    if not hits:
        return None, None
    t = max(hits, key=lambda x: len(x["trigger"]))
    return t, (text or "").lstrip()[len(t["trigger"]):].strip()


def allowed(sender, setting=None):
    """May this number start tools by text? setting = TOOL_ALLOWED ("anyone", or numbers). Empty = nobody."""
    setting = (os.environ.get("TOOL_ALLOWED", "") if setting is None else setting).strip()
    if setting.lower() == "anyone":
        return True
    digits = lambda s: re.sub(r"\D", "", s)[-10:]
    return bool(digits(sender)) and digits(sender) in {digits(n) for n in setting.split(",") if digits(n)}


def run(tool, arg, sender="", via="text"):
    """Run a tool; returns (ok, output text)."""
    env = {**os.environ, "INPUT": arg, "SENDER": sender, "TOOL_NAME": tool["name"]}
    t0 = time.time()
    try:
        if tool.get("lang") == "shell":
            cmd = ["cmd", "/c", tool["code"]] if os.name == "nt" else ["bash", "-c", tool["code"]]
        else:
            path = os.path.join(DIR, tool["name"] + ".py")
            open(path, "w", encoding="utf-8").write(tool["code"])
            cmd = [sys.executable, path]
        p = subprocess.run(cmd, input=arg, capture_output=True, text=True, timeout=TIMEOUT, env=env, cwd=DIR)
        ok = p.returncode == 0
        out = (p.stdout.strip() or ("" if ok else p.stderr.strip()) or ("(done)" if ok else f"(failed, exit {p.returncode})"))
    except subprocess.TimeoutExpired:
        ok, out = False, f"(stopped: took longer than {TIMEOUT}s)"
    except Exception as e:
        ok, out = False, f"(couldn't run it: {e})"
    out = out[:MAX_OUT]
    os.makedirs(DIR, exist_ok=True)
    with open(LOG, "a") as f:
        f.write(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "via": via, "who": sender, "tool": tool["name"],
                            "input": arg[:200], "ok": ok, "output": out[:400], "secs": round(time.time() - t0, 1)}) + "\n")
    return ok, out


def recent(n=60):
    try:
        return [json.loads(l) for l in open(LOG)][-n:][::-1]
    except (OSError, ValueError):
        return []
