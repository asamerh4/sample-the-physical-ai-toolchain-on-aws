"""`pai edh desktop`: offline tests with a fake EDH client.

Fixtures in fixtures/i2/: ``live_*`` files are EDH 26.11.0 answers recorded with read-only GET calls and
sanitized; the others are written by hand from the EDH 26.11.0 handlers. Both directions are covered: the
caller's own desktops work, and everything else (another user's desktop, a reserved desktop without a
subnet, an overnight window, a missing confirmation) is refused before EDH is asked to change anything.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parent / "fixtures" / "i2"))

from i2_fakes import (  # noqa: E402 - test support next to the fixtures
    BROKER, LIST, PERMISSIONS, STATE, U1, U2, U3, U_FOREIGN, U_NEW, FakeEdh, answer, assert_absent, base_edh,
    desktops, doc, isolated, listing, make_settings, new_desktop, record_reserved, run,
)
from pai.commands import edh as edh_cmd  # noqa: E402
from pai.edh import cmd_desktop  # noqa: E402
from pai.edh.client import EdhAuthError, EdhTimeoutError, error_from_response  # noqa: E402

CREATE = "/api/dcv/virtual_desktops/create"
START = "/api/dcv/virtual_desktops/start"
STOP = "/api/dcv/virtual_desktops/stop"
DELETE = "/api/dcv/virtual_desktops/delete"
SCHEDULE = "/api/dcv/virtual_desktops/schedule"
RESIZE = "/api/dcv/virtual_desktops/resize"
CONNECTION_FILE = "/api/dcv/virtual_desktops/connection_file"
STACKS = "/api/dcv/virtual_desktops/software_stacks"
SECRETS = ("FAKE-LOCAL-ADMIN-PASSWORD", "FAKE-SESSION-TOKEN", "FAKE-DCV-AUTHTOKEN", "FAKESIGNATURE", "authToken",
           "data:image", BROKER)
pytestmark = pytest.mark.usefixtures("isolated")


def assert_no_secrets(result):
    assert_absent(result, SECRETS)


def schedule_sent(fake):
    return json.loads(fake.sent("PUT", SCHEDULE)[-1]["form"]["schedule"])


# ------------------------------------------------------------------------------------------- registration

def test_pai_help_lists_edh_and_the_desktop_commands():
    from pai import cli as pai_cli

    edh_cmd.register(pai_cli.cli)
    assert "edh" in CliRunner().invoke(pai_cli.cli, ["--help"]).stdout
    help_text = CliRunner().invoke(pai_cli.cli, ["edh", "desktop", "--help"]).stdout
    for name in ("create", "list", "show", "wait", "start", "stop", "delete", "schedule", "resize", "connect"):
        assert name in help_text
    assert "share" in CliRunner().invoke(pai_cli.cli, ["edh", "--help"]).stdout


def test_a_broken_subcommand_module_is_skipped_without_breaking_pai(monkeypatch, capsys):
    import click

    def broken(name):
        raise RuntimeError("half-written module")
    monkeypatch.setattr(edh_cmd, "_subcommand_modules", lambda: ["cmd_broken"])
    monkeypatch.setattr(edh_cmd.importlib, "import_module", broken)
    edh_cmd.register_subcommands(click.Group(name="edh"))
    assert "skipped cmd_broken: RuntimeError" in capsys.readouterr().err


def test_command_modules_do_not_import_boto3():
    code = "import sys, pai.commands.edh, pai.edh.cmd_desktop, pai.edh.cmd_share; print('boto3' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


# ------------------------------------------------------------------------------------------- list, show

def test_list_always_sends_is_active_and_prints_no_credentials():
    live_refusal = answer("live_list_missing_is_active.json")
    fake = FakeEdh().on("GET", LIST, lambda params=None, **_: (
        desktops() if (params or {}).get("is_active") in ("true", "false") else live_refusal))
    result = run(fake, "desktop", "list", "--json")
    assert result.exit_code == 0, result.stderr
    assert fake.calls[0]["params"] == {"is_active": "true"}
    data = doc(result)
    assert data["ok"] and data["command"] == "desktop.list"
    rows = {d["name"]: d for d in data["data"]["desktops"]}
    assert rows["isaac01"]["availability"] == "workday"
    assert rows["isaac01"]["schedule"]["window"] == "08:00-19:00"
    assert rows["review01"]["availability"] == "on-demand"
    for row in rows.values():
        assert not {"connection_string", "session_token", "broker_session_id", "url"} & set(row)
    assert_no_secrets(result)


def test_list_shows_reserved_desktops_from_the_local_record():
    record_reserved()
    result = run(base_edh(), "desktop", "list", "--json")
    rows = {d["name"]: d for d in doc(result)["data"]["desktops"]}
    assert rows["pinned01"]["availability"] == "reserved"
    assert rows["pinned01"]["reserved"]["capacity_reservation_id"] == "cr-example"


def test_list_text_table_and_inactive_query():
    result = run(base_edh(), "desktop", "list")
    assert result.stdout.splitlines()[0].split()[:3] == ["NAME", "STATE", "TYPE"]
    assert "isaac01" in result.stdout and "workday 08:00-19:00 UTC" in result.stdout
    fake = FakeEdh().on("GET", LIST, answer("live_list_inactive.json"))
    result = run(fake, "desktop", "list", "--inactive")
    assert result.exit_code == 0 and fake.calls[0]["params"] == {"is_active": "false"}


def test_live_list_answer_for_a_user_without_desktops():
    fake = FakeEdh().on("GET", LIST, answer("live_list_active.json"))
    result = run(fake, "desktop", "list", "--json")
    assert result.exit_code == 0 and doc(result)["data"] == {"desktops": []}


def test_show_reads_live_state_for_the_users_own_desktop():
    fake = base_edh({U1: "running"})
    result = run(fake, "desktop", "show", "isaac01", "--json")
    assert result.exit_code == 0
    view = doc(result)["data"]
    assert view["uuid"] == U1 and view["state"] == "running" and view["ssm_ping"] == "Online"
    assert view["next_steps"][0] == "pai edh desktop connect isaac01"
    assert fake.sent("GET", STATE)[0]["params"] == {"session_uuid": U1}
    assert_no_secrets(result)


def test_unknown_name_exit_4_and_ambiguous_name_exit_2():
    result = run(base_edh(), "desktop", "show", "nosuch")
    assert result.exit_code == 4 and "no active desktop named 'nosuch'" in result.stderr
    twin = new_desktop(name="isaac01")
    fake = base_edh()
    fake.on("GET", LIST, listing(extra=twin))
    result = run(fake, "desktop", "show", "isaac01")
    assert result.exit_code == 2 and "--uuid" in result.stderr


@pytest.mark.parametrize("args", [
    ["start", "--yes"], ["stop", "--yes"], ["delete", "--yes"], ["schedule", "on-demand", "--yes"],
    ["resize", "--instance-type", "g6e.8xlarge", "--yes"], ["connect"], ["show"], ["wait"],
])
def test_another_users_desktop_is_refused_before_any_other_call(args):
    fake = base_edh()
    result = run(fake, "desktop", args[0], "--uuid", U_FOREIGN, *args[1:])
    assert result.exit_code == 4
    assert "not one of your active desktops" in result.stderr
    assert [c["path"] for c in fake.calls] == [LIST]  # no session_state, no write, no connection file


def test_edh_saying_the_session_is_gone_is_a_clean_not_found():
    fake = base_edh()
    fake.on("PUT", START, answer("start_not_found.json"))
    result = run(fake, "desktop", "start", "review01", "--yes")
    assert result.exit_code == 4
    assert "no longer lists this desktop" in result.stderr and "Traceback" not in result.stderr


# ------------------------------------------------------------------------------------------- create

def create_edh(after=None):
    fake = base_edh()
    fake.on("GET", LIST, desktops(), listing(extra=after or new_desktop()))
    fake.on("POST", CREATE, answer("create_ok.json"))
    fake.on("PUT", SCHEDULE, "Your virtual desktop schedule has been updated")
    return fake


def test_create_workday_default_sends_console_and_the_explicit_schedule():
    fake = create_edh()
    result = run(fake, "desktop", "create", "--name", "isaac02", "--yes", "--json")
    assert result.exit_code == 0, result.stderr
    form = fake.sent("POST", CREATE)[0]["form"]
    assert form["session_name"] == "isaac02" and form["session_type"] == "console"
    assert form["software_stack_id"] == "21" and form["project"] == "pai" and form["instance_type"] == "g6e.4xlarge"
    assert form["subnet_id"] == "auto" and form["spot"] == "false" and form["hibernate"] == "false"
    assert "on_behalf_of" not in form and "capacity_reservation_id" not in form
    days = schedule_sent(fake)
    assert fake.sent("PUT", SCHEDULE)[0]["form"]["session_uuid"] == U_NEW
    assert [days[d] for d in ("monday", "friday")] == [{"start": 480, "stop": 1140}] * 2
    assert days["saturday"] == days["sunday"] == {"start": 0, "stop": 0}
    data = doc(result)["data"]
    assert data["uuid"] == U_NEW and data["availability"] == "workday" and data["created"] is True
    assert len(fake.sent("POST")) == 1
    assert_no_secrets(result)


def test_create_on_demand_and_custom_workday_window():
    fake = create_edh()
    assert run(fake, "desktop", "create", "isaac02", "--availability", "on-demand", "--yes").exit_code == 0
    assert all(v == {"start": 0, "stop": 0} for v in schedule_sent(fake).values())
    fake = create_edh()
    assert run(fake, "desktop", "create", "isaac02", "--window", "07:30-18:00", "--yes").exit_code == 0
    assert schedule_sent(fake)["wednesday"] == {"start": 450, "stop": 1080}


def test_create_and_start_show_the_price_from_the_aws_price_list(monkeypatch):
    asked = []

    def price(instance_type, region, settings, **kwargs):
        asked.append((instance_type, region))
        return cmd_desktop._pricing.PriceQuote(3.00424, "aws-price-list", instance_type, region)

    monkeypatch.setattr(cmd_desktop._pricing, "quote", price)
    result = run(create_edh(), "desktop", "create", "isaac02", "--yes", "--json",
                 settings=make_settings(region="eu-west-1"))
    assert result.exit_code == 0, result.stderr
    assert "$3.00/h" in result.stderr and "231 h a month" in result.stderr
    assert doc(result)["data"]["price"] == {"amount": 3.00424, "currency": "USD", "basis": "on-demand",
                                            "per": "hour", "instance_type": "g6e.4xlarge",
                                            "source": "aws-price-list"}
    assert asked == [("g6e.4xlarge", "eu-west-1")]
    fake = base_edh()
    fake.on("PUT", START, "Desktop is starting")
    result = run(fake, "desktop", "start", "review01", "--yes", "--json")
    assert result.exit_code == 0, result.stderr
    assert doc(result)["data"]["price"]["amount"] == pytest.approx(3.00424)


def test_create_without_aws_credentials_prices_through_edh():
    # No AWS credentials (the hermetic setup), so the price comes from EDH's pricing endpoint with the token.
    cases = json.loads((Path(__file__).parent / "fixtures" / "c3" / "edh_pricing.json").read_text())["cases"]
    fake = create_edh()
    fake.on("GET", "/api/cost_management/pricing", cases["pricing_ok"]["response"]["body"]["message"])
    result = run(fake, "desktop", "create", "isaac02", "--yes", "--json")
    assert result.exit_code == 0, result.stderr
    price = doc(result)["data"]["price"]
    assert price["source"] == "edh" and price["amount"] == pytest.approx(3.00424) and price["per"] == "hour"
    [asked] = [c for c in fake.calls if c["path"] == "/api/cost_management/pricing"]
    assert asked["method"] == "GET"
    assert asked["params"] == {"instance_type": "g6e.4xlarge", "vcpus": 16, "wall_time": "01:00:00"}
    specs = [c for c in fake.calls if c["path"] == "/api/dcv/virtual_desktops/instance_type_specs"]
    assert len(specs) == 1, "vcpus comes from create's own spec lookup, not from a second call"
    assert "EDH pricing" in result.stderr


def test_create_without_aws_credentials_warns_about_the_price_and_continues():
    # The hermetic test setup has no AWS session, as on a laptop without AWS credentials.
    fake = create_edh()
    result = run(fake, "desktop", "create", "isaac02", "--yes", "--json")
    assert result.exit_code == 0, result.stderr
    envelope = doc(result)
    assert any("no price estimate for g6e.4xlarge" in w for w in envelope["warnings"])
    assert "price" not in envelope["data"] and len(fake.sent("POST", CREATE)) == 1


def test_create_uses_the_configured_workday_window():
    fake = create_edh()
    result = run(fake, "desktop", "create", "isaac02", "--yes", settings=make_settings(workday_window=(420, 1200)))
    assert result.exit_code == 0 and schedule_sent(fake)["monday"] == {"start": 420, "stop": 1200}


def test_create_reserved_without_subnet_is_refused_locally():
    fake = create_edh()
    settings = make_settings(reserved={"capacity_reservation_id": "cr-example", "instance_type": "g6e.4xlarge"})
    result = run(fake, "desktop", "create", "isaac02", "--availability", "reserved", "--yes", settings=settings)
    assert result.exit_code == 2
    assert "edh.reserved.subnetId" in result.stderr and "capacityReservationId" not in result.stderr
    assert fake.calls == []


def test_create_reserved_sends_the_reservation_and_subnet_and_records_it():
    ends = (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    reserved = {"capacity_reservation_id": "cr-example", "subnet_id": "subnet-example2",
                "instance_type": "g6e.4xlarge", "ends_at": ends}
    fake = create_edh(after=new_desktop(itype="g6e.4xlarge"))
    result = run(fake, "desktop", "create", "isaac02", "--availability", "reserved", "--yes", "--json",
                 settings=make_settings(reserved=reserved))
    assert result.exit_code == 0, result.stderr
    form = fake.sent("POST", CREATE)[0]["form"]
    assert form["capacity_reservation_id"] == "cr-example" and form["subnet_id"] == "subnet-example2"
    assert form["instance_type"] == "g6e.4xlarge"
    assert all(v == {"start": 0, "stop": 0} for v in schedule_sent(fake).values())
    envelope = doc(result)
    assert envelope["data"]["availability"] == "reserved"
    assert any("ends" in w for w in envelope["warnings"])  # the reservation ends within a week
    path = Path(os.environ["PAI_EDH_STATE_DIR"]) / "edh-test1.desktops.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text())["desktops"][U_NEW]["availability"] == "reserved"


def test_create_reserved_refuses_an_ended_reservation_and_another_type():
    ended = {"capacity_reservation_id": "cr-example", "subnet_id": "subnet-example2",
             "instance_type": "g6e.4xlarge", "ends_at": "2020-01-01T00:00:00Z"}
    fake = create_edh()
    result = run(fake, "desktop", "create", "isaac02", "--availability", "reserved", "--yes",
                 settings=make_settings(reserved=ended))
    assert result.exit_code == 2 and "ended" in result.stderr and fake.writes() == []
    current = dict(ended, ends_at="2099-01-01T00:00:00Z")
    result = run(fake, "desktop", "create", "isaac02", "--availability", "reserved", "--instance-type",
                 "g6e.8xlarge", "--yes", settings=make_settings(reserved=current))
    assert result.exit_code == 2 and "holds g6e.4xlarge" in result.stderr and fake.writes() == []


def test_create_refuses_names_edh_would_change():
    fake = create_edh()
    result = run(fake, "desktop", "create", "--name", "isaac-02", "--yes")
    assert result.exit_code == 2 and "isaac02" in result.stderr and fake.calls == []


def test_create_refuses_duplicates_and_if_not_exists_returns_the_desktop():
    fake = create_edh()
    result = run(fake, "desktop", "create", "isaac01", "--yes")
    assert result.exit_code == 8 and fake.writes() == []
    result = run(fake, "desktop", "create", "isaac01", "--if-not-exists", "--yes", "--json")
    assert result.exit_code == 0 and doc(result)["data"]["created"] is False and fake.writes() == []


@pytest.mark.parametrize("args, message", [
    (["--instance-type", "g6e.12xlarge"], "4 GPUs"),
    (["--instance-type", "g6.4xlarge"], "not allowed by stack"),
    (["--disk", "100"], "at least 512 GiB"),
    (["--disk", "2000"], "at most 1000 GiB"),
    (["--project", "other"], "cannot use stack"),
    (["--window", "22:00-06:00"], "overnight"),
    (["--availability", "on-demand", "--window", "08:00-12:00"], "applies to workday"),
])
def test_create_validates_locally_before_posting(args, message):
    fake = create_edh()
    result = run(fake, "desktop", "create", "isaac02", *args, "--yes")
    assert result.exit_code == 2, result.stderr
    assert message in result.stderr
    assert fake.writes() == []


def test_create_needs_yes_without_a_terminal():
    fake = create_edh()
    result = run(fake, "desktop", "create", "isaac02")
    assert result.exit_code == 2 and "--yes" in result.stderr and fake.writes() == []


def test_create_stops_at_edhs_desktop_limit():
    extra = [dict(new_desktop(name=f"extra{i}"), session_uuid=f"00000000-0000-4000-8000-0000000000e{i}")
             for i in range(1, 3)]
    items = desktops()
    for raw in extra:
        items[raw["session_uuid"]] = raw
    fake = create_edh()
    fake.on("GET", LIST, items)
    result = run(fake, "desktop", "create", "isaac02", "--yes")
    assert result.exit_code == 8 and "limit" in result.stderr and fake.writes() == []


def test_live_instance_specs_carry_what_the_single_gpu_rule_reads():
    specs = answer("live_instance_type_specs.json")
    assert set(specs) == {"g6e.4xlarge", "g6.4xlarge", "g7.8xlarge"}
    for itype, spec in specs.items():
        assert {"vcpu", "gpu", "gpu_frac", "arch"} <= set(spec)
        assert cmd_desktop.single_gpu_problem(itype, spec) is None   # one whole GPU each
    assert cmd_desktop.single_gpu_problem("x", dict(specs["g7.8xlarge"], gpu=4)) is not None


def test_create_schedule_failure_exits_5_with_the_new_desktop():
    fake = create_edh()
    fake.on("PUT", SCHEDULE, error_from_response(500, {"success": False, "message": "database is locked"}))
    result = run(fake, "desktop", "create", "isaac02", "--yes", "--json")
    assert result.exit_code == 5
    envelope = doc(result)
    assert envelope["ok"] is False and envelope["error"]["stage"] == "schedule"
    assert envelope["data"]["desktop"]["uuid"] == U_NEW


def test_create_never_retries_the_post_and_looks_the_desktop_up_after_no_reply():
    fake = create_edh()
    fake.on("POST", CREATE, EdhTimeoutError(None, "EDH did not answer within 30 s"))
    result = run(fake, "desktop", "create", "isaac02", "--yes", "--json")
    assert result.exit_code == 0 and len(fake.sent("POST", CREATE)) == 1
    assert doc(result)["data"]["uuid"] == U_NEW


def test_create_capacity_refusal_exits_5_without_retrying():
    fake = create_edh()
    fake.on("POST", CREATE, error_from_response(500, {"success": False, "message": (
        "Unable to Launch Desktop x (owner: jdoe): Unable to provision the Virtual Desktop because the available"
        " AWS capacity in the selected subnet is insufficient. Try again later or choose a different subnet")}))
    result = run(fake, "desktop", "create", "isaac02", "--yes")
    assert result.exit_code == 5 and "capacity" in result.stderr and len(fake.sent("POST")) == 1


def test_create_resolves_stack_names_by_architecture_with_live_stack_records():
    live_stacks = list(answer("live_software_stacks.json").values())  # same record shape as the per-user view
    fake = create_edh()
    fake.on("GET", PERMISSIONS, {"user": "jdoe", "software_stacks": live_stacks})
    result = run(fake, "desktop", "create", "isaac02", "--stack", "Ubuntu 24.04", "--project", "default",
                 "--instance-type", "g6e.4xlarge", "--yes", settings=make_settings(project=None))
    assert result.exit_code == 0, result.stderr
    assert fake.sent("POST", CREATE)[0]["form"]["software_stack_id"] == "16"   # x86_64, not the arm64 twin
    assert "not linked to an AWS budget" in result.stderr


def stack_record(stack_id, name, types=("g6e.4xlarge", "g6e.8xlarge"), projects=("pai",), arch="x86_64"):
    """One entry of EDH's per-user stack view (GET /api/user/resources_permissions)."""
    return {"id": stack_id, "stack_name": name, "ami_arch": arch, "allowed_projects": list(projects),
            "allowed_aws_budgets": ["pai-desktops"], "ami_root_disk_size": 512,
            "profile": {"allowed_instance_types": json.dumps({arch: list(types)}), "max_root_size": 1000}}


def unconfigured():
    return make_settings(software_stack_id=None)  # the committed config.json leaves edh.softwareStackId empty


def test_create_needs_no_stack_setting_when_one_stack_fits():
    fake = create_edh()  # the user may launch exactly one stack (id 21)
    result = run(fake, "desktop", "create", "--name", "isaac02", "--yes", "--json", settings=unconfigured())
    assert result.exit_code == 0, result.stderr
    assert fake.sent("POST", CREATE)[0]["form"]["software_stack_id"] == "21"
    assert "Software stack PAI Isaac Sim 6 (id 21)" in result.stderr


@pytest.mark.parametrize("stacks, expected", [
    # The PAI desktop stack wins among several that fit; the lite stack does not allow g6e types anyway.
    ([stack_record(31, "pai-isaacsim6"), stack_record(32, "pai-isaacsim6-candidate"),
      stack_record(33, "pai-isaacsim6-lite", types=("g6.4xlarge",)), stack_record(34, "Ubuntu 24.04")], "31"),
    # Else the one pai- stack.
    ([stack_record(35, "pai-isaacsim7"), stack_record(34, "Ubuntu 24.04")], "35"),
    # Stacks of other projects or architectures do not count.
    ([stack_record(36, "pai-isaacsim6", projects=("other",)), stack_record(37, "Rocky 9"),
      stack_record(38, "Ubuntu 24.04 arm", arch="arm64")], "37"),
])
def test_create_picks_the_pai_stack_among_several(stacks, expected):
    fake = create_edh()
    fake.on("GET", PERMISSIONS, {"user": "jdoe", "software_stacks": stacks})
    result = run(fake, "desktop", "create", "isaac02", "--yes", settings=unconfigured())
    assert result.exit_code == 0, result.stderr
    assert fake.sent("POST", CREATE)[0]["form"]["software_stack_id"] == expected


def test_create_never_guesses_between_stacks_and_lists_them():
    def two_stacks():
        fake = create_edh()
        fake.on("GET", PERMISSIONS, {"user": "jdoe", "software_stacks": [stack_record(41, "Ubuntu 24.04"),
                                                                       stack_record(42, "Rocky 9")]})
        return fake

    fake = two_stacks()
    result = run(fake, "desktop", "create", "isaac02", "--yes", settings=unconfigured())
    assert result.exit_code == 2 and "2 software stacks fit" in result.stderr
    assert "Ubuntu 24.04 (id 41)" in result.stderr and "Rocky 9 (id 42)" in result.stderr
    assert "pai config set edh.softwareStackId" in result.stderr and fake.writes() == []
    fake = two_stacks()
    chosen = run(fake, "desktop", "create", "isaac02", "--stack", "42", "--yes", settings=unconfigured())
    assert chosen.exit_code == 0 and fake.sent("POST", CREATE)[0]["form"]["software_stack_id"] == "42"


def test_create_without_a_fitting_stack_says_which_ones_exist():
    fake = create_edh()
    fake.on("GET", PERMISSIONS, {"user": "jdoe", "software_stacks": [
        stack_record(33, "pai-isaacsim6-lite", types=("g6.4xlarge",))]})
    result = run(fake, "desktop", "create", "isaac02", "--yes", settings=unconfigured())
    assert result.exit_code == 4 and "allows g6e.4xlarge" in result.stderr
    assert "pai-isaacsim6-lite (id 33)" in result.stderr and fake.writes() == []


def test_create_without_a_stack_setting_or_edhs_stack_view_asks_for_the_id():
    fake = create_edh()
    fake.on("GET", PERMISSIONS, answer("live_resources_permissions_500.json"))
    result = run(fake, "desktop", "create", "isaac02", "--yes", settings=unconfigured())
    assert result.exit_code == 2 and "--stack" in result.stderr and fake.writes() == []


def test_create_without_edhs_stack_view_needs_a_numeric_stack_and_never_asks_admin_endpoints():
    refused = answer("live_resources_permissions_500.json")  # live: the token lacks a sub-call EDH makes
    fake = create_edh()
    fake.on("GET", PERMISSIONS, refused)
    result = run(fake, "desktop", "create", "isaac02", "--stack", "PAI Isaac Sim 6", "--yes")
    assert result.exit_code == 2 and "numeric stack id" in result.stderr and fake.writes() == []
    fake = create_edh()
    fake.on("GET", PERMISSIONS, refused)
    result = run(fake, "desktop", "create", "isaac02", "--stack", "21", "--yes")
    assert result.exit_code == 0 and fake.sent("POST", CREATE)[0]["form"]["software_stack_id"] == "21"
    assert "checked by EDH only" in result.stderr
    assert all(c["path"] != STACKS for c in fake.calls)


# ------------------------------------------------------------------------------------------- start, fallback

def capacity_edh(second_start=None):
    fake = base_edh()
    fake.on("PUT", START, answer("start_insufficient_capacity.json"), second_start or "Your virtual desktop is starting")
    fake.on("PUT", RESIZE, "Your virtual desktop has been updated")
    return fake


def test_start_is_a_no_op_when_running_and_a_conflict_while_pending():
    fake = base_edh()
    result = run(fake, "desktop", "start", "isaac01", "--yes")
    assert result.exit_code == 0 and "already running" in result.stdout and fake.writes() == []
    result = run(base_edh({U2: "pending"}), "desktop", "start", "review01", "--yes")
    assert result.exit_code == 8


def test_start_capacity_fallback_resizes_once_to_the_next_allowed_type():
    fake = capacity_edh()
    result = run(fake, "desktop", "start", "review01", "--yes", "--json")
    assert result.exit_code == 0, result.stderr
    assert [(c["method"], c["path"]) for c in fake.writes()] == [("PUT", START), ("PUT", RESIZE), ("PUT", START)]
    assert fake.sent("PUT", RESIZE)[0]["form"] == {"session_uuid": U2, "instance_type": "g6e.8xlarge"}
    data = doc(result)["data"]
    assert data["resized_from"] == "g6e.4xlarge" and data["instance_type"] == "g6e.8xlarge"


def test_start_fallback_retries_only_once():
    fake = capacity_edh(second_start=answer("start_insufficient_capacity.json"))
    result = run(fake, "desktop", "start", "review01", "--yes")
    assert result.exit_code == 5 and "failed again" in result.stderr
    assert len(fake.sent("PUT", START)) == 2 and len(fake.sent("PUT", RESIZE)) == 1


def test_start_fallback_is_offered_interactively_and_can_be_declined(monkeypatch):
    monkeypatch.setattr(cmd_desktop, "_interactive", lambda: True)
    fake = capacity_edh()
    result = run(fake, "desktop", "start", "review01", input="y\nn\n")
    assert result.exit_code == 1 and fake.sent("PUT", RESIZE) == []
    fake = capacity_edh()
    result = run(fake, "desktop", "start", "review01", input="y\ny\n")
    assert result.exit_code == 0 and len(fake.sent("PUT", RESIZE)) == 1


@pytest.mark.parametrize("case", ["reserved", "no-fallback", "not-in-profile"])
def test_start_fallback_never_resizes_reserved_or_unconfigured_desktops(case):
    fake = capacity_edh()
    settings = make_settings()
    args = ["desktop", "start", "review01", "--yes"]
    if case == "reserved":
        record_reserved(U2, "review01")
    elif case == "no-fallback":
        args.append("--no-fallback")
    else:
        settings = make_settings(fallback_instance_types=("g6.8xlarge",))
    result = run(fake, *args, settings=settings)
    assert result.exit_code == 5 and "no capacity" in result.stderr
    assert fake.sent("PUT", RESIZE) == [] and len(fake.sent("PUT", START)) == 1


class FakeEc2:
    """The caller's own EC2 reads (DescribeInstances, DescribeCapacityReservations); records every call."""

    def __init__(self, pinned=None, seats=None, fail=None):
        self.pinned, self.seats, self.fail, self.calls = pinned, seats, fail, []

    def describe_instances(self, InstanceIds):
        self.calls.append(("describe_instances", InstanceIds))
        if self.fail:
            raise self.fail
        spec = ({"CapacityReservationPreference": "capacity-reservations-only",
                 "CapacityReservationTarget": {"CapacityReservationId": "cr-1aaaaaaaaaaaaaaa1"}} if self.pinned
                else {"CapacityReservationPreference": "open"})
        return {"Reservations": [{"Instances": [{"InstanceId": InstanceIds[0],
                                                  "CapacityReservationSpecification": spec}]}]}

    def describe_capacity_reservations(self, CapacityReservationIds):
        self.calls.append(("describe_capacity_reservations", CapacityReservationIds))
        if self.fail:
            raise self.fail
        total, available = self.seats
        return {"CapacityReservations": [{"CapacityReservationId": CapacityReservationIds[0], "State": "active",
                                          "TotalInstanceCount": total, "AvailableInstanceCount": available}]}


class FakeAwsSession:
    """EC2 only; any other service (the Price List API) is unavailable, so prices come from nowhere."""

    def __init__(self, ec2):
        self.ec2 = ec2

    def client(self, name, **kwargs):
        if name != "ec2":
            raise RuntimeError(f"{name} is not available in this test")
        return self.ec2


def with_aws(monkeypatch, ec2):
    from pai.edh import pricing

    monkeypatch.setattr(pricing, "aws_session", lambda *args, **kwargs: FakeAwsSession(ec2))
    return ec2


RESERVATION_REFUSAL = error_from_response(500, {"success": False, "message": (
    f"Unable to Restart Desktop {U3} (owner: jdoe):  Unable to start instance due to An error occurred "
    "(ReservationCapacityExceeded) when calling the StartInstances operation: Insufficient capacity in the "
    "targeted Capacity Reservation. (Request ID: 00000000-0000-4000-8000-000000000e02)")})


def test_a_reservation_refusal_never_resizes_a_desktop_this_computer_has_no_record_of():
    # Created on another computer: no local record, and edh.reserved names the same type or nothing at all.
    for settings in (make_settings(), make_settings(reserved={"instance_type": "g6e.4xlarge"})):
        fake = base_edh()
        fake.on("PUT", START, RESERVATION_REFUSAL)
        fake.on("PUT", RESIZE, "Your virtual desktop has been updated")
        result = run(fake, "desktop", "start", "pinned01", "--yes", settings=settings)
        assert result.exit_code == 5 and "never resized" in result.stderr, result.stderr
        assert fake.sent("PUT", RESIZE) == [] and len(fake.sent("PUT", START)) == 1


def test_a_desktop_that_may_be_reserved_is_not_resized_even_with_yes():
    fake = capacity_edh()  # review01 has the reservation's type, and this computer has no record of it
    result = run(fake, "desktop", "start", "review01", "--yes",
                 settings=make_settings(reserved={"instance_type": "g6e.4xlarge"}))
    assert result.exit_code == 5 and "may be pinned" in result.stderr
    assert "pai edh desktop resize review01 --instance-type <type>" in result.stderr
    assert fake.sent("PUT", RESIZE) == [] and len(fake.sent("PUT", START)) == 1


@pytest.mark.parametrize("pinned, resized", [(True, False), (False, True)])
def test_the_fallback_asks_ec2_whether_the_desktop_is_pinned(monkeypatch, pinned, resized):
    ec2 = with_aws(monkeypatch, FakeEc2(pinned=pinned))
    fake = capacity_edh()
    result = run(fake, "desktop", "start", "review01", "--yes",
                 settings=make_settings(reserved={"instance_type": "g6e.4xlarge"}))
    assert ("describe_instances", [desktops()[U2]["instance_id"]]) in ec2.calls
    assert bool(fake.sent("PUT", RESIZE)) is resized
    assert result.exit_code == (0 if resized else 5), result.stderr


def test_resize_refuses_a_desktop_that_ec2_reports_as_pinned(monkeypatch):
    with_aws(monkeypatch, FakeEc2(pinned=True))
    fake = base_edh()
    result = run(fake, "desktop", "resize", "review01", "--instance-type", "g6e.8xlarge", "--yes")
    assert result.exit_code == 2 and "reserved" in result.stderr and fake.writes() == []


def reserved_settings(**changes):
    reserved = {"capacity_reservation_id": "cr-1aaaaaaaaaaaaaaa1", "subnet_id": "subnet-example2",
                "instance_type": "g6e.4xlarge", "ends_at": "2099-01-01T00:00:00Z"}
    reserved.update(changes)
    return make_settings(reserved=reserved)


def test_create_reserved_shows_the_seat_use_of_the_reservation(monkeypatch):
    ec2 = with_aws(monkeypatch, FakeEc2(seats=(2, 1)))
    fake = create_edh()
    result = run(fake, "desktop", "create", "isaac02", "--availability", "reserved", "--yes", "--json",
                 settings=reserved_settings())
    assert result.exit_code == 0, result.stderr
    assert "Reservation cr-1aaaaaaaaaaaaaaa1: 1 of 2 seats in use" in result.stderr
    assert ("describe_capacity_reservations", ["cr-1aaaaaaaaaaaaaaa1"]) in ec2.calls
    seats = doc(result)["data"]["reservation_seats"]
    assert (seats["total"], seats["available"], seats["in_use"], seats["source"]) == (2, 1, 1, "aws")


def test_create_reserved_warns_without_a_free_seat_and_when_pinned_desktops_reach_the_seats(monkeypatch):
    with_aws(monkeypatch, FakeEc2(seats=(1, 0)))
    cmd_desktop.DesktopRecords(make_settings()).put(U3, {"availability": "reserved", "name": "pinned01",
                                                         "capacity_reservation_id": "cr-1aaaaaaaaaaaaaaa1"})
    fake = create_edh()
    result = run(fake, "desktop", "create", "isaac02", "--availability", "reserved", "--yes", "--json",
                 settings=reserved_settings())
    assert result.exit_code == 0, result.stderr
    warnings = " ".join(doc(result)["warnings"])
    assert "no free seat" in warnings and "already records 1 reserved desktop" in warnings


def test_create_reserved_without_aws_shows_what_this_computer_records():
    record_reserved()  # pinned01, reservation cr-example
    fake = create_edh()
    result = run(fake, "desktop", "create", "isaac02", "--availability", "reserved", "--yes", "--json",
                 settings=make_settings(reserved={"capacity_reservation_id": "cr-example",
                                                  "subnet_id": "subnet-example2", "instance_type": "g6e.4xlarge"}))
    assert result.exit_code == 0, result.stderr
    assert "seat use unknown" in result.stderr and "this computer records 1 reserved desktop(s)" in result.stderr
    assert "other computers and users are not counted" in result.stderr
    assert doc(result)["data"]["reservation_seats"]["source"] == "local"


def test_start_wait_treats_a_fall_back_to_stopped_as_a_failure():
    fake = base_edh()
    fake.on("PUT", START, "Your virtual desktop is starting")
    sequence = iter(["stopped", "pending", "stopped"])
    fake.on("GET", STATE, lambda params=None, **_: {params["session_uuid"]: {"state": next(sequence)}})
    result = run(fake, "desktop", "start", "review01", "--wait", "--yes")
    assert result.exit_code == 5 and "back to stopped" in result.stderr


# ------------------------------------------------------------------------------------------- stop, delete

def test_stop_is_a_no_op_when_stopped_and_warns_about_workday_restarts():
    fake = base_edh()
    assert run(fake, "desktop", "stop", "review01", "--yes").exit_code == 0 and fake.writes() == []
    fake.on("PUT", STOP, "Your virtual desktop is stopping")
    result = run(fake, "desktop", "stop", "isaac01", "--yes")
    assert result.exit_code == 0 and fake.sent("PUT", STOP)[0]["form"] == {"session_uuid": U1}
    assert "starts it again inside the window" in result.stderr


def test_delete_asks_first_and_sends_the_uuid_in_the_body(monkeypatch):
    fake = base_edh()
    fake.on("DELETE", DELETE, "Desktop deleted")
    result = run(fake, "desktop", "delete", "review01")
    assert result.exit_code == 2 and fake.writes() == []
    monkeypatch.setattr(cmd_desktop, "_interactive", lambda: True)
    result = run(fake, "desktop", "delete", "review01", input="n\n")
    assert result.exit_code == 1 and fake.writes() == []
    assert "home directory" in result.stderr
    record_reserved(U2, "review01")
    result = run(fake, "desktop", "delete", "review01", input="y\n")
    assert result.exit_code == 0 and fake.sent("DELETE", DELETE)[0]["form"] == {"session_uuid": U2}
    assert cmd_desktop.DesktopRecords(make_settings()).get(U2) is None


# ------------------------------------------------------------------------------------------- schedule, resize

def test_schedule_without_a_preset_is_read_only():
    fake = base_edh()
    result = run(fake, "desktop", "schedule", "isaac01", "--json")
    assert result.exit_code == 0 and fake.writes() == []
    assert doc(result)["data"]["schedule"]["preset"] == "workday"


def test_schedule_sets_presets_and_windows_in_cluster_time():
    fake = base_edh()
    fake.on("PUT", SCHEDULE, "Your virtual desktop schedule has been updated")
    result = run(fake, "desktop", "schedule", "isaac01", "--window", "07:00-18:00", "--yes", "--json")
    assert result.exit_code == 0
    days = schedule_sent(fake)
    assert set(days) == {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"}
    assert days["thursday"] == {"start": 420, "stop": 1080} and days["sunday"] == {"start": 0, "stop": 0}
    assert run(fake, "desktop", "schedule", "isaac01", "on-demand", "--yes").exit_code == 0
    assert all(v == {"start": 0, "stop": 0} for v in schedule_sent(fake).values())
    before = len(fake.writes())
    assert run(fake, "desktop", "schedule", "review01", "on-demand", "--yes").exit_code == 0
    assert len(fake.writes()) == before  # unchanged: nothing sent


@pytest.mark.parametrize("window", ["22:00-06:00", "19:00-08:00", "12:00-12:00", "8-19", "25:00-26:00"])
def test_schedule_refuses_overnight_and_malformed_windows(window):
    fake = base_edh()
    result = run(fake, "desktop", "schedule", "isaac01", "--window", window, "--yes")
    assert result.exit_code == 2 and fake.calls == []


def test_resize_only_stopped_profile_types_and_never_reserved():
    fake = base_edh()
    fake.on("PUT", RESIZE, "Your virtual desktop has been updated")
    assert run(fake, "desktop", "resize", "isaac01", "--instance-type", "g6e.8xlarge", "--yes").exit_code == 8
    result = run(fake, "desktop", "resize", "review01", "--instance-type", "m7i.4xlarge", "--yes")
    assert result.exit_code == 2 and "not allowed" in result.stderr
    result = run(fake, "desktop", "resize", "review01", "--instance-type", "g6e.12xlarge", "--yes")
    assert result.exit_code == 2 and "at most one GPU" in result.stderr
    assert fake.writes() == []
    record_reserved()
    result = run(fake, "desktop", "resize", "pinned01", "--instance-type", "g6e.8xlarge", "--yes")
    assert result.exit_code == 2 and "reserved" in result.stderr and fake.writes() == []
    result = run(fake, "desktop", "resize", "review01", "--instance-type", "g6e.8xlarge", "--yes", "--json")
    assert result.exit_code == 0 and doc(result)["data"]["to"] == "g6e.8xlarge"
    assert fake.sent("PUT", RESIZE)[0]["form"] == {"session_uuid": U2, "instance_type": "g6e.8xlarge"}


# ------------------------------------------------------------------------------------------- wait

def test_wait_follows_a_successor_session():
    fake = base_edh()
    answers = iter([{U2: {"state": "pending"}}, {U2: {"state": "running", "current_session_uuid": U_NEW}}])
    fake.on("GET", STATE, lambda params=None, **_: next(answers))
    result = run(fake, "desktop", "wait", "review01", "--json")
    assert result.exit_code == 0 and doc(result)["data"]["desktop"]["uuid"] == U_NEW


def test_wait_times_out_with_exit_6_and_polls_no_faster_than_15s(isolated):
    fake = base_edh({U2: "pending"})
    result = run(fake, "desktop", "wait", "review01", "--timeout", "60s", "--interval", "5s")
    assert result.exit_code == 6 and "raised to 15s" in result.stderr
    assert len(fake.sent("GET", STATE)) == 5 and isolated.t == 60


# ------------------------------------------------------------------------------------------- connect

@pytest.fixture
def viewer(monkeypatch):
    seen = {}

    def launch(argv, path):
        seen.update(argv=argv, mode=stat.S_IMODE(path.stat().st_mode), text=path.read_text(), path=path,
                    dir_mode=stat.S_IMODE(path.parent.stat().st_mode))
    monkeypatch.setattr(cmd_desktop, "launch_viewer", launch)
    return seen


def connect_edh(text=None):
    fake = base_edh()
    fake.on("GET", CONNECTION_FILE, text or answer("connection_file.dcv.json"))
    return fake


def test_connect_writes_a_private_hardened_file_hands_it_over_and_deletes_it(viewer):
    fake = connect_edh()
    result = run(fake, "desktop", "connect", "isaac01", "--viewer", "dcvviewer --fullscreen", "--json")
    assert result.exit_code == 0, result.stderr
    assert viewer["argv"] == ["dcvviewer", "--fullscreen", str(viewer["path"])]  # an argv list, never a shell
    assert viewer["mode"] == 0o600 and viewer["dir_mode"] == 0o700
    assert "certificatevalidationpolicy=ask-user" in viewer["text"]
    assert "accept-untrusted" not in viewer["text"] and "authtoken=" in viewer["text"]
    assert not viewer["path"].exists() and doc(result)["data"]["file_deleted"] is True
    assert fake.sent("GET", CONNECTION_FILE)[0]["params"] == {"session_uuid": U1}  # never an owner
    assert_no_secrets(result)


def test_connect_default_launcher_is_the_os_handler(viewer):
    assert run(connect_edh(), "desktop", "connect", "isaac01").exit_code == 0
    assert viewer["argv"][0] in ("open", "xdg-open") and viewer["argv"][-1] == str(viewer["path"])


def test_connect_never_lowers_the_certificate_policy_and_can_pin_the_host(viewer, monkeypatch):
    strict = answer("connection_file.dcv.json").replace("accept-untrusted", "strict")
    monkeypatch.setenv("PAI_EDH_DCV_HOST", "dcv.internal.example.com")
    assert run(connect_edh(strict), "desktop", "connect", "isaac01", "--cert-policy", "ask-user").exit_code == 0
    assert "certificatevalidationpolicy=strict" in viewer["text"]
    assert "host=dcv.internal.example.com" in viewer["text"]


@pytest.mark.parametrize("line, policy, expected", [
    ("certificatevalidationpolicy=accept-untrusted", "ask-user", "ask-user"),
    ("certificatevalidationpolicy=accept-untrusted", "strict", "strict"),
    ("certificatevalidationpolicy=accept-untrusted", "unchanged", "accept-untrusted"),
    ("certificatevalidationpolicy=strict", "ask-user", "strict"),
    ("certificatevalidationpolicy=something-else", "unchanged", "ask-user"),
    ("", "ask-user", "ask-user"),
])
def test_certificate_policy_is_only_ever_raised(line, policy, expected):
    text = cmd_desktop.harden_dcv(f"[version]\nformat=1.0\n[connect]\nhost=dcv.example.com\n{line}\n", policy)
    assert [ln for ln in text.splitlines() if ln.startswith("certificatevalidationpolicy=")] == [
        f"certificatevalidationpolicy={expected}"]
    with pytest.raises(cmd_desktop.Exit):
        cmd_desktop.harden_dcv("[version]\n[connect]\n" + "x" * 20000, policy)


def test_connect_needs_a_running_desktop_and_a_real_connection_file(viewer):
    fake = connect_edh()
    result = run(fake, "desktop", "connect", "review01")
    assert result.exit_code == 8 and "start review01" in result.stderr and fake.sent("GET", CONNECTION_FILE) == []
    result = run(connect_edh("<html>login</html>"), "desktop", "connect", "isaac01")
    assert result.exit_code == 5 and not viewer


def test_connect_deletes_the_file_when_interrupted(monkeypatch, tmp_path):
    def launch(argv, path):
        raise KeyboardInterrupt
    monkeypatch.setattr(cmd_desktop, "launch_viewer", launch)
    result = CliRunner().invoke(edh_cmd.edh_group, ["desktop", "connect", "isaac01"],
                                obj={"settings": make_settings(), "client": connect_edh()})
    assert result.exit_code != 0
    assert list((tmp_path / "cache" / "pai" / "edh" / "dcv").glob("*.dcv")) == []


def test_connect_sweeps_stale_connection_files(viewer, tmp_path):
    cache = tmp_path / "cache" / "pai" / "edh" / "dcv"
    cache.mkdir(parents=True, mode=0o700)
    stale = cache / "old-12345678.dcv"
    stale.write_text("[version]\n")
    os.utime(stale, (time.time() - 3600, time.time() - 3600))
    assert run(connect_edh(), "desktop", "connect", "isaac01").exit_code == 0
    assert not stale.exists()


def test_connect_portal_prints_the_url_without_calling_edh():
    fake = FakeEdh()
    result = run(fake, "desktop", "connect", "--portal")
    assert result.exit_code == 0 and result.stdout.strip() == "https://edh.example.com/virtual_desktops"
    assert fake.calls == []


# ------------------------------------------------------------------------------------------- errors

def test_edh_errors_keep_the_request_id_and_auth_errors_exit_3():
    fake = base_edh()
    fake.on("PUT", START, error_from_response(500, {"success": False, "message": (
        "Unable to Restart Desktop x (owner: jdoe): database unavailable "
        "(Request ID: 00000000-0000-4000-8000-000000000e09)")}))
    result = run(fake, "desktop", "start", "review01", "--yes", "--json")
    assert result.exit_code == 5
    error = doc(result)["error"]
    assert error["edh_request_id"] == "00000000-0000-4000-8000-000000000e09" and error["edh_status"] == 500
    fake = FakeEdh().on("GET", LIST, EdhAuthError(401, "Not authorized"))
    result = run(fake, "desktop", "list")
    assert result.exit_code == 3 and "pai edh login" in result.stderr


def edh_default_record(stack_id, name, base_os, arch="x86_64"):
    """A stack that EDH's installer seeded, in the shape of EDH's per-user stack view."""
    record = stack_record(stack_id, name, arch=arch)
    record.update(created_by="SOCA_DEFAULT_INSTALLER", ami_base_os=base_os, share_scope="cluster")
    return record


def test_create_asks_for_the_stack_when_several_pai_gpu_stacks_fit():
    fake = create_edh()
    fake.on("GET", PERMISSIONS, {"user": "jdoe", "software_stacks": [
        stack_record(51, "pai-isaacsim6"), stack_record(52, "pai-ubuntu2404"),
        edh_default_record(16, "Ubuntu 24.04", "ubuntu2404")]})
    result = run(fake, "desktop", "create", "isaac02", "--yes", settings=unconfigured())
    assert result.exit_code == 2 and "2 PAI GPU stacks fit" in result.stderr
    assert "pai-isaacsim6 (id 51)" in result.stderr and "pai-ubuntu2404 (id 52)" in result.stderr
    assert fake.writes() == []


def test_create_without_a_pai_stack_uses_edhs_default_ubuntu_2404_stack():
    fake = create_edh()
    fake.on("GET", PERMISSIONS, {"user": "jdoe", "software_stacks": [
        edh_default_record(15, "Ubuntu 22.04", "ubuntu2204"), edh_default_record(16, "Ubuntu 24.04", "ubuntu2404"),
        edh_default_record(8, "Ubuntu 24.04", "ubuntu2404", arch="arm64"),
        stack_record(32, "pai-isaacsim6-candidate")]})
    result = run(fake, "desktop", "create", "isaac02", "--yes", settings=unconfigured())
    assert result.exit_code == 0, result.stderr
    assert fake.sent("POST", CREATE)[0]["form"]["software_stack_id"] == "16"
    assert "Software stack Ubuntu 24.04 (id 16)" in result.stderr


# --------------------------------------------------------------------------------------------------- create --install

def test_create_install_options_need_install_and_nothing_is_created():
    fake = create_edh()
    for extra in (["--addons", "ros2"], ["--smoke"], ["--accept-eula"]):
        result = run(fake, "desktop", "create", "isaac02", *extra, "--yes", "--json")
        assert result.exit_code == 2 and "need --install" in doc(result)["error"]["message"]
    assert fake.sent("POST") == []


def test_create_install_refuses_before_the_create_when_the_software_is_not_deployed(monkeypatch):
    from pai.edh import cmd_install

    def not_deployed(run, **kwargs):
        raise cmd_install.InstallExit(cmd_install.EXIT_NOT_FOUND, cmd_install.NOT_DEPLOYED, kind="not-deployed")

    monkeypatch.setattr(cmd_install.CreateInstall, "prepare", classmethod(lambda cls, run, **kw: not_deployed(run)))
    fake = create_edh()
    result = run(fake, "desktop", "create", "isaac02", "--install", "--yes", "--json")
    assert result.exit_code == 4 and "not deployed" in doc(result)["error"]["message"]
    assert fake.sent("POST") == [], "nothing is created when the installation could not start"


class _Installer:
    def __init__(self):
        self.after = None

    def disk_default(self, stack):  # like CreateInstall: 200 GiB, at least the stack's own root size
        return max(200, (stack or {}).get("root_size_gb") or 0)

    def after_create(self, raw, view, lines):
        self.after = (raw, dict(view))
        view["install"] = {"result": "ok"}
        return view, lines + ["Installed the PAI software"]


def test_create_install_takes_the_install_disk_default_and_keeps_an_explicit_disk(monkeypatch):
    from pai.edh import cmd_install

    installer = _Installer()
    monkeypatch.setattr(cmd_install.CreateInstall, "prepare", classmethod(lambda cls, run, **kw: installer))
    fake = create_edh()
    result = run(fake, "desktop", "create", "isaac02", "--install", "--yes", "--json")
    assert result.exit_code == 0, (result.stdout, result.stderr)
    assert fake.sent("POST", CREATE)[0]["form"].get("disk_size") in ("512", 512)  # the stack's minimum here
    assert installer.after is not None and doc(result)["data"]["install"] == {"result": "ok"}
    fake = create_edh()
    result = run(fake, "desktop", "create", "isaac02", "--install", "--disk", "600", "--yes", "--json")
    assert result.exit_code == 0, result.stderr
    assert fake.sent("POST", CREATE)[0]["form"].get("disk_size") in ("600", 600)
