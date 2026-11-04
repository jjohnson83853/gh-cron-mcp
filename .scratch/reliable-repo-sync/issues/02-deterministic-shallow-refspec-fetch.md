# 02 — Deterministic Shallow Refspec Fetch, Provenance & Cumulative Timeout

**What to build:** Ensure scheduled jobs always fetch and run the latest code from upstream branches by using explicit forced refspecs, recording commit provenance in logs and status, and bounding all git operations under a cumulative sync timeout.

**Blocked by:** 01 — Zero-Credentials-at-Rest & Scrub-Before-Truncate

**Status:** ready-for-review

- [x] Advancing upstream branch causes subsequent job runs to pull and execute the new remote tip commit
- [x] Shallow branch fetches use explicit forced refspecs (`+refs/heads/<ref>:refs/remotes/origin/<ref>`) updating the local tracking ref
- [x] Force-pushed upstream branches (non-fast-forward) successfully update the local checkout to the new tip
- [x] Tag refs resolve to a detached HEAD at the tag commit
- [x] 40-hex SHA refs resolve to a detached HEAD when the remote allows reachable SHA fetching; clean error on refusal
- [x] Switching job `ref` to a new branch correctly checks out the new branch's tip
- [x] Whole sync operation runs within a 300s cumulative budget, passing remaining time to each subprocess call
- [x] `_head_commit` timeout is bounded at 10s and does not fail the run on resolution error
- [x] Successful sync emits a structured `"repo synced"` event with `commit`, `sync_duration_s`, `method`, and `ref_kind`
- [x] Job status dictionary records the resolved `commit` on successful execution

**[AUTO-DECISION]:** Fresh branch checkouts retain the existing shallow `git clone --branch ... --depth 1` path; existing-checkout branch updates use the forced refspec, while fresh tag/SHA refs use init plus explicit fetch. This preserves the clone-then-fetch compatibility exercised by the existing suite; consequence: the first fresh branch population has no explicit refspec because no local tracking ref exists yet.
