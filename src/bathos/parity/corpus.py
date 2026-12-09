"""Pure-stdlib corpus lists, input hashing, disjointness, and rejection classification (WP59).

CRITICAL: this module MUST NEVER import `numpy`, `jax`, or `torch` (Spec 261123 §8.2).
Implements §3.4 corpus cells, §3.11.1 `rejects_with` vs `crashed` classification, and
`Run.input_digests` capture/verification per D7.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from bathos.parity.npy_stdlib import StringArray, canonical_array_digest, coerce_to_raw_array
from bathos.parity.store import ParityStore

_HEX64_RE = re.compile(r"^[0-9a-f]{64}\Z")

PER_INPUT_STATUSES = frozenset({"accepted", "rejected", "crashed"})


class CorpusError(ValueError):
    """Raised when a corpus list, input digest, disjointness, or input file fails validation."""


def is_hex64(value: Any) -> bool:
    """Return True if *value* is a lowercase 64-character hexadecimal SHA-256 string."""
    return isinstance(value, str) and bool(_HEX64_RE.match(value))


def validate_corpus_digests(digests: Any) -> list[str]:
    """Validate a canonical corpus digest list (non-empty, lowercase 64-hex, unique, sorted ascending)."""
    if isinstance(digests, (str, bytes)) or not isinstance(digests, Sequence):
        raise CorpusError("Corpus digest list must be a JSON array / sequence of 64-hex strings")
    if not digests:
        raise CorpusError("Corpus digest list must not be empty")
    out: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(digests):
        if not is_hex64(item):
            raise CorpusError(
                f"Corpus digest at index {idx} must be lowercase 64-hex sha256, got {item!r}"
            )
        if item in seen:
            raise CorpusError(f"Duplicate digest in corpus list: {item}")
        seen.add(item)
        out.append(item)
    if out != sorted(out):
        raise CorpusError("Corpus digest list must be sorted strictly ascending (non-canonical order)")
    return out


def canonical_corpus_bytes(digests: Sequence[str]) -> bytes:
    """Serialize a validated canonical corpus list to compact UTF-8 JSON bytes."""
    validated = validate_corpus_digests(digests)
    return json.dumps(validated, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def corpus_sha256(digests: Sequence[str]) -> str:
    """Compute SHA-256 of the canonical JSON bytes of *digests*."""
    return hashlib.sha256(canonical_corpus_bytes(digests)).hexdigest()


def parse_corpus_bytes(raw: bytes, *, expected_sha256: str | None = None) -> list[str]:
    """Parse and strictly validate canonical corpus JSON bytes from a store blob."""
    if expected_sha256 is not None:
        if not is_hex64(expected_sha256):
            raise CorpusError(f"Invalid corpus_sha256: {expected_sha256!r}")
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != expected_sha256:
            raise CorpusError(
                f"Corpus blob sha256 mismatch: expected {expected_sha256}, got {actual_sha}"
            )
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise CorpusError(f"Corpus list blob is not valid UTF-8: {exc}") from exc
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CorpusError(f"Corpus list blob is not valid JSON: {exc}") from exc
    validated = validate_corpus_digests(parsed)
    canonical = json.dumps(validated, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    if raw != canonical:
        raise CorpusError("Corpus list blob bytes are not canonical JSON (unexpected whitespace or encoding)")
    return validated


def store_corpus_list(store: ParityStore, digests: Sequence[str]) -> str:
    """Validate and store canonical corpus JSON bytes in *store*; return ``corpus_sha256``."""
    raw = canonical_corpus_bytes(digests)
    return store.put_bytes(raw)


def load_corpus_list(store: ParityStore, expected_sha256: str) -> list[str]:
    """Load, verify, and parse a canonical corpus list from *store*."""
    if not is_hex64(expected_sha256):
        raise CorpusError(f"Invalid corpus_sha256: {expected_sha256!r}")
    try:
        raw = store.get_bytes(expected_sha256)
    except (FileNotFoundError, ValueError, OSError) as exc:
        raise CorpusError(f"Corpus list {expected_sha256} unavailable or corrupt: {exc}") from exc
    return parse_corpus_bytes(raw, expected_sha256=expected_sha256)


def hash_file_input(path: Path | str) -> str:
    """Return lowercase 64-hex SHA-256 of the raw bytes of *path*."""
    p = Path(path)
    if not p.is_file():
        raise CorpusError(f"Input file not found or not a regular file: {path}")
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def hash_array_input(arr: Any) -> str:
    """Return canonical array digest for a numeric/bool array or :class:`StringArray`."""
    if isinstance(arr, StringArray):
        return arr.canonical_digest()
    raw = coerce_to_raw_array(arr)
    return canonical_array_digest(raw.dtype, raw.shape, raw.data)


def hash_input_files(paths: Sequence[Path | str]) -> list[str]:
    """Hash a non-empty sequence of input files into a sorted unique digest list."""
    if not paths:
        raise CorpusError("At least one input file is required")
    digests = {hash_file_input(p) for p in paths}
    return sorted(digests)


def check_corpus_disjointness(
    corpora_by_use: Mapping[str, Sequence[tuple[str, Sequence[str]]]],
) -> list[tuple[str, str, str, list[str]]]:
    """Check pairwise disjointness across corpus cells of each use.

    Returns a list of ``(use_id, cell_id_a, cell_id_b, overlapping_digests)`` for any pair
    within the same ``use_id`` whose corpus lists share at least one input digest.
    """
    overlaps: list[tuple[str, str, str, list[str]]] = []
    for use_id, cells in sorted(corpora_by_use.items()):
        seen_sets: list[tuple[str, set[str]]] = [(cid, set(digests)) for cid, digests in cells]
        for i in range(len(seen_sets)):
            cid_a, set_a = seen_sets[i]
            for j in range(i + 1, len(seen_sets)):
                cid_b, set_b = seen_sets[j]
                shared = set_a & set_b
                if shared:
                    overlaps.append((use_id, cid_a, cid_b, sorted(shared)))
    return overlaps


def validate_rejects_with(rejects_with: Any) -> tuple[frozenset[str], frozenset[int]]:
    """Validate and split a ``[[use]].rejects_with`` list into exception names and exit codes."""
    if rejects_with is None:
        return frozenset(), frozenset()
    if isinstance(rejects_with, (str, bytes)) or not isinstance(rejects_with, Sequence):
        raise CorpusError("rejects_with must be a list of exception type names or integer exit statuses")
    exc_names: set[str] = set()
    exit_codes: set[int] = set()
    for item in rejects_with:
        if isinstance(item, bool):
            raise CorpusError(f"rejects_with entry must not be bool: {item!r}")
        if isinstance(item, str):
            stripped = item.strip()
            if not stripped:
                raise CorpusError("rejects_with string entry must be non-empty")
            exc_names.add(stripped)
        elif isinstance(item, int):
            if item == 0:
                raise CorpusError("rejects_with exit status must be non-zero (0 indicates acceptance)")
            exit_codes.add(item)
        else:
            raise CorpusError(
                f"rejects_with entry must be non-empty str or int exit status, got {type(item).__name__}"
            )
    return frozenset(exc_names), frozenset(exit_codes)


def classify_per_input_outcome(
    rejects_with: Sequence[str | int] | None,
    *,
    returned: bool = False,
    exception_name: str | None = None,
    exit_status: int | None = None,
    timed_out: bool = False,
    signal_num: int | None = None,
) -> str:
    """Classify a single input call as ``'accepted'``, ``'rejected'``, or ``'crashed'`` (§3.4)."""
    allowed_excs, allowed_codes = validate_rejects_with(rejects_with)
    if timed_out or signal_num is not None:
        return "crashed"
    if exit_status is not None:
        if isinstance(exit_status, bool):
            raise CorpusError("exit_status must be an integer, not bool")
        if exit_status < 0:
            return "crashed"
        if exit_status == 0:
            return "accepted" if returned or exception_name is None else "crashed"
        return "rejected" if exit_status in allowed_codes else "crashed"
    if exception_name is not None:
        return "rejected" if exception_name.strip() in allowed_excs else "crashed"
    if returned:
        return "accepted"
    return "crashed"


def compare_per_input_statuses(ours_status: str, ref_status: str) -> tuple[bool, str]:
    """Compare per-input outcomes for ``ours`` and ``reference`` (§3.4).

    - Any crash NEVER agrees (not even crash vs crash).
    - Both rejected -> agrees (rejection reasons are not compared).
    - One accepted, one rejected -> disagrees.
    - Both accepted -> caller proceeds to output comparison.
    """
    if ours_status not in PER_INPUT_STATUSES or ref_status not in PER_INPUT_STATUSES:
        raise CorpusError(
            f"Invalid per-input status pair ({ours_status!r}, {ref_status!r}); "
            f"expected one of {sorted(PER_INPUT_STATUSES)}"
        )
    if ours_status == "crashed" or ref_status == "crashed":
        return False, "crashed"
    if ours_status == "rejected" and ref_status == "rejected":
        return True, "both_rejected"
    if ours_status != ref_status:
        return False, "rejection_mismatch"
    return True, "both_accepted"


_EXIT_STATUS_RE = re.compile(r"^exit_status\s*=\s*(-?\d+)(?:\b|$)")


def is_typed_refusal_in_rejects_with(
    side_entry: Mapping[str, Any],
    rejects_with: Sequence[str | int] | None,
) -> bool:
    """True when a rejected per-input *side_entry* emitted a typed refusal listed in *rejects_with*."""
    if not isinstance(side_entry, Mapping) or side_entry.get("status") != "rejected":
        return False
    allowed_excs, allowed_codes = validate_rejects_with(rejects_with)
    if not allowed_excs and not allowed_codes:
        return False
    raw_code = side_entry.get("refusal_code")
    if isinstance(raw_code, str) and raw_code.strip():
        code = raw_code.strip()
        if code in allowed_excs:
            return True
        return code.isdigit() and int(code) in allowed_codes
    if isinstance(raw_code, int) and not isinstance(raw_code, bool):
        return raw_code in allowed_codes
    reason = str(side_entry.get("reason") or "").strip()
    if not reason:
        return False
    if reason in allowed_excs:
        return True
    head = reason.split(":", 1)[0].split("(", 1)[0].strip()
    if head in allowed_excs:
        return True
    m = _EXIT_STATUS_RE.search(reason)
    return m is not None and int(m.group(1)) in allowed_codes


def compare_per_input_refusal_codes(
    ours_side: Mapping[str, Any],
    ref_side: Mapping[str, Any] | None,
) -> tuple[bool, str | None, str | None]:
    """Compare optional per-input ``refusal_code`` values on ``both_rejected`` (opt-in)."""
    ours_raw = ours_side.get("refusal_code") if isinstance(ours_side, Mapping) else None
    ref_raw = ref_side.get("refusal_code") if isinstance(ref_side, Mapping) else None
    ours_code = ours_raw.strip() if isinstance(ours_raw, str) and ours_raw.strip() else None
    ref_code = ref_raw.strip() if isinstance(ref_raw, str) and ref_raw.strip() else None
    agreed = ours_code is not None and ref_code is not None and ours_code == ref_code
    return agreed, ours_code, ref_code


def canonical_input_digests_json(digests: Iterable[str]) -> str | None:
    """Return canonical sorted unique 64-hex JSON array, or ``None`` when empty (never ``'[]'``)."""
    unique = sorted({d.strip().lower() for d in digests if isinstance(d, str) and d.strip()})
    if not unique:
        return None
    for d in unique:
        if not is_hex64(d):
            raise CorpusError(f"Invalid input sha256 digest: {d!r}")
    return json.dumps(unique, separators=(",", ":"), ensure_ascii=True)


def _resolve_input_path(raw: str, base_dir: Path) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else (base_dir / p)


def _verify_or_store_file(path: Path, store: ParityStore | None) -> str:
    if not path.is_file():
        raise CorpusError(f"Declared input file not found: {path}")
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if store is not None:
        if store.has(digest):
            try:
                stored = store.get_bytes(digest)
            except (FileNotFoundError, ValueError, OSError) as exc:
                raise CorpusError(
                    f"Stored bytes for declared input {path} ({digest}) failed verification: {exc}"
                ) from exc
            if stored != data:
                raise CorpusError(
                    f"Stored bytes for declared input {path} ({digest}) do not match file bytes"
                )
        else:
            store.put_bytes(data)
    return digest


def _verify_stored_digest(digest: str, store: ParityStore | None) -> str:
    if not is_hex64(digest):
        raise CorpusError(f"Invalid declared input digest: {digest!r}")
    if store is not None:
        try:
            store.get_bytes(digest)
        except (FileNotFoundError, ValueError, OSError) as exc:
            raise CorpusError(
                f"Declared input digest {digest} missing or mismatched in parity store: {exc}"
            ) from exc
    return digest


def capture_run_input_digests(
    input_specs: Sequence[str] = (),
    *,
    corpus_file: Path | str | None = None,
    base_dir: Path | None = None,
    store: ParityStore | None = None,
) -> str | None:
    """Resolve declared run inputs / ``corpus_file``, verify/store in *store*, and format ``Run.input_digests``.

    Returns canonical JSON array of sorted unique 64-hex digests, or ``None`` when no inputs
    were declared (never ``'[]'``). Raises :class:`CorpusError` on missing files, empty corpus
    declarations, or stored-byte digest mismatches.
    """
    eff_base = (base_dir or Path.cwd()).resolve()
    digests: set[str] = set()
    declared_any = False

    if input_specs:
        declared_any = True
        for spec in input_specs:
            if not isinstance(spec, str) or not spec.strip():
                raise CorpusError(f"Declared input entry must be a non-empty string, got {spec!r}")
            s = spec.strip()
            p = _resolve_input_path(s, eff_base)
            if p.exists():
                digests.add(_verify_or_store_file(p, store))
            elif is_hex64(s):
                digests.add(_verify_stored_digest(s, store))
            else:
                raise CorpusError(f"Declared input file not found: {p}")

    if corpus_file is not None and str(corpus_file).strip():
        declared_any = True
        cf_path = _resolve_input_path(str(corpus_file).strip(), eff_base)
        if not cf_path.is_file():
            raise CorpusError(f"Declared corpus_file not found: {cf_path}")
        try:
            parsed = json.loads(cf_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CorpusError(f"Malformed corpus_file {cf_path}: {exc}") from exc
        if not isinstance(parsed, list) or not parsed:
            raise CorpusError(f"Declared corpus_file {cf_path} must be a non-empty JSON array")
        for item in parsed:
            if not isinstance(item, str) or not item.strip():
                raise CorpusError(f"corpus_file {cf_path} entry must be a non-empty string, got {item!r}")
            entry = item.strip()
            if is_hex64(entry):
                digests.add(_verify_stored_digest(entry, store))
            else:
                digests.add(_verify_or_store_file(_resolve_input_path(entry, cf_path.parent), store))

    if not declared_any:
        return None
    return canonical_input_digests_json(digests)
