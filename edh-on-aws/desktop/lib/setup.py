# PAI desktop helper, setup part: the apt plan guard, subordinate IDs, the listener audit, the team settings file,
# the GL and X file hashes, and the in-use check before pruning an old tree.

# Packages that belong to EDH (the GPU driver and kernel it was built for, X, GL, DCV, the display manager,
# cloud-init, snapd): an apt transaction of PAI that would install, upgrade, downgrade or remove one is refused.
# The NVIDIA Container Toolkit packages and the userspace kernel headers are not part of that.
APT_HARD = re.compile(r"^(linux-.*|nvidia-.*|libnvidia-.*|xserver-xorg-video-nvidia.*|dkms|.*-dkms|nice-.*|gdm3|"
                      r"xserver-xorg-core|libglvnd.*|libgl1|libglx0|libegl1|libopengl0|libgles2|cloud-init|snapd)$")
APT_ALLOWED = {"linux-libc-dev", "nvidia-container-toolkit", "nvidia-container-toolkit-base", "libnvidia-container1",
               "libnvidia-container-tools"}
# Sign-in and system packages: only updates from the same Ubuntu release, never removed.
APT_SOFT = re.compile(r"^(sssd.*|libsss.*|libpam.*|libnss.*|krb5-.*|libkrb5.*|realmd|adcli|oddjob.*|openssh-.*|"
                      r"systemd.*|libsystemd.*|udev|libudev.*|dbus.*|libdbus.*)$")
APT_LINE = re.compile(r"^(Inst|Remv|Purg) (\S+)(?: \[([^\]]*)\])?(?: \((\S+) ([^)]*)\))?")


@command("apt-guard")
def cmd_apt_guard():
    # Reads `apt-get -s install ...` on stdin; exit 1 (with the reasons) when the plan must not run. No PAI document
    # may change the kernel or the GPU driver: both belong to EDH.
    refused, noted = [], []
    for line in sys.stdin.read().splitlines():
        match = APT_LINE.match(line)
        if not match:
            continue
        op, package, old, new, origin = match.groups()
        name = package.split(":")[0]
        if op != "Inst":
            refused.append("%s would be removed" % name)
        elif name in APT_ALLOWED:
            continue
        elif APT_HARD.match(name):
            refused.append("%s would be %s (it belongs to EDH's GPU, display or boot stack)"
                           % (name, "changed from %s to %s" % (old, new) if old else "installed"))
        elif APT_SOFT.match(name):
            if re.search(r"(^|\s)Ubuntu:24\.04/noble(-updates|-security)?(\s|,|$)", origin or ""):
                noted.append("%s %s" % (name, new))
            else:
                refused.append("%s would come from %s, not from Ubuntu 24.04" % (name, origin or "an unknown origin"))
    for item in noted:
        print("apt guard: allowed update of %s" % item)
    for item in refused:
        print("apt guard: refused: %s" % item)
    return 1 if refused else 0


@command("subid")
def cmd_subid(user, uid, start, count, *files):
    # One range per user, derived from the UID (homes are shared across desktops); refuses any overlap.
    start, count = int(start), int(count)
    for path in files:
        old = read(ROOT + path)
        keep = []
        for line in old.splitlines():
            parts = line.split(":")
            if len(parts) == 3 and parts[0] in (user, uid):
                continue
            if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
                first, size = int(parts[1]), int(parts[2])
                if first < start + count and start < first + size:
                    print("the range %d-%d of %s overlaps the range of %s in %s; choose another subordinate ID base"
                          % (start, start + count - 1, user, parts[0], path))
                    return 1
            keep.append(line)
        keep.append("%s:%d:%d" % (user, start, count))
        new = "\n".join(keep) + "\n"
        if new != old:
            write_text(ROOT + path, new, 0o644)
    return 0


def listeners(text):
    found = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 5:
            found["%s %s" % (parts[0], parts[4])] = [int(p) for p in re.findall(r"pid=(\d+)", line)]
    return found


def loopback(address):
    host = address.rsplit(":", 1)[0].strip("[]").split("%")[0]
    return host.startswith("127.") or host in ("::1", "localhost") or host.startswith("::ffff:127.")


@command("listen-save")
def cmd_listen_save(path):
    save(path, listeners(sys.stdin.read()))


@command("listen-audit")
def cmd_listen_audit(path):
    # New listeners outside loopback since the preflight: a PAI executable or unit fails the check, others are noted.
    base, failed = load(path, {}) or {}, 0
    for key, pids in sorted(listeners(sys.stdin.read()).items()):
        if key in base or loopback(key.split(" ", 1)[1]):
            continue
        owners, ours = [], False
        for pid in pids:
            try:
                exe = os.readlink("/proc/%d/exe" % pid)
            except OSError:
                exe = "?"
            unit = (re.findall(r"/([^/]+\.(?:service|scope))\s*$", read("/proc/%d/cgroup" % pid), re.M) or ["?"])[0]
            pai = exe.startswith(("/opt/isaacsim/", "/opt/isaaclab/", "/opt/pai/")) or unit.startswith("pai-")
            ours = ours or pai
            owners.append("%s (%s)%s" % (exe, unit, " installed by PAI" if pai else ""))
        failed += ours
        print("%s listener %s: %s" % ("FAIL" if ours else "note", key, ", ".join(owners) or "unknown process"))
    return 1 if failed else 0


@command("team-config")
def cmd_team_config(cluster, endpoint, pin, ca_file, region):
    edh = {"clusterId": cluster}
    for key, value in (("endpoint", endpoint), ("tlsPinSha256", pin), ("caBundle", ca_file), ("region", region)):
        if value:
            edh[key] = value
    print(json.dumps({"_comment": "Written by the PAI desktop setup: the non-secret team settings of this EDH "
                      "cluster, pai's lowest-precedence settings layer. Changes are overwritten by the next run.",
                      "edh": edh}, indent=2, sort_keys=True))


GL_FILES = ("/etc/X11/xorg.conf", "/usr/share/glvnd/egl_vendor.d/*.json", "/usr/share/X11/xorg.conf.d/*nvidia*",
            "/usr/lib/x86_64-linux-gnu/lib*_nvidia.so.*", "/usr/lib/x86_64-linux-gnu/libGL.so.1",
            "/usr/lib/x86_64-linux-gnu/libGLX.so.0", "/usr/lib/x86_64-linux-gnu/libEGL.so.1",
            "/usr/lib/x86_64-linux-gnu/libOpenGL.so.0", "/usr/lib/x86_64-linux-gnu/libGLdispatch.so.0",
            "/usr/lib/xorg/modules/drivers/nvidia_drv.so", "/usr/lib/xorg/modules/extensions/libglxserver_nvidia.so*",
            "/usr/lib/x86_64-linux-gnu/nvidia/xorg/*", "/usr/lib/x86_64-linux-gnu/dcv-gl/*", "/usr/lib64/dcv-gl/*")


def gl_hashes():
    hashes = {}
    for pattern in GL_FILES:
        for path in sorted(glob.glob(ROOT + pattern)):
            if os.path.isfile(path):
                hashes[path[len(ROOT):]] = sha256_file(path)
    return hashes


@command("gl-save")
def cmd_gl_save(path):
    save(path, gl_hashes())


@command("gl-compare")
def cmd_gl_compare(path):
    old, new = load(path, {}) or {}, gl_hashes()
    changed = sorted(p for p in set(old) | set(new) if old.get(p) != new.get(p))
    for p in changed:
        print("changed since the preflight: %s" % p)
    return 1 if changed else 0


@command("in-use")
def cmd_in_use(prefix):
    # exit 0 when a process runs from, works in or maps a file under PREFIX (an old tree is then kept).
    prefix = os.path.realpath(prefix).rstrip("/") + "/"
    for pid in filter(str.isdigit, os.listdir("/proc")):
        for link in ("exe", "cwd"):
            try:
                if (os.readlink("/proc/%s/%s" % (pid, link)) + "/").startswith(prefix):
                    return 0
            except OSError:
                pass
        if prefix in read("/proc/%s/maps" % pid):
            return 0
    return 1
