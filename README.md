<p align="center">
  <img src="docs/icon.png" alt="WaitTickets icon" width="112">
</p>

<h1 align="center">wait-tickets</h1>

<p align="center">
  <strong>Git-native ticket CLI & unified cross-repo task board — zero dependencies, plain Markdown + YAML frontmatter.</strong>
</p>

<p align="center">
  <a href="#install"><strong>Install</strong></a>
  &nbsp;·&nbsp;
  <a href="#quick-start"><strong>Quick Start</strong></a>
  &nbsp;·&nbsp;
  <a href="#commands"><strong>Commands</strong></a>
  &nbsp;·&nbsp;
  <a href="#model-routing"><strong>Model Routing</strong></a>
  &nbsp;·&nbsp;
  <a href="#for-ai-agents"><strong>For AI Agents</strong></a>
</p>

---

## Why `wait-tickets`?

- **Git-native & human-readable** — Every ticket is a Markdown file right inside your repo (`tickets/<PREFIX>-###-*.md`), versioned alongside code and PRs.
- **Zero external dependencies** — Single Python 3 standard-library script (`tickets.py`), no database, no SaaS, no sync lag.
- **Built for AI + human collaboration** — Tracks `touches` (file/folder ownership so parallel agents don't collide), recommended `--model` routing, branch claims, and PR links.
- **Unified cross-repo board** — Generates a single static HTML dashboard (`<workspace>/board.html`) showing what's up next and in flight across every repo in your workspace folder.

---

## Repo Layout

Each repo in your workspace keeps a lightweight `tickets/` directory:

```text
tickets/
├── config.json                 # prefix, name, accent color, repo_url, docs
├── order.txt                   # ordered work queue (top line = up next)
├── features/
│   └── <slug>.md               # feature specs (status: active | parked)
└── <PREFIX>-###-<slug>.md      # individual tasks and bugs
```

---

## Install

Clone the repo and symlink `tickets.py` onto your `PATH`:

```sh
git clone https://github.com/bobber205/wait-tickets.git ~/projects/wait-tickets
chmod +x ~/projects/wait-tickets/tickets.py
ln -sf ~/projects/wait-tickets/tickets.py ~/.local/bin/wait-tickets
```

By default, `wait-tickets` treats the parent directory of `wait-tickets/` as your workspace root (or pass `--workspace /path/to/repos` to override).

---

## Quick Start

```sh
# Initialize tickets in any git repo
wait-tickets init --prefix APP --name "MyApp" --accent "#4f6ef7" --repo-url "https://github.com/you/my-app"

# Create a feature and file a task
wait-tickets feature --title "Offline Sync"
wait-tickets new task --feature offline-sync --title "Add local SQLite cache" \
  --model "Gemini 4 Neon (Low)" --touches "src/storage/" --by "Alex"

# See what's up next & rebuild the unified board
wait-tickets next
wait-tickets board --prs
```

---

## Commands

Run inside any initialized repo (or pass `--repo <name>` / `--workspace <dir>` from anywhere):

| Command | Description |
|---|---|
| `wait-tickets list [--all]` | Show this repo's queue (or all repos), top-priority first |
| `wait-tickets active [--prs]` | List everything currently in flight across all repos |
| `wait-tickets next` | Show the next startable ticket (checks `touches` overlap) |
| `wait-tickets feature --title "Name"` | Create a new feature under `tickets/features/` |
| `wait-tickets new task --feature <slug> --title "..." --model "<M>" --touches "a/,b/"` | File a new task under a feature |
| `wait-tickets new bug --title "..." --model "<M>" --touches "a/"` | File a standalone bug |
| `wait-tickets top <ID>` | Move a ticket to `#1` in `order.txt` |
| `wait-tickets move <ID> <POS>` | Move a ticket to position `POS` in `order.txt` |
| `wait-tickets claim <ID> --by "<WHO>"` | Mark ticket `in-progress` on the current `ticket/<ID>-*` branch |
| `wait-tickets set <ID> key=value ...` | Update frontmatter fields (e.g. `status=blocked "blocked_on=Name: ..."`) |
| `wait-tickets log <ID> --by "<WHO>" "<msg>"` | Append a timestamped entry to the ticket's `## Log` |
| `wait-tickets done <ID> --by "<WHO>" --pr <url> --note "<summary>"` | Mark ticket `done` with PR link and one-line summary |
| `wait-tickets prune` | Remove closed (`done` / `dropped`) IDs from `order.txt` |
| `wait-tickets lint [--all]` | Validate frontmatter, statuses, `touches`, and `order.txt` |
| `wait-tickets board [--prs]` | Rebuild `<workspace>/board.html` |

---

## Model Routing

Every ticket specifies `--model` so work is routed to the right tier:

| Tier | Models | Best For |
|---|---|---|
| **Architecture / Hard** | `Gemini 4 Neon (Low)`, `Opus 5.5` *(Medium only if really needed)* | Complex architecture, judgement-heavy design, tricky debugging, multi-system work |
| **Multi-step Orchestration** | `Orchestrator` | Multi-step feature implementations where a planner coordinates a fast executor |
| **Standard Implementation** | `Gemini 4 Helium (Medium)`, `Sonnet 5.5` *(prefer Helium over Hydrogen)* | Well-specified single-area changes, refactors, wiring, clear-repro bugs |
| **Small / Mechanical** | `Gemini 4 Helium (Low)`, `Haiku 5.5` *(prefer Helium over Hydrogen)* | Small edits, CI/packaging tweaks, copy or config updates |
| **Open-ended / Research** | `Fable 5.2`, `Fable 5.1` | Unusually hard or open-ended problems |

---

## Ticket Lifecycle

1. **Check the queue** — `wait-tickets list` (avoid duplicates).
2. **Branch from fresh `main`** — `git checkout -b ticket/<ID>-<slug>`.
3. **Claim** — `wait-tickets claim <ID> --by "<model>"`, commit, and push so `active`, `next`, and `board` see it's in flight.
4. **Implement & verify** — Work inside `touches`, tick off acceptance criteria, and run `wait-tickets lint`.
5. **Close** — Open the PR, then run `wait-tickets done <ID> --by "<model>" --pr <url> --note "<summary>"` on the branch.

---

## For AI Agents

Drop a short block into your repo's `AGENTS.md` (or agent instructions) so any coding agent automatically follows the queue:

- **Before starting work:** Run `wait-tickets next` to pick the highest-priority startable ticket whose `touches` do not overlap with any in-flight ticket (`wait-tickets active`).
- **Before filing a new ticket:** Run `wait-tickets list` first to avoid duplicates, and always pass `--model` and `--touches`.
- **Parked features:** Future/backlog feature sets use `status: parked` in `tickets/features/<slug>.md` so they stay documented without blocking the active queue.
- **Validation:** Always run `wait-tickets lint` before opening a PR.
