# PAI desktop helper, op part: cancel one PAI job, and show the tail of a local step log.

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)|[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def descendants(pid):
    # Deepest first, from /proc (children of systemd services are never descendants of a PAI step).
    children = {}
    for name in filter(str.isdigit, os.listdir("/proc")):
        stat = read("/proc/%s/stat" % name)
        if stat.count(")"):
            children.setdefault(int(stat.rsplit(")", 1)[-1].split()[1]), []).append(int(name))
    order = []

    def walk(parent):
        for child in children.get(parent, []):
            walk(child)
            order.append(child)
    walk(pid)
    return order


def signal_all(pids, sig):
    for pid in pids:
        try:
            os.kill(pid, sig)
        except OSError:
            pass


@command("cancel")
def cmd_cancel(which):
    lease, queue = load(LEASE), queue_entries()
    run = which
    if which == "current":
        run = lease.get("run", "") if lease else (queue[0].get("run", "") if queue else "")

    def report(cancelled, state, detail):
        print(json.dumps({"cancelled": cancelled, "run": run, "state": state, "detail": detail}, separators=(",", ":")))
        return 0

    if not run:
        return report(False, "none", "no PAI job is running or waiting on this desktop")
    holder = bool(lease and lease.get("run") == run)
    queued = any(q.get("run") == run for q in queue)
    if not holder and not queued:
        record = load(run_path(run))
        return report(False, "none", "run %s %s" % (run, "has ended" if record else "is not known on this desktop"))
    os.makedirs(STATE + "/runs", mode=0o700, exist_ok=True)
    write_text(cancel_flag(run), iso() + "\n")
    if queued and not holder:
        return report(True, "queued", "the waiting job stops within 10 seconds")
    pid, start = lease.get("pid", 0), lease.get("pid_start", "")
    if not alive(pid, start):
        return report(True, "running", "between two steps: the next step stops at once")
    tree = descendants(int(pid))
    signal_all(tree, 15)
    signal_all([int(pid)], 15)
    deadline = now() + 10
    while now() < deadline and any(alive(p) for p in tree + [int(pid)]):
        time.sleep(0.5)
    left = [p for p in tree + [int(pid)] if alive(p)]
    signal_all(left, 9)
    return report(True, "running", "stopped step %s (%d processes%s)" % (lease.get("step", ""), len(tree) + 1,
                                                                       ", some killed" if left else ""))


@command("logs")
def cmd_logs(step, run, lines):
    base = LOGS + "/runs"
    if run == "last":
        found = sorted(glob.glob("%s/*/%s.log" % (base, step)), key=os.path.getmtime)
        run = os.path.basename(os.path.dirname(found[-1])) if found else ""
    path = "%s/%s/%s.log" % (base, run, step)
    if not run or not os.path.isfile(path):
        print(json.dumps({"run": run, "step": step, "found": False}, separators=(",", ":")))
        return 0
    with open(path, "rb") as handle:
        handle.seek(0, 2)
        size = handle.tell()
        handle.seek(max(0, size - 262144))
        text = handle.read().decode("utf-8", errors="replace")
    tail = "\n".join(ANSI.sub("", line) for line in text.splitlines()[-int(lines):])
    truncated = len(tail) > 20000
    print(json.dumps({"run": run, "step": step, "found": True, "lines": min(int(lines), len(text.splitlines())),
                      "truncated": truncated}, separators=(",", ":")))
    print(tail[-20000:])
    return 0
