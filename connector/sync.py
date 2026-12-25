#!/usr/bin/env python3
"""Claude Token Dashboard local connector.

What is read: Claude Code transcript files under $CLAUDE_CONFIG_DIR (default
~/.claude) in projects/**/*.jsonl, line by line, plus the saved rate-limit
snapshot in $TOKENDASH_HOME/limits.json (default ~/.claude-token-dashboard).
Only files modified in the last 35 days are read and only entries from the
last 30 days are kept. Usage is deduplicated by (message.id, requestId).

What is uploaded: one compact JSON document, claude-usage.json, containing
daily usage totals, per-session totals (with opaque hashed session ids) and
the current 5-hour block, plus the saved rate-limit percentages. No project
names, paths, prompts, git branches, real session ids or user details are
included, and no cost fields are sent.

Where it goes: a SECRET GitHub gist owned by the authenticated gh account.
A secret gist is unlisted, not access-controlled: anyone who has its link
can read it. The dashboard page asks for the gist id and reads it from there.

Commands: statusline, build [--out FILE], push, install [--dry-run],
uninstall [--delete-gist], status. A global --home DIR option overrides
TOKENDASH_HOME. Works on macOS (launchd), Linux (user crontab) and Windows
(Task Scheduler). Environment overrides: TOKENDASH_HOME, CLAUDE_CONFIG_DIR,
TOKENDASH_GH, TOKENDASH_PLATFORM, TOKENDASH_LAUNCH_DIR, TOKENDASH_LAUNCHCTL,
TOKENDASH_CRONTAB, TOKENDASH_SCHTASKS.
"""

import sys

if sys.version_info < (3, 8):
    sys.stderr.write("error: Claude Token Dashboard needs Python 3.8 or newer; "
                     "this is Python %s.\n" % sys.version.split()[0])
    sys.exit(1)

import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from datetime import datetime, timezone

LABEL = "com.claude-token-dashboard.sync"
GIST_FILE = "claude-usage.json"
GIST_DESC = "Claude usage data (private link)"
KEEP_DAYS = 30
SCAN_DAYS = 35
WINDOW_SECONDS = 5 * 3600
SKIP_SECONDS = 30 * 60
LOG_MAX_BYTES = 1024 * 1024
TASK_NAME = "ClaudeTokenDashboardSync"
CRON_MARKER = "# claude-token-dashboard"
TOOL_NAME = "claude-token-dashboard"
CONFIG_KEYS = ("tool", "gistId", "ghPath", "lastUploadAt", "lastPayloadHash",
               "claudeConfigDir", "lastHadEntries")

USAGE = """usage: sync.py <command> [options]

commands:
  statusline              Claude Code statusLine command (reads JSON on stdin)
  build [--out FILE]      scan local usage and print/write the payload
  push                    build and upload the payload to the secret gist
  install [--dry-run]     set up status line and scheduled sync
  uninstall [--delete-gist]  remove status line and scheduled sync;
                          --delete-gist also deletes the gist and local sync files
  status                  show installation and last known state

works on macOS (launchd), Linux (crontab) and Windows (Task Scheduler).
"""


class SyncError(Exception):
    """A human-readable failure that should exit non-zero."""


# ---------------------------------------------------------------------------
# Platform and interpreter
# ---------------------------------------------------------------------------

def platform_name():
    """Return 'macos', 'linux' or 'windows'; TOKENDASH_PLATFORM overrides."""
    override = os.environ.get("TOKENDASH_PLATFORM")
    if override:
        name = override.strip().lower()
        if name == "mac":
            name = "macos"
        if name in ("macos", "linux", "windows"):
            return name
        raise SyncError(
            "Unsupported platform %r. Use `build --out FILE` and paste the file "
            "into the dashboard instead." % override)
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform.startswith("win") or os.name == "nt":
        return "windows"
    raise SyncError(
        "Unsupported platform %r. Use `build --out FILE` and paste the file "
        "into the dashboard instead." % sys.platform)


_PYTHON_BIN_CACHE = {}


def _xcode_ok(xcode_bin):
    try:
        proc = subprocess.run([xcode_bin, "-p"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _system_python_ok(python_path):
    try:
        proc = subprocess.run(
            [python_path, "-c", "import sys; print(sys.version_info >= (3, 8))"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if proc.returncode != 0:
        return False
    return proc.stdout.decode("utf-8", "replace").strip() == "True"


def python_bin():
    """Interpreter to put in the statusLine command and the schedule.

    On macOS the system python is used only when the command line tools are
    present, because running /usr/bin/python3 without them opens an install
    prompt. The result is cached per environment override.
    """
    plat = platform_name()
    xcode_bin = os.environ.get("TOKENDASH_XCODE_SELECT") or "xcode-select"
    system_py = os.environ.get("TOKENDASH_SYSTEM_PYTHON") or "/usr/bin/python3"
    key = (plat, xcode_bin, system_py)
    if key in _PYTHON_BIN_CACHE:
        return _PYTHON_BIN_CACHE[key]
    result = sys.executable
    if (plat == "macos" and os.path.exists(system_py) and _xcode_ok(xcode_bin) and
            _system_python_ok(system_py)):
        result = "/usr/bin/python3"
    _PYTHON_BIN_CACHE[key] = result
    return result


# ---------------------------------------------------------------------------
# Paths and small helpers
# ---------------------------------------------------------------------------

def home_dir():
    return os.path.abspath(os.environ.get("TOKENDASH_HOME") or
                           os.path.join(os.path.expanduser("~"), ".claude-token-dashboard"))


def claude_config_dir():
    return os.path.abspath(os.environ.get("CLAUDE_CONFIG_DIR") or
                           os.path.join(os.path.expanduser("~"), ".claude"))


def launch_dir():
    return os.path.abspath(os.environ.get("TOKENDASH_LAUNCH_DIR") or
                           os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents"))


def plist_path():
    return os.path.join(launch_dir(), LABEL + ".plist")


def launchctl_bin():
    return os.environ.get("TOKENDASH_LAUNCHCTL") or "launchctl"


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def atomic_write(path, data, mode=0o600):
    """Write bytes or text atomically with the given mode."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def iso_utc(ts):
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(value):
    if not isinstance(value, str) or not value:
        return None
    s = value.strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    try:
        return dt.timestamp()
    except Exception:
        return None


def _num(value):
    if isinstance(value, bool) or value is None:
        return 0
    try:
        f = float(value)
    except Exception:
        return 0
    if f != f or f in (float("inf"), float("-inf")):
        return 0
    return max(0, int(f))


def _first_line(text):
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line[:300]
    return ""


def _load_config(home):
    cfg = read_json(os.path.join(home, "config.json"), {})
    return cfg if isinstance(cfg, dict) else {}


def _config_file_is_ours(path):
    """True when config.json is missing or is a config this tool could have written."""
    if not os.path.exists(path):
        return True
    try:
        with open(path, "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
    except Exception:
        return False
    if not isinstance(cfg, dict):
        return False
    if not set(cfg.keys()).issubset(set(CONFIG_KEYS)):
        return False
    if "tool" in cfg and cfg.get("tool") != TOOL_NAME:
        return False
    return True


def _sync_file_is_ours(path):
    if not os.path.exists(path):
        return True
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return False
    return b"Claude Token Dashboard" in data


def _foreign_home_files(home):
    problems = []
    config_path = os.path.join(home, "config.json")
    sync_path = os.path.join(home, "sync.py")
    if os.path.exists(config_path) and not _config_file_is_ours(config_path):
        problems.append(config_path)
    if os.path.exists(sync_path) and not _sync_file_is_ours(sync_path):
        problems.append(sync_path)
    return problems


def _save_config(home, config):
    atomic_write(os.path.join(home, "config.json"),
                 json.dumps(config, indent=2, sort_keys=True) + "\n", 0o600)


def _truncate_log(home):
    path = os.path.join(home, "sync.log")
    try:
        if os.path.getsize(path) > LOG_MAX_BYTES:
            with open(path, "wb"):
                pass
    except OSError:
        pass


# ---------------------------------------------------------------------------
# statusline
# ---------------------------------------------------------------------------

def _format_pct(value):
    try:
        f = float(value)
    except Exception:
        return None
    if f != f:
        return None
    if f == int(f):
        return str(int(f))
    return "%.1f" % f


def _window_from_input(window):
    if not isinstance(window, dict):
        return None
    pct = window.get("used_percentage")
    if isinstance(pct, bool) or not isinstance(pct, (int, float)):
        return None
    pct = max(0.0, min(100.0, float(pct)))
    resets = window.get("resets_at")
    if isinstance(resets, bool) or not isinstance(resets, (int, float)):
        resets = None
    return {"used_percentage": pct, "resets_at": resets}


def _statusline_work(text):
    home = home_dir()
    limits_path = os.path.join(home, "limits.json")
    previous = read_json(limits_path, None)

    model_name = "Claude"
    rate_limits = None
    try:
        data = json.loads(text) if text and text.strip() else None
    except Exception:
        data = None
    if isinstance(data, dict):
        model = data.get("model")
        if isinstance(model, dict):
            name = model.get("display_name")
            if isinstance(name, str) and name.strip():
                model_name = name.strip()
        rl = data.get("rate_limits")
        if "rate_limits" in data and isinstance(rl, dict):
            rate_limits = rl

    saved = None
    if rate_limits is not None:
        now = time.time()
        prev_five = previous.get("five_hour") if isinstance(previous, dict) else None
        prev_seven = previous.get("seven_day") if isinstance(previous, dict) else None

        def resolve(key, prev_window):
            fresh = _window_from_input(rate_limits.get(key))
            if fresh is not None:
                return fresh
            if isinstance(prev_window, dict):
                resets = prev_window.get("resets_at")
                pct = prev_window.get("used_percentage")
                if (isinstance(resets, (int, float)) and not isinstance(resets, bool) and
                        resets > now and isinstance(pct, (int, float)) and
                        not isinstance(pct, bool)):
                    return {"used_percentage": pct, "resets_at": resets}
            return None

        saved = {
            "five_hour": resolve("five_hour", prev_five),
            "seven_day": resolve("seven_day", prev_seven),
            "savedAt": iso_utc(now),
        }
        atomic_write(limits_path, json.dumps(saved, separators=(",", ":")), 0o600)

    shown = saved if saved is not None else previous
    parts = [model_name]
    now_display = time.time()

    def visible(window):
        if not isinstance(window, dict):
            return None
        resets = window.get("resets_at")
        if (isinstance(resets, (int, float)) and not isinstance(resets, bool) and
                resets <= now_display):
            return None
        return window

    if isinstance(shown, dict):
        five = visible(shown.get("five_hour"))
        seven = visible(shown.get("seven_day"))
        if isinstance(five, dict):
            pct = _format_pct(five.get("used_percentage"))
            if pct is not None:
                parts.append("5h %s%%" % pct)
        if isinstance(seven, dict):
            pct = _format_pct(seven.get("used_percentage"))
            if pct is not None:
                parts.append("week %s%%" % pct)
    return " | ".join(parts)


def cmd_statusline(stdin_text=None):
    """Print one short status line. Never raises, always returns 0."""
    try:
        if stdin_text is None:
            if sys.stdin.isatty():
                stdin_text = ""
            else:
                buf = getattr(sys.stdin, "buffer", None)
                if buf is not None:
                    stdin_text = buf.read().decode("utf-8", errors="replace")
                else:
                    stdin_text = sys.stdin.read()
    except Exception:
        stdin_text = ""
    line = "Claude"
    try:
        line = _statusline_work(stdin_text)
    except Exception:
        pass
    try:
        print(line)
    except Exception:
        pass
    return 0


# ---------------------------------------------------------------------------
# Usage scanning
# ---------------------------------------------------------------------------

def collect_entries(config_dir=None, now=None):
    """Scan transcript files and return deduplicated usage entries."""
    if now is None:
        now = time.time()
    if config_dir is None:
        config_dir = claude_config_dir()
    projects = os.path.join(config_dir, "projects")
    min_mtime = now - SCAN_DAYS * 86400
    cutoff = now - KEEP_DAYS * 86400

    files = []
    try:
        for root, _dirs, names in os.walk(projects):
            for name in names:
                if name.endswith(".jsonl"):
                    files.append(os.path.join(root, name))
    except Exception:
        return []
    files.sort()

    seen = {}
    anon = 0
    for path in files:
        try:
            if os.path.getmtime(path) < min_mtime:
                continue
        except OSError:
            continue
        try:
            fh = open(path, "rb")
        except OSError:
            continue
        try:
            with fh:
                for raw in fh:
                    if b'"usage"' not in raw:
                        continue
                    try:
                        obj = json.loads(raw.decode("utf-8", "replace"))
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    msg = obj.get("message")
                    if not isinstance(msg, dict):
                        continue
                    usage = msg.get("usage")
                    if not isinstance(usage, dict):
                        continue
                    model = msg.get("model")
                    if not isinstance(model, str):
                        model = ""
                    if model == "<synthetic>":
                        continue
                    ts = parse_ts(obj.get("timestamp"))
                    if ts is None or ts < cutoff:
                        continue
                    session = obj.get("sessionId")
                    if not isinstance(session, str) or not session:
                        session = "unknown"
                    mid = msg.get("id")
                    if isinstance(mid, str) and mid:
                        rid = obj.get("requestId")
                        if not isinstance(rid, str):
                            rid = "" if rid is None else str(rid)
                        key = ("m", mid, rid)
                    else:
                        anon += 1
                        key = ("a", path, anon)
                    entry = {
                        "ts": ts,
                        "session": session,
                        "model": _safe_model(model),
                        "input": _num(usage.get("input_tokens")),
                        "output": _num(usage.get("output_tokens")),
                        "cc": _num(usage.get("cache_creation_input_tokens")),
                        "cr": _num(usage.get("cache_read_input_tokens")),
                    }
                    old = seen.get(key)
                    if old is None or entry["output"] > old["output"]:
                        seen[key] = entry
        except OSError:
            continue
    return sorted(seen.values(), key=lambda e: (e["ts"], e["model"], e["session"]))


def _safe_model(name):
    """Keep only a plain claude-* model name; drop vendor prefixes and regions."""
    if not isinstance(name, str):
        return "other"
    match = re.search(r"claude-[a-z0-9.-]+", name.lower())
    if not match:
        return "other"
    return match.group(0)


def _accum(container, entry):
    container["i"] += entry["input"]
    container["o"] += entry["output"]
    container["cc"] += entry["cc"]
    container["cr"] += entry["cr"]
    model = container["models"].setdefault(entry["model"], [0, 0, 0, 0])
    model[0] += entry["input"]
    model[1] += entry["output"]
    model[2] += entry["cc"]
    model[3] += entry["cr"]


def _breakdown(models):
    out = []
    for name in sorted(models):
        i, o, cc, cr = models[name]
        out.append({
            "modelName": name,
            "inputTokens": i,
            "outputTokens": o,
            "cacheCreationTokens": cc,
            "cacheReadTokens": cr,
        })
    return out


def _load_limits(home, now):
    """Return (payload limits object or None, five-hour resets epoch or None)."""
    raw = read_json(os.path.join(home, "limits.json"), None)
    if not isinstance(raw, dict):
        return None, None
    saved_at = raw.get("savedAt")
    if not isinstance(saved_at, str) or not saved_at:
        saved_at = iso_utc(now)

    def convert(key):
        window = raw.get(key)
        if not isinstance(window, dict):
            return None, None
        pct = window.get("used_percentage")
        resets = window.get("resets_at")
        if isinstance(pct, bool) or not isinstance(pct, (int, float)):
            return None, None
        if isinstance(resets, bool) or not isinstance(resets, (int, float)):
            return None, None
        if resets <= now:
            return None, None
        value = int(pct) if float(pct) == int(pct) else round(float(pct), 2)
        return {"usedPercentage": value, "resetsAt": iso_utc(resets)}, float(resets)

    five, five_resets = convert("five_hour")
    seven, _seven_resets = convert("seven_day")
    return {"savedAt": saved_at, "fiveHour": five, "sevenDay": seven}, five_resets


def _make_blocks(entries, five_resets, now):
    window = None
    if five_resets is not None and five_resets > now:
        window = (five_resets - WINDOW_SECONDS, five_resets)
    else:
        start = None
        end = None
        for entry in entries:
            ts = entry["ts"]
            if start is None:
                start = ts
                end = start + WINDOW_SECONDS
            elif ts >= end:
                start = ts
                end = start + WINDOW_SECONDS
        if start is not None and end > now:
            window = (start, end)
    if window is None:
        return []
    start, end = window
    if end <= now:
        return []

    acc = {"i": 0, "o": 0, "cc": 0, "cr": 0, "models": {}}
    for entry in entries:
        if start <= entry["ts"] < end:
            _accum(acc, entry)
    total = acc["i"] + acc["o"] + acc["cc"] + acc["cr"]
    block_id = hashlib.sha256(("%d-%d" % (int(start), int(end))).encode("utf-8")).hexdigest()[:16]
    return [{
        "id": block_id,
        "startTime": iso_utc(start),
        "endTime": iso_utc(end),
        "isActive": True,
        "isGap": False,
        "tokenCounts": {
            "inputTokens": acc["i"],
            "outputTokens": acc["o"],
            "cacheCreationInputTokens": acc["cc"],
            "cacheReadInputTokens": acc["cr"],
        },
        "totalTokens": total,
        "models": sorted(acc["models"].keys()),
        "modelBreakdowns": _breakdown(acc["models"]),
    }]


def build_payload(home=None, config_dir=None, now=None):
    """Build the JSON payload from local data. No network access."""
    if now is None:
        now = time.time()
    if home is None:
        home = home_dir()
    if config_dir is None:
        config_dir = claude_config_dir()

    entries = collect_entries(config_dir=config_dir, now=now)
    limits_obj, five_resets = _load_limits(home, now)

    days = {}
    sessions = {}
    for entry in entries:
        day = datetime.fromtimestamp(entry["ts"]).strftime("%Y-%m-%d")
        bucket = days.setdefault(day, {"i": 0, "o": 0, "cc": 0, "cr": 0, "models": {}})
        _accum(bucket, entry)
        sess = sessions.setdefault(entry["session"], {
            "first": entry["ts"], "last": entry["ts"],
            "i": 0, "o": 0, "cc": 0, "cr": 0, "models": {},
        })
        _accum(sess, entry)
        if entry["ts"] < sess["first"]:
            sess["first"] = entry["ts"]
        if entry["ts"] > sess["last"]:
            sess["last"] = entry["ts"]

    daily = []
    for period in sorted(days):
        d = days[period]
        daily.append({
            "period": period,
            "inputTokens": d["i"],
            "outputTokens": d["o"],
            "cacheCreationTokens": d["cc"],
            "cacheReadTokens": d["cr"],
            "totalTokens": d["i"] + d["o"] + d["cc"] + d["cr"],
            "modelBreakdowns": _breakdown(d["models"]),
        })

    session_list = []
    for real_id, s in sorted(sessions.items(), key=lambda item: (-item[1]["last"], item[0])):
        short_id = hashlib.sha256(real_id.encode("utf-8")).hexdigest()[:8]
        session_list.append({
            "sessionId": short_id,
            "firstActivity": iso_utc(s["first"]),
            "lastActivity": iso_utc(s["last"]),
            "inputTokens": s["i"],
            "outputTokens": s["o"],
            "cacheCreationTokens": s["cc"],
            "cacheReadTokens": s["cr"],
            "totalTokens": s["i"] + s["o"] + s["cc"] + s["cr"],
            "modelBreakdowns": _breakdown(s["models"]),
        })

    return {
        "claudeTokenDashSync": 1,
        "generatedAt": iso_utc(now),
        "limits": limits_obj,
        "daily": daily,
        "sessions": session_list,
        "blocks": _make_blocks(entries, five_resets, now),
    }


def _payload_hash(payload):
    copy = dict(payload)
    copy.pop("generatedAt", None)
    blob = json.dumps(copy, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# build / push
# ---------------------------------------------------------------------------

def cmd_build(args):
    out_path = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--out":
            if i + 1 >= len(args):
                raise SyncError("--out needs a file path.")
            out_path = args[i + 1]
            i += 2
        elif arg.startswith("--out="):
            out_path = arg[len("--out="):]
            i += 1
        else:
            raise SyncError("unknown option for build: %s" % arg)
    payload = build_payload(config_dir=_config_dir_for(_load_config(home_dir())))
    text = json.dumps(payload, separators=(",", ":"))
    if out_path:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
        atomic_write(out_path, text + "\n", 0o644)
        print("Wrote %s (%d bytes)" % (out_path, len(text) + 1))
    else:
        print(text)
    return 0


def _gh_path(config):
    env = os.environ.get("TOKENDASH_GH")
    if env:
        return env
    stored = config.get("ghPath") if isinstance(config, dict) else None
    if isinstance(stored, str) and stored and _binary_exists(stored):
        return stored
    return shutil.which("gh")


def _config_dir_for(config):
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        return os.path.abspath(env)
    stored = config.get("claudeConfigDir") if isinstance(config, dict) else None
    if isinstance(stored, str) and stored:
        return os.path.abspath(stored)
    return None


# Windows hides child consoles only when os.name is nt; elsewhere it is a no-op.
WIN_NO_WINDOW = ({"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
                 if os.name == "nt" else {})


def _gh_call(gh, args, body=None):
    """Run gh with JSON on stdin. The body is never placed in argv."""
    kwargs = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 60,
    }
    kwargs.update(WIN_NO_WINDOW)
    if body is not None:
        kwargs["input"] = json.dumps(body, separators=(",", ":"))
    else:
        kwargs["stdin"] = subprocess.DEVNULL
    try:
        return subprocess.run([gh] + list(args), **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SyncError("could not run gh (%s): %s" % (gh, exc))


def _log_line(home, message):
    """Append one line to sync.log, used when stdout is unavailable."""
    try:
        _ensure_dir(home)
        with open(os.path.join(home, "sync.log"), "a", encoding="utf-8") as fh:
            fh.write("%s %s\n" % (iso_utc(time.time()), message))
    except Exception:
        pass


def _ensure_dir(path, mode=0o700):
    if not os.path.isdir(path):
        os.makedirs(path, mode=mode, exist_ok=True)
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _emit(home, message, log_message=None):
    """Print, or append to sync.log when there is no stdout (pythonw)."""
    if sys.stdout is None:
        _log_line(home, log_message if log_message is not None else message)
        return
    try:
        print(message)
    except Exception:
        _log_line(home, log_message if log_message is not None else message)


def _gh_api_args(method, path, body=None):
    args = ["api", "--hostname", "github.com", "--method", method, path]
    if body is not None:
        args.extend(["--input", "-"])
    return args


def _is_http_404(text):
    return re.search(r"HTTP 404", text or "") is not None


def cmd_push(args):
    if args:
        raise SyncError("push takes no arguments.")
    home = home_dir()
    _truncate_log(home)
    config = _load_config(home)
    now = time.time()
    payload = build_payload(home=home, config_dir=_config_dir_for(config), now=now)
    digest = _payload_hash(payload)
    gist_id = config.get("gistId")
    last_upload = config.get("lastUploadAt")
    has_entries = any(d.get("totalTokens") for d in payload["daily"])

    if (isinstance(gist_id, str) and gist_id and
            config.get("lastPayloadHash") == digest and
            isinstance(last_upload, (int, float)) and
            0 <= now - last_upload < SKIP_SECONDS):
        _emit(home, "Nothing changed since the last upload; skipping.")
        return 0

    if (isinstance(gist_id, str) and gist_id and not has_entries and
            config.get("lastHadEntries")):
        _emit(home, "No usage entries found; keeping the existing gist data and skipping.")
        return 0

    gh = _gh_path(config)
    if not gh:
        raise SyncError("gh CLI not found. Install it or set TOKENDASH_GH.")
    text = json.dumps(payload, separators=(",", ":"))

    if not isinstance(gist_id, str) or not gist_id:
        body = {
            "description": GIST_DESC,
            "public": False,
            "files": {GIST_FILE: {"content": text}},
        }
        proc = _gh_call(gh, _gh_api_args("POST", "/gists", body), body)
        if proc.returncode != 0:
            raise SyncError("could not create the gist: %s" %
                            (_first_line(proc.stderr) or "gh exited with status %d" % proc.returncode))
        try:
            created = json.loads(proc.stdout)
            new_id = created["id"]
        except Exception:
            raise SyncError("could not read the new gist id from gh output.")
        if not isinstance(new_id, str) or not new_id:
            raise SyncError("gh returned an empty gist id.")
        config["gistId"] = new_id
        _emit(home, "Created secret gist: %s" % new_id, "Created the secret gist.")
    else:
        body = {"files": {GIST_FILE: {"content": text}}}
        proc = _gh_call(gh, _gh_api_args("PATCH", "/gists/" + gist_id, body), body)
        if proc.returncode != 0:
            combined = (proc.stderr or "") + "\n" + (proc.stdout or "")
            if _is_http_404(combined):
                raise SyncError(
                    "gist %s was not found (it was deleted?). Not creating a new one. "
                    "Remove gistId from config.json or run uninstall --delete-gist to start over." %
                    gist_id)
            raise SyncError("could not update the gist: %s" %
                            (_first_line(proc.stderr) or "gh exited with status %d" % proc.returncode))
        _emit(home, "Updated gist %s." % gist_id, "Updated the gist.")

    config["lastUploadAt"] = time.time()
    config["lastPayloadHash"] = digest
    config["lastHadEntries"] = bool(has_entries)
    _save_config(home, config)
    return 0


# ---------------------------------------------------------------------------
# install / uninstall / status
# ---------------------------------------------------------------------------

def _single_quote(text):
    return "'" + text.replace("'", "'\\''") + "'"


def crontab_bin():
    return os.environ.get("TOKENDASH_CRONTAB") or "crontab"


def schtasks_bin():
    return os.environ.get("TOKENDASH_SCHTASKS") or "schtasks"


def _binary_exists(path):
    if os.path.sep in path or (os.path.altsep and os.path.altsep in path):
        return os.path.exists(path)
    return shutil.which(path) is not None


def _windows_python():
    exe = sys.executable
    candidate = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.exists(candidate):
        return candidate
    return exe


def _is_default_home(home):
    default = os.path.abspath(os.path.join(os.path.expanduser("~"), ".claude-token-dashboard"))
    return os.path.abspath(home) == default


def windows_task_arguments(home, dest):
    parts = ['"%s"' % dest]
    if not _is_default_home(home):
        parts.extend(["--home", '"%s"' % home])
    parts.append("push")
    return " ".join(parts)


def windows_task_command(home, dest):
    return '"%s" %s' % (_windows_python(), windows_task_arguments(home, dest))


def statusline_command(dest, home=None):
    if home is None:
        home = home_dir()
    if platform_name() == "windows":
        forward = dest.replace("\\", "/")
        exe = "py -3" if shutil.which("py") else "python"
        parts = [exe, '"%s"' % forward]
        if not _is_default_home(home):
            parts.extend(["--home", '"%s"' % home])
        parts.append("statusline")
        return " ".join(parts)
    parts = [_single_quote(python_bin()), _single_quote(dest)]
    if not _is_default_home(home):
        parts.extend(["--home", _single_quote(home)])
    parts.append("statusline")
    return " ".join(parts)


def is_ours_statusline(value, dest):
    if not isinstance(value, dict):
        return False
    if value.get("type") != "command":
        return False
    command = value.get("command")
    if not isinstance(command, str):
        return False
    if command == statusline_command(dest):
        return True
    if "sync.py" not in command or "statusline" not in command:
        return False
    norm = command.replace("\\", "/")
    target = dest.replace("\\", "/")
    if target not in norm:
        return False
    stripped = command.strip()
    if not stripped:
        return False
    first = stripped.split()[0].strip('"').replace("\\", "/").rsplit("/", 1)[-1].lower()
    return first in ("py", "py.exe") or "python" in first


def _cron_line(home, dest):
    parts = ["TOKENDASH_HOME=" + shlex.quote(home)]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        parts.append("CLAUDE_CONFIG_DIR=" + shlex.quote(os.environ["CLAUDE_CONFIG_DIR"]))
    if os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        parts.append("DBUS_SESSION_BUS_ADDRESS=" +
                     shlex.quote(os.environ["DBUS_SESSION_BUS_ADDRESS"]))
    parts.extend([
        shlex.quote(python_bin()),
        shlex.quote(dest),
        "push",
        ">>",
        shlex.quote(os.path.join(home, "sync.log")),
        "2>&1",
    ])
    command = " ".join(parts).replace("%", "\\%")
    return "*/5 * * * * %s %s" % (command, CRON_MARKER)


def _cron_lines_without_ours(text):
    return [line for line in text.split("\n")
            if not line.rstrip().endswith(CRON_MARKER)]


def _crontab_read(binary):
    try:
        proc = subprocess.run([binary, "-l"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=60, **WIN_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SyncError("could not run crontab (%s): %s" % (binary, exc))
    if proc.returncode == 0:
        return proc.stdout.decode("utf-8", "surrogateescape")
    stderr = proc.stderr.decode("utf-8", "replace")
    stdout = proc.stdout.decode("utf-8", "replace")
    combined = stderr + "\n" + stdout
    lower = combined.lower()
    if proc.returncode == 1 and ("no crontab" in lower or
                                 ("can't open" in lower and "no such file" in lower)):
        return ""
    raise SyncError("could not read the current crontab: %s" %
                    (_first_line(stderr) or _first_line(stdout) or
                     "crontab exited with status %d" % proc.returncode))


def _crontab_write(binary, text):
    try:
        proc = subprocess.run([binary, "-"],
                              input=text.encode("utf-8", "surrogateescape"),
                              stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=60, **WIN_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SyncError("could not run crontab (%s): %s" % (binary, exc))
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", "replace")
        stdout = proc.stdout.decode("utf-8", "replace")
        raise SyncError("could not update the crontab: %s" %
                        (_first_line(stderr) or _first_line(stdout) or
                         "crontab exited with status %d" % proc.returncode))


def _schtasks_installed(binary):
    try:
        proc = subprocess.run([binary, "/Query", "/TN", TASK_NAME],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, encoding="utf-8",
                              errors="replace", timeout=60, **WIN_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _install_launchd(home, dest):
    log_path = os.path.join(home, "sync.log")
    env = {"TOKENDASH_HOME": home}
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        env["CLAUDE_CONFIG_DIR"] = os.environ["CLAUDE_CONFIG_DIR"]
    plist_data = {
        "Label": LABEL,
        "ProgramArguments": [python_bin(), dest, "push"],
        "StartInterval": 300,
        "RunAtLoad": True,
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
        "EnvironmentVariables": env,
    }
    target = plist_path()
    os.makedirs(launch_dir(), exist_ok=True)
    atomic_write(target, plistlib.dumps(plist_data, fmt=plistlib.FMT_XML), 0o644)

    launchctl = launchctl_bin()
    domain = "gui/%d" % os.getuid()
    service = domain + "/" + LABEL
    try:
        check = subprocess.run([launchctl, "print", service], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=60, **WIN_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SyncError("could not run launchctl: %s" % exc)
    if check.returncode == 0:
        subprocess.run([launchctl, "bootout", service], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
                       **WIN_NO_WINDOW)
    try:
        boot = subprocess.run([launchctl, "bootstrap", domain, target],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, encoding="utf-8",
                              errors="replace", timeout=60, **WIN_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SyncError("could not run launchctl: %s" % exc)
    if boot.returncode != 0:
        message = _first_line(boot.stderr) or _first_line(boot.stdout)
        if "already" not in message.lower():
            raise SyncError("launchctl bootstrap failed: %s" %
                            (message or "exit status %d" % boot.returncode))
    print("Installed launchd job (%s), runs push every 300 seconds." % LABEL)


def _install_cron(home, dest):
    binary = crontab_bin()
    line = _cron_line(home, dest)
    if not _binary_exists(binary):
        print("crontab is not installed. To run the sync every 5 minutes, "
              "add this line to your crontab:")
        print(line)
        return
    text = _crontab_read(binary)
    lines = _cron_lines_without_ours(text)
    if lines and lines[-1] == "":
        lines = lines[:-1]
    lines.append(line)
    lines.append("")
    _crontab_write(binary, "\n".join(lines))
    print("Installed cron job, runs push every 5 minutes.")


def windows_task_xml(home, dest, now=None):
    """Task Scheduler XML that runs on battery and repeats every 5 minutes."""
    from xml.sax.saxutils import escape
    if now is None:
        now = time.time()
    start = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now))
    command = escape(_windows_python())
    arguments = escape(windows_task_arguments(home, dest))
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        '  <RegistrationInfo>\n'
        '    <Description>Claude Token Dashboard usage sync</Description>\n'
        '  </RegistrationInfo>\n'
        '  <Triggers>\n'
        '    <TimeTrigger>\n'
        '      <Repetition>\n'
        '        <Interval>PT5M</Interval>\n'
        '        <StopAtDurationEnd>false</StopAtDurationEnd>\n'
        '      </Repetition>\n'
        '      <StartBoundary>%s</StartBoundary>\n'
        '      <Enabled>true</Enabled>\n'
        '    </TimeTrigger>\n'
        '  </Triggers>\n'
        '  <Principals>\n'
        '    <Principal id="Author">\n'
        '      <LogonType>InteractiveToken</LogonType>\n'
        '      <RunLevel>LeastPrivilege</RunLevel>\n'
        '    </Principal>\n'
        '  </Principals>\n'
        '  <Settings>\n'
        '    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n'
        '    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n'
        '    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n'
        '    <StartWhenAvailable>true</StartWhenAvailable>\n'
        '    <ExecutionTimeLimit>PT5M</ExecutionTimeLimit>\n'
        '    <Enabled>true</Enabled>\n'
        '  </Settings>\n'
        '  <Actions Context="Author">\n'
        '    <Exec>\n'
        '      <Command>%s</Command>\n'
        '      <Arguments>%s</Arguments>\n'
        '    </Exec>\n'
        '  </Actions>\n'
        '</Task>\n' % (start, command, arguments))


def _install_schtasks(home, dest):
    binary = schtasks_bin()
    xml_text = windows_task_xml(home, dest)
    fd, xml_path = tempfile.mkstemp(prefix="tokendash-task-", suffix=".xml")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(xml_text.encode("utf-16"))
        try:
            proc = subprocess.run(
                [binary, "/Create", "/XML", xml_path, "/TN", TASK_NAME, "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", timeout=60, **WIN_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SyncError("could not run schtasks (%s): %s" % (binary, exc))
    finally:
        try:
            os.unlink(xml_path)
        except OSError:
            pass
    if proc.returncode != 0:
        raise SyncError("schtasks /Create failed: %s" %
                        (_first_line(proc.stderr) or _first_line(proc.stdout) or
                         "schtasks exited with status %d" % proc.returncode))
    print("Installed scheduled task %s, runs push every 5 minutes." % TASK_NAME)


def install_schedule(home, dest):
    plat = platform_name()
    if plat == "macos":
        _install_launchd(home, dest)
    elif plat == "linux":
        _install_cron(home, dest)
    else:
        _install_schtasks(home, dest)


def _remove_launchd(home):
    target = plist_path()
    launchctl = launchctl_bin()
    domain = "gui/%d" % os.getuid()
    try:
        subprocess.run([launchctl, "bootout", domain + "/" + LABEL], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
                       **WIN_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        pass
    if os.path.exists(target):
        try:
            os.remove(target)
            print("Removed %s." % target)
        except OSError as exc:
            raise SyncError("could not remove %s: %s" % (target, exc))
    else:
        print("No LaunchAgent plist found; nothing to unload.")


def _remove_cron():
    binary = crontab_bin()
    if not _binary_exists(binary):
        print("crontab is not installed; no cron job to remove.")
        return
    text = _crontab_read(binary)
    lines = text.split("\n")
    kept = _cron_lines_without_ours(text)
    if len(kept) == len(lines):
        print("No cron job found; nothing to remove.")
        return
    _crontab_write(binary, "\n".join(kept))
    print("Removed cron job.")


def _remove_schtasks():
    binary = schtasks_bin()
    if not _schtasks_installed(binary):
        print("No scheduled task found; nothing to remove.")
        return
    try:
        proc = subprocess.run([binary, "/Delete", "/F", "/TN", TASK_NAME],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, encoding="utf-8",
                              errors="replace", timeout=60, **WIN_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SyncError("could not run schtasks (%s): %s" % (binary, exc))
    if proc.returncode != 0:
        raise SyncError("schtasks /Delete failed: %s" %
                        (_first_line(proc.stderr) or _first_line(proc.stdout) or
                         "schtasks exited with status %d" % proc.returncode))
    print("Removed scheduled task %s." % TASK_NAME)


def remove_schedule(home):
    plat = platform_name()
    if plat == "macos":
        _remove_launchd(home)
    elif plat == "linux":
        _remove_cron()
    else:
        _remove_schtasks()


def schedule_installed(home):
    plat = platform_name()
    if plat == "macos":
        return os.path.exists(plist_path())
    if plat == "linux":
        binary = crontab_bin()
        if not _binary_exists(binary):
            return False
        try:
            text = _crontab_read(binary)
        except SyncError:
            return False
        return any(line.rstrip().endswith(CRON_MARKER) for line in text.split("\n"))
    return _schtasks_installed(schtasks_bin())


def schedule_description(home, dest):
    plat = platform_name()
    if plat == "macos":
        return "launchd job %s at %s, runs push every 300 seconds" % (LABEL, plist_path())
    if plat == "linux":
        return "crontab line (%s)" % _cron_line(home, dest)
    return "scheduled task %s (%s)" % (TASK_NAME, windows_task_command(home, dest))


def _backup_file(path, data):
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    backup = "%s.bak-%s" % (path, stamp)
    n = 1
    while os.path.exists(backup):
        backup = "%s.bak-%s-%d" % (path, stamp, n)
        n += 1
    mode = 0o600
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        pass
    atomic_write(backup, data, mode)
    return backup


def _write_settings(real_path, original_bytes, new_bytes):
    """Write settings.json bytes with a backup next to the real target."""
    if original_bytes is not None:
        backup = _backup_file(real_path, original_bytes)
        mode = stat.S_IMODE(os.stat(real_path).st_mode)
    else:
        backup = None
        mode = 0o600
    atomic_write(real_path, new_bytes, mode)
    return backup


def _read_settings_fresh(settings_path, strict=True):
    """Re-read the file, following symlinks. Returns (real, bytes or None, parsed)."""
    real = os.path.realpath(settings_path)
    if not os.path.exists(real):
        return real, None, {}
    try:
        with open(real, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise SyncError("could not read Claude settings.json: %s" % exc)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:
        if strict:
            raise SyncError("Claude settings.json is not valid JSON. Refusing to change anything.")
        return real, raw, None
    if not isinstance(parsed, dict):
        if strict:
            raise SyncError("Claude settings.json is not a JSON object. Refusing to change anything.")
        return real, raw, None
    return real, raw, parsed


def _apply_statusline(settings_path, dest):
    """Re-read settings.json and add our statusLine just before writing."""
    real, raw, parsed = _read_settings_fresh(settings_path)
    if not isinstance(parsed, dict):
        raise SyncError("Claude settings.json is not a JSON object. Refusing to change anything.")
    existing = parsed.get("statusLine")
    if existing is not None:
        if is_ours_statusline(existing, dest):
            return "ours", None
        return "foreign", None
    parsed["statusLine"] = {"type": "command", "command": statusline_command(dest)}
    new_bytes = (json.dumps(parsed, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    backup = _write_settings(real, raw, new_bytes)
    return "added", backup


def _remove_statusline(settings_path, dest):
    """Re-read settings.json and remove only our statusLine just before writing."""
    real, raw, parsed = _read_settings_fresh(settings_path, strict=False)
    if parsed is None:
        return "invalid", None
    if "statusLine" not in parsed:
        return "none", None
    if not is_ours_statusline(parsed.get("statusLine"), dest):
        return "foreign", None
    del parsed["statusLine"]
    new_bytes = (json.dumps(parsed, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    backup = _write_settings(real, raw, new_bytes)
    return "removed", backup


def _check_gh_present(config):
    gh = os.environ.get("TOKENDASH_GH")
    if not gh:
        stored = config.get("ghPath")
        if isinstance(stored, str) and stored and _binary_exists(stored):
            gh = stored
        else:
            gh = shutil.which("gh")
    if not gh or not _binary_exists(gh):
        raise SyncError(
            "gh CLI not found. Install it: macOS: brew install gh; "
            "Windows: winget install GitHub.cli; Linux: https://cli.github.com "
            "(or set TOKENDASH_GH).")
    return gh


def _run_gh_auth_status(gh, extra):
    try:
        return subprocess.run([gh, "auth", "status"] + extra + ["--hostname", "github.com"],
                              stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, encoding="utf-8", errors="replace", timeout=60,
                              **WIN_NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SyncError("could not run gh (%s): %s" % (gh, exc))


def _check_gh_auth(gh):
    proc = _run_gh_auth_status(gh, ["--active"])
    if proc.returncode != 0:
        combined = ((proc.stderr or "") + "\n" + (proc.stdout or "")).lower()
        if re.search(r"unknown flag|flag provided but not defined|unknown shorthand|unknown option", combined):
            proc = _run_gh_auth_status(gh, [])
    if proc.returncode != 0:
        raise SyncError("gh is not authenticated. Run: gh auth login")
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    scopes_lines = [line for line in combined.splitlines() if "scopes" in line.lower()]
    if not scopes_lines:
        return
    for line in scopes_lines:
        if re.search(r"(?<![A-Za-z0-9_])gist(?![A-Za-z0-9_])", line):
            return
    raise SyncError(
        "gh token is missing the gist scope. Run: gh auth refresh -h github.com -s gist")


def _check_install(args):
    dry_run = False
    for arg in args:
        if arg == "--dry-run":
            dry_run = True
        else:
            raise SyncError("unknown option for install: %s" % arg)

    platform_name()

    home = home_dir()
    foreign = _foreign_home_files(home)
    if foreign:
        raise SyncError(
            "The folder %s already has %s that was not created by Claude Token Dashboard. "
            "Move it away or pick another home folder with --home, then run install again." %
            (home, " and ".join(foreign)))

    if platform_name() == "linux":
        binary = crontab_bin()
        if _binary_exists(binary):
            _crontab_read(binary)

    claude_dir = claude_config_dir()
    if not os.path.isdir(claude_dir):
        raise SyncError(
            "Claude Code folder not found at %s. Install Claude Code and use it once, "
            "then run this again." % claude_dir)

    settings_path = os.path.join(claude_dir, "settings.json")
    settings = None
    original_bytes = None
    if os.path.exists(settings_path):
        try:
            with open(settings_path, "rb") as fh:
                original_bytes = fh.read()
            settings = json.loads(original_bytes.decode("utf-8"))
        except Exception:
            raise SyncError("Claude settings.json is not valid JSON. Refusing to change anything.")
        if not isinstance(settings, dict):
            raise SyncError("Claude settings.json is not a JSON object. Refusing to change anything.")

    config = _load_config(home)
    gh = _check_gh_present(config)
    _check_gh_auth(gh)

    if not os.path.isdir(os.path.join(claude_dir, "projects")):
        print("No projects folder found yet. Usage numbers will appear after the first session.")

    if os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"):
        print("Warning: GH_TOKEN or GITHUB_TOKEN is set in this shell. Scheduled updates "
              "can't see it, so run `gh auth login` before relying on the schedule.")

    return (dry_run, home, settings_path, settings, original_bytes, config, gh)


def cmd_install(args):
    (dry_run, home, settings_path, settings, original_bytes,
     config, gh) = _check_install(args)

    source = os.path.abspath(__file__)
    dest = os.path.join(home, "sync.py")
    command = statusline_command(dest)
    try:
        same = os.path.samefile(source, dest)
    except OSError:
        same = False

    gist_id = config.get("gistId")
    if isinstance(gist_id, str) and gist_id:
        gist_action = "update the secret gist %s with current usage data" % gist_id
    else:
        gist_action = "create a secret gist named %s and upload current usage data" % GIST_FILE
    schedule_action = schedule_description(home, dest)

    existing = settings.get("statusLine") if isinstance(settings, dict) else None
    if existing is not None and is_ours_statusline(existing, dest):
        statusline_kind = "ours"
        statusline_action = "statusLine already configured in settings.json"
    elif existing is not None:
        statusline_kind = "foreign"
        statusline_action = "leave the existing statusLine in settings.json unchanged"
    else:
        statusline_kind = "add"
        statusline_action = "add statusLine to settings.json: %s" % command

    if dry_run:
        print("Dry run: no changes will be made.")
        if not same:
            print("Would copy sync.py to %s." % dest)
        print("Would %s." % gist_action)
        if statusline_kind == "add":
            print("Would add statusLine to settings.json: %s." % command)
        elif statusline_kind == "ours":
            print("Would leave the existing statusLine unchanged (already configured).")
        else:
            print("Would leave the existing statusLine in settings.json unchanged.")
        print("Would install schedule: %s." % schedule_action)
        return 0

    print("About to:")
    if not same:
        print(" - copy sync.py to %s" % dest)
    print(" - %s" % gist_action)
    print(" - %s" % statusline_action)
    print(" - install schedule: %s" % schedule_action)

    _ensure_dir(home)
    config["tool"] = TOOL_NAME
    config["ghPath"] = os.path.abspath(gh) if _binary_exists(gh) else gh
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        config["claudeConfigDir"] = os.path.abspath(os.environ["CLAUDE_CONFIG_DIR"])
    _save_config(home, config)

    if not same:
        with open(source, "rb") as fh:
            data = fh.read()
        atomic_write(dest, data, 0o755)

    cmd_push([])
    config = _load_config(home)
    gist_id = config.get("gistId")

    try:
        result = _apply_statusline(settings_path, dest)
        if result[0] == "added":
            print("Added statusLine to settings.json (backup: %s)." % result[1])
        elif result[0] == "ours":
            print("statusLine already configured.")
        else:
            print("settings.json already has a statusLine; left it unchanged.")
            print("To combine both, save this as a wrapper script, make it executable,")
            print("and point statusLine's command at that script:")
            print("#!/bin/sh")
            print("input=$(cat)")
            print("printf '%s' \"$input\" | <your existing command>")
            print("printf '%%s' \"$input\" | %s > /dev/null" % command)
            print("The existing command's output stays visible; ours just saves the limits.")
        install_schedule(home, dest)
    except Exception as exc:
        message = str(exc).strip().splitlines()[0] if str(exc).strip() else exc.__class__.__name__
        raise SyncError(
            "install failed after the gist was created (%s): %s. "
            "Run `uninstall --delete-gist` to revert the changes." % (gist_id, message))

    print("Gist id: %s" % gist_id)
    print("Next step:")
    print("Open the dashboard, choose Connect, and paste this ID: %s" % gist_id)
    return 0


def _schedule_manual_hint():
    plat = platform_name()
    if plat == "macos":
        return "remove %s and run `%s bootout gui/%d/%s`" % (
            plist_path(), launchctl_bin(), os.getuid(), LABEL)
    if plat == "linux":
        return "run `crontab -e` and delete the line ending with `%s`" % CRON_MARKER
    return "run `%s /Delete /TN %s /F`" % (schtasks_bin(), TASK_NAME)


def cmd_uninstall(args):
    delete_gist = False
    for arg in args:
        if arg == "--delete-gist":
            delete_gist = True
        else:
            raise SyncError("unknown option for uninstall: %s" % arg)
    home = home_dir()
    config = _load_config(home)

    schedule_error = None
    try:
        remove_schedule(home)
    except Exception as exc:
        schedule_error = exc

    # Remove statusLine only if it is ours. Re-read settings.json just before writing.
    settings_path = os.path.join(claude_config_dir(), "settings.json")
    dest = os.path.join(home, "sync.py")
    status = _remove_statusline(settings_path, dest)
    if status[0] == "removed":
        print("Removed statusLine from settings.json (backup: %s)." % status[1])
    elif status[0] == "foreign":
        print("settings.json has a different statusLine; left it unchanged.")
    elif status[0] == "invalid":
        print("settings.json is not valid JSON; left it unchanged.")

    gist_id = config.get("gistId")
    if delete_gist:
        if isinstance(gist_id, str) and gist_id:
            gh = _gh_path(config) or _gh_path({})
            if not gh:
                raise SyncError("gh CLI not found. Cannot delete the gist.")
            proc = _gh_call(gh, _gh_api_args("DELETE", "/gists/" + gist_id), None)
            if proc.returncode != 0:
                combined = (proc.stderr or "") + "\n" + (proc.stdout or "")
                if not _is_http_404(combined):
                    raise SyncError("could not delete the gist: %s" %
                                    (_first_line(proc.stderr) or
                                     "gh exited with status %d" % proc.returncode))
                check = _gh_call(gh, _gh_api_args("GET", "/gists/" + gist_id), None)
                if check.returncode == 0:
                    raise SyncError(
                        "The gist still exists but this GitHub account can't delete it. "
                        "Switch account with gh auth switch, then try again.")
                check_combined = (check.stderr or "") + "\n" + (check.stdout or "")
                if not _is_http_404(check_combined):
                    raise SyncError("could not check whether the gist still exists: %s" %
                                    (_first_line(check.stderr) or
                                     _first_line(check.stdout) or
                                     "gh exited with status %d" % check.returncode))
                print("Gist %s was already gone." % gist_id)
            else:
                print("Deleted gist %s." % gist_id)
        else:
            print("No gist id was saved; nothing to delete.")
        if schedule_error is not None:
            _cleanup_home(home, keep=("sync.py", "config.json"))
        else:
            _cleanup_home(home)
    else:
        if isinstance(gist_id, str) and gist_id:
            print("Kept gist %s." % gist_id)
        print("Kept local files in %s; `uninstall --delete-gist` deletes the gist "
              "and removes them too." % home)

    if schedule_error is not None:
        message = (str(schedule_error).strip().splitlines()[0]
                   if str(schedule_error).strip() else schedule_error.__class__.__name__)
        _error_out("error: could not remove the scheduled sync: %s. Remove it by hand: %s. "
                   "Kept sync.py and config.json in %s because the schedule may still run." %
                   (message, _schedule_manual_hint(), home))
        return 1
    return 0


def _cleanup_home(home, keep=()):
    """Remove only our own files from home, then rmdir it only if empty."""
    own = ("sync.py", "config.json", "limits.json", "sync.log")
    targets = []
    try:
        names = os.listdir(home)
    except OSError:
        names = []
    for name in own:
        if name in keep:
            continue
        path = os.path.join(home, name)
        if not (os.path.isfile(path) or os.path.islink(path)):
            continue
        if name == "sync.py" and not _sync_file_is_ours(path):
            print("Left %s in place; it was not created by Claude Token Dashboard." % path)
            continue
        if name == "config.json" and not _config_file_is_ours(path):
            print("Left %s in place; it was not created by Claude Token Dashboard." % path)
            continue
        targets.append(path)
    for name in sorted(names):
        if name.startswith(".tmp-") and name.endswith(".tmp"):
            path = os.path.join(home, name)
            if os.path.isfile(path) or os.path.islink(path):
                targets.append(path)
    if not targets:
        print("No local files to remove from %s." % home)
    for path in targets:
        try:
            os.remove(path)
            print("Removed %s." % path)
        except OSError as exc:
            print("Could not remove %s: %s" % (path, exc))
    try:
        if os.path.isdir(home) and not os.listdir(home):
            os.rmdir(home)
            print("Removed empty folder %s." % home)
    except OSError:
        pass


def cmd_status(args):
    if args:
        raise SyncError("status takes no arguments.")
    home = home_dir()
    config = _load_config(home)
    installed = schedule_installed(home)
    print("installed: %s" % ("yes" if installed else "no"))
    gist_id = config.get("gistId")
    print("gist id: %s" % (gist_id if isinstance(gist_id, str) and gist_id else "(none)"))
    last = config.get("lastUploadAt")
    if isinstance(last, (int, float)) and not isinstance(last, bool):
        print("last push: %s" % iso_utc(last))
    else:
        print("last push: never")

    raw = read_json(os.path.join(home, "limits.json"), None)
    if isinstance(raw, dict):
        pieces = []
        for key, label in (("five_hour", "5h"), ("seven_day", "week")):
            window = raw.get(key)
            if isinstance(window, dict):
                pct = _format_pct(window.get("used_percentage"))
                resets = window.get("resets_at")
                if pct is not None:
                    when = iso_utc(resets) if isinstance(resets, (int, float)) and not isinstance(resets, bool) else "unknown"
                    pieces.append("%s %s%% (resets %s)" % (label, pct, when))
        if pieces:
            print("last known limits: " + ", ".join(pieces))
        else:
            print("last known limits: none")
    else:
        print("last known limits: none")
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _error_out(message):
    if sys.stderr is None:
        _log_line(home_dir(), message)
        return
    try:
        print(message, file=sys.stderr)
    except Exception:
        _log_line(home_dir(), message)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--home":
            if i + 1 >= len(args):
                _error_out("error: --home needs a directory path.")
                return 2
            os.environ["TOKENDASH_HOME"] = args[i + 1]
            del args[i:i + 2]
        elif arg.startswith("--home="):
            os.environ["TOKENDASH_HOME"] = arg[len("--home="):]
            del args[i]
        else:
            i += 1
    if not args or args[0] in ("-h", "--help", "help"):
        if sys.stdout is not None:
            print(USAGE.rstrip())
        return 0
    command = args[0]
    rest = args[1:]
    if command == "statusline":
        return cmd_statusline()
    try:
        if command == "build":
            return cmd_build(rest)
        if command == "push":
            return cmd_push(rest)
        if command == "install":
            return cmd_install(rest)
        if command == "uninstall":
            return cmd_uninstall(rest)
        if command == "status":
            return cmd_status(rest)
        _error_out("error: unknown command: %s" % command)
        return 2
    except SyncError as exc:
        _error_out("error: %s" % exc)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        message = str(exc).strip().splitlines()[0] if str(exc).strip() else exc.__class__.__name__
        _error_out("error: %s" % message)
        return 1


if __name__ == "__main__":
    sys.exit(main())
