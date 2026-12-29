# Agent Fleet

Tools for running several AI coding agents at once on Windows. They started as my own setup.

| File | What it does |
| --- | --- |
| `claude-fleet.py` | A terminal dashboard. You type a goal, a planner splits it into tasks, and a group of Claude Code agents works on them side by side. |
| `fleet-run.py` | The same idea without the dashboard. Each agent writes to its own file. |
| `claude-grid.ps1` | Opens several Claude Code agents in tiled Windows Terminal panes, each in its own git worktree. |
| `council-server.py` | A local server that sends one question to three models at the same time, then has one model merge the answers. It speaks the OpenAI API format. |
| `ask-council.ps1` | Asks the council one question from the terminal. |
| `hive-server.py` | An MCP server that gives a team of OpenCode agents a shared board, inboxes and a way to ask for reviews. It stores everything in one SQLite file. |
| `hive-grid.ps1` | Opens the six hive agents in a 3x2 grid. |
| `test-hive.py` | An end-to-end check of the hive server. |

## What you need

- Python 3.10 or newer and [uv](https://docs.astral.sh/uv/). The servers list their own packages, and uv installs them.
- The `claude` command for the fleet, or `opencode` for the hive.
- Windows Terminal for the two grid scripts.
- Optional: a local model proxy on port 8082 ("FCC" in the code) for non-Claude models, and a Groq key in `GROQ_API_KEY`.

## Use

```powershell
python claude-fleet.py --repo C:\path\to\project --agents 4
```

Type a goal to have it planned and handed out, or `@2 do this instead` to talk to one agent. `/add_agent` and `/remove_agent` change the team size. `/savemoney` sends the easy tasks to cheaper models.

```powershell
.\claude-grid.ps1 -Repo C:\path\to\project -Count 3
```

```powershell
uv run council-server.py
.\ask-council.ps1 "What are the tradeoffs of caching this API?"
```

```powershell
uv run test-hive.py
```

## Limits

- A council answer takes four model calls, so it is slower and costs more than asking one model.
- During tool calls the council falls back to a single model, because three different edits can't be merged.
- Hive agents only act when you message their tab.
- Several agents at once use your plan or free limits quickly.
