"""CLI --help flag (`cli_help`) and WASM binary export (`wasm_exports`) extractors."""

from __future__ import annotations

import hashlib
import json
import re
import struct
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

# Matches option definitions at start of a help line (indented 1-8 spaces), covering:
#   -s, --long ARG       help...
#   --long ARG, -s ARG   help...
#   --flag / --no-flag   help...
#   -s, --long <ARG>     help...
#       --long [a|b]     help...
_FLAG_LINE_RE = re.compile(
    r"^\s{1,8}(?P<spec>(?:-[A-Za-z0-9]|--[A-Za-z0-9][A-Za-z0-9_-]*)"
    r"(?:[^\n]*?))(?:\s{2,}(?P<help>.*)|\s*)$"
)
_FLAG_TOKEN_RE = re.compile(
    r"(?P<flag>--[A-Za-z0-9][A-Za-z0-9_-]*|-[A-Za-z0-9])"
    r"(?:(?:\s+|=)(?P<arg>(?:\{[^}]+\}|\[[^\]]+\]|<[^>]+>|[A-Z][A-Z0-9_-]*)))?"
)
_CLICK_SLASH_PAIR_RE = re.compile(
    r"(--[A-Za-z0-9][A-Za-z0-9_-]*)\s*/\s*(--no-[A-Za-z0-9][A-Za-z0-9_-]*)"
)
_DEFAULT_BRACKET_RE = re.compile(r"\[default:\s*([^\]]+)\]", re.IGNORECASE)
_DEFAULT_PAREN_RE = re.compile(r"\(default:\s*([^)]+)\)", re.IGNORECASE)
_POSSIBLE_VALUES_RE = re.compile(r"\[possible values:\s*([^\]]+)\]", re.IGNORECASE)
_BUILTIN_FLAGS = frozenset({"-h", "--help", "-V", "--version"})


def _parse_scalar_default(raw: str | None) -> Any:
    if raw is None:
        return None
    val = raw.strip().strip("'\"")
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in {"none", "null"}:
        return None
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        return val


def _infer_choices_and_type(
    arg_tokens: list[str],
    help_text: str,
    is_slash_bool: bool,
    default_val: Any,
) -> tuple[str, list[str] | None]:
    choices: list[str] | None = None
    m_pv = _POSSIBLE_VALUES_RE.search(help_text)
    if m_pv:
        choices = [c.strip().strip("'\"") for c in m_pv.group(1).split(",") if c.strip()]
    for arg in arg_tokens:
        if arg.startswith("{") and arg.endswith("}"):
            choices = [c.strip().strip("'\"") for c in arg[1:-1].split(",") if c.strip()]
            break
        if arg.startswith("[") and arg.endswith("]") and "|" in arg:
            choices = [c.strip().strip("'\"") for c in arg[1:-1].split("|") if c.strip()]
            break
    if choices:
        return "enum", choices
    if is_slash_bool or not arg_tokens:
        return "bool", None
    hint = " ".join(arg_tokens).upper()
    if any(tok in hint for tok in ("FLOAT", "REAL", "DOUBLE", "TOL", "LR", "RATE")):
        return "float", None
    if any(
        tok in hint
        for tok in ("INT", "INTEGER", "COUNT", "NUM", "SEED", "STEPS", "THREADS", "PORT")
    ):
        return "int", None
    if isinstance(default_val, bool):
        return "bool", None
    if isinstance(default_val, int):
        return "int", None
    if isinstance(default_val, float):
        return "float", None
    return "str", None


def extract_cli_help(
    help_text: str,
    *,
    source: str = "cli_help",
    include_builtin: bool = False,
) -> list[dict[str, Any]]:
    """Parse ``--help`` text from argparse, click, or clap CLIs into knob candidates.

    Every candidate records ``extracted == "help_text"``.
    """
    candidates: list[dict[str, Any]] = []
    seen_flags: set[str] = set()
    lines = help_text.splitlines()

    for idx, raw_line in enumerate(lines, start=1):
        # Skip section headers / blank lines / deep continuation lines.
        if not raw_line.strip() or not raw_line.lstrip().startswith("-"):
            continue
        m_line = _FLAG_LINE_RE.match(raw_line)
        if not m_line:
            continue
        spec = m_line.group("spec").strip()
        help_part = (m_line.group("help") or "").strip()

        # Check continuation line immediately following when help wrapped to next line.
        if idx < len(lines):
            nxt = lines[idx]
            if nxt.strip() and not nxt.lstrip().startswith("-") and nxt.startswith(" " * 12):
                help_part = f"{help_part} {nxt.strip()}".strip()

        slash_match = _CLICK_SLASH_PAIR_RE.search(spec)
        is_slash_bool = slash_match is not None

        tokens = list(_FLAG_TOKEN_RE.finditer(spec))
        if not tokens:
            continue

        short_flag: str | None = None
        long_flag: str | None = None
        arg_tokens: list[str] = []
        all_flags: list[str] = []
        for tok in tokens:
            flg = tok.group("flag")
            arg = tok.group("arg")
            if arg and arg.upper() == "TEXT":
                # Keep type hint.
                pass
            all_flags.append(flg)
            if flg.startswith("--"):
                if long_flag is None:
                    long_flag = flg
            elif short_flag is None:
                short_flag = flg
            if arg:
                arg_tokens.append(arg)

        primary = long_flag or short_flag
        if primary is None:
            continue
        if not include_builtin and set(all_flags) <= _BUILTIN_FLAGS:
            continue
        dedupe_key = long_flag or primary
        if dedupe_key in seen_flags:
            continue
        seen_flags.add(dedupe_key)

        default_raw: str | None = None
        m_def = _DEFAULT_BRACKET_RE.search(help_part) or _DEFAULT_PAREN_RE.search(help_part)
        if m_def:
            default_raw = m_def.group(1)
        default_val = _parse_scalar_default(default_raw)
        inferred_type, choices = _infer_choices_and_type(
            arg_tokens, help_part, is_slash_bool, default_val
        )

        canonical = primary.lstrip("-").replace("-", "_")
        if (
            canonical.startswith("no_")
            and inferred_type == "bool"
            and is_slash_bool
            and slash_match
        ):
            # Keep exact canonical form for explicit negative flags unless slash bool.
            canonical = slash_match.group(1).lstrip("-").replace("-", "_")

        candidates.append(
            {
                "canonical_name": canonical,
                "name": canonical,
                "surface_form": primary,
                "long_flag": long_flag,
                "short_flag": short_flag,
                "type": inferred_type,
                "default": default_val,
                "choices": choices,
                "help": help_part,
                "extracted": "help_text",
                "extractor_id": "cli_help",
                "evidence": {
                    "source": source,
                    "line": idx,
                    "raw_line": raw_line,
                },
            }
        )
    return candidates


def extract_cli_help_from_command(
    command: Sequence[str],
    *,
    timeout_s: float = 10.0,
    env: Mapping[str, str] | None = None,
    include_builtin: bool = False,
) -> list[dict[str, Any]]:
    """Invoke ``[*command, '--help']`` and parse its help text."""
    argv = [*command, "--help"]
    proc = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        env=dict(env) if env is not None else None,
        check=False,
    )
    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
    return extract_cli_help(
        combined,
        source=" ".join(argv),
        include_builtin=include_builtin,
    )


# ---------------------------------------------------------------------------
# Pure-stdlib WASM binary parser and `wasm_exports` extractor (WP33)
# ---------------------------------------------------------------------------

_WASM_MAGIC = b"\x00asm"
_WASM_VERSION = 1

_VALTYPE_NAMES: dict[int, str] = {
    0x7F: "i32",
    0x7E: "i64",
    0x7D: "f32",
    0x7C: "f64",
    0x7B: "v128",
    0x70: "funcref",
    0x6F: "externref",
}
_REFTYPE_NAMES: dict[int, str] = {
    0x70: "funcref",
    0x6F: "externref",
}
_EXPORT_KIND_NAMES: dict[int, str] = {
    0x00: "func",
    0x01: "table",
    0x02: "memory",
    0x03: "global",
}
_SECTION_ORDER_RANK: dict[int, float] = {
    1: 1.0,
    2: 2.0,
    3: 3.0,
    4: 4.0,
    5: 5.0,
    6: 6.0,
    7: 7.0,
    8: 8.0,
    9: 9.0,
    12: 9.5,
    10: 10.0,
    11: 11.0,
}


class WasmBinaryError(ValueError):
    """Raised when a WebAssembly binary fails magic/version or section validation."""


class _WasmReader:
    """Bounds-checked little-endian binary reader for WASM modules."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0
        self._len = len(data)

    @property
    def remaining(self) -> int:
        return self._len - self._pos

    def read_byte(self) -> int:
        if self._pos >= self._len:
            raise WasmBinaryError("Unexpected end of WASM binary")
        b = self._data[self._pos]
        self._pos += 1
        return b

    def read_bytes(self, n: int) -> bytes:
        if n < 0 or self._pos + n > self._len:
            raise WasmBinaryError(
                f"Truncated WASM binary: needed {n} bytes at offset {self._pos}, "
                f"only {self.remaining} available"
            )
        chunk = self._data[self._pos : self._pos + n]
        self._pos += n
        return chunk

    def read_u32_leb(self) -> int:
        result = 0
        shift = 0
        for step in range(5):
            b = self.read_byte()
            if step == 4 and (b & 0xF0) != 0:
                raise WasmBinaryError("WASM u32 LEB128 overflow")
            result |= (b & 0x7F) << shift
            if (b & 0x80) == 0:
                return result
            shift += 7
        raise WasmBinaryError("WASM u32 LEB128 exceeded 5 bytes")

    def read_signed_leb(self, bits: int) -> int:
        max_bytes = (bits + 6) // 7
        result = 0
        shift = 0
        byte = 0
        for step in range(max_bytes):
            byte = self.read_byte()
            result |= (byte & 0x7F) << shift
            shift += 7
            if (byte & 0x80) == 0:
                if shift < bits and (byte & 0x40) != 0:
                    result |= -(1 << shift)
                else:
                    # Sign-extend from `bits` when final byte encodes full width.
                    sign_bit = 1 << (bits - 1)
                    mask = (1 << bits) - 1
                    result &= mask
                    if result & sign_bit:
                        result -= 1 << bits
                return result
            if step == max_bytes - 1:
                raise WasmBinaryError(f"WASM i{bits} LEB128 exceeded {max_bytes} bytes")
        raise WasmBinaryError(f"WASM i{bits} LEB128 truncated")

    def read_f32(self) -> float:
        return float(struct.unpack("<f", self.read_bytes(4))[0])

    def read_f64(self) -> float:
        return float(struct.unpack("<d", self.read_bytes(8))[0])

    def read_name(self) -> str:
        length = self.read_u32_leb()
        raw = self.read_bytes(length)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WasmBinaryError(f"Invalid UTF-8 in WASM name: {exc}") from exc

    def read_valtype(self) -> str:
        b = self.read_byte()
        name = _VALTYPE_NAMES.get(b)
        if name is None:
            raise WasmBinaryError(f"Invalid WASM valtype byte: 0x{b:02x}")
        return name

    def read_reftype(self) -> str:
        b = self.read_byte()
        name = _REFTYPE_NAMES.get(b)
        if name is None:
            raise WasmBinaryError(f"Invalid WASM reftype byte: 0x{b:02x}")
        return name

    def read_limits(self) -> tuple[int, int | None, bool]:
        flags = self.read_byte()
        if flags not in (0x00, 0x01, 0x02, 0x03):
            raise WasmBinaryError(f"Invalid WASM limits flags byte: 0x{flags:02x}")
        has_max = bool(flags & 0x01)
        shared = bool(flags & 0x02)
        min_val = self.read_u32_leb()
        max_val = self.read_u32_leb() if has_max else None
        if max_val is not None and max_val < min_val:
            raise WasmBinaryError(f"Invalid WASM limits: max ({max_val}) < min ({min_val})")
        return min_val, max_val, shared

    def read_const_expr(self) -> tuple[Any, str, bool]:
        """Parse a constant initializer expression terminated by opcode 0x0B (end)."""
        value: Any = None
        op_name = "unknown"
        resolved = False
        saw_instr = False
        while True:
            op = self.read_byte()
            if op == 0x0B:
                if not saw_instr:
                    raise WasmBinaryError("Empty WASM constant initializer expression")
                return value, op_name, resolved
            saw_instr = True
            if op == 0x41:  # i32.const
                value = self.read_signed_leb(32)
                op_name = "i32.const"
                resolved = True
            elif op == 0x42:  # i64.const
                value = self.read_signed_leb(64)
                op_name = "i64.const"
                resolved = True
            elif op == 0x43:  # f32.const
                value = self.read_f32()
                op_name = "f32.const"
                resolved = True
            elif op == 0x44:  # f64.const
                value = self.read_f64()
                op_name = "f64.const"
                resolved = True
            elif op == 0x23:  # global.get
                g_idx = self.read_u32_leb()
                value = {"global_get": g_idx}
                op_name = "global.get"
                resolved = False
            elif op == 0xD0:  # ref.null
                _rt = self.read_reftype()
                value = None
                op_name = "ref.null"
                resolved = False
            elif op == 0xD2:  # ref.func
                f_idx = self.read_u32_leb()
                value = {"ref_func": f_idx}
                op_name = "ref.func"
                resolved = False
            else:
                raise WasmBinaryError(
                    f"Unsupported/invalid opcode 0x{op:02x} in WASM constant expression"
                )


def _format_func_signature(params: Sequence[str], results: Sequence[str]) -> str:
    param_str = ", ".join(params)
    if not results:
        res_str = "()"
    elif len(results) == 1:
        res_str = results[0]
    else:
        res_str = f"({', '.join(results)})"
    return f"({param_str}) -> {res_str}"


def parse_wasm_module(data: bytes) -> dict[str, Any]:
    """Parse a binary WebAssembly module (magic/version + sections 1..12) using pure Python stdlib."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise WasmBinaryError("WASM module input must be bytes-like")
    raw = bytes(data)
    if len(raw) < 8:
        raise WasmBinaryError(f"Malformed WASM binary: length {len(raw)} < 8-byte header")
    if raw[:4] != _WASM_MAGIC:
        raise WasmBinaryError(f"Invalid WASM magic bytes {raw[:4]!r}; expected b'\\x00asm'")
    version = int(struct.unpack("<I", raw[4:8])[0])
    if version != _WASM_VERSION:
        raise WasmBinaryError(
            f"Unsupported WASM binary version {version}; expected {_WASM_VERSION}"
        )

    reader = _WasmReader(raw[8:])
    types: list[dict[str, Any]] = []
    imports: list[dict[str, Any]] = []
    functions: list[dict[str, Any]] = []
    tables: list[dict[str, Any]] = []
    memories: list[dict[str, Any]] = []
    globals_list: list[dict[str, Any]] = []
    exports: list[dict[str, Any]] = []
    local_func_count = 0

    seen_std_sections: set[int] = set()
    last_rank = 0.0

    while reader.remaining > 0:
        sec_id = reader.read_byte()
        sec_size = reader.read_u32_leb()
        payload = reader.read_bytes(sec_size)

        if sec_id != 0:
            if sec_id not in _SECTION_ORDER_RANK:
                raise WasmBinaryError(f"Unknown WASM section id {sec_id}")
            if sec_id in seen_std_sections:
                raise WasmBinaryError(f"Duplicate WASM section id {sec_id}")
            rank = _SECTION_ORDER_RANK[sec_id]
            if rank <= last_rank:
                raise WasmBinaryError(
                    f"Out-of-order WASM section id {sec_id} after rank {last_rank}"
                )
            seen_std_sections.add(sec_id)
            last_rank = rank

        sub = _WasmReader(payload)

        if sec_id == 1:  # Type section
            count = sub.read_u32_leb()
            for idx in range(count):
                form = sub.read_byte()
                if form != 0x60:
                    raise WasmBinaryError(
                        f"Unsupported WASM type form 0x{form:02x} at type[{idx}] (expected 0x60 func)"
                    )
                n_params = sub.read_u32_leb()
                params = [sub.read_valtype() for _ in range(n_params)]
                n_results = sub.read_u32_leb()
                results = [sub.read_valtype() for _ in range(n_results)]
                types.append(
                    {
                        "index": idx,
                        "params": params,
                        "results": results,
                        "signature": _format_func_signature(params, results),
                    }
                )
            if sub.remaining != 0:
                raise WasmBinaryError("Trailing bytes in WASM Type section (id=1)")

        elif sec_id == 2:  # Import section
            count = sub.read_u32_leb()
            for _ in range(count):
                mod_name = sub.read_name()
                field_name = sub.read_name()
                kind_b = sub.read_byte()
                kind_name = _EXPORT_KIND_NAMES.get(kind_b)
                if kind_name is None:
                    raise WasmBinaryError(f"Invalid WASM import kind byte: 0x{kind_b:02x}")
                imp_rec: dict[str, Any] = {
                    "module": mod_name,
                    "name": field_name,
                    "kind": kind_name,
                }
                if kind_b == 0x00:  # func
                    type_idx = sub.read_u32_leb()
                    if type_idx >= len(types):
                        raise WasmBinaryError(
                            f"WASM import func type index {type_idx} out of range (len={len(types)})"
                        )
                    t_info = types[type_idx]
                    functions.append(
                        {
                            "index": len(functions),
                            "type_index": type_idx,
                            "params": list(t_info["params"]),
                            "results": list(t_info["results"]),
                            "signature": t_info["signature"],
                            "imported": True,
                            "import_module": mod_name,
                            "import_name": field_name,
                        }
                    )
                    imp_rec["type_index"] = type_idx
                elif kind_b == 0x01:  # table
                    reftype = sub.read_reftype()
                    t_min, t_max, t_shared = sub.read_limits()
                    tables.append(
                        {
                            "index": len(tables),
                            "reftype": reftype,
                            "min": t_min,
                            "max": t_max,
                            "shared": t_shared,
                            "imported": True,
                        }
                    )
                    imp_rec["reftype"] = reftype
                elif kind_b == 0x02:  # memory
                    m_min, m_max, m_shared = sub.read_limits()
                    memories.append(
                        {
                            "index": len(memories),
                            "min_pages": m_min,
                            "max_pages": m_max,
                            "shared": m_shared,
                            "imported": True,
                        }
                    )
                elif kind_b == 0x03:  # global
                    valtype = sub.read_valtype()
                    mut_b = sub.read_byte()
                    if mut_b not in (0x00, 0x01):
                        raise WasmBinaryError(f"Invalid WASM global mutability byte: 0x{mut_b:02x}")
                    globals_list.append(
                        {
                            "index": len(globals_list),
                            "valtype": valtype,
                            "mutable": mut_b == 0x01,
                            "init_value": None,
                            "init_op": "import",
                            "resolved": False,
                            "imported": True,
                        }
                    )
                    imp_rec["valtype"] = valtype
                imports.append(imp_rec)
            if sub.remaining != 0:
                raise WasmBinaryError("Trailing bytes in WASM Import section (id=2)")

        elif sec_id == 3:  # Function section
            count = sub.read_u32_leb()
            local_func_count = count
            for _ in range(count):
                type_idx = sub.read_u32_leb()
                if type_idx >= len(types):
                    raise WasmBinaryError(
                        f"WASM function type index {type_idx} out of range (len={len(types)})"
                    )
                t_info = types[type_idx]
                functions.append(
                    {
                        "index": len(functions),
                        "type_index": type_idx,
                        "params": list(t_info["params"]),
                        "results": list(t_info["results"]),
                        "signature": t_info["signature"],
                        "imported": False,
                    }
                )
            if sub.remaining != 0:
                raise WasmBinaryError("Trailing bytes in WASM Function section (id=3)")

        elif sec_id == 4:  # Table section
            count = sub.read_u32_leb()
            for _ in range(count):
                reftype = sub.read_reftype()
                t_min, t_max, t_shared = sub.read_limits()
                tables.append(
                    {
                        "index": len(tables),
                        "reftype": reftype,
                        "min": t_min,
                        "max": t_max,
                        "shared": t_shared,
                        "imported": False,
                    }
                )
            if sub.remaining != 0:
                raise WasmBinaryError("Trailing bytes in WASM Table section (id=4)")

        elif sec_id == 5:  # Memory section
            count = sub.read_u32_leb()
            for _ in range(count):
                m_min, m_max, m_shared = sub.read_limits()
                memories.append(
                    {
                        "index": len(memories),
                        "min_pages": m_min,
                        "max_pages": m_max,
                        "shared": m_shared,
                        "imported": False,
                    }
                )
            if sub.remaining != 0:
                raise WasmBinaryError("Trailing bytes in WASM Memory section (id=5)")

        elif sec_id == 6:  # Global section
            count = sub.read_u32_leb()
            for _ in range(count):
                valtype = sub.read_valtype()
                mut_b = sub.read_byte()
                if mut_b not in (0x00, 0x01):
                    raise WasmBinaryError(f"Invalid WASM global mutability byte: 0x{mut_b:02x}")
                init_val, init_op, resolved = sub.read_const_expr()
                globals_list.append(
                    {
                        "index": len(globals_list),
                        "valtype": valtype,
                        "mutable": mut_b == 0x01,
                        "init_value": init_val,
                        "init_op": init_op,
                        "resolved": resolved,
                        "imported": False,
                    }
                )
            if sub.remaining != 0:
                raise WasmBinaryError("Trailing bytes in WASM Global section (id=6)")

        elif sec_id == 7:  # Export section
            count = sub.read_u32_leb()
            seen_export_names: set[str] = set()
            for _ in range(count):
                exp_name = sub.read_name()
                if exp_name in seen_export_names:
                    raise WasmBinaryError(f"Duplicate WASM export name {exp_name!r}")
                seen_export_names.add(exp_name)

                kind_b = sub.read_byte()
                kind_name = _EXPORT_KIND_NAMES.get(kind_b)
                if kind_name is None:
                    raise WasmBinaryError(f"Invalid WASM export kind byte: 0x{kind_b:02x}")
                exp_idx = sub.read_u32_leb()

                descriptor: dict[str, Any]
                if kind_b == 0x00:
                    if exp_idx >= len(functions):
                        raise WasmBinaryError(
                            f"WASM export {exp_name!r} references missing func index {exp_idx} "
                            f"(len={len(functions)})"
                        )
                    descriptor = {"kind": "func", **functions[exp_idx]}
                elif kind_b == 0x01:
                    if exp_idx >= len(tables):
                        raise WasmBinaryError(
                            f"WASM export {exp_name!r} references missing table index {exp_idx} "
                            f"(len={len(tables)})"
                        )
                    descriptor = {"kind": "table", **tables[exp_idx]}
                elif kind_b == 0x02:
                    if exp_idx >= len(memories):
                        raise WasmBinaryError(
                            f"WASM export {exp_name!r} references missing memory index {exp_idx} "
                            f"(len={len(memories)})"
                        )
                    descriptor = {"kind": "memory", **memories[exp_idx]}
                else:
                    if exp_idx >= len(globals_list):
                        raise WasmBinaryError(
                            f"WASM export {exp_name!r} references missing global index {exp_idx} "
                            f"(len={len(globals_list)})"
                        )
                    descriptor = {"kind": "global", **globals_list[exp_idx]}

                exports.append(
                    {
                        "name": exp_name,
                        "kind": kind_name,
                        "index": exp_idx,
                        "descriptor": descriptor,
                    }
                )
            if sub.remaining != 0:
                raise WasmBinaryError("Trailing bytes in WASM Export section (id=7)")

        elif sec_id == 8:  # Start section
            start_idx = sub.read_u32_leb()
            if start_idx >= len(functions):
                raise WasmBinaryError(
                    f"WASM start section references missing func index {start_idx} (len={len(functions)})"
                )
            if sub.remaining != 0:
                raise WasmBinaryError("Trailing bytes in WASM Start section (id=8)")

        elif sec_id == 10:  # Code section
            code_count = sub.read_u32_leb()
            if code_count != local_func_count:
                raise WasmBinaryError(
                    f"WASM Code section count ({code_count}) != Function section count ({local_func_count})"
                )
            for _ in range(code_count):
                body_size = sub.read_u32_leb()
                _ = sub.read_bytes(body_size)
            if sub.remaining != 0:
                raise WasmBinaryError("Trailing bytes in WASM Code section (id=10)")

    if local_func_count > 0 and 10 not in seen_std_sections:
        raise WasmBinaryError(
            f"WASM module declares {local_func_count} local function(s) in Function section (id=3) "
            "but is missing Code section (id=10)"
        )

    return {
        "magic": _WASM_MAGIC.hex(),
        "version": _WASM_VERSION,
        "wasm_sha256": hashlib.sha256(raw).hexdigest(),
        "types": types,
        "imports": imports,
        "functions": functions,
        "tables": tables,
        "memories": memories,
        "globals": globals_list,
        "exports": exports,
    }


def _canonical_wasm_export_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_")
    return cleaned or name


def _disambiguate_export_names(exports: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Assign deterministic collision-free canonical names across all exported symbols."""
    exact_reserved: set[str] = set()
    for exp in exports:
        raw_name = str(exp["name"])
        base = _canonical_wasm_export_name(raw_name)
        if base == raw_name:
            exact_reserved.add(base)

    assigned: dict[str, str] = {}
    used: set[str] = set(exact_reserved)
    for exp in exports:
        raw_name = str(exp["name"])
        base = _canonical_wasm_export_name(raw_name)
        if base == raw_name:
            assigned[raw_name] = base
            continue
        if base not in used:
            assigned[raw_name] = base
            used.add(base)
            continue
        short_hash = hashlib.sha256(raw_name.encode("utf-8")).hexdigest()[:6]
        cand = f"{base}_{short_hash}"
        if cand in used:
            cand = f"{base}_{int(exp['index'])}_{short_hash}"
        while cand in used:
            cand = f"{cand}_x"
        assigned[raw_name] = cand
        used.add(cand)
    return assigned


def extract_wasm_exports(
    wasm_bytes: bytes,
    *,
    source: str = "<wasm>",
    include_non_knob_exports: bool = True,
) -> list[dict[str, Any]]:
    """Extract knob candidates from a binary WASM module's Export section (id=7)."""
    module = parse_wasm_module(wasm_bytes)
    wasm_sha = str(module["wasm_sha256"])
    filtered_exports = [
        exp
        for exp in module["exports"]
        if include_non_knob_exports or str(exp["kind"]) not in {"memory", "table"}
    ]
    canonical_by_name = _disambiguate_export_names(filtered_exports)
    candidates: list[dict[str, Any]] = []

    for exp in filtered_exports:
        kind = str(exp["kind"])
        desc = dict(exp["descriptor"])
        name = str(exp["name"])
        canonical = canonical_by_name[name]
        exp_index = int(exp["index"])

        default_val: Any = None
        default_repr: str | None = None
        resolved = True
        if kind == "global":
            valtype = str(desc.get("valtype") or "global")
            resolved = bool(desc.get("resolved", False))
            if resolved:
                default_val = desc.get("init_value")
                default_repr = repr(default_val)
        elif kind == "func":
            sig = str(desc.get("signature") or "() -> ()")
            valtype = f"func {sig}"
        elif kind == "memory":
            valtype = "memory"
        else:
            valtype = "table"

        candidates.append(
            {
                "canonical_name": canonical,
                "name": name,
                "surface_form": name,
                "export_kind": kind,
                "export_index": exp_index,
                "type": valtype,
                "default": default_val,
                "default_repr": default_repr,
                "descriptor": desc,
                "resolved": resolved,
                "extracted": "wasm_exports",
                "extractor_id": "wasm_exports",
                "evidence": {
                    "source": source,
                    "section_id": 7,
                    "export_index": exp_index,
                    "wasm_sha256": wasm_sha,
                },
            }
        )
    return candidates


def extract_wasm_exports_from_file(
    wasm_path: Path | str,
    *,
    source: str | None = None,
    include_non_knob_exports: bool = True,
) -> list[dict[str, Any]]:
    """Read a ``.wasm`` file and extract Export section (id=7) knob candidates."""
    p = Path(wasm_path)
    if not p.is_file():
        raise FileNotFoundError(f"WASM module file not found: {p}")
    return extract_wasm_exports(
        p.read_bytes(),
        source=source if source is not None else str(p),
        include_non_knob_exports=include_non_knob_exports,
    )


class WasmExportsExtractor:
    """Standalone pure-stdlib ``wasm_exports`` extractor (zero bathos/numpy imports)."""

    name = "wasm_exports"

    def extractor_sha256(self) -> str:
        """Return SHA-256 of ``extractors.py`` bytes."""
        return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()

    def extract(
        self,
        checkout: Path,
        commit: str = "",
        *,
        config: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Extract a pure-dict reference surface from a ``.wasm`` binary under *checkout*."""
        cfg = dict(config or {})
        if "wasm_exports" in cfg and isinstance(cfg["wasm_exports"], Mapping):
            cfg = dict(cfg["wasm_exports"])

        root = Path(checkout).expanduser().resolve()
        if not root.is_dir():
            raise FileNotFoundError(f"Checkout directory does not exist: {root}")

        raw_wasm = cfg.get("wasm_path") or cfg.get("module_path") or cfg.get("wasm")
        if isinstance(raw_wasm, str) and raw_wasm.strip():
            cand = Path(raw_wasm.strip()).expanduser()
            wasm_file = cand if cand.is_absolute() else (root / cand)
            wasm_file = wasm_file.resolve()
        else:
            found = sorted(root.glob("*.wasm"))
            if len(found) == 1:
                wasm_file = found[0].resolve()
            elif not found:
                raise ValueError(
                    "WasmExportsExtractor requires config['wasm_path'] or a .wasm file in checkout"
                )
            else:
                raise ValueError(
                    "Multiple .wasm files found in checkout; specify config['wasm_path']"
                )

        try:
            rel_src = wasm_file.relative_to(root).as_posix()
        except ValueError:
            rel_src = wasm_file.name

        repo = str(cfg.get("repo") or wasm_file.stem).strip() or "wasm"
        include_non_knob = bool(cfg.get("include_non_knob_exports", True))
        candidates = extract_wasm_exports_from_file(
            wasm_file,
            source=rel_src,
            include_non_knob_exports=include_non_knob,
        )
        knobs = []
        unresolved = []
        for c in candidates:
            ref = f"{repo}__{c['canonical_name']}"
            if not c["resolved"]:
                unresolved.append(f"{rel_src}:{c['export_index']}: {ref} (non-constant init)")
            knobs.append(
                {
                    "repo": repo,
                    "ref": ref,
                    "type": c["type"],
                    "default_repr": c["default_repr"],
                    "source": rel_src,
                    "line": c["export_index"],
                    "resolved": c["resolved"],
                    "unresolved_reason": "" if c["resolved"] else "non_constant_init",
                    "slug": repo,
                    "dest": c["name"],
                    "class_name": c["export_kind"],
                    "type_comment": "",
                    "help_text": json.dumps(c["descriptor"], sort_keys=True),
                    "is_manual": False,
                    "descriptor": c["descriptor"],
                }
            )
        return {
            "schema_version": "1.0.0",
            "extractor": self.name,
            "extractor_sha256": self.extractor_sha256(),
            "commits": {repo: commit.strip().lower()},
            "knobs": knobs,
            "unresolved": unresolved,
        }
