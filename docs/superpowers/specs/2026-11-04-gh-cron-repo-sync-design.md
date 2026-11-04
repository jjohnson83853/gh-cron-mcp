# gh-cron-mcp - Reliable Repository Sync - Design

**Date:** 2026-11-04
**Status:** Revision 7 - concretizes Rev 7 requirements (`2026-11-04-gh-cron-repo-sync-requirements.md`); pending user confirmation (SpecDD checkpoint 1)

**Revision history:**
- Rev 1-Rev 5: unchanged (see the Rev 5 document for per-round history).
- **Rev 6 (2026-11-04):** (C1) **AC4.6 failure-scope made precise** (D1.4 amended): transport/DNS/auth failures occur during the remote fetch, before any local mutation - `dest` is preserved byte-for-byte (tracked files, `.venv/`, `.git`, git state); post-fetch failures during clean/checkout/reset leave git metadata valid, the integrity gate does not fire, ignored environments are never touched, and the next run deterministically replays the self-healing update path (no `clean -fd` rollback). (C2) **Section 7 completed per the observability checklist:** a **standard field set** (`event`, `service="gh_cron_mcp"`, `job`, `commit`, `sync_duration_s`, `method`, `ref_kind`) is now required on every sync-path structured event (present-with-`null` semantics, never absent keys); the **delivery pipeline and failure policy** is documented concretely - container emits JSON to stdout, the Docker daemon's `json-file` log driver captures it, the host Vector daemon ships it to Grafana Loki with a disk-buffered queue absorbing Loki downtime; log retention follows the inherited Loki tenant policy; no new agents or sidecars are introduced. The runtime-execution caveat for the pytest acceptance evidence is explicitly documented. (C3) **D4.4 amended: post-restore validation.** The AC4.8 pre-sync restore never assumes the restored checkout is valid - after the rename-back, the same D4.1 preflight runs; a failing validation routes into the recovery path.
- **Rev 7 (2026-11-04):** (C1) **D1.4/AC4.6 exact working-tree preservation contract.** The Rev 6 "byte-for-byte `.git`/git state" claim is narrowed to what is actually guaranteeable: on a transport/DNS/auth failure during the remote fetch, `sync_repo` **terminates immediately without executing `clean`, `checkout`, or `reset`** - the **working tree** (all tracked files and persistent ignored environments) is strictly preserved with **zero `rmtree` calls**; git itself may write transient metadata during a failed fetch (e.g. `.git/FETCH_HEAD`), so no byte-for-byte `.git`-directory claim is made or required - the contract covers the working tree and the persistent git state (HEAD, refs, index, config). The **one-shot origin-URL hygiene rewrite** (D5) is the **single verified-safe exception**: it runs in the update path **before** the fetch, rewrites a legacy token-bearing origin URL to the clean `repo_url`, and touches only `.git/config`'s origin URL field (a write every successful run performs anyway; a strict no-op in steady state). T7's comparison becomes hygiene-exception-aware. (C2) **Section 7 completed per the observability checklist, beyond Rev 6:** an explicit **event severity policy** (INFO normal lifecycle / WARNING non-fatal degraded / ERROR terminal job failures) is part of the event contract, making Loki severity filters deterministic; a **startup event** is specified - `main.py` emits one INFO event at process startup carrying `service="gh_cron_mcp"` and the **container environment and image version** (the documented exception to the sync-path standard field set, with reason and consequence); and the **delivery description is corrected** - the application writes **synchronously** to `sys.stdout` (container pipe to the Docker `json-file` driver), with decoupling from external network/Loki latency provided by the host Vector daemon tailing the JSON log files into its local disk-buffered queue. (C4) **D2.3/AC4.4 ignored-content collision boundary specified.** The interaction between `git clean -fd` (which preserves ignored paths) and `checkout --force`/`reset --hard` (which refuse to overwrite ignored content) is exactly specified: a tracked incoming path colliding with local ignored content is a **loud, deterministic, terminal failure** at `stage=checkout` - the ignored content is strictly preserved and never deleted automatically, git metadata stays valid, and the next run replays the identical failure until resolved manually. An explicit regression test (`test_ignored_directory_preserved_under_collision`, T8) locks the boundary.

## Related
- Superpowers: brainstorming (2026-11-04), requirements `docs/superpowers/specs/2026-11-04-gh-cron-repo-sync-requirements.md` (this document's requirements counterpart).

## 1. Pillars (updated for Rev7)
`sync_repo` is rebuilt around six pillars, matching the requirements:
1. **Deterministic refspec fetch (D1)** - explicit refspecs per ref-kind, a tag/SHA ladder, and a whole-operation budget.
2. **Targeted hygiene (D2)** - `clean -fd` + `checkout --force`/`reset --hard`, preserving ignored environments (`.venv/`, `node_modules/`), with the Rev7-C4 ignored-content collision boundary made loud and terminal.
3. **Finite time (D3)** - every git command bounded; the whole sync governed by one module constant.
4. **Integrity-gated atomic recovery (D4, Rev3-C3 + Rev4-C1 + Rev5-C1/C2 + Rev6-C3)** - recovery only on verified corruption, built into a temp sibling, carried persistent state, two-phase rename cutover, post-restore validation.
5. **Zero credentials at rest (D5, Rev3-C1)** - the token rides only a transient `-c http.extraHeader` argv element; the checkout's `.git/config` always stores the clean URL; a one-shot legacy hygiene scrubs token-bearing origin URLs from existing checkouts **before the fetch** (the single verified-safe `dest` modification permitted on a pre-fetch failure, Rev7-C1).
6. **Zero deletions before success (Rev5-C2, precise scope Rev6-C1, exact contract Rev7-C1)** - no `rmtree` of any kind until the sync has fully succeeded; on a transport/DNS/auth failure during the remote fetch `sync_repo` **terminates immediately without executing `clean`, `checkout`, or `reset`** - the working tree (tracked files and ignored environments) is strictly preserved, git's own transient metadata writes (e.g. `.git/FETCH_HEAD`) excepted; the one-shot origin-URL hygiene rewrite (D5) is the single verified-safe exception; post-fetch failures leave a git-valid tree that the next run's update path replays deterministically.

Plus explicit observability (Section 7, Rev7-C2 severity policy) and a strict testing matrix (Section 8).

## 2. Current-state analysis (verified)
- `app/executor.py:38-52` - `sync_repo(repo_url, ref, dest, token)`:
  - fresh dest: `git clone --branch <ref> --depth 1 <auth_url> <dest>` - writes `<auth_url>` into `.git/config` at repo-creation time (an interrupted clone leaves the token at rest indefinitely).
  - existing dest: `set-url origin <auth_url>` (token at rest in `.git/config`), fetch, checkout - same at-rest exposure on every run.
  - on clone failure: `shutil.rmtree(dest)` + one reclone (`RECLONE_LIMIT`) - destroys untracked/ignored content on failure.
  - status: `app/executor.py:186-190` builds the per-job dict (additive shape below) and calls `storage.write_job_status` (`app/storage.py:53`); `list_jobs` (`app/scheduler_service.py:166-168`) surfaces `last_run`/`success`.
- `app/storage.py:53` `write_job_status` persists the dict into `DATA_DIR / "status.json"` (line 10).
- `app/logging_config.py:36-50` `JsonFormatter` merges `extra_fields` (after `_redact`) and emits one JSON object per line on stdout; pinned by `tests/test_logging_config.py` (`test_has_required_fields`, `test_redacts_secret_keys`, `test_setup_logging_returns_configured_logger`).
- `app/executor.py:166` - shared `job_fields` (`job`, `repo_url`, `ref`, `entrypoint`, `run_id`) merged into every executor-emitted event; `duration_s` computed at line 191 for run-level log fields.
- `app/scheduler_service.py:166-168` `list_jobs` surfaces `last_run`/`success` from `storage.list_jobs()`.
- `tests/test_executor.py`: ~35 tests covering clone failure, reclone limit, budget, lock handling; none cover recovery/cutover semantics.

## 3. Architecture overview

**D1 - Deterministic refspec fetch and ref-kind ladder.**
`_ref_kind(ref)` classifies: 40-hex -> `sha`; `refs/tags/` prefix or existing tag -> normalized kind; else -> `branch` (normalization strips `refs/heads/` for branches and keeps tags as bare names; the fetch refspec always uses full `refs/tags/<t>`).
Ladder:
1. **Branch rung:** `fetch --depth 1 --force origin <ref>:refs/remotes/origin/<ref>`.
2. **Tag rung:** only on explicit *ref-not-found* evidence (D1.4): fetch `--depth 1 --force origin refs/tags/<ref>:refs/tags/<ref>`; then `checkout --force tags/<ref>` (detached HEAD; AC1.3).
3. **SHA rung:** only on explicit ref-not-found evidence: fetch `--depth 1 --force origin <40-hex-sha>` then `checkout --force <sha>` (detached HEAD; AC1.4). If the remote refuses the SHA fetch, fail clean (AC1.4).
A branch job whose ref actually resolves as a tag logs `sync_method="fetch"` with `ref_kind` reflecting the *successful* rung's kind, so the `"repo synced"` event always reports truth.

**D1.3 - tag/SHA fetch semantics.** Tags and SHAs fetch without a remote-tracking destination: tags use the explicit `refs/tags/<t>:refs/tags/<t>` forced refspec; SHAs use the direct `<sha>` fetchspec. Both then check out the fetched anchor (detached HEAD) and `reset --hard` to it.

**D1.4 - failure classification (amended Rev6-C1, exact contract Rev7-C1).** Every git invocation's stderr is captured and classified:
- `REF_NOT_FOUND` - "couldn't find remote ref", "didn't match any", or equivalent: authorize the next ladder rung.
- `AUTH` - "Authentication failed", "could not read Username", "403", "401", or equivalent: terminal.
- `TRANSPORT` - "Could not resolve host", "Connection timed out", "Connection refused", or equivalent: terminal.
- anything else - terminal (fail loud, scrubbed).

Ladder progression happens **only** on `REF_NOT_FOUND`. **Failure-stage preservation semantics (Rev6-C1, exact contract Rev7-C1):** a transport/DNS/auth (or any) failure of the **fetch** occurs before any local working-tree command has run - classification happens immediately after the failing fetch, before any further command - and `sync_repo` **terminates immediately without executing `clean`, `checkout`, or `reset`**: the working tree (all tracked files, untracked non-ignored files, and ignored environments) is **strictly preserved with zero `rmtree` calls** (AC4.6 exact contract; AC1.8). Git itself may write transient metadata during the failed fetch (e.g. `.git/FETCH_HEAD`); no byte-for-byte `.git`-directory claim is made or required - the contract covers the working tree and the persistent git state (HEAD, refs, index, config), with the **single verified-safe hygiene exception** (D5, AC4.6): the one-shot origin-URL rewrite that runs before the fetch and touches only `.git/config`'s origin URL when a legacy token is present. A failure of a **post-fetch local-mutation command** (`clean`, `checkout`, `reset`) leaves the tree possibly partially mutated but with **valid git metadata** - none of those commands' failure modes corrupts `.git` - so the integrity gate does not fire and no recovery runs; the run fails with its `stage` and a scrubbed error, ignored environments are never touched (no step in the sequence touches them), and the **next run deterministically replays the update path** (fetch -> `clean -fd` -> `checkout --force` -> `reset --hard`), which is self-healing by construction. No `clean -fd` rollback is performed; removed untracked non-ignored files are not restored (specified AC2.1 hygiene). **Ignored-content collision boundary (Rev7-C4):** if `checkout --force`/`reset --hard` refuses to proceed because an ignored local path shadows an incoming tracked path, that refusal is a **deterministic, loud, terminal failure** (`stage=checkout`, scrubbed stderr) - the ignored content is strictly preserved and never deleted automatically; the same failure replays identically on the next run until manually resolved (D2.3).

**D1.5 - fresh-dest build (Rev3-C1).** A fresh checkout is never produced by `git clone <auth_url>`. It is built as: `git init <dest>` -> `git -C dest remote add origin <repo_url>` (clean URL - the only URL ever persisted, AC5.1) -> `git -C dest -c http.extraHeader=<auth> fetch --depth 1 --force origin <refspec-per-ladder>` -> `git -C dest checkout --force <ref-or-fetched-anchor>` -> `git -C dest reset --hard <anchor>` (branch: `refs/remotes/origin/<ref>`; tag/SHA: the fetched anchor) -> `git -C dest branch --set-upstream-to=origin/<ref> <ref>` (branch jobs only; best-effort). The token exists only inside the transient `-c http.extraHeader=...` argv element of the fetch; `-c` values are never persisted by git to `.git/config`.

**D2 - Working-tree hygiene.**
- **D2.1 - pre-checkout clean:** before checkout on the update path, `git -C dest clean -fd` (does NOT touch ignored files, so `.venv/`, `node_modules/` survive - AC2.2). **Interaction with checkout/reset (Rev7-C4):** `clean -fd` removes only untracked non-ignored paths; ignored paths it preserves are then seen by `checkout --force`/`reset --hard`, which refuse to overwrite ignored content with a loud error - the collision boundary (D2.3), never an automatic wipe.
- **D2.2 - checkout/reset:** `checkout --force <ref-or-anchor>` then `reset --hard <anchor>` (branch: `origin/<ref>`; tag/SHA: the fetched anchor).
- **D2.3 - ignored-shadow edge (amended Rev7-C4):** if checkout fails because an *ignored* file shadows a tracked incoming path (git refuses to overwrite ignored content), this is a **hard, loud failure** - no automatic deletion of ignored content; the protected persistent environments (`.venv/`, `node_modules/`) are strictly preserved; the run fails scrubbed with `stage=checkout` for manual resolution. Per D1.4 (Rev6-C1, Rev7-C1), git metadata stays valid; the next run deterministically replays the identical failure until resolved. This is the specified collision boundary - an explicit regression test locks it (T8, Rev7-C4).

**D3 - Budget.**
- **D3.1 - whole-operation budget:** `_GIT_SYNC_TIMEOUT_S = 300` governs `sync_repo` end-to-end including any recovery build and cutover. Every git invocation gets `timeout = remaining_budget` (decreasing per command); budget exhaustion raises the scrubbed sync error (AC1.6).
- **D3.2 - process-tree reaping:** on timeout the killed fetch's orphaned child processes are reaped (`start_new_session=False` so the kill reaches the process group; existing `TestTimeoutOrphanReaping` pattern reused).
- **D3.3 - `_head_commit` bound:** `git rev-parse HEAD` with its own 10 s timeout; failure -> warning + `commit: null` (AC3.5).

**D4 - Integrity-gated atomic recovery (Rev3-C3, Rev4-C1, Rev5-C1/C2, Rev6-C3).**
- **D4.1 - preflight:** `git -C dest rev-parse --git-dir` / `--verify HEAD` (or `fsck --connectivity-only` when a deeper check is needed). Failure (with containment confirmed) authorizes recovery. The same check is the **post-restore validation** (D4.4, Rev6-C3).
- **D4.2 - recovery build:** `dest` is corrupt -> build `REPOS_DIR/<name>.tmp.<token>` exactly like a fresh build (D1.5, token-transport fetch included), then carry persistent state (D4.3).
- **D4.3 - persistent-state carry:** `.venv/`, `node_modules/` are hardlink-copied from the corrupt checkout into the fresh build (same-filesystem hardlinks; falls back to a cache-equivalent move if hardlinks are unavailable), so repo-local environments survive recovery (AC4.4).
- **D4.4 - two-phase atomic cutover (Rev3-C3, Rev4-C1/C2, amended Rev5-C1/C2, Rev6-C3):**
  1. `os.rename(dest, dest.bak.<unique-id>)` - atomic same-filesystem rename; the pre-cutover tree - the **preserved original checkout** (Rev6-C3), which may itself carry the corrupt metadata that triggered recovery - survives intact under its backup name at every instant;
  2. `os.rename(tmp, dest)` - atomic rename of the fresh build into place;
  3. **rollback:** if step 2 fails, `dest.bak.<unique-id>` is renamed back to `dest` and the preserved original checkout - tracked files, `.git`, untracked and ignored content - is fully preserved; the run fails with a scrubbed `SyncError`.
  4. guarded removal of `dest.bak.<unique-id>` (wipe guard, AC4.5) - the preserved original checkout is deleted only after the swap has fully succeeded, and only under its backup name.
  - **Pre-sync restore (AC4.8, Rev6-C3):** on every run, before preflight: if `dest` does not exist but a `dest.bak.*` sibling does, rename the newest `.bak` back to `dest` (single atomic rename, nothing deleted). The restored checkout is **never assumed valid**: the D4.1 preflight runs on it immediately; failing validation routes the run into the recovery path (AC4.7). A mid-cutover crash therefore resolves deterministically on the next run with no wipe of valid state.

**D5 - Zero credentials at rest (Rev3-C1).** As D1.5: `origin` is always the clean URL; the token rides only the transient `-c http.extraHeader` argv element; scrubbing (`scrub_credentials` + header-value redaction) precedes truncation (AC5.4/AC5.5); every failure string passes `scrub_credentials` before logs/status/job-log (AC5.2). One-shot legacy hygiene in the update path (placement per AC4.6 Rev7-C1, before the fetch): if `git -C dest remote get-url origin` returns a URL containing the current token's secret portion, rewrite it to the clean `repo_url` (Section 9); a failure of this rewrite is its own terminal stage (`stage=hygiene`, scrubbed) and - like every pre-fetch failure - leaves the working tree strictly preserved (the rewrite touches only `.git/config`'s origin URL).

**D6 - Observability events (Section 7; standard field set per Rev6-C2, severity policy per Rev7-C2).**
- **D6.0 - standard field set + severity policy (Rev6-C2, amended Rev7-C2):** every sync-path event carries `event` (the log message), `service="gh_cron_mcp"`, `job`, `commit`, `sync_duration_s`, `method` (`clone`|`fetch`|`reclone`), `ref_kind` (`branch`|`tag`|`sha`); not-yet-determinable values are present as `null` (never absent keys) so Loki field-presence filters are reliable. `service` is added to the shared `job_fields` (`app/executor.py:166`), which merge into **every** executor event. **Severity policy (Rev7-C2):** every event's log level is fixed by its class - **`INFO`**: normal lifecycle events (`"job started"`, `"repo synced"`, `"job finished"`); **`WARNING`**: non-fatal degraded conditions (`"repo commit unresolvable"`); **`ERROR`**: terminal job failures (`"job git sync failed"`, `"job entrypoint failed"`, `"job failed unexpectedly"`). Any future event must declare its class in this policy before being emitted; Loki severity filters (`| level="error"`) resolve deterministically.
- **D6.1 - `"repo synced"`:** on success, carrying the full standard field set with the resolved values (AC3.1/AC3.2); classed `INFO`.
- **D6.2 - `"job git sync failed"`:** on failure, carrying `stage` (`clone`|`fetch`|`hygiene`|`checkout`|`clean`|`reset`|`reclone`|`cutover`|`restore`) + the scrubbed, truncated stderr; classed `ERROR`.
- **D6.3 - `"repo commit unresolvable"`:** when `_head_commit` fails, carrying `job`, `ref`; `commit` is `null` in the status dict; classed `WARNING` (a warning, not an error - AC3.3/AC3.5).
- **D6.4 - status dict:** unchanged shape `{last_run, success, returncode, [error]}` (additive keys only; **no** `status["status"]` key - Rev5-C3, Rev6-C2) - failures as `success: False` + `returncode` + `error`.
- **D6.5 - run-level lifecycle events:** `"job started"` (INFO), `"job finished"` (INFO, with `duration_s`), `"job failed unexpectedly"` (ERROR) keep their existing shape and gain `service="gh_cron_mcp"` via the shared job fields.
- **Startup event (Rev7-C2):** `main.py` emits one INFO event at process startup - `event="service starting"` with `service="gh_cron_mcp"` plus the container environment and image version fields. This is **not a sync-path event** (no job/run context exists yet), so the FR3 standard field set does not apply to it - the documented exception, with reason (no job/run context at startup) and consequence (the startup event is queryable in Loki by `service` alone; all sync-path field-presence queries are unaffected). The container environment and image version are inherited from the Docker container runtime (e.g. `ENV GH_CRON_ENV=prod`, image tag) and logged once at startup rather than duplicated onto every event.

**D7 - Logging format (stdout JSON).** One JSON object per line via `JsonFormatter` (`app/logging_config.py:36-50`), each event carrying `event` (the message), `service="gh_cron_mcp"`, `job`, `commit`, `sync_duration_s`, `method`, `ref_kind`, plus the severity policy's level class (Rev7-C2) and the run-level `run_id` and shared job fields. Structured attributes make the event machine-queryable in Loki without regex scraping.

## 4. Walkthrough (post-change, concrete)

1. `run_job` calls `sync_repo` with the configured `repo_url`, `ref`, `dest`, and `token`.
2. `sync_repo` first runs the AC4.8 pre-sync restore (D4.4): if `dest` is absent but a `dest.bak.*` sibling exists, rename the newest back to `dest`; then validate the restored checkout with D4.1 - failing validation routes into recovery.
3. `sync_repo` runs the D4.1 preflight on `dest`. A healthy checkout proceeds on the update path; a corrupt one enters the D4 recovery path (`method="reclone"`).
4. Update path: one-shot origin-URL hygiene (D5) - if the origin URL contains the current token's secret portion, rewrite it to the clean `repo_url` **before the fetch** (AC4.6's single verified-safe exception; a no-op in steady state).
5. Update path: fetch per the D1 ladder (token via `-c http.extraHeader`), classify per D1.4; ref-not-found climbs the rungs, transport/auth (or any other) failure **terminates immediately** with the working tree strictly preserved (Rev7-C1).
6. Failure scenario D (Rev6-C1, post-fetch mutation failure): fetch succeeds but `clean -fd` removes the untracked colliding file and `checkout --force` then fails (deterministic conflict) - the run fails at `stage=checkout` with a scrubbed error; git metadata stays valid, the integrity gate does not fire, ignored environments were never touched, and the next run deterministically replays the update path (fetch -> clean -> checkout -> reset), which is self-healing by construction. No deletion, no rename, no recovery. The `"job git sync failed"` event is classed `ERROR` (Rev7-C2 severity policy).
7. Failure scenario E (Rev7-C1, pre-fetch failure with hygiene exception): the fetch fails (transport/DNS/auth) - `sync_repo` **terminates immediately**; no `clean`/`checkout`/`reset` executes; the working tree is strictly preserved with zero `rmtree` calls; the only permitted `dest` modification is the origin-URL hygiene rewrite that already ran before the fetch (and is a strict no-op in steady state).
8. Success: `clean -fd` -> `checkout --force` -> `reset --hard` land the tree at the fetched anchor; the post-success hygiene (Rev5-C2) removes stale `*.tmp.*`/`*.bak.*` siblings under the wipe guard; the `"repo synced"` event (INFO, full standard field set) is emitted; the status dict is written; the job entrypoint runs.

## 5. Data flow (post-change sync, amended Rev6, exact contract Rev7-C1)
```
run_job -> sync_repo
  |- D4.4 pre-sync restore: if dest absent && dest.name.bak.* exists
  |      -> rename bak -> dest -> POST-RESTORE VALIDATION (Rev6-C3):
  |        D4.1 check; corrupt -> recovery path (never assumed valid)  (AC4.8)
  |- D4.1 preflight: rev-parse --git-dir / --verify HEAD
  |    |- fail -> D4.4 recovery (build tmp -> validate -> carry -> two-phase cutover) -> method="reclone"
  |    `- pass -> update path:
  |         |- D5 origin-URL hygiene: legacy token-bearing origin URL -> clean repo_url
  |         |    (single verified-safe dest modification; no-op in steady state) (AC4.6 Rev7-C1)
  |         |- D1.1 refspec fetch (token via -c http.extraHeader argv)
  |         |- D1.4 classify failure
  |         |    |- REF_NOT_FOUND -> next rung (tag -> sha) or clean fail
  |         |    |- TRANSPORT/AUTH (pre-fetch) -> TERMINATE IMMEDIATELY (Rev7-C1):
  |         |    |    no clean/checkout/reset; working tree strictly preserved, zero rmtree;
  |         |    |    only prior modification = the hygiene rewrite (AC4.6 Rev7-C1)
  |         |    `- post-fetch clean/checkout/reset failure (incl. ignored-content
  |         |         collision, Rev7-C4) -> terminal fail, git-valid tree,
  |         |         next run replays update path (no recovery, no rmtree)
  |         |- D2.1 clean -fd
  |         `- checkout --force <ref> ; reset --hard origin/<ref>
  |- D3.1 budget accounting on every git call
  `- success -> post-success hygiene (Rev5-C2): guarded rmtree of stale *.tmp.* / *.bak.* siblings
             -> D6.1 "repo synced" event -> run_job sets status fields -> entrypoint
```

## 6. Failure matrix (amended Rev6, exact contract Rev7-C1)

| Failure | Post-change behavior | Spec |
| --- | --- | --- |
| DNS down / bad token (transport/auth, pre-fetch) | terminal fail, **terminates immediately - no `clean`/`checkout`/`reset` executed (Rev7-C1)**, zero `rmtree`/renames; working tree (tracked files, `.venv/`, untracked content) strictly preserved; git's transient metadata writes (e.g. `.git/FETCH_HEAD`) excepted; the single hygiene rewrite already ran pre-fetch | AC1.8, AC4.6 (Rev7-C1) |
| Corrupt `.git` metadata | two-phase recovery: preflight fails -> build `tmp` sibling (fresh build) -> validate -> carry persistent state -> atomic swap -> post-swap validation -> guarded cleanup of `.bak`; rollback on failure | AC4.7 |
| Crash between cutover renames | next run's AC4.8 pre-sync restore renames the `.bak` back to `dest` (single atomic rename, nothing deleted) and validates it (Rev6-C3); a corrupt restore routes into recovery | AC4.8 |
| Deterministic checkout conflict (untracked non-ignored file) | `clean -fd` removes it pre-checkout; sync succeeds | AC2.1 |
| Ignored content collides with incoming tracked path (Rev7-C4) | loud deterministic failure at `stage=checkout`; ignored content strictly preserved; next run replays the identical failure until resolved manually | AC2.2 (Rev7-C4), D2.3 |
| Post-fetch mutation failure (clean/checkout/reset fails) | terminal fail, git metadata valid, integrity gate does not fire, ignored environments untouched; next run deterministically replays the update path (self-healing) | AC4.6 (Rev6-C1) |
| Budget exhaustion | scrubbed sync error; no hang | AC1.6 |
| Server refuses SHA fetch | clean terminal fail at the SHA rung, no corrupt checkout | AC1.4 |

## 7. Observability (completed per the checklist; amended Rev6, Rev7-C2)

**Event inventory:** every event the sync path emits is inventoried here, with its fields and its severity class (Rev7-C2):
- `repo synced` (INFO) - emitted on successful sync end.
- `job git sync failed` (ERROR) - emitted on any sync failure; carries `stage`.
- `repo commit unresolvable` (WARNING) - emitted when `_head_commit` fails; `commit` is `null` in the status dict.
- The run-level lifecycle events (`job started` INFO, `job finished` INFO, `job failed unexpectedly` ERROR) keep their existing shape and gain `service="gh_cron_mcp"` via the shared job fields.

**Event severity policy (Rev7-C2):** every structured sync-path event carries an explicit severity class - `INFO` for normal lifecycle events, `WARNING` for non-fatal degraded conditions, `ERROR` for terminal job failures. The severity is part of the event contract: log level and message are chosen by event class, so Loki severity filters (`| level="error"`) resolve deterministically; any future event must declare its class in this policy before being emitted. Failure visibility is queryable both by severity and by `event`/`stage` fields.

**Standard field set (Rev6-C2):** every sync-path event carries `event`, `service="gh_cron_mcp"`, `job`, `commit`, `sync_duration_s`, `method`, `ref_kind`; a not-yet-determinable value is present as `null` (never absent) so Loki field-presence filters are reliable.

**Startup event and environment fields (Rev7-C2):** `main.py` emits one INFO `"service starting"` event at process startup carrying `service="gh_cron_mcp"` and the container environment and image version. **Justified exception:** `service="gh_cron_mcp"` is constant across all events, so it is stamped by the shared `job_fields`; the container environment (`prod`) and the image version are inherited from the Docker container runtime and are logged **once at startup** in `main.py` rather than duplicated onto every sync-path event - per-event duplication would add fields that never vary within a container's lifetime to every log line for no query value (Loki can join startup fields by container instance when needed). This is the documented exception to the FR3 standard field set (no job/run context exists at startup); all sync-path field-presence queries are unaffected.

**Delivery pipeline and failure policy (Rev6-C2, corrected Rev7-C2, inherited homelab infrastructure - conformance):** the chain is concrete and fully inherited - (1) `gh-cron` writes each structured event **synchronously** to **`sys.stdout`** (one JSON object per line, via `JsonFormatter` - no async logging layer in the application); (2) the container's stdout pipe is captured by the Docker daemon's **`json-file` log driver** to disk on the host; (3) the host **Vector daemon** tails those JSON log files and ships them to **Grafana Loki**; (4) Vector's **local disk-buffered queue** (`/var/lib/vector/buffer`) absorbs Loki downtime - if Loki is unreachable, events buffer on host disk and drain when Loki recovers; nothing is lost short of host-disk exhaustion. **Decoupling boundary (Rev7-C2):** the application's synchronous stdout write is decoupled from external network/Loki latency at the `json-file` driver + Vector disk-buffer boundary - the application never blocks, retries, or fails because a log consumer is down; job outcomes remain authoritative in `status.json` (`success: False` on failure - no `status["status"]` key) even while log shipping lags, so acceptance-relevant state does not depend on the pipeline. **Retention:** the inherited Loki tenant retention policy (30 days default in the homelab) applies; this repository owns emission shape only. **No new agents, sidecars, shipping daemons, or scrape configs are introduced by this increment.**

**Metrics (documented exception):** no new metrics endpoints, exporters, or Alertmanager rules in this increment. Reason: the acceptance criteria are verifiable entirely through logs (`pytest -q tests/`) and `status.json`; consequence: no Prometheus-native alerting on sync failures until a later increment - detection is via Loki queries (`{service="gh_cron_mcp"} | level="error"`) and the `success: False` status entries.

## 8. Testing matrix (RED/GREEN)

| Test | AC | RED (pre-change) | GREEN (post-change) |
| --- | --- | --- | --- |
| T1 `test_checkout_lands_exact_ref` (branch/tag/SHA) | AC1.1-1.4 | wrong ref / branch alias | exact commit at HEAD |
| T2 `test_update_lands_tip` | AC1.2 | stale tree | tip at HEAD after update |
| T3 `test_corrupt_metadata_triggers_recovery` | AC4.1 | hang / partial state | recovery completes, checkout valid |
| T4 `test_partial_clone_triggers_recovery` | AC4.2 | crash | recovery completes |
| T5 `test_recovery_carries_persistent_env` | AC4.4 | env lost | `.venv/` intact after recovery |
| T6 `test_atomic_cutover_two_renames` | AC4.7 | copy/rollback mess | two `os.rename` calls observed, no copy |
| T7 `test_prefetch_failure_preserves_tree` | AC4.6 (Rev7-C1) | `rmtree(dest)` fires | pre-fetch failure: terminal fail, `stage=fetch`, no rung attempt, **zero `rmtree`/rename calls of any kind (spy)**, no `clean`/`checkout`/`reset` executed, working tree **strictly preserved** (tracked files, `.venv/`, untracked content; git's transient `.git/FETCH_HEAD` writes excepted), with the **origin-URL hygiene rewrite asserted separately** (the single verified-safe exception, Rev7-C1); post-fetch `checkout` failure: `stage=checkout`, git metadata valid, no recovery, next run replays update path and succeeds |
| T8 `TestHygiene` -> `test_untracked_collision_removed`; `test_ignored_env_preserved`; `test_ignored_directory_preserved_under_collision` (Rev7-C4); `test_local_mods_landed` | AC2.1, AC2.2 (Rev7-C4), AC2.3 | checkout fails 'would be overwritten' | sync succeeds; `.venv/` present after sync; **an incoming tracked path colliding with local ignored content fails loudly at `stage=checkout` with the ignored directory byte-for-byte intact** (explicit preservation case, Rev7-C4); tree matches tip |
| T9 `test_no_token_at_rest` | AC5.1/5.3/5.6 | token in `.git/config` | clean URL in config; token absent from every file under the checkout - including mid-clone and mid-recovery |
| T10 `test_structured_log_fields` + `test_severity_policy_levels` (Rev7-C2) + `test_startup_event_fields` (Rev7-C2) | AC3.1/3.2 (Rev7-C2 severity + startup) | fields absent / wrong level | every sync-path event carries the full field set with present-`null` semantics; **severity levels match the policy (INFO lifecycle / WARNING degraded / ERROR terminal)**; **`main.py` startup event carries the container environment and image version fields** |
| T11 `test_budget_exhaustion_fails_clean` | AC1.6 | hang | clean scrubbed failure |
| T12 `test_scrub_before_truncate` | AC5.4 | token in truncated tail | no token in any truncated failure string |
| T13 `test_crash_between_renames_restores_bak` | AC4.8 | orphaned `.bak`, missing `dest` | next run renames the newest `.bak` back to `dest` and validates it (Rev6-C3); corrupt restore -> recovery |

**Runtime-execution caveat (Rev6-C2):** the pytest acceptance evidence runs at implementation-gate time; the shipped container's runtime behavior (Docker `json-file` capture, Vector tailing, Loki retention) is verified separately by the homelab deployment (Portainer MCP for remote container verification - no direct SSH/socket access).

## 9. Migration notes (existing checkouts)

- First run after deploy upgrades each checkout in place (update path): the fetch-based update scrubs nothing else, but the **one-shot origin-URL hygiene** (D5) - if the stored origin URL contains the current token's secret portion, rewrite it to the clean `repo_url` (exact match on token presence, no URL parsing beyond substring detection). This scrubs legacy at-rest tokens in-place on first run (AC5.1) without a migration script. **Placement (Rev7-C1):** the hygiene runs **before the fetch** and is the single verified-safe `dest` modification permitted on a pre-fetch failure (AC4.6); a hygiene failure is its own terminal stage (`stage=hygiene`).
- The recovery path (corrupt checkout) carries `.venv/`/`node_modules/` forward via hardlinks, so jobs keep their environments across a recovery (AC4.4).

## 10. Risks and open items

| Risk | Mitigation |
| --- | --- |
| Hardlink carry fails (cross-filesystem / unsupported) | Cache-equivalent move fallback; failure surfaces as a scrubbed sync error, never silent env loss |
| `os.rename` not atomic across filesystems | Cutover renames are always within `REPOS_DIR` (same filesystem by construction) |
| `_head_commit` races with the entrypoint | Bound the 10 s timeout; `commit: null` + warning (AC3.5) if unresolvable |
| Vector/Loki down during a failure | Logs buffer on host disk (Vector disk queue); job outcomes remain authoritative in `status.json` (`success: False`) regardless of shipping lag (Rev6-C2) |
| Origin-URL hygiene on pre-fetch failure modifies `.git/config` | The **single verified-safe exception** (Rev7-C1, AC4.6): a one-line config write that every successful run performs anyway, strictly security-improving, incapable of corrupting git state; asserted separately by T7's exception-aware comparison |
