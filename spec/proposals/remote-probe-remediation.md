# Proposal: Remote Probe remediation authorization and lifecycle

**Status:** Draft; design only. This proposal does not add a CRD, controller, RBAC
manifest, or working remediation feature.

## 1. Goal

Let an administrator configure monitoring and opt into pod remediation with one
`RemoteProbe` resource. An authorized AKS provisioning controller manages the
execution identity and permissions; customers do not maintain separate
RoleBindings or lists of generated pod names.

CHM owns Remote Probe pod remediation for both CoreDNS and customer workloads.
AKS operator need not execute individual pod deletions. Before enabling CHM for
CoreDNS, disable overlapping remediation so that only one workflow owns the
action. This does not transfer CoreDNS deployment/configuration ownership.

Node quarantine, node repair, and workload-specific actions are separate
capabilities and are not authorized by `DeletePod`.

## 2. User-facing configuration

The following is a proposed shape, not an installed API. It uses the repository's
existing API group; final Remote Probe schema remains subject to review.

### Customer-submitted RemoteProbe

The administrator submits this configuration. Source-node selection is automatic:
there is no source-node field in the customer-facing `RemoteProbe.spec`.

```yaml
apiVersion: clusterhealthmonitor.azure.com/v1alpha1
kind: RemoteProbe
metadata:
  name: orders-api-probe
spec:
  service:
    name: orders-api
    namespace: shop
  probe:
    httpGet:
      port: 8080
      path: /healthz
  timeout: 2s
  failureWindow: 5m
  actions:
  - DeletePod
```

### Results and decisions in RemoteProbe status

`RemoteProbe` is the only custom resource in this design. The controller records
the active round in its status, probe pods report per-source results there, and
the controller maintains summarized health and action decisions there. Customers
do not submit status or select source nodes.

The following is one status example, not a separate resource. It has one target
to illustrate reporting, not eligibility for remediation, which requires a
healthy peer.

```yaml
status:
  observedGeneration: 1
  lastProbeTime: "2026-12-18T16:00:00Z"
  activeRound:
    id: round-001
    generation: 1
    deadline: "2026-12-18T16:00:30Z"
    targets:
    - pod:
        namespace: shop
        name: orders-api-7d8f6c-x2k4p
        uid: "11111111-1111-4111-8111-111111111111"
      ip: "10.0.3.15"
      node: worker-3
    sources:
    - node: system-1
      results:
      - targetPodUID: "11111111-1111-4111-8111-111111111111"
        observedAt: "2026-12-18T16:00:01Z"
        state: Healthy
        latencyMillis: 12
    - node: system-2
      results:
      - targetPodUID: "11111111-1111-4111-8111-111111111111"
        observedAt: "2026-12-18T16:00:02Z"
        state: Healthy
        latencyMillis: 15
  endpoints:
  - pod:
      namespace: shop
      name: orders-api-7d8f6c-x2k4p
      uid: "11111111-1111-4111-8111-111111111111"
    node: worker-3
    state: Healthy
  conditions:
  - type: Healthy
    status: "True"
    reason: AllEndpointsHealthy
    observedGeneration: 1
    lastTransitionTime: "2026-12-18T16:00:02Z"
```

Probe pods report their source's results in `status.activeRound.sources`,
preserving other sources' reports and controller-owned fields. The controller
verifies actual source nodes against probe
pod placement rather than relying solely on a source's self-reported node name.
It watches RemoteProbe status updates, aggregates evidence across sources and
rounds, and updates `status.endpoints`. A source that does not report before the
round deadline is `Unknown`, not a confirmed target failure.

Run at most one active round per probe. Reports identify the RemoteProbe UID,
generation, and round ID; reject reports from obsolete rounds or configurations.
Status updates use conflict-safe writes so concurrent reports do not overwrite
each other or controller decisions. Scope reporting access to the owning
RemoteProbe; because RBAC cannot restrict individual status fields, enforce
reporter field ownership separately before enabling actions.

The controller requests remediation only when the accumulated results satisfy
the failure window and safety gates in section 5. Keep bounded per-endpoint
failure-window summaries and action state in the same RemoteProbe status, rather
than retaining an unbounded round history. Before replacing the active round,
preserve the evidence needed by any pending action in its status entry.
Metrics and Events expose this state for observation; they are not the input
used to authorize an action.

The probe continuously discovers the Service's pod endpoints, including
replacements and newly scaled replicas. It does not depend on pod-name prefixes.
Service selection is the initial interface; a direct pod-label selector can be
considered separately.

`DeletePod` expresses both the requested action and the administrator's consent
to remediate current and future verified pod endpoints of this Service. It does
not itself grant Kubernetes permission. Omitting actions is report-only and
requires no deletion identity or executor.

Deleting the RemoteProbe is the single opt-out operation. Removing `DeletePod`
also revokes remediation access while leaving monitoring enabled.

## 3. Authorization and ownership

There are three distinct roles:

| Component | Responsibility |
|-----------|----------------|
| Remote Probe controller and probe pods | Measure health and report results in RemoteProbe status; the controller records evidence-backed action decisions there. Probe pods have no workload-deletion permission. |
| AKS provisioning controller | Validate the approved scope and reconcile the per-probe identity, RBAC, executor, and cleanup. |
| Per-probe CHM executor | Independently validate a remediation request and delete its exact authorized pod instance. |

The provisioning controller is a privileged component installed through an
explicitly authorized AKS feature-enablement path. Its ability to create
ServiceAccounts, RBAC, and executor Deployments must be granted at installation;
it cannot grant itself those privileges.

For the initial model, RemoteProbe creation and mutation are restricted to
trusted cluster administrators, including enabling actions and changing
targets. Kubernetes does not automatically check pod-deletion authority when
authorizing a RemoteProbe write. Delegated authors therefore require an
additional admission authorization design before support is enabled.

Approval authorizes future endpoint membership, not just today's pod names.
Users able to change Service selectors, endpoint membership, or matching pod
labels can affect that membership. These mutation rights must be consistent
with the intended trust boundary. Per-pod RBAC does not establish trusted
membership by itself.

### Proposed deployment topology

The diagram proposes hosting the shared controllers in the AKS-managed control
plane (CCP), while probe pods and per-probe executors run in the customer's
cluster. Controller hosting is a deployment decision to confirm before
implementation; the namespace and identity boundaries below apply regardless.

```mermaid
flowchart TB
    admin["Cluster administrator"]

    subgraph ccp["AKS-managed control plane (proposed CCP placement)"]
        controller["Shared Remote Probe controller"]
        provisioner["Privileged AKS provisioning controller"]
    end

    subgraph cluster["Customer Kubernetes cluster"]
        api["Kubernetes API: cluster-scoped RemoteProbe<br/>status: active round, results, and action state"]

        subgraph execution["AKS-controlled execution namespace"]
            executor["Dedicated executor Deployment per RemoteProbe"]
            identity["Dedicated ServiceAccount per RemoteProbe"]
            probes["Short-lived probe pods<br/>on distinct system nodes"]
        end

        subgraph target["Target namespace: shop (or kube-system for CoreDNS)"]
            service["Customer Service and EndpointSlices"]
            pods["Target workload pods"]
            grants["Per-probe Role and RoleBinding<br/>exact pod names; get/delete only"]
        end

        monitor["Overlay CHM metrics component<br/>customer-cluster Deployment"]
    end

    admin -->|"Create / update / delete RemoteProbe"| api
    controller -->|"Watch configuration; publish actions and health"| api
    controller -->|"Schedule probe rounds"| probes
    probes -->|"Cross-node requests to endpoint IPs"| pods
    probes -->|"Report results"| api
    provisioner -->|"Watch approved configuration and membership"| api
    provisioner -->|"Provision / clean up"| executor
    provisioner -->|"Provision / clean up"| identity
    provisioner -->|"Maintain / revoke exact-name grants"| grants
    executor -->|"Runs as"| identity
    grants -.->|"Authorizes identity in target namespace"| identity
    executor -->|"Watch action state; validate and delete exact Pod UID via API"| api
    api -->|"Authorized deletion"| pods
    service -.->|"Endpoint discovery"| pods
    monitor -->|"Read results; expose customer-scrapable metrics"| api
```

Arrows to pods show logical traffic or effects, not a bypass of API authorization.
The executor deletes pods through the Kubernetes API using its own ServiceAccount;
it never receives the provisioning controller's credentials. The RoleBinding is
in the target namespace and references the ServiceAccount in the protected
execution namespace.

Namespace boxes are access boundaries, not node-placement guarantees. Probe
placement must exclude the target's node for each measurement; executors need
not run on the target node. The overlay metrics component is shared, as are the
controllers. Only the executor, execution identity, and deletion grants are
dedicated to each action-enabled RemoteProbe.

## 4. Dedicated identity and dynamic per-pod RBAC

Each action-enabled RemoteProbe has one dedicated ServiceAccount and executor,
not one executor per pod or probe round. Initially place these in an
AKS-controlled execution namespace where workload users cannot create pods
using those ServiceAccounts or modify the executors.

Create a dedicated Role and RoleBinding in the target namespace. Bind the Role
to the probe's execution ServiceAccount. The deletion rule lists exact current
target names:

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

Kubernetes RBAC does not support a Service selector or name prefix such as
`orders-*` in `resourceNames`. The provisioning controller watches membership,
adds new exact names, and removes obsolete names. It verifies Pod references
against live pods and the Service selection rather than trusting names alone.
Non-Pod endpoints are never deletion targets.

**When there are no eligible pods, remove the pod-access rule or binding. Never
write an empty `resourceNames` list: that would remove the name restriction.**

Discovery remains a controller responsibility; the executor does not need
namespace-wide pod listing or RBAC mutation privileges. Any permission to read
RemoteProbe state or report outcomes is separately scoped and must not allow the
executor to manufacture authorizations.

Monitoring continues during grant reconciliation, but deletion is gated until
the current authorization is ready. Permission failures are reported explicitly,
not treated as successful remediation. Every action still revalidates the
target, since RBAC updates and endpoint discovery are not atomic.

RBAC matches pod names, not UIDs. A same-name replacement intentionally remains
within scope. A different generated name requires a grant update. Keeping
permissions synchronized with membership is the extra lifecycle work compared
with namespace-wide deletion access.

## 5. Action execution

The probe controller records a pending action in `RemoteProbe.status`, identifying
the probe UID and generation, action ID, target namespace/name/UID, supporting
round ID, and retained decision evidence. The executor watches that same CR and
reports the action outcome in status. No separate action or round CR is created.
Only the designated controller may author pending decisions; probe reporters
cannot modify them or invoke the executor as a deletion proxy.

Before deletion, the executor verifies:

1. The RemoteProbe still exists, is not terminating, and still enables the
   action for the request's generation.
2. The target is a live verified endpoint of the configured Service, in the
   authorized namespace, with the expected Pod UID.
3. Fresh probe evidence satisfies the sustained-failure policy and safety gates.
4. No duplicate or conflicting action is in flight.

Safety gates include sufficient independent off-target probing sources, a
healthy peer in the same round, available serving capacity, serialized
remediation per Service, cooldown, and circuit-breaking. Missing/stale evidence,
single-endpoint Services, and service-wide failures are report-only. Multiple
RemoteProbes targeting the same Service must not bypass shared action limits.
Precise thresholds and evidence freshness require agreement before implementation.

Deletion uses a UID precondition. A delayed decision about UID A must not delete
a same-name replacement with UID B. The replacement continues to be monitored
and needs its own failure evidence.

Persist action IDs and outcomes in RemoteProbe status so a restart after deletion but before status
reporting cannot cause another destructive action. A missing original UID is
reported as already gone, not proof that CHM successfully repaired the Service.
Recovery requires observing replacement availability and Service health.

The workload controller, not CHM, recreates deleted pods. Deletion does not
guarantee placement on another node. Direct deletion bypasses PodDisruptionBudget
eviction admission; the API must disclose this and enforce its own availability
gates. Supporting PDB-respecting eviction would require a separately defined
action and permission.

## 6. Resource lifecycle

Use the RemoteProbe UID in managed-resource identities to distinguish deletion
and recreation of a CR with the same name. The target Service reference is
immutable initially; retargeting requires recreating the RemoteProbe rather
than silently transferring an existing approval.

| Change | Required reconciliation |
|--------|-------------------------|
| Create with `DeletePod` | Register cleanup finalizer before provisioning; create identity, exact-name grants, and executor. Enable actions only after readiness. |
| Endpoint membership changes | Add new target names and remove departed names; revalidate before every action. |
| Executor crashes | Restart it and resume from persistent action state without replaying deletion against replacements. |
| Remove `DeletePod` | Stop accepting actions, revoke deletion grants, remove executor and unused identity; continue report-only probing. |
| Delete RemoteProbe | Stop probing/actions, revoke grants, remove executor/identity and temporary probe pods, then release the finalizer. Round and action state disappear with the CR. |

Use owner references to the cluster-scoped RemoteProbe where Kubernetes
ownership rules permit, as a garbage-collection backstop. Use a finalizer for
ordered revocation, with idempotent reconciliation after partial failures.
Do not delete customer workload pods as part of feature cleanup.

Revocation and API requests are not transactional. An already authorized or
accepted deletion may finish while opt-out is being processed; it cannot be
undone. Do not promise instantaneous cancellation.

If cleanup fails, expose the error and keep the CR terminating for retry.
Provide an administrator recovery procedure for unavailable controllers or
manual finalizer removal, including checking for orphaned grants and executors.
Periodic orphan reconciliation should remove managed resources whose owning
RemoteProbe UID no longer exists, without touching unrelated resources.

## 7. Status and operational visibility

Alongside endpoint health and probe freshness, expose:

- Authorization/executor readiness for the observed generation.
- Provisioning, forbidden-action, and cleanup failures.
- Last action ID, target UID, outcome, and recovery observation.
- Reasons actions were suppressed, such as insufficient evidence or cooldown.

Emit Events and metrics for actions and failures. Per-probe identities make
Kubernetes audit records attributable to a probe, but are not an authorization
substitute. Reporting an action error must not stop report-only health checks.

One executor Deployment per probe has an idle resource and rollout cost.
Capacity limits, target-count/RBAC-size limits, and provisioning rate limits
must be established before broad rollout; large target sets must fail explicitly
rather than fall back to unrestricted permissions.

## 8. CoreDNS integration and boundaries

CoreDNS uses the same executor/permission model as customer workloads. A DNS
probe handler is needed in addition to HTTP/TCP/gRPC: a TCP connection or a
successful HTTP health endpoint does not establish DNS resolution correctness.

Keep direct pod-IP DNS checks separate from Service-IP checks. Direct endpoint
traffic does not traverse Service VIP load balancing. A Service-only failure
does not identify a pod to delete. Initial remediation targets Ready-but-remotely
unreachable endpoints; crash-looping or non-Ready pods need a separate policy.

Existing DNS discovery and request code can inform implementation, but today's
checks do not supply this authorization or action lifecycle. The existing
CheckNodeHealth circuit breaker guards node-condition publication, not
RemoteProbe deletions; a remediation action budget must be implemented explicitly.

## 9. Acceptance scenarios for implementation

- Report-only probes create no deletion grants or executors.
- Unauthorized authors cannot provision or expand remediation permissions.
- Initial targets receive exact-name permissions; unrelated pods cannot be
  deleted by the executor's identity.
- Scaling and rolling updates add/remove names without broadening access.
- Zero endpoints remove access rather than generating unrestricted rules.
- Same-name replacements remain monitored; stale UID actions cannot delete them.
- Insufficient sources, all-endpoint failures, stale evidence, and exhausted
  budgets suppress actions with visible reasons.
- Controller/executor restarts and duplicate requests do not repeat actions.
- Removing the action or CR revokes access and cleans up only dedicated resources.
- Failed cleanup remains visible and retryable; same-name CR recreation cannot
  inherit old actions or identities.
- Overlapping probes and any legacy CoreDNS remediation cannot independently
  delete replicas past the shared availability budget.

## 10. Decisions remaining before implementation

- Exact RemoteProbe status schema, status size limits, and enforcement of
  reporter/controller/executor field ownership.
- Failure/cooldown thresholds, source selection, and minimum serving capacity.
- How shared Service action budgets survive failover and coordinate executors.
- AKS feature-enablement consent and privileged provisioning integration.
- Orphan recovery procedures, scale limits, and executor resource budgets.
