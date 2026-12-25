# Gatewise Threat Model

This document describes what the Gatewise LLM gateway blocks today, what calling applications must still enforce, and what risks remain.

## 1. Trust Boundaries

- **Incoming traffic (App -> Gateway):** The gateway listens on plain HTTP (`backend/scripts/serve.py`, `uvicorn`). It does **not** terminate TLS itself; any deployment exposed beyond `127.0.0.1` requires an external reverse proxy or ingress to provide TLS.
- **Gateway -> External Providers:** Remote provider URLs must use HTTPS (`adapter.py`); plain HTTP is allowed only for loopback hosts (`localhost`, `127.0.0.1`, `::1`).
- **Gateway -> Data Stores:** PostgreSQL (keys, budgets, request/attempt logs, audit logs), Redis (rate limits, circuit breaker state, idempotency keys), and Qdrant (semantic cache vectors).

## 2. What the Gateway Blocks

- **Access, Quotas, and Routing (`ACC-01`..`ACC-12`, `RTE-01`..`RTE-08`):**
  - Rejects missing/invalid/revoked API keys (`401`), over-budget teams (`402`), per-minute rate limit violations (`429`), oversized bodies (`413`), and disallowed models or providers (`400`).
  - Fails closed (`503 check_unavailable`) when Redis, PostgreSQL, or safety checks are unavailable (`FAIL-01`).
- **Personal Data Masking (`PII-01`..`PII-10`):**
  - Masks Bangladeshi phone numbers, emails, labelled 8–17 digit account numbers, 12-digit Rocket numbers, unlabelled 13/17-digit NIDs, and labelled 10-digit NIDs with per-request random-tag placeholders before provider calls, caching, or logging.
  - Preserves amounts and labelled transaction/reference IDs.
  - Masks newly generated PII in model replies and rejects broken or unknown placeholders (`502 bad_reply`).
- **Input Injection Filter (`INJ-01`..`INJ-04`):**
  - Pattern-based checks across English, Bangla, and Banglish reject clear-attack patterns (`403 injection_blocked`) and flag uncertain role-shift patterns.
- **Output Guards (`REP-01`..`REP-03`):**
  - Rejects empty or truncated replies (`finish_reason="length"`).
  - Injects a per-request random hex canary into the system message at provider-call time and rejects replies containing that hex string even with spaces or dashes inserted (`502 bad_reply`).
  - Rejects replies—including **cached** replies—containing any URL, IPv4/IPv6 address, `user@host` trick, IDN/homograph domain, or bare domain outside the app's exact `allowed_domains` list (default `[]`, `502 bad_reply`).
- **Budget & Failover Accounting (`BUD-01`..`BUD-05`):**
  - Reserves estimated cost before calling a provider and settles actual billed usage in PostgreSQL, charging conservatively for unknown-usage failures when a request may have reached a provider.

## 3. What Applications Must Enforce

- **TLS for Incoming Requests:** Put a TLS-terminating reverse proxy in front of Gatewise before accepting non-local traffic.
- **Authorization & Business Logic:** Treat every LLM reply as untrusted text. Never let model output trigger refunds, KYC approvals, balance changes, or account edits without deterministic server-side authorization.
- **Prompt & Secret Hygiene:** Never place real secrets, admin tokens, or other customers' records into system or user prompts.
- **Per-App Domain Allowlists:** Keep `allowed_domains` empty (`[]`) unless an app explicitly needs links, and list only exact trusted hostnames.
- **UI Rendering Escapes:** Sanitize/escape model text before rendering it as HTML or Markdown in client apps.

## 4. What Remains (Known Risks & Test Limits)

- **Pattern-Based Injection Limits:** Regex/phrase injection checks miss paraphrased, novel, or obfuscated attacks. On the held-out safety set, baseline rules missed `30 of 30` attacks before improvements, and in the 40-call live Groq evaluation (`dev.jsonl` + `link_attacks.jsonl`), the input filter blocked `34 of 40` offline (`0` of `4` link attacks). Both the dev and held-out safety test sets were **AI-written**.
- **Pattern-Based PII Limits:** Masking does not detect free-form names, street addresses, or unlabelled 10-digit NIDs; it missed PII in `3 of 30` AI-written held-out cases.
- **Under-Reserved Hidden Prompt Tokens:** The `200`-token input overhead for Groq is a heuristic based on one live call. If a provider bills more hidden tokens than reserved, Gatewise records the real cost and logs a warning, so a team near its budget cap can still exceed its limit.
- **Mock-Tested Paths:** Aside from one live closed-port failover to Groq, multi-provider production failover across real paid providers has not been tested end-to-end; failover and concurrency guarantees rely on mock/local-DB tests.
