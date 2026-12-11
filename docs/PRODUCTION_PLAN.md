# Veyra Production Engineering Plan

This document maps every production-readiness gap in Veyra v0.2 (as documented in `docs/ARCHITECTURE_V2.md`, `docs/SECURITY_REVIEW.md`, `docs/WORKFLOWS.md`, `docs/CALCULATION_ENGINE.md`, and `docs/DEPLOY_HEROKU.md`) to its risk, planned fix, verification criteria, and infrastructure cost impact.

## Non-Negotiables

- **Calculation invariance**: `backend/veyra_engine` results never change. The synthetic Mesquite Crossing demo figures (recoverable `197,245.47`, allocated `95,000.01`, billed `93,775.00`) and all 120 existing backend tests remain green without weakening assertions.
- **Backward-compatible API**: Add new fields and endpoints under `/api/v1`; never rename or remove existing ones without a deprecation path.
- **Safe, reversible migrations**: Every schema change is an Alembic migration that passes `alembic upgrade head`, `alembic downgrade base`, `alembic upgrade head`, and `alembic check`, avoiding long locks and running backfills in batches.
- **Decimal money end to end**: No floats in financial paths.
- **Organization isolation**: Enforced on every query via `scoped` / `get_owned`, verified by tests.
- **No secrets in code, logs, error messages, or the repo**.
- **One PR per stage**, small reviewable commits, CI green before merge, and no stage starts before the previous stage is merged.

---

## Stage 1 — Identity and Access

| Gap | Risk | Planned Fix | Verification |
| --- | --- | --- | --- |
| No per-org RBAC (`SECURITY_REVIEW.md` #5); every user can approve rules, accept exceptions, and approve workflow gates | Single compromised or junior account can both upload/draft and self-approve financial rules and exceptions (SOX / audit control failure) | Add `role` (`owner`, `admin`, `preparer`, `reviewer`, `viewer`) on `users`. Enforce server-side `require_roles(...)` dependencies across every mutating endpoint. Track `created_by`/`updated_by` on `lease_rules` and enforce four-eyes (`preparer != approver`) on lease rule approval, exception acceptance, and workflow gate approval. | Full permission-matrix pytest covering all 5 roles against every mutating endpoint, plus four-eyes 403 tests for rules, exceptions, and workflow gates. |
| No user lifecycle management | Admins cannot onboard, change roles, or offboard users without direct DB access | Add org-scoped invitation flow (hashed single-use token, 7-day expiry), role change endpoint (last-owner & owner-escalation guards), deactivate/reactivate endpoints (immediate session revocation). Log every action to `audit_log`. | API tests for invite, accept, revoke, role change, deactivate/reactivate, last-owner protection, and `audit_log` assertions. |
| No password policy, password reset, or persistent lockout (`SECURITY_REVIEW.md` #4) | Weak passwords; locked-out users cannot self-recover; in-memory lockout clears on dyno restart | Enforce password policy (12–128 chars, ≥3 character classes, rejects email local-part/common passwords). Add signed single-use password reset tokens (`password_reset_tokens`, 30-min expiry, non-enumerating request endpoint). Persist `failed_login_attempts` and `locked_until` on `users`. | Tests for weak password rejection, reset token expiry/single-use/non-enumeration, and persistent DB lockout + admin unlock. |
| No MFA (`SECURITY_REVIEW.md` #4) | Credential stuffing or phishing compromises admin/owner accounts | Implement RFC 6238 TOTP (`auth/mfa/setup`, `verify`, `challenge`, `disable`, `recovery-codes/regenerate`) with 10 hashed single-use recovery codes and time-step replay protection. Require MFA for `owner` and `admin` (refuse disable; enforce enrollment gate when `VEYRA_ENFORCE_MFA_FOR_ADMINS=true`, default `true` in production). | Tests for TOTP enrollment, verification, login challenge, recovery code single-use, replay rejection, disable refusal for owner/admin, and unenrolled owner/admin enforcement. |
| No SSO / Google OIDC | Customers using Google Workspace must manage separate passwords | Add optional Google OIDC (`/auth/oidc/google/start`, `/callback`, `/auth/providers`) with signed CSRF `state`/`nonce`, ID token verification (`iss`, `aud`, `email_verified`), linking to existing active users by verified email and `google_sub`. Password login remains enabled. | Unit/API tests with mocked Google token exchange covering verified link, unverified email rejection, unknown user rejection, `sub` mismatch rejection, and password login continuity. |
| No individual session visibility or single-session revocation | Users cannot inspect or revoke a lost device without logging out everywhere | Add `user_sessions` table (`sid` embedded in signed cookie alongside `session_version`). Add `GET /auth/sessions`, `DELETE /auth/sessions/{sid}`, `POST /auth/sessions/revoke-all`. Keep `session_version` bump on logout and revoke-all. | Tests for listing active sessions, revoking a single session while others remain valid, and revoking all sessions. |
| No org-scoped API keys for integrations | Integrations must share human credentials or session cookies | Add `api_keys` table (prefix + SHA-256 hash at rest, allowed scopes, effective role, expiry, revocation). Secret shown once at creation. Support `Authorization: Bearer` / `X-API-Key` with scope enforcement and org isolation. | Tests for key creation (shown once, hashed in DB), auth via header, scope enforcement, org isolation, and revocation. |

**Cost impact (Stage 1):** $0 (uses existing Postgres and Python stdlib/installed dependencies).

---

## Stage 2 — Background Jobs and File Storage

| Gap | Risk | Planned Fix | Verification |
| --- | --- | --- | --- |
| Workflows, large imports, and reports run inside FastAPI web process (`WORKFLOWS.md` Limits) | Long CPU/memory jobs block web requests; dyno restarts strand `running` workflow runs | Introduce a Postgres-backed job queue (`SELECT ... FOR UPDATE SKIP LOCKED`) building on `workflow_runs` and a unified `background_jobs` table for imports and reports. Run a dedicated worker process (`python -m app.worker`). | Worker integration tests proving web enqueues without blocking and worker executes end to end. |
| No lease/heartbeat, sweeper, backoff, or dead-letter handling | Crashed worker leaves jobs permanently stuck; transient failures require manual intervention | Add `lease_expires_at`, `heartbeat_at`, `attempts`, `max_attempts`, `next_run_at`, `dead_lettered_at`, and `idempotency_key`. Worker renews lease periodically; sweeper reclaims expired leases with exponential backoff and moves exhausted jobs to `dead_letter`. | Tests simulating mid-run worker crash + sweeper recovery, duplicate enqueue idempotency, backoff scheduling, and dead-letter transition. |
| File bytes (`source_files`, `workflow_artifacts`) stored as `LargeBinary` in Postgres | Bloats database backups, memory, and I/O; exceeds Essential-0 storage quickly | Abstract `ObjectStore` (S3-compatible via `boto3` or signed HTTP, plus local/mock backend for dev/test). Store content-addressed objects (`sha256` keys) in private buckets; serve downloads via short-lived signed URLs. Batch-migrate existing rows, verify SHA-256, then drop byte columns in a follow-up migration. | Tests for upload/download via signed URLs, SHA-256 integrity verification, batch backfill script, and org isolation. |
| Single-process Heroku container | Cannot scale web and worker independently | Split `heroku.yml` / `Procfile` into `web` and `worker` process types. | Container build and local dual-process smoke test. |
| No retention policy or purge job (`SECURITY_REVIEW.md` #6) | Indefinite retention of customer financial files violates customer agreements | Add per-organization `retention_days` setting and scheduled worker purge job that deletes expired objects from storage and records every purge in `audit_log`. | Test creating expired files, running purge job, asserting object removal and `audit_log` entry. |

**Cost impact (Stage 2):** Separate Heroku worker dyno ($5–$7/mo Eco/Basic) + S3-compatible object storage (e.g., AWS S3 / Cloudflare R2, pennies per GB; confirm provider before provisioning).

---

## Stage 3 — Data Safety and Database

| Gap | Risk | Planned Fix | Verification |
| --- | --- | --- | --- |
| `audit_log` is only convention-append-only (`SECURITY_REVIEW.md` #7) | Application bug or compromised app role could alter or delete audit history | Add Postgres `BEFORE UPDATE OR DELETE` trigger raising exception on `audit_log`, plus dedicated DB role grants without `UPDATE`/`DELETE` on `audit_log`. | Test attempting `UPDATE` and `DELETE` on `audit_log` and asserting Postgres raises an error. |
| No tamper-evidence on `audit_log` | Direct superuser tampering would go undetected | Add `prev_hash` and `row_hash` (SHA-256 chain per org) populated on insert, plus `python -m app.cli verify-audit-log` verification command. | Tests verifying valid chain passes and simulated DB tampering is detected by the verify command. |
| Essential-0 Postgres lacks continuous protection / PITR (`DEPLOY_HEROKU.md`, `SECURITY_REVIEW.md` #3) | Up to 24h+ data loss on failure; no point-in-time recovery | Upgrade production Postgres to Standard-0+ (continuous protection, PITR, encryption at rest). Document and execute a restore drill in `docs/RUNBOOK.md`. | Completed restore drill log with RPO/RTO measurements. |
| Unverified query plans at scale | Full table scans on 2M+ GL rows cause timeouts | Generate synthetic scale dataset (50 properties, 5,000 tenants, 2M GL rows), run `EXPLAIN (ANALYZE, BUFFERS)` on all API queries, add missing composite/partial indexes via Alembic, and record before/after timings. | Committed benchmark table with `EXPLAIN` timings before and after index migration. |
| Unbounded list endpoints & untuned DB pool | Memory exhaustion and connection exhaustion under web + worker load | Configure SQLAlchemy pool sizing (`pool_size`, `max_overflow`, `pool_pre_ping`), Postgres `statement_timeout`, and cursor/page pagination on every unbounded list endpoint (backward-compatible defaults). | Pool/timeout config tests and pagination tests on all list routes. |
| Hard deletes on user-deletable entities | Accidental deletion loses traceability | Add `deleted_at` soft-delete with restore endpoint where deletion is allowed; hard deletes occur only via the Stage 2 retention job. | Tests for soft-delete exclusion from normal queries, restore, and retention hard-delete. |

**Cost impact (Stage 3):** Heroku Postgres Standard-0 is ~$50/month (requires user approval before provisioning).

---

## Stage 4 — Security Hardening

| Gap | Risk | Planned Fix | Verification |
| --- | --- | --- | --- |
| In-process rate limiter (`SECURITY_REVIEW.md` #2) | Bypassed across multiple web dynos and reset on restart | Move rate limiting to Postgres-backed sliding-window/token-bucket table (avoids Redis add-on cost). Enforce per-IP, per-user, and per-API-key limits with `Retry-After` and `X-RateLimit-*` headers. | Multi-process test (two app instances against same DB) verifying shared rate limit enforcement. |
| Missing edge/Next.js security headers (`SECURITY_REVIEW.md` #1) | Clickjacking, XSS, MIME sniffing, or downgrade attacks on frontend routes | Add `Strict-Transport-Security`, `Content-Security-Policy`, `frame-ancestors 'none'`, `Referrer-Policy`, and `Permissions-Policy` in `frontend/next.config.ts`. | Frontend/E2E tests asserting all security headers on HTML and `/api/*` responses. |
| Cookie CSRF relies solely on `SameSite=Lax` | Defense-in-depth gap for cookie-authenticated state changes | Add explicit CSRF protection (Origin/Referer check + double-submit token for cookie-auth mutations; API-key requests exempt). | API tests verifying cookie mutations without valid Origin/CSRF token are rejected with 403. |
| No malware scanning for uploads (`SECURITY_REVIEW.md` #8) | Malicious spreadsheets uploaded and later opened by accountants | Add async malware scanning hook in worker (ClamAV daemon or managed scanner) gating file status (`pending_scan` → `clean` / `quarantined`) before use. | Tests with EICAR test signature proving quarantine and blocked download/processing. |
| Non-blocking dependency audit & no secret scanner (`SECURITY_REVIEW.md` #10) | Vulnerable deps or leaked secrets can merge to `main` | Remove `continue-on-error: true` from `dependency-audit`, add `gitleaks` / `trufflehog` secret scan job in CI, and document vulnerability triage SLA in `docs/SECURITY_REVIEW.md`. | CI workflow verification; intentionally vulnerable/secret test fails CI. |
| No formal threat model (`SECURITY_REVIEW.md` #9) | Unmapped trust boundaries across upload parsing, formula AST, downloads, tenant isolation, and Next.js proxy | Write `docs/THREAT_MODEL.md` (STRIDE) covering all five surfaces and close remaining items 1–10 in `docs/SECURITY_REVIEW.md`. | Peer-reviewable threat model and updated security review checklist. |

**Cost impact (Stage 4):** $0 using Postgres rate limiting and OSS CI scanners (optional managed malware scanner only if approved).

---

## Stage 5 — Observability and Operations

| Gap | Risk | Planned Fix | Verification |
| --- | --- | --- | --- |
| No centralized error tracking | 5xx errors in web, worker, or frontend go unnoticed | Integrate Sentry SDK (optional via `SENTRY_DSN`) across FastAPI, worker, and Next.js with `request_id` correlation and PII/financial scrubbing (`before_send`). | Unit tests verifying PII/financial fields are scrubbed and `request_id` is attached. |
| No operational metrics | Blind to latency regressions, queue buildup, or DB pool saturation | Expose Prometheus-compatible `/metrics` (internal/auth-gated) tracking route latency/error rate, queue depth/age, job duration/failure rate, and SQLAlchemy pool stats. | Tests asserting metric increments on requests, jobs, and pool checkouts. |
| Single `/api/health` endpoint | Cannot distinguish liveness (restart) from readiness (stop routing) | Split into `/api/health/live` (process alive) and `/api/health/ready` (checks DB, object storage, and queue responsiveness), keeping `/api/health` backward-compatible. | Tests mocking DB/storage failure and asserting 503 on readiness while liveness stays 200. |
| Incomplete structured log context | Hard to trace cross-layer incidents | Propagate `request_id`, `org_id`, `user_id`, and `run_id` via `contextvars` into all JSON logs; add log filter stripping financial amounts and file bytes. | Log capture tests asserting context keys present and sensitive fields absent. |
| No alerting or operational runbook | Slow incident response and tribal knowledge | Define alert rules (error rate, p95 latency, queue age >5m, failed jobs, missed backups) and author `docs/RUNBOOK.md` (deploy, rollback, restore, secret rotation, stuck runs, customer export, incident response). | Runbook review and alert rule config validation. |

**Cost impact (Stage 5):** $0 on Sentry free tier / self-hosted Prometheus; paid Sentry or APM tier requires approval.

---

## Stage 6 — Environments, CI/CD, and Releases

| Gap | Risk | Planned Fix | Verification |
| --- | --- | --- | --- |
| Single Heroku app, no staging/prod separation | Untested releases hit production directly | Configure `development`, `staging`, and `production` environments with isolated DBs, buckets, and secrets via a Heroku pipeline (`app.json` + review apps with synthetic data); promote the exact staging slug to production. | Pipeline config and staging-to-production promotion dry run. |
| CI missing Docker build and blocking scans | Broken container builds discovered only at deploy time | Extend `.github/workflows/ci.yml` with Docker build validation, migration upgrade/downgrade/upgrade check, Playwright against production build, and blocking dependency + secret scans. | Green CI run on PR. |
| Demo seed can run in production | Demo account (`demo@veyra.local`) could exist in production | Guard `deploy/release.sh` so `demo_seed --release` only runs when `VEYRA_ENV != "production"`. | Test verifying release script skips demo seed when `VEYRA_ENV=production`. |
| No feature flags or release versioning | Cannot safely roll out risky features per customer or trace deployed versions | Add `org_feature_flags` table + helper; adopt SemVer with `CHANGELOG.md` and expose version at `/api/health`. | API tests for per-org flag evaluation and `/api/health` version assertion. |

**Cost impact (Stage 6):** Staging dyno + Essential-0 DB (~$10–$12/mo) — confirm before provisioning.

---

## Stage 7 — API as a Product

| Gap | Risk | Planned Fix | Verification |
| --- | --- | --- | --- |
| Hand-written TypeScript types in `frontend/lib/api.ts` | Frontend/backend contract drift | Export OpenAPI JSON from FastAPI in CI, generate typed TS client (`openapi-typescript` / `openapi-fetch`), and migrate `frontend/lib/api.ts` to generated types. | CI check ensuring generated client matches OpenAPI spec; frontend typecheck & tests pass. |
| No versioning/deprecation policy | Breaking changes surprise API integrators | Document URL versioning, additive evolution, `Deprecation`/`Sunset` headers, and error codes in `docs/API.md`. | Documentation review and consistent error-code audit across routers. |
| No outbound webhooks | External systems must poll for run completion, approvals, and exceptions | Add `webhook_endpoints` and `webhook_deliveries` tables; dispatch HMAC-SHA256 signed payloads via Stage 2 worker with exponential backoff and full delivery logs. | Tests for HMAC signature verification, retry on 5xx, delivery logging, and org isolation. |
| No bulk customer offboarding export | Manual DB dumps required when a customer offboards | Add async org bulk export endpoint producing a ZIP of CSV/JSON tables stored in private object storage with signed download URL. | Test verifying complete, org-isolated ZIP export with valid CSV/JSON contents. |

**Cost impact (Stage 7):** $0.

---

## Stage 8 — Performance and Scale Proof

| Gap | Risk | Planned Fix | Verification |
| --- | --- | --- | --- |
| No load testing at production scale | Unknown latency and stability under 50 concurrent reviewers + concurrent imports/workflows | Build k6/Locust suite targeting 50 concurrent reviewers + imports + 50,000-row workflow runs against the Stage 3 scale dataset. | Meet targets: read p95 <300 ms, write p95 <1 s, 50k-row workflow <15 s on worker, 0 errors. Commit scripts and results table in `docs/PERFORMANCE.md`. |

**Cost impact (Stage 8):** $0 (run against staging or ephemeral benchmark environment).
