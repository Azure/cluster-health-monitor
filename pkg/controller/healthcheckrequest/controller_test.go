package healthcheckrequest

import (
	"context"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	healthv1alpha1 "github.com/Azure/aks-health-signal/api/health/v1alpha1"
	chmv1alpha1 "github.com/Azure/cluster-health-monitor/apis/chm/v1alpha1"
)

func newScheme() *runtime.Scheme {
	scheme := runtime.NewScheme()
	if err := chmv1alpha1.AddToScheme(scheme); err != nil {
		panic(err)
	}
	if err := healthv1alpha1.AddToScheme(scheme); err != nil {
		panic(err)
	}
	return scheme
}

func TestReconcilePreservesOtherProviderSignal(t *testing.T) {
	tests := []struct {
		name                        string
		existingCHMSignal           bool
		completedOtherProviderCheck bool
	}{
		{name: "creates CHM signal"},
		{name: "reuses labeled CHM signal by owner UID", existingCHMSignal: true},
		{name: "ignores completed check owned by another provider", completedOtherProviderCheck: true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			ctx := context.Background()
			scheme := newScheme()
			now := metav1.Now()
			passed := chmv1alpha1.CheckNodeHealthStatus{
				FinishedAt: &now,
				Conditions: []metav1.Condition{{
					Type:               ConditionTypeHealthy,
					Status:             metav1.ConditionTrue,
					Reason:             "CheckPassed",
					Message:            "PodNetwork: Healthy\nPodStartup: Healthy",
					LastTransitionTime: now,
				}},
			}
			hcr := &healthv1alpha1.HealthCheckRequest{
				ObjectMeta: metav1.ObjectMeta{Name: "test-hcr", UID: types.UID("test-hcr-uid")},
				Spec: healthv1alpha1.HealthCheckRequestSpec{
					Scope:     healthv1alpha1.HealthCheckRequestScopeNode,
					TargetRef: &healthv1alpha1.TargetRef{Name: "test-node"},
				},
			}
			manual := &healthv1alpha1.HealthSignal{
				ObjectMeta: metav1.ObjectMeta{
					Name:   "a-manual-lab-a",
					UID:    types.UID("manual-uid"),
					Labels: map[string]string{"health.aks.io/provider": "lab-a"},
					OwnerReferences: []metav1.OwnerReference{{
						APIVersion: healthv1alpha1.GroupVersion.String(),
						Kind:       HealthCheckRequestKind,
						Name:       hcr.Name,
						UID:        hcr.UID,
					}},
				},
				Spec: healthv1alpha1.HealthSignalSpec{Type: healthv1alpha1.NodeHealth},
				Status: healthv1alpha1.HealthSignalStatus{Conditions: []metav1.Condition{{
					Type:               "Ready",
					Status:             metav1.ConditionUnknown,
					Reason:             "ManualWaiting",
					Message:            "Operator has not approved",
					LastTransitionTime: now,
				}}},
			}
			objects := []client.Object{hcr, manual}
			chmName := "test-hcr-clusterhealthmonitor"
			if tt.existingCHMSignal {
				chmName = "existing-chm-signal"
				hs := manual.DeepCopy()
				hs.Name = chmName
				hs.UID = types.UID("chm-uid")
				hs.Labels = map[string]string{"health.aks.io/provider": "ClusterHealthMonitor"}
				// The owner UID identifies the request even if its name differs.
				hs.OwnerReferences[0].Name = "stale-request-name"
				hs.Status.Conditions = nil
				objects = append(objects, hs)
			}
			expectedCheckCount := 1
			if tt.completedOtherProviderCheck {
				cnh := &chmv1alpha1.CheckNodeHealth{
					ObjectMeta: metav1.ObjectMeta{Name: manual.Name},
					Spec:       chmv1alpha1.CheckNodeHealthSpec{NodeRef: chmv1alpha1.NodeReference{Name: "test-node"}},
					Status:     passed,
				}
				if err := controllerutil.SetControllerReference(manual, cnh, scheme); err != nil {
					t.Fatal(err)
				}
				objects = append(objects, cnh)
				expectedCheckCount++
			}
			c := newFakeClientBuilder(scheme).WithObjects(objects...).Build()
			// Snapshot the entire other provider's signal so reconciliation cannot silently change its metadata or verdict.
			before := &healthv1alpha1.HealthSignal{}
			if err := c.Get(ctx, client.ObjectKeyFromObject(manual), before); err != nil {
				t.Fatal(err)
			}
			// Compare after every test path; any mutation, including status or resourceVersion, fails the test.
			t.Cleanup(func() {
				got := &healthv1alpha1.HealthSignal{}
				if err := c.Get(ctx, client.ObjectKeyFromObject(manual), got); err != nil {
					t.Errorf("get other provider's signal after reconciliation: %v", err)
					return
				}
				if diff := cmp.Diff(before, got); diff != "" {
					t.Errorf("other provider's signal changed (-want +got):\n%s", diff)
				}
			})
			r := &HealthCheckRequestReconciler{Client: c, Scheme: scheme}
			req := ctrl.Request{NamespacedName: client.ObjectKey{Name: hcr.Name}}
			if _, err := r.Reconcile(ctx, req); err != nil {
				t.Fatal(err)
			}

			hs := &healthv1alpha1.HealthSignal{}
			if err := c.Get(ctx, client.ObjectKey{Name: chmName}, hs); err != nil {
				t.Fatalf("CHM must create or reuse its own signal: %v", err)
			}
			if got := hs.Labels["health.aks.io/provider"]; got != "ClusterHealthMonitor" {
				t.Errorf("provider label = %q, want ClusterHealthMonitor", got)
			}
			cnhList := &chmv1alpha1.CheckNodeHealthList{}
			if err := c.List(ctx, cnhList); err != nil {
				t.Fatal(err)
			}
			if len(cnhList.Items) != expectedCheckCount {
				t.Fatalf("expected %d CheckNodeHealths, got %d", expectedCheckCount, len(cnhList.Items))
			}
			cnh := &chmv1alpha1.CheckNodeHealth{}
			if err := c.Get(ctx, client.ObjectKey{Name: chmName}, cnh); err != nil {
				t.Fatalf("get CheckNodeHealth for CHM's signal: %v", err)
			}
			if !metav1.IsControlledBy(cnh, hs) {
				t.Fatal("CheckNodeHealth must be owned by CHM's signal")
			}
			cnh.Status = passed
			if err := c.Status().Update(ctx, cnh); err != nil {
				t.Fatal(err)
			}
			if _, err := r.Reconcile(ctx, req); err != nil {
				t.Fatal(err)
			}
			if err := c.Get(ctx, client.ObjectKey{Name: chmName}, hs); err != nil {
				t.Fatal(err)
			}
			if diff := cmp.Diff(cnh.Status.Conditions, hs.Status.Conditions); diff != "" {
				t.Errorf("CHM signal conditions mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func newFakeClientBuilder(scheme *runtime.Scheme) *fake.ClientBuilder {
	return fake.NewClientBuilder().
		WithScheme(scheme).
		WithStatusSubresource(&healthv1alpha1.HealthSignal{}, &chmv1alpha1.CheckNodeHealth{}).
		WithIndex(&healthv1alpha1.HealthSignal{}, healthSignalOwnerUIDIndex, healthSignalRequestUIDs).
		WithIndex(&chmv1alpha1.CheckNodeHealth{}, checkNodeHealthOwnerUIDIndex, func(obj client.Object) []string {
			cnh := obj.(*chmv1alpha1.CheckNodeHealth)
			var uids []string
			for _, ref := range cnh.OwnerReferences {
				if ref.Kind == "HealthSignal" {
					uids = append(uids, string(ref.UID))
				}
			}
			return uids
		})
}

func TestReconcileRejectsHealthSignalNameCollision(t *testing.T) {
	owner := metav1.OwnerReference{
		APIVersion: healthv1alpha1.GroupVersion.String(),
		Kind:       HealthCheckRequestKind,
		Name:       "test-hcr",
		UID:        types.UID("current-uid"),
	}
	for _, field := range []string{"missing", "apiVersion", "kind", "uid", "provider", "unlabeled", "duplicate"} {
		t.Run(field, func(t *testing.T) {
			ref := owner
			switch field {
			case "apiVersion":
				ref.APIVersion = "other.example.com/v1"
			case "kind":
				ref.Kind = "OtherRequest"
			case "uid":
				ref.UID = types.UID("previous-request-uid")
			}
			hs := &healthv1alpha1.HealthSignal{
				ObjectMeta: metav1.ObjectMeta{
					Name:            "test-hcr-clusterhealthmonitor",
					Labels:          map[string]string{"health.aks.io/provider": "ClusterHealthMonitor"},
					OwnerReferences: []metav1.OwnerReference{ref},
				},
			}
			if field == "missing" {
				hs.OwnerReferences = nil
			}
			if field == "provider" {
				hs.Labels["health.aks.io/provider"] = "lab-a"
			}
			if field == "unlabeled" {
				hs.Labels = nil
			}
			hcr := &healthv1alpha1.HealthCheckRequest{
				ObjectMeta: metav1.ObjectMeta{Name: owner.Name, UID: owner.UID},
				Spec: healthv1alpha1.HealthCheckRequestSpec{
					Scope:     healthv1alpha1.HealthCheckRequestScopeNode,
					TargetRef: &healthv1alpha1.TargetRef{Name: "test-node"},
				},
			}
			ctx := context.Background()
			scheme := newScheme()
			objects := []client.Object{hcr, hs}
			if field == "duplicate" {
				duplicate := hs.DeepCopy()
				duplicate.Name = "another-chm-signal"
				objects = append(objects, duplicate)
			}
			c := newFakeClientBuilder(scheme).WithObjects(objects...).Build()
			before := &healthv1alpha1.HealthSignal{}
			if err := c.Get(ctx, client.ObjectKeyFromObject(hs), before); err != nil {
				t.Fatal(err)
			}
			r := &HealthCheckRequestReconciler{Client: c, Scheme: scheme}
			if _, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(hcr)}); err == nil {
				t.Fatal("expected an error for a conflicting HealthSignal")
			}
			after := &healthv1alpha1.HealthSignal{}
			if err := c.Get(ctx, client.ObjectKeyFromObject(hs), after); err != nil {
				t.Fatal(err)
			}
			if diff := cmp.Diff(before, after); diff != "" {
				t.Errorf("conflicting signal changed (-want +got):\n%s", diff)
			}
			cnhList := &chmv1alpha1.CheckNodeHealthList{}
			if err := c.List(ctx, cnhList); err != nil {
				t.Fatal(err)
			}
			if len(cnhList.Items) != 0 {
				t.Fatal("must not create a CheckNodeHealth for a conflicting signal")
			}
		})
	}
}

func TestReconcile(t *testing.T) {
	now := metav1.Now()
	controller := true
	blockOwnerDeletion := true

	tests := []struct {
		name                    string
		existingObjects         []client.Object
		reconcileName           string
		expectedResult          ctrl.Result
		expectError             bool
		expectedHealthSignals   int
		expectedCheckNodeHealth int
		validateFunc            func(t *testing.T, c client.Client)
	}{
		{
			name: "creates HealthSignal and CheckNodeHealth for new HealthCheckRequest",
			existingObjects: []client.Object{
				&healthv1alpha1.HealthCheckRequest{
					ObjectMeta: metav1.ObjectMeta{
						Name: "test-unip",
						UID:  types.UID("test-unip-uid"),
					},
					Spec: healthv1alpha1.HealthCheckRequestSpec{Scope: healthv1alpha1.HealthCheckRequestScopeNode, TargetRef: &healthv1alpha1.TargetRef{Name: "test-node"}},
				},
			},
			reconcileName:           "test-unip",
			expectedResult:          ctrl.Result{RequeueAfter: 5 * time.Second},
			expectError:             false,
			expectedHealthSignals:   1,
			expectedCheckNodeHealth: 1,
			validateFunc: func(t *testing.T, c client.Client) {
				ctx := context.Background()

				// Verify HealthSignal was created with correct fields
				hsList := &healthv1alpha1.HealthSignalList{}
				if err := c.List(ctx, hsList); err != nil {
					t.Fatalf("Failed to list HealthSignals: %v", err)
				}
				hs := &hsList.Items[0]
				if hs.Name != "test-unip-clusterhealthmonitor" {
					t.Errorf("Expected HealthSignal name 'test-unip-clusterhealthmonitor', got %s", hs.Name)
				}
				if hs.Spec.TargetRef == nil || hs.Spec.TargetRef.Name != "test-node" {
					t.Errorf("Expected target node name 'test-node', got %v", hs.Spec.TargetRef)
				}
				// Verify HealthSignal owner reference
				if len(hs.OwnerReferences) != 1 {
					t.Errorf("Expected 1 owner reference on HealthSignal, got %d", len(hs.OwnerReferences))
				} else {
					if hs.OwnerReferences[0].Kind != "HealthCheckRequest" {
						t.Errorf("Expected owner kind 'HealthCheckRequest', got %s", hs.OwnerReferences[0].Kind)
					}
					if hs.OwnerReferences[0].UID != types.UID("test-unip-uid") {
						t.Errorf("Expected owner UID 'test-unip-uid', got %s", hs.OwnerReferences[0].UID)
					}
				}

				// Verify CheckNodeHealth was created with correct fields
				cnhList := &chmv1alpha1.CheckNodeHealthList{}
				if err := c.List(ctx, cnhList); err != nil {
					t.Fatalf("Failed to list CheckNodeHealths: %v", err)
				}
				cnh := &cnhList.Items[0]
				if cnh.Spec.NodeRef.Name != "test-node" {
					t.Errorf("Expected node name 'test-node', got %s", cnh.Spec.NodeRef.Name)
				}
				if cnh.Annotations[chmv1alpha1.AnnotationTrigger] != chmv1alpha1.TriggerAKSHealthSignal {
					t.Errorf("CNH trigger = %q, want %q", cnh.Annotations[chmv1alpha1.AnnotationTrigger], chmv1alpha1.TriggerAKSHealthSignal)
				}
				// Verify CheckNodeHealth owner reference with Controller=true
				if len(cnh.OwnerReferences) != 1 {
					t.Errorf("Expected 1 owner reference on CheckNodeHealth, got %d", len(cnh.OwnerReferences))
				} else {
					ownerRef := cnh.OwnerReferences[0]
					if ownerRef.Kind != "HealthSignal" {
						t.Errorf("Expected owner kind 'HealthSignal', got %s", ownerRef.Kind)
					}
					if ownerRef.Controller == nil || !*ownerRef.Controller {
						t.Error("Expected Controller=true in CheckNodeHealth owner reference")
					}
					if ownerRef.BlockOwnerDeletion == nil || !*ownerRef.BlockOwnerDeletion {
						t.Error("Expected BlockOwnerDeletion=true in CheckNodeHealth owner reference")
					}
				}
			},
		},
		{
			name:                    "handles non-existent HealthCheckRequest",
			existingObjects:         []client.Object{},
			reconcileName:           "non-existent",
			expectedResult:          ctrl.Result{},
			expectError:             false,
			expectedHealthSignals:   0,
			expectedCheckNodeHealth: 0,
		},
		{
			name: "skips HealthCheckRequest being deleted",
			existingObjects: []client.Object{
				&healthv1alpha1.HealthCheckRequest{
					ObjectMeta: metav1.ObjectMeta{
						Name:              "test-unip",
						UID:               types.UID("test-unip-uid"),
						DeletionTimestamp: &now,
						Finalizers:        []string{"test-finalizer"},
					},
					Spec: healthv1alpha1.HealthCheckRequestSpec{Scope: healthv1alpha1.HealthCheckRequestScopeNode, TargetRef: &healthv1alpha1.TargetRef{Name: "test-node"}},
				},
			},
			reconcileName:           "test-unip",
			expectedResult:          ctrl.Result{},
			expectError:             false,
			expectedHealthSignals:   0,
			expectedCheckNodeHealth: 0,
		},
		{
			name: "reuses existing HealthSignal and CheckNodeHealth on subsequent reconcile",
			existingObjects: func() []client.Object {
				unip := &healthv1alpha1.HealthCheckRequest{
					ObjectMeta: metav1.ObjectMeta{
						Name: "test-unip",
						UID:  types.UID("test-unip-uid"),
					},
					Spec: healthv1alpha1.HealthCheckRequestSpec{Scope: healthv1alpha1.HealthCheckRequestScopeNode, TargetRef: &healthv1alpha1.TargetRef{Name: "test-node"}},
				}
				hs := &healthv1alpha1.HealthSignal{
					ObjectMeta: metav1.ObjectMeta{
						Name:   "test-unip-clusterhealthmonitor",
						UID:    types.UID("existing-hs-uid"),
						Labels: map[string]string{"health.aks.io/provider": "ClusterHealthMonitor"},
						OwnerReferences: []metav1.OwnerReference{
							{
								APIVersion: healthv1alpha1.GroupVersion.String(),
								Kind:       "HealthCheckRequest",
								Name:       unip.Name,
								UID:        unip.UID,
							},
						},
					},
					Spec: healthv1alpha1.HealthSignalSpec{
						Type: healthv1alpha1.NodeHealth,
						TargetRef: &corev1.ObjectReference{
							Kind: "Node",
							Name: "test-node",
						},
					},
				}
				cnh := &chmv1alpha1.CheckNodeHealth{
					ObjectMeta: metav1.ObjectMeta{
						Name: "existing-cnh",
						UID:  types.UID("existing-cnh-uid"),
						OwnerReferences: []metav1.OwnerReference{
							{
								APIVersion:         healthv1alpha1.GroupVersion.String(),
								Kind:               "HealthSignal",
								Name:               hs.Name,
								UID:                hs.UID,
								Controller:         &controller,
								BlockOwnerDeletion: &blockOwnerDeletion,
							},
						},
					},
					Spec: chmv1alpha1.CheckNodeHealthSpec{
						NodeRef: chmv1alpha1.NodeReference{Name: "test-node"},
					},
					// Status.FinishedAt is nil, so still in progress
				}
				return []client.Object{unip, hs, cnh}
			}(),
			reconcileName:           "test-unip",
			expectedResult:          ctrl.Result{RequeueAfter: 5 * time.Second},
			expectError:             false,
			expectedHealthSignals:   1,
			expectedCheckNodeHealth: 1,
			validateFunc: func(t *testing.T, c client.Client) {
				ctx := context.Background()

				// Verify the existing HealthSignal was reused (not created new)
				hsList := &healthv1alpha1.HealthSignalList{}
				if err := c.List(ctx, hsList); err != nil {
					t.Fatalf("Failed to list HealthSignals: %v", err)
				}
				if hsList.Items[0].Name != "test-unip-clusterhealthmonitor" {
					t.Errorf("Expected existing HealthSignal 'test-unip-clusterhealthmonitor', got %s", hsList.Items[0].Name)
				}

				// Verify the existing CheckNodeHealth was reused
				cnhList := &chmv1alpha1.CheckNodeHealthList{}
				if err := c.List(ctx, cnhList); err != nil {
					t.Fatalf("Failed to list CheckNodeHealths: %v", err)
				}
				if cnhList.Items[0].Name != "existing-cnh" {
					t.Errorf("Expected existing CheckNodeHealth 'existing-cnh', got %s", cnhList.Items[0].Name)
				}
			},
		},
		{
			name: "syncs status when CheckNodeHealth is completed",
			existingObjects: func() []client.Object {
				unip := &healthv1alpha1.HealthCheckRequest{
					ObjectMeta: metav1.ObjectMeta{
						Name: "test-unip",
						UID:  types.UID("test-unip-uid"),
					},
					Spec: healthv1alpha1.HealthCheckRequestSpec{Scope: healthv1alpha1.HealthCheckRequestScopeNode, TargetRef: &healthv1alpha1.TargetRef{Name: "test-node"}},
				}
				hs := &healthv1alpha1.HealthSignal{
					ObjectMeta: metav1.ObjectMeta{
						Name:   "test-unip-clusterhealthmonitor",
						UID:    types.UID("test-hs-uid"),
						Labels: map[string]string{"health.aks.io/provider": "ClusterHealthMonitor"},
						OwnerReferences: []metav1.OwnerReference{
							{
								APIVersion: healthv1alpha1.GroupVersion.String(),
								Kind:       "HealthCheckRequest",
								Name:       unip.Name,
								UID:        unip.UID,
							},
						},
					},
					Spec: healthv1alpha1.HealthSignalSpec{
						Type: healthv1alpha1.NodeHealth,
						TargetRef: &corev1.ObjectReference{
							Kind: "Node",
							Name: "test-node",
						},
					},
				}
				cnh := &chmv1alpha1.CheckNodeHealth{
					ObjectMeta: metav1.ObjectMeta{
						Name: "test-unip-clusterhealthmonitor",
						UID:  types.UID("test-cnh-uid"),
						OwnerReferences: []metav1.OwnerReference{
							{
								APIVersion:         healthv1alpha1.GroupVersion.String(),
								Kind:               "HealthSignal",
								Name:               hs.Name,
								UID:                hs.UID,
								Controller:         &controller,
								BlockOwnerDeletion: &blockOwnerDeletion,
							},
						},
					},
					Spec: chmv1alpha1.CheckNodeHealthSpec{
						NodeRef: chmv1alpha1.NodeReference{Name: "test-node"},
					},
					Status: chmv1alpha1.CheckNodeHealthStatus{
						StartedAt:  &now,
						FinishedAt: &now,
						Conditions: []metav1.Condition{
							{
								Type:               "Healthy",
								Status:             metav1.ConditionTrue,
								Reason:             "AllChecksPassed",
								Message:            "All health checks passed",
								LastTransitionTime: now,
							},
							{
								Type:               "DNSCheck",
								Status:             metav1.ConditionTrue,
								Reason:             "DNSResolved",
								Message:            "DNS resolution successful",
								LastTransitionTime: now,
							},
						},
					},
				}
				return []client.Object{unip, hs, cnh}
			}(),
			reconcileName:           "test-unip",
			expectedResult:          ctrl.Result{},
			expectError:             false,
			expectedHealthSignals:   1,
			expectedCheckNodeHealth: 1,
			validateFunc: func(t *testing.T, c client.Client) {
				ctx := context.Background()
				hs := &healthv1alpha1.HealthSignal{}
				if err := c.Get(ctx, client.ObjectKey{Name: "test-unip-clusterhealthmonitor"}, hs); err != nil {
					t.Fatalf("Failed to get HealthSignal: %v", err)
				}
				// Verify conditions were synced
				if len(hs.Status.Conditions) != 2 {
					t.Errorf("Expected 2 conditions, got %d", len(hs.Status.Conditions))
				}
				// Verify conditions were copied correctly
				foundHealthy := false
				foundDNS := false
				for _, cond := range hs.Status.Conditions {
					if cond.Type == "Healthy" && cond.Status == metav1.ConditionTrue {
						foundHealthy = true
					}
					if cond.Type == "DNSCheck" && cond.Status == metav1.ConditionTrue {
						foundDNS = true
					}
				}
				if !foundHealthy {
					t.Error("Expected Healthy condition to be synced")
				}
				if !foundDNS {
					t.Error("Expected DNSCheck condition to be synced")
				}
			},
		},
		{
			name: "syncs unhealthy status when CheckNodeHealth fails",
			existingObjects: func() []client.Object {
				unip := &healthv1alpha1.HealthCheckRequest{
					ObjectMeta: metav1.ObjectMeta{
						Name: "test-unip",
						UID:  types.UID("test-unip-uid"),
					},
					Spec: healthv1alpha1.HealthCheckRequestSpec{Scope: healthv1alpha1.HealthCheckRequestScopeNode, TargetRef: &healthv1alpha1.TargetRef{Name: "test-node"}},
				}
				hs := &healthv1alpha1.HealthSignal{
					ObjectMeta: metav1.ObjectMeta{
						Name:   "test-unip-clusterhealthmonitor",
						UID:    types.UID("test-hs-uid"),
						Labels: map[string]string{"health.aks.io/provider": "ClusterHealthMonitor"},
						OwnerReferences: []metav1.OwnerReference{
							{
								APIVersion: healthv1alpha1.GroupVersion.String(),
								Kind:       "HealthCheckRequest",
								Name:       unip.Name,
								UID:        unip.UID,
							},
						},
					},
					Spec: healthv1alpha1.HealthSignalSpec{
						Type: healthv1alpha1.NodeHealth,
						TargetRef: &corev1.ObjectReference{
							Kind: "Node",
							Name: "test-node",
						},
					},
				}
				cnh := &chmv1alpha1.CheckNodeHealth{
					ObjectMeta: metav1.ObjectMeta{
						Name: "test-unip-clusterhealthmonitor",
						UID:  types.UID("test-cnh-uid"),
						OwnerReferences: []metav1.OwnerReference{
							{
								APIVersion:         healthv1alpha1.GroupVersion.String(),
								Kind:               "HealthSignal",
								Name:               hs.Name,
								UID:                hs.UID,
								Controller:         &controller,
								BlockOwnerDeletion: &blockOwnerDeletion,
							},
						},
					},
					Spec: chmv1alpha1.CheckNodeHealthSpec{
						NodeRef: chmv1alpha1.NodeReference{Name: "test-node"},
					},
					Status: chmv1alpha1.CheckNodeHealthStatus{
						StartedAt:  &now,
						FinishedAt: &now,
						Conditions: []metav1.Condition{
							{
								Type:               "Healthy",
								Status:             metav1.ConditionFalse,
								Reason:             "CheckFailed",
								Message:            "DNS resolution failed",
								LastTransitionTime: now,
							},
						},
					},
				}
				return []client.Object{unip, hs, cnh}
			}(),
			reconcileName:           "test-unip",
			expectedResult:          ctrl.Result{},
			expectError:             false,
			expectedHealthSignals:   1,
			expectedCheckNodeHealth: 1,
			validateFunc: func(t *testing.T, c client.Client) {
				ctx := context.Background()
				hs := &healthv1alpha1.HealthSignal{}
				if err := c.Get(ctx, client.ObjectKey{Name: "test-unip-clusterhealthmonitor"}, hs); err != nil {
					t.Fatalf("Failed to get HealthSignal: %v", err)
				}
				if len(hs.Status.Conditions) != 1 {
					t.Errorf("Expected 1 condition, got %d", len(hs.Status.Conditions))
				}
				if hs.Status.Conditions[0].Status != metav1.ConditionFalse {
					t.Errorf("Expected Healthy condition to be False, got %s", hs.Status.Conditions[0].Status)
				}
			},
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			scheme := newScheme()
			fakeClient := newFakeClientBuilder(scheme).
				WithObjects(tt.existingObjects...).
				Build()

			reconciler := &HealthCheckRequestReconciler{
				Client: fakeClient,
				Scheme: scheme,
			}

			ctx := context.Background()
			req := ctrl.Request{NamespacedName: client.ObjectKey{Name: tt.reconcileName}}
			result, err := reconciler.Reconcile(ctx, req)

			if tt.expectError && err == nil {
				t.Error("Expected error, got nil")
			}
			if !tt.expectError && err != nil {
				t.Errorf("Unexpected error: %v", err)
			}
			if result != tt.expectedResult {
				t.Errorf("Expected result %v, got %v", tt.expectedResult, result)
			}

			// Verify counts
			hsList := &healthv1alpha1.HealthSignalList{}
			if err := fakeClient.List(ctx, hsList); err != nil {
				t.Fatalf("Failed to list HealthSignals: %v", err)
			}
			if len(hsList.Items) != tt.expectedHealthSignals {
				t.Errorf("Expected %d HealthSignals, got %d", tt.expectedHealthSignals, len(hsList.Items))
			}

			cnhList := &chmv1alpha1.CheckNodeHealthList{}
			if err := fakeClient.List(ctx, cnhList); err != nil {
				t.Fatalf("Failed to list CheckNodeHealths: %v", err)
			}
			if len(cnhList.Items) != tt.expectedCheckNodeHealth {
				t.Errorf("Expected %d CheckNodeHealths, got %d", tt.expectedCheckNodeHealth, len(cnhList.Items))
			}

			if tt.validateFunc != nil {
				tt.validateFunc(t, fakeClient)
			}
		})
	}
}
