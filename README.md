# cam-trim

[![tests](https://github.com/camarena-labs/cam-trim/actions/workflows/tests.yml/badge.svg)](https://github.com/camarena-labs/cam-trim/actions/workflows/tests.yml)

A small, local trimmer for Claude Code tool output. Long terminal output and huge
MCP results get cut down to the parts that matter (the start, the end, and every
error or warning line in between) before Claude reads them. The full text is saved
to a file on your machine, and its path is shown, so nothing is lost.

- One Python file, standard library only. No proxy, no network, no account.
- If the hook itself fails, the command or result is left exactly as it was.
- Never approves anything: it only reshapes output.
- Respects your permission rules: any command that a `deny` or `ask` Bash rule in your
  settings could match is left untouched, so the rule sees exactly what you wrote.
- Full outputs are private files (only your user can read them).

One example from our own machine: the first few minutes trimmed 420,545 characters
down to 72,632 (about 87,000 tokens). That's one anecdote; your numbers will depend
on what you run.

## What it does

| Output | Left alone when | Otherwise |
|---|---|---|
| Bash | under 150 lines and 12,000 characters | first 40 lines, last 60 lines, up to 80 error/warning lines from the middle with their line numbers; runs of near-identical lines folded |
| MCP tools | under 40,000 characters | first 16,000 and last 6,000 characters |

Never trimmed:
- commands containing `# full`
- exact diffs: `git diff`, `git show`, `git blame`, `-p`/`--patch`
- `cat`, `sed -n`, `head`, `tail`, `wc`, `diff`, `jq`, `base64` (anywhere in a chain), and pipes into `head`/`tail`/`wc`
- commands that could end the shell early: `exit`, `exec`, `return`, `set -e`, `trap`, `source`
- background jobs, `tail -f`, watchers and dev servers (`npm run dev`, `--watch`)
- nested `claude -p` runs
- anything a `deny` or `ask` Bash rule could match

If a trimmed command is interrupted (timeout, Ctrl-C), the end of its output and the
path to the full file are printed.

Full outputs live in `~/.claude/trim/out/` for 3 days, then are deleted.

## Install

Requires Python 3.10+ and Claude Code with hooks.

1. Put `trim.py` somewhere permanent, for example `~/.claude/cam-trim/trim.py`.
2. Add the hooks to `~/.claude/settings.json` (merge with any hooks you already have),
   using the full path to your Python and to `trim.py`:

```json
{
  "hooks": {
    "PreToolUse": [
      { "matcher": "Bash",
        "hooks": [{ "type": "command", "command": "python3 /path/to/trim.py pre", "timeout": 10 }] }
    ],
    "PostToolUse": [
      { "matcher": "mcp__.*",
        "hooks": [{ "type": "command", "command": "python3 /path/to/trim.py post", "timeout": 10 }] }
    ]
  }
}
```

   On Windows use `python` and the full path to `python.exe`.
3. Start a new Claude Code session. Check savings with `python3 trim.py report 7`.

Turn it off for a session with the environment variable `CAM_TRIM_OFF=1`.
To keep more MCP tools whole, set `CAM_TRIM_MCP_SKIP` to a regular expression of tool names.

## Known limit: auto mode

Claude Code's auto mode reviews a command before hooks run. When a hook rewrites
the command, auto mode cannot give a verdict on the new one. So the Bash part only
runs in sessions that report `default`, `acceptEdits`, `bypassPermissions` or `plan`
mode; in auto mode (or an unknown mode) Bash output is left alone. MCP trimming
works in every mode.

## Tests

```
python3 -m unittest test_trim
```

The shell tests need Git Bash on Windows or bash elsewhere.

## Licence

MIT. Built with help from Claude (an AI model) and checked by people.
