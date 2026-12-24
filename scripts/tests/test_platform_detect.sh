#!/usr/bin/env bash
#
# Unit tests for detect_platform() in common.sh — the single probe that decides
# which llama.cpp binary, model profile, telemetry reader and host hardening a
# box gets. It reads sysfs through $HB_SYSFS_ROOT and resolves `lspci`/`uname`
# from $PATH, so every case here runs against a fixture tree with no GPU, no
# root and no network.
#
#   bash scripts/tests/test_platform_detect.sh
#
# Exit status: 0 if every case passes, 1 otherwise.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMMON="$SCRIPT_DIR/../common.sh"

pass=0
fail=0
ok()  { printf '  ok    %s\n' "$1"; pass=$((pass + 1)); }
bad() { printf '  FAIL  %s\n' "$1"; fail=$((fail + 1)); }

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# --- Fixture builders ---------------------------------------------------------

# fixture <name> [driver...] -> echoes a sysfs root. Each driver builds the
# render-node symlink real sysfs exposes, numbered from renderD128 upward:
# renderD128/device/driver -> bus/pci/drivers/<name>. Multiple drivers model a
# hybrid box, where node order is not the same as card preference.
fixture() {
    local name="$1"; shift
    local root="$TMP/$name" node=128 driver
    mkdir -p "$root/sys/class/drm"
    for driver in "$@"; do
        mkdir -p "$root/sys/bus/pci/drivers/$driver"
        mkdir -p "$root/sys/class/drm/renderD${node}/device"
        ln -sf "../../../bus/pci/drivers/$driver" "$root/sys/class/drm/renderD${node}/device/driver"
        node=$((node + 1))
    done
    echo "$root"
}

# stub_path <arch> [lspci-output] -> echoes a self-contained PATH dir.
#
# This dir becomes the *entire* PATH, so it has to carry every external
# detect_platform needs. That is the point: omitting the lspci-output argument
# has to mean lspci is genuinely unreachable. An earlier version left /usr/bin
# on the PATH and the real lspci leaked in — which passed on a macOS dev box
# (no lspci exists there) and failed on the Linux target with a GPU in it.
stub_path() {
    local arch="$1" lspci_out="${2-__ABSENT__}"
    local dir="$TMP/bin-$arch-${RANDOM}"
    mkdir -p "$dir"

    # Everything sourcing common.sh and running detect_platform shells out to.
    local tool src
    for tool in basename readlink mkdir cat id dirname grep sed tr; do
        src="$(command -v "$tool" 2>/dev/null)" && ln -sf "$src" "$dir/$tool"
    done

    cat > "$dir/uname" <<EOF
#!/bin/sh
[ "\$1" = "-m" ] && echo "$arch" && exit 0
exec $(command -v uname) "\$@"
EOF
    chmod +x "$dir/uname"

    if [[ "$lspci_out" != "__ABSENT__" ]]; then
        printf '#!/bin/sh\ncat <<"XEOF"\n%s\nXEOF\n' "$lspci_out" > "$dir/lspci"
        chmod +x "$dir/lspci"
    fi
    echo "$dir"
}

# probe <sysfs-root> <stub-bin-dir> -> echoes "arch driver backend memory tag has_gpu"
# Runs in a subshell so each case starts from a clean environment. PATH becomes
# *only* the stub dir, so a case asserting "no lspci" really has none — see the
# note in stub_path about why a prefix is not enough.
probe() {
    local root="$1" bindir="$2"
    (
        export HB_SYSFS_ROOT="$root"
        export PATH="$bindir"
        # shellcheck source=../common.sh disable=SC1091
        source "$COMMON" >/dev/null 2>&1
        echo "$HB_ARCH $HB_GPU_DRIVER $HB_GPU_BACKEND $HB_GPU_MEMORY $HB_PLATFORM_TAG $HAS_GPU"
    )
}

# case <label> <expected> <sysfs-root> <stub-bin-dir>
case_is() {
    local label="$1" want="$2" got
    got="$(probe "$3" "$4")"
    if [[ "$got" == "$want" ]]; then ok "$label"; else bad "$label
          want: $want
          got:  $got"; fi
}

# --- Cases --------------------------------------------------------------------

echo "== render-node driver detection =="

# The production box today. This is the regression that matters most: the record
# must keep resolving exactly as it did before the platform record existed.
case_is "x86_64 + amdgpu -> vulkan/discrete" \
    "x86_64 amdgpu vulkan discrete x86_64-vulkan true" \
    "$(fixture amd amdgpu)" "$(stub_path x86_64)"

# DGX Spark class. Unified memory is what suppresses the VRAM watermark check.
case_is "aarch64 + nvidia -> cuda/unified" \
    "aarch64 nvidia cuda unified aarch64-cuda true" \
    "$(fixture nv nvidia)" "$(stub_path aarch64)"

case_is "x86_64 + nvidia -> cuda/discrete" \
    "x86_64 nvidia cuda discrete x86_64-cuda true" \
    "$(fixture nvx nvidia)" "$(stub_path x86_64)"

case_is "x86_64 + i915 -> vulkan/unified (iGPU shares system RAM)" \
    "x86_64 i915 vulkan unified x86_64-vulkan true" \
    "$(fixture intel i915)" "$(stub_path x86_64)"

# Arc Pro B60: xe plus a prefetchable BAR over 4 GiB is discrete VRAM.
# No resource file stays unified, matching the iGPU answer.
xe_small="$(fixture xe_small xe)"
printf '0x00000000c0000000 0x00000000cfffffff 0x000000000014220c\n' \
    > "$xe_small/sys/class/drm/renderD128/device/resource"
case_is "x86_64 + xe with a 256 MB BAR -> vulkan/unified" \
    "x86_64 xe vulkan unified x86_64-vulkan true" \
    "$xe_small" "$(stub_path x86_64)"

xe_big="$(fixture xe_big xe)"
# 32 GiB window: start 0x100000000 (4 GiB), end 0x8ffffffff.
printf '0x0000000100000000 0x00000008ffffffff 0x000000000014220c\n' \
    > "$xe_big/sys/class/drm/renderD128/device/resource"
case_is "x86_64 + xe with a 32 GiB BAR -> sycl/discrete" \
    "x86_64 xe sycl discrete x86_64-sycl true" \
    "$xe_big" "$(stub_path x86_64)"

case_is "x86_64 + xe with no resource file -> vulkan/unified" \
    "x86_64 xe vulkan unified x86_64-vulkan true" \
    "$(fixture xe_none xe)" "$(stub_path x86_64)"

echo "== hybrid boxes (node order != card preference) =="

# The iGPU takes renderD128 and would win a naive first-match scan. It is not
# the card to size the model for, nor the one whose backend we install.
case_is "i915 on renderD128 + amdgpu on renderD129 -> amdgpu" \
    "x86_64 amdgpu vulkan discrete x86_64-vulkan true" \
    "$(fixture hybrid_amd i915 amdgpu)" "$(stub_path x86_64)"

case_is "i915 on renderD128 + nvidia on renderD129 -> nvidia" \
    "x86_64 nvidia cuda discrete x86_64-cuda true" \
    "$(fixture hybrid_nv i915 nvidia)" "$(stub_path x86_64)"

echo "== no-GPU targets =="

# HomeCloud on an RPi5. v3d exposes a render node but cannot run inference, so
# it must not be mistaken for a compute GPU — this is the check that keeps the
# AI stack off the production RPi boxes.
case_is "aarch64 + v3d (RPi VideoCore) -> none" \
    "aarch64 none none none aarch64-none false" \
    "$(fixture rpi v3d)" "$(stub_path aarch64)"

case_is "no render node, no lspci -> none" \
    "x86_64 none none none x86_64-none false" \
    "$(fixture bare)" "$(stub_path x86_64)"

echo "== lspci fallback (driver present on the bus but not probed) =="

# The Navi 44 VCN ring-test bug takes amdgpu down and removes the render node.
# The modprobe workaround that fixes it is applied under HAS_GPU, so this path
# has to keep reporting amdgpu or the box cannot self-heal.
case_is "no render node + AMD on the bus -> amdgpu" \
    "x86_64 amdgpu vulkan discrete x86_64-vulkan true" \
    "$(fixture amd_unprobed)" \
    "$(stub_path x86_64 '01:00.0 VGA compatible controller: Advanced Micro Devices, Inc. [AMD/ATI] Navi 44 [Radeon RX 9060 XT]')"

case_is "no render node + NVIDIA on the bus -> nvidia" \
    "x86_64 nvidia cuda discrete x86_64-cuda true" \
    "$(fixture nv_unprobed)" \
    "$(stub_path x86_64 '01:00.0 VGA compatible controller: NVIDIA Corporation GB202 [GeForce RTX 5090]')"

# A display chip from any other vendor must not flip a board into the AI stack.
# The old bare VGA|3D|Display match would have said "GPU" here.
case_is "no render node + non-compute VGA -> none" \
    "aarch64 none none none aarch64-none false" \
    "$(fixture other_vga)" \
    "$(stub_path aarch64 '00:01.0 VGA compatible controller: Red Hat, Inc. Virtio GPU')"

echo "== emit_platform_json =="

emit_root="$(fixture emit amdgpu)"
emit_bin="$(stub_path x86_64)"
out="$(
    export HB_SYSFS_ROOT="$emit_root"
    export PATH="${emit_bin}"
    # shellcheck source=../common.sh disable=SC1091
    source "$COMMON" >/dev/null 2>&1
    emit_platform_json -
)"
want='{"arch":"x86_64","gpu_driver":"amdgpu","gpu_backend":"vulkan","gpu_memory":"discrete","platform_tag":"x86_64-vulkan","has_gpu":true}'
if [[ "$(echo "$out" | tr -d '\n')" == "$want" ]]; then
    ok "emits the record as JSON on stdout"
else
    bad "emit_platform_json -
          want: $want
          got:  $out"
fi

if command -v python3 >/dev/null 2>&1 && echo "$out" | python3 -c 'import json,sys; json.load(sys.stdin)' 2>/dev/null; then
    ok "record parses as JSON (app.py reads this)"
else
    bad "record is not valid JSON"
fi

echo "== model profile resolution =="

# Same jq expressions setup_llama_server uses, against the real config. The
# regression that matters: every committed model must resolve exactly as it did
# before profiles existed when read on the production platform tag.
MODELS="$SCRIPT_DIR/../../config/platform_models.json"
if ! command -v jq >/dev/null 2>&1; then
    bad "jq not available — cannot check profile resolution"
elif [[ ! -f "$MODELS" ]]; then
    bad "platform_models.json not found at $MODELS"
else
    resolve() {  # resolve <id> <tag> <field> [driver]
        local dtag="$2"
        [[ -n "${4:-}" ]] && dtag="$2-$4"
        jq -r --arg id "$1" --arg tag "$2" --arg dtag "$dtag" \
            ".models[] | select(.id == \$id) | (.profiles[\$dtag] // .profiles[\$tag] // {}).$3 // .$3 // \"\"" "$MODELS"
    }
    unprofiled() { jq -r --arg id "$1" ".models[] | select(.id == \$id) | .$2 // \"\"" "$MODELS"; }

    drift=0
    for id in $(jq -r '.models[].id' "$MODELS"); do
        for field in context_window extra_flags min_healthy_vram_mb; do
            if [[ "$(resolve "$id" x86_64-vulkan "$field")" != "$(unprofiled "$id" "$field")" ]]; then
                bad "x86_64-vulkan resolution drifted for ${id}.${field}"
                drift=1
            fi
        done
    done
    [[ "$drift" -eq 0 ]] && ok "all committed models resolve unchanged on x86_64-vulkan"

    # And the mechanism actually does something on a platform that declares one.
    ctx_x86="$(resolve Qwen3.6-35B-A3B-UD-Q5_K_XL x86_64-vulkan context_window)"
    ctx_arm="$(resolve Qwen3.6-35B-A3B-UD-Q5_K_XL aarch64-cuda context_window)"
    if [[ "$ctx_x86" == "81920" && "$ctx_arm" == "131072" ]]; then
        ok "aarch64-cuda profile overrides context_window (81920 -> 131072)"
    else
        bad "aarch64-cuda override: want 81920/131072, got ${ctx_x86}/${ctx_arm}"
    fi

    # The CPU-expert offload exists only because 16 GB cannot hold the model.
    if resolve Qwen3.6-35B-A3B-UD-Q5_K_XL aarch64-cuda extra_flags | grep -q '\-ot '; then
        bad "aarch64-cuda profile still carries the 16 GB -ot expert offload"
    else
        ok "aarch64-cuda profile drops the -ot expert offload"
    fi

    # A model with no profiles block must fall through to its own values.
    if [[ "$(resolve Qwen3.8-27B-UD-IQ4_XS aarch64-cuda context_window)" == "81920" ]]; then
        ok "model without a profile falls back to its top-level values"
    else
        bad "unprofiled model did not fall back on an unknown tag"
    fi

    # Q5 is the Arc window, and only on the SYCL tag. The shared Vulkan tag must
    # not pick it up, or the 9060 XT would grow a 131072 context it cannot hold.
    q5_amd="$(resolve Qwen3.8-27B-UD-Q5_K_XL x86_64-vulkan context_window amdgpu)"
    q5_xe="$(resolve Qwen3.8-27B-UD-Q5_K_XL x86_64-sycl context_window xe)"
    if [[ "$q5_amd" == "8192" && "$q5_xe" == "131072" ]]; then
        ok "Qwen3.8 Q5 context is 131072 on sycl/xe and 8192 on amdgpu"
    else
        bad "Qwen3.8 Q5 context: want amdgpu 8192 / sycl-xe 131072, got ${q5_amd}/${q5_xe}"
    fi

    q4_ctx="$(resolve Qwen3.8-27B-UD-Q4_K_XL x86_64-sycl context_window xe)"
    q4_flags="$(resolve Qwen3.8-27B-UD-Q4_K_XL x86_64-sycl extra_flags xe)"
    if [[ "$q4_ctx" == "131072" && "$q4_flags" == *"-b 4096 -ub 2048"* ]]; then
        ok "Qwen3.8 Q4 on sycl/xe is ctx 131072 with -b 4096 -ub 2048"
    else
        bad "Qwen3.8 Q4 sycl profile: want ctx 131072 and -b 4096 -ub 2048, got ctx ${q4_ctx} flags ${q4_flags}"
    fi

    q5m_ctx="$(resolve Qwen3.8-27B-UD-Q5_K_M x86_64-sycl context_window xe)"
    q5m_amd="$(resolve Qwen3.8-27B-UD-Q5_K_M x86_64-vulkan context_window amdgpu)"
    q5m_flags="$(resolve Qwen3.8-27B-UD-Q5_K_M x86_64-sycl extra_flags xe)"
    if [[ "$q5m_ctx" == "131072" && "$q5m_amd" == "8192" && "$q5m_flags" == *"-b 4096 -ub 2048"* && "$q5m_flags" == *"q8_0"* ]]; then
        ok "Qwen3.8 Q5_K_M is ctx 131072 q8_0 on sycl/xe and 8192 on amdgpu"
    else
        bad "Qwen3.8 Q5_K_M profile: want sycl 131072 q8_0 / amd 8192, got ctx ${q5m_ctx}/${q5m_amd} flags ${q5m_flags}"
    fi

    gl_ctx="$(resolve Muse-Glimmer-30B-UD-Q5_K_M x86_64-sycl context_window xe)"
    gl_amd="$(resolve Muse-Glimmer-30B-UD-Q5_K_M x86_64-vulkan context_window amdgpu)"
    gl_flags="$(resolve Muse-Glimmer-30B-UD-Q5_K_M x86_64-sycl extra_flags xe)"
    gl_mmproj="$(jq -r --arg id Muse-Glimmer-30B-UD-Q5_K_M '.models[] | select(.id == $id) | .profiles["x86_64-sycl-xe"].mmproj_filename // empty' "$MODELS")"
    gl_mmproj_top="$(jq -r --arg id Muse-Glimmer-30B-UD-Q5_K_M '.models[] | select(.id == $id) | .mmproj_filename // empty' "$MODELS")"
    if [[ "$gl_ctx" == "131072" && "$gl_amd" == "8192" && "$gl_flags" == *"-b 4096 -ub 2048"* && "$gl_flags" == *"--cache-type-k f16 --cache-type-v f16"* && "$gl_flags" == *"reasoning_strength"* && "$gl_mmproj" == "mmproj-Muse-Glimmer-30B-Q8_0.gguf" && -z "$gl_mmproj_top" ]]; then
        ok "Glimmer Q5_K_M is ctx 131072 with the Q8 projector on sycl/xe only"
    else
        bad "Glimmer Q5_K_M profile: want sycl 131072 + Q8 mmproj, amd 8192, got ctx ${gl_ctx}/${gl_amd} mmproj ${gl_mmproj:-none} top ${gl_mmproj_top:-none}"
    fi

    xl_ctx="$(resolve Muse-Glimmer-30B-UD-Q5_K_XL x86_64-sycl context_window xe)"
    xl_amd="$(resolve Muse-Glimmer-30B-UD-Q5_K_XL x86_64-vulkan context_window amdgpu)"
    xl_flags="$(resolve Muse-Glimmer-30B-UD-Q5_K_XL x86_64-sycl extra_flags xe)"
    if [[ "$xl_ctx" == "131072" && "$xl_amd" == "8192" && "$xl_flags" == *"-b 4096 -ub 2048"* && "$xl_flags" == *"q8_0"* && "$xl_flags" == *"reasoning_strength"* ]]; then
        ok "Glimmer Q5_K_XL is ctx 131072 q8_0 on sycl/xe and 8192 on amdgpu"
    else
        bad "Glimmer Q5_K_XL profile: want sycl 131072 q8_0 / amd 8192, got ctx ${xl_ctx}/${xl_amd} flags ${xl_flags}"
    fi

    cat_default="$(jq -r '.default' "$MODELS")"
    arc_default="$(jq -r '.platform_defaults["x86_64-sycl-xe"]' "$MODELS")"
    if [[ "$cat_default" == "Muse-Glimmer-1.5-30B-UD-Q5_K_M" && "$arc_default" == "$cat_default" ]]; then
        ok "Glimmer 1.5 Q5 is the HomeBrain and Arc default"
    else
        bad "defaults: want Glimmer 1.5 Q5 for the catalog and Arc, got ${cat_default} / ${arc_default}"
    fi

    # The 16 GB AMD card: the projector stays off the card (it takes 1,877 MiB
    # where 611 are free), and Arc's f16 KV and 196K window must not leak in.
    amd_default="$(jq -r '.platform_defaults["x86_64-vulkan-amdgpu"]' "$MODELS")"
    amd_ctx="$(resolve Muse-Glimmer-1.5-30B-UD-Q4_K_XL x86_64-vulkan context_window amdgpu)"
    amd_flags="$(resolve Muse-Glimmer-1.5-30B-UD-Q4_K_XL x86_64-vulkan extra_flags amdgpu)"
    if [[ "$amd_default" == "Muse-Glimmer-1.5-30B-UD-Q4_K_XL" && "$amd_ctx" == "131072" && "$amd_flags" == *"--no-mmproj-offload"* && "$amd_flags" == *"--cache-type-k q8_0 --cache-type-v q8_0"* && "$amd_flags" == *"-ub 512 "* ]]; then
        ok "Glimmer 1.5 Q4 is the AMD default: ctx 131072, q8_0, pictures on the CPU"
    else
        bad "AMD default: got ${amd_default} ctx ${amd_ctx} flags ${amd_flags}"
    fi

    # Glimmer 1.5's template writes today's date at token 39 unless current_date
    # is given. That voids every saved prompt each day, so profiles pass an empty
    # one; OpenClaw states the date in each turn anyway.
    for g15 in Muse-Glimmer-1.5-30B-UD-Q5_K_M Muse-Glimmer-1.5-30B-UD-Q4_K_XL; do
        g15_flags="$(resolve "$g15" x86_64-sycl extra_flags xe)"
        g15_kwargs="$(sed -n "s/.*--chat-template-kwargs '\([^']*\)'.*/\1/p" <<< "$g15_flags")"
        if [[ "$(jq -r '.current_date | if . == "" then "empty" else "set: \(.)" end' <<< "$g15_kwargs" 2>/dev/null)" == "empty" ]]; then
            ok "${g15} passes an empty current_date, so its prompts survive the date change"
        else
            bad "${g15}: --chat-template-kwargs must set current_date to \"\", got '${g15_kwargs}'"
        fi
        # Low, not high: in the agent evals on .69 (2026-12-21, one trial each)
        # low passed 13/17 tasks with a 38 s median reply, high 8/17 with 73 s,
        # and high was not more often right (16/17 against 17/17).
        if [[ "$(jq -r '.reasoning_effort' <<< "$g15_kwargs" 2>/dev/null)" == "low" ]]; then
            ok "${g15} runs at low reasoning effort"
        else
            bad "${g15}: want reasoning_effort low, got '${g15_kwargs}'"
        fi
    done

    q4_ctx="$(resolve Qwen4-35B-A3B-UD-Q4_K_M x86_64-sycl context_window xe)"
    q4_flags="$(resolve Qwen4-35B-A3B-UD-Q4_K_M x86_64-sycl extra_flags xe)"
    if [[ "$q4_ctx" == "196608" && "$q4_flags" == *"blk.(2[6-9]|3[0-9]).ffn_.*_exps=CPU"* && "$q4_flags" == *"--moe-cache-mib 3300"* && "$q4_flags" == *"--cache-ram 4096"* && "$q4_flags" == *"-ub 2048"* && "$q4_flags" != *"no-mmproj-offload"* ]]; then
        ok "Qwen4 on the Arc is ctx 196608 with the vision projector on the GPU and the expert cache"
    else
        bad "Qwen4 Arc profile: want 196608, experts 26-39 in host memory with a 3300 MiB expert cache, a 4096 MiB RAM prompt cache, -ub 2048, GPU projector; got ctx ${q4_ctx} flags ${q4_flags}"
    fi
fi

echo "== AI auto-install eligibility =="

# Same probe as detect_platform, then the predicate. AMD and a discrete Arc
# Pro install themselves; everything else stays on the dashboard button.
elig() {
    local root="$1" bindir="$2"
    (
        export HB_SYSFS_ROOT="$root"
        export PATH="$bindir"
        export LOG_DIR="$TMP/elig-log"
        export INSTALL_DIR="$TMP/elig-install"
        mkdir -p "$LOG_DIR" "$INSTALL_DIR"
        # shellcheck source=../common.sh disable=SC1091
        source "$COMMON" >/dev/null 2>&1
        if ai_auto_install_eligible; then echo yes; else echo no; fi
    )
}
elig_is() {
    local label="$1" want="$2" got
    got="$(elig "$3" "$4")"
    if [[ "$got" == "$want" ]]; then ok "$label"; else bad "$label
          want: $want
          got:  $got"; fi
}

elig_is "amdgpu auto-installs" yes \
    "$(fixture elig_amd amdgpu)" "$(stub_path x86_64)"
elig_is "discrete xe auto-installs" yes \
    "$xe_big" "$(stub_path x86_64)"
elig_is "unified xe does not auto-install" no \
    "$xe_small" "$(stub_path x86_64)"
elig_is "i915 does not auto-install" no \
    "$(fixture elig_i915 i915)" "$(stub_path x86_64)"
elig_is "nvidia does not auto-install" no \
    "$(fixture elig_nv nvidia)" "$(stub_path x86_64)"
elig_is "no gpu does not auto-install" no \
    "$(fixture elig_bare)" "$(stub_path x86_64)"

# HomeCloud. v3d/vc4 expose a render node and must not queue setup_ai, write
# the setup-state file, or invoke systemd-run. This is the production RPi path.
echo "== Raspberry Pi does not receive the AI stack =="

assert_pi_skips() {
    local label="$1" root="$2"
    local bindir called install
    bindir="$(stub_path aarch64)"
    called="$TMP/systemd-run-${label// /-}"
    install="$TMP/install-${label// /-}"
    mkdir -p "$install"
    cat > "$bindir/systemd-run" <<EOF
#!/bin/sh
echo called >> "$called"
exit 0
EOF
    chmod +x "$bindir/systemd-run"
    local got
    got="$(
        export HB_SYSFS_ROOT="$root"
        export PATH="$bindir"
        export LOG_DIR="$TMP/pi-log"
        export INSTALL_DIR="$install"
        mkdir -p "$LOG_DIR"
        # shellcheck source=../common.sh disable=SC1091
        source "$COMMON" >/dev/null 2>&1
        start_ai_auto_setup >/dev/null 2>&1
        printf '%s %s %s\n' "$HB_GPU_DRIVER" "$HAS_GPU" \
            "$(if [[ -f "$INSTALL_DIR/.ai_setup_state" ]]; then echo state; else echo clean; fi)"
    )"
    if [[ "$got" == "none false clean" && ! -f "$called" ]]; then
        ok "$label"
    else
        bad "$label
          want: driver none, has_gpu false, no state file, systemd-run not called
          got:  $got
          systemd-run: $(cat "$called" 2>/dev/null || echo not-called)"
    fi
}

assert_pi_skips "RPi v3d does not auto-install" "$(fixture rpi_v3d v3d)"
assert_pi_skips "RPi vc4 does not auto-install" "$(fixture rpi_vc4 vc4)"

echo "== AI setup state on system_status =="

# No binary, no openclaw on PATH. The state file is the only reason the
# dashboard would say anything other than not_installed.
status_opt="$TMP/status-opt"
status_log="$TMP/status-log"
mkdir -p "$status_opt" "$status_log"
printf '\n' > "$status_opt/.env"
status_bin="$(stub_path x86_64)"
printf '#!/bin/sh\nexit "${SETUP_UNIT_RC:-0}"\n' > "$status_bin/systemctl"
chmod +x "$status_bin/systemctl"
status_json() {
    # Absolute bash: the PATH assignment applies to this command, so a bare
    # `bash` would be looked up in the stub dir and miss.
    INSTALL_DIR="$status_opt" LOG_DIR="$status_log" PATH="$status_bin" \
        /bin/bash "$SCRIPT_DIR/../utilities.sh" system_status 2>"$status_log/err"
}
status_field() {
    python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"
}

printf 'running\n' > "$status_opt/.ai_setup_state"
running_json="$(status_json || true)"
if [[ "$(printf '%s' "$running_json" | status_field llama_server)" == "installing" \
   && "$(printf '%s' "$running_json" | status_field openclaw)" == "installing" ]]; then
    ok "running state file reports installing"
else
    bad "running state file: want installing/installing, got ${running_json:-<empty>}
          $(cat "$status_log/err" 2>/dev/null)"
fi

cut_json="$(export SETUP_UNIT_RC=3; status_json || true)"
if [[ "$(printf '%s' "$cut_json" | status_field llama_server)" == "failed" \
   && "$(printf '%s' "$cut_json" | status_field openclaw)" == "failed" ]]; then
    ok "a setup cut off by a reboot reports failed, so the button comes back"
else
    bad "setup cut off by a reboot: want failed/failed, got ${cut_json:-<empty>}"
fi

printf 'failed\n' > "$status_opt/.ai_setup_state"
failed_json="$(status_json || true)"
if [[ "$(printf '%s' "$failed_json" | status_field llama_server)" == "failed" \
   && "$(printf '%s' "$failed_json" | status_field openclaw)" == "failed" ]]; then
    ok "failed state file reports failed when nothing is installed"
else
    bad "failed state file: want failed/failed, got ${failed_json:-<empty>}
          $(cat "$status_log/err" 2>/dev/null)"
fi

printf '\n== sycl launcher ==\n'
export LOG_DIR="$TMP/log"
mkdir -p "$LOG_DIR"
# shellcheck source=../utilities.sh disable=SC1091
source "$SCRIPT_DIR/../utilities.sh"
HB_GPU_BACKEND=sycl
fake_bin="$TMP/llama-server"
: > "$fake_bin"
launcher="$(_write_sycl_launcher "$fake_bin")"
ocl_after_setvars=0
if [[ -x "$launcher" ]] && grep -q 'setvars.sh' "$launcher" && grep -qF "exec $(printf %q "$fake_bin")" "$launcher" && grep -q 'neo-26.35' "$launcher"; then
    setvars_line=$(grep -n 'setvars.sh' "$launcher" | head -1 | cut -d: -f1)
    ocl_line=$(grep -n 'OCL_ICD_FILENAMES=.*libigdrcl.so' "$launcher" | head -1 | cut -d: -f1)
    [[ -n "$setvars_line" && -n "$ocl_line" && "$ocl_line" -gt "$setvars_line" ]] && ocl_after_setvars=1
fi
if [[ "$ocl_after_setvars" -eq 1 ]]; then
    ok "sycl launcher sources setvars, points oneDNN at the Arc OpenCL driver, and execs the real binary"
else
    bad "sycl launcher missing setvars, OpenCL ICD, or exec: $(cat "$launcher" 2>/dev/null)"
fi
# Without these the first job after a few idle minutes crashed the GuC and
# wedged the B60 (docs/BENCHMARKS.md, 2026-09-30).
if grep -qx 'export UR_L0_USE_COPY_ENGINE=0' "$launcher" && grep -qx 'export UR_L0_V2_FORCE_DISABLE_COPY_OFFLOAD=1' "$launcher"; then
    ok "sycl launcher keeps Level Zero copies on the compute queue"
else
    bad "sycl launcher does not route copies to the compute queue: $(cat "$launcher" 2>/dev/null)"
fi

printf '\n== disk prompt cache ==\n'
# A build with patch 0034 carries the flag text in libllama-common; one without
# it must not get the flag, or llama-server refuses to start.
mkdir -p "$TMP/pc-new" "$TMP/pc-old"
printf 'x --cache-disk-max-size N y' > "$TMP/pc-new/libllama-common.so.1.1.1"
printf 'x --cache-ram N y' > "$TMP/pc-old/libllama-common.so.1.1.1"
pc_user="$(id -un)"
mode_of() { stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1"; }
pc_out="$(HOMEBRAIN_HOME="$TMP/pc-home" HOMEBRAIN_USER="$pc_user" _llama_prompt_cache_flags "$TMP/pc-new" "--jinja -fa on")"
pc_dir="$TMP/pc-home/ai-runtime/llama-prompt-cache"
if [[ "$pc_out" == "--jinja -fa on --cache-disk $pc_dir --cache-disk-max-size 16384" && -d "$pc_dir" && "$(mode_of "$pc_dir")" == 700 ]]; then
    ok "a build with --cache-disk gets the disk prompt cache in a private directory"
else
    bad "disk prompt cache on a build that has it: got '$pc_out', dir mode $(mode_of "$pc_dir" 2>/dev/null)"
fi
pc_out="$(HOMEBRAIN_HOME="$TMP/pc-home2" HOMEBRAIN_USER="$pc_user" _llama_prompt_cache_flags "$TMP/pc-old" "--jinja -fa on")"
if [[ "$pc_out" == "--jinja -fa on" && ! -e "$TMP/pc-home2" ]]; then
    ok "a build without --cache-disk keeps its flags as they are"
else
    bad "disk prompt cache on a build without it: got '$pc_out'"
fi
pc_out="$(HOMEBRAIN_HOME="$TMP/pc-home" HOMEBRAIN_USER="$pc_user" _llama_prompt_cache_flags "$TMP/pc-new" "--jinja --cache-disk /elsewhere")"
if [[ "$pc_out" == "--jinja --cache-disk /elsewhere" ]]; then
    ok "a profile that sets --cache-disk itself is left alone"
else
    bad "disk prompt cache with a profile --cache-disk: got '$pc_out'"
fi

echo
printf 'passed %d, failed %d\n' "$pass" "$fail"
[[ "$fail" -eq 0 ]]
