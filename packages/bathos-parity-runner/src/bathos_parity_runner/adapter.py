"""Adapter manifest validation and target adapters (cli, python_callable, http)."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cisternal_core.compare.protocol import decode_npy_raw, decode_string_npz_payload

from bathos_parity_runner.npy_writer import StdlibArray

VALID_ADAPTER_KINDS = frozenset({"cli", "python_callable", "http"})
VALID_OUTPUT_FORMATS = frozenset({"json", "npy", "npz", "csv", "tsv", "regex"})


class AdapterManifestError(ValueError):
    """Raised when an adapter manifest is malformed or unsupported."""


class AdapterExecutionError(RuntimeError):
    """Raised when invoking a target adapter fails or times out."""


@dataclass(frozen=True)
class ParsedAdapter:
    """Validated adapter manifest configuration."""

    kind: str
    instrumentation: str
    timeout_s: float
    target: dict[str, Any]
    io_spec: dict[str, Any]
    env_spec: dict[str, Any]
    knobs: dict[str, Any] | None
    manifest_sha256: str
    raw: dict[str, Any]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def resolve_target_executable_sha256(adapter: ParsedAdapter, base_dir: Path | None = None) -> str:
    """Compute a deterministic 64-hex executable/target digest for G06/G25 provenance."""
    target = adapter.target
    explicit = target.get("executable_sha256")
    if isinstance(explicit, str) and re.fullmatch(r"[0-9a-f]{64}", explicit):
        return explicit

    if adapter.kind == "cli":
        cmd = _cli_base_argv(target, base_dir=base_dir)
        for token in cmd:
            cand = Path(token)
            if not cand.is_absolute() and base_dir is not None:
                rel = base_dir / cand
                if rel.is_file():
                    cand = rel
            if cand.is_file() and cand != Path(sys.executable):
                return _sha256_file(cand)
        if cmd:
            resolved = shutil.which(cmd[0])
            if resolved and Path(resolved).is_file():
                return _sha256_file(Path(resolved))
    elif adapter.kind == "python_callable":
        ep = str(target.get("callable") or target.get("entrypoint") or "")
        mod_name = ep.split(":", 1)[0] if ":" in ep else ep.rsplit(".", 1)[0]
        if base_dir is not None:
            for rel_cand in (
                base_dir / f"{mod_name.replace('.', '/')}.py",
                base_dir / "src" / f"{mod_name.replace('.', '/')}.py",
            ):
                if rel_cand.is_file():
                    return _sha256_file(rel_cand)
        return hashlib.sha256(f"python_callable:{ep}".encode()).hexdigest()

    return hashlib.sha256(
        json.dumps({"kind": adapter.kind, "target": target}, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _cli_base_argv(target: Mapping[str, Any], *, base_dir: Path | None = None) -> list[str]:
    argv_raw = target.get("argv")
    if isinstance(argv_raw, list) and argv_raw:
        cmd = [str(x) for x in argv_raw]
    else:
        exe = target.get("executable")
        if isinstance(exe, list) and exe:
            cmd = [str(x) for x in exe]
        elif isinstance(exe, str) and exe.strip():
            cmd = [exe.strip()]
        else:
            raise AdapterManifestError("cli adapter requires target.executable or target.argv")
    if base_dir is not None:
        fixed: list[str] = []
        for idx, tok in enumerate(cmd):
            if idx <= 1 and not os.path.isabs(tok) and ("/" in tok or tok.endswith(".py")):
                cand = (base_dir / tok)
                if cand.exists():
                    fixed.append(str(cand.resolve()))
                    continue
            fixed.append(tok)
        return fixed
    return cmd


def load_adapter_manifest(path: Path | str) -> ParsedAdapter:
    """Load and validate an adapter manifest TOML (or JSON) file."""
    p = Path(path)
    raw_bytes = p.read_bytes()
    manifest_sha = hashlib.sha256(raw_bytes).hexdigest()
    if p.suffix == ".json":
        raw = json.loads(raw_bytes.decode("utf-8"))
    else:
        raw = tomllib.loads(raw_bytes.decode("utf-8"))
    if not isinstance(raw, dict):
        raise AdapterManifestError("Adapter manifest root must be a table/object")
    return parse_adapter_manifest(raw, manifest_sha256=manifest_sha)


def parse_adapter_manifest(
    raw: Mapping[str, Any],
    *,
    manifest_sha256: str = "",
) -> ParsedAdapter:
    """Validate an in-memory adapter manifest mapping."""
    raw_adapter_sec = raw.get("adapter")
    adapter_sec: Mapping[str, Any] = (
        raw_adapter_sec if isinstance(raw_adapter_sec, Mapping) else raw
    )
    kind = str(adapter_sec.get("kind") or "").strip()
    if kind not in VALID_ADAPTER_KINDS:
        raise AdapterManifestError(
            f"adapter.kind must be one of {sorted(VALID_ADAPTER_KINDS)}, got {kind!r}"
        )

    instrumentation = str(adapter_sec.get("instrumentation") or "black_box").strip()
    timeout_raw = adapter_sec.get("timeout_s", 60.0)
    if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)) or timeout_raw <= 0:
        raise AdapterManifestError(f"adapter.timeout_s must be > 0, got {timeout_raw!r}")

    target_raw = raw.get("target")
    if not isinstance(target_raw, Mapping):
        raise AdapterManifestError("Adapter manifest requires a [target] table")
    target = dict(target_raw)

    if kind == "cli":
        _cli_base_argv(target)
    elif kind == "python_callable":
        ep = target.get("callable") or target.get("entrypoint")
        if not isinstance(ep, str) or not ep.strip():
            raise AdapterManifestError("python_callable adapter requires target.callable / entrypoint")
    elif kind == "http":
        url = target.get("url")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise AdapterManifestError("http adapter requires http(s):// target.url")

    io_raw = raw.get("io")
    io_spec = dict(io_raw) if isinstance(io_raw, Mapping) else {}
    out_fmt = str(io_spec.get("output_format") or "json").strip().lower()
    if out_fmt not in VALID_OUTPUT_FORMATS:
        raise AdapterManifestError(
            f"io.output_format must be one of {sorted(VALID_OUTPUT_FORMATS)}, got {out_fmt!r}"
        )
    io_spec["output_format"] = out_fmt
    if out_fmt == "regex" and not isinstance(io_spec.get("pattern"), str):
        raise AdapterManifestError("io.output_format='regex' requires io.pattern")

    env_raw = raw.get("env")
    env_spec = dict(env_raw) if isinstance(env_raw, Mapping) else {}

    knobs_raw = raw.get("knobs")
    if knobs_raw is None:
        knobs_raw = adapter_sec.get("knobs")
    knobs: dict[str, Any] | None = None
    if isinstance(knobs_raw, list):
        knobs = {str(k): {"flag": f"--{str(k).replace('_', '-')}"} for k in knobs_raw}
    elif isinstance(knobs_raw, Mapping):
        knobs = {str(k): v for k, v in knobs_raw.items()}

    if not manifest_sha256:
        manifest_sha256 = hashlib.sha256(
            json.dumps(dict(raw), sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()

    return ParsedAdapter(
        kind=kind,
        instrumentation=instrumentation,
        timeout_s=float(timeout_raw),
        target=target,
        io_spec=io_spec,
        env_spec=env_spec,
        knobs=knobs,
        manifest_sha256=manifest_sha256,
        raw=dict(raw),
    )


def capture_foreign_env(adapter: ParsedAdapter, *, base_dir: Path | None = None) -> dict[str, Any]:
    """Capture host platform and foreign [env] version_cmd output without external deps."""
    uname = os.uname()
    versions: list[dict[str, Any]] = []
    raw_cmds: list[Any] = []
    if "version_cmd" in adapter.env_spec:
        raw_cmds.append(adapter.env_spec["version_cmd"])
    extra_cmds = adapter.env_spec.get("version_cmds")
    if isinstance(extra_cmds, list):
        raw_cmds.extend(extra_cmds)

    for item in raw_cmds:
        if isinstance(item, list):
            argv = [str(x) for x in item]
        elif isinstance(item, str):
            argv = shlex.split(item)
        else:
            argv = [str(item)]
        if not argv:
            continue
        try:
            proc = subprocess.run(
                argv,
                cwd=str(base_dir) if base_dir is not None else None,
                capture_output=True,
                text=True,
                timeout=min(10.0, adapter.timeout_s),
                check=False,
            )
            versions.append(
                {
                    "cmd": argv,
                    "returncode": proc.returncode,
                    "stdout": proc.stdout.strip(),
                    "stderr": proc.stderr.strip(),
                }
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            versions.append({"cmd": argv, "error": str(exc)})

    exe_sha = resolve_target_executable_sha256(adapter, base_dir=base_dir)
    return {
        "schema_version": 1,
        "kind": "standalone_foreign_env",
        "adapter_kind": adapter.kind,
        "instrumentation": adapter.instrumentation,
        "target_name": str(adapter.target.get("name") or ""),
        "executable_sha256": exe_sha,
        "platform": {
            "sysname": uname.sysname,
            "machine": uname.machine,
            "release": uname.release,
            "python_version": sys.version.split()[0],
        },
        "version_outputs": versions,
        "env_completeness": "complete",
    }


def _coerce_parsed_scalar(raw: str) -> Any:
    val = raw.strip()
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    try:
        if "." not in val and "e" not in low:
            return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        return val


def _extract_dotted(obj: Any, dotted: str) -> Any:
    cur = obj
    for part in dotted.split("."):
        if isinstance(cur, Mapping) and part in cur:
            cur = cur[part]
        else:
            raise AdapterExecutionError(f"Output path {dotted!r} not found in JSON output")
    return cur


def _decode_npz_bytes_stdlib(npz_bytes: bytes) -> dict[str, Any]:
    import zipfile

    out: dict[str, Any] = {}
    with zipfile.ZipFile(io.BytesIO(npz_bytes), "r") as zf:
        names = sorted(zf.namelist())
        offsets_bases = {m[: -len(".offsets.npy")] for m in names if m.endswith(".offsets.npy")}
        for base in sorted(offsets_bases):
            off_k = f"{base}.offsets.npy"
            utf_k = f"{base}.utf8.npy"
            if utf_k in names:
                mini = io.BytesIO()
                with zipfile.ZipFile(mini, "w", compression=zipfile.ZIP_STORED) as mz:
                    mz.writestr(off_k, zf.read(off_k))
                    mz.writestr(utf_k, zf.read(utf_k))
                out[base] = decode_string_npz_payload(mini.getvalue(), name=base)
        for member in names:
            if member.endswith((".offsets.npy", ".utf8.npy")):
                continue
            if member.endswith(".npy"):
                name = member[:-4]
                dtype, shape, raw_arr = decode_npy_raw(zf.read(member))
                out[name] = StdlibArray(shape=shape, dtype=dtype, raw_bytes=raw_arr)
    return out


def parse_adapter_output(
    raw_bytes: bytes,
    io_spec: Mapping[str, Any],
) -> dict[str, Any]:
    """Parse raw stdout/file/HTTP output bytes into named array/scalar values."""
    fmt = str(io_spec.get("output_format") or "json").lower()
    field_map = io_spec.get("fields") or io_spec.get("array_paths")

    if fmt == "npy":
        dtype, shape, raw_arr = decode_npy_raw(raw_bytes)
        name = str(io_spec.get("output_name") or "output")
        return {name: StdlibArray(shape=shape, dtype=dtype, raw_bytes=raw_arr)}

    if fmt == "npz":
        decoded = _decode_npz_bytes_stdlib(raw_bytes)
        if isinstance(field_map, Mapping):
            return {str(k): decoded[str(v)] for k, v in field_map.items()}
        return decoded

    text = raw_bytes.decode("utf-8")
    if fmt == "json":
        loaded = json.loads(text)
        if isinstance(field_map, Mapping):
            return {str(k): _extract_dotted(loaded, str(v)) for k, v in field_map.items()}
        if isinstance(loaded, Mapping):
            return {str(k): v for k, v in loaded.items()}
        return {"output": loaded}

    if fmt in {"csv", "tsv"}:
        delim = "\t" if fmt == "tsv" else ","
        reader = csv.DictReader(io.StringIO(text), delimiter=delim)
        rows = list(reader)
        if not rows:
            raise AdapterExecutionError(f"Empty {fmt} output from adapter")
        cols: dict[str, list[Any]] = {}
        for col in reader.fieldnames or ():
            cols[col] = [_coerce_parsed_scalar(row[col]) for row in rows]
        if len(rows) == 1:
            single = {k: vals[0] for k, vals in cols.items()}
            if isinstance(field_map, Mapping):
                return {str(k): single[str(v)] for k, v in field_map.items()}
            return single
        if isinstance(field_map, Mapping):
            return {str(k): cols[str(v)] for k, v in field_map.items()}
        return cols

    if fmt == "regex":
        pattern = str(io_spec["pattern"])
        m = re.search(pattern, text, re.MULTILINE)
        if m is None:
            raise AdapterExecutionError(f"Regex pattern {pattern!r} did not match output")
        groups = m.groupdict()
        if not groups:
            return {"output": _coerce_parsed_scalar(m.group(0))}
        parsed = {k: _coerce_parsed_scalar(v) for k, v in groups.items()}
        if isinstance(field_map, Mapping):
            return {str(k): parsed[str(v)] for k, v in field_map.items()}
        return parsed

    raise AdapterManifestError(f"Unsupported io.output_format: {fmt!r}")


def _build_cli_knob_args(knobs: Mapping[str, Any], adapter: ParsedAdapter) -> list[str]:
    args: list[str] = []
    declared = adapter.knobs or {}
    for name in sorted(knobs):
        val = knobs[name]
        spec = declared.get(name)
        flag = (
            str(spec["flag"])
            if isinstance(spec, Mapping) and spec.get("flag")
            else (str(spec) if isinstance(spec, str) else f"--{name.replace('_', '-')}")
        )
        if isinstance(val, bool):
            if val:
                args.append(flag)
        else:
            args.extend([flag, str(val)])
    return args


def invoke_adapter(
    adapter: ParsedAdapter,
    *,
    inputs: Mapping[str, Any],
    knobs: Mapping[str, Any],
    workdir: Path,
    base_dir: Path | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Invoke *adapter* in *workdir* under *timeout_s* and return parsed output arrays."""
    eff_timeout = float(timeout_s if timeout_s is not None else adapter.timeout_s)
    io_spec = adapter.io_spec
    input_mode = str(io_spec.get("input_mode") or "json_stdin").lower()
    env = dict(os.environ)
    env_vars = adapter.env_spec.get("env")
    if isinstance(env_vars, Mapping):
        for k, v in env_vars.items():
            env[str(k)] = str(v)

    if adapter.kind == "cli":
        argv = list(_cli_base_argv(adapter.target, base_dir=base_dir))
        if io_spec.get("pass_knobs_as_flags", True):
            argv.extend(_build_cli_knob_args(knobs, adapter))
        stdin_text: str | None = None
        if input_mode == "json_file":
            in_path = workdir / "input.json"
            in_path.write_text(json.dumps({"inputs": dict(inputs), "knobs": dict(knobs)}), encoding="utf-8")
            in_flag = str(io_spec.get("input_flag") or "--input")
            argv.extend([in_flag, str(in_path)])
        else:
            stdin_text = json.dumps({"inputs": dict(inputs), "knobs": dict(knobs)})

        out_path_tpl = io_spec.get("output_path")
        out_file: Path | None = None
        if isinstance(out_path_tpl, str) and out_path_tpl and out_path_tpl != "stdout":
            out_file = workdir / out_path_tpl.format(workdir=str(workdir))
            out_flag = io_spec.get("output_flag")
            if isinstance(out_flag, str) and out_flag:
                argv.extend([out_flag, str(out_file)])

        try:
            proc = subprocess.run(
                argv,
                cwd=str(workdir),
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=eff_timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AdapterExecutionError(
                f"cli adapter timed out after {eff_timeout}s: {' '.join(argv)}"
            ) from exc
        if proc.returncode != 0:
            raise AdapterExecutionError(
                f"cli adapter exited {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}"
            )
        raw_out = out_file.read_bytes() if out_file is not None else proc.stdout.encode("utf-8")
        return parse_adapter_output(raw_out, io_spec)

    if adapter.kind == "python_callable":
        ep = str(adapter.target.get("callable") or adapter.target.get("entrypoint"))
        payload_json = json.dumps(
            {
                "entrypoint": ep,
                "inputs": dict(inputs),
                "knobs": dict(knobs),
                "pythonpath": [str(base_dir)] if base_dir is not None else [],
            }
        )
        # Execute in a fresh child Python process so timeouts/preemption/isolation are enforced
        # and numpy/torch loaded by the user callable never leak into parity-run's parent process.
        shim = (
            "import importlib, json, sys\n"
            "req = json.loads(sys.stdin.read())\n"
            "for p in req.get('pythonpath', []):\n"
            "    if p not in sys.path:\n"
            "        sys.path.insert(0, p)\n"
            "ep = req['entrypoint']\n"
            "mod_name, attr = ep.split(':', 1) if ':' in ep else ep.rsplit('.', 1)\n"
            "fn = getattr(importlib.import_module(mod_name), attr)\n"
            "res = fn(inputs=req['inputs'], knobs=req['knobs'])\n"
            "sys.stdout.write(json.dumps(res))\n"
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-c", shim],
                cwd=str(workdir),
                input=payload_json,
                capture_output=True,
                text=True,
                timeout=eff_timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AdapterExecutionError(
                f"python_callable {ep!r} timed out after {eff_timeout}s"
            ) from exc
        if proc.returncode != 0:
            raise AdapterExecutionError(
                f"python_callable {ep!r} failed (rc={proc.returncode}): {proc.stderr.strip()}"
            )
        py_io = {k: v for k, v in io_spec.items() if k != "output_format"}
        return parse_adapter_output(proc.stdout.encode("utf-8"), {"output_format": "json", **py_io})

    if adapter.kind == "http":
        from urllib.parse import urlparse

        url = str(adapter.target["url"])
        method = str(adapter.target.get("method") or "POST").upper()
        headers = {"Content-Type": "application/json"}
        raw_hdrs = adapter.target.get("headers")
        if isinstance(raw_hdrs, Mapping):
            headers.update({str(k): str(v) for k, v in raw_hdrs.items()})
        body = json.dumps({"inputs": dict(inputs), "knobs": dict(knobs)}).encode("utf-8")
        req = urllib.request.Request(url, data=body if method != "GET" else None, headers=headers, method=method)
        host = (urlparse(url).hostname or "").lower()
        opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if host in {"127.0.0.1", "localhost", "::1"}
            else urllib.request.build_opener()
        )
        try:
            with opener.open(req, timeout=eff_timeout) as resp:
                resp_bytes = resp.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AdapterExecutionError(f"http adapter failed for {url!r}: {exc}") from exc
        return parse_adapter_output(resp_bytes, io_spec)

    raise AdapterManifestError(f"Unsupported adapter.kind: {adapter.kind!r}")
