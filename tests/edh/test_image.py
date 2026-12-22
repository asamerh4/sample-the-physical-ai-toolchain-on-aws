"""Tests for `pai edh image bake|list|show`, the version catalog helpers and the pai-isaacsim6 recipe folder.

The bake is EDH-native: a temporary EDH desktop on EDH's own Ubuntu 24.04 x86_64 stack, EDH's bootstrap (and its
NVIDIA driver), PAI's SSM documents, EC2 CreateImage with the caller's credentials, then EDH deletes the desktop.
Offline: EDH is a recording fake of the desktop API; boto3 is replaced by in-memory fakes that check every request
against botocore's own service models (unknown parameters or wrong types fail the test). Nothing is launched.
The list and show tests keep using the shared fakes of fixtures/i5.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import pathlib
import re
import shutil
import subprocess
from datetime import datetime, timezone

import click
import pytest
from botocore.exceptions import ClientError, WaiterError
from botocore.session import get_session
from botocore import xform_name
from botocore.validate import validate_parameters
from click.testing import CliRunner

from pai.edh import cmd_desktop, cmd_image
from pai.edh.client import EdhCapacityError
from pai.edh.config import EdhSettings

HERE = pathlib.Path(__file__).parent
REPO = HERE.parents[1]
FIXTURES = HERE / "fixtures" / "i5"
_spec = importlib.util.spec_from_file_location("i5_aws_fakes", FIXTURES / "aws_fakes.py")
fakes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fakes)

RECIPE_DIR = cmd_image.images_dir() / "pai-isaacsim6"
BOOT_UNIT_DIR = REPO / "edh-on-aws" / "desktop" / "image"  # the X boot unit that image-prepare installs
CATALOG_N = "/physical-ai/edh/images/pai-isaacsim6"

CLUSTER = "edh-test1"
USER = "jdoe"
REGION = "us-east-2"
ACCOUNT = "111122223333"
PROJECT = "pai-image-bake"
PREFIX = f"physical-ai-dev-edh-{CLUSTER}-desktop"
LOG_GROUP = f"/aws/ssm/{PREFIX}"
BASE_AMI = "ami-1aaaaaaaaaaaaaaa1"
PAI_AMI = "ami-1ccccccccccccccc1"
NEW_AMI = "ami-1eeeeeeeeeeeeeee1"
BUILDER_IID = "i-1bbbbbbbbbbbbbbb1"
OTHER_IID = "i-1ddddddddddddddd1"
U_BUILDER = "00000000-0000-4000-8000-0000000000b9"
U_OTHER = "00000000-0000-4000-8000-0000000000d1"
LAB_COMMIT = "e3f7d9ff1f5d7f8280de3ece9000b7117f66bcf4"
SETUP_STEPS = ["s00-prepare", "s10-preflight", "s20-base", "s25-owner", "s30-isaacsim", "s40-isaaclab",
               "s50-containers", "s60-pai", "s70-owner-trees", "s90-verify", "s99-finish"]
STEPS = {"setup": SETUP_STEPS, "image-prepare": ["s00-prepare", "s10-builder", "s99-finish"],
         "image-generalize": ["s00-check", "s10-generalize"], "addon-tools": ["s00-prepare", "s10-check",
                                                                              "s20-tools", "s99-finish"]}
MANIFEST = {"schema": "pai.desktop.image-manifest/1", "release": 3, "isaac_sim": {"version": "6.2.0.0"},
            "isaac_lab": {"version": "v3.0.0", "commit": LAB_COMMIT},
            "nvidia": {"driver_version": "595.58.03", "minimum_major": 580, "source": "edh-bootstrap"},
            "os": {"ubuntu": "24.04", "kernel": "6.17.0-1010-aws"}, "edh": {"version": "26.11.0"}}
BUILDER_FACTS = {"nvidia": {"driver_version": "595.58.03"}, "os": {"kernel": "6.17.0-1010-aws"}}
USER_SCOPE = json.loads((REPO / "pai" / "edh" / "scopes" / "user.json").read_text())

# ----------------------------------------------------------------------------------------------- AWS fakes

BOTO = get_session()
_MODELS = {}


def _model(service):
    if service not in _MODELS:
        model = BOTO.get_service_model(service)
        _MODELS[service] = (model, {xform_name(op): op for op in model.operation_names})
    return _MODELS[service]


def check_request(service, method, kwargs):
    """Fail the test when a request does not fit the AWS API (botocore's own model)."""
    model, operations = _model(service)
    assert method in operations, f"{service} has no operation {method}"
    shape = model.operation_model(operations[method]).input_shape
    if shape is not None:
        validate_parameters(kwargs, shape)


def client_error(code, message="", operation="Operation"):
    return ClientError({"Error": {"Code": code, "Message": message}}, operation)


def software(**overrides):
    keys = ("setup", "image-prepare", "image-generalize", "addon-tools", "addon-ros2", "addon-isaaclab-image",
            "status", "cancel", "logs")
    doc = {"schema": "pai.edh.desktop-software/1", "cluster_id": CLUSTER, "release": 3, "min_release": 3,
           "setup_revision": "9a7e5c1f0b2d4e6a", "log_group": LOG_GROUP,
           "documents": {k: {"name": f"{PREFIX}-{k}", "version": "4"} for k in keys}}
    doc.update(overrides)
    return doc


RUN_ID_PARAM = {"type": "String", "default": "manual", "interpolationType": "ENV_VAR",
                "allowedPattern": "^[a-z0-9][a-z0-9-]{2,62}$"}


TARGET_RULES = {"setup": "desktop-or-builder", "image-prepare": "bake-desktop",
                "image-generalize": "builder-or-bake-desktop"}


def document_content(key, rule=None, bake_project=PROJECT):
    """A rendered PAI Command document as the renderer writes it: runtime lines, pins, then the body."""
    parameters = {"RunId": RUN_ID_PARAM}
    pins = {}
    runtime = (f"PAI_RELEASE='3' PAI_DOC='{key}' PAI_KIND='x'\n"
               f"PAI_TARGET_RULE='{rule or TARGET_RULES.get(key, 'desktop')}' PAI_DOC_REV='0a1b' PAI_PRELUDE_REV='2c3d'\n"
               f"SITE_CLUSTER_ID='{CLUSTER}'\nSITE_IMAGE_BAKE_PROJECT='{bake_project}'\n")
    if key == "setup":
        parameters.update({
            "Stages": {"type": "String", "default": "all", "interpolationType": "ENV_VAR",
                       "allowedPattern": "^(all|[a-z]{3,12}(,[a-z]{3,12}){0,5})$"},
            "Mode": {"type": "String", "default": "install", "allowedValues": ["install", "repair", "bake"]},
            "Smoke": {"type": "String", "default": "no", "allowedValues": ["no", "yes"]},
            "AcceptEula": {"type": "String", "default": "no", "allowedValues": ["no", "yes"]}})
        pins = {"s10-preflight": "readonly PIN_DRIVER_MIN_MAJOR='580'\n",
                "s30-isaacsim": "readonly PIN_ISAAC_SIM_VERSION='6.2.0.0'\n",
                "s40-isaaclab": f"readonly PIN_ISAAC_LAB_VERSION='v3.0.0'\nreadonly PIN_ISAAC_LAB_COMMIT='{LAB_COMMIT}'\n"}
    elif key.startswith("addon-"):
        parameters["Mode"] = {"type": "String", "default": "install", "allowedValues": ["install", "repair", "remove"]}
    steps = [{"action": "aws:runShellScript", "name": name, "precondition": {"StringEquals": ["platformType", "Linux"]},
              "inputs": {"timeoutSeconds": "600", "runCommand": ["#!/bin/bash\n" + runtime + pins.get(name, "") + "true\n"]}}
             for name in STEPS.get(key, ["s00-prepare", "s99-finish"])]
    return {"schemaVersion": "2.2", "description": f"PAI desktop {key}", "parameters": parameters, "mainSteps": steps}


def ubuntu_image(ami_id=BASE_AMI):
    return {"ImageId": ami_id, "Name": "ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-20261201",
            "State": "available", "Architecture": "x86_64", "Public": True, "Tags": []}


GPU_TYPES = {"g6e.2xlarge": 1, "g6e.4xlarge": 1, "g6e.12xlarge": 4, "g7.4xlarge": 1, "m7i.xlarge": 0}


class BakeAws:
    """boto3.Session stand-in for the bake: records calls, checks shapes, plays SSM runs and EC2 images."""

    def __init__(self):
        self.region_name = REGION
        self.calls = []
        self.arn = f"arn:aws:sts::{ACCOUNT}:assumed-role/AWSReservedSSO_PaiImageOwner_0a1b2c3d4e5f6a7b/{USER}"
        self.parameters = {cmd_image.DESKTOP_SOFTWARE_PARAMETER: json.dumps(software())}
        self.documents = {f"{PREFIX}-{k}": document_content(k) for k in software()["documents"]}
        self.images = {BASE_AMI: ubuntu_image(), PAI_AMI: {**fakes.pai_image(PAI_AMI), "Public": False}}
        self.instances = {}
        self.offered = {t for t in GPU_TYPES}
        self.commands = {}
        self.outcomes = {}       # document key -> {"status", "details", "fail_step", "rc", "output"}
        self.outputs = {("image-prepare", "s10-builder"): "builder ok\nPAI-IMAGE-BUILDER " + json.dumps(BUILDER_FACTS),
                        ("image-generalize", "s10-generalize"): "removed per-owner state\nPAI-IMAGE-MANIFEST "
                        + json.dumps(MANIFEST, sort_keys=True)}
        self.errors = {}         # operation -> exception raised once
        self.waiter_errors = {}  # waiter name -> exception
        self.interrupt_after = None
        self.price = "3.0042400000"
        self.log_events = []

    def client(self, name, **kwargs):
        return {"sts": _Sts, "ssm": _Ssm, "ec2": _Ec2, "logs": _Logs, "pricing": _Pricing}[name](self)

    def record(self, service, operation, kwargs):
        check_request(service, operation, kwargs)
        self.calls.append((service, operation, copy.deepcopy(kwargs)))
        if operation in self.errors:
            raise self.errors.pop(operation)

    def ops(self, operation):
        return [k for _, o, k in self.calls if o == operation]

    def mutations(self):
        return [(s, o) for s, o, k in self.calls if o in ("send_command", "create_image", "put_parameter")
                and not k.get("DryRun")]

    def key_of(self, document_name):
        assert document_name.startswith(PREFIX + "-"), document_name
        return document_name[len(PREFIX) + 1:]

    def launch(self, instance_id, tags):
        self.instances[instance_id] = {"InstanceId": instance_id, "InstanceType": "g6e.4xlarge",
                                       "Architecture": "x86_64", "State": {"Name": "running"},
                                       "LaunchTime": "2026-12-18T10:00:00Z", "MetadataOptions": {
                                           "InstanceMetadataTags": "enabled"},
                                       "Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}


class _Client:
    service = ""

    def __init__(self, session):
        self.s = session

    def _r(self, operation, kwargs):
        self.s.record(self.service, operation, kwargs)


class _Sts(_Client):
    service = "sts"

    def get_caller_identity(self, **kw):
        self._r("get_caller_identity", kw)
        return {"Account": ACCOUNT, "Arn": self.s.arn, "UserId": "AROAEXAMPLE:" + USER}


class _Pricing(_Client):
    service = "pricing"

    def get_products(self, **kw):
        self._r("get_products", kw)
        product = {"terms": {"OnDemand": {"T": {"priceDimensions": {"D": {"pricePerUnit": {"USD": self.s.price}}}}}}}
        return {"PriceList": [json.dumps(product)]}


class _Logs(_Client):
    service = "logs"

    def filter_log_events(self, **kw):
        self._r("filter_log_events", kw)
        if kw["logGroupName"] != LOG_GROUP:
            raise client_error("ResourceNotFoundException", "The specified log group does not exist.")
        return {"events": [e for e in self.s.log_events if e["stream"].startswith(kw["logStreamNamePrefix"])]}


class _Ssm(_Client):
    service = "ssm"

    def get_parameter(self, **kw):
        self._r("get_parameter", kw)
        if kw["Name"] not in self.s.parameters:
            raise client_error("ParameterNotFound", kw["Name"], "GetParameter")
        return {"Parameter": {"Name": kw["Name"], "Value": self.s.parameters[kw["Name"]], "Type": "String"}}

    def get_parameters_by_path(self, **kw):
        self._r("get_parameters_by_path", kw)
        return {"Parameters": []}

    def get_document(self, **kw):
        self._r("get_document", kw)
        if kw["Name"] not in self.s.documents:
            raise client_error("InvalidDocument", "Document not found", "GetDocument")
        return {"Name": kw["Name"], "DocumentVersion": "4", "Status": "Active", "DocumentType": "Command",
                "DocumentFormat": "JSON", "Content": json.dumps(self.s.documents[kw["Name"]])}

    def send_command(self, **kw):
        self._r("send_command", kw)
        key = self.s.key_of(kw["DocumentName"])
        command_id = f"{len(self.s.commands) + 1:08x}-aaaa-4bbb-8ccc-dddddddddddd"
        self.s.commands[command_id] = {"key": key, "kw": kw, "polls": 0}
        return {"Command": {"CommandId": command_id, "DocumentName": kw["DocumentName"], "Status": "Pending"}}

    def _plugins(self, command, final):
        key = command["key"]
        outcome = self.s.outcomes.get(key, {})
        steps = STEPS.get(key, ["s00-prepare", "s99-finish"])
        if not final:
            return "InProgress", "InProgress", [
                {"Name": n.replace("-", "_"), "Status": "InProgress" if i == 0 else "Pending", "ResponseCode": -1}
                for i, n in enumerate(steps)]
        status = outcome.get("status", "Success")
        fail, rc = outcome.get("fail_step"), outcome.get("rc", 1)
        plugins, failed = [], False
        for name in steps:
            if name == fail:
                plugins.append({"Name": name.replace("-", "_"), "Status": status if status != "Success" else "Failed", "ResponseCode": rc,
                                "StatusDetails": outcome.get("details", status)})
                failed = True
            elif failed and name != steps[-1]:
                plugins.append({"Name": name.replace("-", "_"), "Status": "Cancelled", "ResponseCode": -1})
            else:
                plugins.append({"Name": name.replace("-", "_"), "Status": "Success", "ResponseCode": 0})
        return status, outcome.get("details", status), plugins

    def list_command_invocations(self, **kw):
        self._r("list_command_invocations", kw)
        command = self.s.commands[kw["CommandId"]]
        command["polls"] += 1
        if self.s.interrupt_after and command["key"] == self.s.interrupt_after:
            raise KeyboardInterrupt
        if command["polls"] == 1:
            return {"CommandInvocations": []}                  # SSM is eventually consistent
        status, details, plugins = self._plugins(command, final=command["polls"] > 2)
        return {"CommandInvocations": [{"CommandId": kw["CommandId"], "InstanceId": kw["InstanceId"], "Status": status,
                                        "StatusDetails": details, "CommandPlugins": plugins}]}

    def get_command_invocation(self, **kw):
        self._r("get_command_invocation", kw)
        command = self.s.commands[kw["CommandId"]]
        outcome = self.s.outcomes.get(command["key"], {})
        step = str(kw.get("PluginName") or "").replace("_", "-")  # Run Command plugin s20_base is step s20-base
        if step == outcome.get("fail_step"):
            text = outcome.get("output", "")
        else:
            text = self.s.outputs.get((command["key"], step), "ok\n")
        return {"CommandId": kw["CommandId"], "InstanceId": kw["InstanceId"], "Status": "Success",
                "StandardOutputContent": text, "StandardErrorContent": ""}


class _Waiter:
    def __init__(self, session, name):
        model = BOTO.get_waiter_model("ec2")
        names = {xform_name(n): n for n in model.waiter_names}
        assert name in names, f"EC2 has no waiter {name}"
        self.s, self.name = session, name
        self.operation = xform_name(model.get_waiter(names[name]).operation)

    def wait(self, **kw):
        assert set(kw.get("WaiterConfig", {})) <= {"Delay", "MaxAttempts"}
        check_request("ec2", self.operation, {k: v for k, v in kw.items() if k != "WaiterConfig"})
        self.s.calls.append(("ec2", f"wait_{self.name}", copy.deepcopy(kw)))
        if self.name in self.s.waiter_errors:
            raise self.s.waiter_errors[self.name]
        if self.name == "image_available":
            for image_id in kw["ImageIds"]:
                self.s.images[image_id]["State"] = "available"
        if self.name == "instance_stopped":
            for instance_id in kw["InstanceIds"]:
                assert self.s.instances[instance_id]["State"]["Name"] == "stopped", "EDH did not stop the builder"


class _Ec2(_Client):
    service = "ec2"

    def describe_instance_types(self, **kw):
        self._r("describe_instance_types", kw)
        items = []
        for itype in kw["InstanceTypes"]:
            if itype not in GPU_TYPES:
                raise client_error("InvalidInstanceType", f"The following supplied instance types do not exist: [{itype}]")
            item = {"InstanceType": itype, "ProcessorInfo": {"SupportedArchitectures": ["x86_64"]},
                    "VCpuInfo": {"DefaultVCpus": 16}}
            if GPU_TYPES[itype]:
                item["GpuInfo"] = {"Gpus": [{"Name": "L40S", "Manufacturer": "NVIDIA", "Count": GPU_TYPES[itype]}]}
            items.append(item)
        return {"InstanceTypes": items}

    def describe_instance_type_offerings(self, **kw):
        self._r("describe_instance_type_offerings", kw)
        assert kw["LocationType"] == "region"
        wanted = kw["Filters"][0]["Values"][0]
        return {"InstanceTypeOfferings": [{"InstanceType": wanted, "Location": REGION}] if wanted in self.s.offered else []}

    def describe_images(self, **kw):
        self._r("describe_images", kw)
        if kw.get("ImageIds"):
            missing = [i for i in kw["ImageIds"] if i not in self.s.images]
            if missing:
                raise client_error("InvalidAMIID.NotFound", f"The image id '[{missing[0]}]' does not exist")
            return {"Images": [copy.deepcopy(self.s.images[i]) for i in kw["ImageIds"]]}
        return {"Images": [copy.deepcopy(i) for i in self.s.images.values()
                           if any(t["Key"] == "pai:stack" for t in i.get("Tags") or [])]}

    def describe_instances(self, **kw):
        self._r("describe_instances", kw)
        if kw.get("InstanceIds"):
            found = [copy.deepcopy(self.s.instances[i]) for i in kw["InstanceIds"] if i in self.s.instances]
        else:
            found = []
            for instance in self.s.instances.values():
                tags = {t["Key"]: t["Value"] for t in instance["Tags"]}
                ok = instance["State"]["Name"] != "terminated"
                for flt in kw.get("Filters") or []:
                    if flt["Name"].startswith("tag:"):
                        value = tags.get(flt["Name"][4:], "")
                        ok = ok and any(re.fullmatch(v.replace("*", ".*"), value) for v in flt["Values"])
                    elif flt["Name"] == "instance-state-name":
                        ok = ok and instance["State"]["Name"] in flt["Values"]
                if ok:
                    found.append(copy.deepcopy(instance))
        return {"Reservations": [{"Instances": found}] if found else []}

    def create_image(self, **kw):
        self._r("create_image", kw)
        if kw.get("DryRun"):
            raise client_error("DryRunOperation", "Request would have succeeded, but DryRun flag is set.", "CreateImage")
        assert self.s.instances[kw["InstanceId"]]["State"]["Name"] == "stopped", "capture of a running builder"
        tags = kw["TagSpecifications"][0]["Tags"]
        self.s.images[NEW_AMI] = {"ImageId": NEW_AMI, "Name": kw["Name"], "State": "pending", "Architecture": "x86_64",
                                  "Public": False, "OwnerId": ACCOUNT, "Tags": tags}
        return {"ImageId": NEW_AMI}

    def get_waiter(self, name):
        return _Waiter(self.s, name)


# ----------------------------------------------------------------------------------------------- EDH fake

P = cmd_desktop


def stack_record(stack_id, name, *, arch="x86_64", base_os="ubuntu2404", ami=BASE_AMI, projects=("default", PROJECT),
                 created_by="SOCA_DEFAULT_INSTALLER", types=("g6e.2xlarge", "g6e.4xlarge", "g6e.12xlarge", "g7.4xlarge",
                                                             "m7i.xlarge")):
    return {"id": stack_id, "stack_name": name, "ami_id": ami, "ami_arch": arch, "ami_base_os": base_os,
            "ami_root_disk_size": 0, "os_family": "linux", "share_scope": "cluster", "is_active": True,
            "created_by": created_by, "allowed_projects": list(projects),
            "profile": {"id": 1, "profile_name": "default", "max_root_size": 1000,
                        "allowed_instance_types": json.dumps({arch: list(types)})}}


class FakeEdh:
    """The owner-scoped EDH desktop API for one user; launching the builder registers its instance in EC2."""

    def __init__(self, aws, user=USER):
        self.aws, self.user = aws, user
        self.calls = []
        self.stacks = [stack_record(9, "Ubuntu 24.04"), stack_record(8, "Ubuntu 24.04", arch="arm64"),
                       stack_record(21, "pai-isaacsim6", ami=PAI_AMI, created_by="admin", projects=("pai", PROJECT))]
        self.desktops = {U_OTHER: {"session_uuid": U_OTHER, "session_name": "isaac01", "session_state": "running",
                                   "os_family": "linux", "instance_id": OTHER_IID, "session_owner": user}}
        self.boot = [("pending", False, None), ("pending", True, None), ("running", True, "Online")]
        self.polls = 0
        self.fail = {}
        self.owner_tag = user

    def request(self, method, path, params=None, json=None, form=None, **kwargs):
        self.calls.append({"method": method, "path": path, "params": copy.deepcopy(params), "form": copy.deepcopy(form)})
        failure = self.fail.get((method, path))
        if failure is not None:
            raise failure
        if (method, path) == ("GET", P.P_PERMISSIONS):
            return {"user": self.user, "software_stacks": copy.deepcopy(self.stacks)}
        if (method, path) == ("GET", P.P_SPECS):
            return {t: {"vcpu": 16, "gpu": 1, "gpu_name": "L40S", "arch": "x86_64"} for t in params["instance_types"].split(",")}
        if (method, path) == ("GET", P.P_LIST):
            assert params["is_active"] in ("true", "false")
            uuid = params.get("session_uuid")
            if uuid:
                self._advance(uuid)
                return {u: copy.deepcopy(d) for u, d in self.desktops.items() if u == uuid}
            return copy.deepcopy(self.desktops)
        if (method, path) == ("POST", P.P_CREATE):
            self.desktops[U_BUILDER] = {
                "session_uuid": U_BUILDER, "session_name": form["session_name"], "session_state": "pending",
                "session_owner": self.user, "session_project": form["project"], "instance_id": None,
                "instance_type": form["instance_type"], "os_family": "linux", "ssm_ping_status": None,
                "session_local_admin_password": "FAKE-LOCAL-ADMIN-PASSWORD",
                "connection_string": "https://dcv.example.com/?authToken=FAKE-DCV-AUTHTOKEN"}
            return "Your session has been initiated"
        if (method, path) == ("PUT", P.P_SCHEDULE):
            return "Schedule updated"
        if (method, path) == ("PUT", P.P_STOP):
            desktop = self.desktops[form["session_uuid"]]
            desktop["session_state"] = "stopped"
            self.aws.instances[desktop["instance_id"]]["State"] = {"Name": "stopped"}
            return "Stop requested"
        if (method, path) == ("DELETE", P.P_DELETE):
            desktop = self.desktops.pop(form["session_uuid"])
            if desktop.get("instance_id") in self.aws.instances:
                self.aws.instances[desktop["instance_id"]]["State"] = {"Name": "terminated"}
            return "Delete requested"
        raise AssertionError(f"unexpected EDH call {method} {path}")

    def _advance(self, uuid):
        desktop = self.desktops.get(uuid)
        if uuid != U_BUILDER or desktop is None or desktop["session_state"] not in ("pending", "placing"):
            return
        state, has_instance, ping = self.boot[min(self.polls, len(self.boot) - 1)]
        self.polls += 1
        desktop.update(session_state=state, ssm_ping_status=ping, last_checkpoint="bootstrap" if state == "pending" else "ready")
        if has_instance and not desktop["instance_id"]:
            desktop["instance_id"] = BUILDER_IID
            self.aws.launch(BUILDER_IID, {"Name": f"{CLUSTER}-{desktop['session_name']}-{self.owner_tag}",
                                          "edh:ClusterId": CLUSTER, "edh:NodeType": "dcv_node",
                                          "edh:JobOwner": self.owner_tag, "edh:JobProject": desktop["session_project"],
                                          "edh:JobName": desktop["session_name"], "edh:DCVSessionUUID": uuid})

    def writes(self):
        return [(c["method"], c["path"]) for c in self.calls if c["method"] != "GET"]


def allowed_by(scope, method, path):
    for pattern, methods in scope["allow"].items():
        matches = path == pattern or (pattern.endswith("/*") and path.startswith(pattern[:-1]))
        if matches and (method in methods or "*" in methods):
            return True
    return False


# ----------------------------------------------------------------------------------------------- harness

class Clock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        self.t += 1
        return self.t

    def sleep(self, seconds):
        self.t += seconds


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(cmd_image, "_sleep", c.sleep)
    monkeypatch.setattr(cmd_image, "_monotonic", c.monotonic)
    return c


@click.group()
@click.pass_context
def edh(ctx):
    ctx.ensure_object(dict)


cmd_image.register(edh)


def settings(**overrides):
    values = dict(cluster_id=CLUSTER, endpoint="https://edh.example.com", user=USER, region=REGION)
    values.update(overrides)
    return EdhSettings(**values)


def invoke(args, aws, client=None, **overrides):
    obj = {"settings": settings(**overrides), "aws_session": aws}
    if client is not None:
        obj["client"] = client
    return CliRunner().invoke(edh, ["image", *args], obj=obj, catch_exceptions=False)


@pytest.fixture
def bake_kit(clock):
    aws = BakeAws()
    return aws, FakeEdh(aws)


def bake(kit, *args):
    aws, client = kit
    return invoke(["bake", *args], aws, client)


def sent_keys(aws):
    return [aws.key_of(k["DocumentName"]) for k in aws.ops("send_command")]


# ----------------------------------------------------------------------------------------------- bake: dry run

def test_bake_help_describes_the_edh_native_flow_without_the_old_builder_options(bake_kit):
    text = bake(bake_kit, "--help").output
    for word in ("--execute", "--project", "--stack", "--boot-timeout", "--keep-builder-on-failure",
                 "EDH's own Ubuntu 24.04 x86_64", "PAI never installs a driver"):
        assert word in text, word
    for old in ("--subnet-id", "--security-group-id", "--instance-profile", "--source-url", "--base-ami"):
        assert old not in text, old


def test_bake_dry_run_reads_only_and_prints_the_plan(bake_kit):
    aws, client = bake_kit
    result = bake(bake_kit)
    assert result.exit_code == 0, result.output
    for text in ("dry run", "pai-isaacsim6 2026.12.3", "stack 'Ubuntu 24.04' (id 9)", "project pai-image-bake",
                 "owner jdoe", "g6e.4xlarge (1 x NVIDIA L40S)", "150 GiB", "Isaac Sim 6.2.0.0", "Isaac Lab v3.0.0",
                 "release 3, revision 9a7e5c1f0b2d4e6a", f"{PREFIX}-image-prepare", f"{PREFIX}-setup",
                 f"{PREFIX}-image-generalize", LOG_GROUP, "PAI never installs, upgrades or replaces it",
                 "about $8 for a typical bake", "pai edh admin stack create --from-image <ami-id>"):
        assert text in result.output, text
    assert aws.mutations() == []
    assert client.writes() == []


def test_bake_dry_run_json_shows_the_exact_requests(bake_kit):
    aws, _ = bake_kit
    result = bake(bake_kit, "--json")
    doc = json.loads(result.stdout)
    assert doc["schema"] == "pai.edh/v1" and doc["command"] == "image.bake" and doc["ok"] is True
    data = doc["data"]
    assert data["dry_run"] is True and data["project"] == PROJECT and data["stack"]["id"] == 9
    assert re.fullmatch(r"bake-\d{14}-[0-9a-f]{6}", data["run_id"])
    assert re.fullmatch(r"paibake\d{10}[0-9a-f]{4}", data["builder_name"])
    assert re.fullmatch(r"pai-isaacsim6-2026\.12\.3-\d{12}", data["image_name"])
    assert data["edh_create"] == {"session_name": data["builder_name"], "instance_type": "g6e.4xlarge",
                                  "software_stack_id": "9", "project": PROJECT, "session_type": "console",
                                  "hibernate": "false", "tenancy": "default", "nested_virtualization": "false",
                                  "spot": "false", "subnet_id": "auto", "disk_size": "150"}
    keys = [c["key"] for c in data["send_commands"]]
    assert keys == ["image-prepare", "setup", "image-generalize"]
    requests = {c["key"]: c["request"] for c in data["send_commands"]}
    assert requests["setup"]["Parameters"] == {"RunId": [data["run_id"] + "-setup"], "Stages": ["all"],
                                               "Mode": ["install"], "Smoke": ["no"], "AcceptEula": ["no"]}
    assert requests["image-prepare"]["Parameters"] == {"RunId": [data["run_id"] + "-prep"]}
    assert requests["image-generalize"]["Parameters"] == {"RunId": [data["run_id"] + "-gen"]}
    assert requests["setup"]["TimeoutSeconds"] == 1800 and requests["image-generalize"]["TimeoutSeconds"] == 600
    for request in requests.values():
        assert request["DocumentVersion"] == "$DEFAULT" and request["MaxConcurrency"] == "1"
        assert request["CloudWatchOutputConfig"] == {"CloudWatchLogGroupName": LOG_GROUP, "CloudWatchOutputEnabled": True}
        assert len(request["Comment"]) <= 100 and USER not in request["Comment"]
        assert not any(k.startswith("Output") or k in ("ServiceRoleArn", "NotificationConfig") for k in request)
        check_request("ssm", "send_command", {**request, "InstanceIds": [BUILDER_IID]})
    tags = data["image_tags"]
    assert tags["pai:stack"] == "pai-isaacsim6" and tags["pai:protected"] == "true" and tags["pai:validated"] == "false"
    assert tags["pai:base-os"] == "ubuntu2404" and tags["pai:builder"] == "edh-desktop"
    assert not any(k.startswith("edh:") for k in tags) and CLUSTER not in json.dumps(tags)
    windows = [d for d in data["schedule"].values() if d["stop"] > d["start"]]
    assert windows and all(d["start"] == 0 for d in windows)
    assert data["price"]["amount"] == pytest.approx(3.00424)


def test_bake_refuses_when_pai_documents_are_not_deployed(bake_kit):
    aws, client = bake_kit
    del aws.parameters[cmd_image.DESKTOP_SOFTWARE_PARAMETER]
    result = bake(bake_kit)
    assert result.exit_code == cmd_image.EXIT_NOT_FOUND
    assert "not deployed" in result.output and "enable_desktop_image_documents = true" in result.output
    assert client.calls == []


def test_bake_refuses_without_the_image_documents(bake_kit):
    aws, _ = bake_kit
    doc = software()
    del doc["documents"]["image-generalize"]
    aws.parameters[cmd_image.DESKTOP_SOFTWARE_PARAMETER] = json.dumps(doc)
    result = bake(bake_kit)
    assert result.exit_code == cmd_image.EXIT_NOT_FOUND
    assert "image-generalize" in result.output and "image documents" in result.output


def test_bake_refuses_image_documents_that_run_only_on_driver_free_builders(bake_kit):
    aws, client = bake_kit
    aws.documents[f"{PREFIX}-image-prepare"] = document_content("image-prepare", rule="builder")
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == cmd_image.EXIT_NOT_FOUND
    assert "image-prepare" in result.output and "runs only on driver-free PAI image builders" in result.output
    assert client.writes() == [] and aws.mutations() == []          # refused before any GPU time


def test_the_rendered_image_documents_pass_the_bakes_own_target_check():
    """The renderer and the bake agree: every document a bake sends runs on a desktop of the image-bake project,
    and image-prepare runs nowhere else (no driver-free builder, no kernel line)."""
    desktop = pathlib.Path(__file__).resolve().parents[2] / "edh-on-aws" / "desktop"
    spec = importlib.util.spec_from_file_location("pai_desktop_render_for_bake", desktop / "render.py")
    render = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(render)
    rendered = render.render(json.loads((desktop / "site.example.json").read_text()))
    documents = {}
    for key in ("setup", "image-prepare", "image-generalize"):
        text = "\n".join(c for step in rendered.objects[key]["mainSteps"] for c in step["inputs"]["runCommand"])
        rule, project = cmd_image.TARGET_RULE_RE.search(text), cmd_image.BAKE_PROJECT_LINE_RE.search(text)
        documents[key] = {"name": f"{PREFIX}-{key}", "target_rule": rule.group(1) if rule else None,
                          "bake_project": project.group(1) if project else None,
                          "pins": dict(cmd_image.PIN_LINE_RE.findall(text))}
    assert documents["image-prepare"]["target_rule"] == "bake-desktop"
    assert "IMAGE_KERNEL_LINE" not in documents["image-prepare"]["pins"]
    cmd_image.check_documents_for_a_bake_desktop(documents, "pai-image-bake")   # no Exit
    with pytest.raises(cmd_image.Exit):
        cmd_image.check_documents_for_a_bake_desktop(documents, "another-project")


def test_bake_takes_the_project_from_the_deployed_documents(bake_kit):
    aws, client = bake_kit
    for key in ("setup", "image-prepare", "image-generalize"):
        aws.documents[f"{PREFIX}-{key}"] = document_content(key, bake_project="team-bake")
    client.stacks[0]["allowed_projects"] = ["default", "team-bake"]
    data = json.loads(bake(bake_kit, "--json").stdout)["data"]
    assert data["project"] == "team-bake" and data["edh_create"]["project"] == "team-bake"
    result = bake(bake_kit, "--project", PROJECT)
    assert result.exit_code == cmd_image.EXIT_USAGE and "bake only on desktops of EDH project team-bake" in result.output
    assert client.writes() == []


def test_bake_refuses_documents_of_another_cluster(bake_kit):
    aws, _ = bake_kit
    aws.parameters[cmd_image.DESKTOP_SOFTWARE_PARAMETER] = json.dumps(software(cluster_id="edh-other"))
    result = bake(bake_kit)
    assert result.exit_code == cmd_image.EXIT_USAGE and "edh-other" in result.output


def test_bake_refuses_the_shared_role_of_a_desktop(bake_kit):
    aws, client = bake_kit
    aws.arn = f"arn:aws:sts::{ACCOUNT}:assumed-role/VdiNodeRole/i-1aaaaaaaaaaaaaaa1"
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == cmd_image.EXIT_AUTH
    assert "instance's role" in result.output and "aws sso login" in result.output
    assert client.calls == [] and aws.mutations() == []


@pytest.mark.parametrize("itype,text", [("m7i.xlarge", "not a single-GPU NVIDIA"), ("g6e.12xlarge", "not a single-GPU"),
                                        ("g9.xlarge", "not an EC2 instance type"), ("g6e.2xlarge", "not offered")])
def test_bake_refuses_unsuitable_builder_types(bake_kit, itype, text):
    aws, client = bake_kit
    aws.offered.discard("g6e.2xlarge")
    result = bake(bake_kit, "--instance-type", itype)
    assert result.exit_code == cmd_image.EXIT_USAGE
    assert text in result.output
    assert client.writes() == []


def test_bake_needs_edhs_ubuntu_stack_in_the_bake_project(bake_kit):
    aws, client = bake_kit
    client.stacks[0]["allowed_projects"] = ["default"]
    result = bake(bake_kit)
    assert result.exit_code == cmd_image.EXIT_NOT_FOUND
    assert "not attached to project pai-image-bake" in result.output and "OP-C4.1" in result.output
    assert "pai-image-owners" in result.output


def test_bake_refuses_another_base_os_or_a_pai_image_as_the_base(bake_kit):
    aws, client = bake_kit
    result = bake(bake_kit, "--stack", "8")
    assert result.exit_code == cmd_image.EXIT_USAGE and "Ubuntu 24.04 x86_64" in result.output
    result = bake(bake_kit, "--stack", "pai-isaacsim6")
    assert result.exit_code == cmd_image.EXIT_USAGE and "never from an earlier PAI image" in result.output
    assert client.writes() == []


def test_bake_refuses_a_size_the_stack_does_not_allow(bake_kit):
    aws, client = bake_kit
    client.stacks[0]["profile"]["allowed_instance_types"] = json.dumps({"x86_64": ["g6e.2xlarge", "g6e.8xlarge"]})
    result = bake(bake_kit)
    assert result.exit_code == cmd_image.EXIT_USAGE
    assert "not allowed by the profile" in result.output and "g6e.2xlarge, g6e.8xlarge" in result.output


def test_bake_refuses_add_ons_that_hold_one_users_data(bake_kit):
    result = bake(bake_kit, "--addons", "isaaclab-image")
    assert result.exit_code == cmd_image.EXIT_USAGE and "one user's own storage" in result.output


@pytest.mark.parametrize("args", [["--timeout", "10m"], ["--timeout", "13h"], ["--boot-timeout", "5m"],
                                  ["--recipe", "../etc"], ["--instance-type", "G6E"], ["--project", "bad name!"],
                                  ["--addons", "Tools"], ["--disk", "50"]])
def test_bake_validates_its_inputs(bake_kit, args):
    aws, client = bake_kit
    result = bake(bake_kit, *args)
    assert result.exit_code == cmd_image.EXIT_USAGE
    assert client.writes() == [] and aws.mutations() == []


def test_bake_at_edhs_desktop_limit_is_a_conflict(bake_kit):
    aws, client = bake_kit
    for n in range(2, 5):
        uuid = f"00000000-0000-4000-8000-0000000000e{n}"
        client.desktops[uuid] = {"session_uuid": uuid, "session_name": f"isaac0{n}", "session_state": "stopped",
                                 "os_family": "linux"}
    result = bake(bake_kit)
    assert result.exit_code == cmd_image.EXIT_CONFLICT and "EDH's limit" in result.output


def test_bake_warns_when_edh_reports_another_release(bake_kit):
    aws, client = bake_kit
    result = invoke(["bake"], aws, client, edh_version="27.3.0")
    assert result.exit_code == 0 and "EDH reports release 27.3.0" in result.output


def test_bake_execute_needs_yes_without_a_terminal(bake_kit):
    aws, client = bake_kit
    result = bake(bake_kit, "--execute")
    assert result.exit_code == cmd_image.EXIT_USAGE and "--yes" in result.output
    assert client.writes() == [] and aws.mutations() == []


# ----------------------------------------------------------------------------------------------- bake: execution

def test_bake_execute_builds_on_an_edh_desktop_and_deletes_it(bake_kit):
    aws, client = bake_kit
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == 0, result.output

    # EDH: create, hold for the bake, switch to on-demand, stop, delete. Nothing else is written.
    assert client.writes() == [("POST", P.P_CREATE), ("PUT", P.P_SCHEDULE), ("PUT", P.P_SCHEDULE), ("PUT", P.P_STOP),
                               ("DELETE", P.P_DELETE)]
    create = next(c for c in client.calls if c["path"] == P.P_CREATE)["form"]
    assert create["project"] == PROJECT and create["software_stack_id"] == "9" and create["session_type"] == "console"
    schedules = [json.loads(c["form"]["schedule"]) for c in client.calls if c["path"] == P.P_SCHEDULE]
    assert any(d["stop"] > 0 for d in schedules[0].values()), "the bake window holds the builder"
    assert all(d == {"start": 0, "stop": 0} for d in schedules[1].values()), "on-demand before the stop"

    # SSM: only PAI's documents, $DEFAULT, on the builder only; the setup runs as `desktop install` does.
    sends = aws.ops("send_command")
    assert sent_keys(aws) == ["image-prepare", "setup", "image-generalize"]
    assert {s["DocumentVersion"] for s in sends} == {"$DEFAULT"}
    assert all(s["InstanceIds"] == [BUILDER_IID] for s in sends)
    # One run id per document (a run id belongs to one document on the desktop), all of the same bake.
    run_ids = [s["Parameters"]["RunId"][0] for s in sends]
    assert len(set(run_ids)) == len(run_ids) and len({r.rsplit("-", 1)[0] for r in run_ids}) == 1
    assert all(re.fullmatch(r"[a-z0-9][a-z0-9-]{2,62}", r) for r in run_ids)
    assert sends[1]["Parameters"]["Mode"] == ["install"] and sends[1]["Parameters"]["Smoke"] == ["no"]
    assert not any(s["DocumentName"].startswith("AWS-") for s in sends)

    # EC2: the builder is checked, CreateImage is dry-run first, the capture happens on the stopped builder.
    order = [o for _, o, k in aws.calls if o in ("describe_instances", "create_image", "send_command",
                                                 "wait_instance_stopped", "wait_image_available")]
    assert order == ["describe_instances", "create_image", "send_command", "send_command", "send_command",
                     "wait_instance_stopped", "create_image", "wait_image_available"]
    dry, real = aws.ops("create_image")
    assert dry["DryRun"] is True and "DryRun" not in real and real["NoReboot"] is True
    assert real["InstanceId"] == BUILDER_IID and real["Name"].startswith("pai-isaacsim6-2026.12.3-")
    image_tags = {t["Key"]: t["Value"] for t in real["TagSpecifications"][0]["Tags"]}
    snap_tags = {t["Key"]: t["Value"] for t in real["TagSpecifications"][1]["Tags"]}
    assert [s["ResourceType"] for s in real["TagSpecifications"]] == ["image", "snapshot"]
    assert image_tags["pai:stack"] == "pai-isaacsim6" and image_tags["pai:protected"] == "true"
    assert image_tags["pai:validated"] == "false" and "pai:validated" not in snap_tags
    assert image_tags["pai:driver"] == "595.58.03" and image_tags["pai:driver-source"] == "edh-bootstrap"
    assert image_tags["pai:kernel"] == "6.17.0-1010-aws" and image_tags["pai:isaac-sim"] == "6.2.0.0"
    assert image_tags["pai:isaac-lab"] == "v3.0.0" and image_tags["pai:isaac-lab-commit"] == LAB_COMMIT
    assert image_tags["pai:base-ami"] == BASE_AMI and image_tags["pai:base-os"] == "ubuntu2404"
    assert image_tags["pai:desktop-release"] == "3" and image_tags["pai:edh-version"] == "26.11.0"
    assert image_tags["pai:bake-command-id"] == list(aws.commands)[-1]       # the generalize run holds the manifest
    expected = json.dumps(MANIFEST, sort_keys=True)
    assert image_tags["pai:manifest-sha256"] == hashlib.sha256(expected.encode()).hexdigest()
    every_tag = [*image_tags.items(), *snap_tags.items()]
    assert not any(k.startswith("edh:") for k, _ in every_tag) and not any(CLUSTER in v or USER == v for _, v in every_tag)

    # The AMI is private and available before EDH deletes the builder; the next step is printed.
    assert aws.images[NEW_AMI]["State"] == "available" and aws.images[NEW_AMI]["Public"] is False
    assert U_BUILDER not in client.desktops
    assert f"AMI {NEW_AMI}" in result.output and "NVIDIA 595.58.03 from EDH's bootstrap" in result.output
    assert f"pai edh admin stack create --from-image {NEW_AMI}" in result.output
    assert "FAKE-LOCAL-ADMIN-PASSWORD" not in result.output and "FAKE-DCV-AUTHTOKEN" not in result.output
    assert aws.mutations() == [("ssm", "send_command")] * 3 + [("ec2", "create_image")]


def test_bake_calls_edh_only_inside_the_user_token_scope(bake_kit):
    aws, client = bake_kit
    assert bake(bake_kit, "--execute", "--yes").exit_code == 0
    outside = [(c["method"], c["path"]) for c in client.calls if not allowed_by(USER_SCOPE, c["method"], c["path"])]
    assert outside == []
    assert not any(c["path"].startswith("/api/admin") for c in client.calls)


def test_bake_execute_json_is_one_envelope_with_the_result(bake_kit):
    result = bake(bake_kit, "--execute", "--yes", "--json")
    doc = json.loads(result.stdout)
    assert doc["ok"] is True and result.exit_code == 0
    data = doc["data"]
    assert data["ami_id"] == NEW_AMI and data["builder"] == {"name": data["builder_name"], "uuid": U_BUILDER,
                                                             "instance_id": BUILDER_IID, "deleted": True}
    assert [c["key"] for c in data["commands"]] == ["image-prepare", "setup", "image-generalize"]
    assert {c["status"] for c in data["commands"]} == {"Success"}
    assert data["next_steps"][-1] == f"pai edh admin stack create --from-image {NEW_AMI}"
    assert data["facts"]["driver"] == "595.58.03"


def test_bake_with_add_ons_runs_them_after_the_setup(bake_kit):
    aws, _ = bake_kit
    assert bake(bake_kit, "--execute", "--yes", "--addons", "tools").exit_code == 0
    assert sent_keys(aws) == ["image-prepare", "setup", "addon-tools", "image-generalize"]
    addon = aws.ops("send_command")[2]
    assert set(addon["Parameters"]) == {"RunId", "Mode"} and addon["Parameters"]["Mode"] == ["install"]


def test_bake_sends_only_parameters_the_deployed_document_declares(bake_kit):
    aws, _ = bake_kit
    content = aws.documents[f"{PREFIX}-setup"]
    del content["parameters"]["Smoke"], content["parameters"]["AcceptEula"]
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == 0
    assert set(aws.ops("send_command")[1]["Parameters"]) == {"RunId", "Stages", "Mode"}
    assert "has no parameter Smoke" in result.output and result.output.count("has no parameter Smoke") == 1


def test_a_failed_step_deletes_the_builder_and_creates_no_image(bake_kit):
    aws, client = bake_kit
    aws.outcomes["setup"] = {"status": "Failed", "fail_step": "s30-isaacsim", "rc": 1,
                             "output": "downloading\n\x1b[31mFATAL: the archive does not match the pinned digest\x1b[0m\n"}
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == cmd_image.EXIT_EDH
    assert "setup" in result.output and "in step s30-isaacsim (exit 1)" in result.output
    assert "the archive does not match the pinned digest" in result.output and "\x1b[" not in result.output
    assert LOG_GROUP in result.output and f"/{BUILDER_IID}/<step>/stdout" in result.output
    assert sent_keys(aws) == ["image-prepare", "setup"]
    assert [k.get("DryRun") for k in aws.ops("create_image")] == [True]
    assert ("DELETE", P.P_DELETE) in client.writes() and "deleted the builder" in result.output


@pytest.mark.parametrize("outcome,code", [
    ({"status": "Failed", "fail_step": "s10-preflight", "rc": 75}, cmd_image.EXIT_TIMEOUT),
    ({"status": "Failed", "fail_step": "s00-prepare", "rc": 65}, cmd_image.EXIT_USAGE),
    ({"status": "Failed", "fail_step": "s90-verify", "rc": 1}, cmd_image.EXIT_CHECKS_FAILED),
    ({"status": "Failed", "fail_step": "s00-prepare", "rc": 1, "details": "AccessDenied"}, cmd_image.EXIT_AUTH),
    ({"status": "Cancelled", "fail_step": "s30-isaacsim", "rc": 143}, cmd_image.EXIT_ABORTED),
    ({"status": "TimedOut", "fail_step": "s00-prepare", "rc": -1, "details": "DeliveryTimedOut"}, cmd_image.EXIT_TIMEOUT),
])
def test_step_results_map_to_the_documented_exit_codes(bake_kit, outcome, code):
    aws, client = bake_kit
    aws.outcomes["setup"] = outcome
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == code, result.output
    assert ("DELETE", P.P_DELETE) in client.writes()


def test_edhs_bootstrap_hint_names_no_workaround(bake_kit):
    aws, _ = bake_kit
    aws.outcomes["image-prepare"] = {"status": "Failed", "fail_step": "s10-builder", "rc": 75}
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == cmd_image.EXIT_TIMEOUT and "PAI does not work around EDH's bootstrap" in result.output
    assert sent_keys(aws) == ["image-prepare"]


def test_bake_keeps_a_failed_builder_on_request(bake_kit):
    aws, client = bake_kit
    aws.outcomes["setup"] = {"status": "Failed", "fail_step": "s40-isaaclab", "rc": 1}
    result = bake(bake_kit, "--execute", "--yes", "--keep-builder-on-failure")
    assert result.exit_code == cmd_image.EXIT_EDH
    assert ("DELETE", P.P_DELETE) not in client.writes()
    assert "kept for debugging" in result.output and "pai edh desktop delete paibake" in result.output


@pytest.mark.parametrize("boot,code,text", [
    ([("pending", False, None), ("error", False, None)], cmd_image.EXIT_EDH, "in state error"),
    ([("pending", False, None)], cmd_image.EXIT_TIMEOUT, "did not finish on the builder"),
    ([("pending", False, None), ("stopped", False, None)], cmd_image.EXIT_EDH, "went back to stopped"),
])
def test_a_failed_edh_bootstrap_cleans_up_and_sends_nothing(bake_kit, boot, code, text):
    aws, client = bake_kit
    client.boot = boot
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == code and text in result.output
    assert aws.ops("send_command") == [] and aws.ops("create_image") == []
    assert ("DELETE", P.P_DELETE) in client.writes()


def test_a_builder_with_foreign_tags_gets_no_command(bake_kit):
    aws, client = bake_kit
    client.owner_tag = "asmith"
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == cmd_image.EXIT_EDH and "does not look like your new builder" in result.output
    assert "edh:JobOwner is 'asmith'" in result.output
    assert aws.ops("send_command") == [] and ("DELETE", P.P_DELETE) in client.writes()


def test_the_image_permission_is_checked_before_the_long_work(bake_kit):
    aws, client = bake_kit
    aws.errors["create_image"] = client_error("UnauthorizedOperation", "You are not authorized to perform this operation.")
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == cmd_image.EXIT_AUTH and "may not create an image" in result.output
    assert "desktop-image" in result.output and aws.ops("send_command") == []
    assert ("DELETE", P.P_DELETE) in client.writes()


def test_a_denied_send_maps_to_auth_with_the_policy_hint(bake_kit):
    aws, client = bake_kit
    aws.errors["send_command"] = client_error("AccessDeniedException", "not authorized to perform ssm:SendCommand")
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == cmd_image.EXIT_AUTH
    assert f"may not run {PREFIX}-image-prepare" in result.output and "image-bake project" in result.output
    assert ("DELETE", P.P_DELETE) in client.writes()


def test_an_interrupt_deletes_the_builder(bake_kit):
    aws, client = bake_kit
    aws.interrupt_after = "setup"
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == cmd_image.EXIT_ABORTED and "interrupted" in result.output
    assert ("DELETE", P.P_DELETE) in client.writes() and [k.get("DryRun") for k in aws.ops("create_image")] == [True]


def test_an_image_that_is_still_in_creation_keeps_the_stopped_builder(bake_kit):
    aws, client = bake_kit
    aws.waiter_errors["image_available"] = WaiterError(name="ImageAvailable", reason="Max attempts exceeded",
                                                       last_response={})
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == cmd_image.EXIT_TIMEOUT
    assert f"AMI {NEW_AMI} may still be in creation" in result.output
    assert ("DELETE", P.P_DELETE) not in client.writes() and client.desktops[U_BUILDER]["session_state"] == "stopped"


def test_no_capacity_for_the_builder_is_reported_and_nothing_is_left(bake_kit):
    aws, client = bake_kit
    client.fail[("POST", P.P_CREATE)] = EdhCapacityError(500, "InsufficientInstanceCapacity: no g6e.4xlarge capacity")
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == cmd_image.EXIT_EDH and "another single-GPU --instance-type" in result.output
    assert client.writes() == [("POST", P.P_CREATE)] and aws.mutations() == []


def test_a_builder_that_edh_cannot_delete_is_reported(bake_kit):
    aws, client = bake_kit
    client.fail[("DELETE", P.P_DELETE)] = EdhCapacityError(500, "temporary failure")
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == 0
    assert "could not delete the builder" in result.output and "NOT deleted" in result.output


def test_no_manifest_line_leaves_the_driver_tags_empty_with_a_warning(bake_kit):
    aws, _ = bake_kit
    aws.outputs = {}
    result = bake(bake_kit, "--execute", "--yes")
    assert result.exit_code == 0 and "printed no PAI-IMAGE-MANIFEST line" in result.output
    tags = {t["Key"]: t["Value"] for t in aws.ops("create_image")[1]["TagSpecifications"][0]["Tags"]}
    assert "pai:driver" not in tags and "pai:kernel" not in tags and tags["pai:isaac-sim"] == "6.2.0.0"


# ----------------------------------------------------------------------------------------------- bake: helpers

def test_bake_window_holds_today_and_crosses_midnight():
    cfg = settings()
    days, until = cmd_image.bake_window(cfg, 120, now=datetime(2026, 12, 18, 10, 30, tzinfo=timezone.utc))
    assert days["friday"] == {"start": 0, "stop": 750} and until == "Fri 12:30 UTC"
    assert all(days[d] == {"start": 0, "stop": 0} for d in days if d != "friday")
    days, until = cmd_image.bake_window(cfg, 300, now=datetime(2026, 12, 20, 22, 0, tzinfo=timezone.utc))
    assert days["sunday"] == {"start": 0, "stop": 1440} and days["monday"] == {"start": 0, "stop": 180}
    assert until == "Mon 03:00 UTC"


def test_remote_text_loses_escape_sequences_and_controls():
    text = "ok\x1b[31m red\x1b[0m \x1b]0;title\x07done\r\nbell\x07 \x9b2Jx\x00y"
    assert cmd_image.clean_remote(text) == "ok red done\nbell 2Jxy"


def test_facts_come_from_the_manifest_then_from_the_pins():
    found = cmd_image.marked_json(["x\nPAI-IMAGE-MANIFEST " + json.dumps(MANIFEST), "PAI-IMAGE-BUILDER {bad json"])
    facts = cmd_image.image_facts(found["manifest"], found["builder"], {"ISAAC_SIM_VERSION": "9.9.9"})
    assert facts["isaac_sim"] == "6.2.0.0" and facts["driver"] == "595.58.03" and facts["driver_min"] == "580"
    pins = {"ISAAC_SIM_VERSION": "6.2.0.0", "ISAAC_LAB_VERSION": "v3.0.0", "DRIVER_MIN_MAJOR": "580"}
    facts = cmd_image.image_facts({"nvidia": {"driver_version": "595.58.03; rm -rf /"}}, {}, pins)
    assert facts == {"isaac_sim": "6.2.0.0", "isaac_lab": "v3.0.0", "driver_min": "580"}


def test_document_parameters_follow_the_documents_own_rules(bake_kit):
    doc = {"key": "setup", "name": f"{PREFIX}-setup", "parameters": document_content("setup")["parameters"]}

    class Inv:
        warnings = []

        def warn(self, message):
            self.warnings.append(message)

    inv = Inv()
    assert cmd_image.document_parameters(inv, doc, {"RunId": "bake-1-a", "Mode": "install", "Extra": "x"}) == \
        {"RunId": ["bake-1-a"], "Mode": ["install"]}
    assert inv.warnings and "Extra" in inv.warnings[0]
    for wanted in ({"Mode": "bake2"}, {"RunId": "BAD ID"}, {"Stages": "all;reboot"}):
        with pytest.raises(cmd_image.Exit) as caught:
            cmd_image.document_parameters(inv, doc, wanted)
        assert caught.value.code == cmd_image.EXIT_USAGE


def test_invalid_document_names_in_the_settings_are_refused():
    for bad in ("AWS-RunShellScript", "amazon-thing", "a b c", "x" * 200):
        with pytest.raises(cmd_image.Exit):
            cmd_image.document_name({"documents": {"setup": {"name": bad}}}, "setup")


# ----------------------------------------------------------------------------------------------- the old flow is gone

def test_cmd_image_has_no_pai_owned_builder_and_no_shell_document():
    source = (REPO / "pai" / "edh" / "cmd_image.py").read_text()
    for forbidden in ("AWS-RunShellScript", "run_instances", "terminate_instances", "create_security_group",
                      "authorize_security_group", "create_role", "create_instance_profile", "0.0.0.0", "StartSession",
                      "ModifyImageAttribute(", "modify_image_attribute(", "PassRole"):
        assert forbidden not in source, forbidden
    assert not hasattr(cmd_image, "parked_bake_cmd") and not hasattr(cmd_image, "bake_flow")


# ----------------------------------------------------------------------------------------------- catalog helpers

def test_catalog_roll_keeps_n_and_n_minus_1():
    first, dropped = cmd_image.roll_catalog(None, "pai-isaacsim6", {"ami_id": "ami-1000000000000000a"})
    assert first["current"]["ami_id"] == "ami-1000000000000000a" and first["previous"] is None and dropped == []
    second, dropped = cmd_image.roll_catalog(first, "pai-isaacsim6", {"ami_id": "ami-1000000000000000b"},
                                             live_ami="ami-1000000000000000a")
    assert (second["current"]["ami_id"], second["previous"]["ami_id"]) == ("ami-1000000000000000b", "ami-1000000000000000a")
    third, dropped = cmd_image.roll_catalog(second, "pai-isaacsim6", {"ami_id": "ami-1000000000000000c"},
                                            live_ami="ami-1000000000000000b")
    assert [d["ami_id"] for d in dropped] == ["ami-1000000000000000a"]
    back, dropped = cmd_image.roll_catalog(third, "pai-isaacsim6", third["previous"], live_ami="ami-1000000000000000c")
    assert (back["current"]["ami_id"], back["previous"]["ami_id"]) == ("ami-1000000000000000b", "ami-1000000000000000c")
    assert dropped == []
    same, dropped = cmd_image.roll_catalog(back, "pai-isaacsim6", {"ami_id": "ami-1000000000000000b", "driver": "595.1"},
                                           live_ami="ami-1000000000000000b")
    assert same["previous"]["ami_id"] == "ami-1000000000000000c" and same["current"]["driver"] == "595.1"
    assert same["current"]["since"] == back["current"]["since"]


def test_catalog_slots_name_the_stacks():
    catalogs = {"pai-isaacsim6": {"current": {"ami_id": "ami-1000000000000000a"}, "previous": {"ami_id": "ami-1000000000000000b"}},
                "pai-isaacsim6-lite": {"status": "retired", "current": {"ami_id": "ami-1000000000000000b"}}}
    assert cmd_image.catalog_slots(catalogs, "ami-1000000000000000b") == ["pai-isaacsim6:N-1", "pai-isaacsim6-lite:N (retired)"]


def test_catalog_parameter_names_are_validated():
    assert cmd_image.catalog_parameter("pai-isaacsim6") == CATALOG_N
    for bad in ("Ubuntu 24.04", "../x", "", "a/b"):
        with pytest.raises(cmd_image.Exit):
            cmd_image.catalog_parameter(bad)


# ----------------------------------------------------------------------------------------------- list and show

def i5_session():
    s = fakes.FakeSession()
    s.images[fakes.BASE_AMI] = fakes.ubuntu_image()
    return s


def _catalog(aws, current, previous):
    doc = cmd_image.new_catalog("pai-isaacsim6")
    doc["current"], doc["previous"] = {"ami_id": current}, {"ami_id": previous}
    aws.parameters[CATALOG_N] = {"Value": json.dumps(doc), "Tags": []}


def test_list_shows_versions_and_catalog_slots():
    aws = i5_session()
    for ami, created in (("ami-1000000000000000a", "2026-12-17"), ("ami-1000000000000000b", "2026-11-17"),
                         ("ami-1000000000000000c", "2026-10-17")):
        aws.images[ami] = fakes.pai_image(ami, created=created + "T10:00:00.000Z")
    _catalog(aws, "ami-1000000000000000a", "ami-1000000000000000b")
    result = invoke(["list", "--json"], aws)
    assert result.exit_code == 0, result.output
    images = json.loads(result.stdout)["data"]["images"]
    assert [i["ami_id"] for i in images] == ["ami-1000000000000000a", "ami-1000000000000000b", "ami-1000000000000000c"]
    assert [i["catalog"] for i in images] == [["pai-isaacsim6:N"], ["pai-isaacsim6:N-1"], []]
    assert fakes.BASE_AMI not in result.stdout                      # only PAI images (tag pai:stack)
    text = invoke(["list"], aws).output
    assert "pai-isaacsim6:N-1" in text and "595.58.03" in text
    assert aws.mutations() == []


def test_list_warns_about_a_public_image():
    aws = i5_session()
    aws.images["ami-1000000000000000a"] = fakes.pai_image("ami-1000000000000000a", public=True)
    assert "is public" in invoke(["list"], aws).output


def test_list_builders_finds_bake_desktops_of_the_project(bake_kit):
    aws, _ = bake_kit
    aws.launch(BUILDER_IID, {"edh:ClusterId": CLUSTER, "edh:NodeType": "dcv_node", "edh:JobOwner": USER,
                             "edh:JobProject": PROJECT, "edh:JobName": "paibake2612181030ab12"})
    aws.launch(OTHER_IID, {"edh:ClusterId": CLUSTER, "edh:NodeType": "dcv_node", "edh:JobOwner": USER,
                           "edh:JobProject": "pai", "edh:JobName": "isaac01"})
    result = invoke(["list", "--builders", "--json"], aws)
    rows = json.loads(result.stdout)["data"]["builders"]
    assert [r["instance_id"] for r in rows] == [BUILDER_IID] and rows[0]["desktop"] == "paibake2612181030ab12"
    filters = {f["Name"]: f["Values"] for f in aws.ops("describe_instances")[0]["Filters"]}
    assert filters["tag:edh:JobProject"] == [PROJECT] and filters["tag:edh:JobName"] == ["paibake*"]
    assert filters["tag:edh:ClusterId"] == [CLUSTER]
    assert "pai edh desktop delete <desktop>" in invoke(["list", "--builders"], aws).output


def test_list_refuses_to_guess_a_region(monkeypatch):
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent/aws-config")
    obj = {"settings": settings(region=None)}
    result = CliRunner().invoke(edh, ["image", "list"], obj=obj, catch_exceptions=False)
    assert result.exit_code == cmd_image.EXIT_USAGE and "never guesses" in result.output


def test_show_one_image_with_its_manifest_from_the_desktop_log_group(bake_kit):
    aws, _ = bake_kit
    aws.images["ami-1000000000000000a"] = fakes.pai_image(
        "ami-1000000000000000a", tags={"pai:stack": "pai-isaacsim6", "pai:bake-command-id": "00000003-aaaa-4bbb-8ccc-dddddddddddd",
                                       "pai:protected": "true", "pai:builder": "edh-desktop"})
    aws.log_events.append({"stream": f"00000003-aaaa-4bbb-8ccc-dddddddddddd/{BUILDER_IID}/s10-generalize/stdout",
                           "message": "PAI-IMAGE-MANIFEST " + json.dumps(MANIFEST)})
    result = invoke(["show", "ami-1000000000000000a", "--manifest", "--json"], aws)
    assert result.exit_code == 0, result.output
    view = json.loads(result.stdout)["data"]
    assert view["manifest"]["nvidia"]["driver_version"] == "595.58.03" and view["builder"] == "edh-desktop"
    groups = [k["logGroupName"] for k in aws.ops("filter_log_events")]
    assert groups == [LOG_GROUP]


def test_show_reads_manifests_of_earlier_bakes_too():
    aws = i5_session()
    aws.images["ami-1000000000000000a"] = fakes.pai_image("ami-1000000000000000a")
    _catalog(aws, "ami-1000000000000000a", "ami-1000000000000000b")
    aws.log_events.append({"stream": "cmd-000a/i-1aaaaaaaaaaaaaaa1/aws-runShellScript/stderr",
                           "message": 'PAI-MANIFEST {"schema":"pai.image-manifest/v1","recipe_version":"2026.12.1"}'})
    result = invoke(["show", "ami-1000000000000000a", "--manifest", "--json"], aws)
    assert result.exit_code == 0, result.output
    view = json.loads(result.stdout)["data"]
    assert view["catalog"] == ["pai-isaacsim6:N"] and view["snapshots"][0]["encrypted"] is True
    assert view["manifest"]["recipe_version"] == "2026.12.1" and view["tags"]["pai:protected"] == "true"


def test_show_unknown_and_invalid_images():
    assert invoke(["show", "ami-1000000000000000f"], i5_session()).exit_code == cmd_image.EXIT_NOT_FOUND
    assert invoke(["show", "not-an-ami"], i5_session()).exit_code == cmd_image.EXIT_USAGE


# ----------------------------------------------------------------------------------------------- the recipe folder

def test_the_recipe_is_complete_and_names_no_software_pins():
    directory, versions = cmd_image.load_recipe("pai-isaacsim6")
    assert directory == RECIPE_DIR
    assert (versions["UBUNTU_RELEASE"], versions["BASE_OS"], versions["BASE_ARCH"]) == ("24.04", "ubuntu2404", "x86_64")
    assert re.fullmatch(r"\d{4}\.\d{1,2}\.\d{1,3}", versions["RECIPE_VERSION"])
    assert versions["BUILDER_INSTANCE_TYPE"] == "g6e.4xlarge" and 100 <= int(versions["BUILDER_DISK_GB"]) <= 200
    assert versions["SETUP_STAGES"] == "all" and versions["ADDONS"] == ""
    # The software pins belong to the setup stages; the image never pins a driver or a kernel.
    assert not {k for k in versions if k.startswith(("ISAAC", "UV_", "NVIDIA", "KERNEL", "DRIVER"))}


def test_the_recipe_folder_holds_no_installer_and_no_driver(tmp_path):
    files = sorted(p.relative_to(RECIPE_DIR).as_posix() for p in RECIPE_DIR.rglob("*") if p.is_file())
    assert files == ["README.md", "versions.env"]  # the X boot unit lives with image-prepare (edh-on-aws/desktop/image)
    text = "\n".join((RECIPE_DIR / f).read_text() for f in files if f != "README.md")
    for forbidden in ("NVIDIA-Linux", "ubuntu-drivers", "nvidia-driver-", "--dkms", "apt-get", "apt install",
                      "linux-image", "linux-aws", "ec2-linux-nvidia-drivers", "AWS-RunShellScript", "curl ", "wget "):
        assert forbidden not in text, forbidden


@pytest.mark.parametrize("bad,text", [("BASE_OS=ubuntu2204", "Ubuntu 24.04 x86_64"), ("RECIPE_VERSION=latest", "RECIPE_VERSION"),
                                      ("ADDONS=Tools", "ADDONS"), ("BUILDER_DISK_GB=20", "BUILDER_DISK_GB")])
def test_a_broken_recipe_is_refused(tmp_path, monkeypatch, bad, text):
    folder = tmp_path / "edh-on-aws" / "images" / "broken"
    folder.mkdir(parents=True)
    lines = (RECIPE_DIR / "versions.env").read_text().splitlines()
    key = bad.split("=", 1)[0]
    folder.joinpath("versions.env").write_text("\n".join(bad if line.startswith(key + "=") else line for line in lines))
    monkeypatch.setattr(cmd_image, "images_dir", lambda: tmp_path / "edh-on-aws" / "images")
    with pytest.raises(cmd_image.Exit) as caught:
        cmd_image.load_recipe("broken")
    assert caught.value.code == cmd_image.EXIT_USAGE and text in caught.value.message


def _xconfig(tmp_path, gpus, existing=None):
    """Run the boot unit with stand-ins for nvidia-smi and nvidia-xconfig and a private /etc/X11."""
    stubs, x11 = tmp_path / "bin", tmp_path / "X11"
    stubs.mkdir(parents=True)
    x11.mkdir(parents=True)
    (stubs / "nvidia-smi").write_text("#!/bin/sh\nprintf '%s\\n' " + " ".join(f"'{g}'" for g in gpus) + "\n")
    (stubs / "nvidia-xconfig").write_text(
        f"#!/bin/sh\necho xconfig \"$@\" >> '{tmp_path}/calls'\n"
        f"printf 'Section \"Device\"\\n    BusID          \"PCI:0:30:0\"\\nEndSection\\n' > '{x11}/xorg.conf'\n")
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    if existing is not None:
        (x11 / "xorg.conf").write_text(existing)
    script = (BOOT_UNIT_DIR / "pai-xconfig-busid").read_text()
    script = script.replace("/etc/X11/", f"{x11}/").replace("export PATH=", f"export PATH={stubs}:")
    copy_path = tmp_path / "pai-xconfig-busid"
    copy_path.write_text(script)
    result = subprocess.run(["bash", str(copy_path)], capture_output=True, text=True, timeout=30)
    calls = (tmp_path / "calls").read_text() if (tmp_path / "calls").exists() else ""
    return result, calls


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_the_x_boot_unit_writes_a_configuration_only_when_the_gpus_moved(tmp_path):
    result, calls = _xconfig(tmp_path / "a", ["00000000:00:1E.0"], existing='    BusID  "PCI:0:30:0"\n')
    assert result.returncode == 0 and calls == ""                        # same GPU: nothing to do
    result, calls = _xconfig(tmp_path / "b", ["00000000:00:1F.0"], existing='    BusID  "PCI:0:30:0"\n')
    assert result.returncode == 0 and "--preserve-busid --enable-all-gpus" in calls and "PCI:0:31:0" in result.stdout
    result, calls = _xconfig(tmp_path / "c", ["00000000:00:1E.0"])
    assert result.returncode == 0 and "xconfig" in calls                   # no configuration yet
    result, calls = _xconfig(tmp_path / "d", ["garbage; reboot"])
    assert result.returncode == 0 and calls == ""                          # unreadable answers change nothing


def test_the_boot_unit_files_parse_and_fail_fast():
    script = BOOT_UNIT_DIR / "pai-xconfig-busid"
    text = script.read_text()
    assert text.startswith("#!/usr/bin/env bash\n") and "set -euo pipefail" in text
    assert "nvidia-xconfig --preserve-busid --enable-all-gpus" in text
    unit = (BOOT_UNIT_DIR / "pai-xconfig-busid.service").read_text()
    assert "Before=display-manager.service dcvserver.service" in unit and "TimeoutStartSec=" in unit
    if shutil.which("bash"):
        subprocess.run(["bash", "-n", str(script)], check=True)
    if shutil.which("shellcheck"):
        subprocess.run(["shellcheck", "-S", "warning", str(script)], check=True)
