"""Stack-agnostic ProbeRecord ingest and ``bathos.probe_stack`` plugin seam (WP28, Debt #3995).

Discovers and validates schema-conformant ``ProbeRecord`` artifacts written by
any stack (``xtrax``, PyTorch, Rust, etc.) under
``<BTH_OUTPUT_DIR>/probe_records/*.probe.json`` against
``cisternal_core.probe.PROBE_RECORD_JSON_SCHEMA`` with zero imports of ``xtrax``,
``jax``, or ``torch``.

Enforces fail-closed validation on ingest:
- Full JSON Schema conformance against ``PROBE_RECORD_JSON_SCHEMA``.
- ``ProbeRecord.from_dict`` contract validation (contract major version,
  required fields, finite metrics, scope/attribution agreement, replica bounds).
- ``stage >= 2`` requires a non-empty, known ``device_kind`` (never ``None``,
  ``""``, whitespace, or ``"unknown"``).
- Run/campaign linkage consistency when ``bathos_run_id`` (from
  ``BTH_CHILD_RUN_ID`` / ``BTH_RUN_ID``) or ``bathos_campaign_id`` (from
  ``BTH_CAMPAIGN_ID``) is stamped in ``record.config``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.metadata
import json
import logging
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from cisternal_core.probe import (
    PROBE_RECORD_JSON_SCHEMA,
    ClaimValidityError,
    ProbeRecord,
)

from bathos.errors import ProbeIngestError

logger = logging.getLogger(__name__)

PROBE_STACK_ENTRY_POINT_GROUP = "bathos.probe_stack"
PROBE_RECORDS_SUBDIR = "probe_records"
PROBE_RECORD_SUFFIX = ".probe.json"


@runtime_checkable
class ProbeStackPlugin(Protocol):
    """Plugin contract for ``bathos.probe_stack`` entry points."""

    def validate_probe_record(self, payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
        """Validate stack-specific fields in *payload*; return optional metadata or None."""
        ...


@dataclasses.dataclass(frozen=True)
class IngestedProbeRecord:
    """Validated ``ProbeRecord`` linked to a bathos run and artifact digest."""

    record: ProbeRecord
    source_path: str
    sha256: str
    stack: str | None
    bathos_run_id: str | None
    bathos_campaign_id: str | None
    plugin_metadata: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a canonical JSON-safe dict for ``Run.metadata`` storage."""
        payload = self.record.to_dict()
        if payload.get("scopes") is not None:
            payload["scopes"] = {
                k: (list(v) if v is not None else None) for k, v in payload["scopes"].items()
            }
        payload["source_path"] = self.source_path
        payload["sha256"] = self.sha256
        payload["stack"] = self.stack
        payload["bathos_run_id"] = self.bathos_run_id
        payload["bathos_campaign_id"] = self.bathos_campaign_id
        if self.plugin_metadata:
            payload["plugin_metadata"] = dict(self.plugin_metadata)
        return payload


@dataclasses.dataclass(frozen=True)
class ProbeIngestResult:
    """Collection of validated probe records ingested from ``BTH_OUTPUT_DIR``."""

    records: tuple[IngestedProbeRecord, ...] = ()
    stacks: tuple[str, ...] = ()

    def to_metadata_list(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self.records]


def discover_probe_stacks() -> list[Any]:
    """Return installed ``bathos.probe_stack`` entry points sorted deterministically. Never raises."""
    try:
        eps = importlib.metadata.entry_points(group=PROBE_STACK_ENTRY_POINT_GROUP)
        return sorted(
            eps,
            key=lambda ep: (str(getattr(ep, "name", "")), str(getattr(ep, "value", ""))),
        )
    except Exception as exc:  # noqa: BLE001 - discovery failure must not crash runs without probes
        logger.warning("bathos.probe_stack entry-point discovery failed: %s", exc)
        return []


def list_probe_stacks() -> dict[str, str]:
    """Return discovered ``bathos.probe_stack`` entry points mapping ``name -> value``."""
    return {
        str(ep.name): str(ep.value) for ep in discover_probe_stacks() if getattr(ep, "name", None)
    }


def load_probe_stack(name: str) -> Any:
    """Load and return a registered ``bathos.probe_stack`` plugin by *name*."""
    eps = discover_probe_stacks()
    for ep in eps:
        if getattr(ep, "name", None) == name:
            loaded = ep.load()
            return loaded() if isinstance(loaded, type) else loaded
    available = (
        ", ".join(sorted(str(ep.name) for ep in eps if getattr(ep, "name", None))) or "<none>"
    )
    raise LookupError(
        f"Unknown probe stack {name!r} in group {PROBE_STACK_ENTRY_POINT_GROUP!r}; available: {available}"
    )


def _matches_json_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        try:
            return math.isfinite(float(value))
        except (TypeError, ValueError, OverflowError):
            return False
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return False


def _validate_schema_node(value: Any, schema: Mapping[Any, Any], path: str) -> None:
    if "oneOf" in schema:
        errors: list[str] = []
        matches = 0
        for idx, subschema in enumerate(schema["oneOf"]):
            try:
                _validate_schema_node(value, subschema, f"{path}.oneOf[{idx}]")
                matches += 1
            except ProbeIngestError as exc:
                errors.append(str(exc))
        if matches != 1:
            raise ProbeIngestError(
                f"{path}: expected exactly 1 oneOf match, got {matches} ({'; '.join(errors)})"
            )
        return

    expected_type = schema.get("type")
    if expected_type is not None:
        allowed = [expected_type] if isinstance(expected_type, str) else list(expected_type)
        if not any(_matches_json_type(value, t) for t in allowed):
            raise ProbeIngestError(f"{path}: expected type {allowed!r}, got {type(value).__name__}")

    if "enum" in schema and value not in schema["enum"]:
        raise ProbeIngestError(f"{path}: value {value!r} not in enum {schema['enum']!r}")

    if (
        "minimum" in schema
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value < schema["minimum"]
    ):
        raise ProbeIngestError(f"{path}: {value!r} < minimum {schema['minimum']!r}")

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            raise ProbeIngestError(
                f"{path}: expected >= {schema['minItems']} items, got {len(value)}"
            )
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise ProbeIngestError(
                f"{path}: expected <= {schema['maxItems']} items, got {len(value)}"
            )
        prefix_items = schema.get("prefixItems")
        if isinstance(prefix_items, list):
            for idx, item_schema in enumerate(prefix_items):
                if idx < len(value) and isinstance(item_schema, Mapping):
                    _validate_schema_node(value[idx], item_schema, f"{path}[{idx}]")

    if isinstance(value, dict):
        required = schema.get("required", ())
        missing = [req for req in required if req not in value]
        if missing:
            raise ProbeIngestError(f"{path}: missing required key(s) {missing!r}")
        props = schema.get("properties", {})
        addl = schema.get("additionalProperties", True)
        for key, item_val in value.items():
            if not isinstance(key, str):
                raise ProbeIngestError(f"{path}: object keys must be strings, got {key!r}")
            if key in props:
                _validate_schema_node(item_val, props[key], f"{path}.{key}")
            elif addl is False:
                raise ProbeIngestError(f"{path}: unexpected property {key!r}")
            elif isinstance(addl, Mapping):
                _validate_schema_node(item_val, addl, f"{path}.{key}")


def validate_probe_record_json(payload: Mapping[str, Any]) -> None:
    """Validate serialized ``ProbeRecord`` payload against ``PROBE_RECORD_JSON_SCHEMA``."""
    if not isinstance(payload, Mapping):
        raise ProbeIngestError(
            f"ProbeRecord payload must be a JSON object, got {type(payload).__name__}"
        )
    _validate_schema_node(dict(payload), PROBE_RECORD_JSON_SCHEMA, "$")


def validate_stage2_device_kind(stage: int, device_kind: str | None) -> None:
    """Fail closed for ``stage >= 2`` when ``device_kind`` is missing, empty, or ``"unknown"``."""
    if stage < 2:
        return
    if (
        device_kind is None
        or not isinstance(device_kind, str)
        or not device_kind.strip()
        or device_kind.strip().lower() == "unknown"
    ):
        raise ProbeIngestError(
            f"stage={stage} probe record requires a non-empty, known device_kind, got {device_kind!r}"
        )


def validate_probe_record_payload(payload: Mapping[str, Any]) -> ProbeRecord:
    """Validate *payload* against schema + contract invariants and return ``ProbeRecord``."""
    validate_probe_record_json(payload)
    try:
        record = ProbeRecord.from_dict(dict(payload))
    except (ClaimValidityError, TypeError, ValueError) as exc:
        raise ProbeIngestError(f"ProbeRecord contract validation failed: {exc}") from exc
    validate_stage2_device_kind(record.stage, record.device_kind)
    return record


def _invoke_stack_plugin(
    plugin_target: Any,
    payload: Mapping[str, Any],
    stack_name: str,
) -> dict[str, Any]:
    try:
        loaded = plugin_target.load() if hasattr(plugin_target, "load") else plugin_target
        instance = loaded() if isinstance(loaded, type) else loaded
        if hasattr(instance, "validate_probe_record") and callable(instance.validate_probe_record):
            result = instance.validate_probe_record(payload)
        elif hasattr(instance, "validate") and callable(instance.validate):
            result = instance.validate(payload)
        elif callable(instance):
            result = instance(payload)
        else:
            raise ProbeIngestError(
                f"probe_stack plugin {stack_name!r} is neither callable nor defines validate_probe_record()"
            )
    except ProbeIngestError:
        raise
    except (ClaimValidityError, ValueError, TypeError) as exc:
        raise ProbeIngestError(
            f"probe_stack plugin {stack_name!r} rejected probe record: {exc}"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - fail closed on plugin errors during ingest
        raise ProbeIngestError(
            f"probe_stack plugin {stack_name!r} failed: {type(exc).__name__}: {exc}"
        ) from exc

    if result is None:
        return {}
    if not isinstance(result, Mapping):
        raise ProbeIngestError(
            f"probe_stack plugin {stack_name!r} must return a mapping or None, got {type(result).__name__}"
        )
    try:
        json.dumps(dict(result), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ProbeIngestError(
            f"probe_stack plugin {stack_name!r} returned non-JSON metadata: {exc}"
        ) from exc
    return dict(result)


def discover_probe_record_paths(output_dir: Path) -> list[Path]:
    """Return sorted ``*.probe.json`` paths under ``<output_dir>/probe_records/``."""
    probe_dir = output_dir / PROBE_RECORDS_SUBDIR
    if probe_dir.is_symlink():
        raise ProbeIngestError(f"probe_records path {probe_dir} must be a non-symlink directory")
    if not probe_dir.exists():
        return []
    if not probe_dir.is_dir():
        raise ProbeIngestError(f"probe_records path {probe_dir} must be a non-symlink directory")
    resolved_dir = probe_dir.resolve()
    paths: list[Path] = []
    for candidate in sorted(probe_dir.glob(f"*{PROBE_RECORD_SUFFIX}")):
        if candidate.is_symlink():
            raise ProbeIngestError(f"probe record {candidate} must not be a symlink")
        if not candidate.is_file():
            continue
        resolved = candidate.resolve()
        if not resolved.is_relative_to(resolved_dir):
            raise ProbeIngestError(f"probe record {resolved} escapes {resolved_dir}")
        paths.append(candidate)
    return paths


def ingest_probe_file(
    path: Path,
    *,
    output_dir: Path | None = None,
    run_id: str | None = None,
    campaign_id: str | None = None,
    stack_plugins: Mapping[str, Any] | None = None,
) -> IngestedProbeRecord:
    """Read, validate, and link a single ``*.probe.json`` artifact."""
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise ProbeIngestError(f"failed to read probe record {path}: {exc}") from exc
    sha256 = hashlib.sha256(raw_bytes).hexdigest()

    try:
        raw_text = raw_bytes.decode("utf-8")
        raw_payload = json.loads(raw_text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProbeIngestError(f"probe record {path} is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(raw_payload, Mapping):
        raise ProbeIngestError(
            f"probe record {path} must decode to a JSON object, got {type(raw_payload).__name__}"
        )

    record = validate_probe_record_payload(raw_payload)

    cfg_run_id = str(record.config.get("bathos_run_id") or "").strip()
    if run_id and cfg_run_id and cfg_run_id != run_id:
        raise ProbeIngestError(
            f"probe record {path} declares bathos_run_id={cfg_run_id!r}, expected {run_id!r}"
        )
    cfg_campaign_id = str(record.config.get("bathos_campaign_id") or "").strip()
    if campaign_id is not None:
        expected_campaign = campaign_id.strip()
        if expected_campaign:
            if cfg_campaign_id and cfg_campaign_id != expected_campaign:
                raise ProbeIngestError(
                    f"probe record {path} declares bathos_campaign_id={cfg_campaign_id!r}, "
                    f"expected {expected_campaign!r}"
                )
        elif cfg_campaign_id:
            raise ProbeIngestError(
                f"probe record {path} declares bathos_campaign_id={cfg_campaign_id!r}, "
                "expected no campaign"
            )

    stack = str(record.config.get("stack") or "").strip() or None
    plugin_meta: dict[str, Any] = {}
    if stack is not None:
        plugins_map = (
            stack_plugins
            if stack_plugins is not None
            else {str(ep.name): ep for ep in discover_probe_stacks() if getattr(ep, "name", None)}
        )
        if stack in plugins_map:
            plugin_meta = _invoke_stack_plugin(plugins_map[stack], raw_payload, stack)

    source_path = str(path)
    if output_dir is not None:
        try:
            rel = path.resolve().relative_to(output_dir.resolve())
            source_path = rel.as_posix()
        except ValueError:
            source_path = str(path)

    return IngestedProbeRecord(
        record=record,
        source_path=source_path,
        sha256=sha256,
        stack=stack,
        bathos_run_id=run_id or cfg_run_id or None,
        bathos_campaign_id=(campaign_id.strip() or None)
        if campaign_id is not None
        else (cfg_campaign_id or None),
        plugin_metadata=plugin_meta,
    )


def ingest_probe_records(
    output_dir: Path,
    *,
    run_id: str | None = None,
    campaign_id: str | None = None,
) -> ProbeIngestResult:
    """Discover, validate, and link all ``*.probe.json`` records under *output_dir*."""
    paths = discover_probe_record_paths(output_dir)
    if not paths:
        return ProbeIngestResult(records=(), stacks=())

    plugins_map = {str(ep.name): ep for ep in discover_probe_stacks() if getattr(ep, "name", None)}
    ingested: list[IngestedProbeRecord] = []
    stacks: set[str] = set()
    for path in paths:
        rec = ingest_probe_file(
            path,
            output_dir=output_dir,
            run_id=run_id,
            campaign_id=campaign_id,
            stack_plugins=plugins_map,
        )
        ingested.append(rec)
        if rec.stack:
            stacks.add(rec.stack)

    return ProbeIngestResult(
        records=tuple(ingested),
        stacks=tuple(sorted(stacks)),
    )


def read_run_probe_records(run_or_metadata: Any) -> list[dict[str, Any]]:
    """Extract ingested ``probe_records`` entries from a ``Run`` or metadata JSON/dict."""
    raw_meta = getattr(run_or_metadata, "metadata", run_or_metadata)
    if isinstance(raw_meta, str):
        if not raw_meta.strip():
            return []
        try:
            parsed = json.loads(raw_meta)
        except (ValueError, TypeError):
            return []
    elif isinstance(raw_meta, Mapping):
        parsed = raw_meta
    else:
        return []
    if not isinstance(parsed, Mapping):
        return []
    entries = parsed.get("probe_records")
    if not isinstance(entries, list):
        return []
    return [dict(item) for item in entries if isinstance(item, Mapping)]
