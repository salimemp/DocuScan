# DocuScan — follow-up security status

15 November 2026. This document supersedes the open-item list in the first repair package. The patch is cumulative against GitHub commit `beb42a00c84d7acc31e6c0b04c00a9fd55f6e9a7`.

## What changed

| Finding | Code delivered | Live status |
|---|---|---|
| Credentials | JWT key IDs, separate active/verification keys, revoked-key rejection, forced reauthentication for old no-kid tokens, redacted environment audit, exclusive JWT staging file with POSIX/Windows access restrictions | No provider credential has been created, deployed or revoked in this session |
| Legacy ownership | Inventory, approved-manifest fingerprint, evidence/reviewer requirements, existing-user validation, full-record compare-and-swap, audit trail, legacy ID/date normalization, private storage rekeying, reference-checked legacy object purge | No live database was accessed; no record was assigned to an owner |
| Native tokens | Expo SDK 54-compatible SecureStore 15.0.8; secure migration from AsyncStorage; no plaintext fallback when the vault fails; secure credential deletion | Mocked failure/success tests pass; native rebuild and device tests still required |
| Web sessions | In-memory bearer tokens; HttpOnly refresh cookie; one-time refresh; trusted-origin checks; token purpose separation; completed 2FA UI | Browser integration and cross-domain cookie tests still required |
| External images | Read actual managed object bytes, validate bucket/owner prefix, embed image bytes inside the AES-GCM document envelope, atomically replace source document, durable plaintext cleanup, refuse unowned/public/unmanaged/shared objects, completion status | No live object was encrypted or deleted; private bucket policy must be confirmed by its operator |
| Sharing | Authenticated, email-verified, seven-day read grants; no write/delete rights; owner revocation; sender identity from session | Provider email/deep-link integration still needs staging tests |
| PDF fidelity | Unicode Noto fonts, Arabic/Indic shaping, no 100-line truncation, explicit errors for unsupported glyphs/oversized synchronous output | Docker/CI font installation configured; no visual page verification was possible locally |
| Quotas and limits | Atomic daily scan reservation; batch counts documents; failed requests refund; bounded image bytes/pixels/frames and search pagination | Shared database/load tests still required; full commercial storage/feature entitlement accounting remains a release follow-up |
| Billing | Purchases disabled by default and unavailable in the UI; native purchases disabled; billing disabled does not prevent app startup | Stripe is unavailable, as requested; no paid-plan release is claimed |
| Secret scanning | Removed whole-path exceptions for docs/tests/example env files and disabled raw scan-artifact upload | Historical scan and coordinated history cleanup still need repository/CI access |

## Verified locally

- All available backend Python files compile.
- **42 backend policy/failure-path tests pass**: 18 original security regressions and 24 rotation/migration/external-image/sharing tests.
- **7 TypeScript storage/session tests pass** using the actual compiled storage modules with mocked OS/storage dependencies.
- TypeScript-only changed service files parse with Node's TypeScript transform.
- The cumulative Git patch is checked against original GitHub blob fingerprints, applied to a clean verification copy, and compared byte-for-byte with delivered files.

These are isolated tests. They do not prove real MongoDB/provider behavior, a complete frontend build, native keystore integration, PDF visual fidelity or production readiness. The local environment has no installed application dependencies, running MongoDB or connected provider administration. GitHub previously rejected branch creation with HTTP 403; no repository commit or deployment has been made.

## Running the migration safely

Use a staging database clone first. Set explicit `MONGO_URL` and `DB_NAME`; production no longer silently chooses a default database. Back up and verify restore before changing production records.

From the backend directory:

1. `python -m admin.migrate_ownership --inventory ownership-inventory.json`
2. An authorized reviewer fills each mapping with the actual owner and independently checked evidence. Supported evidence categories are ingestion audit, signed backup and verified support case. A caller knowing a UUID is not evidence. The tool checks the approved manifest's integrity; it does not independently authenticate a human's evidence reference.
3. `python -m admin.migrate_ownership --manifest approved-ownership.json` performs validation without assigning ownership. Add `--rekey-images` to validate approved object fingerprints and the private storage configuration.
4. Put the actual deployment in maintenance mode. Set `MAINTENANCE_MODE=true` for the migration process as well. Apply with `--apply --approved-manifest-sha256 <reviewed-digest>` and, when relevant, `--rekey-images`.
5. After reviewing results, `--apply --purge-legacy --approved-manifest-sha256 <reviewed-digest>` deletes only source objects no longer referenced in the known application collections. Referenced/shared sources are retained and reported. This does not erase immutable backups, object versions retained by provider policy, cached public copies or third-party exports.
6. Verify cross-user isolation, counts, image reads and restore behavior before leaving maintenance mode.

Do not include inventory/approval files, live database exports or real credentials in source control. A migration cannot be completed without the actual database and verified ownership evidence; no assignments have been guessed here.

## Completing live credential rotation

1. `python -m admin.rotate_credentials audit-env` prints only presence and fingerprints. It is not proof of rotation or revocation.
2. For JWT signing, use `python -m admin.rotate_credentials stage-jwt --output <private-file-outside-repository>`. Import the staged values into the deployment secret manager; never upload that secret file with the patch. The command stages a new key and excludes/revokes configured old key IDs; it does not deploy it.
3. Authorized provider administration must create replacement Gemini, Resend, Turnstile, object-storage and any affected deployment credentials. Deploy replacement references, test required operations, then revoke the old provider credentials and verify rejection. Do not substitute a source-code edit for provider revocation.
4. Stripe remains disabled. If an existing account has an actual Stripe customer, account deletion retains its durable pending job until billing cancellation can be confirmed; it does not pretend recurring charges were stopped.
5. Run redacted full-history secret scanning, then coordinate history scrubbing and fresh clones. Rewriting shared Git history is a separate repository operation with contributor impact.

Provider administration, production secret-manager access and repository write access are still needed for these live steps. No replacement secrets are included in this package.

## External-image behavior

External images must have canonical server-managed descriptors in the configured bucket under `owners/<owner_id>/`. Arbitrary URLs, foreign buckets and foreign owner prefixes are never fetched. Legacy objects must be rekeyed using verified migration evidence. Public storage URLs are rejected in production; `STORAGE_PRIVATE_CONFIRMED=true` is an operator assertion, not an automated cloud-policy inspection.

The selected document's managed images are copied into its encrypted MongoDB envelope. External image bytes are limited to 6 MiB combined and the materialized document envelope to 8 MiB, keeping base64 ciphertext below MongoDB's single-document limit. Larger documents return a clear error before mutation. A durable cleanup record tracks original object deletion. Cleanup failure leaves the document unavailable and reports `cleanup_pending`; a restart-safe worker retries it. Completion is only reported after cleanup succeeds. Other records referencing the same source object cause refusal until they have separate owned objects.

This is server-side password-based encryption at rest, not end-to-end encryption or hardware enclave isolation. The UI uses accurate encrypted-document labels. Existing CDN/public cache copies and provider-retained versions require their own operational cleanup.

## Release work that remains

- Complete actual provider revocation, approved live data migration and deployment; none happened here.
- Run the full dependency install, TypeScript/build checks, actual MongoDB concurrency/failure tests, browser cookie/2FA/deletion tests, native iOS/Android vault tests and PDF visual checks.
- Validate complete commercial storage/feature quotas and billing lifecycle before enabling paid plans. Native store payment integration remains disabled.
- Third-party cloud OAuth remains unavailable rather than using fake connection URLs. Enabling it is separate product integration work, not a completed capability in this patch.
- Confirm retained collections/providers, backup/version/CDN policies and deletion wording against the actual deployment. This package cannot certify erasure outside active application storage.
