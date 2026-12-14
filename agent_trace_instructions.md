# Coding-agent trace instructions

Collect the sessions you used to plan, implement, debug, and review your December solution. Traces preserve the prompts, assistant responses, and tool activity that produced the submission. If you used several tools, include the available sessions from each.

The trace archive for December is `agent-trace.zip`. Put it alongside `log.txt` inside [`chat_transcript.zip`](SUBMISSION.md#chat-transcript-zip). Use [SUBMISSION.md](SUBMISSION.md) for the three upload artifacts and the final review.

## Before you start

1. Finish the sessions you intend to include. Close the conversation or exit the CLI before copying its files so the tool has time to write the final messages and tool results. If the current session contributed to the solution, collect its complete trace after it closes.
2. Create a fresh `agent-trace/` directory at the repository root. Create one subdirectory per tool you used.
3. Identify the relevant sessions by checkout path, session ID, timestamps, or conversation content. Stage the selected files and any associated subagent files from the same work. Preserve their original structured format and folder relationships when possible.
4. Review the staged copies before creating the ZIP. Record missing exports, incomplete history, and any redactions in `log.txt`.

For example, a participant who used Codex and Claude Code could stage:

```text
agent-trace/
├── codex/
│   └── rollout-<session-id>.jsonl
└── claude-code/
    └── <session-id>.jsonl
```

## Claude Code

Find the session files in the project history directory:

- **macOS and Linux** — `~/.claude/projects/`
- **Windows** — `%USERPROFILE%\.claude\projects\`

Find the project folder for your challenge checkout. Its name can encode the project path, so confirm the session with its timestamps and contents. Copy the relevant JSONL files and associated subagent files into `agent-trace/claude-code/`.

If you also want a readable export, run `/export` inside the relevant Claude Code session before closing it. Save the export in the same staging folder. Include the original session JSONL when available because it preserves structured tool activity. For browser or hosted Claude sessions, use the export available for that product and select the conversations for this challenge.

## OpenAI Codex

Codex CLI and local app sessions commonly write rollout files to:

- **macOS and Linux** — `~/.codex/sessions/`
- **Windows** — `%USERPROFILE%\.codex\sessions\`
- **Custom configuration** — the `sessions/` folder under the configured `CODEX_HOME`

Look in the dated folders for `rollout-*.jsonl` files. Match each rollout to the checkout and session you worked in, then copy the selected files into `agent-trace/codex/`. Include associated session files only if they help make sense of the challenge trace.

Leave `auth.json`, `config.toml`, and the rest of the Codex application directory out of the archive. For a hosted session, use the available conversation export and note in `log.txt` if you could only obtain a readable transcript.

## Google Antigravity

Find the conversation in the `brain/` directory for the Antigravity surface you used. Typical paths on macOS and Linux are:

| Surface | Conversation directory |
| --- | --- |
| App | `~/.gemini/antigravity/brain/<conversation-id>/` |
| CLI | `~/.gemini/antigravity-cli/brain/<conversation-id>/` |
| IDE | `~/.gemini/antigravity-ide/brain/<conversation-id>/` |

On Windows, look under the corresponding `%USERPROFILE%\.gemini\` path. In the relevant conversation folder, find `.system_generated/logs/transcript.jsonl`. Stage it with any relevant conversation files under `agent-trace/antigravity/<conversation-id>/`, preserving the paths within that conversation. Inspect any related screenshots and attachments before including them.

## OpenCode

Use session export to select individual challenge sessions. From the repository root, run:

```bash
opencode session list --format json
```

Find the session ID for work in this repository. Create `agent-trace/opencode/`, then replace `SESSION_ID` in this command with the actual ID:

```bash
opencode session export SESSION_ID > agent-trace/opencode/SESSION_ID.json
```

Repeat for each relevant session and open the resulting JSON files to verify the export. If your OpenCode version supports `--sanitize`, use it when exporting and still review the output. A shared database can contain sessions from other projects. If you cannot export only the relevant sessions, use the available challenge-specific history and describe the limitation in `log.txt`.

If you need to locate the active session database, run `opencode db path`. The default data directory is usually `~/.local/share/opencode/` on macOS and Linux or `%USERPROFILE%\.local\share\opencode\` on Windows. Use the per-session export for the archive so it contains only this challenge's history.

## Other tools and hosted chats

Use the tool's supported session, chat, or trajectory export. Save the challenge-specific exports under `agent-trace/<tool-name>/`. Preserve structured files and tool outputs where the export makes them available. If a tool only provides a readable export, include that and identify the format in `log.txt`. If no export is available or no coding agent was used, document the situation in `log.txt` and follow the challenge's packaging instructions for that case.

## Review the staged files

- Check that the sessions belong to this challenge and cover the tools and sessions you used.
- Inspect the staged copies for API keys, tokens, passwords, cookies, private keys, and personal data. Tool arguments, command output, attachments, and screenshots can contain the same sensitive information as chat messages.
- Exclude authentication and settings files, credential stores, complete application directories, and history from unrelated projects. Keep redactions in the staged copies and describe the omissions in `log.txt`.

## Create and verify the ZIP

From the repository root, create a fresh archive and inspect its members:

```bash
python3 -m zipfile -c agent-trace.zip agent-trace/
python3 -m zipfile -l agent-trace.zip
python3 -m zipfile -t agent-trace.zip
```

On Windows, use `py` in place of `python3` if you use the Python launcher. Check that the listing shows the intended exports under `agent-trace/<tool-name>/` and that the archive passes the integrity check. Then [build and inspect `chat_transcript.zip`](SUBMISSION.md#coding-agent-traces). Its two root entries should be `log.txt` and `agent-trace.zip`.
