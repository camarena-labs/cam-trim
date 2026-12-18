"""cam-trim: trim long command output before an AI agent reads it.

Why: in our measurements, over half of the tool text Claude read came from results
over 4,000 characters, and long Bash output alone was 30 %. Trimming the noisy middle
of those saves context and usage, with no proxy and nothing leaving your machine.

Use anywhere (any AI agent, CI logs, a terminal):
  some-command | cam-trim          Trims what it reads; the full text is saved to a file.
  cam-trim run -- some-command     Runs the command, trims its output, keeps its exit code.

Claude Code hooks (automatic):
  trim.py pre          PreToolUse hook for Bash. Rewrites the command so its output
                       goes to a private local file, then prints a trimmed view of it.
  trim.py out F        Prints file F trimmed (called by the rewritten command).
  trim.py post         PostToolUse hook for MCP tools. Trims huge text results.
  trim.py report [D]   Savings over the last D days (default 1).

If the hook itself fails, the command or result is left exactly as it was. Commands that
could end the shell early (exit, exec, set -e, trap, source) are never rewritten, because
their output could not be shown afterwards.

The full output of every trimmed result is kept for 3 days in ~/.claude/trim/out (only
your user can read it) and its path is printed, so Claude can open the exact text.
A command containing the marker "# full" is never trimmed.
"""
import glob
import json
import os
import re
import shlex
import sys
import tempfile
import time

HOME = os.path.expanduser("~")
BASE = os.path.join(HOME, ".claude", "trim")
OUT_DIR = os.path.join(BASE, "out")
LOG = os.path.join(BASE, "savings.jsonl")
LOG_MAX_BYTES = 1_000_000
KEEP_DAYS = 3

# Bash output is left whole when it is small.
MAX_LINES = 150
MAX_CHARS = 12_000
HEAD_LINES = 40
TAIL_LINES = 60
MAX_SIGNAL_LINES = 80
LONG_LINE = 2_000  # a single line longer than this is cut in the middle

# MCP results are left whole up to this size (web pages, task lists...).
MCP_MAX_CHARS = 40_000
MCP_HEAD_CHARS = 16_000
MCP_TAIL_CHARS = 6_000

PY = sys.executable.replace("\\", "/")
SELF = os.path.abspath(__file__).replace("\\", "/")

# Commands whose exact output matters, that are already bounded by their author,
# or that could end the shell before the trimmed view is printed.
SKIP = re.compile(
    r"#\s*full\b"                                            # explicit opt-out
    r"|\bgit\b[^|;&\n]*\b(diff|show|blame|format-patch)\b"   # exact diffs (incl. git -C x diff)
    r"|--patch\b|\bgit\b[^|;&\n]*\s-p\b"
    r"|(^|[;&|]\s*)(cat|sed\s+-n|head|tail|less|more|wc|diff|jq|base64)\b"
    r"|\|\s*(head|tail|wc|less|more)\b"
    r"|\bexit\b|\bexec\b|\breturn\b"                          # would end the shell early
    r"|\bset\s+-\S*e|\berrexit\b|\btrap\b"
    r"|(^|[;&|]\s*)(source|\.)\s"
    r"|&\s*$|\s&\s|\bnohup\b|\bdisown\b|\bsetsid\b"           # background jobs keep the pipe open
    r"|\btail\s+-\S*f|\bwatch\s|--watch\b|\b(npm|pnpm|yarn)\s+(run\s+)?(dev|start|serve)\b"
    r"|\bclaude\b.*\s-p\b"                                     # nested agent runs
    r"|ccd_trim_f",                                            # already wrapped
    re.IGNORECASE | re.MULTILINE,
)

SIGNAL = re.compile(
    r"error|\berr\b|fail|exception|traceback|warn|fatal|denied|refused|not found|no such|"
    r"cannot|can't|unable|invalid|missing|timeout|timed out|panic|abort|conflict|rejected|"
    r"undefined|fault|killed|core dumped|not recognized|assert|exit (code|status)|"
    r"\bE[A-Z]{3,}\b|unauthorized|forbidden|\bpassed\b|summary|✗|✘|✖|❌",
    re.IGNORECASE,
)

# MCP tools whose exact text matters (documents to edit, element refs to click...).
# Add your own with the CAM_TRIM_MCP_SKIP environment variable (a regular expression).
MCP_SKIP = re.compile(
    r"read_page|snapshot|read_file|download|get_message|get_thread|get_draft|artifact|figma"
    + (("|" + os.environ["CAM_TRIM_MCP_SKIP"]) if os.environ.get("CAM_TRIM_MCP_SKIP") else ""),
    re.IGNORECASE,
)


# ---------------------------------------------------------------- trimming core
def _shape(line):
    """Line with numbers removed, so progress lines fold together."""
    return re.sub(r"\d+", "#", line.strip())


def fold_repeats(lines):
    """Fold runs of 4+ lines that only differ in numbers: keep the first and last, note
    the count. Lines that look like errors or warnings are never folded."""
    out = []
    i = 0
    while i < len(lines):
        j = i
        shape = _shape(lines[i])
        signal = bool(SIGNAL.search(lines[i]))
        while not signal and j + 1 < len(lines) and _shape(lines[j + 1]) == shape:
            j += 1
        run = j - i + 1
        if run >= 4:
            out.append(lines[i])
            out.append(f"   ... [{run - 2} similar lines folded] ...")
            out.append(lines[j])
        else:
            out.extend(lines[i:j + 1])
        i = j + 1
    return out


def cut_long(line, limit=LONG_LINE):
    if len(line) <= limit:
        return line
    keep = limit // 2
    return f"{line[:keep]} …[{len(line) - 2 * keep:,} chars cut]… {line[-keep:]}"


def trim_text(text, path=None):
    """Return (shown_text, was_trimmed). Never returns more text than it was given."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) <= MAX_LINES and len(text) <= MAX_CHARS:
        return text, False
    total_lines = len(lines)
    lines = [cut_long(l) for l in fold_repeats(lines)]
    if len(lines) <= MAX_LINES and sum(len(l) + 1 for l in lines) <= MAX_CHARS:
        body = lines
        note = "repeated or very long lines shortened"
    elif len(lines) <= HEAD_LINES + TAIL_LINES:
        # Few but very long lines: keep every line, shorten each one.
        limit = max(200, MAX_CHARS // max(1, len(lines)))
        body = [cut_long(l, limit) for l in lines]
        note = "long lines shortened"
    else:
        head = lines[:HEAD_LINES]
        tail = lines[-TAIL_LINES:]
        middle = lines[HEAD_LINES:len(lines) - TAIL_LINES]
        signal = [f"  {HEAD_LINES + idx + 1:>6}| {l}" for idx, l in enumerate(middle) if SIGNAL.search(l)]
        dropped_signal = max(0, len(signal) - MAX_SIGNAL_LINES)
        signal = signal[:MAX_SIGNAL_LINES]
        body = head + [f"… [{len(middle):,} middle lines hidden; key lines kept below, with their line numbers] …"]
        body += signal
        if dropped_signal:
            body.append(f"  … {dropped_signal} more key lines in the full file")
        body += ["… [end of middle] …"] + tail
        note = f"{total_lines:,} lines"
    shown = "\n".join(body)
    if path:
        shown += f"\n[cam-trim: {note}, {len(text):,} chars total. Full output: {path}]"
    if len(shown) >= len(text):
        return text, False
    return shown, True


# ---------------------------------------------------------------- files
def _private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def log_saving(tool, before, after):
    try:
        _private_dir(BASE)
        if os.path.exists(LOG) and os.path.getsize(LOG) > LOG_MAX_BYTES:
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": int(time.time()), "tool": tool, "before": before, "after": after}) + "\n")
    except OSError:
        pass


def cleanup():
    """Delete kept outputs older than KEEP_DAYS; at most once an hour."""
    marker = os.path.join(BASE, ".last_cleanup")
    try:
        if time.time() - os.path.getmtime(marker) < 3600:
            return
    except OSError:
        pass
    try:
        _private_dir(OUT_DIR)
        open(marker, "w").close()
        names = os.listdir(OUT_DIR)
    except OSError:
        return
    cutoff = time.time() - KEEP_DAYS * 86400
    for name in names:
        p = os.path.join(OUT_DIR, name)
        try:
            if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                os.remove(p)
        except OSError:
            continue


def new_out_path(prefix):
    """A new, empty file only this user can read (mode 0600, unique name)."""
    _private_dir(OUT_DIR)
    fd, path = tempfile.mkstemp(prefix=f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}-",
                                suffix=".log", dir=OUT_DIR)
    os.close(fd)
    return path.replace("\\", "/")


def _in_out_dir(path):
    try:
        real = os.path.realpath(path)
        return os.path.commonpath([real, os.path.realpath(OUT_DIR)]) == os.path.realpath(OUT_DIR)
    except (OSError, ValueError):
        return False


# ---------------------------------------------------------------- permission rules
def _rule_patterns(cwd):
    """Bash patterns from deny and ask rules in managed, user and project settings."""
    files = [r"C:\Program Files\ClaudeCode\managed-settings.json",
             "/Library/Application Support/ClaudeCode/managed-settings.json",
             "/etc/claude-code/managed-settings.json",
             os.path.join(HOME, ".claude", "settings.json"),
             os.path.join(HOME, ".claude", "settings.local.json")]
    if cwd:
        files += [os.path.join(cwd, ".claude", "settings.json"),
                  os.path.join(cwd, ".claude", "settings.local.json")]
    patterns = []
    for f in files:
        try:
            with open(f, encoding="utf-8-sig") as fh:
                perms = (json.load(fh) or {}).get("permissions") or {}
        except (OSError, ValueError, AttributeError):
            continue
        for rule in list(perms.get("deny") or []) + list(perms.get("ask") or []):
            if not isinstance(rule, str):
                continue
            if rule.strip() == "Bash":
                patterns.append("")
                continue
            m = re.match(r"^\s*Bash\((.*)\)\s*$", rule, re.S)
            if m:
                p = re.sub(r"(:\*|\*)+$", "", m.group(1)).strip()
                patterns.append(p.split("*")[0].strip())
    return patterns


def matches_guarded_rule(command, cwd):
    """True when a deny or ask rule could apply to this command. We then leave the
    command untouched, so the rule still sees the command exactly as written."""
    for p in _rule_patterns(cwd):
        if p == "" or p in command:
            return True
    return False


# ---------------------------------------------------------------- hooks
def wrap_command(command, out_path):
    """Bash that runs the command in the same shell (cd and variables still carry over),
    saves its output to a private file, prints the trimmed view and keeps the exit code.
    If the command is interrupted (timeout, Ctrl-C), the end of the output is printed."""
    f = shlex.quote(out_path)
    return (
        f"ccd_trim_f={f}\n"
        f"trap 'tail -c 4000 \"$ccd_trim_f\"; echo \"[cam-trim: interrupted. Full output: $ccd_trim_f]\"' INT TERM HUP\n"
        f"{{\n{command}\n}} > \"$ccd_trim_f\" 2>&1\n"
        f"ccd_trim_rc=$?\n"
        f"trap - INT TERM HUP\n"
        f"{shlex.quote(PY)} {shlex.quote(SELF)} out \"$ccd_trim_f\" || cat \"$ccd_trim_f\"\n"
        f"(exit $ccd_trim_rc)"
    )


HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")


def heredocs_closed(command):
    """False when a heredoc has no closing line. Bash only warns about that, but inside
    our wrapper the missing line would swallow the closing brace and break the command."""
    lines = command.split("\n")
    for m in HEREDOC.finditer(command):
        dash, word = m.group(1), m.group(3)
        start = command.count("\n", 0, m.end()) + 1
        if not any((l.lstrip("\t") if dash else l) == word for l in lines[start:]):
            return False
    return True


def should_wrap(tool_input, cwd=""):
    command = tool_input.get("command") or ""
    if not command.strip() or tool_input.get("run_in_background"):
        return False
    if os.environ.get("CAM_TRIM_OFF"):
        return False
    if SKIP.search(command) or not heredocs_closed(command):
        return False
    if matches_guarded_rule(command, cwd):
        return False
    return True


def hook_pre(stdin_text):
    data = json.loads(stdin_text)
    if data.get("tool_name") != "Bash":
        return ""
    # Auto mode reviews the command before hooks run; a rewritten command then gets no
    # verdict and has to be sent again. Only rewrite when the session says plainly it is
    # not in auto mode; an unknown mode is left alone.
    if str(data.get("permission_mode", "")) not in ("default", "acceptEdits", "bypassPermissions", "plan"):
        return ""
    tool_input = dict(data.get("tool_input") or {})
    if not should_wrap(tool_input, data.get("cwd") or ""):
        return ""
    out_path = new_out_path("bash")
    tool_input["command"] = wrap_command(tool_input["command"], out_path)
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "updatedInput": tool_input,
    }})


def cmd_out(path):
    if not _in_out_dir(path):
        raise ValueError("not a cam-trim output file")
    with open(path, "rb") as f:
        raw = f.read()
    text = raw.decode("utf-8", errors="replace")
    shown, trimmed = trim_text(text, path)
    if trimmed:
        sys.stdout.buffer.write(shown.encode("utf-8"))
        if not shown.endswith("\n"):
            sys.stdout.buffer.write(b"\n")
        log_saving("Bash", len(text), len(shown))
    else:
        sys.stdout.buffer.write(raw)  # untouched bytes
        try:
            os.remove(path)
        except OSError:
            pass
    sys.stdout.flush()
    cleanup()


def _trim_mcp_text(text, tool):
    if len(text) <= MCP_MAX_CHARS:
        return text
    path = new_out_path("mcp")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    hidden = len(text) - MCP_HEAD_CHARS - MCP_TAIL_CHARS
    shown = (text[:MCP_HEAD_CHARS]
             + f"\n… [cam-trim: {hidden:,} chars hidden; full result: {path}] …\n"
             + text[-MCP_TAIL_CHARS:])
    log_saving(tool, len(text), len(shown))
    return shown


def _trim_blocks(blocks, tool):
    out, changed = [], False
    for b in blocks:
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
            t = _trim_mcp_text(b["text"], tool)
            if t is not b["text"]:
                changed = True
                b = dict(b, text=t)
        out.append(b)
    return out, changed


def hook_post(stdin_text):
    data = json.loads(stdin_text)
    tool = data.get("tool_name") or ""
    if not tool.startswith("mcp__") or MCP_SKIP.search(tool) or os.environ.get("CAM_TRIM_OFF"):
        return ""
    resp = data.get("tool_response")
    changed = False
    if isinstance(resp, str):
        new = _trim_mcp_text(resp, tool)
        changed = new is not resp
        resp = new
    elif isinstance(resp, list):
        resp, changed = _trim_blocks(resp, tool)
    elif isinstance(resp, dict) and isinstance(resp.get("content"), list):
        blocks, changed = _trim_blocks(resp["content"], tool)
        resp = dict(resp, content=blocks)
    if not changed:
        return ""
    cleanup()
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "updatedMCPToolOutput": resp,
    }})


# --- Other agents -----------------------------------------------------------
# These run AFTER the tool, so they never change what runs or what gets approved.

COPILOT_SHELL = re.compile(
    r"^(?:bash|powershell|shell"
    + (("|" + os.environ["CAM_TRIM_COPILOT_TOOLS"]) if os.environ.get("CAM_TRIM_COPILOT_TOOLS") else "")
    + r")$",
    re.IGNORECASE,
)


def hook_copilot_post(stdin_text):
    """GitHub Copilot CLI postToolUse: trim long shell results via modifiedResult."""
    if os.environ.get("CAM_TRIM_OFF"):
        return ""
    data = json.loads(stdin_text)
    tool = data.get("toolName") or data.get("tool_name") or ""
    result = data.get("toolResult") or data.get("tool_result") or {}
    if not COPILOT_SHELL.search(tool) or not isinstance(result, dict):
        return ""
    kind = result.get("resultType", result.get("result_type"))
    text = result.get("textResultForLlm", result.get("text_result_for_llm"))
    if kind != "success" or not isinstance(text, str):
        return ""
    shown, trimmed = trim_text(text)
    if not trimmed:
        return ""
    path = new_out_path("copilot")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    shown, _ = trim_text(text, path)
    log_saving("copilot:" + tool, len(text), len(shown))
    cleanup()
    return json.dumps({"modifiedResult": {"resultType": "success", "textResultForLlm": shown}})


def hook_cursor_post(stdin_text):
    """Cursor postToolUse: trim huge MCP results via updated_mcp_tool_output."""
    if os.environ.get("CAM_TRIM_OFF"):
        return ""
    data = json.loads(stdin_text)
    tool = data.get("tool_name") or ""
    if not tool.startswith("MCP:") or MCP_SKIP.search(tool[4:]):
        return ""
    raw = data.get("tool_output")
    if not isinstance(raw, str) or len(raw) <= MCP_MAX_CHARS:
        return ""
    try:
        out = json.loads(raw)
    except ValueError:
        out = raw
    if isinstance(out, dict) and isinstance(out.get("content"), list):
        blocks, changed = _trim_blocks(out["content"], tool)
        if not changed:
            return ""
        out = dict(out, content=blocks)
    elif isinstance(out, str):
        out = {"content": [{"type": "text", "text": _trim_mcp_text(out, tool)}]}
    else:
        return ""  # unknown shape: leave it whole
    cleanup()
    return json.dumps({"updated_mcp_tool_output": out})


def trim_stream(raw, source):
    """Trim bytes read from a pipe or a command. Returns the bytes to print."""
    text = raw.decode("utf-8", errors="replace")
    shown, trimmed = trim_text(text)
    if not trimmed:
        return raw
    path = new_out_path(source)
    with open(path, "wb") as f:
        f.write(raw)
    shown, _ = trim_text(text, path)
    log_saving(source, len(text), len(shown))
    cleanup()
    return (shown + "\n").encode("utf-8")


def cmd_pipe():
    sys.stdout.buffer.write(trim_stream(sys.stdin.buffer.read(), "pipe"))
    sys.stdout.flush()
    return 0


def _windows_bash():
    """Git Bash on Windows, if installed (never the WSL launcher in System32)."""
    import shutil
    for c in (shutil.which("bash"), r"C:\Program Files\Git\bin\bash.exe"):
        if c and os.path.exists(c) and "system32" not in c.lower():
            return c
    return None


def cmd_run(args):
    """Run a command (in the shell when given one string), trim its combined output and
    return its exit code."""
    import subprocess
    if args and args[0] == "--":
        args = args[1:]
    if not args:
        sys.stderr.write("usage: cam-trim run -- <command>\n")
        return 2
    if len(args) == 1:  # one string: run it in a shell, like a terminal would
        bash = _windows_bash() if os.name == "nt" else None
        cmd, shell = ([bash, "-c", args[0]], False) if bash else (args[0], True)
    else:
        cmd, shell = args, False
    try:
        r = subprocess.run(cmd, shell=shell, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as e:
        sys.stderr.write(f"cam-trim: {e}\n")
        return 127
    sys.stdout.buffer.write(trim_stream(r.stdout, "run"))
    sys.stdout.flush()
    return r.returncode


def report(days=1):
    cutoff = time.time() - days * 86400
    n = before = after = 0
    by_tool = {}
    for log in sorted(glob.glob(LOG + "*")):
        try:
            with open(log, encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r.get("t", 0) < cutoff:
                        continue
                    n += 1
                    before += r["before"]
                    after += r["after"]
                    t = by_tool.setdefault(r["tool"], [0, 0])
                    t[0] += 1
                    t[1] += r["before"] - r["after"]
        except OSError:
            pass
    saved = before - after
    lines = [f"cam-trim, last {days} day(s): {n} results trimmed, {before:,} -> {after:,} chars "
             f"({saved:,} saved, about {saved // 4:,} tokens)"]
    for tool, (count, s) in sorted(by_tool.items(), key=lambda kv: -kv[1][1])[:8]:
        lines.append(f"  {tool}: {count} results, {s:,} chars saved")
    return "\n".join(lines)


def _stdin_text():
    return sys.stdin.buffer.read().decode("utf-8-sig")  # hook input is UTF-8 on every OS


def main(argv):
    mode = argv[1] if len(argv) > 1 else ""
    try:
        if mode == "pre":
            out = hook_pre(_stdin_text())
            if out:
                sys.stdout.write(out + "\n")
        elif mode == "post":
            out = hook_post(_stdin_text())
            if out:
                sys.stdout.write(out + "\n")
        elif mode in ("copilot-post", "cursor-post"):
            hook = hook_copilot_post if mode == "copilot-post" else hook_cursor_post
            out = hook(_stdin_text())
            if out:
                sys.stdout.write(out + "\n")
        elif mode == "out":
            cmd_out(argv[2])
        elif mode == "report":
            print(report(int(argv[2]) if len(argv) > 2 else 1))
        elif mode == "run":
            return cmd_run(argv[2:])
        elif mode in ("pipe", ""):
            return cmd_pipe()
        else:
            sys.stderr.write(USAGE)
            return 2
    except Exception:  # fail open: never block or hide a tool result
        if mode == "out":
            return 1  # the wrapper then falls back to `cat`
    return 0


USAGE = """usage:
  some-command | cam-trim            trim piped output (full copy saved)
  cam-trim run -- some-command       run, trim, keep the exit code
  cam-trim report [DAYS]             how much was saved
  cam-trim pre | post                Claude Code hooks (see README)
  cam-trim copilot-post              GitHub Copilot CLI hook
  cam-trim cursor-post               Cursor hook (MCP results)
"""


def cli():
    """Entry point for the installed `cam-trim` command."""
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        sys.stdout.write(USAGE)
        return 0
    return main(sys.argv)


if __name__ == "__main__":
    sys.exit(cli())
