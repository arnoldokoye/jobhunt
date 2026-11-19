#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "$0")/.."
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
bundle="$stage/bundle"
artifact="$stage/jobhunt.mcpb"
mkdir -p -- "$bundle/jobhunt/data" "$bundle/jobhunt/profile" dist

# Stage the project metadata, Python package and its public data files.
cp -- manifest.json pyproject.toml README.md LICENSE "$bundle/"
cp -- jobhunt/data/boards.yaml jobhunt/data/company_aliases.yaml "$bundle/jobhunt/data/"
cp -- jobhunt/profile/profile.example.yaml "$bundle/jobhunt/profile/"
find jobhunt -type f -name '*.py' -print0 > "$stage/sources"
while IFS= read -r -d '' source; do
    mkdir -p -- "$bundle/$(dirname -- "$source")"
    cp -- "$source" "$bundle/$source"
done < "$stage/sources"

if command -v mcpb >/dev/null 2>&1; then
    cli=(mcpb)
elif command -v npx >/dev/null 2>&1 && \
    npm_config_fetch_retries=0 npm_config_fetch_timeout=15000 \
    npx --yes --prefer-offline @anthropic-ai/mcpb --version >/dev/null 2>&1; then
    cli=(npx --yes --prefer-offline @anthropic-ai/mcpb)
fi

if [[ ${cli[0]:-} ]]; then
    "${cli[@]}" validate "$bundle/manifest.json"
    "${cli[@]}" pack "$bundle" "$artifact"
else
    printf '%s\n' 'MCPB CLI unavailable. Building the MCPB ZIP from the staged files.' >&2
    python3 -m zipfile -c "$artifact" "$bundle"/*
fi

python3 -m zipfile -t "$artifact"
mv -- "$artifact" dist/jobhunt.mcpb
printf '%s\n' 'Built dist/jobhunt.mcpb'
