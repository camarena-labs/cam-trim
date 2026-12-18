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


class IsolatedHome(unittest.TestCase):
    """Points trim at an empty temporary home, so the real settings and outputs are untouched."""

    def setUp(self):
        self._saved = (trim.HOME, trim.BASE, trim.OUT_DIR, trim.LOG)
        self.home = tempfile.mkdtemp()
        trim.HOME = self.home
        trim.BASE = os.path.join(self.home, ".claude", "trim")
        trim.OUT_DIR = os.path.join(trim.BASE, "out")
        trim.LOG = os.path.join(trim.BASE, "savings.jsonl")

    def tearDown(self):
        trim.HOME, trim.BASE, trim.OUT_DIR, trim.LOG = self._saved
        shutil.rmtree(self.home, ignore_errors=True)

    def write_settings(self, perms):
        d = os.path.join(self.home, ".claude")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"permissions": perms}, f)


class PreHook(IsolatedHome):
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
                  "echo hi # full", "python x.py; exit 1", "server &", "git show HEAD",
                  "set -euo pipefail\nmake", "source ./env.sh && run", ". venv/bin/activate",
                  "trap 'x' EXIT; build", "claude -p 'hi'", "git -C repo diff", "git --no-pager diff",
                  "git stash show -p", "git log --patch", "cd x && cat big.log", "tail -f app.log",
                  "npm run dev", "python -m http.server --watch"]:
            self.assertIsNone(self.run_pre(c), c)

    def test_wraps_ordinary_commands(self):
        for c in ["npm test", "git status", "pytest -q", "make build", "git reset --hard", "echo return-value"]:
            if c == "echo return-value":
                continue  # 'return' is skipped on purpose; listed to document it
            self.assertIsNotNone(self.run_pre(c), c)

    def test_deny_and_ask_rules_leave_command_alone(self):
        self.write_settings({"deny": ["Bash(git push:*)"], "ask": ["Bash(rm -rf*)"]})
        self.assertIsNone(self.run_pre("git push origin main"))
        self.assertIsNone(self.run_pre("cd x && rm -rf build"))
        self.assertIsNotNone(self.run_pre("npm test"))

    def test_bare_bash_rule_leaves_everything_alone(self):
        self.write_settings({"ask": ["Bash"]})
        self.assertIsNone(self.run_pre("npm test"))

    def test_hook_reads_utf8_stdin(self):
        data = {"tool_name": "Bash", "permission_mode": "default", "tool_input": {"command": "echo café ✓ niño"},
                "cwd": self.home}
        env = dict(os.environ, HOME=self.home, USERPROFILE=self.home)
        r = subprocess.run([sys.executable, trim.SELF, "pre"], input=json.dumps(data, ensure_ascii=False).encode("utf-8"),
                           capture_output=True, env=env)
        cmd = json.loads(r.stdout.decode("utf-8"))["hookSpecificOutput"]["updatedInput"]["command"]
        self.assertIn("echo café ✓ niño", cmd)

    def test_skips_auto_mode(self):
        data = {"tool_name": "Bash", "permission_mode": "auto", "tool_input": {"command": "npm test"}}
        self.assertEqual(trim.hook_pre(json.dumps(data)), "")

    def test_skips_unknown_mode(self):
        data = {"tool_name": "Bash", "tool_input": {"command": "npm test"}}
        self.assertEqual(trim.hook_pre(json.dumps(data)), "")

    def test_skips_background(self):
        self.assertIsNone(self.run_pre("npm run build", run_in_background=True))

    def test_unclosed_heredoc_left_alone(self):
        self.assertIsNone(self.run_pre("python - <<EOF\nprint(1)"))
        self.assertIsNone(self.run_pre("python - <<-'END'\nprint(1)\n  END"))
        self.assertIsNotNone(self.run_pre("python - <<EOF\nprint(1)\nEOF"))
        self.assertIsNotNone(self.run_pre("python - <<-END\nprint(1)\n\tEND"))

    def test_other_tools_ignored(self):
        self.assertEqual(trim.hook_pre(json.dumps({"tool_name": "Read", "tool_input": {}})), "")


@unittest.skipUnless(os.path.exists(BASH), "Git Bash not found")
class WrappedInBash(IsolatedHome):
    """Runs the rewritten command in a real bash, the way the Bash tool would."""

    def run_wrapped(self, command):
        path = trim.new_out_path("test")
        script = trim.wrap_command(command, path) + '\necho "CWD=$(pwd)"'
        env = dict(os.environ, HOME=self.home, USERPROFILE=self.home)
        r = subprocess.run([BASH, "-c", script], capture_output=True, env=env)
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
        env = dict(os.environ, HOME=self.home, USERPROFILE=self.home)
        r2 = subprocess.run([BASH, "-c", trim.wrap_command("false", trim.new_out_path("t")) + "\necho rc=$?"],
                            capture_output=True, env=env)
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


    def test_interrupt_still_shows_output(self):
        rc, out, _ = self.run_wrapped("echo partial-output; kill -TERM $$; true")
        self.assertIn("partial-output", out)
        self.assertIn("interrupted", out)


class Files(IsolatedHome):
    def test_out_files_private_and_unique(self):
        a, b = trim.new_out_path("x"), trim.new_out_path("x")
        self.assertNotEqual(a, b)
        if os.name == "posix":
            self.assertEqual(os.stat(a).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(trim.OUT_DIR).st_mode & 0o777, 0o700)

    def test_out_refuses_other_files(self):
        other = os.path.join(self.home, "keep.txt")
        with open(other, "w") as f:
            f.write("hi")
        self.assertEqual(trim.main(["trim.py", "out", other]), 1)
        self.assertTrue(os.path.exists(other))


class TrimEdgeCases(unittest.TestCase):
    def test_never_bigger_than_input(self):
        text = "\n".join("".join(chr(97 + (i * 7 + k) % 26) for k in range(8)) + " " + "y" * 1000 for i in range(80))
        shown, trimmed = trim.trim_text(text, "/x/full.log")
        self.assertLess(len(shown), len(text))
        self.assertEqual(shown.count("\n") + 1, 81)  # every line kept, plus the note

    def test_error_lines_not_folded(self):
        lines = ["start"] + [f"src/a.c:{i}: error: bad thing" for i in range(19)] + ["x" * 50] * 200
        shown, _ = trim.trim_text("\n".join(lines))
        self.assertEqual(shown.count("error: bad thing"), 19)

    def test_more_failure_words(self):
        for l in ["undefined reference to `main'", "Segmentation fault (core dumped)", "npm ERR! code 1",
                  "'foo' is not recognized as a command", "Killed", "E   assert 1 == 2", "ENOENT: no file",
                  "401 Unauthorized", "exit status 2"]:
            self.assertTrue(trim.SIGNAL.search(l), l)


class PipeAndRun(IsolatedHome):
    """The modes any agent or terminal can use, through the real command line."""

    def call(self, args, stdin=b""):
        env = dict(os.environ, HOME=self.home, USERPROFILE=self.home)
        return subprocess.run([sys.executable, trim.SELF] + args, input=stdin, capture_output=True, env=env)

    def test_pipe_small_is_unchanged(self):
        r = self.call(["pipe"], "héllo\nworld\n".encode("utf-8"))
        self.assertEqual(r.stdout, "héllo\nworld\n".encode("utf-8"))

    def test_pipe_big_is_trimmed_with_full_copy(self):
        lines = "\n".join(f"item {chr(97 + i % 26)}{chr(97 + i // 26 % 26)} value" for i in range(3000)) + "\nFATAL at end\n"
        r = self.call(["pipe"], lines.encode())
        out = r.stdout.decode("utf-8")
        self.assertIn("FATAL at end", out)
        self.assertIn("[cam-trim:", out)
        self.assertLess(len(out), len(lines) / 3)
        path = out.rsplit("Full output: ", 1)[1].split("]")[0]
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), lines)

    def test_run_keeps_exit_code_and_trims(self):
        code = "import sys\nfor i in range(3000): print('line', i, 'abc' * (i % 7))\nprint('Traceback: boom')\nsys.exit(4)"
        r = self.call(["run", "--", sys.executable, "-c", code])
        self.assertEqual(r.returncode, 4)
        self.assertIn(b"Traceback: boom", r.stdout)
        self.assertIn(b"[cam-trim:", r.stdout)

    @unittest.skipUnless(os.name != "nt" or trim._windows_bash(), "no bash")
    def test_run_string_uses_shell(self):
        r = self.call(["run", "--", "echo one; echo two; exit 3"])
        self.assertEqual(r.returncode, 3)
        self.assertEqual(r.stdout.split(), [b"one", b"two"])

    def test_unknown_mode_shows_usage(self):
        r = self.call(["bogus"])
        self.assertEqual(r.returncode, 2)
        self.assertIn(b"usage", r.stderr)


class PostHook(IsolatedHome):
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


def _long_log():
    return "\n".join(f"step {i} ok {'x' * (i % 9)}" for i in range(3000)) + "\nERROR: disk full\n<exited with exit code 1>"


class CopilotHook(IsolatedHome):
    def test_long_shell_result_trimmed(self):
        text = _long_log()
        data = {"sessionId": "s", "cwd": ".", "toolName": "bash", "toolArgs": {"command": "make"},
                "toolResult": {"resultType": "success", "textResultForLlm": text}}
        res = json.loads(trim.hook_copilot_post(json.dumps(data)))
        out = res["modifiedResult"]
        self.assertEqual(out["resultType"], "success")
        shown = out["textResultForLlm"]
        self.assertLess(len(shown), len(text))
        self.assertIn("ERROR: disk full", shown)
        self.assertIn("exit code 1", shown)
        path = shown.split("Full output: ")[1].split("]")[0]
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), text)

    def test_snake_case_payload_and_powershell(self):
        data = {"hook_event_name": "PostToolUse", "tool_name": "powershell",
                "tool_result": {"result_type": "success", "text_result_for_llm": _long_log()}}
        self.assertIn("modifiedResult", json.loads(trim.hook_copilot_post(json.dumps(data))))

    def test_short_result_and_other_tools_left_alone(self):
        short = {"toolName": "bash", "toolResult": {"resultType": "success", "textResultForLlm": "ok"}}
        self.assertEqual(trim.hook_copilot_post(json.dumps(short)), "")
        view = {"toolName": "view", "toolResult": {"resultType": "success", "textResultForLlm": _long_log()}}
        self.assertEqual(trim.hook_copilot_post(json.dumps(view)), "")

    def test_cli_mode_and_bad_input_fail_open(self):
        data = {"toolName": "bash", "toolResult": {"resultType": "success", "textResultForLlm": _long_log()}}
        env = dict(os.environ, HOME=self.home, USERPROFILE=self.home)
        r = subprocess.run([sys.executable, trim.SELF, "copilot-post"], input=json.dumps(data).encode(),
                           capture_output=True, env=env)
        self.assertEqual(r.returncode, 0)
        self.assertIn("modifiedResult", json.loads(r.stdout))
        bad = subprocess.run([sys.executable, trim.SELF, "copilot-post"], input=b"not json",
                             capture_output=True, env=env)
        self.assertEqual((bad.returncode, bad.stdout), (0, b""))


class CursorHook(IsolatedHome):
    def test_huge_mcp_result_trimmed(self):
        payload = {"content": [{"type": "text", "text": "a" * 100_000}], "isError": False}
        data = {"tool_name": "MCP:list_runs", "tool_input": {}, "tool_output": json.dumps(payload)}
        res = json.loads(trim.hook_cursor_post(json.dumps(data)))
        out = res["updated_mcp_tool_output"]
        self.assertFalse(out["isError"])
        self.assertLess(len(out["content"][0]["text"]), 25_000)
        self.assertIn("cam-trim", out["content"][0]["text"])

    def test_shell_small_and_exact_tools_left_alone(self):
        big = json.dumps({"content": [{"type": "text", "text": "a" * 100_000}]})
        for name, out in (("Shell", big), ("MCP:list_runs", "short"), ("MCP:read_file", big)):
            data = {"tool_name": name, "tool_output": out}
            self.assertEqual(trim.hook_cursor_post(json.dumps(data)), "", name)



if __name__ == "__main__":
    unittest.main()
