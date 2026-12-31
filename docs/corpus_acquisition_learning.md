# Human Guided Corpus Acquisition

The continuous local curation worker now records collection decisions and accepts
human feedback through **Review & feedback > Corpus learning** in the model
operations dashboard. This is the first stage of human-guided acquisition: a small
reward model and a bounded contextual-bandit policy, with **shadow mode as the
default**. It does not implement SAC, change SigLIP acceptance rules, or start
collection when the review screen opens. No additional cloud service or dependency
is required.

## Collection And Feedback Flow

1. The existing loop constructs its eligible expansion or refresh queue. Exclusions,
   safety rules, creator qualification, request/media budgets, and the 25-child cap
   still apply.
2. Before a job starts, the learner records its eligible choice window, decision-time
   features, model/config versions, proposed and executed probabilities, selected
   artist, and session ID. Shadow mode executes the original first queue item.
3. Completion records include job ID, duration, counters, and a reservoir sample of
   up to eight ACCEPT/REVIEW candidates from the job's decision JSONL. These are
   candidate samples, not necessarily successfully imported or published images.
4. The dashboard offers recent batches and random pending batches, at most one per
   artist, sampled independently of model scores. You can mark a batch **Useful**,
   **Redundant**, **Not useful**, or **Unsure**, or compare two batches.
5. **Train & evaluate locally** fits and evaluates a model from recorded judgments.
   This never promotes the model or initiates collection.

Judge usefulness to the shared corpus, not merely whether the pictures match your
personal taste. Pair comparisons have a separate personal-taste objective; those
events are retained but excluded from the corpus model. Existing creator eligibility
reviews, SigLIP labels, and search-result ratings remain separate workflows.

Feedback is append-only, with UUID-based retry deduplication. A revised judgment
supersedes that reviewer's earlier label without deleting history; choosing Unsure
withdraws its training contribution. Unlabeled batches are not negative examples.
Multiple reviewers' current labels are averaged per decision. Partial batches can
be inspected and labeled, but training excludes them along with failed, paused, and
interrupted jobs. On recovery, unfinished decisions are censored as interrupted and
a retried job receives a new decision ID.

## Model And Evaluation

The model is regularized linear regression over 16 scalar features: action type,
graph depth, revisit status, current corpus representation, creator score,
art/acceptance rates, source reliability, sample count, and missing-value masks.
It uses only information available before the action. Unknown values are explicit;
post-action import counts are not leaked into training features. CLIP/CSD embeddings
and inferred demographic attributes are not inputs.

Useful maps to 1; Redundant and Not useful map to 0. Corpus pair preferences add
feature-difference constraints only when both decisions belong to the training
partition. Scores are clipped to [0, 1] for ranking, **not calibrated probabilities**.

Training requires at least 30 completed labeled batches across 10 artists by
default and uses at most the latest 5,000 labeled decisions. The later 20% defines
a validation period; every artist appearing in that period is excluded from the
earlier training partition. Repeated artists may therefore leave too little
training evidence; the response asks for more diverse feedback instead of relaxing
the split. Exact decision IDs and the cutoff are stored with the artifact.

The report compares held-out mean squared error to a constant training-mean
baseline and includes a seeded 95% artist-cluster bootstrap interval for improvement.
Preliminary canary eligibility requires a positive lower bound, at least six
validation batches, and at least three validation artists. This is a development
validation gate, not an untouched final test or a guarantee of deployment benefit.
Repeatedly tuning against this split can overfit it; future promotion decisions
should include fresh later feedback.

## Shadow And Canary Modes

`[learning]` in `configs/discovery.default.toml` owns the settings:

- `mode = "shadow"`: record recommendations but preserve existing collection order.
- `mode = "off"`: no decision recording or selection changes.
- `mode = "canary"`: allow a promoted, validation-eligible model to choose expansion
  jobs within the supplied eligible window. Refresh obligations remain FIFO.
- `max_choices = 64`: bound each recorded/ranked choice set; log truncation.
- `epsilon = 0.15`: exploratory probability mass distributed over that window.
- `coverage_weight = 0.15`: combine predicted usefulness with an inverse current
  artist-count proxy. This encourages underrepresented artists, not proven stylistic
  diversity. It does not assign artistic quality from SigLIP confidence.
- `max_canary_decisions = 20`: cap experimental choices per worker session, then
  return to the baseline. A new Resume session resets this cap; it is not a daily cap.

Both configuration and explicit operator promotion are required. Promotion alone
does not enable canary mode. These local commands never collect images:

```bash
.venv/bin/python -m artsearch.discovery.learning.cli status
.venv/bin/python -m artsearch.discovery.learning.cli train
.venv/bin/python -m artsearch.discovery.learning.cli rollback
```

To promote a model that passed validation, use the `promote` subcommand with
`--model` set to its actual artifact ID from the training report. Pause the worker
before changing `mode`, then Resume; restart the dashboard to reload its cached
configuration. Rollback clears the promotion pointer, returning subsequent decisions
to the baseline even if configuration still says canary. It does not interrupt a job
already in flight. Pause remains the control for stopping collection.

Executed probabilities are distinct from shadow proposal probabilities. Shadow
logs give zero probability to unchosen alternatives, so they cannot establish
counterfactual policy uplift. The dashboard deliberately reports that as unmeasured.
An internal IPS diagnostic rejects unsupported/incomplete inputs; meaningful use
requires randomized support and complete or appropriately corrected feedback, not
only the batches an operator happened to review.

## Dashboard Metrics And Storage

The workspace shows decision/feedback counts, model and held-out errors, preliminary
canary readiness, recent imports per 100 source API requests, useful reviewed-batch
rate, seed-artist concentration, and approximate review time. Operational totals use
the latest 40 decisions with completed outcomes. These are not image-level precision,
style diversity, monetary cost estimates, or measured policy improvement. Human
selection and the eight-image samples introduce bias; audit broader samples before
trusting a learned policy.

Append-only evidence and safe JSON model artifacts live in
`data/control/learning/learning.sqlite3`. Promotion pointers are mutable with an
append-only promotion history. Per-job candidate/decision JSONL and logs live in
`data/control/jobs/`. These directories are Git-ignored and may contain source
identifiers, URLs, and private notes. Samples reference existing media; this feature
does not duplicate image files or upload feedback to an external service. The
dashboard uses the existing media loader and concealment policy, not an immutable
image snapshot, so remote media can become unavailable or change.

Local HTTP routes use the dashboard's existing operator authentication:
`/api/control/learning`, `/decision`, `/feedback`, `/preference`, and `/train`
(the latter four are below `/api/control/learning`). Only the continuous desktop
curation loop records acquisition decisions in this version. Independent discovery
CLI runs and Airflow jobs are not automatically learning episodes. Older jobs are
not backfilled with invented decision-time evidence.

## SAC Remains A Later Experiment

Human judgments currently train a one-step usefulness model. A future SAC critic
would estimate cumulative return over state/action transitions, using a learned
reward plus measured costs; it is not simply this regression with a different name.
Before adding it, demonstrate that delayed downstream discovery value matters,
define stable state/action/termination semantics, and compare it against this
bandit and the deterministic collector under equal budgets. Keep policy constraints
outside the learner and retain explicit evaluation, promotion, and rollback.
