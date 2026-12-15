import os
import unittest
from unittest.mock import patch
from uuid import uuid4
from cleaning import workspace as w
from cleaning.isolation import IsolationError, attempt_active


class GuardTests(unittest.TestCase):
    def test_fail_closed_without_consent_or_digest(self):
        for flag, reason in (
            ("0", "workspace_disabled"),
            ("1", "workspace_configuration"),
        ):
            with (
                patch.dict(os.environ, DATAAGENT_WORKSPACE_CLI=flag),
                self.assertRaisesRegex(IsolationError, reason),
            ):
                w.execute("unsafe:latest", uuid4().hex, "true", {}, {})


@unittest.skipUnless(
    os.environ.get("DATAAGENT_TEST_CLI_IMAGE"), "requires Linux AIO digest"
)
@patch.dict(os.environ, DATAAGENT_WORKSPACE_CLI="1")
class ContainerTests(unittest.TestCase):
    def turn(self, command, files=None, **kw):
        handle = uuid4().hex
        try:
            return w.execute(
                os.environ["DATAAGENT_TEST_CLI_IMAGE"],
                handle,
                command,
                {"sample.csv": b"x\n2\n4\n"},
                files or {},
                **kw,
            )
        finally:
            self.assertFalse(attempt_active(handle))

    def test_isolation_edit_replay(self):
        obs, files = self.turn("""set -eu
test ! -S /var/run/docker.sock
test -z "${DEEPSEEK_API_KEY:-}"
! touch /etc/demo
if echo x >> /inputs/sample.csv; then exit 2; fi
cat > check.py <<'PY'
import pandas, numpy, socket, docx, openpyxl
s=socket.socket()
s.settimeout(.3)
assert s.connect_ex(('192.0.2.1',80))!=0
print(pandas.read_csv('/inputs/sample.csv').x.sum())
PY
python3 check.py""")
        self.assertEqual(obs["exit_code"], 0, obs)
        self.assertEqual(obs["stdout"].strip(), "6")
        other, _ = self.turn("test ! -f check.py")
        self.assertEqual(other["exit_code"], 0)
        fixed, _ = self.turn(
            "sed -i 's/sum()/mean()/' check.py; python3 check.py", files
        )
        self.assertEqual(fixed["stdout"].strip(), "3.0", fixed)

    def test_limits(self):
        for cmd, reason in (
            ("ln -s /inputs/sample.csv x", "unsafe"),
            ("sleep 5", "timeout"),
            ("sleep 6 &", "background"),
        ):
            with self.subTest(cmd=cmd), self.assertRaisesRegex(IsolationError, reason):
                self.turn(cmd, timeout=1)
        from cleaning.console import OUTPUT_LIMIT

        out, _ = self.turn("head -c 45536 /dev/zero | tr '\\000' x")
        self.assertFalse(out["truncated"])
        self.assertEqual(len(out["stdout"]), 45536)
        out, files = self.turn(
            f"python3 -c \"print('A' * {OUTPUT_LIMIT - 1} + '门店合计')\""
        )
        self.assertTrue(out["truncated"])
        page = out["output_pages"]["stdout"]
        self.assertEqual(page["next_byte"], OUTPUT_LIMIT - 1)
        rest, _ = self.turn(
            f"tail -c +{page['next_byte'] + 1} {page['file']}", files
        )
        self.assertEqual(out["stdout"] + rest["stdout"], "A" * (OUTPUT_LIMIT - 1) + "门店合计\n")
        out, files = self.turn("head -c 5242880 /dev/zero")
        self.assertTrue(out["truncated"])
        self.assertNotIn("file", out["output_pages"]["stdout"])
        self.assertFalse(files)
