#!/usr/bin/env python3
"""Tests for sync.py. Uses temp dirs and fake gh / launchctl only."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import sync  # noqa: E402

PYTHON = sys.executable

FAKE_GH_BODY = r'''
import json, os, sys
state = os.environ["FAKE_GH_STATE"]
argv = sys.argv[1:]
stdin_data = ""
if not sys.stdin.isatty():
    try:
        stdin_data = sys.stdin.read()
    except Exception:
        stdin_data = ""
with open(os.path.join(state, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"argv": argv, "stdin": stdin_data}) + "\n")
if argv[:2] == ["auth", "status"]:
    if "--active" in argv and os.path.exists(os.path.join(state, "old_gh")):
        sys.stderr.write("unknown flag: --active\n")
        sys.exit(2)
    if "--hostname" in argv and argv[argv.index("--hostname") + 1] != "github.com":
        sys.stderr.write("wrong hostname\n")
        sys.exit(2)
    if os.path.exists(os.path.join(state, "noauth")):
        sys.exit(1)
    scopes = os.path.join(state, "scopes")
    if os.path.exists(scopes):
        with open(scopes) as f:
            sys.stderr.write(f.read())
    sys.exit(0)
if argv[:1] == ["api"] and "--hostname" not in argv:
    sys.stderr.write("gh api call missing --hostname\n")
    sys.exit(2)
if "GET" in argv and "--method" in argv and argv[argv.index("--method") + 1] == "GET":
    if os.path.exists(os.path.join(state, "fail_get")):
        sys.stderr.write("gh: server error (HTTP 500)\n")
        sys.exit(1)
    if os.path.exists(os.path.join(state, "deleted")):
        sys.stderr.write("gh: Not Found (HTTP 404)\n")
        sys.exit(1)
    print(json.dumps({"id": "gistfake1234567890"}))
    sys.exit(0)
if "--method" in argv:
    method = argv[argv.index("--method") + 1]
    path = argv[argv.index("--method") + 2]
    if method == "POST" and path == "/gists":
        gid = "gistfake1234567890"
        with open(os.path.join(state, "gist_id"), "w") as f:
            f.write(gid)
        try:
            body = json.loads(stdin_data)
        except Exception:
            body = {}
        if body.get("public") is not False or "claude-usage.json" not in body.get("files", {}):
            sys.stderr.write("bad create body\n")
            sys.exit(1)
        print(json.dumps({"id": gid}))
        sys.exit(0)
    if method == "PATCH":
        if os.path.exists(os.path.join(state, "plain_patch_fail")):
            sys.stderr.write("gh: Not Found\n")
            sys.exit(1)
        if os.path.exists(os.path.join(state, "deleted")):
            sys.stderr.write("gh: Not Found (HTTP 404)\n")
            sys.exit(1)
        print("{}")
        sys.exit(0)
    if method == "DELETE":
        if os.path.exists(os.path.join(state, "fail_delete")):
            sys.stderr.write("gh: server error (HTTP 500)\n")
            sys.exit(1)
        if os.path.exists(os.path.join(state, "plain_not_found")):
            sys.stderr.write("gh: Not Found\n")
            sys.exit(1)
        if os.path.exists(os.path.join(state, "forbidden_delete")):
            sys.stderr.write("gh: Not Found (HTTP 404)\n")
            sys.exit(1)
        if os.path.exists(os.path.join(state, "deleted")):
            sys.stderr.write("gh: Not Found (HTTP 404)\n")
            sys.exit(1)
        print("{}")
        sys.exit(0)
sys.stderr.write("unexpected fake gh args: %r\n" % (argv,))
sys.exit(1)
'''

FAKE_LAUNCHCTL_BODY = r'''
import json, os, sys
state = os.environ["FAKE_LAUNCHCTL_STATE"]
argv = sys.argv[1:]
with open(os.path.join(state, "calls.jsonl"), "a") as f:
    f.write(json.dumps(argv) + "\n")
marker = os.path.join(state, "loaded")
if argv and argv[0] == "print":
    sys.exit(0 if os.path.exists(marker) else 113)
if argv and argv[0] == "bootstrap":
    with open(marker, "w") as f:
        f.write("1")
    sys.exit(0)
if argv and argv[0] == "bootout":
    if os.path.exists(marker):
        os.remove(marker)
    sys.exit(0)
sys.exit(0)
'''

FAKE_CRONTAB_BODY = r'''
import json, os, sys
state = os.environ["FAKE_CRONTAB_STATE"]
argv = sys.argv[1:]
path = os.path.join(state, "crontab.txt")
if argv == ["-"]:
    data = sys.stdin.buffer.read()
    with open(os.path.join(state, "calls.jsonl"), "a") as f:
        f.write(json.dumps({"argv": argv,
                            "stdin": data.decode("utf-8", "surrogateescape")}) + "\n")
    if os.path.exists(os.path.join(state, "fail_write")):
        sys.stderr.write("crontab: cannot install\n")
        sys.exit(2)
    with open(path, "wb") as f:
        f.write(data)
    sys.exit(0)
with open(os.path.join(state, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"argv": argv}) + "\n")
if os.path.exists(os.path.join(state, "fail_read")):
    sys.stderr.write("crontab: permission denied\n")
    sys.exit(2)
if os.path.exists(os.path.join(state, "read_cant_open")):
    sys.stderr.write("crontab: can't open '/var/spool/cron/crontabs/user': No such file or directory\n")
    sys.exit(1)
if argv == ["-l"]:
    if not os.path.exists(path):
        sys.stderr.write("no crontab for user\n")
        sys.exit(1)
    with open(path, "rb") as f:
        sys.stdout.buffer.write(f.read())
    sys.stdout.buffer.flush()
    sys.exit(0)
sys.stderr.write("unexpected crontab args\n")
sys.exit(2)
'''

FAKE_SCHTASKS_BODY = r'''
import json, os, sys
state = os.environ["FAKE_SCHTASKS_STATE"]
argv = sys.argv[1:]
with open(os.path.join(state, "calls.jsonl"), "a") as f:
    f.write(json.dumps(argv) + "\n")
marker = os.path.join(state, "installed")
if argv[:1] == ["/Query"]:
    sys.exit(0 if os.path.exists(marker) else 1)
if argv[:1] == ["/Create"]:
    if "/XML" in argv:
        xml_path = argv[argv.index("/XML") + 1]
        with open(xml_path, "rb") as src:
            data = src.read()
        with open(os.path.join(state, "create.xml"), "wb") as dst:
            dst.write(data)
    with open(marker, "w") as f:
        f.write("1")
    sys.exit(0)
if argv[:1] == ["/Delete"]:
    if os.path.exists(marker):
        os.remove(marker)
    sys.exit(0)
sys.exit(1)
'''


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def line(ts, model="claude-opus-5-6", mid="msg_1", rid="req_1", session="sess-real-1",
         inp=10, out=20, cc=30, cr=40, extra=None):
    obj = {
        "timestamp": iso(ts),
        "sessionId": session,
        "requestId": rid,
        "message": {
            "id": mid,
            "model": model,
            "role": "assistant",
            "usage": {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_creation_input_tokens": cc,
                "cache_read_input_tokens": cr,
            },
        },
    }
    if extra:
        obj.update(extra)
    return json.dumps(obj)


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tokendash-test-")
        self.home = os.path.join(self.root, "home")
        self.claude = os.path.join(self.root, "claude")
        self.launch = os.path.join(self.root, "launch")
        self.projects = os.path.join(self.claude, "projects", "-Users-example-secretproj")
        os.makedirs(self.projects, exist_ok=True)
        os.makedirs(self.home, exist_ok=True)
        self.saved_env = dict(os.environ)
        self.gh_state = os.path.join(self.root, "ghstate")
        self.lc_state = os.path.join(self.root, "lcstate")
        self.cb_state = os.path.join(self.root, "cbstate")
        self.st_state = os.path.join(self.root, "ststate")
        for path in (self.gh_state, self.lc_state, self.cb_state, self.st_state):
            os.makedirs(path, exist_ok=True)
        self.gh = os.path.join(self.root, "fake-gh")
        self.lc = os.path.join(self.root, "fake-launchctl")
        self.crontab = os.path.join(self.root, "fake-crontab")
        self.schtasks = os.path.join(self.root, "fake-schtasks")
        for path, body in ((self.gh, FAKE_GH_BODY), (self.lc, FAKE_LAUNCHCTL_BODY),
                           (self.crontab, FAKE_CRONTAB_BODY),
                           (self.schtasks, FAKE_SCHTASKS_BODY)):
            with open(path, "w") as f:
                f.write("#!" + sys.executable + "\n" + body)
            os.chmod(path, 0o755)
        os.environ["TOKENDASH_HOME"] = self.home
        os.environ["CLAUDE_CONFIG_DIR"] = self.claude
        os.environ["TOKENDASH_LAUNCH_DIR"] = self.launch
        os.environ["TOKENDASH_GH"] = self.gh
        os.environ["TOKENDASH_LAUNCHCTL"] = self.lc
        os.environ["TOKENDASH_CRONTAB"] = self.crontab
        os.environ["TOKENDASH_SCHTASKS"] = self.schtasks
        os.environ["TOKENDASH_PLATFORM"] = "macos"
        os.environ["FAKE_GH_STATE"] = self.gh_state
        os.environ["FAKE_LAUNCHCTL_STATE"] = self.lc_state
        os.environ["FAKE_CRONTAB_STATE"] = self.cb_state
        os.environ["FAKE_SCHTASKS_STATE"] = self.st_state

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.saved_env)

    def write_project(self, name, lines, mtime=None):
        path = os.path.join(self.projects, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            for item in lines:
                f.write(item + "\n")
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def write_limits(self, five=None, seven=None, saved_at=None):
        data = {"savedAt": saved_at or iso(time.time())}
        if five is not None:
            data["five_hour"] = five
        if seven is not None:
            data["seven_day"] = seven
        with open(os.path.join(self.home, "limits.json"), "w") as f:
            json.dump(data, f)
        os.chmod(os.path.join(self.home, "limits.json"), 0o600)

    def run_statusline(self, stdin_text):
        proc = subprocess.run(
            [PYTHON, os.path.join(HERE, "sync.py"), "statusline"],
            input=stdin_text, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=dict(os.environ), timeout=20)
        return proc

    def gh_calls(self):
        path = os.path.join(self.gh_state, "calls.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(x) for x in f if x.strip()]

    def gh_methods(self, method):
        out = []
        for call in self.gh_calls():
            argv = call["argv"]
            if "--method" in argv and argv[argv.index("--method") + 1] == method:
                out.append(call)
        return out

    def lc_calls(self):
        path = os.path.join(self.lc_state, "calls.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(x) for x in f if x.strip()]

    def run_main(self, argv):
        import io
        from contextlib import redirect_stdout, redirect_stderr
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = sync.main(argv)
        return code, out.getvalue(), err.getvalue()


class UsageTests(Base):
    def test_dedupe_keeps_largest_output(self):
        now = time.time()
        self.write_project("a.jsonl", [
            line(now - 600, mid="m1", rid="r1", out=5),
            line(now - 590, mid="m1", rid="r1", out=50),
            line(now - 580, mid="m1", rid="r1", out=10),
        ])
        payload = sync.build_payload(now=now)
        self.assertEqual(len(payload["daily"]), 1)
        day = payload["daily"][0]
        self.assertEqual(day["outputTokens"], 50)
        self.assertEqual(day["inputTokens"], 10)
        self.assertEqual(day["totalTokens"], 10 + 50 + 30 + 40)

    def test_resumed_duplicates_across_files_and_nested_subagent(self):
        now = time.time()
        self.write_project("main.jsonl", [
            line(now - 700, mid="m1", rid="r1", out=100, session="session-A"),
            line(now - 650, mid="m2", rid="r2", out=20, session="session-A"),
        ])
        self.write_project(os.path.join("main", "subagents", "agent-1.jsonl"), [
            # Same API response again after a resume, lower output tokens.
            line(now - 640, mid="m1", rid="r1", out=100, session="session-A"),
            # Subagent usage belongs to its own sessionId.
            line(now - 630, mid="m3", rid="r3", out=7, session="session-B"),
        ])
        payload = sync.build_payload(now=now)
        day = payload["daily"][0]
        self.assertEqual(day["outputTokens"], 100 + 20 + 7)
        self.assertEqual(len(payload["sessions"]), 2)
        total_out = sum(s["outputTokens"] for s in payload["sessions"])
        self.assertEqual(total_out, 127)

    def test_lines_without_message_id_count_each(self):
        now = time.time()
        self.write_project("a.jsonl", [
            line(now - 500, mid="", rid="r1", out=11),
            line(now - 490, mid="", rid="r2", out=13),
        ])
        payload = sync.build_payload(now=now)
        self.assertEqual(payload["daily"][0]["outputTokens"], 24)

    def test_synthetic_and_corrupt_lines_skipped(self):
        now = time.time()
        self.write_project("a.jsonl", [
            line(now - 300, model="<synthetic>", mid="syn", rid="rs", out=999),
            "{not valid json",
            '{"timestamp": "bad", "message": {"id": "x", "usage": {"input_tokens": 5}}}',
            line(now - 200, mid="good", rid="rg", out=9),
        ])
        payload = sync.build_payload(now=now)
        self.assertEqual(payload["daily"][0]["outputTokens"], 9)
        self.assertEqual(payload["daily"][0]["modelBreakdowns"][0]["modelName"], "claude-opus-5-6")

    def test_old_files_and_old_entries_skipped(self):
        now = time.time()
        self.write_project("old.jsonl", [line(now - 600, mid="old", rid="ro", out=5)],
                           mtime=now - 40 * 86400)
        self.write_project("new.jsonl", [
            line(now - 31 * 86400, mid="stale", rid="rs", out=6),
            line(now - 2 * 86400, mid="fresh", rid="rf", out=7),
        ])
        payload = sync.build_payload(now=now)
        total = sum(d["outputTokens"] for d in payload["daily"])
        self.assertEqual(total, 7)

    def test_local_day_grouping(self):
        # Two local calendar days, noon local time each, converted to UTC.
        day1 = datetime(2026, 12, 20, 12, 0).astimezone()
        day2 = datetime(2026, 12, 21, 12, 0).astimezone()
        now = time.time()
        t1 = day1.timestamp()
        t2 = day2.timestamp()
        # Make sure both are inside the 30 day window relative to a chosen now.
        now = t2 + 3600
        self.write_project("days.jsonl", [
            line(t1, mid="d1", rid="r1", out=1),
            line(t2, mid="d2", rid="r2", out=2),
        ])
        payload = sync.build_payload(now=now)
        periods = [d["period"] for d in payload["daily"]]
        self.assertEqual(periods, ["2026-12-20", "2026-12-21"])
        self.assertEqual(payload["daily"][0]["outputTokens"], 1)
        self.assertEqual(payload["daily"][1]["outputTokens"], 2)


class LimitAndBlockTests(Base):
    def test_limits_expiry_dropped(self):
        now = time.time()
        self.write_limits(
            five={"used_percentage": 40, "resets_at": now - 10},
            seven={"used_percentage": 20, "resets_at": now + 3 * 86400},
        )
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        payload = sync.build_payload(now=now)
        self.assertIsNotNone(payload["limits"])
        self.assertIsNone(payload["limits"]["fiveHour"])
        self.assertIsNotNone(payload["limits"]["sevenDay"])
        self.assertEqual(payload["limits"]["sevenDay"]["usedPercentage"], 20)

    def test_no_limits_file_is_null(self):
        now = time.time()
        payload = sync.build_payload(now=now)
        self.assertIsNone(payload["limits"])

    def test_window_from_future_limits_resets(self):
        now = time.time()
        resets = now + 3600
        self.write_limits(five={"used_percentage": 50, "resets_at": resets})
        # Entry inside the explicit window, one outside.
        self.write_project("a.jsonl", [
            line(resets - 5 * 3600 + 10, mid="inside", rid="r1", out=10),
            line(resets - 6 * 3600, mid="outside", rid="r2", out=99),
        ])
        payload = sync.build_payload(now=now)
        self.assertEqual(len(payload["blocks"]), 1)
        block = payload["blocks"][0]
        self.assertTrue(block["isActive"])
        self.assertFalse(block["isGap"])
        self.assertEqual(block["tokenCounts"]["outputTokens"], 10)
        self.assertEqual(block["startTime"], iso(resets - 5 * 3600))
        self.assertEqual(block["endTime"], iso(resets))

    def test_window_walk_opens_and_omits_ended(self):
        now = time.time()
        # Entry 7 hours ago: its walk window ended 2 hours ago -> omitted.
        self.write_project("a.jsonl", [line(now - 7 * 3600, mid="m1", rid="r1", out=5)])
        payload = sync.build_payload(now=now)
        self.assertEqual(payload["blocks"], [])

        # Add an entry 1 hour ago, which is after the first window end,
        # so a new window opens and is current.
        self.write_project("a.jsonl", [
            line(now - 7 * 3600, mid="m1", rid="r1", out=5),
            line(now - 1 * 3600, mid="m2", rid="r2", out=8),
        ])
        payload = sync.build_payload(now=now)
        self.assertEqual(len(payload["blocks"]), 1)
        block = payload["blocks"][0]
        self.assertEqual(block["tokenCounts"]["outputTokens"], 8)
        self.assertEqual(block["totalTokens"], 10 + 8 + 30 + 40)
        self.assertEqual(block["models"], ["claude-opus-5-6"])

    def test_window_reopen_exactly_at_previous_end(self):
        now = time.time()
        start = float(int(now) - 6 * 3600)
        # Entry exactly at first window's end opens a new window.
        self.write_project("a.jsonl", [
            line(start, mid="m1", rid="r1", out=1),
            line(start + 5 * 3600, mid="m2", rid="r2", out=2),
        ])
        payload = sync.build_payload(now=now)
        self.assertEqual(len(payload["blocks"]), 1)
        # The current window starts at start + 5h and is open (ends now + 4h).
        self.assertEqual(payload["blocks"][0]["startTime"], iso(start + 5 * 3600))
        self.assertEqual(payload["blocks"][0]["tokenCounts"]["outputTokens"], 2)

    def test_default_cli_build_writes_file(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        out = os.path.join(self.root, "out", "payload.json")
        code, stdout, stderr = self.run_main(["build", "--out", out])
        self.assertEqual(code, 0, stderr)
        with open(out) as f:
            data = json.load(f)
        self.assertEqual(data["claudeTokenDashSync"], 1)
        self.assertEqual(sum(d["outputTokens"] for d in data["daily"]), 5)


class StatuslineTests(Base):
    def test_statusline_saves_limits_and_prints(self):
        now = time.time()
        payload = {
            "model": {"display_name": "Opus 5.6"},
            "rate_limits": {
                "five_hour": {"used_percentage": 42, "resets_at": int(now + 3600)},
                "seven_day": {"used_percentage": 18.0, "resets_at": int(now + 86400)},
            },
        }
        proc = self.run_statusline(json.dumps(payload))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "Opus 5.6 | 5h 42% | week 18%")
        with open(os.path.join(self.home, "limits.json")) as f:
            saved = json.load(f)
        self.assertEqual(saved["five_hour"]["used_percentage"], 42)
        self.assertEqual(saved["seven_day"]["used_percentage"], 18)
        self.assertEqual(os.stat(os.path.join(self.home, "limits.json")).st_mode & 0o777, 0o600)

    def test_missing_rate_limits_keeps_saved_file(self):
        now = time.time()
        self.write_limits(five={"used_percentage": 10, "resets_at": now + 3600},
                          seven={"used_percentage": 5, "resets_at": now + 86400})
        path = os.path.join(self.home, "limits.json")
        with open(path, "rb") as fh:
            before = fh.read()
        proc = self.run_statusline(json.dumps({"model": {"display_name": "Sonnet"}}))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "Sonnet | 5h 10% | week 5%")
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), before)
        # No limits file at all: no file created.
        os.remove(path)
        proc = self.run_statusline(json.dumps({"model": {"display_name": "Haiku"}}))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "Haiku")
        self.assertFalse(os.path.exists(path))

    def test_absent_window_kept_only_while_resets_in_future(self):
        now = time.time()
        # First call: both windows future.
        self.run_statusline(json.dumps({
            "model": {"display_name": "Opus"},
            "rate_limits": {
                "five_hour": {"used_percentage": 42, "resets_at": int(now + 3600)},
                "seven_day": {"used_percentage": 18, "resets_at": int(now + 86400)},
            },
        }))
        # Second call: only five_hour; seven_day kept while future.
        proc = self.run_statusline(json.dumps({
            "model": {"display_name": "Opus"},
            "rate_limits": {
                "five_hour": {"used_percentage": 55, "resets_at": int(now + 3500)},
            },
        }))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "Opus | 5h 55% | week 18%")
        with open(os.path.join(self.home, "limits.json")) as f:
            saved = json.load(f)
        self.assertEqual(saved["seven_day"]["used_percentage"], 18)
        self.assertEqual(saved["five_hour"]["used_percentage"], 55)
        # Expire seven_day manually, then omit it again: it must be dropped.
        saved["seven_day"]["resets_at"] = now - 5
        with open(os.path.join(self.home, "limits.json"), "w") as f:
            json.dump(saved, f)
        proc = self.run_statusline(json.dumps({
            "model": {"display_name": "Opus"},
            "rate_limits": {
                "five_hour": {"used_percentage": 60, "resets_at": int(now + 3400)},
            },
        }))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "Opus | 5h 60%")
        with open(os.path.join(self.home, "limits.json")) as f:
            saved = json.load(f)
        self.assertIsNone(saved["seven_day"])

    def test_garbage_stdin_never_fails(self):
        for text in ("not json at all {{{", "", "null", "[]", "{\"rate_limits\": 5}"):
            proc = self.run_statusline(text)
            self.assertEqual(proc.returncode, 0, text)
            lines = [x for x in proc.stdout.splitlines() if x.strip()]
            self.assertEqual(len(lines), 1, (text, proc.stdout))
        self.assertFalse(os.path.exists(os.path.join(self.home, "limits.json")))

    def test_partial_window_input(self):
        now = time.time()
        proc = self.run_statusline(json.dumps({
            "model": {"display_name": "Opus"},
            "rate_limits": {"five_hour": {"used_percentage": 7}, "seven_day": None},
        }))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "Opus | 5h 7%")
        with open(os.path.join(self.home, "limits.json")) as f:
            saved = json.load(f)
        self.assertIsNone(saved["five_hour"]["resets_at"])
        self.assertIsNone(saved["seven_day"])
        # A window without resets_at is not kept in the payload.
        payload = sync.build_payload(now=now)
        self.assertIsNone(payload["limits"]["fiveHour"])
        self.assertIsNone(payload["limits"]["sevenDay"])


ALLOWED = {
    "root": {"claudeTokenDashSync", "generatedAt", "limits", "daily", "sessions", "blocks"},
    "limits": {"savedAt", "fiveHour", "sevenDay"},
    "window": {"usedPercentage", "resetsAt"},
    "daily": {"period", "inputTokens", "outputTokens", "cacheCreationTokens",
              "cacheReadTokens", "totalTokens", "modelBreakdowns"},
    "breakdown": {"modelName", "inputTokens", "outputTokens", "cacheCreationTokens",
                  "cacheReadTokens"},
    "session": {"sessionId", "firstActivity", "lastActivity", "inputTokens",
                "outputTokens", "cacheCreationTokens", "cacheReadTokens",
                "totalTokens", "modelBreakdowns"},
    "block": {"id", "startTime", "endTime", "isActive", "isGap", "tokenCounts",
              "totalTokens", "models", "modelBreakdowns"},
    "tokenCounts": {"inputTokens", "outputTokens", "cacheCreationInputTokens",
                    "cacheReadInputTokens"},
}


class PrivacyTests(Base):
    def _check_keys(self, obj, kind):
        self.assertEqual(set(obj.keys()), ALLOWED[kind])
        if kind == "root":
            if obj["limits"] is not None:
                self.assertEqual(set(obj["limits"].keys()), ALLOWED["limits"])
                for w in ("fiveHour", "sevenDay"):
                    if obj["limits"][w] is not None:
                        self.assertEqual(set(obj["limits"][w].keys()), ALLOWED["window"])
            for day in obj["daily"]:
                self.assertEqual(set(day.keys()), ALLOWED["daily"])
                for b in day["modelBreakdowns"]:
                    self.assertEqual(set(b.keys()), ALLOWED["breakdown"])
            for sess in obj["sessions"]:
                self.assertEqual(set(sess.keys()), ALLOWED["session"])
                for b in sess["modelBreakdowns"]:
                    self.assertEqual(set(b.keys()), ALLOWED["breakdown"])
            for blk in obj["blocks"]:
                self.assertEqual(set(blk.keys()), ALLOWED["block"])
                self.assertEqual(set(blk["tokenCounts"].keys()), ALLOWED["tokenCounts"])
                for b in blk["modelBreakdowns"]:
                    self.assertEqual(set(b.keys()), ALLOWED["breakdown"])

    def test_payload_has_no_private_values(self):
        now = time.time()
        real_session = "aaaa1111-bbbb-2222-cccc-3333dddd4444"
        sibling_session = "deadbeef-0000-1111-2222-333344445555"
        secrets = [
            real_session, sibling_session,
            "very-secret-project-name", "/Users/example/very-secret-path",
            "feature/secret-branch-xyz", "alice@example.com",
            "please do not leak this prompt text", "example-user",
            "msg_secret_123", "req_secret_456", "my-laptop-hostname",
        ]
        private_extra = {
            "cwd": "/Users/example/very-secret-path/very-secret-project-name",
            "gitBranch": "feature/secret-branch-xyz",
            "userType": "external",
            "user": {"email": "alice@example.com", "name": "Alice"},
            "hostname": "my-laptop-hostname",
            "projectPath": "/Users/example/very-secret-path/very-secret-project-name",
        }
        raw_lines = [
            line(now - 400, mid="msg_secret_123", rid="req_secret_456",
                 session=real_session, out=10, extra=private_extra),
            line(now - 300, mid="msg_other", rid="req_other",
                 session=sibling_session, out=12,
                 extra={"cwd": "/Users/example/very-secret-path"}),
        ]
        # Add a prompt line carrying prompt text and an email.
        raw_lines.append(json.dumps({
            "timestamp": iso(now - 350),
            "sessionId": real_session,
            "type": "user",
            "message": {"role": "user",
                        "content": "please do not leak this prompt text alice@example.com"},
            "cwd": "/Users/example/very-secret-path",
        }))
        self.write_project("secret.jsonl", raw_lines)
        self.write_limits(five={"used_percentage": 12, "resets_at": now + 3600},
                          seven={"used_percentage": 3, "resets_at": now + 2 * 86400})
        # Give blocks a chance to be produced too.
        payload = sync.build_payload(now=now)
        self._check_keys(payload, "root")
        self.assertEqual(len(payload["sessions"]), 2)
        for sess in payload["sessions"]:
            self.assertRegex(sess["sessionId"], r"^[0-9a-f]{8}$")
        self.assertEqual(payload["sessions"][0]["sessionId"],
                         __import__("hashlib").sha256(sibling_session.encode()).hexdigest()[:8])
        blob = json.dumps(payload)
        for secret in secrets:
            self.assertNotIn(secret, blob, "leaked: %s" % secret)
        for bad_key in ("cwd", "gitBranch", "user", "email", "hostname", "projectPath", "prompt"):
            self.assertNotIn(bad_key, blob)
        self.assertEqual(payload["blocks"][0]["id"],
                         __import__("hashlib").sha256(
                             ("%d-%d" % (int(now + 3600 - 5 * 3600), int(now + 3600))).encode()
                         ).hexdigest()[:16])


class InstallTests(Base):
    def write_settings(self, obj, mode=0o640):
        path = os.path.join(self.claude, "settings.json")
        with open(path, "w") as f:
            json.dump(obj, f, indent=2)
        os.chmod(path, mode)
        return path

    def read_settings_text(self):
        with open(os.path.join(self.claude, "settings.json")) as f:
            return f.read()

    def backups(self):
        return sorted(n for n in os.listdir(self.claude)
                      if n.startswith("settings.json.bak-"))

    def test_install_adds_statusline_preserves_keys_and_mode(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        path = self.write_settings({"theme": "dark", "permissions": {"allow": ["Bash"]},
                                    "env": {"A": "1"}}, mode=0o640)
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        text = self.read_settings_text()
        data = json.loads(text)
        self.assertEqual(list(data.keys()), ["theme", "permissions", "env", "statusLine"])
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(data["permissions"], {"allow": ["Bash"]})
        self.assertEqual(data["env"], {"A": "1"})
        dest = os.path.join(self.home, "sync.py")
        self.assertEqual(data["statusLine"],
                         {"type": "command",
                          "command": sync.statusline_command(dest)})
        self.assertEqual(data["statusLine"]["command"],
                         "'%s' '%s' --home '%s' statusline" %
                         (sync.python_bin(), dest, self.home))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)
        self.assertEqual(len(self.backups()), 1)
        backup_path = os.path.join(self.claude, self.backups()[0])
        with open(backup_path) as f:
            self.assertEqual(json.load(f), {"theme": "dark", "permissions": {"allow": ["Bash"]},
                                            "env": {"A": "1"}})
        # Copied script exists and is executable.
        self.assertTrue(os.path.isfile(dest))
        self.assertTrue(os.access(dest, os.X_OK))
        # Gist created once with public false, id in 0600 config.
        posts = self.gh_methods("POST")
        self.assertEqual(len(posts), 1)
        body = json.loads(posts[0]["stdin"])
        self.assertIs(body["public"], False)
        self.assertEqual(body["description"], "Claude usage data (private link)")
        self.assertIn("claude-usage.json", body["files"])
        # No payload data in argv.
        self.assertNotIn("claude-usage.json", json.dumps(posts[0]["argv"]))
        self.assertTrue(all("claudeTokenDashSync" not in a for a in posts[0]["argv"]))
        with open(os.path.join(self.home, "config.json")) as f:
            cfg = json.load(f)
        self.assertEqual(cfg["gistId"], "gistfake1234567890")
        self.assertEqual(os.stat(os.path.join(self.home, "config.json")).st_mode & 0o777, 0o600)
        self.assertEqual(cfg["ghPath"], os.path.abspath(self.gh))
        # Plist written and loaded.
        plist_path = os.path.join(self.launch, sync.LABEL + ".plist")
        self.assertTrue(os.path.exists(plist_path))
        import plistlib
        with open(plist_path, "rb") as f:
            pl = plistlib.load(f)
        self.assertEqual(pl["Label"], sync.LABEL)
        self.assertEqual(pl["ProgramArguments"], [sync.python_bin(), dest, "push"])
        self.assertEqual(pl["StartInterval"], 300)
        self.assertTrue(pl["RunAtLoad"])
        self.assertEqual(pl["StandardOutPath"], os.path.join(self.home, "sync.log"))
        self.assertIn("bootstrap", [c[0] for c in self.lc_calls()])
        self.assertIn("Open the dashboard, choose Connect, and paste this ID: gistfake1234567890", out)
        self.assertIn("gistfake1234567890", out)

    def test_settings_merge_preserves_existing_statusline(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        original = {"z": 1, "statusLine": {"type": "command", "command": "my-status --flag"},
                    "a": 2}
        path = self.write_settings(original, mode=0o600)
        with open(path, "rb") as fh:
            before = fh.read()
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), before)
        self.assertEqual(list(json.loads(self.read_settings_text()).keys()),
                         ["z", "statusLine", "a"])
        self.assertEqual(len(self.backups()), 0)
        self.assertIn("already has a statusLine", out)
        self.assertIn("To combine", out)
        self.assertIn("#!/bin/sh", out)
        self.assertIn("input=$(cat)", out)
        self.assertIn('printf \'%s\' "$input" | <your existing command>', out)
        self.assertIn('printf \'%%s\' "$input" | %s > /dev/null' %
                      sync.statusline_command(os.path.join(self.home, "sync.py")), out)
        self.assertIn("point statusLine's command at that script", out)
        self.assertNotIn("sh -c", out)
        # Install still completed: gist created and plist written.
        self.assertEqual(len(self.gh_methods("POST")), 1)
        self.assertTrue(os.path.exists(os.path.join(self.launch, sync.LABEL + ".plist")))

    def test_invalid_settings_refused(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        path = os.path.join(self.claude, "settings.json")
        with open(path, "w") as f:
            f.write("{ broken json")
        code, out, err = self.run_main(["install"])
        self.assertNotEqual(code, 0)
        self.assertIn("not valid JSON", err)
        with open(path) as fh:
            self.assertEqual(fh.read(), "{ broken json")
        self.assertEqual(len(self.gh_calls()), 0)
        self.assertFalse(os.path.exists(os.path.join(self.launch, sync.LABEL + ".plist")))

    def test_idempotent_install_with_fake_gh_and_launchctl(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        path = self.write_settings({"theme": "dark"}, mode=0o640)
        code1, out1, err1 = self.run_main(["install"])
        self.assertEqual(code1, 0, err1)
        first_text = self.read_settings_text()
        first_backups = self.backups()
        self.assertEqual(len(first_backups), 1)

        code2, out2, err2 = self.run_main(["install"])
        self.assertEqual(code2, 0, err2)
        self.assertEqual(self.read_settings_text(), first_text)
        self.assertEqual(self.backups(), first_backups)
        self.assertEqual(len(self.gh_methods("POST")), 1)
        self.assertEqual(len(self.gh_methods("PATCH")), 0)
        self.assertIn("already configured", out2)
        self.assertIn("gistfake1234567890", out2)
        self.assertEqual(first_text.count("statusLine"), 1)
        # Second run reloaded: bootout then bootstrap.
        lc = [c[0] for c in self.lc_calls()]
        self.assertEqual(lc.count("bootstrap"), 2)
        self.assertEqual(lc.count("bootout"), 1)
        self.assertIn("bootstrap", lc)
        # statusStatus reports installed.
        code3, out3, err3 = self.run_main(["status"])
        self.assertEqual(code3, 0, err3)
        self.assertIn("installed: yes", out3)
        self.assertIn("gistfake1234567890", out3)

    def test_uninstall_and_keep_or_delete_gist(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark", "statusLine": None})
        # Remove the null statusLine first by installing over it.
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        code, out, err = self.run_main(["uninstall"])
        self.assertEqual(code, 0, err)
        data = json.loads(self.read_settings_text())
        self.assertNotIn("statusLine", data)
        self.assertEqual(data["theme"], "dark")
        self.assertFalse(os.path.exists(os.path.join(self.launch, sync.LABEL + ".plist")))
        self.assertEqual(self.gh_methods("DELETE"), [])
        self.assertIn("Kept gist gistfake1234567890", out)
        self.assertIn("uninstall --delete-gist", out)
        self.assertTrue(os.path.isdir(self.home))
        self.assertTrue(os.path.exists(os.path.join(self.home, "sync.py")))
        self.assertTrue(os.path.exists(os.path.join(self.home, "config.json")))

    def test_uninstall_delete_gist_removes_all_own_files_and_folder(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark"})
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        self.write_limits(five={"used_percentage": 10, "resets_at": now + 3600})
        with open(os.path.join(self.home, "sync.log"), "w") as f:
            f.write("log\n")
        with open(os.path.join(self.home, ".tmp-leftover.tmp"), "w") as f:
            f.write("stale\n")
        dest = os.path.join(self.home, "sync.py")
        proc = subprocess.run([PYTHON, dest, "uninstall", "--delete-gist"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, env=dict(os.environ),
                              timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Deleted gist gistfake1234567890", proc.stdout)
        self.assertIn("Removed %s" % os.path.join(self.home, "sync.py"), proc.stdout)
        self.assertIn("Removed %s" % os.path.join(self.home, "config.json"), proc.stdout)
        self.assertIn("Removed %s" % os.path.join(self.home, "limits.json"), proc.stdout)
        self.assertIn("Removed %s" % os.path.join(self.home, "sync.log"), proc.stdout)
        self.assertIn("Removed %s" % os.path.join(self.home, ".tmp-leftover.tmp"), proc.stdout)
        self.assertIn("Removed empty folder %s" % self.home, proc.stdout)
        self.assertFalse(os.path.exists(self.home))
        self.assertEqual(len(self.gh_methods("DELETE")), 1)

    def test_uninstall_delete_gist_keeps_unknown_file_and_folder(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark"})
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        unknown = os.path.join(self.home, "notes.txt")
        with open(unknown, "w") as f:
            f.write("keep me\n")
        self.write_limits(five={"used_percentage": 10, "resets_at": now + 3600})
        with open(os.path.join(self.home, "sync.log"), "w") as f:
            f.write("log\n")
        with open(os.path.join(self.home, ".tmp-x.tmp"), "w") as f:
            f.write("stale\n")
        code, out, err = self.run_main(["uninstall", "--delete-gist"])
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isfile(unknown))
        self.assertEqual(os.listdir(self.home), ["notes.txt"])
        self.assertNotIn("Removed empty folder", out)
        for name in ("sync.py", "config.json", "limits.json", "sync.log", ".tmp-x.tmp"):
            self.assertFalse(os.path.exists(os.path.join(self.home, name)), name)
            self.assertIn("Removed %s" % os.path.join(self.home, name), out)

    def test_uninstall_delete_gist_failure_keeps_config_for_retry(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark"})
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        open(os.path.join(self.gh_state, "fail_delete"), "w").close()
        code, out, err = self.run_main(["uninstall", "--delete-gist"])
        self.assertNotEqual(code, 0)
        self.assertIn("could not delete the gist", err)
        cfg_path = os.path.join(self.home, "config.json")
        self.assertTrue(os.path.isfile(cfg_path))
        with open(cfg_path) as f:
            self.assertEqual(json.load(f)["gistId"], "gistfake1234567890")
        self.assertTrue(os.path.exists(os.path.join(self.home, "sync.py")))
        # Retry after the transient failure succeeds and leaves nothing behind.
        os.remove(os.path.join(self.gh_state, "fail_delete"))
        code, out, err = self.run_main(["uninstall", "--delete-gist"])
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.exists(self.home))

    def test_uninstall_keeps_foreign_statusline_and_delete_flag(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"statusLine": {"type": "command", "command": "other"}})
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        code, out, err = self.run_main(["uninstall", "--delete-gist"])
        self.assertEqual(code, 0, err)
        data = json.loads(self.read_settings_text())
        self.assertEqual(data["statusLine"], {"type": "command", "command": "other"})
        self.assertEqual(len(self.gh_methods("DELETE")), 1)
        self.assertEqual(self.gh_methods("DELETE")[0]["argv"][-1], "/gists/gistfake1234567890")
        self.assertIn("Deleted gist gistfake1234567890", out)

    def test_install_requires_gh_auth(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        open(os.path.join(self.gh_state, "noauth"), "w").close()
        code, out, err = self.run_main(["install"])
        self.assertNotEqual(code, 0)
        self.assertIn("not authenticated", err)
        self.assertFalse(os.path.exists(os.path.join(self.claude, "settings.json")))
        self.assertEqual(self.gh_methods("POST"), [])


class PushTests(Base):
    def test_unchanged_skip_then_change_pushes(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        code, out, err = self.run_main(["push"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.gh_methods("POST")), 1)
        self.assertEqual(len(self.gh_methods("PATCH")), 0)
        self.assertIn("Created secret gist", out)
        with open(os.path.join(self.home, "config.json")) as f:
            cfg = json.load(f)
        self.assertEqual(len(cfg["gistId"]), len("gistfake1234567890"))

        # Second push with no data change within 30 minutes: skip.
        code, out, err = self.run_main(["push"])
        self.assertEqual(code, 0, err)
        self.assertIn("skipping", out)
        self.assertEqual(len(self.gh_methods("PATCH")), 0)
        self.assertEqual(len(self.gh_methods("POST")), 1)

        # Force the last upload older than 30 minutes: push again.
        with open(os.path.join(self.home, "config.json")) as f:
            cfg = json.load(f)
        cfg["lastUploadAt"] = time.time() - 31 * 60
        with open(os.path.join(self.home, "config.json"), "w") as f:
            json.dump(cfg, f)
        code, out, err = self.run_main(["push"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.gh_methods("PATCH")), 1)
        self.assertIn("Updated gist gistfake1234567890", out)

        # Data change within 30 minutes: push again.
        self.write_project("a.jsonl", [
            line(now - 100, mid="m1", rid="r1", out=5),
            line(now - 50, mid="m2", rid="r2", out=7),
        ])
        code, out, err = self.run_main(["push"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.gh_methods("PATCH")), 2)
        patches = self.gh_methods("PATCH")
        body = json.loads(patches[-1]["stdin"])
        content = json.loads(body["files"]["claude-usage.json"]["content"])
        self.assertEqual(sum(d["outputTokens"] for d in content["daily"]), 12)
        self.assertNotIn("claude-usage.json", json.dumps(patches[-1]["argv"])[:200].replace(
            "/gists/gistfake1234567890", ""))
        self.assertTrue(all("claudeTokenDashSync" not in a for a in patches[-1]["argv"]))

    def test_404_does_not_create_new_gist(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        code, out, err = self.run_main(["push"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.gh_methods("POST")), 1)

        open(os.path.join(self.gh_state, "deleted"), "w").close()
        self.write_project("a.jsonl", [
            line(now - 100, mid="m1", rid="r1", out=5),
            line(now - 50, mid="m2", rid="r2", out=7),
        ])
        code, out, err = self.run_main(["push"])
        self.assertNotEqual(code, 0)
        self.assertIn("not found", err.lower())
        self.assertIn("Not creating a new one", err)
        self.assertEqual(len(self.gh_methods("POST")), 1)
        with open(os.path.join(self.home, "config.json")) as f:
            cfg = json.load(f)
        self.assertEqual(cfg["gistId"], "gistfake1234567890")
        self.assertEqual(err.strip().count("\n"), 0)


class PlatformInstallTests(Base):
    def write_crontab(self, text):
        path = os.path.join(self.cb_state, "crontab.txt")
        with open(path, "w") as f:
            f.write(text)
        return path

    def read_crontab(self):
        with open(os.path.join(self.cb_state, "crontab.txt")) as f:
            return f.read()

    def crontab_calls(self):
        path = os.path.join(self.cb_state, "calls.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(x) for x in f if x.strip()]

    def schtasks_calls(self):
        path = os.path.join(self.st_state, "calls.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(x) for x in f if x.strip()]

    def write_settings(self, obj):
        path = os.path.join(self.claude, "settings.json")
        with open(path, "w") as f:
            json.dump(obj, f, indent=2)
        return path

    def test_linux_install_adds_one_line_idempotent_preserves_and_uninstalls(self):
        os.environ["TOKENDASH_PLATFORM"] = "linux"
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark"})
        original = "MAILTO=me\n0 3 * * * /usr/bin/backup --flag %Y\n"
        self.write_crontab(original)

        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        self.assertIn("Installed cron job", out)
        text = self.read_crontab()
        lines = text.splitlines()
        self.assertEqual(lines[0], "MAILTO=me")
        self.assertEqual(lines[1], "0 3 * * * /usr/bin/backup --flag %Y")
        ours = [l for l in lines if l.rstrip().endswith(sync.CRON_MARKER)]
        self.assertEqual(len(ours), 1)
        cron_line = ours[0]
        self.assertTrue(cron_line.startswith("*/5 * * * * "))
        self.assertIn("TOKENDASH_HOME=", cron_line)
        self.assertIn("CLAUDE_CONFIG_DIR=", cron_line)
        self.assertIn("push >>", cron_line)
        self.assertIn("2>&1", cron_line)
        self.assertIn(sync.python_bin(), cron_line)
        self.assertIn(os.path.join(self.home, "sync.py"), cron_line)
        self.assertIn(os.path.join(self.home, "sync.log"), cron_line)

        # Idempotent: second install keeps exactly one line, other lines intact.
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.read_crontab(), text)
        self.assertEqual(self.read_crontab().count(sync.CRON_MARKER), 1)

        code, out, err = self.run_main(["status"])
        self.assertEqual(code, 0, err)
        self.assertIn("installed: yes", out)

        # Uninstall removes only our line.
        code, out, err = self.run_main(["uninstall"])
        self.assertEqual(code, 0, err)
        self.assertIn("Removed cron job.", out)
        self.assertEqual(self.read_crontab(), original)
        self.assertNotIn(sync.CRON_MARKER, self.read_crontab())

    def write_crontab_bytes(self, data):
        with open(os.path.join(self.cb_state, "crontab.txt"), "wb") as f:
            f.write(data)

    def read_crontab_bytes(self):
        with open(os.path.join(self.cb_state, "crontab.txt"), "rb") as f:
            return f.read()

    def test_linux_cron_line_quotes_paths_and_escapes_percent(self):
        os.environ["TOKENDASH_PLATFORM"] = "linux"
        os.environ["CLAUDE_CONFIG_DIR"] = "/tmp/claude dir"
        line = sync._cron_line("/tmp/home with space", "/tmp/sync 100%.py")
        self.assertTrue(line.startswith("*/5 * * * * "))
        self.assertIn("TOKENDASH_HOME='/tmp/home with space'", line)
        self.assertIn("CLAUDE_CONFIG_DIR='/tmp/claude dir'", line)
        self.assertIn("'/tmp/sync 100\\%.py'", line)
        self.assertTrue(line.endswith(sync.CRON_MARKER))

    def test_linux_cron_line_includes_dbus_when_set(self):
        os.environ["TOKENDASH_PLATFORM"] = "linux"
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/tmp/bus sock"
        line = sync._cron_line("/tmp/home", "/tmp/home/sync.py")
        self.assertIn("DBUS_SESSION_BUS_ADDRESS='unix:path=/tmp/bus sock'", line)
        self.assertLess(line.index("DBUS_SESSION_BUS_ADDRESS="),
                        line.index(sync.python_bin()))
        os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
        line2 = sync._cron_line("/tmp/home", "/tmp/home/sync.py")
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", line2)

    def test_linux_crontab_round_trip_is_byte_exact(self):
        os.environ["TOKENDASH_PLATFORM"] = "linux"
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark"})
        original = (b"MAILTO=me\n"
                    b"\n"
                    b"0 3 * * * echo \x0c page\n"
                    b"# raw \xff byte\r\n"
                    b"0 4 * * * other\r\n")
        self.write_crontab_bytes(original)

        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        text = self.read_crontab_bytes()
        marker = sync.CRON_MARKER.encode("utf-8")
        ours = [l for l in text.split(b"\n") if l.rstrip().endswith(marker)]
        self.assertEqual(len(ours), 1)
        cron_line = ours[0]
        self.assertEqual(text, original + cron_line + b"\n")
        self.assertFalse(text.endswith(b"\n\n"))

        # Idempotent install leaves the bytes identical.
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.read_crontab_bytes(), text)

        code, out, err = self.run_main(["uninstall"])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.read_crontab_bytes(), original)

    def test_linux_aborts_on_crontab_read_error_without_losing_crontab(self):
        os.environ["TOKENDASH_PLATFORM"] = "linux"
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        original = "MAILTO=me\n0 3 * * * /usr/bin/backup\n"
        self.write_crontab(original)
        open(os.path.join(self.cb_state, "fail_read"), "w").close()

        code, out, err = self.run_main(["install"])
        self.assertNotEqual(code, 0)
        self.assertIn("could not read the current crontab", err)
        self.assertEqual(self.read_crontab(), original)
        writes = [c for c in self.crontab_calls() if c["argv"] == ["-"]]
        self.assertEqual(writes, [])

    def test_linux_without_crontab_binary_prints_command(self):
        os.environ["TOKENDASH_PLATFORM"] = "linux"
        os.environ["TOKENDASH_CRONTAB"] = os.path.join(self.root, "no-such-crontab")
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        self.assertIn("crontab is not installed", out)
        self.assertIn("*/5 * * * *", out)
        self.assertIn(sync.CRON_MARKER, out)

    def test_windows_install_create_args_statusline_and_uninstall(self):
        os.environ["TOKENDASH_PLATFORM"] = "windows"
        os.environ["TOKENDASH_HOME"] = os.path.join(self.root, "h")
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark"})
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        self.assertIn("Installed scheduled task", out)

        calls = self.schtasks_calls()
        creates = [c for c in calls if c[:1] == ["/Create"]]
        self.assertEqual(len(creates), 1)
        create = creates[0]
        self.assertIn("/F", create)
        self.assertEqual(create[create.index("/TN") + 1], sync.TASK_NAME)
        xml_path = create[create.index("/XML") + 1]
        self.assertFalse(os.path.exists(xml_path), "temp XML file was not deleted")

        with open(os.path.join(self.claude, "settings.json")) as f:
            settings = json.load(f)
        command = settings["statusLine"]["command"]
        self.assertRegex(command,
                         r'^(py -3|python) ".*/sync\.py" --home ".*" statusline$')
        self.assertNotIn("'", command)
        self.assertIn('"', command)
        self.assertTrue(sync.is_ours_statusline(settings["statusLine"],
                                                os.path.join(self.root, "h", "sync.py")))

        code, out, err = self.run_main(["status"])
        self.assertEqual(code, 0, err)
        self.assertIn("installed: yes", out)

        code, out, err = self.run_main(["uninstall"])
        self.assertEqual(code, 0, err)
        calls = self.schtasks_calls()
        self.assertIn(["/Delete", "/F", "/TN", sync.TASK_NAME], calls)
        self.assertIn("Removed scheduled task", out)

    def test_windows_task_command_has_no_261_char_limit(self):
        os.environ["TOKENDASH_PLATFORM"] = "windows"
        long_home = "/" + "x" * 300
        command = sync.windows_task_command(long_home, "/" + "y" * 100)
        self.assertGreater(len(command), 261)
        self.assertIn("--home", command)
        self.assertTrue(command.endswith("push"))

    def test_statusline_recognition_all_platforms_and_old_form(self):
        dest = os.path.join(self.root, "home", "sync.py")
        old = {"type": "command", "command": "/usr/bin/python3 '%s' statusline" % dest}
        self.assertTrue(sync.is_ours_statusline(old, dest))
        win = {"type": "command",
               "command": 'python "%s" statusline' % dest.replace("\\", "/")}
        self.assertTrue(sync.is_ours_statusline(win, dest))
        py = {"type": "command",
              "command": 'py -3 "%s" statusline' % dest.replace("\\", "/")}
        self.assertTrue(sync.is_ours_statusline(py, dest))
        foreign = {"type": "command", "command": "my-status --flag"}
        self.assertFalse(sync.is_ours_statusline(foreign, dest))

    def test_dry_run_changes_nothing(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        path = self.write_settings({"theme": "dark"})
        with open(path, "rb") as f:
            before = f.read()
        dry_home = os.path.join(self.root, "dryhome")
        os.environ["TOKENDASH_HOME"] = dry_home
        code, out, err = self.run_main(["install", "--dry-run"])
        self.assertEqual(code, 0, err)
        self.assertIn("Dry run", out)
        self.assertIn("Would copy sync.py", out)
        self.assertIn("secret gist", out)
        self.assertIn("statusLine", out)
        self.assertIn("schedule", out)
        self.assertFalse(os.path.exists(dry_home))
        with open(path, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertEqual([n for n in os.listdir(self.claude) if n.startswith("settings.json.bak-")], [])
        self.assertEqual(self.gh_methods("POST"), [])
        self.assertEqual(self.gh_methods("PATCH"), [])
        self.assertTrue(all(c["argv"][:2] == ["auth", "status"] for c in self.gh_calls()))
        self.assertFalse(os.path.exists(os.path.join(self.launch, sync.LABEL + ".plist")))
        self.assertFalse(os.path.exists(os.path.join(self.cb_state, "crontab.txt")))
        self.assertEqual(self.schtasks_calls(), [])

    def test_missing_claude_folder_clear_error_no_side_effects(self):
        os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(self.root, "noclause")
        code, out, err = self.run_main(["install"])
        self.assertNotEqual(code, 0)
        self.assertIn("Claude Code folder not found", err)
        self.assertIn("Install Claude Code and use it once", err)
        self.assertEqual(self.gh_calls(), [])
        self.assertFalse(os.path.exists(os.path.join(self.home, "sync.py")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "config.json")))
        self.assertFalse(os.path.exists(os.path.join(self.launch, sync.LABEL + ".plist")))

    def test_missing_gh_clear_error_no_side_effects(self):
        os.remove(self.gh)
        code, out, err = self.run_main(["install"])
        self.assertNotEqual(code, 0)
        self.assertIn("gh CLI not found", err)
        self.assertIn("brew install gh", err)
        self.assertIn("winget install GitHub.cli", err)
        self.assertIn("https://cli.github.com", err)
        self.assertFalse(os.path.exists(os.path.join(self.home, "sync.py")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "config.json")))
        self.assertFalse(os.path.exists(os.path.join(self.claude, "settings.json")))
        self.assertFalse(os.path.exists(os.path.join(self.launch, sync.LABEL + ".plist")))

    def test_missing_gist_scope_clear_error_no_side_effects(self):
        with open(os.path.join(self.gh_state, "scopes"), "w") as f:
            f.write("  Token scopes: 'repo', 'read:org'\n")
        code, out, err = self.run_main(["install"])
        self.assertNotEqual(code, 0)
        self.assertIn("gist scope", err)
        self.assertIn("gh auth refresh -h github.com -s gist", err)
        self.assertEqual(self.gh_methods("POST"), [])
        self.assertFalse(os.path.exists(os.path.join(self.home, "sync.py")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "config.json")))
        self.assertFalse(os.path.exists(os.path.join(self.claude, "settings.json")))

    def test_scopes_with_gist_allowed_and_no_scopes_line_allowed(self):
        with open(os.path.join(self.gh_state, "scopes"), "w") as f:
            f.write("  Token scopes: 'repo', 'gist'\n")
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.gh_methods("POST")), 1)

    def test_unsupported_platform_message(self):
        os.environ["TOKENDASH_PLATFORM"] = "plan9"
        code, out, err = self.run_main(["install"])
        self.assertNotEqual(code, 0)
        self.assertIn("build --out FILE", err)
        self.assertIn("paste the file into the dashboard", err)

    def test_push_with_no_stdout_appends_to_log(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        saved = sys.stdout
        sys.stdout = None
        try:
            code = sync.cmd_push([])
        finally:
            sys.stdout = saved
        self.assertEqual(code, 0)
        log_path = os.path.join(self.home, "sync.log")
        self.assertTrue(os.path.exists(log_path))
        with open(log_path) as f:
            log_text = f.read()
        self.assertIn("Created the secret gist", log_text)
        self.assertNotIn("gistfake1234567890", log_text)


class ReviewFixTests(Base):
    def write_settings(self, obj):
        path = os.path.join(self.claude, "settings.json")
        with open(path, "w") as f:
            json.dump(obj, f, indent=2)
        return path

    def read_settings(self):
        with open(os.path.join(self.claude, "settings.json")) as f:
            return json.load(f)

    def test_uninstall_schedule_error_still_cleans_settings_and_gist(self):
        os.environ["TOKENDASH_PLATFORM"] = "linux"
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark"})
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        open(os.path.join(self.cb_state, "fail_read"), "w").close()
        code, out, err = self.run_main(["uninstall", "--delete-gist"])
        self.assertEqual(code, 1)
        self.assertIn("could not remove the scheduled sync", err)
        self.assertIn("Remove it by hand", err)
        self.assertIn("crontab -e", err)
        self.assertNotIn("statusLine", self.read_settings())
        self.assertEqual(len(self.gh_methods("DELETE")), 1)
        self.assertTrue(os.path.exists(os.path.join(self.home, "sync.py")))
        self.assertTrue(os.path.exists(os.path.join(self.home, "config.json")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "limits.json")))

    def test_linux_install_reads_crontab_before_creating_anything(self):
        os.environ["TOKENDASH_PLATFORM"] = "linux"
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        original = "MAILTO=me\n"
        with open(os.path.join(self.cb_state, "crontab.txt"), "w") as f:
            f.write(original)
        open(os.path.join(self.cb_state, "fail_read"), "w").close()
        code, out, err = self.run_main(["install"])
        self.assertNotEqual(code, 0)
        self.assertIn("could not read the current crontab", err)
        self.assertEqual(self.gh_calls(), [])
        self.assertFalse(os.path.exists(os.path.join(self.home, "config.json")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "sync.py")))
        self.assertFalse(os.path.exists(os.path.join(self.claude, "settings.json")))

    def test_crontab_cant_open_no_such_file_is_empty(self):
        os.environ["TOKENDASH_PLATFORM"] = "linux"
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark"})
        open(os.path.join(self.cb_state, "read_cant_open"), "w").close()
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        self.assertIn("Installed cron job", out)
        with open(os.path.join(self.cb_state, "crontab.txt")) as f:
            text = f.read()
        self.assertEqual(text.count(sync.CRON_MARKER), 1)

    def test_uninstall_plain_not_found_is_not_404(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark"})
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        cfg_path = os.path.join(self.home, "config.json")
        with open(cfg_path) as f:
            cfg = json.load(f)
        cfg["gistId"] = "gist404abc"
        with open(cfg_path, "w") as f:
            json.dump(cfg, f)
        open(os.path.join(self.gh_state, "plain_not_found"), "w").close()
        code, out, err = self.run_main(["uninstall", "--delete-gist"])
        self.assertNotEqual(code, 0)
        self.assertIn("could not delete the gist", err)
        self.assertTrue(os.path.isfile(cfg_path))
        self.assertEqual(len(self.gh_methods("GET")), 0)

    def test_uninstall_delete_404_but_gist_exists(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark"})
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        open(os.path.join(self.gh_state, "forbidden_delete"), "w").close()
        code, out, err = self.run_main(["uninstall", "--delete-gist"])
        self.assertNotEqual(code, 0)
        self.assertIn("The gist still exists but this GitHub account can't delete it",
                      err)
        self.assertIn("gh auth switch", err)
        self.assertEqual(len(self.gh_methods("GET")), 1)
        self.assertTrue(os.path.exists(os.path.join(self.home, "config.json")))
        self.assertTrue(os.path.exists(os.path.join(self.home, "sync.py")))

    def test_uninstall_delete_404_and_get_404_is_gone(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark"})
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        open(os.path.join(self.gh_state, "deleted"), "w").close()
        code, out, err = self.run_main(["uninstall", "--delete-gist"])
        self.assertEqual(code, 0, err)
        self.assertIn("already gone", out)
        self.assertFalse(os.path.exists(self.home))

    def test_uninstall_delete_404_get_500_keeps_config(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark"})
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        open(os.path.join(self.gh_state, "forbidden_delete"), "w").close()
        open(os.path.join(self.gh_state, "fail_get"), "w").close()
        code, out, err = self.run_main(["uninstall", "--delete-gist"])
        self.assertNotEqual(code, 0)
        self.assertIn("could not check whether the gist still exists", err)
        self.assertTrue(os.path.exists(os.path.join(self.home, "config.json")))

    def test_push_plain_not_found_is_not_404(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        code, out, err = self.run_main(["push"])
        self.assertEqual(code, 0, err)
        cfg_path = os.path.join(self.home, "config.json")
        with open(cfg_path) as f:
            cfg = json.load(f)
        cfg["gistId"] = "gist404xyz"
        cfg["lastUploadAt"] = 0
        cfg["lastPayloadHash"] = ""
        with open(cfg_path, "w") as f:
            json.dump(cfg, f)
        open(os.path.join(self.gh_state, "plain_patch_fail"), "w").close()
        code, out, err = self.run_main(["push"])
        self.assertNotEqual(code, 0)
        self.assertIn("could not update the gist", err)
        self.assertNotIn("was not found", err)

    def test_gh_calls_pinned_to_github_com_and_auth_flags(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark"})
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        calls = self.gh_calls()
        auth = [c["argv"] for c in calls if c["argv"][:2] == ["auth", "status"]]
        self.assertTrue(auth)
        self.assertIn("--active", auth[0])
        self.assertIn("--hostname", auth[0])
        self.assertEqual(auth[0][auth[0].index("--hostname") + 1], "github.com")
        for call in calls:
            if call["argv"][:1] == ["api"]:
                self.assertIn("--hostname", call["argv"])
                self.assertEqual(call["argv"][call["argv"].index("--hostname") + 1],
                                 "github.com")

    def test_auth_old_gh_falls_back_without_active_flag(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        open(os.path.join(self.gh_state, "old_gh"), "w").close()
        with open(os.path.join(self.gh_state, "scopes"), "w") as f:
            f.write("  Token scopes: 'repo'\n")
        code, out, err = self.run_main(["install"])
        self.assertNotEqual(code, 0)
        self.assertIn("gist scope", err)
        auth = [c["argv"] for c in self.gh_calls() if c["argv"][:2] == ["auth", "status"]]
        self.assertEqual(len(auth), 2)
        self.assertIn("--active", auth[0])
        self.assertNotIn("--active", auth[1])
        self.assertIn("--hostname", auth[1])

    def test_auth_scopes_any_line_with_gist_ok(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        with open(os.path.join(self.gh_state, "scopes"), "w") as f:
            f.write("  Token scopes: 'repo', 'read:org'\n"
                    "  Token scopes: 'gist'\n")
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)

    def test_settings_reread_before_write_and_symlink_kept(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        target_dir = os.path.join(self.root, "dotfiles")
        os.makedirs(target_dir)
        target = os.path.join(target_dir, "settings.json")
        with open(target, "w") as f:
            json.dump({"theme": "light"}, f, indent=2)
        os.chmod(target, 0o640)
        link = os.path.join(self.claude, "settings.json")
        os.symlink(target, link)
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.islink(link))
        with open(target) as f:
            data = json.load(f)
        self.assertEqual(data["theme"], "light")
        self.assertIn("statusLine", data)
        backups = [n for n in os.listdir(target_dir) if n.startswith("settings.json.bak-")]
        self.assertEqual(len(backups), 1)
        with open(os.path.join(target_dir, backups[0])) as f:
            self.assertEqual(json.load(f), {"theme": "light"})

        # Fresh check sees a foreign statusLine written after the first look.
        dest = os.path.join(self.home, "sync.py")
        with open(target, "w") as f:
            json.dump({"statusLine": {"type": "command", "command": "foreign"}}, f)
        status, _backup = sync._apply_statusline(link, dest)
        self.assertEqual(status, "foreign")
        self.assertEqual(sync._remove_statusline(link, dest)[0], "foreign")
        with open(target) as f:
            self.assertEqual(json.load(f)["statusLine"]["command"], "foreign")
        # Invalid fresh JSON: no write.
        with open(target, "w") as f:
            f.write("{broken")
        with self.assertRaises(sync.SyncError):
            sync._apply_statusline(link, dest)
        with open(target) as f:
            self.assertEqual(f.read(), "{broken")
        self.assertEqual(sync._remove_statusline(link, dest)[0], "invalid")

    def test_settings_reread_detects_added_statusline_on_install(self):
        # Simulate settings.json changing between the pre-check and the write.
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        path = self.write_settings({"theme": "dark"})
        original_read = sync._read_settings_fresh
        calls = {"n": 0}

        def flaky(settings_path, strict=True):
            if calls["n"] == 0:
                with open(path, "w") as f:
                    json.dump({"theme": "dark",
                               "statusLine": {"type": "command", "command": "other"}}, f)
            calls["n"] += 1
            return original_read(settings_path, strict=strict)
        sync._read_settings_fresh = flaky
        try:
            code, out, err = self.run_main(["install"])
        finally:
            sync._read_settings_fresh = original_read
        self.assertEqual(code, 0, err)
        self.assertIn("already has a statusLine", out)
        with open(path) as f:
            self.assertEqual(json.load(f)["statusLine"]["command"], "other")
        self.assertEqual([o for o in os.listdir(self.claude)
                          if o.startswith("settings.json.bak-")], [])

    def _fake_script(self, name, body):
        path = os.path.join(self.root, name)
        with open(path, "w") as f:
            f.write("#!" + sys.executable + "\n" + body)
        os.chmod(path, 0o755)
        return path

    def test_python_bin_requires_xcode_select_and_38(self):
        marker = os.path.join(self.root, "syspy-ran")
        counter = os.path.join(self.root, "xcode-count")
        xcode_fail = self._fake_script("xcode-fail", "import sys\nsys.exit(1)\n")
        xcode_ok = self._fake_script(
            "xcode-ok",
            "import sys\nopen(%r, 'a').write('x')\nsys.exit(0)\n" % counter)
        sys_true = self._fake_script(
            "syspy-true",
            "import sys\nopen(%r, 'w').write('1')\nprint(True)\n" % marker)
        sys_false = self._fake_script("syspy-false", "print(False)\n")

        os.environ["TOKENDASH_XCODE_SELECT"] = xcode_fail
        os.environ["TOKENDASH_SYSTEM_PYTHON"] = sys_true
        sync._PYTHON_BIN_CACHE.clear()
        self.assertEqual(sync.python_bin(), sys.executable)
        self.assertFalse(os.path.exists(marker))

        os.environ["TOKENDASH_XCODE_SELECT"] = xcode_ok
        sync._PYTHON_BIN_CACHE.clear()
        self.assertEqual(sync.python_bin(), "/usr/bin/python3")
        self.assertEqual(sync.python_bin(), "/usr/bin/python3")
        with open(counter) as f:
            self.assertEqual(f.read(), "x")

        os.environ["TOKENDASH_SYSTEM_PYTHON"] = sys_false
        sync._PYTHON_BIN_CACHE.clear()
        self.assertEqual(sync.python_bin(), sys.executable)

    def test_statusline_does_not_run_xcode_checks(self):
        marker = os.path.join(self.root, "xcode-statusline")
        xcode = self._fake_script(
            "xcode-marker",
            "import sys\nopen(%r, 'w').write('1')\nsys.exit(0)\n" % marker)
        env = dict(os.environ)
        env["TOKENDASH_XCODE_SELECT"] = xcode
        proc = subprocess.run(
            [PYTHON, os.path.join(HERE, "sync.py"), "statusline"],
            input=json.dumps({"model": {"display_name": "Opus"}}),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, timeout=20)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "Opus")
        self.assertFalse(os.path.exists(marker))

    def test_statusline_command_quotes_and_home_flag(self):
        home = os.path.join(self.root, "my home's dir")
        os.environ["TOKENDASH_HOME"] = home
        dest = os.path.join(home, "sync.py")
        command = sync.statusline_command(dest)
        self.assertTrue(command.startswith("'"))
        self.assertIn("--home", command)
        self.assertIn("statusline", command)
        self.assertTrue(sync.is_ours_statusline({"type": "command", "command": command}, dest))
        old = {"type": "command",
               "command": "/usr/bin/python3 '%s' statusline" % dest}
        self.assertTrue(sync.is_ours_statusline(old, dest))
        # Spaces and apostrophes in paths survive the shell quoting.
        import shlex
        tokens = shlex.split(command)
        self.assertEqual(tokens[0], sync.python_bin())
        self.assertEqual(tokens[1], dest)
        self.assertEqual(tokens[2:], ["--home", home, "statusline"])

    def test_refuses_foreign_home_files_and_skips_on_uninstall_cleanup(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        with open(os.path.join(self.home, "config.json"), "w") as f:
            json.dump({"mine": True}, f)
        code, out, err = self.run_main(["install"])
        self.assertNotEqual(code, 0)
        self.assertIn("not created by Claude Token Dashboard", err)
        self.assertEqual(self.gh_calls(), [])
        self.assertFalse(os.path.exists(os.path.join(self.claude, "settings.json")))
        # Foreign sync.py also refused.
        os.remove(os.path.join(self.home, "config.json"))
        foreign_sync = os.path.join(self.home, "sync.py")
        with open(foreign_sync, "w") as f:
            f.write("print('other tool')\n")
        code, out, err = self.run_main(["install"])
        self.assertNotEqual(code, 0)
        self.assertIn("sync.py", err)
        self.assertEqual(self.gh_calls(), [])
        # Older config with only known keys is ours.
        os.remove(foreign_sync)
        with open(os.path.join(self.home, "config.json"), "w") as f:
            json.dump({"gistId": "gistfake1234567890", "ghPath": self.gh}, f)
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        with open(os.path.join(self.home, "config.json")) as f:
            self.assertEqual(json.load(f)["tool"], "claude-token-dashboard")
        # Cleanup skips foreign files.
        other = os.path.join(self.root, "otherhome")
        os.makedirs(other)
        with open(os.path.join(other, "config.json"), "w") as f:
            json.dump({"mine": True}, f)
        with open(os.path.join(other, "sync.py"), "w") as f:
            f.write("print('other')\n")
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            sync._cleanup_home(other)
        self.assertTrue(os.path.exists(os.path.join(other, "config.json")))
        self.assertTrue(os.path.exists(os.path.join(other, "sync.py")))
        self.assertIn("Left", buf.getvalue())

    def test_statusline_binary_stdin_and_no_buffer_fallback(self):
        payload = b'{"model": {"display_name": "Opus \xff"}}'
        proc = subprocess.run(
            [PYTHON, os.path.join(HERE, "sync.py"), "statusline"],
            input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=dict(os.environ), timeout=20)
        self.assertEqual(proc.returncode, 0)
        self.assertIn(b"Opus", proc.stdout)
        # Fallback when stdin has no .buffer attribute.
        import io
        saved_stdin, saved_stdout = sys.stdin, sys.stdout
        sys.stdin = io.StringIO(json.dumps({"model": {"display_name": "Sonnet"}}))
        out = io.StringIO()
        sys.stdout = out
        try:
            code = sync.cmd_statusline(None)
        finally:
            sys.stdin, sys.stdout = saved_stdin, saved_stdout
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue().strip(), "Sonnet")

    def test_missing_saved_gh_path_falls_back_to_which(self):
        saved = os.environ.pop("TOKENDASH_GH", None)
        try:
            self.assertEqual(sync._gh_path({"ghPath": "/no/such/gh"}),
                             __import__("shutil").which("gh"))
            self.assertEqual(sync._gh_path({"ghPath": self.gh}), self.gh)
        finally:
            if saved is not None:
                os.environ["TOKENDASH_GH"] = saved

    def test_home_created_0700_and_log_hides_gist_id(self):
        fresh = os.path.join(self.root, "fresh-home")
        os.environ["TOKENDASH_HOME"] = fresh
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        self.assertEqual(stat.S_IMODE(os.stat(fresh).st_mode), 0o700)
        # A later update logged without stdout hides the gist id.
        self.write_project("a.jsonl", [
            line(now - 100, mid="m1", rid="r1", out=5),
            line(now - 50, mid="m2", rid="r2", out=7),
        ])
        saved = sys.stdout
        sys.stdout = None
        try:
            sync.cmd_push([])
        finally:
            sys.stdout = saved
        with open(os.path.join(fresh, "sync.log")) as f:
            text = f.read()
        self.assertIn("Updated the gist.", text)
        self.assertNotIn("gistfake1234567890", text)

    def test_claude_config_dir_saved_used_and_empty_push_skipped(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        code, out, err = self.run_main(["install"])
        self.assertEqual(code, 0, err)
        with open(os.path.join(self.home, "config.json")) as f:
            cfg = json.load(f)
        self.assertEqual(cfg["claudeConfigDir"], self.claude)
        self.assertEqual(cfg["tool"], "claude-token-dashboard")
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        os.remove(os.path.join(self.projects, "a.jsonl"))
        # Push with no entries after a previous upload with entries is skipped.
        code, out, err = self.run_main(["push"])
        self.assertEqual(code, 0, err)
        self.assertIn("No usage entries found", out)
        self.assertEqual(len(self.gh_methods("PATCH")), 0)
        # build uses the saved claudeConfigDir too.
        self.write_project("b.jsonl", [line(now - 80, mid="m2", rid="r2", out=9)])
        out_path = os.path.join(self.root, "saved-cfg.json")
        code, out, err = self.run_main(["build", "--out", out_path])
        self.assertEqual(code, 0, err)
        with open(out_path) as f:
            data = json.load(f)
        self.assertEqual(sum(d["outputTokens"] for d in data["daily"]), 9)

    def test_install_warns_about_token_env(self):
        now = time.time()
        self.write_project("a.jsonl", [line(now - 100, mid="m1", rid="r1", out=5)])
        self.write_settings({"theme": "dark"})
        os.environ["GH_TOKEN"] = "fake-token"
        try:
            code, out, err = self.run_main(["install"])
        finally:
            os.environ.pop("GH_TOKEN", None)
        self.assertEqual(code, 0, err)
        self.assertIn("GH_TOKEN", out)
        self.assertIn("gh auth login", out)

    def test_statusline_hides_expired_windows(self):
        now = time.time()
        self.write_limits(five={"used_percentage": 40, "resets_at": now - 60},
                          seven={"used_percentage": 20, "resets_at": now + 86400})
        proc = self.run_statusline(json.dumps({"model": {"display_name": "Sonnet"}}))
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "Sonnet | week 20%")

    def test_windows_task_xml_runs_on_battery_and_escapes(self):
        os.environ["TOKENDASH_PLATFORM"] = "windows"
        home = "/tmp/a & b <home>"
        dest = "/tmp/a & b <home>/sync.py"
        xml_text = sync.windows_task_xml(home, dest, now=time.time())
        import xml.etree.ElementTree as ET
        root = ET.fromstring(xml_text)
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        self.assertEqual(root.findtext(".//t:Repetition/t:Interval", namespaces=ns), "PT5M")
        self.assertIsNone(root.find(".//t:Repetition/t:Duration", namespaces=ns))
        self.assertEqual(root.findtext(".//t:DisallowStartIfOnBatteries", namespaces=ns), "false")
        self.assertEqual(root.findtext(".//t:StopIfGoingOnBatteries", namespaces=ns), "false")
        self.assertEqual(root.findtext(".//t:StartWhenAvailable", namespaces=ns), "true")
        self.assertEqual(root.findtext(".//t:MultipleInstancesPolicy", namespaces=ns), "IgnoreNew")
        self.assertEqual(root.findtext(".//t:ExecutionTimeLimit", namespaces=ns), "PT5M")
        self.assertEqual(root.findtext(".//t:Principal/t:LogonType", namespaces=ns),
                         "InteractiveToken")
        self.assertEqual(root.findtext(".//t:Principal/t:RunLevel", namespaces=ns),
                         "LeastPrivilege")
        self.assertIn("&amp;", xml_text)
        self.assertEqual(root.findtext(".//t:Exec/t:Command", namespaces=ns),
                         sync._windows_python())
        self.assertIn(dest, root.findtext(".//t:Exec/t:Arguments", namespaces=ns) or "")

    def test_model_names_sanitized_and_other_fallback(self):
        now = time.time()
        arn = ("arn:aws:bedrock:us-east-1:123456789012:inference-profile/"
               "us.anthropic.claude-sonnet-4-5-v1:0")
        self.write_project("arn.jsonl", [
            line(now - 100, model=arn, mid="m1", rid="r1", out=5),
            line(now - 90, model="some-other-model", mid="m2", rid="r2", out=6),
        ])
        payload = sync.build_payload(now=now)
        names = sorted(b["modelName"] for b in payload["daily"][0]["modelBreakdowns"])
        self.assertEqual(names, ["claude-sonnet-4-5-v1", "other"])
        blob = json.dumps(payload)
        for bad in ("123456789012", "us-east-1", "arn:aws", "anthropic"):
            self.assertNotIn(bad, blob)
        self.assertIn("claude-sonnet-4-5-v1", blob)
        self.assertEqual(sync._safe_model("CLAUDE-Opus-5"), "claude-opus-5")
        self.assertEqual(sync._safe_model(""), "other")
        self.assertEqual(sync._safe_model(None), "other")


if __name__ == "__main__":
    unittest.main()
