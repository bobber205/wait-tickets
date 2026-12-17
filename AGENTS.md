# Working in wait-tickets

## Tickets

This repo uses the shared `wait-tickets` CLI (`~/personal/wait-projects/wait-tickets`).

- Queue & tickets live in `tickets/` (`config.json`, `order.txt`, `features/`, `<PREFIX>-###-*.md`).
- Pick next item: `wait-tickets next`
- File a task/bug: `wait-tickets new task --feature <slug> --title "..." --model "<MODEL>" --touches "..."` (or `new bug`)
- Lifecycle: branch `ticket/<ID>-<slug>` → `wait-tickets claim <ID> --by "<model>"` → work & PR → `wait-tickets done <ID> --by "<model>" --pr <url>`
- Validate: `wait-tickets lint` | Global board: `wait-tickets board` | In-flight everywhere: `wait-tickets active`
