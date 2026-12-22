"""Hourly On-Demand prices for EDH desktops and Batch front-door jobs.

Two sources, tried in this order (``quote``):

1. **AWS Price List API**, signed with the caller's own AWS credentials (SigV4 through the default credential
   chain, or ``edh.awsProfile``), when there are credentials and a Region. The Region is the instance's: the
   ``region`` argument, else the AWS session's own Region. No price is ever looked up for a guessed Region.
2. **EDH's pricing endpoint** (``GET /api/cost_management/pricing``) with the caller's EDH token, whenever the
   first source gives no price (no AWS credentials, no Region, an AWS error or no price) and the caller passes
   its ``EdhClient``. EDH 26.11.0 needs all three parameters ``instance_type``, ``vcpus`` and ``wall_time``
   (without ``vcpus`` it answers HTTP 500). ``vcpus`` comes from ``GET /api/dcv/virtual_desktops/instance_type_specs``
   unless the caller already knows it, and ``wall_time`` is one hour: with the instance's own vCPU count EDH
   prices one instance for one hour, so its on-demand rate is the hourly price. EDH prices for its own Region,
   which is the Region its desktops and front-door jobs run in. The token's scope must allow both GET paths.
   Both calls are reads; they wait at most ``EDH_TIMEOUT`` seconds each.

When neither source answers, the price is unknown (``None``): callers warn (``unknown_warning``) and continue.
Nothing here raises for a missing price. Callers may pass a ``reasons`` list to learn why (short, redacted texts
without secrets).

Prices are list prices for On-Demand Linux, without discounts, storage or data transfer. They are estimates for
a confirmation prompt, not a bill.

``boto3`` is imported only when a price is requested, which keeps ``pai --help`` fast.
"""

from __future__ import annotations

import inspect
import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("pai.edh")

# The Price List API is served from a few Regions only, and its answers cover every Region of the partition.
# These are the API's own endpoints, not deployment Regions: the price returned is for the Region passed to
# ``quote``. The AWS GovCloud (US) partition has no Price List API.
PRICE_LIST_ENDPOINT_REGION = "us-east-1"          # partition aws
PRICE_LIST_ENDPOINT_REGION_CN = "cn-northwest-1"  # partition aws-cn
_NO_PRICE_LIST = ("us-gov-", "us-iso")

SOURCE_PRICE_LIST = "aws-price-list"
SOURCE_EDH = "edh"
SOURCE_LABELS = {SOURCE_PRICE_LIST: "AWS Price List API", SOURCE_EDH: "EDH pricing"}

EDH_PRICING_PATH = "/api/cost_management/pricing"
EDH_SPECS_PATH = "/api/dcv/virtual_desktops/instance_type_specs"
EDH_WALL_TIME = "01:00:00"  # one hour: EDH's estimate for it is the hourly price
EDH_TIMEOUT = 10.0          # seconds per EDH call: a price is advisory and must not hold up a prompt
MAX_VCPUS = 1000  # the largest vcpus value EDH's pricing endpoint documents

# Billed hours a month for each availability option (workday hold: the window on about 21 weekdays a month;
# reserved: the reservation runs around the clock, used or not).
WORKDAYS_PER_MONTH = 21
HOURS_PER_MONTH = 730

_FILTERS = (("operatingSystem", "Linux"), ("tenancy", "Shared"), ("preInstalledSw", "NA"),
            ("capacitystatus", "Used"), ("licenseModel", "No License required"))
_INSTANCE_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9-]*\.[a-z0-9]+$")


@dataclass(frozen=True)
class PriceQuote:
    """An hourly On-Demand Linux list price in USD, and where it came from."""

    usd: float
    source: str           # SOURCE_PRICE_LIST or SOURCE_EDH
    instance_type: str
    region: str | None = None  # the Region priced; None when EDH priced for its own Region

    def view(self) -> dict:
        """The ``price`` object of the JSON output."""
        return {"amount": round(float(self.usd), 5), "currency": "USD", "basis": "on-demand", "per": "hour",
                "instance_type": self.instance_type, "source": self.source}


def _note(reasons: list | None, text: str) -> None:
    from pai.edh.credentials import redact  # lazy: keeps this module light

    text = redact(text)
    log.debug("price: %s", text)
    if reasons is not None:
        reasons.append(text)


def unknown_warning(instance_type: str, reasons: list | None = None) -> str:
    """The warning for a price that no source gave, with the reasons when known; the command continues."""
    detail = f" ({'; '.join(str(r) for r in reasons)})" if reasons else ""
    return f"no price estimate for {instance_type}{detail}; continuing without it"


def _positive(value: Any) -> float | None:
    """A finite price above zero, else None (booleans, text, NaN and infinity are not prices)."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _vcpus(value: Any) -> int | None:
    """A whole vCPU count from 1 to MAX_VCPUS (an int, or digits as text), else None."""
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value.isdigit():
            return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if 1 <= number <= MAX_VCPUS else None


def _aws_error(exc: BaseException) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = (response.get("Error") or {}).get("Code")
        if code:
            return str(code)
    return type(exc).__name__


def _edh_error(exc: BaseException) -> str:
    status = getattr(exc, "status", None)
    if status in (401, 403):
        return f"refused for this token (HTTP {status})"
    message = str(getattr(exc, "message", None) or exc or type(exc).__name__)
    message = re.sub(r"\s*\(Request ID:[^)]*\)\s*", " ", message).strip()
    if len(message) > 160:
        message = message[:157] + "..."
    return f"HTTP {status}: {message}" if status else message


# ---------------------------------------------------------------------------------------------------------
# Source 1: the AWS Price List API
# ---------------------------------------------------------------------------------------------------------

def aws_session(settings: Any, region: str | None = None):
    """A boto3 session with the caller's own AWS credentials, or None when there are none."""
    try:
        import boto3  # lazy: keeps `pai --help` fast

        session = boto3.session.Session(profile_name=getattr(settings, "aws_profile", None) or None,
                                        region_name=region or getattr(settings, "region", None) or None)
        return session if session.get_credentials() is not None else None
    except Exception:  # noqa: BLE001 - missing profile, broken AWS config: treated as "no credentials"
        return None


def price_list_endpoint(region: str) -> str | None:
    """The Region of the Price List API endpoint that prices ``region``, or None where the API is not offered."""
    if region.startswith("cn-"):
        return PRICE_LIST_ENDPOINT_REGION_CN
    if region.startswith(_NO_PRICE_LIST):
        return None
    return PRICE_LIST_ENDPOINT_REGION


def price_from_price_list(price_list: Any) -> float | None:
    """The first positive On-Demand USD price in a ``GetProducts`` answer's ``PriceList``."""
    for item in price_list or []:
        try:
            product = json.loads(item) if isinstance(item, str) else item
        except ValueError:
            continue
        terms = (product or {}).get("terms") if isinstance(product, dict) else None
        for term in ((terms or {}).get("OnDemand") or {}).values():
            for dimension in ((term or {}).get("priceDimensions") or {}).values():
                usd = _positive(((dimension or {}).get("pricePerUnit") or {}).get("USD"))
                if usd is not None:
                    return usd
    return None


def price_list_quote(instance_type: str, region: str | None, settings: Any, *, session: Any = None,
                     reasons: list | None = None) -> PriceQuote | None:
    """The price from the AWS Price List API, or None (no credentials, no Region, an error, no price)."""
    session = session if session is not None else aws_session(settings, region)
    if session is None:
        _note(reasons, "AWS Price List API: no AWS credentials")
        return None
    region = region or getattr(session, "region_name", None)
    if not region:
        _note(reasons, "AWS Price List API: no AWS Region (set edh.region)")
        return None
    endpoint = price_list_endpoint(str(region))
    if endpoint is None:
        _note(reasons, f"AWS Price List API: not offered for {region}")
        return None
    try:
        client = session.client("pricing", region_name=endpoint)
        reply = client.get_products(
            ServiceCode="AmazonEC2",
            Filters=[{"Type": "TERM_MATCH", "Field": name, "Value": value}
                     for name, value in (("instanceType", instance_type), ("regionCode", region), *_FILTERS)],
            MaxResults=10,
        )
    except Exception as exc:  # noqa: BLE001 - a price is advisory; any failure means "unknown"
        _note(reasons, f"AWS Price List API: {_aws_error(exc)}")
        return None
    usd = price_from_price_list((reply or {}).get("PriceList") if isinstance(reply, dict) else None)
    if usd is None:
        _note(reasons, f"AWS Price List API: no On-Demand Linux price for {instance_type} in {region}")
        return None
    return PriceQuote(usd, SOURCE_PRICE_LIST, instance_type, region)


# ---------------------------------------------------------------------------------------------------------
# Source 2: EDH's pricing endpoint
# ---------------------------------------------------------------------------------------------------------

def _edh_get(client: Any, path: str, params: dict) -> Any:
    """GET through the caller's EDH client, bounded by EDH_TIMEOUT where the client takes a per-call timeout."""
    try:
        parameters = inspect.signature(client.request).parameters
    except (TypeError, ValueError):
        parameters = {}
    bounded = "timeout" in parameters or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())
    if bounded:
        return client.request("GET", path, params=params, timeout=EDH_TIMEOUT)
    return client.request("GET", path, params=params)


def vcpus_from_edh(client: Any, instance_type: str, *, reasons: list | None = None) -> int | None:
    """The instance type's vCPU count from EDH (``instance_type_specs``), or None."""
    try:
        message = _edh_get(client, EDH_SPECS_PATH, {"instance_types": instance_type})
    except Exception as exc:  # noqa: BLE001 - advisory: no vCPU count means no EDH price
        _note(reasons, f"EDH instance type specs: {_edh_error(exc)}")
        return None
    spec = message.get(instance_type) if isinstance(message, dict) else None
    vcpus = _vcpus(spec.get("vcpu")) if isinstance(spec, dict) else None
    if vcpus is None:
        _note(reasons, f"EDH instance type specs: no vCPU count for {instance_type}")
    return vcpus


def price_from_edh(message: Any, instance_type: str | None = None) -> float | None:
    """The hourly On-Demand price in an answer of EDH's pricing endpoint (``compute.ondemand``, else the rounded
    ``compute.on_demand_hourly_rate``), or None. An answer for another instance type is not used."""
    compute = message.get("compute") if isinstance(message, dict) else None
    if not isinstance(compute, dict):
        return None
    if instance_type and compute.get("instance_type") not in (None, instance_type):
        return None
    return _positive(compute.get("ondemand")) or _positive(compute.get("on_demand_hourly_rate"))


def edh_quote(instance_type: str, client: Any, *, vcpus: Any = None,
              reasons: list | None = None) -> PriceQuote | None:
    """The price from EDH's pricing endpoint with ``instance_type``, ``vcpus`` and ``wall_time``, or None."""
    if client is None:
        _note(reasons, "EDH pricing: not asked (no EDH session)")
        return None
    count = _vcpus(vcpus) or vcpus_from_edh(client, instance_type, reasons=reasons)
    if count is None:
        return None  # EDH 26.11.0 answers HTTP 500 without vcpus: do not ask
    try:
        message = _edh_get(client, EDH_PRICING_PATH,
                           {"instance_type": instance_type, "vcpus": count, "wall_time": EDH_WALL_TIME})
    except Exception as exc:  # noqa: BLE001 - a price is advisory; any failure means "unknown"
        _note(reasons, f"EDH pricing: {_edh_error(exc)}")
        return None
    usd = price_from_edh(message, instance_type)
    if usd is None:
        _note(reasons, f"EDH pricing: no On-Demand price for {instance_type} in the answer")
        return None
    return PriceQuote(usd, SOURCE_EDH, instance_type, None)


# ---------------------------------------------------------------------------------------------------------
# Both sources
# ---------------------------------------------------------------------------------------------------------

def quote(instance_type: str, region: str | None, settings: Any, *, session: Any = None, client: Any = None,
          vcpus: Any = None, reasons: list | None = None) -> PriceQuote | None:
    """The hourly price: the AWS Price List API first, then EDH's pricing endpoint (with ``client``); None when
    neither answers.

    ``region`` is the Region the instance runs in; without it the AWS session's own Region is used, and a price
    is never guessed for some other Region. ``session`` replaces the AWS session (callers that already hold
    one), ``client`` is the caller's ``EdhClient``, and ``vcpus`` saves EDH's spec lookup when it is known.
    """
    if not instance_type:
        return None
    instance_type = str(instance_type).strip()
    if not _INSTANCE_TYPE_RE.match(instance_type):
        _note(reasons, f"no price for {instance_type!r}: not an EC2 instance type")
        return None
    found = price_list_quote(instance_type, region, settings, session=session, reasons=reasons)
    if found is not None or client is None:
        return found
    return edh_quote(instance_type, client, vcpus=vcpus, reasons=reasons)


def hourly_price_usd(instance_type: str, region: str | None, settings: Any, *, session: Any = None,
                     client: Any = None, vcpus: Any = None, reasons: list | None = None) -> float | None:
    """On-Demand Linux price per hour in USD (see ``quote``), or None when unknown."""
    found = quote(instance_type, region, settings, session=session, client=client, vcpus=vcpus, reasons=reasons)
    return found.usd if found is not None else None


def monthly_hours(option: str, window: tuple | None = None) -> float | None:
    """Billed hours a month: workday (the window on weekdays), reserved (around the clock); on-demand: None."""
    if option == "workday":
        start, stop = window or (480, 1140)
        return (stop - start) / 60 * WORKDAYS_PER_MONTH
    if option == "reserved":
        return float(HOURS_PER_MONTH)
    return None


def describe(usd: float | PriceQuote | None, option: str | None = None, window: tuple | None = None,
             source: str | None = None) -> str | None:
    """One line for a confirmation prompt, or None when the price is unknown.

    ``usd`` is a price or a ``PriceQuote``; the line names the quote's source (default: the AWS Price List API).
    """
    if usd is None:
        return None
    if isinstance(usd, PriceQuote):
        source = source or usd.source
        usd = usd.usd
    label = SOURCE_LABELS.get(source or SOURCE_PRICE_LIST, SOURCE_LABELS[SOURCE_PRICE_LIST])
    text = f"Price: about ${usd:,.2f}/h (On-Demand Linux list price, {label})"
    hours = monthly_hours(option, window) if option else None
    if option == "workday" and hours:
        text += f"; workday hold runs about {hours:.0f} h a month, about ${usd * hours:,.0f} a month, used or not"
    elif option == "reserved" and hours:
        text += f"; the reservation itself is billed {hours:.0f} h a month (about ${usd * hours:,.0f} per seat)"
    elif option == "on-demand":
        text += "; billed for the hours it runs (at least about 2 h per start, because of the idle stop)"
    return text
