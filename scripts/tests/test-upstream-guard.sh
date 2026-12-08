#!/usr/bin/env bash
# Pins the upstream-push guard's contract: default deny for upstream, fork
# unaffected, and a directive exception that is specific, expiring and
# one-shot. Runs entirely against a scratch git dir so it never touches the
# checkout's own consent state.
set -uo pipefail

here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
hook="$repo/scripts/hooks/pre-push"
helper="$repo/scripts/ns-upstream-consent.sh"
UPSTREAM="https://github.com/Cognilogical/NeuroStrata.git"
FORK="https://github.com/pratik-saptarshi/NeuroStrata.git"

[ -f "$hook" ] || { echo "missing $hook" >&2; exit 2; }
[ -f "$helper" ] || { echo "missing $helper" >&2; exit 2; }

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
git init -q "$scratch"
export GIT_DIR="$scratch/.git"
consent="$GIT_DIR/ns-upstream-consent"

fails=0
passes=0

# run_hook <url> -> sets out, rc
run_hook() {
    out=$(NEUROSTRATA_SKIP_GATE=1 "$hook" origin "$1" </dev/null 2>&1)
    rc=$?
}

check() { # check <label> <condition-result>
    if [ "$2" -eq 0 ]; then
        passes=$((passes + 1))
        echo "  ok   $1"
    else
        fails=$((fails + 1))
        echo "  FAIL $1"
        echo "$out" | sed 's/^/       /'
    fi
}

echo "upstream-push guard"

# 1. Default deny.
rm -f "$consent"
run_hook "$UPSTREAM"
case "$out" in *"Push blocked by upstream-push guard"*) r=0 ;; *) r=1 ;; esac
check "denies upstream with no directive recorded (exit $rc)" "$([ "$rc" -eq 1 ] && [ "$r" -eq 0 ]; echo $?)"

# 2. The fork is untouched by the guard.
run_hook "$FORK"
case "$out" in *"upstream-push guard"*) r=1 ;; *) r=0 ;; esac
check "leaves the fork alone (exit $rc)" "$([ "$rc" -eq 0 ] && [ "$r" -eq 0 ]; echo $?)"

# 3. A recorded directive authorises exactly one push.
"$helper" grant --directive "fix #562 CI formatting=blocking" --ttl 1h >/dev/null
[ -f "$consent" ] || { echo "  FAIL grant did not write $consent"; fails=$((fails + 1)); }
run_hook "$UPSTREAM"
case "$out" in *"authorised for this one push by directive: fix #562 CI formatting=blocking"*) r=0 ;; *) r=1 ;; esac
check "authorises the push the directive names (exit $rc)" "$([ "$rc" -eq 0 ] && [ "$r" -eq 0 ]; echo $?)"

# 4. ...and is consumed, so it cannot authorise a second one.
[ -f "$consent" ] && { echo "  FAIL consent survived the push it authorised"; fails=$((fails + 1)); }
ls "$consent".used-* >/dev/null 2>&1 || { echo "  FAIL no .used- stamp written"; fails=$((fails + 1)); }
run_hook "$UPSTREAM"
case "$out" in *"Push blocked"*) r=0 ;; *) r=1 ;; esac
check "denies a second push after consumption (exit $rc)" "$([ "$rc" -eq 1 ] && [ "$r" -eq 0 ]; echo $?)"

# 5. An expired directive is ignored.
"$helper" grant --directive "stale authorisation" --ttl 1s --force >/dev/null
sed -i.bak "s/^expires_epoch=.*/expires_epoch=1/" "$consent" && rm -f "$consent.bak"
run_hook "$UPSTREAM"
case "$out" in *"Push blocked"*) r=0 ;; *) r=1 ;; esac
check "ignores an expired directive (exit $rc)" "$([ "$rc" -eq 1 ] && [ "$r" -eq 0 ]; echo $?)"

# 6. A directive for another remote is ignored.
"$helper" grant --directive "wrong venue" --ttl 1h --force >/dev/null
sed -i.bak "s/^remote=.*/remote=someone\/else/" "$consent" && rm -f "$consent.bak"
run_hook "$UPSTREAM"
case "$out" in *"Push blocked"*) r=0 ;; *) r=1 ;; esac
check "ignores a directive naming another remote (exit $rc)" "$([ "$rc" -eq 1 ] && [ "$r" -eq 0 ]; echo $?)"

# 7. A malformed expiry fails closed.
"$helper" grant --directive "malformed" --ttl 1h --force >/dev/null
sed -i.bak "s/^expires_epoch=.*/expires_epoch=soon/" "$consent" && rm -f "$consent.bak"
run_hook "$UPSTREAM"
case "$out" in *"Push blocked"*) r=0 ;; *) r=1 ;; esac
check "fails closed on a malformed expiry (exit $rc)" "$([ "$rc" -eq 1 ] && [ "$r" -eq 0 ]; echo $?)"

# 8. revoke clears a live directive.
"$helper" grant --directive "to be revoked" --ttl 1h --force >/dev/null
"$helper" revoke >/dev/null
[ -f "$consent" ] && { echo "  FAIL revoke left the file behind"; fails=$((fails + 1)); } || passes=$((passes + 1))
echo "  ok   revoke removes a live directive"

echo
echo "guard tests: $passes passed, $fails failed"
[ "$fails" -eq 0 ]
