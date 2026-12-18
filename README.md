# cam-trim

A small, local trimmer for Claude Code tool output. Long terminal output and huge
MCP results get cut down to the parts that matter (the start, the end, and every
error or warning line in between) before Claude reads them. The full text is saved
to a file on your machine, and its path is shown, so nothing is lost.

- One Python file, standard library only. No proxy, no network, no account.
- Fails open: if anything goes wrong, Claude sees the original output untouched.
- Never approves anything: it only reshapes output, your permission rules stay as they are.

In our own use, the first few minutes trimmed 420,545 characters down to 72,632
(about 87,000 tokens saved). Your numbers will depend on what you run.

## What it does

| Output | Left alone when | Otherwise |
|---|---|---|
| Bash | under 150 lines and 12,000 characters | first 40 lines, last 60 lines, up to 80 error/warning lines from the middle with their line numbers; runs of near-identical lines folded |
| MCP tools | under 40,000 characters | first 16,000 and last 6,000 characters |

Never trimmed: commands containing `# full`, `git diff/show/log -p/blame`, commands
starting with `cat`, `sed -n`, `head`, `tail`, `wc`, `diff`, `jq`, `base64`, pipes into
`head`/`tail`/`wc`, background jobs, and nested `claude -p` runs.

Full outputs live in `~/.claude/trim/out/` for 3 days, then are deleted.

## Install

Requires Python 3.9+ and Claude Code with hooks.

1. Put `trim.py` somewhere permanent, for example `~/.claude/cam-trim/trim.py`.
2. Add the hooks to `~/.claude/settings.json` (merge with any hooks you already have),
   using the full path to your Python and to `trim.py`:

```json
{
  "hooks": {
    "PreToolUse": [
      { "matcher": "Bash",
        "hooks": [{ "type": "command", "command": "python /path/to/trim.py pre", "timeout": 10 }] }
    ],
    "PostToolUse": [
      { "matcher": "mcp__.*",
        "hooks": [{ "type": "command", "command": "python /path/to/trim.py post", "timeout": 10 }] }
    ]
  }
}
```

3. Start a new Claude Code session. Check savings with `python trim.py report 7`.

Turn it off for a session with the environment variable `CAM_TRIM_OFF=1`.

## Known limit: auto mode

Claude Code's auto mode reviews a command before hooks run. When a hook rewrites
the command, auto mode cannot give a verdict on the new one. So the Bash part only
runs in sessions that report `default`, `acceptEdits`, `bypassPermissions` or `plan`
mode; in auto mode (or an unknown mode) Bash output is left alone. MCP trimming
works in every mode.

## Tests

```
python -m unittest test_trim
```

The shell tests need Git Bash on Windows or bash elsewhere.

## Licence

MIT. Built with help from Claude (an AI model) and checked by people.
