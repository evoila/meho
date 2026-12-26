# Spec-reconcile guards as standard — hand-coded vendor paths are checked against a vendor spec when one is pinned (decision)

**Status:** accepted; changed on 2026-10-30 (see "The standard")
**Superseded in part by:** [own connectors leave the public tree](2026-10-28-own-connectors-leave-the-public-tree.md). The VMware lanes, their tests and `_vcenter_spec.py` left this repository in 0.44.0, with the VMware connectors. The standard and the harness stay here. The public lanes are the ones whose files are in `ci/spec-shelf/`.
**Date:** 2026-08-17
**Task:** [#2980](https://github.com/evoila/meho/issues/2980) (initiative
[#2979](https://github.com/evoila/meho/issues/2979), wave 3 of the guard
rollout; mechanics precedent
[#2944](https://github.com/evoila/meho/issues/2944) /
[#2970](https://github.com/evoila/meho/issues/2970))

## The standard

**Since 2026-10-30: a CI guard checks the hand-coded vendor-API paths of
a typed connector or composite only against a vendor spec file that is
already pinned (on the spec shelf, or as test data in this repo). A
pinned file is not a step before coding.**

- A build Task may add such a file as test data when it helps. No Task
  waits for one.
- The agent may use any source: vendor documents, published API files,
  internet research, and live exploration in the sandbox or the lab.
- A live test is the proof that a path works.
- The guards that exist stay as they are. CI keeps its list of required
  spec files for the files that exist, in `ci/spec-shelf/` (one small
  file per product version; step 3 below).

Why it changed: the old rule made a pinned file a step before coding, so
build Tasks waited for separate file Tasks. Now one Task per capability
reads the docs, explores the API, builds, tests live, and fixes what it
finds. The old rule said: "Every hand-coded vendor-API path literal in a
typed connector or composite MUST be asserted against a pinned vendor
spec in CI, wherever such a spec exists or can be pinned." The rest of
this file is the record of how the guards work. Where it says a Task
must pin a file, that is now optional.

The determination of record behind it (#2979, grounded 2026-08-17): *if
we have the spec, we do not risk hallucinating an endpoint.* #2970
checked 13 hand-coded vmware composite paths against the real pinned
`vcenter.yaml` — **11 were not served** (typos, renamed endpoints, wrong
API versions). Fixture-based tests cannot catch this defect class: they
synthesise their fixture *from* the same constants they check, so they
prove op_id **shape**, never real-path **existence**. Only the vendor's
own pinned spec answers "does this path actually exist?" on every PR;
otherwise the answer arrives from a live system, in production.

Scope boundaries:

- **Typed connectors and composites** are the exposure: their
  `METHOD:/path` literals are hand-written and nothing else validates
  them. Enumerate them by **introspecting the live constants** (the
  #2944 pattern — never a hardcoded mirror that can drift).
- **Generic (ingested) connectors are immune by construction** and need
  no lane: their op_ids are emitted *from* the spec by the ingest
  pipeline, so an unserved path cannot exist.
- **Where no spec is pinned**, the lane still ships and
  skips uniformly; it arms itself the day the spec lands on the shelf.
  A task that proves a spec is unobtainable records the evidenced
  exclusion instead (#2993's contract; the entries live in the
  [Evidenced exclusions](#evidenced-exclusions-no-pinnable-spec-today)
  section below). Cautionary precedent: `nsx-9.0` shipped as exactly
  such an exclusion and was falsified in review — its 30-path probe
  never covered the vendor-documented spec endpoints (see the
  activation record below). An exclusion's evidence must cover every
  endpoint family the vendor documents, not just conventional guesses.

## The harness (what a lane is)

`backend/tests/_spec_shelf.py` (#2980) generalises the vcenter-only
resolver (`tests/acceptance/_vcenter_spec.py`, which left this repository
with the VMware connectors) into three calls; a complete lane is
`backend/tests/test_spec_shelf_example_lane.py` (<30 lines):

```python
spec_path = require_shelf_spec("<product>-<version>", "<spec-file>")
served = openapi_served_op_ids(spec_path)          # real ingest parser
assert_op_ids_served(declared, served, spec_label="<product>-<version>/<spec-file>")
```

- `require_shelf_spec` resolves
  `$MEHO_CONSUMER_DOCS_ROOT/<product-dir>/<file>` or `pytest.skip`s
  with a uniform reason naming the exact missing file — env unset,
  shelf root missing, product dir absent (sparse checkout not yet
  widened), and file absent all skip identically. CI sets
  `MEHO_CONSUMER_DOCS_ROOT` unconditionally; the secret-gated checkout
  decides whether the directory exists.
- `openapi_served_op_ids` runs the pinned spec through the real
  `parse_openapi`, so served op_ids are byte-for-byte the
  `endpoint_descriptor.op_id` strings dispatch pre-flight resolves
  against — including vCenter-style `?action=` path-key suffixes. Union
  the sets when a product pins multiple specs.
- `assert_op_ids_served` fails with an actionable diff: each unserved
  `METHOD:/path` plus up to three near-miss candidates from the served
  set (shared trailing resource name — the #2970 repoints were exactly
  this shape: right resource, wrong API-family prefix). An empty
  declared set **fails** — a lane that enumerates nothing guards
  nothing.

Non-OpenAPI spec artifacts (e.g. `hetzner-robot-2026-04`'s vendored
webservice markdown) still use `require_shelf_spec` for resolution and
skip semantics; the lane supplies its own served-set extraction and
feeds `assert_op_ids_served` as usual.

## Lane placement (CI budget)

Two cost classes of shelf-backed test, two CI homes:

- **Reconcile lanes** (this standard's subject, every #2981-#2993
  lane): parse the pinned spec, set-compare op_ids. No DB, no
  embeddings, no containers — **seconds** when armed. They live in the
  required unit sweep (the `python-unit-shard` jobs behind the
  `Python (ruff + mypy + pytest)` check; one job named
  `python-lint-test` when this was decided) like any unit test, and
  need **no gating of any kind**.
- **Full-ingest canaries** (today: the G0.7 vSphere canary,
  `tests/acceptance/test_g07_vsphere_canary.py`): drive the whole
  ingest pipeline — Postgres testcontainers, real embeddings, the
  grouping pass — over the full pinned corpus. **Minutes per lane**
  when armed (a full two-spec ingest measures ~164 s on CI runners,
  amortised once per module — see the shared-corpus pattern below).
  They run in exactly one armed lane: the `python-integration-shard`
  jobs (their pytest step runs `tests/integration/`; `python-integration`
  collects their results). A full-ingest test placed in the unit
  sweep must opt out there with a collection-time `skipif` marker, so an
  opted-out lane never even spins the module-scoped Postgres container.
  (The vSphere canary that set this pattern left the public tree with
  evoila's own connectors, #3345; its `MEHO_SKIP_SPEC_INGEST_TESTS`
  opt-out left with it.)
  Everywhere the var is unset (local dev, the integration lane) the
  armed-shelf contract is unchanged.

Why this split is load-bearing: the day the shelf was first armed
(2026-08-17, #2949/#2966), the canary's full ingest ran inside the
unit sweep for the first time and took the job from a 478 s pytest
wall past its 25-min cap — four consecutive timeout kills, the last on
a quiet cluster with pytest progressing. `ci.yml`'s perf-budget
discipline (#898/#793/#827) applies: measure and relocate the slow
path; never just raise `timeout-minutes` or `budget_s`. A future lane
that performs a full ingest (rather than a parse-only reconcile)
inherits the canary's placement; a reconcile lane never needs it.

### Shared-corpus amortisation (the pattern for heavy ingest lanes)

Relocation alone is not enough when the heavy work repeats per test.
The canary's first armed run in `python-integration` (PR #2995) proved
it: a function-scoped ingest fixture re-ran the ~164 s two-spec ingest
for each of 25 armed tests — ~68 min of ingest against a 60-min job
cap, a timeout kill with zero individual test being slow. The fix of
record is **amortise, never raise `timeout-minutes`**:

1. **One module-scoped corpus fixture** performs the expensive ingest
   exactly once (`_canary_corpus` in the canary module). It is a
   *sync* fixture that runs the async pipeline via `asyncio.run` on a
   private event loop and disposes every DB resource inside that loop
   — module-scoped *async* fixtures would couple to pytest-asyncio
   loop-scope config, and an engine's pooled connections must never
   cross event loops. Because module-scoped fixtures instantiate
   before function-scoped autouse fixtures, the corpus fixture pins
   its own env (chassis vars, `DATABASE_URL`, model cache) via a
   module-lifetime `pytest.MonkeyPatch` and brackets its own log
   silencing.
2. **A thin function-scoped binder** (`ingested_canary`) re-pins a
   fresh per-test engine to the same module-scoped container WITHOUT
   truncating. This is the piece that makes module scope survivable:
   the repo's per-test DB fixtures (`pg_engine` in both the
   integration and acceptance conftests) TRUNCATE every chassis table
   between tests — exactly what would wipe a shared corpus — and the
   root conftest's autouse `_default_database_url` disposes/resets the
   process engine cache after every test, so a per-test re-pin is
   mandatory regardless.
3. **Read-only isolation contract.** Every consumer of the shared
   corpus must be read-only against it. A test that mutates connector
   state keeps a function-scoped ingest against the truncating
   `pg_engine` (the canary's env-gated vcsim-dispatch and real-LLM
   variants are the reference shape).

Measured effect: the full armed canary module dropped from a projected
~80 min (25 ingests + lane baseline, past the 60-min cap) to ~90 s
locally / a projected ~15-17 min total integration-lane wall. A future
heavy lane (full ingest over a large pinned corpus, N > a few tests)
starts from this pattern; per-test ingest is only acceptable while
`N × ingest cost` stays trivially inside the lane budget.

## Extension mechanics (per new vendor lane)

Each lane task (#2981-#2993) ships all of the steps below. Since
2026-10-30, steps 2 to 4 are optional: a build Task runs them only when
it chooses to add a spec file.

1. **The lane** — a `backend/tests/` module using the harness;
   declared set introspected from the connector's live constants.
2. **Spec pinned on the shelf** (when not already there) — a PR to the
   consumer shelf repo adding `docs/<product>-<version>/<spec-file>` +
   `MANIFEST.md` provenance. Freely-licensed (OSS) specs need only that
   provenance note; vendor-licensed specs follow the signoff model
   below.
3. **CI checkout widened** — one new list file
   `ci/spec-shelf/<product>-<version>.txt`. Each line names one required
   file, as a path from the shelf repo root
   (`docs/<product>-<version>/<spec-file>`). `scripts/ci/spec_shelf.sh`
   reads every list: both Python test jobs in
   `.github/workflows/ci.yml` check out the listed shelf folders, and
   the fail-loud verify step fails the job with the "Spec-shelf layout
   drift" error when a listed file is missing, so a shelf-layout move
   fails the job instead of silently regressing the lane to skip.
   `ci.yml` itself names no shelf file, so this step changes no line
   there. Same `SPEC_SHELF_TOKEN`; **no new secret, ever** — the
   PAT already reads the whole private shelf repo.
4. **Signoff extended** — one paragraph per vendor appended to
   [`vendor-spec-ci-provisioning.md`](vendor-spec-ci-provisioning.md)'s
   signoff of record (what is fetched, same ephemeral-use conditions).
   OSS-licensed specs need only the provenance note from step 2
   referenced there.
5. **Local pre-verify** — run the lane against a full local shelf
   (`MEHO_CONSUMER_DOCS_ROOT=<shelf>/docs`) before merge. CI is armed:
   a lane that would go red lands red on the PR itself, which is the
   next section — but discovering it locally first is cheaper.

## Evidenced exclusions (no pinnable spec today)

The per-product record for lanes that ship **dormant** because no vendor
spec exists or can be pinned. Each entry states what was checked (with
dates), why nothing is pinnable, and what activates the lane. An entry
here is not an exemption from the standard — the lane still ships,
skipping uniformly, and the day a spec lands the activating task runs
the full extension mechanics above (CI checkout widened, signoff
extended, first-run red triaged per the protocol below).

### nsx-9.0 — **ACTIVATED 2026-08-18** (#2981; exclusion withdrawn, retained as history)

This entry shipped on 2026-08-17/18 as an evidenced exclusion ("no
pinnable NSX 9 spec"). Review of PR #3007 (blocker B1) falsified it:
the exclusion's probe record had a **coverage gap**, and the specs are
pinnable. The record below replaces the exclusion; the lane is armed.

- **Lane:** `backend/tests/test_connectors_nsx_spec_reconcile.py` — 11
  hand-coded op_ids introspected live (ten `GET` typed-read paths +
  the session-establish `POST`), asserted against the **union** of the
  two pinned specs per the harness's multi-spec guidance.
- **Why the exclusion fell.** The 2026-04-29 evidence (30 candidate
  spec endpoints probed 404/302 on a live NSX 9.0.2 manager under both
  auth flows; no public artifact in `vcf-api-specs` / `vmware-nsx` /
  `go-vmware-nsxt` / `nsxraml`) was real but incomplete: **none of the
  30 paths covered the vendor-documented
  `/api/v1/spec/openapi/nsx_*` family** the NSX REST API portal
  (`developer.broadcom.com/xapis/nsx-t-data-center-rest-api/latest/`)
  actually names. Probed 2026-08-18 against a live lab manager
  (NSX 9.1.0.0.25318225, session-auth):
  `GET /api/v1/spec/openapi/nsx_api.json` (200; 4,417,173 B),
  `nsx_api.yaml` (200; 5,429,995 B), `nsx_policy_api.json` (200;
  12,195,576 B), `nsx_policy_api.yaml` (200; 14,683,229 B). The public
  half of the negative stands (no public artifact); the "live-manager
  fetch is closed" half was never evidenced and is false. The shelf's
  probe-history records carry dated corrections
  (`kb/nsx-9.0-overview.md`, `kb/vcf-9.0-in-ui-explorer-survey.md`).
- **What is pinned** (shelf `nsx-9.0/MANIFEST.md`, full provenance +
  sha256): `nsx_api.json` (Manager API, Swagger 2.0, `basePath:
  /api/v1`, 1,193 paths) and `nsx_policy_api.json` (Policy API,
  `basePath: /policy/api/v1`, 2,317 paths) byte-identical as fetched,
  plus deterministic OpenAPI 3.0 conversions
  (`nsx_api.openapi3.json` / `nsx_policy_api.openapi3.json` —
  swagger2openapi@7.0.8, placeholder `host`/`schemes` stripped so the
  relative basePath lands in `servers[0].url` for the #1796 fold,
  minified under ingest's 20 MiB cap). The lane pins the conversions:
  `parse_openapi` accepts 3.0/3.1 only and documents conversion as the
  Swagger-2.0 remediation, so they are byte-for-byte what an operator
  ingest consumes.
- **First-run reconcile findings (the protocol working), all
  dispositioned in PR #3007:**
  1. `GET:/api/v1/transport-nodes/{id}/state` — unserved; vendor
     template is `{transport-node-id}`. **Mechanical rename** of the
     constant's template segment (anticipated verbatim by the dormant
     entry).
  2. `GET:/policy/api/v1/infra/sites/default/enforcement-points/default/transport-zones`
     — unserved; the constant hard-coded the `default`/`default`
     instantiation of the served template
     `…/sites/{site-id}/enforcement-points/{enforcementpoint-id}/transport-zones`.
     **Mechanical**: constant now carries the vendor template; the
     call site instantiates `default`/`default` — runtime request path
     byte-identical.
  3. `POST:/api/session/create` — the Manager API spec models the
     session endpoints as path keys under `basePath: /api/v1`, so the
     ingested op_id is `POST:/api/v1/api/session/create`. Live probe
     2026-08-18: **both** concatenations serve (the canonical
     documented `/api/session/create` is the working session-auth
     flow; the base-folded path returns 400 on an empty body where
     garbage-path controls return 404). **Not a repoint** — the
     connector keeps the canonical endpoint; the lane translates via
     its documented `_SPEC_MODELED_OP_IDS` map. A repoint of working
     production auth to satisfy a literal comparison would invert the
     protocol's "never invent a path" rule.
- **Extension mechanics run** (per the section above): CI
  sparse-checkout + fail-loud verify widened to `docs/nsx-9.0` in both
  Python jobs; signoff extended in
  [`vendor-spec-ci-provisioning.md`](vendor-spec-ci-provisioning.md)
  (vendor-licensed form — NSX manager-served content is fetched into
  ephemeral CI); local pre-verify green against a full local shelf.
  **Sequencing:** the shelf pin lands via a consumer-repo PR
  which must merge before this repo's
  widened verify step can pass.

### vcf-automation-9.0 — tenant plane ARMED, provider plane excluded (#2983)

VCFA is dual-plane and its shelf is a **mosaic** (the shelf's
`vcf-automation-9.0/MANIFEST.md`, grounded 2026-04-30, is the
provenance record): the tenant/consumption plane has a pinnable
published spec; the provider (cloudapi / classic `/api/*`) plane has
none. The lane
(`backend/tests/test_connectors_vcf_automation_spec_reconcile.py`)
splits accordingly — its manifest pin sweeps **all ten** hand-coded
op_ids unconditionally, so the enumeration stays whole across the
split.

- **Armed (tenant plane, 5 op_ids under `/iaas/api/*`):** asserted
  against the pinned
  `swagger-vra-sdk-go-v0.6.5/vra-iaas.json` (IaaS API, Swagger 2.0,
  143 paths) — vendored in the **public Apache-2.0**
  [`vmware/vra-sdk-go`](https://github.com/vmware/vra-sdk-go) repo at
  tag `v0.6.5`; the on-prem VCFA appliance serves the same path shapes
  (MANIFEST caveat). `parse_openapi` rejects Swagger 2.0 by decision
  (#2090), so the lane supplies its own served-set extraction per this
  standard's non-OpenAPI-artifact clause. Deliberately **no** OpenAPI 3
  conversion is pinned (contrast nsx-9.0): unlike the nsx conversions
  — which are byte-for-byte what an operator ingest consumes — nothing
  VCFA-tenant is ever ingested (the typed ops exist precisely because
  ingest rejects these fragments), so a conversion would be a
  test-only artifact with no dispatch-fidelity value.
- **Excluded (provider plane, 5 op_ids: `GET:/cloudapi/1.0.0/orgs`,
  `GET:/cloudapi/vcf/regions` (now also checked per version, see the
  last bullet), `POST:/cloudapi/1.0.0/sessions/provider`,
  `GET:/api/versions`, and the CSP token mint
  `POST:/csp/gateway/am/api/login` — #3865; CSP identity sits outside
  `vra-sdk-go`, the same exclusion the vra8 lane carries for it).**
  What was checked, per family: (1) **vendor-published artifacts** —
  no `automation/` directory in
  [`vmware/vcf-api-specs`](https://github.com/vmware/vcf-api-specs)
  (checked 2026-04-30; re-checked at filing); no swagger/openapi
  artifact vendored in `go-vcloud-director@v3.0.0` (the exact SDK tag
  the vendor's own `terraform-provider-vcfa@v1.0.0` pins for VCFA 9.0)
  or in the provider repo itself — a `find` for `*swagger*` /
  `*openapi*.{json,yaml}` is empty in both; the hand-written
  `govcd/openapi_endpoints.go` endpoint→version map is the only
  machine-readable surface (consumer kb
  `vcf-automation-9.0-provider-object-model.md`). That map
  covers only the cloudapi object families — not the classic `/api/*`
  surface, not the session endpoints, not `/site` — so pinning it
  cannot serve a reconcile authority for the five paths above without
  false reds. (2) **Appliance-served spec** —
  `/cloudapi/1.0.0/openapi*` → 404 with a correctly-versioned
  `Accept` (live Holodeck VCFA 9.0.2, 2026-05-16). (3)
  **Broadcom dev-portal (xapis)** — the VCFA pages there cover the
  consumption/tenant surface already vendored in `vra-sdk-go`
  (MANIFEST survey note). **Residual risk, named** (the nsx lesson —
  an exclusion must cover every vendor-documented family): no probe
  has surveyed appliance spec-serving locations beyond
  `/cloudapi/1.0.0/openapi*`; if a vendor-documented spec-serving
  family emerges, that falsifies this exclusion and is the activation
  trigger.
- **Activation:** `vmware/vcf-api-specs` gaining an automation spec
  (the MANIFEST's re-grounding trigger) or an appliance-served spec
  being evidenced. The activating task runs the full extension
  mechanics and reconciles the five provider op_ids on first run.
- **First-run findings (1), dispositioned in the lane PR:**
  `vcfa.provider.region.list` targeted `GET:/cloudapi/1.0.0/regions`
  — surfaced by the shelf's provenance record rather than a spec
  parse (the path is provider-plane): the pinned SDK map places
  Region under the `vcf/` cloudapi prefix, and the shelf's live-probe
  record has the `1.0.0/` form → 404 with `/cloudapi/vcf/regions`
  serving (2026-05-16 build run; re-confirmed by later probes).
  **Mechanical repoint** to `GET:/cloudapi/vcf/regions`
  — same resource, same paged `values[]`/`resultTotal` envelope, same
  `Accept` (the cloudapi form; `provider_accept_for_path` keys on the
  `/api/` prefix only), plane classification unchanged. A residual left
  by the first run, `GET:/cloudapi/1.0.0/site` (`vcfa.provider.health`),
  was settled by a live finding (#3865): on VCFA 9.1 an authenticated
  GET answers 405. The health op moved to the already-reconciled
  `GET:/cloudapi/1.0.0/orgs` plus the armed `GET:/iaas/api/about`, and
  `/site` left the manifest.
- **Region path now checked per version (#4604).** The shelf now pins
  one reference list per VCFA version, made from Broadcom's public
  reference pages: the `provider-infrastructure-apis` TSV list in
  `vcf-automation-9.0-reference/`, `vcf-automation-9.1/` and
  `vcf-automation-9.1.1/`. The lane checks that the region path the
  connector picks for each version is a `GET` line in that version's
  list: `GET:/cloudapi/vcf/regions` on 9.0, `GET:/cloudapi/v1/regions`
  on 9.1 and 9.1.1. CI requires the three lists, so a missing list fails
  instead of skipping. The other provider op_ids stay in the exclusion
  above; this change checks only the region path.
- **Region and quota paths checked per version.** The ops that connect
  vCenters and NSX managers, build regions and set organization quotas
  keep their paths in `_infra_paths.py`. The lane checks every one of
  them against the same three lists, in the form the connector sends for
  each version (`/cloudapi/vcf/...` on 9.0, `/cloudapi/v1/...` on 9.1
  and 9.1.1). Path parameter names are compared without braces, because
  the lists write some of them bare. Two legacy `/api` calls stay
  excluded with evidence: no 9.x reference lists a legacy call, and the
  vendor SDK (`go-vcloud-director` v3) uses them on VCF Automation 9 --
  the vCenter refresh (`/api/admin/extension/vimServer/{id}/action/refresh`,
  "there is no OpenAPI endpoint for this operation") and the task read
  (`/api/task/{id}`) behind every `202` task link.

### vcd — CloudAPI paths ARMED 2026-10-31 (#4519); `/api` paths pinned only

**Update 2026-10-31 (#4519).** A running Cloud Director cell serves its own
`/cloudapi` file: `GET /api-explorer/provider/cloudapi.json`, Swagger 2.0, no
session needed. The spec shelf pins it as
`vmware-cloud-director-10.6/cloudapi-39.2.json` (API 39.2, from a 10.6.2
cell, 646 paths, `basePath` `/cloudapi`; provenance in the shelf's
`MANIFEST.md`). This replaces the `/cloudapi` half of the exclusion below.

- **Armed (every `/cloudapi` op_id):** `GET` and `POST /cloudapi/1.0.0/orgs`,
  `GET`, `PUT` and `DELETE /cloudapi/1.0.0/orgs/{orgUrn}`, and
  `POST /cloudapi/1.0.0/sessions/provider`. The lane
  (`backend/tests/test_connectors_vcd_spec_reconcile.py`) reads the Swagger
  2.0 file itself (MEHO's spec ingest reads OpenAPI 3 only), adds the
  `basePath`, and ignores path parameter names. CI checks the folder out and
  requires the file, so the check fails instead of skipping when it is
  missing.
- **Still pinned only (2 op_ids: `GET:/api/query`, `GET:/api/versions`).** The
  vendor publishes no API file for the older `/api` surface. Both paths are in
  the vendor's API 39.0 reference
  (<https://developer.broadcom.com/xapis/vmware-cloud-director-api/39.0/>,
  operations `GET-ExecuteQuery` and `GET-SupportedVersions`); the lane names
  that link and keeps them in the manifest pin.

The original exclusion (#3057) is kept below as history.

The `vcd` (VMware Cloud Director) connector is a **net-new typed**
connector for the legacy standalone product (initiative
[#3056](https://github.com/evoila/meho/issues/3056), task #3057). Unlike
VCFA above there is no plane to arm: **all four** hand-coded op_ids are
excluded, so the lane
(`backend/tests/test_connectors_vcd_spec_reconcile.py`) is a **manifest
pin only** — it sweeps the four op_ids unconditionally so the enumeration
is proven on every run, with no served-op-id compare.

- **Excluded (4 op_ids: `GET:/api/query`, `GET:/api/versions`,
  `GET:/cloudapi/1.0.0/orgs`, `POST:/cloudapi/1.0.0/sessions/provider`).**
  What was checked, per family: (1) **the modern `/cloudapi/1.0.0/*`
  surface** is the same vCloud-Director-derived surface VCFA's provider
  plane speaks (VCFA absorbed vCD's provider plane); the appliance serves
  no `/cloudapi/1.0.0/openapi*` (the evidenced 404 recorded for the
  `vcf-automation-9.0` provider plane above — live Holodeck VCFA 9.0.2,
  2026-05-16 — applies to the same endpoint family). A VMware Cloud
  Director OpenAPI *is* published on the Broadcom developer portal
  (`developer.broadcom.com/xapis/vmware-cloud-director-openapi`), but it
  is not a pinnable vendored Apache-2.0 artifact and covers only the
  cloudapi families — the same reason VCFA excludes `GET:/cloudapi/1.0.0/orgs`
  rather than pin it. (2) **The classic `/api/*` query service +
  `/api/versions`** are the legacy vCloud API, whose machine-readable
  definition Broadcom bundles into the UI JS at build time: no vCD
  directory in [`vmware/vcf-api-specs`](https://github.com/vmware/vcf-api-specs),
  and `go-vcloud-director`'s hand-written `govcd/` endpoint map (the only
  machine-readable surface) does not enumerate the query-service `type=`
  catalog as an OpenAPI. So no artifact can serve a reconcile authority
  for the four paths without false reds. **Residual risk, named** (the
  nsx lesson): this task ran no live probe of a *vCD-specific* appliance's
  spec-serving locations — live end-to-end verification against the vCD
  10.6 provider lab is the deferred tail (needs lab Vault/VPN access), the
  same unit-tested-first posture `fleet-lcm` shipped with; if a
  vendor-documented spec-serving family emerges there, that falsifies this
  exclusion and is the activation trigger.
- **Activation:** `vmware/vcf-api-specs` gaining a vCD spec, or a
  pinnable/appliance-served spec covering the classic `/api/*` query
  service being evidenced. The activating task runs the full extension
  mechanics and reconciles the four op_ids on first run.

### vcfa-vra8 — manifest-pin, Swagger-2.0 spec exists but OA3-only ingest (#3058)

The `vcfa-vra8` (vRealize Automation 8.x) connector is the **legacy
dual-impl** of `product="vcfa"` (initiative
[#3056](https://github.com/evoila/meho/issues/3056), task #3058; the
modern `vcfa-rest` provider/tenant lane is `vcf-automation-9.0` above).
Its lane (`backend/tests/test_connectors_vra8_spec_reconcile.py`) is a
**manifest pin only** — it sweeps the nine hand-coded op_ids
unconditionally so the enumeration is proven on every run, with no
served-op-id compare. **This exclusion differs from `vcd` above: a
committable spec _does_ exist — it just isn't ingestable.**

- **Excluded (9 op_ids: `POST:/csp/gateway/am/api/login`,
  `POST:/iaas/api/login`, `GET:/iaas/api/about`, `GET:/iaas/api/projects`,
  `GET:/deployment/api/deployments`,
  `GET:/deployment/api/deployments/{deployment_id}`,
  `GET:/blueprint/api/blueprints`, `GET:/catalog/api/admin/items`,
  `GET:/vco/api/about`).**
  What was checked: (1) **the five `/iaas` + `/deployment` + `/blueprint`
  + `/catalog` read paths** are served by the Apache-2.0
  [`vmware/vra-sdk-go`](https://github.com/vmware/vra-sdk-go) swaggers
  (`vra-iaas.json`, `vra-catalog-deployment.json`, `vra-blueprint.json`,
  tag `v0.6.5`) — but those are **Swagger 2.0**, which the ingest parser
  rejects by decision (#2090), so they are not operator-ingestable (hence
  the typed read core) and there is no OA3 artifact to route through
  `openapi_served_op_ids`. (2) **The two login endpoints** are outside
  vra-sdk-go entirely: `POST /iaas/api/login` is the IaaS token exchange
  (present in `vra-iaas.json`, but a POST the read-lane doesn't reconcile),
  and `POST /csp/gateway/am/api/login` is the **CSP identity service**,
  which no vra-sdk-go spec covers (CSP identity is a separate vIDM
  surface). So no single artifact can serve a reconcile authority for the
  full nine without false reds. (3) **`GET /vco/api/about`** (the
  version and build read of `vcfa.vra8.api_file.get`) is served by the
  Orchestrator inside the appliance, not by any Automation service; it is
  checked against the vendor's Orchestrator API reference (8.x on the
  vendor's site, 9.0 on the spec shelf) — no 8.18 API file exists. The
  documentation paths that read fetches (`/automation/api-docs`,
  `/automation-ui/api-docs`, `/vco/api/docs`, `/{service}/api/swagger`)
  are pinned apart, as paths no API file lists. **Residual risk, named**
  (the nsx lesson): this task ran no live probe of a vRA 8 appliance — live
  end-to-end verification against a vRA 8.x source appliance is the
  deferred tail (the same unit-tested-first posture `vcd` / `fleet-lcm`
  shipped with).
- **Strengthening (available, deferred):** unlike `vcd`, the read paths
  here _are_ served by a vendored Swagger 2.0 artifact, so the sibling
  `vcf-automation-9.0` lane's shelf-armed pattern applies — a
  `_swagger2_served_op_ids` extractor (the non-OpenAPI-artifact clause,
  already used for the VCFA tenant plane against `vra-iaas.json`) crossing
  the `/iaas` + `/deployment` + `/blueprint` + `/catalog` op_ids against
  the three vra-sdk-go swaggers, shelved under `vcfa-vra8-8.0/`. That layer
  skips when the shelf is unconfigured (the default sweep), so it was
  deferred in favour of the tested always-on manifest pin; the CSP + IaaS
  login POSTs stay excluded regardless.
- **Activation:** shelving the three vra-sdk-go swaggers under
  `vcfa-vra8-8.0/` and adding the served-set compare for the read paths
  (the login POSTs remain evidenced exclusions), or MEHO gaining a
  Swagger-2.0→OA3 ingest path (#2090) that makes the surface
  operator-ingestable as a generic connector.

### sddc-vcf5 — manifest-pin, Swagger-2.0-only (OA3 is VCF-9.0-net-new) (#3059)

The `sddc-vcf5` (VCF 5.x SDDC Manager) connector is the **legacy dual-impl**
of `product="sddc"` (initiative
[#3056](https://github.com/evoila/meho/issues/3056), task #3059; the modern
`sddc-rest` 9.x lane reconciles against the vendored OA3
`vmware/vcf-api-specs` `sddc-manager-openapi.json`). Its lane
(`backend/tests/test_connectors_sddc_vcf5_spec_reconcile.py`) is a
**manifest pin only** — it sweeps the eight hand-coded op_ids
unconditionally, no served-op-id compare. **Same shape as `vcfa-vra8`: a
committable spec exists for the modern generation, but not for 5.x.**

- **Excluded (8 op_ids: `POST:/v1/tokens` + `GET:/v1/{domains, clusters,
  hosts, vcenters, nsxt-clusters, tasks, sddc-managers}`).** What was
  checked: SDDC Manager 5.x publishes **only a Swagger 2.0** definition
  (appliance-served at `/ui/assets/spec/external/swagger.json`,
  non-conformant — missing `info.version`); **OpenAPI 3.x is a
  VCF-9.0-net-new deliverable** — `vmware/vcf-api-specs` is tagged
  `9.0.0.0` / `9.1.0.0` only (verified via the GitHub tags API), with **no
  5.x branch, tag, or file**. MEHO's ingest parser is OA3-only (#2090), so
  the 5.x surface is not operator-ingestable — hence the typed read core.
  There is no pinnable 5.x artifact (the only 5.x spec lives on each
  appliance, Swagger 2.0), so a served-op-id compare would have nothing to
  reconcile against. **Residual risk, named** (the nsx lesson): this task
  ran no live probe of a VCF 5.x appliance — live end-to-end verification
  (incl. the 5.2 `ipAddress`→`fqdn` schema drift) is the deferred tail, the
  same unit-tested-first posture `vcd` / `vcfa-vra8` shipped with.
- **Strengthening (available, deferred):** SDDC Manager's `/v1/*` **path**
  surface is stable since VCF 4.0, so these 5.x paths are the same shapes
  the modern `sddc_manager` (9.x) connector reads. A served-set check could
  arm the 5.x *paths* against the modern connector's already-vendored 9.x
  OA3 (`sddc-manager-openapi.json`) — path existence is version-stable even
  though the response *schemas* drift by point release. Deferred in favour
  of the tested always-on manifest pin.
- **Activation:** arming the shared `/v1/*` paths against the 9.x
  `sddc-manager-openapi.json` served set, or Broadcom publishing a 5.x OA3
  artifact (or MEHO gaining a Swagger-2.0→OA3 ingest path, #2090).

### vrops-vrops8 / vrli-vrli8 — subclass reuse, op-set drift guard (no new paths) (#3067/#3068)

The `vrops-vrops8` (vROps 8.x) and `vrli-vrli8` (vRLI 8.x) connectors are
**legacy dual-impls** of `product="vrops"` / `product="vrli"` (initiative
[#3056](https://github.com/evoila/meho/issues/3056), tasks #3067/#3068) —
but unlike the standalone legacy connectors above (`vcd`, `vcfa-vra8`,
`sddc-vcf5`), they are **thin subclasses** of their modern siblings
(`vrops-rest` / `vrli-rest`). The 8.x REST surface is identical to 9.x (the
vROps Suite API `/suite-api/api/*` is stable since 6.6/7.0; the vRLI
`/api/v2/*` surface shipped in vRLI 8.0), so the subclass **inherits every
hand-coded path from the modern connector and adds none of its own.**

The consequence for this standard: **there is nothing new to pin.** The
paths these impls dispatch are the modern connectors' constants, already
covered by the modern lanes —
`test_connectors_vcf_operations_spec_reconcile.py` **arms** them against the
pinned `vcf-operations-9.0` OpenAPI 3.0 served set (`vmware/vcf-api-specs`),
and `test_connectors_vcf_logs_spec_reconcile.py` covers the vRLI surface.
Path existence is version-stable across the 8.x↔9.x boundary, so the modern
9.x served-set assertion transitively arms the 8.x impls' paths.

- **The subclass lane is an op-set drift guard, not a path pin.**
  `test_connectors_vrops8_spec_reconcile.py` /
  `test_connectors_vrli8_spec_reconcile.py` (parse-only, always-on) assert
  (a) the 8.x impl reuses **exactly** the modern typed op-set verbatim —
  vROps `{liveness, alert.list, resource.query, resource.stats}`, vRLI
  `{event.query}` — so a future 9.x-only typed op cannot silently inherit
  into the 8.x surface (the registrar reuses the modern tuple) without a
  conscious 8.x-applicability review; and (b) the subclass introduces **no**
  `_*_PATH` constants of its own, so nothing un-reconciled can slip in
  behind the "no new paths" claim.
- **Evidenced exclusion (moot for path coverage).** Neither product
  publishes a committable 8.x spec — vROps 8.x serves only a **per-instance
  Swagger 2.0** document (`/suite-api/doc/v2/api-docs`); vRLI 8.x publishes
  no downloadable spec at all (a per-appliance runtime Swagger UI at
  `/rest-api`, VMware's own archived client hand-coded). MEHO's ingest is
  OA3-only (#2090), so neither 8.x surface is operator-ingestable — hence
  the reuse of the modern **typed** cores. But because the shared paths are
  already armed against the modern 9.x served sets, the absence of an
  8.x-specific spec costs no path coverage here.
- **Residual risk, named:** no live 8.x appliance was dialled — the 8.x
  scheme delta (vROps presents the pre-9.x `vRealizeOpsToken`) and the
  inherited handlers are unit-tested end-to-end (respx), and live
  verification is the deferred tail, the same posture `vcd` / `vcfa-vra8` /
  `sddc-vcf5` shipped with. One vROps-specific edge (the #3067 review's top
  finding): the inherited fingerprint stores `versions/current`'s
  `releaseName` raw, so `vrops-vrops8` resolution depends on it being PEP
  440-parseable — a non-parseable value falls back *open* to the modern
  wildcard (wrong `OpsToken` scheme). Observed `releaseName` is always
  dotted-numeric; the open-fallback limitation + the operator escape hatch
  (pin `version` / `preferred_impl_id`) are pinned in
  `test_connectors_vrops8_dual_impl_resolution.py`, and confirming the live
  format is folded into the deferred live-verify.
- **Activation:** if the two impls ever *diverge* from their siblings
  (an 8.x-only path or a forked op-set), that new hand-coded surface must
  ship its own served-set (or manifest-pin) lane at that point — the op-set
  drift guard is what surfaces the divergence.

### azure-arm-2026.10 — the public Retail Prices API is excluded (no spec exists) (#5088)

The connector and its check file are part of evoila's enterprise pack, see
[the decision](2026-11-06-microsoft-estate-connectors-leave-the-public-tree.md).
The text below is the record of how the check was made.

The Azure connector's lane (`backend/tests/connectors/azure/test_connectors_azure_spec_reconcile.py`)
compares every `*_PATH` constant of `connectors/azure/_paths.py` with the
pinned Azure Resource Manager spec files. One call of the connector is not
an Azure Resource Manager call: `azure.price.list` reads the public Azure
Retail Prices API at `https://prices.azure.com/api/retail/prices`. It needs
no login, and MEHO sends it no token.

- **Excluded (1 URL: `GET https://prices.azure.com/api/retail/prices`).**
  What was checked, on 2026-10-27: (1) a GitHub code search of
  [`Azure/azure-rest-api-specs`](https://github.com/Azure/azure-rest-api-specs)
  for `api/retail/prices` and for `prices.azure.com` found no file; (2)
  Microsoft documents the API only on a conceptual page
  (<https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices>),
  with no API description file; (3) the manifest of the pinned
  `azure-arm-2026.10` shelf records it as an API with no spec. So no file
  can serve as the reference for this URL.
- **How the lane stays honest about it.** The address is a full-URL
  constant (`RETAIL_PRICES_URL`), not a `*_PATH` constant, so the lane does
  not sweep it and cannot fail on it. Its API version is
  `RETAIL_PRICES_API_VERSION`. Unit tests in
  `backend/tests/connectors/azure/test_connectors_azure_cost.py` pin what the lane cannot:
  the host and path, the query MEHO builds, the next-page rule (only the
  `$skip` number is read from Azure's link), and that no request to the
  host carries an `Authorization` header.
- **Residual risk, named:** without a spec, a change to the API's answer
  shape shows up only in a live call (the connector's lab proof).
- **Activation:** Microsoft publishing an API description file for the
  Retail Prices API. Then the file goes on the shelf, the constant becomes
  a `*_PATH` on the lane, and this entry is withdrawn.

### entra-graph-1.0 — spec exists but is too big for the shelf; check ships skipping (#5097)

The connector and its check file are part of evoila's enterprise pack, see
[the decision](2026-11-06-microsoft-estate-connectors-leave-the-public-tree.md).
The text below is the record of how the check was made.

The `entra-graph-1.0` connector (product `entra`) calls Microsoft Graph
v1.0 with eight hand-written `GET` paths. Microsoft publishes an OpenAPI
3.0 file for all of Graph v1.0, so a spec exists. It is not on the shelf
yet only because of its size. The check file ships now and skips until the
file is there.

- **Check file:** `backend/tests/test_connectors_entra_spec_reconcile.py`.
  It reads the `*_PATH` constants of `connectors/entra/_paths.py` live,
  gives each one its HTTP method (all `GET`), and fails when a constant has
  no method. These tests run always. The compare test reads
  `entra-graph-1.0/openapi.yaml` from the shelf and skips while it is
  missing. It reads the file with a YAML loader itself (not with MEHO's
  spec ingest, whose size limit is 20 MiB), puts the `servers[0].url`
  prefix `/v1.0` in front of every spec path, and ignores parameter names
  (`{group-id}` in the spec, `{group_id}` in the connector).
- **What was checked (2026-10-28).** The file
  `openapi/v1.0/openapi.yaml` in
  [`microsoftgraph/msgraph-metadata`](https://github.com/microsoftgraph/msgraph-metadata)
  (MIT license) at commit `29d027ab701b8d16c5fafc8cee31bb22d29eecad`
  (the last commit that changed the file, 2026-10-20). Size 44,457,302
  bytes, sha256
  `69de68b2c895bc608a58229e662e2b3eeb23524385516afc250ff0b8f165ff29`,
  OpenAPI 3.0.4, 11,582 paths, server `https://graph.microsoft.com/v1.0`.
  All eight paths are in it with a `get` operation: `/organization`,
  `/users`, `/groups`, `/groups/{group-id}/members/$count`,
  `/roleManagement/directory/roleAssignments`,
  `/roleManagement/directory/roleDefinitions`, `/applications`,
  `/servicePrincipals`. The compare test passed against this file with
  `MEHO_CONSUMER_DOCS_ROOT` pointed at a local folder that held it.
- **Why it is not pinned.** About 44 MB for eight paths. That is far more
  than any other shelf file, and every CI job would check it out. A trimmed
  copy is possible but needs its own provenance note.
- **Residual risk, named.** Until the file is on the shelf, CI does not
  compare a new or renamed path with Graph. The always-on tests still make
  sure every new `*_PATH` constant gets a method and shows up in the pinned
  list, so a change cannot slip past the check without an edit here.
- **Activation:** the file, or a trimmed copy of it with a provenance note
  (source commit and sha256), lands on the shelf at
  `entra-graph-1.0/openapi.yaml`. The activating task runs the extension
  mechanics above (CI checkout widened, provenance recorded) and the
  compare test then runs for real.

### phpipam-rest-1.x — no API file exists; the check pins the list (#5070)

The `phpipam-rest-1.x` connector (product `phpipam`) calls the phpIPAM REST
API with eleven hand-written path constants (thirteen `METHOD:/path` pairs).

- **Check file:** `backend/tests/test_connectors_phpipam_spec_reconcile.py`.
  It reads the `*_PATH` constants of `connectors/phpipam/_paths.py` live,
  gives each one its HTTP methods, and pins the full `METHOD:/path` list. It
  also checks that every path is in the reference list in the docstring of
  `_paths.py`. All tests run always; there is no compare test.
- **What was checked (2026-10-29).** phpIPAM documents its API only as web
  pages: the API reference (<https://phpipam.net/api/api_reference/>) and
  the API documentation (<https://phpipam.net/api/api_documentation/>),
  which describe phpIPAM 1.8.2. Neither links an OpenAPI, Swagger or other
  API description file, and the phpIPAM source at tag `v1.8.2`
  (<https://github.com/phpipam/phpipam>) has none either: the API is served
  by the PHP controllers in `api/controllers/`. Every path the connector
  uses was checked against the reference page and against the controller
  that serves it (`Subnets.php`, `Addresses.php`, `User.php`), including
  the answer codes the connector relies on (404 for "nothing found", 409 for
  a taken address, 201 for a created address). One address is read with
  `GET /subnets/{subnet_id}/addresses/{ip}/`, not with
  `GET /addresses/{ip}/{subnet_id}/`: in 1.8.2 the second call finds only the
  first address row of a subnet (`Addresses.php` filters on an `ip` field that
  the cache in `class.Common.php` fills in only for that row). The
  `DELETE /addresses/{ip}/{subnet_id}/` call looks the address up by its value
  and works for every row.
- **Residual risk, named.** Without an API file, a renamed path or a changed
  answer in a later phpIPAM release shows up only in a live call (the
  connector's lab proof). The pinned list makes sure every path change in
  MEHO is made on purpose.
- **Activation:** phpIPAM publishing an API description file. Then the file
  goes on the shelf, the check gets a compare test, and this entry is
  withdrawn.

### installer-cb-5.0 — no API file for Cloud Builder 5.x; the check uses the reference lists (#4469)

The `installer-cb-5.0` connector (Cloud Builder 5.0 to 5.2, product
`installer`) sends ten `METHOD:/path` calls under `/v1/sddcs`.

- **Check file:** `backend/tests/test_connectors_vcf_cloud_builder_spec_reconcile.py`.
  It reads the call sets of `vcf_cloud_builder/typed_reads.py` and
  `typed_writes.py` live and pins them (always runs). When the shelf is
  there, it checks every call against the reference list of each version:
  `cloud-builder-5.0` (5.0.0), `cloud-builder-5.1` (5.1.0, 5.1.1) and
  `cloud-builder-5.2` (5.2.0 to 5.2.4). CI checks out the three folders and
  fails when a list is missing.
- **What was checked (2026-10-19, on the shelf).** Broadcom publishes no
  OpenAPI or Swagger file for VCF 5.x: the "Related Resources" page of each
  version of the VMware Cloud Foundation API reference
  (<https://developer.broadcom.com/xapis/vmware-cloud-foundation-api/5.2.0/>)
  offers no download, and `vmware/vcf-api-specs` has 9.x tags only. The
  shelf lists are made from the vendor's operation index and operation
  pages, section "Sddc" (the Cloud Builder calls). One finding changed the
  connector: `GET /v1/system/appliance-info` (the Installer's version call)
  is in no 5.x list, so the connector reads the version from
  `GET /v1/sddcs/about`.
- **Residual risk, named.** The lists hold paths, not schemas. A field that
  differs by patch release shows up only in a live call (the separate lab
  proof).
- **Activation:** Broadcom publishing a 5.x API file. Then the file goes on
  the shelf next to the lists and the check compares against it.

### idb-wsa-3.3 and idb-rest-9.0 — no API file exists; the check pins the list (#4508)

The `idb` connectors (Workspace ONE Access 3.3 and VCF Identity Broker 9.x)
call twelve hand-written path constants (twelve `METHOD:/path` pairs).

- **Check file:** `backend/tests/test_connectors_idb_spec_reconcile.py`. It
  reads the `*_PATH` constants of `connectors/idb/_paths.py` live, gives each
  one its HTTP method, and pins the full `METHOD:/path` list. It also checks
  that every path is in the reference list in the docstring of `_paths.py`.
  All tests run always; there is no compare test.
- **What was checked (2026-10-31).** Identity Broker documents its API only
  as web pages (<https://developer.broadcom.com/xapis/vmware-identity-broker/latest/>);
  no API file is linked. The token, `properties`, OpenID discovery and SCIM
  search paths were checked against its operation index. For Workspace ONE
  Access 3.3 no API reference exists. The login and SCIM search paths match
  the archived Identity Manager swagger file (`apidocs/swagger.json` in
  `omnissa-archive/idm`, not tied to 3.3). The identity provider and
  directory list paths come from the VMware PowerCLI example module
  `VMware.WorkspaceOneAccess`, the health path from the Identity Manager 3.3
  monitoring docs, and the directory sync path only from community
  write-ups. The decision record
  `docs/decisions/2026-10-23-identity-broker-connector.md` lists them.
- **Residual risk, named.** The Workspace ONE Access directory, identity
  provider and sync calls are not in any API reference. A wrong path or body
  shows up only in the lab proof. The pinned list makes sure every path change
  in MEHO is made on purpose.
- **Activation:** a vendor API file for either product. Then the file goes on
  the shelf, the check gets a compare test, and this entry is withdrawn.

### freeipa-jsonrpc-4.x — command list exists, GPL-3.0, so it lives on the shelf; check ships skipping (#5357)

The `freeipa-jsonrpc-4.x` connector (product `freeipa`) calls FreeIPA's
JSON-RPC API. It has no HTTP paths per operation: every call is
`POST /ipa/session/json` with an IPA command name in the body. So the check
compares command names, not paths. FreeIPA publishes the contract of each
release in `API.txt`, one block per command. The file is GPL-3.0 licensed
(FreeIPA's license), so it is not copied into this Apache-2.0 repository.
It goes on the private spec shelf, and the check ships now and skips until
the file is there.

- **Check file:** `backend/tests/test_connectors_freeipa_spec_reconcile.py`.
  It reads the `*_COMMAND` constants of `connectors/freeipa/rpc.py` live and
  pins the set (17 commands on 2026-10-29; 34 since the write commands
  were added), with the login and JSON paths. These tests run
  always. The compare test reads `freeipa-4.13.4/API.txt` from the shelf,
  takes every `command: <name>/<version>` line, and skips while the file is
  missing.
- **What was checked (2026-10-29).** `API.txt` at the tag `release-4-13-4`
  of [`freeipa/freeipa`](https://github.com/freeipa/freeipa) (commit
  `ad8e56f5cc414fcaf54b468ebbc629192414a623`, tagged 2026-09-07). Size
  361,558 bytes, sha256
  `bcd63e5b9c31a1142345dbabe1b416676db3ef1cc2d5c51ffd5311dc347666f8`,
  506 commands, API version 2.257. All 17 commands are in it. The compare
  test passed against this file with `MEHO_CONSUMER_DOCS_ROOT` pointed at a
  local folder that held it.
- **Residual risk, named.** Until the file is on the shelf, CI does not
  compare a new or renamed command with FreeIPA. The always-on manifest test
  still makes sure every new `*_COMMAND` constant shows up in the pinned
  list, so a change cannot slip past the check without an edit here.
- **Activation:** the file lands on the shelf at `freeipa-4.13.4/API.txt`,
  with its source commit and sha256. The compare test then runs for real.

## Red lane = finding (the protocol)

A red lane on first run against the real shelf is **the guard working**,
not harness noise — #2944 anticipated it verbatim ("a shelf-backed red
is the guard surfacing a real finding … not a reason to withhold the
guard") and #2970 confirmed it at 11/13. The protocol, per finding:

1. **Never invent a path.** Every repoint must target a path the pinned
   spec actually serves — grep the shelf's `*.paths.txt` / the spec
   itself; the assert's near-miss hints are leads, not answers.
2. **Mechanical fixes land in the same PR** (typo, plural/singular,
   renamed segment), one per-op decision with rationale in the PR body
   — the #2970 shape.
3. **Design-level repoints split into a fix task** (e.g. the surface
   only exists on another API family, as when #2970 moved snapshot /
   maintenance / DRS surfaces from REST to vi-json): the lane PR
   documents the red, the fix task re-points, the lane merges green
   after it.
4. **Never merge red.** Both reconcile-lane hosts are required
   merge-gate jobs; a red lane on `main` turns every PR red.

## Consequences

- The five vcenter lanes are unchanged in behavior: same env-var
  priority, same skip reason, same CI wiring (`_vcenter_spec.py` keeps
  its public API and explicit/legacy env vars; only its shelf-root
  branch delegates to the shared resolver).
- New-connector reviews gain a checkable rule: a PR adding a hand-coded
  `METHOD:/path` literal for a shelf-pinned product must extend that
  product's lane (or the lane's introspection must already sweep it in).
- The example lane doubles as the harness's CI-armed integration proof:
  it runs against the real `keycloak-26.3` shelf on every same-repo PR.

## References

- Harness: `backend/tests/_spec_shelf.py`; example lane:
  `backend/tests/test_spec_shelf_example_lane.py`; harness unit tests:
  `backend/tests/test_spec_shelf_harness.py`.
- Lane pattern of record:
  `backend/tests/test_connectors_vmware_rest_composites_l2_ingest_reconcile.py`
  (#2944); findings precedent #2970.
- Shelf provisioning, licensing record, secret runbook:
  [`vendor-spec-ci-provisioning.md`](vendor-spec-ci-provisioning.md).
- Initiative: [#2979](https://github.com/evoila/meho/issues/2979)
  (per-vendor lanes #2981-#2993).
