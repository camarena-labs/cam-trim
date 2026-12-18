<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/camtrim-logo-white.svg">
    <img src="assets/camtrim-logo.svg" alt="CamTrim" width="320">
  </picture>
</p>

# cam-trim

[![tests](https://github.com/camarena-labs/cam-trim/actions/workflows/tests.yml/badge.svg)](https://github.com/camarena-labs/cam-trim/actions/workflows/tests.yml)

Trim long command output before your AI coding agent reads it.

Build logs, test runs and installs print thousands of lines, and an agent pays for
every one of them in context and tokens. cam-trim keeps what matters (the start, the
end, and every error or warning line in between, with its line number) and saves the
full text to a local file whose path it prints, so nothing is lost.

It works with any agent that runs shell commands (Claude Code, Codex, Gemini CLI,
Cursor, Aider, your own scripts) and in plain terminals and CI logs. Claude Code,
GitHub Copilot CLI and Cursor (MCP results) also get automatic hooks.

- One Python file, standard library only. No proxy, no network, no account.
- Small output passes through byte for byte.
- Full copies are private files (only your user can read them), deleted after 3 days.

One example from our own machine: the first few minutes trimmed 420,545 characters
down to 72,632 (about 87,000 tokens). That's one anecdote; your numbers will depend
on what you run.

## Install

Requires Python 3.10+.

```
pipx install git+https://github.com/camarena-labs/cam-trim
```

(or `pip install git+https://github.com/camarena-labs/cam-trim`, or just copy `trim.py`
and run it with `python3 trim.py`).

## Use it anywhere

```
some-command | cam-trim               # trim what it reads
cam-trim run -- npm test              # run, trim, keep the exit code
cam-trim run -- "make && make test"   # one string runs in a shell
cam-trim report 7                     # how much it saved this week
```

With a pipe, the exit code is the last command's; use `cam-trim run` (or
`set -o pipefail`) when the agent needs the command's own exit code.

### Any AI coding agent

Add one line to your agent's instructions file (`AGENTS.md`, `GEMINI.md`,
`.cursorrules`, `CLAUDE.md`...):

> For commands that can print a lot (builds, tests, installs, logs), run them as
> `cam-trim run -- <command>`. If you need the full output, open the file path it prints.

### Claude Code: automatic hook

Claude Code can rewrite commands through hooks, so there it happens without asking
the agent. Add to `~/.claude/settings.json` (merge with any hooks you already have),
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

On Windows use the full path to `python.exe`. Start a new session afterwards.

The hook never approves anything; it only reshapes output. If it fails, the command
or result is left exactly as it was. Any command that a `deny` or `ask` Bash rule in
your settings could match is left untouched, so the rule sees exactly what you wrote.
Huge MCP results (over 40,000 characters) are cut to their first 16,000 and last
6,000 characters.

Known limit: Claude Code's auto mode reviews a command before hooks run, so in auto
mode (or an unknown mode) the Bash hook stays off. `cam-trim run` and MCP trimming
still work there.

### GitHub Copilot CLI: automatic hook

Copilot CLI lets a hook replace a tool's result after it runs, so cam-trim trims long
`bash`/`powershell` results there without touching the command. Save as
`~/.copilot/hooks/cam-trim.json` (or `.github/hooks/cam-trim.json` in a repo):

```json
{
  "version": 1,
  "hooks": {
    "postToolUse": [
      { "type": "command",
        "bash": "python3 /path/to/trim.py copilot-post",
        "powershell": "python C:\\path\\to\\trim.py copilot-post",
        "timeoutSec": 10 }
    ]
  }
}
```

Other Copilot tools (file views, edits) are never trimmed. To trim more tools, set
`CAM_TRIM_COPILOT_TOOLS` to a regular expression of their names.

### Cursor: MCP results

Cursor hooks can replace MCP tool results but not shell output, so cam-trim trims huge
MCP results there. For shell commands, add the instructions line above to your rules.
Save as `~/.cursor/hooks.json` (or `.cursor/hooks.json` in a project):

```json
{
  "version": 1,
  "hooks": {
    "postToolUse": [
      { "command": "python3 /path/to/trim.py cursor-post", "matcher": "MCP:.*" }
    ]
  }
}
```

### Codex CLI and Gemini CLI

Their hooks can only rewrite a command by approving it too, or can only replace a
result by marking it blocked, so cam-trim doesn't hook in there. Use the instructions
line and `cam-trim run --`.

## What gets trimmed

Output under 150 lines and 12,000 characters is left whole. Longer output becomes:
the first 40 lines, the last 60, up to 80 error or warning lines from the middle with
their line numbers, and runs of near-identical lines (progress bars) folded. Error
lines are never folded. The result is never longer than the original.

The automatic hook never touches:
- commands containing `# full`
- exact diffs: `git diff`, `git show`, `git blame`, `-p`/`--patch`
- `cat`, `sed -n`, `head`, `tail`, `wc`, `diff`, `jq`, `base64` (anywhere in a chain), and pipes into `head`/`tail`/`wc`
- commands that could end the shell early: `exit`, `exec`, `return`, `set -e`, `trap`, `source`
- background jobs, `tail -f`, watchers and dev servers (`npm run dev`, `--watch`)
- nested `claude -p` runs

If a trimmed command is interrupted (timeout, Ctrl-C), the end of its output and the
path to the full file are printed.

Settings: `CAM_TRIM_OFF=1` turns it off. `CAM_TRIM_MCP_SKIP` (a regular expression of
tool names) keeps more MCP tools whole. Full copies live in `~/.claude/trim/out/`.

## Tests

```
python3 -m unittest test_trim
```

The shell tests need bash (Git Bash on Windows).

## Licence

MIT. See LICENSE.
