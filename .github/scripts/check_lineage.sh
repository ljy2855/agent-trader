#!/usr/bin/env bash
# Refuse a deploy that would silently roll back live code.
#
# Every image this deploy would replace carries the commit it was built from in
# the org.opencontainers.image.revision label (the manual build and this
# pipeline both set it). That commit must be in the history of the commit being
# deployed (GITHUB_SHA). An image built from a local commit that never reached
# GitHub fails this check too: deploying main over it would drop that work.
# SKIP_LINEAGE=true (manual dispatch input) overrides it after a human looked.
#
#   PUSH_REPO=<registry>/<path> TARGETS=all|mcp [CRANE_FLAGS=--insecure] check_lineage.sh
set -euo pipefail

: "${PUSH_REPO:?}" "${TARGETS:?}" "${GITHUB_SHA:?}"
NS=tools
case "$TARGETS" in
  all) TARGET_LIST=(deployment/kiwoom-mcp deployment/kiwoom-watcher
         cronjob/kiwoom-watcher-health cronjob/kiwoom-pre-open-autopilot
         cronjob/kiwoom-post-market-autopilot cronjob/kiwoom-pre-open-discord
         cronjob/kiwoom-post-market-discord cronjob/kiwoom-live-journal cronjob/kiwoom-ops-digest
         cronjob/kiwoom-post-close-autopilot cronjob/kiwoom-post-close-discord) ;;
  mcp) TARGET_LIST=(deployment/kiwoom-mcp) ;;
  *) echo "::error::unknown TARGETS '$TARGETS'"; exit 2 ;;
esac

LINES=()  # "<digest> <workload>"
for t in "${TARGET_LIST[@]}"; do
  path='{.spec.template.spec.containers[*].image}'
  [[ $t == cronjob/* ]] && path='{.spec.jobTemplate.spec.template.spec.containers[*].image}'
  image="$(kubectl -n "$NS" get "$t" -o "jsonpath=$path")"
  [[ $image == *@sha256:* && $image != *" "* ]] || { echo "::error::$t must run one image pinned by digest"; exit 1; }
  LINES+=("${image##*@} ${t#*/}")
done

bad=0
for digest in $(printf '%s\n' "${LINES[@]}" | cut -d' ' -f1 | sort -u); do
  rev="$(crane config ${CRANE_FLAGS:+"$CRANE_FLAGS"} --platform linux/amd64 "${PUSH_REPO}@${digest}" \
         | jq -r '.config.Labels["org.opencontainers.image.revision"] // empty')"
  who="$(printf '%s\n' "${LINES[@]}" | awk -v d="$digest" '$1 == d {print $2}' | paste -sd, -)"
  if [[ -z $rev ]]; then
    echo "::warning::$digest ($who) has no revision label"; bad=1
  elif ! git cat-file -e "${rev}^{commit}" 2>/dev/null; then
    echo "::warning::$digest ($who) was built from $rev, which is not on GitHub"; bad=1
  elif ! git merge-base --is-ancestor "$rev" "$GITHUB_SHA"; then
    echo "::warning::$digest ($who) was built from $rev, which $GITHUB_SHA does not contain"; bad=1
  else
    echo "ok: $digest ($who) built from $rev, contained in $GITHUB_SHA"
  fi
done

if [[ $bad == 1 ]]; then
  if [[ ${SKIP_LINEAGE:-false} == true ]]; then
    echo "::warning::lineage check failed but skip_lineage_check was set; continuing"
  else
    echo "::error title=lineage check::deploying ${GITHUB_SHA} would roll back code that is live now. Get that commit onto main first, or rerun by hand with skip_lineage_check after checking."
    exit 1
  fi
fi
