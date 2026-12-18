"""Names, patterns and refusal rules shared by the compiler, the validator and the run-time resolution.

Everything here is pure standard library, so the run path (``pai edh run``) imports it cheaply.

- Identifiers: entry and pipeline ids, setting keys, environment names, preset names, run ids, durations.
- Reserved names: run options that a setting or a flag may not shadow, environment prefixes that belong to
  PAI, AWS and NVIDIA, and the names that only constants may set.
- Refusals: secret-like names and values (environment values are visible in EDH's logs and in the job
  description), and literal environment values (account ids, Region names, ARNs, IP addresses, bucket names)
  that must be deploy-time placeholders instead, so the catalog stays environment-agnostic.
- Placeholders: the four phases (deploy, run, CLI, pipeline) and where each may appear.
"""

from __future__ import annotations

import math
import re
from collections import Counter

ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}[a-z0-9]$")
SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}[a-z0-9]$")
SETTING_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
PRESET_RE = re.compile(r"^[a-z][a-z0-9-]{0,19}$")
STEP_RE = re.compile(r"^[a-z][a-z0-9-]{0,19}$")
DURATION_RE = re.compile(r"^[1-9][0-9]{0,5}[smh]$")
RUN_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,49}[a-z0-9])?\Z")
ADOPTION_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}\Z")
S3_BUCKET = r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]"
S3_URI_RE = re.compile(r"^s3://(" + S3_BUCKET + r")/([^\s]*)\Z")
MAX_ID_LENGTH = 32
MAX_RUN_ID_LENGTH = 51

UNITS = {"s": 1, "m": 60, "h": 3600}
MAX_RUNTIME_CAP_S = 24 * 3600          # an entry may never run longer than 24 hours
MIN_RUNTIME_S = 60                     # EDH's minimum execution timeout
STARTUP_MIN_S, STARTUP_MAX_S = 5 * 60, 2 * 3600
ENV_BUDGET_BYTES = 4096                # the largest envVars JSON a request may send
CONTRACT_BUDGET_BYTES = 2048           # PAI_RUN_CONTRACT, compact JSON, after the deploy values are filled in
RUN_META_BUDGET_BYTES = 1024

# Run options of `pai edh run <id>`: no setting key (and so no generated flag) may shadow them.
RESERVED_SETTING_KEYS = frozenset({
    "preset", "set", "input", "after", "backend", "local", "name", "label", "max_runtime", "allow_long", "dry_run",
    "plan_out", "from_plan", "again", "watch", "watch_timeout", "require_current", "cluster", "yes", "json", "help",
    "env", "command", "mount_source", "aws_profile", "gpus", "out", "runtime", "limit_resources",
})
RESERVED_FLAGS = frozenset("--" + key.replace("_", "-") for key in RESERVED_SETTING_KEYS) | {"--version", "-h"}

# Environment names that belong to the platform: the run contract (PAI_), AWS and AWS Batch (AWS_), and the
# NVIDIA container runtime (NVIDIA_). AWS_REGION and AWS_DEFAULT_REGION appear only as constants with
# {aws.region}; the names in CONSTANT_ONLY_ENV only as constants.
RESERVED_ENV_PREFIXES = ("PAI_", "AWS_", "NVIDIA_")
REGION_ENV = frozenset({"AWS_REGION", "AWS_DEFAULT_REGION"})
CONSTANT_ONLY_ENV = frozenset({"HF_ENDPOINT", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "PYTHONUNBUFFERED"})
# The variables the CLI and the admission policy set per run, in the order the CLI sends them.
RUN_ENV_BATCH = ("PAI_RUN_ID", "PAI_RUN_META", "PAI_EDH_TIMEOUT_SECONDS")
RUN_ENV_EKS = ("PAI_RUN_ID", "PAI_RUN_META", "PAI_EDH_PROFILE", "PAI_EDH_TIMEOUT_SECONDS")
SECRET_ID_SUFFIX = "_SECRET_ID"

SECRET_NAME_RE = re.compile(r"TOKEN|SECRET|KEY|PASSWORD", re.IGNORECASE)
# Values that are credentials whatever their variable is called (EDH tokens, Hugging Face, GitHub, GitLab, Slack,
# AWS access keys, OpenAI-style and NVIDIA keys, private keys, JSON web tokens).
SECRET_VALUE_RE = re.compile(
    r"edh_[A-Za-z0-9!@#$%^&*_=+\-]{20,}"
    r"|(?<![A-Za-z0-9])hf_[A-Za-z0-9]{20,}"
    r"|(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{20,}|(?<![A-Za-z0-9])github_pat_[A-Za-z0-9_]{20,}"
    r"|(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,}"
    r"|(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}"
    r"|(?<![A-Za-z0-9])nvapi-[A-Za-z0-9_-]{20,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY"
    r"|(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\."
    r"|(?i:authorization\s*:\s*\S)"
)
_TOKEN_CHARS_RE = re.compile(r"^[A-Za-z0-9+/=_-]+$")

# Literal values of one environment that belong in deploy-time placeholders instead.
_ACCOUNT_RE = re.compile(r"(?<![0-9])[0-9]{12}(?![0-9])")
_REGION_RE = re.compile(r"(?<![a-z0-9-])(?:us|eu|ap|sa|ca|me|af|il|mx|cn)-(?:gov-|iso[a-z]?-)?"
                        r"(?:north|south|east|west|central|northeast|northwest|southeast|southwest)-[0-9]{1,2}"
                        r"(?![0-9])")
_ARN_RE = re.compile(r"(?<![A-Za-z0-9])arn:aws[a-z-]*:")
_IPV4_RE = re.compile(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])")
_S3_LITERAL_RE = re.compile(r"(?i)s3://(?!\{)|\.s3[.-](?:[a-z0-9-]+\.)?amazonaws\.com")

# Placeholders: {name.name...}. Bare {name} braces are left alone (result templates, shell variables).
PLACEHOLDER_RE = re.compile(r"\{([a-z][a-z0-9_]*(?:\.[a-z0-9_-]+)+)\}")
DEPLOY_PLACEHOLDERS = frozenset({"aws.region", "outputs.bucket", "records.uri", "foundation.datasets_bucket",
                                 "foundation.models_bucket"})
RUN_PLACEHOLDERS = frozenset({"run.id", "outputs.prefix", "outputs.uri"})
BUCKET_PLACEHOLDERS = frozenset({"outputs.bucket", "foundation.datasets_bucket", "foundation.models_bucket"})


def is_reserved_env(name: str) -> bool:
    return name.startswith(RESERVED_ENV_PREFIXES)


def secret_like_name(name: str) -> bool:
    return bool(SECRET_NAME_RE.search(str(name or "")))


def _entropy(text: str) -> float:
    counts = Counter(text)
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


def looks_secret(value) -> bool:
    """True for values that look like credentials: known token formats, keys, or long random-looking strings."""
    text = str(value if value is not None else "")
    if SECRET_VALUE_RE.search(text):
        return True
    try:
        from pai.edh.credentials import redact  # the CLI's own redaction rules (key=value secrets and more)
    except Exception:  # noqa: BLE001 - the catalog must also work where the EDH client cannot be imported
        redact = None
    if redact is not None and redact(text) != text:
        return True
    plain = text.strip()
    return (len(plain) >= 30 and not plain.startswith(("/", ".", "~")) and bool(_TOKEN_CHARS_RE.match(plain))
            and bool(re.search(r"[A-Z]", plain)) and bool(re.search(r"[a-z]", plain))
            and bool(re.search(r"[0-9]", plain)) and _entropy(plain) >= 4.3)


def environment_literal(value) -> str | None:
    """What kind of environment-specific literal ``value`` holds (it must be a placeholder instead), or None."""
    text = str(value if value is not None else "")
    if _ACCOUNT_RE.search(text):
        return "an AWS account id"
    if _ARN_RE.search(text):
        return "an ARN"
    if _S3_LITERAL_RE.search(text):
        return "an S3 bucket name"
    if _REGION_RE.search(text):
        return "an AWS Region name"
    if _IPV4_RE.search(text):
        return "an IP address"
    return None


def control_problem(text: str, *, allow_newline: bool = True) -> str | None:
    """Why a value cannot go into an environment variable (NUL and other control characters), or None."""
    allowed = {"\t", "\n"} if allow_newline else {"\t"}
    for char in str(text):
        if (ord(char) < 0x20 and char not in allowed) or ord(char) == 0x7F:
            return f"contains the control character U+{ord(char):04X}"
    return None


def duration_seconds(text, *, flag: str = "duration") -> int:
    """``90s``, ``30m`` or ``2h`` (also a plain number of seconds) as seconds. Raises ValueError."""
    if isinstance(text, bool):
        raise ValueError(f"{flag}: expected a duration such as 90s, 30m or 2h")
    if isinstance(text, int):
        if text <= 0:
            raise ValueError(f"{flag}: must be positive")
        return text
    match = re.match(r"^\s*([0-9]{1,7})\s*([smh]?)\s*$", str(text or ""))
    if not match or int(match.group(1)) <= 0:
        raise ValueError(f"{flag}: {text!r} is not a duration; use for example 90s, 30m or 2h")
    return int(match.group(1)) * UNITS[match.group(2) or "s"]


def format_duration(seconds) -> str:
    """Compact form for messages: ``2h``, ``1h30m``, ``45m``, ``90s``."""
    if seconds is None:
        return "-"
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours and not minutes and not secs:
        return f"{hours}h"
    if hours:
        return f"{hours}h{minutes:02d}m" if not secs else f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes and not secs:
        return f"{minutes}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def kebab(key: str) -> str:
    return str(key).replace("_", "-")


def default_flag(key: str) -> str:
    return "--" + kebab(key)


def upload_grace_seconds(max_runtime_s: int, explicit_s: int | None = None) -> int:
    """The time before the hard timeout at which the run contract stops the workload to upload its outputs:
    the entry's ``limits.upload_grace``, else min(10 min, 10 % of the max runtime), at least 2 min."""
    if explicit_s:
        return int(explicit_s)
    return max(120, min(600, int(max_runtime_s) // 10))


def placeholders(text) -> list:
    """The placeholder names in ``text`` (``{aws.region}`` gives ``aws.region``), in order."""
    return PLACEHOLDER_RE.findall(str(text if text is not None else ""))


def whole_placeholder(text) -> str | None:
    """The placeholder name when ``text`` is exactly one placeholder, else None."""
    match = PLACEHOLDER_RE.fullmatch(str(text if text is not None else ""))
    return match.group(1) if match else None


def is_deploy_placeholder(name: str) -> bool:
    if name in DEPLOY_PLACEHOLDERS:
        return True
    head, _, rest = name.partition(".")
    return head == "adoption" and bool(ADOPTION_NAME_RE.match(rest))


def adoption_name(name: str) -> str | None:
    head, _, rest = name.partition(".")
    return rest if head == "adoption" and ADOPTION_NAME_RE.match(rest) else None


def strict_pattern(pattern: str) -> str:
    """``pattern`` with every unescaped ``$`` outside a character class replaced by ``\\Z``.

    JSON Schema and the catalog use ECMA-262 semantics, where ``$`` matches only at the very end; Python's ``$``
    also matches before a trailing newline, which would let ``"name\\n"`` pass ``^[a-z]+$``.
    """
    out, i, in_class = [], 0, False
    while i < len(pattern):
        char = pattern[i]
        if char == "\\":
            out.append(pattern[i:i + 2])
            i += 2
            continue
        if in_class:
            if char == "]":
                in_class = False
            out.append(char)
        elif char == "[":
            in_class = True
            out.append(char)
            # A ']' right after '[' or '[^' is a literal member of the class.
            j = i + 1
            if pattern[j:j + 1] == "^":
                out.append("^")
                j += 1
            if pattern[j:j + 1] == "]":
                out.append("]")
                j += 1
            i = j
            continue
        elif char == "$":
            out.append(r"\Z")
        else:
            out.append(char)
        i += 1
    return "".join(out)


_PATTERN_CACHE: dict = {}


def compile_pattern(pattern: str) -> re.Pattern:
    """Compile an ECMA-style pattern (search semantics, strict ``$``, ASCII classes). Raises re.error."""
    cached = _PATTERN_CACHE.get(pattern)
    if cached is None:
        cached = re.compile(strict_pattern(pattern), re.ASCII)
        _PATTERN_CACHE[pattern] = cached
    return cached


def pattern_search(pattern: str, value: str) -> bool:
    return compile_pattern(pattern).search(value) is not None
