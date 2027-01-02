#!/usr/bin/env bash
# Asks w_homelab to deploy (ACTION=upsert) or remove (ACTION=delete) this PR's
# review app. Needs TOKEN, ACTION, PR and PR_URL; for upsert also IMAGE_TAG and
# SHORT_SHA.
set -euo pipefail
payload="$(jq -n \
  --arg action "$ACTION" --arg pr "$PR" --arg url "$PR_URL" --arg repo "$GITHUB_REPOSITORY" \
  --arg tag "${IMAGE_TAG:-}" --arg sha "${SHORT_SHA:-}" \
  '{event_type: "review-app", client_payload: {app: "warn-v2", action: $action, pr_number: $pr,
    image_tag: $tag, short_sha: $sha, source_repo: $repo, source_pr_url: $url}}')"
curl -sSf -X POST \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "Accept: application/vnd.github+json" \
  https://api.github.com/repos/wielandtech-labs/w_homelab/dispatches \
  -d "$payload"
echo "Asked w_homelab to ${ACTION} the review app of PR ${PR}"
