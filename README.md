# Gatewise

Gatewise is an LLM gateway designed for **Kolpona Pay**, a fictional Bangladeshi fintech created for this project. All company details, customer scenarios, and test data in this repository are made up.

> **Status: In development.** The gateway service itself is not built yet. Currently, this repository contains the specification, architecture, project rules, synthetic data generator, draft evaluation dataset builder, and initial Python environment configuration. All gateway features below are **planned**.

## Problem

Internal teams integrating LLMs independently create four issues:

1. **No cost visibility or budgets:** Each team uses separate provider accounts, spending is untracked, and invoices arrive in USD rather than BDT.
2. **Personal data leaks:** Staff paste mobile numbers, National IDs (NIDs), and emails into prompts in English, Bangla, and Banglish, sending them to external providers.
3. **Single-provider fragility:** Features break whenever a single upstream provider fails or times out.
4. **Repeated spend:** Identical or near-identical questions are sent to models repeatedly without safe reuse.

## Planned Features

Gatewise is planned in three stages (see [docs/rules.md](docs/rules.md) and [docs/architecture.md](docs/architecture.md)):

- **Access, limits, and BDT budgets (Stage 1):** Per-app hashed, revocable API keys tied to teams; rate, request-size, and max-output-token limits; duplicate-request protection; and atomic pre-request budget reservations settled in BDT on a Dhaka-time schedule.
- **PII masking and secret rejection (Stage 1):** Mask mobile numbers, NIDs (10, 13, and 17 digits), and emails across prompts, system messages, and history in English, Bangla, and Banglish (including Bangla digits) using per-request random-tag placeholders, restored only on valid replies. Requests containing card numbers, labelled PINs/OTPs/passwords, images, files, or tool calls are rejected. *(Known scope limit: names, addresses, account numbers, and bare 10-digit NIDs without context are not masked yet.)*
- **Fail-closed safety and logging (Stage 1):** Non-streaming replies validated before returning; safe error responses without echoing keys or prompts; request and provider-attempt metadata logged without prompt or reply text.
- **Prompt-injection checks (Stage 2):** Pattern-based checks on user input and document text in English, Bangla, and Banglish to block clear attacks and flag uncertain ones.
- **Opt-in semantic cache (Stage 2):** Team- and app-isolated Qdrant cache that skips requests with masked values, requires exact matches on context/numbers/dates/negations, and fails open to the provider if the cache is unavailable.
- **Routing and failover (Stage 2):** Explicit model names or `auto` routing between cheap and strong models (defaulting to strong when unsure), with automatic failover across each team's approved providers.
- **Operations and observability (Stage 3):** Circuit breakers, multi-instance deployment with shared state, manual cache clearing, role-based Grafana dashboards, alerts, audit logs, and k6 load testing.

## Planned Request Flow

Every request is designed to follow one strict order so unsafe or over-budget requests never reach an upstream provider:

```text
Request
  -> 1. App key check
  -> 2. Request ID check
  -> 3. Rate, size, and format limits
  -> 4. Secret rejection and PII masking
  -> 5. Atomic budget reservation
  -> 6. Prompt-injection check (Stage 2)
  -> 7. Semantic cache lookup, if opted in and unmasked (Stage 2)
        |-- Cache hit  -> Cost settlement -> Log -> Response
        '-- Cache miss -> 8. Model routing (Stage 2)
                       -> 9. Provider call (with approved failover)
                       -> 10. Reply checks (and mask any new PII)
                       -> 11. Cache save, if allowed (Stage 2)
                       -> 12. Placeholder restore
                       -> 13. Cost settlement -> Log -> Response

Any failure at steps 1-5, 6, 9, or 10 rejects the request with a documented error code.
Exits after step 5 still settle billed cost and write a log entry.
```

## Repository Structure

- [docs/client-brief.md](docs/client-brief.md) — fictional company context and problem statement
- [docs/rules.md](docs/rules.md) — project rules and safety invariants
- [docs/architecture.md](docs/architecture.md) — API contract, masking design, budget flow, and schema plan
- [docs/guides/backend-setup.md](docs/guides/backend-setup.md) — future backend setup and daily commands once the app is scaffolded
- [backend/](backend/) — Python project configuration (`backend/pyproject.toml`, `backend/uv.lock`, `backend/.python-version`), environment template (`backend/.env.example`), and `backend/evals/golden_v0_build.py`
- [data/](data/) — synthetic request generator (`data/generate.py`, `data/README.md`)
- [dashboard/](dashboard/) — Grafana provisioning directory and `dashboard/.env.example` (planned for Stage 3)
- [docker-compose.yml](docker-compose.yml) — container definitions for PostgreSQL, Redis, Qdrant, and Grafana

## Running What Works Today

Requires Python 3.12+ and [`uv`](https://docs.astral.sh/uv/). All commands below run from `backend/` using the `uv`-managed environment:

```bash
cd backend
uv sync
uv run python --version
uv run python ../data/generate.py
uv run python evals/golden_v0_build.py
```

- `uv sync` creates the virtual environment using the pinned Python version (`backend/.python-version`).
- `data/generate.py` generates synthetic Bangla, English, and Banglish requests with labelled fake PII and look-alikes.
- `backend/evals/golden_v0_build.py` validates rule IDs against `docs/rules.md` and builds the draft evaluation dataset.

## License

This project is licensed under the MIT License — see [LICENSE](LICENSE).
