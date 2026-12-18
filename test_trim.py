"""Tests for the cam trimmer. Run: python -m unittest test_trim -v"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trim  # noqa: E402

BASH = shutil.which("bash") or r"C:\Program Files\Git\bin\bash.exe"


class TrimText(unittest.TestCase):
    def test_small_output_untouched(self):
        text = "\n".join(f"line {i}" for i in range(100))
        self.assertEqual(trim.trim_text(text), (text, False))

    def test_big_output_keeps_head_tail_errors_and_path(self):
        lines = [f"compiling module_{i}.py with flags -O{i % 3}" if i % 2 else f"step {i}: link {i * 7} objects" for i in range(1000)]
        lines[500] = "ERROR: module_500 failed to import"
        shown, trimmed = trim.trim_text("\n".join(lines), "C:/x/full.log")
        self.assertTrue(trimmed)
        self.assertIn("step 0:", shown)               # head
        self.assertIn("module_999.py", shown)         # tail
        self.assertIn("ERROR: module_500", shown)     # key line from the middle
        self.assertIn("501|", shown)                  # with its line number
        self.assertIn("C:/x/full.log", shown)         # path to the full output
        self.assertLess(len(shown), 8_000)

    def test_progress_lines_fold(self):
        lines = ["start"] + [f"Downloading {i}%" for i in range(300)] + ["done"]
        shown, trimmed = trim.trim_text("\n".join(lines))
        self.assertTrue(trimmed)
        self.assertIn("[298 similar lines folded]", shown)
        self.assertIn("Downloading 0%", shown)
        self.assertIn("Downloading 299%", shown)
        self.assertIn("done", shown)

    def test_long_single_line_cut(self):
        shown, trimmed = trim.trim_text("x" * 50_000)
        self.assertTrue(trimmed)
        self.assertLess(len(shown), 3_000)


class PreHook(unittest.TestCase):
    def run_pre(self, command, **extra):
        data = {"tool_name": "Bash", "permission_mode": "default", "tool_input": dict(command=command, **extra)}
        out = trim.hook_pre(json.dumps(data))
        return json.loads(out) if out else None

    def test_wraps_plain_command(self):
        res = self.run_pre("npm test", description="Run tests")
        cmd = res["hookSpecificOutput"]["updatedInput"]["command"]
        self.assertIn("npm test", cmd)
        self.assertIn("ccd_trim_f", cmd)
        self.assertEqual(res["hookSpecificOutput"]["updatedInput"]["description"], "Run tests")
        self.assertNotIn("permissionDecision", res["hookSpecificOutput"])  # never approves anything

    def test_skips_exact_output_commands(self):
        for c in ["git diff", "cat file.py", "sed -n 1,20p a.txt", "ls | head -5",
                  "echo hi # full", "python x.py; exit 1", "server &", "git show HEAD"]:
            self.assertIsNone(self.run_pre(c), c)

    def test_skips_auto_mode(self):
        data = {"tool_name": "Bash", "permission_mode": "auto", "tool_input": {"command": "npm test"}}
        self.assertEqual(trim.hook_pre(json.dumps(data)), "")

    def test_skips_unknown_mode(self):
        data = {"tool_name": "Bash", "tool_input": {"command": "npm test"}}
        self.assertEqual(trim.hook_pre(json.dumps(data)), "")

    def test_skips_background(self):
        self.assertIsNone(self.run_pre("npm run build", run_in_background=True))

    def test_other_tools_ignored(self):
        self.assertEqual(trim.hook_pre(json.dumps({"tool_name": "Read", "tool_input": {}})), "")


@unittest.skipUnless(os.path.exists(BASH), "Git Bash not found")
class WrappedInBash(unittest.TestCase):
    """Runs the rewritten command in a real bash, the way the Bash tool would."""

    def run_wrapped(self, command):
        path = trim.new_out_path("test")
        script = trim.wrap_command(command, path) + '\necho "CWD=$(pwd)"'
        r = subprocess.run([BASH, "-c", script], capture_output=True)
        return r.returncode, r.stdout.decode("utf-8", "replace"), path

    def test_small_output_same_and_file_removed(self):
        rc, out, path = self.run_wrapped("echo hello; echo oops >&2")
        self.assertEqual(rc, 0)
        self.assertIn("hello", out)
        self.assertIn("oops", out)                    # stderr still shown
        self.assertNotIn("[cam-trim:", out)
        self.assertFalse(os.path.exists(path))

    def test_exit_code_kept(self):
        rc, out, _ = self.run_wrapped("echo bad; false")
        r2 = subprocess.run([BASH, "-c", trim.wrap_command("false", trim.new_out_path("t")) + "\necho rc=$?"],
                            capture_output=True)
        self.assertIn("rc=1", r2.stdout.decode())

    def test_cd_carries_over(self):
        tmp = tempfile.mkdtemp().replace("\\", "/")
        rc, out, _ = self.run_wrapped(f'cd "{tmp}"')
        self.assertIn("CWD=", out)
        self.assertIn(os.path.basename(tmp), out)

    def test_heredoc_and_big_output(self):
        cmd = "cat <<'EOF'\nheredoc ok\nEOF\nfor i in $(seq 1 2000); do echo \"row $i value\"; done; echo 'FATAL near end'"
        rc, out, path = self.run_wrapped(cmd)
        self.assertIn("heredoc ok", out)
        self.assertIn("row 2000", out)
        self.assertIn("FATAL near end", out)
        self.assertIn("cam-trim", out)
        self.assertTrue(os.path.exists(path))
        self.assertLess(len(out), 8_000)
        os.remove(path)


class PostHook(unittest.TestCase):
    def test_huge_mcp_text_trimmed(self):
        data = {"tool_name": "mcp__scheduled-tasks__list_task_runs",
                "tool_response": [{"type": "text", "text": "a" * 100_000}]}
        res = json.loads(trim.hook_post(json.dumps(data)))
        text = res["hookSpecificOutput"]["updatedMCPToolOutput"][0]["text"]
        self.assertLess(len(text), 25_000)
        self.assertIn("cam-trim", text)

    def test_small_mcp_untouched(self):
        data = {"tool_name": "mcp__x__y", "tool_response": [{"type": "text", "text": "short"}]}
        self.assertEqual(trim.hook_post(json.dumps(data)), "")

    def test_exact_tools_skipped(self):
        data = {"tool_name": "mcp__claude-artifacts__read_artifact",
                "tool_response": [{"type": "text", "text": "a" * 100_000}]}
        self.assertEqual(trim.hook_post(json.dumps(data)), "")


if __name__ == "__main__":
    unittest.main()
