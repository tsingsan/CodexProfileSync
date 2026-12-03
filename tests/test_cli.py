import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from contextvars import copy_context
from pathlib import Path
from unittest.mock import patch

from cli import main
from core import Auth, SyncError
from i18n import set_language
from project_state import ACCOUNT_STATE, STATE_FILE
from quota import codex_executable, read_quota
from settings import Settings
from test_core import auth


class CLITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.profiles = root / "profiles"
        self.codex = root / "codex"
        self.profiles.mkdir()
        self.codex.mkdir()
        self.local = self.codex / "auth.json"
        self.local.write_bytes(auth("personal", token="do-not-print-personal"))
        (self.profiles / "Personal.json").write_bytes(self.local.read_bytes())
        (self.profiles / "Work account.JSON").write_bytes(auth("work", token="do-not-print-work"))
        (self.profiles / "Invalid.json").write_text("invalid secret", encoding="utf-8")
        config = patch.dict(os.environ, {"CODEX_PROFILE_SYNC_CONFIG": str(root / "config")})
        config.start()
        self.addCleanup(config.stop)
        Settings(str(self.profiles), str(self.codex), language="en").save()

    def invoke(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = copy_context().run(main, args)
        return code, output.getvalue(), errors.getvalue()

    def test_list_marks_current_and_keeps_credentials_out_of_output(self):
        with patch("quota.codex_executable") as executable:
            code, output, errors = self.invoke("list")
        executable.assert_not_called()
        self.assertEqual(code, 0)
        self.assertIn("* 'Personal.json'", output)
        self.assertIn("  'Work account.JSON'", output)
        self.assertIn("Skipped 'Invalid'", errors)
        self.assertNotIn("do-not-print", output + errors)
        self.assertNotIn("invalid secret", output + errors)

    def test_switch_resolves_name_and_keeps_existing_process_protection(self):
        (self.codex / STATE_FILE).write_text(
            json.dumps({ACCOUNT_STATE: {"owner": None, "inactive": {}}}), encoding="utf-8")
        with patch("project_state.ensure_codex_closed", side_effect=SyncError("Codex is running")):
            code, _, errors = self.invoke("switch", "Work account")
        self.assertEqual(code, 1)
        self.assertIn("Codex is running", errors)
        self.assertEqual(Auth.parse(self.local.read_bytes()).account_id, "personal")
        with patch("project_state.ensure_codex_closed"):
            code, output, _ = self.invoke("switch", "Work account")
        self.assertEqual(code, 0)
        self.assertIn("Switched to Work account", output)
        self.assertEqual(self.local.read_bytes(), (self.profiles / "Work account.JSON").read_bytes())

    def test_list_with_quota_keeps_other_rows_when_one_profile_is_rejected(self):
        with patch("quota.codex_executable", return_value="fake-codex"), patch(
            "quota.read_quota", side_effect=[SyncError("Rejected"), {300: (75, None)}]
        ):
            code, output, _ = self.invoke("list", "--quota")
        self.assertEqual(code, 1)
        self.assertIn("'Personal.json'  Quota unavailable: Rejected", output)
        self.assertIn("'Work account.JSON'  5h left 75% | 1w left N/A", output)


FAKE_APP_SERVER = """
import json, os, pathlib, sys

assert pathlib.Path.cwd().samefile(os.environ["CODEX_HOME"])
assert not pathlib.Path("auth.json").exists()
assert "OPENAI_API_KEY" not in os.environ

def receive(method):
    message = json.loads(sys.stdin.readline())
    assert message["method"] == method
    return message

def reply(request, result):
    print(json.dumps({"id": request["id"], "result": result}), flush=True)

init = receive("initialize")
assert init["params"]["capabilities"]["experimentalApi"] is True
reply(init, {})
receive("initialized")
login = receive("account/login/start")
assert login["params"] == {
    "type": "chatgptAuthTokens", "accessToken": "only-this-token", "chatgptAccountId": "test"
}
reply(login, {"type": "chatgptAuthTokens"})
usage = receive("account/rateLimits/read")
if sys.argv[1] == "refresh":
    print(json.dumps({"id": 1, "method": "account/chatgptAuthTokens/refresh"}), flush=True)
    response = json.loads(sys.stdin.readline())
    assert response["error"]["code"] == -32601
else:
    reply(usage, {"rateLimits": {"limitId": "other"}, "rateLimitsByLimitId": {"codex": {
        "limitId": "codex",
        "primary": {"windowDurationMins": 10080, "usedPercent": 40, "resetsAt": 1700000000},
        "secondary": {"windowDurationMins": 300, "usedPercent": 100}
    }}})
assert not sys.stdin.readline()
"""


class QuotaTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows desktop installation layout")
    def test_find_desktop_runtime_without_codex_on_path(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {
            "LOCALAPPDATA": root, "CODEX_CLI_PATH": ""
        }), patch("quota.os.get_exec_path", return_value=[]):
            bin_dir = Path(root) / "OpenAI" / "Codex" / "bin"
            older = bin_dir / "first" / "codex.exe"
            newer = bin_dir / "second" / "codex.exe"
            for index, path in enumerate((older, newer)):
                path.parent.mkdir(parents=True)
                path.touch()
                os.utime(path, (1700000000 + index, 1700000000 + index))
            (bin_dir / "incomplete").mkdir()
            self.assertEqual(Path(codex_executable()), newer)

    def query(self, scenario):
        set_language("en")
        profile = Auth.parse(json.dumps({"tokens": {
            "account_id": "test", "access_token": "only-this-token", "refresh_token": "never-send"
        }}).encode())

        def launch(command, home, env):
            return subprocess.Popen([sys.executable, "-u", "-c", FAKE_APP_SERVER, scenario],
                                    cwd=home, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE)

        with patch.dict(os.environ, {"OPENAI_API_KEY": "unused-test-key"}), patch(
            "quota.start_app_server", side_effect=launch
        ):
            return read_quota("fake-codex", profile)

    def test_app_server_uses_access_token_only_and_maps_windows_by_duration(self):
        result = copy_context().run(self.query, "quota")
        self.assertEqual(result[300], (0, None))
        self.assertEqual(result[10080][0], 60)
        self.assertEqual(result[10080][1].timestamp(), 1700000000)

    def test_app_server_refresh_is_declined(self):
        with self.assertRaisesRegex(SyncError, "access token was rejected"):
            copy_context().run(self.query, "refresh")
