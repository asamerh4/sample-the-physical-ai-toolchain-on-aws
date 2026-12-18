"""Test support for the desktop and sharing tests: a fake EDH client and fixture loaders.

``live_*.json`` files in this directory are EDH 26.11.0 answers recorded with read-only GET calls and
sanitized (placeholders only); the other files are written by hand from the EDH 26.11.0 handlers.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from pai.commands import edh as edh_cmd
from pai.edh import cmd_desktop, cmd_share
from pai.edh.client import error_from_response
from pai.edh.config import EdhSettings

HERE = Path(__file__).parent
LIST = "/api/dcv/virtual_desktops/list"
STATE = "/api/dcv/virtual_desktops/session_state"
SPECS = "/api/dcv/virtual_desktops/instance_type_specs"
PERMISSIONS = "/api/user/resources_permissions"

U1 = "00000000-0000-4000-8000-0000000000d1"   # isaac01, running, workday, shared with asmith
U2 = "00000000-0000-4000-8000-0000000000d2"   # review01, stopped, on-demand
U3 = "00000000-0000-4000-8000-0000000000d3"   # pinned01, stopped, g6e.4xlarge (reserved)
U_NEW = "00000000-0000-4000-8000-0000000000d4"
U_FOREIGN = "00000000-0000-4000-8000-0000000000ee"  # not in jdoe's list: another user's desktop
BROKER = "00000000-0000-4000-8000-0000000000b1"     # isaac01's DCV broker session
WRITES = ("POST", "PUT", "DELETE")

cmd_desktop.register(edh_cmd.edh_group)
cmd_share.register(edh_cmd.edh_group)


def load(name):
    return json.loads((HERE / name).read_text(encoding="utf-8"))


def answer(name):
    """EDH's message for a 2xx fixture, else the exception the shared client raises for that answer."""
    response = load(name)["response"]
    body = response["body"]
    if 200 <= response["status"] < 300:
        return body["message"] if isinstance(body, dict) and "success" in body else body
    return error_from_response(response["status"], body, response["content_type"] == "application/json")


class FakeEdh:
    """Stands in for EdhClient: replays answers per (method, path) and records every request.

    With several answers for a route they are used in order and the last one repeats. An answer can be a
    value, an exception (raised) or a callable that receives the request (params, json, form).
    """

    def __init__(self):
        self.routes = {}
        self.calls = []

    def on(self, method, path, *answers):
        self.routes[(method, path)] = list(answers)
        return self

    def _reply(self, method, path, **request):
        self.calls.append(dict(method=method, path=path, **request))
        answers = self.routes.get((method, path))
        if not answers:
            raise AssertionError(f"unexpected EDH call: {method} {path}")
        reply = answers.pop(0) if len(answers) > 1 else answers[0]
        if callable(reply):
            reply = reply(**request)
        if isinstance(reply, BaseException):
            raise reply
        return copy.deepcopy(reply)

    def request(self, method, path, params=None, json=None, form=None):
        return self._reply(method, path, params=params, json=json, form=form)

    def request_text(self, method, path, params=None):
        return self._reply(method, path, params=params, json=None, form=None)

    def sent(self, method, path=None):
        return [c for c in self.calls if c["method"] == method and (path is None or c["path"] == path)]

    def writes(self):
        return [c for c in self.calls if c["method"] in WRITES]


def desktops():
    return answer("desktops_list.json")


def listing(*, extra=None, **changes):
    """The fixture desktop list with field changes per desktop (u1, u2, u3) and an optional extra desktop."""
    items = desktops()
    for key, fields in changes.items():
        items[{"u1": U1, "u2": U2, "u3": U3}[key]].update(fields)
    if extra:
        items[extra["session_uuid"]] = extra
    return items


def new_desktop(name="isaac02", itype="g6e.4xlarge"):
    raw = copy.deepcopy(desktops()[U2])
    raw.update(session_uuid=U_NEW, session_name=name, session_state="pending", instance_type=itype,
               schedule=desktops()[U1]["schedule"], broker_session_id="", active_grants_count=0)
    return raw


def states(mapping):
    """A session_state answer from {uuid: state}; unknown uuids are missing, as in EDH."""
    def reply(params=None, **_):
        uuid = params["session_uuid"]
        return {uuid: {"state": mapping[uuid], "ssm_ping": "Online"}} if uuid in mapping else {}
    return reply


def base_edh(state_map=None):
    fake = FakeEdh()
    fake.on("GET", LIST, desktops())
    fake.on("GET", STATE, states(state_map or {U1: "running", U2: "stopped", U3: "stopped"}))
    fake.on("GET", SPECS, answer("instance_type_specs.json"))
    fake.on("GET", PERMISSIONS, answer("stacks_pai.json"))
    return fake


def make_settings(**changes):
    values = dict(cluster_id="edh-test1", endpoint="https://edh.example.com", user="jdoe",
                  instance_type="g6e.4xlarge", fallback_instance_types=("g6e.8xlarge",), software_stack_id=21,
                  project="pai")
    values.update(changes)
    return EdhSettings(**values)


def run(fake, *args, settings=None, input=None, catch_exceptions=False):
    obj = {"settings": settings or make_settings(), "client": fake}
    return CliRunner().invoke(edh_cmd.edh_group, list(args), obj=obj, input=input,
                              catch_exceptions=catch_exceptions)


def doc(result):
    return json.loads(result.stdout)


def assert_absent(result, secrets):
    text = result.stdout + result.stderr
    for secret in secrets:
        assert secret not in text, f"{secret!r} leaked into the output"


def record_reserved(uuid=U3, name="pinned01"):
    cmd_desktop.DesktopRecords(make_settings()).put(uuid, {
        "availability": "reserved", "name": name, "capacity_reservation_id": "cr-example",
        "subnet_id": "subnet-example2", "instance_type": "g6e.4xlarge", "ends_at": "2099-01-01T00:00:00Z"})


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """No real state, cache, environment overrides, terminal or waiting."""
    for name in ("PAI_EDH_OUTPUT", "PAI_EDH_DCV_HOST", "PAI_EDH_DCV_VIEWER", "PAI_EDH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PAI_EDH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    clock = Clock()
    monkeypatch.setattr(cmd_desktop, "_sleep", clock.sleep)
    monkeypatch.setattr(cmd_desktop, "_now", clock.now)
    monkeypatch.setattr(cmd_desktop, "_interactive", lambda: False)
    return clock
