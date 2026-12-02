REGISTRY ?= ghcr.io
ifndef TAG
	TAG ?= $(shell git rev-parse --short=7 HEAD)
endif
CLUSTER_HEALTH_MONITOR_IMAGE_VERSION ?= $(TAG)
CLUSTER_HEALTH_MONITOR_IMAGE_NAME ?= cluster-health-monitor
# The GPU variant carries the CUDA payload, so it ships under its own name and non-GPU nodes never pull it.
GPU_IMAGE_NAME ?= $(CLUSTER_HEALTH_MONITOR_IMAGE_NAME)-gpu

## --------------------------------------
## Build
## --------------------------------------

.PHONY: build
build: ## Build binaries.
	go build -o bin/clusterhealthmonitor ./cmd/clusterhealthmonitor

.PHONY: run-clusterhealthmonitor
run-clusterhealthmonitor: ## Run a controllers from your host.
	go run ./cmd/clusterhealthmonitor/main.go

## --------------------------------------
## Images
## --------------------------------------

OUTPUT_TYPE ?= type=registry
BUILDX_BUILDER_NAME ?= img-builder
QEMU_VERSION ?= 7.2.0-1
BUILDKIT_VERSION ?= v0.18.1
PLATFORM ?= linux/amd64,linux/arm64
# The CUDA payload is amd64-only.
GPU_PLATFORM ?= linux/amd64

.PHONY: push
push:
	$(MAKE) OUTPUT_TYPE="type=registry" docker-build-cluster-health-monitor

.PHONY: push-gpu
push-gpu:
	$(MAKE) OUTPUT_TYPE="type=registry" docker-build-cluster-health-monitor-gpu

# By default, docker buildx create will pull image moby/buildkit:buildx-stable-1 and hit the too many requests error
.PHONY: docker-buildx-builder
docker-buildx-builder:
	@if ! docker buildx ls | grep $(BUILDX_BUILDER_NAME); then \
		docker run --rm --privileged mcr.microsoft.com/mirror/docker/multiarch/qemu-user-static:$(QEMU_VERSION) --reset -p yes; \
		docker buildx create --driver-opt image=mcr.microsoft.com/oss/v2/moby/buildkit:$(BUILDKIT_VERSION) --name $(BUILDX_BUILDER_NAME) --use; \
		docker buildx inspect $(BUILDX_BUILDER_NAME) --bootstrap; \
	fi

.PHONY: docker-build-cluster-health-monitor
docker-build-cluster-health-monitor: docker-buildx-builder
	docker buildx build \
		--file docker/$(CLUSTER_HEALTH_MONITOR_IMAGE_NAME).Dockerfile \
		--output=$(OUTPUT_TYPE) \
		--platform="$(PLATFORM)" \
		--pull \
		--tag $(REGISTRY)/$(CLUSTER_HEALTH_MONITOR_IMAGE_NAME):$(CLUSTER_HEALTH_MONITOR_IMAGE_VERSION) .

.PHONY: docker-build-cluster-health-monitor-gpu
docker-build-cluster-health-monitor-gpu: docker-buildx-builder
	docker buildx build \
		--file docker/$(GPU_IMAGE_NAME).Dockerfile \
		--output=$(OUTPUT_TYPE) \
		--platform="$(GPU_PLATFORM)" \
		--pull \
		--tag $(REGISTRY)/$(GPU_IMAGE_NAME):$(CLUSTER_HEALTH_MONITOR_IMAGE_VERSION) .

## -----------------------------------
## Tests
## -----------------------------------

.PHONY: test-e2e
test-e2e:
	ginkgo -v -p --race ./test/e2e/

.PHONY: test-unit
test-unit:
	go test --race $$(go list ./... | grep -v /e2e)

## --------------------------------------
## Local Test with Kind
## --------------------------------------

GIT_ROOT = $(shell git rev-parse --show-toplevel)
LOCAL_IMAGE_NAME = cluster-health-monitor
LOCAL_GPU_TEST_IMAGE_NAME = cluster-health-monitor-gpu-e2e
LOCAL_FAKE_DEVICE_PLUGIN_IMAGE_NAME = cluster-health-monitor-fake-device-plugin
LOCAL_IMAGE_TAG = test-latest
KIND_CLUSTER_NAME ?= chm-test
KUBECONFIG ?= $(HOME)/.kube/config

.PHONY: kind-create-cluster
kind-create-cluster:
	@if kind get clusters | grep -q "^$(KIND_CLUSTER_NAME)$$"; then \
		echo "Kind cluster '$(KIND_CLUSTER_NAME)' already exists, skipping creation"; \
	else \
		echo "Creating Kind cluster '$(KIND_CLUSTER_NAME)' with 3 nodes"; \
		{ \
			echo "kind: Cluster"; \
			echo "apiVersion: kind.x-k8s.io/v1alpha4"; \
			echo "nodes:"; \
			echo "- role: control-plane"; \
			echo "- role: worker"; \
			echo "- role: worker"; \
		} | kind create cluster --name $(KIND_CLUSTER_NAME) --config=-; \
		: "Configure CoreDNS with 2 replicas on different nodes so CheckNodeHealth can successfully run the PodNetwork checker"; \
		echo "Configuring CoreDNS with 2 replicas spread across nodes"; \
		kubectl --context kind-$(KIND_CLUSTER_NAME) patch deployment coredns -n kube-system -p '{"spec":{"replicas":2,"strategy":{"type":"RollingUpdate","rollingUpdate":{"maxSurge":0,"maxUnavailable":1}},"template":{"spec":{"affinity":{"podAntiAffinity":{"requiredDuringSchedulingIgnoredDuringExecution":[{"labelSelector":{"matchLabels":{"k8s-app":"kube-dns"}},"topologyKey":"kubernetes.io/hostname"}]}}}}}}'; \
		kubectl --context kind-$(KIND_CLUSTER_NAME) rollout status deployment coredns -n kube-system --timeout=120s; \
		: "AKS does not expose control-plane nodes; make all Kind nodes available for checker pods without production tolerations"; \
		kubectl --context kind-$(KIND_CLUSTER_NAME) taint nodes -l node-role.kubernetes.io/control-plane node-role.kubernetes.io/control-plane:NoSchedule-; \
	fi

.PHONY: kind-build-image
kind-build-image:
	docker build \
		--file ${GIT_ROOT}/docker/$(LOCAL_IMAGE_NAME).Dockerfile \
		--tag $(LOCAL_IMAGE_NAME):$(LOCAL_IMAGE_TAG) .

.PHONY: kind-load-image
kind-load-image: kind-build-image
	kind load docker-image $(LOCAL_IMAGE_NAME):$(LOCAL_IMAGE_TAG) --name $(KIND_CLUSTER_NAME)

.PHONY: kind-build-gpu-test-image
kind-build-gpu-test-image: kind-build-image
	docker build \
		--file ${GIT_ROOT}/test/e2e/testdata/gpu-sim.Dockerfile \
		--build-arg BASE_IMAGE=$(LOCAL_IMAGE_NAME):$(LOCAL_IMAGE_TAG) \
		--tag $(LOCAL_GPU_TEST_IMAGE_NAME):$(LOCAL_IMAGE_TAG) .

.PHONY: kind-load-gpu-test-image
kind-load-gpu-test-image: kind-build-gpu-test-image
	kind load docker-image $(LOCAL_GPU_TEST_IMAGE_NAME):$(LOCAL_IMAGE_TAG) --name $(KIND_CLUSTER_NAME)

.PHONY: kind-build-fake-device-plugin-image
kind-build-fake-device-plugin-image:
	docker build \
		--file ${GIT_ROOT}/test/e2e/testdata/fake-device-plugin.Dockerfile \
		--tag $(LOCAL_FAKE_DEVICE_PLUGIN_IMAGE_NAME):$(LOCAL_IMAGE_TAG) .

.PHONY: kind-load-fake-device-plugin-image
kind-load-fake-device-plugin-image: kind-build-fake-device-plugin-image
	kind load docker-image $(LOCAL_FAKE_DEVICE_PLUGIN_IMAGE_NAME):$(LOCAL_IMAGE_TAG) --name $(KIND_CLUSTER_NAME)

.PHONY: kind-export-kubeconfig
kind-export-kubeconfig:
	kind export kubeconfig --name $(KIND_CLUSTER_NAME)

.PHONY: kind-apply-manifests
kind-apply-manifests: kind-export-kubeconfig
	kubectl apply -k ${GIT_ROOT}/manifests/overlays/test

.PHONY: kind-delete-deployment
kind-delete-deployment: kind-export-kubeconfig
	kubectl delete -k ${GIT_ROOT}/manifests/overlays/test

.PHONY: kind-redeploy
kind-redeploy: kind-delete-deployment kind-load-image kind-load-gpu-test-image kind-load-fake-device-plugin-image kind-apply-manifests
	@echo "Redeployed cluster health monitor to Kind cluster '$(KIND_CLUSTER_NAME)'"

.PHONY: kind-delete-cluster
kind-delete-cluster:
	kind delete cluster --name $(KIND_CLUSTER_NAME)

.PHONY: kind-setup-e2e
kind-setup-e2e: kind-create-cluster kind-deploy-metrics-server kind-load-image kind-load-gpu-test-image kind-load-fake-device-plugin-image

.PHONY: kind-deploy-metrics-server
kind-deploy-metrics-server: kind-export-kubeconfig
	@echo "Deploying metrics-server to Kind cluster"
	kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml
	kubectl patch deployment metrics-server -n kube-system --type='json' -p='[{"op": "add", "path": "/spec/template/spec/containers/0/args/-", "value": "--kubelet-insecure-tls"}]'
	@echo "Waiting for metrics-server to be ready"
	kubectl wait --for=condition=available --timeout=120s deployment/metrics-server -n kube-system

.PHONY: kind-test-local
kind-test-local: kind-setup-e2e kind-apply-manifests
	@echo "Cluster health monitor deployed to Kind cluster '$(KIND_CLUSTER_NAME)'"
	@echo "Use 'make kind-export-kubeconfig' to set the kubectl context for Kind cluster '$(KIND_CLUSTER_NAME)'"
	@echo "Use 'kubectl -n kube-system get pods' to check the status"
	@echo "Use 'kubectl -n kube-system port-forward deployment/cluster-health-monitor 9800' to access metrics"
	@echo "Use 'make kind-redeploy' to redeploy the cluster health monitor"
	@echo "Use 'make kind-delete-cluster' when you're done testing"

## -----------------------------------
## Cleanup
## -----------------------------------

.PHONY: clean-bin
clean-bin: ## Remove all generated binaries
	rm -rf ./bin
