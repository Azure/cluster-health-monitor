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

## Go dependency security updates

Native Dependabot detects known vulnerable Go dependencies and can open fix PRs
for the root module and the fake device plugin module. The
[Dependabot configuration](../.github/dependabot.yml) sets
`open-pull-requests-limit: 0` for both Go entries to disable routine version-update
PRs without disabling security-update PRs. The required daily schedule applies
to version updates, not the timing of vulnerability alerts or security fixes.
The existing GitHub Actions dependency-update configuration is unchanged.

After merging the configuration into the default branch, a repository
administrator must enable the dependency graph, Dependabot alerts, and
Dependabot security updates under **Settings > Advanced Security** (subject to
organization policy). The configuration file alone does not enable these
settings. Confirm both Go modules appear under **Insights > Dependency graph**
and check **Security > Dependabot** for alerts and update failures.

No custom workflow, personal access token, or GitHub App credentials are needed.
Dependabot opens ready-for-review PRs, not drafts; review their dependency diffs
and CI results before merging. Existing PR-triggered workflows, including Trivy,
can run on these PRs, subject to repository policy and Dependabot's restricted
access to secrets.

Detection depends on GitHub's advisory and dependency-graph coverage. Alerts
without an available or resolvable fix may require manual remediation. Container
OS packages and bundled GPU libraries remain covered separately by Trivy; this
configuration does not automatically remediate those findings.

### Go toolchain updates

Dependabot security updates do not cover the Go standard library or toolchain,
which is where most recent CVE fixes in this repository were needed. To track
toolchain releases, the `docker` entry in the Dependabot configuration checks
the Dockerfiles under `docker/` and `test/e2e/testdata/` daily and opens one
grouped PR when newer base-image tags exist, including
`mcr.microsoft.com/oss/go/microsoft/golang`. Images whose tags come from build
arguments, such as the CUDA images, are not updated.

Dependabot updates only the Dockerfiles. When its PR bumps the Go builder image,
update the matching versions in the same PR before merging:

- The `go` directive in `go.mod` and `test/e2e/testdata/fake-device-plugin/go.mod`
- The `mcr.microsoft.com/oss/go/microsoft/golang` image tags in
  [`.github/workflows/ci.yml`](../.github/workflows/ci.yml)
