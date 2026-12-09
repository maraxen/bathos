"""Swappable reader for packed units (``alynxr.unit_pack/1``, ``xtrax.unit_pack/1``, WP52).

Delegates pack format parsing and verification (``verify_unit_metadata``,
``compute_record_digest``, ``record_problem``, ``digest_of_members``) to
``cisternal_core.pack`` whenever ``cisternal_core`` is importable, while
preserving an offline stdlib fallback and supporting both ``unit.json``
(``xtrax.unit/1``) and ``alynxr_unit.json`` (``alynxr.fold_unit/1``) completion
stamps without unpacking ``members.tar.zst``.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import importlib
import json
import os
import stat
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from bathos.output_tiers.reference import (
    SPECIAL_FILE_IN_OUTPUTS,
    SYMLINK_IN_OUTPUTS,
    OutputTierError,
    _check_plain_path,
    check_root_syntax,
)

OUTPUTS_DRIFTED = "outputs_drifted"

UNIT_RECORD_FILENAME = "unit.json"
ALYNXR_RECORD_FILENAME = "alynxr_unit.json"
DEFAULT_PACK_FILE = "members.tar.zst"
DEFAULT_PACK_INDEX = "members.idx.json"
STORAGE_SCHEMAS = frozenset({"alynxr.unit_pack/1", "xtrax.unit_pack/1", "cisternal_core.unit_pack/1"})
PACK_FORMATS = frozenset({"tar.zst+frame-index/1", "alynxr.unit_pack/1"})

_CORE_FIELDS = (
    "input_digest",
    "input_payload",
    "meta",
    "content_digest",
    "run_id",
    "env",
    "committed_at",
)
_CORE_STR_FIELDS = ("input_digest", "content_digest", "run_id", "committed_at")
_CORE_DICT_FIELDS = ("input_payload", "meta", "env")


def _load_pack_backend() -> tuple[str, Any]:
    """Return ``('cisternal-core', cisternal_core.pack)`` when importable, else fallback."""
    try:
        mod = importlib.import_module("cisternal_core.pack")
        if hasattr(mod, "verify_unit_metadata") and hasattr(mod, "digest_of_members"):
            return "cisternal-core", mod
    except ImportError:
        pass
    return "bathos-fallback", None


def get_unit_pack_backend_info() -> dict[str, str]:
    """Return active unit-pack verification provider metadata."""
    provider, _mod = _load_pack_backend()
    return {"provider": provider}


@dataclass(frozen=True)
class PackedUnitMember:
    """One raw file inside a packed unit that should be streamed into the cold archive as-is."""

    relpath: str
    expected_sha256: str | None = None
    expected_size: int | None = None


@dataclass(frozen=True)
class PackedUnitInfo:
    """Verified packed-unit descriptor returned by a :class:`UnitPackReader`."""

    relpath: str
    content_digest: str
    record_digest: str
    storage_schema: str
    n_members: int
    members: tuple[PackedUnitMember, ...]


class UnitPackReader(Protocol):
    """Swappable interface for verifying and enumerating packed unit directories."""

    def is_unit_dir(self, root_path: Path, rel: str) -> bool:
        """Return ``True`` if ``root_path / rel`` looks like a packed unit directory."""
        ...

    def read_unit(
        self, root_path: Path, rel: str, expected_content_digest: str
    ) -> PackedUnitInfo:
        """Verify the packed unit at ``root_path / rel`` without unpacking inner frames."""
        ...


def _normalize_unit_value(value: Any) -> Any:
    """JSON-safe, canonically ordered, NFC-normalized value matching ``cisternal_core.pack``."""
    if isinstance(value, dict):
        return {str(k): _normalize_unit_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize_unit_value(v) for v in value]
    if isinstance(value, bytes):
        return value.decode("utf-8")
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    raise ValueError(f"record value of unsupported type {type(value).__name__}")


def compute_unit_record_digest(record: Mapping[str, Any]) -> str:
    """Compute the immutable ``record_digest`` over ``unit.json``'s core fields."""
    _provider, pack_mod = _load_pack_backend()
    if pack_mod is not None:
        return str(pack_mod.compute_record_digest(dict(record)))
    core = _normalize_unit_value({k: record.get(k) for k in _CORE_FIELDS})
    text = json.dumps(core, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def unit_record_problem(record: Mapping[str, Any]) -> str | None:
    """Return why ``record`` is not a well-formed ``unit.json`` whose digest verifies; else ``None``."""
    _provider, pack_mod = _load_pack_backend()
    if pack_mod is not None:
        return pack_mod.record_problem(dict(record))
    for field_name in (*_CORE_STR_FIELDS, "record_digest"):
        value = record.get(field_name)
        if not isinstance(value, str) or (not value and field_name != "run_id"):
            return f"record lacks {field_name}"
    for field_name in _CORE_DICT_FIELDS:
        if not isinstance(record.get(field_name), dict):
            return f"record field {field_name} is not an object"
    try:
        if compute_unit_record_digest(record) != record["record_digest"]:
            return "record_digest does not match the record's core"
    except (ValueError, UnicodeDecodeError) as exc:
        return str(exc)
    return None


def digest_of_unit_members(shas: Mapping[str, str]) -> str:
    """``content_digest`` over uncompressed member sha256 pairs, matching ``cisternal_core.pack``."""
    _provider, pack_mod = _load_pack_backend()
    if pack_mod is not None:
        return str(pack_mod.digest_of_members(dict(shas)))
    pairs = [[rel, shas[rel]] for rel in sorted(shas)]
    text = json.dumps(pairs, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_plain_regular_bytes(root: Path, relpath: str) -> bytes:
    """Read a regular file under ``root`` without following any symlink."""
    path = root / relpath
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise OutputTierError(OUTPUTS_DRIFTED, f"{relpath} (missing)") from None
    if stat.S_ISLNK(st.st_mode):
        raise OutputTierError(SYMLINK_IN_OUTPUTS, relpath)
    if not stat.S_ISREG(st.st_mode):
        raise OutputTierError(SPECIAL_FILE_IN_OUTPUTS, relpath)
    _check_plain_path(root, path, relpath)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OutputTierError(SYMLINK_IN_OUTPUTS, relpath) from None
        raise OutputTierError(OUTPUTS_DRIFTED, f"{relpath} (unreadable: {exc.strerror})") from None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
            raise OutputTierError(OUTPUTS_DRIFTED, f"{relpath} (replaced while packing)")
        with os.fdopen(fd, "rb") as fh:
            return fh.read()
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise


def _resolve_record_name(unit_dir: Path) -> str:
    if os.path.lexists(unit_dir / UNIT_RECORD_FILENAME):
        return UNIT_RECORD_FILENAME
    if os.path.lexists(unit_dir / ALYNXR_RECORD_FILENAME):
        return ALYNXR_RECORD_FILENAME
    return UNIT_RECORD_FILENAME


def _validate_storage_header(
    rel: str, record: Mapping[str, Any], record_name: str
) -> tuple[str, str, str, str, str | None, str | None]:
    storage = record.get("storage")
    if not isinstance(storage, dict) or not storage.get("pack"):
        raise OutputTierError(OUTPUTS_DRIFTED, f"{rel} (unit has no packed storage metadata)")
    storage_schema = storage.get("schema")
    storage_format = storage.get("format")
    if storage_schema is not None and storage_schema not in STORAGE_SCHEMAS:
        raise OutputTierError(
            OUTPUTS_DRIFTED, f"{rel} (unsupported unit storage schema {storage_schema!r})"
        )
    if storage_schema is None and storage_format not in PACK_FORMATS:
        raise OutputTierError(
            OUTPUTS_DRIFTED,
            f"{rel} (missing unit storage schema for format {storage_format!r})",
        )
    if storage_format is not None and storage_format not in PACK_FORMATS:
        raise OutputTierError(
            OUTPUTS_DRIFTED, f"{rel} (unsupported unit pack format {storage_format!r})"
        )

    pack_name = storage.get("pack", DEFAULT_PACK_FILE)
    index_name = storage.get("index", DEFAULT_PACK_INDEX)
    for kind, fname in (("pack", pack_name), ("index", index_name)):
        if not isinstance(fname, str) or check_root_syntax(fname) is not None or "/" in fname:
            raise OutputTierError(
                OUTPUTS_DRIFTED, f"{rel} (invalid storage.{kind} filename {fname!r})"
            )
    if pack_name in (record_name, index_name) or index_name == record_name:
        raise OutputTierError(
            OUTPUTS_DRIFTED,
            f"{rel} (conflicting storage filenames pack={pack_name!r}, index={index_name!r})",
        )
    pack_sha = storage.get("pack_sha256")
    index_sha = storage.get("index_sha256")
    if not isinstance(pack_sha, str) or not pack_sha:
        raise OutputTierError(OUTPUTS_DRIFTED, f"{rel} (storage lacks pack_sha256)")
    if not isinstance(index_sha, str) or not index_sha:
        raise OutputTierError(OUTPUTS_DRIFTED, f"{rel} (storage lacks index_sha256)")
    pack_size = storage.get("pack_size")
    if pack_size is not None and (
        isinstance(pack_size, bool) or not isinstance(pack_size, int) or pack_size < 0
    ):
        raise OutputTierError(
            OUTPUTS_DRIFTED, f"{rel} (invalid storage.pack_size {pack_size!r})"
        )
    return (
        pack_name,
        index_name,
        pack_sha,
        index_sha,
        str(storage_schema) if storage_schema is not None else None,
        str(storage_format) if storage_format is not None else None,
    )


def _verify_pack_blob(
    root_path: Path,
    rel: str,
    pack_rel: str,
    pack_sha: str,
    *,
    expected_size: int | None = None,
    pack_mod: Any = None,
) -> int:
    """Verify ``pack_rel`` is a regular non-symlink file matching ``pack_sha`` and ``expected_size``."""
    pack_path = root_path / pack_rel
    try:
        st = os.lstat(pack_path)
    except FileNotFoundError:
        raise OutputTierError(OUTPUTS_DRIFTED, f"{pack_rel} (missing)") from None
    except OSError as exc:
        raise OutputTierError(OUTPUTS_DRIFTED, f"{pack_rel} (unreadable: {exc.strerror})") from None
    if stat.S_ISLNK(st.st_mode):
        raise OutputTierError(SYMLINK_IN_OUTPUTS, pack_rel)
    if not stat.S_ISREG(st.st_mode):
        raise OutputTierError(SPECIAL_FILE_IN_OUTPUTS, pack_rel)
    _check_plain_path(root_path, pack_path, pack_rel)

    if pack_mod is not None and hasattr(pack_mod, "verify_pack_blob"):
        try:
            info = pack_mod.verify_pack_blob(pack_path, pack_sha, expected_size=expected_size)
            return int(info["pack_size"])
        except pack_mod.UnitPackRefused as exc:
            if "symlink" in exc.detail:
                raise OutputTierError(SYMLINK_IN_OUTPUTS, pack_rel) from None
            raise OutputTierError(OUTPUTS_DRIFTED, f"{rel} ({exc.detail})") from None

    try:
        fd = os.open(pack_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise OutputTierError(SYMLINK_IN_OUTPUTS, pack_rel) from None
        raise OutputTierError(OUTPUTS_DRIFTED, f"{pack_rel} (unreadable: {exc.strerror})") from None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
            raise OutputTierError(OUTPUTS_DRIFTED, f"{pack_rel} (replaced while verifying)")
        if expected_size is not None and fst.st_size != expected_size:
            raise OutputTierError(
                OUTPUTS_DRIFTED,
                f"{pack_rel} (size {fst.st_size} does not match pack_size {expected_size})",
            )
        digest = hashlib.sha256()
        total_bytes = 0
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
                total_bytes += len(chunk)
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)

    if expected_size is not None and total_bytes != expected_size:
        raise OutputTierError(
            OUTPUTS_DRIFTED,
            f"{pack_rel} (size {total_bytes} does not match pack_size {expected_size})",
        )
    if digest.hexdigest() != pack_sha:
        raise OutputTierError(OUTPUTS_DRIFTED, f"{pack_rel} (differs from pack_sha256)")
    return total_bytes


def _read_and_check_index(
    root_path: Path,
    rel: str,
    record: Mapping[str, Any],
    record_name: str,
    pack_name: str,
    index_name: str,
    index_sha: str,
    *,
    pack_mod: Any,
) -> tuple[dict[str, str], int]:
    index_rel = f"{rel}/{index_name}"
    raw_idx = _read_plain_regular_bytes(root_path, index_rel)
    if hashlib.sha256(raw_idx).hexdigest() != index_sha:
        raise OutputTierError(
            OUTPUTS_DRIFTED, f"{rel} ({index_name} differs from index_sha256)"
        )
    try:
        idx_doc = json.loads(raw_idx.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise OutputTierError(
            OUTPUTS_DRIFTED, f"{rel} (invalid {index_name} JSON: {exc})"
        ) from None
    members = idx_doc.get("members") if isinstance(idx_doc, dict) else None
    if not isinstance(members, dict):
        raise OutputTierError(OUTPUTS_DRIFTED, f"{rel} ({index_name} missing members mapping)")

    n_members = record["storage"].get("n_members")
    if n_members is not None and (
        isinstance(n_members, bool) or not isinstance(n_members, int) or n_members != len(members)
    ):
        raise OutputTierError(
            OUTPUTS_DRIFTED,
            f"{rel} ({index_name} member count {len(members)} != storage.n_members {n_members})",
        )

    excluded = {record_name, pack_name, index_name}
    member_shas: dict[str, str] = {}
    for mrel, meta in members.items():
        plain_ok = (
            pack_mod.is_plain_relpath(mrel)
            if pack_mod is not None
            else (isinstance(mrel, str) and check_root_syntax(mrel) is None)
        )
        if (
            not isinstance(mrel, str)
            or not plain_ok
            or mrel in excluded
            or not isinstance(meta, dict)
            or not isinstance(meta.get("sha256"), str)
            or not meta["sha256"]
        ):
            raise OutputTierError(
                OUTPUTS_DRIFTED, f"{rel} (bad member entry {mrel!r} in {index_name})"
            )
        member_shas[mrel] = meta["sha256"]
    return member_shas, len(members)


class CisternalUnitPackReader:
    """Reader for ``alynxr.unit_pack/1`` and ``xtrax.unit_pack/1`` directories via ``cisternal_core.pack``."""

    def is_unit_dir(self, root_path: Path, rel: str) -> bool:
        """True if ``root_path / rel`` contains ``unit.json`` or ``alynxr_unit.json``."""
        unit_dir = root_path / rel
        return os.path.lexists(unit_dir / UNIT_RECORD_FILENAME) or os.path.lexists(
            unit_dir / ALYNXR_RECORD_FILENAME
        )

    def read_unit(
        self, root_path: Path, rel: str, expected_content_digest: str
    ) -> PackedUnitInfo:
        """Verify packed unit metadata without unpacking inner frames of ``members.tar.zst``."""
        record_name = _resolve_record_name(root_path / rel)
        unit_rel = f"{rel}/{record_name}"
        raw_unit = _read_plain_regular_bytes(root_path, unit_rel)
        try:
            record = json.loads(raw_unit.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise OutputTierError(
                OUTPUTS_DRIFTED, f"{rel} (unreadable {record_name}: {exc})"
            ) from None
        if not isinstance(record, dict):
            raise OutputTierError(
                OUTPUTS_DRIFTED, f"{rel} ({record_name} is not a JSON object)"
            )

        _provider, pack_mod = _load_pack_backend()
        pack_name, index_name, pack_sha, index_sha, storage_schema, storage_format = (
            _validate_storage_header(rel, record, record_name)
        )
        index_rel = f"{rel}/{index_name}"
        pack_rel = f"{rel}/{pack_name}"
        unit_sha = hashlib.sha256(raw_unit).hexdigest()

        pack_size_raw = record["storage"].get("pack_size")
        expected_pack_size: int | None = int(pack_size_raw) if isinstance(pack_size_raw, int) and not isinstance(pack_size_raw, bool) else None

        # Completion stamp (alynxr.fold_unit/1) path: verify stamp + index + optional record_sha256 + pack blob.
        if record_name == ALYNXR_RECORD_FILENAME or record.get("schema") == "alynxr.fold_unit/1":
            if record.get("complete") is not True:
                raise OutputTierError(
                    OUTPUTS_DRIFTED, f"{rel} ({record_name} completion stamp is not complete)"
                )
            member_shas, n_members = _read_and_check_index(
                root_path,
                rel,
                record,
                record_name,
                pack_name,
                index_name,
                index_sha,
                pack_mod=pack_mod,
            )
            inner_record = record.get("record")
            inner_record_sha = record.get("record_sha256")
            if (
                isinstance(inner_record, str)
                and inner_record
                and member_shas.get(inner_record) != inner_record_sha
            ):
                raise OutputTierError(
                    OUTPUTS_DRIFTED,
                    f"{rel} ({record_name} record_sha256 mismatch for {inner_record!r})",
                )
            computed_content_digest = digest_of_unit_members(member_shas)
            if expected_content_digest != computed_content_digest:
                raise OutputTierError(OUTPUTS_DRIFTED, f"{rel} (content_digest differs)")
            verified_pack_size = _verify_pack_blob(
                root_path,
                rel,
                pack_rel,
                pack_sha,
                expected_size=expected_pack_size,
                pack_mod=pack_mod,
            )
            return PackedUnitInfo(
                relpath=rel,
                content_digest=computed_content_digest,
                record_digest=str(inner_record_sha or unit_sha),
                storage_schema=str(storage_schema or storage_format),
                n_members=n_members,
                members=(
                    PackedUnitMember(index_rel, index_sha, None),
                    PackedUnitMember(pack_rel, pack_sha, verified_pack_size),
                    PackedUnitMember(unit_rel, unit_sha, len(raw_unit)),
                ),
            )

        # Standard unit.json (xtrax.unit/1) path: check symlinks & pack blob, and delegate to cisternal_core.pack.
        _read_plain_regular_bytes(root_path, index_rel)
        verified_pack_size = _verify_pack_blob(
            root_path,
            rel,
            pack_rel,
            pack_sha,
            expected_size=expected_pack_size,
            pack_mod=pack_mod,
        )
        if pack_mod is not None and storage_format == "tar.zst+frame-index/1":
            try:
                try:
                    verified = pack_mod.verify_unit_metadata(
                        root_path / rel,
                        record_name=record_name,
                        expected_content_digest=expected_content_digest,
                        verify_pack=True,
                    )
                except TypeError:
                    verified = pack_mod.verify_unit_metadata(
                        root_path / rel,
                        record_name=record_name,
                        expected_content_digest=expected_content_digest,
                    )
            except pack_mod.UnitPackRefused as exc:
                raise OutputTierError(OUTPUTS_DRIFTED, f"{rel} ({exc.detail})") from None
            return PackedUnitInfo(
                relpath=rel,
                content_digest=str(verified["content_digest"]),
                record_digest=str(verified["record_digest"]),
                storage_schema=str(verified["storage_schema"]),
                n_members=int(verified["n_members"]),
                members=(
                    PackedUnitMember(index_rel, str(verified["index_sha256"]), None),
                    PackedUnitMember(pack_rel, str(verified["pack_sha256"]), verified_pack_size),
                    PackedUnitMember(unit_rel, unit_sha, len(raw_unit)),
                ),
            )

        # Offline fallback when cisternal_core is unavailable.
        problem = unit_record_problem(record)
        if problem is not None:
            raise OutputTierError(OUTPUTS_DRIFTED, f"{rel} ({problem})")
        member_shas, n_members = _read_and_check_index(
            root_path,
            rel,
            record,
            record_name,
            pack_name,
            index_name,
            index_sha,
            pack_mod=pack_mod,
        )
        computed_content_digest = digest_of_unit_members(member_shas)
        if computed_content_digest != record["content_digest"]:
            raise OutputTierError(
                OUTPUTS_DRIFTED, f"{rel} (content_digest does not match {index_name} members)"
            )
        if expected_content_digest != record["content_digest"]:
            raise OutputTierError(OUTPUTS_DRIFTED, f"{rel} (content_digest differs)")
        return PackedUnitInfo(
            relpath=rel,
            content_digest=record["content_digest"],
            record_digest=record["record_digest"],
            storage_schema=str(storage_schema or storage_format),
            n_members=n_members,
            members=(
                PackedUnitMember(index_rel, index_sha, None),
                PackedUnitMember(pack_rel, pack_sha, verified_pack_size),
                PackedUnitMember(unit_rel, unit_sha, len(raw_unit)),
            ),
        )


InterimUnitPackReader = CisternalUnitPackReader
DEFAULT_UNIT_PACK_READER: UnitPackReader = CisternalUnitPackReader()
