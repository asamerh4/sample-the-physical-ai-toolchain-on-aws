# PAI desktop helper, core part (part of every stage revision). The prelude runs it as
#   python3 -I -c "$PAI_PY_SRC" <command> <arguments>
# (standard library only; -I ignores PYTHON* variables, the user site and the current folder). render.py appends the
# parts a document needs (setup.py, status.py, ops.py) and main.py. Paths come from the prelude's environment, so a
# test can point them at a scratch folder (PAI_DESKTOP_TEST, never as root and never under SSM).
import fcntl
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

ROOT = os.environ.get("PAI_ROOT", "")
STATE = os.environ.get("PAI_STATE", ROOT + "/var/lib/pai-desktop")
RUNDIR = os.environ.get("PAI_RUNDIR", ROOT + "/run/pai-desktop")
LOGS = os.environ.get("PAI_LOGS", ROOT + "/var/log/pai-desktop")
PUBLIC = os.environ.get("PAI_PUBLIC", ROOT + "/var/lib/pai-desktop-public")
LEASE = STATE + "/lease.json"
# A lease is stale when its heartbeat is older than 15 minutes, when the machine rebooted (unless the holder asked
# for the reboot), or when its step process is gone and the 120-second grace between two steps has passed.
STALE_HEARTBEAT = 900
GRACE = 120
QUEUE_FRESH = 60
COMMANDS = {}


def command(name):
    def register(fn):
        COMMANDS[name] = fn
        return fn
    return register


def now():
    return time.time()


def iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now() if t is None else t)) if t != 0 else ""


def read(path, default=""):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return default


def load(path, default=None):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def save(path, data, mode=0o600):
    write_text(path, json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n", mode)


def write_text(path, text, mode=0o600):
    # Atomic: a temporary file in the same (root-owned) folder, then rename.
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def remove(path):
    try:
        os.unlink(path)
    except OSError:
        pass


class Lock:
    # Short flock on a tmpfs file for every read-modify-write of the lease, the queue and the run records.
    def __init__(self, name="lease.lock"):
        self.name = name

    def __enter__(self):
        os.makedirs(RUNDIR, mode=0o700, exist_ok=True)
        self.fd = os.open(os.path.join(RUNDIR, self.name), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        os.close(self.fd)


def sh(*args, timeout=10):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def boot_id():
    return read(ROOT + "/proc/sys/kernel/random/boot_id").strip() or "unknown"


def start_time(pid):
    # Field 22 of /proc/<pid>/stat: guards every PID check against PID reuse.
    stat = read("/proc/%d/stat" % int(pid))
    return stat.rsplit(")", 1)[-1].split()[19] if stat.count(")") else ""


def alive(pid, start=""):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return not start or start_time(pid) in ("", start)


def run_path(run):
    return "%s/runs/%s.json" % (STATE, run)


def cancel_flag(run):
    return "%s/runs/%s.cancel" % (STATE, run)


def run_update(run, steps=None, stages=None, **fields):
    with Lock("runs.lock"):
        record = load(run_path(run), {}) or {"run": run, "steps": {}, "stages": {}}
        record.update(fields)
        record.setdefault("steps", {}).update(steps or {})
        record.setdefault("stages", {}).update(stages or {})
        record["updated"] = iso()
        save(run_path(run), record)
    return record


def lease_stale(lease, t):
    if t - lease.get("heartbeat", 0) > STALE_HEARTBEAT:
        return True
    if lease.get("boot_id") != boot_id():
        return lease.get("state") != "rebooting"
    if alive(lease.get("pid"), lease.get("pid_start", "")):
        return False
    return t > lease.get("grace_until", 0)


def queue_entries():
    folder = STATE + "/queue"
    entries = []
    for path in sorted(glob.glob(folder + "/*.json")):
        entry = load(path)
        if entry and now() - entry.get("heartbeat", 0) <= QUEUE_FRESH and alive(entry.get("pid"), entry.get("pid_start", "")):
            entries.append(entry)
    return entries


def same_command(a, b):
    # Two SSM commands of one run (a retried SendCommand creates a second one); an unknown id counts as the same.
    return not a or not b or a == b


def holds(lease, run, doc, cmd=""):
    return bool(lease) and lease.get("run") == run and lease.get("doc") == doc and same_command(lease.get("command"), cmd)


def run_live(record, t):
    # The record's command still owns the run: it holds a live lease, waits in the queue, or was just created.
    run, doc, cmd = record.get("run"), record.get("doc"), record.get("command")
    if record.get("state") not in ("queued", "running"):
        return False
    lease = load(LEASE)
    if holds(lease, run, doc, cmd) and not lease_stale(lease, t):
        return True
    return t - record.get("created_t", 0) <= GRACE or any(q.get("run") == run and q.get("command") == cmd
                                                          for q in queue_entries())


ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


def parse_env(path):
    # /etc/environment holds bare KEY=value lines (EDH quotes values with printf %q). Parsed, never sourced;
    # commented lines are ignored; the last assignment wins.
    values = {}
    for line in read(path).splitlines():
        if line.lstrip().startswith("#"):
            continue
        match = ENV_LINE.match(line)
        if match:
            value = match.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[match.group(1)] = re.sub(r"\\(.)", r"\1", value)
    return values


def redact(text):
    text = re.sub(r"(://)[^/@\s]+@", r"\1***@", text)
    return re.sub(r"(?i)(authorization:)[^\n]*", r"\1 ***", text)


@command("redact")
def cmd_redact(text):
    print(redact(text))


@command("env-get")
def cmd_env_get(path, *keys):
    values = parse_env(path)
    for key in keys:
        if values.get(key):
            print("%s=%s" % (key, values[key]))


@command("event")
def cmd_event(run, doc, step, rev, ev, rc, reason=""):
    os.makedirs(LOGS, mode=0o700, exist_ok=True)
    line = json.dumps({"t": iso(), "run": run, "doc": doc, "step": step, "rev": rev, "ev": ev, "rc": int(rc),
                       "reason": redact(reason)[:2000]}, separators=(",", ":"))
    fd = os.open(LOGS + "/events.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (line[:8000] + "\n").encode("utf-8"))
    finally:
        os.close(fd)


@command("floor")
def cmd_floor():
    # The release floor from the PAI settings parameter (JSON on stdin).
    value = json.loads(sys.stdin.read()).get("min_release")
    if isinstance(value, bool) or not re.fullmatch(r"[0-9]{1,6}", str(value)):
        raise ValueError("min_release is missing from the PAI desktop settings")
    print(int(value))


@command("hwm-check")
def cmd_hwm_check(release, mode=""):
    # The desktop's high-water mark: refuse any release below the highest one that already ran here. Read-only
    # documents (mode ro) compare only; the others raise the mark.
    release, path = int(release), STATE + "/release-hwm"
    with Lock():
        mark = int(read(path, "0").strip() or 0)
        if release < mark:
            print(mark)
            return 1
        if release > mark and mode != "ro":
            write_text(path, "%d\n" % release)
    return 0


@command("run-new")
def cmd_run_new(run, kind, doc, doc_rev, release, iid, owner, on, cmd=""):
    # A run id belongs to one document (another document: exit 1) and, while that run lives, to one SSM command
    # (another command, such as a retried SendCommand, exits 73 and leaves the record alone). The same run sent
    # again after it ended starts a fresh record, bound to the new command.
    with Lock("runs.lock"):
        old = load(run_path(run), {}) or {}
        if old.get("doc", doc) != doc:
            return 1
        if not same_command(old.get("command"), cmd) and run_live(old, now()):
            print("Run %s already runs here as SSM command %s." % (run, old.get("command")))
            return 73
        os.makedirs(STATE + "/runs", mode=0o700, exist_ok=True)
        save(run_path(run), {"run": run, "kind": kind, "doc": doc, "doc_rev": doc_rev, "release": int(release),
                             "instance": iid, "owner": owner, "on": on, "target": "verified", "state": "queued",
                             "command": cmd, "created": iso(), "created_t": now(), "updated": iso(),
                             "boot_id": boot_id(), "steps": {}, "stages": {}})
    return 0


@command("run-verified")
def cmd_run_verified(run, cmd=""):
    # The run passed s00-prepare's checks, and as this SSM command (a reused run id of an older command does not).
    record = load(run_path(run), {}) or {}
    return 0 if record.get("target") == "verified" and same_command(record.get("command"), cmd) else 1


@command("run-step")
def cmd_run_step(run, step, stage, result, rc, reason=""):
    entry = {"result": result, "rc": int(rc), "at": iso(), "reason": redact(reason)[:400]}
    fields = {"step": step}
    if result in ("failed", "cancelled") and not (load(run_path(run), {}) or {}).get("failed_step"):
        fields.update(failed_step=step, reason=entry["reason"])
    run_update(run, steps={step: entry}, stages={stage: result} if stage else None, **fields)


@command("run-stage")
def cmd_run_stage(run, stage):
    print((load(run_path(run), {}) or {}).get("stages", {}).get(stage, ""))


@command("run-get")
def cmd_run_get(run, key):
    value = (load(run_path(run), {}) or {}).get(key, "")
    print(json.dumps(value) if isinstance(value, (dict, list)) else value)


@command("run-set")
def cmd_run_set(run, *pairs):
    run_update(run, **dict(pair.split("=", 1) for pair in pairs))


@command("write-json")
def cmd_write_json(path, *pairs):
    data = dict(pair.split("=", 1) for pair in pairs)
    data["at"] = iso()
    save(path, data)


@command("cancelled")
def cmd_cancelled(run):
    return 0 if os.path.exists(cancel_flag(run)) else 1


@command("lease-acquire")
def cmd_lease_acquire(run, kind, doc, doc_rev, step, pid, wait, cmd=""):
    # One PAI job at a time, and at most one more waiting: a third job exits 73 at once and frees its SSM worker.
    # The lease belongs to one SSM command: another command of the same run is a foreign job.
    pid, deadline, first, since = int(pid), now() + int(wait), True, iso()
    qpath = "%s/queue/%s.json" % (STATE, run)
    os.makedirs(os.path.dirname(qpath), mode=0o700, exist_ok=True)
    while True:
        if os.path.exists(cancel_flag(run)):
            remove(qpath)
            print("Cancelled while waiting for the PAI job lease.")
            return 143
        with Lock():
            t = now()
            lease = load(LEASE)
            mine = holds(lease, run, doc, cmd)
            if lease is None or mine or lease_stale(lease, t):
                if lease and not mine:
                    print("WARNING: taking over the stale PAI job lease of run %s" % lease.get("run"))
                save(LEASE, {"run": run, "kind": kind, "doc": doc, "doc_rev": doc_rev, "step": step, "state": "running",
                             "command": cmd, "boot_id": boot_id(), "pid": pid, "pid_start": start_time(pid),
                             "started": t, "heartbeat": t, "grace_until": 0})
                remove(qpath)
                acquired = True
            else:
                acquired = False
                if lease.get("run") == run:
                    print("Run %s already holds the PAI job lease (document %s, SSM command %s); this command stops."
                          % (run, lease.get("doc"), lease.get("command") or "unknown"))
                    return 73
                others = [q for q in queue_entries() if q.get("run") != run or not same_command(q.get("command"), cmd)]
                if first and others:
                    print("Desktop busy: PAI run %s is running and run %s is waiting. Try again when they end."
                          % (lease.get("run"), others[0].get("run")))
                    return 73
                save(qpath, {"run": run, "kind": kind, "doc": doc, "command": cmd, "pid": pid,
                             "pid_start": start_time(pid), "since": since, "heartbeat": t})
        if acquired:
            run_update(run, state="running", started=iso())
            return 0
        if first:
            run_update(run, state="queued")
            print("Waiting for PAI run %s (%s, step %s) to end; this job is next."
                  % (lease.get("run"), lease.get("kind"), lease.get("step")))
        first = False
        if now() > deadline:
            remove(qpath)
            print("Gave up waiting for the PAI job lease after %d seconds." % int(wait))
            return 73
        time.sleep(10)


@command("lease-enter")
def cmd_lease_enter(run, doc, step, pid, cmd=""):
    with Lock():
        lease = load(LEASE)
        if not holds(lease, run, doc, cmd):
            return 69
        lease.update(step=step, pid=int(pid), pid_start=start_time(int(pid)), heartbeat=now(), grace_until=0,
                     state="running", boot_id=boot_id())
        save(LEASE, lease)
    run_update(run, step=step)
    return 0


@command("lease-leave")
def cmd_lease_leave(run, doc, cmd="", state=""):
    # A step ends: the next step of the same run takes over within the grace; nobody else can slip in between.
    with Lock():
        lease = load(LEASE)
        if holds(lease, run, doc, cmd):
            lease.update(pid=0, pid_start="", grace_until=now() + GRACE, heartbeat=now(), state=state or "between-steps")
            save(LEASE, lease)


@command("lease-release")
def cmd_lease_release(run, doc, cmd=""):
    with Lock():
        lease = load(LEASE)
        if holds(lease, run, doc, cmd):
            remove(LEASE)
            return 0
    return 1


@command("heartbeat")
def cmd_heartbeat(run, doc, pid, cmd=""):
    # Started in the background with no inherited descriptors; ends when its step's process is gone.
    pid = int(pid)
    start = start_time(pid)
    while alive(pid, start):
        with Lock():
            lease = load(LEASE)
            if not holds(lease, run, doc, cmd):
                return 0
            lease["heartbeat"] = now()
            save(LEASE, lease)
        time.sleep(30)
    return 0


@command("busy")
def cmd_busy():
    lease = load(LEASE)
    return 0 if (lease and not lease_stale(lease, now())) or queue_entries() else 1


@command("marker-get")
def cmd_marker_get(kind, name):
    print((load("%s/%s/%s.json" % (STATE, kind, name), {}) or {}).get("rev", ""))


@command("marker-put")
def cmd_marker_put(kind, name, rev, run, *pairs):
    folder = "%s/%s" % (STATE, kind)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    data = {"rev": rev, "run": run, "at": iso()}
    data.update(dict(pair.split("=", 1) for pair in pairs))
    save("%s/%s.json" % (folder, name), data)


@command("marker-field")
def cmd_marker_field(kind, name, key):
    print((load("%s/%s/%s.json" % (STATE, kind, name), {}) or {}).get(key, ""))


@command("marker-del")
def cmd_marker_del(kind, name):
    remove("%s/%s/%s.json" % (STATE, kind, name))


@command("edh-state")
def cmd_edh_state(iid, cluster, gpu, tested):
    # EDH has no completion marker for its Linux bootstrap; all of these signals must hold (the caller polls).
    env = parse_env(ROOT + "/etc/environment")
    version = env.get("EDH_VERSION", "")

    def state(name, reason=""):
        print(json.dumps({"state": name, "reason": reason, "version": version}, separators=(",", ":")))
        return 0

    if env.get("EDH_BOOTSTRAP_ASSETS_FOLDER") != "/root/edh_bootstrap_" + iid:
        return state("waiting", "EDH's bootstrap has not reached its setup stage on this instance yet")
    if env.get("EDH_CLUSTER_ID") != cluster:
        return state("waiting", "EDH's environment file names another cluster")
    if "running" in sh("cloud-init", "status"):
        return state("waiting", "cloud-init is still running EDH's user data")
    names = "|".join(("02_setup", "03_setup_post_reboot", "edh_final_reboot_setup"))
    mine = {str(os.getpid()), str(os.getppid())}
    if any(line.split()[0] not in mine for line in sh("pgrep", "-af", "(%s)[.]sh" % names).splitlines() if line.strip()):
        return state("waiting", "EDH's bootstrap scripts are running")
    if read(ROOT + "/root/.soca_reboot_required.txt").strip() == "yes":
        return state("waiting", "EDH's bootstrap waits for a reboot")
    if "03_setup_post_reboot" in sh("crontab", "-l", "-u", "root"):
        return state("waiting", "EDH's post-reboot stage has not run yet")
    if os.path.exists(ROOT + "/etc/systemd/system/edh-final-reboot-run-once.service"):
        return state("waiting", "EDH's final reboot is pending")
    if os.path.exists("%s/opt/edh/%s/cluster_node_bootstrap/.edh_dcv_session_ready_pending" % (ROOT, cluster)):
        return state("waiting", "EDH has not published the desktop session yet")
    system = sh("systemctl", "is-system-running").strip()
    if system not in ("running", "degraded"):
        return state("waiting", "the system is still starting (%s)" % (system or "unknown"))
    if gpu == "1" and "GPU" not in sh("nvidia-smi", "-L", timeout=20):
        return state("waiting", "EDH's GPU driver does not answer yet")
    if version != tested and float((read(ROOT + "/proc/uptime") or "0").split()[0]) < 300:
        return state("waiting", "EDH %s is not the release PAI was tested with; waiting until 5 minutes after boot"
                     % (version or "(unknown)"))
    return state("done")


@command("prune")
def cmd_prune(keep, *current):
    # Only when no PAI job runs or waits: runs and their logs beyond the last 20, old runtimes, stale temporaries.
    if load(LEASE) or queue_entries():
        return 0
    runs = sorted(glob.glob(STATE + "/runs/*.json"), key=os.path.getmtime)
    for path in runs[:max(0, len(runs) - int(keep))]:
        run = os.path.basename(path)[:-5]
        remove(path)
        remove(cancel_flag(run))
        shutil.rmtree("%s/runs/%s" % (LOGS, run), ignore_errors=True)
    for path in glob.glob(STATE + "/lib/*.sh"):
        if os.path.basename(path)[:-3] not in current and now() - os.path.getmtime(path) > 30 * 86400:
            remove(path)
    for path in glob.glob(os.path.join(STATE, "tmp", "*")):
        if now() - os.path.getmtime(path) > 86400:
            shutil.rmtree(path, ignore_errors=True) if os.path.isdir(path) else remove(path)
    return 0


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def main(argv):
    if not argv or argv[0] not in COMMANDS:
        sys.stderr.write("pai desktop helper: unknown command %s\n" % (argv[:1] or ""))
        return 2
    try:
        result = COMMANDS[argv[0]](*argv[1:])
    except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
        sys.stderr.write("pai desktop helper %s: %s\n" % (argv[0], exc))
        return 2
    return result or 0
