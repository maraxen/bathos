"""Per-record `.bth.toml [parity.records.<id>]` config resolution (#4121).

Allows users and agents to configure `store`, `catalog`, `declaration`, and `project_root`
per parity record in `.bth.toml`, so `bth parity <cmd> --record <id>` resolves omitted flags
automatically while explicit CLI/MCP flags always override.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bathos.config import find_project_config
from bathos.errors import ParityRecordConfigError
from bathos.parity.store import validate_safe_store_segment


def load_same_agent_rule(start_dir: Path | str) -> tuple[str, Path | None]:
    """``[parity] same_agent_rule`` of the nearest ``.bth.toml``, and that file (``None`` if there is none).

    An unreadable file or an unknown value is refused, never read as the default.
    """
    from bathos.parity.judgement import SAME_AGENT_RULE_SESSION, SAME_AGENT_RULES

    cfg_path = find_project_config(Path(start_dir).resolve())
    if cfg_path is None:
        return SAME_AGENT_RULE_SESSION, None
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ParityRecordConfigError(f"Cannot parse {cfg_path}: {exc}") from exc
    parity_tbl = data.get("parity")
    if parity_tbl is None:
        return SAME_AGENT_RULE_SESSION, cfg_path
    if not isinstance(parity_tbl, Mapping):
        raise ParityRecordConfigError(f"{cfg_path}: [parity] must be a TOML table")
    value = parity_tbl.get("same_agent_rule", SAME_AGENT_RULE_SESSION)
    if value not in SAME_AGENT_RULES:
        raise ParityRecordConfigError(
            f"{cfg_path}: [parity] same_agent_rule must be one of {', '.join(SAME_AGENT_RULES)}; "
            f"got {value!r}"
        )
    return value, cfg_path


def same_agent_rule_warnings(start_dir: Path | str) -> list[str]:
    """Settings that look like ``[parity] same_agent_rule`` but are not read."""
    cfg_path = find_project_config(Path(start_dir).resolve())
    if cfg_path is None:
        return []
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return []  # load_same_agent_rule refuses this file
    parity = data.get("parity")
    parity = parity if isinstance(parity, Mapping) else {}
    records = parity.get("records")
    tables: list[tuple[str, Mapping[str, Any]]] = [("", data), ("parity", parity)]
    if isinstance(records, Mapping):
        tables += [
            (f"parity.records.{k}", v) for k, v in records.items() if isinstance(v, Mapping)
        ]
    found: list[str] = []
    for table, keys in tables:
        for key in keys:
            alike = key.lower().replace("-", "_").startswith("same_agent")
            if alike and not (table == "parity" and key == "same_agent_rule"):
                where = f"[{table}] {key}" if table else key
                found.append(
                    f"{cfg_path}: {where} is ignored; the setting is [parity] same_agent_rule"
                )
    return found


ALLOWED_RECORD_CONFIG_KEYS: frozenset[str] = frozenset(
    {"store", "catalog", "declaration", "project_root"}
)

_VERSIONED_RESULT_RE_TMPL = r"^{stem}\.v(\d+)\.parity\.result\.json$"
_VERSIONED_REPORT_RE_TMPL = r"^{prefix}\.v(\d+)\.parity\.report\.json$"


@dataclass(frozen=True)
class RecordConfig:
    """Parsed `[parity.records.<id>]` entry from `.bth.toml`."""

    record_id: str
    config_path: Path
    store: Path | None = None
    catalog: Path | None = None
    declaration: Path | None = None
    project_root: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "config_path": str(self.config_path),
            "store": str(self.store) if self.store is not None else None,
            "catalog": str(self.catalog) if self.catalog is not None else None,
            "declaration": str(self.declaration) if self.declaration is not None else None,
            "project_root": str(self.project_root) if self.project_root is not None else None,
        }


@dataclass(frozen=True)
class ResolvedRecordOptions:
    """Effective paths/flags after merging explicit overrides with `[parity.records.<id>]`."""

    record_id: str | None
    config_path: Path | None
    from_config: bool
    store: str | None = None
    store_source: str | None = None
    catalog: str | None = None
    catalog_source: str | None = None
    declaration: str | None = None
    declaration_source: str | None = None
    project_root: str | None = None
    project_root_source: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "config_path": str(self.config_path) if self.config_path is not None else None,
            "from_config": self.from_config,
            "store": self.store,
            "store_source": self.store_source,
            "catalog": self.catalog,
            "catalog_source": self.catalog_source,
            "declaration": self.declaration,
            "declaration_source": self.declaration_source,
            "project_root": self.project_root,
            "project_root_source": self.project_root_source,
        }

    def format_summary(self) -> str:
        """Return a concise single-line summary of resolved options and their sources."""
        label = self.record_id or "<unset>"
        origin = f" from {self.config_path}" if self.config_path is not None else ""
        fields: list[str] = []
        for name, val, src in (
            ("store", self.store, self.store_source),
            ("catalog", self.catalog, self.catalog_source),
            ("declaration", self.declaration, self.declaration_source),
            ("project_root", self.project_root, self.project_root_source),
        ):
            if val is not None:
                fields.append(f"{name}={val} ({src})")
        detail = ", ".join(fields) if fields else "no configured paths"
        return f"resolved parity record {label}{origin}: {detail}"


def _resolve_config_path_value(raw: Any, *, key: str, base_dir: Path, cfg_path: Path) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ParityRecordConfigError(
            f"{cfg_path}: [parity.records.*].{key} must be a non-empty string, got {raw!r}"
        )
    expanded = Path(raw.strip()).expanduser()
    if not expanded.is_absolute():
        expanded = base_dir / expanded
    return expanded.resolve()


def looks_like_path_target(value: str | None) -> bool:
    """Return True when a positional target string looks like a file/path rather than a record id."""
    s = (value or "").strip()
    if not s:
        return False
    if s.endswith((".toml", ".json")):
        return True
    p = Path(s)
    if p.is_absolute() or p.exists():
        return True
    return ("/" in s or "\\" in s) and not s.startswith("..")


def _find_config_for_record(
    record_id: str,
    *,
    start_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> Path | None:
    if config_path is not None:
        p = Path(config_path).expanduser().resolve()
        if not p.is_file():
            raise ParityRecordConfigError(f"Parity config file not found: {p}")
        return p
    anchor = (
        Path(start_dir).expanduser().resolve() if start_dir is not None else Path.cwd().resolve()
    )
    if anchor.is_file():
        anchor = anchor.parent
    # First check nearest .bth.toml; if it lacks [parity.records.<id>], walk up in case of nested sub-projects.
    cur = anchor
    first_cfg = find_project_config(cur)
    if first_cfg is None:
        return None
    for candidate_dir in (cur, *cur.parents):
        cand = candidate_dir / ".bth.toml"
        if not cand.is_file():
            continue
        try:
            parsed = tomllib.loads(cand.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ParityRecordConfigError(f"Cannot parse {cand}: {exc}") from exc
        parity_tbl = parsed.get("parity")
        if isinstance(parity_tbl, Mapping):
            recs = parity_tbl.get("records")
            if isinstance(recs, Mapping) and record_id in recs:
                return cand.resolve()
    return first_cfg.resolve()


def load_record_config(
    record_id: str,
    *,
    start_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> RecordConfig | None:
    """Load `[parity.records.<record_id>]` from `.bth.toml`, returning `None` if absent."""
    try:
        clean_id = validate_safe_store_segment(record_id, "record_id")
    except ValueError as exc:
        raise ParityRecordConfigError(str(exc)) from exc
    cfg_path = _find_config_for_record(clean_id, start_dir=start_dir, config_path=config_path)
    if cfg_path is None:
        return None

    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ParityRecordConfigError(f"Cannot parse {cfg_path}: {exc}") from exc

    parity_tbl = data.get("parity")
    if parity_tbl is None:
        return None
    if not isinstance(parity_tbl, Mapping):
        raise ParityRecordConfigError(f"{cfg_path}: [parity] must be a TOML table")

    records_tbl = parity_tbl.get("records")
    if records_tbl is None:
        return None
    if not isinstance(records_tbl, Mapping):
        raise ParityRecordConfigError(f"{cfg_path}: [parity.records] must be a TOML table")

    entry = records_tbl.get(clean_id)
    if entry is None:
        return None
    if not isinstance(entry, Mapping):
        raise ParityRecordConfigError(
            f"{cfg_path}: [parity.records.{clean_id}] must be a TOML table"
        )

    unknown = sorted(set(entry) - ALLOWED_RECORD_CONFIG_KEYS)
    if unknown:
        raise ParityRecordConfigError(
            f"{cfg_path}: [parity.records.{clean_id}] has unknown key(s) {unknown}; "
            f"allowed: {sorted(ALLOWED_RECORD_CONFIG_KEYS)}"
        )

    cfg_dir = cfg_path.parent.resolve()
    proj_root: Path | None = None
    if "project_root" in entry:
        proj_root = _resolve_config_path_value(
            entry["project_root"], key="project_root", base_dir=cfg_dir, cfg_path=cfg_path
        )
    rel_base = proj_root if proj_root is not None else cfg_dir

    store = (
        _resolve_config_path_value(
            entry["store"], key="store", base_dir=rel_base, cfg_path=cfg_path
        )
        if "store" in entry
        else None
    )
    catalog = (
        _resolve_config_path_value(
            entry["catalog"], key="catalog", base_dir=rel_base, cfg_path=cfg_path
        )
        if "catalog" in entry
        else None
    )
    declaration = (
        _resolve_config_path_value(
            entry["declaration"], key="declaration", base_dir=rel_base, cfg_path=cfg_path
        )
        if "declaration" in entry
        else None
    )

    return RecordConfig(
        record_id=clean_id,
        config_path=cfg_path,
        store=store,
        catalog=catalog,
        declaration=declaration,
        project_root=proj_root,
    )


def list_configured_records(
    *,
    start_dir: Path | str | None = None,
    config_path: Path | str | None = None,
) -> dict[str, RecordConfig]:
    """Return all `[parity.records.<id>]` entries from the nearest `.bth.toml`."""
    if config_path is not None:
        cfg_path: Path | None = Path(config_path).expanduser().resolve()
    else:
        anchor = (
            Path(start_dir).expanduser().resolve()
            if start_dir is not None
            else Path.cwd().resolve()
        )
        if anchor.is_file():
            anchor = anchor.parent
        cfg_path = find_project_config(anchor)
    if cfg_path is None or not cfg_path.is_file():
        return {}
    try:
        data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ParityRecordConfigError(f"Cannot parse {cfg_path}: {exc}") from exc
    parity_tbl = data.get("parity")
    if not isinstance(parity_tbl, Mapping):
        return {}
    records_tbl = parity_tbl.get("records")
    if not isinstance(records_tbl, Mapping):
        return {}
    out: dict[str, RecordConfig] = {}
    for rid in sorted(records_tbl):
        cfg = load_record_config(str(rid), config_path=cfg_path)
        if cfg is not None:
            out[str(rid)] = cfg
    return out


def resolve_record_options(
    record_id: str | None = None,
    *,
    parity_store: str | Path | None = None,
    catalog_dir: str | Path | None = None,
    decl_path: str | Path | None = None,
    project_root: str | Path | None = None,
    start_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    require_config_entry: bool = False,
) -> ResolvedRecordOptions:
    """Merge explicit options with `[parity.records.<record_id>]` from `.bth.toml`.

    Explicit arguments always win over config values.
    """
    clean_id = str(record_id or "").strip() or None
    exp_store = (
        str(parity_store).strip()
        if parity_store is not None and str(parity_store).strip()
        else None
    )
    exp_cat = (
        str(catalog_dir).strip() if catalog_dir is not None and str(catalog_dir).strip() else None
    )
    exp_decl = str(decl_path).strip() if decl_path is not None and str(decl_path).strip() else None
    exp_root = (
        str(project_root).strip()
        if project_root is not None and str(project_root).strip()
        else None
    )

    cfg: RecordConfig | None = None
    if clean_id is not None:
        if start_dir is not None or exp_root is not None:
            lookup_dir = start_dir if start_dir is not None else exp_root
            cfg = load_record_config(clean_id, start_dir=lookup_dir, config_path=config_path)
        else:
            # Check cwd first so an explicit --decl-path outside the repo still finds repo .bth.toml,
            # then fall back to decl_path.parent if cwd has no matching record entry.
            cfg = load_record_config(clean_id, start_dir=None, config_path=config_path)
            if cfg is None and exp_decl is not None:
                cfg = load_record_config(
                    clean_id,
                    start_dir=Path(exp_decl).expanduser().resolve().parent,
                    config_path=config_path,
                )
        if cfg is None and require_config_entry:
            raise ParityRecordConfigError(
                f"No [parity.records.{clean_id}] entry found in .bth.toml"
            )

    if exp_store is not None:
        eff_store: str | None = exp_store
        store_src: str | None = "cli"
    elif cfg is not None and cfg.store is not None:
        eff_store = str(cfg.store)
        store_src = "config"
    else:
        eff_store = None
        store_src = None

    if exp_cat is not None:
        eff_cat: str | None = exp_cat
        cat_src: str | None = "cli"
    elif cfg is not None and cfg.catalog is not None:
        eff_cat = str(cfg.catalog)
        cat_src = "config"
    else:
        eff_cat = None
        cat_src = None

    if exp_decl is not None:
        eff_decl: str | None = exp_decl
        decl_src: str | None = "cli"
    elif cfg is not None and cfg.declaration is not None:
        eff_decl = str(cfg.declaration)
        decl_src = "config"
    else:
        eff_decl = None
        decl_src = None

    if exp_root is not None:
        eff_root: str | None = exp_root
        root_src: str | None = "cli"
    elif cfg is not None and cfg.project_root is not None:
        eff_root = str(cfg.project_root)
        root_src = "config"
    elif cfg is not None:
        eff_root = str(cfg.config_path.parent)
        root_src = "config"
    else:
        eff_root = None
        root_src = None

    return ResolvedRecordOptions(
        record_id=clean_id,
        config_path=cfg.config_path if cfg is not None else None,
        from_config=cfg is not None,
        store=eff_store,
        store_source=store_src,
        catalog=eff_cat,
        catalog_source=cat_src,
        declaration=eff_decl,
        declaration_source=decl_src,
        project_root=eff_root,
        project_root_source=root_src,
    )


def declaration_stem(decl_path: Path) -> str:
    """Return the stem before `.parity.bth.toml` (or `.toml`)."""
    name = decl_path.name
    if name.endswith(".parity.bth.toml"):
        return name[: -len(".parity.bth.toml")]
    return decl_path.stem


def discover_record_results(
    decl_path: Path, record_id: str | None = None
) -> list[tuple[int, Path]]:
    """Return ``[(version_num, path), ...]`` sorted oldest-to-newest for a declaration."""
    dpath = decl_path.resolve()
    parent = dpath.parent
    if not parent.is_dir():
        return []
    stem = declaration_stem(dpath)
    prefixes = [stem]
    if record_id and record_id not in prefixes:
        prefixes.append(record_id)

    found: dict[Path, int] = {}
    for pref in prefixes:
        unversioned = (parent / f"{pref}.parity.result.json").resolve()
        if unversioned.is_file():
            found.setdefault(unversioned, 1)
        pat = re.compile(_VERSIONED_RESULT_RE_TMPL.format(stem=re.escape(pref)))
        for cand in sorted(parent.glob(f"{pref}.v*.parity.result.json")):
            m = pat.match(cand.name)
            if m:
                found[cand.resolve()] = int(m.group(1))
    return sorted(((ver, p) for p, ver in found.items()), key=lambda item: (item[0], str(item[1])))


def discover_record_reports(
    decl_path: Path, record_id: str | None = None
) -> list[tuple[int, Path]]:
    """Return ``[(version_num, path), ...]`` sorted oldest-to-newest for a declaration/record."""
    dpath = decl_path.resolve()
    parent = dpath.parent
    if not parent.is_dir():
        return []
    stem = declaration_stem(dpath)
    prefixes: list[str] = []
    if record_id:
        prefixes.append(record_id)
    if stem not in prefixes:
        prefixes.append(stem)

    found: dict[Path, int] = {}
    for pref in prefixes:
        unversioned = (parent / f"{pref}.parity.report.json").resolve()
        if unversioned.is_file():
            found.setdefault(unversioned, 1)
        pat = re.compile(_VERSIONED_REPORT_RE_TMPL.format(prefix=re.escape(pref)))
        for cand in sorted(parent.glob(f"{pref}.v*.parity.report.json")):
            m = pat.match(cand.name)
            if m:
                found[cand.resolve()] = int(m.group(1))
    return sorted(
        ((ver, p) for p, ver in found.items()),
        key=lambda item: (item[0], item[1].stat().st_mtime, str(item[1])),
    )


def next_versioned_paths(decl_path: Path, record_id: str) -> tuple[Path, Path]:
    """Return ``(new_result_path, new_report_path)`` using the next unused ``.v<N>`` suffix."""
    dpath = decl_path.resolve()
    parent = dpath.parent
    stem = declaration_stem(dpath)
    existing_res = discover_record_results(dpath, record_id)
    existing_rep = discover_record_reports(dpath, record_id)
    max_v = max([ver for ver, _ in existing_res] + [ver for ver, _ in existing_rep] + [0])
    next_v = max_v + 1 if max_v >= 1 else 2
    # If no prior unversioned or versioned files exist at all, v1 is clean and explicit.
    if not existing_res and not existing_rep:
        next_v = 1
    while True:
        res_cand = (parent / f"{stem}.v{next_v}.parity.result.json").resolve()
        rep_cand = (parent / f"{stem}.v{next_v}.parity.report.json").resolve()
        if not res_cand.exists() and not rep_cand.exists():
            return res_cand, rep_cand
        next_v += 1
