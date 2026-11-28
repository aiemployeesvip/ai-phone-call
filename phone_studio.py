#!/usr/bin/env python3
"""Phone Studio: a simple web page for the Bonsai Phone Engine. Open http://127.0.0.1:8095 after running:

    python phone_studio.py

  Status        is the brain (:8082), the ears (:8084), the voice (:8083) and the text/call watcher running?
  Clone a voice drag and drop a short clip of someone talking (5-20 s, one speaker, little background noise).
                It converts it, writes down what's said with the ears (or use your own transcript), and clones it
                on the voice server. Cloned voices are kept in ./voices and come back after restarts.
  Use / test    pick the voice the AI answers calls with, and type something to hear it.

Cloning needs the Qwen3-TTS *Base* talker: start the models with VOICE_MODE=clone (python start_models.py).
"""
import base64
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PHONE_STUDIO_PORT", "8095"))
VOICES = os.path.join(HERE, "voices")
ENV_FILE = os.path.join(HERE, "watcher.env")
TTS = os.environ.get("TTS_BASE", "http://127.0.0.1:8083")
EARS = os.environ.get("EARS_URL", "http://127.0.0.1:8084/v1/audio/transcriptions")
BRAIN = os.environ.get("BONSAI_BASE", "http://127.0.0.1:8082")
MAX_SECS = 20


def http(method, url, data=None, headers=None, timeout=10):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read(), r.headers.get("Content-Type", "")


def jpost(url, obj, timeout=120):
    return http("POST", url, json.dumps(obj).encode(), {"Content-Type": "application/json"}, timeout)


def up(url):
    try:
        return http("GET", url, timeout=2)[0] < 500
    except urllib.error.HTTPError as e:   # it answered (e.g. 404 on its home page), so it's running
        return e.code < 500
    except (urllib.error.URLError, OSError):
        return False


def watcher_running():
    """run.py writes watcher.alive every few seconds while the watcher runs."""
    try:
        return time.time() - os.path.getmtime(os.path.join(HERE, "watcher.alive")) < 15
    except OSError:
        return False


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
    lines = open(ENV_FILE).read().splitlines() if os.path.exists(ENV_FILE) else []
    out, done = [], False
    for line in lines:
        if re.match(rf"\s*{key}=", line):
            if not done:
                out.append(f"{key}={value}")
                done = True
        else:
            out.append(line)
    if not done:
        out.append(f"{key}={value}")
    open(ENV_FILE, "w").write("\n".join(out) + "\n")


def tts_info():
    """Which voices the voice server has, and whether it can clone (Base model)."""
    try:
        _, body, _ = http("GET", f"{TTS}/v1/models", timeout=3)
        model = json.dumps(json.loads(body)).lower()
        _, body, _ = http("GET", f"{TTS}/v1/audio/voices", timeout=3)
        v = json.loads(body)
        items = (v.get("voices", v.get("data", [])) if isinstance(v, dict) else v) or []
        names = sorted({(x.get("name") or x.get("id") or x.get("voice_id") or "") if isinstance(x, dict) else str(x) for x in items} - {""})
        return {"up": True, "can_clone": "base" in model and "customvoice" not in model, "voices": names}
    except (urllib.error.URLError, OSError, ValueError):
        return {"up": False, "can_clone": False, "voices": []}


def saved_voices():
    os.makedirs(VOICES, exist_ok=True)
    out = []
    for f in sorted(os.listdir(VOICES)):
        if f.endswith(".wav"):
            name = f[:-4]
            txt = os.path.join(VOICES, name + ".txt")
            out.append({"name": name, "text": open(txt).read().strip() if os.path.exists(txt) else ""})
    return out


def register(name):
    wav = os.path.join(VOICES, name + ".wav")
    txt = os.path.join(VOICES, name + ".txt")
    body = {"name": name, "wav_b64": base64.b64encode(open(wav, "rb").read()).decode(),
            "ref_text": open(txt).read().strip() if os.path.exists(txt) else ""}
    jpost(f"{TTS}/v1/audio/voices", body, timeout=180)


def keep_registered():
    """The voice server forgets cloned voices when it restarts: put ours back."""
    while True:
        info = tts_info()
        if info["up"] and info["can_clone"]:
            for v in saved_voices():
                if v["name"] not in info["voices"]:
                    try:
                        register(v["name"])
                    except (urllib.error.URLError, OSError):
                        pass
        time.sleep(15)


def transcribe(wav_path):
    bnd = uuid.uuid4().hex
    data = (f"--{bnd}\r\nContent-Disposition: form-data; name=\"model\"\r\n\r\nnemotron\r\n"
            f"--{bnd}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"clip.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode()
    data += open(wav_path, "rb").read() + f"\r\n--{bnd}--\r\n".encode()
    _, body, _ = http("POST", EARS, data, {"Content-Type": f"multipart/form-data; boundary={bnd}"}, timeout=120)
    return json.loads(body).get("text", "").strip()


def ffmpeg_exe():
    """ffmpeg from the system, or the copy that comes with the imageio-ffmpeg pip package."""
    import shutil
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        raise ValueError("ffmpeg is missing: pip install imageio-ffmpeg")


def clone(name, audio, transcript):
    name = re.sub(r"[^a-z0-9_-]", "", name.lower().replace(" ", "_"))[:32]
    if not name:
        raise ValueError("Give the voice a name (letters and numbers).")
    os.makedirs(VOICES, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
        f.write(audio)
        src = f.name
    wav = os.path.join(VOICES, name + ".wav")
    r = subprocess.run([ffmpeg_exe(), "-y", "-loglevel", "error", "-i", src, "-t", str(MAX_SECS), "-ac", "1", "-ar", "24000",
                        "-af", "silenceremove=start_periods=1:start_threshold=-45dB", wav], capture_output=True, text=True)
    os.unlink(src)
    if r.returncode != 0:
        raise ValueError("Couldn't read that audio file: " + r.stderr.strip()[-200:])
    if not transcript:
        try:
            transcript = transcribe(wav)
        except (urllib.error.URLError, OSError, ValueError):
            transcript = ""
    open(os.path.join(VOICES, name + ".txt"), "w").write(transcript)
    register(name)
    return {"name": name, "text": transcript}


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

    def do_GET(self):
        if self.path == "/":
            return self.send(PAGE, ctype="text/html; charset=utf-8")
        if self.path == "/api/status":
            info = tts_info()
            return self.send({"brain": up(f"{BRAIN}/health"), "ears": up(EARS.split("/v1")[0] + "/"), "voice": info["up"],
                              "can_clone": info["can_clone"], "watcher": watcher_running(),
                              "current": read_env().get("VOICE_NAME", "ryan"), "server_voices": info["voices"], "saved": saved_voices()})
        self.send({"error": "not found"}, 404)

    def do_POST(self):
        try:
            if self.path.startswith("/api/clone"):
                q = dict(re.findall(r"([a-z]+)=([^&]*)", self.path.split("?", 1)[-1]))
                name = urllib.request.unquote(q.get("name", ""))
                text = urllib.request.unquote(q.get("text", "")).strip()
                return self.send(clone(name, self.raw(), text))
            b = json.loads(self.raw() or b"{}")
            if self.path == "/api/use":
                set_env("VOICE_NAME", b["name"])
                open(os.path.join(HERE, "restart"), "w").close()   # run.py restarts the watcher with the new voice
                return self.send({"ok": True})
            if self.path == "/api/test":
                _, audio, _ = jpost(f"{TTS}/v1/audio/speech", {"input": b.get("text") or "Hi, thanks for calling. How can I help you today?",
                                                             "voice": b.get("name") or "ryan", "language": "English", "response_format": "wav"})
                return self.send(audio, ctype="audio/wav")
            if self.path == "/api/delete":
                name = re.sub(r"[^a-z0-9_-]", "", b.get("name", ""))
                for ext in (".wav", ".txt"):
                    p = os.path.join(VOICES, name + ext)
                    if os.path.exists(p):
                        os.unlink(p)
                try:
                    http("DELETE", f"{TTS}/v1/audio/voices/{name}")
                except (urllib.error.URLError, OSError):
                    pass
                return self.send({"ok": True})
        except urllib.error.HTTPError as e:
            return self.send({"error": f"The voice server said: {e.read().decode(errors='replace')[:300]}"}, 502)
        except (urllib.error.URLError, OSError) as e:
            return self.send({"error": f"The voice server isn't answering on {TTS} ({e}). Start the models first."}, 502)
        except (ValueError, KeyError) as e:
            return self.send({"error": str(e)}, 400)
        self.send({"error": "not found"}, 404)


PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Phone Studio</title><style>
:root{--bg:#f6f5f2;--card:#fff;--ink:#1d1d1f;--muted:#6b6b70;--line:#e4e2dd;--accent:#2f6fd0;--accent-ink:#fff;--ok:#2f7d5b;--bad:#b91c1c;--drop:#eef3fc}
@media (prefers-color-scheme:dark){:root{--bg:#141416;--card:#1e1e21;--ink:#ececee;--muted:#9a9aa1;--line:#2e2e33;--accent:#6aa0f0;--accent-ink:#0b1424;--ok:#4fb488;--bad:#f87171;--drop:#1b2433}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,sans-serif}
main{max-width:820px;margin:0 auto;padding:24px 16px 60px}h1{font-size:26px;margin:0 0 4px}.sub{color:var(--muted);margin:0 0 20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin-bottom:16px}h2{font-size:17px;margin:0 0 10px}
.status{display:flex;gap:10px;flex-wrap:wrap}.dot{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border:1px solid var(--line);border-radius:99px;font-size:13px}
.dot i{width:9px;height:9px;border-radius:50%;background:var(--bad)}.dot.on i{background:var(--ok)}
#drop{border:2px dashed var(--line);border-radius:12px;padding:30px 16px;text-align:center;cursor:pointer;background:var(--drop)}#drop.over{border-color:var(--accent)}
input,textarea{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink);font:inherit;margin-top:6px}
button{padding:9px 14px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink);font:inherit;cursor:pointer}button.go{background:var(--accent);color:var(--accent-ink);border-color:var(--accent)}
button:disabled{opacity:.5}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.muted{color:var(--muted);font-size:13px}.warn{color:var(--bad);font-size:14px}
.voice{border-top:1px solid var(--line);padding:10px 0}.pill{font-size:12px;padding:1px 8px;border-radius:99px;background:var(--ok);color:#fff;margin-left:6px}
label{display:block;margin-top:10px;font-size:14px}
</style></head><body><main>
<h1>Phone Studio</h1><p class="sub">The voice your AI answers the phone with. Drop in a clip and it talks like that person.</p>
<section class="card"><h2>Status</h2><div class="status" id="status"></div><p class="warn" id="clonewarn" hidden>The voice server is running the built-in voices model, which can't clone. Restart the voice in clone mode: <code>python start_models.py --stop</code>, then set <code>VOICE_MODE=clone</code> and run <code>python start_models.py</code>.</p></section>

<section class="card"><h2>Clone a voice</h2>
<div id="drop"><b>Drop an audio clip here</b><br><span class="muted">or click to pick one. 5 to 20 seconds of one person talking clearly. WAV, MP3, M4A, OGG or WebM.</span><input type="file" id="file" accept="audio/*,video/*" hidden></div>
<p id="picked" class="muted"></p>
<label>Name for this voice<input id="vname" placeholder="e.g. sarah"></label>
<label>What's said in the clip <span class="muted">(optional; leave empty and it writes it down for you)</span><textarea id="vtext" rows="2"></textarea></label>
<p class="row" style="margin-top:12px"><button class="go" id="clone" disabled>Clone this voice</button><span id="cloneMsg" class="muted"></span></p></section>

<section class="card"><h2>Your voices</h2><div id="voices" class="muted">Loading…</div>
<label>Test sentence<input id="say" value="Hi, thanks for calling. How can I help you today?"></label><audio id="player" controls style="width:100%;margin-top:10px" hidden></audio></section>
</main><script>
const $=id=>document.getElementById(id);const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));let file=null,st=null;
function pick(f){if(!f)return;file=f;$('picked').textContent=`Picked: ${f.name} (${(f.size/1e6).toFixed(1)} MB)`;if(!$('vname').value)$('vname').value=f.name.replace(/\.[^.]+$/,'').toLowerCase().replace(/[^a-z0-9]+/g,'_').slice(0,24);$('clone').disabled=false}
$('drop').onclick=()=>$('file').click();$('file').onchange=e=>pick(e.target.files[0]);
$('drop').ondragover=e=>{e.preventDefault();$('drop').classList.add('over')};$('drop').ondragleave=()=>$('drop').classList.remove('over');
$('drop').ondrop=e=>{e.preventDefault();$('drop').classList.remove('over');pick(e.dataTransfer.files[0])};
$('clone').onclick=async()=>{$('clone').disabled=true;$('cloneMsg').textContent='Cloning… (writing down the words and learning the voice, under a minute)';
 try{const r=await fetch(`/api/clone?name=${encodeURIComponent($('vname').value)}&text=${encodeURIComponent($('vtext').value)}`,{method:'POST',body:file});const j=await r.json();if(!r.ok)throw new Error(j.error);
 $('cloneMsg').textContent=`Cloned "${j.name}". Heard: "${j.text||'(no words found)'}". Press Test to hear it.`;file=null;$('picked').textContent='';load()}catch(e){$('cloneMsg').textContent=e.message;$('clone').disabled=false}};
async function post(p,b){const r=await fetch(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});if(!r.ok){const j=await r.json().catch(()=>({}));throw new Error(j.error||r.status)}return r}
async function test(name){try{const r=await post('/api/test',{name,text:$('say').value});$('player').src=URL.createObjectURL(await r.blob());$('player').hidden=false;$('player').play()}catch(e){alert(e.message)}}
async function use(name){await post('/api/use',{name});load()}
async function del(name){if(confirm(`Delete the voice "${name}"?`)){await post('/api/delete',{name});load()}}
async function load(){st=await (await fetch('/api/status')).json();
 const d=(on,t)=>`<span class="dot${on?' on':''}"><i></i>${t}</span>`;
 $('status').innerHTML=d(st.brain,'Brain (Bonsai)')+d(st.ears,'Ears (speech-to-text)')+d(st.voice,'Voice (text-to-speech)')+d(st.watcher,'Phone watcher');
 $('clonewarn').hidden=!(st.voice&&!st.can_clone);
 const builtin=st.server_voices.filter(v=>!st.saved.some(s=>s.name===v));
 const row=(name,sub,mine)=>`<div class="voice row" style="justify-content:space-between"><div><b>${esc(name)}</b>${st.current===name?'<span class="pill">answers calls</span>':''}<div class="muted">${esc(sub)}</div></div><div class="row"><button onclick="test('${esc(name)}')">Test</button>${st.current===name?'':`<button class="go" onclick="use('${esc(name)}')">Use for calls</button>`}${mine?`<button onclick="del('${esc(name)}')">Delete</button>`:''}</div></div>`;
 $('voices').innerHTML=(st.saved.map(v=>row(v.name,v.text?`"${v.text.slice(0,90)}"`:'cloned voice',true)).join('')+builtin.map(v=>row(v,'built-in voice',false)).join(''))||'No voices yet. Is the voice server running?'}
load();setInterval(load,5000);
</script></body></html>"""

if __name__ == "__main__":
    threading.Thread(target=keep_registered, daemon=True).start()
    print(f"Phone Studio: http://127.0.0.1:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
