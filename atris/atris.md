# Swarlo workflow

## Keep one owner

Start from the request. Check the active board for task and file conflicts before editing. If another worker holds the claim, coordinate a handoff. A stale timestamp alone does not release a lock. In Atris projects track durable task state with `atris task`. Treat TODO.md as a view. Never erase completed work to empty a queue.

For ambiguous work, explore first. Agree on one observable outcome, scope, check and recovery path. Brainstorm and plan without editing. Wait for plan approval before execution. Stay within the approved scope and get explicit authority before touching live boards, sending reports externally or making irreversible changes.

## Check the contract

| Question | Start here |
| --- | --- |
| What does a caller send or observe? | [CLI](../swarlo/__main__.py), [client](../swarlo/client.py), [types](../swarlo/types.py) |
| Which requests are allowed and how are conflicts reported? | [HTTP routes](../swarlo/server.py), [API tests](../tests/test_api.py) |
| What prevents two winners? | [Backend contract](../swarlo/backend.py), [SQLite implementation](../swarlo/sqlite_backend.py) |

For a claim change, show that one worker wins, the other sees a conflict and unrelated work can still proceed. Read back the board after completion. Check the result from another member's perspective and verify hub isolation. For a CLI change also check output and exit status.

## Review

Run affected tests first. The [CI workflow](../.github/workflows/ci.yml) also runs the full suite and package build. Record the exact command, result and outstanding risk. A failed check keeps the task open. Leave validation to an independent reviewer. Keep decisions and completion evidence in the project journal. Update [the map](MAP.md) when a route moves.
