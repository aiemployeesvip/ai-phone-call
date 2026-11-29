#!/usr/bin/env python3
"""
TextNow watcher.

Attaches to the running TextNow window (Chrome started with --remote-debugging-port=9222)
and reports events:
  - "text"        : a new message, with "from", "text", "msg_time" and "dir" (in/out/unknown),
                    read from the open conversation or the conversation list
  - "call"        : an incoming-call screen appeared (Answer/Decline buttons, "incoming call" text)
  - "call_ended"  : that call screen went away

Each event is printed, appended to ~/.local/share/textnow-app/events.jsonl,
shown as a desktop notification, and POSTed as JSON to TEXTNOW_WEBHOOK if that's set
(that's where your AI project plugs in).

Usage:
  python3 textnow_watcher.py            # run the watcher
  python3 textnow_watcher.py --dump     # save a snapshot of the TextNow page (to tune message parsing)
  python3 textnow_watcher.py --test     # send a fake "text" event to your webhook

Env vars:
  TEXTNOW_CDP      default http://127.0.0.1:9222
  TEXTNOW_WEBHOOK  e.g. http://127.0.0.1:8000/textnow-event   (optional)
  TEXTNOW_NOTIFY   set to 0 to turn off desktop notifications
"""

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import threading
import queue
import base64
import struct
import urllib.error
import urllib.request
from pathlib import Path

CDP_URL = os.environ.get("TEXTNOW_CDP", "http://127.0.0.1:9222")
WEBHOOK = os.environ.get("TEXTNOW_WEBHOOK", "").strip()
NOTIFY = os.environ.get("TEXTNOW_NOTIFY", "1") != "0"
PAGE_MATCH = os.environ.get("TEXTNOW_MATCH", "textnow.com")  # which tab to watch
DATA_DIR = Path(os.environ.get("TEXTNOW_DIR") or (Path.home() / ".local/share/textnow-app"))
IS_WIN, IS_MAC = sys.platform.startswith("win"), sys.platform == "darwin"
EVENTS_FILE = DATA_DIR / "events.jsonl"
POLL_SECONDS = 1.0

UNREAD_RE = re.compile(r"^\s*\((\d+)\)")
CLOCK_RE = re.compile(r"^(now|just now|\d{1,2}:\d{2}\s?[AP]M)$", re.I)  # new messages show "Now" for a minute, then a clock time
# How a picture message might look in the conversation list (or an empty preview)
PICTURE_PREVIEW_RE = re.compile(r"^\s*$|^\W*(image|photo|picture|pic|mms|attachment|gif|sent (an? )?(image|photo|picture|attachment))\b", re.I)

# Reads the TextNow page: the conversation list (sender, preview, time) and the open
# conversation (contact + each message, with a best guess at incoming vs outgoing).
READ_PAGE_JS = r"""
() => {
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const lines = el => (el.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
  const before = (a, b) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  const lists = [...document.querySelectorAll('ul, ol, [role="list"]')]
      .filter(l => visible(l) && l.querySelector('li, [role="listitem"]'));
  const heading = [...document.querySelectorAll('h3')].find(visible) || null;

  let convoList = null, threadList = null;
  // Once found, the conversation list is marked so a half-redrawn page can't be misread.
  const marked = document.querySelector('[data-tnbot-convos]');
  if (heading) {
    const pre = lists.filter(l => before(l, heading));
    const post = lists.filter(l => before(heading, l));
    convoList = pre[pre.length - 1] || null;
    threadList = post[0] || null;
  } else if (marked && marked.isConnected && visible(marked)) {
    convoList = marked;
  } else if (lists.length === 1 && !marked) {
    convoList = lists[0];   // nothing open yet: the only list is the conversation list
  }
  if (marked && marked.isConnected && visible(marked) && convoList !== marked) {
    // heading/list layout disagrees with the list we trusted before: treat as mid-redraw
    if (!convoList || !convoList.querySelector('li, [role="listitem"]')) convoList = marked;
  }
  if (convoList && convoList !== marked) {
    if (marked) marked.removeAttribute('data-tnbot-convos');
    convoList.setAttribute('data-tnbot-convos', '1');
  }
  const items = l => l ? [...l.querySelectorAll(':scope > li, :scope > [role="listitem"]')] : [];

  const convos = items(convoList).map(li => {
    const ls = lines(li);
    // an unread-count badge ("1", "12") can come BEFORE the sender: never take it as the sender
    while (ls.length > 2 && /^\d{1,3}\+?$/.test(ls[0])) ls.shift();
    let mid = ls.slice(1, -1);
    // an unread badge: a small colored bubble holding only a number
    const isBadge = t => [...li.querySelectorAll('*')].some(el => {
      if (el.children.length || (el.innerText || '').trim() !== t) return false;
      const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
      const bg = cs.backgroundColor;
      return r.width <= 40 && r.height <= 40 && bg && bg !== 'transparent' && bg !== 'rgba(0, 0, 0, 0)';
    });
    if (mid.length === 1 && /^\d{1,3}\+?$/.test(mid[0]) && isBadge(mid[0])) mid = [];
    // drop an unread-count badge like "1" or "12" (only when there's real preview text too)
    while (mid.length > 1 && /^\d{1,3}\+?$/.test(mid[mid.length - 1])) mid.pop();
    while (mid.length > 1 && /^\d{1,3}\+?$/.test(mid[0])) mid.shift();
    return { sender: ls[0] || '', time: ls.length > 1 ? ls[ls.length - 1] : '',
             preview: mid.join(' ') };
  });

  // Incoming bubbles sit on the left, outgoing on the right.
  const direction = (li, box) => {
    let best = null;
    for (const el of li.querySelectorAll('*')) {
      const bg = getComputedStyle(el).backgroundColor;
      if (!bg || bg === 'transparent' || bg === 'rgba(0, 0, 0, 0)') continue;
      if (!(el.innerText || '').trim()) continue;
      const r = el.getBoundingClientRect();
      if (r.width > 0 && (!best || r.width < best.width)) best = r;
    }
    if (!best || best.width > box.width * 0.9) return 'unknown';
    return (best.left + best.width / 2) > (box.left + box.width / 2) ? 'out' : 'in';
  };

  let thread = null;
  if (heading && threadList) {
    const box = threadList.getBoundingClientRect();
    thread = {
      with: (heading.innerText || '').trim(),
      messages: items(threadList).map(li => {
        const ls = lines(li);
        const last = ls[ls.length - 1] || '';
        const hasTime = /^\d{1,2}:\d{2}\s?[AP]M$/i.test(last);
        const imgs = [...li.querySelectorAll('img')].filter(im => {
          if (/media\.textnow\.com/i.test(im.currentSrc || im.src || '')) return true;   // TextNow picture messages
          const r = im.getBoundingClientRect(); return r.width >= 60 && r.height >= 60; }).length
          + li.querySelectorAll('video, audio').length
          + [...li.querySelectorAll('a[href]')].filter(a => /media\.textnow\.com/i.test(a.getAttribute('href'))
                                                         || a.hasAttribute('download')).length;
        return { text: (hasTime ? ls.slice(0, -1) : ls).join('\n'), time: hasTime ? last : '',
                 dir: direction(li, box), imgs };
      }),
    };
  }
  return { convos, thread };
}
"""

# Looks for a visible incoming-call screen. Deliberately strict so cookie banners
# ("Accept"/"Reject") and normal buttons don't trigger it.
CALL_CHECK_JS = r"""
() => {
  const visible = el => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
  };
  const label = el => (el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || '').trim();
  let answer = false, decline = false, phrase = '';
  for (const el of document.querySelectorAll('button, [role="button"], a')) {
    if (!visible(el)) continue;
    const t = label(el);
    if (!t || t.length > 60) continue;
    if (/\b(answer|pick up)\b/i.test(t)) answer = true;
    if (/\b(decline|reject|hang up|ignore)\b/i.test(t)) decline = true;
  }
  const phraseRe = /(incoming call|is calling|calling you|incoming voice call)/i;
  for (const el of document.querySelectorAll('[role="dialog"], [role="alertdialog"], [aria-live], div, span, h1, h2, h3, p')) {
    if (el.children.length > 3) continue;           // only small, leaf-ish elements
    const t = (el.innerText || '').trim();
    if (t && t.length < 120 && phraseRe.test(t) && visible(el) && (!phrase || t.length < phrase.length)) phrase = t;
  }
  return { ringing: (answer && decline) || !!phrase, phrase, answer, decline };
}
"""


def now():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def log(msg):
    print(f"{now()} {msg}", flush=True)


def emit(event):
    event = {"time": now(), **event}
    line = json.dumps(event, ensure_ascii=False)
    print(line, flush=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(EVENTS_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")

    if NOTIFY:
        if event["type"] == "text":
            title = f"TextNow: {event.get('from') or 'new text'}"
            body = event.get("text") or "new message"
        elif event["type"] == "sent":
            title, body = f"TextNow: replied to {event['to']}", event["text"]
        elif event["type"] == "call":
            title, body = "TextNow: incoming call", event.get("detail") or ""
        else:
            title, body = "TextNow", event["type"].replace("_", " ")
        desktop_notify(title, body)

    if WEBHOOK:
        try:
            req = urllib.request.Request(
                WEBHOOK, data=line.encode(), headers={"Content-Type": "application/json"}, method="POST"
            )
            urllib.request.urlopen(req, timeout=5).close()
        except Exception as e:
            log(f"webhook failed: {e}")


def desktop_notify(title, body, urgent=False, app="TextNow watcher"):
    """A pop-up on the desktop: notify-send (Linux), Notification Center (macOS), a toast (Windows)."""
    try:
        if IS_MAC:
            esc = lambda t: str(t).replace("\\", "").replace('"', "'")[:200]
            subprocess.Popen(["osascript", "-e", f'display notification "{esc(body)}" with title "{esc(title)}"'])
        elif IS_WIN:
            ps = ("[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]>$null;"
                  "$x=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(1);"
                  "$t=$x.GetElementsByTagName('text');$t.Item(0).AppendChild($x.CreateTextNode($env:N_TITLE))>$null;"
                  "$t.Item(1).AppendChild($x.CreateTextNode($env:N_BODY))>$null;"
                  "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('TextNow').Show([Windows.UI.Notifications.ToastNotification]::new($x))")
            subprocess.Popen(["powershell", "-NoProfile", "-Command", ps], env={**os.environ, "N_TITLE": str(title), "N_BODY": str(body)[:200]},
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            subprocess.Popen(["notify-send", *(["-u", "critical"] if urgent else []), "-a", app, str(title), str(body)])
    except Exception:
        pass


MINIMIZE = os.environ.get("TEXTNOW_MINIMIZE", "1") != "0"   # tuck the TextNow window away once you're signed in
OUTBOX = Path(__file__).with_name("outbox.jsonl")             # AI Phone Studio drops texts to send here


def window_state(page, state):
    """'minimized' or 'normal' for the TextNow window (it keeps working minimized: the page is laid out virtually)."""
    try:
        cdp = page.context.new_cdp_session(page)
        wid = cdp.send("Browser.getWindowForTarget")["windowId"]
        cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": state}})
        cdp.detach()
        return True
    except Exception:
        return False


def find_textnow_page(browser):
    for ctx in browser.contexts:
        for page in ctx.pages:
            if PAGE_MATCH in page.url:
                return page
    return None


def unread_from_title(title):
    m = UNREAD_RE.match(title or "")
    return int(m.group(1)) if m else 0


def detect_new_texts(prev, snap, known=None):
    """Compare two page readings and return new messages.
    `known` remembers each conversation's last preview/time across readings, so a page that is
    briefly half-drawn (empty list) doesn't make old messages look new."""
    events, handled = [], set()
    if known is None:
        known = {c["sender"]: (c["preview"], c["time"]) for c in prev.get("convos", [])}

    # 1. New messages in the conversation that's open on screen (most accurate: knows in/out).
    pt, nt = prev.get("thread"), snap.get("thread")
    if pt and nt and pt["with"] == nt["with"] and len(nt["messages"]) > len(pt["messages"]):
        # New = only what comes AFTER the last message we already saw. If that message isn't in the new
        # reading (a popup hid the list, then it redrew), it's a re-read of old texts: report nothing
        # here and let the conversation-list check below catch anything genuinely new.
        pm, nm = pt["messages"], nt["messages"]
        key = lambda m: ((m.get("text") or "").strip(), m.get("time"), m.get("dir"))
        start = None
        if pm:
            last = key(pm[-1])
            for j in range(len(nm) - 1, -1, -1):
                if key(nm[j]) == last:
                    start = j + 1
                    break
        new_msgs = nm[start:] if start is not None else []
        if start is None or len(new_msgs) > 4:
            log(f"thread with {nt['with']} redrew ({len(pm)} -> {len(nm)} messages); not treating old texts as new")
            new_msgs = []
        else:
            handled.add(nt["with"])
        for m in new_msgs:
            if m["dir"] == "out":
                continue  # something you (or the bot) sent
            events.append({"from": nt["with"], "text": m["text"], "msg_time": m["time"],
                           "dir": m["dir"], "source": "open_conversation", "images": m.get("imgs", 0),
                           "maybe_image": not (m["text"] or "").strip()})

    # 2. Conversation list: a conversation's latest preview/time changed.
    for c in snap.get("convos", []):
        before = known.get(c["sender"])
        known[c["sender"]] = (c["preview"], c["time"])
        if c["sender"] in handled or not CLOCK_RE.match(c["time"] or ""):
            continue  # skip ones already reported, and day-rollover changes like "Yesterday"
        if before and before[0] == c["preview"] and re.match(r"(?i)(just )?now$", before[1] or ""):
            continue  # same message: its time only changed from "Now" to a clock time
        if before != (c["preview"], c["time"]):
            events.append({"from": c["sender"], "text": c["preview"], "msg_time": c["time"],
                           "dir": "unknown", "source": "conversation_list",
                           "maybe_image": bool(PICTURE_PREVIEW_RE.match(c["preview"] or ""))})
    return events


# --------------------------------------------------------------------------- bot mode
# Turned on with TEXTNOW_BOT=1. Texts starting with OWL_PREFIX ("..." by default) run a
# GUI-Owl task; every other text gets a chat reply from your llama server (Bonsai).

BOT_ON = os.environ.get("TEXTNOW_BOT", "0") == "1"
LLM_URL = os.environ.get("LLM_URL", "http://127.0.0.1:8082/v1/chat/completions")  # Bonsai
LLM_MAX_TOKENS = int(os.environ.get("LLM_MAX_TOKENS", "80"))  # Bonsai is ~5 tok/s: fewer tokens = faster texts
LLM_HISTORY = int(os.environ.get("LLM_HISTORY", "6"))  # past messages sent each time (shorter = faster)
LLM_THINKING = os.environ.get("LLM_THINKING", "0") == "1"  # off: no hidden <think> tokens to wait for
LLM_TIMEOUT = int(os.environ.get("LLM_TIMEOUT", "240"))
LLM_MODEL = os.environ.get("LLM_MODEL", "bonsai")
LLM_SYSTEM = os.environ.get(
    "LLM_SYSTEM",
    "You are Bonsai, a friendly assistant people reach by text message. "
    "Reply like a quick text message: plain words, no markdown, one or two short sentences.")
OWL_PREFIX = os.environ.get("OWL_PREFIX", "...")
# GUI-Owl screen-control tasks (the mouse-driving agent) are OFF by default now. Posting runs through
# the app's Playwright poster instead, so nothing should ever launch owl_agent.py from a text.
OWL_TASKS_ON = os.environ.get("TEXTNOW_OWL_TASKS", "0") == "1"
OWL_AGENT = os.path.expanduser(os.environ.get("OWL_AGENT", "~/Desktop/GUI-Owl-Zoom/owl_agent.py"))
OWL_PYTHON = os.path.expanduser(os.environ.get("OWL_PYTHON", "~/gui-owl-tools/screen-parser/.venv/bin/python"))
# Who may run GUI-Owl tasks: "anyone", or phone numbers separated by commas
OWL_ALLOWED = os.environ.get("OWL_ALLOWED", "anyone")
OWL_MAX_SECS = int(os.environ.get("OWL_MAX_SECS", "900"))
MAX_REPLIES_PER_HOUR = int(os.environ.get("MAX_REPLIES_PER_HOUR", "30"))
MAX_REPLIES_PER_2MIN = int(os.environ.get("MAX_REPLIES_PER_2MIN", "6"))   # stops runaway loops
EYES_URL = os.environ.get("EYES_URL", "http://127.0.0.1:8081/v1/chat/completions")  # GUI-Owl
EYES_PROMPT = os.environ.get(
    "EYES_PROMPT",
    "Describe this picture for someone who can't see it: what's in it, any people or animals, "
    "the setting, and copy any readable text exactly. Be concise.")
IGNORE_SENDERS = {"textnow"}
PIC_PREFIX = os.environ.get("PIC_PREFIX", "/")   # "/what is this" = look at my newest attachment and answer
SLASH_ANSWER = os.environ.get("SLASH_ANSWER", "eyes")  # "eyes": GUI-Owl answers "/" questions itself (faster)
                                                        # "bonsai": GUI-Owl describes, Bonsai answers
STT_CMD = os.environ.get("STT_CMD", "")  # optional speech-to-text command for voice messages; {file} = a 16 kHz wav
MAX_FILE_MB = float(os.environ.get("MAX_FILE_MB", "20"))
# Make TextNow lay itself out like a full desktop window, however small (or hidden) the real window is.
# Set TEXTNOW_VIEWPORT=off to turn this off.
TEXTNOW_VIEWPORT = os.environ.get("TEXTNOW_VIEWPORT", "1400x900")
TASK_SCREENSHOT = os.environ.get("TASK_SCREENSHOT", "1") == "1"   # text a screenshot when a "..." task ends
SCREENSHOT_CMD = os.environ.get("SCREENSHOT_CMD", "")   # optional custom command; {file} = where to save
DOC_CHARS = int(os.environ.get("DOC_CHARS", "2500"))  # how much of a document's text Bonsai gets
PIC_AUTO = os.environ.get("PIC_AUTO", "0") == "1"  # 1 = also handle pictures without the prefix
PIC_WAIT_SECS = float(os.environ.get("PIC_WAIT_SECS", "2.5"))    # let the picture load / its text arrive
PIC_MERGE_SECS = float(os.environ.get("PIC_MERGE_SECS", "6"))    # text this soon after a picture goes with it
MAX_SMS = 1500
# Morgan bridge: a text starting with "Morgan" goes to the AI Staff app, which can post to the
# socials (now or scheduled), delegate to Zoe, etc. The app replies with a line to text back.
MORGAN_ON = os.environ.get("MORGAN_ON", "1") == "1"
MORGAN_URL = os.environ.get("MORGAN_URL", "http://127.0.0.1:8787/api/textnow/message")
MORGAN_SECRET = os.environ.get("MORGAN_SECRET", "")
MORGAN_TIMEOUT = int(os.environ.get("MORGAN_TIMEOUT", "60"))
MORGAN_RE = re.compile(r"(?i)^\s*(morgan|reply|message)\b")   # "reply ..." answers a forwarded Instagram DM
# Morgan can also send texts on his own ("On it", "Done ..."); the app queues them and we poll here.
MORGAN_OUTBOX_URL = os.environ.get("MORGAN_OUTBOX_URL", MORGAN_URL.replace("/message", "/outbox"))
MORGAN_POLL_SECS = int(os.environ.get("MORGAN_POLL_SECS", "5"))


def morgan_outbox_poll(bot):
    """Every few seconds, ask the app for texts Morgan wants to send, and queue them to go out."""
    import urllib.request
    while True:
        try:
            req = urllib.request.Request(MORGAN_OUTBOX_URL, headers={"x-textnow-secret": MORGAN_SECRET})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.load(r)
            for m in (data or {}).get("messages", []):
                to, text = (m.get("to") or "").strip(), (m.get("text") or "").strip()
                if to and text:
                    bot.reply(to, text)
                    log(f"morgan outbox -> {to}: {text!r}")
        except Exception:
            pass
        time.sleep(MORGAN_POLL_SECS)


def digits(s):
    d = re.sub(r"\D", "", s or "")
    return d[-10:]  # compare US numbers by their last 10 digits


class Bot:
    def __init__(self):
        import collections
        import queue
        import threading
        self.queue = queue.Queue()          # (to, text) replies waiting to be typed into TextNow
        self.pending_pics = {}              # who -> {"t", "caption"}: pictures waiting a moment for their text
        self.wake = threading.Event()       # set when there's a reply to send right away
        self.call = None                    # the CallSession while on a phone call
        self.history = collections.defaultdict(lambda: collections.deque(maxlen=LLM_HISTORY))
        self.sent = collections.deque(maxlen=50)   # (to, text, time) for ignoring our own messages
        self.reply_times = collections.defaultdict(collections.deque)
        self.morgan_seen = {}          # normalized morgan command -> last time, to ignore repeats/old texts
        self.captcha = False           # TextNow wants a CAPTCHA: hold outgoing texts until a person does it
        self.captcha_nagged = 0.0      # last time we alerted about it
        self.held = []                 # (who, text, image) waiting for the CAPTCHA to be done
        self.task_proc = None
        self.task_who = ""
        self.lock = threading.Lock()
        self.threading = threading
        allowed = OWL_ALLOWED.strip().lower()
        self.owl_anyone = allowed == "anyone"
        self.owl_allowed = {digits(n) for n in OWL_ALLOWED.split(",") if digits(n)}

    # ---- called by the watcher for each new text
    def on_text(self, ev):
        who, text = ev.get("from", "").strip(), (ev.get("text") or "").strip()
        picture = ev.get("images", 0) > 0 or ev.get("maybe_image", False)
        if not who or not (text or picture) or ev.get("dir") == "out" or who.lower() in IGNORE_SENDERS:
            return
        if text and self.is_own_echo(who, text):
            return
        if re.match(r"(?i)^not sent\b", text):
            # TextNow's preview of one of OUR texts that failed (e.g. "Not sent: Captcha required").
            # It's not something you wrote -- never answer it.
            log(f"ignoring failed-send preview in {who}: {text[:80]!r}" + (" -- TextNow wants a CAPTCHA solved" if "captcha" in text.lower() else ""))
            return
        if not self.allow_reply(who):
            log(f"rate limit: not replying to {who}")
            return
        now_t = time.time()
        # Your own tools (AI Phone Studio -> Tools): a text starting with a tool's trigger runs its script.
        try:
            import custom_tools
            tool, arg = custom_tools.match(text)
        except Exception as e:
            tool, arg = None, None
            log(f"custom tools unavailable: {e}")
        if tool:
            self.threading.Thread(target=self.run_custom_tool, args=(who, tool, arg), daemon=True).start()
            return
        # Reach Morgan (the AI Staff app) by starting a text with his name. Hold briefly so an
        # attached picture can be grabbed and sent with it; flush() finishes the hand-off.
        if MORGAN_ON and MORGAN_RE.match(text):
            # Ignore a repeat of the same command (an old text re-read, a resend, or a race): if we've
            # seen these exact words from this person in the last 15 minutes, skip it.
            key = who + "|" + re.sub(r"\s+", " ", text.lower()).strip()
            for k, t in list(self.morgan_seen.items()):
                if now_t - t > 900:
                    self.morgan_seen.pop(k, None)
            if now_t - self.morgan_seen.get(key, 0) < 900:
                log(f"ignoring repeat/old morgan command from {who}: {text!r}")
                return
            self.morgan_seen[key] = now_t
            self.pending_pics[who] = {"t": now_t, "caption": text, "morgan": True}
            log(f"morgan command from {who}: {text!r}")
            return
        if text.startswith(PIC_PREFIX) and not text.startswith(OWL_PREFIX):
            question = text[len(PIC_PREFIX):].strip() or "What is this?"
            # a picture sent in the same moment may still be loading, so wait briefly before grabbing it
            self.pending_pics[who] = {"t": now_t, "caption": question, "asked": True}
            log(f"{who} asked about their picture: {question!r}")
            return
        if picture and not PIC_AUTO:
            if ev.get("images", 0) > 0 or not text or \
                    (ev.get("source") != "open_conversation" and PICTURE_PREVIEW_RE.match(text)):
                return   # an attachment on its own (its text is just a file name/label): wait for a "/" question
            picture = False   # it had real text: treat it as a normal message
        if picture:
            caption = "" if (ev.get("source") != "open_conversation" and PICTURE_PREVIEW_RE.match(text)) else text
            held = self.pending_pics.get(who)
            if held and now_t - held["t"] < PIC_MERGE_SECS:
                held["caption"] = (held["caption"] + " " + caption).strip()
            else:
                self.pending_pics[who] = {"t": now_t, "caption": caption}
            return
        held = self.pending_pics.get(who)
        if PIC_AUTO and held and not text.startswith(OWL_PREFIX) and now_t - held["t"] < PIC_MERGE_SECS:
            held["caption"] = (held["caption"] + " " + text).strip()   # e.g. "what is this" right after the photo
            log(f"added {text!r} to the picture from {who}")
            return
        if OWL_TASKS_ON and text.startswith(OWL_PREFIX):
            self.handle_task(who, text[len(OWL_PREFIX):].strip())
        else:
            # No more Bonsai chit-chat: anything that isn't a command goes to the AI Staff app, which texts
            # the owner a list of what it can do (and ignores anyone else).
            target = self.morgan if MORGAN_ON else self.chat
            self.threading.Thread(target=target, args=(who, text), daemon=True).start()

    def run_custom_tool(self, who, tool, arg):
        import custom_tools
        if not custom_tools.allowed(who):
            log(f"tool {tool['name']!r} from {who} refused (not in TOOL_ALLOWED)")
            self.reply(who, "Sorry, tools can't be started from this number.")
            return
        log(f"tool {tool['name']!r} started by {who} with {arg[:80]!r}")
        ok, out = custom_tools.run(tool, arg, who, via="text")
        log(f"tool {tool['name']!r} {'done' if ok else 'failed'}: {out[:120]!r}")
        self.reply(who, out)

    # ---- TextNow CAPTCHA: alert a person, pause sending, resend after (we never solve it ourselves)
    def report_captcha(self):
        import urllib.request
        try:
            body = json.dumps({"captcha": self.captcha, "held": len(self.held)}).encode()
            req = urllib.request.Request(MORGAN_URL.replace("/message", "/alert"), data=body, method="POST",
                                         headers={"content-type": "application/json", "x-textnow-secret": MORGAN_SECRET})
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:
            pass

    def nag(self, page):
        """Desktop alert + bring the TextNow window to the front so a person can do the check."""
        self.captcha_nagged = time.time()
        n = len(self.held)
        desktop_notify("TextNow needs you", "Do the press-and-hold check in the TextNow window. Texting is paused"
                       + (f" ({n} waiting)." if n else "."), urgent=True, app="AI Staff")
        try:
            cdp = page.context.new_cdp_session(page)
            wid = cdp.send("Browser.getWindowForTarget")["windowId"]
            cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}})
            cdp.detach()
        except Exception:
            pass
        try:
            page.bring_to_front()
        except Exception:
            pass

    def set_captcha(self, page, on):
        if on and not self.captcha:
            self.captcha = True
            log("TextNow wants a CAPTCHA -- pausing texts and alerting you (we never solve it ourselves)")
            emit({"type": "captcha", "state": "on"})
            self.nag(page)
            self.report_captcha()
        elif on and time.time() - self.captcha_nagged > 300:
            self.nag(page)          # still waiting: remind every 5 minutes
            self.report_captcha()
        elif not on and self.captcha:
            self.captcha = False
            held, self.held = self.held, []
            log(f"CAPTCHA done -- texting resumed, resending {len(held)} held text(s)")
            emit({"type": "captcha", "state": "off", "resending": len(held)})
            for item in held:
                self.queue.put(item)
            self.report_captcha()
            desktop_notify("TextNow is back", f"Thanks! Sending {len(held)} held text(s) now." if held else "Texting resumed.", app="AI Staff")
            if MINIMIZE:
                window_state(page, "minimized")
            self.wake.set()

    def is_own_echo(self, who, text):
        squash = lambda x: re.sub(r"\s+", " ", x or "").strip()
        now_t = time.time()
        text = squash(text)
        t = text.rstrip(" .…")
        for to, sent, at in self.sent:
            sent = squash(sent)
            if now_t - at > 300:
                continue
            # anything we sent recently, in ANY conversation, is ours (stops reply loops for good)
            if sent == text or (len(t) >= 3 and sent.startswith(t)) or (len(sent) >= 8 and sent in text):
                return True
        return False

    def allow_reply(self, who):
        q, now_t = self.reply_times[who], time.time()
        while q and now_t - q[0] > 3600:
            q.popleft()
        if len(q) >= MAX_REPLIES_PER_HOUR:
            return False
        if sum(1 for t in q if now_t - t < 120) >= MAX_REPLIES_PER_2MIN:   # burst guard: a runaway loop can't keep going
            return False
        q.append(now_t)
        return True

    def reply(self, who, text, image=None):
        text = (text or "").strip()
        if text or image:
            self.queue.put((who, text[:MAX_SMS], image))
            self.wake.set()   # send now instead of waiting for the next check

    # ---- hand a "Morgan ..." text (and any picture) to the AI Staff app, text back its reply
    def morgan(self, who, text, image=None, video=None):
        payload = {"from": who, "text": text}
        if image:
            payload["imagePath"] = str(image)
        if video:
            payload["videoPath"] = str(video)
        try:
            req = urllib.request.Request(
                MORGAN_URL, data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json", "x-textnow-secret": MORGAN_SECRET},
                method="POST")
            with urllib.request.urlopen(req, timeout=MORGAN_TIMEOUT) as r:
                reply = ((json.load(r) or {}).get("reply") or "").strip()
            log(f"morgan replied to {who}: {reply!r}")
        except Exception as e:
            log(f"AI Staff not reachable for {who} ({e.__class__.__name__}): answering with the brain instead")
            if not (image or video):
                return self.chat(who, text)
            reply = "I couldn't reach AI Staff just now. Try again in a moment."
        if reply:
            self.reply(who, reply)

    # ---- chat with the llama server (OpenAI-compatible /v1/chat/completions)
    def ask_bonsai(self, body):
        req = urllib.request.Request(LLM_URL, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as r:
            data = json.load(r)
        t = data.get("timings") or {}
        if t:
            log(f"bonsai speed: read {t.get('prompt_n', '?')} tokens ({t.get('prompt_per_second', 0):.0f}/s), "
                f"wrote {t.get('predicted_n', '?')} tokens ({t.get('predicted_per_second', 0):.1f}/s), "
                f"{time.time() - t0:.1f}s total")
        return data["choices"][0]["message"]["content"].strip()

    def start_models(self):
        script = os.path.join(os.path.dirname(OWL_AGENT), "start_models.sh")
        if not os.access(script, os.X_OK):
            return False
        with self.lock:
            if getattr(self, "_starting", False):
                return False
            self._starting = True
        try:
            log("Bonsai is down; running start_models.sh")
            subprocess.run([script], cwd=os.path.dirname(script), timeout=600,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception as e:
            log(f"start_models.sh failed: {e}")
            return False
        finally:
            self._starting = False

    def chat(self, who, text):
        hist = self.history[who]
        hist.append({"role": "user", "content": text})
        body = {"model": LLM_MODEL, "messages": [{"role": "system", "content": LLM_SYSTEM}, *hist],
                "max_tokens": LLM_MAX_TOKENS, "temperature": 0.7, "cache_prompt": True,
                "chat_template_kwargs": {"enable_thinking": LLM_THINKING}}
        try:
            try:
                answer = self.ask_bonsai(body)
            except urllib.error.URLError as e:
                if isinstance(e.reason, ConnectionRefusedError) and self.start_models():
                    answer = self.ask_bonsai(body)
                else:
                    raise
        except Exception as e:
            log(f"llama request failed: {e}")
            hist.pop()
            self.reply(who, "Sorry, I can't think right now. Try again in a bit.")
            return
        answer = re.sub(r"<think>.*?</think>", "", answer, flags=re.S).strip()  # drop reasoning blocks
        hist.append({"role": "assistant", "content": answer})
        log(f"bonsai -> {who}: {answer[:80]!r}")
        self.reply(who, answer)

    # ---- pictures: GUI-Owl looks, Bonsai answers
    def ask_eyes(self, prompt, image=None, max_tokens=200):
        content = [{"type": "text", "text": prompt}]
        if image:
            content.append({"type": "image_url", "image_url": {"url": image}})
        body = {"messages": [{"role": "user", "content": content}], "max_tokens": max_tokens, "temperature": 0.2}
        req = urllib.request.Request(EYES_URL, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        t0 = time.time()
        with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as r:
            out = json.load(r)["choices"][0]["message"]["content"].strip()
        out = re.sub(r"<think>.*?</think>", "", out, flags=re.S).strip()
        log(f"GUI-Owl answered in {time.time() - t0:.1f}s: {out[:80]!r}")
        return out

    def attachment_reply(self, who, question, att):
        try:
            got = read_attachment(att)
        except CantRead as e:
            self.reply(who, str(e))
            return
        except Exception as e:
            log(f"couldn't read the {att['kind']} from {who}: {e.__class__.__name__}: {e}")
            self.reply(who, f"I got your {att['kind']} but couldn't open it right now.")
            return
        label, image, text = got["label"], got["image"], got["text"]
        question = question or "What is this?"
        try:
            if SLASH_ANSWER == "eyes":
                # GUI-Owl answers directly: one fast model call
                prompt = (f"Someone texted you a {label} and asked: {question}\n"
                          + (f"\nThe {label} says:\n{text}\n" if text else "")
                          + "\nAnswer them like a quick text message: plain words, one to three short sentences.")
                answer = self.ask_eyes(prompt, image, max_tokens=LLM_MAX_TOKENS + 40)
                hist = self.history[who]   # so a normal follow-up text to Bonsai knows what was discussed
                hist.append({"role": "user", "content": f"[sent a {label}] {question}"})
                hist.append({"role": "assistant", "content": answer})
                self.reply(who, answer)
                return
            # "bonsai": GUI-Owl describes, Bonsai answers
            if image:
                desc = self.ask_eyes(EYES_PROMPT, image)
                note = f"[They sent a {label}. What it shows: {desc}]"
            else:
                note = f"[They sent a {label}. Its text:\n{text}]"
        except Exception as e:
            log(f"GUI-Owl couldn't look at the {label}: {e}")
            self.reply(who, f"I got your {att['kind']} but couldn't look at it right now.")
            return
        self.chat(who, f"{note}\n{question}")

    # ---- GUI-Owl tasks
    def clear_server_cache(self):
        """Ask llama-server to drop its saved prompt cache (slot 0). Harmless if not supported."""
        base = re.match(r"(https?://[^/]+)", LLM_URL).group(1)
        try:
            req = urllib.request.Request(base + "/slots/0?action=erase", data=b"{}", method="POST",
                                         headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).close()
            log("cleared Bonsai's prompt cache")
        except Exception as e:
            log(f"couldn't clear Bonsai's prompt cache ({e}); chat history was still cleared")

    def handle_task(self, who, task):
        if task.lower() in ("clear", "reset", "forget"):
            self.history.pop(who, None)
            self.clear_server_cache()
            self.reply(who, "Cleared ✅ Fresh start.")
            return
        if not (self.owl_anyone or digits(who) in self.owl_allowed):
            log(f"GUI-Owl task from {who} refused (not in OWL_ALLOWED)")
            self.reply(who, "Sorry, computer tasks aren't available from this number.")
            return
        if task.lower() in ("clear", "reset", "forget"):
            self.history.pop(who, None)
            self.clear_server_cache()
            self.reply(who, "Cleared ✅ Fresh start.")
            return
        if task.lower() in ("stop", "cancel"):
            with self.lock:
                p = self.task_proc
            if p and p.poll() is None:
                self.kill(p)
                self.reply(who, "Stopping the task.")
            else:
                self.reply(who, "Nothing is running.")
            return
        if not task:
            self.reply(who, f"Put the task after {OWL_PREFIX}, like: {OWL_PREFIX} open firefox and search nba scores")
            return
        if not OWL_AGENT or not os.path.exists(OWL_AGENT):
            log(f"OWL_AGENT not set or missing: {OWL_AGENT!r}")
            self.reply(who, "Computer tasks aren't set up yet.")
            return
        with self.lock:
            if self.task_proc and self.task_proc.poll() is None:
                self.reply(who, "I'm busy with another task. Try again in a minute.")
                return
            log(f"GUI-Owl task from {who}: {task!r}")
            self.task_proc = subprocess.Popen(
                [OWL_PYTHON, "-u", OWL_AGENT, task], cwd=os.path.dirname(OWL_AGENT),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                start_new_session=True, env={**os.environ, "PYTHONUNBUFFERED": "1"})
            self.task_who = who
            proc = self.task_proc
        self.reply(who, "On it 🦉")
        self.threading.Thread(target=self.watch_task, args=(who, proc), daemon=True).start()

    def kill(self, proc):
        import signal
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        self.threading.Timer(5, lambda: proc.poll() is None and os.killpg(proc.pid, signal.SIGKILL)).start()

    def announce(self, who, text, screenshot):
        """Text the result right away; the screenshot follows as its own message."""
        self.reply(who, text)
        if screenshot and TASK_SCREENSHOT:
            def shoot():
                shot = desktop_screenshot()
                if shot:
                    self.reply(who, "", image=shot)
            self.threading.Thread(target=shoot, daemon=True).start()

    def watch_task(self, who, proc):
        started, step, failed, result, tail = time.time(), "", "", None, []
        announced = False
        timer = self.threading.Timer(OWL_MAX_SECS, lambda: proc.poll() is None and self.kill(proc))
        timer.start()
        task_dir = DATA_DIR / "tasks"
        task_dir.mkdir(parents=True, exist_ok=True)
        task_log = task_dir / (dt.datetime.now().strftime("%Y%m%d-%H%M%S") + ".log")
        out = open(task_log, "w", encoding="utf-8")
        out.write(f"from: {who}\n\n")
        try:
            for raw in proc.stdout:
                out.write(raw)
                out.flush()
                line = raw.strip()
                if line:
                    tail = (tail + [line])[-5:]
                if line.startswith("STEP "):
                    step = line[5:]
                elif line.startswith("FAILED: ") and step:
                    failed = f"{step}: {line[8:]}"
                elif line.startswith("RESULT "):
                    try:
                        result = json.loads(line[7:])
                    except ValueError:
                        pass
                # Answer the moment the agent knows how it went, not after its cleanup finishes
                if not announced:
                    secs = int(time.time() - started)
                    if line == "ALL STEPS DONE.":
                        self.announce(who, f"Done ✅ ({secs}s)", screenshot=True)
                        announced = True
                    elif line.startswith("Stopping here") and failed:
                        self.announce(who, f"Couldn't finish ❌ {failed}".strip(), screenshot=True)
                        announced = True
                    elif line.startswith("ABORTED"):
                        self.announce(who, "Stopped: someone moved the mouse into a screen corner.", screenshot=False)
                        announced = True
            proc.wait()
        finally:
            timer.cancel()
            out.close()
        secs = int(time.time() - started)
        status = (result or {}).get("status")
        log(f"GUI-Owl task finished: {status or 'no result'} after {secs}s (full output: {task_log})")
        if announced:
            return
        if status == "done":
            self.announce(who, f"Done ✅ ({secs}s)", screenshot=True)
        elif status == "failed":
            self.announce(who, f"Couldn't finish ❌ {failed}".strip(), screenshot=True)
        elif status == "not_understood":
            self.reply(who, "I didn't understand that task. Try: open, search, click, type, press, scroll.")
        elif status == "error":
            self.announce(who, f"Something went wrong: {(result or {}).get('reason', '')}"[:300], screenshot=True)
        elif proc.returncode == 3:
            self.reply(who, "Stopped: someone moved the mouse into a screen corner.")
        elif proc.returncode and proc.returncode < 0:
            self.reply(who, "Task stopped.")
        else:
            self.reply(who, "The task ended without finishing. " + (tail[-1] if tail else ""))

    # ---- called from the watcher loop: type queued replies into TextNow
    def busy(self):
        return not self.queue.empty() or bool(self.pending_pics)

    def flush(self, page):
        """Grab pictures that are ready and type queued replies. Returns True if it touched the page."""
        import queue
        touched = False
        for who in [w for w, p in self.pending_pics.items() if time.time() - p["t"] >= PIC_WAIT_SECS]:
            held = self.pending_pics.pop(who)
            caption, asked = held["caption"], held.get("asked", False)
            is_morgan = held.get("morgan", False)
            touched = True
            failed = False
            try:
                att = grab_latest_attachment(page, who, getattr(self, "tracker", None))
            except Exception as e:
                log(f"couldn't grab the attachment from {who}: {e.__class__.__name__}: {e}")
                att, failed = None, True
            if att:
                saved = save_attachment(att)
                log(f"{att['kind']} from {who} ({att['type']}, {len(att['data']) // 1024} KB, "
                    f"via {att.get('how', '?')}, from {att.get('src', '?')[:60]}) saved to {saved}")
                is_video = str(att.get("type", "")).startswith("video")
                if is_morgan:
                    self.threading.Thread(target=self.morgan, args=(who, caption, None if is_video else str(saved), str(saved) if is_video else None), daemon=True).start()
                else:
                    self.threading.Thread(target=self.attachment_reply, args=(who, caption, att), daemon=True).start()
            elif is_morgan:
                # No picture arrived with the command: send it to Morgan as a text-only request.
                self.threading.Thread(target=self.morgan, args=(who, caption, None), daemon=True).start()
            elif failed:
                self.reply(who, "I see your file but couldn't open it. Try sending it again.")
            elif caption and not asked:
                self.threading.Thread(target=self.chat, args=(who, caption), daemon=True).start()
            else:
                self.reply(who, f"I don't see a file from you. Send a photo or file, then text {PIC_PREFIX} and your question.")
        while True:
            try:
                who, text, image = self.queue.get_nowait()
            except queue.Empty:
                return touched
            touched = True
            if self.captcha:
                self.held.append((who, text, image))   # TextNow is blocked: keep it for after the CAPTCHA
                log(f"holding text to {who} until the CAPTCHA is done ({len(self.held)} held)")
                self.report_captcha()
                continue
            if text:
                self.sent.append((who, text, time.time()))   # remember first, so it's never mistaken for theirs
            ns_before = page.evaluate(NOT_SENT_COUNT_JS) if text and not image else None
            try:
                if image:
                    try:
                        send_picture(page, who, image, text)
                        emit({"type": "sent", "to": who, "text": text, "picture": str(image)})
                        continue
                    except Exception as e:
                        log(f"couldn't send the picture to {who} ({e}); sending the text alone")
                        if not text:
                            continue
                send_text(page, who, text)
                # It "landed", but TextNow can still mark it "Not sent: Captcha required" a moment later.
                failed_cap = False
                if ns_before is not None:
                    for _ in range(6):
                        time.sleep(0.5)
                        if page.evaluate(NOT_SENT_COUNT_JS) > ns_before:
                            failed_cap = True
                            break
                if failed_cap:
                    self.held.append((who, text, image))
                    log(f"TextNow refused the text to {who} (Not sent) -- holding it for after the CAPTCHA")
                    self.set_captcha(page, True)
                    continue
                emit({"type": "sent", "to": who, "text": text})
            except Exception as e:
                log(f"couldn't send reply to {who}: {e.__class__.__name__}: {e}")


def desktop_screenshot():
    """Screenshot of the whole desktop (mss on any OS; X11 tools as a fallback). Returns the file path or None."""
    import shutil
    folder = DATA_DIR / "shots"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (dt.datetime.now().strftime("%Y%m%d-%H%M%S") + ".jpg")
    display = os.environ.get("DISPLAY", ":0")
    try:   # works on Windows, macOS and Linux (X11)
        import mss, mss.tools
        with mss.mss() as sct:
            shot = sct.grab(sct.monitors[0])
            png = path.with_suffix(".png")
            mss.tools.to_png(shot.rgb, shot.size, output=str(png))
            return png
    except Exception:
        pass
    tries = []
    if SCREENSHOT_CMD:
        tries.append(["sh", "-c", SCREENSHOT_CMD.replace("{file}", str(path))])
    if shutil.which("ffmpeg"):
        tries.append(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "x11grab", "-i", display,
                      "-frames:v", "1", "-vf", "scale='min(1600,iw)':-2", "-q:v", "4", str(path)])
    for tool in (["gnome-screenshot", "-f"], ["scrot", "-o"], ["import", "-window", "root"]):
        if shutil.which(tool[0]):
            tries.append([*tool, str(path)])
    for cmd in tries:
        try:
            subprocess.run(cmd, timeout=20, capture_output=True, env={**os.environ, "DISPLAY": display})
        except Exception:
            continue
        if path.exists() and path.stat().st_size > 1000:
            for old in sorted(folder.iterdir())[:-20]:
                try:
                    old.unlink()
                except OSError:
                    pass
            return path
    log("couldn't take a desktop screenshot (install ffmpeg, or set SCREENSHOT_CMD)")
    return None


OUTGOING_PICS_JS = r"""
() => {
  // how many pictures are in the open conversation (to see when ours shows up)
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const before = (a, b) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  const heading = [...document.querySelectorAll('h3')].find(visible);
  if (!heading) return -1;
  const thread = [...document.querySelectorAll('ul, ol, [role="list"]')]
      .filter(l => visible(l) && l.querySelector('li, [role="listitem"]') && before(heading, l))[0];
  if (!thread) return -1;
  // count every picture in the conversation, including ones still loading; skip small icons (avatars)
  return [...thread.querySelectorAll('img, video')].filter(im => {
    const src = im.currentSrc || im.src || im.getAttribute('data-src') || '';
    if (/media\.textnow\.com|^blob:|^data:/i.test(src)) return true;
    const r = im.getBoundingClientRect();
    if (r.width > 0 && r.width < 40) return false;   // an avatar or icon
    return !src || (r.width >= 60 && r.height >= 60);
  }).length;
}
"""

SEND_BUTTON_JS = r"""
() => {
  // click a visible "send" button if there is one
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  for (const b of document.querySelectorAll('button, [role="button"]')) {
    const t = ((b.getAttribute('aria-label') || '') + ' ' + (b.getAttribute('title') || '') + ' ' + (b.innerText || '')).trim();
    if (/\bsend\b/i.test(t) && visible(b) && !b.disabled) { b.click(); return true; }
  }
  return false;
}
"""


PICKERS_JS = r"""
() => [...document.querySelectorAll('input[type="file"]')].map((i, n) => ({
  n, accept: i.accept || '', multiple: i.multiple, files: i.files ? i.files.length : 0 }))
"""

COMPOSE_PREVIEW_JS = r"""
() => {
  // a picture preview waiting in the message box (a blob:/data: image that isn't in the conversation)
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const before = (a, b) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  const heading = [...document.querySelectorAll('h3')].find(visible);
  const thread = heading ? [...document.querySelectorAll('ul, ol, [role="list"]')]
      .filter(l => visible(l) && l.querySelector('li, [role="listitem"]') && before(heading, l))[0] : null;
  return [...document.querySelectorAll('img, video, canvas')].filter(visible).some(el => {
    if (thread && thread.contains(el)) return false;
    const src = el.currentSrc || el.src || '';
    return el.tagName === 'CANVAS' || /^(blob:|data:image)/.test(src);
  });
}
"""

PREVIEW_SEND_JS = r"""
(doClick) => {
  // In the picture-preview popup: find the send control right under the picture (it has no label).
  const visible = el => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none' && cs.opacity !== '0'; };
  const before = (a, b) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  const heading = [...document.querySelectorAll('h3')].find(visible);
  const thread = heading ? [...document.querySelectorAll('ul, ol, [role="list"]')]
      .filter(l => visible(l) && l.querySelector('li, [role="listitem"]') && before(heading, l))[0] : null;
  const pics = [...document.querySelectorAll('img, video, canvas')].filter(el => visible(el)
      && !(thread && thread.contains(el)) && (el.tagName === 'CANVAS' || /^(blob:|data:image)/.test(el.currentSrc || el.src || '')));
  if (!pics.length) return { preview: false };
  const pic = pics.sort((a, b) => b.getBoundingClientRect().width - a.getBoundingClientRect().width)[0];
  const pr = pic.getBoundingClientRect();
  const label = el => ((el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '') + ' ' + (el.innerText || '')).trim();
  const bad = /cancel|close|remove|delete|discard|back|edit|crop|rotate|^\s*[x×✕]\s*$/i;
  const clickable = el => el.tagName === 'BUTTON' || el.getAttribute('role') === 'button' || getComputedStyle(el).cursor === 'pointer';
  // Is the preview in a popup? (a dialog, or a fixed overlay). Unlabeled buttons are only clicked inside it.
  let popup = null;
  for (let el = pic.parentElement; el && el !== document.body; el = el.parentElement) {
    const cs = getComputedStyle(el);
    if (el.getAttribute('role') === 'dialog' || el.getAttribute('aria-modal') === 'true' || el.tagName === 'DIALOG'
        || cs.position === 'fixed') { popup = el; break; }
  }
  const cands = [...document.querySelectorAll('body *')].filter(el => visible(el) && clickable(el) && el !== pic && !el.contains(pic)
      && !(el.parentElement && clickable(el.parentElement) && el.parentElement !== document.body && !el.parentElement.contains(pic)));
  let best = null, why = '';
  const named = cands.filter(el => /\bsend\b/i.test(label(el)) && !bad.test(label(el)) && (!popup || popup.contains(el)));
  if (named.length) { best = named[0]; why = 'labeled send'; }
  else if (popup) {
    const below = cands.filter(el => { const r = el.getBoundingClientRect();
        return popup.contains(el) && r.top >= pr.bottom - 10 && r.top - pr.bottom < 260 && r.right > pr.left - 150 && r.left < pr.right + 150
               && !bad.test(label(el)); })
      .sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
    if (below.length) { best = below[0]; why = 'right under the picture'; }
  }
  if (!best) return { preview: true, button: false, popup: !!popup };
  const r = best.getBoundingClientRect();
  if (doClick) best.click();
  return { preview: true, button: true, why, x: r.left + r.width / 2, y: r.top + r.height / 2,
           desc: best.tagName.toLowerCase() + (label(best) ? ' "' + label(best).slice(0, 20) + '"' : '') };
}
"""

_PICKER_THAT_WORKED = [None]   # remember which upload input sent a picture last time


def send_picture(page, who, path, caption=""):
    """Attach a picture through TextNow's own upload input and send it.
    TextNow has several upload inputs (one is likely the profile picture), so try the message-style
    ones first and confirm each attempt by seeing the picture appear in the conversation."""
    state = page.evaluate(OPEN_CONVO_JS, who)
    if state in ("no-list", "not-found"):
        raise RuntimeError(f"conversation with {who} not found ({state})")
    if state == "clicked":
        page.wait_for_function(HEADING_IS_JS, arg=who, timeout=8000)
    pickers = page.evaluate(PICKERS_JS)
    if not pickers:
        raise RuntimeError("no upload input found on the page")
    # message attachments accept many files of any kind; a single "image/*" input is likely the profile picture
    order = sorted(pickers, key=lambda p: (not p["multiple"], p["accept"] == "image/*" and not p["multiple"], p["n"]))
    if _PICKER_THAT_WORKED[0] is not None:
        order.sort(key=lambda p: p["n"] != _PICKER_THAT_WORKED[0])
    inputs = page.locator('input[type="file"]')

    def box():
        b = page.get_by_role("textbox", name="Type a message...")
        if b.count() == 0:
            b = page.get_by_placeholder("Type a message...")
        return b.first

    for p in order:
        n = p["n"]
        before = page.evaluate(OUTGOING_PICS_JS)
        try:
            inputs.nth(n).set_input_files(str(path), timeout=10_000)
        except Exception as e:
            log(f"upload input #{n + 1} didn't take the file ({e.__class__.__name__})")
            continue
        sent_by_itself = preview = False
        for _ in range(10):                       # some apps send right away, others show a preview
            time.sleep(0.5)
            if page.evaluate(OUTGOING_PICS_JS) > before:
                sent_by_itself = True
                break
            if page.evaluate(COMPOSE_PREVIEW_JS):
                preview = True
                break
        if sent_by_itself:
            log(f"picture sent through upload input #{n + 1} (sent as soon as it was attached)")
            _PICKER_THAT_WORKED[0] = n
            if caption:
                send_text(page, who, caption)
            return
        if not preview:
            try:
                inputs.nth(n).set_input_files([], timeout=5_000)   # not the message box: clear it, try the next
            except Exception:
                pass
            continue
        if not page.evaluate(HEADING_IS_JS, who):
            raise RuntimeError("the open conversation changed while attaching")
        # A preview popup: wait for its send button (it can take a moment while the picture uploads)
        found = {}
        for _ in range(20):
            found = page.evaluate(PREVIEW_SEND_JS, False)
            if found.get("button") or not found.get("preview") or not found.get("popup", True):
                break   # found it, or the preview is in the message box (no popup to wait for)
            time.sleep(0.5)
        attempts = []
        if found.get("button"):
            attempts = [("click", found), ("mouse", found)]
        attempts.append(("enter", None))
        for how, f in attempts:
            if how == "click":
                log(f"clicking the preview's send button ({f.get('desc')}, {f.get('why')})")
                page.evaluate(PREVIEW_SEND_JS, True)
            elif how == "mouse":
                page.mouse.click(f["x"], f["y"])
            else:
                if caption:
                    box().fill(caption, timeout=5000)
                box().press("Enter")
                page.evaluate(SEND_BUTTON_JS)
            popup_closed = False
            for _ in range(40):          # uploads can take a few seconds
                time.sleep(0.5)
                if page.evaluate(OUTGOING_PICS_JS) > before:
                    log(f"picture sent through upload input #{n + 1} ({how})")
                    _PICKER_THAT_WORKED[0] = n
                    if caption and how != "enter":
                        send_text(page, who, caption)
                    return
                if how != "enter" and not page.evaluate(COMPOSE_PREVIEW_JS):
                    popup_closed = True   # it's on its way: keep waiting, but never click again
            if popup_closed:
                break
        try:
            page.reload()   # clear the stuck preview so it isn't sent with the next message
            time.sleep(3)
        except Exception:
            pass
        raise RuntimeError(f"a preview showed up (input #{n + 1}) but the picture didn't send")
    raise RuntimeError(f"none of the {len(pickers)} upload inputs sent the picture")


OPEN_CONVO_JS = r"""
(who) => {
  // Same page-reading rules as READ_PAGE_JS: visible heading, visible lists that have items.
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const digits = s => (s || '').replace(/\D/g, '').slice(-10);
  const same = (a, b) => a.trim() === b.trim() || (digits(a).length >= 7 && digits(a) === digits(b));
  const before = (a, b) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  const heading = [...document.querySelectorAll('h3')].find(visible) || null;
  if (heading && same(heading.innerText || '', who)) return 'open';
  const lists = [...document.querySelectorAll('ul, ol, [role="list"]')]
      .filter(l => visible(l) && l.querySelector('li, [role="listitem"]'));
  const pre = heading ? lists.filter(l => before(l, heading)) : lists;
  const marked = document.querySelector('[data-tnbot-convos]');
  const convoList = (marked && marked.isConnected) ? marked : (heading ? pre[pre.length - 1] : lists[0]);
  if (!convoList) return 'no-list';
  for (const li of convoList.querySelectorAll(':scope > li, :scope > [role="listitem"]')) {
    const first = (li.innerText || '').split('\n').map(s => s.trim()).filter(Boolean)[0] || '';
    if (same(first, who)) { (li.querySelector('a, button, [role="button"]') || li).click(); return 'clicked'; }
  }
  return 'not-found';
}
"""

HEADING_IS_JS = r"""
(who) => {
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const digits = s => (s || '').replace(/\D/g, '').slice(-10);
  const h = [...document.querySelectorAll('h3')].find(visible);
  const t = h ? (h.innerText || '').trim() : '';
  return t === who.trim() || (digits(t).length >= 7 && digits(t) === digits(who));
}
"""


CLOSE_POPUPS_JS = r"""
() => {
  // Close anything covering the TextNow message box: dialogs, video/picture viewers, promos.
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden'; };
  const box = document.querySelector('[placeholder="Type a message..."], [aria-label="Type a message..."]');
  const covered = () => {
    if (!box || !visible(box)) return true;
    const r = box.getBoundingClientRect();
    const top = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    return !(top && (top === box || box.contains(top) || top.contains(box)));
  };
  const pops = [...document.querySelectorAll('[role="dialog"], [role="alertdialog"], [aria-modal="true"], .modal, [class*="Modal"], [class*="lightbox" i], [class*="overlay" i], [class*="popup" i]')].filter(visible);
  if (!covered()) return 'clear';   // nothing over the message box: leave the page alone
  const CLOSE = /^(close|dismiss|not now|no thanks|got it|skip|ok|okay|maybe later|x|\u00d7|\u2715)$/i;
  for (const p of pops) {
    const btns = [...p.querySelectorAll('button, [role="button"], a')].filter(visible);
    const hit = btns.find(b => CLOSE.test((b.getAttribute('aria-label') || b.innerText || b.title || '').trim()))
             || btns.find(b => /close|dismiss/i.test(b.getAttribute('aria-label') || b.className || ''));
    if (hit) { hit.click(); return 'closed: ' + (hit.getAttribute('aria-label') || hit.innerText || 'button').trim().slice(0, 30); }
  }
  return covered() ? 'covered' : 'popup-without-close';
}
"""


def close_popups(page):
    """Get popups out of the way of the message box. Returns what it did."""
    did = []
    for _ in range(4):
        r = page.evaluate(CLOSE_POPUPS_JS)
        if r == "clear":
            break
        if r.startswith("closed"):
            did.append(r)
        else:
            page.keyboard.press("Escape")
            did.append(f"Escape ({r})")
        time.sleep(0.6)
    if did:
        log(f"cleared popup(s) before texting: {', '.join(did)}")
    return did


CAPTCHA_JS = r"""
() => {
  // Is TextNow showing its "Verify you are a human" check right now? (innerText = only what's rendered)
  const t = (document.body && document.body.innerText) || '';
  return /verify you are a human|press (and|&) hold/i.test(t);
}
"""

NOT_SENT_COUNT_JS = r"""
() => ((document.body && document.body.innerText) || '').split(/Not sent/i).length - 1
"""

SENT_COUNT_JS = r"""
(snippet) => {
  // How many times `snippet` shows in the open conversation (to confirm a text really went out).
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const h = [...document.querySelectorAll('h3')].find(visible);
  const before = (a, b) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  const list = [...document.querySelectorAll('ul, ol, [role="list"]')].filter(l => visible(l) && h && before(h, l))[0];
  const t = (list ? list.innerText : document.body.innerText).replace(/\s+/g, ' ');
  return t.split(snippet).length - 1;
}
"""


def send_text(page, who, text, attempts=3):
    """Open the conversation with `who` and send `text`, all through the page (no mouse/keyboard).
    Retries, because TextNow redraws the page right when a new message arrives."""
    last_err = None
    for attempt in range(1, attempts + 1):
        try:
            state = page.evaluate(OPEN_CONVO_JS, who)
            if state in ("no-list", "not-found"):
                raise RuntimeError(f"conversation with {who} not found ({state})")
            if state == "clicked":
                page.wait_for_function(HEADING_IS_JS, arg=who, timeout=8000)
            close_popups(page)
            snippet = " ".join(text.split())[:40]
            had = page.evaluate(SENT_COUNT_JS, snippet)
            box = page.get_by_role("textbox", name="Type a message...")
            if box.count() == 0:
                box = page.get_by_placeholder("Type a message...")
            box = box.first
            box.fill(text, timeout=5000)
            time.sleep(0.2)
            if not page.evaluate(HEADING_IS_JS, who):   # page redrew to another conversation: don't misdeliver
                box.fill("", timeout=5000)
                raise RuntimeError("the open conversation changed while typing")
            box.press("Enter")
            # Confirm it actually landed in the conversation (a popup can swallow it silently).
            for _ in range(10):
                time.sleep(0.5)
                if page.evaluate(SENT_COUNT_JS, snippet) > had:
                    return
            raise RuntimeError("the text never showed up in the conversation (something was in the way)")
        except Exception as e:
            last_err = e
            if attempt < attempts:
                log(f"send to {who} failed (try {attempt}/{attempts}): {e.__class__.__name__}; retrying")
                time.sleep(1.0)
    raise last_err


LATEST_ATTACHMENT_JS = r"""
() => {
  // Newest incoming attachment (picture, video, audio or file) in the open conversation.
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const before = (a, b) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  const media = u => /media\.textnow\.com/i.test(u || '');
  const heading = [...document.querySelectorAll('h3')].find(visible);
  if (!heading) return { error: 'no conversation open' };
  const lists = [...document.querySelectorAll('ul, ol, [role="list"]')]
      .filter(l => visible(l) && l.querySelector('li, [role="listitem"]') && before(heading, l));
  const thread = lists[0];
  if (!thread) return { error: 'no messages list' };
  const box = thread.getBoundingClientRect(), mid = box.left + box.width / 2;
  const items = [...thread.querySelectorAll(':scope > li, :scope > [role="listitem"]')].reverse();
  const abs = u => { try { return new URL(u, location.href).href; } catch (e) { return u; } };
  for (const li of items.slice(0, 6)) {
    const found = [];
    for (const el of li.querySelectorAll('video, audio')) {
      const src = el.currentSrc || el.src || (el.querySelector('source') || {}).src;
      if (src) found.push({ el, kind: el.tagName === 'VIDEO' ? 'video' : 'voice message', src });
    }
    for (const im of li.querySelectorAll('img')) {
      const src = im.currentSrc || im.src || '';
      const r = im.getBoundingClientRect();
      if (media(src) || (r.width >= 60 && r.height >= 60)) found.push({ el: im, kind: 'picture', src });
    }
    for (const a of li.querySelectorAll('a[href]')) {
      const href = a.getAttribute('href');
      if (media(href) || a.hasAttribute('download'))
        found.push({ el: a, kind: 'file', src: href, name: a.getAttribute('download') || (a.innerText || '').trim() });
    }
    const hit = found.find(f => f.src);
    if (!hit) continue;
    const r = hit.el.getBoundingClientRect();
    if (r.width > 0 && r.left + r.width / 2 > mid && r.width < box.width * 0.9) continue;  // one we sent
    document.querySelectorAll('[data-tnbot-pic]').forEach(e => e.removeAttribute('data-tnbot-pic'));
    hit.el.setAttribute('data-tnbot-pic', '1');
    const br = hit.el.getBoundingClientRect();
    return { kind: hit.kind, src: abs(hit.src), name: hit.name || '',
             shown: [Math.round(br.width), Math.round(br.height)],
             natural: [hit.el.naturalWidth || 0, hit.el.naturalHeight || 0] };
  }
  return { error: 'no attachment found in the last messages' };
}
"""

UNCOVERED_JS = r"""
() => {
  // true if the marked picture is fully visible: nothing (like a sticky header) on top of it
  const e = document.querySelector('[data-tnbot-pic]');
  if (!e) return false;
  const r = e.getBoundingClientRect();
  if (r.width < 20 || r.height < 20) return false;
  const pts = [[.5, .5], [.1, .1], [.9, .1], [.1, .9], [.9, .9]];
  return pts.every(([fx, fy]) => {
    const x = r.left + r.width * fx, y = r.top + r.height * fy;
    if (x < 0 || y < 0 || x >= innerWidth || y >= innerHeight) return false;
    const top = document.elementFromPoint(x, y);
    return top === e || e.contains(top);
  });
}
"""

PAGE_FETCH_JS = r"""
async (src) => {
  // Fetch inside the page (works for blob: links and some cross-site media); returns a data: URL.
  for (const credentials of ['omit', 'include']) {
    try {
      const blob = await (await fetch(src, { credentials })).blob();
      return await new Promise(ok => { const fr = new FileReader(); fr.onload = () => ok(fr.result); fr.readAsDataURL(blob); });
    } catch (e) {}
  }
  return null;
}
"""


class MediaTracker:
    """Remembers pictures/files the TextNow page downloads, so the bot can take the exact bytes
    Chrome already has instead of downloading them again (TextNow's picture server refuses that)."""
    WANT = re.compile(r"^(image|video|audio)/|application/(pdf|octet-stream)|text/(plain|vcard|x-vcard)", re.I)

    def __init__(self, page):
        self.page = page
        self.ids = {}   # url -> requestId
        self.cdp = page.context.new_cdp_session(page)
        self.cdp.on("Network.responseReceived", self._seen)
        self.cdp.send("Network.enable", {"maxTotalBufferSize": 200_000_000, "maxResourceBufferSize": 50_000_000})
        self.desktop_layout()

    def desktop_layout(self):
        """Lay the page out at a fixed desktop size, so a tiny window doesn't switch TextNow to its
        phone layout (which hides the conversation list, buttons and the upload control)."""
        if TEXTNOW_VIEWPORT.lower() in ("off", "0", "no", ""):
            return
        try:
            w, h = (int(x) for x in TEXTNOW_VIEWPORT.lower().split("x"))
            self.cdp.send("Emulation.setDeviceMetricsOverride",
                          {"width": w, "height": h, "deviceScaleFactor": 1, "mobile": False,
                           "screenWidth": w, "screenHeight": h})
            self.cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True})  # act focused when hidden
            log(f"TextNow laid out at {w}x{h} (window size doesn't matter now)")
        except Exception as e:
            log(f"couldn't set the desktop layout: {e}")

    def _seen(self, ev):
        r = ev.get("response", {})
        url, mime = r.get("url", ""), r.get("mimeType", "")
        if "media.textnow.com" in url or self.WANT.search(mime):
            self.ids[url] = ev["requestId"]
            if len(self.ids) > 300:
                self.ids.pop(next(iter(self.ids)))

    def body(self, url):
        """Bytes Chrome received for `url` (if it loaded it while we were watching)."""
        import base64
        rid = self.ids.get(url)
        if not rid:
            return None
        try:
            r = self.cdp.send("Network.getResponseBody", {"requestId": rid})
        except Exception:
            return None
        return base64.b64decode(r["body"]) if r.get("base64Encoded") else r["body"].encode()

    def refetch_in_page(self, url):
        """Have the TextNow page itself request `url` again (with its own login and referrer),
        bypassing the cache, then take the bytes Chrome receives."""
        try:
            self.cdp.send("Network.setCacheDisabled", {"cacheDisabled": True})
            self.page.evaluate("""(u) => fetch(u, { mode: 'no-cors', credentials: 'include', cache: 'reload' })
                                  .then(() => true, () => false)""", url)
        except Exception:
            pass
        finally:
            try:
                self.cdp.send("Network.setCacheDisabled", {"cacheDisabled": False})
            except Exception:
                pass
        for _ in range(10):        # give the response event a moment to arrive
            data = self.body(url)
            if data:
                return data
            time.sleep(0.3)
            self.page.evaluate("1")   # lets Playwright deliver pending events
        return None

    def load(self, url):
        """Have Chrome itself fetch `url` with the page's login (works where outside downloads are refused)."""
        import base64
        try:
            frame = self.cdp.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
            res = self.cdp.send("Network.loadNetworkResource", {
                "frameId": frame, "url": url,
                "options": {"disableCache": False, "includeCredentials": True}})["resource"]
        except Exception as e:
            log(f"Chrome fetch failed: {e.__class__.__name__}")
            return None
        if not res.get("success") or not res.get("stream"):
            log(f"Chrome fetch refused (status {res.get('httpStatusCode')})")
            return None
        chunks, handle = [], res["stream"]
        try:
            while True:
                part = self.cdp.send("IO.read", {"handle": handle, "size": 1 << 20})
                data = part.get("data", "")
                chunks.append(base64.b64decode(data) if part.get("base64Encoded") else data.encode("latin-1"))
                if part.get("eof"):
                    break
        finally:
            try:
                self.cdp.send("IO.close", {"handle": handle})
            except Exception:
                pass
        return b"".join(chunks)


class CantRead(Exception):
    """A friendly reason we can't read an attachment; sent to the person as-is."""


def grab_latest_attachment(page, who, tracker=None):
    """Find the newest incoming attachment from `who` and download it.
    Returns {"kind", "type", "name", "data": bytes} or None."""
    import base64
    state = page.evaluate(OPEN_CONVO_JS, who)
    if state == "clicked":
        page.wait_for_function(HEADING_IS_JS, arg=who, timeout=8000)
        time.sleep(1.0)
    elif state != "open":
        raise RuntimeError(f"conversation with {who} not found ({state})")
    res = {}
    for _ in range(3):
        res = page.evaluate(LATEST_ATTACHMENT_JS)
        if res.get("src"):
            break
        time.sleep(1.0)
    if not res.get("src"):
        log(f"no attachment found for {who}: {res.get('error')}")
        return None
    kind, src, name = res["kind"], res["src"], res.get("name", "")
    data, ctype, how = None, "", ""
    if src.startswith("data:"):
        head, b64 = src.split(",", 1)
        data, ctype, how = base64.b64decode(b64), head[5:].split(";")[0], "inline"
    if data is None and tracker and not src.startswith("blob:"):
        data = tracker.body(src)
        how = "Chrome's copy" if data else how
        if data is None:
            data = tracker.refetch_in_page(src)
            how = "page re-fetch" if data else how
        if data is None:
            data = tracker.load(src)
            how = "Chrome fetch" if data else how
    if data is None and not src.startswith("blob:"):
        try:
            r = page.context.request.get(src, timeout=30_000)
            if r.ok:
                data, ctype = r.body(), (r.headers.get("content-type") or "").split(";")[0]
                how = "download"
            else:
                log(f"download returned {r.status}; trying another way")
        except Exception as e:
            log(f"download failed ({e.__class__.__name__}); trying another way")
    if data is None:
        url = page.evaluate(PAGE_FETCH_JS, src)
        if url:
            head, b64 = url.split(",", 1)
            data, ctype, how = base64.b64decode(b64), head[5:].split(";")[0], "page fetch"
    if data is None and kind == "picture":
        page.evaluate("() => { const e = document.querySelector('[data-tnbot-pic]'); "
                      "if (e) e.scrollIntoView({block: 'center'}); }")
        time.sleep(0.4)
        if not page.evaluate(UNCOVERED_JS):
            raise RuntimeError("the picture is partly covered on screen, so a screenshot would be wrong")
        data = page.locator('[data-tnbot-pic="1"]').first.screenshot(type="jpeg", quality=85, timeout=8000)
        ctype, how = "image/jpeg", "screenshot"
    if data is None:
        raise RuntimeError("couldn't download it")
    if len(data) > MAX_FILE_MB * 1024 * 1024:
        raise CantRead(f"That file is too big for me (over {MAX_FILE_MB:.0f} MB).")
    ctype = sniff_type(data, ctype, name or src)
    return {"kind": kind_for(ctype, kind), "type": ctype, "name": name or os.path.basename(src.split("?")[0]),
            "data": data, "how": how, "src": src, "shown": res.get("shown"), "natural": res.get("natural")}


def save_attachment(att):
    """Keep a copy of what the bot grabbed (last 20), so you can see exactly what it looked at."""
    import mimetypes
    folder = DATA_DIR / "files"
    folder.mkdir(parents=True, exist_ok=True)
    ext = mimetypes.guess_extension(att["type"]) or ".bin"
    path = folder / (dt.datetime.now().strftime("%Y%m%d-%H%M%S") + ext)
    path.write_bytes(att["data"])
    for old in sorted(folder.iterdir())[:-20]:
        try:
            old.unlink()
        except OSError:
            pass
    return path


def sniff_type(data, ctype, name):
    """Trust the file's first bytes over the server's label."""
    sigs = [(b"\x89PNG", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF8", "image/gif"),
            (b"%PDF", "application/pdf"), (b"RIFF", "audio/wav"), (b"OggS", "audio/ogg"),
            (b"ID3", "audio/mpeg"), (b"#!AMR", "audio/amr"), (b"BEGIN:VCARD", "text/vcard")]
    for sig, t in sigs:
        if data.startswith(sig):
            if t == "audio/wav" and data[8:12] == b"WEBP":
                return "image/webp"
            return t
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"heic", b"heix", b"mif1", b"msf1"):
            return "image/heic"
        return "audio/mp4" if brand in (b"M4A ", b"M4B ") else "video/mp4"
    if ctype and ctype not in ("application/octet-stream", "binary/octet-stream"):
        return ctype
    import mimetypes
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def kind_for(ctype, fallback):
    if ctype.startswith("image/"):
        return "picture"
    if ctype.startswith("video/"):
        return "video"
    if ctype.startswith("audio/"):
        return "voice message"
    return "file" if fallback == "picture" else fallback


def ffmpeg(args, data, timeout=60):
    import shutil
    exe = shutil.which("ffmpeg")
    if not exe:
        try:
            import imageio_ffmpeg   # pip install imageio-ffmpeg: a bundled ffmpeg for Windows/macOS
            exe = imageio_ffmpeg.get_ffmpeg_exe()
        except ImportError:
            raise FileNotFoundError("ffmpeg")
    p = subprocess.run([exe, "-hide_banner", "-loglevel", "error", "-i", "pipe:0", *args],
                       input=data, capture_output=True, timeout=timeout)
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError(p.stderr.decode(errors="replace")[-200:] or "ffmpeg failed")
    return p.stdout


def to_data_url(data, ctype):
    import base64
    return f"data:{ctype};base64," + base64.b64encode(data).decode()


def read_attachment(att):
    """Turn an attachment into something a model can look at or read.
    Returns {"label": "picture"|"video"|..., "image": data URL or None, "text": str or None}."""
    import tempfile
    t, data, name = att["type"], att["data"], att.get("name") or "file"
    if t.startswith("image/"):
        if t not in ("image/jpeg", "image/png", "image/gif", "image/webp"):   # e.g. HEIC from iPhones
            try:
                data, t = ffmpeg(["-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", "-f", "image2pipe",
                                  "-vcodec", "mjpeg", "pipe:1"], data), "image/jpeg"
            except FileNotFoundError:
                raise CantRead("I can't open that picture format yet (needs ffmpeg).")
        return {"label": "picture", "image": to_data_url(data, t), "text": None}
    if t.startswith("video/"):
        try:
            frame = ffmpeg(["-ss", "1", "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", "-f", "image2pipe",
                            "-vcodec", "mjpeg", "pipe:1"], data)
        except FileNotFoundError:
            raise CantRead("I can't watch videos yet (install ffmpeg: sudo apt install ffmpeg).")
        except RuntimeError:
            frame = ffmpeg(["-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"], data)
        return {"label": "video (one frame from it)", "image": to_data_url(frame, "image/jpeg"), "text": None}
    if t.startswith("audio/"):
        if not STT_CMD:
            raise CantRead("I got your voice message, but I can't listen to audio yet. Could you type it?")
        try:
            wav = ffmpeg(["-ar", "16000", "-ac", "1", "-f", "wav", "pipe:1"], data)
        except FileNotFoundError:
            raise CantRead("I can't listen to voice messages yet (needs ffmpeg).")
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            f.write(wav)
        try:
            p = subprocess.run(STT_CMD.replace("{file}", f.name), shell=True, capture_output=True,
                               text=True, timeout=300)
            said = p.stdout.strip()
        finally:
            os.unlink(f.name)
        if not said:
            raise CantRead("I couldn't make out that voice message.")
        return {"label": "voice message (transcript)", "image": None, "text": said[:DOC_CHARS]}
    if t == "application/pdf":
        import shutil
        if not shutil.which("pdftotext"):
            raise CantRead("I can't read PDFs yet (install poppler-utils).")
        p = subprocess.run(["pdftotext", "-layout", "-l", "10", "-", "-"], input=data,
                           capture_output=True, timeout=60)
        text = p.stdout.decode(errors="replace").strip()
        if not text:
            raise CantRead("That PDF has no text I can read (it may be scanned pictures).")
        return {"label": f"PDF named {name!r}", "image": None, "text": text[:DOC_CHARS]}
    if t.startswith("text/") or t in ("application/json", "application/xml", "application/csv"):
        text = data.decode("utf-8", errors="replace").strip()
        label = "contact card" if "vcard" in t else f"file named {name!r}"
        return {"label": label, "image": None, "text": text[:DOC_CHARS]}
    raise CantRead(f"I got your file ({t}), but I can't open that kind yet.")


# --------------------------------------------------------------------------- phone calls
# Turned on with CALLS_ON=1. When TextNow rings, the bot clicks Accept, greets the caller, and
# talks: caller audio -> the ears (Nemotron, live) -> Bonsai (streamed) -> Ryan's voice (Qwen3-TTS).
# Audio goes through virtual devices made by call-audio-setup.sh: TextNow plays the caller into
# CALL_SINK, and its microphone is CALL_MIC (which hears whatever the bot plays into BOT_SINK).

CALLS_ON = os.environ.get("CALLS_ON", "0") == "1"
CALL_ALLOWED = os.environ.get("CALL_ALLOWED", "anyone")         # "anyone" or phone numbers, comma-separated
# Where the caller's voice arrives and where the AI speaks. Linux: PulseAudio sinks made by call-audio-setup.sh.
# Windows: two virtual cables (VB-Audio "CABLE" + "CABLE-A"); macOS: BlackHole 2ch + BlackHole 16ch. Names match partially.
CALL_SINK = os.environ.get("CALL_SINK", "CABLE Output" if IS_WIN else "BlackHole 2ch" if IS_MAC else "tn_call_out")
BOT_SINK = os.environ.get("BOT_SINK", "CABLE-A Input" if IS_WIN else "BlackHole 16ch" if IS_MAC else "tn_bot_voice")
EARS_URL = os.environ.get("EARS_URL", "ws://127.0.0.1:8084/v1/audio/transcriptions/realtime")
VOICE_URL = os.environ.get("VOICE_URL", "http://127.0.0.1:8083/v1/audio/speech")
VOICE_NAME = os.environ.get("VOICE_NAME", "ryan")
CALL_ENDPOINT_MS = int(os.environ.get("CALL_ENDPOINT_MS", "600"))   # pause the ears use internally
CALL_TURN_GAP_MS = int(os.environ.get("CALL_TURN_GAP_MS", "700"))   # this long with no new words = caller finished
CALL_DRAFT_MS = int(os.environ.get("CALL_DRAFT_MS", "300"))         # start writing the answer after this much quiet
CALL_GREETING = os.environ.get("CALL_GREETING", "Hey, this is Bonsai, an AI assistant. What's up?")
CALL_SYSTEM = os.environ.get(
    "CALL_SYSTEM",
    "You are Bonsai, an AI assistant answering a phone call. Talk like a real person on the phone: "
    "short, natural sentences, no lists, no emojis, no symbols or markdown. If asked, say you're an AI. "
    "Cursing and slang are fine.")
CALL_MAX_SECS = int(os.environ.get("CALL_MAX_SECS", "900"))
CALL_SILENCE_END = int(os.environ.get("CALL_SILENCE_END", "60"))    # end the session after this long with no sound
CALL_CAPTURE_CMD = os.environ.get("CALL_CAPTURE_CMD", "")   # for testing; default uses parec
CALL_PLAY_CMD = os.environ.get("CALL_PLAY_CMD", "")         # for testing; default uses pacat


class MiniWebSocket:
    """Just enough of a WebSocket client (RFC 6455) for the ears: no extra packages needed."""

    def __init__(self, url, timeout=10):
        import base64
        import socket
        u = urllib.parse.urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + (("?" + u.query) if u.query else "")
        req = (f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{u.port or 80}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1024)
            if not chunk:
                raise ConnectionError("ears closed the connection during the handshake")
            head += chunk
        status, _, rest = head.partition(b"\r\n\r\n")
        if b" 101 " not in status.split(b"\r\n")[0]:
            raise ConnectionError("ears refused the WebSocket: " + status.split(b"\r\n")[0].decode(errors="replace"))
        self.buf = rest
        self.sock.settimeout(None)
        self.send_lock = threading.Lock()

    def _send(self, opcode, payload):
        import struct
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self.send_lock:
            self.sock.sendall(head + mask + masked)

    def send_text(self, text):
        self._send(0x1, text.encode())

    def send_binary(self, data):
        self._send(0x2, data)

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("ears closed the connection")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv(self):
        """Next message (str for text, bytes for binary); None when the server closes."""
        import struct
        parts, kind = [], None
        while True:
            b1, b2 = self._read(2)
            opcode, n = b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                return None
            if opcode == 0x9:
                self._send(0xA, data)       # answer pings
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                kind = opcode
            parts.append(data)
            if b1 & 0x80:                   # final fragment
                msg = b"".join(parts)
                return msg.decode(errors="replace") if kind == 0x1 else msg

    def close(self):
        try:
            self._send(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


SENTENCE_END = re.compile(r"(.+?[.!?…]+[\"')\]]?)(\s+|$)", re.S)


def speakable(text):
    """Clean text for the voice: no markdown, emojis, links or stage directions."""
    text = re.sub(r"https?://\S+", "a link", text)
    text = re.sub(r"[*_#`~>|\[\]{}]", "", text)
    text = re.sub(r"\((?:laughs?|sighs?|pauses?)[^)]*\)", "", text, flags=re.I)
    text = "".join(ch for ch in text if ord(ch) < 0x2000 or ch in "’‘“”…–—")
    return re.sub(r"\s+", " ", text).strip()


class CallSession:
    def __init__(self, bot, caller):
        import queue
        self.bot, self.caller = bot, caller
        self.started = time.time()
        self.stop = threading.Event()
        self.cancel = threading.Event()        # set when the caller interrupts
        self.speaking = threading.Event()
        self.turns = queue.Queue()
        self.go = threading.Event()            # set when the caller's pause is long enough to start talking
        self.gen = 0                           # bumps when a drafted answer is thrown away
        self.cur_gen = 0
        self.ended_at = 0.0                    # when the caller's last word arrived (for the speed log)
        self.timed = True
        self.history = [{"role": "system", "content": CALL_SYSTEM}]
        self.carry = ""
        self.last_sound = time.time()
        self.want_hangup = False
        self.procs = []
        self.ws = None
        self.log = []

    # ---- start / stop
    def start(self):
        play_cmd = CALL_PLAY_CMD.split() if CALL_PLAY_CMD else ([
            sys.executable, str(Path(__file__).with_name("call_audio.py")), "play", "--device", BOT_SINK, "--rate", "24000"]
            if (IS_WIN or IS_MAC) else [
            "pacat", "--playback", f"--device={BOT_SINK}", "--format=s16le", "--rate=24000",
            "--channels=1", "--latency-msec=60", "--raw"])
        self.player = subprocess.Popen(play_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
        self.procs.append(self.player)
        for target in (self.run_ears, self.run_brain, self.run_watchdog):
            threading.Thread(target=target, daemon=True).start()
        log(f"call: session started with {self.caller}")

    def end(self, why):
        if self.stop.is_set():
            return
        self.stop.set()
        self.cancel.set()
        log(f"call: session ended ({why}) after {int(time.time() - self.started)}s")
        if self.ws:
            self.ws.close()
        for p in self.procs:
            try:
                p.kill()
            except Exception:
                pass
        transcript = "\n".join(self.log[-40:])
        emit({"type": "call_ended", "from": self.caller, "why": why, "transcript": transcript})

    def run_watchdog(self):
        while not self.stop.wait(1):
            if time.time() - self.started > CALL_MAX_SECS:
                self.say_now("I've got to go now. Bye!")
                self.want_hangup = True
                time.sleep(3)
                self.end("time limit")
            elif time.time() - self.last_sound > CALL_SILENCE_END:
                self.end("silence")

    # ---- the ears
    def run_ears(self):
        import array
        try:
            self.ws = MiniWebSocket(EARS_URL)
            self.ws.sock.settimeout(None)   # the call can be quiet for a while; the watchdog ends dead calls
            self.ws.recv()   # session.created
            self.ws.send_text(json.dumps({"type": "session.update", "session": {
                "sample_rate": 16000, "endpointing_ms": CALL_ENDPOINT_MS, "automatic_punctuation": True}}))
        except Exception as e:
            log(f"call: couldn't connect to the ears ({e})")
            self.say_now("Sorry, I can't hear right now. Please text me instead.")
            time.sleep(4)
            self.end("ears unavailable")
            return
        cap_cmd = CALL_CAPTURE_CMD.split() if CALL_CAPTURE_CMD else ([
            sys.executable, str(Path(__file__).with_name("call_audio.py")), "record", "--device", CALL_SINK, "--rate", "16000"]
            if (IS_WIN or IS_MAC) else [
            "parec", "--record", f"--device={CALL_SINK}.monitor", "--format=s16le", "--rate=16000",
            "--channels=1", "--latency-msec=20", "--raw"])
        cap = subprocess.Popen(cap_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.procs.append(cap)

        def pump():
            while not self.stop.is_set():
                data = cap.stdout.read(3200)       # 100 ms of 16 kHz mono
                if not data:
                    break
                samples = array.array("h", data[: len(data) // 2 * 2])
                if samples and (sum(x * x for x in samples[::8]) / len(samples[::8])) ** 0.5 > 300:
                    self.last_sound = time.time()
                try:
                    self.ws.send_binary(data)
                except Exception:
                    break
        threading.Thread(target=pump, daemon=True).start()

        # The ears stream words in small pieces ("Hello", ", can", " you hear"...). Build the sentence here and
        # treat a short pause as "done talking" (they don't reliably send a final 'completed' message).
        heard = {"text": "", "at": 0.0, "cut": False}
        lock = threading.Lock()

        def finish_turn(text, last_word_at):
            text = " ".join(text.split()).lstrip(" ?.!,;:")
            if len(re.sub(r"[^A-Za-z0-9]", "", text)) < 2:
                return False
            self.log.append(f"Caller: {text}")
            log(f"call: caller said {text!r}")
            self.ended_at = last_word_at
            self.turns.put((self.gen, text))
            return True

        def endpoint():
            # After CALL_DRAFT_MS of quiet, Bonsai and the voice start preparing the answer (silently).
            # After the full gap, it's played. New words in between throw the draft away.
            while not self.stop.is_set():
                time.sleep(0.03)
                with lock:
                    now = time.time()
                    if heard.get("draft") and not self.go.is_set():
                        if now - heard["draft_at"] >= heard["gap"]:
                            heard["draft"] = False
                            self.go.set()
                        continue
                    t = heard["text"]
                    if not t.strip() or now - heard["at"] < CALL_DRAFT_MS / 1000:
                        continue
                    gap = CALL_TURN_GAP_MS / 1000
                    if re.search(r"[.?!]\s*$", t):
                        gap *= 0.75                     # ends like a full sentence: answer a bit sooner
                    at = heard["at"]
                    heard.update(text="", cut=False)
                    self.go.clear()
                    if finish_turn(t, at):
                        heard.update(draft=True, draft_at=at, gap=gap)
        threading.Thread(target=endpoint, daemon=True).start()

        while not self.stop.is_set():
            try:
                msg = self.ws.recv()
            except Exception:
                break
            if msg is None:
                break
            if isinstance(msg, bytes):
                continue
            try:
                ev = json.loads(msg)
            except ValueError:
                continue
            kind = ev.get("type", "")
            if kind.endswith("transcription.delta"):
                piece = ev.get("delta") or ""
                if not piece.strip():
                    continue
                with lock:
                    if not heard["text"].strip() and not re.search(r"[A-Za-z0-9]", piece):
                        continue                        # late "?" or "." from the last sentence - ignore
                    if heard.get("draft"):
                        heard["draft"] = False          # still talking: drop the draft, answer it all together
                        self.gen += 1
                        self.cancel.set()
                    heard["text"] += piece
                    heard["at"] = self.last_sound = time.time()
                    so_far = heard["text"].strip()
                    cut = (self.speaking.is_set() and self.go.is_set() and not heard["cut"]
                           and len(re.sub(r"[^A-Za-z0-9]", "", so_far)) >= 3)
                    if cut:
                        heard["cut"] = True
                if cut:
                    log(f"call: caller cut in ({so_far!r}) - stopping")
                    self.cancel.set()
            elif kind.endswith("transcription.completed"):
                text = (ev.get("transcript") or ev.get("text") or "").strip()
                with lock:
                    heard.update(text="", cut=False)
                if text:
                    self.last_sound = time.time()
                    finish_turn(text)
            elif kind == "error":
                log(f"call: ears error {ev.get('message') or ev}")
        if not self.stop.is_set():
            self.end("ears disconnected")

    # ---- the brain + voice
    def run_brain(self):
        import queue
        self.say_now(CALL_GREETING)
        self.history.append({"role": "assistant", "content": CALL_GREETING})
        while not self.stop.is_set():
            try:
                gen, text = self.turns.get(timeout=0.3)
            except queue.Empty:
                continue
            while True:                      # merge anything said in the same breath
                try:
                    gen, more = self.turns.get_nowait()
                    text += " " + more
                except queue.Empty:
                    break
            self.answer(text, gen)

    def answer(self, text, gen=None):
        self.cur_gen = self.gen if gen is None else gen
        self.timed = False
        self.cancel.clear()
        if self.cur_gen != self.gen:         # thrown away before we even started
            self.cancel.set()
        if self.carry:
            text, self.carry = self.carry + " " + text, ""
        self.history.append({"role": "user", "content": text})
        body = {"messages": self.history[-16:], "stream": True, "max_tokens": 160, "temperature": 0.7,
                "cache_prompt": True, "chat_template_kwargs": {"enable_thinking": False}}
        req = urllib.request.Request(LLM_URL, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        spoken, buf, t0, first = [], "", time.time(), None
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                for raw in resp:
                    if self.cancel.is_set() or self.stop.is_set():
                        break
                    line = raw.decode(errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        piece = json.loads(data)["choices"][0].get("delta", {}).get("content") or ""
                    except (ValueError, KeyError, IndexError):
                        continue
                    buf += piece
                    buf = re.sub(r"<think>.*?</think>", "", buf, flags=re.S)
                    if "<think>" in buf:
                        continue
                    while True:              # speak each full sentence as soon as it's written
                        m = SENTENCE_END.match(buf)
                        if not m or len(m.group(1)) < 4:
                            break
                        sentence, buf = m.group(1), buf[m.end():]
                        if first is None:
                            first = time.time() - t0
                        if self.speak(sentence):
                            spoken.append(sentence)
                        if self.cancel.is_set():
                            break
        except Exception as e:
            log(f"call: Bonsai failed ({e})")
            self.speak("Sorry, my brain glitched. Say that again?")
            return
        if buf.strip() and not self.cancel.is_set() and not self.stop.is_set():
            if self.speak(buf):
                spoken.append(buf)
        said = " ".join(s.strip() for s in spoken).strip()
        if not said and self.cancel.is_set() and not self.stop.is_set():
            self.history.pop()               # cut in before a word was said: answer both parts together
            self.carry = text
            if self.cur_gen == self.gen:
                log("call: caller kept talking - waiting for the rest")
            return
        if said:
            self.history.append({"role": "assistant", "content": said + (" —" if self.cancel.is_set() else "")})
            self.log.append(f"Bonsai: {said}")
        log(f"call: said {said[:80]!r}" + (" (interrupted)" if self.cancel.is_set() else ""))

    def say_now(self, text):
        self.cancel.clear()
        self.go.set()
        self.speak(text)
        self.log.append(f"Bonsai: {text}")

    def speak(self, text):
        """Stream one sentence from the voice into the call, paced to real time so an interruption
        stops it within ~0.2 s. Returns True if it was spoken in full."""
        text = speakable(text)
        if not text or self.stop.is_set():
            return False
        body = {"input": text, "voice": VOICE_NAME, "language": "English", "response_format": "pcm",
                "max_new_tokens": 600, "seed": int(os.environ.get("VOICE_SEED", "1234")), "temperature": 0.6}   # steady voice
        req = urllib.request.Request(VOICE_URL, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        self.speaking.set()
        played, start = 0, None
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                while not (self.cancel.is_set() or self.stop.is_set()):
                    chunk = resp.read(4800)            # 0.1 s of 24 kHz s16 mono
                    if not chunk:
                        break
                    if start is None:
                        while not self.go.is_set():        # drafted early: wait until the caller's pause is confirmed
                            if self.cancel.is_set() or self.stop.is_set() or self.cur_gen != self.gen:
                                self.cancel.set()
                                return False
                            time.sleep(0.01)
                        start = time.time()
                        if not self.timed:
                            self.timed = True
                            log(f"call: started talking {start - self.ended_at:.2f}s after the caller's last word")
                    self.player.stdin.write(chunk)
                    self.player.stdin.flush()
                    played += len(chunk)
                    ahead = played / 48000.0 - (time.time() - start)
                    if ahead > 0.25:                   # stay at most ~0.25 s ahead of what's heard
                        time.sleep(ahead - 0.25)
        except Exception as e:
            log(f"call: voice failed ({e})")
            return False
        finally:
            if start is not None and not self.cancel.is_set():
                rest = played / 48000.0 - (time.time() - start)
                if rest > 0:
                    self.stop.wait(rest)               # let the last bit play before the next turn
            self.speaking.clear()
        return not self.cancel.is_set()


ACCEPT_CALL_JS = r"""
() => {
  // TextNow's incoming-call popup: click Accept, return the caller
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const box = [...document.querySelectorAll('.incoming-call')].find(visible) || document;
  const name = box.querySelector('.name'), num = box.querySelector('.contact-value');
  const caller = ((num && num.innerText) || (name && name.innerText) || '').trim();
  let btn = [...box.querySelectorAll('.button.accept, .accept')].find(visible);
  if (!btn) btn = [...document.querySelectorAll('div, button, span')].find(el => visible(el)
      && /^\s*(accept|answer)\s*$/i.test(el.innerText || '') )?.closest('.button-wrapper')?.querySelector('.button');
  if (!btn) return { ok: false, caller };
  btn.click();
  return { ok: true, caller, display: ((name && name.innerText) || '').trim() };
}
"""

CALLER_JS = r"""
() => {
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const box = [...document.querySelectorAll('.incoming-call')].find(visible);
  if (!box) return '';
  const num = box.querySelector('.contact-value'), name = box.querySelector('.name');
  return ((num && num.innerText) || (name && name.innerText) || '').trim();
}
"""

CALL_UI_JS = r"""
() => {
  // big visible things whose class mentions "call" (the in-call screen), by class name
  const out = new Set();
  for (const el of document.querySelectorAll('[class*="call" i]')) {
    const r = el.getBoundingClientRect();
    if (r.width >= 100 && r.height >= 60) out.add(String(el.className).slice(0, 80));
  }
  return [...out];
}
"""

HANGUP_JS = r"""
() => {
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const btn = [...document.querySelectorAll('[class*="hang" i], [class*="end-call" i], [class*="endcall" i], .button.decline, [aria-label*="hang" i], [aria-label*="end call" i]')]
      .find(el => visible(el));
  if (!btn) return false;
  btn.click();
  return true;
}
"""


def call_allowed(caller):
    if CALL_ALLOWED.strip().lower() == "anyone":
        return True
    return digits(caller) in {digits(n) for n in CALL_ALLOWED.split(",") if digits(n)}



def watch():
    from playwright.sync_api import sync_playwright

    bot = Bot() if BOT_ON else None
    if bot and MORGAN_ON:
        threading.Thread(target=morgan_outbox_poll, args=(bot,), daemon=True).start()
        log(f"morgan outbox poll ON: {MORGAN_OUTBOX_URL} every {MORGAN_POLL_SECS}s")
    if bot and CALLS_ON:
        log(f"calls ON: answering {CALL_ALLOWED}; ears {EARS_URL}; voice {VOICE_URL} ({VOICE_NAME})")
    if bot:
        log(f"bot mode ON: chat via {LLM_URL} (model {LLM_MODEL}); "
            f"'{OWL_PREFIX}' tasks via {OWL_AGENT or '(not set)'}; allowed: {OWL_ALLOWED}")

    with sync_playwright() as pw:
        while True:
            try:
                browser = pw.chromium.connect_over_cdp(CDP_URL, timeout=10_000)
            except Exception:
                log(f"TextNow window not reachable at {CDP_URL}, retrying in 5s")
                time.sleep(5)
                continue

            log("connected to Chrome")
            tracker, tracker_page = None, None
            tucked = None   # None = not decided yet, True = minimized, False = shown for sign-in
            idle_call_ui, no_call_ui, call_logged = set(), 0, False
            last_unread = None
            prev = None
            ringing = False
            reported = {}  # (sender, text, msg_time) -> when, so the same message isn't handled twice
            try:
                while browser.is_connected():
                    page = find_textnow_page(browser)
                    if page is None:
                        time.sleep(2)
                        continue

                    if tracker_page is not page:
                        tracker_page = page
                        try:
                            tracker = MediaTracker(page)
                        except Exception as e:
                            log(f"couldn't watch downloads ({e.__class__.__name__}); pictures may be less reliable")
                            tracker = None
                        if bot:
                            bot.tracker = tracker
                    unread = unread_from_title(page.title())
                    snap = page.evaluate(READ_PAGE_JS)
                    if bot:   # before anything else: a CAPTCHA can cover the whole list
                        try:
                            bot.set_captcha(page, bool(page.evaluate(CAPTCHA_JS)))
                        except Exception:
                            pass
                    if not snap["convos"]:
                        if MINIMIZE and re.search(r"/(login|signup|register)", page.url or "") and tucked is not False:
                            window_state(page, "normal")   # you need to sign in or sign up: show it
                            tucked = False
                        time.sleep(POLL_SECONDS)  # page is mid-redraw (or loading); wait for a full reading
                        continue
                    if MINIMIZE and not tucked and not (bot and bot.captcha):
                        if window_state(page, "minimized"):
                            log("signed in: TextNow window minimized (it keeps working; it pops up if TextNow needs you)")
                        tucked = True
                    if bot and OUTBOX.exists():   # texts typed in AI Phone Studio's Texts tab
                        try:
                            lines = OUTBOX.read_text().splitlines()
                            OUTBOX.unlink()
                            for l in lines:
                                o = json.loads(l)
                                if o.get("to") and o.get("text"):
                                    log(f"sending a text typed in AI Phone Studio to {o['to']}")
                                    bot.reply(o["to"], o["text"])
                        except Exception as e:
                            log(f"couldn't read the outbox: {e}")
                    if snap.get("thread") and not snap["thread"]["with"]:
                        snap["thread"] = None
                    if prev is None:
                        known = {c["sender"]: (c["preview"], c["time"]) for c in snap["convos"]}
                        log(f"watching TextNow ({unread} unread, {len(snap['convos'])} conversations at start)")
                    else:
                        found = detect_new_texts(prev, snap, known)
                        if not found and last_unread is not None and unread > last_unread:
                            # e.g. the same short text twice in the same minute
                            top = snap["convos"][0] if snap["convos"] else {}
                            found = [{"from": top.get("sender", ""), "text": top.get("preview", ""),
                                      "msg_time": top.get("time", ""), "dir": "unknown", "source": "unread_count"}]
                        now_t = time.time()
                        for k in [k for k, t in reported.items() if now_t - t > 900]:
                            del reported[k]
                        for ev in found:
                            if bot and bot.is_own_echo(ev.get("from", ""), ev.get("text", "")):
                                continue  # our own reply showing up in the list
                            key = (ev.get("from", ""), ev.get("text", ""), ev.get("msg_time", ""))
                            if ev.get("source") != "open_conversation" and key in reported:
                                continue  # same message seen again (e.g. an unread badge went away)
                            reported[key] = now_t
                            emit({"type": "text", **ev, "unread": unread})
                            if bot:
                                bot.on_text(ev)
                    prev, last_unread = snap, unread


                    if bot and bot.busy():
                        bot.flush(page)   # our own replies are recognized and skipped on the next reading

                    call_ui = set(page.evaluate(CALL_UI_JS))
                    session = bot.call if bot else None
                    if session is not None:
                        # in a call: it's over when the call screen goes away (or the session ends itself)
                        active = call_ui - idle_call_ui
                        if active and not call_logged:
                            log(f"call: in-call screen looks like {sorted(active)[:4]}")
                            call_logged = True
                        no_call_ui = 0 if active else no_call_ui + 1
                        if session.stop.is_set():
                            if active:
                                page.evaluate(HANGUP_JS)
                            bot.call = None
                        elif no_call_ui >= 3:
                            session.end("caller hung up")
                            bot.call = None
                        ringing = False
                    else:
                        state = page.evaluate(CALL_CHECK_JS)
                        if state["ringing"] and not ringing:
                            caller = page.evaluate(CALLER_JS)
                            emit({"type": "call", "from": caller, "detail": state.get("phrase", "")})
                            if bot and CALLS_ON and call_allowed(caller):
                                res = page.evaluate(ACCEPT_CALL_JS)
                                if res.get("ok"):
                                    log(f"call: answered {res.get('caller') or caller}")
                                    emit({"type": "call_answered", "from": res.get("caller") or caller})
                                    time.sleep(1.0)        # let the call connect before the greeting
                                    bot.call = CallSession(bot, res.get("caller") or caller)
                                    bot.call.start()
                                    no_call_ui, call_logged = 0, False
                                else:
                                    log("call: couldn't find the Accept button")
                        elif not state["ringing"] and ringing:
                            emit({"type": "call_ended"})
                        if not state["ringing"]:
                            idle_call_ui = call_ui        # what "no call" looks like
                        ringing = state["ringing"]

                    if bot:
                        # sleep until the next check, but wake up the moment a reply is ready to send
                        if bot.wake.wait(POLL_SECONDS):
                            bot.wake.clear()
                            bot.flush(page)
                    else:
                        time.sleep(POLL_SECONDS)
            except Exception as e:
                log(f"lost connection ({e.__class__.__name__}: {e}); reconnecting")
            try:
                browser.close()  # disconnects only; does not close Chrome
            except Exception:
                pass
            time.sleep(3)


def dump():
    """Save what the TextNow page looks like to a script, so message/sender parsing can be added."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP_URL, timeout=10_000)
        page = find_textnow_page(browser)
        if page is None:
            sys.exit("No TextNow page found. Is the TextNow window open?")
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        aria = DATA_DIR / f"dump-{stamp}.aria.txt"
        html = DATA_DIR / f"dump-{stamp}.html"
        try:
            aria.write_text(page.locator("body").aria_snapshot(), encoding="utf-8")
        except Exception as e:
            aria.write_text(f"(aria snapshot failed: {e})", encoding="utf-8")
        html.write_text(page.content(), encoding="utf-8")
        print(f"Title: {page.title()}\nURL:   {page.url}\nSaved:\n  {aria}\n  {html}")
        print("Note: these files contain your messages. Redact anything private before sharing.")
        browser.close()


INSPECT_JS = r"""
() => {
  // Describe how the newest messages in the open conversation are built (pictures especially).
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const before = (a, b) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
  const heading = [...document.querySelectorAll('h3')].find(visible);
  const lists = [...document.querySelectorAll('ul, ol, [role="list"]')]
      .filter(l => visible(l) && l.querySelector('li, [role="listitem"]'));
  const thread = heading ? lists.filter(l => before(heading, l))[0] : null;
  const out = { heading: heading ? heading.innerText.trim() : null, lists: lists.length, messages: [],
    upload_inputs: [...document.querySelectorAll('input[type="file"]')].map(i => ({ accept: i.accept, multiple: i.multiple })),
    buttons: [...document.querySelectorAll('button, [role="button"]')].filter(visible)
      .map(b => ((b.getAttribute('aria-label') || b.getAttribute('title') || b.innerText || '').trim()).slice(0, 25))
      .filter(Boolean).slice(0, 25) };
  if (!thread) return out;
  const host = u => { try { const x = new URL(u, location.href); return x.protocol + '//' + x.host + x.pathname.slice(0, 25); } catch (e) { return String(u).slice(0, 40); } };
  const items = [...thread.querySelectorAll(':scope > li, :scope > [role="listitem"]')].slice(-4);
  for (const li of items) {
    const r = li.getBoundingClientRect();
    const m = { textLength: (li.innerText || '').trim().length, size: [Math.round(r.width), Math.round(r.height)],
                imgs: [], backgrounds: [], other: [] };
    for (const im of li.querySelectorAll('img')) {
      const b = im.getBoundingClientRect();
      m.imgs.push({ src: host(im.currentSrc || im.src), shown: [Math.round(b.width), Math.round(b.height)],
                    natural: [im.naturalWidth, im.naturalHeight], loaded: im.complete, alt: (im.alt || '').slice(0, 30) });
    }
    for (const el of li.querySelectorAll('*')) {
      const bg = getComputedStyle(el).backgroundImage;
      if (bg && bg !== 'none' && bg.includes('url(')) {
        const b = el.getBoundingClientRect();
        m.backgrounds.push({ tag: el.tagName, url: host(bg.slice(bg.indexOf('url(') + 4).replace(/["')]/g, '')),
                             shown: [Math.round(b.width), Math.round(b.height)] });
      }
    }
    for (const el of li.querySelectorAll('picture, canvas, video, svg, a[href], button')) {
      const b = el.getBoundingClientRect();
      m.other.push({ tag: el.tagName, shown: [Math.round(b.width), Math.round(b.height)],
                     href: el.getAttribute('href') ? host(el.getAttribute('href')) : undefined,
                     label: (el.getAttribute('aria-label') || '').slice(0, 30) || undefined });
    }
    out.messages.push(m);
  }
  return out;
}
"""


PROBE_JS = r"""
() => {
  // Everything visible that looks clickable, plus file pickers and popups, with where they are.
  const visible = el => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
  const box = [...document.querySelectorAll('textarea, [role="textbox"], [contenteditable="true"], input[type="text"]')]
      .find(visible);
  const br = box ? box.getBoundingClientRect() : null;
  const near = el => { if (!br) return null; const r = el.getBoundingClientRect();
    return Math.round(Math.hypot((r.left + r.width / 2) - (br.left + br.width / 2), (r.top + r.height / 2) - (br.top + br.height / 2))); };
  const desc = el => ({
    tag: el.tagName.toLowerCase(),
    label: (el.getAttribute('aria-label') || el.getAttribute('title') || '').slice(0, 40) || undefined,
    text: (el.innerText || el.value || '').trim().slice(0, 30) || undefined,
    testid: el.getAttribute('data-testid') || el.getAttribute('data-test') || undefined,
    cls: (typeof el.className === 'string' ? el.className : '').split(/\s+/).filter(c => /send|submit|attach|upload|media|photo|image|file|close|remove|cancel/i.test(c)).join(' ') || undefined,
    svg: el.querySelector('svg, img') ? true : undefined,
    disabled: el.disabled || el.getAttribute('aria-disabled') === 'true' || undefined,
    distanceFromTextbox: near(el),
  });
  const clickables = [...document.querySelectorAll('button, [role="button"], a[href], [onclick], label[for], [tabindex="0"]')]
      .filter(visible).map(desc).filter(d => d.distanceFromTextbox !== null && d.distanceFromTextbox < 600)
      .sort((a, b) => a.distanceFromTextbox - b.distanceFromTextbox).slice(0, 25);
  const pickers = [...document.querySelectorAll('input[type="file"]')].map(i => ({
    accept: i.accept, multiple: i.multiple, files: i.files ? i.files.length : 0,
    distanceFromTextbox: near(i.closest('form, div') || i),
    inForm: !!i.closest('form'), nearText: ((i.closest('form, div') || {}).innerText || '').trim().slice(0, 40) }));
  const dialogs = [...document.querySelectorAll('[role="dialog"], [role="alertdialog"], [aria-modal="true"], dialog')]
      .filter(visible).map(d => ({ label: d.getAttribute('aria-label') || '', text: (d.innerText || '').trim().slice(0, 80) }));
  const previews = [...document.querySelectorAll('img, video')].filter(visible)
      .filter(im => /^(blob:|data:)/.test(im.currentSrc || im.src || ''))
      .map(im => ({ src: (im.currentSrc || im.src).slice(0, 20), size: [Math.round(im.getBoundingClientRect().width), Math.round(im.getBoundingClientRect().height)], distanceFromTextbox: near(im) }));
  return { textbox: box ? box.tagName.toLowerCase() : null, pickers, dialogs, previews, clickables };
}
"""


NEW_ELEMENTS_JS = r"""
() => {
  // Everything visible that appeared after attaching (old elements were marked first).
  const visible = el => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
  const box = [...document.querySelectorAll('textarea, [role="textbox"], [contenteditable="true"]')].find(visible);
  const br = box ? box.getBoundingClientRect() : null;
  const out = [];
  for (const el of document.querySelectorAll('body *')) {
    if (el.hasAttribute('data-tnbot-old') || !visible(el)) continue;
    const r = el.getBoundingClientRect(), cs = getComputedStyle(el);
    out.push({
      tag: el.tagName.toLowerCase(),
      cls: (typeof el.className === 'string' ? el.className : (el.className && el.className.baseVal) || '').slice(0, 70) || undefined,
      text: (el.children.length ? '' : (el.innerText || '').trim().slice(0, 25)) || undefined,
      aria: el.getAttribute('aria-label') || el.getAttribute('title') || undefined,
      role: el.getAttribute('role') || undefined,
      testid: el.getAttribute('data-testid') || undefined,
      pointer: cs.cursor === 'pointer' || undefined,
      src: (el.currentSrc || el.src || '').slice(0, 12) || undefined,
      at: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)],
    });
  }
  return { textbox_at: br ? [Math.round(br.left), Math.round(br.top), Math.round(br.width), Math.round(br.height)] : null,
           new_elements: out.slice(0, 60) };
}
"""

POINTER_NEAR_BOX_JS = r"""
() => {
  // clickable-looking things (cursor: pointer) near the message box, with positions
  const visible = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const box = [...document.querySelectorAll('textarea, [role="textbox"], [contenteditable="true"]')].find(visible);
  if (!box) return [];
  const br = box.getBoundingClientRect();
  return [...document.querySelectorAll('body *')].filter(el => visible(el) && getComputedStyle(el).cursor === 'pointer'
      && !(el.parentElement && getComputedStyle(el.parentElement).cursor === 'pointer')).map(el => {
    const r = el.getBoundingClientRect();
    return { tag: el.tagName.toLowerCase(),
             cls: (typeof el.className === 'string' ? el.className : (el.className && el.className.baseVal) || '').slice(0, 60) || undefined,
             aria: el.getAttribute('aria-label') || el.getAttribute('title') || undefined,
             svg: !!el.querySelector('svg') || el.tagName === 'svg' || undefined,
             at: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)],
             dist: Math.round(Math.hypot(r.left - br.right, (r.top + r.height / 2) - (br.top + br.height / 2))) };
  }).filter(d => d.dist < 500).sort((a, b) => a.dist - b.dist).slice(0, 15);
}
"""


def call_probe(seconds=90):
    """Wait for an incoming call and report what TextNow shows on screen while it rings."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP_URL, timeout=10_000)
        page = find_textnow_page(browser)
        if page is None:
            sys.exit("No TextNow page found. Is the TextNow window open?")
        try:
            MediaTracker(page)   # same desktop layout the bot uses
        except Exception:
            pass
        page.evaluate("() => document.querySelectorAll('body *').forEach(e => e.setAttribute('data-tnbot-old', ''))")
        print(f"Ready. Call your TextNow number from your phone now (waiting up to {seconds}s)...", flush=True)
        t0 = time.time()
        while time.time() - t0 < seconds:
            time.sleep(0.5)
            new = page.evaluate(NEW_ELEMENTS_JS)
            ringing = page.evaluate(CALL_CHECK_JS)
            if len(new.get("new_elements", [])) >= 3 or ringing.get("ringing"):
                time.sleep(1.5)   # let the whole call screen draw
                print("\nSomething appeared! Call detection says:", json.dumps(page.evaluate(CALL_CHECK_JS)))
                print("\nWhat appeared on screen:")
                print(json.dumps(page.evaluate(NEW_ELEMENTS_JS), indent=1))
                print("\nPage title:", page.title())
                print("\nYou can hang up now (the probe didn't answer).")
                browser.close()
                return
        print("Nothing appeared. Was TextNow's window open, and did the call ring there?")
        browser.close()


def upload_probe(who):
    """Attach the newest screenshot in `who`'s conversation WITHOUT sending it, report what TextNow
    shows, then reload the page so nothing is left in the message box."""
    from playwright.sync_api import sync_playwright

    shots = sorted((DATA_DIR / "shots").glob("*.jpg"))
    if not shots:
        sys.exit("No screenshots yet - run a ... task first.")
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP_URL, timeout=10_000)
        page = find_textnow_page(browser)
        if page is None:
            sys.exit("No TextNow page found. Is the TextNow window open?")
        try:
            MediaTracker(page)   # same desktop layout the bot uses
        except Exception:
            pass
        state = page.evaluate(OPEN_CONVO_JS, who)
        if state in ("no-list", "not-found"):
            sys.exit(f"Couldn't find the conversation with {who} ({state}). Use the number exactly as TextNow shows it.")
        if state == "clicked":
            page.wait_for_function(HEADING_IS_JS, arg=who, timeout=8000)
        pickers = page.evaluate(PICKERS_JS)
        print("Upload inputs:", json.dumps(pickers))
        order = sorted(pickers, key=lambda p: (not p["multiple"], p["accept"] == "image/*" and not p["multiple"], p["n"]))
        n = int(os.environ.get("PROBE_INPUT", order[0]["n"] + 1)) - 1
        print("\nClickable things near the message box BEFORE attaching:")
        print(json.dumps(page.evaluate(POINTER_NEAR_BOX_JS), indent=1))
        page.evaluate("() => document.querySelectorAll('body *').forEach(e => e.setAttribute('data-tnbot-old', ''))")
        print(f"\nAttaching {shots[-1].name} to upload input #{n + 1} (NOT sending)...")
        page.locator('input[type="file"]').nth(n).set_input_files(str(shots[-1]), timeout=10_000)
        time.sleep(4)
        print("\nWhat APPEARED after attaching:")
        print(json.dumps(page.evaluate(NEW_ELEMENTS_JS), indent=1))
        print("\nClickable things near the message box AFTER attaching:")
        print(json.dumps(page.evaluate(POINTER_NEAR_BOX_JS), indent=1))
        print("\nReloading TextNow so the attachment is cleared (nothing was sent).")
        page.reload()
        browser.close()


def inspect_page():
    """Print how the newest messages are built, without their text (for tuning picture handling)."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP_URL, timeout=10_000)
        page = find_textnow_page(browser)
        if page is None:
            sys.exit("No TextNow page found. Is the TextNow window open?")
        print(json.dumps(page.evaluate(INSPECT_JS), indent=1))
        browser.close()


def main():
    ap = argparse.ArgumentParser(description="Watch TextNow for new texts and calls")
    ap.add_argument("--inspect", action="store_true", help="show how the newest messages are built, then exit")
    ap.add_argument("--call-probe", action="store_true",
                    help="wait for an incoming call and report what TextNow shows while it rings")
    ap.add_argument("--upload-probe", metavar="NUMBER",
                    help="attach a screenshot in this conversation WITHOUT sending, and report what appears")
    ap.add_argument("--dump", action="store_true", help="save a snapshot of the TextNow page and exit")
    ap.add_argument("--test", action="store_true", help="emit a fake text event and exit")
    args = ap.parse_args()
    if args.call_probe:
        call_probe()
    elif args.upload_probe:
        upload_probe(args.upload_probe)
    elif args.inspect:
        inspect_page()
    elif args.dump:
        dump()
    elif args.test:
        emit({"type": "text", "from": "(555) 000-0000", "text": "test message", "msg_time": "12:00 PM", "dir": "in", "source": "test", "unread": 1, "test": True})
    else:
        try:
            watch()
        except KeyboardInterrupt:
            log("stopped")


if __name__ == "__main__":
    main()
