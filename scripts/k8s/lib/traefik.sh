#!/bin/bash
# traefik.sh — installer-owned externalTrafficPolicy for the k3s-bundled Traefik
# (Phase 341.2, D-16; T-341.2-18). Sourceable; requires common.sh
# (step/preflight_error/K3S_KUBECONFIG) and namespace.sh (_kubectl_indramesh) to
# already be sourced by the caller — mirrors alloy.sh's convention of never
# self-sourcing its own dependencies.
#
# apply_traefik_external_traffic_policy reconciles the cluster-wide
# `HelmChartConfig` in scripts/k8s/traefik-helmchartconfig.yaml on EVERY
# installer run (idempotent `apply`, never conditional), waits until the Traefik
# Service actually reports `externalTrafficPolicy: Local`, and restarts Traefik
# only when this run changed that policy. The wait is mandatory: the k3s
# helm-controller re-reconciles the Traefik HelmChart asynchronously, so a silent
# non-reconcile would otherwise ship a broken client-IP chain while the installer
# claims success. The restart is conditional so a rerun does not bounce the
# ingress for nothing (341.2 WR-03); the rollout status is still read, so a
# deployment left mid-rollout by an interrupted run is caught.
#
# Why this exists: with the default `Cluster` policy the node SNATs the source
# address before Traefik sees the connection, so the PROXY protocol header (sent
# per the chart's IngressRouteTCP) would carry the node/pod address instead of
# the client. Both halves — this Service policy and PROXY v2 on the route — are
# needed for the backend to log the real client address (D-15/D-16).
#
# The HelmChartConfig is NOT a chart template: the Helm chart stays k3s-agnostic
# (prohibition in PLAN 341.2-07). The change is cluster-wide by design and
# lossless on single-node k3s; the multi-node/NAT caveat is in
# docs/K3S-WSL2.md and the manifest header.
set -euo pipefail

_TRAEFIK_SH_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$_TRAEFIK_SH_DIR/../../.." && pwd)"

TRAEFIK_MANIFEST="${TRAEFIK_MANIFEST:-$ROOT_DIR/scripts/k8s/traefik-helmchartconfig.yaml}"
TRAEFIK_NAMESPACE="${TRAEFIK_NAMESPACE:-kube-system}"
TRAEFIK_SERVICE="${TRAEFIK_SERVICE:-traefik}"
TRAEFIK_DEPLOYMENT="${TRAEFIK_DEPLOYMENT:-traefik}"
# Bounded windows; total poll budget = attempts * interval seconds. Env-overridable
# for hermetic tests, like alloy.sh's ALLOY_READY_* seams.
TRAEFIK_ETP_ATTEMPTS="${TRAEFIK_ETP_ATTEMPTS:-30}"
TRAEFIK_ETP_INTERVAL="${TRAEFIK_ETP_INTERVAL:-2}"
TRAEFIK_ROLLOUT_TIMEOUT="${TRAEFIK_ROLLOUT_TIMEOUT:-120s}"

traefik_external_traffic_policy() {  # traefik_external_traffic_policy — echo the Service's current policy ("" when unreadable)
  # Subcommand first (`get svc traefik` before `-n kube-system`): every existing
  # call site does the same (install.sh, reachability.sh) and the bootstrap
  # kubectl mock parses `$1 == get`, `$2 == svc`, `$3 == traefik`; a leading -n
  # would bypass that parsing entirely.
  _kubectl_indramesh get svc "$TRAEFIK_SERVICE" -n "$TRAEFIK_NAMESPACE" \
    -o jsonpath='{.spec.externalTrafficPolicy}' 2>/dev/null || true
}

apply_traefik_external_traffic_policy() {  # apply_traefik_external_traffic_policy — D-16 reconcile + conditional restart
  local attempts="$TRAEFIK_ETP_ATTEMPTS"
  local interval="$TRAEFIK_ETP_INTERVAL"
  local i etp policy_before

  [ -f "$TRAEFIK_MANIFEST" ] || {
    preflight_error "traefik: HelmChartConfig manifest missing: $TRAEFIK_MANIFEST (D-16)"
    return 1
  }

  # 0. Read the policy BEFORE the apply, so step 3 can tell "this run changed
  #    it" from "it was already Local" (WR-03). An unreadable pre-state ("",
  #    e.g. the Service does not exist yet) keeps the conservative restart.
  policy_before="$(traefik_external_traffic_policy)"

  # 1. Idempotent apply on every run (D-16). A CR apply needs no --server-side.
  step "traefik: applying the $TRAEFIK_NAMESPACE/traefik HelmChartConfig (externalTrafficPolicy: Local, D-16)"
  _kubectl_indramesh apply -f "$TRAEFIK_MANIFEST" || {
    preflight_error "traefik: failed to apply $TRAEFIK_MANIFEST (D-16)"
    return 1
  }

  # 2. Bounded reconcile proof. The helm-controller re-runs the bundled Traefik
  #    chart when its HelmChartConfig changes; "applied" is not "in effect".
  step "traefik: waiting up to $((attempts * interval))s for $TRAEFIK_NAMESPACE/traefik to report externalTrafficPolicy=Local"
  etp=""
  for ((i = 1; i <= attempts; i++)); do
    etp="$(traefik_external_traffic_policy)"
    [ "$etp" = "Local" ] && break
    sleep "$interval"
  done
  if [ "$etp" != "Local" ]; then
    preflight_error "traefik: $TRAEFIK_NAMESPACE/traefik did not reconcile to externalTrafficPolicy=Local within $((attempts * interval))s (last read: '${etp:-<empty>}') — the k3s helm-controller has not re-applied the HelmChartConfig; read it with: sudo env KUBECONFIG=$K3S_KUBECONFIG kubectl -n $TRAEFIK_NAMESPACE get helmchartconfig traefik -o yaml && sudo env KUBECONFIG=$K3S_KUBECONFIG kubectl -n $TRAEFIK_NAMESPACE get svc $TRAEFIK_SERVICE -o jsonpath='{.spec.externalTrafficPolicy}' (D-16)"
    return 1
  fi
  step "traefik: $TRAEFIK_NAMESPACE/traefik reports externalTrafficPolicy=Local"

  # 3. Restart Traefik only when this run actually changed the Service policy
  #    (D-16, WR-03): with the policy already Local the pods are already serving
  #    under it, and a needless rollout takes the ingress down. The rollout
  #    status is read in both branches — a restart without a readiness proof, or
  #    a deployment left mid-rollout by an interrupted run, could leave the
  #    ingress dark on a later installer step.
  if [ "$policy_before" = "Local" ]; then
    step "traefik: $TRAEFIK_NAMESPACE/traefik was already externalTrafficPolicy=Local — no restart needed (D-16)"
  else
    step "traefik: restarting $TRAEFIK_NAMESPACE/deployment/$TRAEFIK_DEPLOYMENT (D-16)"
    _kubectl_indramesh rollout restart "deployment/$TRAEFIK_DEPLOYMENT" -n "$TRAEFIK_NAMESPACE" || {
      preflight_error "traefik: failed to restart $TRAEFIK_NAMESPACE/deployment/$TRAEFIK_DEPLOYMENT (D-16)"
      return 1
    }
  fi
  _kubectl_indramesh rollout status "deployment/$TRAEFIK_DEPLOYMENT" -n "$TRAEFIK_NAMESPACE" --timeout="$TRAEFIK_ROLLOUT_TIMEOUT" || {
    preflight_error "traefik: $TRAEFIK_NAMESPACE/deployment/$TRAEFIK_DEPLOYMENT did not roll out within $TRAEFIK_ROLLOUT_TIMEOUT — read it with: sudo env KUBECONFIG=$K3S_KUBECONFIG kubectl -n $TRAEFIK_NAMESPACE rollout status deployment/$TRAEFIK_DEPLOYMENT (D-16)"
    return 1
  }
  step "traefik: running with externalTrafficPolicy=Local (D-16)"
}
