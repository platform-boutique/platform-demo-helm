#!/usr/bin/env bash
# Kyverno policy checks, run in CI and locally:  .github/scripts/policy-check.sh <dir with render-envs.py output>
#   1. unit tests (policies/tests): every policy has pass/fail fixtures; the signer identities of pd-verify-images are tested apart
#   2. the manifests Argo CD would deploy (every shop environment and the platform, side by side) are evaluated against the policies,
#      so a chart change that a policy would refuse at admission fails the pull request instead of failing the sync.
# Needs: helm, kyverno (CLI), python3 with PyYAML. Run from the repository root.
set -euo pipefail
rendered="${1:?usage: policy-check.sh <rendered-dir>}"
# The policies are cluster-wide (one cluster today). The namespace list is theirs too: the policed namespaces are generated from it.
cluster_values=(-f clusters/main/values/cluster-bootstrap.yaml -f clusters/main/values/policies.yaml)
out=policies/.rendered
rm -rf "$out"; mkdir -p "$out"

for t in identity images hardening guardrails mutation placement secrets mesh hostnames exceptions; do
  helm template policies policies "${cluster_values[@]}" -s "templates/$t.yaml" > "$out/$t.yaml"
done

echo "::group::kyverno test"
kyverno test policies/tests
echo "::endgroup::"

# What `kyverno test` cannot express (exec, attach, debug, and namespaces no policy selects).
echo "::group::admission cases"
python3 policies/tests/admission/test.py
echo "::endgroup::"

# The Kyverno CLI cannot verify signatures offline, so who may sign our images (pd-verify-images, verifyImages.signers) is tested on the
# certificate identities themselves: allowed and refused fixtures against the rendered policy and the regexp of the Helm CI gate.
echo "::group::signer identities"
python3 .github/scripts/signer-identities.py test
echo "::endgroup::"

# Policies that read the admission request (user, subresource) cannot be evaluated offline; they have background scanning
# switched off, which is how they are recognised here. They are exercised on the cluster (see policies/README.md).
python3 - "$out" <<'PY'
import glob, sys, yaml
out = sys.argv[1]
keep = []
for f in ("identity", "images", "hardening", "guardrails", "secrets", "mesh", "hostnames"):
    for d in yaml.safe_load_all(open(f"{out}/{f}.yaml")):
        if d and d.get("spec", {}).get("evaluation", {}).get("background", {}).get("enabled", True):
            keep.append(d)
yaml.safe_dump_all(keep, open(f"{out}/offline.yaml", "w"), sort_keys=False)
print(f"{len(keep)} policies can be evaluated offline")
PY
python3 .github/scripts/inject-namespaces.py "$rendered" "$out/resources.yaml" "$out/values.yaml"

echo "::group::kyverno apply (rendered environments)"
kyverno apply "$out/offline.yaml" --exceptions "$out/exceptions.yaml" --resource "$out/resources.yaml" --values-file "$out/values.yaml" 2>&1 | tee "$out/apply.log"
echo "::endgroup::"
# `kyverno apply` exits 0 on failures; read its summary line.
if ! grep -qE 'fail: 0, warn: [0-9]+, error: 0' "$out/apply.log"; then
  echo "::error::a rendered manifest violates a Kyverno policy (see the log above)"; exit 1
fi
echo "policy check passed"
