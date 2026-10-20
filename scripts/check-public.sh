#!/usr/bin/env bash
set -euo pipefail

gh=${ROMPER_GH:-gh}
noreply='(@users\.noreply\.github\.com|^noreply@github\.com)$'
purged_file=scripts/purged-commits.txt
private=()

note_private() {
  local label=$1 email
  shift
  for email in "$@"; do
    if [[ ! $email =~ $noreply ]]; then
      private+=("$label")
    fi
  done
}

identities=$(git log --all --format='%h%x09%ae%x09%ce')
while IFS=$'\t' read -r sha author committer; do
  [[ -n $sha ]] || continue
  note_private "$sha" "$author" "$committer"
done <<<"$identities"

repo=$("$gh" repo view --json nameWithOwner --jq .nameWithOwner)
merged=$("$gh" api --paginate "repos/$repo/pulls?state=closed&per_page=100" \
  --jq '.[] | select(.merged_at != null) | .merge_commit_sha')
while IFS= read -r sha; do
  [[ -n $sha ]] || continue
  if identity=$("$gh" api "repos/$repo/commits/$sha" \
    --jq '[.commit.author.email, .commit.committer.email] | @tsv'); then
    IFS=$'\t' read -r author committer <<<"$identity"
    note_private "github:${sha:0:7}" "$author" "$committer"
  elif [[ -f $purged_file ]] && grep -qxF "$sha" "$purged_file"; then
    continue
  else
    echo "Could not read merge commit $sha from GitHub. If GitHub Support purged it, add its full SHA to $purged_file." >&2
    exit 1
  fi
done <<<"$merged"

if ((${#private[@]})); then
  echo "These commits carry an email that is not a GitHub noreply address:" >&2
  printf '%s\n' "${private[@]}" | sort -u >&2
  exit 1
fi
echo "Every commit, local and on GitHub, uses a GitHub noreply address."
