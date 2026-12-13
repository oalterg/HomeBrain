#!/usr/bin/env bash
# Exercise installation with a partial NEO prefix, without root or downloads.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/scripts" "$TMP/config" "$TMP/systemd"
SCRIPT_DIR="$TMP/scripts"
prefix="$TMP/neo"
mkdir -p "$prefix/usr/local/lib" "$prefix/usr/lib/x86_64-linux-gnu"
touch "$prefix/usr/local/lib/libigc.so.2" "$prefix/usr/lib/x86_64-linux-gnu/libze_intel_gpu.so.1"
jq --arg prefix "$prefix" '.llama_cpp.source_build["x86_64-sycl"] |= (.neo_prefix=$prefix | .oneapi.icpx="/bin/sh")' \
    "$ROOT/config/versions.json" > "$TMP/config/versions.json"
extract() {
    awk -v fn="$1" '$0 == fn "() {" {inside=1} inside {print} inside && $0 == "}" {exit}' \
        "$ROOT/scripts/utilities.sh" | sed "s|/etc/systemd/system|$TMP/systemd|g"
}
eval "$(extract _install_sycl_runtime)"
eval "$(extract refresh_whisper_runtime)"
eval "$(extract generate_whisper_services)"
HB_GPU_BACKEND=sycl
get_llama_bin_path() { echo "$TMP/llama-server"; }
log_info() { :; }
die() { echo "$*" >&2; exit 1; }
systemctl() {
    echo "$*" >> "$TMP/systemctl"
    return 0
}
curl() { echo "$*" >> "$TMP/downloads"; }
dpkg-deb() {
    case "$2" in
        *intel-opencl-icd_*)
            mkdir -p "$3/usr/lib/x86_64-linux-gnu/intel-opencl"
            touch "$3/usr/lib/x86_64-linux-gnu/intel-opencl/libigdrcl.so" ;;
    esac
}
_install_sycl_runtime
test -f "$prefix/usr/lib/x86_64-linux-gnu/intel-opencl/libigdrcl.so"
grep -q 'intel-opencl-icd_' "$TMP/downloads"
echo 'ok: existing Level Zero installation receives missing OpenCL runtime'
: > "$TMP/downloads"
_install_sycl_runtime
test ! -s "$TMP/downloads"
echo 'ok: complete runtime does not download again'

touch "$TMP/systemd/whisper-server.service"
: > "$TMP/systemctl"
refresh_whisper_runtime
grep -q 'GGML_DISABLE_VULKAN=1' "$TMP/systemd/whisper-server.service.d/10-cpu-only.conf"
grep -q '^restart whisper-server$' "$TMP/systemctl"
grep -q '^start whisper-proxy$' "$TMP/systemctl"
echo 'ok: existing Whisper installation isolates Vulkan and restores the proxy'
: > "$TMP/systemctl"
refresh_whisper_runtime
test ! -s "$TMP/systemctl"
echo 'ok: repeated refresh does not restart voice services'

HOMEBRAIN_HOME="$TMP/home"
HOMEBRAIN_USER=test
mkdir -p "$HOMEBRAIN_HOME/ai-runtime/whisper-proxy"
cp "$ROOT/scripts/whisper_proxy.py" "$SCRIPT_DIR/whisper_proxy.py"
chown() { :; }
generate_whisper_services /tmp/whisper-server /tmp/model.bin
grep -q 'GGML_DISABLE_VULKAN=1' "$TMP/systemd/whisper-server.service"
grep -q -- '--no-gpu' "$TMP/systemd/whisper-server.service"
echo 'ok: fresh Whisper service disables Vulkan discovery and GPU inference'

eval "$(extract whisper_gpu_wanted)"
eval "$(extract _whisper_gpu_dropin)"
eval "$(extract set_whisper_device)"
eval "$(extract apply_whisper_device)"
log_warn() { echo "$*" >&2; }
fail() { echo "FAIL: $*" >&2; exit 1; }
cp "$ROOT/config/platform_models.json" "$TMP/config/platform_models.json"
HB_PLATFORM_TAG=x86_64-sycl HB_GPU_DRIVER=xe
[[ "$(whisper_gpu_wanted Qwen4-35B-A3B-UD-Q4_K_M)" == true ]] || fail "Qwen4 on the Arc wants whisper on the GPU"
[[ "$(whisper_gpu_wanted Muse-Glimmer-30B-UD-Q5_K_XL)" == false ]] || fail "Glimmer keeps whisper on the CPU"
[[ "$(whisper_gpu_wanted no-such-model)" == false ]] || fail "an unknown model keeps whisper on the CPU"
[[ "$(whisper_gpu_wanted '')" == false ]] || fail "no model keeps whisper on the CPU"
HB_PLATFORM_TAG=x86_64-vulkan HB_GPU_DRIVER=amdgpu
[[ "$(whisper_gpu_wanted Qwen4-35B-A3B-UD-Q4_K_M)" == false ]] || fail "the Arc profile must not reach the RX 9060 XT"
echo 'ok: only a profile that measured the room puts whisper on the GPU'

HB_PLATFORM_TAG=x86_64-sycl HB_GPU_DRIVER=xe
dropin="$TMP/systemd/whisper-server.service.d/20-gpu.conf"
: > "$TMP/systemctl"
set_whisper_device gpu
grep -qx 'ExecStart=' "$dropin" || fail "the drop-in resets ExecStart"
grep -qx 'ExecStart=/tmp/whisper-server --model /tmp/model.bin --host 127.0.0.1 --port 8003 --inference-path /v1/audio/transcriptions' "$dropin" \
    || fail "the drop-in runs the unit's command without --no-gpu: $(grep '^ExecStart=.' "$dropin")"
grep -qx 'UnsetEnvironment=GGML_DISABLE_VULKAN' "$dropin" || fail "the drop-in turns Vulkan back on"
grep -qx 'Environment="ANV_QUEUE_OVERRIDE=b=0"' "$dropin" || fail "the drop-in hides the copy-engine queue"
if grep -q -- '--no-gpu' "$dropin"; then fail "the drop-in still says --no-gpu"; fi
grep -qx 'daemon-reload' "$TMP/systemctl" || fail "systemd reloads the placement"
grep -qx 'restart whisper-server' "$TMP/systemctl" || fail "whisper restarts on the GPU"
grep -qx 'start whisper-proxy' "$TMP/systemctl" || fail "the proxy comes back"
echo 'ok: the GPU drop-in drops --no-gpu, turns Vulkan back on and hides the copy queue'
: > "$TMP/systemctl"
set_whisper_device gpu
test ! -s "$TMP/systemctl" || fail "an unchanged placement restarts nothing"
set_whisper_device cpu
test ! -e "$dropin" || fail "the CPU placement removes the drop-in"
grep -qx 'restart whisper-server' "$TMP/systemctl" || fail "whisper restarts on the CPU"
: > "$TMP/systemctl"
set_whisper_device gpu --no-restart
test -e "$dropin" || fail "--no-restart still writes the placement"
if grep -q '^restart' "$TMP/systemctl"; then fail "--no-restart restarted whisper"; fi
echo 'ok: placements are idempotent, and --no-restart only writes'
AI_MODEL_FILENAME=Muse-Glimmer-30B-UD-Q5_K_XL.gguf apply_whisper_device
test ! -e "$dropin" || fail "a model without room moves whisper to the CPU"
AI_MODEL_FILENAME=Qwen4-35B-A3B-UD-Q4_K_M.gguf apply_whisper_device
test -e "$dropin" || fail "Qwen4 moves whisper to the GPU while llama is up"
set_whisper_device cpu
curl() { return 7; }
AI_MODEL_FILENAME=Qwen4-35B-A3B-UD-Q4_K_M.gguf apply_whisper_device
test ! -e "$dropin" || fail "whisper must not move to the GPU while llama is down"
echo 'ok: whisper follows the configured model, and goes to the GPU only while the language model is up'
set_whisper_device gpu --no-restart
sed -i.bak 's#/tmp/model.bin#/srv/models/other.bin#' "$TMP/systemd/whisper-server.service"
AI_MODEL_FILENAME=Qwen4-35B-A3B-UD-Q4_K_M.gguf apply_whisper_device --no-restart
grep -q -- '--model /srv/models/other.bin ' "$dropin" || fail "a regenerated unit refreshes the GPU drop-in even while llama is down"
echo 'ok: a regenerated unit never leaves a stale command in the GPU drop-in'

# systemd expands ${VAR} in Exec lines before the shell sees them, which
# blanked the VRAM gate's log messages. Shell braces must be written $${VAR}.
if grep -E '^Exec' "$ROOT/config/llama-server.service" | grep -qE '(^|[^$])\$\{'; then
    echo 'FAIL: llama-server.service has an unescaped ${VAR} in an Exec line' >&2
    exit 1
fi
echo 'ok: llama-server Exec lines escape shell braces from systemd'
