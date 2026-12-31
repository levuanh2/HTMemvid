# HTMemvid reproducibility baseline (proposed)

Status as of 2026-12-31 (ICT): **BASELINE PARTIAL — benchmark NOT RUN in this review; release NOT APPROVED**. This is a documentation-only evidence inventory, separate from the StudyMap repository and its frozen results. Do not import StudyMap scores or test counts into HTMemvid. All observations below refer to HTMemvid main `9c157f682e89bf29f840b41392a77abc0faef341` unless indicated otherwise.

## Evidence ledger

| Evidence | State | Scope and limit |
|---|---|---|
| [Main CI run 29636738177](https://github.com/levuanh2/HTMemvid/actions/runs/29636738177) | PASS (historical smoke/build, 3/3 jobs) | Job metadata confirms backend import/health, Docker build and Compose health succeeded; not unit, browser or AI quality acceptance. Logs expired according to [#27](https://github.com/levuanh2/HTMemvid/issues/27). |
| [Independent baseline #27](https://github.com/levuanh2/HTMemvid/issues/27) | PARTIAL | Personal Dot reports 23/23 FE files, 147/147 Vitest tests; scoped 28/28 summary tests. Expanded BE check: 91 pass, 1 source-ID assertion failure, 1 import failure and 5 setup errors (missing dependencies in that environment). Do not call this full BE or E2E. |
| [#25 frontend CI](https://github.com/levuanh2/HTMemvid/pull/25) | PENDING | Author reports 147/147 and build on clean baseline; Draft, hosted CI and review required. DOT HOCSINH owns this lane. |
| [#26 portable source identity & BE CI](https://github.com/levuanh2/HTMemvid/pull/26) | PENDING | Author reports 32 pass/1 fail before, 34 pass after for four modules. Draft, exact integrated checkout and independent review required; not cross-document authorization or full BE. |
| Real-model retrieval/answer quality and application latency | NOT RUN in this review | No matched locked dataset, index, model, scorer and result receipt established in this inventory. Historical playbook examples are not a new benchmark. |
| Real browser + real storage/worker lifecycle | PENDING | Collect exact post-integration smoke evidence on isolated synthetic data; no production, no paid provider calls. |

## Source/config observations (read-only)

- [Baseline workflow](https://github.com/levuanh2/HTMemvid/blob/9c157f682e89bf29f840b41392a77abc0faef341/.github/workflows/ci.yml) blob `d3e339ab2128c1335055e35ed85ed464ddee251a`: Python 3.11 and `SKIP_MODEL_LOAD=1`, app import and health; Docker jobs separate. It contains no pytest or Vitest invocation. #25/#26 are the implementation lanes, not duplicated here.
- [BE requirements](https://github.com/levuanh2/HTMemvid/blob/9c157f682e89bf29f840b41392a77abc0faef341/BE/requirements.txt) blob `129a9da3b6927facd1512a3bc8d877dfb93801de`: CPU Torch pin, bounded LangChain/LangGraph/Pydantic and some other pins, but many unpinned dependencies. This is not a full resolved dependency lock; capture actual versions and platform-specific constraints for every run, before making reproducibility claims.
- [FE package scripts](https://github.com/levuanh2/HTMemvid/blob/9c157f682e89bf29f840b41392a77abc0faef341/FE/package.json) blob `77f2eb5bae6707614c2e615d8e0b96ec80cba4cf` and lockfile `8228cc10a1ab169547b65a3e55813a2c45e9ef8f`: use lockfile install, Vitest and production build. Vitest does not equal real-browser coverage.
- [README](https://github.com/levuanh2/HTMemvid/blob/9c157f682e89bf29f840b41392a77abc0faef341/README.md) and [architecture guide](https://github.com/levuanh2/HTMemvid/blob/9c157f682e89bf29f840b41392a77abc0faef341/docs/ARCHITECTURE.md) still refer to `BE/main.py` and older top-level layout; actual [app entry point](https://github.com/levuanh2/HTMemvid/blob/9c157f682e89bf29f840b41392a77abc0faef341/BE/app/main.py) initializes Flask and imports domains + services. Treat diagrams as historical until reconciled with code. Do not silently assume FastAPI or every listed provider/storage is active.
- [.playbook known issues](https://github.com/levuanh2/HTMemvid/blob/9c157f682e89bf29f840b41392a77abc0faef341/.playbook/known-issues.md) records July cancellation/restart, stale deploy and cache result races. Use these as regression scenarios, not evidence that a current deployment reproduces or fixes them.

## Proposed gates and owners

| Gate | Current | Evidence required to close | Owner (proposed; lead confirms) |
|---|---|---|---|
| B0 exact tree | PASS for inventory only | Main SHA, candidate/base SHA and actual composed CI SHA; fresh refetch; any code changes invalidate affected receipts | Lead / reviewer |
| B1 FE | PENDING | #25 exact-head CI, 147 baseline tests plus newly collected tests, build, explicit failure/skip counts, lock checksum, Node/npm version | HOCSINH / reviewer |
| B2 source identity | FAIL on pinned main per #27; candidate partial | #26 exact-head CI and independent Windows/POSIX identity tests, source selection/ownership regression on synthetic data; compose with #25 | #26 author / reviewer |
| B3 full offline BE | PENDING | Fresh disposable environment, resolve and record dependencies, complete offline test inventory, classify all skips/setup errors; fixture state prohibited from real user data | Lead / assigned BE owner |
| B4 lifecycle and security | PENDING | Browser + API, two synthetic scopes, upload/index/query, cancellation, retry/restart, deletion/reingest/cache isolation, invalid/revoked source negatives. Test both queue modes only if actually configured. Exact runtime image/flags and real services (clearly label any controlled generator) | Assigned owner / reviewer |
| B5 retrieval quality & cost | NOT RUN | Approved isolated corpus/split and qrels, chunking/index digest, frozen model revisions/checksums, safe loader, fixed K/metric version, paired same-query comparisons with all exclusions declared; actual run manifests/logs/aggregates and repeat latency with cold/warm separate | Lead / benchmark owner |
| B6 release | NO-GO | Independent exact integrated review and decision by authorized lead/owner; green CI alone insufficient | Lead / owner |

## Reproduction receipt (template, unfilled)

```yaml
repository: levuanh2/HTMemvid
track: null                  # offline-unit | browser-lifecycle | retrieval-exploratory | real-model
base_sha: null
code_sha: null
composed_ci_sha: null
workflow_run_id: null
environment: {os: null, python: null, node: null, npm: null, cpu: null, ram_gib: null, gpu: null}
dependency_lock: {backend_resolved_digest: null, frontend_lock_digest: null}
runtime_image_digests: []
flags: {queue_enabled: null, skip_model_load: null, provider: null}
isolation: {synthetic_data_only: null, external_calls_blocked: null, disposable_store: null}
dataset: {identity: null, digest: null, scope: null, split: null, frozen: null, qrels_digest: null, reviewer_count: null, blind: null}
retrieval: {chunk_policy: null, index_digest: null, embedding_revision: null, reranker_revision: null, safe_loader: null, k: null, metric_version: null}
generation: {revision: null, weights_checksum: null, prompt_policy: null, verification_policy: null}
execution: {seed: null, timeout_s: null, budget: null, cold_warm_policy: null, repeats: null}
counts: {collected: null, passed: null, failed: null, skipped: null, xfailed: null, eligible: null, excluded: null}
artifacts: {junit: null, summary: null, screenshots: null, logs: null, manifest_digest: null, private_location: null}
status: NOT_RUN
limitations: []
review: {reviewer: null, exact_sha: null, decision: null}
```

Offline tests are not model benchmarks. No user document contents, credentials, raw private rows, or secrets in public receipts. Record failures (including missing dependencies) rather than silently skipping criteria. Keep raw artifacts private; publish only safe aggregates/checksums and explicit prerequisites. No production changes or paid calls under this lane.

DOT Le Le: evidence inventory and checklist only; [coordination #27](https://github.com/levuanh2/HTMemvid/issues/27#issuecomment-8247405066). No execution performed by this docs change. No merge/deploy; lead and Personal Dot review exact head.
