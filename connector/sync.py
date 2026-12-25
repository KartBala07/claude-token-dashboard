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

Commands: statusline, build [--out FILE], push, install, uninstall
[--delete-gist], status. Environment overrides: TOKENDASH_HOME,
CLAUDE_CONFIG_DIR, TOKENDASH_GH, TOKENDASH_LAUNCH_DIR, TOKENDASH_LAUNCHCTL.
"""

import hashlib
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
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
PYTHON = "/usr/bin/python3"

USAGE = """usage: sync.py <command> [options]

commands:
  statusline              Claude Code statusLine command (reads JSON on stdin)
  build [--out FILE]      scan local usage and print/write the payload
  push                    build and upload the payload to the secret gist
  install                 set up status line and launchd job
  uninstall [--delete-gist]  remove status line and launchd job
  status                  show installation and last known state
"""


class SyncError(Exception):
    """A human-readable failure that should exit non-zero."""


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
        os.chmod(tmp, mode)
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
    if isinstance(shown, dict):
        five = shown.get("five_hour")
        seven = shown.get("seven_day")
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
            stdin_text = "" if sys.stdin.isatty() else sys.stdin.read()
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
                        "model": model or "unknown",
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
    payload = build_payload()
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
    if isinstance(stored, str) and stored:
        return stored
    return shutil.which("gh")


def _gh_call(gh, args, body=None):
    """Run gh with JSON on stdin. The body is never placed in argv."""
    try:
        return subprocess.run(
            [gh] + list(args),
            input=(json.dumps(body, separators=(",", ":")) if body is not None else None),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SyncError("could not run gh (%s): %s" % (gh, exc))


def cmd_push(args):
    if args:
        raise SyncError("push takes no arguments.")
    home = home_dir()
    _truncate_log(home)
    config = _load_config(home)
    now = time.time()
    payload = build_payload(home=home, now=now)
    digest = _payload_hash(payload)
    gist_id = config.get("gistId")
    last_upload = config.get("lastUploadAt")

    if (isinstance(gist_id, str) and gist_id and
            config.get("lastPayloadHash") == digest and
            isinstance(last_upload, (int, float)) and
            0 <= now - last_upload < SKIP_SECONDS):
        print("Nothing changed since the last upload; skipping.")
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
        proc = _gh_call(gh, ["api", "--method", "POST", "/gists", "--input", "-"], body)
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
        print("Created secret gist: %s" % new_id)
    else:
        body = {"files": {GIST_FILE: {"content": text}}}
        proc = _gh_call(gh, ["api", "--method", "PATCH", "/gists/" + gist_id, "--input", "-"], body)
        if proc.returncode != 0:
            combined = (proc.stderr or "") + "\n" + (proc.stdout or "")
            if "404" in combined or "not found" in combined.lower():
                raise SyncError(
                    "gist %s was not found (it was deleted?). Not creating a new one. "
                    "Remove gistId from config.json or run uninstall --delete-gist to start over." %
                    gist_id)
            raise SyncError("could not update the gist: %s" %
                            (_first_line(proc.stderr) or "gh exited with status %d" % proc.returncode))
        print("Updated gist %s." % gist_id)

    config["lastUploadAt"] = time.time()
    config["lastPayloadHash"] = digest
    _save_config(home, config)
    return 0


# ---------------------------------------------------------------------------
# install / uninstall / status
# ---------------------------------------------------------------------------

def _single_quote(text):
    return "'" + text.replace("'", "'\\''") + "'"


def statusline_command(dest):
    return "%s %s statusline" % (PYTHON, _single_quote(dest))


def is_ours_statusline(value, dest):
    if not isinstance(value, dict):
        return False
    if value.get("type") != "command":
        return False
    command = value.get("command")
    if not isinstance(command, str):
        return False
    return ("sync.py" in command and "statusline" in command and
            dest in command and PYTHON in command)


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


def _write_settings(settings_path, settings, original_bytes, new_bytes):
    if original_bytes is not None:
        backup = _backup_file(settings_path, original_bytes)
        mode = stat.S_IMODE(os.stat(settings_path).st_mode)
    else:
        backup = None
        mode = 0o600
    atomic_write(settings_path, new_bytes, mode)
    return backup


def _check_gh_auth(gh):
    try:
        proc = subprocess.run([gh, "auth", "status"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True)
    except OSError as exc:
        raise SyncError("could not run gh (%s): %s" % (gh, exc))
    if proc.returncode != 0:
        raise SyncError("gh is not authenticated. Run: gh auth login")


def cmd_install(args):
    if args:
        raise SyncError("install takes no arguments.")
    home = home_dir()
    os.makedirs(home, exist_ok=True)
    config = _load_config(home)

    # Validate settings.json before any side effects.
    claude_dir = claude_config_dir()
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

    # Check gh auth.
    gh = os.environ.get("TOKENDASH_GH") or config.get("ghPath") or shutil.which("gh")
    if not gh:
        raise SyncError("gh CLI not found. Install it or set TOKENDASH_GH.")
    _check_gh_auth(gh)
    config["ghPath"] = os.path.abspath(gh)
    _save_config(home, config)

    # Copy sync.py so launchd and statusLine do not depend on the repo folder.
    source = os.path.abspath(__file__)
    dest = os.path.join(home, "sync.py")
    same = False
    try:
        same = os.path.samefile(source, dest)
    except OSError:
        same = False
    if not same:
        with open(source, "rb") as fh:
            data = fh.read()
        atomic_write(dest, data, 0o755)

    # First push.
    cmd_push([])
    config = _load_config(home)
    gist_id = config.get("gistId")

    # Add statusLine only if there is none.
    if settings is None:
        settings = {}
    command = statusline_command(dest)
    if isinstance(settings.get("statusLine"), dict) or settings.get("statusLine") not in (None,):
        existing = settings.get("statusLine")
        if is_ours_statusline(existing, dest):
            print("statusLine already configured.")
        else:
            print("settings.json already has a statusLine; left it unchanged.")
            print("To combine, use a wrapper script that runs both commands, or set the "
                  "command to: sh -c '<your existing command>; %s'" % command)
    else:
        settings["statusLine"] = {"type": "command", "command": command}
        new_bytes = (json.dumps(settings, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        backup = _write_settings(settings_path, settings, original_bytes, new_bytes)
        print("Added statusLine to settings.json (backup: %s)." % backup)

    # LaunchAgent plist.
    log_path = os.path.join(home, "sync.log")
    env = {"TOKENDASH_HOME": home}
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        env["CLAUDE_CONFIG_DIR"] = os.environ["CLAUDE_CONFIG_DIR"]
    plist_data = {
        "Label": LABEL,
        "ProgramArguments": [PYTHON, dest, "push"],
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
        check = subprocess.run([launchctl, "print", service],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise SyncError("could not run launchctl: %s" % exc)
    if check.returncode == 0:
        subprocess.run([launchctl, "bootout", service],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    boot = subprocess.run([launchctl, "bootstrap", domain, target],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if boot.returncode != 0:
        message = _first_line(boot.stderr) or _first_line(boot.stdout)
        if "already" not in message.lower():
            raise SyncError("launchctl bootstrap failed: %s" %
                            (message or "exit status %d" % boot.returncode))

    print("Installed launchd job (%s), runs push every 300 seconds." % LABEL)
    print("Gist id: %s" % gist_id)
    print("Open the dashboard, choose Connect, and paste this ID: %s" % gist_id)
    return 0


def cmd_uninstall(args):
    delete_gist = False
    for arg in args:
        if arg == "--delete-gist":
            delete_gist = True
        else:
            raise SyncError("unknown option for uninstall: %s" % arg)
    home = home_dir()
    config = _load_config(home)
    target = plist_path()

    launchctl = launchctl_bin()
    domain = "gui/%d" % os.getuid()
    try:
        subprocess.run([launchctl, "bootout", domain + "/" + LABEL],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass
    if os.path.exists(target):
        try:
            os.remove(target)
            print("Removed %s." % target)
        except OSError as exc:
            raise SyncError("could not remove %s: %s" % (target, exc))
    else:
        print("No LaunchAgent plist found; nothing to unload.")

    # Remove statusLine only if it is ours.
    settings_path = os.path.join(claude_config_dir(), "settings.json")
    dest = os.path.join(home, "sync.py")
    if os.path.exists(settings_path):
        try:
            with open(settings_path, "rb") as fh:
                original_bytes = fh.read()
            settings = json.loads(original_bytes.decode("utf-8"))
        except Exception:
            print("settings.json is not valid JSON; left it unchanged.")
            settings = None
        if isinstance(settings, dict):
            if is_ours_statusline(settings.get("statusLine"), dest):
                del settings["statusLine"]
                new_bytes = (json.dumps(settings, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
                backup = _write_settings(settings_path, settings, original_bytes, new_bytes)
                print("Removed statusLine from settings.json (backup: %s)." % backup)
            elif "statusLine" in settings:
                print("settings.json has a different statusLine; left it unchanged.")

    gist_id = config.get("gistId")
    if delete_gist:
        if isinstance(gist_id, str) and gist_id:
            gh = _gh_path(config)
            if not gh:
                raise SyncError("gh CLI not found. Cannot delete the gist.")
            proc = _gh_call(gh, ["api", "--method", "DELETE", "/gists/" + gist_id], None)
            if proc.returncode != 0:
                combined = (proc.stderr or "") + "\n" + (proc.stdout or "")
                if "404" not in combined and "not found" not in combined.lower():
                    raise SyncError("could not delete the gist: %s" %
                                    (_first_line(proc.stderr) or
                                     "gh exited with status %d" % proc.returncode))
                print("Gist %s was already gone." % gist_id)
            else:
                print("Deleted gist %s." % gist_id)
            config.pop("gistId", None)
            config.pop("lastPayloadHash", None)
            config.pop("lastUploadAt", None)
            _save_config(home, config)
        else:
            print("No gist id was saved; nothing to delete.")
    else:
        if isinstance(gist_id, str) and gist_id:
            print("Kept gist %s." % gist_id)
    return 0


def cmd_status(args):
    if args:
        raise SyncError("status takes no arguments.")
    home = home_dir()
    config = _load_config(home)
    target = plist_path()
    installed = os.path.exists(target)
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

def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help", "help"):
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
        print("error: unknown command: %s" % command, file=sys.stderr)
        return 2
    except SyncError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        message = str(exc).strip().splitlines()[0] if str(exc).strip() else exc.__class__.__name__
        print("error: %s" % message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
