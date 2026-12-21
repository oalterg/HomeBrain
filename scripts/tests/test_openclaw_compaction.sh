#!/usr/bin/env bash
#
# Regression tests for utilities.sh:patch_openclaw_config — specifically the
# compaction budget it writes into openclaw.json.
#
# The bugs these pin:
#   * The OpenClaw schema defaults (a 20000 compaction reserve, compaction
#     timeoutSeconds 180) are sized for hosted providers. Against a local
#     llama-server they turn every long Telegram chat into "⚠️ Auto-compaction
#     could not recover this turn": compaction has to re-prefill the whole
#     transcript, which on .58 takes 95-503 s, and the 180 s safety timeout
#     aborts it every time (observed: durationMs=180043, reason=timeout).
#   * The headroom must follow the context window: 35000 above 100k, 20000
#     below. Flattening it to 35000 would compact the 81920 Qwen slots at 52%
#     of their window; leaving it at 20000 lets a 131072 window overflow
#     between the compaction trigger and the prompt ceiling. Since 2026.8 the
#     reserve is a fixed 20000 and the transport caps each reply at the window
#     minus its own char-based estimate of the request, so the lever is
#     compaction by transcript size, and contextTokens must stay unset.
#   * The whole jq program is one shell string. A stray quote does not fail
#     the install loudly — jq exits non-zero, the `&& mv` never runs, and the
#     box silently keeps the previous config. Parsing it is the point.
#
# The two functions are extracted rather than sourced: utilities.sh sets
# `set -euo pipefail` and sources common.sh off $0 at load time, neither of
# which survives being pulled into a test harness.
#
#   bash scripts/tests/test_openclaw_compaction.sh
#
# Exit status: 0 if every case passes, 1 otherwise.

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UTILITIES="$TEST_DIR/../utilities.sh"

pass=0
fail=0
ok()  { printf '  ok    %s\n' "$1"; pass=$((pass + 1)); }
bad() { printf '  FAIL  %s\n        %s\n' "$1" "$2"; fail=$((fail + 1)); }

command -v jq >/dev/null 2>&1 || { echo "jq is required for this test"; exit 1; }

# --- pull the functions under test out of utilities.sh ----------------------

extract_fn() {
    awk -v fn="$1" '
        $0 == fn "() {" { inside = 1 }
        inside          { print }
        inside && $0 == "}" { exit }
    ' "$UTILITIES"
}

for fn in openclaw_origins patch_openclaw_config resolve_llama_ctx_size; do
    body="$(extract_fn "$fn")"
    if [[ -z "$body" ]]; then
        echo "could not extract $fn from $UTILITIES"; exit 1
    fi
    eval "$body"
done

# --- stubs ------------------------------------------------------------------

log_info()  { :; }
log_warn()  { :; }
log_error() { :; }
# No Docker on a CI runner, so no camofox image: the branch that keeps the
# box's existing browser settings.
camofox_installed() { return 1; }
# No OpenClaw on a CI runner, so no SearXNG plugin either.
searxng_plugin_version() { return 0; }

# patch_openclaw_config reads the real catalog through SCRIPT_DIR, so point it
# at scripts/ — that also pins maxTokens resolution against the shipped
# platform_models.json rather than a fixture that can drift from it.
SCRIPT_DIR="$TEST_DIR/.."
HB_PLATFORM_TAG="x86_64-vulkan"
MASTER_PASSWORD="test-master-password"

TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT

# The shape .58 was actually in when it started failing: a config that has
# been through several OpenClaw upgrades and carries no compaction block.
write_fixture() {
    cat > "$1" <<'JSON'
{
  "browser": { "enabled": true, "headless": true },
  "models": {
    "mode": "merge",
    "providers": {
      "llamacpp": {
        "baseUrl": "http://127.0.0.1:8001/v1",
        "models": [ { "id": "stale-model", "name": "stale-model" } ]
      }
    }
  },
  "agents": {
    "defaults": {
      "model": { "primary": "llamacpp/stale-model" },
      "workspace": "/home/homebrain/.openclaw/workspace"
    }
  },
  "gateway": { "port": 18789, "mode": "local" }
}
JSON
}

run_patch() {   # run_patch <ctx-arg> <model-id> ; echoes the patched file path
    local ctx="$1" model="$2" cfg="$TMP_ROOT/openclaw.json"
    write_fixture "$cfg"
    patch_openclaw_config "$cfg" "$model" "$ctx" >/dev/null 2>&1
    printf '%s\n' "$cfg"
}

GLIMMER="Muse-Glimmer-30B-UD-Q4_K_XL"
QWEN27="Qwen3.8-27B-UD-IQ4_XS"

echo "== the jq program runs at all =="
cfg="$(run_patch 131072 "$GLIMMER")"
if jq -e . "$cfg" >/dev/null 2>&1; then
    ok "patched config is valid JSON"
else
    bad "patched config is valid JSON" "jq failed to parse the output (or never wrote it)"
fi

echo "== compaction budget at a 131072 window =="
got=$(jq -r '[(.models.providers.llamacpp.models[0] | has("contextTokens")),
               .agents.defaults.compaction.maxActiveTranscriptBytes] | @csv' "$cfg")
# (131072 - 16384) * 3.2 - 176000: the transport still has room for a full
# 16384-token reply when the next turn opens.
if [[ "$got" == "false,191001" ]]; then
    ok "the transport keeps the whole window; compaction triggers at 191001 transcript bytes"
else
    bad "the transport keeps the whole window; compaction triggers at 191001 transcript bytes" "got $got"
fi
got=$(jq -r '.agents.defaults.compaction.midTurnPrecheck.enabled' "$cfg")
if [[ "$got" == "true" ]]; then
    ok "midTurnPrecheck re-checks the budget between tool calls"
else
    bad "midTurnPrecheck re-checks the budget between tool calls" "got $got"
fi

got=$(jq -r '.agents.defaults.compaction.timeoutSeconds' "$cfg")
if [[ "$got" == "1200" ]]; then
    ok "compaction timeoutSeconds is 1200, not the unreachable 180 default"
else
    bad "compaction timeoutSeconds is 1200" "got $got"
fi

# The compaction pass is one provider request; if it were allowed to outlive
# the HTTP timeout the provider would cut it off first and the longer budget
# would buy nothing.
provider_timeout=$(jq -r '.models.providers.llamacpp.timeoutSeconds' "$cfg")
compaction_timeout=$(jq -r '.agents.defaults.compaction.timeoutSeconds' "$cfg")
if (( compaction_timeout < provider_timeout )); then
    ok "compaction timeout ($compaction_timeout s) stays under the provider timeout ($provider_timeout s)"
else
    bad "compaction timeout stays under the provider timeout" \
        "compaction=$compaction_timeout provider=$provider_timeout"
fi

got=$(jq -r '.agents.defaults.compaction.notifyUser' "$cfg")
if [[ "$got" == "true" ]]; then
    ok "notifyUser is on so a multi-minute pass is not silent"
else
    bad "notifyUser is on" "got $got"
fi

echo "== thinking level mirrors the model's own reasoning knob =="
# The two layers are separate transports -- llama-server takes the level as a
# chat-template kwarg, OpenClaw sends thinkingDefault as `reasoning_effort` --
# and when they disagree the dashboard reports a level the model is not running.
# Whatever the catalog pins for this model is what OpenClaw must claim.
catalog_level=$(jq -r --arg id "$GLIMMER" \
    '(.models[] | select(.id == $id) | .extra_flags) // ""' \
    "$TEST_DIR/../../config/platform_models.json" \
    | grep -oE '"reasoning_(strength|effort)"[[:space:]]*:[[:space:]]*"[a-z]+"' \
    | grep -oE '"[a-z]+"$' | tr -d '"')
got=$(jq -r '.agents.defaults.thinkingDefault' "$cfg")
if [[ -n "$catalog_level" && "$got" == "$catalog_level" ]]; then
    ok "thinkingDefault \"$got\" matches the catalog kwarg for $GLIMMER"
else
    bad "thinkingDefault matches the catalog kwarg" \
        "catalog=\"$catalog_level\" config=\"$got\""
fi

# A value outside the schema enum fails config validation and stops the
# gateway loading, so the derivation must never emit one.
case "$got" in
    off|minimal|low|medium|high|xhigh|adaptive|max|ultra)
        ok "thinkingDefault \"$got\" is inside the schema enum" ;;
    *)  bad "thinkingDefault is inside the schema enum" "got \"$got\"" ;;
esac

# The 35B-A3B caps thinking with --reasoning-budget and pins no level kwarg.
# It must clear the key rather than inherit the previous model's, or switching
# models leaves OpenClaw claiming a level nothing set.
cfg35="$TEST_DIR/../../config/platform_models.json"
if jq -e '.models[] | select(.id == "Qwen3.6-35B-A3B-UD-Q5_K_XL")' "$cfg35" >/dev/null 2>&1; then
    cfgnb="$TMP_ROOT/nolevel.json"
    write_fixture "$cfgnb"
    jq '.agents.defaults.thinkingDefault = "xhigh"' "$cfgnb" > "$cfgnb.t" && mv "$cfgnb.t" "$cfgnb"
    patch_openclaw_config "$cfgnb" "Qwen3.6-35B-A3B-UD-Q5_K_XL" 81920 >/dev/null 2>&1
    leftover=$(jq -r '.agents.defaults.thinkingDefault // "<removed>"' "$cfgnb")
    if [[ "$leftover" == "<removed>" ]]; then
        ok "a model pinning no level clears thinkingDefault instead of inheriting"
    else
        bad "a model pinning no level clears thinkingDefault" "stale value survived: \"$leftover\""
    fi
fi

echo "== compaction mode is asserted, not left to drift =="
# The bug this pins is not "which mode" but "nobody says": the seed shipped
# safeguard, nothing re-applied it, and upgraded boxes silently ran default.
got=$(jq -r '.agents.defaults.compaction.mode' "$cfg")
if [[ "$got" == "default" || "$got" == "safeguard" ]]; then
    ok "mode is explicitly asserted (got \"$got\")"
else
    bad "mode is explicitly asserted" "got \"$got\" — an unset mode is the drift this exists to stop"
fi

seed_mode=$(jq -r '.agents.defaults.compaction.mode' "$TEST_DIR/../../config/openclaw.json")
if [[ "$seed_mode" == "$got" ]]; then
    ok "seed template agrees with what the patch asserts (\"$seed_mode\")"
else
    bad "seed template agrees with what the patch asserts" \
        "seed=\"$seed_mode\" patched=\"$got\" — fresh installs and upgraded boxes would diverge"
fi

echo "== a single generation still fits one model call =="
# maxTokens is bounded from the top down: a full-depth prefill plus a
# full-length generation must fit the provider HTTP timeout, or a slow call
# becomes a failed turn. Glimmer is the worst case (slowest prefill x biggest
# window): 131072/287.6 + 16384/16.0 = 1480 s against the 1800 s ceiling.
max_tokens=$(jq -r '.models.providers.llamacpp.models[0].maxTokens' "$cfg")
worst_call=$(python3 -c "print(int(131072/287.6 + $max_tokens/16.0))")
if (( worst_call < provider_timeout )); then
    ok "worst-case Glimmer call ${worst_call}s fits the ${provider_timeout}s provider timeout (maxTokens=$max_tokens)"
else
    bad "worst-case call fits the provider timeout" \
        "maxTokens=$max_tokens implies ${worst_call}s vs provider=${provider_timeout}s"
fi

echo "== the timeouts stay ordered =="
# compaction < heartbeat <= provider. Violating the left half is what broke
# .58 once compaction started succeeding: back then the heartbeat shared the
# chat session, so it was just as likely to be the turn that compacts, and at
# its 600 s fallback budget it died on the lane deadline mid-compaction and
# took the owner's queued Telegram message with it. The session is isolated
# now (see below), but a heartbeat still compacts its own history.
heartbeat_timeout=$(jq -r '.agents.defaults.heartbeat.timeoutSeconds' "$cfg")
if (( compaction_timeout < provider_timeout )) && (( provider_timeout < heartbeat_timeout )); then
    ok "compaction ($compaction_timeout) < provider ($provider_timeout) < heartbeat ($heartbeat_timeout)"
else
    bad "compaction < provider < heartbeat" \
        "compaction=$compaction_timeout provider=$provider_timeout heartbeat=$heartbeat_timeout"
fi

# A heartbeat turn that outlives its own cadence means two heartbeats overlap
# on the same lane, which is how one slow poll starts blocking user messages.
if (( heartbeat_timeout < 3600 )); then
    ok "heartbeat budget ($heartbeat_timeout s) stays under the 1h cadence"
else
    bad "heartbeat budget stays under the 1h cadence" "got $heartbeat_timeout"
fi

# The Telegram ingress handler wraps the WHOLE turn, so it must be the
# outermost budget. It has no openclaw.json path -- it is an env var in the
# systemd drop-in -- which is exactly why it was missed and why a 300 s
# default silently aborted turns (and their compactions) mid-flight.
ingress_ms=$(grep -oE 'OPENCLAW_TELEGRAM_SPOOLED_HANDLER_TIMEOUT_MS=[0-9]+' "$UTILITIES" | head -1 | cut -d= -f2)
if [[ -z "$ingress_ms" ]]; then
    bad "ingress timeout is set in the gateway drop-in" "no OPENCLAW_TELEGRAM_SPOOLED_HANDLER_TIMEOUT_MS found in utilities.sh"
elif (( ingress_ms / 1000 > heartbeat_timeout )); then
    ok "telegram ingress ($((ingress_ms / 1000)) s) is the outermost budget"
else
    bad "telegram ingress is the outermost budget" \
        "ingress=$((ingress_ms / 1000))s heartbeat=${heartbeat_timeout}s"
fi

# The fallback this replaces is min(600, cadence) — never enough for one
# compaction on a local model. Assert we are not silently back on it.
if (( heartbeat_timeout > 600 )); then
    ok "heartbeat budget is above the 600 s schema fallback"
else
    bad "heartbeat budget is above the 600 s schema fallback" "got $heartbeat_timeout"
fi

echo "== the heartbeat cannot swallow an owner message =="
# Left unset, heartbeat.session resolves to the agent main session -- the same
# one the Telegram chat uses. messages.queue.mode defaults to "steer", so an
# owner message landing mid-heartbeat is injected into the heartbeat run and
# inherits its delivery target, which is "none". The answer reaches the transcript and never reaches Telegram. Caught
# live on .58 2026-08-15.
isolated=$(jq -r '.agents.defaults.heartbeat.isolatedSession' "$cfg")
if [[ "$isolated" == "true" ]]; then
    ok "heartbeats run in their own session (isolatedSession=true)"
else
    bad "heartbeats run in their own session" "isolatedSession=$isolated"
fi

# heartbeat.target must be "none", written out: unset meant "none" until
# OpenClaw 2026.9 made it "owner". "0 of 67 heartbeat replies were ever
# delivered" reads like a bug and invites setting a target -- it is not. The
# agent pings the user with the `message` tool per finding; a target instead
# delivers the heartbeat's final text, i.e. a full status summary every hour.
# Tried live on .58 2026-08-15 and reverted. The two routes are additive, and
# HEARTBEAT_OK/ackMaxChars suppression does not catch a real summary.
hb_target=$(jq -r '.agents.defaults.heartbeat.target // "unset"' "$cfg")
if [[ "$hb_target" == "none" ]]; then
    ok "heartbeat delivery target stays off; the message tool is the alert route (target=$hb_target)"
else
    bad "heartbeat delivery target stays off" \
        "target=$hb_target would push an hourly status summary to the channel"
fi

echo "== tool schemas go to the model directly =="
# Unset means Tool Search since OpenClaw 2026.9. On .69 the model then looked
# for heartbeat_respond in the catalog, which direct-only tools are not in,
# and the heartbeat never saved its scratch.
got=$(jq -r '.tools.toolSearch' "$cfg")
if [[ "$got" == "false" ]]; then
    ok "Tool Search is off"
else
    bad "Tool Search is off" "tools.toolSearch=$got"
fi

echo "== no OpenClaw self-update from chat =="
# /update would move OpenClaw off HomeBrain's pin.
got=$(jq -r '.commands.restart' "$cfg")
if [[ "$got" == "false" ]]; then
    ok "commands.restart is off"
else
    bad "commands.restart is off" "commands.restart=$got"
fi

echo "== no background skill review =="
# A review re-reads the whole chat on the one llama slot; the owner waits.
got=$(jq -r '.skills.workshop.autonomous.mode' "$cfg")
if [[ "$got" == "off" ]]; then
    ok "skill workshop review is off"
else
    bad "skill workshop review is off" "skills.workshop.autonomous.mode=$got"
fi

echo "== tools a HomeBrain box cannot use are denied =="
# Paired-node and web-UI-only tools cost ~8.5k prompt tokens per request.
for t in computer nodes mobile_ui file_write file_fetch dir_list dir_fetch \
         node_inference theme dashboard transcripts \
         sessions_spawn sessions_yield subagents agents_wait agents_list \
         sessions_send sessions progress_card create_goal get_goal update_goal \
         terminal portal canvas talk_voice github_identity_status \
         image_generate openclaw gateway plugins presence secrets; do
    if jq -e --arg t "$t" '.tools.deny | index($t)' "$cfg" >/dev/null; then
        ok "tools.deny has $t"
    else
        bad "tools.deny has $t" "deny=$(jq -c '.tools.deny' "$cfg")"
    fi
done

echo "== the scheduler tool is offered, with schemas llama.cpp can compile =="
# The automations tool (alias cron) was denied because its schema failed every
# request against llama-server. The llamacpp profile is what makes it safe to
# offer; one without the other either breaks every owner turn or leaves the
# agent without reminders.
got=$(jq -r '.models.providers.llamacpp.models[0].compat.toolSchemaProfile // "unset"' "$cfg")
if [[ "$got" == "llamacpp" ]]; then
    ok "the model declares the llamacpp tool schema profile"
else
    bad "the model declares the llamacpp tool schema profile" "toolSchemaProfile=$got"
fi
for t in cron automations; do
    if jq -e --arg t "$t" '.tools.deny | index($t)' "$cfg" >/dev/null; then
        bad "tools.deny leaves $t out" "deny=$(jq -c '.tools.deny' "$cfg")"
    else
        ok "tools.deny leaves $t out"
    fi
done
# A box patched before this change carries the old deny. It has to go, or the
# upgrade changes nothing there.
cfgcron="$TMP_ROOT/cron-denied.json"
write_fixture "$cfgcron"
jq '.tools.deny = ["cron", "canvas"]' "$cfgcron" > "$cfgcron.tmp" && mv "$cfgcron.tmp" "$cfgcron"
patch_openclaw_config "$cfgcron" "$GLIMMER" 131072 >/dev/null 2>&1
if jq -e '(.tools.deny | index("cron")) == null and (.tools.deny | index("canvas")) != null' "$cfgcron" >/dev/null; then
    ok "an old cron deny is removed on upgrade; other denies stay"
else
    bad "an old cron deny is removed on upgrade" "deny=$(jq -c '.tools.deny' "$cfgcron")"
fi

echo "== isolated heartbeats stay cheap and on-box =="
# lightContext skips AGENTS.md/SOUL.md/MEMORY.md on the hourly turn. Continuity
# is the monitor scratch, which the runner appends either way. Combined with isolatedSession
# that is the context cut; do not turn lightContext off without measuring.
got=$(jq -r '.agents.defaults.heartbeat.lightContext' "$cfg")
if [[ "$got" == "true" ]]; then
    ok "heartbeat lightContext is on"
else
    bad "heartbeat lightContext is on" "got $got"
fi

prompt_file="$TEST_DIR/../../config/openclaw-workspace/heartbeat.prompt"
expected_prompt=$(cat "$prompt_file")
got=$(jq -r '.agents.defaults.heartbeat.prompt' "$cfg")
if [[ "$got" == "$expected_prompt" ]]; then
    ok "heartbeat prompt matches config/openclaw-workspace/heartbeat.prompt"
else
    bad "heartbeat prompt matches the template" \
        "got $(printf '%s' "$got" | head -c 80)…"
fi

got=$(jq -r '.memory.search.provider' "$cfg")
if [[ "$got" == "none" ]]; then
    ok "memory.search.provider is none (FTS-only; not Whisper, not OpenAI)"
else
    bad "memory.search.provider is none" "got $got"
fi

got=$(jq -r '.memory.search.enabled' "$cfg")
if [[ "$got" == "true" ]]; then
    ok "memory.search stays enabled"
else
    bad "memory.search stays enabled" "got $got"
fi

got=$(jq -r '.plugins.entries["memory-core"].config.dreaming.enabled' "$cfg")
if [[ "$got" == "false" ]]; then
    ok "memory-core dreaming is off"
else
    bad "memory-core dreaming is off" "got $got"
fi

got=$(jq -r '.agents.defaults.compaction.memoryFlush.enabled' "$cfg")
if [[ "$got" == "false" ]]; then
    ok "pre-compaction memoryFlush is off"
else
    bad "pre-compaction memoryFlush is off" "got $got"
fi

echo "== seed template agrees with the patch on memory keys =="
# Same drift this file exists to stop: seed shipped one compaction mode,
# patch asserted another, boxes disagreed. Pin the new memory keys the
# same way.
seed="$TEST_DIR/../../config/openclaw.json"
for key in \
    '.agents.defaults.heartbeat.lightContext' \
    '.agents.defaults.heartbeat.isolatedSession' \
    '.memory.search.provider' \
    '.agents.defaults.compaction.memoryFlush.enabled' \
    '.plugins.entries["memory-core"].config.dreaming.enabled'
do
    from_seed=$(jq -r "$key" "$seed")
    from_patch=$(jq -r "$key" "$cfg")
    if [[ "$from_seed" == "$from_patch" && "$from_seed" != "null" ]]; then
        ok "seed and patch agree on $key ($from_seed)"
    else
        bad "seed and patch agree on $key" "seed=$from_seed patched=$from_patch"
    fi
done

echo "== the headroom follows the context window =="
cfg81920="$(run_patch 81920 "$QWEN27")"
got=$(jq -r '.agents.defaults.compaction.maxActiveTranscriptBytes' "$cfg81920")
if [[ "$got" == "33715" ]]; then
    ok "an 81920 window compacts at 33715 transcript bytes"
else
    bad "an 81920 window compacts at 33715 transcript bytes" "got $got"
fi

got=$(jq -r '.models.providers.llamacpp.models[0].contextWindow' "$cfg81920")
if [[ "$got" == "81920" ]]; then
    ok "contextWindow tracks the ctx_size it was handed"
else
    bad "contextWindow tracks the ctx_size it was handed" "got $got"
fi

echo "== an empty ctx_size still lands on a coherent pair =="
cfgdefault="$(run_patch "" "$GLIMMER")"
win=$(jq -r '.models.providers.llamacpp.models[0].contextWindow' "$cfgdefault")
budget=$(jq -r '.agents.defaults.compaction.maxActiveTranscriptBytes' "$cfgdefault")
if [[ "$win" == "131072" && "$budget" == "191001" ]]; then
    ok "empty ctx_size falls back to 131072 with the matching size trigger"
else
    bad "empty ctx_size falls back to 131072 with the matching size trigger" \
        "contextWindow=$win maxActiveTranscriptBytes=$budget"
fi

echo "== idempotency =="
# The dashboard re-patches on every update. A second pass that changes the
# file would restart the gateway each time (refresh_openclaw diffs the file).
cfg2="$TMP_ROOT/idem.json"
write_fixture "$cfg2"
patch_openclaw_config "$cfg2" "$GLIMMER" 131072 >/dev/null 2>&1
cp "$cfg2" "$TMP_ROOT/idem.first"
patch_openclaw_config "$cfg2" "$GLIMMER" 131072 >/dev/null 2>&1
if cmp -s "$TMP_ROOT/idem.first" "$cfg2"; then
    ok "a second patch pass is byte-identical"
else
    bad "a second patch pass is byte-identical" "$(diff "$TMP_ROOT/idem.first" "$cfg2" | head -5)"
fi

echo "== an operator's own compaction tuning survives =="
# We assert three keys; anything else the owner set by hand must be left alone.
cfg3="$TMP_ROOT/operator.json"
write_fixture "$cfg3"
jq '.agents.defaults.compaction = {"keepRecentTokens": 12000, "timeoutSeconds": 300}' \
    "$cfg3" > "$cfg3.tmp" && mv "$cfg3.tmp" "$cfg3"
patch_openclaw_config "$cfg3" "$GLIMMER" 131072 >/dev/null 2>&1
keep=$(jq -r '.agents.defaults.compaction.keepRecentTokens' "$cfg3")
tmo=$(jq -r '.agents.defaults.compaction.timeoutSeconds' "$cfg3")
if [[ "$keep" == "12000" && "$tmo" == "1200" ]]; then
    ok "unrelated compaction keys are preserved, ours are re-asserted"
else
    bad "unrelated compaction keys are preserved, ours are re-asserted" \
        "keepRecentTokens=$keep timeoutSeconds=$tmo"
fi

echo "== resolve_llama_ctx_size is safe when llama-server is not installed =="
# It runs under `set -e` inside a command substitution on the refresh path;
# a non-zero return there would abort the whole openclaw refresh.
if out=$( set -euo pipefail; resolve_llama_ctx_size ); then
    if [[ -z "$out" || "$out" =~ ^[0-9]+$ ]]; then
        ok "returns 0 and echoes either nothing or a bare integer"
    else
        bad "returns 0 and echoes either nothing or a bare integer" "got '$out'"
    fi
else
    bad "returns 0 and echoes either nothing or a bare integer" "non-zero exit under set -e"
fi

echo "== web_search follows the SearXNG plugin =="
cfgs="$(run_patch 131072 "$GLIMMER")"
if [[ "$(jq -r '.tools.web.search.provider // "unset"' "$cfgs")" == "unset" ]]; then
    ok "no plugin leaves the provider unset"
else
    bad "no plugin leaves the provider unset" "$(jq -c '.tools.web' "$cfgs")"
fi
searxng_plugin_version() { echo 2026.7.35; }
write_fixture "$TMP_ROOT/openclaw.json"
jq '.plugins.entries.searxng.enabled = true' "$TMP_ROOT/openclaw.json" > "$TMP_ROOT/sx.json"
patch_openclaw_config "$TMP_ROOT/sx.json" "$GLIMMER" 131072 >/dev/null 2>&1
got=$(jq -c '[.tools.web.search.provider, .plugins.entries.searxng.config.webSearch.baseUrl, .plugins.entries.searxng.enabled]' "$TMP_ROOT/sx.json")
if [[ "$got" == '["searxng","http://127.0.0.1:8888",true]' ]]; then
    ok "installed plugin points web_search at the loopback SearXNG and keeps it enabled"
else
    bad "installed plugin points web_search at the loopback SearXNG and keeps it enabled" "got $got"
fi
searxng_plugin_version() { return 0; }

echo "== vision input follows the projector =="
saved_tag="$HB_PLATFORM_TAG"
saved_driver="${HB_GPU_DRIVER:-}"
HB_PLATFORM_TAG="x86_64-sycl"
HB_GPU_DRIVER="xe"
cfgv="$(run_patch 131072 Muse-Glimmer-30B-UD-Q5_K_M)"
got=$(jq -c '.models.providers.llamacpp.models[0].input' "$cfgv")
if [[ "$got" == '["text","image"]' ]]; then
    ok "Q5_K_M on Arc advertises image input"
else
    bad "Q5_K_M on Arc advertises image input" "got $got"
fi
cfgx="$(run_patch 131072 Muse-Glimmer-30B-UD-Q5_K_XL)"
got=$(jq -c '.models.providers.llamacpp.models[0].input' "$cfgx")
if [[ "$got" == '["text"]' ]]; then
    ok "Q5_K_XL stays text-only"
else
    bad "Q5_K_XL stays text-only" "got $got"
fi
HB_PLATFORM_TAG="x86_64-vulkan"
unset HB_GPU_DRIVER
cfgq="$(run_patch 131072 "$GLIMMER")"
got=$(jq -c '.models.providers.llamacpp.models[0].input' "$cfgq")
if [[ "$got" == '["text"]' ]]; then
    ok "Q4 on Vulkan stays text-only"
else
    bad "Q4 on Vulkan stays text-only" "got $got"
fi
HB_PLATFORM_TAG="$saved_tag"
if [[ -n "$saved_driver" ]]; then
    HB_GPU_DRIVER="$saved_driver"
fi

echo "== a 2026.7 config comes out in the 2026.8 shape =="
# What .69 and .58 carried before the bump: the retired floor, token-only
# dashboard auth, and per-capability media models, plus an image model the
# owner added that must survive the reshape.
cfg7="$TMP_ROOT/openclaw-2026.7.json"
cat > "$cfg7" <<'JSON'
{
  "meta": { "lastTouchedAt": "2026-09-30T11:59:02.091Z", "lastTouchedVersion": "2026.7.35" },
  "models": { "providers": { "llamacpp": { "models": [ { "id": "stale", "contextTokens": 116072 } ] } } },
  "agents": { "defaults": {
    "compaction": { "mode": "default", "reserveTokensFloor": 35000 },
    "models": { "llamacpp/stale-model": {} },
    "memorySearch": { "enabled": true, "provider": "none" }
  } },
  "gateway": {
    "mode": "local",
    "controlUi": { "basePath": "/openclaw", "allowInsecureAuth": true },
    "auth": { "token": "0123456789abcdef0123456789abcdef" }
  },
  "tools": { "media": {
    "audio": { "enabled": true, "scope": { "default": "allow" },
               "models": [ { "baseUrl": "http://127.0.0.1:8002/v1", "timeoutSeconds": 30 } ] },
    "models": [ { "capabilities": ["image"], "provider": "openai", "model": "gpt-image" } ]
  } }
}
JSON
patch_openclaw_config "$cfg7" "$GLIMMER" 131072 >/dev/null 2>&1
retired=$(jq -c '[.agents.defaults.compaction.reserveTokensFloor,
                  .gateway.controlUi.allowInsecureAuth, .gateway.auth.token,
                  .tools.media.audio.models, .meta.lastTouchedAt,
                  .models.providers.llamacpp.models[0].contextTokens,
                  .agents.defaults.memorySearch, .agents.defaults.models]
                 | map(select(. != null))' "$cfg7")
if [[ "$retired" == "[]" ]]; then
    ok "every key 2026.8 retired is gone"
else
    bad "every key 2026.8 retired is gone" "left: $retired"
fi
got=$(jq -c '[.meta.lastTouchedVersion, .agents.defaults.modelPolicy.allow, .memory.search]' "$cfg7")
if [[ "$got" == '["2026.7.35",["llamacpp/'"$GLIMMER"'"],{"enabled":true,"provider":"none"}]' ]]; then
    ok "their replacements are written, and the rest of meta is left alone"
else
    bad "their replacements are written, and the rest of meta is left alone" "got $got"
fi
want_pw=$(printf '%s:openclaw-gateway' "$MASTER_PASSWORD" | sha256sum 2>/dev/null | cut -c1-32)
[[ -n "$want_pw" ]] || want_pw=$(printf '%s:openclaw-gateway' "$MASTER_PASSWORD" | shasum -a 256 | cut -c1-32)
got=$(jq -c '[.gateway.auth.mode, .gateway.auth.password == $pw,
              .gateway.auth.trustedProxy.allowLoopback, .gateway.trustedProxies]' \
      --arg pw "$want_pw" "$cfg7")
if [[ "$got" == '["trusted-proxy",true,true,["127.0.0.1","::1"]]' ]]; then
    ok "the gateway trusts the loopback manager, and the CLI has its password"
else
    bad "the gateway trusts the loopback manager, and the CLI has its password" "got $got"
fi
# app.py names the identity; the gateway admits only what this config lists.
header=$(sed -n 's/^_OPENCLAW_IDENTITY_HEADER = "\(.*\)"$/\1/p' "$TEST_DIR/../../src/app.py")
identity=$(sed -n 's/^_OPENCLAW_IDENTITY = "\(.*\)"$/\1/p' "$TEST_DIR/../../src/app.py")
got=$(jq -c --arg h "$header" --arg u "$identity" '[
        .gateway.auth.trustedProxy.userHeader == $h,
        .gateway.auth.trustedProxy.allowUsers == [$u],
        (.gateway.auth.identityScopes[$u] | index("operator.admin") != null)]' "$cfg7")
if [[ -n "$header" && -n "$identity" && "$got" == '[true,true,true]' ]]; then
    ok "the proxy sends the header and identity the gateway admits, with admin"
else
    bad "the proxy sends the header and identity the gateway admits, with admin" \
        "app.py header=$header identity=$identity, config checks $got"
fi
got=$(jq -c '[.tools.media.models[] | .capabilities[0]] | sort' "$cfg7")
audio=$(jq -c '.tools.media.models[] | select(.capabilities == ["audio"]) | [.provider, .model, .baseUrl]' "$cfg7")
if [[ "$got" == '["audio","image"]' && "$audio" == '["openai","whisper-1","http://127.0.0.1:8002/v1"]' ]]; then
    ok "whisper moves to the capability-tagged list and the image model stays"
else
    bad "whisper moves to the capability-tagged list and the image model stays" \
        "capabilities $got, audio entry $audio"
fi
got=$(jq -c '[.models.providers.openai.baseUrl, .models.providers.openai.request.allowPrivateNetwork]' "$cfg7")
if [[ "$got" == '["http://127.0.0.1:8002/v1",true]' ]]; then
    ok "the loopback Whisper provider is let past the private-network guard"
else
    bad "the loopback Whisper provider is let past the private-network guard" "got $got"
fi
before=$(jq -S . "$cfg7")
patch_openclaw_config "$cfg7" "$GLIMMER" 131072 >/dev/null 2>&1
if [[ "$(jq -S . "$cfg7")" == "$before" ]]; then
    ok "patching the migrated config again changes nothing"
else
    bad "patching the migrated config again changes nothing" \
        "$(diff <(echo "$before") <(jq -S . "$cfg7") | head -5)"
fi

echo "== elevated exec: the paired Telegram chats, and nobody else =="
# OpenClaw 2026.9 refuses elevated exec unless the sender is listed in
# tools.elevated.allowFrom.telegram ("Failing gates: allowFrom"), so
# {"enabled": true} alone left the owner without sudo from Telegram. "*" would
# work but the security audit rates it critical. Pairings live in the 2026.8+
# SQLite store; this is its real schema.
mkdir -p "$TMP_ROOT/paired/state"
cfg8="$TMP_ROOT/paired/openclaw.json"
write_fixture "$cfg8"
jq '.tools.elevated = {"enabled": true, "allowFrom": {"telegram": ["*"]}}' "$cfg8" > "$cfg8.tmp" && mv "$cfg8.tmp" "$cfg8"
python3 - "$TMP_ROOT/paired/state/openclaw.sqlite" <<'PY'
import sqlite3, sys
con = sqlite3.connect(sys.argv[1])
con.execute("""CREATE TABLE channel_pairing_allow_entries (
    channel_key TEXT NOT NULL, account_id TEXT NOT NULL, entry TEXT NOT NULL,
    sort_order INTEGER NOT NULL, updated_at INTEGER NOT NULL,
    PRIMARY KEY (channel_key, account_id, entry)) STRICT""")
con.executemany("INSERT INTO channel_pairing_allow_entries VALUES (?, ?, ?, ?, 0)",
                [("telegram", "default", "8842631355", 0), ("whatsapp", "default", "3333", 0)])
con.commit()
PY
patch_openclaw_config "$cfg8" "$GLIMMER" 131072 >/dev/null 2>&1
got=$(jq -c '.tools.elevated' "$cfg8")
if [[ "$got" == '{"enabled":true,"allowFrom":{"telegram":["8842631355"]}}' ]]; then
    ok "the paired chat may use elevated exec, and a hand-set \"*\" is replaced"
else
    bad "the paired chat may use elevated exec, and a hand-set \"*\" is replaced" "got $got"
fi
got=$(jq -c '.tools.elevated' "$(run_patch 131072 "$GLIMMER")")
if [[ "$got" == '{"enabled":true}' ]]; then
    ok "before anyone pairs there is no allowFrom, not an empty one"
else
    bad "before anyone pairs there is no allowFrom, not an empty one" "got $got"
fi

printf '\n%d passed, %d failed\n' "$pass" "$fail"
[[ "$fail" -eq 0 ]]
