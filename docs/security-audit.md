# Security audit for public hosting

Method: the evidence-first approach from gstack's `/cso` (application model, attack-surface census,
supported findings only, each with an attacker scenario, a reproduction, a fix and a regression test).
Every finding below was reproduced before it was fixed; the tests in `tests/test_core.py` keep it fixed.

## Application model

| | |
|---|---|
| Actors | anonymous web users; authors of the public repos users point the app at |
| Assets | the host's files and environment (including any server API key), disk, CPU, a user's Anthropic key, other users' questions |
| Entry points | `POST /api/index/stream` (clones a URL), `POST /api/ask/stream` (runs an LLM agent), `GET .../source`, `.../graph`, static files |
| Key invariant | **content of a cloned repo is untrusted data**; it must never choose what the server reads or does |

## Findings

| ID | Severity | Finding | Fix | Test |
|---|---|---|---|---|
| F1 | Critical | A repo containing a symlink (`notes.txt -> /proc/self/environ`, `x.py -> /app/server.py`) made `grep_repo` and the chunker read files outside the clone and hand them to the model and the UI | clone with `core.symlinks=false`, delete leftover links, never follow links in chunker / grep / source viewer | `test_symlinks_are_never_followed`, `test_source_endpoint_refuses_symlinks` |
| F2 | High | Reusing an index for the same repo URL shared one session, so one visitor's questions and answers became another visitor's chat context | repo data is shared, **sessions are private** (random 128-bit id, own history) | `test_each_session_has_private_history` |
| F3 | High | A server-side API key on a public URL lets anyone spend the owner's money | bring-your-own-key per request (never stored or logged); optional server key only with `ALLOW_SERVER_KEY=1` and a per-IP daily cap | `test_asking_requires_a_key`, `test_malformed_key_rejected`, `test_server_key_has_daily_cap` |
| F4 | Medium | `X-Forwarded-For` was trusted, so rate limits were bypassable; CORS was `*`; no CSP or other headers; `/docs` exposed | last-hop XFF only when `TRUST_PROXY=1`; CORS off unless `CORS_ORIGINS`; CSP, nosniff, frame-deny, no-store; API explorer disabled; per-IP concurrency cap | `test_xff_ignored_unless_proxy_trusted`, `test_rate_limit_kicks_in`, `test_security_headers_and_no_open_cors` |
| F5 | Medium | Clone-then-check let a huge repo fill the disk; an agent-supplied regex like `(a+)+$` could hang a worker | GitHub size pre-check before cloning, size cap, chunk and file caps, TTL cleanup of repos and sessions; regex length and nested-quantifier guard, time budget | `test_grep_rejects_redos_patterns` |
| F6 | Medium | Prompt injection: a repo's code or comments can try to steer the agent | system prompt marks tool output as untrusted data; with F1 fixed the worst case is a wrong answer, not file disclosure; answers are sanitised with DOMPurify before rendering | manual |

## Accepted risks and notes

- A user's key travels to the hosting server (over TLS) on each question. It is not persisted or logged,
  but a user who does not trust the host should self-host (one command) or use a key with a spend limit.
- Rate limiting is in-memory, per instance. That is correct for a single free-tier instance; use a shared
  store before scaling out.
- Only public GitHub repos are indexed. Private repos are not supported on purpose.
- History hygiene: this repo once had a committed `.env`. Rotate any key that was ever in it; removing the
  file from `HEAD` does not remove it from history.
