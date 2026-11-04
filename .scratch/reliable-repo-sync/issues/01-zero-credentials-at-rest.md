# 01 — Zero-Credentials-at-Rest & Scrub-Before-Truncate

**What to build:** Ensure credentials are never persisted in the repository's `.git/config` at rest, and that secret tokens in command output are always scrubbed before length truncation.

**Blocked by:** None — can start immediately

**Status:** ready-for-agent

- [x] Authenticated git operations use transient command-line arguments (`-c http.extraHeader`) rather than token-embedded URLs
- [x] Git `origin` remote is always configured with the clean unauthenticated repository URL
- [x] Existing repositories carrying tokens in `.git/config` have their origin URL rewritten to the clean URL on sync
- [x] Subprocess stderr scrubbing runs `scrub_credentials` before length truncation across all error and logging sites
- [x] SSH remotes (without token) continue to pass unmodified without extra header configuration
