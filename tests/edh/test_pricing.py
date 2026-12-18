"""`pai.edh.pricing`: On-Demand list prices, shared by desktops and Batch jobs.

The AWS Price List API comes first when there are AWS credentials; otherwise EDH's pricing endpoint is asked with
``instance_type``, ``vcpus`` (from EDH's instance type specs) and ``wall_time``. Any failure of either source
means "unknown": nothing raises, nothing is guessed, and callers warn and continue.

Offline: the AWS session is a stub, and EDH is the conftest's TLS stand-in answering with the sanitized shapes
of a live EDH 26.11.0 (``fixtures/c3/edh_pricing.json``) through the real ``EdhClient``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from pai.edh import pricing
from pai.edh.client import EdhClient, HEADER_TOKEN, HEADER_USER
from pai.edh.config import EdhSettings

PRODUCT = {"terms": {"OnDemand": {"T": {"priceDimensions": {"D": {"pricePerUnit": {"USD": "3.0042400000"}}}}}}}
C3 = Path(__file__).resolve().parent / "fixtures" / "c3"
EDH = json.loads((C3 / "edh_pricing.json").read_text(encoding="utf-8"))["cases"]
AWS = json.loads((C3 / "aws_discovery.json").read_text(encoding="utf-8"))


class ClientError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": "synthetic"}}


class FakePricing:
    def __init__(self, reply=None, error=None):
        self.reply, self.error, self.calls = reply, error, []

    def get_products(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.reply


class FakeSession:
    def __init__(self, client, region_name=None):
        self._client, self.region_name, self.clients = client, region_name, []

    def client(self, name, region_name=None):
        self.clients.append((name, region_name))
        return self._client


def settings(**changes):
    values = dict(cluster_id="edh-test1", endpoint="https://edh.example.com", user="jdoe")
    values.update(changes)
    return EdhSettings(**values)


def serve(stub, specs="specs_ok", price="pricing_ok"):
    """Answer the two EDH paths with recorded cases (None: the path is not routed, so EDH answers 404)."""
    for path, case in ((pricing.EDH_SPECS_PATH, specs), (pricing.EDH_PRICING_PATH, price)):
        if case is not None:
            reply = EDH[case]["response"] if isinstance(case, str) else case
            stub.route("GET", path, status=reply["status"], body=reply["body"], content_type=reply["content_type"])
    return stub


def asked(stub):
    return [(r.method, r.path, r.query) for r in stub.requests]


# ---------------------------------------------------------------------------------------------------------
# Source 1: the AWS Price List API
# ---------------------------------------------------------------------------------------------------------

def test_price_list_answers_are_parsed():
    assert pricing.price_from_price_list([json.dumps(PRODUCT)]) == pytest.approx(3.00424)
    assert pricing.price_from_price_list([PRODUCT]) == pytest.approx(3.00424)
    zero = {"terms": {"OnDemand": {"T": {"priceDimensions": {"D": {"pricePerUnit": {"USD": "0.0000000000"}}}}}}}
    assert pricing.price_from_price_list([json.dumps(zero), json.dumps(PRODUCT)]) == pytest.approx(3.00424)
    assert pricing.price_from_price_list([]) is None and pricing.price_from_price_list(None) is None
    assert pricing.price_from_price_list(["not json", {"terms": {}}]) is None


def test_the_on_demand_term_is_used_not_the_reserved_one():
    answer = AWS["price_list_get_products"]
    assert pricing.price_from_price_list(answer["PriceList"]) == pytest.approx(3.00424)
    found = pricing.quote("g6e.4xlarge", "eu-west-1", settings(), session=FakeSession(FakePricing(answer)))
    assert found == pricing.PriceQuote(pytest.approx(3.00424), pricing.SOURCE_PRICE_LIST, "g6e.4xlarge", "eu-west-1")


def test_the_price_is_queried_for_the_instances_region_through_the_price_list_endpoint():
    api = FakePricing({"PriceList": [json.dumps(PRODUCT)]})
    session = FakeSession(api)
    usd = pricing.hourly_price_usd("g6e.4xlarge", "eu-west-1", settings(), session=session)
    assert usd == pytest.approx(3.00424)
    assert session.clients == [("pricing", pricing.PRICE_LIST_ENDPOINT_REGION)]
    filters = {f["Field"]: f["Value"] for f in api.calls[0]["Filters"]}
    assert filters["instanceType"] == "g6e.4xlarge" and filters["regionCode"] == "eu-west-1"
    assert filters["operatingSystem"] == "Linux" and filters["tenancy"] == "Shared"
    assert api.calls[0]["ServiceCode"] == "AmazonEC2"


def test_the_price_list_endpoint_follows_the_partition():
    api = FakePricing({"PriceList": [json.dumps(PRODUCT)]})
    session = FakeSession(api)
    assert pricing.hourly_price_usd("g6e.4xlarge", "cn-north-1", settings(), session=session) == pytest.approx(3.00424)
    assert session.clients == [("pricing", pricing.PRICE_LIST_ENDPOINT_REGION_CN)]
    reasons, session = [], FakeSession(FakePricing({"PriceList": [json.dumps(PRODUCT)]}))
    assert pricing.quote("g6e.4xlarge", "us-gov-west-1", settings(), session=session, reasons=reasons) is None
    assert session.clients == [] and reasons == ["AWS Price List API: not offered for us-gov-west-1"]


def test_without_a_region_the_sessions_own_region_is_used_and_nothing_is_guessed():
    api = FakePricing({"PriceList": [json.dumps(PRODUCT)]})
    assert pricing.hourly_price_usd("g6e.4xlarge", None, settings(),
                                    session=FakeSession(api, region_name="ap-south-1")) == pytest.approx(3.00424)
    assert {f["Field"]: f["Value"] for f in api.calls[0]["Filters"]}["regionCode"] == "ap-south-1"
    api, reasons = FakePricing({"PriceList": [json.dumps(PRODUCT)]}), []
    assert pricing.hourly_price_usd("g6e.4xlarge", None, settings(), session=FakeSession(api), reasons=reasons) is None
    assert api.calls == [] and reasons == ["AWS Price List API: no AWS Region (set edh.region)"]


def test_no_credentials_or_an_api_failure_means_unknown(monkeypatch):
    monkeypatch.setattr(pricing, "aws_session", lambda settings, region=None: None)
    reasons = []
    assert pricing.hourly_price_usd("g6e.4xlarge", "eu-west-1", settings(), reasons=reasons) is None
    assert reasons == ["AWS Price List API: no AWS credentials"]
    failing = FakeSession(FakePricing(error=ClientError("AccessDeniedException")))
    reasons = []
    assert pricing.hourly_price_usd("g6e.4xlarge", "eu-west-1", settings(), session=failing, reasons=reasons) is None
    assert reasons == ["AWS Price List API: AccessDeniedException"]
    assert pricing.hourly_price_usd("", "eu-west-1", settings(), session=failing) is None
    empty = FakeSession(FakePricing({"PriceList": []}))
    assert pricing.hourly_price_usd("g6e.4xlarge", "eu-west-1", settings(), session=empty) is None


# ---------------------------------------------------------------------------------------------------------
# Source 2: EDH's pricing endpoint
# ---------------------------------------------------------------------------------------------------------

def test_without_aws_credentials_edh_prices_with_all_three_parameters(edh_server, edh_client, edh_kit):
    serve(edh_server)
    reasons = []
    found = pricing.quote("g6e.4xlarge", "eu-west-1", edh_client.settings, client=edh_client, reasons=reasons)
    assert found == pricing.PriceQuote(pytest.approx(3.00424), pricing.SOURCE_EDH, "g6e.4xlarge", None)
    assert reasons == ["AWS Price List API: no AWS credentials"]
    assert asked(edh_server) == [("GET", pricing.EDH_SPECS_PATH, EDH["specs_ok"]["request"]["params"]),
                                 ("GET", pricing.EDH_PRICING_PATH, EDH["pricing_ok"]["request"]["params"])]
    for request in edh_server.requests:
        assert request.headers[HEADER_USER.lower()] == edh_kit.USER
        assert request.headers[HEADER_TOKEN.lower()] == edh_kit.TOKEN, "the caller's own scoped token"
    assert found.view() == {"amount": 3.00424, "currency": "USD", "basis": "on-demand", "per": "hour",
                            "instance_type": "g6e.4xlarge", "source": "edh"}
    assert "EDH pricing" in pricing.describe(found, "workday", (480, 1140))
    assert "$694 a month" in pricing.describe(found, "workday", (480, 1140))


def test_the_rounded_rate_is_used_when_the_raw_price_is_missing(edh_server, edh_client):
    body = json.loads(json.dumps(EDH["pricing_ok"]["response"]["body"]))
    del body["message"]["compute"]["ondemand"]
    serve(edh_server, price={"status": 200, "body": body, "content_type": "application/json"})
    assert pricing.hourly_price_usd("g6e.4xlarge", None, None, client=edh_client) == pytest.approx(3.004)


def test_the_price_list_comes_first_and_edh_is_not_asked(edh_server, edh_client):
    serve(edh_server)
    session = FakeSession(FakePricing({"PriceList": [json.dumps(PRODUCT)]}))
    found = pricing.quote("g6e.4xlarge", "eu-west-1", edh_client.settings, session=session, client=edh_client)
    assert found.source == pricing.SOURCE_PRICE_LIST and edh_server.requests == []


def test_an_aws_failure_falls_back_to_edh(edh_server, edh_client):
    serve(edh_server)
    session = FakeSession(FakePricing(error=ClientError("AccessDeniedException")))
    reasons = []
    found = pricing.quote("g6e.4xlarge", "eu-west-1", edh_client.settings, session=session, client=edh_client,
                          reasons=reasons)
    assert found.source == pricing.SOURCE_EDH and reasons == ["AWS Price List API: AccessDeniedException"]


def test_a_known_vcpu_count_saves_the_spec_lookup(edh_server, edh_client):
    serve(edh_server, specs=None)
    assert pricing.hourly_price_usd("g6e.4xlarge", None, None, client=edh_client, vcpus=16) == pytest.approx(3.00424)
    assert asked(edh_server) == [("GET", pricing.EDH_PRICING_PATH, EDH["pricing_ok"]["request"]["params"])]


def test_edh_is_not_asked_without_a_vcpu_count(edh_server, edh_client):
    serve(edh_server, specs="specs_unknown_type")
    reasons = []
    assert pricing.quote("zz9.large", None, None, client=edh_client, reasons=reasons) is None
    assert [r.path for r in edh_server.requests] == [pricing.EDH_SPECS_PATH], "no pricing call that answers 500"
    assert reasons[-1] == "EDH instance type specs: no vCPU count for zz9.large"
    serve(edh_server)  # an unusable vcpus argument falls back to the spec lookup
    edh_server.requests.clear()
    assert pricing.quote("g6e.4xlarge", None, None, client=edh_client, vcpus="lots") is not None
    assert [r.path for r in edh_server.requests] == [pricing.EDH_SPECS_PATH, pricing.EDH_PRICING_PATH]


@pytest.mark.parametrize("case, reason", [
    ("pricing_out_of_scope", "EDH pricing: refused for this token (HTTP 401)"),
    ("pricing_unknown_type", "EDH pricing: HTTP 500: Unable to describe_instance zz9.large"),
    ("pricing_invalid_wall_time", "EDH pricing: HTTP 500: wall_time must use HH:MM:SS format"),
    ("pricing_without_vcpus", "EDH pricing: HTTP 500: Internal Server Error"),
])
def test_every_edh_error_means_unknown(edh_server, edh_client, edh_kit, case, reason):
    serve(edh_server, price=case)
    reasons = []
    assert pricing.quote("g6e.4xlarge", None, None, client=edh_client, reasons=reasons) is None
    assert reasons[-1].startswith(reason)
    assert "Request ID" not in reasons[-1] and edh_kit.TOKEN not in " ".join(reasons)
    assert pricing.unknown_warning("g6e.4xlarge", reasons).startswith("no price estimate for g6e.4xlarge (")


@pytest.mark.parametrize("reply", [
    {"status": 200, "body": {"success": True, "message": {"compute": {"ondemand": 9.9, "instance_type": "g7.4xlarge"}}},
     "content_type": "application/json"},
    {"status": 200, "body": {"success": False, "message": "Unable to retrieve price"}, "content_type": "application/json"},
    {"status": 200, "body": {"success": True, "message": {"compute": {"ondemand": 0, "on_demand_hourly_rate": "n/a"}}},
     "content_type": "application/json"},
    {"status": 200, "body": "<html>login</html>", "content_type": "text/html"},
    {"status": 302, "body": "", "content_type": "text/html"},
])
def test_answers_without_a_usable_price_mean_unknown(edh_server, edh_client, reply):
    serve(edh_server, price=reply)
    assert pricing.quote("g6e.4xlarge", None, None, client=edh_client) is None


def test_an_unknown_path_or_an_unreachable_edh_means_unknown(edh_server, edh_client, edh_kit, edh_certs):
    serve(edh_server, price=None)  # the plain-text 404 of a path EDH does not know
    assert pricing.quote("g6e.4xlarge", None, None, client=edh_client) is None
    settings_down = edh_kit.make_settings("https://127.0.0.1:9", tls_pin_sha256=edh_certs.default_pin)
    down = EdhClient(settings_down, edh_client.store, auto_renew=False, sleep=lambda seconds: None)
    reasons = []
    assert pricing.quote("g6e.4xlarge", None, None, client=down, reasons=reasons) is None
    assert reasons[-1].startswith("EDH instance type specs: ")


def test_edh_calls_are_bounded_where_the_client_allows_it():
    class Timed:
        def __init__(self):
            self.calls = []

        def request(self, method, path, params=None, *, timeout=None):
            self.calls.append((path, timeout))
            if path == pricing.EDH_SPECS_PATH:
                return {"g6e.4xlarge": {"vcpu": 16}}
            return {"compute": {"ondemand": 3.00424, "instance_type": "g6e.4xlarge"}}

    class Plain:
        def __init__(self):
            self.calls = []

        def request(self, method, path, params=None, json=None, form=None):
            self.calls.append((path, params))
            return {"g6e.4xlarge": {"vcpu": 16}} if path == pricing.EDH_SPECS_PATH else \
                {"compute": {"ondemand": 3.00424}}

    timed, plain = Timed(), Plain()
    assert pricing.hourly_price_usd("g6e.4xlarge", None, None, client=timed) == pytest.approx(3.00424)
    assert {timeout for _, timeout in timed.calls} == {pricing.EDH_TIMEOUT}
    assert pricing.hourly_price_usd("g6e.4xlarge", None, None, client=plain) == pytest.approx(3.00424)
    assert plain.calls[1] == (pricing.EDH_PRICING_PATH, {"instance_type": "g6e.4xlarge", "vcpus": 16,
                                                         "wall_time": pricing.EDH_WALL_TIME})


def test_nothing_is_asked_for_something_that_is_not_an_instance_type(edh_server, edh_client):
    serve(edh_server)
    session = FakeSession(FakePricing({"PriceList": [json.dumps(PRODUCT)]}))
    reasons = []
    for value in ("g6e.4xlarge&vcpus=1", "../admin", "G6E", None, ""):
        assert pricing.quote(value, "eu-west-1", None, session=session, client=edh_client, reasons=reasons) is None
    assert session.clients == [] and edh_server.requests == []
    assert pricing.edh_quote("g6e.4xlarge", None, reasons=reasons) is None
    assert reasons[-1] == "EDH pricing: not asked (no EDH session)"


# ---------------------------------------------------------------------------------------------------------
# What callers show
# ---------------------------------------------------------------------------------------------------------

def test_monthly_estimates_follow_the_availability_option():
    assert pricing.monthly_hours("workday") == 231  # 11 h on about 21 weekdays a month
    assert pricing.monthly_hours("workday", (540, 1020)) == 168
    assert pricing.monthly_hours("reserved") == 730 and pricing.monthly_hours("on-demand") is None
    line = pricing.describe(3.00424, "workday", (480, 1140))
    assert "$3.00/h" in line and "231 h a month" in line and "$694 a month" in line
    assert "AWS Price List API" in line
    assert "730 h a month" in pricing.describe(3.0, "reserved")
    assert "hours it runs" in pricing.describe(3.0, "on-demand")
    assert pricing.describe(None, "workday") is None


def test_the_unknown_price_warning_names_the_reasons_and_continues():
    text = pricing.unknown_warning("g6e.4xlarge", ["AWS Price List API: no AWS credentials",
                                                   "EDH pricing: refused for this token (HTTP 401)"])
    assert text == ("no price estimate for g6e.4xlarge (AWS Price List API: no AWS credentials; EDH pricing: "
                    "refused for this token (HTTP 401)); continuing without it")
    assert pricing.unknown_warning("g6e.4xlarge") == "no price estimate for g6e.4xlarge; continuing without it"


def test_importing_pricing_does_not_load_boto3():
    import subprocess

    probe = "import sys, pai.edh.pricing, pai.edh.cmd_desktop, pai.edh.cmd_batch; print('boto3' in sys.modules)"
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "False"
