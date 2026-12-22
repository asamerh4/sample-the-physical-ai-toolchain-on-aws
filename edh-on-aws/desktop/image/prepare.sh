# shellcheck shell=bash
# s10-kernel (image-prepare; PAI maintainers only): the first document of the EDH-native bake (`pai edh image
# bake`), on a desktop of EDH's image-bake project only (target rule bake-desktop: s00-prepare refuses every other
# machine, PAI image builders included, with exit 65 before any write). EDH's bootstrap installed its own GPU
# driver on this desktop. This step waits for that bootstrap, checks the driver (minimum branch, the kernel module
# of the running kernel, no newer kernel next to it), installs the X boot unit pai-xconfig-busid (enabled, not
# started) and records that this machine was prepared. It never changes the kernel, the driver, the boot
# configuration or the initramfs, never installs a package and never reboots: the kernel and the driver are EDH's.
pai_enter
[[ $PAI_ON == desktop ]] || die 65 "image-prepare runs only on a desktop of the image-bake project"
deadline=$((SECONDS + 2700)) since='' last=''
while :; do
  state=$(pai_edh_state)
  reason=$(sed -E 's/.*"reason":"([^"]*)".*/\1/' <<<"$state")
  if [[ $state == *'"state":"done"'* ]]; then
    [[ -n $since ]] || since=$SECONDS
    (( SECONDS - since >= 60 )) && break
  else
    since=''
    [[ $reason == "$last" ]] || say "Waiting for EDH's bootstrap: $reason"
    last=$reason
  fi
  (( SECONDS < deadline )) || die 75 "EDH's bootstrap did not finish within 45 minutes: $reason; the bake stops (PAI never works around EDH's bootstrap)"
  sleep 20
done
edh_version=$(sed -E 's/.*"version":"([^"]*)".*/\1/' <<<"$state")
pai_gpu || die 69 "no NVIDIA GPU on this builder: bake on a single-GPU NVIDIA instance type"
command -v nvidia-smi >/dev/null || die 69 "EDH's GPU driver is missing (no nvidia-smi): PAI never installs one; see EDH's bootstrap logs under /root/edh_bootstrap_$PAI_IID/logs"
kernel=$(uname -r)
modinfo -k "$kernel" nvidia >/dev/null 2>&1 || die 69 "no NVIDIA kernel module for the running kernel $kernel"
driver=$(pai_driver)
[[ $driver =~ ^([0-9]+)\. ]] || die 69 "nvidia-smi gives no driver version"
(( BASH_REMATCH[1] >= PIN_DRIVER_MIN_MAJOR )) || die 69 "EDH's GPU driver $driver is older than the image needs (branch $PIN_DRIVER_MIN_MAJOR or newer): raise the cluster's GRID driver setting, then bake again"
[[ $(pai_newest_kernel) == "$kernel" ]] || die 69 "a newer kernel than the running $kernel is installed: the image would boot a kernel without EDH's driver; bake on a new builder"
pai_put "$PAI_ROOT/usr/local/sbin/pai-xconfig-busid" 0755 <<<"$PAI_EMBED_PAI_XCONFIG_BUSID"
pai_put "$PAI_ROOT/etc/systemd/system/pai-xconfig-busid.service" 0644 <<<"$PAI_EMBED_PAI_XCONFIG_BUSID_SERVICE"
if [[ -z $PAI_ROOT ]]; then
  systemctl daemon-reload
  systemctl enable pai-xconfig-busid.service >/dev/null 2>&1 || die "the X boot unit pai-xconfig-busid cannot be enabled"
fi
install -d -m 0700 "$PAI_STATE"
python3 -I -c 'import json, sys, time; print(json.dumps({"run": sys.argv[1], "instance": sys.argv[2], "driver": sys.argv[3], "kernel": sys.argv[4], "edh_version": sys.argv[5] or None, "at": int(time.time())}))' \
  "$PAI_RUN_ID" "$PAI_IID" "$driver" "$kernel" "$edh_version" | pai_put "$PAI_STATE/image-prepared.json" 0600
python3 -I -c 'import json, sys; print("PAI-IMAGE-BUILDER " + json.dumps({"nvidia": {"driver_version": sys.argv[1], "minimum_major": int(sys.argv[2])}, "os": {"kernel": sys.argv[3]}, "edh": {"version": sys.argv[4] or None}}, sort_keys=True))' \
  "$driver" "$PIN_DRIVER_MIN_MAJOR" "$kernel" "$edh_version"
say "Bake builder ready: EDH's GPU driver $driver on kernel $kernel; the X boot unit pai-xconfig-busid is enabled for desktops from the image"
