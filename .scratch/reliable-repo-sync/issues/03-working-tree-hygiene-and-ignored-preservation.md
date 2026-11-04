# 03 — Working-Tree Hygiene & Ignored Environment Preservation

**What to build:** Clean untracked non-ignored build artifacts and scratch files before checkout to prevent collision errors, while strictly preserving persistent ignored environments like virtualenvs and refusing destructive overwrites.

**Blocked by:** 02 — Deterministic Shallow Refspec Fetch, Provenance & Cumulative Timeout

**Status:** ready-for-agent

- [x] Untracked, non-ignored files colliding with checkout are cleaned before checkout via `git clean -fd`
- [x] Ignored persistent directories (`.venv/`, `node_modules/`, `config.py`) survive repeat syncs and recovery builds
- [x] Local modifications to tracked files are discarded cleanly during checkout/reset
- [x] Incoming tracked files colliding with existing ignored content trigger a safe checkout failure rather than overwriting ignored files
  
## Implementation note

- [AUTO-DECISION]: The regression fixture showed `checkout --force` did not fail for an ignored-file collision, so the update path checks ignored paths against the fetched tree before checkout and reports `stage=checkout` instead of risking an overwrite. This adds Git path checks only when non-`.git` worktree content remains after cleaning.
