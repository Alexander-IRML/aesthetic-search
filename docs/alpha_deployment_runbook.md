# Public-Alpha Deployment Runbook

Status: public resume-demo query plane deployed; scheduled corpus refresh remains an
operator-controlled workflow

This runbook starts where the local pipeline ends. PostgreSQL schema, cutover,
telemetry, Qdrant outbox support, private R2 delivery, and a scale-to-zero
Cloudflare Container query deployment now exist. Its purpose is to reproduce or
repair that environment without placing credentials in the repository.

## Accounts to Create

Create these accounts under one project email and enable multi-factor
authentication before creating resources.

| Required for first cloud canary | Account and resource |
| --- | --- |
| Yes | Cloudflare Workers Paid account and one private R2 bucket |
| Yes | Qdrant Cloud account and one free cluster |
| Yes | Neon account and one PostgreSQL project (live alpha: 18.6) |
| Optional | Hetzner or another VM for unattended scheduled intake |
| Optional | Modal or another GPU service after CPU latency warrants it |
| Recommended | Error/uptime service for edge health and alert routing |

Do not buy a paid Qdrant, Neon, or GPU plan yet. The free/usage tiers are enough
to run the canaries and collect sizing evidence. Set spend alerts immediately.

## Resource Names

Use stable names so runtime configuration, documentation, and deletion tooling
agree:

```text
Cloudflare Worker: artsearch-alpha-search
Cloudflare Container: artsearch-alpha-search-api
R2 accepted/artifact bucket: artsearch-artifacts-alpha
Qdrant cluster: artsearch-alpha
Qdrant physical collection: artworks_clip3_csd1_v2
Qdrant read alias: artworks_active
Neon project/database: artsearch-alpha / artsearch
Optional intake VM: artsearch-alpha-01
Optional GPU app: artsearch-inference-alpha
```

## Credentials and Runtime Variables

Create separate least-privilege credentials for each workload. Never reuse the
Cloudflare account token as an application object-store key.

| Variable | Source | Consumer |
| --- | --- | --- |
| `AWS_ACCESS_KEY_ID` | R2 S3 API token | Airflow and corpus publisher |
| `AWS_SECRET_ACCESS_KEY` | R2 S3 API token | Airflow and corpus publisher |
| `AWS_DEFAULT_REGION` | `auto` for R2 S3 clients | Airflow and corpus publisher |
| `ARTSEARCH_R2_ACCOUNT_ID` | Cloudflare account overview | Config rendering/operator tooling |
| `ARTSEARCH_R2_BUCKET` | Accepted-object/artifact bucket choice | Corpus publisher |
| `QDRANT_URL` | Qdrant cluster endpoint | Sync, evaluation, and query API |
| `QDRANT_API_KEY` | Qdrant database API key | Sync, evaluation, and query API |
| `DATABASE_URL` | Neon pooled connection string | API, telemetry, and outbox workers |
| `DATABASE_DIRECT_URL` | Neon direct connection string | Alembic and verified SQLite cutover |
| `ARTSEARCH_VISITOR_HASH_SECRET` | Stable random value of at least 32 bytes | HMAC-hashed public visitor counts |
| `MODAL_TOKEN_ID` | Modal token | Deployment/worker launcher |
| `MODAL_TOKEN_SECRET` | Modal token | Deployment/worker launcher |
| `ARTSEARCH_SESSION_SECRET` | Generated 32-byte secret | Future public API |

The application reads R2 through the standard AWS credential variables, Qdrant
through `QDRANT_URL` and `QDRANT_API_KEY`, and PostgreSQL through separate pooled
and direct URLs. Modal variables remain reserved for the inference deployment.

## Provider Setup Order

1. Enable Workers Paid and create the private `artsearch-artifacts-alpha` R2
   bucket.
2. Create one R2 S3 token restricted to that bucket for intake publication. The
   public query Container does not receive these credentials.
3. Create the Qdrant cluster, database API key, and copy its HTTPS endpoint.
4. Copy `configs/production.alpha-cloud.example.toml` to the ignored
   `configs/production.alpha-cloud.local.toml`, then replace the account ID and
   bucket placeholders.
5. Export credentials in the shell and run `artsearch-deploy preflight`.
6. Publish a tiny accepted-object canary, initialize Qdrant, sync a small corpus,
   and run ANN evaluation before provisioning the VM.
7. Create the Neon PostgreSQL project and record both connection strings in
   `deploy/alpha/.env`. Run Alembic and the verified cutover on a disposable
   branch before repeating them on the production branch.
8. Publish the approved PostgreSQL corpus to Qdrant, verify count parity and ANN
   recall, and move the stable alias only after evaluation succeeds.
9. Follow `deploy/cloudflare-search/README.md` to generate the visitor hash key,
   upload the four query-runtime secrets, build the pinned model image, and
   deploy the public search link.
10. Provision a private intake VM or GPU worker only after measured throughput,
    uptime, or latency justifies the additional provider.

## First Canary Commands

```bash
.venv/bin/artsearch-deploy configure-qdrant

cp configs/production.alpha-cloud.example.toml \
  configs/production.alpha-cloud.local.toml

export ARTSEARCH_R2_ACCOUNT_ID='replace-me'
export ARTSEARCH_R2_BUCKET='artsearch-artifacts-alpha'
export AWS_ACCESS_KEY_ID='replace-me'
export AWS_SECRET_ACCESS_KEY='replace-me'
export AWS_DEFAULT_REGION='auto'
export QDRANT_URL='https://replace-me.cloud.qdrant.io:6333'
export QDRANT_API_KEY='replace-me'
export DATABASE_URL='postgresql://pooled-runtime-url'
export DATABASE_DIRECT_URL='postgresql://direct-migration-url'

.venv/bin/artsearch-deploy preflight \
  --production-config configs/production.alpha-cloud.local.toml

.venv/bin/artsearch-data publish-corpus \
  --config configs/production.alpha-cloud.local.toml \
  --decisions data/filter/decisions.jsonl

.venv/bin/artsearch-qdrant init \
  --production-config configs/production.alpha-cloud.local.toml
.venv/bin/artsearch-qdrant sync \
  --production-config configs/production.alpha-cloud.local.toml
.venv/bin/artsearch-qdrant evaluate-ann \
  --production-config configs/production.alpha-cloud.local.toml \
  --sample-size 50 --top-k 20

.venv/bin/artsearch-postgres \
  --config configs/production.alpha-cloud.local.toml upgrade
.venv/bin/artsearch-postgres \
  --config configs/production.alpha-cloud.local.toml publish-sqlite \
  --sqlite data/artsearch.db
.venv/bin/artsearch-postgres \
  --config configs/production.alpha-cloud.local.toml drain-qdrant
```

The canary should use a tiny explicitly reviewed corpus. Never point the first
cloud test at the entire local store.

The PostgreSQL procedure, refusal guards, RLS model, and retention behavior are
documented in [postgresql_control_plane.md](postgresql_control_plane.md).

## Alpha Hardening Operations

The public application is at
`https://artsearch-alpha-search.aesthetic-search-alpha.workers.dev/search`.
There is no access-code requirement. These controls do not make a public URL private.

Apply migration `20261003_0005` before deploying the hardened query image and
Worker. It adds the serving exclusion view and changes telemetry retention to
30 days. Take a private database backup and verify restoration to a disposable
database before a production migration. Never restore over production to test it.
The live Neon server was verified as PostgreSQL 18.6 on 2026-10-03; the local
Compose baseline remains PostgreSQL 17. Use PostgreSQL 18 `pg_dump` for the live
database. Both a clean PostgreSQL 17 migration and a PostgreSQL 18 restore/migration
rehearsal were tested. Do not change a local PostgreSQL major version by simply
reusing its existing data volume with a newer image.

The release workflow now runs `scripts/smoke_alpha.py --search` after deployment:
it uploads one synthetic image, validates the active index, and fetches a returned
image. This deliberately wakes one encoder. Routine uptime checks use only
`/health/edge`; `.github/workflows/alpha-health.yml` checks twice per hour once
merged to the default branch. Enable GitHub Actions failure notifications. A
workflow in a local working tree is not an active monitor.

### Removal Requests

Public reports enter `discovery.removal_requests`. Review identity/source evidence
before approving an opt-out. A public artist-opt-out report initially identifies
the reported image; for an artist-wide opt-out, create a creator-scoped request
using the verified DID. Public text never directly issues deletion commands.

With the existing private environment loaded:

```bash
artsearch-postgres --config configs/production.cloudflare.toml removals
artsearch-discovery approve-removal --help
artsearch-postgres --config configs/production.cloudflare.toml drain-removals
```

`drain-removals` is read-only unless `--apply` is explicitly supplied. Supply the
actual R2 publisher configuration with `--object-config`; the cloud query config
deliberately has no R2 write credentials. Approval immediately blocks canonical
search results and media URLs. Cleanup then removes matching ArtSearch Qdrant
points, owned R2 objects, local raw/processed files and embeddings; failures retain
the outbox event for retry. Audit metadata and exclusion keys remain. Run cleanup
on the corpus-owning laptop, not the read-only query container. Old offline exports,
backups, review-only assets and alternate index snapshots require separate operator
cleanup; a cleanup event is not proof that every historical copy has disappeared.
Source deletions can be reported through this workflow; continuous upstream
deletion detection is not implemented.

### Inventory and Evidence

`artsearch-postgres --config configs/production.cloudflare.toml reconcile-corpus`
compares canonical eligibility, Qdrant IDs/model versions, index ledger and local
embedding coverage without changing them. Only explicitly listed
`--repair-artwork-id` values enqueue repair work. Compact PostgreSQL deployments
without vectors cannot enqueue vector upserts; use the corpus-owning publisher.
Never delete a collection just to fix a count mismatch.

ANN reports now carry collection, model-bundle, corpus fingerprint and timestamp.
The dashboard marks unmatched or more-than-30-day-old reports stale rather than
presenting them as current recall evidence. ANN neighbor recall is not the same
as human relevance recall; top-ten feedback alone cannot measure corpus-wide recall.

### Budget and Availability

No provider plan or instance count is increased by these changes. Set
`ARTSEARCH_SEARCH_ENABLED=false` and deploy to stop encoder/assistant starts while
keeping reporting and browsing available. Existing rate limits, sleeping containers
and bounded upload admission remain in effect; they are not a guaranteed dollar cap.

Provider spend alerts still require verification in the owner's Cloudflare/R2,
Neon and Qdrant billing dashboards. Configure notifications before widening access,
retain current free-tier restrictions, and do not enable automatic paid upgrades.
GitHub workflow notifications are the no-additional-service uptime option, not a
strict availability SLA. Release deployment also requires the protected `alpha`
secrets `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN`, and `DATABASE_DIRECT_URL`.

### Verified Hardening Rollout

Verified on 2026-10-04 UTC (2026-10-03 in the operator's local timezone):

- Worker version: `109d2248-f739-4c0e-8ea0-83e9e44ae8e5`.
- Container image digest:
  `sha256:e12fe58e07b2ed55583c2dc87a2c4314cffb350e8127d0f97e78b18f456c54be`.
  Cloudflare confirmed rollout completion to application version 6. Instance
  limits, CPU, memory and sleep policy were not increased.
- Neon revision `20261003_0005` is applied. A private pre-migration backup was
  restored successfully into an isolated PostgreSQL 18 database before migration.
- Read-only inventory reconciliation found 8,279 eligible canonical artworks and
  8,279 remote points, with no reported inventory differences.
- The post-rollout synthetic-image canary returned ten results from
  `artworks_clip3_csd1_v2` and fetched returned media successfully. One cold run
  took 30.4 seconds end to end, including media verification; API search work was
  5.7 seconds. This is not a load test or a p95 estimate.
- Validation: 361 Python tests passed, two optional tests skipped, eight Worker
  behavior tests passed, TypeScript and Ruff passed, and the report dialog was
  checked at desktop and mobile widths.
- The daily 30-day telemetry cleanup trigger is deployed. GitHub edge monitoring
  remains inactive until the workflow is pushed/enabled; provider spend alerts
  and protected release secrets still require account-side verification.

The local Compose dashboard was not rebuilt during this public rollout. Its
installed image can lag the working tree. The optional local API also currently
points at a local Qdrant without the required collection; that is separate from
the verified cloud query plane. Do not overwrite the local corpus to repair it.
The Worker runtime dependency audit is clean, but four high-severity development
tooling advisories remain in the existing Wrangler dependency tree; update and
retest that toolchain separately before treating the entire dependency audit as clean.

Docker Desktop and native monolithic pushes failed on the large model layer in
this session. A temporary `regctl` uploader using 8 MiB chunks over HTTP/1.1
completed the same image without rebuilding the corpus or changing provider
plans. The remote digest was checked before deployment. See the official
[registry chunk settings](https://regclient.org/cli/regctl/registry/set/) when
repeating this workaround; keep registry credentials out of shell arguments and
source control, and remove temporary credential files after use.

## Remaining Launch Gates

- The deployed services can be reconstructed from checked-in images and
  ignored/provider-managed secrets; repeat this check if an intake VM is added.
- No public port exposes Airflow, the review dashboard, PostgreSQL, or Qdrant.
- R2 rejects anonymous reads from private buckets. Query images remain transient
  request data and are not stored in the corpus or R2.
- PostgreSQL restore and Qdrant rebuild/alias rollback have been exercised.
- A burst test at the intended alpha concurrency reports p50/p95/p99 latency,
  bounded overload responses and zero silent ranking-recipe fallbacks. Current
  admission limits are not evidence of five-QPS capacity.
- Every result has attribution/source links and every eligible artwork can be
  removed across metadata, vectors, and derivatives.
- Public access, request/upload limits, consent, telemetry retention, and abuse
  reporting are visible and tested.
