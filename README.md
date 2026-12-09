# Agent Desk

A local, read-only dashboard of everything your coding agents load (Claude Code, Cursor, Codex, Gemini) and what's filling your disk.

```bash
python3 dashboard.py
```

Then open http://127.0.0.1:4322. Python 3.11+, standard library only, macOS or Linux.

## What it shows

- **Overview**: skill count, tokens every session spends on skill descriptions, MCP servers, running agents, free disk, and what needs a look.
- **Skills**: every folder with a `SKILL.md` across agents, plugins and projects, deduplicated by real path, with token cost and Claude Code usage in the last 30 days.
- **Setup**: instruction files (CLAUDE.md, AGENTS.md, Cursor rules) and their token cost, CLAUDE.md vs AGENTS.md drift, MCP servers per agent, hooks and permissions, and API keys left in plain text in shell profiles.
- **Running**: live agent sessions with memory and the MCP servers they started, plus dev servers listening on a port.
- **Cleanup**: unused skills, duplicate copies, and rebuildable data (`node_modules`, build output, simulators, agent history).
- **Storage**: your disk as one bar, broken down by category.

## Safety

- Listens on 127.0.0.1 only.
- Never writes, moves or deletes anything.
- Secret values (API keys, tokens in MCP args, env values) are masked before they reach the page.

## Notes

- Token counts are estimates (about 4 characters per token).
- Skill usage comes from Claude Code transcripts only.
- The first disk scan takes about a minute and is reused for 30 minutes.
- On macOS, reading the Trash needs Full Disk Access for your terminal.
- `python3 dashboard.py --check` runs the self-check.
