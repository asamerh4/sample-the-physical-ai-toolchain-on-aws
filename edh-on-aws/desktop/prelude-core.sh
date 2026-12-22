# shellcheck shell=bash
# PAI desktop prelude, core part. Every PAI SSM document carries it; it is part of every stage revision.
#
# SSM Agent runs each step as root with this file in front of the step's body. Rules that hold for all of it:
# no xtrace; no SSM parameter substitution (parameters arrive only as validated SSM_<Name> variables); root never
# runs downloaded code (downloads and builds run as the pai-installer account, root only installs packages, takes
# ownership and renames trees into place); no secret is ever handled; nothing here installs, upgrades or replaces
# a GPU driver or changes the kernel; temporary files of root live only under /var/lib/pai-desktop/tmp or next to
# the root-owned file they replace.
set -Eeuo pipefail
shopt -s inherit_errexit 2>/dev/null || true
umask 022
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C.UTF-8 LANG=C.UTF-8
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l NEEDRESTART_SUSPEND=1 PYTHONDONTWRITEBYTECODE=1
unset BASH_ENV ENV CDPATH PYTHONPATH PYTHONHOME LD_PRELOAD LD_LIBRARY_PATH 2>/dev/null || true

# Tests only: a scratch root, honoured only for a non-root caller with PAI_DESKTOP_TEST=1 and no SSM_ variable.
PAI_ROOT=''
if [[ ${PAI_DESKTOP_TEST:-} == 1 && $EUID -ne 0 && -n ${PAI_DESKTOP_ROOT:-} ]] && ! env | grep -q '^SSM_'; then
  PAI_ROOT=$PAI_DESKTOP_ROOT
fi
PAI_STATE=$PAI_ROOT/var/lib/pai-desktop PAI_RUNDIR=$PAI_ROOT/run/pai-desktop PAI_LOGS=$PAI_ROOT/var/log/pai-desktop
PAI_PUBLIC=$PAI_ROOT/var/lib/pai-desktop-public PAI_CACHE=$PAI_ROOT/var/cache/pai PAI_TMP=$PAI_STATE/tmp
export PAI_ROOT PAI_STATE PAI_RUNDIR PAI_LOGS PAI_PUBLIC
PAI_INSTALLER=pai-installer PAI_INSTALLER_HOME=/var/lib/pai-installer PAI_SMOKE_USER=pai-smoke
PAI_REASON='' PAI_RESULT='' PAI_RUN_ID='' PAI_COMMAND_ID='' PAI_OWNER='' PAI_ON='' PAI_MODE='' PAI_HB_PID='' PAI_LOGGER_PID=''
PAI_IID='' PAI_REGION='' PAI_DOMAIN='' PAI_IMDS_TOKEN='' PAI_PROXY_ENV=() PAI_SUMMARY=''

say() { printf '%s\n' "$*"; }
die() {
  # die [CODE] MESSAGE: stop the step; the reason reaches the summary, the run record and the CLI.
  local rc=1 msg
  if [[ ${1:-} =~ ^[0-9]+$ ]]; then rc=$1; shift; fi
  msg="$*"
  PAI_REASON=${msg:0:400}
  printf 'FATAL: %s\n' "$PAI_REASON"
  exit "$rc"
}
warn() { printf 'WARNING: %s\n' "$*"; pai_event warn 0 "$*"; }
retry() {
  # retry N COMMAND...: up to N attempts, 10, 20, 40 ... seconds apart.
  local n=$1 i=1 d=10
  shift
  until "$@"; do
    (( i >= n )) && return 1
    sleep "$d"; i=$((i + 1)); d=$((d * 2))
  done
}
pai_py() { python3 -I -c "$PAI_PY_SRC" "$@"; }
pai_event() {
  [[ -n $PAI_RUN_ID && -d $PAI_LOGS ]] || return 0
  pai_py event "$PAI_RUN_ID" "$PAI_DOC" "${PAI_STEP:-}" "${PAI_STAGE_REV:-}" "$1" "$2" "${3:-}" 2>/dev/null || true
}
pai_log_start() { :; }
pai_log_stop() { :; }

# ---------------------------------------------------------------------------- parameters and the target
pai_param() {
  # pai_param NAME VAR: VAR=$SSM_<NAME>, checked again against the document's own rule (exit 64).
  local var=SSM_$1 rule=PAI_P_$1
  [[ -n ${!rule:-} ]] || die 64 "parameter $1 is not declared by this document"
  declare -p "$var" >/dev/null 2>&1 \
    || die 64 "parameter $1 did not arrive as $var: SSM Agent 3.3.2746.0 or later is required"
  local v=${!var} r=${!rule}
  if [[ $r == '|'* ]]; then
    [[ $r == *"|$v|"* ]] || die 64 "parameter $1 has a value that is not allowed"
  else
    [[ $v =~ $r ]] || die 64 "parameter $1 does not match $r"
  fi
  printf -v "$2" '%s' "$v"
}
pai_params() {
  # Every declared parameter, and the site values of this step, against their rules (exit 64).
  local n v rule
  for n in $PAI_PARAMS; do pai_param "$n" v; done
  for n in ${!SITE_@}; do
    rule=PAI_S_${n#SITE_}
    [[ -n ${!rule:-} && ${!n} =~ ${!rule} ]] || die 64 "site value ${n#SITE_} is not valid; render the documents again"
  done
}
pai_run_init() {
  # PAI_RUN_ID from RunId; manual becomes manual-<12 hex of SSM's command id> (the same in every step).
  # PAI_COMMAND_ID, SSM's command id from the step's folder, binds the run's record and lease to this command.
  pai_param RunId PAI_RUN_ID
  PAI_COMMAND_ID=$(printf '%s\n%s\n' "$PWD" "$0" | grep -oE '[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}' | head -n1 || true)
  if [[ $PAI_RUN_ID == manual ]]; then
    [[ -n $PAI_COMMAND_ID ]] || die 64 "RunId manual needs SSM's command id; send an explicit RunId"
    local c=${PAI_COMMAND_ID//-/}
    PAI_RUN_ID=manual-${c:0:12}
  fi
  if [[ $PAI_PARAMS == *Mode* ]]; then pai_param Mode PAI_MODE; else PAI_MODE=install; fi
}
pai_imds() {
  # pai_imds PATH: instance metadata through IMDSv2 on the link-local address, never through a proxy.
  if [[ -n $PAI_ROOT ]]; then
    if [[ -d $PAI_ROOT/imds/$1 ]]; then ls -1 "$PAI_ROOT/imds/$1"; else cat "$PAI_ROOT/imds/$1"; fi
    return
  fi
  if [[ -z $PAI_IMDS_TOKEN ]]; then
    PAI_IMDS_TOKEN=$(curl --proto '=http' -sf --noproxy '*' --max-time 2 -X PUT \
      -H 'X-aws-ec2-metadata-token-ttl-seconds: 900' http://169.254.169.254/latest/api/token) || return 1
  fi
  curl --proto '=http' -sf --noproxy '*' --max-time 2 -H "X-aws-ec2-metadata-token: $PAI_IMDS_TOKEN" \
    "http://169.254.169.254/latest/$1"
}
pai_tag() { pai_imds "meta-data/tags/instance/$1" 2>/dev/null || true; }
pai_valid_user() { [[ $1 =~ ^[a-z0-9_][a-z0-9_.-]{0,31}$ ]]; }
pai_target() {
  # Exit 65 unless this machine is a target of this document. Reads only the OS files and instance metadata
  # (EDH's own tags, which users cannot change); writes nothing. Sets PAI_IID, PAI_REGION, PAI_ON, PAI_OWNER.
  [[ $EUID -eq 0 || -n $PAI_ROOT ]] || die 65 "PAI steps run as root through SSM Run Command"
  local id ver keys rule=$PAI_TARGET_RULE
  id=$(sed -n 's/^ID=//p' "$PAI_ROOT/etc/os-release" | tr -d '"')
  ver=$(sed -n 's/^VERSION_ID=//p' "$PAI_ROOT/etc/os-release" | tr -d '"')
  [[ $id == ubuntu && $ver == 24.04 && $(uname -m) == x86_64 ]] || die 65 "this machine is not Ubuntu 24.04 on x86_64"
  [[ -n $PAI_ROOT ]] || PAI_IMDS_TOKEN=$(curl --proto '=http' -sf --noproxy '*' --max-time 2 -X PUT \
    -H 'X-aws-ec2-metadata-token-ttl-seconds: 900' http://169.254.169.254/latest/api/token) \
    || die 65 "instance metadata (IMDSv2) does not answer"
  PAI_IID=$(pai_imds meta-data/instance-id || true)
  PAI_REGION=$(pai_imds meta-data/placement/region || true)
  PAI_DOMAIN=$(pai_imds meta-data/services/domain || echo amazonaws.com)
  [[ $PAI_IID =~ ^i-[0-9a-f]{8,17}$ && $PAI_REGION =~ ^[a-z]{2}(-[a-z]+)+-[0-9]{1,2}$ ]] \
    || die 65 "instance metadata gives no instance id or Region"
  keys=$(pai_imds meta-data/tags/instance) || die 65 "instance tags are not available in instance metadata"
  if [[ $(pai_tag pai:image-builder) == true ]] && ! grep -q '^edh:' <<<"$keys"; then PAI_ON=builder; else PAI_ON=desktop; fi
  if [[ $rule == desktop-or-builder && $PAI_DOC == setup ]]; then
    rule=desktop
    [[ $PAI_MODE == bake ]] && rule=builder
  elif [[ $rule == desktop-or-builder ]]; then
    rule=$PAI_ON
  elif [[ $rule == builder-or-bake-desktop ]]; then
    rule=bake-desktop
    [[ $PAI_ON == builder ]] && rule=builder
  fi
  if [[ $rule == builder ]]; then
    [[ $PAI_ON == builder ]] || die 65 "this document runs only on a PAI image builder (tag pai:image-builder=true, no EDH tags)"
    PAI_OWNER=''
    return 0
  fi
  [[ $PAI_ON == desktop && $(pai_tag edh:ClusterId) == "$SITE_CLUSTER_ID" && $(pai_tag edh:NodeType) == dcv_node ]] \
    || die 65 "this machine is not a desktop of EDH cluster $SITE_CLUSTER_ID"
  [[ -z $(pai_tag edh:pool_id) ]] || die 65 "this desktop is an unclaimed pool member; nothing was changed"
  PAI_OWNER=$(pai_tag edh:JobOwner)
  pai_valid_user "$PAI_OWNER" || die 65 "the desktop has no valid owner tag (edh:JobOwner)"
  if [[ $rule == bake-desktop && $(pai_tag edh:JobProject) != "$SITE_IMAGE_BAKE_PROJECT" ]]; then
    die 65 "image documents run only on desktops of EDH project $SITE_IMAGE_BAKE_PROJECT (the image-bake project)"
  fi
}
pai_release_floor() {
  # Old document versions stay callable in SSM, so the desktop refuses releases below the floor that the PAI
  # settings parameter names (read with the desktop's instance role), and below the highest release it already ran.
  local json='' i min hwm mode=${1:-}
  command -v aws >/dev/null || die 75 "the AWS CLI is missing, so the release floor cannot be read"
  for i in 1 2 3; do
    json=$(aws ssm get-parameter --region "$PAI_REGION" --name "$SITE_SETTINGS_PARAMETER" \
      --query Parameter.Value --output text 2>/dev/null) && break
    json=''
    (( i < 3 )) && sleep 5
  done
  [[ -n $json ]] || die 75 "cannot read the PAI desktop settings $SITE_SETTINGS_PARAMETER (SSM endpoint, or the desktop role's ssm:GetParameter); try again later"
  min=$(pai_py floor <<<"$json") || die 75 "the PAI desktop settings hold no release floor"
  (( PAI_RELEASE >= min )) || die 65 "this document version (release $PAI_RELEASE) is retired; the minimum is $min: send the default version"
  hwm=$(pai_py hwm-check "$PAI_RELEASE" "$mode") \
    || die 65 "release $PAI_RELEASE is older than release $hwm, which already ran here: send the default version"
}

# ---------------------------------------------------------------------------- state, proxies, accounts
pai_dirs() {
  install -d -m 0700 "$PAI_STATE" "$PAI_STATE/lib" "$PAI_TMP" "$PAI_STATE/runs" "$PAI_STATE/queue" \
    "$PAI_STATE/stages" "$PAI_STATE/addons" "$PAI_RUNDIR" "$PAI_LOGS" "$PAI_LOGS/runs"
  install -d -m 0755 "$PAI_PUBLIC" "$PAI_CACHE"
}
pai_proxy() {
  # Proxies that EDH documents in /etc/environment (SSM Agent does not load that file): parsed, never sourced.
  local k v
  [[ -z ${PAI_PROXY_DONE:-} ]] || return 0
  PAI_PROXY_DONE=1 PAI_PROXY_ENV=()
  while IFS='=' read -r k v; do
    [[ -n $v ]] || continue
    export "$k=$v"
    PAI_PROXY_ENV+=("$k=$v")
  done < <(pai_py env-get "$PAI_ROOT/etc/environment" http_proxy https_proxy no_proxy HTTP_PROXY HTTPS_PROXY NO_PROXY)
  if (( ${#PAI_PROXY_ENV[@]} )); then
    export no_proxy="${no_proxy:+$no_proxy,}169.254.169.254" NO_PROXY="${NO_PROXY:+$NO_PROXY,}169.254.169.254"
    PAI_PROXY_ENV+=("no_proxy=$no_proxy" "NO_PROXY=$NO_PROXY")
    say "Proxy from /etc/environment: $(pai_py redact "${https_proxy:-${HTTPS_PROXY:-${http_proxy:-${HTTP_PROXY:-}}}}")"
  fi
}
pai_as() {
  # pai_as [-l] USER HOME [NAME=VALUE ...] -- COMMAND...: as USER with a clean environment and no new privileges;
  # -l runs it in a transient systemd scope with low CPU and IO weight, so DCV and EDH's probes stay responsive.
  local low='' user home g e=()
  if [[ $1 == -l ]]; then low=1; shift; fi
  user=$1 home=$2
  shift 2
  while [[ $# -gt 0 && $1 != -- ]]; do e+=("$1"); shift; done
  shift
  g=$(id -g -- "$user") || die "unknown account $user"
  # It starts in / (SSM's working folder is root's), so every path it gets is absolute.
  local cmd=(setpriv --reuid="$user" --regid="$g" --init-groups --no-new-privs --inh-caps=-all -- env -i -C /
    PATH=/usr/local/bin:/usr/bin:/bin LC_ALL=C.UTF-8 LANG=C.UTF-8 HOME="$home" USER="$user" LOGNAME="$user"
    ${PAI_PROXY_ENV[@]+"${PAI_PROXY_ENV[@]}"} ${e[@]+"${e[@]}"} "$@")
  if [[ -n $low && -z $PAI_ROOT && -d /run/systemd/system ]]; then
    systemd-run --scope --quiet --collect -p CPUWeight=20 -p IOWeight=20 -p MemoryHigh=85% -- "${cmd[@]}"
  else
    "${cmd[@]}"
  fi
}
as_installer() { pai_as -l "$PAI_INSTALLER" "$PAI_INSTALLER_HOME" "$@"; }
pai_settle() {
  # Before root takes ownership of a tree the installer built: no installer process may still run.
  pkill -KILL -u "$PAI_INSTALLER" 2>/dev/null || true
  sleep 1
}
pai_fetch() {
  # pai_fetch URL FILE [resume]: as the installer account, into its own folder; HTTPS only (redirects too), TLS 1.2
  # or later. Without resume the file is fetched afresh.
  local resume=()
  if [[ ${3:-} == resume ]]; then resume=(-C -); else as_installer -- rm -f "$2"; fi
  as_installer -- curl --proto '=https' --proto-redir '=https' --tlsv1.2 -fsSL --retry 5 --retry-delay 10 \
    --retry-connrefused --connect-timeout 20 ${resume[@]+"${resume[@]}"} -o "$2" "$1"
}
pai_sha_ok() { [[ -f $1 && "$(sha256sum <"$1")" == "$2  -" ]]; }
pai_download() {
  # pai_download URL FILE SHA256: download (resuming a partial file) unless FILE already has the pinned digest;
  # a file with another digest is never kept.
  pai_sha_ok "$2" "$3" && return 0
  pai_fetch "$1" "$2" resume || pai_fetch "$1" "$2" \
    || die "download failed: $1. Check the desktop's egress (NAT route, DNS filtering, egress allow-list, proxy)"
  pai_sha_ok "$2" "$3" || { as_installer -- rm -f "$2"; die "refusing to install: $1 does not match the pinned SHA-256"; }
}
pai_reach() {
  # pai_reach STAGE: a TLS connection to each host STAGE downloads from (5 seconds each), before anything starts.
  local entry hosts h failed=''
  for entry in ${PAI_REACH//;/ }; do
    [[ ${entry%%=*} == "$1" ]] || continue
    hosts=${entry#*=}
    for h in ${hosts//,/ }; do
      h=${h//AWSREGION/$PAI_REGION}
      h=${h//AWSDOMAIN/$PAI_DOMAIN}
      curl --proto '=https' --tlsv1.2 -sS -o /dev/null --max-time 5 "https://$h/" 2>/dev/null || failed+="$h "
    done
  done
  [[ -z $failed ]] || die "stage $1 cannot reach $failed(HTTPS). Check the desktop's egress: NAT route, DNS filtering, egress allow-list, proxy, or a missing VPC endpoint"
  say "Egress for $1: ok"
}
pai_free_gb() { df -P -BG "${1:-/}" | awk 'NR == 2 {sub(/G$/, "", $4); print $4 + 0}'; }
pai_need_gb() {
  # pai_need_gb GB WHAT: stop before a write would leave less than the reserve free.
  local free
  free=$(pai_free_gb /)
  (( free >= $1 + ${PIN_MIN_RESERVE_GB:-10} )) || die "not enough disk space for $2: $free GiB free, $1 GiB needed plus a ${PIN_MIN_RESERVE_GB:-10} GiB reserve. Re-create the desktop with a larger disk (pai edh desktop create ... --disk 200)"
}
pai_put() {
  # pai_put FILE MODE < CONTENT: replace a root-owned file atomically, only when its content or mode changes.
  local f=$1 m=$2 t
  t=$(mktemp "$(dirname "$f")/.pai.XXXXXX")
  cat >"$t"
  if [[ -f $f && ! -L $f ]] && cmp -s "$t" "$f" && [[ $(stat -c %a "$f") == "${m#0}" ]]; then
    rm -f "$t"
    return 0
  fi
  chmod "$m" "$t"
  [[ -n $PAI_ROOT ]] || chown root:root "$t"
  mv -fT "$t" "$f"
}
pai_switch() { ln -sfn "$2" "$1.pai-new" && mv -fT "$1.pai-new" "$1"; }
pai_prune_trees() {
  # pai_prune_trees DIR CURRENT: keep CURRENT and the most recently installed other tree (N-1); remove older and
  # set-aside trees, but only while no process runs from, works in or maps a file of them.
  local dir=$1 keep='' old
  for old in "$dir"/*; do
    [[ -d $old && ! -L $old && $old != "$2" ]] || continue
    [[ -z $keep || $old -nt $keep ]] && keep=$old
  done
  for old in "$dir"/* "$dir"/.old-*; do
    [[ -d $old && ! -L $old && $old != "$2" && $old != "$keep" ]] || continue
    if pai_py in-use "$old"; then say "kept $old: still in use"; else rm -rf --one-file-system "$old"; fi
  done
}
pai_tree_root() {
  # Root takes over a tree the installer built: root-owned, nothing writable by group or others, no setuid.
  pai_settle
  chown -R root:root "$1"
  chmod -R a+rX,go-w "$1"
  find "$1" -xdev -type f -perm /6000 -exec chmod ug-s {} +
}

# ---------------------------------------------------------------------------- apt
PAI_APT=(apt-get -y -q -o DPkg::Lock::Timeout=1800 -o Acquire::Retries=5 -o Dpkg::Options::=--force-confdef
  -o Dpkg::Options::=--force-confold)
pai_quiet() {
  # pai_quiet on|off: while on, /usr/sbin/policy-rc.d refuses to start the services of PAI's own packages; it is
  # inert once the token is gone, its PID has died, or the machine rebooted (/run is a tmpfs). off removes only this
  # step's own token, so the exit of another job (refused, waiting, retired) never re-enables starts mid-install.
  local p=$PAI_ROOT/usr/sbin/policy-rc.d t=$PAI_RUNDIR/apt-quiet
  if [[ $1 == off ]]; then
    if [[ -f $t && $(<"$t") == "$$" ]]; then rm -f "$t"; fi
    return 0
  fi
  if [[ -e $p ]] && ! grep -q '^#PAI-QUIET' "$p"; then
    warn "$p exists and is not PAI's; services of new packages may start"
    return 0
  fi
  pai_put "$p" 0755 <<'EOF'
#!/bin/sh
#PAI-QUIET: refuses starts of the services of PAI's own packages, only while a live PAI step holds the token.
t=/run/pai-desktop/apt-quiet
[ -r "$t" ] || exit 0
p=$(cat "$t" 2>/dev/null)
case "$p" in ''|*[!0-9]*) exit 0 ;; esac
[ -d "/proc/$p" ] || exit 0
for u in "$@"; do case "$u" in docker*|containerd*|podman*) exit 101 ;; esac; done
exit 0
EOF
  printf '%s\n' "$$" >"$t"
}
pai_origin_pin() {
  # pai_origin_pin NAME REPO_URL PACKAGE...: a third-party repository may provide only the named packages.
  local name=$1 host=${2#https://}
  host=${host%%/*}
  shift 2
  printf 'Package: *\nPin: origin "%s"\nPin-Priority: -1\n\nPackage: %s\nPin: origin "%s"\nPin-Priority: 500\n' \
    "$host" "$*" "$host" | pai_put "/etc/apt/preferences.d/$name" 0644
}
pai_apt_ready() {
  # Interrupted package work first (dpkg --configure -a), then fresh package lists.
  if [[ -n $(dpkg --audit 2>/dev/null) ]]; then
    pai_quiet on
    dpkg --force-confdef --force-confold --configure -a
  fi
  retry 3 "${PAI_APT[@]}" update
}
pai_apt_install() {
  # Simulated first: refused when it would remove a package or change one of EDH's (see lib/setup.py).
  local plan
  plan=$("${PAI_APT[@]}" -s install --no-install-recommends "$@" 2>&1) \
    || die "apt cannot plan the installation of $*: $(tail -n 2 <<<"$plan" | tr '\n' ' ')"
  pai_py apt-guard <<<"$plan" \
    || die "refusing an apt transaction that changes protected packages (lines above); this desktop's packages have drifted from EDH's: re-create the desktop"
  pai_quiet on
  retry 3 "${PAI_APT[@]}" install --no-install-recommends "$@"
  pai_quiet off
}
pai_keyring() {
  # pai_keyring URL FINGERPRINT OUT: an apt keyring whose primary key has exactly the pinned fingerprint.
  local d
  d=$(mktemp -d "$PAI_TMP/gpg.XXXXXX")
  pai_fetch "$1" "$PAI_INSTALLER_HOME/downloads/key.asc" || die "cannot download the signing key $1"
  install -m 0600 "$PAI_INSTALLER_HOME/downloads/key.asc" "$d/key.asc"
  [[ $(GNUPGHOME=$d gpg --batch --with-colons --show-keys "$d/key.asc" 2>/dev/null | awk -F: '$1 == "fpr" {print $10; exit}') == "$2" ]] \
    || { rm -rf "$d"; die "refusing the signing key $1: its fingerprint is not the pinned $2"; }
  GNUPGHOME=$d gpg --batch --yes --dearmor -o "$d/key.gpg" "$d/key.asc"
  GNUPGHOME=$d gpgconf --kill all 2>/dev/null || true
  pai_put "$3" 0644 <"$d/key.gpg"
  rm -rf "$d"
}

# ---------------------------------------------------------------------------- GPU driver and kernel (EDH's)
pai_gpu() { grep -qsi 0x10de "$PAI_ROOT"/sys/bus/pci/devices/*/vendor; }
pai_driver() { timeout -k 1 20 nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -n1 | tr -d ' ' || true; }
pai_driver_check() {
  # EDH installs the driver; PAI checks it: below the minimum branch fails, another branch than the tested warns.
  local v
  v=$(pai_driver)
  [[ $v =~ ^([0-9]+)\. ]] || die "EDH's GPU driver is missing or not loaded (nvidia-smi gives no version). PAI never installs one: see EDH's bootstrap logs under /root/edh_bootstrap_$PAI_IID/logs, or re-create the desktop"
  (( BASH_REMATCH[1] >= PIN_DRIVER_MIN_MAJOR )) || die "EDH's GPU driver $v is older than PAI needs (branch $PIN_DRIVER_MIN_MAJOR or newer): the cluster's GRID driver setting must be raised; new desktops then get it"
  (( BASH_REMATCH[1] == ${PIN_DRIVER_TESTED_BRANCH:-0} )) || warn "GPU driver $v: PAI is tested with branch ${PIN_DRIVER_TESTED_BRANCH:-?}"
  say "GPU driver $v (EDH's): ok"
}
pai_newest_kernel() {
  dpkg-query -W -f='${Status} ${Package}\n' 'linux-image-[0-9]*' 2>/dev/null \
    | awk '$3 == "installed" {sub(/^linux-image-/, "", $4); print $4}' | sort -V | tail -n1
}
pai_kernel_guard() {
  # Returns 1, with the reason in PAI_KG, when the next boot would start a kernel without EDH's driver module.
  local r n
  r=$(uname -r)
  n=$(pai_newest_kernel)
  PAI_KG=''
  if ! modinfo -k "$r" nvidia >/dev/null 2>&1; then
    PAI_KG="no NVIDIA kernel module for the running kernel $r"
  elif [[ -n $n && $n != "$r" ]]; then
    PAI_KG="kernel $n is installed next to the running $r, so the next boot would start a kernel without EDH's GPU driver. Do not reboot; re-create the desktop (the home folder on EFS stays)"
  fi
  [[ -z $PAI_KG ]]
}
pai_held() {
  # The rolling kernel metas that are installed and not held (EDH holds them on NVIDIA desktops).
  local held m
  held=$(apt-mark showhold 2>/dev/null)
  for m in linux-aws linux-image-aws linux-headers-aws linux-modules-extra-aws linux-tools-aws; do
    dpkg-query -W -f='${Status}\n' "$m" 2>/dev/null | grep -q ' installed$' || continue
    grep -qx "$m" <<<"$held" || printf '%s ' "$m"
  done
}
pai_edh_state() {
  # One evaluation of EDH's bootstrap predicate (lib/core.py edh-state): a JSON line with state done or waiting.
  local gpu=0
  pai_gpu && gpu=1
  pai_py edh-state "$PAI_IID" "$SITE_CLUSTER_ID" "$gpu" "${PIN_EDH_TESTED_VERSION:-}"
}

# ---------------------------------------------------------------------------- the step life cycle
pai_install_runtime() {
  # s00-prepare, after the target check: the runtime library and this document's block for the later steps (root
  # only, each named by the hash of its full content).
  pai_dirs
  local name text t
  for name in "$PAI_LIB_REV:PAI_RUNTIME" "$PAI_BLOCK_REV:PAI_BLOCK"; do
    text=${name#*:}
    name=$PAI_STATE/lib/${name%%:*}.sh
    if [[ ! -f $name || -L $name || "$(sha256sum <"$name")" != "$(printf '%s' "${!text}" | sha256sum)" ]]; then
      t=$(mktemp "$PAI_STATE/lib/.new.XXXXXX")
      printf '%s' "${!text}" >"$t"
      chmod 0600 "$t"
      mv -fT "$t" "$name"
    fi
  done
}
pai_step_start() {
  pai_proxy
  pai_dirs
  pai_log_start
  trap pai_on_exit EXIT
  trap 'pai_on_err $LINENO' ERR
  trap 'PAI_RESULT=cancelled; exit 143' TERM INT
  trap '' PIPE
  pai_event begin 0
  say "PAI $PAI_DOC $PAI_STEP (release $PAI_RELEASE, document $PAI_DOC_REV) run $PAI_RUN_ID on $PAI_IID"
}
pai_enter() {
  # Every step after s00-prepare: its parameters and site values are valid, the run passed the target checks, it
  # is not cancelled and it holds the lease.
  pai_run_init
  pai_params
  pai_py run-verified "$PAI_RUN_ID" "$PAI_COMMAND_ID" \
    || die 65 "run $PAI_RUN_ID did not pass the target checks of s00-prepare as this command; nothing was changed"
  PAI_IID=$(pai_py run-get "$PAI_RUN_ID" instance)
  PAI_OWNER=$(pai_py run-get "$PAI_RUN_ID" owner)
  PAI_ON=$(pai_py run-get "$PAI_RUN_ID" on)
  PAI_REGION=$(pai_imds meta-data/placement/region 2>/dev/null || true)
  PAI_DOMAIN=$(pai_imds meta-data/services/domain 2>/dev/null || echo amazonaws.com)
  pai_step_start
  # The finish step always runs to the end: it releases what a cancelled or failed run still holds.
  [[ $PAI_STEP_KIND == finally ]] && return 0
  if pai_py cancelled "$PAI_RUN_ID"; then PAI_RESULT=cancelled; say "Run $PAI_RUN_ID was cancelled."; exit 143; fi
  pai_py lease-enter "$PAI_RUN_ID" "$PAI_DOC" "$PAI_STEP" "$$" "$PAI_COMMAND_ID" \
    || die 69 "run $PAI_RUN_ID no longer holds the PAI job lease"
  python3 -I -c "$PAI_PY_SRC" heartbeat "$PAI_RUN_ID" "$PAI_DOC" "$$" "$PAI_COMMAND_ID" </dev/null >/dev/null 2>&1 &
  PAI_HB_PID=$!
}
pai_on_err() {
  [[ -n $PAI_REASON ]] || PAI_REASON="command failed at line $1 of $PAI_STEP: ${BASH_COMMAND:0:160}"
  printf 'ERROR: %s\n' "$PAI_REASON"
}
pai_on_exit() {
  local rc=$? result=${PAI_RESULT:-}
  trap - EXIT ERR
  set +e
  if [[ -z $result ]]; then
    case $rc in 0) result=ok ;; 143) result=cancelled ;; 194) result=rebooting ;; *) result=failed ;; esac
  fi
  if [[ $result == failed ]] && pai_py cancelled "$PAI_RUN_ID"; then result=cancelled rc=143; fi
  [[ -n $PAI_HB_PID ]] && kill "$PAI_HB_PID" 2>/dev/null
  declare -F pai_cleanup >/dev/null && pai_cleanup
  pai_quiet off
  pai_py run-step "$PAI_RUN_ID" "$PAI_STEP" "${PAI_STAGE:-}" "$result" "$rc" "$PAI_REASON"
  pai_event end "$rc" "$PAI_REASON"
  [[ $PAI_STEP_KIND == finally || $result == rebooting ]] || pai_py lease-leave "$PAI_RUN_ID" "$PAI_DOC" "$PAI_COMMAND_ID"
  if [[ $PAI_STEP_KIND == finally ]]; then say "${PAI_SUMMARY:-}"; else say "PAI-STEP $PAI_STEP $result rc=$rc"; fi
  pai_log_stop
  exit "$rc"
}

# ---------------------------------------------------------------------------- stages
pai_expect() {
  # pai_expect STAGE: the revision this document expects for a setup stage (empty for an unknown stage).
  local kv
  for kv in $PAI_EXPECT; do
    if [[ ${kv%%=*} == "$1" ]]; then printf '%s' "${kv#*=}"; fi
  done
}
pai_selected() {
  local s=''
  [[ $PAI_PARAMS == *Stages* ]] && pai_param Stages s
  [[ -z $s || $s == all || ",$s," == *",$1,"* ]]
}
pai_quick() { return 0; }
pai_stage() {
  # Revision and add-on steps: not run (no GPU, not selected), skipped (up to date), or exit 69 (prerequisite).
  local r got want
  if [[ $PAI_GPU_STEP == 1 && $PAI_ON == desktop ]] && ! pai_gpu; then
    PAI_RESULT=not-run; say "$PAI_STAGE: not run (no NVIDIA GPU)"; exit 0
  fi
  if [[ $PAI_KIND == setup ]] && ! pai_selected "$PAI_STAGE"; then
    PAI_RESULT=not-run; say "$PAI_STAGE: not selected"; exit 0
  fi
  for r in $PAI_REQUIRES; do
    got=$(pai_py run-stage "$PAI_RUN_ID" "$r")
    if [[ $r == owner ]]; then
      [[ $got == ok ]] || die 69 "the owner step did not succeed in this run"
      continue
    fi
    [[ $got != failed && $got != cancelled ]] || die 69 "stage $r did not succeed in this run"
    got=$(pai_py marker-get stages "$r")
    if [[ $PAI_KIND == setup ]]; then
      want=$(pai_expect "$r")
      [[ $got == "$want" ]] || die 69 "stage $r is missing or out of date: run the setup with all stages"
    else
      [[ -n $got ]] || die 69 "the setup is not installed (stage $r missing): run pai edh desktop install first; the add-on was not installed"
    fi
  done
  if [[ $PAI_MODE == install ]] && [[ $(pai_py marker-get "$(pai_kind_dir)" "$PAI_STAGE") == "$PAI_STAGE_REV" ]] && pai_quick; then
    PAI_RESULT=skipped; say "$PAI_STAGE: up to date (revision $PAI_STAGE_REV)"; exit 0
  fi
  say "$PAI_STAGE: installing revision $PAI_STAGE_REV"
}
pai_kind_dir() { [[ $PAI_STEP_KIND == addon ]] && echo addons || echo stages; }
# shellcheck disable=SC2120
pai_stage_done() {
  pai_py marker-put "$(pai_kind_dir)" "$PAI_STAGE" "$PAI_STAGE_REV" "$PAI_RUN_ID" "$@"
  say "$PAI_STAGE: done (revision $PAI_STAGE_REV)"
}
pai_owner_ids() {
  # PAI_UID and PAI_GID of the desktop owner, through NSS (the directory). The name must resolve to itself.
  local entry
  entry=$(getent passwd -- "$PAI_OWNER" || true)
  [[ ${entry%%:*} == "$PAI_OWNER" ]] || die "the desktop owner $PAI_OWNER does not resolve through the directory (is SSSD up?)"
  IFS=: read -r _ _ PAI_UID PAI_GID _ <<<"$entry"
  PAI_OWNER_CACHE=$PAI_CACHE/$PAI_OWNER
  PAI_CTX=$PAI_OWNER_CACHE/.pai-ctx
}
as_owner() {
  # As the desktop owner, with HOME and the XDG folders under the owner's local cache, not the EFS home. A caller can
  # override a folder; only the owner step's GNOME settings do (XDG_CONFIG_HOME, for the owner's dconf database).
  pai_as "$PAI_UID" "$PAI_CTX" XDG_CONFIG_HOME="$PAI_CTX/config" XDG_CACHE_HOME="$PAI_CTX/cache" \
    XDG_DATA_HOME="$PAI_CTX/data" USER="$PAI_OWNER" LOGNAME="$PAI_OWNER" "$@"
}
