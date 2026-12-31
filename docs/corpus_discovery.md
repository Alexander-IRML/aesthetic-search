# Corpus Discovery

ArtSearch corpus discovery is a bounded, provenance-preserving system for finding
independent Bluesky creators, sampling their media, and sending useful work through
the existing artwork intake pipeline. PostgreSQL is the canonical discovery control
plane. SQLite remains the worker-local corpus staging database, and Qdrant remains a
derived serving index.

The implementation follows one invariant:

> Discovery, evidence, creator qualification, artwork acceptance, and indexing are
> separate decisions.

A search result or social edge is a lead, not proof that an account is an artist. A
qualified creator does not make every attachment acceptable. Social similarity is
not presented as visual similarity.

## Implemented Flow

One bounded campaign performs the following work:

1. Query enabled discovery oracles: manual seeds, actor search, post search, Starter
   Pack search/list hydration, outbound follows, and suggested follows.
2. Hydrate each account to a stable DID and current profile.
3. Upsert one creator while retaining each independent source observation and graph
   edge as provenance.
4. Apply profile-label and text safety policy independently from art relevance.
5. Lease creator-media tasks from the PostgreSQL frontier with
   `FOR UPDATE SKIP LOCKED`.
6. Sample a small media cohort and run it through the existing Bluesky moderation,
   SigLIP gate, router, and SQLite corpus importer.
7. Deepen only creators that qualify from the initial sample.
8. Persist post/media identities, versioned model evidence, creator score components,
   state-transition events, and a coverage snapshot.
9. Queue bounded graph expansion for qualified creators.
10. On later runs, skip fresh creator scores, reconsider stale or model-version-changed
    scores, and recover due frontier tasks left by interrupted campaigns.

Accepted media follows the normal corpus path. It is downloaded at full size,
metadata-stripped, standardized, and upserted into local SQLite. The normal Airflow
jobs then create current CLIP subject and CSD style vectors, publish durable objects
and canonical metadata, and reconcile the derived serving index.

Rejected image bytes are not routed or retained. Their decision evidence remains so
thresholds can be audited and replayed.

## Storage Model

Alembic revision `20260909_0004` adds the `discovery` PostgreSQL schema:

- `campaigns`: versioned run configuration, budgets, outcomes, and state.
- `graph_entities`: heterogeneous creator, post, media, pack, list, feed, query, and
  source nodes.
- `creator_candidates`: current profile, safety state, score, and review projection.
- `sources` and `observations`: independent discovery provenance.
- `graph_edges` and `graph_edge_evidence`: idempotent relationships with multiple
  supporting observations.
- `posts` and `media`: canonical AT URI/post CID and stable post-position media
  identity; blob CID is retained as version evidence.
- `classification_evidence`: append-only, model/config-versioned work and creator
  scores.
- `creator_profiles`: latest creator-level score projection.
- `frontier_tasks`: leased, retryable, depth- and budget-bounded work.
- `pipeline_events`: append-only state transitions.
- `exclusions` and `removal_requests`: discovery/index policy and removal workflow.
- `coverage_snapshots`: creator state, safety, graph depth, popularity, source, and
  media-state distributions.

CDN URLs are retrieval conveniences. Creator DID, post AT URI/CID, candidate ID, and
blob CID provide stable identity and version information.

## Configuration

[`configs/discovery.default.toml`](../configs/discovery.default.toml) owns:

- enabled sources and query vocabulary;
- crawl concurrency, graph depth, and creator/media/task budgets;
- a hard AppView HTTP-attempt budget that counts retries;
- initial/deep media sample sizes;
- a shared per-creator expansion fan-out cap across all social discovery sources;
- the per-batch exploration fraction used to lease a small low-priority slice;
- lease duration and bounded exponential retry policy;
- qualification thresholds and resampling intervals;
- versioned creator-score weights and long-tail bias;
- profile moderation and retention policy.

The resolved configuration receives a deterministic SHA-256 hash. CLI and Airflow
budget overrides are revalidated and rehashed before a campaign starts.

Defaults are intentionally bounded to 200 creators, 5,000 candidate media objects,
500 frontier tasks, 1,000 AppView attempts, and depth two per scheduled run. A
high-follower account can contribute at most 25 unique child accounts across
outbound-follow and suggested-follow expansion. Repeated DIDs retain independent
edge provenance, but are counted in campaign duplicate metrics and are not sampled
twice while an equivalent task or fresh qualification is present.

## Setup And Run

Install the PostgreSQL and model extras, configure pooled/direct database URLs, and
apply the migration:

```bash
python -m pip install -e '.[filter,postgres]'
artsearch-postgres --config configs/production.alpha-cloud.local.toml upgrade
artsearch-postgres --config configs/production.alpha-cloud.local.toml status
```

Run a small campaign before enabling the scheduled path:

```bash
artsearch-discovery run \
  --production-config configs/production.alpha-cloud.local.toml \
  --creator-budget 20 \
  --media-budget 200 \
  --max-tasks 50 \
  --request-budget 100 \
  --max-depth 1 \
  --seed known-artist.bsky.social \
  --campaign-name discovery-pilot-001

artsearch-discovery status \
  --production-config configs/production.alpha-cloud.local.toml
```

The first model-backed run may acquire the pinned Hugging Face checkpoint. Use
`--deterministic-only` only for plumbing tests; that mode cannot silently accept
artwork.

Other operator commands are:

```bash
artsearch-discovery review-creator --did did:plc:... --decision approve
artsearch-discovery exclude --subject-type creator --subject-key did:plc:... \
  --reason-code operator.block
artsearch-discovery request-removal --subject-type creator \
  --subject-key did:plc:... --request-type artist_opt_out
artsearch-discovery approve-removal --request-id 019...
```

Each subcommand also accepts `--production-config`.

For an existing trusted corpus roster, `--trusted-seeds --manual-seeds-only`
records the seed provenance and immediately schedules its outbound/suggested-account
neighborhood. It does not spend model work requalifying the seed before taking the
first graph step. Profile safety policy still applies, discovered accounts still
require normal media qualification, and the HTTP request budget remains absolute.

## Airflow And Dashboard

The existing `artsearch_bluesky_intake` DAG supports both intake strategies. Keep
`discovery_enabled=false` for the fixed actor roster. Set it to `true` to run
`artsearch-discovery` first while retaining the same downstream object publication,
embedding, PostgreSQL, and Qdrant stages.

The scheduler passes these explicit DAG controls:

- `discovery_config`;
- `discovery_creator_budget`;
- `candidate_target` as the campaign media budget;
- `discovery_max_tasks`.

The local model-operations application has a **Discovery** tab for campaign,
frontier, source-yield, state, safety, and coverage metrics. Its corpus map derives
artist and post keys from canonical SQLite records, overlays PostgreSQL creator
relationships, and includes **Resume** and **Pause** controls for continuous curation. The displayed
post keys are compact hashes; the canonical AT URIs are not duplicated into a new
store. Job state and logs live under ignored `data/control/` paths.

### Continuous Curation

Open the desktop dashboard, select **Discovery**, and press **Resume**. The loop:

1. Selects the deepest eligible artists that have not yet been expanded, plus up
   to 20 previously expanded artists, oldest expansion first. Each selected artist
   gets one bounded job. Existing corpus artists and qualified discovered artists
   are eligible; blocked, deferred, rejected, and review-only creators are held out.
2. Expands just those seed neighborhoods. New accounts retain their true graph
   depth and pass normal profile safety and SigLIP media qualification. The existing
   lifetime cap of 25 distinct child DIDs per parent still applies, including revisits.
3. After every 100 newly discovered DIDs, suspends expansion and checks **every
   current eligible artist's latest five own posts**. The scan includes text-only
   posts; it excludes reposts and pinned feed entries. Every image attachment in
   those five posts is considered. Decisions and successful imports are checked by
   candidate ID plus post CID, so edited posts and failed imports remain retryable.
4. Resumes pending expansion, then plans another round. Discovery counts carry over
   across rounds, pauses, and restarts. Duplicate accounts and seed registration do
   not advance the counter. The threshold is checked between bounded artist jobs;
   any overshoot carries into the next 100-discovery interval.

An artist that has already reached the 25-child cap cannot add further children
on a revisit. When fewer than 20 eligible previously expanded artists exist, the
loop uses all of them. It waits 60 seconds between rounds and 300 seconds when no
eligible nodes are available. These defaults and per-job request/media/task limits
are explicit in `[curation]` in `configs/discovery.default.toml`.

**Resume** is immediately disabled while its command is pending. Commands carry
UUIDs, so replaying a request does not start another run or undo a later Pause.
The local API acknowledges the command before the independently supervised worker
begins collection. Desired state and observed state are separate.

**Pause** stops at a safe page/model-batch boundary and retains the current artist
for replay. Already committed batches stay committed. Discovery tasks return to the
frontier without consuming failure attempts. A currently executing model operation
must finish before acknowledging pause; it is not safe to interrupt arbitrary writes.

Closing the browser or dashboard server does **not** stop collection. Use Pause and
wait for Paused before shutting down WSL. Reopening the dashboard reconnects to the
same worker. After an actual worker/WSL crash, Resume replays saved work. File locks
prevent duplicate local writers, including a child still finishing after supervisor
failure. Each discovery job has a unique worker ID and a lease longer than its hard
job timeout; superseded control workers cannot overwrite newer operation records.

The supervisor writes local heartbeats once a second to
`data/control/operations.sqlite3`, along with desired state, command acknowledgments,
and the latest bounded status. The 500 most recent activity events are retained.
Pipeline subprocesses overwrite bounded `progress.json` snapshots in their job
directories. These contain counts and phases, not image bytes, post text, or secrets.
No new hosted service, paid dependency, or cloud heartbeat queries are introduced.

The dashboard polls this local status even while idle, separates connection loss from
worker failure, and warns about stale heartbeats and a lack of stage progress. Graph
refresh is separate and at most once a minute during normal polling, not every status
poll. Progress covers API requests/retries, post checks, model loading, downloads,
classification, and local commits. Current-job counters are explicitly not corpus
totals or proof of downstream publication.

Defaults also reserve 2 GB of local disk, pause after a six-hour session, and enforce
a one-hour hard deadline per child job. These are configured in `[curation]`.
The pipeline remains bounded by source/task/media quotas and one model owner.

An individual source/item failure is recorded as a partial job so other artists can
continue. Three consecutive partial jobs stop the loop for inspection; setup,
database, disk, or unexpected subprocess failures stop it immediately. Correct the
cause and press Resume to retry. The scan fails visibly if its page cap is
exhausted before finding five own posts or the end of the feed. Review and reject
decisions remain settled evidence, while errors and failed ACCEPT materialization
are retryable. No PostgreSQL migration is required; the local control SQLite tables
are created automatically. Checkpoints and logs stay in ignored `data/control/`.

These jobs ingest accepted images into the existing local corpus. The configured
publication/embedding jobs still handle R2, CLIP/CSD, PostgreSQL, and the serving
index; pressing Resume does not replace those downstream stages.

Under **Review & feedback**, the **Creator discovery** workspace shows score
components, source observations, and sampled media. Human decisions are approve,
defer, reject, or block; block also writes an exclusion and cancels pending work for
that creator.

The separate **Corpus learning** workspace records completed batch usefulness and
pair preferences. The continuous loop logs decision-time choices and outcomes;
default shadow mode preserves its existing ordering. A small local reward model can
be evaluated on later, disjoint artists, then explicitly promoted into a bounded
expansion-only canary. It cannot override eligibility or SigLIP rules. See
[human-guided acquisition](corpus_acquisition_learning.md) for configuration,
evaluation caveats, and rollback. This is a contextual-bandit foundation, not SAC.

## Failure And Removal Semantics

- API and task failures do not convert into rejections.
- Frontier leases expire and can be reclaimed after worker interruption.
- Retry delay is bounded and exponential; exhausted work becomes `dead` and raises a
  dashboard warning.
- New campaigns can claim due work from older campaigns, preventing stranded retries.
- Replaying the same observation or edge evidence is idempotent.
- A removal approval marks canonical discovery state deleted, blocks future work,
  and emits a transactional `corpus.remove_subject` outbox event.
- Vector and object stores are derived. A consumer must process the removal outbox
  before the deletion is complete across those stores.

## Current Boundary

This release implements the high-precision MVP through bounded graph expansion and
cheap coverage reporting. The following are explicit later phases:

- custom-feed discovery and feed co-occurrence;
- Jetstream create/update/delete ingestion and historical replay;
- reverse list-membership reconstruction;
- CLIP/CSD creator centroids, visual clusters, and measured novelty bonuses;
- taxonomy-driven aesthetic, subject, and community coverage;
- graph embeddings and community detection.

Until creator visual vectors exist, novelty is a neutral `0.5` component rather than
an invented measurement. Coverage snapshots are observational and do not yet alter
frontier priority beyond the explicit exploration slice. Classification does not
grant copyright permission, prove
attribution, or supersede artist opt-outs and upstream deletion policy.
