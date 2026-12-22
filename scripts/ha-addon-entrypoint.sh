#!/bin/sh
set -e

DATA_DIR="${DATA_DIR:-}"
if [ -z "$DATA_DIR" ]; then
    prev=""
    for arg in "$@"; do
        if [ "$prev" = "--data-dir" ]; then
            DATA_DIR="$arg"
            break
        fi
        case "$arg" in
            --data-dir=*)
                DATA_DIR="${arg#--data-dir=}"
                break
                ;;
        esac
        prev="$arg"
    done
fi
DATA_DIR="${DATA_DIR:-/data}"
REPO_REF_SCRIPT="${REPO_REF_SCRIPT:-/app/dev-image/repo_ref.sh}"
MASS_BIN="${MASS_BIN:-mass}"

OPTIONS_FILE="${DATA_DIR}/options.json"
provider_repo="${PROVIDER_REPO:-}"
if [ -z "$provider_repo" ] && [ -f "$OPTIONS_FILE" ] && command -v jq >/dev/null 2>&1; then
    provider_repo=$(jq -r '.provider_repo // empty' "$OPTIONS_FILE")
fi

# Clean any previously fetched provider checkouts
rm -rf "${DATA_DIR}"/provider-repo*

# Trim leading/trailing whitespace and check whether any provider repo was requested
trimmed_provider_repo=$(printf '%s' "$provider_repo" | tr -d ' \t\r\n,')
if [ -n "$trimmed_provider_repo" ]; then
    . "$REPO_REF_SCRIPT"
    export GIT_TERMINAL_PROMPT=0

    repo_ref_error() {
        parsed="$1"
        echo "" >&2
        echo "ERROR: could not fetch '${parsed#*@}' from https://github.com/${parsed%@*}" >&2
        echo "       Check that the repository exists and is public, and that the branch," >&2
        echo "       PR or commit is spelled correctly." >&2
        exit 1
    }

    fetch_repo_ref() {
        parsed="$1"
        target_dir="$2"
        rm -rf "$target_dir"
        mkdir -p "$target_dir"
        git -C "$target_dir" init -q .
        git -C "$target_dir" remote add origin "https://github.com/${parsed%%@*}.git"
        git -C "$target_dir" fetch --depth 1 origin -- "${parsed#*@}" || repo_ref_error "$parsed"
        git -C "$target_dir" reset --hard FETCH_HEAD
    }

    idx=0
    old_ifs=$IFS
    set -f
    IFS=", 	
"
    for entry in $provider_repo; do
        [ -n "$entry" ] || continue
        IFS=$old_ifs
        set +f
        idx=$((idx + 1))
        provider_ref=$(parse_provider_ref "$entry")
        target_dir="${DATA_DIR}/provider-repo-${idx}"
        echo "Fetching provider repository ${idx}: ${provider_ref}"
        fetch_repo_ref "$provider_ref" "$target_dir"
        if [ -z "$(provider_folders "$target_dir")" ]; then
            echo "" >&2
            echo "ERROR: ${provider_ref%%@*} holds no provider folder (a folder with a manifest.json," >&2
            echo "       at the top of the repository or in providers/)." >&2
            exit 1
        fi
        set -- "$@" --dev-providers-dir "$target_dir"
        set -f
        IFS=", 	
"
    done
    IFS=$old_ifs
    set +f

    if [ "$idx" -gt 0 ]; then
        # Music Assistant only loads --dev-providers-dir when running in dev mode
        export PYTHONDEVMODE=1
    fi
fi

if [ "${SKIP_JEMALLOC:-0}" != "1" ]; then
    for path in /usr/lib/*/libjemalloc.so.2; do
        [ -f "$path" ] && export LD_PRELOAD="$path" MALLOC_CONF="background_thread:true,dirty_decay_ms:5000,muzzy_decay_ms:5000" && break
    done
fi

exec "$MASS_BIN" "$@"
