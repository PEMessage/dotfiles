#!/usr/bin/env bash
# Add a GitHub token to the user Nix config so `nix flake update` does not hit
# the anonymous api.github.com rate limit (60 req/h/IP -> HTTP 403).
#
# `gh auth token` is gh's OAuth token; gh cannot drop its minimum scopes
# (repo, read:org, gist). For a read-only token, create a fine-grained PAT
# ("Public repositories", no extra permissions) and pass NIX_GITHUB_TOKEN.
#
# Usage:
#   q-task desktop/nix-github-token.sh
#   NIX_GITHUB_TOKEN=ghp_xxx q-task desktop/nix-github-token.sh
set -euo pipefail

conf="${XDG_CONFIG_HOME:-$HOME/.config}/nix/nix.conf"
token="${NIX_GITHUB_TOKEN:-$(gh auth token)}"
[ -n "$token" ] || { echo "empty token" >&2; exit 1; }

mkdir -p "$(dirname "$conf")"
umask 077
{
    [ -f "$conf" ] && grep -v '^access-tokens' "$conf" || true
    echo "access-tokens = github.com=$token"
} >"$conf.tmp"
mv "$conf.tmp" "$conf"
