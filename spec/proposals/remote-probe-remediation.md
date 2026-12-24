# Proposal: Remote Probe checks and remediation lifecycle

**Status:** Draft; design only. This proposal does not add a CRD, controller, RBAC
manifest, or working remediation feature.

Remote Probe monitors Service endpoints from other nodes and can remediate
confirmed failures. `RemoteProbe` holds continuous-check configuration and current
health. Internal `PodProbe` resources carry check assignments and raw results.
A separate, one-shot `PodRemediation` records each admitted action and its
execution outcome. Both internal resources follow the
[CheckNodeHealth pattern](../components/checknodehealth-controller.md).
There is no additional round CR; PodProbe resources share a round ID.

## 1. Enable/Disable: RemoteProbe lifecycle

### Customer configuration

An administrator creates a cluster-scoped RemoteProbe to enable monitoring.
Adding `DeletePod` opts into remediation of current and future verified pod
endpoints of the configured Service. Omitting actions enables report-only checks.
Customers do not select source nodes or submit status.

Allow **one RemoteProbe per Service**, identified by namespace/name, including
report-only probes. A probe contains multiple uniquely named checks for different
signals or ports. Reject duplicate Service registrations with a visible
`DuplicateService` reason; concurrent creates must not activate two owners.
The uniqueness-enforcement mechanism must be defined before implementation.

The following is a proposed shape, not an installed API. It uses the repository's
existing API group; final field names remain subject to review.

```yaml
apiVersion: clusterhealthmonitor.azure.com/v1alpha1
kind: RemoteProbe
metadata:
  name: orders-api-probe
spec:
  service:
    name: orders-api
    namespace: shop
  checks:
  - name: readiness
    httpGet:
      port: 8080
      path: /healthz
  - name: metrics
    httpGet:
      port: 9090
      path: /metrics
  timeout: 2s
  failureWindow: 5m
  sourceNodeCount: 2
  actions:
  - DeletePod
```

### Provisioned identities and scoped grants

`DeletePod` expresses administrator consent, not a Kubernetes permission grant.
The Remote Probe controller reconciles one dedicated ServiceAccount, executor
Deployment, Role, and RoleBinding per action-enabled RemoteProbe. Executor
provisioning is a responsibility of this controller, not a separate AKS
provisioning controller or a per-probe deployment by AKS operator.
Report-only probes need no deletion identity or executor.
They still use short-lived check executors and PodProbe resources for monitoring.

RemoteProbe creation and mutation are initially restricted to trusted cluster
administrators. Kubernetes does not automatically check pod-deletion authority
when authorizing a RemoteProbe write. Delegated authors require additional
admission authorization before support is enabled.

The Remote Probe controller receives explicit resource-management and RBAC
delegation privileges through an authorized AKS installation/feature-enablement
path. Creating Roles and bindings is not enough by itself: its grants must also
satisfy Kubernetes RBAC escalation and binding authorization checks. It cannot
grant itself access.
Place executor identities and Deployments in an AKS-controlled namespace where
workload users cannot create pods using those identities or modify executors.

Create the Role and RoleBinding in the target namespace, referencing the
executor's ServiceAccount in the protected execution namespace. Grant deletion
only for exact discovered pod names:

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: remote-probe-orders-example
  namespace: shop
rules:
- apiGroups: [""]
  resources: ["pods"]
  resourceNames:
  - orders-api-7d8f6c-x2k4p
  - orders-api-7d8f6c-m8q1z
  verbs: ["get", "delete"]
```

RBAC does not support Service selectors or prefixes such as `orders-*`.
The Remote Probe controller adds/removes exact names as membership changes.
**With zero eligible pods, remove the rule or binding; an empty `resourceNames`
list would remove the name restriction.** Never fall back to unrestricted access.

Same-name replacements remain authorized, but execution uses UID preconditions
to protect new instances from old decisions. Permission failures are visible and
block deletion, not monitoring. Probe pods have no workload-deletion permission;
executors have no RBAC mutation privileges.

PodProbe resources live in the protected execution namespace. Only the Remote
Probe controller creates their immutable assignments. Each short-lived check
executor receives its assignment name and source-node placement, watches that
PodProbe, and writes only its status through the Kubernetes API. Grant exact-name
read/status-update access using a namespaced Role/RoleBinding and a suitably
isolated reporting identity. It cannot change assignments, write RemoteProbe
status, create PodRemediation requests, or delete workload pods.

Only the Remote Probe controller creates admitted PodRemediation resources.
Executors can read assigned requests and update their status, not create requests
or change their immutable specs. Provision exact-name access to each assigned
cluster-scoped PodRemediation through a dedicated ClusterRole/ClusterRoleBinding;
the target-namespace pod Role above cannot grant access to cluster-scoped CRs.
An executor can watch a specific name using a `metadata.name` field selector
under resource-name-restricted RBAC. Request discovery can use deterministic
names derived from its known target Pod UIDs. It must not require unrestricted
cluster-wide remediation-status writes. Final watch/discovery wiring remains
an implementation detail to validate.

Approval includes future Service membership. Rights to change Service selectors,
EndpointSlices, and matching pod labels must therefore align with this trust
boundary. Exact-name RBAC alone does not establish trusted membership.

### Lifecycle and opt-out

| Change | Required reconciliation |
|--------|-------------------------|
| Create report-only probe | Start monitoring without deletion grants or executor. |
| Enable `DeletePod` | Register cleanup finalizer before provisioning; create dedicated resources and enable actions only after readiness. |
| Endpoint membership changes | Update exact-name grants; revalidate membership before every action. |
| Remove `DeletePod` | Stop admitting actions, revoke deletion grants, resolve outstanding requests before removing the executor and identity; continue monitoring. |
| Delete RemoteProbe | Stop checks/actions, revoke grants, resolve outstanding remediation requests, remove executors/identities and owned PodProbe resources, then release the finalizer. |

Use the RemoteProbe UID in resource identities so recreating a CR with the same
name cannot inherit old actions or identities. Initially keep the target Service
reference immutable; retargeting requires recreating the RemoteProbe.
Changes to checks invalidate old-generation decisions and start fresh failure
history for the new configuration.

Use owner references where permitted as a garbage-collection backstop, plus a
finalizer for ordered cleanup. Failed cleanup remains visible and retryable with
the CR terminating. Provide an administrator recovery procedure and periodic
orphan cleanup for resources whose owning probe UID no longer exists.
Cleanup never deletes customer workload pods or shared CHM infrastructure.
Retain remediation records through their deduplication/suppression period, even
if their originating RemoteProbe is removed. Do not cascade-delete them with
that probe; explicit retention cleanup checks expiry and unresolved execution
before removing them. A new probe cannot bypass an existing Pod UID reservation.

Revocation and API requests are not transactional: an already authorized or
accepted deletion can finish during opt-out and cannot be undone.

### Components and deployment

| Component | Responsibility |
|-----------|----------------|
| Remote Probe controller | Discover targets, create/watch PodProbe assignments, aggregate results into health, create/watch PodRemediation requests for global admission, and reconcile executors and permissions. |
| Check executors (short-lived probe pods) | Watch assigned PodProbe resources, run checks from their assigned source nodes, and write raw results to PodProbe status without deletion authority. |
| Per-probe CHM remediation executor | Watch assigned PodRemediation resources, validate requests, delete exact pod instances, and write execution outcomes to their status. |

The AKS deployment mechanism installs the shared Remote Probe controller and its
bootstrap privileges. Whether that integration uses Eno synth is not established
by this proposal. After installation, the controller watches RemoteProbe resources
and dynamically provisions/removes their executors and permissions through
reconciliation; no external deployment run is needed for each probe.

Deploy the shared Remote Probe controller **in the customer's cluster**, as a
Deployment in `kube-system`, following the existing
[on-demand CheckNodeHealth controller deployment](../../manifests/base/checknodehealth-controller/deployment.yaml).
It is not hosted on the AKS-managed control plane (CCP).
Use a dedicated controller ServiceAccount with the explicitly granted bootstrap
privileges described above. Probe pods and per-probe executors also run in the
customer's cluster; they remain separate from the shared controller Deployment.

```mermaid
flowchart TB
    subgraph cluster["Customer Kubernetes cluster"]
        health["RemoteProbe CR<br/>configuration and health status"]
        checks["PodProbe CR per source run<br/>check assignment and raw results"]
        remediation["PodRemediation CR per action<br/>immutable request and execution status"]
        subgraph management["kube-system: shared controller Deployment"]
            controller["Remote Probe controller"]
        end
        subgraph execution["Execution namespace"]
            probes["Short-lived check executor<br/>per PodProbe source run"]
            executor["Long-running remediation executor<br/>per action-enabled RemoteProbe"]
        end
    end
    controller -->|"Watch configuration and deletion; update health"| health
    controller -->|"Create assignments; watch and aggregate results"| checks
    controller -->|"Create admitted requests; watch outcomes"| remediation
    controller -.->|"Create and clean up"| probes
    controller -.->|"Deploy, reconcile, and remove"| executor
    probes -->|"Watch assignment; write results"| checks
    executor -->|"Watch assigned requests; write execution status"| remediation
```

Dashed arrows show executor lifecycle management; solid arrows show CR
communication through the Kubernetes API. The controller also cleans up completed
PodProbe resources and retained PodRemediation resources according to their
lifecycle policies. Authorization, workload traffic, and metrics are omitted
from this diagram.

Check dispatch/results use PodProbe watches/status updates; action dispatch and
outcomes use PodRemediation watches/status updates. Neither path requires a
custom authenticated HTTP reporting channel.
This deployment shares the worker-node failure domain, so controller
availability and protected system-node placement must be addressed during
implementation.

### Authorization

Kubernetes ServiceAccount authentication and RBAC protect all CR communication.
Trusted administrators configure RemoteProbe; AKS explicitly grants the shared
controller the privileges to manage executors, scoped permissions, and internal
requests. The controller alone writes RemoteProbe health status and creates
PodProbe and PodRemediation assignments. Check executors can read their assigned
PodProbe and update only its status. Remediation executors can read their assigned
PodRemediation, update only its status, and delete only the currently authorized
pod names in the target namespace. Neither executor can create remediation
requests, modify assignment specs, change RBAC, or write RemoteProbe status.
Scope these grants by resource name and namespace as applicable, rather than
trusting a label or probe reference as an authorization boundary.

## 2. Check: pod discovery and single-pod health

### Discovery and execution

Discover endpoints through the configured Service's EndpointSlices, verifying
Pod references against live pods and the Service selector. Use pod UIDs, not
name prefixes, to identify instances. Discover replacements and scaled replicas
continuously; non-Pod endpoints are never deletion targets.

Initially target ready, non-terminating pod endpoints with usable IPs. A missing
Service or zero eligible endpoints is not Healthy and cannot trigger deletion.
Crash-looping or non-Ready pods need a separate remediation policy.

Run checks once a minute, with at most one active round per RemoteProbe.
`spec.sourceNodeCount` is a positive integer, defaulting to 2. A value of 1 is
allowed only for report-only monitoring; reject `DeletePod` configurations with
fewer than 2 required sources.
For each target pod, use the configured number of distinct existing nodes from
either system or user node pools; source nodes are not restricted to system pools.
Exclude the target's node. Sources can be reused across targets when that
constraint holds. If too few eligible remote nodes are available, report
insufficient coverage and do not remediate; never silently lower the count.

Select Ready, supported Linux nodes that are not being deleted or drained.
Respect workload-isolation policies, taints/tolerations, and resource headroom
when choosing sources. Node-pool membership alone is not a health guarantee.
The exact rotation/randomization algorithm remains an implementation decision.

As with the on-demand checker, pin each check executor to its selected existing
node using `spec.nodeName`, rather than leaving an unschedulable check pod for
the scheduler/autoscaler to place. NodeName bypasses normal scheduling, so the
controller must perform eligibility checks before binding; it must not use that
bypass to ignore placement restrictions. Do not provision nodes for checks.
If a selected source cannot start or finish by the deadline, report Unknown
and apply the insufficient-evidence rule instead of requesting new capacity.

User-node checks still consume CPU, memory, pod/IP capacity, network bandwidth,
and possibly image-pull resources alongside customer workloads. Use bounded
resource requests/limits, deadlines, and execution concurrency to contain this
overhead; do not preempt customer workloads to run checks. This policy avoids
direct scheduler-driven scale-up for check pods, not all indirect effects of
resource consumption. It does not change placement of the shared controller
or long-running remediation executors.

The controller selects sources automatically and verifies actual probe-pod
placement; a self-reported source-node name is not sufficient.

### Single-check and single-pod health rules

Run every configured check from all required remote sources. Evaluate each
named check separately:

| Results for one check from the configured sources in one round | Check verdict |
|---------------------------------------------------|-------------|
| All required sources pass the check | Healthy |
| All required sources report target errors or timeouts | Unhealthy for that round |
| Sources disagree | Unknown / inconsistent observations; no remediation |
| A report is missing, stale, or from an invalid source | Unknown; no remediation |

A failed probe pod or reporting failure is not proof of target failure.
Keep transport errors/timeouts separate from application-level bad responses;
the protocol-specific definition of a bad response must be explicit.
Responses that pass the configured check within its timeout are successful.
Latency may be recorded for diagnostics but does not independently trigger
remediation.

The pod is Healthy only if all configured checks are Healthy. Any Unhealthy
check makes the pod Unhealthy for that round; otherwise inconclusive checks make
the pod Unknown.

**Any one named check can trigger remediation**, but that same check must fail
from all required sources continuously for `failureWindow`, with at least two
sources for remediation. A one-source failure is report-only. Keep failure history keyed
by Pod UID, check name, and configuration generation. Failures alternating
between checks cannot be combined into a continuous failure streak, and passing
checks do not cancel another check's confirmed failure.

### PodProbe: assignment, reporting, and aggregation

`PodProbe` describes a probe of target pods, not a Kubernetes Pod template.
It is an internal, namespaced, one-shot check request, never customer input.
Create one PodProbe per source-node run with a target snapshot and named checks.
The configured number of source runs contribute results for each target; if a batch includes targets
on a source node, exclude those measurements and schedule additional runs so
each target still has the configured number of distinct off-node sources.

The controller creates assignments and launches short-lived check executors on
their assigned nodes. Each executor watches its PodProbe, runs the checks, and
writes raw results to that resource's status. Each PodProbe has one assigned
result writer; retry status conflicts without overwriting already recorded results.

The Remote Probe controller watches PodProbe status, correlates results by probe
UID, generation, round ID, target UID, and check name, and applies the all-source
and failure-window rules. **Only the controller writes RemoteProbe status**.
Remediation executors write only their assigned PodRemediation status. Leader
election and conflict-safe writes protect aggregation across failover.

Kubernetes ServiceAccount authentication and RBAC secure the reporting channel.
Validate assignment identity and actual source-node placement; reject duplicate,
obsolete, or mismatched results. A deadline bounds each run; missing reports,
executor failure, or reporting failure yield Unknown, not confirmed target failure.

The example shows one source checking one target. A second PodProbe for
`system-2` uses the same probe UID/generation, round ID, target UID, and checks.
The controller aggregates both before determining the target's verdict.

```yaml
apiVersion: clusterhealthmonitor.azure.com/v1alpha1
kind: PodProbe
metadata:
  name: orders-round-006-system-1
  namespace: chm-execution
spec:
  remoteProbeRef:
    name: orders-api-probe
    uid: "44444444-4444-4444-8444-444444444444"
    generation: 1
  roundID: round-006
  sourceNode: system-1
  deadline: "2026-12-22T10:05:30Z"
  timeout: 2s
  targets:
  - pod:
      namespace: shop
      name: orders-api-7d8f6c-x2k4p
      uid: "11111111-1111-4111-8111-111111111111"
    ip: "10.0.3.15"
    node: worker-3
  checks:
  - name: readiness
    httpGet:
      port: 8080
      path: /healthz
  - name: metrics
    httpGet:
      port: 9090
      path: /metrics
status:
  sourceNode: system-1
  startedAt: "2026-12-22T10:05:00Z"
  finishedAt: "2026-12-22T10:05:02Z"
  results:
  - targetPodUID: "11111111-1111-4111-8111-111111111111"
    check: readiness
    observedAt: "2026-12-22T10:05:02Z"
    state: Unhealthy
    reason: Timeout
  - targetPodUID: "11111111-1111-4111-8111-111111111111"
    check: metrics
    observedAt: "2026-12-22T10:05:01Z"
    state: Healthy
    latencyMillis: 14
```

`chm-execution` is an illustrative protected namespace, not a finalized name.
Use ownership/labels to associate runs with their RemoteProbe. After aggregation,
delete finished PodProbe resources and check pods with bounded retention. Before
cleanup, copy decision evidence needed by admitted remediation into its request.
Expired runs also need cleanup; retain enough failure diagnostics for operators
without keeping an unbounded history.

### Compact RemoteProbe status

Keep RemoteProbe status compact: current overall and per-pod health, a freshness
timestamp, observed configuration generation, and the last remediation time.
Do not store active-round target snapshots, per-source responses, per-check
results, latencies, or failure history in status. Customers submit no status.
This example shows a current healthy pod and a previous accepted deletion for
the Service; it is not evidence that the current pod was remediated:

```yaml
status:
  observedGeneration: 1
  lastProbeTime: "2026-12-22T10:00:00Z"
  state: Healthy
  lastRemediationTime: "2026-12-22T09:30:03Z"
  endpoints:
  - pod:
      namespace: shop
      name: orders-api-7d8f6c-x2k4p
      uid: "11111111-1111-4111-8111-111111111111"
    state: Healthy
```

Keep bounded active-round observations and per-check failure-window summaries
in controller memory. PodProbe persists individual assignments/results, not the
entire failure window. On restart or leader change, do not mix old assignments
with newly generated rounds: expire superseded runs and collect a fresh full
failure window before admitting new requests; never
infer sustained failure from the summarized Unhealthy state. Existing requests
remain durable in PodRemediation. Reestablish fresh evidence before executing
an outstanding request, or skip it if that evidence cannot be confirmed.

Copy the necessary decision evidence into PodRemediation at admission.
`lastRemediationTime` is the latest `finishedAt` of a `DeleteAccepted` request
originating from this probe UID. Omit it until one exists; skipped/failed requests
do not advance it. It records an accepted deletion, not recovery. Keep it at
probe scope so discovery of replacement pods does not erase it. The controller
derives it from watched requests; this summary is not the global reservation
or the sole input for cooldowns. Retained requests preserve coordination state.

Keep the freshness timestamp so stale Healthy status is not interpreted as a
current observation. Expose provisioning/reporting errors through conditions or
Events; metrics/logs can carry check-level diagnostics without expanding status.

### CoreDNS checks

CoreDNS needs a DNS probe handler; TCP-connect or HTTP health checks alone do not
establish DNS correctness. Define query name/type, transport, expected response,
and timeout. Existing DNS discovery/request code can inform implementation but
does not provide this remediation lifecycle.

Probe endpoint IPs to identify bad replicas. Service-IP checks are separate:
direct endpoint traffic does not traverse Service VIP load balancing, and a
Service-only failure does not identify a pod to delete.

## 3. Remediation trigger: eligibility, concurrency, and tracking

### Per-pod eligibility

A pod is eligible only when all of the following hold:

1. The probe enables `DeletePod`; execution permissions and executor are ready.
2. At least two sources are configured. At least one named check reports target
   errors/timeouts from all required
   off-node sources in each round over `failureWindow`. An application-level
   error must match that check's failure definition; it does not alone prove
   a bad node.
3. There are no gaps for the triggering check: Healthy or Unknown for that check
   breaks its streak. A missed/expired round cannot advance its failure window.
4. At least one other endpoint of the same Service is Healthy in the current
   round and passes the same triggering check from all its required sources. A peer passing
   only a different check is insufficient. Single-endpoint and all-endpoint
   failures are report-only.
5. The same Pod UID is still a valid target and is not terminating.
6. No action already targets that UID; cooldown, repeat-action suppression,
   circuit-breaker, and serving-capacity gates permit admission.

The controller records suppressed-action reasons.
Source count defaults to two and is configurable; exact round freshness, recovery
timeouts, and action-budget thresholds still require agreement.

Keep monitoring continuously while requests are outstanding. In-flight UID
reservations suppress duplicate actions, not checks. Stop targeting removed pod
instances through normal discovery; replacements start fresh health histories.
Revalidate current failure evidence and healthy peers before deletion. Stale or
no-longer-confirmed evidence must produce an explicit non-execution outcome,
not deletion based only on the saved request.

### Concurrency and admission

Eligibility is per pod; admission is controlled by a shared Service budget.
Several pods may qualify at once without all being deleted immediately.

**Initial conservative policy: one active remediation per Service**, owned by
its sole RemoteProbe. Outstanding PodRemediation requests consume that budget.
After a deletion is accepted, keep the Service gate closed until health
observations meet the recovery policy or its bounded timeout is handled;
execution completion alone does not establish available serving capacity.
No recovery phase is stored in RemoteProbe action state.
Continue checking pods while a request is outstanding.
Revalidate queued candidates with fresh evidence before admitting another action.
Different Services may have active actions concurrently, subject to a broader
budget and deduplication for overlapping target Pod UIDs.

**Global pod limit: at most one active remediation per Pod UID**, across all
RemoteProbes, Services, and executors in the cluster. A pod may belong to multiple
Services; separate probes must not independently remediate the same instance.
This limit is distinct from the per-Service budget, which limits actions against
different pods.

The shared controller coordinates admission by creating a cluster-scoped
PodRemediation with a deterministic name derived from action type and Pod UID.
Competing creates for the same action/UID are atomic: one succeeds and others
receive `AlreadyExists`. Never use a fresh name to bypass an existing request.
Hold the reservation while execution is unresolved; retain the completed
record through the suppression period. Other probes expose
`AlreadyBeingRemediated` rather than dispatching another action for that UID.
Each executor also deduplicates request UIDs and serializes execution for the same
UID locally; local serialization alone cannot enforce the cluster-wide limit.

The controller watches PodRemediation resources across all probes. On failover,
rebuild reservations and Service gates from outstanding and retained completed
requests plus health observations before admitting new work. If ownership is
conflicting or cannot be established, block affected work and report the conflict.
Watching a cached list is not a lock: atomic creation protects the same action/UID;
shared budget admission for different pods must still be serialized by the active
controller, not independent per-probe workers.
A new Pod UID is a different target and never inherits an old action.

When Services overlap, count an admitted action against the budgets of every
monitored Service containing the target pod, not just the initiating probe's
Service. Revalidate affected membership and budgets before deletion.

Each action has its own CR, so different executors do not contend on one action
list in RemoteProbe status. Increasing same-Service concurrency later still
requires an explicit serving-capacity budget; separate CRs do not imply unlimited
concurrency.

A Service-wide post-action observation/suppression window and circuit-breaker
thresholds must be defined before implementation. Do not silently adopt
unlimited retries. The existing CheckNodeHealth breaker guards node-condition
publication, not RemoteProbe deletions.

### Action tracking and execution

PodRemediation is a cluster-scoped, one-shot request, following the existing
CheckNodeHealth spec/status pattern:

- The Remote Probe controller owns admission and creates the immutable spec.
- The assigned per-probe executor watches requests and alone writes their status.
- The Remote Probe controller watches execution status to coordinate budgets
  and suppression across probes.

The spec identifies the originating probe UID/generation, target Pod UID, action,
supporting check/evidence, affected Services, and execution expiry. Only an
authorized controller can create requests; labels and probe references are not
authorization by themselves. Executors validate assignment to their owning probe,
current opt-in/generation, target membership/UID, evidence freshness, and budgets
before executing. They never alter the request to target another pod.

Use minimal status: `startedAt`, `finishedAt`, `outcome`, and an optional reason
and message. No Pending/Executing/ObservingRecovery phase machine is required.
An unfinished request is unresolved; explicit outcomes include `DeleteAccepted`,
`TargetAlreadyGone`, `Skipped`, and `Failed`. Errors must not look like successful
execution. Report outcomes directly through the Kubernetes status subresource
with resource-version conflict retries; no executor-to-controller HTTP API is
needed.

Persist the request before execution. Use Pod UID preconditions for deletion.
After a restart, reconcile the same request; never replay a finished request.
If the original UID is already gone, report `TargetAlreadyGone` rather than
delete a replacement or claim that CHM performed the deletion. A lost delete
response may leave the exact attribution unknown; do not claim exactly-once
execution.

An expired request cannot start a new delete attempt. Expiry alone is not proof
that a previously dispatched delete has finished. Resolve outstanding attempts
before freeing their reservations or cleaning up executors. If the probe was
removed or opt-in withdrawn before execution, record a non-execution outcome;
the shared controller needs a recovery path for requests whose executor is
unavailable, without racing an executor status writer.

`DeleteAccepted` means the API accepted deletion, not that the pod has disappeared
or the Service recovered. Continuous RemoteProbe checks and live discovery
establish health independently. Define a bounded Service recovery gate and
explicit timeout reporting before implementation.

The workload controller recreates pods, not CHM. Direct deletion bypasses PDB
eviction admission and must be disclosed; enforce serving-capacity gates.
PDB-respecting eviction needs a separately defined action and permission.
Deletion does not guarantee relocation to another node. Node quarantine, repair,
and workload-specific actions are separately authorized capabilities.

CHM is the common pod-remediation executor for CoreDNS and customer workloads.
Disable overlapping AKS operator remediation before enabling CHM for CoreDNS;
CoreDNS deployment/configuration ownership does not change.

### Example: health CR and one-shot remediation CR

These are illustrative controller-managed results and requests, not extra
manifests customers submit. Field names are proposed.

**1. Current health stays in RemoteProbe.** Pod A's `readiness` check fails
from both sources for five minutes while `metrics` passes. Peer B is Healthy.
Only the aggregate state is published; per-check evidence is internal until
copied into a remediation request. Normal checks continue during execution.

```yaml
apiVersion: clusterhealthmonitor.azure.com/v1alpha1
kind: RemoteProbe
metadata:
  name: orders-api-probe
  uid: "44444444-4444-4444-8444-444444444444"
  generation: 1
status:
  observedGeneration: 1
  lastProbeTime: "2026-12-22T10:05:00Z"
  state: Unhealthy
  endpoints:
  - pod:
      namespace: shop
      name: orders-api-7d8f6c-x2k4p
      uid: "11111111-1111-4111-8111-111111111111"
    state: Unhealthy
  - pod:
      namespace: shop
      name: orders-api-7d8f6c-m8q1z
      uid: "22222222-2222-4222-8222-222222222222"
    state: Healthy
```

**2. Admission creates PodRemediation.** The controller creates this request
only after checking the global UID reservation and all affected Service budgets.
Its deterministic name prevents another probe from admitting the same delete.

```yaml
apiVersion: clusterhealthmonitor.azure.com/v1alpha1
kind: PodRemediation
metadata:
  name: delete-11111111-1111-4111-8111-111111111111
spec:
  remoteProbeRef:
    name: orders-api-probe
    uid: "44444444-4444-4444-8444-444444444444"
    generation: 1
  action: DeletePod
  podRef:
    namespace: shop
    name: orders-api-7d8f6c-x2k4p
    uid: "11111111-1111-4111-8111-111111111111"
  affectedServices:
  - namespace: shop
    name: orders-api
  requestedAt: "2026-12-22T10:05:01Z"
  expiresAt: "2026-12-22T10:05:30Z"
  evidence:
    roundID: round-006
    check: readiness
    failingSince: "2026-12-22T10:00:00Z"
    confirmedAt: "2026-12-22T10:05:00Z"
    sourceNodes: [system-1, system-2]
    healthyPeerUID: "22222222-2222-4222-8222-222222222222"
```

The evidence summary is abbreviated: retain enough bounded observations to
verify continuity, source outcomes, and freshness. A source-name list is not
authorization. The example expiry is illustrative, not a finalized default.

**3. Executor reports directly to PodRemediation status.** It records start
time, performs the UID-preconditioned delete, then records the API outcome.
The controller watches this update; the executor does not write RemoteProbe.

```yaml
status:
  startedAt: "2026-12-22T10:05:02Z"
  finishedAt: "2026-12-22T10:05:03Z"
  outcome: DeleteAccepted
```

The controller reflects this accepted deletion in RemoteProbe's
`lastRemediationTime`, without storing execution details there.

If execution is no longer authorized, an example terminal status is:

```yaml
status:
  finishedAt: "2026-12-22T10:05:02Z"
  outcome: Skipped
  reason: ProbeOptOut
  message: DeletePod is no longer enabled on the originating RemoteProbe
```

**4. Recovery appears in RemoteProbe health.** Normal discovery finds C and
fresh checks show both C and B Healthy. PodRemediation retains A's target UID
and execution outcome; there is no recovery phase to update.

```yaml
status:
  lastProbeTime: "2026-12-22T10:06:00Z"
  state: Healthy
  lastRemediationTime: "2026-12-22T10:05:03Z"
  endpoints:
  - pod:
      namespace: shop
      name: orders-api-7d8f6c-p9r2s
      uid: "33333333-3333-4333-8333-333333333333"
    state: Healthy
  - pod:
      namespace: shop
      name: orders-api-7d8f6c-m8q1z
      uid: "22222222-2222-4222-8222-222222222222"
    state: Healthy
```

Health observations do not prove C is A's replacement or that deletion caused
recovery. Retain the completed request through the suppression period before
cleanup. Request retention must not become an unbounded history.

### Validation and decisions before implementation

Acceptance scenarios:

- Opt-in provisions exact-name grants; action removal/CR deletion revokes them.
- Scaling, zero endpoints, and same-name replacements never broaden permissions.
- Both-source failure, disagreement, missing reports, and insufficient source
  nodes produce the specified health verdicts.
- Source count defaults to 2; 1 is report-only and cannot enable DeletePod.
  Higher counts require all configured sources to agree; insufficient coverage
  never silently reduces the configured requirement.
- System and user nodes are eligible sources under the same placement rules;
  check pods bind to existing nodes without requesting node provisioning.
- Duplicate Service registrations cannot activate multiple probes, including
  concurrent creates.
- A single named check can qualify while another passes; alternating failures
  cannot accumulate across checks and healthy-peer evidence covers the same check.
- Failure-window gaps, all-endpoint failures, stale evidence, and exhausted budgets
  suppress actions visibly.
- Health updates and executor outcomes use different CRs; executor retries
  preserve their own status and never write RemoteProbe action state.
- Two source PodProbe results aggregate into one target verdict; each check
  executor writes only its assigned result CR. Late/mismatched results are
  rejected, and missing results cannot trigger remediation.
- Finished/expired PodProbe resources and check pods are cleaned up without
  removing evidence still needed by an admitted remediation.
- RemoteProbe status contains no per-source/per-check history; controller restart
  rebuilds a full failure window before new admission rather than trusting a
  persisted Unhealthy summary.
- Last remediation time advances only for accepted deletions; normal recovery
  changes health without changing that timestamp.
- Overlapping probes respect Service budgets and target UID deduplication.
- Two probes for overlapping Services cannot admit concurrent actions for the
  same Pod UID; failover reconstructs ownership before allowing new admissions.
- Concurrent creates for the same action/UID yield one PodRemediation, including
  when the probes refer to different Services.
- Checks continue while requests are outstanding; stale evidence blocks deletion
  and replacement UIDs never inherit old decisions.
- Failover rebuilds reservations and suppression from retained requests; cleanup
  cannot release an unresolved deletion or bypass opt-out.
- Cleanup failures remain retryable without deleting customer workload pods.

Decisions remaining:

- Exact RemoteProbe, PodProbe, and PodRemediation schemas, assignment-scoped
  executor RBAC, and check-result retention limits.
- Exact-name executor request discovery/watch permissions and safe recovery of
  unfinished requests when their executor is unavailable.
- Race-safe enforcement of one RemoteProbe per Service.
- Status/target-count limits, executor resource budgets, and provisioning limits.
- Freshness, request expiry/retention, recovery timeout, minimum serving capacity, cooldown, Service-wide
  repeat suppression, and cluster-level circuit-breaker policy.
- Durable shared admission coordination across Services/probes and failover.
- AKS feature consent/provisioning integration and orphan recovery procedures.
