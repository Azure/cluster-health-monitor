# Development and testing

This page covers contributor workflows. For user installation, see [Getting started](getting-started.md).

## Prerequisites

- Go, using the version declared in `go.mod`
- Docker
- `kubectl`
- [Kind](https://kind.sigs.k8s.io/docs/user/quick-start/)
- [Ginkgo](https://onsi.github.io/ginkgo/#getting-started) for end-to-end tests

## Unit tests

Run all non-E2E tests with the race detector:

```bash
make test-unit
```

## End-to-end tests

Run the full E2E workflow, including cluster setup and cleanup:

```bash
make test-e2e
```

The E2E workflow supports:

- `E2E_SKIP_CLUSTER_SETUP=true` to use an existing Kind cluster.
- `E2E_SKIP_CLUSTER_CLEANUP=true` to preserve the cluster after tests.
- `KIND_CLUSTER_NAME=<name>` to select the Kind cluster name.

Set up an E2E Kind cluster and load the required images without deploying the application:

```bash
make kind-setup-e2e
```

## Local Kind environment

Create a three-node Kind cluster, build and load the images, deploy Metrics Server, and apply the test manifests:

```bash
make kind-test-local
```

Use a custom cluster name if needed:

```bash
KIND_CLUSTER_NAME=my-chm-cluster make kind-test-local
```

### Useful commands

Export the Kind kubeconfig:

```bash
make kind-export-kubeconfig
```

Redeploy after code changes:

```bash
make kind-redeploy
```

Port-forward continuous-check metrics:

```bash
kubectl -n kube-system port-forward deployment/cluster-health-monitor 9800:9800
```

Port-forward Check Node Health controller metrics:

```bash
kubectl -n kube-system port-forward deployment/checknodehealth-controller 8080:8080
```

Delete the local cluster:

```bash
make kind-delete-cluster
```

## Build binaries

Build the continuous-check binary:

```bash
make build
```

The output is written under `bin/`.

Run the continuous-check entry point from the host:

```bash
make run-clusterhealthmonitor
```

The process still expects in-cluster Kubernetes configuration, so the Kind deployment workflow is generally more useful for end-to-end local validation.

## Build images

Build and push the standard multi-architecture image:

```bash
REGISTRY=<registry> CLUSTER_HEALTH_MONITOR_IMAGE_VERSION=<tag> make push
```

Build and push the amd64 GPU image:

```bash
REGISTRY=<registry> CLUSTER_HEALTH_MONITOR_IMAGE_VERSION=<tag> make push-gpu
```

## Generated APIs and manifests

See:

- [API generation instructions](../apis/README.md)
- [Controller RBAC generation instructions](../pkg/controller/README.md)

Regenerate derived files when changing API types or kubebuilder RBAC annotations.

## Automated Go security updates

The [Go security updates workflow](../.github/workflows/go-security-updates.yml)
scans Go dependencies, reads open Dependabot alerts, and creates a draft PR on a
unique `automation/go-security-updates-<run-id>-<attempt>` branch for each run
that produces dependency changes. It updates the root module and the fake device
plugin module to the highest patched version required by the scan findings and alerts,
without downgrading already-newer dependencies. It runs `go mod tidy` and both
modules' unit tests before publishing. Verification accepts alerted dependencies
removed from the module graph by these updates, while still checking patched
versions for those that remain. Failed API requests, dependency resolution,
or tests fail the workflow rather than publishing an unvalidated update.
Stale alerts for dependencies already absent from the module graph are reported
and skipped without modifying dependencies.

The workflow installs `govulncheck` v1.1.4 and scans both modules at module level
before and after updates, including dependencies whose vulnerable code is not
called. Fixable findings from the initial scan drive updates even when no
Dependabot alert exists. They are combined with alert-driven updates, selecting
the highest required patched version per module. Pre-existing findings without
a usable dependency fix (including toolchain findings) are reported for manual
attention without blocking unrelated fixes.

Findings are compared by manifest, module, and Go advisory ID (with CVE
aliases included in reports). Newly introduced known vulnerabilities trigger further dependency
updates to the scanner's patched versions, followed by another scan. This repair
loop permits up to three rounds and preserves the original patched-version
requirements. Both modules' unit tests run after the final repairs.

Scanner/database failures, newly introduced vulnerabilities without an available
compatible fix, and findings remaining after three rounds fail the workflow
without publishing a PR. The run summary reports remediation blockers.
Standard-library/toolchain findings introduced by an update also block
publication but require manual remediation. Container vulnerabilities are not
covered by this dependency scan. This checks known vulnerabilities in the Go
vulnerability database, not undisclosed vulnerabilities.

To enable it, merge the workflow and add a repository Actions secret named
`GO_SECURITY_UPDATES_TOKEN`. Use a fine-grained personal access token restricted
to this repository, with **Dependabot alerts: read**, **Contents: read and write**,
**Pull requests: read and write**, and **Actions: read and write** (to dispatch the
worker workflow). Follow the organization's token approval
policy. Do not use the default `GITHUB_TOKEN`: it cannot read Dependabot alerts,
and PRs it creates normally do not trigger downstream CI. This setup does not
change the repository's existing Dependabot configuration.

The coordinator retrieves alerts and records the default-branch commit, then
creates a unique `automation/go-security-validation-<run-id>-<attempt>` branch
at that commit. It dispatches the separate
[worker workflow](../.github/workflows/go-security-update-worker.yml) on that
branch. Both workflow files must be merged into the default branch before use.
The worker installs dependencies, scans, updates, and tests using only the
read-only `GITHUB_TOKEN` (**Contents: read**, **Actions: read** for downloading
the coordinator's alerts artifact). It never receives `GO_SECURITY_UPDATES_TOKEN`.
Planner tests run on PR refs for pull requests and inside the worker for
scheduled/manual updates, not in the default-branch coordinator.

Cache scope follows the workflow run's ref, not the checkout ref. Dispatching a
new run on the temporary branch keeps worker cache writes out of the default
branch's scope; simply checking out a copy branch within the coordinator would
not. Automatic `setup-go` caching remains disabled as an additional precaution.
This isolation does not make arbitrary dependency code trustworthy.

Credential-bearing coordinator jobs run on fresh GitHub-hosted runners and do
not execute dependency code. The waiting job checks out `github.workflow_sha`
to execute orchestration code from the running workflow's commit, rather than
executing code selected by a cross-job output. The coordinator waits up to 50 minutes for exactly
one worker run, verifying its branch, commit, event, workflow, repository, first
attempt, and successful completion before publication. Duplicate runs,
provenance mismatches, failures, and timeouts block publication. Review worker
logs and its run summary for remediation failures.

After successful scans and tests, the worker uploads the four dependency
files and the report as a short-lived artifact. The publishing job checks out
the same recorded commit and downloads only that verified worker run's artifact
outside the checkout and validates the complete file allowlist, rejecting
symlinks, special files, and missing or unexpected files before copying anything.
It never executes code from that artifact. Keep branch protection and required
PR checks enabled: artifacts are treated as untrusted proposed dependency
changes, not authorization to modify arbitrary repository files. Give the PAT
an expiration and rotate it according to organization policy; a short-lived
GitHub App token is preferable if the repository has suitable App infrastructure.
The coordinator deletes its temporary branch after completion, including failed
runs when cleanup can execute. A cancelled run or failed cleanup can leave a
branch behind; remove only the branch identified in that run's preparation logs.
To retry, start a new coordinator run or rerun all jobs rather than rerunning the
worker alone. The read-only coordinator wait/publication jobs have **Actions:
read** for run verification and cross-run artifact downloads.

The default schedule is daily at 09:00 UTC. Change `on.schedule[].cron` in the
[workflow](../.github/workflows/go-security-updates.yml) to configure the cadence:

```yaml
on:
  schedule:
    - cron: "0 9 * * *" # Daily at 09:00 UTC
```

Other example schedules (all in UTC):

| Frequency | Cron expression |
| --- | --- |
| Monday at 09:00 | `0 9 * * 1` |
| Monday and Thursday at 09:00 | `0 9 * * 1,4` |
| Every six hours | `0 */6 * * *` |

Merge schedule changes into the repository's default branch for them to take
effect. GitHub Actions does not support repository variables in cron expressions,
and scheduled runs may be delayed during periods of high load.

Use **Actions > Go security updates > Run workflow** for an on-demand
check; updates always start from the repository's default branch. The workflow
does not run updates on pull request events.

No PR is created without a dependency diff. Each run uses a new automation
branch rather than refreshing an earlier PR. After successfully publishing the
new draft, it closes all older open PRs targeting the default branch from
matching same-repository automation branches and deletes their branches.
This includes ready-for-review PRs, so only the latest automation PR remains
open. Each new run starts from the default branch and recomputes all required
updates rather than incorporating manual changes from older PRs. If validation
or publication fails, or no new PR is created, existing PRs are retained.
The [branch cleanup workflow](../.github/workflows/go-security-branch-cleanup.yml)
deletes matching same-repository automation branches after their PRs merge,
using a job-scoped `GITHUB_TOKEN` with **Contents: write** and without checking
out or executing PR code. PRs manually closed without merging retain their
branches; superseded PR branches are deleted by the publisher as described above.
Unfixed alerts,
replaced modules, and unsupported manifests are reported
for manual attention. Go standard-library/toolchain and container-image fixes
are outside this workflow's scope. Review Go directive changes, transitive
updates, and CI results before merging; the workflow never merges PRs.

To run the planner tests locally (including an offline scanner integration test):

```bash
go install golang.org/x/vuln/cmd/govulncheck@v1.1.4
python3 -m unittest discover -s .github/scripts -p 'test_go_security_*.py' -v
```
