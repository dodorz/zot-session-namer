# zot-session-namer

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![ci](https://github.com/dodorz/zot-session-namer/actions/workflows/ci.yml/badge.svg)](https://github.com/dodorz/zot-session-namer/actions/workflows/ci.yml)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/)
[![zot extension](https://img.shields.io/badge/zot-extension-8a2be2.svg)](https://github.com/patriceckhart/zot)

Automatic, content-aware session titles for the [zot](https://github.com/patriceckhart/zot)
coding agent, in the style of pi's `session-namer`.

Instead of a session being remembered by its first prompt, it gets a name that
tells you at a glance what it was about:

```text
2026-12-01｜Fix｜SSH密钥密码反复询问｜排查中
2026-12-01｜Feature｜zot会话自动命名扩展｜已完成
2026-12-01｜Research｜pgvector vs sqlite-vec｜结论待定
```

zot's session picker (`/sessions`) shows it right after the alias:

```text
[test-rename] 2026-12-01｜Fix｜SSH密钥密码反复询问｜排查中
```

## Why

zot already gives every session a stable alias (`chatty-lake`) and falls back to
the first user prompt as a title. After a long session that first prompt no
longer describes the work: you debugged for two hours, but the picker still says
"hi". This extension summarizes the conversation and keeps a structured title up
to date.

## Features

- **Automatic naming** after the first reply and then every `checkEveryTurns`
  user turns (default 4).
- **Structured format** out of the box — date, type, topic, progress — fully
  configurable.
- **Language aware**: `nameLanguage: "auto"` follows the language you write in.
  The type stays in the configured English vocabulary.
- **Manual overrides**: `/name` refreshes now, `/name <title>` sets it verbatim,
  and the `rename_session` tool lets the agent rename it when you ask.
- **Respects you**: once a session has a title you wrote yourself, automatic
  renaming stops for that session.
- **Resume-safe**: resumed sessions are re-seeded from the transcript, so titles
  stay coherent across restarts.
- **Provider-agnostic**: summarization runs as a nested
  `zot -p --no-session --no-tools` call, reusing your existing zot credentials,
  provider, and model. No extra API key, no provider-specific code.
- **Never blocks the UI**: model calls run off the event loop; if the call fails
  or times out, a heuristic title built from the opening request is used.

## Install

Requires [zot](https://github.com/patriceckhart/zot) and Python 3.9+ (standard
library only).

```bash
git clone https://github.com/dodorz/zot-session-namer.git
zot ext install ./zot-session-namer
```

Restart zot. `/sessions` should now show generated titles.

To try it without installing:

```bash
zot --ext ./zot-session-namer
```

To uninstall:

```bash
zot ext remove session-namer
```

## Usage

| Command | Effect |
|---|---|
| `/name` | Summarize the current session and rename it now. |
| `/name <title>` | Set that title verbatim, without a model call. |
| `/sessions` → `r` | zot's built-in rename; it also disables auto-naming here. |
| tool `rename_session` | The agent can rename the session, e.g. when you ask “name this session”. |

## Configuration

`session-namer.json` lives next to `extension.json` (the file installed by
`zot ext install`). If it is missing, the extension falls back to
`~/.pi/agent/session-namer.json`, so zot and pi can share one naming style.

```json
{
  "model": "inherit",
  "thinkingLevel": "inherit",
  "timeZone": "auto",
  "checkEveryTurns": 4,
  "nameFormat": "{date}｜{type}｜{topic}｜{progress}",
  "types": ["Feature", "Design", "Fix", "Optimization", "Release",
            "Exploration", "Documentation", "Research"],
  "nameLanguage": "auto",
  "nameOnFirstTurn": true,
  "maxTranscriptChars": 8000,
  "timeoutSeconds": 90,
  "notifyOnRename": true
}
```

| key | default | meaning |
|---|---|---|
| `model` | `"inherit"` | `"inherit"` uses the host provider/model; otherwise `model-id` or `provider/model-id`. |
| `thinkingLevel` | `"inherit"` | `"inherit"` or a zot reasoning level (`off`, `low`, `high`, …). |
| `timeZone` | `"auto"` | IANA zone for `{date}`, or `auto` for local time. |
| `checkEveryTurns` | `4` | Refresh the title after this many new user turns. |
| `nameFormat` | `{date}｜{type}｜{topic}｜{progress}` | Template with `{date}`, `{type}`, `{topic}`, `{progress}`. |
| `types` | 8 values | Allowed `{type}` vocabulary; the model must pick one. |
| `nameLanguage` | `"auto"` | `auto` follows your messages; or `Chinese`, `English`, … |
| `nameOnFirstTurn` | `true` | Name the session right after the first reply. |
| `maxTranscriptChars` | `8000` | Digest budget sent to the summarizer. |
| `timeoutSeconds` | `90` | Budget for the nested `zot -p` call. |
| `notifyOnRename` | `true` | Show `session name → …` in the notes area. |

A terser style is equally valid:

```json
{ "nameFormat": "{type}: {topic} ({progress})" }
```

Generated titles are capped at zot's 120-character title limit; control
characters and the `｜` separator inside fields are normalized.

## How it works

1. The extension subscribes to `session_start`, `user_prompt_submit`,
   `assistant_message`, `tool_call`, `turn_start`, and `turn_end`.
2. It keeps a bounded digest of the session: the opening request, recent
   user/assistant text, and the names of tools that were used.
3. When a title is due (first turn, or `checkEveryTurns` new turns), it runs:

   ```bash
   zot -p --no-session --no-tools --system-prompt <naming rules> \
       --provider <host provider> --model <host model>
   ```

   The child process is marked with `ZOT_SESSION_NAMER_DISABLE=1` so the
   extension does not recurse. The model is asked for
   `{"type": ..., "topic": ..., "progress": ...}` as strict JSON.
4. The result is composed with `nameFormat` and persisted by appending one
   record to the active session JSONL:

   ```json
   {"type":"rename","explicit":true,"title":"2026-12-01｜Fix｜…","source":"session-namer"}
   ```

   This is the same record zot writes when you press `r` in `/sessions`
   (plus an informational `source` field, which zot ignores). zot reads rename
   records when the picker opens, so the new title is visible immediately.

The extension never reads credentials itself and never rewrites the session
file; it only appends complete lines with `O_APPEND`.

## Requirements and limitations

- zot 0.4.x with extension protocol v1 (events and `session_alias`).
- Python 3.9+, standard library only.
- Sessions started with `--no-session`, RPC sessions, and continuous host
  conversations have no named transcript file, so renaming is skipped there.
- Sessions opened with `--session PATH` outside `$ZOT_HOME/sessions/` are found
  through `ZOT_SESSION_FILE` when the host exposes it.
- The running TUI header does not display session titles; the generated name is
  shown as a note and in `/sessions`. This is a zot UI behavior, not a
  limitation of the extension.
- Current zot has no extension frame for renaming a session, hence the
  append-a-rename-record approach. If such a frame is added, it is a one-line
  change in `apply_title`.

## Troubleshooting

```bash
zot ext logs session-namer -f     # stderr of the extension
```

- **Nothing happens**: confirm the extension is enabled with `zot ext list`;
  restart zot after installing.
- **“no persisted session file”**: the session runs with `--no-session`, or the
  host did not expose an alias/path.
- **Titles are English while I write Chinese**: check `nameLanguage`; `auto`
  uses the language of your user messages.
- **Slow naming**: the nested model call is a normal completion; lower
  `timeoutSeconds`, point `model` at a cheaper/faster model, or raise
  `checkEveryTurns`.

## License

MIT — see [LICENSE](LICENSE).
