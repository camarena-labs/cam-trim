"""cam-trim: a local tool-output trimmer for Claude Code.

Why: in our measurements, over half of the tool text Claude read came from results
over 4,000 characters, and long Bash output alone was 30 %. Trimming the noisy middle
of those saves context and usage, with no proxy and nothing leaving your machine.

Modes (all fail open: on any error the original output reaches Claude untouched):
  trim.py pre          PreToolUse hook for Bash. Rewrites the command so its output
                       goes to a local file, then prints a trimmed view of it.
  trim.py out F RC     Prints file F trimmed (called by the rewritten command).
  trim.py post         PostToolUse hook for MCP tools. Trims huge text results.
  trim.py report [D]   Savings over the last D days (default 1).

The full output of every trimmed result is kept for 3 days in ~/.claude/trim/out and
its path is printed, so Claude can open the exact text whenever it needs it.
A command containing the marker "# full" is never trimmed.
"""
import json
import os
import random
import re
import sys
import time

HOME = os.path.expanduser("~")
BASE = os.path.join(HOME, ".claude", "trim")
OUT_DIR = os.path.join(BASE, "out")
LOG = os.path.join(BASE, "savings.jsonl")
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

# Commands whose exact output matters, or that are already bounded by their author.
SKIP = re.compile(
    r"#\s*full\b"                      # explicit opt-out
    r"|\bgit\s+(diff|show|log\s+-p|format-patch|blame)\b"
    r"|^\s*(cat|sed\s+-n|head|tail|less|more|wc|diff|jq|base64)\b"
    r"|\|\s*(head|tail|wc|less|more)\b"
    r"|\bexit\b|\bexec\b"              # would end the shell before the trim step
    r"|&\s*$|\s&\s|\bnohup\b|\bdisown\b|\bsetsid\b"  # background jobs keep the pipe open
    r"|\bclaude\b.*\b-p\b"             # nested agent runs
    r"|ccd_trim_f",                    # already wrapped
    re.IGNORECASE | re.MULTILINE,
)

SIGNAL = re.compile(
    r"error|fail|exception|traceback|warn|fatal|denied|refused|not found|no such|cannot|"
    r"can't|unable|invalid|missing|timeout|timed out|panic|abort|conflict|rejected|"
    r"\bpassed\b|summary|✗|✘|✖|❌",
    re.IGNORECASE,
)

# MCP tools whose exact text matters (documents to edit, element refs to click, designs).
MCP_SKIP = re.compile(
    r"artifacts|figma|figcraft|craft__|Blender|read_page|snapshot|find$|get_design|"
    r"get_draft|get_message|get_thread|read_file|download|smart_unfold|get_observations",
    re.IGNORECASE,
)


# ---------------------------------------------------------------- trimming core
def _shape(line):
    """Line with numbers removed, so progress lines fold together."""
    return re.sub(r"\d+", "#", line.strip())


def fold_repeats(lines):
    """Fold runs of 4+ lines that only differ in numbers: keep the first and last, note the count."""
    out = []
    i = 0
    while i < len(lines):
        j = i
        shape = _shape(lines[i])
        while j + 1 < len(lines) and _shape(lines[j + 1]) == shape:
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


def cut_long(line):
    if len(line) <= LONG_LINE:
        return line
    keep = LONG_LINE // 2
    return f"{line[:keep]} …[{len(line) - 2 * keep:,} chars cut]… {line[-keep:]}"


def trim_text(text, path=None):
    """Return (shown_text, was_trimmed)."""
    lines = text.splitlines()
    if len(lines) <= MAX_LINES and len(text) <= MAX_CHARS:
        return text, False
    lines = [cut_long(l) for l in fold_repeats(lines)]
    if len(lines) <= MAX_LINES and sum(len(l) + 1 for l in lines) <= MAX_CHARS:
        body = lines
        note = "repeated lines folded"
    else:
        head = lines[:HEAD_LINES]
        tail = lines[-TAIL_LINES:]
        middle = lines[HEAD_LINES:len(lines) - TAIL_LINES]
        signal = []
        for idx, l in enumerate(middle):
            if SIGNAL.search(l):
                signal.append(f"  {HEAD_LINES + idx + 1:>6}| {l}")
        dropped_signal = max(0, len(signal) - MAX_SIGNAL_LINES)
        signal = signal[:MAX_SIGNAL_LINES]
        body = head + [f"… [{len(middle):,} middle lines hidden; key lines kept below, with their line numbers] …"]
        body += signal
        if dropped_signal:
            body.append(f"  … {dropped_signal} more key lines in the full file")
        body += ["… [end of middle] …"] + tail
        note = f"{len(text.splitlines()):,} lines"
    shown = "\n".join(body)
    if path:
        shown += f"\n[cam-trim: {note}, {len(text):,} chars total. Full output: {path}]"
    return shown, True


def log_saving(tool, before, after):
    try:
        os.makedirs(BASE, exist_ok=True)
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
        os.makedirs(OUT_DIR, exist_ok=True)
        open(marker, "w").close()
        cutoff = time.time() - KEEP_DAYS * 86400
        for name in os.listdir(OUT_DIR):
            p = os.path.join(OUT_DIR, name)
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
    except OSError:
        pass


def new_out_path(prefix):
    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return os.path.join(OUT_DIR, f"{prefix}-{stamp}-{random.randint(1000, 9999)}.log").replace("\\", "/")


# ---------------------------------------------------------------- hooks
def wrap_command(command, out_path):
    """Bash that runs the command in the same shell (cd and variables still carry over),
    saves its output, prints the trimmed view and keeps the original exit code."""
    return (
        f'ccd_trim_f="{out_path}"\n'
        f"{{\n{command}\n}} > \"$ccd_trim_f\" 2>&1\n"
        f"ccd_trim_rc=$?\n"
        f'"{PY}" "{SELF}" out "$ccd_trim_f" "$ccd_trim_rc" || cat "$ccd_trim_f"\n'
        f"(exit $ccd_trim_rc)"
    )


def should_wrap(tool_input):
    command = tool_input.get("command") or ""
    if not command.strip() or tool_input.get("run_in_background"):
        return False
    if os.environ.get("CAM_TRIM_OFF"):
        return False
    if SKIP.search(command):
        return False
    return True


def hook_pre(stdin_text):
    data = json.loads(stdin_text)
    if data.get("tool_name") != "Bash":
        return ""
    # Auto mode reviews the command before hooks run; a rewritten command then gets
    # "no verdict" and must be retried, which would stall scheduled runs. Leave it alone.
    mode = str(data.get("permission_mode", ""))
    try:  # which modes reach the hook (to confirm the auto-mode skip works for subagents too)
        os.makedirs(BASE, exist_ok=True)
        with open(os.path.join(BASE, "modes.log"), "a", encoding="utf-8") as f:
            f.write(f"{int(time.time())} {mode or '-'} {'agent' if data.get('agent_id') else 'main'}\n")
    except OSError:
        pass
    # Only rewrite when the session says plainly it is not in auto mode; unknown = leave alone.
    if mode not in ("default", "acceptEdits", "bypassPermissions", "plan"):
        return ""
    tool_input = dict(data.get("tool_input") or {})
    if not should_wrap(tool_input):
        return ""
    out_path = new_out_path("bash")
    tool_input["command"] = wrap_command(tool_input["command"], out_path)
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "updatedInput": tool_input,
    }})


def cmd_out(path, rc):
    with open(path, "rb") as f:
        raw = f.read()
    text = raw.decode("utf-8", errors="replace")
    shown, trimmed = trim_text(text, path)
    sys.stdout.buffer.write(shown.encode("utf-8", errors="replace"))
    if shown and not shown.endswith("\n"):
        sys.stdout.buffer.write(b"\n")
    sys.stdout.flush()
    if trimmed:
        log_saving("Bash", len(text), len(shown))
    else:
        try:
            os.remove(path)
        except OSError:
            pass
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
        blocks = []
        for b in resp:
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                t = _trim_mcp_text(b["text"], tool)
                if t is not b["text"]:
                    changed = True
                    b = dict(b, text=t)
            blocks.append(b)
        resp = blocks
    elif isinstance(resp, dict) and isinstance(resp.get("content"), list):
        blocks = []
        for b in resp["content"]:
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                t = _trim_mcp_text(b["text"], tool)
                if t is not b["text"]:
                    changed = True
                    b = dict(b, text=t)
            blocks.append(b)
        resp = dict(resp, content=blocks)
    if not changed:
        return ""
    cleanup()
    return json.dumps({"hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "updatedMCPToolOutput": resp,
    }})


def report(days=1):
    cutoff = time.time() - days * 86400
    n = before = after = 0
    by_tool = {}
    try:
        with open(LOG, encoding="utf-8") as f:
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


def main(argv):
    mode = argv[1] if len(argv) > 1 else ""
    try:
        if mode == "pre":
            out = hook_pre(sys.stdin.read())
            if out:
                print(out)
        elif mode == "post":
            out = hook_post(sys.stdin.read())
            if out:
                print(out)
        elif mode == "out":
            cmd_out(argv[2], argv[3] if len(argv) > 3 else "0")
        elif mode == "report":
            print(report(int(argv[2]) if len(argv) > 2 else 1))
    except Exception:  # fail open: never block or hide a tool result
        if mode == "out":
            return 1  # the wrapper then falls back to `cat`
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
