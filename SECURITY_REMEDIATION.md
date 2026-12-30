# Security and privacy remediation — 15 November 2026

**Historical first-package notes. The current implementation and remaining live work are documented in [SECURITY_STATUS.md](SECURITY_STATUS.md).**

This branch repairs the highest-risk access boundaries and adds verified deletion. It is a review candidate, not evidence of a successful production deployment.

## Implemented

- Authentication now accepts only access tokens at protected endpoints. Pending 2FA tokens expire after ten minutes; refresh tokens are single-use and session revocation is checked. Production requires a stable JWT secret.
- Document, contact, signature and security operations use a fail-closed owner-scoped database boundary. Legacy records without `owner_id` are quarantined. Creates stamp the authenticated owner; queries cannot override it. Stats are also authenticated/scoped.
- Document deletion requires the owner to request an eight-digit email code, then submit that code and `DELETE`. Codes are scoped to the account, operation and document, expire after ten minutes, and allow five attempts. The API never accepts a client-selected owner.
- `/delete-data` and `/delete-account` provide document-only or account deletion, with profile/history/detail links. The UI tracks completion instead of treating a queued deletion as complete.
- Deletion jobs survive process restarts and retry storage/billing failures. Known server-owned storage descriptors are deleted before the document record. Bulk deletion blocks new document work. Account deletion removes identity, owned documents/contacts/signatures, auth records and application billing records; provider billing is cancelled first. A private receipt allows status polling after identity deletion. Completed receipts expire after seven days.
- JWT, billing and document storage now use the shared database instead of creating clients with inconsistent database-name defaults.
- The AI stub is replaced by a Gemini REST adapter with explicit model configuration, bounded retries/timeouts and structured JSON handling. Provider errors retain intentional HTTP status.
- Hosted Stripe Checkout replaces the payment alert. Entitlements come from active/trialing subscription records, not an incomplete checkout. Webhooks claim event IDs before side effects and reconcile current provider state. Daily scan and export restrictions are enforced server-side.
- New inline-document encryption protects all stored content fields and records its KDF work factor. Existing work factors remain readable. Documents with external image objects are refused until an encrypted-storage migration is implemented; encrypting only their URL would not protect the image.
- HTML/SVG output escapes document content. Spreadsheet formula/URL interpretation is disabled. EPUB bytes are no longer advertised as MOBI.
- Offline caches use account namespaces; logout clears the current cache and in-memory unlock passwords. Offline creates use owner-bound idempotent IDs and reconcile server IDs. Saved-document deletion requires an online ownership confirmation.
- API requests get an authenticated first-party transport. CORS is origin-scoped; cookie mutations require a trusted origin. Request bodies and scan counts are bounded. Rate limiting uses shared MongoDB counters; proxy headers are trusted only when explicitly configured. Some expensive work is offloaded from the event loop.
- CI no longer swallows pytest failures or silently regenerates the lockfile. Auth scanning is restored. The MongoDB replica-set smoke container uses supported workflow steps. Historical live tests no longer contact an external preview by default.

## Verification performed locally

- All available backend Python files compile.
- 18 isolated regression tests pass: token purpose/expiry, owner stamping/query constraints, anonymous rejection, ownership mutation rejection, aggregate isolation, deletion challenge binding/replay and export escaping.
- These tests execute production definitions with fake persistence. They do not establish real MongoDB transactions, provider behavior, native builds, full frontend typing or live end-to-end correctness.

The local environment cannot clone/install from GitHub/npm/PyPI through its shell and has no configured MongoDB/Stripe/Gemini/Resend test services. Full integration and UI verification must run in CI/staging before merge. CI results are authoritative; do not interpret the isolated tests as release approval.

## Configuration required before staging

Set `MONGO_URL`, the intended existing `DB_NAME`, a stable random `JWT_SECRET` of at least 32 characters, `APP_URL`, and comma-separated `ALLOWED_ORIGINS`. Use `APP_ENV=development` only for local/test environments. Configure `RESEND_API_KEY` and a verified `EMAIL_FROM` sender before deletion can be requested; missing email configuration fails closed.

AI requires `GEMINI_API_KEY` and an explicitly selected `GEMINI_MODEL`. Configure real Stripe prices, secret key and webhook signing secret in the staging provider account; test Checkout and webhook recovery. Set `TRUST_PROXY_HEADERS=true` only behind a trusted proxy that overwrites those headers. Otherwise clients can spoof addresses.

## Still requires work or external verification

1. Rotate historically exposed credentials at their providers, verify revocation, then coordinate Git history cleanup. This branch neither accesses those provider consoles nor rewrites history.
2. Perform an evidence-based ownership migration for old documents and old storage keys. Never infer ownership from a caller knowing a UUID or from their current session. Legacy storage keys without an owner prefix block deletion instead of risking deletion of somebody else's objects.
3. Migrate external image objects to encrypted storage before enabling encryption for those records. Inline encryption is server-side at rest, not end-to-end or hardware-enclave protection. Backup/export/recipient copies are outside active-record deletion.
4. Replace native AsyncStorage token persistence with a supported secure-store integration and validate web session handling. Account-scoped offline caches reduce cross-account exposure but need concurrency/retry/device QA, including account switching while a sync is in flight.
5. Implement real recipient grants and cloud-provider OAuth. Existing emailed document links do not grant cross-account access. The owner boundary intentionally denies recipients without explicit grants. Cloud connect returns an unavailable status instead of an example OAuth URL.
6. Finish native store-compliant subscription integration before shipping native paid plans; hosted Checkout is the web purchase path. Configure and test recovery after checkout expiry and plan changes. Validate concurrent/out-of-order billing updates and quotas, including batch scan accounting and storage allowances.
7. Complete Unicode/script-aware PDF rendering and actual page-fidelity checks. Full frontend type/build checks and real capture-to-export/deletion scenarios remain required.
8. Test deletion against every real retained collection/provider and large datasets. Review backup, tax/provider record retention, logging and data-subject wording against the actual deployment policy. This change does not assert deletion of immutable backups or copies already shared outside the application.

## API flow

1. Authenticate with an access token.
2. `POST /api/privacy/deletion-challenge` with `scope` (`document`, `documents`, `account`) and a `document_id` only for a single document.
3. Enter the account email code and type `DELETE`.
4. Single document: `DELETE /api/documents/{id}` with matching scope/ID, `code`, and `confirmation: "DELETE"`. Bulk/account: `POST /api/privacy/delete-data` with the same confirmation body.
5. Store the returned job ID and receipt temporarily. Poll `/api/privacy/deletions/{job_id}` with `X-Deletion-Receipt`. Only `completed` indicates completion; `retry` means work remains pending.

No production records are deleted simply by installing this branch. Only a subsequently authenticated and confirmed user request schedules deletion.
