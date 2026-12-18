"""TLS for the EDH REST API. Verification is always on; there is no switch that turns it off.

Three trust modes, chosen from the settings:

1. **System trust store** (no ``ca_bundle``, no ``tls_pin_sha256``): chain and host name are verified, for a
   portal certificate issued by a public or company CA for the portal's DNS name.
2. **CA bundle** (``edh.caBundle``): the chain must verify against that PEM file only, and the host name must
   match the certificate.
3. **Certificate pin** (``edh.tlsPinSha256``): the SHA-256 of the server certificate (DER) must equal the pin.
   EDH's default certificate is self-signed for a placeholder name and has no subjectAltName, so no host name
   can ever match it; the pin identifies the server instead. The check runs inside ``wrap_socket``, right
   after the handshake and before a single byte of the request (headers, token or password) is sent. With a
   CA bundle and a pin together, the chain is verified as well. Print the pin from the certificate imported
   into AWS Certificate Manager with ``pai edh admin tls-pin --from-acm <arn>`` (``pin_from_acm`` below).

TLS 1.2 is the minimum. Contexts for modes 1 and 2 come from ``ssl.create_default_context``.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import ssl
from typing import Any

from pai.edh.config import EdhConfigError

PLACEHOLDER_COMMON_NAME = "EDH.DEFAULT.CREATE.YOUR.OWN.CERTIFICATE"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_ACM_ARN = re.compile(r"^arn:aws[a-z-]*:acm:([a-z0-9-]+):\d{12}:certificate/[A-Za-z0-9-]+$")


class TlsPinError(ssl.SSLCertVerificationError):
    """The server certificate does not match the configured SHA-256 pin. Nothing was sent."""

    def __init__(self, message: str):
        super().__init__(1, message)
        self.verify_message = message

    def __str__(self) -> str:
        return self.verify_message


def normalize_pin(pin: str) -> str:
    """Return the pin as 64 lowercase hex characters (colons and spaces are ignored)."""
    value = re.sub(r"[\s:]", "", str(pin or "")).lower()
    if value.startswith("sha256/") or value.startswith("sha256:"):
        value = value[7:]
    if not _HEX64.match(value):
        raise EdhConfigError(
            "edh.tlsPinSha256 must be the certificate's SHA-256 fingerprint: 64 hex characters"
        )
    return value


def fingerprint_der(der: bytes) -> str:
    """SHA-256 of a DER certificate, as lowercase hex."""
    return hashlib.sha256(der).hexdigest()


def pin_from_pem(pem: str) -> str:
    """Pin of the first certificate in a PEM string."""
    return fingerprint_der(ssl.PEM_cert_to_DER_cert(pem.strip()))


def _pin_of(settings_or_pin: Any) -> str | None:
    if settings_or_pin is None:
        return None
    if isinstance(settings_or_pin, str):
        return normalize_pin(settings_or_pin)
    pin = getattr(settings_or_pin, "tls_pin_sha256", None)
    return normalize_pin(pin) if pin else None


def _peer_der(obj: Any) -> bytes:
    """DER certificate of the peer of an SSL socket, an HTTPS connection or an open HTTP response."""
    candidates = [obj, getattr(obj, "sock", None)]
    fp = getattr(obj, "fp", None)
    raw = getattr(fp, "raw", None)
    candidates += [getattr(raw, "_sock", None), getattr(fp, "_sock", None)]
    for candidate in candidates:
        getpeercert = getattr(candidate, "getpeercert", None)
        if callable(getpeercert):
            der = getpeercert(binary_form=True)
            if not der:
                raise TlsPinError("the server presented no certificate")
            return der
    raise TypeError("expected an SSL socket, an HTTPS connection or an open HTTPS response")


def check_peer(sock_or_response: Any, settings: Any) -> str:
    """Return the peer certificate's SHA-256; raise TlsPinError if it differs from the settings' pin.

    ``settings`` is an ``EdhSettings`` (its ``tls_pin_sha256`` is used) or a pin string. Without a pin the
    fingerprint is only returned; chain and host name were then verified by the context during the handshake.

    A mismatch never reports the fingerprint of the certificate the server presented: that is exactly the value a
    man in the middle would show, and offering it invites trust on first use. The pin is read out of band (ACM).
    """
    fingerprint = fingerprint_der(_peer_der(sock_or_response))
    pin = _pin_of(settings)
    if pin and not hmac.compare_digest(fingerprint, pin):
        raise TlsPinError(
            "the EDH server certificate does not match edh.tlsPinSha256; nothing was sent. Read the current pin "
            "out of band: `pai edh admin tls-pin --from-acm <arn>`."
        )
    return fingerprint


class _PinnedContext(ssl.SSLContext):
    """Client context that enforces a certificate pin as part of ``wrap_socket``.

    The pin check runs right after the handshake, before ``wrap_socket`` returns, so no caller can send data
    on a connection whose certificate was not checked. ``wrap_bio`` (asyncio) is refused for the same reason.
    """

    _pai_pin: str = ""

    def wrap_socket(self, sock, server_side=False, do_handshake_on_connect=True, suppress_ragged_eofs=True,
                    server_hostname=None, session=None):
        if server_side:
            raise ValueError("pinned EDH contexts are client-only")
        ssock = super().wrap_socket(sock, server_side=False, do_handshake_on_connect=True,
                                    suppress_ragged_eofs=suppress_ragged_eofs,
                                    server_hostname=server_hostname, session=session)
        try:
            if ssock.getpeercert(binary_form=True) is None:
                raise TlsPinError("pinned TLS needs a connected socket and a completed handshake")
            check_peer(ssock, self._pai_pin)
        except BaseException:
            ssock.close()
            raise
        return ssock

    def wrap_bio(self, *args, **kwargs):
        raise NotImplementedError("pinned EDH TLS contexts support blocking sockets only")


def _bundle_path(ca_bundle: str) -> str:
    path = os.path.expanduser(str(ca_bundle))
    if not os.path.isfile(path):
        raise EdhConfigError(f"edh.caBundle {ca_bundle!r} is not a readable file")
    return path


def ssl_context(settings: Any) -> ssl.SSLContext:
    """Client SSL context for EDH. Every context returned verifies the server (chain or pin, see module doc)."""
    pin = _pin_of(settings)
    bundle = _bundle_path(settings.ca_bundle) if getattr(settings, "ca_bundle", None) else None
    if pin:
        ctx = _PinnedContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        # The pin identifies the server; EDH's default certificate has no subjectAltName to match a host.
        ctx.check_hostname = False
        if bundle:
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.load_verify_locations(cafile=bundle)
        else:
            # No chain to verify against: identity is the exact certificate, checked in wrap_socket before any
            # byte is sent. The handshake still proves the server holds that certificate's private key.
            ctx.verify_mode = ssl.CERT_NONE
        ctx._pai_pin = pin
        return ctx
    ctx = ssl.create_default_context(cafile=bundle)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def describe(settings: Any) -> str:
    """One-line description of the trust mode, for ``doctor`` and error hints."""
    pin = getattr(settings, "tls_pin_sha256", None)
    bundle = getattr(settings, "ca_bundle", None)
    if pin and bundle:
        return "CA bundle and certificate pin"
    if pin:
        return "certificate pin"
    if bundle:
        return "CA bundle"
    return "system trust store"


def verify_hint(settings: Any) -> str:
    """Remediation text for a failed certificate verification."""
    if getattr(settings, "tls_pin_sha256", None):
        return ("The server certificate does not match edh.tlsPinSha256. Ask an EDH administrator for the current "
                "certificate, then run `pai edh admin tls-pin --from-acm <arn>`.")
    return ("The EDH portal certificate is not trusted. If the portal still uses EDH's default self-signed "
            "certificate, set edh.tlsPinSha256 (from `pai edh admin tls-pin --from-acm <arn>`); for a private "
            "CA, set edh.caBundle to its PEM file. TLS verification cannot be turned off.")


def _aws_session(region: str | None, profile: str | None):
    import boto3  # lazy: keeps `pai --help` fast

    return boto3.session.Session(profile_name=profile or None, region_name=region or None)


def pin_from_acm(arn: str, region: str | None = None, profile: str | None = None) -> str:
    """Pin (certificate SHA-256) of a certificate in AWS Certificate Manager, read with SigV4.

    The Region defaults to the one in the ARN. Needs ``acm:GetCertificate`` on that certificate.
    """
    match = _ACM_ARN.match(str(arn or "").strip())
    if not match:
        raise EdhConfigError(
            "expected an ACM certificate ARN: arn:aws:acm:<region>:<account-id>:certificate/<id>"
        )
    client = _aws_session(region or match.group(1), profile).client("acm")
    pem = client.get_certificate(CertificateArn=arn.strip())["Certificate"]
    return pin_from_pem(pem)
