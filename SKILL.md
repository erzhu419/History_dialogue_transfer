---
name: codex-history-migrator
description: Migrate external chat history from Claude Code or VS Code Codex into Codex App projects, including Windows/WSL source discovery, project-title mapping, safe SQLite/session_index/external marker updates, backups, dry-runs, and conversion of raw Claude tool_use/tool_result JSON plus task-notification blocks into Codex-style function_call events. Use when a user asks to import, restore, migrate, deduplicate, repair, or reformat Codex App conversation history.
---

# Codex History Migrator

Use this skill for Codex App history migration and repair. The operation writes Codex App state, so default to dry-run, make backups, and verify all three visibility surfaces:

- `state_5.sqlite` table `threads`
- `session_index.jsonl`
- `external_agent_session_imports.json`
- rollout files under `sessions/YYYY/MM/DD/`

## Safety Rules

1. Run a dry-run first unless the user explicitly asks to execute immediately.
2. Back up `state_5.sqlite`, `session_index.jsonl`, `external_agent_session_imports.json`, `.codex-global-state.json`, and any rollout files before modifying them.
3. Prefer Windows Python when the target Codex home is on Windows (`%USERPROFILE%\.codex`) because WSL SQLite access to Windows WAL files can fail or read stale state.
4. Never delete original Claude/Codex source history. Only remove or replace Codex App import rows/rollouts after a backup exists.
5. Preserve existing user-created Codex threads. Only replace rows previously marked in `external_agent_session_imports.json` for the same import kind/source/project, or explicit thread IDs requested by the user.
6. After writing, verify DB rows, index entries, external markers, rollout existence, and absence of raw `[claude_tool_use]` / `[claude_tool_result]` markers or complete `<task-notification>...</task-notification>` blocks.

## Script

Use `scripts/migrate_history.py`. It supports:

- `discover`: list Codex App projects and Claude sessions with `customTitle` / `aiTitle`.
- `import-latest`: import the latest Claude session per project-title mapping.
- `convert-tools`: rewrite imported rollout files so Claude tool calls become Codex-style `function_call` / `function_call_output`.

Common commands:

```bash
python scripts/migrate_history.py discover --codex-home "${CODEX_HOME:-$HOME/.codex}"
python scripts/migrate_history.py import-latest --codex-home "${CODEX_HOME:-$HOME/.codex}" --map 'H2O+=sumo-rl' --map 'Assumption Agent=Asumption Agent'
python scripts/migrate_history.py import-latest --codex-home "${CODEX_HOME:-$HOME/.codex}" --map 'H2O+=sumo-rl' --execute
python scripts/migrate_history.py convert-tools --codex-home "${CODEX_HOME:-$HOME/.codex}" --execute
```

On Windows:

```powershell
python "$env:USERPROFILE\.codex\skills\codex-history-migrator\scripts\migrate_history.py" discover --codex-home "$env:USERPROFILE\.codex"
```

When launched from Windows, the script auto-discovers Windows Claude history at `%USERPROFILE%\.claude\projects` and WSL Claude history through `wsl.exe` when available. Use `--claude-root` to override or narrow the source roots.

## Mapping Policy

Default project mapping uses Claude `customTitle` exactly, normalized for case/punctuation, against Codex App project names from `.codex-global-state.json`.

Use `--map 'source title=target project'` for special cases, for example:

- `H2O+=sumo-rl`
- `Assumption Agent=Asumption Agent`
- `Decouple Matrix=Decouple_Matrix`

Use `--latest-only` behavior by default: for each target project, choose only the source session with the newest final timestamp. This avoids importing multiple stale continuations under the same title.

## Tool And Notification Conversion

When converting Claude histories:

- `Bash` becomes `function_call` named `shell_command`.
- `Read` / `Grep` become `shell_command` using `cat`, `sed`, or `rg`.
- `Edit`, `Write`, and `MultiEdit` become structured edit/write function calls with previews.
- `TodoWrite` becomes `update_plan`.
- `Agent`, `Monitor`, `ScheduleWakeup`, `TaskStop`, and unknown tools become named function calls with JSON arguments.
- `tool_result` becomes `function_call_output` linked by deterministic call ID.
- hidden thinking content is not imported into visible chat history.
- `<task-notification>...</task-notification>` blocks are extracted from visible text and tool outputs, then emitted as `event_msg` payloads of type `monitor_notification`, including blocks whose line breaks were preserved as literal `\n` transcript text. If a message contains only notifications, no empty text bubble is emitted. Literal explanatory mentions such as "`<task-notification>` messages" may remain when they are not complete notification blocks.

## Validation Checklist

After execution, run or reproduce these checks:

1. Selected project has exactly the expected imported thread rows in `threads`.
2. Each imported thread has a `session_index.jsonl` record.
3. Each imported thread has an `external_agent_session_imports.json` record with source path, source hash, target cwd, project name, and import kind.
4. Each rollout path exists.
5. `rg '\\[claude_tool_use\\]|\\[claude_tool_result\\]' <rollout>` has no hits after tool conversion.
6. No complete `<task-notification>...</task-notification>` blocks remain after conversion; monitor events should appear as `monitor_notification` payloads.
7. Open or refresh Codex App and verify the threads appear under the intended projects.
