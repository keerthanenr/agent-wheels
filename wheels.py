#!/usr/bin/env python3
"""Agent wheels: every Claude Code and Codex session on this computer, and Grok Bot, drawn as spinning wheels.

  python3 wheels.py            start it, then open http://localhost:8799
  python3 wheels.py demo       try it with made-up sessions, without touching Claude Code
  python3 wheels.py setup      also show Max plan usage, and answer stuck sessions from the page
                               (adds a status line and a PermissionRequest hook to Claude Code,
                               and a PermissionRequest hook to Codex if you have it)
  python3 wheels.py unsetup    take them out again

It listens on this computer only. The page gets names, folders, status and token counts,
and the jobs you add to Up next, which are kept in ~/.wheels/jobs.json.
The one piece of chat it shows is what a stuck session is asking you: the question and its
choices, or what it wants permission to do. That stays in memory and is never saved.
"""
import datetime, errno, glob, hashlib, hmac, http.client, json, os, secrets, shlex, shutil, subprocess, sys, tempfile, threading, time, urllib.parse, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("WHEELS_PORT", "8799"))
CONFIG = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
STORE = os.environ.get("WHEELS_HOME") or os.path.expanduser("~/.wheels")
SETTINGS = os.path.join(CONFIG, "settings.json")
CODEX = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
PREFS = os.path.join(STORE, "settings.json")
DEFAULT_CONTEXT = 1_000_000  # used until the status line reports the real size


def load(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save(path, data, mode=0o600):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


# ---- reading sessions -------------------------------------------------------

def claude_bin():
    found = os.environ.get("WHEELS_CLAUDE") or shutil.which("claude")
    if found:
        return found
    for p in ("~/.local/bin/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude"):
        if os.path.exists(os.path.expanduser(p)):
            return os.path.expanduser(p)
    raise RuntimeError("Can't find the claude command.")


def tail(path, size=400_000):
    """Last lines of a transcript, newest first, as dicts."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - size))
            lines = f.read().splitlines()
    except OSError:
        return
    for line in reversed(lines):
        try:
            yield json.loads(line)
        except ValueError:
            continue


def tokens(path):
    """Tokens in memory at the last reply. Transcripts aren't a stable format, so fail soft."""
    for size in (400_000, 8_000_000):  # look further back when screenshots or long outputs fill the end of the log
        for o in tail(path, size):
            usage = (o.get("message") or {}).get("usage") if isinstance(o.get("message"), dict) else None
            if o.get("type") == "assistant" and usage:
                return sum(usage.get(k) or 0 for k in (
                    "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"))
    return None


def title(path):
    for o in tail(path):
        if o.get("type") in ("custom-title", "ai-title"):
            return o.get("customTitle") or o.get("aiTitle")
    return None


def helpers(folder):
    out = []
    for meta in glob.glob(os.path.join(glob.escape(folder), "subagents", "*.meta.json")):
        log = meta[:-len(".meta.json")] + ".jsonl"
        info = load(meta, {})
        try:
            fresh = time.time() - os.path.getmtime(log) < 900
        except OSError:
            continue
        if fresh and not info.get("finished"):
            out.append({"id": os.path.basename(log)[:-6], "name": info.get("description") or info.get("agentType") or "Helper",
                        "tokens": tokens(log)})
    return sorted(out, key=lambda h: h["id"])


def seconds(etime):
    """ps elapsed time, [[dd-]hh:]mm:ss, as seconds."""
    days, _, rest = etime.rpartition("-")
    total = 0
    for part in rest.split(":"):
        total = total * 60 + int(part)
    return total + int(days or 0) * 86400


def background(pid):
    """How many commands a finished session left running, and for how long. Never the commands themselves."""
    try:
        rows = subprocess.run(["ps", "-axo", "ppid=,etime=,command="], capture_output=True, text=True,
                              errors="replace", timeout=5).stdout.splitlines()
        ages = [seconds(r[1]) for r in (row.split(None, 2) for row in rows)
                if len(r) == 3 and r[0] == str(pid) and "shell-snapshots" in r[2]]
    except (OSError, ValueError, subprocess.SubprocessError):
        ages = []
    return {"count": len(ages), "seconds": max(ages, default=None)}


STATUS = {"busy": "working", "working": "working", "waiting": "needs", "blocked": "needs",
          "idle": "idle", "shell": "background", "done": "done", "failed": "failed", "stopped": "stopped"}


def snapshot():
    run = subprocess.run([claude_bin(), "agents", "--json"], capture_output=True, text=True, timeout=20,
                         cwd=os.path.expanduser("~"), stdin=subprocess.DEVNULL)
    if run.returncode:
        raise RuntimeError((run.stderr or "claude agents failed").strip()[:200])
    live = load(os.path.join(STORE, "sessions.json"), {})
    out = []
    for s in json.loads(run.stdout):
        sid = s.get("sessionId") or s.get("id") or str(s.get("pid"))
        raw = s.get("state") if s.get("state") in ("blocked", "failed", "stopped") else s.get("status") or s.get("state")
        # `claude agents` says "busy" when only a background command is left running. The session file knows better.
        own = load(os.path.join(CONFIG, "sessions", f"{s.get('pid')}.json"), {})
        own = own if own.get("sessionId") == sid else {}
        if raw == "busy" and own.get("status") == "shell":
            raw = "shell"
        logs = glob.glob(os.path.join(glob.escape(CONFIG), "projects", "*", glob.escape(sid) + ".jsonl"))
        seen = live.get(sid, {})
        used = tokens(logs[0]) if logs else None
        size = seen.get("size")
        out.append({
            "id": sid, "cwd": s.get("cwd"), "tty": tty(s.get("pid")) if sys.platform == "darwin" else None, "name": seen.get("name") or (title(logs[0]) if logs else None) or s.get("name") or os.path.basename(s.get("cwd") or "") or "Claude",
            "folder": os.path.basename(s.get("cwd") or ""), "status": STATUS.get(raw, "idle"),
            "background": background(s.get("pid")) if raw == "shell" else None,
            "waitingFor": s.get("waitingFor") if s.get("waitingFor") in ("permission prompt", "input needed") else None,
            "since": own.get("statusUpdatedAt"), "startedAt": s.get("startedAt"), "tokens": used,
            "context": size or DEFAULT_CONTEXT, "contextKnown": bool(size),
            "helpers": helpers(logs[0][:-len(".jsonl")]) if logs else []})
    try:
        out += codex()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        pass  # Codex's log isn't a stable format, and the Claude wheels should keep going without it
    return sorted(out, key=lambda a: a["startedAt"] or 0) + grokbot()


# ---- Grok Bot: its bots run in the cloud, so all we can see is whether the app's Dock badge is lit -----

GROKBOT = "com.anysphere.sand"


def grokbot():
    if sys.platform != "darwin":
        return []
    try:
        said = subprocess.run(["lsappinfo", "info", "-only", "StatusLabel", GROKBOT], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    if "StatusLabel" not in said:
        return []  # the app isn't open
    badge = said.split('"label"="', 1)[1].split('"')[0] if '"label"="' in said else ""
    return [{"id": "grokbot", "app": "grokbot", "cwd": None, "tty": None, "name": "Grok Bot", "folder": "",
             "status": "unread" if badge else "quiet", "background": None, "waitingFor": None, "since": None, "startedAt": None,
             "tokens": None, "context": DEFAULT_CONTEXT, "contextKnown": False, "helpers": []}]


def apps():
    """Where a job can go."""
    out = [{"id": "claude", "name": "Claude Code"}]
    if DEMO or shutil.which("codex"):
        out.append({"id": "codex", "name": "Codex"})
    if DEMO or any(os.path.isdir(os.path.expanduser(p)) for p in ("/Applications/Grok Bot.app", "~/Applications/Grok Bot.app")):
        out.append({"id": "grokbot", "name": "Grok Bot"})
    return out


# ---- Codex sessions: a running Codex keeps its session log open, so that's how we find it -----

FLAGS = {}  # session id: when Codex last asked for approval, from its PermissionRequest hook


def open_files(pids):
    """{pid: (working folder, [session logs])}"""
    out = {p: (None, []) for p in pids}
    if os.path.isdir("/proc/self/fd"):
        for p in pids:
            names = [os.path.realpath(f) for f in glob.glob(f"/proc/{p}/fd/*")]
            out[p] = (os.path.realpath(f"/proc/{p}/cwd"), names)
    else:
        run = subprocess.run(["lsof", "-a", "-p", ",".join(pids), "-Fpfn"], capture_output=True, text=True, errors="replace", timeout=15)
        pid = fd = None
        for line in run.stdout.splitlines():
            if line[0] == "p":
                pid = line[1:]
            elif line[0] == "f":
                fd = line[1:]
            elif line[0] == "n" and pid in out:
                if fd == "cwd":
                    out[pid] = (line[1:], out[pid][1])
                else:
                    out[pid][1].append(line[1:])
    return {p: (cwd, sorted({n for n in names if os.path.basename(n).startswith("rollout-") and n.endswith(".jsonl")}))
            for p, (cwd, names) in out.items()}


def stamp(o):
    return datetime.datetime.fromisoformat(o["timestamp"].replace("Z", "+00:00")).timestamp()


def codex_log(path):
    """Status, tokens and context size from the end of a Codex log. Never the messages."""
    got = {"status": None, "since": None, "tokens": None, "context": None, "output": 0}
    for size in (400_000, 8_000_000):
        for o in tail(path, size):
            body = o.get("payload") if isinstance(o.get("payload"), dict) else {}
            kind = body.get("type") or ""
            if kind.endswith("_output"):
                got["output"] = max(got["output"], stamp(o))
            if kind == "token_count" and body.get("info") and got["tokens"] is None:
                got["tokens"] = (body["info"].get("last_token_usage") or {}).get("total_tokens")
                got["context"] = body["info"].get("model_context_window")
            if kind in ("task_started", "task_complete", "turn_aborted") and not got["status"]:
                got.update(status="working" if kind == "task_started" else "idle", since=stamp(o) * 1000)
            if got["status"] and got["tokens"] is not None:
                return got
        if got["status"]:
            break
    return got


def codex():
    rows = subprocess.run(["ps", "-axo", "pid=,tty=,comm="], capture_output=True, text=True, errors="replace", timeout=5).stdout.splitlines()
    pids = [r[0] for r in (row.split(None, 2) for row in rows)
            if len(r) == 3 and os.path.basename(r[2].strip()) == "codex" and not r[1].startswith("?")]
    if not pids:
        return []
    out = []
    for pid, (cwd, logs) in open_files(pids).items():
        mine, others = None, []
        for log in sorted(logs, key=os.path.getmtime):
            with open(log, encoding="utf-8") as f:
                meta = json.loads(f.readline())["payload"]
            if isinstance(meta.get("source"), str):
                mine = (log, meta)
            elif time.time() - os.path.getmtime(log) < 900:
                others.append((log, meta))
        got = codex_log(mine[0]) if mine else {"status": None, "since": None, "tokens": None, "context": None, "output": 0}
        sid = mine[1]["id"] if mine else "codex-" + pid
        cwd = (mine and mine[1].get("cwd")) or cwd or ""
        # Approved commands clear the flag once their output arrives.
        asked = got["status"] == "working" and FLAGS.get(sid, 0) > max(got["output"], got["since"] / 1000)
        out.append({
            "id": sid, "app": "codex", "cwd": cwd, "tty": tty(pid) if sys.platform == "darwin" else None,
            "name": os.path.basename(cwd) or "Codex",  # Codex's own title is your first message, so it stays off the page
            "folder": os.path.basename(cwd),
            "status": "needs" if asked else got["status"] or "idle", "background": None,
            "waitingFor": "permission prompt" if asked else None, "since": got["since"],
            "startedAt": stamp(mine[1]) * 1000 if mine else time.time() * 1000, "tokens": got["tokens"],
            "context": got["context"] or 272_000, "contextKnown": bool(got["context"]),
            "helpers": [{"id": m["id"], "name": m.get("agent_nickname") or "Helper", "tokens": codex_log(l)["tokens"]} for l, m in others]})
    return out


def codex_hook():
    """Codex waits for this before it shows its own prompt, so tell the page and get out of the way."""
    d = json.load(sys.stdin)
    with open(TOKEN, encoding="utf-8") as f:
        key = json.load(f)
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=1)
    c.request("POST", "/flag", json.dumps({"session": d["session_id"]}), {"Content-Type": "application/json", "X-Wheels": key})
    c.getresponse().read()


# ---- a Mac alert when a wheel turns red ------------------------------------------

STUCK, LOOKED = {}, {"at": 0}
ALERT = """on run argv
display notification (item 2 of argv) with title (item 1 of argv) sound name "Glass"
end run"""


def alerts_on():
    return load(PREFS, {}).get("alerts", True)


def alert(agents):
    """Once per stop, after it has waited a few seconds, and not while you're looking at the page."""
    t = time.time()
    now = {(a["id"], (a.get("ask") or {}).get("key")): a for a in agents if a["status"] in ("needs", "failed")}
    for k in [k for k in STUCK if k not in now]:
        del STUCK[k]
    for k, a in now.items():
        first = STUCK.setdefault(k, {"at": t, "done": False})
        if first["done"] or t - first["at"] < 8:
            continue
        first["done"] = True
        if alerts_on() and t - LOOKED["at"] > 10:
            what = "Stopped with an error" if a["status"] == "failed" else {
                "permission prompt": "Needs your OK", "input needed": "Has a question for you"}.get(a["waitingFor"], "Needs you")
            cmd = ["osascript", "-e", ALERT, a["name"], what] if sys.platform == "darwin" else ["notify-send", a["name"], what]
            try:
                subprocess.run(cmd, capture_output=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass


def set_alerts(d):
    save(PREFS, dict(load(PREFS, {}), alerts=d.get("on") is True))


# ---- phones: each one has to be paired with a code shown on this computer ---------------

DEVICES = os.path.join(STORE, "devices.json")
CODE = {"code": None, "until": 0, "tries": 0}
PAIR_LOCK = threading.Lock()


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def new_code(d):
    with PAIR_LOCK:
        CODE.update(code=f"{secrets.randbelow(10**8):08d}", until=time.time() + 300, tries=0)
    where = None
    found = shutil.which("tailscale") or "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    try:
        run = subprocess.run([found, "status", "--json"], capture_output=True, text=True, timeout=10)
        where = json.loads(run.stdout)["Self"]["DNSName"].rstrip(".")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass
    if not where:
        return "Install Tailscale on this computer and your phone first, then try again."
    return f"Code: {CODE['code'][:4]} {CODE['code'][4:]}. On your phone, open https://{where} and type it in. It works once, for 5 minutes. If the address doesn't open, run: tailscale serve --bg {PORT}"


def pair(code):
    """A key for the phone to keep, or None. Five wrong tries cancel the code."""
    with PAIR_LOCK:
        if not CODE["code"] or time.time() > CODE["until"]:
            return None
        if not hmac.compare_digest("".join(c for c in str(code) if c in "0123456789").encode(), CODE["code"].encode()):
            CODE["tries"] += 1
            if CODE["tries"] >= 5:
                CODE["code"] = None
            return None
        CODE["code"] = None
        key = secrets.token_urlsafe(32)
        save(DEVICES, load(DEVICES, []) + [{"key": digest(key), "at": time.time()}])
        return key


def forget(d):
    with PAIR_LOCK:
        CODE["code"] = None
        save(DEVICES, [])


STATE = {"agents": [], "error": None, "at": 0}


# ---- answering a stuck session, through Claude Code's PermissionRequest hook --------
# Claude Code runs `wheels.py hook` when it asks you something, and shows its own prompt as usual.
# The hook offers the question to the page once a second. Whichever is answered first wins.

TOKEN = os.path.join(STORE, "token")   # lets the hook, and nothing else, hand questions to the page
PAGE_KEY = secrets.token_hex(16)       # lets our own page, and no other website, send answers
ASKS, LOCK = {}, threading.Lock()
LONGEST = 4000


def describe(tool, given):
    """The part of a request that you need to see to answer it."""
    if tool == "AskUserQuestion":
        return {"kind": "question", "questions": [
            {"question": q["question"], "multi": bool(q.get("multiSelect")),
             "options": [{"label": o["label"], "description": o.get("description") or ""} for o in q.get("options") or []]}
            for q in given["questions"]]}
    detail = given.get("command") or given.get("file_path") or given.get("url")
    if not detail or tool in ("Edit", "Write", "NotebookEdit") or len(given) > 3:
        detail = json.dumps(given, indent=1, ensure_ascii=False)
    if tool == "Bash" and given.get("command"):
        detail = given["command"]
    return {"kind": "permission", "tool": tool, "detail": detail[:LONGEST], "cut": len(detail) > LONGEST}


def offer(d):
    """The hook checks in: remember what it asks, and hand over the answer if there is one."""
    with LOCK:
        for key in [k for k, a in ASKS.items() if time.time() - a["seen"] > 5]:
            del ASKS[key]
        ask = ASKS.setdefault(d["key"], {"since": time.time(), "session": d["session"], "show": d["show"], "answer": None})
        ask["seen"] = time.time()
        if ask["answer"]:
            del ASKS[d["key"]]
        return {"answer": ask["answer"]}


def answer(d):
    with LOCK:
        ask = ASKS.get(d.get("key"))
        if not ask or time.time() - ask["seen"] > 5:
            return "That was already answered."
        if ask["show"]["kind"] == "question":
            given = d.get("answers")
            wanted = {q["question"] for q in ask["show"]["questions"]}
            if not isinstance(given, dict) or set(given) != wanted or not all(isinstance(v, str) and v.strip() for v in given.values()):
                return "That answer isn't complete."
            ask["answer"] = {"answers": given}
        elif d.get("allow") is True and not ask["show"]["cut"]:
            ask["answer"] = {"allow": True}
        elif d.get("allow") is False:
            ask["answer"] = {"allow": False}
        else:
            return "That can't be allowed from here. Open the chat."


def with_asks(agents):
    with LOCK:
        live = sorted(((k, a) for k, a in ASKS.items() if time.time() - a["seen"] < 5 and not a["answer"]), key=lambda x: x[1]["since"])
    out = []
    for agent in agents:
        ask = next(({"key": k, **a["show"]} for k, a in live if a["session"] == agent["id"]), None)
        if ask:
            agent = dict(agent, status="needs", ask=ask, waitingFor="input needed" if ask["kind"] == "question" else "permission prompt")
        out.append(agent)
    return out


def session_status(sid):
    for path in glob.glob(os.path.join(glob.escape(CONFIG), "sessions", "*.json")):
        d = load(path, {})
        if d.get("sessionId") == sid:
            return d.get("status")
    return None


def hook():
    """Any failure here means no output, and Claude Code's own prompt carries on as normal."""
    d = json.load(sys.stdin)
    sid, tool, given = d["session_id"], d["tool_name"], d["tool_input"]
    if tool == "ExitPlanMode" or session_status(sid) is None:  # plans are too long to approve here; scripts have nobody to ask
        return
    ask = {"key": uuid.uuid4().hex, "session": sid, "show": describe(tool, given)}
    waiting = time.time() + 5  # Claude Code takes a moment to mark the session as waiting
    while os.getppid() != 1:
        if session_status(sid) == "waiting":
            waiting = time.time() + 2
        elif time.time() > waiting:
            return  # answered in the terminal
        got = None
        try:
            with open(TOKEN, encoding="utf-8") as f:
                key = json.load(f)
            c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=3)
            c.request("POST", "/ask", json.dumps(ask), {"Content-Type": "application/json", "X-Wheels": key})
            res = c.getresponse()
            if res.status == 200:
                got = json.loads(res.read())["answer"]
            c.close()
        except (OSError, ValueError, http.client.HTTPException):
            pass  # the page isn't running right now
        if got:
            if "answers" in got:
                decision = {"behavior": "allow", "updatedInput": dict(given, answers=got["answers"])}
            elif got["allow"]:
                decision = {"behavior": "allow"}
            else:
                decision = {"behavior": "deny", "message": "The user said no to this, from their Agent wheels page."}
            return print(json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}))
        time.sleep(1)


OPEN_TAB = """on run argv
tell application "Terminal"
repeat with w in windows
repeat with t in tabs of w
if tty of t is item 1 of argv then
set selected of t to true
set index of w to 1
activate
return "ok"
end if
end repeat
end repeat
end tell
return "missing"
end run"""


def tty(pid):
    try:
        t = subprocess.run(["ps", "-o", "tty=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None
    return "/dev/" + t if t and not t.startswith("?") else None


def open_chat(sid):
    if sid == "grokbot":
        return None if subprocess.run(["open", "-b", GROKBOT], capture_output=True, timeout=30).returncode == 0 else "Couldn't open Grok Bot."
    where = next((a.get("tty") for a in STATE["agents"] if a["id"] == sid), None)
    if not where:
        return "That chat isn't in a Terminal tab."
    try:
        run = subprocess.run(["osascript", "-e", OPEN_TAB, where], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return "Couldn't reach Terminal."
    if run.returncode:
        return "macOS didn't allow it. Check System Settings, Privacy & Security, Automation."
    return None if run.stdout.strip() == "ok" else "Couldn't find its tab. It may be in another terminal app."


# ---- up next: your own list of jobs, each started in a new Terminal window ----------

JOBS = os.path.join(STORE, "jobs.json")
JOBS_LOCK = threading.Lock()
RECENT = {"at": 0, "paths": []}
START = """on run argv
tell application "Terminal" to do script (item 1 of argv)
end run"""


def place_id(path):
    return hashlib.sha256(path.encode()).hexdigest()[:12]


def place_name(path):
    return "Home folder" if path == os.path.expanduser("~") else os.path.basename(path) or path


def opened_in(log):
    """The folder a session was opened in. It may have moved into others since."""
    try:
        with open(log, encoding="utf-8", errors="replace") as f:
            for _, line in zip(range(50), f):
                try:
                    cwd = json.loads(line).get("cwd")
                except (ValueError, AttributeError):
                    continue
                if cwd:
                    return cwd
    except OSError:
        pass
    return None


def places():
    """Folders you've used Claude Code in, open sessions first, then the most recent."""
    if DEMO:
        return ["/demo/shop", "/demo/social", "/demo/fitness", "/demo/travel"]
    if time.time() - RECENT["at"] > 60:
        found = []
        for d in sorted(glob.glob(os.path.join(glob.escape(CONFIG), "projects", "*")), key=os.path.getmtime, reverse=True)[:30]:
            logs = sorted(glob.glob(os.path.join(glob.escape(d), "*.jsonl")), key=os.path.getmtime)
            cwd = opened_in(logs[-1]) if logs else None
            if cwd and not cwd.startswith(("/tmp/", "/private/", "/var/")):
                found.append(cwd)
        RECENT.update(at=time.time(), paths=found)
    live = [a["cwd"] for a in STATE["agents"] if a.get("cwd")]
    return [p for p in dict.fromkeys(live + RECENT["paths"]) if os.path.isdir(p)][:15]


def jobs():
    return DEMO_JOBS if DEMO else load(JOBS, [])


def keep(rows):
    if DEMO:
        DEMO_JOBS[:] = rows
    else:
        save(JOBS, rows)


def add_job(d):
    # Control characters become spaces, so a job is always one plain line.
    text = " ".join("".join(c if c.isprintable() else " " for c in d["text"]).split())
    app = d.get("app") or "claude"
    path = None if app == "grokbot" else next((p for p in places() if place_id(p) == d.get("place")), None)
    if not text or len(text) > LONGEST:
        return "Write the job in one line." if not text else "That job is too long."
    if app not in [a["id"] for a in apps()]:
        return "That app isn't on this computer."
    if app == "grokbot" and len(text) > 1000:
        return "Grok Bot takes up to 1,000 characters."
    if not path and app != "grokbot":
        return "Pick a folder for it."
    with JOBS_LOCK:
        keep(jobs() + [{"id": uuid.uuid4().hex, "text": text, "path": path, "app": app}])


def drop_job(d):
    with JOBS_LOCK:
        keep([j for j in jobs() if j["id"] != d.get("id")])


def start_job(d):
    with JOBS_LOCK:
        rows = jobs()
        job = next((j for j in rows if j["id"] == d.get("id")), None)
        if not job:
            return "That job has already started."
        if DEMO:
            DEMO_STARTED.append(dict(job, at=time.time()))
        elif sys.platform != "darwin":
            return "Starting jobs only works on a Mac for now."
        elif job.get("app") == "grokbot":
            # Grok Bot's own link. It fills in the message box and leaves sending to you.
            link = "grokbot://app/v1/prompt?text=" + urllib.parse.quote(job["text"], safe="")
            if subprocess.run(["open", link], capture_output=True, timeout=30).returncode:
                return "Couldn't open Grok Bot."
        elif not os.path.isdir(job["path"]):
            return "That folder isn't there any more."
        else:
            # The new window runs `wheels.py job <id>`, so the job's text never passes through a shell.
            ready = os.path.join(STORE, "started", job["id"] + ".json")
            save(ready, job)
            env = "".join(f"{k}={shlex.quote(os.environ[k])} " for k in ("WHEELS_HOME", "WHEELS_CLAUDE", "CLAUDE_CONFIG_DIR") if os.environ.get(k))
            try:
                run = subprocess.run(["osascript", "-e", START, env + our_line("job " + job["id"])], capture_output=True, text=True, timeout=60)
                problem = "macOS didn't allow it. Check System Settings, Privacy & Security, Automation." if run.returncode else None
            except (OSError, subprocess.SubprocessError):
                problem = "Couldn't reach Terminal."
            if problem:
                os.unlink(ready)
                return problem
        keep([j for j in rows if j["id"] != job["id"]])


def run_job(jid):
    """Runs in the new Terminal window: becomes an ordinary Claude Code or Codex session with the job as its first message."""
    path = os.path.join(STORE, "started", os.path.basename(jid) + ".json")
    job = load(path)
    if not job:
        sys.exit("That job has already started.")
    os.unlink(path)
    os.chdir(job["path"])
    text = job["text"]
    codex_bin = shutil.which("codex") if job.get("app") == "codex" else None
    if job.get("app") == "codex" and not codex_bin:
        sys.exit("Can't find the codex command. The job was: " + text)
    os.execv(codex_bin or claude_bin(), ["codex" if codex_bin else "claude", " " + text if text.startswith("-") else text])  # a leading dash would be read as an option


def poll():
    while True:
        try:
            STATE.update(agents=snapshot(), error=None, at=time.time())
            alert(with_asks(STATE["agents"]))
        except Exception as e:  # keep serving, and say what broke
            STATE["error"] = str(e)[:200]
        time.sleep(3)


# ---- demo, with made-up sessions ----------------------------------------------

DEMO = False
DEMO_ASKS = {
    "gym": describe("AskUserQuestion", {"questions": [{"question": "How many days a week can you actually train?", "options": [
        {"label": "Three days", "description": "Full body each time"},
        {"label": "Four days", "description": "Upper and lower split"},
        {"label": "It changes", "description": "Make the plan flexible"}]}]}),
    "shop": describe("Bash", {"command": "npm run test:checkout"}),
}


DEMO_JOBS = [{"id": "d1", "text": "Reply to comments", "path": "/demo/social"}, {"id": "d2", "text": "Plan a week of meals", "path": "/demo/fitness"},
             {"id": "d3", "text": "Find three cheap places for lunch", "path": "/demo/travel"}]
DEMO_STARTED = []


def demo():
    """Two sessions get stuck, wait for you, work for a while, finish, then get stuck again."""
    start = time.time()
    free = {sid: 0.0 for sid in DEMO_ASKS}  # when each one last got its answer
    while True:
        t = time.time()

        def agent(sid, name, folder, status, tokens, helpers=(), **more):
            busy = (t - start) * 40 if status == "working" else 0
            return {"id": sid, "cwd": "/demo/" + folder, "tty": None, "name": name, "folder": folder, "status": status, "background": None, "waitingFor": None,
                    "since": (t - 480) * 1000, "startedAt": 1, "tokens": int(tokens + busy), "context": 200_000, "contextKnown": True,
                    "helpers": [{"id": f"{sid}-{i}", "name": n, "tokens": 20_000 + 17_000 * i} for i, n in enumerate(helpers)], **more}

        def state(sid):
            return "working" if t - free[sid] < 25 else "idle" if t - free[sid] < 35 else "needs"

        for sid, show in DEMO_ASKS.items():
            if state(sid) == "needs" and offer({"key": "demo-" + sid, "session": sid, "show": show})["answer"]:
                free[sid] = time.time()
        STATE.update(error=None, at=t, agents=[
            agent("shop", "Checkout rebuild", "shop", state("shop"), 122_000, ("Cart page", "Database", "Tests")),
            agent("posts", "Next week's posts", "social", "working", 61_000, ("Trends", "Captions")),
            agent("gym", "Gym routine", "fitness", state("gym"), 18_000),
            agent("trip", "Weekend in Lisbon", "travel", "background", 44_000, background={"count": 1, "seconds": 5400})] + [
            agent(j["id"], j["text"], j["path"][6:], "working" if t - j["at"] < 40 else "idle", 9_000) for j in DEMO_STARTED if t - j["at"] < 90])
        time.sleep(1)


# ---- plan usage, through Claude Code's status line ---------------------------

def statusline():
    d = json.load(sys.stdin)
    ctx = d.get("context_window") or {}
    limits = {k: v for k, v in (d.get("rate_limits") or {}).items() if k in ("five_hour", "seven_day") and v}
    if limits:
        path = os.path.join(STORE, "usage.json")
        save(path, dict(load(path, {}), at=time.time(), **limits))
    path = os.path.join(STORE, "sessions.json")
    seen = {k: v for k, v in load(path, {}).items() if time.time() - v.get("at", 0) < 7 * 86400}
    seen[d.get("session_id", "")] = {"name": d.get("session_name"), "size": ctx.get("context_window_size"), "at": time.time()}
    save(path, seen)
    bits = [f"{label} {100 - limits[k]['used_percentage']:.0f}% left"
            for k, label in (("five_hour", "5h"), ("seven_day", "week")) if k in limits]
    print(" · ".join(bits))


def our_line(what):
    return f"{shlex.quote(sys.executable)} {shlex.quote(os.path.abspath(__file__))} {what}"


def is_ours(command, what):
    return "wheels.py" in (command or "") and command.endswith(" " + what)


def setup(remove=False):
    cfg = load(SETTINGS)
    if cfg is None:
        if os.path.exists(SETTINGS):
            sys.exit(f"{SETTINGS} isn't valid JSON, so I've left it alone.")
        cfg = {}
    line = cfg.get("statusLine")
    ours = is_ours((line or {}).get("command"), "statusline")
    if remove:
        if ours:
            del cfg["statusLine"]
    else:
        if ours or not line:
            cfg["statusLine"] = {"type": "command", "command": our_line("statusline")}
        else:
            print("You already have a status line, so I've left it alone. Usage bars will stay empty.")
    wire(cfg, "hook", 43200, remove)
    write_settings(SETTINGS, cfg)
    codex_hooks = os.path.join(CODEX, "hooks.json")
    if os.path.isdir(CODEX) and (os.path.exists(codex_hooks) or not remove):
        cfg = load(codex_hooks)
        if cfg is None and os.path.exists(codex_hooks):
            print(f"{codex_hooks} isn't valid JSON, so I've left it alone.")
        else:
            cfg = cfg or {}
            wire(cfg, "codex-hook", 5, remove)
            write_settings(codex_hooks, cfg)
            if not remove:
                print("Codex: the next time you open it, it will ask you to review the new hook. Its wheel turns red for approvals once you trust it.")
    print("Removed." if remove else "Done. Usage appears after Claude's next reply, and stuck sessions can be answered from the page.")


def wire(cfg, what, timeout, remove):
    """Add our PermissionRequest hook, or take it out, leaving everyone else's alone."""
    hooks = cfg.get("hooks") or {}
    asks = [dict(g, hooks=[h for h in g.get("hooks", []) if not is_ours(h.get("command"), what)]) for g in hooks.get("PermissionRequest", [])]
    asks = [g for g in asks if g["hooks"]]
    if not remove:
        asks.append({"hooks": [{"type": "command", "command": our_line(what), "timeout": timeout}]})
    hooks.pop("PermissionRequest", None)
    if asks:
        hooks["PermissionRequest"] = asks
    cfg.pop("hooks", None)
    if hooks:
        cfg["hooks"] = hooks


def write_settings(path, cfg):
    target = os.path.realpath(path)
    mode = 0o600
    if os.path.exists(target):
        mode = os.stat(target).st_mode & 0o777
        shutil.copy2(target, target + ".before-wheels")
    save(target, cfg, mode)


# ---- web page ----------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def host(self):
        return (self.headers.get("Host") or "").rsplit(":", 1)[0].lower()

    def local(self):
        # A proxy such as Tailscale also connects from this computer, and its visitors choose the Host. It marks what it forwards.
        passed_on = any(k.lower().startswith(("x-forwarded-", "tailscale-")) or k.lower() == "forwarded" for k in self.headers.keys())
        return self.host() in ("localhost", "127.0.0.1") and not passed_on

    def paired(self):
        cookies = dict(c.strip().split("=", 1) for c in (self.headers.get("Cookie") or "").split(";") if "=" in c)
        key = digest(cookies.get("wheels", ""))
        return any(hmac.compare_digest(d["key"], key) for d in load(DEVICES, []))

    def allowed(self):
        # Only answer to this computer's own names, so other websites can't read it through your browser.
        if self.local():
            return True
        if self.host().endswith(".ts.net"):
            if self.paired():
                return True
            if self.command == "GET" and self.path == "/":
                self.reply(200, "text/html; charset=utf-8", PAIR.encode())
                return False
        self.reply(403, "text/plain", b"Not allowed")
        return False

    def do_GET(self):
        if not self.allowed():
            return
        if self.path == "/":
            return self.reply(200, "text/html; charset=utf-8", PAGE.replace("__PAGE_KEY__", PAGE_KEY).encode())
        if self.path.split("?")[0] == "/state":
            if self.path.endswith("?looking"):
                LOOKED["at"] = time.time()
            here = self.local()  # opening a Terminal tab only helps on this computer
            agents = [dict({k: v for k, v in a.items() if k not in ("tty", "cwd")}, place=place_id(a["cwd"]) if a.get("cwd") else None,
                           canOpen=bool(here and (a.get("tty") or a.get("app") == "grokbot"))) for a in with_asks(STATE["agents"])]
            body = dict(STATE, agents=agents, now=time.time(), demo=DEMO, canStart=here, alerts=alerts_on(), phones=len(load(DEVICES, [])),
                        jobs=[{"id": j["id"], "text": j["text"], "app": j.get("app") or "claude",
                               "place": place_id(j["path"]) if j["path"] else None, "folder": place_name(j["path"]) if j["path"] else ""} for j in jobs()],
                        apps=apps() if here else [],
                        places=[{"id": place_id(p), "name": place_name(p)} for p in places()] if here else [], usage=load(os.path.join(STORE, "usage.json")))
            if DEMO:
                body["usage"] = {"at": time.time(), "five_hour": {"used_percentage": 38, "resets_at": time.time() + 7800},
                                 "seven_day": {"used_percentage": 41, "resets_at": time.time() + 260_000}}
            return self.reply(200, "application/json", json.dumps(body).encode())
        self.reply(404, "text/plain", b"Not found")

    def do_POST(self):
        pairing = self.path == "/pair" and self.host().endswith(".ts.net")
        if not pairing and not self.allowed():
            return
        key = (self.headers.get("X-Wheels") or "").encode()
        origin = self.headers.get("Origin")
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 < size < 200_000:
                raise ValueError
            body = json.loads(self.rfile.read(size))
            if self.path == "/ask" and not origin and hmac.compare_digest(key, load(TOKEN, "").encode() or b"-"):
                return self.reply(200, "application/json", json.dumps(offer(body)).encode())
            if self.path == "/flag" and not origin and hmac.compare_digest(key, load(TOKEN, "").encode() or b"-"):
                FLAGS[str(body["session"])] = time.time()
                return self.reply(200, "application/json", b"{}")
            same = (origin or "").split("://")[-1].lower() == (self.headers.get("Host") or "").lower()
            if pairing and same:
                got = pair(body.get("code"))
                if got:
                    return self.reply(200, "application/json", b"{}", f"wheels={got}; Path=/; Max-Age=7776000; HttpOnly; Secure; SameSite=Strict")
                return self.reply(403, "text/plain", b"Wrong code")
            local = {"/alerts": set_alerts, "/code": new_code, "/forget": forget, "/open": lambda d: open_chat(d.get("id")), "/job": add_job, "/start": start_job, "/drop": drop_job}
            if (self.path == "/answer" or self.path in local) and same and hmac.compare_digest(key, PAGE_KEY.encode()):
                if self.path in local and not self.local():
                    problem = "That only works on the computer itself."
                else:
                    problem = answer(body) if self.path == "/answer" else local[self.path](body)
                return self.reply(200, "application/json", json.dumps({"problem": problem}).encode())
        except (ValueError, KeyError, TypeError, AttributeError):
            return self.reply(400, "text/plain", b"Bad request")
        self.reply(403, "text/plain", b"Not allowed")

    def reply(self, code, kind, body, cookie=None):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


PAIR = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Connect to Agent wheels</title><meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{margin:0;min-height:100dvh;display:grid;place-content:center;gap:12px;padding:24px;background:#0b3431;color:#e4f7f2;font:18px/1.4 "Avenir Next Condensed","Arial Narrow",sans-serif}h1{margin:0;font-size:32px;line-height:1.1}p{margin:0;max-width:22em}form{display:flex;gap:8px}
input{width:9em;height:52px;padding:0 14px;border:2px solid #4f9c90;border-radius:8px;background:none;color:inherit;font:24px ui-monospace,Menlo,monospace}button{height:52px;padding:0 20px;border:0;border-radius:8px;background:#d3201a;color:#fff;font:600 18px "Avenir Next Condensed","Arial Narrow",sans-serif}</style></head><body>
<h1>Connect this phone</h1><p>On your computer, open Agent wheels and choose Connect a phone. Type the code here.</p><form id="f"><input id="c" inputmode="numeric" autocomplete="one-time-code" aria-label="Code" maxlength="9"><button>Connect</button></form><p id="m" role="status"></p>
<script>f.onsubmit=async e=>{e.preventDefault();try{const r=await fetch('/pair',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({code:c.value})});if(r.ok)return location.reload();m.textContent="That code didn't work. After five wrong tries you need a new one."}catch(x){m.textContent="Can't reach your computer."}}</script></body></html>"""

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Agent wheels</title>
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="theme-color" content="#86d3c4" media="(prefers-color-scheme:light)"><meta name="theme-color" content="#0b3431" media="(prefers-color-scheme:dark)">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Condensed:wght@400;500;600;700&display=swap">
<style>
:root{color-scheme:light dark;--bg:light-dark(#86d3c4,#0b3431);--zone:light-dark(#a5e0d4,#12443f);--ink:light-dark(#0c1f1e,#e4f7f2);--hub:light-dark(#0c1f1e,#86d3c4);--rim:light-dark(#fff,#d9f3ec);--chain:light-dark(#2d6a61,#4f9c90);--off:light-dark(#4f9a8d,#3d7d74);--tire:light-dark(#0c1f1e,#031514);--tok:#ffd83d;--red:#d3201a;--card:light-dark(#fff,#062321);--btn:light-dark(#0c1f1e,#e4f7f2);--btnt:light-dark(#fff,#0b3431)}
*{box-sizing:border-box;min-width:0}
body{margin:0;min-height:100dvh;display:flex;flex-direction:column;overflow-x:clip;background:var(--bg);color:var(--ink);font:16px/1.4 "IBM Plex Sans Condensed","Arial Narrow",sans-serif;padding:env(safe-area-inset-top) env(safe-area-inset-right) 0 env(safe-area-inset-left)}
header{display:flex;flex-wrap:wrap;gap:8px 32px;align-items:end;justify-content:space-between;padding:20px max(16px,3vw) 0;position:relative;z-index:1}
h1{margin:0;font-size:clamp(32px,4.4vw,50px);line-height:1.05;letter-spacing:-.01em}header p{margin:4px 0 0}
#side{width:300px;max-width:100%}#set{display:flex;flex-wrap:wrap;gap:0 16px}#set button{padding:0;font-size:15px;background:none;color:var(--ink);text-decoration:underline;text-underline-offset:3px}#hs{margin:0;font-size:15px;user-select:text;overflow-wrap:anywhere}#use{font-size:15px}#use i,.cx i{display:block;height:8px;margin:5px 0 8px;border-radius:4px;background:var(--zone);overflow:hidden}
#use b,.cx b{display:block;height:100%;background:var(--ink)}#use small{font-size:14px}
main{flex:1 0 auto;min-height:440px;position:relative;overflow:clip}
#svg{position:absolute;inset:0;width:100%;height:100%;user-select:none;-webkit-user-select:none}
.w,#you{cursor:pointer;outline:none}.halo{fill:none;stroke:var(--ink);stroke-width:3;opacity:0;transition:opacity .15s}
.w:hover .halo,.w:focus-visible .halo,.w.on .halo,#you:hover .halo{opacity:1}
.zone{fill:var(--zone)}.disc{fill:transparent;transition:fill .4s}.tire{fill:none;stroke:var(--tire);transition:stroke .4s}.tok{fill:none;stroke:var(--tok)}
.rim,.sp{fill:none;stroke:var(--rim);transition:stroke .4s}.hub{fill:var(--hub);transition:fill .4s}.val{stroke:var(--hub);stroke-linecap:round}
.need .disc{fill:var(--red)}.need .rim,.need .sp{stroke:#fff}.need .hub{fill:#fff}.need .st{font-weight:600}
.idle .tire,.idle .rim,.idle .sp,.idle .val{stroke:var(--off)}.idle .hub{fill:var(--off)}
.bg,.bn{display:none}.back .bg,.back .bn{display:block}.bgo{fill:var(--zone)}.bgc{fill:none;stroke:var(--ink);stroke-width:3.5}.bgt{stroke:var(--ink);stroke-width:3.5}.bgr{animation:cog 5s linear infinite}@keyframes cog{to{transform:rotate(360deg)}}
.belt{fill:none;stroke:var(--chain);stroke-width:4;stroke-dasharray:6 4}
text{fill:var(--ink);text-anchor:middle;paint-order:stroke;stroke:var(--zone);stroke-width:7px;stroke-linejoin:round}.nm{font-weight:600}.hp .nm{font-weight:400}#you text{stroke:var(--bg)}
#none{position:absolute;inset:auto 16px 32px;margin:0;text-align:center;font-size:18px}
button{font:600 16px/1.2 "IBM Plex Sans Condensed","Arial Narrow",sans-serif;min-height:44px;padding:0 18px;border:0;border-radius:22px;background:var(--btn);color:var(--btnt);cursor:pointer;transition:transform .12s}
button:hover{transform:translateY(-1px)}button:active{transform:scale(.97)}button:focus-visible{outline:3px solid var(--red);outline-offset:2px}
#card{position:absolute;z-index:3;width:290px;max-width:calc(100% - 24px);background:var(--card);border-radius:12px;padding:16px;box-shadow:0 10px 30px #06232155;visibility:hidden;opacity:0;transition:opacity .12s}
#card.show{visibility:visible;opacity:1}#card{outline:none;max-height:calc(100dvh - 24px);overflow:auto}#card.sheet{position:fixed;left:12px;right:12px;width:auto;max-width:none;touch-action:none}
#card h2{margin:0;padding-right:36px;font-size:21px;line-height:1.15;overflow-wrap:anywhere}#card p{margin:6px 0 12px}#card .s{margin:2px 0 0;font-weight:600}#card .s.need{color:light-dark(#c01c16,#ff8d85)}
#card.wide{width:340px}#act:not(:empty){margin-top:14px}#card h3{margin:0 0 8px;font-size:15px;line-height:1.3;font-weight:600;overflow-wrap:anywhere}
.opts{display:grid;gap:6px}#card .o{background:var(--zone);color:var(--ink);text-align:start;border-radius:8px;padding:10px 12px;font-weight:500;line-height:1.25;overflow-wrap:anywhere}#card .o small{display:block;font-size:14px;font-weight:400;opacity:.85}#card .o:hover,#card .o[aria-pressed=true]{background:var(--btn);color:var(--btnt)}
#act pre{margin:0 0 10px;padding:10px 12px;max-height:180px;overflow:auto;background:var(--zone);border-radius:8px;font:14px/1.4 ui-monospace,Menlo,monospace;white-space:pre-wrap;overflow-wrap:anywhere}
.two{display:grid;grid-template-columns:1fr 1fr;gap:6px}.two button,.own button,.full{border-radius:8px}.full{width:100%;margin-top:8px}.own{display:flex;gap:6px;margin-top:8px}.own input{flex:1;height:44px;padding:0 12px;border:2px solid var(--off);border-radius:8px;background:transparent;color:var(--ink);font:16px "IBM Plex Sans Condensed","Arial Narrow",sans-serif}.own input:focus{outline:0;border-color:var(--ink)}.own button{padding:0 14px}
#card .q{background:none;color:var(--ink);padding:0;margin-top:4px;text-decoration:underline;text-underline-offset:3px}#card #say{margin:10px 0 0;font-weight:600}
#card .cx{margin:0;font-size:15px}.cx i{background:var(--tire);margin-bottom:0}.cx b{background:var(--tok)}
#shut{position:absolute;top:6px;right:6px;width:44px;padding:0;background:none}#shut svg{display:block;width:24px;margin:auto;fill:none;stroke:var(--ink);stroke-width:2.5;stroke-linecap:round}
footer{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:20px 36px;padding:16px max(16px,3vw) calc(20px + env(safe-area-inset-bottom));background:var(--zone);position:relative;z-index:1}
#hold{width:100%;min-height:60px;border-radius:30px;font-size:20px;background:var(--red);color:#fff}#hold:focus-visible{outline-color:var(--ink)}#hold:disabled{background:var(--off);transform:none;cursor:default}
.go p{margin:10px 0 6px}footer small{display:block;font-size:14px}.key{display:inline-block;width:22px;height:22px;vertical-align:-6px;margin-right:6px}
footer h2{margin:0 0 4px;font-size:17px}footer h2 span{font-weight:400}footer ul{list-style:none;margin:0;padding:0}footer li{display:flex;align-items:center;gap:6px;min-height:44px}footer li span{flex:1;line-height:1.2;overflow-wrap:anywhere}
footer li button{padding:0 10px;font-size:15px;background:none;color:var(--ink);text-decoration:underline;text-underline-offset:3px}.no{opacity:.8}
[hidden]{display:none!important}
#add{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr) auto;gap:6px;margin:8px 0}#add input,#add select{height:44px;padding:0 12px;border:2px solid var(--off);border-radius:8px;background:var(--zone);color:var(--ink);font:16px "IBM Plex Sans Condensed","Arial Narrow",sans-serif}#add input{grid-column:1/-1}#add :is(input,select):focus{outline:0;border-color:var(--ink)}#add button{border-radius:8px}#add select[hidden]+button{grid-column:3}#qs button{padding:0;min-height:0;margin-left:8px;background:none;color:var(--ink);text-decoration:underline;text-underline-offset:3px}#qs{margin:8px 0 0;font-weight:600}#q{max-height:176px;overflow:auto}
@media(max-width:960px){footer{grid-template-columns:repeat(2,minmax(0,1fr))}.go{grid-column:1/-1}}
@media(max-width:640px){footer{grid-template-columns:minmax(0,1fr)}}
@media(prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
</style></head><body>
<header><div><h1 id="sum">Agent wheels</h1><p id="sub" role="status">Connecting&hellip;</p></div><div id="side"><div id="use"></div><div id="set" hidden><button id="al"></button><button id="ph">Connect a phone</button><button id="fg" hidden>Disconnect phones</button></div><p id="hs" role="status" hidden></p></div></header>
<main id="stage"><svg id="svg" aria-label="Your sessions, drawn as wheels driven by your pedals"></svg><p id="none" hidden>No Claude Code or Codex sessions are open on this computer. Start one and its wheel appears here.</p>
<div id="card" tabindex="-1" role="dialog" aria-label="Wheel details"><button id="shut" aria-label="Close"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6L18 18M18 6L6 18"/></svg></button><h2 id="cn"></h2><p class="s" id="cs"></p><p id="cd"></p><div class="cx" id="cx"><span id="ct"></span><i><b id="cb"></b></i></div><div id="act"></div><p id="say" role="status" hidden></p></div></main>
<footer><div class="go"><button id="hold" disabled>Pedal</button><p id="nx"></p><small><svg class="key" viewBox="0 0 24 24" aria-hidden="true"><circle class="tire" cx="12" cy="12" r="9" stroke-width="6"/><circle class="tok" cx="12" cy="12" r="9" stroke-width="3.6" pathLength="100" stroke-dasharray="60 200" transform="rotate(-90 12 12)"/></svg>Yellow line: how full that agent's memory is.</small></div>
<section><h2>Up next <span id="qn"></span></h2><form id="add" hidden><input id="new" aria-label="Add a job" placeholder="Add a job" autocomplete="off" maxlength="4000"><select id="ap" aria-label="Which agent should do it"></select><select id="who" aria-label="Which folder is it for"></select><button>Add</button></form><ul id="q"></ul><p id="qs" role="status" hidden></p></section>
<section><h2>Finished, check these <span id="on"></span></h2><ul id="o"></ul></section></footer>
<script>
{
const $=i=>document.getElementById(i),svg=$('svg'),stage=$('stage'),card=$('card'),still=matchMedia('(prefers-reduced-motion:reduce)').matches;
// leads = sessions, each with its helpers in .hs. all = every wheel. Wheels keep their object between updates, so they keep turning.
const you={x:0,y:0,a:.6,v:0};let leads=[],all=[],nodes=new Map(),shape=null,tall=false,ready=false,online=false,now=0,turn=0,open=null,pinned=false,timer,listed='',drawn='',pick=null,sent='',queue=[],spots=[],tools=[],tooled='',canStart=false,alerts=true,starting=false,queued='',spotted='';const KEY='__PAGE_KEY__';
const WAIT={'permission prompt':'Needs your OK','input needed':'Question for you'};
const span=s=>{const m=Math.max(1,Math.round(s/60));return m<60?m+'m':m<1440?`${Math.floor(m/60)}h ${m%60}m`:`${Math.floor(m/1440)}d ${Math.floor(m%1440/60)}h`};
const behind=a=>{const n=a.background?.count;return n>1?`${n} commands are`:'A command is'};
const look=a=>a.helper?{k:'go',s:'Helping',d:`Working for ${a.p.name}.`}:{
 working:{k:'go',s:'Working',d:'Busy right now. It will stop when it finishes or needs you.'},
 needs:{k:'need',s:WAIT[a.waitingFor]||'Needs you',d:a.app==='codex'?'Codex stopped to ask your permission. Open the chat to answer it.':a.ask?(a.ask.kind==='question'?'Stopped until you answer. Pick a reply and the wheel turns.':'Stopped until you say yes or no.'):'Stopped until you answer. Reply in that session, or from the Claude app if Remote Control is on.'},
 failed:{k:'need',s:'Failed',d:'It hit an error and stopped. Open that session to see what happened.'},
 done:{k:'idle',s:'Finished',d:'The job is done and ready to check.'},
 unread:{k:'idle',s:'New activity',d:'One of your bots has something new for you. Open the app to see it.'},
 quiet:{k:'idle',s:'Nothing new',d:'Your bots run in the cloud, so this can only show when one of them has something new for you.'},
 stopped:{k:'idle',s:'Stopped',d:'This session was stopped.'},
 background:{k:'idle',s:'Your turn',d:`Finished its last reply. ${behind(a)} still running in the background${a.background?.seconds?', going for '+span(a.background.seconds):''}.`},
 idle:{k:'idle',s:'Your turn',d:'Finished its last reply and has nothing to do until you send something.'}}[a.status];
const fmt=n=>n>=1e6?(n/1e6).toFixed(1).replace('.0','')+'M':Math.round(n/1000)+'k',pct=a=>a.tokens==null?0:Math.min(100,a.tokens/a.context*100);
const cut=(t,n)=>t.length>n?t.slice(0,n-1).trim()+'\u2026':t,put=(e,t)=>{if(e.textContent!==t)e.textContent=t};
const xy=(r,t)=>(r*Math.cos(t)).toFixed(1)+' '+(r*Math.sin(t)).toFixed(1),ring=(n,f)=>Array.from({length:n},(_,i)=>f(i,i*2*Math.PI/n)).join('');

function belt(p,q,id){const d=Math.hypot(q.x-p.x,q.y-p.y),R=p===you?(tall?24:36):p.r*.24,s=q.r*.24,b=Math.asin((R-s)/d),t=Math.atan2(q.y-p.y,q.x-p.x),u=t+Math.PI/2-b,k=t-Math.PI/2+b,P=(c,r,g)=>(c.x+r*Math.cos(g)).toFixed(1)+' '+(c.y+r*Math.sin(g)).toFixed(1);
 return `<path class="belt" data-i="${id}" d="M${P(p,R,k)}L${P(q,s,k)}A${s} ${s} 0 0 1 ${P(q,s,u)}L${P(p,R,u)}"/>`}
function wheel(a,i){const r=a.r,w=Math.max(r*.17,6.5),q=r-w/2;
 return `<g class="w" data-i="${i}" tabindex="0" role="button" transform="translate(${a.x} ${a.y})"><circle class="halo" r="${r+6}"/><circle class="disc" r="${r-w*.5}"/><circle class="tire" r="${q}" stroke-width="${w}"/><g class="rot"><circle class="rim" r="${r-w*1.35}" stroke-width="${w*.45}"/><path class="sp" stroke-width="${r*.028}" d="${ring(14,(j,t)=>`M${xy(r*.16,t+(j%2?.9:-.9))}L${xy(r-w*1.4,t)}`)}"/><path class="val" stroke-width="${r*.12}" d="M${r*.52} 0H${r*.66}"/></g><circle class="tok" r="${q}" stroke-width="${w*.6}" pathLength="100" stroke-dasharray="0 200" transform="rotate(-90)"/><circle class="hub" r="${r*.17}"/><g class="bg" transform="translate(${r*.74} ${r*.74})"><circle class="bgo" r="13"/><g class="bgr"><circle class="bgc" r="7"/>${ring(8,(j,t)=>`<path class="bgt" d="M${xy(6.5,t)}L${xy(10,t)}"/>`)}</g></g><text class="nm"></text><text class="st"></text><text class="bn"></text></g>`}
function crank(){const r=tall?44:66,l=r*1.32;
 return `<g id="you"><circle class="halo" r="${l+18}"/><circle r="${l+14}" fill="transparent"/><g id="cr"><circle r="${r}" fill="var(--red)"/><circle r="${r}" fill="none" stroke="var(--red)" stroke-width="10" stroke-dasharray="${r*2*Math.PI/56}"/>${ring(5,(i,t)=>{const [p,q]=xy(r*.62,t).split(' ');return `<circle cx="${p}" cy="${q}" r="${r*.2}" fill="var(--bg)"/>`})}<path d="M${-l} 0H${l}" stroke="var(--hub)" stroke-width="${r*.2}" stroke-linecap="round"/><circle r="${r*.17}" fill="var(--rim)"/></g>${[1,-1].map(s=>`<g class="ped" data-s="${s*l}"><rect x="${-r*.36}" y="${-r*.11}" width="${r*.72}" height="${r*.22}" rx="4" fill="var(--rim)" stroke="var(--hub)" stroke-width="3"/></g>`).join('')}<text class="nm" id="yn">You</text></g>`}

// Pedal in the middle at 0,0. Wide: sessions sit on an oval that grows until nothing touches. Tall: rows above and below.
function arrange(){
 for(const a of leads){a.r=tall?46:58;a.z=a.hs.length?(tall?142:222):(tall?98:122)}
 const n=leads.length;
 if(tall){const rows=[];for(const a of leads){const l=rows.at(-1);if(!a.hs.length&&n>2&&l?.length===1&&!l[0].hs.length)l.push(a);else rows.push([a])}
  const top=Math.floor(rows.length/2),lay=(list,s)=>{let y=s<0?-84:98;for(const row of list){const z=Math.max(...row.map(a=>a.z));y+=s*z;row.forEach((a,j)=>{a.x=row.length>1?(j?109:-109):0;a.y=y});y+=s*(z+6)}};
  lay(rows.slice(0,top).reverse(),-1);lay(rows.slice(top),1)}
 else for(let s=170;s<3000;s+=10){const from=n===1?0:n>2&&n%2===0?Math.PI*(1+1/n):Math.PI;
  leads.forEach((a,i)=>{const t=from+i*2*Math.PI/n;a.x=s*1.5*Math.cos(t);a.y=s*.85*Math.sin(t)});
  if(leads.every((a,i)=>Math.hypot(a.x,a.y)>a.z+106&&leads.every((b,j)=>j<=i||Math.hypot(a.x-b.x,a.y-b.y)>a.z+b.z+8)))break}
 // Helpers fan out around their session, clear of its label underneath and of the chain to the pedal.
 const off=(t,u)=>Math.abs(Math.atan2(Math.sin(t-u),Math.cos(t-u)));
 for(const a of leads){const m=a.hs.length,back=Math.atan2(-a.y,-a.x),D=tall?100:166,free=Array.from({length:120},(_,i)=>Math.PI/2+i*Math.PI/60).filter(t=>off(t,Math.PI/2)>.85&&off(t,back)>.5);
  a.hs.forEach((h,j)=>{const t=free[Math.floor((j+.5)/m*free.length)];h.r=tall?25:34;h.x=a.x+D*Math.cos(t);h.y=a.y+D*Math.sin(t)})}}

function build(){const w=stage.clientWidth;if(!w)return;tall=w<700;arrange();
 const c=tall?84:112,box=[-c,-c,c,c+8];for(const a of leads){box[0]=Math.min(box[0],a.x-a.z);box[1]=Math.min(box[1],a.y+14-a.z);box[2]=Math.max(box[2],a.x+a.z);box[3]=Math.max(box[3],a.y+14+a.z)}
 const W=box[2]-box[0]+20,H=box[3]-box[1]+20,wide=Math.min(w/(tall?Math.max(W,430):W),1.15);
 stage.style.minHeight='';const least=H*(tall?wide:Math.min(wide,.62));if(least>stage.clientHeight)stage.style.minHeight=Math.ceil(least)+'px';
 const h=stage.clientHeight,k=Math.min(wide,h/H),vw=w/k,vh=h/k;
 svg.setAttribute('viewBox',`${(box[0]+box[2]-vw)/2} ${(box[1]+box[3]-vh)/2} ${vw} ${vh}`);
 svg.innerHTML=leads.map(a=>`<circle class="zone" cx="${a.x}" cy="${a.y+14}" r="${a.z}"/>`).join('')+all.map((a,i)=>belt(a.p||you,a,i)).join('')+all.map(wheel).join('')+crank();
 const f=16/k,g=14/k;
 for(const e of svg.querySelectorAll('.w')){const a=all[e.dataset.i];a.el=e;a.rot=e.querySelector('.rot');
  [['.nm',f,1.15*f],['.st',g,1.15*f+1.2*g],['.bn',g,1.15*f+2.4*g]].forEach(([q,size,dy])=>{const t=e.querySelector(q);t.style.fontSize=(a.helper?g:size)+'px';t.setAttribute('y',a.r+dy)})}
 svg.querySelectorAll('.belt').forEach(b=>all[b.dataset.i].belt=b);
 $('yn').style.fontSize=f*1.1+'px';$('yn').setAttribute('y',(tall?70:100)+f);
 ready=true;paint();if(open){fill();place()}}

function paint(){if(!ready)return;
 for(const a of all){const s=look(a),e=a.el,bn=a.status==='background'?`${a.background?.count||1} in background`:'';
  e.setAttribute('class','w '+s.k+(a.helper?' hp':'')+(bn?' back':'')+(open===a?' on':''));
  put(e.querySelector('.nm'),cut(a.name,a.helper?(tall?10:13):21));put(e.querySelector('.st'),a.helper?'':(a.app==='codex'?'Codex: ':'')+s.s);put(e.querySelector('.bn'),bn);
  e.setAttribute('aria-label',`${a.name}, ${a.app==='codex'?'Codex, ':''}${s.s}${bn?', '+bn:''}`);e.querySelector('.tok').setAttribute('stroke-dasharray',pct(a)+' 200')}
 const n=leads.filter(a=>a.status!=='quiet').length;put($('sum'),n?`${n} session${n>1?'s':''} on the go`:'Nothing running');$('none').hidden=leads.length>0||!online;
 const N=nextUp();put($('hold'),N.l);put($('nx'),N.d);$('hold').disabled=!N.f;lists();jobs()}

// One pedal = the next useful thing: a stuck session first, then the next job, then finished work to check.
// A job waits while a session is busy in its folder, so two agents don't edit the same files. Its Start button skips the wait.
const taken=j=>j.place&&leads.some(a=>a.place===j.place&&(a.status==='working'||a.status==='needs')),ripe=()=>queue.find(j=>!taken(j));
const stuck=()=>leads.filter(a=>look(a).k==='need'),finished=()=>leads.filter(a=>look(a).k==='idle'&&a.status!=='quiet').sort((a,b)=>(b.since||0)-(a.since||0));
function nextUp(){const pick=l=>l[turn%l.length],need=stuck(),fin=finished();
 if(!online)return{l:'Not connected',d:''};
 if(need.length){const a=pick(need);return{l:'Pedal: answer '+cut(a.name,24),d:look(a).s+(a.ask?'. Pick a reply and the wheel turns.':'. Open it to see what it needs.'),f:()=>see(a)}}
 const j=canStart&&ripe();if(starting)return{l:'Starting\u2026',d:'Its wheel appears in a few seconds.'};
 if(j)return{l:'Pedal: start next job',d:`Starts \u201c${cut(j.text,60)}\u201d ${j.app==='grokbot'?'in Grok Bot':`in ${j.folder}`}${j.app==='codex'?' with Codex':''}.`,f:()=>start(j)};
 if(fin.length){const a=pick(fin);return{l:'Pedal: check '+cut(a.name,24),d:a.status==='unread'?'Nothing is stuck. One of your bots has something new.':'Nothing is stuck. This one is waiting for its next message.',f:()=>see(a)}}
 return leads.some(a=>a.status!=='quiet')?{l:'Everyone is busy',d:'Nothing needs you. Go and get a coffee.'}:{l:'Nothing to pedal',d:'Start a Claude session and its wheel appears here.'}}
const note=(t,back)=>{$('qs').hidden=!t;$('qs').replaceChildren(t||'');if(back)$('qs').append(mk('button','Put it back','',back))},label=j=>tools.find(t=>t.id===j.app)?.name||'';
async function start(j){if(starting)return;starting=true;note('');paint();const bad=await post('start',{id:j.id});if(!bad){queue=queue.filter(q=>q!==j);you.v=5}
 if(!bad&&j.app==='grokbot')note("It's in Grok Bot's message box, ready for you to send. If it isn't, set a primary Bot in the app first.",async()=>{note(await post('job',{text:j.text,app:j.app}));refresh()});
 else note(bad||'Opened in a new Terminal window. If no wheel appears, it may be asking you to trust that folder.');setTimeout(()=>{starting=false;paint()},bad?0:2500);paint()}
function jobs(){const key=JSON.stringify([queue,queue.map(taken),canStart,starting]);if(key!==queued){queued=key;$('qn').textContent=queue.length||'';$('add').hidden=!canStart;
  $('q').replaceChildren(...(queue.length?queue.map(j=>{const li=mk('li'),n=mk('span',j.text);n.append(mk('small',(j.app==='claude'?j.folder:j.folder?label(j)+' in '+j.folder:label(j))+(taken(j)?', waiting for the session there':'')));li.append(n);
   if(canStart){const b=mk('button','Start','',()=>start(j)),x=mk('button','Remove','',async()=>{const bad=await post('drop',{id:j.id});if(!bad)queue=queue.filter(q=>q!==j);note(bad);paint()});b.disabled=starting;b.setAttribute('aria-label','Start '+j.text);x.setAttribute('aria-label','Remove '+j.text);li.append(b,x)}return li}):[mk('li','Add a job and the pedal starts it when nothing is stuck.','no')]))}
 const g=JSON.stringify(tools);if(g!==tooled&&document.activeElement!==$('ap')){tooled=g;$('ap').replaceChildren(...tools.map(p=>{const o=mk('option',p.name);o.value=p.id;return o}));$('ap').hidden=tools.length<2;$('ap').onchange=()=>$('who').hidden=$('ap').value==='grokbot';$('ap').onchange()}
 const k=JSON.stringify(spots);if(k!==spotted&&document.activeElement!==$('who')){spotted=k;const was=$('who').value;$('who').replaceChildren(...spots.map(p=>{const o=mk('option',p.name);o.value=p.id;return o}));if(spots.some(p=>p.id===was))$('who').value=was}}
$('add').onsubmit=async e=>{e.preventDefault();const text=$('new').value.trim();if(!text)return;const bad=await post('job',{text,app:$('ap').value,place:$('who').value});note(bad);if(!bad){$('new').value='';await refresh()}};
const say=t=>{$('hs').hidden=!t;put($('hs'),t||'')};
$('al').onclick=async()=>{const on=!alerts,bad=await post('alerts',{on});say(bad||(on?'You get a Mac alert when a wheel turns red and this page is not in front.':'Alerts are off.'));refresh()};
$('ph').onclick=async()=>say(await post('code',{}));$('fg').onclick=async()=>{say(await post('forget',{})||'Done. Every phone needs a new code to connect.');refresh()};
function push(){const N=nextUp();if(!N.f)return;turn++;you.v=5;N.f();paint()}
const ago=a=>a.since?`${look(a).s}, ${span(now-a.since/1000)} ago`:look(a).s;
function lists(){const l=finished(),key=l.map(a=>a.id+a.name+ago(a)).join()+online;if(key===listed)return;listed=key;$('on').textContent=l.length||'';
 const had=document.activeElement?.dataset?.id;
 $('o').replaceChildren(...(l.length?l.map(a=>{const li=document.createElement('li'),n=document.createElement('span'),s=document.createElement('small'),b=document.createElement('button');n.textContent=a.name;s.textContent=ago(a);n.append(s);b.textContent='Show';b.dataset.id=a.id;b.setAttribute('aria-label','Show '+a.name);b.onclick=()=>see(nodes.get(a.id));li.append(n,b);return li}):[Object.assign(document.createElement('li'),{className:'no',textContent:'Nothing waiting to be checked.'})]));
 if(had)[...$('o').querySelectorAll('button')].find(b=>b.dataset.id===had)?.focus()}

function usage(u){const e=$('use');e.replaceChildren();
 const line=(tag,t)=>{const n=document.createElement(tag);n.textContent=t;e.append(n);return n};
 if(!u)return void line('small','Plan usage not connected yet. Run the setup step to see it.');
 for(const [k,n] of [['five_hour','5-hour limit'],['seven_day','Weekly limit']]){const l=u[k];if(!l)continue;
  const past=l.resets_at&&l.resets_at<=now;line('span',past?`${n}: has reset since the last update`:`${n}: ${Math.round(100-l.used_percentage)}% left${l.resets_at?', resets in '+span(l.resets_at-now):''}`);
  const b=document.createElement('b');b.style.width=(past?0:l.used_percentage)+'%';line('i','').append(b)}
 line('small',now-u.at<90?'Updated just now':`Updated ${span(now-u.at)} ago`)}

function fill(){const a=open,s=look(a),more=a.hs?.length<a.helpers?.length?` ${a.helpers.length-a.hs.length} more helpers are not drawn.`:'';
 put($('cn'),a.name);put($('cs'),s.s);$('cs').className='s '+s.k;put($('cd'),s.d+more+(a.folder?` Folder: ${a.folder}.`:'')+(a.app==='codex'?' Running in Codex.':''));
 $('cx').hidden=a.tokens==null;if(a.tokens!=null)put($('ct'),`${fmt(a.tokens)} of ${a.contextKnown?'':'about '}${fmt(a.context)} tokens in memory${pct(a)>85?', nearly full':''}`);$('cb').style.width=pct(a)+'%';actions(a)}
const mk=(tag,text,cls,fn)=>{const e=document.createElement(tag);if(text)e.textContent=text;if(cls)e.className=cls;if(fn)e.onclick=fn;return e};
const tell=t=>{$('say').hidden=!t;put($('say'),t||'')};
async function post(path,body){try{const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-Wheels':KEY},body:JSON.stringify(body)});return r.ok?(await r.json()).problem:'This page is out of date. Refresh it and try again.'}catch(e){return"Can't reach your computer."}}
async function reply(a,body){const key=a.ask.key;if(sent===key)return;sent=key;$('act').querySelectorAll('button,input').forEach(e=>e.disabled=true);
 const bad=await post('answer',{key,...body});if(bad){sent='';drawn='';if(open===a){fill();tell(bad)}return}
 you.v=5;a.v=Math.max(a.v,.4);if(open!==a)return;if(card.classList.contains('sheet'))return hide();tell('Sent. The wheel turns in a moment.')}
function own(label,button,fn){const f=mk('form','','own'),i=mk('input');i.placeholder=label;i.setAttribute('aria-label',label);i.autocomplete='off';f.append(i,mk('button',button));f.onsubmit=e=>{e.preventDefault();const t=i.value.trim();if(t)fn(t)};return f}
// Redrawn only when what it offers changes, so typing in it is never interrupted.
function actions(a){const k=a.ask,step=k&&pick?.key===k.key?pick.at:0,key=[a.id,k?.key,step,a.canOpen,look(a).k].join();card.classList.toggle('wide',!!k);if(key===drawn)return;drawn=key;
 const box=$('act');box.replaceChildren();if(!k||sent!==k.key)tell('');
 const chat=()=>mk('button',a.app==='grokbot'?'Open Grok Bot':'Open chat',k?'q':'full',async()=>tell(await post('open',{id:a.id})));
 if(k?.kind==='question'){if(pick?.key!==k.key)pick={key:k.key,at:0,answers:{}};const q=k.questions[pick.at],n=k.questions.length;
  const next=t=>{pick.answers[q.question]=t;if(pick.at+1<n){pick.at++;fill();place()}else reply(a,{answers:pick.answers})};
  box.append(mk('h3',(n>1?`${pick.at+1} of ${n}. `:'')+q.question));const l=mk('div','','opts');
  for(const o of q.options){const b=mk('button',o.label,'o');if(o.description)b.append(mk('small',o.description));b.dataset.label=o.label;if(q.multi)b.setAttribute('aria-pressed','false');b.onclick=()=>q.multi?b.setAttribute('aria-pressed',b.getAttribute('aria-pressed')!=='true'):next(o.label);l.append(b)}box.append(l);
  if(q.multi)box.append(mk('button','Send these','full',()=>{const t=[...l.querySelectorAll('[aria-pressed=true]')].map(b=>b.dataset.label).join(', ');t?next(t):tell('Pick at least one.')}));
  box.append(own('Or type your own','Send',next))}
 else if(k){box.append(mk('h3',`It wants to use ${k.tool}:`),mk('pre',k.detail));
  if(k.cut)box.append(mk('p','This is too long to show in full, so open the chat to allow it.'));const l=mk('div','','two');
  if(!k.cut)l.append(mk('button','Allow once','',()=>reply(a,{allow:true})));l.append(mk('button',"Don't allow",'o',()=>reply(a,{allow:false})));box.append(l)}
 if(a.canOpen&&!a.helper&&(k||look(a).k!=='go'))box.append(chat())}
function place(){const e=open.el.querySelector('.disc').getBoundingClientRect(),m=stage.getBoundingClientRect(),sheet=m.width<600;card.classList.toggle('sheet',sheet);
 if(sheet){card.style.cssText=e.top+e.height/2>innerHeight*.55?'top:12px;bottom:auto':'top:auto;bottom:12px';return}
 card.style.bottom='auto';const w=card.offsetWidth,h=card.offsetHeight;let x=e.right-m.left+14,y=e.top-m.top+e.height/2-h/2;
 if(x+w>m.width-12)x=e.left-m.left-w-14;
 if(x<12){x=Math.min(Math.max(12,e.left-m.left+e.width/2-w/2),m.width-w-12);y=e.bottom-m.top+8;if(y+h>m.height-8)y=e.top-m.top-h-8}
 card.style.left=x+'px';card.style.top=Math.max(8,Math.min(y,m.height-h-8))+'px'}
function show(a){clearTimeout(timer);if(open===a)return;hide();open=a;a.el.classList.add('on');fill();place();card.classList.add('show')}
function hide(){clearTimeout(timer);open?.el?.classList.remove('on');open=null;pinned=false;drawn='';pick=null;tell('');card.classList.remove('show')}
function see(a){if(!a)return;a.el.scrollIntoView({block:'nearest',behavior:'instant'});show(a);place();pinned=true;card.focus({preventScroll:true})}
const later=()=>{clearTimeout(timer);if(!pinned)timer=setTimeout(hide,260)},hit=e=>all[e.target.closest?.('.w')?.dataset.i];
const shut=()=>{const g=open?.el;hide();g?.focus({preventScroll:true})};
svg.addEventListener('pointerover',e=>{const a=hit(e);if(e.pointerType==='mouse'&&a&&!pinned)show(a)});
svg.addEventListener('pointerout',e=>{if(e.pointerType==='mouse'&&hit(e)&&!e.relatedTarget?.closest?.('.w.on'))later()});
card.addEventListener('pointerenter',()=>clearTimeout(timer));card.addEventListener('pointerleave',e=>{if(e.pointerType==='mouse')later()});
svg.addEventListener('click',e=>{if(e.target.closest('#you'))return push();const a=hit(e);if(!a)return hide();show(a);pinned=true});
svg.addEventListener('keydown',e=>{const a=hit(e);if(a&&(e.key==='Enter'||e.key===' ')){e.preventDefault();show(a);pinned=true;$('shut').focus()}});
$('shut').onclick=shut;$('hold').onclick=push;
document.addEventListener('click',e=>{if(open&&card.classList.contains('sheet')&&!e.composedPath().some(n=>n===card||n.id==='you'||n.tagName==='BUTTON'||n.classList?.contains('w')))hide()});
addEventListener('keydown',e=>{if(e.key==='Escape'&&open)shut();if(e.code==='Space'&&!e.target.closest?.('.w,button,input,select,a')){e.preventDefault();if(!e.repeat)push()}});
let ty=0;card.addEventListener('touchstart',e=>ty=e.touches[0].clientY,{passive:true});card.addEventListener('touchend',e=>{if(card.classList.contains('sheet')&&!e.target.closest('input,pre')&&Math.abs(e.changedTouches[0].clientY-ty)>50){e.preventDefault();hide()}});

function sync(list){const next=new Map(),keep=d=>{const a=Object.assign(nodes.get(d.id)||{a:Math.random()*6,v:0},{ask:null},d);next.set(d.id,a);return a};
 leads=list.map(keep);for(const a of leads)a.hs=a.helpers.slice(0,5).map(h=>Object.assign(keep(h),{helper:1,p:a,context:200000}));
 nodes=next;all=[...next.values()];if(open&&!next.has(open.id))hide()}
async function refresh(){
 try{const r=await fetch(document.hasFocus()&&!document.hidden?'state?looking':'state',{signal:AbortSignal.timeout(8000)});if(!r.ok)throw 0;const d=await r.json();online=!d.error&&d.at>0;now=d.now;queue=d.jobs;spots=d.places;tools=d.apps;canStart=d.canStart;$('set').hidden=!canStart;alerts=d.alerts;put($('al'),alerts?'Turn alerts off':'Turn alerts on');$('fg').hidden=!d.phones;sync(d.agents);
  const s=all.map(a=>a.id+(a.p?.id||'')).join();if(s!==shape){shape=s;build()}else paint();
  if(open){fill();place()}usage(d.usage);if(d.demo)put($('use').lastChild,'Demo with made-up sessions');const n=stuck().length;
  put($('sub'),d.error?`Can't read your sessions: ${d.error}`:!online?'Looking for your sessions\u2026':n?`${n} ${n>1?'wheels need':'wheel needs'} you.`:leads.length?'Nothing is stuck.':'')
 }catch(e){online=false;paint();put($('sub'),"Can't reach your computer. It may be asleep, or wheels.py isn't running.")}}
async function load(){await refresh();setTimeout(load,document.hidden?15000:online?3000:1000)}
let last=performance.now();
requestAnimationFrame(function tick(t){const d=Math.min(.05,Math.max(0,(t-last)/1000));last=t;requestAnimationFrame(tick);if(!ready)return;let any=0;
 for(const a of all){const to=online&&look(a).k==='go'?1:0;any=Math.max(any,to);a.v+=(to-a.v)*Math.min(1,d*(to?1:.6));if(!still)a.a+=a.v*4*d}
 you.v+=((any?.8:0)-you.v)*Math.min(1,d*1.5);if(!still)you.a+=you.v*d;
 for(const a of all){a.rot.setAttribute('transform',`rotate(${(a.a*57.296%360).toFixed(1)})`);a.belt.setAttribute('stroke-dashoffset',(-(a.p||you).a*22%1000).toFixed(1))}
 $('cr').setAttribute('transform',`rotate(${you.a*57.296})`);svg.querySelectorAll('.ped').forEach(p=>p.setAttribute('transform',`translate(${p.dataset.s*Math.cos(you.a)} ${p.dataset.s*Math.sin(you.a)})`))});
new ResizeObserver(()=>requestAnimationFrame(build)).observe(stage);load();
}
</script></body></html>"""


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "statusline":
        return statusline()
    if cmd == "hook":
        try:
            return hook()
        except Exception:
            return  # never get in the way of Claude Code's own prompt
    if cmd == "codex-hook":
        try:
            return codex_hook()
        except Exception:
            return
    if cmd == "job" and len(sys.argv) > 2:
        return run_job(sys.argv[2])
    if cmd in ("setup", "unsetup"):
        return setup(remove=cmd == "unsetup")
    if cmd not in ("run", "demo"):
        sys.exit(__doc__)
    global DEMO
    DEMO = cmd == "demo"
    if not DEMO:
        claude_bin()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as e:
        if e.errno != errno.EADDRINUSE:
            raise
        sys.exit(f"Port {PORT} is already in use. Wheels may already be running: try http://localhost:{PORT}\n"
                 f"To use another port: WHEELS_PORT={PORT + 1} python3 wheels.py")
    if not DEMO and not load(TOKEN):
        save(TOKEN, secrets.token_hex(16))
    threading.Thread(target=demo if DEMO else poll, daemon=True).start()
    print(f"Wheels are at http://localhost:{PORT}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
