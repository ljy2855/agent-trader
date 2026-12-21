#!/usr/bin/env bash
# Move the trading workloads to NEW_IMAGE, one at a time, and put every one this
# run changed back on its previous image if any step fails.
#
#   NEW_IMAGE=<repo>@sha256:<digest> TARGETS=all|mcp FORCE=true|false deploy_rollout.sh
#
# Order: MCP (read-only tools, safe to restart) -> watcher (re-checks the
# market-hours guard first, then the ledger-storage check) -> CronJobs (image
# only, used from their next run). Only the image changes: the runner's
# identity may patch nothing else (cluster admission policy), and args, env and
# volumes stay whatever the cluster has. Output is public (public repository):
# it names workloads and digests only, never pod logs or ledger contents.
set -euo pipefail

: "${NEW_IMAGE:?}" "${TARGETS:?}"
NS="${DEPLOY_NAMESPACE:-tools}"
MCP=deployment/kiwoom-mcp
WATCHER=deployment/kiwoom-watcher
CRONJOBS=(
  cronjob/kiwoom-watcher-health
  cronjob/kiwoom-pre-open-autopilot
  cronjob/kiwoom-post-market-autopilot
  cronjob/kiwoom-pre-open-discord
  cronjob/kiwoom-post-market-discord
  cronjob/kiwoom-live-journal
  cronjob/kiwoom-ops-digest
  cronjob/kiwoom-post-close-autopilot
  cronjob/kiwoom-post-close-discord
)
ROLLOUT_TIMEOUT="${ROLLOUT_TIMEOUT:-300s}"
SETTLE_SECONDS="${SETTLE_SECONDS:-45}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "$TARGETS" in
  all) ORDER=("$MCP" "$WATCHER" "${CRONJOBS[@]}") ;;
  mcp) ORDER=("$MCP") ;;
  *) echo "::error::unknown TARGETS '$TARGETS'"; exit 2 ;;
esac

image_of() {
  local path='{.spec.template.spec.containers[*].image}'
  [[ $1 == cronjob/* ]] && path='{.spec.jobTemplate.spec.template.spec.containers[*].image}'
  kubectl -n "$NS" get "$1" -o "jsonpath=$path"
}

PREVIOUS=()  # PREVIOUS[i] is ORDER[i]'s image before this run
CHANGED=()   # indexes into ORDER, in the order they were changed
for i in "${!ORDER[@]}"; do
  PREVIOUS[i]="$(image_of "${ORDER[i]}")"
  [[ -n "${PREVIOUS[i]}" && "${PREVIOUS[i]}" != *" "* ]] \
    || { echo "::error::${ORDER[i]} does not have exactly one container"; exit 1; }
done

settled() {  # a Deployment that stays fully available for SETTLE_SECONDS after its rollout
  sleep "$SETTLE_SECONDS"
  local s
  s="$(kubectl -n "$NS" get "$1" -o jsonpath='{.spec.replicas}|{.status.updatedReplicas}|{.status.availableReplicas}|{.status.observedGeneration}|{.metadata.generation}')"
  IFS='|' read -r want updated available observed generation <<<"$s"
  [[ "$updated" == "$want" && "$available" == "$want" && "$observed" == "$generation" ]] \
    || { echo "$1: not stable after ${SETTLE_SECONDS}s (want $want, updated ${updated:-0}, available ${available:-0})"; return 1; }
}

ledger_storage_ok() {  # G1: the watcher's order ledger must still be on local storage
  local body
  body="$(kubectl get --raw "/api/v1/namespaces/$NS/services/kiwoom-watcher:status/proxy/ledger?limit=1")" || return 1
  # Prints four fields only: the ledger rows themselves never reach the public log.
  python3 -c '
import json, sys
view = json.loads(sys.argv[1])
safety = view.get("storage_safety") or {}
ok = view.get("available") is True and safety.get("state") == "local" and safety.get("blocks_new_entries") is False
fields = (view.get("available"), safety.get("state"), safety.get("blocks_new_entries"), view.get("unresolved_count"))
print("ledger available=%s storage=%s blocks_new_entries=%s unresolved=%s" % fields)
sys.exit(0 if ok else 1)' "$body"
}

rollback() {
  echo "::group::rollback"
  local n i t
  for ((n=${#CHANGED[@]}-1; n>=0; n--)); do
    i="${CHANGED[n]}"; t="${ORDER[i]}"
    echo "restoring $t to ${PREVIOUS[i]}"
    kubectl -n "$NS" set image "$t" "*=${PREVIOUS[i]}" || echo "::error::could not restore $t"
    if [[ $t == deployment/* ]]; then
      kubectl -n "$NS" rollout status "$t" --timeout="$ROLLOUT_TIMEOUT" \
        || echo "::error::$t did not come back after the rollback; check it by hand"
    fi
  done
  echo "::endgroup::"
}

fail() {
  echo "::error title=deploy failed::$1"
  rollback
  exit 1
}

for i in "${!ORDER[@]}"; do
  t="${ORDER[i]}"
  if [[ "${PREVIOUS[i]}" == "$NEW_IMAGE" ]]; then
    echo "$t already runs the new image"
    continue
  fi
  if [[ $t == "$WATCHER" ]]; then
    # Approval and the MCP rollout take time: re-check right before the restart.
    python3 "$HERE/deploy_guard.py" --targets watcher || fail "market-hours guard refused the watcher restart"
  fi
  echo "::group::$t"
  # Kept in the log: the digest to go back to if this deploy later proves bad.
  echo "$t: ${PREVIOUS[i]##*@} -> ${NEW_IMAGE##*@}"
  kubectl -n "$NS" set image "$t" "*=$NEW_IMAGE"
  CHANGED+=("$i")
  if [[ $t == deployment/* ]]; then
    kubectl -n "$NS" rollout status "$t" --timeout="$ROLLOUT_TIMEOUT" || fail "$t rollout did not finish"
    settled "$t" || fail "$t did not stay available"
  fi
  [[ "$(image_of "$t")" == "$NEW_IMAGE" ]] || fail "$t does not show the new image"
  if [[ $t == "$WATCHER" ]]; then
    ledger_storage_ok || fail "watcher ledger check failed (status API unreachable or ledger not on local storage)"
  fi
  echo "::endgroup::"
done

echo "deployed ${NEW_IMAGE##*@} to ${#CHANGED[@]} workload(s)"
