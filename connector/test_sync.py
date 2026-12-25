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

PYTHON = "/usr/bin/python3"

FAKE_GH = r'''#!/usr/bin/python3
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
    sys.exit(0 if not os.path.exists(os.path.join(state, "noauth")) else 1)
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
        if os.path.exists(os.path.join(state, "deleted")):
            sys.stderr.write("gh: Not Found (HTTP 404)\n")
            sys.exit(1)
        print("{}")
        sys.exit(0)
    if method == "DELETE":
        if os.path.exists(os.path.join(state, "deleted")):
            sys.stderr.write("gh: Not Found (HTTP 404)\n")
            sys.exit(1)
        print("{}")
        sys.exit(0)
sys.stderr.write("unexpected fake gh args: %r\n" % (argv,))
sys.exit(1)
'''

FAKE_LAUNCHCTL = r'''#!/usr/bin/python3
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
        os.makedirs(self.gh_state, exist_ok=True)
        os.makedirs(self.lc_state, exist_ok=True)
        self.gh = os.path.join(self.root, "fake-gh")
        self.lc = os.path.join(self.root, "fake-launchctl")
        for path, body in ((self.gh, FAKE_GH), (self.lc, FAKE_LAUNCHCTL)):
            with open(path, "w") as f:
                f.write(body)
            os.chmod(path, 0o755)
        os.environ["TOKENDASH_HOME"] = self.home
        os.environ["CLAUDE_CONFIG_DIR"] = self.claude
        os.environ["TOKENDASH_LAUNCH_DIR"] = self.launch
        os.environ["TOKENDASH_GH"] = self.gh
        os.environ["TOKENDASH_LAUNCHCTL"] = self.lc
        os.environ["FAKE_GH_STATE"] = self.gh_state
        os.environ["FAKE_LAUNCHCTL_STATE"] = self.lc_state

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
                          "command": "/usr/bin/python3 '%s' statusline" % dest})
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
        self.assertEqual(pl["ProgramArguments"], ["/usr/bin/python3", dest, "push"])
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


if __name__ == "__main__":
    unittest.main()
