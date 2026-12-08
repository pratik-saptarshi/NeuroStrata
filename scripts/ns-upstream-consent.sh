#!/usr/bin/env bash
# Record, inspect or revoke a one-shot upstream-push directive.
#
# The pre-push guard defaults to deny for upstream Cognilogical/NeuroStrata
# and lets the fork through untouched. The only exception is a directive
# recorded here: it names the remote, states what is authorised and why,
# expires, and is consumed by the push it authorises. Nothing in the hook
# reads an environment variable, so consent is a recorded artifact rather
# than a flag anyone can inline.
#
# Usage:
#   scripts/ns-upstream-consent.sh grant --directive "<what and why>" [--ttl 1h] [--force]
#   scripts/ns-upstream-consent.sh status
#   scripts/ns-upstream-consent.sh revoke
#
# The file lives in the git dir, so it is never committed and never cloned.
set -euo pipefail

UPSTREAM_PATH="cognilogical/neurostrata"

die() { echo "ns-upstream-consent: $*" >&2; exit 2; }

gitdir=$(git rev-parse --git-dir 2>/dev/null) || die "not inside a git repository"
consent="${gitdir}/ns-upstream-consent"

ttl_seconds() {
    # Accepts 30s, 15m, 1h, 1d (default unit: seconds). Rejects anything else.
    case "$1" in
        *s) n=${1%s}; mult=1 ;;
        *m) n=${1%m}; mult=60 ;;
        *h) n=${1%h}; mult=3600 ;;
        *d) n=${1%d}; mult=86400 ;;
        *)  n=$1;     mult=1 ;;
    esac
    case "$n" in
        '' | *[!0-9]*) die "--ttl needs <digits><s|m|h|d>, got '$1'" ;;
    esac
    [ "$n" -gt 0 ] || die "--ttl must be positive"
    echo $((n * mult))
}

cmd=${1:-status}
shift || true

case "$cmd" in
    grant)
        directive=""
        ttl_arg="1h"
        force=0
        while [ $# -gt 0 ]; do
            case "$1" in
                --directive) directive=${2:-}; shift 2 ;;
                --ttl)       ttl_arg=${2:-};   shift 2 ;;
                --force)     force=1;          shift   ;;
                *) die "unknown option '$1'" ;;
            esac
        done
        [ -n "$directive" ] || die "grant needs --directive '<what and why>'"

        if [ -f "$consent" ] && [ "$force" -ne 1 ]; then
            die "a consent is already recorded at $consent; revoke it or pass --force"
        fi

        expires=$(( $(date -u +%s) + $(ttl_seconds "$ttl_arg") ))
        umask 077
        {
            echo "remote=${UPSTREAM_PATH}"
            echo "directive=${directive}"
            echo "expires_epoch=${expires}"
            echo "granted_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
        } > "$consent"

        # --directive may itself contain '='; the hook reads key=value and
        # keeps everything after the first '=', so that survives.
        echo "Recorded one-shot upstream consent:"
        echo "  file:      $consent"
        echo "  remote:    $UPSTREAM_PATH"
        echo "  directive: $directive"
        echo "  expires:   $(date -u -r "$expires" '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null \
                            || date -u -d "@$expires" '+%Y-%m-%dT%H:%M:%SZ')"
        echo "It is consumed by the next push it authorises, then renamed *.used-<stamp>."
        ;;

    status)
        if [ ! -f "$consent" ]; then
            echo "No upstream consent recorded — default applies: work on the fork."
            exit 0
        fi
        echo "Consent recorded at $consent:"
        sed 's/^/  /' "$consent"
        exp=$(sed -n 's/^expires_epoch=//p' "$consent")
        case "$exp" in
            '' | *[!0-9]*) echo "  state: unparsable expiry — the guard will deny" ; exit 0 ;;
        esac
        now=$(date -u +%s)
        if [ "$now" -lt "$exp" ]; then
            echo "  state: live for $((exp - now))s"
        else
            echo "  state: expired $((now - exp))s ago — the guard will deny"
        fi
        ;;

    revoke)
        if [ -f "$consent" ]; then
            rm -f "$consent"
            echo "Revoked: $consent removed."
        else
            echo "Nothing to revoke."
        fi
        ;;

    *)
        die "unknown command '$cmd' (grant | status | revoke)"
        ;;
esac
