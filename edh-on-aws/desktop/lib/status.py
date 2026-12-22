# PAI desktop helper, status part: the one-line status JSON (schema pai.desktop.status/1) for the status document,
# and the public snapshot that every finish step refreshes for desktop users without AWS credentials.
# Probe results come from the prelude in S_* environment variables; expected revisions from the document.


def revision_states(expect, folder):
    states = {}
    for pair in expect.split():
        name, rev = pair.split("=", 1)
        marker = load("%s/%s/%s.json" % (STATE, folder, name), {}) or {}
        have = marker.get("rev", "")
        states[name] = {"expected": rev, "installed": have, "at": marker.get("at", ""),
                        "state": "missing" if not have else ("done" if have == rev else "stale")}
    return states


def last_run():
    for path in sorted(glob.glob(STATE + "/runs/*.json"), key=os.path.getmtime, reverse=True):
        record = load(path, {}) or {}
        if record.get("state") in ("done", "failed", "cancelled"):
            return {"run": record.get("run", ""), "doc": record.get("doc", ""), "result": record["state"],
                    "failed_step": record.get("failed_step", ""), "reason": record.get("reason", "")[:300],
                    "at": record.get("updated", "")}
    return {"run": "", "doc": "", "result": "", "failed_step": "", "reason": "", "at": ""}


def number(value):
    return int(value) if re.fullmatch(r"[0-9]{1,9}", value or "") else None


@command("status")
def cmd_status(public="0"):
    e = os.environ
    lease = load(LEASE)
    job = {}
    if lease:
        job = {"run": lease.get("run", ""), "kind": lease.get("kind", ""), "doc": lease.get("doc", ""),
               "step": lease.get("step", ""), "state": lease.get("state", ""), "since": iso(lease.get("started", 0)),
               "heartbeat": iso(lease.get("heartbeat", 0)), "stale": lease_stale(lease, now())}
    driver = e.get("S_DRIVER", "")
    major = number(driver.split(".")[0]) if driver else None
    minimum, tested = number(e.get("S_MIN", "")), number(e.get("S_TESTED", ""))
    try:
        edh = json.loads(e.get("S_EDH") or "{}")
    except ValueError:
        edh = {}
    out = {
        "schema": "pai.desktop.status/1", "at": iso(), "instance": e.get("S_IID", ""), "on": e.get("S_ON", ""),
        "cluster": e.get("S_CLUSTER", ""), "owner": e.get("S_OWNER", ""),
        "documents": {"release": number(e.get("PAI_RELEASE", "")), "setup_rev": e.get("PAI_SETUP_REV", ""),
                      "high_water_release": number(read(STATE + "/release-hwm").strip())},
        "edh": edh,
        "gpu": {"present": e.get("S_GPU") == "1", "driver": driver, "min_major": minimum, "tested_branch": tested,
                "ok": None if e.get("S_GPU") != "1" else bool(major and minimum and major >= minimum)},
        "kernel": {"running": e.get("S_KRUN", ""), "newest_installed": e.get("S_KNEW", ""),
                   "guard": e.get("S_KGUARD", ""), "metas_held": e.get("S_HELD", ""),
                   "unattended_upgrade": e.get("S_UU", "")},
        "disk": {"root_free_gb": number(e.get("S_FREE", "")), "owner_cache_gb": number(e.get("S_CACHE", ""))},
        "stages": revision_states(e.get("PAI_EXPECT", ""), "stages"),
        "addons": revision_states(e.get("PAI_EXPECT_ADDONS", ""), "addons"),
        "job": job,
        "queue": [{"run": q.get("run", ""), "kind": q.get("kind", ""), "since": q.get("since", "")}
                  for q in queue_entries()],
        "last": last_run(),
    }
    text = json.dumps(out, separators=(",", ":"))
    if len(text) > 8000:
        out["last"]["reason"] = out["last"]["reason"][:80]
        out["queue"] = out["queue"][:1]
        text = json.dumps(out, separators=(",", ":"))[:8000]
    print(text)
    if public == "1":
        os.makedirs(PUBLIC, mode=0o755, exist_ok=True)
        os.chmod(PUBLIC, 0o755)
        write_text(PUBLIC + "/status.json", text + "\n", 0o644)
    return 0


@command("summary")
def cmd_summary(run, setup_stages):
    # The one summary line of a finish step; it also closes the run record (done, failed or cancelled).
    record = load(run_path(run), {}) or {}
    steps = record.get("steps", {})
    results = [entry.get("result") for name, entry in steps.items() if not name.startswith("s99-")]
    result = "cancelled" if "cancelled" in results else ("failed" if "failed" in results else "ok")
    stages = dict(record.get("stages", {}))
    stages.pop("owner", None)
    if record.get("kind") == "setup":
        stages = {name: stages.get(name, "not-run") for name in setup_stages.split()}
    started = record.get("created_t") or now()
    nxt = {"ok": "Open a new terminal, or sign out and in, to get the new commands. Running the same command again "
                 "later updates only what changed.",
           "failed": "Fix the reason above, then run the same command again: finished stages are skipped.",
           "cancelled": "Run the same command again to resume: finished stages are skipped."}[result]
    run_update(run, state="done" if result == "ok" else result, ended=iso())
    print(json.dumps({"pai": "desktop-finish", "doc": record.get("doc", ""), "run": run, "result": result,
                      "release": record.get("release"), "stages": stages,
                      "failed_step": record.get("failed_step", "") if result != "ok" else "",
                      "reason": record.get("reason", "") if result != "ok" else "",
                      "duration_s": max(0, int(now() - started)), "next": nxt}, separators=(",", ":")))
    return 0
