"""Optional integration with an existing Engineering Development Hub (EDH) cluster.

The core library behind ``pai edh``:

- ``pai.edh.config``: settings from the ``edh`` block of ``config.json``, environment variables and what the
  last ``pai edh login`` on this computer remembered.
- ``pai.edh.tls``: TLS contexts. Verification is always on: the system trust store, a CA bundle, or a
  certificate SHA-256 pin. There is no switch that turns verification off.
- ``pai.edh.credentials``: EDH scoped API tokens in a layered store (environment, AWS Secrets Manager,
  OS keychain, owner-only file), automatic renewal, and redaction.
- ``pai.edh.client``: HTTPS client for the EDH REST API with typed errors.
- ``pai.edh.output``: the ``pai.edh/v1`` JSON envelope, human output and exit codes.
- ``pai.edh.availability``: desktop availability schedules (workday hold, on-demand, reserved) and the
  capacity fallback order.

Only the standard library is imported here; ``boto3`` is imported lazily by the functions that call AWS.
"""

SCHEMA = "pai.edh/v1"

__all__ = ["SCHEMA", "availability", "client", "config", "credentials", "output", "tls"]
