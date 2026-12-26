# Vendor vCenter spec-shelf in CI — licensing record + provisioning runbook (decision)

**Status:** **signed off** (see "Signoff of record" below, completed
2026-08-17). The CI wiring shipped **disarmed**: nothing is fetched until a
repository admin provisions the `SPEC_SHELF_TOKEN` secret. With this signoff
and the "Known findings" fix merged on `main` (#2970 / PR #2974,
`6938222c`), provisioning is unblocked per the runbook below.
**Superseded in part by:** [own connectors leave the public tree](2026-10-28-own-connectors-leave-the-public-tree.md). The five vCenter lanes, `_vcenter_spec.py` and the VMware extension sections below left this repository in 0.44.0, with the VMware connectors. The secret, the shelf checkout and the non-VMware extensions stay here. The shelf folders CI fetches are listed in `ci/spec-shelf/`. The shelf resolver is `backend/tests/_spec_shelf.py`.
**Date:** 2026-08-17
**Task:** [#2949](https://github.com/evoila/meho/issues/2949) (split out of
[#2944](https://github.com/evoila/meho/issues/2944) precisely because this is a
licensing + secret-provisioning decision, not a code-only change)

## The matter this records

Five CI test lanes validate MEHO's OpenAPI ingest and op_id reconciliation
against the **real** pinned vSphere OpenAPI specs:

- `backend/tests/acceptance/test_g07_vsphere_canary.py` — the G0.7 vSphere
  ingest + dispatch canary
- `backend/tests/integration/test_operations_ingest_vcenter.py` — real-spec
  `vcenter.yaml` ingest
- `backend/tests/integration/test_operations_ingest_vi_json.py` — real-spec
  `vi-json.yaml` ingest
- `backend/tests/acceptance/test_portgroup_audit_op_id_reconcile.py` — the
  #1602 read-side audit reconcile
- `backend/tests/test_connectors_vmware_rest_composites_l2_ingest_reconcile.py`
  — the #2944 write-composite `_SUB_OPS_*` real-spec reconcile guard

The specs (`vcenter.yaml` ~961 paths, `vi-json.yaml` ~2,195 paths) are
**Broadcom/VMware vendor-licensed** and deliberately **not** committed to this
public repo — they live in the operator's private spec-shelf (a private
consumer repo, `docs/vcenter-9.0/`; see
`backend/tests/acceptance/_vcenter_spec.py`). Consequence: every one of the
five lanes `pytest.skip()`s in CI, so a shape-correct-but-nonexistent path (a
typo, a renamed endpoint, a wrong API version) sails through CI and only fails
against a live vCenter.

#2949 wires a **secret-gated fetch** of the spec-shelf into
`.github/workflows/ci.yml` so the lanes run on same-repo PRs. Whether fetching
the vendor-licensed specs into an ephemeral CI job is within the license is a
**legal/maintainer call**. This ADR records the technical facts and rationale
and **routes** that question — it does not decide it. Precedent for this
pattern: [`shipped-spec-provenance.md`](shipped-spec-provenance.md) and
[`jsonflux-license.md`](jsonflux-license.md).

## What CI does with the specs (technical facts)

- **Source.** The operator's private consumer repo
  (verified private), directory `docs/vcenter-9.0/` only, fetched via
  `actions/checkout` with a cone-mode sparse checkout + `filter: blob:none` —
  the runner materialises the shelf directory (~18 MB), not the whole repo.
- **Destination.** The ephemeral runner workspace of an ARC (Actions Runner
  Controller) pod on an internal CI cluster. The pod — including the
  workspace and the fetched specs — is destroyed when the job ends.
- **Use.** Read-only input to pytest: the lanes parse the specs
  (`operations.ingest.parse_openapi`) and assert that every declared op_id /
  sub-op path exists in the real spec. Nothing transforms or re-publishes the
  content.
- **Never redistributed.** The specs are never committed to the public repo
  tree; never uploaded as build artifacts (the `upload-artifact` steps in
  `ci.yml` enumerate exact coverage files only — `backend/coverage.xml`,
  `cli/coverage.out`); never printed to logs (the workflow's verify step
  prints file *presence* only; the tests print pass/skip/fail counts).
  `persist-credentials: false` keeps the checkout token out of the clone's
  git config.
- **Audience.** Same-repo PRs, pushes to `main`, and merge-queue runs only.
  Fork PRs never execute these jobs (job-level
  `head.repo.full_name == github.repository` guard) **and** GitHub withholds
  Actions secrets from fork-PR runs regardless — two independent layers.
  Dependabot-triggered runs read the separate Dependabot secret store, where
  this secret is deliberately not mirrored, so the fetch step skips there too.
- **Degraded mode.** When the secret is absent — the shipped state until the
  signoff below is completed — the fetch step skips and the five lanes
  `pytest.skip()` exactly as they did before #2949. The wiring is inert
  without a human provisioning act.

## Rationale (why fetch at all)

1. **The guard only has teeth against the real spec.** The in-tree fixture
   variants of these lanes prove op_id *shape*, not real-spec *path
   existence* (the gap #2944 documented). Only the vendor's own
   `vcenter.yaml` / `vi-json.yaml` can answer "does this path actually exist
   in vCenter 9.0?" on every PR.
2. **Strictly weaker exposure than the already-recorded shipped-spec
   question.** [`shipped-spec-provenance.md`](shipped-spec-provenance.md)
   records the reproduction of vendor *interface names* inside shipped
   Apache-2.0 files. This ADR's mechanism reproduces **nothing**: the vendor
   content stays in the private shelf and an ephemeral runner; the public
   repo gains only a fetch instruction and a secret name.
3. **Minimal credential.** The secret is a fine-grained PAT scoped to
   read-only Contents on the single private shelf repo — it can read that
   repo and do nothing else anywhere.

## Known findings at recording time (activation prerequisite)

Running the five lanes locally against the real shelf (2026-08-17, the
#2949 verification run) surfaced real findings — the exact defect class the
guard exists to catch, anticipated verbatim by #2944 ("a shelf-backed red is
the guard surfacing a real finding … not a reason to withhold the guard"):

- `test_portgroup_audit_op_id_reconcile.py` — **red**: `_OP_LIST_DVS =
  "GET:/vcenter/network/distributed-switches"`
  (`connectors/vmware_rest/composites/_read.py`) is not served by the real
  `vcenter.yaml` (the only distributed-switch paths are under
  `/vcenter/namespace-management/…`).
- `test_connectors_vmware_rest_composites_l2_ingest_reconcile.py` — **red**:
  ten `_SUB_OPS_*` REST op_ids in `composites/_write.py` reference paths the
  real `vcenter.yaml` does not serve:
  `GET:/vcenter/cluster/{cluster}/drs/recommendations`,
  `GET:/vcenter/cluster/{cluster}/host`, `GET:/vcenter/vm/{vm}/snapshot`,
  `PATCH:/vcenter/host/{host}/maintenance?action=enter`,
  `PATCH:/vcenter/host/{host}/maintenance?action=exit`,
  `PATCH:/vcenter/vm/{vm}/network`, `POST:/vcenter/host/{host}?action=patch`,
  `POST:/vcenter/network/dvs/{dvs}?action=remove_host`,
  `POST:/vcenter/vm-template/library-items?action=deploy`,
  `POST:/vcenter/vm/{vm}/snapshot/{snap}?action=revert`.
- The other three lanes are green against the real shelf (the vi-json
  ingest lane after #2949's one-line lane repair — its pre-existing
  `Path.startswith` bug had made it un-runnable, masked by the permanent
  skip).

**Why this gates provisioning:** both red lanes run inside **required**
merge-gate jobs (`Python (ruff + mypy + pytest)` /
`Python (integration testcontainers)`). Provisioning the secret before the
product-code findings are fixed would turn CI red for **every** PR. The
follow-up fix (re-point the affected composites at op_ids the pinned specs
actually serve — likely their vi-json / vim analogues) must merge first.

## Provisioning runbook (repo admin; do NOT execute before signoff)

1. **Complete the Signoff of record below** (or link the attestation
   comment from #2949). Provisioning the secret is the act that arms the
   fetch; it must not precede the signoff.
2. **Confirm the "Known findings" above are fixed on `main`** (the
   follow-up task re-pointing the affected `_SUB_OPS_*` / `_OP_LIST_DVS`
   op_ids), then pre-verify the **full** five-lane set locally against
   the shelf, on a machine with Docker available (the g07 canary's
   dispatch tests need containers — a sandbox without Docker
   under-verifies exactly the subset CI will run):

   ```bash
   cd backend && MEHO_CONSUMER_DOCS_ROOT=<shelf>/docs uv run pytest \
     tests/acceptance/test_g07_vsphere_canary.py \
     tests/integration/test_operations_ingest_vcenter.py \
     tests/integration/test_operations_ingest_vi_json.py \
     tests/acceptance/test_portgroup_audit_op_id_reconcile.py \
     tests/test_connectors_vmware_rest_composites_l2_ingest_reconcile.py
   ```

   This must be green before the secret exists — both reconcile lanes
   sit inside required merge-gate jobs, so every PR's checks go red the
   moment the secret lands otherwise.
3. **Mint the credential** — recommended shape: a **fine-grained PAT**
   - Resource owner: the organisation that owns the shelf repo
   - Repository access: *Only select repositories* →
     the shelf repo only
   - Permissions: **Contents: Read-only** (Metadata: Read is implied)
   - Expiration: per org policy; record the rotation date. On rotation,
     repeat step 4 with the new token — no workflow change needed.

   Alternative shape: a read-only **deploy key** on the shelf repo. That
   requires a one-line workflow change (swap `token:` for `ssh-key:` in the
   two "Checkout vendor spec-shelf" steps of `ci.yml`) and SSH
   egress from the runner pool; the PAT/HTTPS shape is the shipped default
   because the runners' 443 egress is already proven.
4. **Set the secret** on the public repo (interactive paste — keep the token
   out of shell history):

   ```bash
   gh secret set SPEC_SHELF_TOKEN --repo evoila/meho
   ```

5. **Verify activation.** Re-run CI on any open same-repo PR (or push a
   no-op branch). Expect:
   - the "Checkout vendor spec-shelf" and "Verify spec-shelf
     provisioned the pinned specs" steps run (not skipped) and pass
     in both `Python (ruff + mypy + pytest)` and
     `Python (integration testcontainers)`;
   - the five lanes above **run, not skip** — the skip reason string
     `"vCenter OpenAPI spec not configured"` (and the
     `test_operations_ingest_vcenter.py` variant `"vcenter.yaml
     unavailable"`) no longer appears in the pytest output.
6. **Do not mirror the secret into the Dependabot secret store.** Dependabot
   PRs gain nothing from the spec lanes; least exposure wins.

## Signoff of record

**This section is deliberately left for a human (legal / maintainer) to
complete.** This ADR records the facts above and routes the question —
*fetching the Broadcom/VMware vendor-licensed vSphere OpenAPI specs from the
operator's private spec-shelf into ephemeral CI jobs, never committed, never
in artifacts or logs* — for the signoff of record. It does **not** assert a
legal conclusion.

- **Reviewer:** the maintainer/operator
- **Date:** 2026-08-17
- **Determination:** Attestation that the ephemeral CI use recorded above is
  acceptable under the operator's vendor license — fetching the pinned
  vSphere OpenAPI specs from the private spec-shelf into ephemeral same-repo
  CI jobs, under the conditions in "What CI does with the specs" (sparse
  read-only checkout, workspace destroyed at job end, never committed, never
  in artifacts or logs, secret withheld from fork PRs and the Dependabot
  store).
- **Attestation link:**
  <https://github.com/evoila/meho/issues/2949#issuecomment-5316438336>

Until this section is completed, the question stands as **recorded and
routed**, not resolved — and the `SPEC_SHELF_TOKEN` secret must not be
provisioned.

### Extension: sddc-manager / sddc-manager-9.0 (#2982)

The same secret-gated checkout additionally fetches the shelf's
`docs/sddc-manager-9.0/` directory (`sddc-manager-openapi.json`, OpenAPI
3.0.1, ~1.6 MB, 280 paths) for the sddc-manager reconcile lane
(`backend/tests/test_connectors_sddc_manager_spec_reconcile.py`), under
the identical ephemeral-use conditions recorded above (sparse read-only
checkout, workspace destroyed at job end, never committed, never in
artifacts or logs, secret withheld from fork PRs and the Dependabot
store). No vendor-license attestation is needed for this extension: the
spec is published by VMware in the **public, Apache-2.0**
[`vmware/vcf-api-specs`](https://github.com/vmware/vcf-api-specs) repo
(pinned at `85151f6b`, retrieved 2026-04-29) — the provenance note of
record is the shelf's `sddc-manager-9.0/MANIFEST.md`, per the
OSS-licensed-spec form in
[`spec-reconcile-guards-standard.md`](spec-reconcile-guards-standard.md)'s
extension mechanics.

### Extension: sddc-manager / sddc-manager-9.1 (#3497)

The same secret-gated checkout additionally fetches the shelf's
`docs/sddc-manager-9.1/` directory (`sddc-manager-openapi.json`, OpenAPI
3.0.1, `info.version 9.1.0.0`, ~1.8 MB, 320 paths) for the **9.1**
sddc-manager write-path reconcile lane
(`backend/tests/test_connectors_sddc_manager_91_spec_reconcile.py`),
under the identical ephemeral-use conditions recorded above (sparse
read-only checkout, workspace destroyed at job end, never committed,
never in artifacts or logs, secret withheld from fork PRs and the
Dependabot store). No vendor-license attestation is needed for this
extension: the spec is published by VMware in the **public, Apache-2.0**
[`vmware/vcf-api-specs`](https://github.com/vmware/vcf-api-specs/blob/3949fc33339fc5ea1b77eadb258f1cf49aa88e26/specifications/sddc-manager/sddc-manager-openapi.json)
repo (pinned at `3949fc33`, retrieved 2026-08-20 — matching the VCF 9.1
estate the curated workload-domain write ops are authored for) — the
provenance note of record is the shelf's `sddc-manager-9.1/MANIFEST.md`,
per the OSS-licensed-spec form in
[`spec-reconcile-guards-standard.md`](spec-reconcile-guards-standard.md)'s
extension mechanics (the sibling `sddc-manager-9.0` OSS precedent above).
The **9.0** lane (#2982) is retained unchanged — a 9.1 target resolves to
the same `sddc-rest-9.0` connector (range `>=9.0,<10.0`; no path was
removed 9.0 → 9.1), so the connector's read paths stay guarded against
`sddc-manager-9.0` while the new write paths are guarded against
`sddc-manager-9.1`. **Sequencing:** the spec already ships on the shelf
(earlier consumer-repo PRs), so this extension arms with **no new
consumer-repo PR** — this repo change adds only the sparse-checkout
widening (`docs/sddc-manager-9.1` in both Python jobs' checkout list +
fail-loud verify step) and the lane.

### Signoff extension — NSX (nsx-9.0, 2026-08-18, #2981 / PR #3007)

The nsx spec-reconcile lane
(`backend/tests/test_connectors_nsx_spec_reconcile.py`) arms against
two additional vendor-licensed artifacts, fetched by the **same**
secret-gated sparse checkout (widened to `docs/nsx-9.0`; same
`SPEC_SHELF_TOKEN`, no new secret) under the **same** ephemeral-use
conditions recorded in "What CI does with the specs" above:

- **What is fetched:** the shelf's `docs/nsx-9.0/` directory (~33 MB)
  — `nsx_api.json` + `nsx_policy_api.json` (NSX Manager / Policy API
  Swagger 2.0 documents, **served by the licensed NSX manager
  appliance itself** at the vendor-documented
  `GET /api/v1/spec/openapi/…` endpoints; fetched 2026-08-18 from the
  operator's lab manager, NSX 9.1.0.0.25318225, session-auth) plus
  their deterministic OpenAPI 3.0 conversions
  (`*.openapi3.json`, the files the lane parses) and sidecars.
  Provenance, sha256, and the conversion recipe: the shelf's
  `nsx-9.0/MANIFEST.md`.
- **Same conditions:** read-only pytest input on an ephemeral ARC
  runner destroyed at job end; never committed to this public repo;
  never in build artifacts or logs (the verify step prints file
  presence only); secret withheld from fork PRs and the Dependabot
  store; `persist-credentials: false`.
- **Provenance difference vs vSphere, recorded for the reviewer:**
  the vSphere specs are vendor-*published* (public
  `vmware/vcf-api-specs`); the NSX specs are vendor-*served* — NSX
  publishes no public artifact, and each licensed manager serves its
  own spec to its authenticated operators. The shelf copy is the
  operator's lawful fetch from the operator's own licensed appliance,
  handled thereafter identically to the vSphere specs.

**Attestation for the NSX extension:** completed (mirrors the #2949
flow — attestation comment linked below).

- **Reviewer:** the maintainer/operator
- **Date:** 2026-08-18
- **Determination:** Attestation that fetching the pinned NSX
  manager-served OpenAPI specs from the private spec-shelf into
  ephemeral same-repo CI jobs, under the conditions above, is
  acceptable under the operator's vendor license. The specs were
  obtained from the operator's own lab NSX manager — same conditions
  as the 2026-08-17 vSphere determination.
- **Attestation link:**
  <https://github.com/evoila/meho/issues/2981#issuecomment-5329188426>

**Wave-3 blanket determination:** the attestation comment above also
records a standing blanket for the remaining wave-3 vendor-spec pins
(initiative #2979 — e.g. vcf-automation-9.0, vcf-operations-9.0,
hetzner-robot-2026-04, and any further vendor spec pinned to the
operator's shelf for reconcile lanes) under identical conditions.
Future lane tasks record a reference to that comment here instead of
obtaining a fresh attestation; OSS-licensed specs continue to use the
provenance-note form and need no attestation.

### Extension: vcf-automation / vcf-automation-9.0 (#2983)

The same secret-gated checkout additionally fetches the shelf's
`docs/vcf-automation-9.0/` directory (~3 MB; the lane parses
`swagger-vra-sdk-go-v0.6.5/vra-iaas.json`, the tenant-plane IaaS API
Swagger 2.0 document, 143 paths) for the vcf-automation reconcile lane
(`backend/tests/test_connectors_vcf_automation_spec_reconcile.py`),
### Extension: vcf-operations / vcf-operations-9.0 (#2984)

The same secret-gated checkout additionally fetches the shelf's
`docs/vcf-operations-9.0/` directory (~5 MB) for the vcf-operations
reconcile lane
(`backend/tests/test_connectors_vcf_operations_spec_reconcile.py`),
under the identical ephemeral-use conditions recorded above (sparse
read-only checkout, workspace destroyed at job end, never committed,
never in artifacts or logs, secret withheld from fork PRs and the
Dependabot store). No vendor-license attestation is needed for this
extension: the spec is vendored by VMware in the **public, Apache-2.0**
[`vmware/vra-sdk-go`](https://github.com/vmware/vra-sdk-go) repo
(pinned at tag `v0.6.5`, commit `a886fc67`, retrieved 2026-04-30) — the
provenance note of record is the shelf's
`vcf-automation-9.0/MANIFEST.md`, per the OSS-licensed-spec form in
[`spec-reconcile-guards-standard.md`](spec-reconcile-guards-standard.md)'s
extension mechanics. The provider (cloudapi / classic `/api/*`) plane
pins nothing because nothing pinnable exists — that half of the lane is
the evidenced exclusion recorded in the standard doc's
`vcf-automation-9.0` entry.
extension: the core (vROps Suite API) spec is published by VMware in
the **public, Apache-2.0**
[`vmware/vcf-api-specs`](https://github.com/vmware/vcf-api-specs) repo
(pinned at `85151f6b`, retrieved 2026-04-29) — the provenance note of
record is the shelf's `vcf-operations-9.0/MANIFEST.md`, per the
OSS-licensed-spec form in
[`spec-reconcile-guards-standard.md`](spec-reconcile-guards-standard.md)'s
extension mechanics; the wave-3 blanket above is not needed here. The
file the lane parses is `vcf-operations-openapi.ingestable.json` — a
deterministic derivative pinned next to the byte-identical vendor fetch
(the vendor document carries three empty `required` arrays, illegal per
the OpenAPI 3.0 metaschema, so `parse_openapi` refuses it; recipe +
sha256 in the shelf MANIFEST — the nsx-9.0 derived-artifact shape).
**Sequencing:** the derivative lands via consumer-repo PR
which must merge before this repo's
widened verify step can pass.

### Signoff extension — Hetzner Robot (hetzner-robot-2026-04, 2026-08-18, #2985)

The hetzner-robot spec-reconcile lane
(`backend/tests/test_connectors_hetzner_robot_spec_reconcile.py`) arms
against one additional vendor-licensed artifact, fetched by the **same**
secret-gated sparse checkout (widened to `docs/hetzner-robot-2026-04`;
same `SPEC_SHELF_TOKEN`, no new secret) under the **same** ephemeral-use
conditions recorded in "What CI does with the specs" above. What is
fetched: the shelf's `docs/hetzner-robot-2026-04/` directory (~0.2 MB) —
`webservice-en.md`, the vendor's single HTML API reference
(<https://robot.hetzner.com/doc/webservice/en.html>) converted to
markdown; Hetzner publishes **no machine-readable spec** for the Robot
Webservice, so the lane extracts the documented route list from this
page (provenance: the shelf's `hetzner-robot-2026-04/MANIFEST.md`,
retrieved 2026-04-30). The page is vendor-published documentation with
no explicit open license, so this extension records a reference to the
**wave-3 blanket determination** above
(<https://github.com/evoila/meho/issues/2981#issuecomment-5329188426>,
which names hetzner-robot-2026-04 explicitly) instead of a fresh
attestation.

### Extension: keycloak / keycloak-26.3 (#2988)

The same secret-gated checkout additionally fetches the shelf's
`docs/keycloak-26.3/` directory (`keycloak-admin-openapi.json`, OpenAPI
3.0.3, ~0.5 MB, 247 paths — the Keycloak Admin REST API at the lab's
deployed 26.3.3) for the keycloak reconcile lane
(`backend/tests/test_connectors_keycloak_spec_reconcile.py`), under the
### Extension: argocd / argocd-3.3 (#2987)

The same secret-gated checkout additionally fetches the shelf's
`docs/argocd-3.3/` directory (~0.4 MB; the lane parses
`argocd-swagger.json`, the `argocd-server` Swagger 2.0 document, 80
paths) for the argocd reconcile lane
(`backend/tests/test_connectors_argocd_spec_reconcile.py`), under the
identical ephemeral-use conditions recorded above (sparse read-only
checkout, workspace destroyed at job end, never committed, never in
artifacts or logs, secret withheld from fork PRs and the Dependabot
store). No vendor-license attestation is needed for this extension: the
spec is a build artifact of the **public, Apache-2.0**
[`keycloak/keycloak`](https://github.com/keycloak/keycloak) project,
distributed on Maven Central as
`org.keycloak:keycloak-api-docs-dist:26.3.3` (zip sha256 verified
against Maven Central's published checksum, retrieved 2026-08-18) — the
provenance note of record is the shelf's `keycloak-26.3/MANIFEST.md`,
per the OSS-licensed-spec form in
### Extension: RabbitMQ (rabbitmq-4.3, 2026-08-18, #2989)

The same secret-gated checkout additionally fetches the shelf's
`docs/rabbitmq-4.3/` directory (~0.1 MB) for the rabbitmq reconcile
lane (`backend/tests/test_connectors_rabbitmq_spec_reconcile.py`),
under the identical ephemeral-use conditions recorded above (sparse
read-only checkout, workspace destroyed at job end, never committed,
never in artifacts or logs, secret withheld from fork PRs and the
Dependabot store). No vendor-license attestation is needed for this
extension: RabbitMQ publishes no OpenAPI for the management HTTP API
(negative + evidence in the shelf MANIFEST), so the pinned artifacts
are the management plugin's own HTTP API route table
(`/api/index.html`, converted to `http-api-index.md`) and the
shovel-management dispatcher module
(`rabbit_shovel_mgmt_shovels.erl`, the route registry for the
`/api/shovels[/{vhost}]` surface the core table does not document) —
both from the **public, MPL-2.0**
[`rabbitmq/rabbitmq-server`](https://github.com/rabbitmq/rabbitmq-server)
repo (pinned at tag `v4.3.5`, retrieved 2026-08-18) — the provenance
note of record is the shelf's `rabbitmq-4.3/MANIFEST.md`, per the
OSS-licensed-spec form in
[`spec-reconcile-guards-standard.md`](spec-reconcile-guards-standard.md)'s
extension mechanics.
spec is vendored at `assets/swagger.json` in the **public, Apache-2.0**
[`argoproj/argo-cd`](https://github.com/argoproj/argo-cd) repo (pinned
at tag `v3.3.9`, commit `1b1bb48f`, retrieved 2026-08-18 — matching the
newer of the lab's two deployed 3.3.x instances) — the provenance note
of record is the shelf's `argocd-3.3/MANIFEST.md`, per the
OSS-licensed-spec form in
[`spec-reconcile-guards-standard.md`](spec-reconcile-guards-standard.md)'s
extension mechanics. The artifact stays Swagger 2.0 (no OpenAPI 3
derivative): ingest rejects Swagger 2.0 by decision (#2090), so the
lane supplies its own extraction — the vcf-automation `vra-iaas.json`
precedent. **Sequencing:** the pin lands via consumer-repo PR
which must merge before this repo's
widened verify step can pass.

### Extension: Loki (loki-3.7, 2026-08-18, #2991)

The same secret-gated checkout additionally fetches the shelf's
`docs/loki-3.7/` directory (~0.06 MB) for the loki reconcile lane
(`backend/tests/test_connectors_loki_spec_reconcile.py`), under the
### Extension: Proxmox VE (proxmox-8.4, #2992)

The same secret-gated checkout additionally fetches the shelf's
`docs/proxmox-8.4/` directory (~3.4 MB) for the proxmox reconcile lane
(`backend/tests/test_connectors_proxmox_spec_reconcile.py`), under the
identical ephemeral-use conditions recorded above (sparse read-only
checkout, workspace destroyed at job end, never committed, never in
artifacts or logs, secret withheld from fork PRs and the Dependabot
store). No vendor-license attestation is needed for this extension:
Grafana Loki publishes no OpenAPI/Swagger for its HTTP API (negative +
evidence in the shelf MANIFEST — the only `openapi`-named artifacts in
`grafana/loki` at `v3.7.6` are the Loki Operator's CRD schemas and Go
module names, not an HTTP API spec), so the pinned artifact is the
vendor's own documented HTTP API reference
(`docs/sources/reference/loki-http-api.md`, byte-identical from the
release tag) from the **public, AGPL-3.0**
[`grafana/loki`](https://github.com/grafana/loki) repo (pinned at tag
`v3.7.6`, retrieved 2026-08-18 — matching the lab's deployed fleet
Loki 3.7.6) — the provenance note of record is the shelf's
`loki-3.7/MANIFEST.md`, per the OSS-licensed-spec form in
[`spec-reconcile-guards-standard.md`](spec-reconcile-guards-standard.md)'s
extension mechanics; the documented-route precedent is
`hetzner-robot-2026-04`, here from an OSS source. **Sequencing:** the
pin lands via consumer-repo PR which must
merge before this repo's widened verify step can pass.
Proxmox VE publishes no OpenAPI/Swagger for its REST API, so the pinned
artifact is the vendor's own apidoc schema (`apidata.js`, the file the
API viewer serves) and the lane supplies its own tree-walking extractor
(the `rabbitmq-4.3` / `hetzner-robot-2026-04` non-OpenAPI precedent).
`apidata.js` is a `.js` file, and per pve-docs `debian/copyright` the
`*.js` file set is **AGPL-3.0-or-later** (the `.adoc` guide prose is
GFDL-1.3; the schema is not) — an OSS license, so the provenance-note
form applies: the note of record is the shelf's `proxmox-8.4/MANIFEST.md`
(source URL + pinned `stable-bookworm` commit, sha256, the AGPL clause,
and the latest-stable-8.x version rationale), per the OSS-licensed-spec
form in
[`spec-reconcile-guards-standard.md`](spec-reconcile-guards-standard.md)'s
extension mechanics. The lab runs no Proxmox deployment, so the shelf
pins latest stable 8.x (PVE 8.4); meho's `proxmox-api` connector
advertises `>=7.0,<9.0`. **Sequencing:** the pin lands via consumer-repo
PR which must merge before this repo's
widened verify step can pass.
### Extension: harbor / harbor-2.12 (#2990)

The same secret-gated checkout additionally fetches the shelf's
`docs/harbor-2.12/` directory (~0.3 MB; the lane parses
`harbor-swagger.yaml`, the `harbor-core` Swagger 2.0 document, 134
paths) for the harbor reconcile lane
(`backend/tests/test_connectors_harbor_spec_reconcile.py`), under the
identical ephemeral-use conditions recorded above (sparse read-only
checkout, workspace destroyed at job end, never committed, never in
artifacts or logs, secret withheld from fork PRs and the Dependabot
store). No vendor-license attestation is needed for this extension: the
spec is vendored at `api/v2.0/swagger.yaml` in the **public, Apache-2.0**
[`goharbor/harbor`](https://github.com/goharbor/harbor) repo (pinned at
tag `v2.12.2`, commit `73072d0d`, retrieved 2026-08-18 — matching the
lab's deployed Harbor `v2.12.2-73072d0d`) — the provenance note of
record is the shelf's `harbor-2.12/MANIFEST.md`, per the
OSS-licensed-spec form in
[`spec-reconcile-guards-standard.md`](spec-reconcile-guards-standard.md)'s
extension mechanics. The artifact stays Swagger 2.0 (no OpenAPI 3
derivative): ingest rejects Swagger 2.0 by decision (#2090), so the
lane supplies its own extraction — folding the document's
`basePath: /api/v2.0` onto every path key (the argocd `argocd-swagger.json`
precedent, reading YAML rather than JSON). **Sequencing:** the pin lands
via consumer-repo PR which must merge
before this repo's widened verify step can pass.

### Extension: vcf-logs (vRLI, `vcf-operations-9.0/vcf-operations-for-logs-openapi.json`, #2993)

The vcf-logs (VCF Operations for Logs / vRealize Log Insight) reconcile lane
(`backend/tests/test_connectors_vcf_logs_spec_reconcile.py`) reads the Logs
(vRLI) OpenAPI document that **already ships** in the shelf's
`docs/vcf-operations-9.0/` directory — the same directory the vcf-operations
core lane (#2984) already provisions — so **no sparse-checkout widening** is
needed; `vcf-operations-for-logs-openapi.json` is added to the fail-loud verify
step of both Python jobs so a shelf-layout move can't silently regress the lane
to skip. No vendor-license attestation is needed: the spec is vendored by VMware
in the **public, Apache-2.0**
[`vmware/vcf-api-specs`](https://github.com/vmware/vcf-api-specs) repo (pinned at
`85151f6b`, retrieved 2026-04-29) — the provenance note of record is the shelf's
`vcf-operations-9.0/MANIFEST.md`, per the OSS-licensed-spec form in
[`spec-reconcile-guards-standard.md`](spec-reconcile-guards-standard.md)'s
extension mechanics. Unlike the vcf-operations core spec, **no `.ingestable.json`
derivative is pinned**: the vendor document fails `parse_openapi`'s OpenAPI 3.0
metaschema gate on a malformed `securitySchemes.Bearer` (a `type: http` scheme
carrying the apiKey-only `name`/`in` keys), but the vcf-logs reconciled paths are
all **typed** (the version probe, the events query, the session-login POST) —
never operator-ingested — so a repaired derivative would be a test-only artifact
(the vcf-automation `vra-iaas.json` reasoning); the lane extracts the served set
directly per the standard's non-OpenAPI-artifact clause. The file already being
on the shelf, this extension arms with **no consumer-repo PR** (outcome (a) of
#2993).

**vcf-fleet (vRSLCM, #2993) — pin pending.** The paired vcf-fleet reconcile lane
(`backend/tests/test_connectors_vcf_fleet_spec_reconcile.py`) ships **dormant**
(outcome (b) of #2993): its vRSLCM 1.3.0 LCM REST OpenAPI (the
`/lcm/lcops/api/v2/*` appliance-served Swagger surface — distinct from the public
`vmware/vcf-api-specs` `fleet-lcm-openapi.yaml`, which documents the *new* VCF 9
`/fleet-lcm/v1/*` service and serves none of the connector's paths) is not yet on
the shelf. Its shelf pin, the `docs/vcf-fleet-9.0` sparse-checkout + verify
widening, and a **vendor-served** signoff extension here (the nsx-9.0 form, under
the wave-3 blanket determination above) land together with the operator's
consumer-shelf PR — this repo change adds only the dormant lane.

### Extension: fleet-lcm (VCF 9 Fleet LCM Service, `fleet-lcm-9.0/fleet-lcm-openapi.yaml`, #3036)

The **modern** `fleet-lcm` reconcile lane
(`backend/tests/test_connectors_fleet_lcm_spec_reconcile.py`, initiative #3033)
reads the VCF 9 Fleet LCM Service OpenAPI document — the *new* `/fleet-lcm` →
`/v1/*` service, distinct from the legacy vRSLCM `/lcm/*` surface the dormant
vcf-fleet lane covers. No vendor-license attestation is needed: the spec is
vendored by VMware in the **public, Apache-2.0**
[`vmware/vcf-api-specs`](https://github.com/vmware/vcf-api-specs) repo (pinned at
`c3f3b52c`, retrieved 2026-08-19, `sha256 = b565666a…819d41d7`, verified
byte-identical to the upstream blob) — the provenance note of record is the
shelf's `fleet-lcm-9.0/MANIFEST.md`, per the OSS-licensed-spec form in
[`spec-reconcile-guards-standard.md`](spec-reconcile-guards-standard.md)'s
extension mechanics (the vcf-operations / vcf-logs OSS precedent, **not** the
nsx-9.0 vendor-served form the paired legacy lane will use). No
`.ingestable.json` derivative is pinned: the document is a clean OpenAPI 3.0.4
whose `securitySchemes` (`bearerToken` http Bearer + `basicAuth` http basic) are
well-formed, so `parse_openapi` accepts it as-is (unlike the vcf-logs Logs spec)
and the lane uses the standard `openapi_served_op_ids`.

Unlike the vcf-logs extension, this spec lands in a **new** shelf directory
`docs/fleet-lcm-9.0/`, so the sparse-checkout **is** widened:
`docs/fleet-lcm-9.0` is added to both Python jobs' sparse-checkout list, and
`fleet-lcm-9.0/fleet-lcm-openapi.yaml` to their fail-loud verify step + echo
confirmation. The lane and this CI wiring land in the evoila/meho PR; the shelf
pin lands via the operator's consumer-shelf PR.
**Until that shelf PR merges, the fail-loud verify step reports the file
missing and the Python jobs fail** — the intended fail-closed behaviour (a
layout/pin regression must fail CI, not silently skip the lane); the entry is
**not** removed to force green.

### Extension: vcenter-8.0, vcf-installer-9.1, esxi-9.0 and vks-9.0 (#4330)

This change checks out four more shelf folders. Two reconcile lanes now run
in CI instead of skipping. The other two folders have no lane yet, but the
verify step requires their main file, so a shelf layout change fails CI
today and not only when the first lane arrives. The same secret-gated
checkout and the same rules apply (read-only, the runner is deleted when the
job ends, never committed, never in artifacts or logs, no secret for fork PRs
or Dependabot).

| Shelf folder | File the verify step requires | Lane that reads it |
|---|---|---|
| `vcenter-8.0` | `vcenter-8.0/vcenter.yaml` | `backend/tests/test_connectors_vmware_rest_8_0_spec_reconcile.py` |
| `vcf-installer-9.1` | `vcf-installer-9.1/vcf-installer-openapi.json` | `backend/tests/test_connectors_vcf_installer_spec_reconcile.py` |
| `esxi-9.0` | `esxi-9.0/wsdl/vim/vim.wsdl` | none yet |
| `vks-9.0` | `vks-9.0/vks-paths-from-vcenter.txt` | none yet |

- **`vcenter-8.0`** (~5 MB). The vSphere 8.0 U3 `vcenter.yaml`, made from a
  vCenter's own API metadata and pinned on the shelf (provenance and sha256:
  the `vsphere-8.x` entry of `docs/compatibility/vcf-api-contract-manifest.yaml`
  and the shelf's `vcenter-8.0/MANIFEST.md`). This is a vendor-served file, so
  the wave-3 blanket determination in the NSX section above covers it. No new
  attestation is needed.
- **`vcf-installer-9.1`** (~0.4 MB). The VCF Installer OpenAPI 3.0.1 file from
  the **public, Apache-2.0** [`vmware/vcf-api-specs`](https://github.com/vmware/vcf-api-specs)
  repo (pinned at `3949fc33`). Provenance note of record: the shelf's
  `vcf-installer-9.1/MANIFEST.md`. No attestation is needed.
- **`esxi-9.0`** (~13 MB). ESXi has no OpenAPI spec. Its API contract is the
  set of SOAP WSDL files, mirrored from the **public, Apache-2.0**
  [`vmware/vcf-api-specs`](https://github.com/vmware/vcf-api-specs) repo
  (`specifications/vsphere/wsdl/`, pinned at `85151f6b`). The verify step
  requires `wsdl/vim/vim.wsdl`, the main VIM service file. Provenance note of
  record: the shelf's `esxi-9.0/MANIFEST.md`. No attestation is needed.
- **`vks-9.0`** (~0.4 MB). Two files are path and tag lists derived from the
  `vcenter-9.0/vcenter.yaml` already on the shelf (same Apache-2.0 source,
  same `85151f6b` pin). The verify step requires one of them,
  `vks-paths-from-vcenter.txt`. The other files are nine vendor documentation
  pages saved as markdown. Those pages have no explicit open licence, so this
  extension records a reference to the **wave-3 blanket determination** in
  the NSX section above, the same way the Hetzner Robot extension does.
  Provenance note of record: the shelf's `vks-9.0/MANIFEST.md`.

No test reads `esxi-9.0` or `vks-9.0` yet. The Task that adds the first lane
for one of these folders only has to add the lane: the folder is already in
both Python jobs' checkout list, and its main file is already in the verify
step. If that lane reads a different file, add that file to the verify step
in the same pull request.

Both lanes passed against the pinned files before this change was merged
(9 tests, none skipped). There are no known gaps.

### Extension: the vSphere 8.0 U1, U2 and U3 VI/JSON files (#4333)

This change adds no new shelf folder. `vcenter-8.0` is already in both Python
jobs' checkout list. The verify step now also requires the three vendor
VI/JSON files in that folder, so the new VI-JSON check of
`backend/tests/test_connectors_vmware_rest_8_0_spec_reconcile.py` cannot skip
in CI.

| File the verify step requires | What it is |
|---|---|
| `vcenter-8.0/vi-json-8.0u1.yaml` | vendor VI/JSON file of vSphere 8.0 U1 (`info.version` 8.0.1.0) |
| `vcenter-8.0/vi-json-8.0u2.yaml` | vendor VI/JSON file of vSphere 8.0 U2 (8.0.2.0) |
| `vcenter-8.0/vi-json-8.0u3.yaml` | vendor VI/JSON file of vSphere 8.0 U3 (8.0.3.0) |

- The files come from the vendor's
  [vSphere Management SDK 8.0 page](https://developer.broadcom.com/sdks/vsphere-management-sdk/8.0)
  (no login), under the vendor's SDK licence. They are byte for byte the
  vendor files. Provenance and sha256: the `vsphere-vi-json-8.0u1`, `-8.0u2`
  and `-8.0u3` entries of `docs/compatibility/vcf-api-contract-manifest.yaml`
  and the shelf's `vcenter-8.0/MANIFEST.md`.
- These are vendor-licensed files pinned on the operator's shelf for a
  reconcile lane. So this extension records a reference to the **wave-3
  blanket determination** in the NSX section above
  (<https://github.com/evoila/meho/issues/2981#issuecomment-5329188426>)
  instead of a fresh attestation. The same rules apply: read-only checkout,
  the runner is deleted when the job ends, never committed, never in
  artifacts or logs, no secret for fork PRs or Dependabot.

The lane passed against the pinned files before this change was opened
(10 tests, none skipped).

### Extension: vcf-automation-9.0-reference, vcf-automation-9.1 and vcf-automation-9.1.1 (#4604)

This change checks out three more shelf folders. The VCF Automation
reconcile lane now checks that the region list path MEHO picks for each
version is in that version's list of provider operations. The same
secret-gated checkout and the same rules apply (read-only, the runner is
deleted when the job ends, never committed, never in artifacts or logs, no
secret for fork PRs or Dependabot).

| Shelf folder | File the verify step requires | Lane that reads it |
|---|---|---|
| `vcf-automation-9.0-reference` | `vcf-automation-9.0-reference/vcf-automation-9.0-provider-infrastructure-apis-reference-operations.tsv` | `backend/tests/test_connectors_vcf_automation_spec_reconcile.py` (`test_region_path_is_in_the_reference_list_of_each_version`) |
| `vcf-automation-9.1` | `vcf-automation-9.1/vcf-automation-9.1-provider-infrastructure-apis-reference-operations.tsv` | same test |
| `vcf-automation-9.1.1` | `vcf-automation-9.1.1/vcf-automation-9.1.1-provider-infrastructure-apis-reference-operations.tsv` | same test |

- **Size:** about 0.4 MB per folder.
- **What the files are:** each TSV file is a list of operations (method and
  path, one per line). It was made from the vendor's public Provider
  Infrastructure API reference pages for that version. Provenance note of
  record: each folder's `MANIFEST.md` on the shelf.
- **Licence:** these lists come from vendor documentation pages with no
  explicit open licence, pinned on the operator's shelf for a reconcile
  lane. So this extension records a reference to the **wave-3 blanket
  determination** in the NSX section above
  (<https://github.com/evoila/meho/issues/2981#issuecomment-5329188426>),
  the same way the `vks-9.0` entry does. No new attestation is needed.

The lane passed against the pinned files before this change was opened (one
test per version, none skipped).

### Extension: vcf-installer-9.0 (#4467)

This change checks out one more shelf folder, `vcf-installer-9.0`. The
installer reconcile lane now also checks every path MEHO calls against the
9.0 installer file. The verify step requires that file, so the 9.0 case of the
lane cannot skip in CI.

| Shelf folder | File the verify step requires | Lane that reads it |
|---|---|---|
| `vcf-installer-9.0` | `vcf-installer-9.0/vcf-installer-openapi.json` | `backend/tests/test_connectors_vcf_installer_spec_reconcile.py` |

- **`vcf-installer-9.0`** (~0.3 MB). The VCF Installer 9.0 OpenAPI 3.0.1 file
  from the **public, Apache-2.0**
  [`vmware/vcf-api-specs`](https://github.com/vmware/vcf-api-specs) repo
  (tag `9.0.0.0`, pinned at `85151f6b`). Byte for byte the vendor file.
  Provenance and sha256: the `installer-9.0` entry of
  `docs/compatibility/vcf-api-contract-manifest.yaml` and the shelf's
  `vcf-installer-9.0/MANIFEST.md`. No attestation is needed.
- The same rules apply: read-only checkout, the runner is deleted when the
  job ends, never committed, never in artifacts or logs, no secret for fork
  PRs or Dependabot.

The lane passed against both pinned installer files before this change was
opened (5 tests, none skipped).

### Extension: azure / azure-arm-2026.10 (#5081)

Withdrawn: the connector and its check are part of evoila's enterprise pack
now, see [the decision](2026-11-06-microsoft-estate-connectors-leave-the-public-tree.md).
CI here does not fetch these files any more. The text below is the record.

The same secret-gated checkout also fetches the shelf's
`docs/azure-arm-2026.10/` directory (~9.8 MB: 38 Swagger 2.0 files plus
`LICENSE` and `MANIFEST.md`) for the Azure spec path check
(`backend/tests/connectors/azure/test_connectors_azure_spec_reconcile.py`), under the same
ephemeral-use conditions recorded above (sparse read-only checkout,
workspace destroyed at job end, never committed, never in artifacts or
logs, secret withheld from fork PRs and the Dependabot store). No
vendor-license attestation is needed: the files come from Microsoft's
**public, MIT-licensed**
[`Azure/azure-rest-api-specs`](https://github.com/Azure/azure-rest-api-specs)
repo (pinned at `2455f14a`, retrieved 2026-10-27), and the upstream
`LICENSE` is kept next to them. The provenance note of record is the
shelf's `azure-arm-2026.10/MANIFEST.md`, per the OSS-licensed-spec form in
[`spec-reconcile-guards-standard.md`](spec-reconcile-guards-standard.md)'s
extension mechanics. **Sequencing:** the files land through a pull request
in the shelf repo, which must merge before this repo's widened verify step
can pass.

### Extension: vmware-cloud-director-10.6 (#4519)

This change checks out one more shelf folder, `vmware-cloud-director-10.6`.
The Cloud Director reconcile lane now checks every `/cloudapi` path MEHO calls
against the CloudAPI file of Cloud Director 10.6. The verify step requires that
file, so the check cannot skip in CI.

| Shelf folder | File the verify step requires | Lane that reads it |
|---|---|---|
| `vmware-cloud-director-10.6` | `vmware-cloud-director-10.6/cloudapi-39.2.json` | `backend/tests/test_connectors_vcd_spec_reconcile.py` (`test_cloudapi_paths_are_in_the_cell_served_cloudapi_file`) |

- **Size:** about 6 MB for the folder (the 2.9 MB CloudAPI file, its sidecars,
  and the `/api` reference lists and schema zips for API 39.0 and 39.1).
- **What the file is:** the Swagger 2.0 file a Cloud Director 10.6.2 cell
  serves at `GET /api-explorer/provider/cloudapi.json` (API 39.2). It names no
  host, so it is the same for every cell. Provenance note of record: the
  folder's `MANIFEST.md` on the shelf.
- **Licence:** the file is served by the product and states no licence. So
  this extension records a reference to the **wave-3 blanket determination**
  in the NSX section above
  (<https://github.com/evoila/meho/issues/2981#issuecomment-5329188426>), the
  same way the `vks-9.0` and `vcf-automation-9.1` entries do. No new
  attestation is needed.
- The same rules apply: read-only checkout, the runner is deleted when the
  job ends, never committed, never in artifacts or logs, no secret for fork
  PRs or Dependabot.

The lane passed against the pinned file before this change was opened (4
tests, none skipped).

## Consequences

- The five real-spec lanes light up together the moment the secret exists;
  until then CI behaviour is byte-for-byte today's (lanes skip). Because two
  lanes are known-red against the real shelf (see "Known findings" above),
  activation is sequenced: signoff → findings fix on `main` → secret.
- A shelf layout move or sparse-checkout typo after activation fails the job
  loudly (the verify step) instead of silently regressing to lane-skip.
- The shelf's `docs/` also carries other vendor spec directories (`nsx-9.0/`,
  `sddc-manager-9.0/`, …). The same checkout could serve future sibling
  canaries by widening the `sparse-checkout` list — deliberately not done
  here (#2949's DoD is the vCenter lanes). *Update 2026-08-18:* the
  first such widenings happened — `docs/sddc-manager-9.0` was added
  for the sddc-manager reconcile lane (#2982 / PR #3008; see the
  sddc-manager extension above) and `docs/nsx-9.0` for the nsx
  reconcile lane (#2981 / PR #3007; see the "Signoff extension — NSX"
  section above). The G4.1 consumer-kb canary does
  **not** light up: it resolves `<docs-root>/kb`, which does not exist under
  the shelf's `docs/` (the consumer's `kb/` is a repo-root sibling).
- Rotation is a secret-value swap (runbook step 3); revocation (delete the
  secret) restores the degraded skip mode with no code change.

## References

- Task [#2949](https://github.com/evoila/meho/issues/2949); parent context
  [#2944](https://github.com/evoila/meho/issues/2944) (the reconcile guard
  whose real-spec mode this activates).
- Resolver contract: `backend/tests/acceptance/_vcenter_spec.py` (env-var
  priority; skip semantics).
- Workflow wiring: `.github/workflows/ci.yml` — the two "Checkout vendor
  spec-shelf" steps (their folders come from the lists in
  `ci/spec-shelf/`, read by `scripts/ci/spec_shelf.sh`) and the `SPEC_SHELF_READY` /
  `MEHO_CONSUMER_DOCS_ROOT` job env rows; operator-facing summary in
  [`docs/codebase/devops.md`](../codebase/devops.md).
- Precedent ADRs: [`shipped-spec-provenance.md`](shipped-spec-provenance.md)
  (signoff-of-record pattern), [`jsonflux-license.md`](jsonflux-license.md).
