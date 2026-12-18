"""The PAI training-job catalog behind ``pai edh catalog``, ``pai edh run`` and the EDH portal.

Sources are YAML files under ``edh-on-aws/catalog/`` (``catalog.yaml``, ``entries/<id>.yaml``,
``pipelines/<id>.yaml``; team overlays add their own directories). The compiler turns them into one canonical
JSON lock, ``catalog.lock.json``, which is committed; Terraform, the EKS front door, the CLI and the docs read only
the lock. Running and reading the catalog needs only the standard library; compiling it needs PyYAML.

Modules:

- ``sources``: the search path (lock, overlays, ``edh.catalog`` settings) and reading source directories;
- ``yamlstrict``: the YAML 1.2 core loader that refuses YAML 1.1 forms, duplicate keys, anchors and tags;
- ``schema``: the JSON Schema subset validator for ``edh-on-aws/catalog/schema/*.schema.json``;
- ``validate``: the semantic rules (cross-field checks, secret refusal, placeholders, environment literals);
- ``compiler``: ``extends``, overlays, imports, normalization, digests, the lock, version-bump enforcement;
- ``canonical``: canonical JSON and digests identical to Terraform's ``sha256(jsonencode(...))``;
- ``model``: the lock at run time (``load_lock``, ``Lock``, ``Entry``);
- ``resolution``: presets, values, inputs, rules, runtime and the request environment (``resolve``);
- ``runs``: run ids and the outputs, records and local layouts;
- ``readiness``: readiness per backend (``readiness_matrix``) and the ``--backend auto`` choice.
"""

from __future__ import annotations

from pai.edh.catalog.errors import (  # noqa: F401
    EXIT_CHECKS_FAILED, EXIT_CONFLICT, EXIT_INTERRUPTED, EXIT_NOT_FOUND, EXIT_RUN_FAILED, EXIT_USAGE, CatalogError,
    CatalogValidationError, Conflict, Finding, LockError, NotReady, RunRefused, UnknownEntry,
)
from pai.edh.catalog.model import (  # noqa: F401
    LOCK_SCHEMA, Entry, Input, Lock, Pipeline, Preset, Setting, load_lock, parse_lock, validate_lock_file,
)
from pai.edh.catalog.readiness import (  # noqa: F401
    Choice, ListingCache, LocalProbe, Readiness, Unavailable, choose_backend, entry_readiness, readiness_matrix,
)
from pai.edh.catalog.resolution import (  # noqa: F401
    InputBinding, Resolution, bind_run, bind_uri, check_extra_env, check_runtime, produced_attributes, request_env,
    resolve, run_meta, values_from_record,
)
from pai.edh.catalog.runs import (  # noqa: F401
    RunLayout, check_run_name, new_pipeline_run_id, new_run_id, outputs_expire_on, portal_run_id, valid_label_value,
)
from pai.edh.catalog.sources import (  # noqa: F401
    CatalogSettings, builtin_dir, catalog_settings, cli_version, find_lock, lock_candidates, repo_root,
)


def compile_catalog(*args, **kwargs):
    """``pai.edh.catalog.compiler.compile_catalog`` (imported on first use)."""
    from pai.edh.catalog.compiler import compile_catalog as _compile

    return _compile(*args, **kwargs)
