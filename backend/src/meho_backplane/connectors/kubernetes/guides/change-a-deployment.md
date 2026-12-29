---
id: k8s.deployment.safe-change
title: Find, check and change a Kubernetes workload
when_to_use: Start here for any Kubernetes task, and before you scale or restart a Deployment.
applies_to:
  - connector: k8s
    versions: "*"
operations:
  - k8s.about
  - k8s.namespace.list
  - k8s.workload.list
  - k8s.deployment.info
  - k8s.pod.list
  - k8s.event.list
  - k8s.logs
  - k8s.scale
  - k8s.rollout.restart
---
## Order

1. `list_targets` gives the cluster name. Use it as `target` in every call.
2. `k8s.about` gives the distribution (`product`) and `git_version`.
3. `k8s.namespace.list`, then `k8s.workload.list` with `kind` and `namespace`.
4. `k8s.deployment.info`, `k8s.pod.list` and `k8s.event.list` for detail.

## Names

- An object is its `namespace` plus its `name`. There is no other ID.
- The name goes in `deployment_name` for `k8s.deployment.info`, in `pod_name`
  for `k8s.logs`, and in `name` for `k8s.scale` and `k8s.rollout.restart`.
- Those two reads also take a unique start of the name. Writes take only the
  exact name: copy `name` from a read.
- A list of workloads, pods or events needs `namespace` or
  `all_namespaces: true`, not both. `k8s.namespace.list` takes neither.
- `k8s.workload.list` needs `kind`: `Deployment`, `StatefulSet` or `DaemonSet`.
- A pod name changes when the pod is replaced. List the pods again after a change.

## Quirks

- `git_version` can end in a distribution suffix, such as `+rke2r1`. Compare only the
  number before it.
- `k8s.workload.list` and `k8s.pod.list` give one page. While `next_continue`
  is set, call again with it as `continue_token`. If the token is too old,
  start the list again.
- `k8s.event.list` has no next page. `complete: false` means events are
  missing: raise `limit` (at most 500) or narrow with `field_selector`.
- `k8s.logs` needs `container` when the pod has more than one. After a restart,
  `previous: true` reads the log of the container before it.
- `k8s.scale` and `k8s.rollout.restart` work on Deployments only.

## Change a Deployment

1. Read: `k8s.deployment.info`. Note `name`, `replicas_desired` and `status`.
2. Preview: `preview_operation` with `k8s.scale` (`name`, `namespace`,
   `replicas`) or `k8s.rollout.restart` (`name`, `namespace`). Nothing changes.
3. Write: `call_operation` with the same values. Both normally wait for approval.
   Follow the next step in the answer; do not send the call a second time.
4. Check: `k8s.deployment.info` until `status.updated_replicas` and
   `status.available_replicas` match `replicas_desired`. If they do not, read `k8s.event.list` with
   `field_selector: type=Warning`.

To undo a scale, call `k8s.scale` with the `replicas_before` of its answer.
