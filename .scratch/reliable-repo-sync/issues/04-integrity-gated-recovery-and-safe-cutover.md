# 04 — Integrity-Gated Atomic Recovery & Safe Cutover

**What to build:** Automatically heal corrupted or partial repository checkouts by building a replacement clone in a temporary sibling directory and atomically swapping it into place, while preserving existing checkouts with zero wipes on network or authentication failures.

**Blocked by:** 03 — Working-Tree Hygiene & Ignored Environment Preservation

**Status:** ready-for-agent

- [x] Corrupted git metadata (e.g. missing `.git/HEAD`) triggers clean-slate recovery into a temporary sibling
- [x] Partial checkout directories (files present but `.git` absent or broken) trigger recovery
- [x] Healthy repositories are never recloned (clone occurs at most once per job lifetime under healthy operation)
- [x] Cutover uses a 2-phase atomic rename (`dest -> dest.bak.<id>`, `tmp -> dest`), with rollback restoring `dest.bak` if rename fails
- [x] Pre-sync check recovers any surviving `dest.bak.<id>` if a crash occurred during a prior cutover
- [x] Stale temporary siblings (`*.tmp.*`, `*.bak.*`) are cleaned up only after a successful sync
- [x] Transport, DNS, or authentication failures during fetch terminate immediately with zero `rmtree` calls against `dest`
- [x] Destructive wipe operations are strictly gated by the quadruple containment guard (direct child of `REPOS_DIR`, non-symlink, `.git` non-symlink, matching owned artifact name)
