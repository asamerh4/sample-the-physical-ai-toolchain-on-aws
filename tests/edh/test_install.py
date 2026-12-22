"""`pai edh desktop install`: offline tests.

EDH is the fake client of fixtures/i2 (the caller's own desktop list). AWS is a set of in-memory fakes of SSM,
CloudWatch Logs and STS that validate every request against botocore's own service models (the shapes botocore's
Stubber checks); one test uses botocore's Stubber itself. A fake clock makes every wait instant. Both directions
are covered: the caller's own desktop works; another user's desktop, the desktop's shared role, expired
credentials and refused documents stop the command, mostly before any AWS call.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import botocore.session
import pytest
from botocore import xform_name
from botocore.exceptions import ClientError
from botocore.validate import ParamValidator
from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent / "fixtures" / "i2"))

from i2_fakes import (  # noqa: E402 - test support next to the fixtures
    LIST, STATE, U1, U2, U_FOREIGN, FakeEdh, base_edh, desktops, isolated, listing, make_settings,
)
from pai.commands import edh as edh_cmd  # noqa: E402
from pai.edh import cmd_desktop, cmd_doctor, cmd_install  # noqa: E402
from pai.edh.client import EdhAuthError  # noqa: E402

cmd_install.register(edh_cmd.edh_group)
pytestmark = pytest.mark.usefixtures("isolated")
assert isolated  # the fixture is used through pytestmark

IID = "i-00000000000000001"          # isaac01 (U1) in the i2 desktop list
IID2 = "i-00000000000000002"         # review01 (U2)
CLUSTER = "edh-test1"
PREFIX = "physical-ai-dev-edh-edh-test1-desktop"
LOG_GROUP = f"/aws/ssm/{PREFIX}"
PARAMETER = "/physical-ai/edh/desktop-software"
USER_ARN = "arn:aws:sts::111122223333:assumed-role/AWSReservedSSO_PAI-Developer_0123456789abcdef/jdoe"
INSTANCE_ARN = "arn:aws:sts::111122223333:assumed-role/edh-test1-desktop-role/i-00000000000000001"
REV = {"base": "b0b0b0b0b0b0b0b1", "isaacsim": "15a1515a1515a151", "isaaclab": "1ab01ab01ab01ab1",
       "containers": "c0c0c0c0c0c0c0c1", "pai": "9a19a19a19a19a11"}
OLD_REV = "0e0e0e0e0e0e0e01"
DOC_REV = "d0c0d0c0d0c0d0c1"
TOKEN = "edh_" + "Q" * 48
BASE_TIME = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)  # a Monday, inside the workday window
# (name, kind, stage, revision) as edh-on-aws/desktop/render.py writes them: every step has a revision, and
# PAI_STEP_KIND marks the revision stages (s25-owner is an always-run step with a stage).
SETUP_STEPS = [("s00-prepare", "always", "", "a1a1a1a1a1a1a1a1"), ("s10-preflight", "always", "", "a2a2a2a2a2a2a2a2"),
               ("s20-base", "revision", "base", REV["base"]), ("s25-owner", "always", "owner", "a3a3a3a3a3a3a3a3"),
               ("s30-isaacsim", "revision", "isaacsim", REV["isaacsim"]),
               ("s40-isaaclab", "revision", "isaaclab", REV["isaaclab"]),
               ("s50-containers", "revision", "containers", REV["containers"]),
               ("s60-pai", "revision", "pai", REV["pai"]), ("s70-owner-trees", "always", "", "a6a6a6a6a6a6a6a6"),
               ("s90-verify", "always", "", "a4a4a4a4a4a4a4a4"),
               ("s99-finish", "finally", "", "a5a5a5a5a5a5a5a5")]
P_RUN = {"type": "String", "default": "manual", "interpolationType": "ENV_VAR",
         "allowedPattern": "^[a-z0-9][a-z0-9-]{2,62}$"}
SETUP_PARAMETERS = {
    "RunId": P_RUN,
    "Stages": {"type": "String", "default": "all", "interpolationType": "ENV_VAR",
               "allowedPattern": "^(all|[a-z]{3,12}(,[a-z]{3,12}){0,5})$"},
    "Mode": {"type": "String", "default": "install", "interpolationType": "ENV_VAR",
             "allowedValues": ["install", "repair", "bake"]},
    "Smoke": {"type": "String", "default": "no", "interpolationType": "ENV_VAR", "allowedValues": ["no", "yes"]},
    "AcceptEula": {"type": "String", "default": "no", "interpolationType": "ENV_VAR", "allowedValues": ["no", "yes"]},
}
ADDON_PARAMETERS = {"RunId": P_RUN, "Mode": {"type": "String", "default": "install", "interpolationType": "ENV_VAR",
                                             "allowedValues": ["install", "repair", "remove"]}}
TOOLS_PARAMETER = {"type": "String", "default": "default", "interpolationType": "ENV_VAR",
                   "allowedPattern": "^(default|[a-z0-9-]{2,24}(,[a-z0-9-]{2,24}){0,9})$"}
EXECUTING = ("Pending", "InProgress", "Delayed", "Cancelling")
_MODELS = botocore.session.get_session()


# ----------------------------------------------------------------------------------------------------- fakes

def client_error(code, message="", operation="Operation"):
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


class Checked:
    """Records every call and validates its parameters against botocore's model of the service."""

    service = ""

    def __init__(self):
        model = _MODELS.get_service_model(self.service)
        self._shapes = {xform_name(op): model.operation_model(op).input_shape for op in model.operation_names}
        self.calls = []
        self.errors = {}

    def _record(self, operation, params):
        report = ParamValidator().validate(params, self._shapes[operation])
        assert not report.has_errors(), report.generate_report()
        self.calls.append((operation, copy.deepcopy(params)))
        queue = self.errors.get(operation)
        if queue:
            error = queue.pop(0) if len(queue) > 1 else queue[0]
            if error is not None:
                raise error

    def ops(self):
        return [op for op, _ in self.calls]


def runtime(doc, kind, release, steps):
    """The document's runtime block (render.py): release, revisions and the expected stage revisions."""
    expect = " ".join(f"{stage}={rev}" for _, k, stage, rev in steps if k == "revision")
    return "\n".join([
        f"PAI_RELEASE='{release}' PAI_DOC='{doc}' PAI_KIND='{kind}'",
        f"PAI_TARGET_RULE='desktop' PAI_DOC_REV='{DOC_REV}' PAI_PRELUDE_REV='abcdefabcdefabcd'",
        f"PAI_SETUP_REV='{DOC_REV}' PAI_PARAMS='RunId'",
        f"PAI_STAGES_ALL='{' '.join(REV)}' PAI_STEPS='{' '.join(s[0] for s in steps)}'",
        f"PAI_EXPECT='{expect}'", "PAI_EXPECT_ADDONS='ros2=a0a0a0a0a0a0a0a1'",
        "readonly PAI_RELEASE PAI_DOC PAI_KIND PAI_TARGET_RULE PAI_DOC_REV PAI_PRELUDE_REV PAI_SETUP_REV PAI_EXPECT"])


def script(doc, kind, steps, index, release=3):
    name, step_kind, stage, rev = steps[index]
    head = ["#!/bin/bash",
            f"readonly PAI_STEP='{name}' PAI_STEP_KIND='{step_kind}' PAI_STAGE='{stage}' PAI_STAGE_REV='{rev}' "
            "PAI_REQUIRES='' PAI_GPU_STEP='0' PAI_LIB_REV='abcdabcdabcdabcd'"]
    if step_kind == "op":
        return "\n".join(head + [runtime(doc, kind, release, steps), "pai_op"])
    if index == 0:
        head.append(f"IFS= read -r -d '' PAI_RUNTIME <<'PAI-RUNTIME-END' || true\n{runtime(doc, kind, release, steps)}"
                    "\nPAI-RUNTIME-END\neval \"$PAI_RUNTIME\"")
    return "\n".join(head + ['PAI_STAGE="$1"', "pai_stage_begin", "pai_stage_end"])


def plugin_of(step):
    """The Run Command plugin (SSM step name, also in the log stream name) of a PAI step."""
    return str(step).replace("-", "_")


def command_document(key, steps, parameters, release=3):
    kind = "setup" if key == "setup" else "addon" if key.startswith("addon-") else "op"
    return {"schemaVersion": "2.2", "description": f"PAI desktop {key} for EDH cluster <cluster_id>",
            "parameters": copy.deepcopy(parameters),
            # Run Command step names use underscores, as the renderer writes them (step s20-base is plugin s20_base).
            "mainSteps": [{"action": "aws:runShellScript", "name": step[0].replace("-", "_"),
                           "precondition": {"StringEquals": ["platformType", "Linux"]},
                           "inputs": {"timeoutSeconds": "600", "runCommand": [script(key, kind, steps, i, release)],
                                      **({"finallyStep": True} if step[1] == "finally" else {})}}
                          for i, step in enumerate(steps)]}


def addon_steps(key):
    return [("s00-prepare", "always", "", "a6a6a6a6a6a6a6a6"), ("s10-check", "always", "", "a7a7a7a7a7a7a7a7"),
            (f"s20-{key}", "addon", "", "a0a0a0a0a0a0a0a1"), ("s99-finish", "finally", "", "a8a8a8a8a8a8a8a8")]


def op_steps(name):
    return [(name, "op", "", "a9a9a9a9a9a9a9a9")]


def default_documents(release=3):
    logs_params = {"Step": {"type": "String", "default": "s99-finish", "interpolationType": "ENV_VAR",
                            "allowedValues": [s[0] for s in SETUP_STEPS]},
                   "RunId": {**P_RUN, "default": "last", "allowedPattern": "^(last|[a-z0-9][a-z0-9-]{2,62})$"},
                   "Lines": {"type": "String", "default": "200", "interpolationType": "ENV_VAR",
                             "allowedPattern": "^[1-9][0-9]{0,2}$"}}
    docs = {
        "setup": command_document("setup", SETUP_STEPS, SETUP_PARAMETERS, release),
        "status": command_document("status", op_steps("status"), {}, release),
        "cancel": command_document("cancel", op_steps("cancel"),
                                   {"RunId": {**P_RUN, "default": "current",
                                              "allowedPattern": "^(current|[a-z0-9][a-z0-9-]{2,62})$"}}, release),
        "logs": command_document("logs", op_steps("logs"), logs_params, release),
        "addon-ros2": command_document("addon-ros2", addon_steps("ros2"), ADDON_PARAMETERS, release),
        "addon-docker": command_document("addon-docker", addon_steps("docker"), ADDON_PARAMETERS, release),
        "addon-tools": command_document("addon-tools", addon_steps("tools"),
                                        {**ADDON_PARAMETERS, "Tools": TOOLS_PARAMETER}, release),
    }
    return {f"{PREFIX}-{key}": content for key, content in docs.items()}


def settings_value(**changes):
    keys = ("setup", "status", "cancel", "logs", "addon-ros2", "addon-docker", "addon-tools")
    value = {"schema": "pai.edh.desktop-software/1", "cluster_id": CLUSTER, "release": 3, "min_release": 3,
             "setup_revision": DOC_REV, "log_group": LOG_GROUP,
             "documents": {k: {"name": f"{PREFIX}-{k}", "version": "3"} for k in keys},
             "addons": ["ros2", "docker", "tools"], "tools": ["kubectl", "nvtop"],
             "stages": ["base", "isaacsim", "isaaclab", "containers", "pai"],
             "estimates": {"stages": {"isaacsim": {"download_gb": 8}}},
             "options": {"run_command_reads": True, "cancel_command": False}}
    value.update(changes)
    return value


def status_line(state="done", reason="", installed=None, states=None, gpu=True, free=182, job=None, last=None):
    """The status document's line as edh-on-aws/desktop/lib/status.py prints it."""
    stages = {}
    for stage, rev in REV.items():
        have = (installed or {}).get(stage, "")
        stages[stage] = {"expected": rev, "installed": have, "at": "",
                         "state": (states or {}).get(stage, "missing" if not have else "done" if have == rev
                                                     else "stale")}
    return json.dumps({
        "schema": "pai.desktop.status/1", "at": "2026-12-14T09:00:00Z", "instance": IID, "on": "desktop",
        "cluster": CLUSTER, "owner": "jdoe", "documents": {"release": 3, "setup_rev": DOC_REV, "high_water_release": 3},
        "edh": {"state": state, "reason": reason, "version": "26.11.0"},
        "gpu": ({"present": True, "driver": "595.58.03", "min_major": 580, "tested_branch": 595, "ok": True} if gpu
                else {"present": False, "driver": "", "min_major": 580, "tested_branch": 595, "ok": None}),
        "kernel": {"running": "6.17.0-1020-aws", "newest_installed": "6.17.0-1020-aws", "guard": "ok",
                   "metas_held": "yes", "unattended_upgrade": "1"},
        "disk": {"root_free_gb": free, "owner_cache_gb": 3}, "stages": stages,
        "addons": {"ros2": {"expected": "a0a0a0a0a0a0a0a1", "installed": "", "at": "", "state": "missing"}},
        "job": job or {}, "queue": [],
        "last": last or {"run": "", "doc": "", "result": "", "failed_step": "", "reason": "", "at": ""}},
        separators=(",", ":"))


def summary_line(run_id, result="ok", stages=None, failed_step=None, reason=None):
    """The finish step's line as edh-on-aws/desktop/lib/status.py prints it."""
    nxt = {"ok": "Open a new terminal, or sign out and in, to get the new commands.",
           "failed": "Fix the reason above, then run the same command again: finished stages are skipped.",
           "cancelled": "Run the same command again to resume: finished stages are skipped."}.get(result, "")
    return json.dumps({"pai": "desktop-finish", "doc": "setup", "run": run_id, "result": result, "release": 3,
                       "stages": stages or {s: "ok" for s in REV}, "failed_step": failed_step or "",
                       "reason": reason or "", "duration_s": 2820, "next": nxt}, separators=(",", ":"))


def plugin(name, status, rc=None, details=None):
    return {"name": name, "status": status, "rc": rc, "details": details}


def frame(status, plugins, details=None, logs=None, outputs=None):
    return {"Status": status, "StatusDetails": details or status, "plugins": plugins, "logs": logs or {},
            "outputs": outputs or {}}


def frames_for(steps, run_id, *, fail=None, rc=1, output="", step_status="Failed", status="Failed", details=None,
               progress=None, result=None):
    """Three snapshots of a command: started, half way (with progress lines), ended."""
    names = [s[0] for s in steps]
    finish = names[-1]
    stop = names.index(fail) if fail else len(names) // 2
    mid = min(len(names) // 2, stop)
    first = frame("InProgress", [plugin(n, "InProgress" if i == 0 else "Pending") for i, n in enumerate(names)],
                  logs={names[0]: [f"run {run_id}: preparing"]})
    middle = frame("InProgress", [plugin(n, "Success" if i < mid else "InProgress" if i == mid else "Pending")
                                  for i, n in enumerate(names)],
                   logs={names[mid]: progress or ["PAI-PROGRESS isaacsim 6.1/7.9 GB download"]})
    if fail is None:
        last = frame("Success", [plugin(n, "Success", 0) for n in names],
                     outputs={finish: summary_line(run_id, result=result or "ok")})
    else:
        last = frame(status, [plugin(n, step_status if n == fail else "Success", rc if n == fail else 0)
                              for n in names], details=details,
                     outputs={finish: summary_line(run_id, result=result or "failed", failed_step=fail),
                              fail: output})
    return [first, middle, last]


class FakeSsm(Checked):
    service = "ssm"

    def __init__(self, clock, logs):
        super().__init__()
        self.clock, self.logs = clock, logs
        self.parameters = {PARAMETER: json.dumps(settings_value())}
        self.documents = default_documents()
        self.described = {}     # name -> DescribeDocument overrides
        self.shared = set()     # document names shared with other accounts
        self.commands = []
        self.frames = {}
        self.served = {}
        self.scripts = {}
        self.status_answers = [status_line(installed=dict(REV))]
        self.sends = []         # (time, key, keys of the PAI commands in flight at that moment)
        self._n = 0

    # helpers
    def now(self):
        return BASE_TIME + timedelta(seconds=self.clock.t)

    def key_of(self, name):
        return name[len(PREFIX) + 1:] if name.startswith(PREFIX + "-") else name

    def status_of(self, cid):
        served = self.served.get(cid)
        return served["Status"] if served else "Pending"

    def executing(self):
        return [c for c in self.commands if self.status_of(c["CommandId"]) in EXECUTING]

    def sent(self, key=None):
        return [p for op, p in self.calls if op == "send_command"
                and (key is None or self.key_of(p["DocumentName"]) == key)]

    def sent_keys(self):
        return [self.key_of(p["DocumentName"]) for p in self.sent()]

    def add_command(self, key, frames, status="InProgress", run_id="pai-20261214080000-aaaaaa", requested=None):
        """A command that another pai process (or this desktop's owner earlier) sent."""
        self._n += 1
        cid = f"c0de{self._n:04x}-aaaa-4bbb-8ccc-dddd0000{self._n:04x}"
        self.commands.append({"CommandId": cid, "DocumentName": f"{PREFIX}-{key}", "DocumentVersion": "3",
                              "Comment": f"pai edh install {run_id} {key}", "Parameters": {"RunId": [run_id]},
                              "InstanceIds": [IID], "RequestedDateTime": requested or self.now() - timedelta(minutes=5)})
        self.frames[cid] = list(frames)
        self.served[cid] = frame(status, [])
        return cid

    def script(self, key, command):
        run_id = (command["Parameters"].get("RunId") or ["manual"])[0]
        if key in self.scripts:
            return self.scripts[key](command)
        if key == "status":
            answer = self.status_answers.pop(0) if len(self.status_answers) > 1 else self.status_answers[0]
            if isinstance(answer, list):
                return answer
            return [frame("Success", [plugin("status", "Success", 0)], outputs={"status": answer})]
        if key == "setup":
            return frames_for(SETUP_STEPS, run_id)
        if key.startswith("addon-"):
            return frames_for(addon_steps(key[6:]), run_id)
        if key == "cancel":
            # As lib/ops.py: "current" is the job that holds the lease (here the oldest one on the desktop); the
            # desktop knows nothing of commands SSM has not delivered yet.
            on_desktop = [c for c in self.executing() if self.key_of(c["DocumentName"]) not in ("status", "cancel", "logs")
                          and self.status_of(c["CommandId"]) != "Pending"]
            wanted = run_id
            if run_id == "current":
                wanted = (on_desktop[0]["Parameters"].get("RunId") or [""])[0] if on_desktop else ""
            stopped = [c for c in on_desktop if (c["Parameters"].get("RunId") or [""])[0] == wanted] if wanted else []
            for other in stopped:
                self.frames[other["CommandId"]] = [frame("Cancelled", [plugin("s30-isaacsim", "Cancelled", 143)])]
            if stopped:
                answer = {"cancelled": True, "run": wanted, "state": "running", "detail": "stopping step s30-isaacsim"}
            else:
                answer = {"cancelled": False, "run": wanted, "state": "none",
                          "detail": f"run {wanted} is not known on this desktop" if wanted
                          else "no PAI job is running or waiting on this desktop"}
            return [frame("Success", [plugin("cancel", "Success", 0)], outputs={"cancel": json.dumps(answer)})]
        if key == "logs":
            text = json.dumps({"run": "pai-20261214080000-aaaaaa", "step": "s99-finish"}) + "\nline one\nline two\n"
            return [frame("Success", [plugin("logs", "Success", 0)], outputs={"logs": text})]
        raise AssertionError(f"no script for {key}")

    def _invocation(self, cid, current):
        command = next(c for c in self.commands if c["CommandId"] == cid)
        plugins = []
        for p in current["plugins"]:
            item = {"Name": p["name"].replace("-", "_"), "Status": p["status"], "StatusDetails": p["details"] or p["status"],
                    "Output": current["outputs"].get(p["name"], "")[:2500]}
            if p["status"] != "Pending":
                item["ResponseStartDateTime"] = self.now() - timedelta(seconds=40)
            if p["status"] in ("Success", "Failed", "TimedOut", "Cancelled"):
                item["ResponseFinishDateTime"] = self.now() - timedelta(seconds=4)
                item["ResponseCode"] = p["rc"] if p["rc"] is not None else (0 if p["status"] == "Success" else -1)
            plugins.append(item)
        return {"CommandId": cid, "InstanceId": command["InstanceIds"][0], "DocumentName": command["DocumentName"],
                "Status": current["Status"], "StatusDetails": current["StatusDetails"], "CommandPlugins": plugins,
                "RequestedDateTime": command["RequestedDateTime"], "Comment": command["Comment"]}

    # the SSM API
    def get_parameter(self, **params):
        self._record("get_parameter", params)
        if params["Name"] not in self.parameters:
            raise client_error("ParameterNotFound", "", "GetParameter")
        return {"Parameter": {"Name": params["Name"], "Type": "String", "Value": self.parameters[params["Name"]]}}

    def get_document(self, **params):
        self._record("get_document", params)
        if params["Name"] not in self.documents:
            raise client_error("InvalidDocument", "The specified document does not exist.", "GetDocument")
        return {"Name": params["Name"], "Content": json.dumps(self.documents[params["Name"]]), "Status": "Active",
                "DocumentVersion": "3", "DocumentFormat": "JSON", "DocumentType": "Command"}

    def describe_document(self, **params):
        self._record("describe_document", params)
        if params["Name"] not in self.documents:
            raise client_error("InvalidDocument", "", "DescribeDocument")
        return {"Document": {"Name": params["Name"], "Status": "Active", "DefaultVersion": "3", "LatestVersion": "3",
                             **self.described.get(params["Name"], {})}}

    def describe_document_permission(self, **params):
        self._record("describe_document_permission", params)
        shared = ["all"] if params["Name"] in self.shared else []
        return {"AccountIds": shared, "AccountSharingInfoList": []}

    def send_command(self, **params):
        self._record("send_command", params)
        key = self.key_of(params["DocumentName"])
        self.sends.append((self.clock.t, key, [self.key_of(c["DocumentName"]) for c in self.executing()]))
        self._n += 1
        cid = f"c0de{self._n:04x}-aaaa-4bbb-8ccc-dddd0000{self._n:04x}"
        command = {"CommandId": cid, "DocumentName": params["DocumentName"],
                   "DocumentVersion": params.get("DocumentVersion"), "Comment": params.get("Comment", ""),
                   "Parameters": params.get("Parameters", {}), "InstanceIds": params["InstanceIds"],
                   "RequestedDateTime": self.now()}
        self.commands.append(command)
        self.frames[cid] = list(self.script(key, command))
        self.served[cid] = None
        return {"Command": {"CommandId": cid, "DocumentName": params["DocumentName"], "Status": "Pending"}}

    def list_command_invocations(self, **params):
        self._record("list_command_invocations", params)
        cid = params["CommandId"]
        if cid not in self.frames:
            return {"CommandInvocations": []}
        frames = self.frames[cid]
        current = frames.pop(0) if len(frames) > 1 else frames[0]
        if callable(current):
            current = current()
        self.served[cid] = current
        if not current.get("_logged"):
            current["_logged"] = True
            for step, lines in current["logs"].items():
                self.logs.append(f"{cid}/{params['InstanceId']}/{plugin_of(step)}/stdout", lines)
            for step, text in current["outputs"].items():
                if self.logs.mirror_outputs:
                    self.logs.append(f"{cid}/{params['InstanceId']}/{plugin_of(step)}/stdout", text.splitlines())
        return {"CommandInvocations": [self._invocation(cid, current)]}

    def get_command_invocation(self, **params):
        self._record("get_command_invocation", params)
        current = self.served.get(params["CommandId"])
        if current is None:
            raise client_error("InvocationDoesNotExist", "", "GetCommandInvocation")
        names = [p["name"].replace("-", "_") for p in current["plugins"]]  # Run Command plugin names
        name = params.get("PluginName") or (names[0] if names else "")
        if names and name not in names:
            raise client_error("InvalidPluginName", "", "GetCommandInvocation")
        return {"CommandId": params["CommandId"], "InstanceId": params["InstanceId"], "PluginName": name,
                "Status": current["Status"], "StandardOutputContent": current["outputs"].get(name.replace("_", "-"), "")}

    def list_commands(self, **params):
        self._record("list_commands", params)
        filters = {f["key"]: f["value"] for f in params.get("Filters", [])}
        out = []
        for command in reversed(self.commands):
            status = self.status_of(command["CommandId"])
            if params.get("InstanceId") and params["InstanceId"] not in command["InstanceIds"]:
                continue
            if filters.get("ExecutionStage") == "Executing" and status not in EXECUTING:
                continue
            if "DocumentName" in filters and command["DocumentName"] != filters["DocumentName"]:
                continue
            if "InvokedAfter" in filters:
                after = datetime.strptime(filters["InvokedAfter"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                if not command["RequestedDateTime"] > after:
                    continue
            out.append({"CommandId": command["CommandId"], "DocumentName": command["DocumentName"],
                        "Comment": command["Comment"], "Parameters": command["Parameters"],
                        "InstanceIds": command["InstanceIds"], "Status": status, "StatusDetails": status,
                        "RequestedDateTime": command["RequestedDateTime"]})
        return {"Commands": out[:params.get("MaxResults", 50)]}

    def cancel_command(self, **params):
        self._record("cancel_command", params)
        self.frames[params["CommandId"]] = [frame("Cancelled", [])]
        return {}


class FakeLogs(Checked):
    service = "logs"

    def __init__(self):
        super().__init__()
        self.streams = {}
        self.mirror_outputs = False  # also write step outputs to the log group (as SSM's CloudWatch output does)
        self.retention = 90

    def append(self, stream, lines):
        self.streams.setdefault(stream, []).extend(lines)

    def get_log_events(self, **params):
        self._record("get_log_events", params)
        events = self.streams.get(params["logStreamName"])
        if events is None:
            raise client_error("ResourceNotFoundException", "The specified log stream does not exist.",
                               "GetLogEvents")
        limit = params.get("limit", 10000)
        token = params.get("nextToken")
        if token:
            start = int(token.split("/")[1])
            chosen = events[start:start + limit]
            end = start + len(chosen)
        else:
            chosen, end = events[-limit:], len(events)
        return {"events": [{"timestamp": 0, "message": m, "ingestionTime": 0} for m in chosen],
                "nextForwardToken": f"f/{end}", "nextBackwardToken": "b/0"}

    def describe_log_streams(self, **params):
        self._record("describe_log_streams", params)
        prefix = params.get("logStreamNamePrefix", "")
        return {"logStreams": [{"logStreamName": n} for n in sorted(self.streams) if n.startswith(prefix)]}

    def describe_log_groups(self, **params):
        self._record("describe_log_groups", params)
        return {"logGroups": [{"logGroupName": LOG_GROUP, "retentionInDays": self.retention}]}


class FakeSts(Checked):
    service = "sts"

    def __init__(self, arn):
        super().__init__()
        self.arn = arn

    def get_caller_identity(self, **params):
        self._record("get_caller_identity", params)
        return {"UserId": "AROAEXAMPLEID:jdoe", "Account": "111122223333", "Arn": self.arn}


class FakeSession:
    def __init__(self, clock, method="sso", arn=USER_ARN, region="eu-west-1"):
        self.region_name, self.method = region, method
        self.logs = FakeLogs()
        self.ssm = FakeSsm(clock, self.logs)
        self.sts = FakeSts(arn)
        self.credential_reads = 0

    def get_credentials(self):
        self.credential_reads += 1
        return None if self.method is None else SimpleNamespace(method=self.method)

    def client(self, service, **kwargs):
        return {"ssm": self.ssm, "logs": self.logs, "sts": self.sts}[service]

    def calls(self):
        return [(name, op) for name, fake in (("sts", self.sts), ("ssm", self.ssm), ("logs", self.logs))
                for op in fake.ops()]

    def settings(self, **changes):
        self.ssm.parameters[PARAMETER] = json.dumps(settings_value(**changes))


@pytest.fixture
def clock(isolated, monkeypatch):
    monkeypatch.setattr(cmd_install, "_sleep", isolated.sleep)
    monkeypatch.setattr(cmd_install, "_now", isolated.now)
    monkeypatch.setattr(cmd_install, "_utcnow", lambda: BASE_TIME + timedelta(seconds=isolated.t))
    monkeypatch.setattr(cmd_install, "_interactive", lambda: False)
    monkeypatch.setattr(cmd_install, "_terminal", lambda: False)
    return isolated


@pytest.fixture
def aws(clock):
    return FakeSession(clock)


def invoke(fake, session, *args, settings=None, imds=None, input=None):
    obj = {"settings": settings or make_settings(), "client": fake, "aws_session": session, "imds": imds}
    return CliRunner().invoke(edh_cmd.edh_group, list(args), obj=obj, input=input, catch_exceptions=False)


def install(fake, session, *args, **kwargs):
    return invoke(fake, session, "desktop", "install", *args, **kwargs)


def envelope(result):
    return json.loads(result.stdout)


def jsonl(result):
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


HERE = {"instance_id": IID, "region": "eu-west-1", "cluster_id": CLUSTER, "node_type": "dcv_node",
        "session_uuid": U1}


# ----------------------------------------------------------------------------------------------- registration

def test_install_is_a_desktop_subcommand_without_a_reboot_option():
    result = CliRunner().invoke(edh_cmd.edh_group, ["desktop", "--help"])
    assert "install" in result.stdout
    text = CliRunner().invoke(edh_cmd.edh_group, ["desktop", "install", "--help"]).stdout
    for flag in ("--addons", "--stages", "--repair", "--smoke", "--accept-eula", "--start", "--dry-run", "--no-wait",
                 "--watch", "--timeout", "--status", "--follow", "--cancel", "--run", "--logs", "--remove-addon",
                 "--yes", "--json"):
        assert flag in text
    assert "--allow-reboot" not in text


def test_the_module_does_not_import_boto3():
    code = "import sys, pai.commands.edh, pai.edh.cmd_install; print('boto3' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_required_scopes_are_allowed_by_the_user_scope_document():
    permissions = cmd_doctor.scope_document()
    for endpoints in cmd_install.REQUIRED_SCOPES.values():
        for method, path in endpoints:
            assert cmd_doctor.scope_allows(permissions, method, path), (method, path)
    assert any("desktop install" in name for name in cmd_doctor.command_scopes())


# ----------------------------------------------------------------------------------------------- happy path

def test_install_sends_one_setup_at_the_default_version_and_watches_it(aws, clock):
    fake = base_edh()
    result = install(fake, aws, "isaac01", "--watch")
    assert result.exit_code == 0, result.stderr
    assert aws.ssm.sent_keys() == ["status", "setup"]
    request = aws.ssm.sent("setup")[0]
    assert request["DocumentName"] == f"{PREFIX}-setup" and request["DocumentVersion"] == "$DEFAULT"
    assert request["InstanceIds"] == [IID] and request["MaxConcurrency"] == "1" and request["MaxErrors"] == "0"
    assert request["TimeoutSeconds"] == 1800
    assert request["CloudWatchOutputConfig"] == {"CloudWatchLogGroupName": LOG_GROUP, "CloudWatchOutputEnabled": True}
    assert not {"ServiceRoleArn", "OutputS3BucketName", "OutputS3KeyPrefix", "NotificationConfig", "Targets"} & set(request)
    run_id = request["Parameters"]["RunId"][0]
    assert cmd_install.RUN_ID_RE.fullmatch(run_id) and run_id.startswith("pai-20261214")
    assert {k: v[0] for k, v in request["Parameters"].items() if k != "RunId"} == {
        "Stages": "all", "Mode": "install", "Smoke": "no", "AcceptEula": "no"}
    assert len(request["Comment"]) <= 100 and request["Comment"] == f"pai edh install {run_id} setup@{DOC_REV}"
    assert "jdoe" not in request["Comment"]
    status = aws.ssm.sent("status")[0]
    assert status["TimeoutSeconds"] == 60 and status["Parameters"] == {} and status["DocumentVersion"] == "$DEFAULT"
    assert "Plan (setup revision d0c0d0c0d0c0d0c1):" in result.stderr
    assert "EDH setup on the desktop: finished." in result.stderr
    assert "running   download 6.1 of 7.9 GB" in result.stderr
    assert "prepare" in result.stderr and "finish" in result.stderr
    assert "Done in" in result.stdout and "isaacsim    ok" in result.stdout
    # Only the caller's own read and run calls; no EC2, no instance information, no other document.
    assert {op for _, op in aws.calls()} <= {"get_caller_identity", "get_parameter", "get_document", "list_commands",
                                             "send_command", "list_command_invocations", "get_command_invocation",
                                             "get_log_events"}
    assert [c["method"] for c in fake.calls] == ["GET"] * len(fake.calls)


def test_the_plan_marks_stale_and_missing_stages(aws):
    aws.ssm.status_answers = [status_line(installed={"base": REV["base"], "isaacsim": OLD_REV},
                                          states={"isaaclab": "failed"})]
    result = install(base_edh(), aws, "isaac01", "--watch")
    assert result.exit_code == 0, result.stderr
    lines = {line.split()[0]: line for line in result.stderr.splitlines() if line.startswith("  ")}
    assert "up to date" in lines["base"]
    assert "out of date" in lines["isaacsim"] and "download about 8 GB" in lines["isaacsim"]
    assert "failed earlier" in lines["isaaclab"] and "not installed" in lines["containers"]


def test_json_is_one_envelope_and_watch_json_is_one_line_per_event(aws, clock):
    result = install(base_edh(), aws, "isaac01", "--json")
    assert result.exit_code == 0, result.stderr
    doc = envelope(result)
    assert doc["schema"] == "pai.edh/v1" and doc["command"] == "desktop.install" and doc["ok"]
    data = doc["data"]
    assert data["result"] == "running" and data["instance_id"] == IID and data["command_id"]
    assert data["document"] == {"key": "setup", "name": f"{PREFIX}-setup", "version": "$DEFAULT"}
    assert data["log_group"] == LOG_GROUP and data["plan"][0]["stage"] == "base"
    session = FakeSession(clock)
    result = install(base_edh(), session, "isaac01", "--json", "--watch")
    assert result.exit_code == 0, result.stderr
    events = jsonl(result)
    kinds = [e["data"].get("event") for e in events]
    assert kinds[0] == "plan" and "sent" in kinds and "step" in kinds and "progress" in kinds
    assert events[-1]["ok"] and events[-1]["data"]["result"] == "ok"
    assert all(e["schema"] == "pai.edh/v1" for e in events)


def test_repair_of_one_stage_sends_mode_repair_for_that_stage_only(aws):
    """`--repair --stages isaacsim` re-extracts Isaac Sim on the desktop; the stage itself then clears the isaaclab
    stage's marker (the new tree lacks Isaac Lab's links), so the status shows Isaac Lab as needing the next install
    (edh-on-aws/desktop/stages/30-isaacsim.sh)."""
    result = install(base_edh(), aws, "isaac01", "--repair", "--stages", "isaacsim", "--no-wait")
    assert result.exit_code == 0, result.stderr
    parameters = aws.ssm.sent("setup")[0]["Parameters"]
    assert parameters["Mode"] == ["repair"] and parameters["Stages"] == ["isaacsim"]


def test_no_wait_returns_the_handle_and_sends_the_setup_only(aws):
    result = install(base_edh(), aws, "isaac01", "--no-wait", "--addons", "ros2,docker", "--json")
    assert result.exit_code == 0, result.stderr
    assert aws.ssm.sent_keys() == ["status", "setup"]
    data = envelope(result)["data"]
    assert data["result"] == "running" and data["addons_not_sent"] == ["ros2", "docker"]
    assert any("sends the setup only" in w for w in envelope(result)["warnings"])


def test_addons_are_sent_one_at_a_time_after_the_setup(aws):
    result = install(base_edh(), aws, "isaac01", "--watch", "--addons", "ros2,tools:kubectl,nvtop")
    assert result.exit_code == 0, result.stderr
    assert aws.ssm.sent_keys() == ["status", "setup", "addon-ros2", "addon-tools"]
    for _, key, in_flight in aws.ssm.sends:
        assert len(in_flight) <= 1 and (key == "status" or not in_flight), (key, in_flight)
    tools = aws.ssm.sent("addon-tools")[0]["Parameters"]
    assert tools["Tools"] == ["kubectl,nvtop"] and tools["Mode"] == ["install"]
    assert "add-on ros2" in result.stdout and "add-on tools" in result.stdout


def test_an_addon_failure_is_reported_and_the_others_still_run(aws):
    aws.ssm.scripts["addon-ros2"] = lambda c: frames_for(addon_steps("ros2"), "x", fail="s10-check", rc=69,
                                                         output="FATAL: the setup's base stage is missing")
    result = install(base_edh(), aws, "isaac01", "--watch", "--addons", "ros2,docker", "--json")
    assert result.exit_code == 5
    assert aws.ssm.sent_keys() == ["status", "setup", "addon-ros2", "addon-docker"]
    doc = jsonl(result)[-1]
    assert doc["error"]["kind"] == "missing-prerequisite"
    assert [(a["key"], a["result"]) for a in doc["data"]["addons"]] == [("ros2", "failed"), ("docker", "ok")]


# ----------------------------------------------------------------------------------------------- ownership

@pytest.mark.parametrize("args", [["nosuch"], ["--uuid", U_FOREIGN]])
def test_a_desktop_that_is_not_yours_stops_before_any_aws_call(aws, args):
    result = install(base_edh(), aws, *args, "--watch")
    assert result.exit_code == 4
    assert aws.calls() == [] and aws.credential_reads == 0


def test_name_and_uuid_that_disagree_are_a_usage_error(aws):
    result = install(base_edh(), aws, "review01", "--uuid", U1)
    assert result.exit_code == 2 and aws.calls() == []


def test_on_the_desktop_the_instance_metadata_names_it_and_your_list_confirms_it(aws):
    fake = base_edh()
    result = install(fake, aws, "--watch", imds=dict(HERE))
    assert result.exit_code == 0, result.stderr
    assert fake.calls[0]["params"] == {"is_active": "true", "session_uuid": U1}
    assert aws.ssm.sent("setup")[0]["InstanceIds"] == [IID]
    assert "aws sso logout" in result.stderr  # the reminder about a sign-in cached in the shared home


@pytest.mark.parametrize("change", [{"session_uuid": U_FOREIGN}, {"cluster_id": "edh-other"},
                                    {"instance_id": "i-0123456789abcdef0"}])
def test_on_the_desktop_another_owner_cluster_or_instance_is_refused(aws, change):
    fake = FakeEdh().on("GET", LIST, lambda params=None, **_: {k: v for k, v in desktops().items()
                                                               if k == (params or {}).get("session_uuid")})
    fake.on("GET", STATE, {})
    result = install(fake, aws, imds={**HERE, **change})
    assert result.exit_code == 4 and aws.calls() == []


def test_without_a_name_off_a_desktop_is_a_usage_error(aws):
    result = install(base_edh(), aws, imds=None)
    assert result.exit_code == 2 and "name the desktop" in result.stderr


@pytest.mark.parametrize("change,word", [({"os_family": "windows"}, "windows"),
                                         ({"instance_base_os": "amazonlinux2023"}, "amazonlinux2023"),
                                         ({"ami_arch": "arm64"}, "arm64")])
def test_desktops_that_are_not_ubuntu_x86_64_are_refused(aws, change, word):
    fake = base_edh()
    fake.on("GET", LIST, listing(u1=change))
    result = install(fake, aws, "isaac01")
    assert result.exit_code == 2 and word in result.stderr and aws.calls() == []


# ----------------------------------------------------------------------------------------------- credentials

def test_missing_or_expired_aws_credentials_exit_3(clock):
    session = FakeSession(clock, method=None)
    result = install(base_edh(), session, "isaac01", settings=make_settings(aws_profile="example-profile"))
    assert result.exit_code == 3 and "aws sso login --profile example-profile" in result.stderr
    session = FakeSession(clock)
    session.sts.errors["get_caller_identity"] = [client_error("ExpiredToken", "The security token has expired.")]
    result = install(base_edh(), session, "isaac01")
    assert result.exit_code == 3 and session.ssm.calls == []


@pytest.mark.parametrize("method,arn", [("iam-role", USER_ARN), ("env", INSTANCE_ARN)])
def test_the_shared_instance_role_never_runs_commands(clock, method, arn):
    session = FakeSession(clock, method=method, arn=arn)
    result = install(base_edh(), session, "isaac01", "--json")
    assert result.exit_code == 3
    doc = envelope(result)
    assert doc["error"]["kind"] == "shared-role" and "shared by every desktop" in doc["error"]["message"]
    assert session.ssm.calls == []


def test_an_expired_edh_token_exit_3_before_aws(aws):
    fake = FakeEdh().on("GET", LIST, EdhAuthError(401, "Unauthorized"))
    result = install(fake, aws, "isaac01")
    assert result.exit_code == 3 and aws.calls() == []


# ----------------------------------------------------------------------------------------------- discovery

def test_not_deployed_exit_4_with_the_one_time_setup_step(aws):
    aws.ssm.parameters.clear()
    result = install(base_edh(), aws, "isaac01")
    assert result.exit_code == 4 and "enable_desktop_software=true" in result.stderr
    assert aws.ssm.sent() == []


def test_the_settings_parameter_can_be_named_by_the_environment(aws, monkeypatch):
    aws.ssm.parameters = {"/team-ai/edh/desktop-software": aws.ssm.parameters[PARAMETER]}
    monkeypatch.setenv("PAI_EDH_DESKTOP_SOFTWARE_PARAMETER", "/team-ai/edh/desktop-software")
    result = install(base_edh(), aws, "isaac01", "--no-wait")
    assert result.exit_code == 0, result.stderr


@pytest.mark.parametrize("changes,code", [
    ({"cluster_id": "edh-other"}, 2),
    ({"schema": "pai.edh.desktop-software/2"}, 5),
    ({"documents": {"setup": {"name": "AWS-RunShellScript"}, "status": {"name": f"{PREFIX}-status"}}}, 5),
    ({"documents": {"setup": {"name": "physical-ai-dev-edh-edh-other-desktop-setup"},
                    "status": {"name": f"{PREFIX}-status"}}}, 5),
    ({"log_group": "bad group name"}, 5),
])
def test_settings_for_another_cluster_or_naming_other_documents_are_refused(aws, changes, code):
    aws.settings(**changes)
    result = install(base_edh(), aws, "isaac01")
    assert result.exit_code == code, result.stderr
    assert aws.ssm.sent() == [] and "get_document" not in aws.ssm.ops()


# ----------------------------------------------------------------------------------------------- authorization

def test_access_denied_from_send_command_exit_3_with_the_policy_hint(aws):
    aws.ssm.errors["send_command"] = [client_error("AccessDeniedException", "not authorized", "SendCommand")]
    result = install(base_edh(), aws, "isaac01", "--json")
    assert result.exit_code == 3
    error = envelope(result)["error"]
    assert error["kind"] == "access-denied" and "OP-A1" in error["hint"] and "owner scope" in error["hint"]


def test_an_invocation_that_ends_access_denied_exit_3(aws):
    aws.ssm.scripts["setup"] = lambda c: [frame("Failed", [plugin(s[0], "Pending") for s in SETUP_STEPS],
                                                details="AccessDenied")]
    result = install(base_edh(), aws, "isaac01", "--watch")
    assert result.exit_code == 3 and "may not run PAI documents" in result.stderr


# ----------------------------------------------------------------------------------------------- desktop states

def test_a_stopped_desktop_needs_start(aws):
    result = install(base_edh(), aws, "review01")
    assert result.exit_code == 8 and "--start" in result.stderr and aws.ssm.sent() == []


def test_start_starts_a_stopped_desktop_then_installs(clock):
    session = FakeSession(clock)
    fake = base_edh()
    states = iter(["stopped", "stopped", "pending", "running"])
    current = {"state": "stopped"}

    def state(params=None, **_):
        if fake.sent("PUT", cmd_desktop.P_START):
            current["state"] = next(states, "running")
        return {params["session_uuid"]: {"state": current["state"], "ssm_ping": "Online"}}
    fake.on("GET", STATE, state)
    fake.on("PUT", cmd_desktop.P_START, "Your virtual desktop is starting")
    result = install(fake, session, "review01", "--start", "--watch")
    assert result.exit_code == 0, result.stderr
    assert fake.sent("PUT", cmd_desktop.P_START)[0]["form"] == {"session_uuid": U2}
    assert session.ssm.sent("setup")[0]["InstanceIds"] == [IID2]


def test_an_agent_that_is_not_online_exit_8(aws):
    fake = base_edh()
    fake.on("GET", STATE, lambda params=None, **_: {params["session_uuid"]: {"state": "running",
                                                                            "ssm_ping": "ConnectionLost"}})
    result = install(fake, aws, "isaac01")
    assert result.exit_code == 8 and "egress" in result.stderr and aws.ssm.sent() == []


def test_an_unknown_instance_for_ssm_exit_8(aws):
    aws.ssm.errors["send_command"] = [client_error("InvalidInstanceId", "Instances not in a valid state")]
    result = install(base_edh(), aws, "isaac01")
    assert result.exit_code == 8


def test_the_install_waits_for_edh_then_sends_with_status_at_most_once_a_minute(aws):
    aws.ssm.status_answers = [status_line("waiting", "final reboot pending"), status_line("waiting", "stage 03"),
                              status_line(installed={})]
    result = install(base_edh(), aws, "isaac01", "--no-wait")
    assert result.exit_code == 0, result.stderr
    assert aws.ssm.sent_keys() == ["status", "status", "status", "setup"]
    times = [t for t, key, _ in aws.ssm.sends if key == "status"]
    assert all(b - a >= 60 for a, b in zip(times, times[1:]))
    assert "final reboot pending" in result.stderr and "stage 03" in result.stderr


def test_edh_setup_that_never_finishes_exit_6(aws):
    aws.ssm.status_answers = [status_line("waiting", "stage 02 running")]
    result = install(base_edh(), aws, "isaac01", "--json")
    assert result.exit_code == 6 and envelope(result)["error"]["kind"] == "edh-setup-pending"
    assert "setup" not in aws.ssm.sent_keys()


def test_a_desktop_that_never_answers_exit_8(aws):
    no_answer = [frame("TimedOut", [plugin("status", "Pending")], details="DeliveryTimedOut")]
    aws.ssm.status_answers = [no_answer]
    result = install(base_edh(), aws, "isaac01")
    assert result.exit_code == 8 and "does not answer" in result.stderr
    assert aws.ssm.sent_keys() == ["status", "status", "status"]


# ----------------------------------------------------------------------------------------------- concurrency

def test_a_running_setup_is_watched_instead_of_sending_another(aws):
    run_id = "pai-20261214080000-aaaaaa"
    aws.ssm.add_command("setup", frames_for(SETUP_STEPS, run_id))
    aws.ssm.status_answers = [status_line(installed=dict(REV), job={"run": run_id, "state": "running"})]
    result = install(base_edh(), aws, "isaac01", "--watch", "--json")
    assert result.exit_code == 0, result.stderr
    assert aws.ssm.sent_keys() == ["status"]  # the desktop confirms the run; no second setup
    data = jsonl(result)[-1]["data"]
    assert data["attached"] and data["run_id"] == run_id


def test_a_setup_that_ssm_still_shows_but_the_desktop_lost_is_not_attached_to(aws):
    run_id = "pai-20261214080000-aaaaaa"
    aws.ssm.add_command("setup", [frame("InProgress", [plugin("s30-isaacsim", "InProgress")])], run_id=run_id)
    aws.ssm.status_answers = [status_line(installed={"base": REV["base"]},
                                          job={"run": run_id, "state": "running", "stale": True})]
    result = install(base_edh(), aws, "isaac01", "--no-wait", "--json")
    assert result.exit_code == 0, result.stderr
    assert aws.ssm.sent_keys() == ["status", "setup"]
    assert any("does not run it" in w for w in envelope(result)["warnings"])


def test_two_pai_commands_in_flight_exit_8_without_sending_anything(aws):
    aws.ssm.add_command("addon-ros2", [frame("InProgress", [])])
    aws.ssm.add_command("addon-docker", [frame("InProgress", [])], status="Pending")
    result = install(base_edh(), aws, "isaac01", "--json")
    assert result.exit_code == 8 and envelope(result)["error"]["kind"] == "desktop-busy"
    assert aws.ssm.sent() == []


def test_one_addon_in_flight_still_allows_the_setup_to_queue(aws):
    aws.ssm.add_command("addon-ros2", [frame("InProgress", [])])
    result = install(base_edh(), aws, "isaac01", "--no-wait")
    assert result.exit_code == 0, result.stderr
    assert all(len(in_flight) <= 1 for _, _, in_flight in aws.ssm.sends)


def test_a_status_answer_from_another_pai_process_is_reused_within_a_minute(aws):
    cid = aws.ssm.add_command("status", [], status="Success", requested=aws.ssm.now() - timedelta(seconds=30))
    aws.ssm.served[cid] = frame("Success", [plugin("status", "Success", 0)],
                                outputs={"status": status_line(installed=dict(REV))})
    result = install(base_edh(), aws, "isaac01", "--no-wait")
    assert result.exit_code == 0, result.stderr
    assert aws.ssm.sent_keys() == ["setup"]


# ----------------------------------------------------------------------------------------------- Ctrl-C

def test_ctrl_c_while_watching_detaches_and_never_cancels(aws):
    def interrupt():
        raise KeyboardInterrupt

    run_id = "x"
    aws.ssm.scripts["setup"] = lambda c: [frames_for(SETUP_STEPS, run_id)[0], interrupt]
    result = install(base_edh(), aws, "isaac01", "--watch")
    assert result.exit_code == 1
    assert "Detached. The installation continues on the desktop." in result.stderr
    assert "--status --follow" in result.stderr and "--cancel" in result.stderr
    assert aws.ssm.sent_keys() == ["status", "setup"] and "cancel_command" not in aws.ssm.ops()


def test_ctrl_c_before_the_setup_is_sent_says_nothing_runs(aws, monkeypatch):
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(cmd_install.Installer, "prewait", interrupt)
    result = install(base_edh(), aws, "isaac01")
    assert result.exit_code == 1 and "nothing runs on isaac01" in result.stderr
    assert aws.ssm.sent() == []


# ----------------------------------------------------------------------------------------------- cancel

def test_cancel_sends_the_cancel_document_and_waits_for_the_run(aws):
    aws.ssm.add_command("setup", [frame("InProgress", [plugin("s30-isaacsim", "InProgress")])])
    result = install(base_edh(), aws, "isaac01", "--cancel", "--yes")
    assert result.exit_code == 0, result.stderr
    assert aws.ssm.sent_keys() == ["cancel"]
    assert aws.ssm.sent("cancel")[0]["Parameters"] == {"RunId": ["current"]}
    assert aws.ssm.sent("cancel")[0]["TimeoutSeconds"] == 60
    assert "stopping step s30-isaacsim" in result.stdout and "Cancelled" in result.stdout


def test_cancel_with_the_optional_grant_drops_an_undelivered_command(aws):
    run_id = "pai-20261214080000-bbbbbb"
    cid = aws.ssm.add_command("setup", [frame("Pending", [])], status="Pending", run_id=run_id)
    aws.settings(options={"cancel_command": True})
    result = install(base_edh(), aws, "isaac01", "--cancel", "--run", run_id, "--yes")
    assert result.exit_code == 0, result.stderr
    assert aws.ssm.sent("cancel")[0]["Parameters"] == {"RunId": [run_id]}
    assert ("cancel_command", {"CommandId": cid, "InstanceIds": [IID]}) in aws.ssm.calls


def test_cancel_without_the_grant_explains_the_delivery_window(aws):
    aws.ssm.add_command("setup", [frame("Pending", [])], status="Pending")
    result = install(base_edh(), aws, "isaac01", "--cancel", "--yes")
    assert result.exit_code == 0 and "30-minute delivery window" in result.stdout
    assert "cancel_command" not in aws.ssm.ops()


def test_cancel_without_a_run_waits_only_for_the_job_it_stopped(aws):
    running, waiting = "pai-20261214080000-aaaaaa", "pai-20261214080500-bbbbbb"
    aws.ssm.add_command("setup", [frame("InProgress", [plugin("s30-isaacsim", "InProgress")])], run_id=running,
                        requested=aws.ssm.now() - timedelta(minutes=10))
    # The second job waits for the lease on the desktop, and takes it as soon as the first one stops.
    aws.ssm.add_command("addon-ros2", [frame("InProgress", [plugin("s00-prepare", "InProgress")])], run_id=waiting)
    result = install(base_edh(), aws, "isaac01", "--cancel", "--yes", "--json")
    assert result.exit_code == 0, result.stderr
    data = envelope(result)["data"]
    assert data["run_id"] == running and [c["run_id"] for c in data["commands"]] == [running]
    assert data["commands"][0]["status"] == "Cancelled"
    # The job that took the lease next is stopped only when named.
    text = install(base_edh(), aws, "isaac01", "--cancel", "--run", waiting, "--yes").stdout
    assert f"addon-ros2 run {waiting}: Cancelled." in text


def test_cancel_names_the_next_job_and_how_to_stop_it(aws):
    running, waiting = "pai-20261214080000-aaaaaa", "pai-20261214080500-bbbbbb"
    aws.ssm.add_command("setup", [frame("InProgress", [plugin("s30-isaacsim", "InProgress")])], run_id=running,
                        requested=aws.ssm.now() - timedelta(minutes=10))
    aws.ssm.add_command("addon-ros2", [frame("InProgress", [plugin("s00-prepare", "InProgress")])], run_id=waiting)
    result = install(base_edh(), aws, "isaac01", "--cancel", "--yes")
    assert result.exit_code == 0, result.stderr
    assert f"setup run {running}: Cancelled." in result.stdout
    assert (f"addon-ros2 run {waiting} is next and starts now; stop it with pai edh desktop install isaac01 --cancel "
            f"--run {waiting}.") in result.stdout


def test_cancel_needs_a_confirmation_and_has_nothing_to_do_when_idle(aws, clock):
    aws.ssm.add_command("setup", [frame("InProgress", [])])
    result = install(base_edh(), aws, "isaac01", "--cancel")
    assert result.exit_code == 2 and aws.ssm.sent() == []
    idle = FakeSession(clock)
    result = install(base_edh(), idle, "isaac01", "--cancel", "--yes")
    assert result.exit_code == 0 and "No PAI job is running" in result.stdout and idle.ssm.sent() == []


# ----------------------------------------------------------------------------------------------- dry run

def test_dry_run_sends_only_the_status_document_checked_with_botocores_stubber(clock):
    import boto3
    from botocore.stub import ANY, Stubber

    real = boto3.session.Session(aws_access_key_id="testing", aws_secret_access_key="testing",
                                 region_name="eu-west-1")
    clients = {name: real.client(name, region_name="eu-west-1") for name in ("ssm", "sts", "logs")}
    stubs = {name: Stubber(client) for name, client in clients.items()}
    session = SimpleNamespace(region_name="eu-west-1", get_credentials=real.get_credentials,
                              client=lambda name, **_: clients[name])
    documents = default_documents()
    executing = {"InstanceId": IID, "MaxResults": 50, "Filters": [{"key": "ExecutionStage", "value": "Executing"}]}
    stubs["sts"].add_response("get_caller_identity", {"Account": "111122223333", "Arn": USER_ARN, "UserId": "x"}, {})
    ssm = stubs["ssm"]
    ssm.add_response("get_parameter", {"Parameter": {"Name": PARAMETER, "Value": json.dumps(settings_value())}},
                     {"Name": PARAMETER})
    ssm.add_response("get_document", {"Name": f"{PREFIX}-setup", "Content": json.dumps(documents[f"{PREFIX}-setup"])},
                     {"Name": f"{PREFIX}-setup", "DocumentVersion": "$DEFAULT", "DocumentFormat": "JSON"})
    ssm.add_response("list_commands", {"Commands": []}, executing)
    ssm.add_response("list_commands", {"Commands": []}, {"InstanceId": IID, "MaxResults": 5, "Filters": ANY})
    ssm.add_response("list_commands", {"Commands": []}, executing)
    ssm.add_response("get_document", {"Name": f"{PREFIX}-status",
                                      "Content": json.dumps(documents[f"{PREFIX}-status"])},
                     {"Name": f"{PREFIX}-status", "DocumentVersion": "$DEFAULT", "DocumentFormat": "JSON"})
    cid = "c0de0001-aaaa-4bbb-8ccc-dddd00000001"
    ssm.add_response("send_command", {"Command": {"CommandId": cid}}, {
        "DocumentName": f"{PREFIX}-status", "DocumentVersion": "$DEFAULT", "InstanceIds": [IID],
        "MaxConcurrency": "1", "MaxErrors": "0", "TimeoutSeconds": 60, "Comment": ANY, "Parameters": {},
        "CloudWatchOutputConfig": {"CloudWatchLogGroupName": LOG_GROUP, "CloudWatchOutputEnabled": True}})
    ssm.add_response("list_command_invocations", {"CommandInvocations": [{
        "CommandId": cid, "InstanceId": IID, "Status": "Success", "StatusDetails": "Success",
        "CommandPlugins": [{"Name": "status", "Status": "Success", "ResponseCode": 0}]}]},
        {"CommandId": cid, "InstanceId": IID, "Details": True})
    ssm.add_response("get_command_invocation", {"StandardOutputContent": status_line(installed={"base": REV["base"]})},
                     {"CommandId": cid, "InstanceId": IID})
    for stub in stubs.values():
        stub.activate()
    result = install(base_edh(), session, "isaac01", "--dry-run", "--json")
    assert result.exit_code == 0, result.stderr
    for stub in stubs.values():
        stub.assert_no_pending_responses()
    data = envelope(result)["data"]
    assert data["dry_run"] and data["result"] == "planned"
    (request,) = data["requests"]
    assert request["DocumentName"] == f"{PREFIX}-setup" and request["DocumentVersion"] == "$DEFAULT"
    assert [r["action"] for r in data["plan"]] == ["skip", "run", "run", "run", "run"]


def test_dry_run_lists_the_addon_requests_and_sends_nothing_else(aws):
    result = install(base_edh(), aws, "isaac01", "--dry-run", "--addons", "ros2", "--repair", "--json")
    assert result.exit_code == 0, result.stderr
    assert aws.ssm.sent_keys() == ["status"]
    requests = envelope(result)["data"]["requests"]
    assert [r["DocumentName"] for r in requests] == [f"{PREFIX}-setup", f"{PREFIX}-addon-ros2"]
    assert requests[0]["Parameters"]["Mode"] == ["repair"] and requests[1]["Parameters"]["Mode"] == ["repair"]


def test_dry_run_on_a_stopped_desktop(aws):
    result = install(base_edh(), aws, "review01", "--dry-run")
    assert result.exit_code == 8 and aws.ssm.sent() == []
    result = install(base_edh(), aws, "review01", "--dry-run", "--start")
    assert result.exit_code == 0 and "starts it first" in result.stdout and aws.ssm.sent() == []


# ----------------------------------------------------------------------------------------------- failures

def test_a_failed_stage_exits_5_with_its_reason_and_the_tail(aws):
    output = "\n".join([f"downloading part {i}" for i in range(60)]
                       + ["FATAL: could not reach the download host (curl exit 28)"])
    aws.ssm.scripts["setup"] = lambda c: frames_for(SETUP_STEPS, c["Parameters"]["RunId"][0], fail="s30-isaacsim",
                                                    rc=1, output=output)
    result = install(base_edh(), aws, "isaac01", "--watch")
    assert result.exit_code == 5
    assert "stage isaacsim failed: could not reach the download host (curl exit 28)" in result.stderr
    assert "downloading part 59" in result.stderr and "downloading part 10" not in result.stderr
    assert "egress allow-list" in result.stderr and "finished stages are skipped" in result.stderr
    assert f"stream c0de0002-aaaa-4bbb-8ccc-dddd00000002/{IID}/s30_isaacsim/stdout" in result.stderr


def test_a_failed_stage_in_json(aws):
    aws.ssm.scripts["setup"] = lambda c: frames_for(SETUP_STEPS, "r", fail="s10-preflight", rc=1,
                                                    output="FATAL: EDH's GPU driver is missing or not loaded")
    result = install(base_edh(), aws, "isaac01", "--watch", "--json")
    assert result.exit_code == 5
    last = jsonl(result)[-1]
    assert not last["ok"] and last["error"]["kind"] == "install-failed" and last["error"]["stage"] == "s10-preflight"
    assert last["data"]["failed_step"] == "s10-preflight" and "GRID setting" in last["error"]["hint"]


def test_a_verify_failure_exits_9(aws):
    aws.ssm.scripts["setup"] = lambda c: frames_for(SETUP_STEPS, "r", fail="s90-verify", rc=1,
                                                    output="check: isaacsim on PATH: FAILED\nFATAL: 1 check failed")
    result = install(base_edh(), aws, "isaac01", "--watch")
    assert result.exit_code == 9 and "stage verify failed" in result.stderr


def test_a_cancelled_run_exits_1(aws):
    aws.ssm.scripts["setup"] = lambda c: frames_for(SETUP_STEPS, "r", fail="s30-isaacsim", rc=143,
                                                    step_status="Cancelled", status="Cancelled")
    result = install(base_edh(), aws, "isaac01", "--watch", "--json")
    assert result.exit_code == 1
    last = jsonl(result)[-1]
    assert last["error"]["kind"] == "cancelled" and last["data"]["result"] == "cancelled"


@pytest.mark.parametrize("rc,code,kind", [(64, 2, "invalid-parameter"), (65, 2, "wrong-target"),
                                          (69, 5, "missing-prerequisite"), (73, 8, "desktop-busy"),
                                          (75, 6, "edh-setup-pending"), (143, 1, "cancelled")])
def test_step_exit_codes_are_mapped(aws, rc, code, kind):
    aws.ssm.scripts["setup"] = lambda c: frames_for(SETUP_STEPS, "r", fail="s00-prepare", rc=rc)
    result = install(base_edh(), aws, "isaac01", "--watch", "--json")
    assert result.exit_code == code
    assert jsonl(result)[-1]["error"]["kind"] == kind


def test_a_lost_answer_to_send_command_never_starts_a_second_command(aws):
    from botocore.exceptions import ReadTimeoutError

    original, lost = aws.ssm.send_command, []

    def answer_lost(**params):
        reply = original(**params)              # SSM accepted the request...
        if aws.ssm.key_of(params["DocumentName"]) == "setup" and not lost:
            lost.append(reply["Command"]["CommandId"])
            raise ReadTimeoutError(endpoint_url="https://ssm.eu-west-1.amazonaws.com/")   # ...the answer is lost
        return reply
    aws.ssm.send_command = answer_lost
    result = install(base_edh(), aws, "isaac01", "--watch", "--json")
    assert result.exit_code == 0, result.stderr
    assert len(aws.ssm.sent("setup")) == 1                      # found in the history, never sent again
    assert jsonl(result)[-1]["data"]["command_id"] == lost[0]
    lookup = [p for op, p in aws.ssm.calls if op == "list_commands" and p.get("MaxResults") == 20][0]
    assert {"key": "DocumentName", "value": f"{PREFIX}-setup"} in lookup["Filters"]


def test_a_throttled_send_command_is_sent_again_after_a_pause(aws):
    aws.ssm.errors["send_command"] = [client_error("ThrottlingException", "Rate exceeded", "SendCommand"), None]
    result = install(base_edh(), aws, "isaac01", "--no-wait")
    assert result.exit_code == 0, result.stderr
    # The throttled request was refused by SSM: it is sent again, and no history lookup is needed.
    assert [op for op in aws.ssm.ops() if op == "send_command"] == ["send_command"] * 3   # status, setup refused, setup
    assert not [p for op, p in aws.ssm.calls if op == "list_commands" and p.get("MaxResults") == 20]


def test_an_unanswered_send_whose_history_cannot_be_read_stops_and_says_to_check_the_status(aws):
    from botocore.exceptions import EndpointConnectionError

    original_send, original_list = aws.ssm.send_command, aws.ssm.list_commands

    def no_answer(**params):
        reply = original_send(**params)
        if aws.ssm.key_of(params["DocumentName"]) == "setup":
            raise EndpointConnectionError(endpoint_url="https://ssm.eu-west-1.amazonaws.com/")
        return reply

    def history_throttled(**params):
        if params.get("MaxResults") == 20:     # the lookup after the lost answer
            aws.ssm._record("list_commands", params)
            raise client_error("ThrottlingException", "Rate exceeded", "ListCommands")
        return original_list(**params)
    aws.ssm.send_command, aws.ssm.list_commands = no_answer, history_throttled
    result = install(base_edh(), aws, "isaac01", "--no-wait", "--json")
    error = envelope(result)["error"]
    assert result.exit_code == 7 and error["kind"] == "send-unknown", result.stdout
    assert "--status" in error["hint"] and len(aws.ssm.sent("setup")) == 1   # never sent blindly a second time
    assert len([p for op, p in aws.ssm.calls if op == "list_commands" and p.get("MaxResults") == 20]) == 3


def test_send_command_goes_through_a_client_without_botocore_retries(aws):
    configs = {}
    original = aws.client

    def client(service, **kwargs):
        config = kwargs.get("config")
        if config is not None:
            configs.setdefault(service, []).append(config.retries)
        return original(service, **kwargs)
    aws.client = client
    result = install(base_edh(), aws, "isaac01", "--no-wait")
    assert result.exit_code == 0, result.stderr
    assert {"mode": "standard", "max_attempts": 1} in configs["ssm"]
    assert {"mode": "adaptive", "max_attempts": 8} in configs["ssm"]


def refusing_status(rc, reason):
    line = json.dumps({"schema": "pai.desktop.status/1", "error": reason, "rc": rc})
    return [frame("Failed", [plugin("status", "Failed", rc)], outputs={"status": line})]


@pytest.mark.parametrize("rc,reason,code,kind", [
    (65, "this document version (release 3) is retired; the minimum is 4: send the default version", 2, "wrong-target"),
    (75, "cannot read the PAI desktop settings /physical-ai/edh/desktop-software (SSM endpoint, or the desktop "
         "role's ssm:GetParameter); try again later", 8, "settings-unreadable"),
    (64, "parameter RunId did not arrive as SSM_RunId: SSM Agent 3.3.2746.0 or later is required", 8, "agent-too-old"),
])
def test_a_refusing_status_document_reports_the_desktops_own_reason(aws, rc, reason, code, kind):
    aws.ssm.status_answers = [refusing_status(rc, reason)]
    result = install(base_edh(), aws, "isaac01", "--json")
    error = envelope(result)["error"]
    assert result.exit_code == code and error["kind"] == kind
    assert reason.split(";")[0] in error["message"] and "does not answer" not in error["message"]
    assert aws.ssm.sent_keys() == ["status"]                    # one answer is enough: no three silent polls
    if rc == 65:
        assert "update may still be in progress" in error["hint"]


def test_refusals_of_the_cancel_and_logs_documents_carry_their_reason(aws):
    aws.ssm.add_command("setup", [frame("InProgress", [plugin("s30-isaacsim", "InProgress")])])
    retired = "this document version (release 3) is retired; the minimum is 4: send the default version"
    line = json.dumps({"cancelled": False, "run": "", "state": "none", "detail": retired, "rc": 65})
    aws.ssm.scripts["cancel"] = lambda c: [frame("Failed", [plugin("cancel", "Failed", 65)], outputs={"cancel": line})]
    result = install(base_edh(), aws, "isaac01", "--cancel", "--yes", "--json")
    assert result.exit_code == 2 and envelope(result)["error"]["kind"] == "wrong-target"
    assert "is retired" in envelope(result)["error"]["message"]


def test_a_step_timeout_exits_6(aws):
    aws.ssm.scripts["setup"] = lambda c: frames_for(SETUP_STEPS, "r", fail="s40-isaaclab", rc=-1,
                                                    step_status="TimedOut", status="TimedOut",
                                                    details="ExecutionTimedOut")
    result = install(base_edh(), aws, "isaac01", "--watch")
    assert result.exit_code == 6


def test_persistent_throttling_exits_7(aws):
    throttled = client_error("ThrottlingException", "Rate exceeded", "ListCommandInvocations")
    aws.ssm.scripts["setup"] = lambda c: frames_for(SETUP_STEPS, "r")
    original = aws.ssm.list_command_invocations

    def throttle(**params):
        if aws.ssm.key_of(next(c["DocumentName"] for c in aws.ssm.commands
                               if c["CommandId"] == params["CommandId"])) == "setup":
            aws.ssm._record("list_command_invocations", params)
            raise throttled
        return original(**params)
    aws.ssm.list_command_invocations = throttle
    result = install(base_edh(), aws, "isaac01", "--watch")
    assert result.exit_code == 7 and "throttling" in result.stderr


def test_delivery_timed_out_before_any_step_exit_8(aws):
    aws.ssm.scripts["setup"] = lambda c: [frame("TimedOut", [plugin(s[0], "Pending") for s in SETUP_STEPS],
                                                details="DeliveryTimedOut")]
    result = install(base_edh(), aws, "isaac01", "--watch")
    assert result.exit_code == 8 and "not delivered in time" in result.stderr


def test_delivery_timed_out_after_a_started_step_follows_the_desktops_own_record(aws):
    def setup(command):
        run_id = command["Parameters"]["RunId"][0]
        aws.ssm.status_answers = [status_line(installed=dict(REV), job={"run": run_id, "state": "running"}),
                                  status_line(installed=dict(REV), last={"run": run_id, "result": "ok"})]
        names = [s[0] for s in SETUP_STEPS]
        return [frame("InProgress", [plugin(n, "InProgress" if i == 0 else "Pending") for i, n in enumerate(names)]),
                frame("TimedOut", [plugin(n, "Success" if i < 4 else "InProgress" if i == 4 else "Pending")
                                   for i, n in enumerate(names)], details="DeliveryTimedOut")]
    aws.ssm.scripts["setup"] = setup
    result = install(base_edh(), aws, "isaac01", "--watch", "--json")
    assert result.exit_code == 0, result.stderr
    last = jsonl(result)[-1]
    assert last["data"]["result"] == "ok" and last["data"]["source"] == "desktop status"
    assert aws.ssm.sent_keys().count("setup") == 1


def test_an_interrupted_run_is_sent_again_once(aws):
    attempts = []

    def setup(command):
        run_id = command["Parameters"]["RunId"][0]
        attempts.append(run_id)
        if len(attempts) == 1:
            aws.ssm.status_answers = [status_line(installed=dict(REV), last={"run": run_id,
                                                                            "result": "interrupted"})]
            return frames_for(SETUP_STEPS, run_id, fail="s30-isaacsim", rc=None)
        return frames_for(SETUP_STEPS, run_id)
    aws.ssm.scripts["setup"] = setup
    result = install(base_edh(), aws, "isaac01", "--watch")
    assert result.exit_code == 0, result.stderr
    assert len(attempts) == 2 and "sending it again once" in result.stderr


# ----------------------------------------------------------------------------------------------- version skew

def test_a_parameter_the_document_lacks_is_not_sent_and_warned(clock):
    for args, code in ((["--json"], 0), (["--smoke", "--accept-eula"], 2)):
        session = FakeSession(clock)
        setup = session.ssm.documents[f"{PREFIX}-setup"]
        for name in ("Smoke", "AcceptEula"):
            setup["parameters"].pop(name)
        result = install(base_edh(), session, "isaac01", "--no-wait", *args)
        assert result.exit_code == code, result.stderr
        if code == 0:
            assert set(session.ssm.sent("setup")[0]["Parameters"]) == {"RunId", "Stages", "Mode"}
            assert any("version skew" in w for w in envelope(result)["warnings"])
        else:
            assert "has no Smoke parameter" in result.stderr and "setup" not in session.ssm.sent_keys()


def test_unknown_parameters_and_a_release_below_the_floor(aws):
    aws.ssm.documents[f"{PREFIX}-setup"]["parameters"]["Future"] = {"type": "String", "default": "x"}
    result = install(base_edh(), aws, "isaac01", "--no-wait")
    assert result.exit_code == 0 and "does not know (Future)" in result.stderr
    aws.ssm.documents = default_documents(release=2)
    result = install(base_edh(), aws, "isaac01", "--no-wait", "--json")
    assert result.exit_code == 5 and envelope(result)["error"]["kind"] == "version-skew"


def test_parameter_values_are_checked_against_the_documents_own_patterns(aws):
    aws.ssm.documents[f"{PREFIX}-setup"]["parameters"]["Stages"]["allowedPattern"] = "^(all|base)$"
    result = install(base_edh(), aws, "isaac01", "--stages", "isaacsim", "--no-wait")
    assert result.exit_code == 2 and "not accepted by the deployed setup document" in result.stderr
    assert "setup" not in aws.ssm.sent_keys()


# ----------------------------------------------------------------------------------------------- validation

@pytest.mark.parametrize("args", [
    ["--smoke"], ["--accept-eula"], ["--status", "--cancel"], ["--logs", "--remove-addon", "ros2"],
    ["--no-wait", "--watch"], ["--status", "--addons", "ros2"], ["--cancel", "--stages", "base"],
    ["--run", "pai-20261214080000-aaaaaa"], ["--step", "base"], ["--lines", "10"], ["--follow"],
    ["--cancel", "--run", "BAD RUN"], ["--timeout", "10s"], ["--timeout", "soon"], ["--status", "--dry-run"],
    ["--addons", "ros2,ros2"], ["--addons", "tools:Bad_Tool"], ["--stages", "Base"], ["--remove-addon", "Bad!"],
])
def test_flags_are_checked_before_any_call(aws, args):
    fake = base_edh()
    result = install(fake, aws, "isaac01", *args)
    assert result.exit_code == 2, result.stderr
    assert fake.calls == [] and aws.calls() == []


@pytest.mark.parametrize("args,word", [(["--addons", "nosuch"], "not deployed"),
                                       (["--addons", "tools:nosuch"], "unknown tool"),
                                       (["--addons", "ros2:abc"], "only the tools add-on"),
                                       (["--stages", "isaacsimx"], "unknown stage")])
def test_addons_tools_and_stages_are_checked_against_what_is_deployed(aws, args, word):
    result = install(base_edh(), aws, "isaac01", *args)
    assert result.exit_code == 2 and word in result.stderr and aws.ssm.sent() == []


def test_parse_addons():
    assert cmd_install.parse_addons("ros2,docker,tools:kubectl,nvtop") == [
        ("ros2", []), ("docker", []), ("tools", ["kubectl", "nvtop"])]
    assert cmd_install.parse_addons("tools:kubectl+nvtop,ros2") == [("tools", ["kubectl", "nvtop"]), ("ros2", [])]
    assert cmd_install.parse_addons("isaaclab-image") == [("isaaclab-image", [])]


# ----------------------------------------------------------------------------------------------- remove-addon

def test_remove_addon_sends_mode_remove_after_a_confirmation(aws):
    result = install(base_edh(), aws, "isaac01", "--remove-addon", "ros2")
    assert result.exit_code == 2 and aws.ssm.sent() == []
    result = install(base_edh(), aws, "isaac01", "--remove-addon", "ros2", "--yes", "--watch")
    assert result.exit_code == 0, result.stderr
    request = aws.ssm.sent("addon-ros2")[0]
    assert request["Parameters"]["Mode"] == ["remove"] and request["DocumentVersion"] == "$DEFAULT"
    assert "Removed the add-on ros2" in result.stdout
    result = install(base_edh(), aws, "isaac01", "--remove-addon", "nosuch", "--yes")
    assert result.exit_code == 2


# ----------------------------------------------------------------------------------------------- status

def test_status_shows_the_stages_and_an_available_update(aws):
    aws.ssm.status_answers = [status_line(installed={**REV, "isaaclab": OLD_REV},
                                          job={"run": "pai-20261214080000-aaaaaa", "kind": "setup",
                                               "step": "s30-isaacsim", "state": "running"})]
    result = install(base_edh(), aws, "isaac01", "--status")
    assert result.exit_code == 0, result.stderr
    assert result.stdout.splitlines()[1].split()[:3] == ["STAGE", "EXPECTED", "INSTALLED"]
    assert "Update available: pai edh desktop install isaac01" in result.stdout
    assert "Job: run pai-20261214080000-aaaaaa (setup) running in step s30-isaacsim" in result.stdout
    result = install(base_edh(), aws, "isaac01", "--status", "--json")
    data = envelope(result)["data"]
    assert data["update_available"] and {s["stage"] for s in data["stages"]} == set(REV)


def test_status_on_the_desktop_with_only_the_shared_role_reads_the_local_snapshot(clock, tmp_path, monkeypatch):
    snapshot = tmp_path / "status.json"
    snapshot.write_text(json.dumps(json.loads(status_line(installed=dict(REV))), indent=2))
    monkeypatch.setattr(cmd_install, "LOCAL_STATUS", snapshot)
    session = FakeSession(clock, method="iam-role")
    result = install(base_edh(), session, "--status", imds=dict(HERE))
    assert result.exit_code == 0, result.stderr
    assert "local status snapshot" in result.stderr and "base" in result.stdout
    assert session.calls() == []
    result = install(base_edh(), session, imds=dict(HERE))
    assert result.exit_code == 3 and "shared by every desktop" in result.stderr


def test_status_follow_watches_the_running_job(aws):
    aws.ssm.add_command("setup", frames_for(SETUP_STEPS, "pai-20261214080000-aaaaaa"))
    result = install(base_edh(), aws, "isaac01", "--status", "--follow")
    assert result.exit_code == 0, result.stderr
    assert aws.ssm.sent_keys() == ["status"] and "Done in" in result.stdout


def test_status_of_a_stopped_desktop_makes_no_aws_call(aws):
    result = install(base_edh(), aws, "review01", "--status")
    assert result.exit_code == 0 and "is stopped" in result.stdout and aws.calls() == []


# ----------------------------------------------------------------------------------------------- logs

def test_logs_read_the_failing_step_from_the_log_group(aws):
    run_id = "pai-20261214080000-cccccc"
    cid = aws.ssm.add_command("setup", [], status="Failed", run_id=run_id)
    aws.ssm.frames[cid] = frames_for(SETUP_STEPS, run_id, fail="s40-isaaclab", output="FATAL: x")[2:]
    aws.logs.append(f"{cid}/{IID}/s40_isaaclab/stdout", ["uv sync", "\x1b[31merror\x1b[0m: lock mismatch"])
    result = install(base_edh(), aws, "isaac01", "--logs")
    assert result.exit_code == 0, result.stderr
    assert "== isaaclab" in result.stdout and "error: lock mismatch" in result.stdout
    assert "\x1b" not in result.stdout and aws.ssm.sent() == []
    result = install(base_edh(), aws, "isaac01", "--logs", "--step", "base", "--run", run_id, "--json")
    assert envelope(result)["data"]["steps"][0]["step"] == "s20-base"


def test_logs_of_a_step_without_a_stage_in_every_spelling(aws):
    """verify, s90-verify and s90_verify (as Run Command shows it) name one step, read from its plugin's stream."""
    run_id = "pai-20261214080000-dddddd"
    cid = aws.ssm.add_command("setup", [], status="Success", run_id=run_id)
    aws.ssm.frames[cid] = [frame("Success", [plugin(s[0], "Success", 0) for s in SETUP_STEPS])]
    aws.logs.append(f"{cid}/{IID}/s90_verify/stdout", ["ok: no /etc/ld.so.preload"])
    for spelling in ("verify", "s90-verify", "s90_verify"):
        result = install(base_edh(), aws, "isaac01", "--logs", "--step", spelling, "--json")
        assert result.exit_code == 0, (spelling, result.stderr)
        assert envelope(result)["data"]["steps"][0]["step"] == "s90-verify", spelling
    result = install(base_edh(), aws, "isaac01", "--logs", "--step", "verify")
    assert "== verify" in result.stdout and "ok: no /etc/ld.so.preload" in result.stdout
    result = install(base_edh(), aws, "isaac01", "--logs", "--step", "s91-nothing")
    assert result.exit_code != 0 and "is not a step of the setup document" in result.stderr
    assert "verify" in result.stderr and "s90_verify" not in result.stderr

def test_logs_fall_back_to_the_logs_document_when_the_log_group_is_denied(aws):
    cid = aws.ssm.add_command("setup", [], status="Success")
    aws.ssm.frames[cid] = [frame("Success", [plugin(s[0], "Success", 0) for s in SETUP_STEPS])]
    aws.logs.errors["get_log_events"] = [client_error("AccessDeniedException", "", "GetLogEvents")]
    original = aws.ssm.get_command_invocation
    aws.ssm.get_command_invocation = lambda **params: (
        {"StandardOutputContent": ""} if params["CommandId"] == cid else original(**params))
    result = install(base_edh(), aws, "isaac01", "--logs", "--step", "isaacsim")
    assert result.exit_code == 0, result.stderr
    request = aws.ssm.sent("logs")[0]
    assert request["Parameters"] == {"RunId": ["pai-20261214080000-aaaaaa"], "Lines": ["200"],
                                     "Step": ["s30-isaacsim"]}
    assert "line two" in result.stdout


# ----------------------------------------------------------------------------------------------- reads off

def test_without_run_command_reads_the_run_is_followed_through_the_log_group(aws):
    aws.settings(options={"run_command_reads": False})
    aws.logs.mirror_outputs = True
    original = aws.ssm.send_command

    def send(**params):
        reply = original(**params)
        cid = reply["Command"]["CommandId"]
        for _ in range(3):  # the desktop runs it; its output reaches the log group
            aws.ssm.list_command_invocations(CommandId=cid, InstanceId=IID, Details=True)
        return reply
    aws.ssm.send_command = send
    result = install(base_edh(), aws, "isaac01", "--watch")
    assert result.exit_code == 0, result.stderr
    reads = [op for op, p in aws.ssm.calls if op in ("list_commands", "get_command_invocation")]
    assert reads == []
    assert "every desktop of the cluster can write to" in result.stderr
    assert aws.ssm.sent_keys() == ["status", "setup"]


# ----------------------------------------------------------------------------------------------- output safety

def test_sanitize_strips_escape_sequences_and_control_characters():
    hostile = ("ok\x1b[31mred\x1b[0m \x1b]0;title\x07 \x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\ "
               "\x1b]52;c;ZXZpbA==\x07 \x9b2J \x9d0;x\x9c bell\x07 cr\rlf \u202eevil\u202c\x1bc end")
    clean = cmd_install.sanitize(hostile)
    assert not any(ch in clean for ch in ("\x1b", "\x07", "\x9b", "\x9d", "\x9c", "\r", "\u202e", "\u202c"))
    assert "red" in clean and "link" in clean and "end" in clean and "ZXZpbA" not in clean
    assert cmd_install.sanitize("a\tb\nc") == "a\tb\nc"
    assert cmd_install.sanitize(f"token={TOKEN}") == "token=[REDACTED]"
    assert len(cmd_install.sanitize("x" * 20000)) < 9000


def test_remote_output_reaches_the_terminal_sanitized_and_redacted(aws):
    output = (f"\x1b]52;c;ZXZpbA==\x07\x1b[2Jleaked {TOKEN}\nFATAL: download failed \x1b[1mhard\x1b[0m")
    aws.ssm.scripts["setup"] = lambda c: frames_for(SETUP_STEPS, "r", fail="s30-isaacsim", rc=1, output=output)
    result = install(base_edh(), aws, "isaac01", "--watch")
    text = result.stdout + result.stderr
    assert result.exit_code == 5
    assert "\x1b" not in text and "\x07" not in text and TOKEN not in text and "ZXZpbA" not in text
    assert "download failed hard" in text


# ----------------------------------------------------------------------------------------------- create --install

class CreateRun(cmd_install.InstallRun):
    """What `desktop create` hands to the helper: the same invocation object."""


def create_run(fake, session, clock):
    ctx = SimpleNamespace(obj={"settings": make_settings(), "client": fake, "aws_session": session, "imds": None},
                          exit=lambda code: None)
    return CreateRun(ctx, "desktop.create", False)


def test_create_install_checks_everything_before_the_create(aws, clock):
    aws.ssm.parameters.clear()
    fake = base_edh()
    with pytest.raises(cmd_install.InstallExit) as caught:
        cmd_install.CreateInstall.prepare(create_run(fake, aws, clock))
    assert caught.value.code == 4 and fake.writes() == []
    with pytest.raises(cmd_desktop.Exit) as caught:
        cmd_install.CreateInstall.prepare(create_run(fake, aws, clock), smoke=True)
    assert caught.value.code == 2


def test_create_install_disk_default(aws, clock):
    prepared = cmd_install.CreateInstall.prepare(create_run(base_edh(), aws, clock))
    assert prepared.disk_default() == 200
    assert prepared.disk_default({"root_size_gb": 40, "max_root_size_gb": 150}) == 150
    assert prepared.disk_default({"root_size_gb": 300, "max_root_size_gb": 0}) == 300
    prepared.run._settings = SimpleNamespace(desktop_install_disk_gb=250)  # edh.desktopInstallDiskGb
    assert prepared.disk_default({"root_size_gb": 40, "max_root_size_gb": 500}) == 250


def test_create_install_waits_for_the_new_desktop_and_edh_then_installs(aws, clock):
    fake = base_edh()
    new = copy.deepcopy(desktops()[U2])
    new.update(session_name="isaac02", session_uuid=U2, session_state="pending", instance_id=None)
    lists = iter([{U2: new}, {U2: {**new, "session_state": "running", "instance_id": IID2}}])
    fake.on("GET", LIST, lambda params=None, **_: next(lists, {U2: {**new, "session_state": "running",
                                                                    "instance_id": IID2}}))
    states = iter(["pending", "pending", "running"])
    fake.on("GET", STATE, lambda params=None, **_: {U2: {"state": next(states, "running"), "ssm_ping": "Online"}})
    aws.ssm.status_answers = [status_line("waiting", "final reboot pending"), status_line(installed={})]
    run = create_run(fake, aws, clock)
    prepared = cmd_install.CreateInstall.prepare(run, watch=True)
    view, lines = prepared.after_create(new, {"name": "isaac02", "uuid": U2}, ["Created isaac02"])
    assert view["install"]["result"] == "ok" and lines[0] == "Created isaac02" and any("Done in" in x for x in lines)
    assert aws.ssm.sent_keys() == ["status", "status", "setup"]
    assert aws.ssm.sent("setup")[0]["InstanceIds"] == [IID2]


def test_create_install_failure_says_the_desktop_was_created(aws, clock):
    fake = base_edh()
    aws.ssm.scripts["setup"] = lambda c: frames_for(SETUP_STEPS, "r", fail="s30-isaacsim", output="FATAL: x")
    run = create_run(fake, aws, clock)
    prepared = cmd_install.CreateInstall.prepare(run, watch=True)
    raw = copy.deepcopy(desktops()[U1])
    with pytest.raises(cmd_desktop.Exit) as caught:
        prepared.after_create(raw, {"name": "isaac01"}, [])
    assert caught.value.code == 5 and caught.value.message.startswith("desktop isaac01 was created, but the "
                                                                      "installation failed")
    assert caught.value.data["desktop"] == {"name": "isaac01"}


# ----------------------------------------------------------------------------------------------- doctor checks

def test_software_checks_for_the_doctor(aws):
    checks = {c["key"]: c for c in cmd_install.software_checks(aws, make_settings())}
    assert [checks[k]["status"] for k in ("software.settings", "software.documents", "software.sharing",
                                          "software.revision", "software.logs")] == ["pass"] * 5
    assert "retention 90 days" in checks["software.logs"]["message"]
    aws.ssm.described[f"{PREFIX}-setup"] = {"DefaultVersion": "2", "LatestVersion": "3"}
    aws.ssm.shared.add(f"{PREFIX}-status")
    checks = {c["key"]: c for c in cmd_install.software_checks(aws, make_settings())}
    assert checks["software.documents"]["status"] == "fail" and "default version 2" in checks["software.documents"][
        "message"]
    assert checks["software.sharing"]["status"] == "fail"
    write_ops = {"send_command", "cancel_command", "put_parameter", "update_document", "modify_document_permission"}
    assert not write_ops & set(aws.ssm.ops())
    aws.ssm.parameters.clear()
    checks = {c["key"]: c for c in cmd_install.software_checks(aws, make_settings())}
    assert checks["software.settings"]["status"] == "warn" and checks["software.documents"]["status"] == "skip"


# ----------------------------------------------------------------------------------------------- document formats

def test_the_rendered_setup_document_gives_the_expected_revisions():
    document = cmd_install.parse_document("setup", f"{PREFIX}-setup", default_documents()[f"{PREFIX}-setup"])
    assert document.revisions == REV  # from PAI_EXPECT, in stage order; owner is an always-run step
    assert document.release == 3 and document.doc_rev == DOC_REV and document.finish == "s99-finish"
    assert [s.name for s in document.steps if s.rev] == ["s20-base", "s30-isaacsim", "s40-isaaclab", "s50-containers",
                                                         "s60-pai"]
    assert document.step_name("isaacsim") == "s30-isaacsim" and document.step_name("s90-verify") == "s90-verify"
    assert set(document.parameters) == {"RunId", "Stages", "Mode", "Smoke", "AcceptEula"}


def test_the_design_formats_are_read_too(aws):
    """One assignment per identity line and no PAI_EXPECT; "bootstrap" in the status line; a summary schema."""
    def legacy(doc, step, stage, rev):
        return "\n".join(["#!/bin/bash", f"readonly PAI_DOC='{doc}'", f"readonly PAI_STEP='{step}'",
                          f"readonly PAI_STAGE='{stage}'", f"readonly PAI_STAGE_REV='{rev}'",
                          f"readonly PAI_DOC_REV='{DOC_REV}'", "readonly PAI_DESKTOP_RELEASE='3'"])
    steps = [(name, stage or name[4:], rev if kind == "revision" else "always") for name, kind, stage, rev in SETUP_STEPS]
    aws.ssm.documents[f"{PREFIX}-setup"]["mainSteps"] = [
        {"action": "aws:runShellScript", "name": name.replace("-", "_"), "inputs": {"runCommand": [legacy("setup", name, stage, rev)],
                                                                  **({"finallyStep": True} if name == "s99-finish"
                                                                     else {})}}
        for name, stage, rev in steps]
    document = cmd_install.parse_document("setup", "x", aws.ssm.documents[f"{PREFIX}-setup"])
    assert document.revisions == REV and document.release == 3

    def old_status(state):
        value = json.loads(status_line(installed={}))
        value["edh"] = {"bootstrap": state, "reason": "final reboot pending" if state == "waiting" else ""}
        return json.dumps(value)

    def setup(command):
        run_id = command["Parameters"]["RunId"][0]
        frames = frames_for(SETUP_STEPS, run_id)
        frames[-1]["outputs"]["s99-finish"] = json.dumps({
            "schema": "pai.desktop.summary/1", "run": run_id, "result": "ok", "stages": {s: "ok" for s in REV},
            "next": ["open a new terminal"]})
        return frames
    aws.ssm.status_answers = [old_status("waiting"), old_status("done")]
    aws.ssm.scripts["setup"] = setup
    result = install(base_edh(), aws, "isaac01", "--watch", "--json")
    assert result.exit_code == 0, result.stderr
    assert aws.ssm.sent_keys() == ["status", "status", "setup"]
    last = jsonl(result)[-1]["data"]
    assert last["result"] == "ok" and last["summary"]["stages"]["isaacsim"] == "ok"
    assert [r["stage"] for r in last["plan"]] == list(REV)


def test_settings_options_at_the_top_level_as_terraform_writes_them(aws):
    value = settings_value()
    value.pop("options")
    value.update(run_command_reads=True, cancel_command=True)
    value["documents"]["setup"]["revision"] = DOC_REV
    sw = cmd_install.parse_settings(json.dumps(value), PARAMETER, CLUSTER)
    assert sw.cancel_command and sw.run_command_reads
    value["run_command_reads"] = False
    assert not cmd_install.parse_settings(json.dumps(value), PARAMETER, CLUSTER).run_command_reads


def test_without_a_cluster_id_nothing_is_read_from_aws(aws):
    result = install(base_edh(), aws, "isaac01", settings=make_settings(cluster_id=None))
    assert result.exit_code == 2 and "pai edh login" in result.stderr and aws.calls() == []


def test_the_plan_without_a_status_runs_every_stage():
    sw = cmd_install.parse_settings(json.dumps(settings_value()), PARAMETER, CLUSTER)
    setup = cmd_install.parse_document("setup", f"{PREFIX}-setup", default_documents()[f"{PREFIX}-setup"])
    rows = cmd_install.plan(sw, setup, None, None, False)
    assert [(r["stage"], r["reason"]) for r in rows] == [(s, "unknown (no status)") for s in REV]
    rows = cmd_install.plan(sw, setup, json.loads(status_line(installed=dict(REV), gpu=False)), ["base"], False)
    assert {r["stage"]: r["reason"] for r in rows} == {
        "base": "up to date", "isaacsim": "not selected (--stages)", "isaaclab": "not selected (--stages)",
        "containers": "not selected (--stages)", "pai": "not selected (--stages)"}
    rows = cmd_install.plan(sw, setup, json.loads(status_line(installed=dict(REV), gpu=False)), None, False)
    assert {r["stage"]: r["action"] for r in rows}["isaacsim"] == "not-run"
