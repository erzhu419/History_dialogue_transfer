# Codex History Migrator

A Codex skill for migrating external chat history into Codex App projects.

It currently focuses on Claude Code / VS Code Claude histories and supports both:

- Windows source history at `%USERPROFILE%\.claude\projects`
- WSL source history discovered through `wsl.exe`

The migration is conservative by default: dry-run first, backup before writes, and then verify the Codex App visibility surfaces.

## Install

Install with Codex's skill installer from this repository, or clone it manually into your Codex skills directory.

PowerShell:

```powershell
git clone https://github.com/erzhu419/History_dialogue_transfer.git "$env:USERPROFILE\.codex\skills\codex-history-migrator"
```

macOS / Linux / WSL:

```bash
git clone https://github.com/erzhu419/History_dialogue_transfer.git "${CODEX_HOME:-$HOME/.codex}/skills/codex-history-migrator"
```

Restart Codex after installing the skill.

## What It Does

- Finds Codex App projects from `.codex-global-state.json`
- Finds Claude sessions by `customTitle` / `aiTitle`
- Maps source titles to existing Codex project names
- Imports only the latest matching source session per target project by default
- Updates `state_5.sqlite`, `session_index.jsonl`, `external_agent_session_imports.json`, and rollout files
- Converts Claude structured tool records into Codex-style `function_call` / `function_call_output`
- Converts `<task-notification>...</task-notification>` blocks into Codex `monitor_notification` events
- Creates backups under `.codex/import_backups/` before write operations

## Common Commands

Discover available projects and source histories:

```powershell
python "$env:USERPROFILE\.codex\skills\codex-history-migrator\scripts\migrate_history.py" discover --codex-home "$env:USERPROFILE\.codex"
```

Dry-run latest-session import with special mappings:

```powershell
python "$env:USERPROFILE\.codex\skills\codex-history-migrator\scripts\migrate_history.py" --codex-home "$env:USERPROFILE\.codex" import-latest --map "H2O+=sumo-rl" --map "Assumption Agent=Asumption Agent"
```

Execute the import:

```powershell
python "$env:USERPROFILE\.codex\skills\codex-history-migrator\scripts\migrate_history.py" --codex-home "$env:USERPROFILE\.codex" import-latest --map "H2O+=sumo-rl" --execute
```

Convert already-imported records to Codex-style tool and monitor events:

```powershell
python "$env:USERPROFILE\.codex\skills\codex-history-migrator\scripts\migrate_history.py" --codex-home "$env:USERPROFILE\.codex" convert-tools --all --execute
```

For non-default Claude history locations, pass `--claude-root`:

```powershell
python "$env:USERPROFILE\.codex\skills\codex-history-migrator\scripts\migrate_history.py" discover --codex-home "$env:USERPROFILE\.codex" --claude-root "D:\path\to\.claude\projects"
```

## Safety Notes

- Run a dry-run before `--execute`.
- Close or refresh Codex App after migration if new threads do not appear immediately.
- Do not delete the original Claude history; this tool only reads it.
- Backups are created before modifying Codex App state.

