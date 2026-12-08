import shutil
import subprocess
import unittest
from pathlib import Path

HOST = Path(__file__).resolve().parent.parent / "windows" / "host.ps1"
TEXT = HOST.read_text()
PWSH = shutil.which("pwsh")


def function_body(name):
    start = TEXT.index(f"function {name}")
    depth = 0
    for index in range(TEXT.index("{", start), len(TEXT)):
        depth += {"{": 1, "}": -1}.get(TEXT[index], 0)
        if depth == 0:
            return TEXT[start:index + 1]
    raise AssertionError(name)


@unittest.skipUnless(PWSH, "PowerShell is not installed")
class EnterPlan(unittest.TestCase):
    def plan(self, state, backup):
        script = function_body("Get-EnterPlan") + f"\ntry {{ Get-EnterPlan '{state}' ${backup} }} catch {{ 'ERROR' }}"
        out = subprocess.run([PWSH, "-NoProfile", "-Command", script], capture_output=True, text=True, check=True)
        return out.stdout.strip()

    def test_decision_table(self):
        cases = {
            ("missing", "false"): "link", ("missing", "true"): "link",
            ("junction-profile", "true"): "reuse", ("junction-profile", "false"): "reuse",
            ("real", "false"): "backup-and-link", ("real", "true"): "ERROR",
            ("junction-other", "false"): "ERROR", ("file", "false"): "ERROR",
        }
        for (state, backup), expected in cases.items():
            with self.subTest(state=state, backup=backup):
                self.assertEqual(self.plan(state, backup), expected)


if __name__ == "__main__":
    unittest.main()
