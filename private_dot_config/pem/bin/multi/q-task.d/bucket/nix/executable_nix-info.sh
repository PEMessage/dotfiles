#!/usr/bin/env bash
# Show useful information about a Nix store path (or a command on PATH).
#
# Resolves symlinks, finds the enclosing /nix/store/<hash-name> path, then
# runs read-only nix path-info / nix-store / nix derivation queries.
# Every command is echoed with a leading '$', so the output also works as a
# Nix CLI cheat sheet.
#
# Usage:
#   nix-info.sh $(which gh)
#   nix-info.sh gh
#   nix-info.sh /run/current-system
set -euo pipefail

TOP_N="${TOP_N:-10}"     # closure entries to show
LIST_N="${LIST_N:-15}"   # references / referrers / roots to show

# -- helpers ---------------------------------------------------------------

need() { command -v "$1" >/dev/null 2>&1 || die "missing required command: $1"; }
die()  { echo "error: $*" >&2; exit 1; }

title() {
    printf '\n== %s ==\n' "${FUNCNAME[1]}"
}

print_cmd() {
    local arg
    printf '$' >&2
    for arg in "$@"; do
        if [[ "$arg" =~ ^[A-Za-z0-9_./:=,+-]+$ ]]; then
            printf ' %s' "$arg" >&2
        else
            printf ' %q' "$arg" >&2
        fi
    done
    printf '\n' >&2
}

runcmd() {              # echo argv to stderr, run it (safe to capture stdout)
    print_cmd "$@"
    "$@"
}

runeval() {             # shell form: pipelines, redirections, globs
    printf '$ %s\n' "$*" >&2
    eval "$*"
}

human_size() {
    numfmt --to=iec-i --suffix=B --format='%.1f' "$1"
}

usage() {
    cat <<'EOF'
Usage: nix-info.sh <path|command>

Examples:
  nix-info.sh $(which gh)
  nix-info.sh gh
  nix-info.sh /run/current-system

Environment:
  TOP_N=10    number of closure entries to list
  LIST_N=15   number of references/referrers/roots to list
EOF
}

# -- steps -----------------------------------------------------------------

parse_args() {
    case "${1:-}" in
        -h|--help) usage; exit 0 ;;
    esac
    [[ $# -eq 1 ]] || { usage >&2; die "expected exactly one path"; }
    TARGET="$1"
}

check_env() {
    need nix
    need nix-store
    need jq
    need readlink
    need numfmt
}

resolve_path() {
    title
    local arg="$TARGET"

    # If it is not a path, allow a command name such as `gh`.
    if [[ ! -e "$arg" && ! -L "$arg" ]]; then
        if ! arg="$(runcmd command -v -- "$arg")"; then
            die "not found: $TARGET"
        fi
        printf '%s\n' "$arg"
    fi

    if ! RESOLVED="$(runcmd readlink -f -- "$arg")"; then
        die "cannot resolve path: $arg"
    fi
    printf '%s\n' "$RESOLVED"

    [[ "$RESOLVED" == /nix/store/* ]] || die "not a Nix store path: $RESOLVED"

    local rest="${RESOLVED#/nix/store/}"
    local name="${rest%%/*}"
    STORE_PATH="/nix/store/$name"
    [[ -e "$STORE_PATH" ]] || die "store path does not exist: $STORE_PATH"

    printf 'store path: %s\n' "$STORE_PATH"
}

path_info() {
    title
    local json row name nar_size closure_size nar_hash deriver reg sigs ca ref_count

    if ! json="$(runcmd nix path-info --json --json-format 1 --size --closure-size -- "$STORE_PATH")"; then
        die "nix path-info failed for $STORE_PATH"
    fi

    row="$(jq -r --arg p "$STORE_PATH" '
      .[$p] as $i |
      [
        ($p | split("/") | last | sub("^[^-]+-"; "")),
        $i.narSize,
        $i.closureSize,
        $i.narHash,
        ($i.deriver // ""),
        $i.registrationTime,
        (($i.signatures // []) | map(split(":")[0]) | join(", ")),
        ($i.ca // ""),
        (($i.references // []) | length)
      ] | join("\u001f")
    ' <<<"$json")"

    IFS=$'\x1f' read -r name nar_size closure_size nar_hash deriver reg sigs ca ref_count <<<"$row"
    DERIVER="$deriver"

    local reg_human
    if reg_human="$(date -d "@$reg" '+%Y-%m-%d %H:%M:%S %Z' 2>/dev/null)"; then
        :
    else
        reg_human="$reg"
    fi

    printf '  %-14s %s\n' "Name:" "$name"
    printf '  %-14s %s\n' "Store path:" "$STORE_PATH"
    printf '  %-14s %s (%s bytes)\n' "NAR size:" "$(human_size "$nar_size")" "$nar_size"
    printf '  %-14s %s (%s bytes)\n' "Closure size:" "$(human_size "$closure_size")" "$closure_size"
    printf '  %-14s %s\n' "NAR hash:" "$nar_hash"
    printf '  %-14s %s\n' "Deriver:" "${deriver:--}"
    printf '  %-14s %s (%s)\n' "Registered:" "$reg_human" "$reg"
    printf '  %-14s %s\n' "Signatures:" "${sigs:--}"
    printf '  %-14s %s\n' "CA:" "${ca:--}"
    printf '  %-14s %s\n' "References:" "$ref_count"
}

closure_sizes() {
    title
    local q
    q="$(printf '%q' "$STORE_PATH")"
    runeval "nix path-info --recursive --size -- $q | sort -k2,2nr | numfmt --field=2 --to=iec-i --suffix=B --format='%.1f' | awk -v n=$TOP_N 'NR<=n { printf \"  %-74s %s\\n\", \$1, \$2 } END { printf \"  (%d paths in closure)\\n\", NR }'"
}

references() {
    title
    local out
    if ! out="$(runcmd nix-store -q --references "$STORE_PATH")"; then
        echo "  (query failed)" >&2
        return 0
    fi
    if [[ -z "$out" ]]; then
        echo "  (none)"
    else
        printf '%s\n' "$out" | awk -v n="$LIST_N" 'NR<=n { print "  " $0 } END { printf "  (%d total)\n", NR }'
    fi
}

referrers() {
    title
    local out
    if ! out="$(runcmd nix-store -q --referrers "$STORE_PATH")"; then
        echo "  (query failed)" >&2
        return 0
    fi
    if [[ -z "$out" ]]; then
        echo "  (none)"
    else
        printf '%s\n' "$out" | awk -v n="$LIST_N" 'NR<=n { print "  " $0 } END { printf "  (%d total)\n", NR }'
    fi
}

gc_roots() {
    title
    local out
    if ! out="$(runcmd nix-store -q --roots "$STORE_PATH")"; then
        echo "  (query failed)" >&2
        return 0
    fi
    if [[ -z "$out" ]]; then
        echo "  (none)"
    else
        printf '%s\n' "$out" | awk -v n="$LIST_N" 'NR<=n { print "  " $0 } END { printf "  (%d total)\n", NR }'
    fi
}

derivation_info() {
    title
    local drv=""
    if [[ "$STORE_PATH" == *.drv ]]; then
        drv="$STORE_PATH"
    elif [[ -n "${DERIVER:-}" && -e "$DERIVER" ]]; then
        drv="$DERIVER"
    fi

    if [[ -z "$drv" ]]; then
        echo "  (no deriver in local store)"
        return 0
    fi

    local json
    if ! json="$(runcmd nix derivation show "$drv")"; then
        echo "  (nix derivation show failed)" >&2
        return 0
    fi

    printf '%s\n' "$json" | jq -r --argjson n "$LIST_N" '
      ((.derivations // .) | to_entries[0].value) as $d |
      (($d.inputs.drvs // {}) | keys) as $drvs |
      (($d.inputs.srcs // [])) as $srcs |
      "  Name:      \($d.name)",
      "  System:    \($d.system)",
      "  Builder:   \($d.builder)",
      "  Inputs:    \($drvs | length) derivations, \($srcs | length) sources",
      "  Outputs:",
      (($d.outputs // {}) | to_entries[] |
        (.value.path // .value) as $p |
        "    \(.key) = " + (if ($p | startswith("/nix/store/")) then $p else "/nix/store/" + $p end)
      ),
      "  Input derivations:",
      ($drvs[:$n][] | "    /nix/store/\(.)"),
      (if ($drvs | length) > $n then "    ... (\(($drvs | length) - $n) more)" else empty end),
      "  Input sources:",
      ($srcs[:$n][] | "    " + (if startswith("/nix/store/") then . else "/nix/store/" + . end)),
      (if ($srcs | length) > $n then "    ... (\(($srcs | length) - $n) more)" else empty end)
    '
}

contents() {
    title
    if [[ ! -d "$STORE_PATH" ]]; then
        echo "  (not a directory)"
        return 0
    fi
    local out
    if ! out="$(runcmd ls -1 -- "$STORE_PATH")"; then
        echo "  (listing failed)" >&2
        return 0
    fi
    if [[ -z "$out" ]]; then
        echo "  (empty)"
    else
        printf '%s\n' "$out" | awk -v n="$LIST_N" 'NR<=n { print "  " $0 } END { printf "  (%d total)\n", NR }'
    fi
}

file_info() {
    title
    if [[ ! -e "$RESOLVED" ]]; then
        echo "  (resolved path does not exist: $RESOLVED)"
        return 0
    fi
    if command -v file >/dev/null 2>&1; then
        runcmd file -b -- "$RESOLVED"
    fi
    if command -v stat >/dev/null 2>&1; then
        runcmd stat -c '  %A %U:%G %s bytes' -- "$RESOLVED"
    fi
}

# -- main ------------------------------------------------------------------

main() {
    parse_args "$@"
    check_env
    resolve_path
    path_info
    closure_sizes
    references
    referrers
    gc_roots
    derivation_info
    contents
    file_info
}

main "$@"
