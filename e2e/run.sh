#!/usr/bin/env bash
# End to end on kind: deploy a 30-service estate in dependency waves (orch deploy), the same estate all at once,
# and again driven by dependencies (--strategy dag), then break one service and check the failure is
# contained. Init containers really wait for each dependency over HTTP.
set -euo pipefail
cd "$(dirname "$0")/.."

orch generate --out estate --namespace shop
orch generate --out estate-bigbang --namespace shop-bigbang
orch check estate/services.yaml
orch plan estate/k8s --workers 6 --out plan.md > /dev/null

# images are pulled once up front so pull time does not distort either run
for img in hashicorp/http-echo:1.0 busybox:1.37; do docker pull -q "$img" && ./kind load docker-image "$img"; done

kubectl create namespace shop
orch deploy estate/k8s --namespace shop --timeout 300 --out deploy-result.json

kubectl create namespace shop-bigbang
start=$(date +%s)
kubectl apply -n shop-bigbang -f estate-bigbang/k8s/ > /dev/null
for d in $(kubectl -n shop-bigbang get deploy -o name); do
  kubectl -n shop-bigbang rollout status "$d" --timeout=600s > /dev/null
done
bigbang=$(( $(date +%s) - start ))

# the same estate again, started by dependencies instead of waves (no wave barrier), 6 at a time
orch generate --out estate-dag --namespace shop-dag > /dev/null
kubectl create namespace shop-dag
orch deploy estate-dag/k8s --namespace shop-dag --strategy dag --workers 6 --timeout 300 --out dag-result.json

# a bad release of one service in the running dag estate: its image doesn't exist, so the rollout never
# finishes. Expected: payments fails and is rolled back to the version that was serving, the 4 services that
# depend on it are skipped, and everything else is applied.
sed -i 's#image: hashicorp/http-echo:1.0#image: hashicorp/http-echo:0.0.0-does-not-exist#' estate-dag/k8s/payments.yaml
if orch deploy estate-dag/k8s --namespace shop-dag --strategy dag --workers 6 --timeout 45 --rollback      --out failure-result.json; then
  echo "FAIL: a broken release reported success"; exit 1
fi

python e2e/verify.py estate/services.yaml deploy-result.json "$bigbang" dag-result.json failure-result.json

# negative control: a cycle must fail the CI gate
printf 'services:\n  a: {depends_on: [b]}\n  b: {depends_on: [c]}\n  c: {depends_on: [a]}\n' > cyclic.yaml
if orch check cyclic.yaml; then echo "FAIL: cycle not detected"; exit 1; else echo "PASS: cycle detected and rejected"; fi
