#!/usr/bin/env python3
"""session-namer — automatic, content-aware session titles for zot.

Listens to zot lifecycle events, keeps a rolling digest of the
conversation, and (after the first turn and then every
``checkEveryTurns`` user turns) asks a model for a short summary of
what the session is about. The result is composed with ``nameFormat``
and persisted as a ``rename`` record in the session file, which is what
zot's session picker shows as the title.

zot 0.4.x keeps its own write offset for the session journal, so an
external record appended to a file the host still writes would be
overwritten (and could leave a corrupt line). While a live zot holds the
file open the title is queued instead, and written on ``session_end`` /
``shutdown``; a session that just finished is renamed immediately.

Wire protocol: newline-delimited JSON on stdin/stdout (see
docs/extensions.md). stdout carries protocol frames only; logs go to
stderr, which zot captures in $ZOT_HOME/logs/ext-session-namer.log.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime

EXT_NAME = "session-namer"
PLUGIN_SOURCE = "session-namer"  # marks rename records written by us

SEND_LOCK = threading.Lock()


def configure_stdio():
    """Force UTF-8 on the protocol streams.

    Windows gives a process pipes in the console code page (cp1252, cp936,
    ...), so a title containing ``｜`` or CJK text makes ``sys.stdout.write``
    raise ``UnicodeEncodeError`` and kills the frame stream. Reconfigured
    streams stay UTF-8 on macOS/Linux, and the guard keeps very old Python
    versions (no ``reconfigure``) working.

    ``newline="\\n"`` matters too: the default text-mode writer translates
    ``\\n`` to ``\\r\\n`` on Windows, which would put CRLF inside protocol
    frames. Frames must be one object per LF-terminated line.
    """
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", newline="\n")
        except (AttributeError, ValueError, OSError):
            pass



def emit(obj):
    line = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    with SEND_LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def log(msg):
    try:
        sys.stderr.write("[%s] %s\n" % (EXT_NAME, msg))
        sys.stderr.flush()
    except Exception:
        pass


DEFAULTS = {
    "model": "inherit",
    "thinkingLevel": "inherit",
    "timeZone": "auto",
    "checkEveryTurns": 4,
    "nameFormat": "{date}｜{type}｜{topic}｜{progress}",
    "types": [
        "Feature",
        "Design",
        "Fix",
        "Optimization",
        "Release",
        "Exploration",
        "Documentation",
        "Research",
    ],
    "nameLanguage": "auto",
    "nameOnFirstTurn": True,
    "maxTranscriptChars": 8000,
    "timeoutSeconds": 90,
    "notifyOnRename": True,
}

CFG = dict(DEFAULTS)

HOST = {}
STATE = {
    "session_id": "",
    "session_alias": "",
    "cwd": "",
    "entries": [],          # [{kind: user|assistant|tools, text: str}, ...]
    "user_turns": 0,
    "last_named_turn": 0,
    "last_title": "",
    "auto_locked": False,   # a human (or another tool) named this session
    "generating": False,
    "pending": False,
    "pending_force": False,
    "turn_active": False,
    "pending_title": "",
}
STATE_LOCK = threading.Lock()
TIMER = {"handle": None}


# --------------------------------------------------------------------------
# config


def load_config(ext_dir):
    cfg = dict(DEFAULTS)
    paths = []
    if ext_dir:
        paths.append(os.path.join(ext_dir, "session-namer.json"))
    # Honor an existing pi session-namer config as a fallback so both
    # agents can share the same naming style.
    paths.append(os.path.expanduser("~/.pi/agent/session-namer.json"))
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            continue
        except Exception as exc:
            log("config %s unreadable: %s" % (path, exc))
            continue
        if isinstance(data, dict):
            for key in DEFAULTS:
                if key in data:
                    cfg[key] = data[key]
            log("config loaded from %s" % path)
            break
    try:
        cfg["checkEveryTurns"] = max(1, int(cfg["checkEveryTurns"]))
    except Exception:
        cfg["checkEveryTurns"] = 4
    try:
        cfg["maxTranscriptChars"] = max(1000, int(cfg["maxTranscriptChars"]))
    except Exception:
        cfg["maxTranscriptChars"] = 8000
    try:
        cfg["timeoutSeconds"] = max(10, int(cfg["timeoutSeconds"]))
    except Exception:
        cfg["timeoutSeconds"] = 90
    if not isinstance(cfg["types"], list) or not cfg["types"]:
        cfg["types"] = list(DEFAULTS["types"])
    cfg["types"] = [str(t) for t in cfg["types"] if str(t).strip()]
    if not isinstance(cfg["nameFormat"], str) or "{" not in cfg["nameFormat"]:
        cfg["nameFormat"] = DEFAULTS["nameFormat"]
    return cfg


# --------------------------------------------------------------------------
# paths / session files


def zot_home():
    override = os.environ.get("ZOT_HOME", "").strip()
    if override:
        return os.path.expanduser(override)
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    if xdg:
        return os.path.join(os.path.expanduser(xdg), "zot")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/zot")
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(local, "zot")
    return os.path.expanduser("~/.local/state/zot")


def cwd_hash(cwd):
    return hashlib.sha256(cwd.encode("utf-8", "replace")).hexdigest()[:16]


def read_records(path):
    records = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except Exception:
                    continue
    except FileNotFoundError:
        pass
    except Exception as exc:
        log("read %s failed: %s" % (path, exc))
    return records


def file_meta(path):
    for rec in read_records(path)[:3]:
        if rec.get("type") == "meta" and isinstance(rec.get("meta"), dict):
            return rec["meta"]
    return {}


def find_session_file(session_id, alias, cwd):
    env_path = os.environ.get("ZOT_SESSION_FILE", "").strip()
    if env_path and os.path.isfile(env_path):
        meta = file_meta(env_path)
        if not session_id or not meta.get("id") or meta.get("id") == session_id:
            return env_path
    if alias and cwd:
        cand = os.path.join(
            zot_home(), "sessions", cwd_hash(cwd), "named-%s.jsonl" % alias
        )
        if os.path.isfile(cand):
            return cand
    base = os.path.join(zot_home(), "sessions")
    if not os.path.isdir(base):
        return ""
    try:
        dirs = sorted(os.listdir(base))
    except Exception:
        return ""
    for sub in dirs:
        d = os.path.join(base, sub)
        if not os.path.isdir(d):
            continue
        try:
            files = os.listdir(d)
        except Exception:
            continue
        for name in files:
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(d, name)
            meta = file_meta(path)
            if session_id and meta.get("id") == session_id:
                return path
    return ""


def append_title(path, title):
    """Append one atomic rename record."""
    rec = json.dumps(
        {
            "type": "rename",
            "explicit": True,
            "title": title,
            "source": PLUGIN_SOURCE,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    data = (rec + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def writer_is_open(path):
    """True when a live zot process holds this session file open.

    zot keeps its own file offset and writes there without O_APPEND, so an
    external rename record written at EOF is overwritten (and can leave a
    corrupt partial line) as soon as zot writes its next record. Only append
    when zot owns no open handle to the file.

    On systems without /proc we cannot prove the file is closed, so we
    conservatively report it as open and defer the write to session_end.
    """
    if not os.path.isdir("/proc"):
        return True
    try:
        target = os.path.realpath(path)
    except Exception:
        return True
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()]
    except Exception:
        return True
    me = os.getpid()
    for pid in pids:
        if int(pid) == me:
            continue
        try:
            exe = os.path.basename(os.readlink("/proc/%s/exe" % pid))
        except Exception:
            continue
        if exe != "zot":
            continue
        fddir = "/proc/%s/fd" % pid
        try:
            fds = os.listdir(fddir)
        except Exception:
            continue
        for fd in fds:
            try:
                link = os.readlink(os.path.join(fddir, fd))
            except Exception:
                continue
            if not link.endswith(".jsonl"):
                continue
            if os.path.realpath(link) == target:
                return True
    return False


def last_record_is(path, title):
    """True when the file's last non-empty line is our rename record."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 8192))
            chunk = f.read()
    except Exception:
        return False
    lines = [line for line in chunk.split(b"\n") if line.strip()]
    if not lines:
        return False
    try:
        rec = json.loads(lines[-1].decode("utf-8", "replace"))
    except Exception:
        return False
    return rec.get("type") == "rename" and rec.get("title") == title


def repair_tail(path):
    """Drop a corrupt trailing line (a partial record left by an overwrite).

    Only called at safe points, never while zot may be mid-write.
    """
    try:
        with open(path, "rb") as f:
            data = f.read()
    except Exception:
        return
    end = len(data)
    while end > 0:
        start = data.rfind(b"\n", 0, end - 1) + 1
        line = data[start:end].strip()
        if not line:
            break
        try:
            json.loads(line.decode("utf-8", "replace"))
            break
        except Exception:
            end = start
    if end < len(data):
        try:
            with open(path, "r+b") as f:
                f.truncate(end)
            log("trimmed corrupt tail from %s" % path)
        except Exception as exc:
            log("trim %s failed: %s" % (path, exc))


# --------------------------------------------------------------------------
# transcript digest


def clip(text, limit):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def short_field(text, limit):
    """Keep a title field to its first clause so verbose models stay tidy."""
    text = str(text or "").strip()
    text = re.split(r"[；;，,。！？\n]", text)[0]
    text = text.strip(" \"'`。.")
    if not text:
        return ""
    return clip(text, limit)


def content_text(blocks):
    if isinstance(blocks, str):
        return blocks
    out = []
    if isinstance(blocks, list):
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if isinstance(block.get("text"), str):
                out.append(block["text"])
    return "\n".join(out)


def seed_from_file(path):
    """Rebuild the digest (and title bookkeeping) from a persisted session."""
    entries = []
    users = 0
    last_ours = ""
    last_ours_turn = 0
    auto_locked = False
    last_rename = ""

    for rec in read_records(path):
        rtype = rec.get("type")
        if rtype == "rename" and rec.get("explicit"):
            title = str(rec.get("title") or "").strip()
            if title:
                last_rename = title
            if rec.get("source") == PLUGIN_SOURCE:
                last_ours = title
                last_ours_turn = users
            else:
                auto_locked = True
            continue
        if rtype != "message":
            continue
        msg = rec.get("message") or {}
        role = msg.get("role")
        if role == "user":
            text = clip(content_text(msg.get("content")), 1200)
            if text:
                users += 1
                entries.append({"kind": "user", "text": text})
        elif role == "assistant":
            text_parts = []
            tool_parts = []
            for block in msg.get("content") or []:
                if not isinstance(block, dict):
                    continue
                if isinstance(block.get("text"), str) and block["text"].strip():
                    text_parts.append(block["text"])
                elif block.get("name"):
                    tool_parts.append(tool_label(block.get("name"), block.get("arguments")))
            if tool_parts:
                entries.append({"kind": "tools", "text": ", ".join(tool_parts)})
            if text_parts:
                entries.append({"kind": "assistant", "text": clip("\n".join(text_parts), 1200)})

    # A rename we wrote, followed by a human rename, means the human won.
    if last_rename and last_rename != last_ours:
        auto_locked = True

    return entries, users, last_ours, last_ours_turn, auto_locked


def tool_label(name, args):
    text = ""
    if isinstance(args, dict):
        for key in ("command", "path", "file_path", "pattern", "url", "query"):
            if isinstance(args.get(key), str):
                text = args[key]
                break
        if not text and args:
            try:
                text = json.dumps(args, ensure_ascii=False)
            except Exception:
                text = ""
    text = clip(text, 100)
    return "%s(%s)" % (name, text) if text else str(name)


def build_digest():
    with STATE_LOCK:
        entries = list(STATE["entries"])
    if not entries:
        return ""
    budget = CFG["maxTranscriptChars"]
    head = None
    for entry in entries:
        if entry["kind"] == "user" and entry["text"]:
            head = entry
            break
    tail = entries[-60:]
    lines = []
    used = 0
    for entry in reversed(tail):
        prefix = {"user": "USER", "assistant": "ASSISTANT", "tools": "TOOLS"}[entry["kind"]]
        line = "%s: %s" % (prefix, entry["text"])
        used += len(line) + 1
        if used > budget and lines:
            break
        lines.append(line)
    lines.reverse()
    if head is not None:
        opening = "OPENING USER REQUEST: " + head["text"]
        if not any(entry is head for entry in tail):
            lines.insert(0, opening)
    return "\n".join(lines)


CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def session_language():
    """Pick the language from what the user wrote, not from tool output
    or English-heavy assistant prose."""
    with STATE_LOCK:
        texts = [e["text"] for e in STATE["entries"] if e["kind"] == "user"][-8:]
    joined = " ".join(texts)
    if joined and len(CJK_RE.findall(joined)) >= 8:
        return "Chinese"
    return "English"


TYPE_HINTS = [
    ("Fix", re.compile(r"\b(fix|bug|error|crash|broken|regression|fails?)\b|修复|报错|错误|崩溃|不工作|失败|异常", re.I)),
    ("Documentation", re.compile(r"\b(docs?|documentation|readme|manual)\b|文档|说明|注释", re.I)),
    ("Research", re.compile(r"\b(research|investigate|compare|benchmark|survey)\b|调研|研究|对比|基准", re.I)),
    ("Design", re.compile(r"\b(design|architecture|schema|refactor plan)\b|设计|架构|方案", re.I)),
    ("Optimization", re.compile(r"\b(optimi[sz]e|performance|speed|latency|memory)\b|优化|性能", re.I)),
    ("Release", re.compile(r"\b(release|publish|deploy|version|changelog)\b|发布|部署|版本", re.I)),
    ("Feature", re.compile(r"\b(add|build|implement|support|create|write)\b|实现|新增|添加|开发|编写", re.I)),
]


def heuristic_parts(digest):
    text = digest or ""
    chinese = session_language() == "Chinese"
    first = ""
    for line in text.splitlines():
        if line.startswith("OPENING USER REQUEST: "):
            first = line[len("OPENING USER REQUEST: "):]
            break
    if not first:
        for line in text.splitlines():
            if line.startswith("USER: "):
                first = line[len("USER: "):]
                break
    topic = clip(re.sub(r"^[#>*\-\s]+", "", first), 40)
    topic = re.sub(r"[｜|]", "-", topic).strip()
    kind = "Exploration"
    for name, pattern in TYPE_HINTS:
        if pattern.search(first or text):
            kind = name
            break
    progress = "进行中" if chinese else "in progress"
    if not topic:
        topic = "新会话" if chinese else "new session"
    return kind, topic, progress


# --------------------------------------------------------------------------
# model call


def naming_system_prompt(types):
    return (
        "You name engineering chat sessions. You receive a digest of a coding "
        "agent session. Reply with exactly one JSON object and no other text, "
        "no markdown, no code fence:\n"
        '{"type":"<one of the allowed types>","topic":"<short topic>","progress":"<short state>"}\n'
        "Rules:\n"
        "- type must be exactly one of: " + ", ".join(types) + ".\n"
        "- topic names the concrete subject: what is being built, fixed, designed, "
        "or investigated. At most 20 characters (or 5 words). No dates, no quotes, "
        "no session ids, no file paths unless they are the subject.\n"
        "- progress is 2-6 characters (or 1-3 words) on the current state: "
        "进行中, 已完成, 排查中, in progress, done, investigating.\n"
        "- Never explain, never wrap the JSON in prose, never add punctuation."
    )


def child_binary():
    for cand in (os.environ.get("ZOT_SESSION_NAMER_BIN", ""), "zot"):
        if not cand:
            continue
        found = shutil.which(cand)
        if found:
            return found
        if os.path.isfile(os.path.expanduser(cand)) and os.access(os.path.expanduser(cand), os.X_OK):
            return os.path.expanduser(cand)
    return ""


def ask_model(digest):
    binary = child_binary()
    if not binary:
        log("zot binary not found on PATH")
        return None

    language = CFG.get("nameLanguage", "auto")
    if language == "auto":
        language = session_language()
        lang_rule = (
            "Write topic and progress in the dominant language of the transcript, "
            "which is %s. Keep type exactly as listed." % language
        )
    else:
        lang_rule = "Write topic and progress in %s. Keep type exactly as listed." % language

    system_prompt = naming_system_prompt(CFG["types"]) + "\n- " + lang_rule
    user_text = "TRANSCRIPT:\n" + (digest or "(empty session)") + "\n\nJSON:"

    cmd = [
        binary,
        "-p",
        "--no-session",
        "--no-tools",
        "--system-prompt",
        system_prompt,
    ]
    model = str(CFG.get("model") or "inherit")
    if model and model != "inherit":
        if "/" in model:
            provider, model_id = model.split("/", 1)
            cmd += ["--provider", provider, "--model", model_id]
        else:
            cmd += ["--model", model]
    elif HOST.get("model"):
        if HOST.get("provider"):
            cmd += ["--provider", HOST["provider"]]
        cmd += ["--model", HOST["model"]]
    level = str(CFG.get("thinkingLevel") or "inherit")
    if level and level != "inherit":
        cmd += ["--reasoning", level]

    env = dict(os.environ)
    env["ZOT_SESSION_NAMER_DISABLE"] = "1"
    for key in ("ZOT_SESSION_FILE", "ZOT_SESSION_ID", "ZOT_CHILD_SESSION"):
        env.pop(key, None)

    started = time.time()
    try:
        proc = subprocess.run(
            cmd,
            input=user_text,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=CFG["timeoutSeconds"],
            cwd=HOST.get("extension_dir") or None,
            env=env,
        )
    except subprocess.TimeoutExpired:
        log("naming model timed out after %ss" % CFG["timeoutSeconds"])
        return None
    except Exception as exc:
        log("naming model failed to start: %s" % exc)
        return None

    elapsed = time.time() - started
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-3:]
        log("naming model exited %d (%.1fs): %s" % (proc.returncode, elapsed, " | ".join(tail)))
        return None

    out = (proc.stdout or "").strip()
    parsed = parse_json_object(out)
    log("naming model answered in %.1fs: %s" % (elapsed, clip(out, 300)))
    return parsed


def parse_json_object(text):
    if not text:
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    out = {}
    for key in ("type", "topic", "progress"):
        value = data.get(key)
        if not isinstance(value, str):
            return None
        out[key] = value
    out["type"] = clip(out["type"], 24)
    out["topic"] = short_field(out["topic"], 40)
    out["progress"] = short_field(out["progress"], 16)
    if not out["topic"]:
        return None
    return out


# --------------------------------------------------------------------------
# title composition


def today():
    tz = str(CFG.get("timeZone") or "auto")
    if tz and tz != "auto":
        try:
            from zoneinfo import ZoneInfo

            return datetime.now(ZoneInfo(tz)).strftime("%Y-%m-%d")
        except Exception as exc:
            log("timeZone %s unusable: %s" % (tz, exc))
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def normalize_type(raw):
    types = CFG["types"]
    candidate = str(raw or "").strip()
    for known in types:
        if candidate.lower() == known.lower():
            return known
    for known in types:
        if candidate and candidate.lower() in known.lower():
            return known
    return types[0] if types else "Exploration"


def compose_title(parts):
    values = {
        "date": today(),
        "type": normalize_type(parts.get("type")),
        "topic": re.sub(r"[｜|\r\n\t]+", " ", str(parts.get("topic") or "")).strip(),
        "progress": re.sub(r"[｜|\r\n\t]+", " ", str(parts.get("progress") or "")).strip(),
    }
    title = str(CFG.get("nameFormat") or "{topic}")
    for key, value in values.items():
        title = title.replace("{%s}" % key, value)
    title = re.sub(r"[\x00-\x1f\x7f]", " ", title)
    title = re.sub(r"\s{2,}", " ", title).strip(" ｜|")
    if len(title) > 120:
        title = title[:119] + "…"
    return title


def sanitize_manual(title):
    title = re.sub(r"[\x00-\x1f\x7f]", " ", str(title or ""))
    title = re.sub(r"\s+", " ", title).strip()
    if len(title) > 120:
        title = title[:119] + "…"
    return title


# --------------------------------------------------------------------------
# applying titles


def current_session():
    with STATE_LOCK:
        return STATE["session_id"], STATE["session_alias"], STATE["cwd"]


def apply_title(title, manual=False):
    title = sanitize_manual(title)
    if not title:
        return False, "empty title"
    path = ""
    for attempt in range(3):
        session_id, alias, cwd = current_session()
        path = find_session_file(session_id, alias, cwd)
        if path:
            break
        if attempt < 2:
            time.sleep(0.5)
    if not path:
        return False, "no persisted session file for this conversation"
    with STATE_LOCK:
        if title == STATE["last_title"]:
            return True, title
    if writer_is_open(path):
        # The live host will overwrite anything written at EOF with its next
        # record, so hold the title until session_end.
        with STATE_LOCK:
            STATE["pending_title"] = title
            STATE["last_title"] = title
            STATE["last_named_turn"] = STATE["user_turns"]
            if manual:
                STATE["auto_locked"] = True
        log("queued title %r until the session ends (%s)" % (title, path))
        if CFG.get("notifyOnRename", True):
            emit(
                {
                    "type": "notify",
                    "level": "info",
                    "message": "session name → " + title + " (saved on exit)",
                }
            )
        return True, title
    try:
        append_title(path, title)
    except Exception as exc:
        log("append to %s failed: %s" % (path, exc))
        return False, "could not write the session file: %s" % exc
    with STATE_LOCK:
        STATE["last_title"] = title
        STATE["last_named_turn"] = STATE["user_turns"]
        STATE["pending_title"] = ""
        if manual:
            STATE["auto_locked"] = True
    log("renamed session to %r (%s)" % (title, path))
    if CFG.get("notifyOnRename", True):
        emit({"type": "notify", "level": "info", "message": "session name → " + title})
    return True, title


DEFERRED = []


def flush_pending(reason):
    """Write a queued title once the host no longer writes the journal."""
    with STATE_LOCK:
        title = STATE.get("pending_title") or ""
        session_id = STATE["session_id"]
        alias = STATE["session_alias"]
        cwd = STATE["cwd"]
    if not title:
        return True
    ok = _flush_title(title, session_id, alias, cwd, reason)
    with STATE_LOCK:
        if ok and STATE.get("pending_title") == title:
            STATE["pending_title"] = ""
        elif not ok:
            DEFERRED.append((title, session_id, alias, cwd))
    return ok


def flush_deferred(reason):
    while DEFERRED:
        title, session_id, alias, cwd = DEFERRED[0]
        if not _flush_title(title, session_id, alias, cwd, reason):
            return
        DEFERRED.pop(0)


def _flush_title(title, session_id, alias, cwd, reason):
    path = ""
    for attempt in range(3):
        path = find_session_file(session_id, alias, cwd)
        if path:
            break
        if attempt < 2:
            time.sleep(0.3)
    if not path:
        log("pending title %r has no session file (%s)" % (title, reason))
        return False
    for attempt in range(4):
        try:
            append_title(path, title)
        except Exception as exc:
            log("pending append to %s failed: %s" % (path, exc))
            return False
        time.sleep(0.12)
        if last_record_is(path, title):
            log("persisted queued title %r (%s)" % (title, reason))
            return True
        repair_tail(path)
    log("could not persist queued title %r yet (%s)" % (title, reason))
    return False


def heuristic_apply(session_id):
    kind, topic, progress = heuristic_parts(build_digest())
    title = compose_title({"type": kind, "topic": topic, "progress": progress})
    with STATE_LOCK:
        if STATE["session_id"] != session_id:
            return
    apply_title(title, manual=False)


def generate(force):
    with STATE_LOCK:
        if STATE["generating"]:
            STATE["pending"] = True
            STATE["pending_force"] = STATE["pending_force"] or force
            return
        if not STATE["session_id"]:
            return
        if STATE["auto_locked"] and not force:
            return
        STATE["generating"] = True
        session_id = STATE["session_id"]
    try:
        digest = build_digest()
        parts = ask_model(digest)
        with STATE_LOCK:
            if STATE["session_id"] != session_id:
                return
        if parts:
            apply_title(compose_title(parts), manual=False)
        else:
            heuristic_apply(session_id)
    except Exception as exc:
        log("generate failed: %s" % exc)
    finally:
        with STATE_LOCK:
            STATE["generating"] = False
            rerun = STATE["pending"]
            rerun_force = STATE["pending_force"]
            STATE["pending"] = False
            STATE["pending_force"] = False
        if rerun:
            schedule(1.0, lambda: generate(rerun_force))


def start_generate(force):
    threading.Thread(target=generate, args=(force,), daemon=True).start()


# --------------------------------------------------------------------------
# triggers


def schedule(delay, fn):
    handle = TIMER.get("handle")
    if handle is not None:
        handle.cancel()
    timer = threading.Timer(delay, fn)
    timer.daemon = True
    TIMER["handle"] = timer
    timer.start()


def maybe_auto_name():
    with STATE_LOCK:
        if STATE["turn_active"] or STATE["generating"]:
            return
        if STATE["auto_locked"] or not STATE["session_id"]:
            return
        turns = STATE["user_turns"]
        named = STATE["last_named_turn"]
    if turns <= 0:
        return
    if named == 0:
        if not CFG.get("nameOnFirstTurn", True):
            return
    elif turns - named < CFG["checkEveryTurns"]:
        return
    start_generate(False)


def schedule_auto_name():
    schedule(2.5, maybe_auto_name)


# --------------------------------------------------------------------------
# events


def handle_session_start(msg):
    session_id = str(msg.get("session_id") or "")
    alias = str(msg.get("session_alias") or "")
    cwd = str(msg.get("cwd") or HOST.get("cwd") or "")
    entries, users, last_ours, last_ours_turn, locked = [], 0, "", 0, False
    path = find_session_file(session_id, alias, cwd)
    if path:
        entries, users, last_ours, last_ours_turn, locked = seed_from_file(path)
    with STATE_LOCK:
        STATE.update(
            {
                "session_id": session_id,
                "session_alias": alias,
                "cwd": cwd,
                "entries": entries,
                "user_turns": users,
                "last_named_turn": last_ours_turn,
                "last_title": last_ours,
                "auto_locked": locked,
                "turn_active": False,
            }
        )
    log(
        "session_start id=%s alias=%s turns=%d seeded=%d title=%r locked=%s"
        % (session_id, alias or "-", users, len(entries), last_ours, locked)
    )
    schedule_auto_name()


def append_entry(kind, text):
    text = clip(text, 1200)
    if not text:
        return
    with STATE_LOCK:
        entries = STATE["entries"]
        if kind == "tools" and entries and entries[-1]["kind"] == "tools":
            entries[-1]["text"] = clip(entries[-1]["text"] + ", " + text, 600)
        else:
            entries.append({"kind": kind, "text": text})
        if len(entries) > 200:
            del entries[: len(entries) - 200]
    schedule_auto_name()


def handle_event(msg):
    event = msg.get("event")
    if event == "session_start":
        handle_session_start(msg)
    elif event == "session_end":
        flush_pending("session_end")
        with STATE_LOCK:
            STATE["session_id"] = ""
            STATE["entries"] = []
            STATE["user_turns"] = 0
            STATE["last_named_turn"] = 0
            STATE["last_title"] = ""
            STATE["auto_locked"] = False
            STATE["turn_active"] = False
            STATE["pending_title"] = ""
    elif event == "user_prompt_submit":
        text = msg.get("text")
        if isinstance(text, str) and text.strip():
            with STATE_LOCK:
                STATE["user_turns"] += 1
                STATE["session_id"] = STATE["session_id"] or str(msg.get("session_id") or "")
            append_entry("user", text)
        else:
            schedule_auto_name()
    elif event == "assistant_message":
        text = msg.get("text")
        if isinstance(text, str) and text.strip():
            append_entry("assistant", text)
    elif event == "tool_call":
        name = msg.get("tool_name")
        if name:
            append_entry("tools", tool_label(name, msg.get("tool_args")))
    elif event == "turn_start":
        with STATE_LOCK:
            STATE["turn_active"] = True
            STATE["session_id"] = STATE["session_id"] or str(msg.get("session_id") or "")
    elif event == "turn_end":
        with STATE_LOCK:
            STATE["turn_active"] = False
        schedule_auto_name()


def handle_command(msg):
    args = str(msg.get("args") or "").strip()
    if args:
        ok, result = apply_title(args, manual=True)
        emit({"type": "command_response", "id": msg.get("id"), "action": "noop"})
        if not ok:
            emit({"type": "notify", "level": "warn", "message": "rename failed: " + result})
        return
    with STATE_LOCK:
        locked = STATE["auto_locked"]
    emit({"type": "command_response", "id": msg.get("id"), "action": "noop"})
    emit({"type": "notify", "level": "info", "message": "naming session…"})
    start_generate(force=True)
    if locked:
        log("/name overrides an existing manual title")


def handle_tool(msg):
    args = msg.get("args") or {}
    title = args.get("title") if isinstance(args, dict) else ""
    ok, result = apply_title(title, manual=True)
    if ok:
        with STATE_LOCK:
            queued = bool(STATE.get("pending_title")) and STATE["pending_title"] == result
        suffix = " (applied when this session ends)" if queued else ""
        emit(
            {
                "type": "tool_result",
                "id": msg.get("id"),
                "content": [{"type": "text", "text": "Session renamed to: " + result + suffix}],
            }
        )
    else:
        emit(
            {
                "type": "tool_result",
                "id": msg.get("id"),
                "is_error": True,
                "content": [{"type": "text", "text": "Rename failed: " + result}],
            }
        )


# --------------------------------------------------------------------------
# main loop


def main():
    global CFG
    configure_stdio()
    disabled = os.environ.get("ZOT_SESSION_NAMER_DISABLE") == "1"

    emit(
        {
            "type": "hello",
            "name": EXT_NAME,
            "version": "1.1.1",
            "capabilities": ["commands", "tools", "events"],
        }
    )

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            log("bad frame: %s" % clip(line, 200))
            continue
        mtype = msg.get("type")

        if mtype == "hello_ack":
            HOST.update(msg)
            HOST["extension_dir"] = msg.get("extension_dir") or msg.get("data_dir") or ""
            CFG = load_config(HOST.get("extension_dir") or "")
            if disabled:
                log("running as naming child; idle")
                emit({"type": "ready"})
                continue
            emit(
                {
                    "type": "register_command",
                    "name": "name",
                    "description": "summarize this session and rename it (optional text sets the title)",
                }
            )
            emit(
                {
                    "type": "register_tool",
                    "name": "rename_session",
                    "description": "Rename the current zot session to a short, descriptive title.",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "title": {
                                "type": "string",
                                "description": "Short session title (max 120 characters).",
                            }
                        },
                        "required": ["title"],
                    },
                }
            )
            emit(
                {
                    "type": "subscribe",
                    "events": [
                        "session_start",
                        "session_end",
                        "user_prompt_submit",
                        "assistant_message",
                        "tool_call",
                        "turn_start",
                        "turn_end",
                    ],
                }
            )
            emit({"type": "ready"})
        elif disabled:
            continue
        elif mtype == "event":
            handle_event(msg)
        elif mtype == "command_invoked":
            if msg.get("name", "").lower() == "name":
                handle_command(msg)
        elif mtype == "tool_call":
            if msg.get("name") == "rename_session":
                handle_tool(msg)
        elif mtype == "shutdown":
            flush_pending("shutdown")
            flush_deferred("shutdown")
            emit({"type": "shutdown_ack"})
            return

    log("stdin closed; exiting")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        log("fatal: %s" % exc)
        raise
