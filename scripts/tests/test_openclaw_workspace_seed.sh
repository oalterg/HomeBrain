#!/usr/bin/env bash
#
# Regression tests for utilities.sh:seed_openclaw_workspace and
# configure_proactive_check.
#
#   bash scripts/tests/test_openclaw_workspace_seed.sh
#
# Exit status: 0 if every case passes, 1 otherwise.

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UTILITIES="$TEST_DIR/../utilities.sh"

pass=0
fail=0
ok()  { printf '  ok    %s\n' "$1"; pass=$((pass + 1)); }
bad() { printf '  FAIL  %s\n        %s\n' "$1" "$2"; fail=$((fail + 1)); }

extract_fn() {
    awk -v fn="$1" '
        $0 == fn "() {" { inside = 1 }
        inside          { print }
        inside && $0 == "}" { exit }
    ' "$UTILITIES"
}

for fn in configure_proactive_check seed_openclaw_workspace; do
    body="$(extract_fn "$fn")"
    if [[ -z "$body" ]]; then
        echo "could not extract $fn from $UTILITIES"; exit 1
    fi
    eval "$body"
done

log_info()  { :; }
log_warn()  { :; }
log_error() { :; }

SCRIPT_DIR="$TEST_DIR/.."
HOMEBRAIN_USER="no-such-homebrain-user"
TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT
HOMEBRAIN_HOME="$TMP_ROOT/home"

echo "== the check-in job is taken over or made, never doubled =="
# JOBS is what `automations list` answers; the edit or add is logged.
openclaw() { :; }
sleep() { :; }
run_as_admin() {
    case "$3" in
        list) printf '%s' "$JOBS" ;;
        *) printf '%s %s\n' "$3" "$4" >> "$TMP_ROOT/verbs"; [[ ! -f "$TMP_ROOT/refuse" ]] || { rm "$TMP_ROOT/refuse"; return 1; } ;;
    esac
}
job_case() {   # job_case <name> <want: logged verbs, space-joined>
    : > "$TMP_ROOT/verbs"
    configure_proactive_check
    local got; got=$(paste -sd' ' "$TMP_ROOT/verbs")
    if [[ "$got" == "$2" ]]; then ok "$1"; else bad "$1" "got: $got"; fi
}
JOBS='{"jobs":[{"id":"job-0","name":"morning-quote"},{"id":"job-1","name":"heartbeat-main"}]}'
job_case "the converted heartbeat is taken over" "edit job-1"
JOBS='{"jobs":[{"id":"job-0","name":"morning-quote"},{"id":"job-1","name":"homebrain-check"}]}'
job_case "our own job is updated in place" "edit job-1"
touch "$TMP_ROOT/refuse"
job_case "a refused write is tried again" "edit job-1 edit job-1"
JOBS='{"jobs":[{"id":"job-0","name":"morning-quote"}]}'
job_case "a missing job is made" "add --name"
JOBS=''
job_case "no answer from the gateway adds nothing" ""
unset -f sleep

echo "== seed creates missing files and leaves filled ones =="
mkdir -p "$HOMEBRAIN_HOME/.openclaw"
seed_openclaw_workspace
ws="$HOMEBRAIN_HOME/.openclaw/workspace"
for f in MEMORY.md; do
    if [[ -f "$ws/$f" ]]; then
        ok "seeded $f"
    else
        bad "seeded $f" "missing $ws/$f"
    fi
done
if [[ ! -f "$ws/AGENTS.md" ]]; then
    ok "did not stub AGENTS.md before OpenClaw can write its default"
else
    bad "did not stub AGENTS.md before OpenClaw can write its default" \
        "would block the OpenClaw bootstrap file"
fi
if [[ -d "$ws/memory" ]]; then
    ok "created memory/"
else
    bad "created memory/" "missing $ws/memory"
fi

if [[ ! -e "$ws/HEARTBEAT.md" ]]; then
    ok "does not write the retired HEARTBEAT.md"
else
    bad "does not write the retired HEARTBEAT.md" "doctor would import it over the scratch on every upgrade"
fi
printf '\nDo not overwrite me.\n' >> "$ws/MEMORY.md"
seed_openclaw_workspace
if grep -q 'Do not overwrite me' "$ws/MEMORY.md"; then
    ok "an existing MEMORY.md is not replaced"
else
    bad "an existing MEMORY.md is not replaced" "seed overwrote durable facts"
fi

echo "== AGENTS.md gets the HomeBrain block once =="
seed_openclaw_workspace 1
if [[ -f "$ws/AGENTS.md" ]] && grep -q '## HomeBrain memory' "$ws/AGENTS.md"; then
    ok "creates AGENTS.md after OpenClaw would have started, if still missing"
else
    bad "creates AGENTS.md after OpenClaw would have started, if still missing" \
        "missing $ws/AGENTS.md"
fi
if grep -q '## HomeBrain identity' "$ws/AGENTS.md"; then
    ok "seeded AGENTS.md includes the identity block"
else
    bad "seeded AGENTS.md includes the identity block" \
        "missing ## HomeBrain identity"
fi
if grep -q '## HomeBrain setup' "$ws/AGENTS.md"; then
    ok "seeded AGENTS.md includes the setup block"
else
    bad "seeded AGENTS.md includes the setup block" \
        "missing ## HomeBrain setup"
fi
printf '# Agent\n\nBe brief.\n' > "$ws/AGENTS.md"
seed_openclaw_workspace 1
if grep -q '## HomeBrain memory' "$ws/AGENTS.md" && grep -q 'Be brief' "$ws/AGENTS.md"; then
    ok "appends the memory block without dropping existing instructions"
else
    bad "appends the memory block without dropping existing instructions" \
        "$(head -5 "$ws/AGENTS.md")"
fi
cp "$ws/AGENTS.md" "$TMP_ROOT/agents.first"
seed_openclaw_workspace 1
if cmp -s "$TMP_ROOT/agents.first" "$ws/AGENTS.md"; then
    ok "a second seed does not duplicate the memory block"
else
    bad "a second seed does not duplicate the memory block" \
        "AGENTS.md changed on the second pass"
fi

echo "== AGENTS.md identity block on upgrade =="
printf '# Agent\n\n## HomeBrain memory\n\n- Durable facts.\n' > "$ws/AGENTS.md"
seed_openclaw_workspace 1
if grep -q '## HomeBrain identity' "$ws/AGENTS.md" \
        && grep -q 'Durable facts' "$ws/AGENTS.md" \
        && grep -q '## HomeBrain memory' "$ws/AGENTS.md"; then
    ok "appends the identity block without dropping the memory block"
else
    bad "appends the identity block without dropping the memory block" \
        "$(cat "$ws/AGENTS.md")"
fi
cp "$ws/AGENTS.md" "$TMP_ROOT/agents.identity"
seed_openclaw_workspace 1
if cmp -s "$TMP_ROOT/agents.identity" "$ws/AGENTS.md"; then
    ok "a second seed does not duplicate the identity block"
else
    bad "a second seed does not duplicate the identity block" \
        "AGENTS.md changed on the second pass"
fi

echo "== AGENTS.md setup block on upgrade =="
printf '# Agent\n\n## HomeBrain memory\n\n- Durable facts.\n\n## HomeBrain identity\n\n- You are the clerk.\n' > "$ws/AGENTS.md"
seed_openclaw_workspace 1
if grep -q '## HomeBrain setup' "$ws/AGENTS.md" \
        && grep -q 'You are the clerk' "$ws/AGENTS.md" \
        && grep -q 'Durable facts' "$ws/AGENTS.md"; then
    ok "appends the setup block without dropping identity"
else
    bad "appends the setup block without dropping identity" \
        "$(cat "$ws/AGENTS.md")"
fi
cp "$ws/AGENTS.md" "$TMP_ROOT/agents.setup"
seed_openclaw_workspace 1
if cmp -s "$TMP_ROOT/agents.setup" "$ws/AGENTS.md"; then
    ok "a second seed does not duplicate the setup block"
else
    bad "a second seed does not duplicate the setup block" \
        "AGENTS.md changed on the second pass"
fi

echo "== missing templates are a skip, not an abort =="
# production utilities.sh is set -e; a bare cp of a missing template
# would take down refresh_openclaw. Empty template dir must return.
empty_root="$TMP_ROOT/nosrc"
mkdir -p "$empty_root/scripts" "$empty_root/config/openclaw-workspace"
if (
    set -euo pipefail
    SCRIPT_DIR="$empty_root/scripts"
    seed_openclaw_workspace 1
); then
    ok "empty template dir does not abort under set -e"
else
    bad "empty template dir does not abort under set -e" "seed exited non-zero"
fi
if grep -q 'Do not overwrite me' "$ws/MEMORY.md"; then
    ok "a skipped seed leaves the existing MEMORY.md alone"
else
    bad "a skipped seed leaves the existing MEMORY.md alone" \
        "existing workspace file was lost"
fi

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[[ "$fail" -eq 0 ]]
