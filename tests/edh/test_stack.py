"""Tests for `pai edh admin stack create|register|rollover|retire|status|scope` (offline, stubs only).

The EDH stub follows the EDH 26.11.0 handlers of /api/dcv/virtual_desktops/software_stacks and /profiles:
admin-only (401 "Not authorized" otherwise), answers keyed by id, "No AMI found" as HTTP 500 when no stack is
active, required form fields, and a PUT that resets every optional field it is not sent. For `create` it is
seeded like a fresh cluster (EDH's default profile and default stacks, in the recorded shape) and derives each
stored profile's per-architecture instance list from its own view of the Region, as EDH does.
"""

from __future__ import annotations

import copy
import fnmatch
import importlib.util
import json
import pathlib

import click
import pytest
from botocore.exceptions import NoCredentialsError
from click.testing import CliRunner

from pai.edh import cmd_image, cmd_stack
from pai.edh.client import EdhAuthError, EdhServerError, EdhValidationError
from pai.edh.config import EdhSettings

HERE = pathlib.Path(__file__).parent
FIXTURES = HERE / "fixtures" / "i5"
_spec = importlib.util.spec_from_file_location("i5_aws_fakes", FIXTURES / "aws_fakes.py")
fakes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fakes)

STACKS = cmd_stack.STACKS_PATH
PROFILES = cmd_stack.PROFILES_PATH
SUDO = cmd_stack.SUDO_PATH
CATALOG = "/physical-ai/edh/images/pai-isaacsim6"
AMI_OLD = "ami-1aaaaaaaaaaaaaa10"
AMI_NEW = "ami-1aaaaaaaaaaaaaa20"
AMI_OLDER = "ami-1aaaaaaaaaaaaaa05"
SUBNETS = ["subnet-1aaaaaaaaaaaaaa01", "subnet-1aaaaaaaaaaaaaa02", "subnet-1aaaaaaaaaaaaaa03"]
FAKE_TOKEN = "edh_" + "Ab1!" * 12

WRITES = {"POST", "PUT", "DELETE"}


def settings(**overrides):
    values = dict(cluster_id="edh-example", endpoint="https://edh.example.com", user="operator1",
                  region="us-east-2", instance_type="g6e.4xlarge", fallback_instance_types=("g6e.8xlarge",),
                  reserved={"capacity_reservation_id": "cr-example", "subnet_id": SUBNETS[1],
                            "instance_type": "g6e.4xlarge", "ends_at": "2027-06-30T00:00:00Z"},
                  project="pai")
    values.update(overrides)
    return EdhSettings(**values)


class FakeEdh:
    """EDH admin catalog endpoints, in memory."""

    def __init__(self, admin=True, sudo=None):
        self.admin = admin
        self.sudo = sudo            # None: path outside the token scope (401); True: admin; False: 403
        self.user = "operator1"
        self.token = FAKE_TOKEN     # never read by the code under test
        self.calls = []
        self.fail = {}
        self.private_subnets = list(SUBNETS)
        self.profiles = {1: {"id": 1, "profile_name": "default", "pattern_allowed_instance_types": "m7i.*,g6e.*",
                             "allowed_subnet_ids": ",".join(SUBNETS), "max_root_size": 1000, "is_active": True,
                             "description": "Default Virtual Desktop profile, cannot be deleted",
                             "allowed_instance_types": "{}"}}
        self.stacks = {}
        self._next = 40

    # helpers for tests
    def add_profile(self, name, types, max_root=1000):
        self._next += 1
        self.profiles[self._next] = {"id": self._next, "profile_name": name, "pattern_allowed_instance_types": types,
                                     "allowed_subnet_ids": ",".join(SUBNETS), "max_root_size": max_root,
                                     "description": f"{name} profile", "is_active": True, "allowed_instance_types": "{}"}
        return self._next

    def add_stack(self, name, ami, profile_id, **extra):
        self._next += 1
        item = {"id": self._next, "stack_name": name, "ami_id": ami, "ami_base_os": "ubuntu2404", "ami_arch": "x86_64",
                "ami_root_disk_size": 512, "virtual_desktop_profile_id": profile_id, "launch_tenancy": "default",
                "launch_host": "false", "description": "PAI pai-isaacsim6 image: old", "share_scope": "project",
                "hardware_profile_id": None, "volume_acceleration": None, "project_ids": [7],
                "allowed_projects": ["pai"], "is_active": True, "thumbnail": "data:image/png;base64,AAAA"}
        item.update(extra)
        self.stacks[self._next] = item
        return self._next

    def writes(self):
        return [(m, p) for m, p, _, _ in self.calls if m in WRITES]

    def forms(self, method, path):
        return [f for m, p, _, f in self.calls if m == method and p == path]

    # the client interface used by cmd_stack
    def request(self, method, path, params=None, json=None, form=None):
        self.calls.append((method, path, dict(params or {}), dict(form or {})))
        if (method, path) in self.fail:
            raise self.fail[(method, path)]
        if path == SUDO:
            if self.sudo is None:
                raise EdhAuthError(401, "Not authorized")
            if self.sudo is False:
                raise EdhAuthError(403, f"{params['user']} does not have SUDO permissions")
            return f"{params['user']} has SUDO permissions"
        if not self.admin:
            raise EdhAuthError(401, "Not authorized")
        handler = getattr(self, f"_{method.lower()}_{path.rsplit('/', 1)[-1]}")
        return handler(form or {})

    def _get_profiles(self, _):
        active = {k: v for k, v in self.profiles.items() if v["is_active"]}
        if not active:
            return "No Virtual Desktop Profiles found"
        return {str(k): {**v, "software_stack_ids": [s for s, i in self.stacks.items()
                                                     if i["virtual_desktop_profile_id"] == k and i["is_active"]]}
                for k, v in active.items()}

    def _post_profiles(self, form):
        for key in ("profile_name", "pattern_allowed_instance_types", "allowed_subnet_ids", "max_root_size", "description"):
            if form.get(key) is None:
                raise EdhValidationError(500, f"{key} parameter is missing")
        for subnet in form["allowed_subnet_ids"].split(","):
            if subnet not in self.private_subnets:
                raise EdhValidationError(500, f"Subnet {subnet} is not a valid private subnet")
        if any(p["profile_name"] == form["profile_name"] and p["is_active"] for p in self.profiles.values()):
            raise EdhValidationError(500, "Profile name already exists")
        self.add_profile(form["profile_name"], form["pattern_allowed_instance_types"], int(form["max_root_size"]))
        self.profiles[self._next]["description"] = form["description"]
        return f"{form['profile_name']} registered successfully in SOCA"

    def _put_profiles(self, form):
        for key in ("profile_id", "pattern_allowed_instance_types", "allowed_subnet_ids", "max_root_size", "description"):
            if form.get(key) is None:
                raise EdhValidationError(500, f"{key} parameter is missing")
        profile = self.profiles[int(form["profile_id"])]
        profile.update(pattern_allowed_instance_types=form["pattern_allowed_instance_types"],
                       allowed_subnet_ids=form["allowed_subnet_ids"], max_root_size=int(form["max_root_size"]),
                       description=form["description"])
        return "Profile updated successfully"

    def _delete_profiles(self, form):
        profile_id = int(form["profile_id"])
        if profile_id == 1:
            raise EdhValidationError(500, "Profile default is a default profile and cannot be deleted")
        if any(s["virtual_desktop_profile_id"] == profile_id and s["is_active"] for s in self.stacks.values()):
            raise EdhValidationError(500, "Profile is used by software stacks. Update them first.")
        self.profiles[profile_id]["is_active"] = False
        return "VDI Profile removed from SOCA"

    def _get_software_stacks(self, _):
        active = {k: v for k, v in self.stacks.items() if v["is_active"]}
        if not active:
            raise EdhServerError(500, "No AMI found")
        return {str(k): {**v, "profile": self.profiles.get(v["virtual_desktop_profile_id"], {})} for k, v in active.items()}

    def _post_software_stacks(self, form):
        for key in ("ami_id", "stack_name", "base_os", "root_size", "virtual_desktop_profile_id"):
            if form.get(key) is None:
                raise EdhValidationError(500, f"{key} parameter is missing")
        if any(s["stack_name"] == form["stack_name"] and s["is_active"] for s in self.stacks.values()):
            raise EdhValidationError(500, "AMI label already exists")
        self.add_stack(form["stack_name"], form["ami_id"], int(form["virtual_desktop_profile_id"]),
                       ami_base_os=form["base_os"], ami_root_disk_size=int(form["root_size"]),
                       share_scope=form.get("share_scope") or "cluster", description=form.get("description") or "",
                       launch_tenancy=form.get("launch_tenancy") or "default", project_ids=[], allowed_projects=[])
        return f"{form['ami_id']} registered successfully in SOCA as {form['stack_name']} "

    def _put_software_stacks(self, form):
        for key in ("ami_id", "base_os", "root_size", "virtual_desktop_profile_id", "software_stack_id"):
            if form.get(key) is None:
                raise EdhValidationError(500, f"{key} parameter is missing")
        stack = self.stacks[int(form["software_stack_id"])]
        # EDH resets every optional field that is not sent.
        stack.update(ami_id=form["ami_id"], ami_base_os=form["base_os"], ami_root_disk_size=int(form["root_size"]),
                     virtual_desktop_profile_id=int(form["virtual_desktop_profile_id"]),
                     launch_tenancy=form.get("launch_tenancy") or "default", description=form.get("description") or "",
                     hardware_profile_id=int(form["hardware_profile_id"]) if form.get("hardware_profile_id") else None,
                     volume_acceleration=form.get("volume_acceleration") or None)
        return f"{form['ami_id']} updated successfully in SOCA "

    def _delete_software_stacks(self, form):
        stack = self.stacks.get(int(form["software_stack_id"]))
        if not stack or not stack["is_active"]:
            raise EdhValidationError(500, "Software Stack not found or already deactivated")
        stack["is_active"] = False
        return "Software Stack removed from SOCA"


@click.group()
@click.pass_context
def edh(ctx):
    ctx.ensure_object(dict)


cmd_stack.register(edh)


def aws_with_images(*images):
    """AWS for `register`, `rollover`, `retire` and `status`: the images, EDH's private subnets and the cluster's
    allow and deny lists (EDH 26.11.0's defaults: g6e and g7 allowed, *.48xlarge denied)."""
    session = CreateAws()
    for image in images:
        session.images[image["ImageId"]] = image
    session.parameters["/edh/edh-example/configuration/PrivateSubnets"] = {"Value": repr(SUBNETS), "Tags": None}
    session.parameters["/edh/edh-example/configuration/DCVAllowedInstances"] = {
        "Value": "['g7e.*', 'g7.*', 'g6.*', 'g6e.*']", "Tags": None}
    session.parameters["/edh/edh-example/configuration/DCVDeniedInstances"] = {"Value": "['*.48xlarge']", "Tags": None}
    return session


def invoke(args, client, aws, cfg=None):
    obj = {"settings": cfg or settings(), "client": client, "aws_session": aws}
    return CliRunner().invoke(edh, ["admin", "stack", *args], obj=obj, catch_exceptions=False)


def catalog_doc(aws, name=CATALOG):
    return json.loads(aws.parameters[name]["Value"])


def seed_catalog(aws, current, previous=None, stack="pai-isaacsim6", stack_id=None):
    doc = cmd_image.new_catalog(stack, software_stack_id=stack_id)
    doc["current"] = {"ami_id": current, "since": "2026-12-01T00:00:00Z"}
    doc["previous"] = {"ami_id": previous, "since": "2026-11-01T00:00:00Z"} if previous else None
    aws.parameters[f"/physical-ai/edh/images/{stack}"] = {"Value": json.dumps(doc), "Tags": []}


def envelope(result):
    return json.loads(result.stdout)


# ----------------------------------------------------------------------------- admin token required

@pytest.mark.parametrize("command", [
    ["register", "--ami", AMI_NEW, "--execute", "--yes"],
    ["rollover", "--ami", AMI_NEW, "--execute", "--yes"],
    ["retire", "--stack", "pai-isaacsim6", "--execute", "--yes"],
    ["status"],
])
def test_every_command_refuses_a_non_admin_token(command):
    client = FakeEdh(admin=False)
    aws = aws_with_images(fakes.pai_image(AMI_NEW))
    result = invoke(command, client, aws)
    assert result.exit_code == cmd_image.EXIT_AUTH
    assert "refused" in result.output and "admin token" in result.output
    assert client.writes() == []
    assert aws.ops("put_parameter") == []


def test_refuses_when_edh_says_the_user_is_no_admin():
    client = FakeEdh(admin=True, sudo=False)
    aws = aws_with_images(fakes.pai_image(AMI_NEW))
    result = invoke(["register", "--ami", AMI_NEW, "--execute", "--yes"], client, aws)
    assert result.exit_code == cmd_image.EXIT_AUTH
    assert "no admin (sudo) rights" in result.output
    assert client.writes() == [] and aws.ops("put_parameter") == []


def test_admin_token_without_the_sudo_path_in_its_scope_is_accepted():
    client = FakeEdh(admin=True, sudo=None)
    aws = aws_with_images(fakes.pai_image(AMI_NEW))
    result = invoke(["register", "--ami", AMI_NEW], client, aws)
    assert result.exit_code == 0, result.output
    assert ("GET", SUDO) in [(m, p) for m, p, _, _ in client.calls]


def test_refusal_in_json_mode_is_one_envelope_with_exit_3():
    client = FakeEdh(admin=False)
    result = invoke(["status", "--json"], client, aws_with_images())
    assert result.exit_code == 3
    doc = envelope(result)
    assert doc["schema"] == "pai.edh/v1" and doc["ok"] is False
    assert doc["error"]["exit"] == 3 and doc["error"]["code"] == "auth"
    assert FAKE_TOKEN not in result.output


# ----------------------------------------------------------------------------- register

def test_register_dry_run_plans_profile_and_stack_without_writing():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_NEW))
    result = invoke(["register", "--ami", AMI_NEW], client, aws)
    assert result.exit_code == 0, result.output
    assert "dry run" in result.output
    assert "create VDI profile pai-gpu" in result.output and "pai-gpu-g6e" not in result.output
    assert "create software stack pai-isaacsim6" in result.output
    assert client.writes() == []
    assert aws.mutations() == []


def test_register_execute_creates_profile_stack_and_catalog():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_NEW, validated=True))
    result = invoke(["register", "--ami", AMI_NEW, "--execute", "--yes"], client, aws)
    assert result.exit_code == 0, result.output

    profile_form = client.forms("POST", PROFILES)[0]
    # The one PAI GPU profile: the exact single-GPU sizes of g6e and g7, as `create` selects them
    assert profile_form["profile_name"] == "pai-gpu"
    assert profile_form["pattern_allowed_instance_types"] == ",".join(SINGLE_GPU)
    assert profile_form["allowed_subnet_ids"] == ",".join(SUBNETS)      # EDH's PrivateSubnets key
    assert profile_form["max_root_size"] == "1000" and profile_form["description"]

    stack_form = client.forms("POST", STACKS)[0]
    profile_id = next(k for k, v in client.profiles.items() if v["profile_name"] == "pai-gpu")
    assert stack_form == {"stack_name": "pai-isaacsim6", "ami_id": AMI_NEW, "base_os": "ubuntu2404", "root_size": "512",
                          "virtual_desktop_profile_id": str(profile_id), "launch_tenancy": "default",
                          "share_scope": "project", "description": stack_form["description"]}
    assert stack_form["description"].startswith("PAI pai-isaacsim6 image: Isaac Sim 6.2.0.0")

    puts = aws.ops("put_parameter")
    assert len(puts) == 2
    assert json.loads(puts[0]["Value"])["pending"]["action"] == "register"   # written before EDH changes
    doc = catalog_doc(aws)
    stack_id = next(k for k, v in client.stacks.items() if v["stack_name"] == "pai-isaacsim6")
    assert doc["schema"] == "pai.edh.image-catalog/v1" and "pending" not in doc
    assert doc["current"]["ami_id"] == AMI_NEW and doc["previous"] is None
    assert doc["software_stack_id"] == stack_id and doc["share_scope"] == "project"
    assert f"EDH software stack id: {stack_id}" in result.output
    assert "attach the stack to EDH project pai" in result.output
    assert FAKE_TOKEN not in result.output


def test_register_candidate_stack_uses_share_scope_none_and_candidate_profile():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_NEW))
    result = invoke(["register", "--stack", "pai-isaacsim6-candidate", "--ami", AMI_NEW, "--execute", "--yes"],
                    client, aws)
    assert result.exit_code == 0, result.output
    assert client.forms("POST", STACKS)[0]["share_scope"] == "none"
    assert client.forms("POST", PROFILES)[0]["profile_name"] == "pai-gpu-candidate"
    assert "pai:validated=false" not in result.output       # unvalidated is fine for a candidate stack


def test_register_warns_about_unvalidated_image_on_a_user_stack():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_NEW, validated=False))
    result = invoke(["register", "--ami", AMI_NEW], client, aws)
    assert result.exit_code == 0
    assert "pai:validated=false" in result.output


def test_register_reuses_an_existing_profile_and_reports_missing_sizes():
    client = FakeEdh(sudo=True)
    client.add_profile("pai-gpu", "g6e.2xlarge,g6e.4xlarge")
    aws = aws_with_images(fakes.pai_image(AMI_NEW))
    result = invoke(["register", "--ami", AMI_NEW], client, aws)
    assert result.exit_code == 0
    assert "does not allow g6e.8xlarge" in result.output   # the configured fallback type
    assert "create VDI profile" not in result.output

    result = invoke(["register", "--ami", AMI_NEW, "--update-profile", "--execute", "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    put = client.forms("PUT", PROFILES)[0]
    assert put["pattern_allowed_instance_types"] == "g6e.2xlarge,g6e.4xlarge,g6e.8xlarge"
    assert put["allowed_subnet_ids"] == ",".join(SUBNETS) and put["description"] == "pai-gpu profile"


def test_register_uses_the_g6e_only_profile_only_when_asked_and_checks_the_clusters_lists():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_NEW))
    result = invoke(["register", "--ami", AMI_NEW, "--profile", "pai-gpu-g6e", "--execute", "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    form = client.forms("POST", PROFILES)[0]
    assert form["profile_name"] == "pai-gpu-g6e"
    assert form["pattern_allowed_instance_types"] == "g6e.2xlarge,g6e.4xlarge,g6e.8xlarge"

    # A cluster whose allow list has no g7: the PAI GPU profile gets the g6e sizes and names what it left out.
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_NEW))
    aws.parameters["/edh/edh-example/configuration/DCVAllowedInstances"] = {"Value": "['g6e.*']", "Tags": None}
    cfg = settings(reserved={"capacity_reservation_id": "cr-example", "subnet_id": SUBNETS[1],
                             "instance_type": "g7.4xlarge"})
    result = invoke(["register", "--ami", AMI_NEW, "--execute", "--yes"], client, aws, cfg)
    assert result.exit_code == 0, result.output
    form = client.forms("POST", PROFILES)[0]
    assert form["pattern_allowed_instance_types"] == ",".join(t for t in SINGLE_GPU if t.startswith("g6e."))
    assert "g7.2xlarge: not in the cluster's allow list" in result.output
    assert "configured desktop type g7.4xlarge" in result.output


def test_register_conflicts_with_an_existing_stack_on_another_ami():
    client = FakeEdh(sudo=True)
    client.add_stack("pai-isaacsim6", AMI_OLD, client.add_profile("pai-gpu", "g6e.4xlarge"))
    aws = aws_with_images(fakes.pai_image(AMI_NEW))
    result = invoke(["register", "--ami", AMI_NEW, "--execute", "--yes"], client, aws)
    assert result.exit_code == cmd_image.EXIT_CONFLICT
    assert "rollover" in result.output
    assert client.writes() == []


def test_register_with_the_stack_already_on_that_ami_only_converges_the_catalog():
    client = FakeEdh(sudo=True)
    stack_id = client.add_stack("pai-isaacsim6", AMI_NEW, client.add_profile("pai-gpu", ",".join(SINGLE_GPU)))
    aws = aws_with_images(fakes.pai_image(AMI_NEW))
    result = invoke(["register", "--ami", AMI_NEW, "--execute", "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    assert client.writes() == []
    doc = catalog_doc(aws)
    assert doc["current"]["ami_id"] == AMI_NEW and doc["software_stack_id"] == stack_id


@pytest.mark.parametrize("image,code,text", [
    (fakes.pai_image(AMI_NEW, tags={"Name": "x"}), 2, "not a PAI desktop image"),
    (fakes.pai_image(AMI_NEW, public=True), 2, "is public"),
    (fakes.pai_image(AMI_NEW, state="pending"), 2, "wait until it is available"),
    (fakes.pai_image(AMI_NEW, arch="arm64"), 2, "not x86_64"),
])
def test_register_refuses_unsuitable_images(image, code, text):
    client = FakeEdh(sudo=True)
    aws = aws_with_images(image)
    result = invoke(["register", "--ami", AMI_NEW, "--execute", "--yes"], client, aws)
    assert result.exit_code == code
    assert text in result.output
    assert client.writes() == [] and aws.ops("put_parameter") == []


def test_register_unknown_ami_is_not_found():
    result = invoke(["register", "--ami", AMI_NEW], FakeEdh(sudo=True), aws_with_images())
    assert result.exit_code == cmd_image.EXIT_NOT_FOUND


def test_register_refuses_an_image_of_another_account():
    image = fakes.pai_image(AMI_NEW, public=True)
    image["OwnerId"] = "123456789012"
    client = FakeEdh(sudo=True)
    result = invoke(["register", "--ami", AMI_NEW, "--execute", "--yes"], client, aws_with_images(image))
    assert result.exit_code == cmd_image.EXIT_USAGE
    assert "belongs to another AWS account" in result.output
    assert "modify-image-attribute" not in result.output          # no fix to suggest for someone else's image
    assert client.writes() == []


@pytest.mark.parametrize("types,text", [("g6e.*", "exact instance sizes"), ("g6e.12xlarge", "single-GPU")])
def test_register_refuses_patterns_and_multi_gpu_sizes(types, text):
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_NEW))
    result = invoke(["register", "--ami", AMI_NEW, "--instance-types", types, "--execute", "--yes"], client, aws)
    assert result.exit_code == cmd_image.EXIT_USAGE
    assert text in result.output
    assert client.writes() == []


def test_register_stops_before_edh_when_the_catalog_cannot_be_written():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_NEW))
    aws.denied.add("put_parameter")
    result = invoke(["register", "--ami", AMI_NEW, "--execute", "--yes"], client, aws)
    assert result.exit_code == cmd_image.EXIT_AUTH
    assert client.writes() == []


def test_register_needs_yes_without_a_terminal():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_NEW))
    result = invoke(["register", "--ami", AMI_NEW, "--execute"], client, aws)
    assert result.exit_code == cmd_image.EXIT_USAGE
    assert "--yes" in result.output
    assert client.writes() == []


def test_register_json_dry_run_lists_the_edh_changes():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_NEW))
    result = invoke(["register", "--ami", AMI_NEW, "--json"], client, aws)
    doc = envelope(result)
    assert doc["ok"] is True and doc["command"] == "admin.stack.register"
    assert [c["kind"] for c in doc["data"]["edh_changes"]] == ["create-profile", "create-stack"]
    assert doc["data"]["dry_run"] is True
    assert doc["data"]["catalog_after"]["current"]["ami_id"] == AMI_NEW


# ----------------------------------------------------------------------------- rollover

def _stack_with_history(client, aws, **extra):
    profile_id = client.add_profile("pai-gpu-g6e", "g6e.2xlarge,g6e.4xlarge,g6e.8xlarge")
    stack_id = client.add_stack("pai-isaacsim6", AMI_OLD, profile_id, **extra)
    seed_catalog(aws, AMI_OLD, AMI_OLDER, stack_id=stack_id)
    return stack_id, profile_id


def test_rollover_sends_every_current_value_with_the_new_ami():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_OLD), fakes.pai_image(AMI_NEW, recipe_version="2027.1.1"))
    stack_id, profile_id = _stack_with_history(
        client, aws, hardware_profile_id=3, volume_acceleration="150", launch_tenancy="dedicated",
        description="Team image, ask the platform team")
    result = invoke(["rollover", "--ami", AMI_NEW, "--execute", "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    form = client.forms("PUT", STACKS)[0]
    assert form == {"software_stack_id": str(stack_id), "ami_id": AMI_NEW, "base_os": "ubuntu2404", "root_size": "512",
                    "virtual_desktop_profile_id": str(profile_id), "launch_tenancy": "dedicated",
                    "description": "Team image, ask the platform team", "hardware_profile_id": "3",
                    "volume_acceleration": "150"}
    stack = client.stacks[stack_id]
    assert (stack["ami_id"], stack["hardware_profile_id"], stack["volume_acceleration"], stack["description"]) == \
        (AMI_NEW, 3, "150", "Team image, ask the platform team")
    doc = catalog_doc(aws)
    assert doc["current"]["ami_id"] == AMI_NEW and doc["previous"]["ami_id"] == AMI_OLD
    assert doc["current"]["recipe_version"] == "2027.1.1"
    assert f"{AMI_OLDER} is no longer N or N-1" in result.output
    assert "existing desktops keep their AMI" in result.output


def test_rollover_regenerates_a_generated_description():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_OLD), fakes.pai_image(AMI_NEW, recipe_version="2027.1.1"))
    _stack_with_history(client, aws)
    result = invoke(["rollover", "--ami", AMI_NEW, "--execute", "--yes"], client, aws)
    assert result.exit_code == 0
    assert "recipe 2027.1.1" in client.forms("PUT", STACKS)[0]["description"]


def test_rollover_to_the_current_ami_changes_nothing_in_edh():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_OLD))
    _stack_with_history(client, aws)
    result = invoke(["rollover", "--ami", AMI_OLD, "--execute", "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    assert client.writes() == []
    doc = catalog_doc(aws)
    assert doc["current"]["ami_id"] == AMI_OLD and doc["previous"]["ami_id"] == AMI_OLDER


def test_rollback_returns_to_n_minus_1_and_swaps_the_catalog():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_OLD), fakes.pai_image(AMI_OLDER))
    stack_id, _ = _stack_with_history(client, aws)
    result = invoke(["rollover", "--rollback", "--execute", "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    assert client.forms("PUT", STACKS)[0]["ami_id"] == AMI_OLDER
    assert client.stacks[stack_id]["ami_id"] == AMI_OLDER
    doc = catalog_doc(aws)
    assert doc["current"]["ami_id"] == AMI_OLDER and doc["previous"]["ami_id"] == AMI_OLD


def test_rollback_without_a_previous_version_is_not_found():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_OLD))
    stack_id = client.add_stack("pai-isaacsim6", AMI_OLD, client.add_profile("pai-gpu-g6e", "g6e.4xlarge"))
    seed_catalog(aws, AMI_OLD, None, stack_id=stack_id)
    result = invoke(["rollover", "--rollback", "--execute", "--yes"], client, aws)
    assert result.exit_code == cmd_image.EXIT_NOT_FOUND
    assert client.writes() == []


@pytest.mark.parametrize("args", [["rollover"], ["rollover", "--ami", AMI_NEW, "--rollback"]])
def test_rollover_needs_exactly_one_target(args):
    result = invoke(args, FakeEdh(sudo=True), aws_with_images())
    assert result.exit_code == cmd_image.EXIT_USAGE


def test_rollover_of_an_unknown_stack_is_not_found():
    client = FakeEdh(sudo=True)
    result = invoke(["rollover", "--ami", AMI_NEW], client, aws_with_images(fakes.pai_image(AMI_NEW)))
    assert result.exit_code == cmd_image.EXIT_NOT_FOUND
    assert "register it first" in result.output.lower()


def test_rollover_trusts_edh_over_a_drifted_catalog():
    client = FakeEdh(sudo=True)
    drifted = "ami-1aaaaaaaaaaaaaa99"
    aws = aws_with_images(fakes.pai_image(AMI_NEW), fakes.pai_image(drifted))
    profile_id = client.add_profile("pai-gpu-g6e", "g6e.4xlarge")
    client.add_stack("pai-isaacsim6", drifted, profile_id)
    seed_catalog(aws, AMI_OLD, AMI_OLDER)
    result = invoke(["rollover", "--ami", AMI_NEW, "--execute", "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    assert "EDH wins" in result.output
    doc = catalog_doc(aws)
    assert doc["current"]["ami_id"] == AMI_NEW and doc["previous"]["ami_id"] == drifted


def test_failed_edh_update_restores_the_catalog():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_OLD), fakes.pai_image(AMI_NEW))
    _stack_with_history(client, aws)
    before = catalog_doc(aws)
    client.fail[("PUT", STACKS)] = EdhServerError(500, "Unable to edit software stack to DB due to timeout")
    result = invoke(["rollover", "--ami", AMI_NEW, "--execute", "--yes"], client, aws)
    assert result.exit_code == cmd_image.EXIT_EDH
    assert catalog_doc(aws) == before                  # pending marker removed, versions unchanged


# ----------------------------------------------------------------------------- retire and status

def test_retire_deactivates_the_stack_and_marks_the_catalog():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_OLD))
    stack_id, profile_id = _stack_with_history(client, aws)
    result = invoke(["retire", "--stack", "pai-isaacsim6", "--with-profile", "--execute", "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    assert client.forms("DELETE", STACKS) == [{"software_stack_id": str(stack_id)}]
    assert client.forms("DELETE", PROFILES) == [{"profile_id": str(profile_id)}]
    doc = catalog_doc(aws)
    assert doc["status"] == "retired" and doc["current"]["ami_id"] == AMI_OLD


def test_retire_keeps_a_profile_another_stack_uses_and_never_the_default():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_OLD))
    stack_id, profile_id = _stack_with_history(client, aws)
    client.add_stack("pai-isaacsim6-lite", AMI_OLD, profile_id)
    client.add_stack("other", AMI_OLD, 1)
    result = invoke(["retire", "--stack", "pai-isaacsim6", "--with-profile", "--execute", "--yes"], client, aws)
    assert result.exit_code == 0
    assert client.forms("DELETE", PROFILES) == []
    assert "still used by pai-isaacsim6-lite" in result.output
    result = invoke(["retire", "--stack", "other", "--with-profile"], client, aws)
    assert "default profile is never deleted" in result.output


def test_retire_of_an_unknown_stack_writes_nothing():
    client = FakeEdh(sudo=True)
    aws = aws_with_images()
    result = invoke(["retire", "--stack", "pai-typo", "--execute", "--yes"], client, aws)
    assert result.exit_code == 0
    assert "nothing to do" in result.output
    assert client.writes() == [] and aws.ops("put_parameter") == []


def test_not_logged_in_operator_gets_a_clear_message():
    from pai.edh.client import EdhNotLoggedIn

    client = FakeEdh(sudo=True)
    client.fail[("GET", PROFILES)] = EdhNotLoggedIn(None, "no EDH token in any store")
    result = invoke(["status"], client, aws_with_images())
    assert result.exit_code == cmd_image.EXIT_AUTH
    assert "no EDH token found" in result.output


def test_retire_needs_an_explicit_stack():
    result = invoke(["retire", "--execute", "--yes"], FakeEdh(sudo=True), aws_with_images())
    assert result.exit_code == cmd_image.EXIT_USAGE


def test_retire_twice_is_a_no_op():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_OLD))
    _stack_with_history(client, aws)
    assert invoke(["retire", "--stack", "pai-isaacsim6", "--execute", "--yes"], client, aws).exit_code == 0
    writes_before = len(client.writes())
    puts_before = len(aws.ops("put_parameter"))
    result = invoke(["retire", "--stack", "pai-isaacsim6", "--execute", "--yes"], client, aws)
    assert result.exit_code == 0
    assert len(client.writes()) == writes_before and len(aws.ops("put_parameter")) == puts_before


def test_status_reports_sync_and_unattached_stacks():
    client = FakeEdh(sudo=True)
    aws = aws_with_images(fakes.pai_image(AMI_OLD))
    _stack_with_history(client, aws)
    client.add_stack("pai-isaacsim6-lite", AMI_NEW, 1, project_ids=[])
    result = invoke(["status", "--json"], client, aws)
    assert result.exit_code == 0, result.output
    doc = envelope(result)
    rows = {s["name"]: s for s in doc["data"]["stacks"]}
    assert rows["pai-isaacsim6"]["in_sync"] is True
    assert rows["pai-isaacsim6"]["catalog"] == {"current": AMI_OLD, "previous": AMI_OLDER, "status": "active",
                                                "pending": None}
    assert rows["pai-isaacsim6-lite"]["in_sync"] is False
    assert any("not attached to any EDH project" in w for w in doc["warnings"])
    assert client.writes() == [] and aws.mutations() == []


def test_scope_lists_exact_admin_paths_and_needs_no_network():
    client = FakeEdh(sudo=True)
    result = invoke(["scope", "--json"], client, aws_with_images())
    scope = envelope(result)["data"]["scope"]
    assert scope["allow"][STACKS] == ["GET", "POST", "PUT", "DELETE"]
    assert scope["deny"]["/api/user/tokens"] == ["POST"]
    assert not any(path.endswith("*") for path in scope["allow"])
    assert client.calls == []


# ----------------------------------------------------------------------------- recorded EDH shapes

def _fixture(name):
    return json.loads((FIXTURES / name).read_text())


class FixtureEdh:
    def __init__(self, status_by_path):
        self.status_by_path = status_by_path

    def request(self, method, path, params=None, json=None, form=None):
        status, body = self.status_by_path[path]
        if status == 401:
            raise EdhAuthError(401, body["message"])
        return body["message"]


def test_recorded_stack_and_profile_shapes_parse():
    stacks_fx, profiles_fx = _fixture("software_stacks_get.json"), _fixture("profiles_get.json")
    client = FixtureEdh({STACKS: (stacks_fx["status"], stacks_fx["body"]),
                         PROFILES: (profiles_fx["status"], profiles_fx["body"])})
    stacks = cmd_stack.get_stacks(client)
    profiles = cmd_stack.get_profiles(client)
    assert set(stacks) == {15, 16} and set(profiles) == {1}
    stack_id, item = cmd_stack.find_named(stacks, "stack_name", "Ubuntu 24.04")
    assert stack_id == 16
    view = cmd_stack.stack_view(stack_id, item, profiles)
    assert view["profile"] == "default" and view["share_scope"] == "cluster" and view["base_os"] == "ubuntu2404"
    form = cmd_stack.merged_put_form(stack_id, item, AMI_NEW, None)
    assert form["virtual_desktop_profile_id"] == "1" and form["root_size"] == "0"
    assert "launch_host" not in form and "hardware_profile_id" not in form    # "false" placeholder is not sent
    assert form["description"] == item["description"]


def test_recorded_admin_refusal_maps_to_exit_3():
    refusal = _fixture("admin_refused_401.json")
    assert refusal["status"] == 401 and refusal["body"] == {"success": False, "message": "Not authorized"}

    class Inv:
        client = FixtureEdh({PROFILES: (refusal["status"], refusal["body"])})
        user = "operator1"

    with pytest.raises(cmd_image.Exit) as caught:
        cmd_stack.require_admin(Inv())
    assert caught.value.code == cmd_image.EXIT_AUTH


def test_no_ami_found_means_no_stacks():
    client = FakeEdh(sudo=True)
    assert cmd_stack.get_stacks(client) == {}


# ============================================================================= create
# The stub of a fresh EDH cluster and the AWS calls of `create`.

STACK_FIXTURES = HERE / "fixtures" / "stack"
CONFIG = "/edh/edh-example/configuration"
BASE_AMI = "ami-1cccccccccccccc16"     # EDH's default Ubuntu 24.04 x86_64 stack (id 16) in the recorded shape
MAP_AMI = "ami-1dddddddddddddd24"      # EDH's CustomAMIMap entry for ubuntu2404 on x86_64
NOBLE_AMI = "ami-1bbbbbbbbbbbbbb24"    # the Ubuntu 24.04 image a PAI image was baked from
JAMMY_AMI = "ami-1bbbbbbbbbbbbbb22"
BASE_CATALOG = "/physical-ai/edh/images/pai-ubuntu2404"
SINGLE_GPU = ["g6e.xlarge", "g6e.2xlarge", "g6e.4xlarge", "g6e.8xlarge", "g6e.16xlarge",
              "g7.2xlarge", "g7.4xlarge", "g7.8xlarge"]
MULTI_GPU = ["g6e.12xlarge", "g6e.24xlarge", "g6e.48xlarge", "g7.12xlarge", "g7.24xlarge", "g7.48xlarge"]
EDH_DEFAULTS = {"8", "15", "16"}


def ec2_type(name, gpus, maker="NVIDIA", arch="x86_64", partition=None, metal=False):
    """One EC2 DescribeInstanceTypes item (AWS's published facts of the size)."""
    item = {"InstanceType": name, "BareMetal": metal, "ProcessorInfo": {"SupportedArchitectures": [arch]}}
    if gpus or partition:
        gpu = {"Name": "GPU", "Manufacturer": maker, "Count": gpus}
        if partition:
            gpu.update(Count=0, LogicalGpuCount=1, GpuPartitionSize=partition)
        item["GpuInfo"] = {"Gpus": [gpu]}
    return item


EC2_TYPES = {i["InstanceType"]: i for i in [
    *(ec2_type(f"g6e.{size}", 1) for size in ("xlarge", "2xlarge", "4xlarge", "8xlarge", "16xlarge")),
    ec2_type("g6e.12xlarge", 4), ec2_type("g6e.24xlarge", 4), ec2_type("g6e.48xlarge", 8),
    *(ec2_type(f"g7.{size}", 1) for size in ("2xlarge", "4xlarge", "8xlarge")),
    ec2_type("g7.12xlarge", 2), ec2_type("g7.24xlarge", 4), ec2_type("g7.48xlarge", 8),
    ec2_type("g6.4xlarge", 1), ec2_type("g6.8xlarge", 1), ec2_type("g6f.xlarge", 0, partition=0.125),
    ec2_type("g5g.xlarge", 1, arch="arm64"), ec2_type("g4ad.xlarge", 1, maker="AMD"),
    ec2_type("g4dn.metal", 8, metal=True), ec2_type("m7i.xlarge", 0),
]}


def _arch(item):
    return item["ProcessorInfo"]["SupportedArchitectures"][0]


class CreateEc2(fakes.FakeEc2):
    def describe_instance_types(self, InstanceTypes=None, Filters=None, MaxResults=None, NextToken=None):
        if InstanceTypes is not None:      # `register` asks for exact names
            return super().describe_instance_types(InstanceTypes)
        self._r("describe_instance_types", {"Filters": Filters, "MaxResults": MaxResults, "NextToken": NextToken})
        patterns = [v for f in Filters if f["Name"] == "instance-type" for v in f["Values"]]
        names = sorted(n for n in self.s.ec2_types if any(fnmatch.fnmatchcase(n, p) for p in patterns))
        start, size = int(NextToken or 0), self.s.page_size or MaxResults or 100
        answer = {"InstanceTypes": [copy.deepcopy(self.s.ec2_types[n]) for n in names[start:start + size]]}
        if start + size < len(names):
            answer["NextToken"] = str(start + size)
        return answer

    def describe_instance_type_offerings(self, LocationType, Filters, MaxResults=None, NextToken=None):
        if LocationType != "region":
            return super().describe_instance_type_offerings(LocationType=LocationType, Filters=Filters)
        self._r("describe_instance_type_offerings", {"LocationType": LocationType, "Filters": Filters})
        wanted = {v for f in Filters if f["Name"] == "instance-type" for v in f["Values"]}
        return {"InstanceTypeOfferings": [{"InstanceType": n, "LocationType": "region", "Location": self.s.region_name}
                                          for n in sorted(wanted & self.s.region_offered)]}


class CreateSsm(fakes.FakeSsm):
    def get_parameters(self, Names, WithDecryption=False):
        self._r("get_parameters", {"Names": Names})
        found = [n for n in Names if n in self.s.parameters]
        return {"Parameters": [{"Name": n, "Type": "String", "Value": self.s.parameters[n]["Value"]} for n in found],
                "InvalidParameters": [n for n in Names if n not in found]}


class CreateAws(fakes.FakeSession):
    def __init__(self):
        super().__init__()
        self.ec2_types = copy.deepcopy(EC2_TYPES)
        self.region_offered = set(EC2_TYPES)   # what DescribeInstanceTypeOfferings reports for the Region
        self.page_size = None

    def client(self, name):
        if name == "ec2":
            return CreateEc2(self)
        if name == "ssm":
            return CreateSsm(self)
        return super().client(name)


class NoCredentials:
    """An AWS session without credentials: every call raises botocore's NoCredentialsError."""

    region_name = fakes.REGION

    def __init__(self):
        self.calls = []

    def client(self, service):
        session = self

        class Client:
            def __getattr__(self, operation):
                def call(**kwargs):
                    session.calls.append((service, operation))
                    raise NoCredentialsError()
                return call

        return Client()


class CreateEdh(FakeEdh):
    """FakeEdh seeded like a fresh EDH 26.11.0 cluster (EDH's default profile and stacks, recorded shape).

    Like EDH, every stored profile gets the per-architecture list of the sizes of its patterns that EDH's own
    EC2 view of the Region knows (``edh_region``).
    """

    def __init__(self, admin=True, sudo=True, edh_region=None):
        super().__init__(admin=admin, sudo=sudo)
        recorded = json.loads((STACK_FIXTURES / "edh_default_stacks.json").read_text())["body"]["message"]
        self.edh_region = dict(edh_region) if edh_region is not None else {n: _arch(i) for n, i in EC2_TYPES.items()}
        default = dict(next(iter(recorded.values()))["profile"])
        default["allowed_instance_types"] = self.arch_lists(default["pattern_allowed_instance_types"])
        self.profiles = {1: default}
        self.stacks = {int(k): {kk: vv for kk, vv in v.items() if kk != "profile"} for k, v in recorded.items()}

    def arch_lists(self, patterns):
        lists = {"x86_64": [], "arm64": [], "i386": []}
        for name, arch in sorted(self.edh_region.items()):
            if any(fnmatch.fnmatchcase(name, p.strip()) for p in patterns.split(",")):
                lists[arch].append(name)
        return json.dumps(lists)

    def add_profile(self, name, types, max_root=1000):
        profile_id = super().add_profile(name, types, max_root)
        self.profiles[profile_id]["allowed_instance_types"] = self.arch_lists(types)
        return profile_id

    def _put_profiles(self, form):
        message = super()._put_profiles(form)
        self.profiles[int(form["profile_id"])]["allowed_instance_types"] = self.arch_lists(
            form["pattern_allowed_instance_types"])
        return message

    def edh_defaults_untouched(self):
        return all(f.get("software_stack_id") not in EDH_DEFAULTS and f.get("profile_id") != "1"
                   for m, _, _, f in self.calls if m in WRITES)


def base_image(ami_id, name="ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-20261101"):
    return {"ImageId": ami_id, "Name": name, "State": "available", "Architecture": "x86_64", "Public": True,
            "RootDeviceName": "/dev/sda1", "CreationDate": "2026-11-01T00:00:00.000Z", "Tags": [],
            "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 8}}]}


def pai_image(ami_id, base=NOBLE_AMI, **kw):
    """A baked PAI image as `pai edh image bake` tags it (with the Ubuntu image it was baked from)."""
    kw.setdefault("created", "2026-11-20T10:00:00.000Z")
    image = fakes.pai_image(ami_id, **kw)
    image["Tags"].append({"Key": "pai:base-ami", "Value": base})
    return image


def create_aws(*images):
    aws = CreateAws()
    aws.parameters.update({
        f"{CONFIG}/DCVAllowedInstances": {"Value": "['m7i.*', 'g7e.*', 'g7.*', 'g6.*', 'g6f.*', 'g6e.*', 'g5g.*', "
                                                   "'g4ad.*', 'g4dn.*']", "Tags": None},
        f"{CONFIG}/DCVDeniedInstances": {"Value": "['*.48xlarge']", "Tags": None},
        f"{CONFIG}/PrivateSubnets": {"Value": repr(SUBNETS), "Tags": None},
        f"{CONFIG}/CustomAMIMap": {"Value": repr({"x86_64": {"ubuntu2404": MAP_AMI, "ubuntu2204": ""},
                                                  "arm64": {"ubuntu2404": "ami-1dddddddddddddd08"}}), "Tags": None},
    })
    for image in (base_image(BASE_AMI), base_image(MAP_AMI), base_image(NOBLE_AMI),
                  base_image(JAMMY_AMI, "ubuntu/images/hvm-ssd-gp3/ubuntu-jammy-22.04-amd64-server-20261101"),
                  *images):
        aws.images[image["ImageId"]] = image
    return aws


def lines_of(result):
    return [line.strip() for line in result.output.splitlines()]


def payload_lines(result, *keys):
    """The `key=value` payload lines the plan prints under its steps."""
    found = {}
    for line in lines_of(result):
        key, sep, value = line.partition("=")
        if sep and key in keys:
            found.setdefault(key, []).append(value)
    return found


# ----------------------------------------------------------------------------- create --from-base

def test_create_from_base_dry_run_prints_the_exact_payloads_and_writes_nothing():
    client, aws = CreateEdh(), create_aws()
    result = invoke(["create", "--from-base", "ubuntu2404", "--dry-run"], client, aws)
    assert result.exit_code == 0, result.output
    out = result.output
    assert "dry run: nothing is changed" in out
    assert f"EDH base image {BASE_AMI} (EDH's default stack 'Ubuntu 24.04' (id 16))" in out
    assert "stack     pai-ubuntu2404 (new), share scope project, root 0 GiB (EDH cluster minimum)" in out
    payload = payload_lines(result, "profile_name", "pattern_allowed_instance_types", "allowed_subnet_ids",
                            "max_root_size", "stack_name", "ami_id", "base_os", "root_size",
                            "virtual_desktop_profile_id", "share_scope")
    assert payload == {"profile_name": ["pai-gpu"], "pattern_allowed_instance_types": [",".join(SINGLE_GPU)],
                       "allowed_subnet_ids": [",".join(SUBNETS)], "max_root_size": ["1000"],
                       "stack_name": ["pai-ubuntu2404"], "ami_id": [BASE_AMI], "base_os": ["ubuntu2404"],
                       "root_size": ["0"], "virtual_desktop_profile_id": ["<id of VDI profile pai-gpu once it exists>"],
                       "share_scope": ["project"]}
    # The multi-GPU sizes are left out with their reasons; EDH's default deny list removes the 48xlarge sizes.
    assert "left out  g6e.12xlarge: 4 GPUs (multi-GPU sizes need --multi-gpu)" in out
    assert ("g7.48xlarge: 8 GPUs (multi-GPU sizes need --multi-gpu), denied by the cluster's deny list "
            "(*.48xlarge)") in out
    assert "write the version catalog /physical-ai/edh/images/pai-ubuntu2404" in out
    assert "pai edh desktop create --stack pai-ubuntu2404 --instance-type g6e.4xlarge --name isaac01" in out
    assert "warning:" not in out
    assert client.writes() == [] and aws.mutations() == []
    # The Region's offerings are asked for the exact candidate sizes, never with a wildcard.
    offerings = aws.ops("describe_instance_type_offerings")
    assert len(offerings) == 1 and offerings[0]["LocationType"] == "region"
    assert sorted(offerings[0]["Filters"][0]["Values"]) == sorted(SINGLE_GPU + MULTI_GPU)


def test_create_json_dry_run_holds_the_exact_api_payloads():
    client, aws = CreateEdh(), create_aws()
    result = invoke(["create", "--from-base", "ubuntu2404", "--dry-run", "--json"], client, aws)
    assert result.exit_code == 0, result.output
    doc = envelope(result)
    assert doc["ok"] is True and doc["command"] == "admin.stack.create" and doc["warnings"] == []
    data = doc["data"]
    assert data["dry_run"] is True and data["changed"] is False
    assert data["instance_types"] == SINGLE_GPU and data["subnets"] == SUBNETS
    assert {x["type"] for x in data["left_out"]} == set(MULTI_GPU)
    profile, stack = data["edh_changes"]
    assert (profile["kind"], profile["method"], profile["path"]) == ("create-profile", "POST", PROFILES)
    assert profile["payload"] == {"profile_name": "pai-gpu", "pattern_allowed_instance_types": ",".join(SINGLE_GPU),
                                  "allowed_subnet_ids": ",".join(SUBNETS), "max_root_size": "1000",
                                  "description": "PAI GPU desktops: exact NVIDIA GPU sizes of g6e, g7"}
    assert (stack["kind"], stack["method"], stack["path"]) == ("create-stack", "POST", STACKS)
    assert stack["payload"] == {"stack_name": "pai-ubuntu2404", "ami_id": BASE_AMI, "base_os": "ubuntu2404",
                                "root_size": "0", "virtual_desktop_profile_id": None, "launch_tenancy": "default",
                                "share_scope": "project", "description": cmd_stack.base_description(BASE_AMI)}
    assert stack["resolved_when_applied"] == ["virtual_desktop_profile_id"]
    assert data["checks"] == {"facts": "EC2 DescribeInstanceTypes", "allow_list": cmd_stack.ALLOW_FROM_SSM,
                              "deny_list": cmd_stack.DENY_FROM_SSM, "region": "EC2 offerings",
                              "architecture": "x86_64", "gpus": "exactly one whole NVIDIA GPU"}
    assert data["engineer_command"] == ("pai edh desktop create --stack pai-ubuntu2404 --instance-type g6e.4xlarge "
                                        "--name isaac01")
    assert data["catalog_after"]["current"]["ami_id"] == BASE_AMI and data["catalog_changed"] is True
    assert client.writes() == [] and aws.mutations() == []


def test_create_from_base_creates_the_profile_then_the_bound_stack_and_a_second_run_changes_nothing():
    client, aws = CreateEdh(), create_aws()
    result = invoke(["create", "--from-base", "ubuntu2404", "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    assert client.writes() == [("POST", PROFILES), ("POST", STACKS)]          # the profile first, then the stack
    profile_id = next(k for k, v in client.profiles.items() if v["profile_name"] == "pai-gpu")
    stack_id = next(k for k, v in client.stacks.items() if v["stack_name"] == "pai-ubuntu2404")
    form = client.forms("POST", STACKS)[0]
    assert form["virtual_desktop_profile_id"] == str(profile_id)             # bound to the new profile
    assert (form["ami_id"], form["base_os"], form["root_size"]) == (BASE_AMI, "ubuntu2404", "0")
    assert form["description"].startswith("PAI GPU desktop for early tests: EDH's Ubuntu 24.04 x86_64 base image")
    assert client.stacks[stack_id]["virtual_desktop_profile_id"] == profile_id
    assert client.edh_defaults_untouched()
    puts = aws.ops("put_parameter")
    assert [p["Name"] for p in puts] == [BASE_CATALOG, BASE_CATALOG]
    assert json.loads(puts[0]["Value"])["pending"]["action"] == "create"     # written before EDH is changed
    doc = catalog_doc(aws, BASE_CATALOG)
    assert doc["current"]["ami_id"] == BASE_AMI and doc["software_stack_id"] == stack_id
    assert doc["profile"] == "pai-gpu" and "pending" not in doc
    out = result.output
    assert f"EDH software stack id: {stack_id} (pai-ubuntu2404), VDI profile pai-gpu (id {profile_id})" in out
    assert "pai edh desktop create --stack pai-ubuntu2404 --instance-type g6e.4xlarge --name isaac01" in out
    assert "attach the stack to EDH project pai" in out
    assert "EDH installs the NVIDIA GRID driver" in form["description"] and "GRID driver pin at 20.1" in out
    assert FAKE_TOKEN not in out

    writes, puts = len(client.writes()), len(aws.ops("put_parameter"))
    again = invoke(["create", "--from-base", "ubuntu2404", "--yes"], client, aws)
    assert again.exit_code == 0, again.output
    assert len(client.writes()) == writes and len(aws.ops("put_parameter")) == puts   # no change, no write
    assert "already match: nothing was changed" in again.output
    assert f"EDH software stack id: {stack_id}" in again.output

    status = envelope(invoke(["status", "--json"], client, aws))
    row = next(s for s in status["data"]["stacks"] if s["name"] == "pai-ubuntu2404")
    assert row["profile"] == "pai-gpu" and row["in_sync"] is True


def test_create_needs_yes_without_a_terminal():
    client, aws = CreateEdh(), create_aws()
    result = invoke(["create", "--from-base", "ubuntu2404"], client, aws)
    assert result.exit_code == cmd_image.EXIT_USAGE and "--yes" in result.output
    assert client.writes() == [] and aws.mutations() == []


def test_create_falls_back_to_edhs_custom_ami_map_and_stops_without_a_base_image():
    client, aws = CreateEdh(), create_aws()
    client.stacks[16]["is_active"] = False          # EDH's default Ubuntu 24.04 x86_64 stack was deactivated
    result = invoke(["create", "--from-base", "ubuntu2404", "--dry-run"], client, aws)
    assert result.exit_code == 0, result.output
    assert f"EDH base image {MAP_AMI} (EDH's CustomAMIMap (x86_64, ubuntu2404))" in result.output
    del aws.parameters[f"{CONFIG}/CustomAMIMap"]
    result = invoke(["create", "--from-base", "ubuntu2404", "--dry-run"], client, aws)
    assert result.exit_code == cmd_image.EXIT_NOT_FOUND
    assert "EDH has no ubuntu2404 x86_64 base image" in result.output
    assert client.writes() == []


def test_create_from_base_without_aws_credentials_uses_edhs_api_and_skips_the_catalog():
    region = {n: _arch(i) for n, i in EC2_TYPES.items() if n != "g7.4xlarge"}   # this Region lacks g7.4xlarge
    client, aws = CreateEdh(edh_region=region), NoCredentials()
    result = invoke(["create", "--from-base", "ubuntu2404", "--yes", "--json"], client, aws)
    assert result.exit_code == 0, result.output
    doc = envelope(result)
    data = doc["data"]
    assert data["checks"]["facts"] == "AWS's published GPU sizes (EC2 not readable)"
    assert data["checks"]["allow_list"] == cmd_stack.ALLOW_FROM_PROFILE and data["checks"]["deny_list"] is None
    assert data["checks"]["region"] == "EDH's instance list (default profile)"
    assert data["instance_types"] == [t for t in SINGLE_GPU if t != "g7.4xlarge"]
    left_out = {x["type"]: x["reasons"] for x in data["left_out"]}
    assert left_out["g7.4xlarge"] == ["not in EDH's instance list for this Region"]
    assert data["subnets"] == SUBNETS                                  # the subnets of EDH's default profile
    assert data["catalog"] is False and any("not written (AWS cannot be used)" in n for n in data["notes"])
    assert any("no usable AWS credentials" in w for w in doc["warnings"])
    assert any("deny list" in w and "not checked" in w for w in doc["warnings"])
    assert client.writes() == [("POST", PROFILES), ("POST", STACKS)]
    assert aws.calls == [("ssm", "get_parameters")]                    # one try, then no further AWS call


def test_create_from_base_without_an_aws_region_skips_the_aws_checks(monkeypatch, tmp_path):
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
    client = CreateEdh()
    obj = {"settings": settings(region=None), "client": client}
    result = CliRunner().invoke(edh, ["admin", "stack", "create", "--from-base", "ubuntu2404", "--dry-run"], obj=obj,
                                catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert "no AWS Region" in result.output and "AWS checks are skipped" in result.output
    obj = {"settings": settings(region=None), "client": CreateEdh()}
    result = CliRunner().invoke(edh, ["admin", "stack", "create", "--from-image", "latest", "--dry-run"], obj=obj,
                                catch_exceptions=False)
    assert result.exit_code == cmd_image.EXIT_USAGE
    assert "no AWS Region: set edh.region" in result.output


# ----------------------------------------------------------------------------- create --from-image

def test_create_from_image_latest_takes_the_newest_usable_pai_image():
    newest = "ami-1aaaaaaaaaaaaaa30"
    aws = create_aws(pai_image(AMI_OLD, created="2026-11-01T10:00:00.000Z", validated=True),
                     pai_image(AMI_NEW, created="2026-11-15T10:00:00.000Z", validated=True),
                     pai_image(newest, created="2026-11-16T10:00:00.000Z", arch="arm64"),
                     pai_image("ami-1aaaaaaaaaaaaaa40", created="2026-11-17T10:00:00.000Z", state="pending"),
                     pai_image("ami-1aaaaaaaaaaaaaa50", created="2026-11-18T10:00:00.000Z", public=True))
    client = CreateEdh()
    result = invoke(["create", "--from-image", "latest", "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    form = client.forms("POST", STACKS)[0]
    profile_id = next(k for k, v in client.profiles.items() if v["profile_name"] == "pai-gpu")
    assert (form["stack_name"], form["ami_id"], form["root_size"]) == ("pai-isaacsim6", AMI_NEW, "512")
    assert form["virtual_desktop_profile_id"] == str(profile_id) and form["share_scope"] == "project"
    assert form["description"].startswith("PAI pai-isaacsim6 image: Isaac Sim 6.2.0.0")
    doc = catalog_doc(aws)
    assert doc["current"]["ami_id"] == AMI_NEW and doc["previous"] is None
    assert "pai edh desktop create --stack pai-isaacsim6 --instance-type g6e.4xlarge --name isaac01" in result.output
    assert "pai:validated=false" not in result.output and "could not confirm" not in result.output


def test_create_from_image_updates_an_existing_stack_with_every_current_value():
    aws = create_aws(pai_image(AMI_OLD), pai_image(AMI_NEW, validated=True, recipe_version="2027.1.1"))
    client = CreateEdh()
    old_profile = client.add_profile("pai-gpu-g6e", "g6e.2xlarge,g6e.4xlarge,g6e.8xlarge")
    stack_id = client.add_stack("pai-isaacsim6", AMI_OLD, old_profile, hardware_profile_id=3,
                                volume_acceleration="150", launch_tenancy="dedicated",
                                description="Team image, ask the platform team")
    seed_catalog(aws, AMI_OLD, AMI_OLDER, stack_id=stack_id)
    result = invoke(["create", "--from-image", AMI_NEW, "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    assert client.writes() == [("POST", PROFILES), ("PUT", STACKS)]
    profile_id = next(k for k, v in client.profiles.items() if v["profile_name"] == "pai-gpu")
    # EDH clears what a PUT does not send, so every current value goes along with the new AMI and profile.
    assert client.forms("PUT", STACKS)[0] == {
        "software_stack_id": str(stack_id), "ami_id": AMI_NEW, "base_os": "ubuntu2404", "root_size": "512",
        "virtual_desktop_profile_id": str(profile_id), "launch_tenancy": "dedicated",
        "description": "Team image, ask the platform team", "hardware_profile_id": "3", "volume_acceleration": "150"}
    stack = client.stacks[stack_id]
    assert (stack["virtual_desktop_profile_id"], stack["hardware_profile_id"], stack["volume_acceleration"]) == \
        (profile_id, 3, "150")
    doc = catalog_doc(aws)
    assert doc["current"]["ami_id"] == AMI_NEW and doc["previous"]["ami_id"] == AMI_OLD
    assert f"{AMI_OLDER} is no longer N or N-1" in result.output
    assert "keeps its hardware profile (id 3)" in result.output
    assert "existing desktops keep their AMI" in result.output
    assert "VDI profile pai-gpu-g6e serves no other stack after this change" in result.output
    assert client.profiles[old_profile]["is_active"] is True             # create never deactivates a profile


def test_create_from_image_needs_aws_credentials():
    client = CreateEdh()
    result = invoke(["create", "--from-image", "latest", "--dry-run"], client, NoCredentials())
    assert result.exit_code == cmd_image.EXIT_AUTH and "no usable AWS credentials" in result.output
    assert client.writes() == []


def test_create_from_image_refuses_an_image_that_is_not_ubuntu_2404():
    image = pai_image(AMI_NEW)
    image["Tags"].append({"Key": "pai:os", "Value": "ubuntu2204"})
    client = CreateEdh()
    result = invoke(["create", "--from-image", AMI_NEW, "--yes"], client, create_aws(image))
    assert result.exit_code == cmd_image.EXIT_USAGE and "PAI GPU stacks are Ubuntu 24.04" in result.output
    assert client.writes() == []
    result = invoke(["create", "--from-image", AMI_NEW, "--dry-run"], CreateEdh(),
                    create_aws(pai_image(AMI_NEW, base=JAMMY_AMI)))
    assert result.exit_code == 0 and "could not confirm from its tags" in result.output


def test_create_from_image_latest_needs_a_stack_when_several_image_families_exist():
    aws = create_aws(pai_image(AMI_OLD), pai_image(AMI_NEW, stack="pai-isaacsim7"))
    result = invoke(["create", "--from-image", "latest", "--dry-run"], CreateEdh(), aws)
    assert result.exit_code == cmd_image.EXIT_USAGE and "several families" in result.output
    result = invoke(["create", "--from-image", "latest", "--stack", "pai-isaacsim7", "--dry-run"], CreateEdh(), aws)
    assert result.exit_code == 0, result.output
    assert payload_lines(result, "ami_id")["ami_id"] == [AMI_NEW]


def test_create_root_size_follows_the_image_and_the_profile_maximum():
    image = pai_image(AMI_NEW, validated=True)
    image["BlockDeviceMappings"][0]["Ebs"]["VolumeSize"] = 600
    client = CreateEdh()
    result = invoke(["create", "--from-image", AMI_NEW, "--dry-run"], client, create_aws(image))
    assert result.exit_code == 0 and payload_lines(result, "root_size")["root_size"] == ["600"]
    result = invoke(["create", "--from-image", AMI_NEW, "--max-root-size", "500", "--dry-run"], client,
                    create_aws(image))
    assert result.exit_code == cmd_image.EXIT_USAGE
    assert "root size of 600 GiB exceeds the profile's maximum of 500 GiB" in result.output


# ----------------------------------------------------------------------------- create: who may run it

@pytest.mark.parametrize("args", [["--from-base", "ubuntu2404", "--dry-run"], ["--from-base", "ubuntu2404", "--yes"],
                                  ["--from-image", "latest", "--yes"]])
def test_create_refuses_a_non_admin_token_before_any_write(args):
    client, aws = CreateEdh(admin=False), create_aws(pai_image(AMI_NEW))
    result = invoke(["create", *args], client, aws)
    assert result.exit_code == cmd_image.EXIT_AUTH
    assert "refused" in result.output and "admin token" in result.output
    assert client.writes() == [] and aws.mutations() == []


def test_create_refuses_when_edh_says_the_user_is_no_admin():
    client, aws = CreateEdh(sudo=False), create_aws()
    result = invoke(["create", "--from-base", "ubuntu2404", "--yes"], client, aws)
    assert result.exit_code == cmd_image.EXIT_AUTH and "no admin (sudo) rights" in result.output
    assert client.writes() == [] and aws.mutations() == []


def test_create_with_an_unconfirmed_admin_flag_plans_but_never_writes():
    client, aws = CreateEdh(sudo=None), create_aws()       # the token may not read GET /api/ldap/sudo
    result = invoke(["create", "--from-base", "ubuntu2404", "--dry-run"], client, aws)
    assert result.exit_code == 0 and "without --dry-run would be refused" in result.output
    result = invoke(["create", "--from-base", "ubuntu2404", "--yes"], client, aws)
    assert result.exit_code == cmd_image.EXIT_AUTH and "did not confirm" in result.output
    assert client.writes() == [] and aws.mutations() == []


# ----------------------------------------------------------------------------- create: the instance sizes

def test_create_checks_the_sizes_against_the_allow_list_and_the_regions_offerings():
    aws = create_aws()
    aws.parameters[f"{CONFIG}/DCVAllowedInstances"]["Value"] = "['m7i.*', 'g6e.*']"   # no g7 on this cluster
    aws.region_offered.discard("g6e.16xlarge")
    cfg = settings(fallback_instance_types=("g6e.8xlarge", "g7.4xlarge"))
    result = invoke(["create", "--from-base", "ubuntu2404", "--dry-run", "--json"], CreateEdh(), aws, cfg)
    assert result.exit_code == 0, result.output
    data = envelope(result)["data"]
    assert data["instance_types"] == ["g6e.xlarge", "g6e.2xlarge", "g6e.4xlarge", "g6e.8xlarge"]
    reasons = {x["type"]: x["reasons"] for x in data["left_out"]}
    assert reasons["g6e.16xlarge"] == ["not offered in this Region"]
    assert reasons["g7.8xlarge"] == ["not in the cluster's allow list"]
    # A configured fallback type (g7.4xlarge) cannot use the stack, and the command says so.
    assert any("g7.4xlarge" in w and "is not in profile pai-gpu" in w for w in envelope(result)["warnings"])


@pytest.mark.parametrize("types,reason", [
    ("g5g.xlarge", "arm64, not x86_64 like the stack"),
    ("g6e.12xlarge", "4 GPUs (multi-GPU sizes need --multi-gpu)"),
    ("m7i.xlarge", "no GPU"),
    ("g6f.xlarge", "fractional GPU (PAI desktops use whole GPUs)"),
    ("g4ad.xlarge", "not an NVIDIA GPU"),
    ("g4dn.metal", "bare metal"),
    ("x9.large", "unknown in this Region (EC2 does not describe it)"),
    ("g6e.4xlarge,c7i.large", "unknown in this Region (EC2 does not describe it)"),
])
def test_create_refuses_explicit_sizes_that_fail_a_check(types, reason):
    client, aws = CreateEdh(), create_aws()
    result = invoke(["create", "--from-base", "ubuntu2404", "--instance-types", types, "--yes"], client, aws)
    assert result.exit_code == cmd_image.EXIT_USAGE, result.output
    assert "cannot be in the profile" in result.output and reason in result.output
    assert client.writes() == [] and aws.mutations() == []


def test_create_refuses_patterns_and_denied_sizes():
    client, aws = CreateEdh(), create_aws()
    result = invoke(["create", "--from-base", "ubuntu2404", "--instance-types", "g6e.*", "--yes"], client, aws)
    assert result.exit_code == cmd_image.EXIT_USAGE and "exact instance sizes only" in result.output
    result = invoke(["create", "--from-base", "ubuntu2404", "--instance-types", "g7.48xlarge", "--multi-gpu", "--yes"],
                    client, aws)
    assert result.exit_code == cmd_image.EXIT_USAGE
    assert "denied by the cluster's deny list (*.48xlarge)" in result.output
    assert client.calls[-1][0] == "GET" and client.writes() == []


def test_create_multi_gpu_adds_the_multi_gpu_sizes_the_cluster_allows():
    result = invoke(["create", "--from-base", "ubuntu2404", "--multi-gpu", "--dry-run", "--json"], CreateEdh(),
                    create_aws())
    data = envelope(result)["data"]
    assert data["instance_types"] == ["g6e.xlarge", "g6e.2xlarge", "g6e.4xlarge", "g6e.8xlarge", "g6e.12xlarge",
                                      "g6e.16xlarge", "g6e.24xlarge", "g7.2xlarge", "g7.4xlarge", "g7.8xlarge",
                                      "g7.12xlarge", "g7.24xlarge"]
    assert {x["type"] for x in data["left_out"]} == {"g6e.48xlarge", "g7.48xlarge"}      # EDH's default deny list
    assert data["checks"]["gpus"] == "one or more whole NVIDIA GPUs"
    assert any("EDH never idle-stops multi-GPU desktops" in n for n in data["notes"])


def test_create_families_choose_the_profiles_families():
    result = invoke(["create", "--from-base", "ubuntu2404", "--families", "g7", "--dry-run", "--json"], CreateEdh(),
                    create_aws())
    doc = envelope(result)
    assert doc["data"]["instance_types"] == ["g7.2xlarge", "g7.4xlarge", "g7.8xlarge"]
    assert doc["data"]["engineer_command"].endswith("--instance-type g7.2xlarge --name isaac01")
    assert any("g6e.4xlarge" in w and "is not in profile pai-gpu" in w for w in doc["warnings"])


def test_create_follows_ec2_pagination():
    aws = create_aws()
    aws.page_size = 3
    result = invoke(["create", "--from-base", "ubuntu2404", "--dry-run", "--json"], CreateEdh(), aws)
    assert envelope(result)["data"]["instance_types"] == SINGLE_GPU
    assert len(aws.ops("describe_instance_types")) == 5        # 14 sizes of g6e and g7, three per page


# ----------------------------------------------------------------------------- create: an existing profile

def test_an_existing_profile_keeps_its_sizes_and_type_options_recompute_them():
    client, aws = CreateEdh(), create_aws()
    profile_id = client.add_profile("pai-gpu", "g6e.4xlarge,g6e.8xlarge")
    client.add_stack("team-stack", "ami-1eeeeeeeeeeeeee77", profile_id)
    result = invoke(["create", "--from-base", "ubuntu2404", "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    assert client.writes() == [("POST", STACKS)]                          # the profile is kept as it is
    assert client.forms("POST", STACKS)[0]["virtual_desktop_profile_id"] == str(profile_id)
    assert "profile   pai-gpu (id %d): g6e.4xlarge, g6e.8xlarge; 3 subnet(s); max root 1000 GiB; unchanged" \
        % profile_id in result.output

    result = invoke(["create", "--from-base", "ubuntu2404", "--families", "g6e,g7", "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    assert client.writes() == [("POST", STACKS), ("PUT", PROFILES)]
    # EDH's PUT replaces every field, so all of them are sent; the admin's own description stays.
    assert client.forms("PUT", PROFILES)[0] == {"profile_id": str(profile_id),
                                                "pattern_allowed_instance_types": ",".join(SINGLE_GPU),
                                                "allowed_subnet_ids": ",".join(SUBNETS), "max_root_size": "1000",
                                                "description": "pai-gpu profile"}
    assert "profile pai-gpu is also used by team-stack" in result.output


def test_create_never_changes_edhs_default_profile():
    client = CreateEdh()
    result = invoke(["create", "--from-base", "ubuntu2404", "--profile", "default", "--yes"], client, create_aws())
    assert result.exit_code == cmd_image.EXIT_USAGE and "never changed by PAI" in result.output
    assert client.calls == []


# ----------------------------------------------------------------------------- create: subnets

def test_create_subnets_default_to_edhs_private_subnets_and_warn_when_some_are_left_out():
    client, aws = CreateEdh(), create_aws()
    result = invoke(["create", "--from-base", "ubuntu2404", "--subnets", f"{SUBNETS[0]},{SUBNETS[1]}", "--yes"],
                    client, aws)
    assert result.exit_code == 0, result.output
    assert client.forms("POST", PROFILES)[0]["allowed_subnet_ids"] == f"{SUBNETS[0]},{SUBNETS[1]}"
    assert f"leaves out EDH's private subnets {SUBNETS[2]}" in result.output
    assert "refuses the desktop when the profile does not list that subnet" in result.output


def test_create_refuses_subnets_that_are_not_edh_private_subnets():
    client, aws = CreateEdh(), create_aws()
    result = invoke(["create", "--from-base", "ubuntu2404", "--subnets", "subnet-1aaaaaaaaaaaaaa99", "--yes"],
                    client, aws)
    assert result.exit_code == cmd_image.EXIT_USAGE and "not one of EDH's private subnets" in result.output
    assert client.writes() == []


# ----------------------------------------------------------------------------- create: failures and checks

def test_create_finishes_on_a_second_run_after_a_partial_failure():
    client, aws = CreateEdh(), create_aws()
    client.fail[("POST", STACKS)] = EdhServerError(500, "Unable to add new AMI pai-ubuntu2404 to DB due to timeout")
    result = invoke(["create", "--from-base", "ubuntu2404", "--yes"], client, aws)
    assert result.exit_code == cmd_image.EXIT_EDH
    assert "EDH was changed partly: create-profile" in result.output
    doc = catalog_doc(aws, BASE_CATALOG)
    assert "pending" not in doc and doc["current"] is None              # the pending marker is removed again
    del client.fail[("POST", STACKS)]
    result = invoke(["create", "--from-base", "ubuntu2404", "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    assert [w for w in client.writes() if w == ("POST", PROFILES)] == [("POST", PROFILES)]   # created once
    assert catalog_doc(aws, BASE_CATALOG)["current"]["ami_id"] == BASE_AMI


def test_create_warns_when_edh_does_not_list_a_size_after_storing_the_profile():
    region = {n: _arch(i) for n, i in EC2_TYPES.items() if n != "g7.2xlarge"}   # EDH's own view lacks g7.2xlarge
    client = CreateEdh(edh_region=region)
    result = invoke(["create", "--from-base", "ubuntu2404", "--yes", "--json"], client, create_aws())
    assert result.exit_code == 0, result.output
    doc = envelope(result)
    assert doc["data"]["unknown_to_edh"] == ["g7.2xlarge"]
    assert any("EDH does not list g7.2xlarge" in w for w in doc["warnings"])


@pytest.mark.parametrize("args,text", [
    ([], "pass exactly one of"),
    (["--from-image", "latest", "--from-base", "ubuntu2404"], "pass exactly one of"),
    (["--from-image", "ubuntu"], "takes latest or an AMI id"),
    (["--from-base", "ubuntu2404", "--stack", "mystack"], "PAI GPU stacks are named pai-*"),
    (["--from-base", "ubuntu2404", "--families", "g6e", "--instance-types", "g6e.4xlarge"], "not both"),
    (["--from-base", "ubuntu2404", "--families", "G6E!"], "--families takes instance families"),
    (["--from-base", "ubuntu2404", "--subnets", "subnet-xyz"], "invalid subnet ids"),
    (["--from-base", "ubuntu2404", "--root-size", "900", "--max-root-size", "800"], "cannot exceed"),
    (["--from-base", "ubuntu2204"], "Invalid value for '--from-base'"),
])
def test_create_checks_its_options_before_calling_edh(args, text):
    client = CreateEdh()
    result = invoke(["create", *args], client, create_aws())
    assert result.exit_code == cmd_image.EXIT_USAGE and text in result.output
    assert client.calls == []


def test_create_help_shows_the_easy_entry_point():
    result = CliRunner().invoke(edh, ["admin", "stack", "create", "--help"], obj={})
    assert result.exit_code == 0
    for option in ("--from-image", "--from-base", "--families", "--multi-gpu", "--instance-types", "--subnets",
                   "--profile", "--dry-run", "--yes"):
        assert option in result.output
    assert "Ubuntu 24.04 x86_64" in result.output
    group = CliRunner().invoke(edh, ["admin", "stack", "--help"], obj={})
    assert "create" in group.output and "operator" not in group.output.split("Commands:")[0].lower()


def test_published_gpu_sizes_match_the_ec2_facts_the_tests_use():
    for name, item in EC2_TYPES.items():
        family, size = name.split(".", 1)
        if family in cmd_stack.PUBLISHED_GPU_SIZES:
            assert cmd_stack.PUBLISHED_GPU_SIZES[family][size] == cmd_stack.gpu_facts(item)["gpus"], name
    assert sorted(f"{f}.{s}" for f, sizes in cmd_stack.PUBLISHED_GPU_SIZES.items() for s in sizes) == \
        sorted(SINGLE_GPU + MULTI_GPU)


def test_create_json_apply_reports_the_payloads_that_were_sent():
    client, aws = CreateEdh(), create_aws()
    result = invoke(["create", "--from-base", "ubuntu2404", "--yes", "--json"], client, aws)
    assert result.exit_code == 0, result.output
    data = envelope(result)["data"]
    assert data["changed"] is True and data["dry_run"] is False
    sent = [f for m, p, _, f in client.calls if m in WRITES]
    assert [c["payload"] for c in data["edh_changes"]] == sent              # exactly what EDH received
    assert data["edh_changes"][1]["payload"]["virtual_desktop_profile_id"] == str(data["profile_id"])
    assert data["stack_id"] == next(k for k, v in client.stacks.items() if v["stack_name"] == "pai-ubuntu2404")
    assert data["unknown_to_edh"] == [] and FAKE_TOKEN not in result.output


def test_create_candidate_stack_takes_the_familys_latest_image_with_share_scope_none():
    aws = create_aws(pai_image(AMI_NEW, validated=False))
    result = invoke(["create", "--from-image", "latest", "--stack", "pai-isaacsim6-candidate", "--dry-run", "--json"],
                    CreateEdh(), aws)
    assert result.exit_code == 0, result.output
    doc = envelope(result)
    stack = doc["data"]["edh_changes"][1]["payload"]
    assert (stack["stack_name"], stack["ami_id"], stack["share_scope"]) == ("pai-isaacsim6-candidate", AMI_NEW, "none")
    assert not any("pai:validated=false" in w for w in doc["warnings"])   # unvalidated is fine for a candidate
    result = invoke(["create", "--from-image", "latest", "--dry-run"], CreateEdh(), aws)
    assert "pai:validated=false" in result.output                         # but not for the user stack


def test_create_sets_a_new_description_and_keeps_the_fixed_share_scope():
    client, aws = CreateEdh(), create_aws()
    assert invoke(["create", "--from-base", "ubuntu2404", "--yes"], client, aws).exit_code == 0
    result = invoke(["create", "--from-base", "ubuntu2404", "--description", "Ubuntu 24.04 for GPU tests",
                     "--share-scope", "cluster", "--yes"], client, aws)
    assert result.exit_code == 0, result.output
    put = client.forms("PUT", STACKS)[0]
    assert put["description"] == "Ubuntu 24.04 for GPU tests" and "share_scope" not in put
    assert "EDH cannot change it after creation" in result.output
