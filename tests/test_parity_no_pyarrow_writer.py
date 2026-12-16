"""Regression tests proving the parity evidence/env-capture writer surface never imports pyarrow (#3953)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[1] / "src"


def test_parity_writer_surface_does_not_import_pyarrow(tmp_path: Path) -> None:
    """Fresh subprocess importing and exercising all writer modules must keep pyarrow out of sys.modules."""
    store_dir = tmp_path / "parity_store"
    dump_dir = tmp_path / "sealed_dump"
    script_file = tmp_path / "producer.py"
    script_file.write_text("x = 1\n", encoding="utf-8")

    code = f"""
import sys
from pathlib import Path

class BlockPyArrow:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "pyarrow" or fullname.startswith("pyarrow."):
            raise ImportError(f"blocked {{fullname}} in writer isolation test")
        return None

sys.meta_path.insert(0, BlockPyArrow())
sys.path.insert(0, {str(SRC_ROOT)!r})

import bathos.parity.evidence as ev
import bathos.parity.sealed_dump_writer as sdw
import bathos.parity.env_capture_ref as ecr
from bathos.parity.compared_call import compared_call
from bathos.parity.store import ParityStore
from bathos.parity.npy_stdlib import RawArray, StringArray

assert "pyarrow" not in sys.modules, "pyarrow imported at module import time"

store = ParityStore(Path({str(store_dir)!r}))
ref_env_sha = ecr.capture_reference_env_blob(sys.executable, store=store, cwd=Path({str(tmp_path)!r}))
assert len(ref_env_sha) == 64

raw = RawArray.from_sequence([1.0, 2.0], dtype="<f4")
sarr = StringArray.from_sequence(["a", "b"])
assert raw.shape == (2,)
assert sarr.shape == (2,)

with sdw.sealed_dump_arm("f32", frameworks=["none"]) as arm_f32:
    x_f32 = RawArray.from_sequence([1.0, 2.0], dtype="<f4")
    y_f32 = RawArray.from_sequence([3.0, 4.0], dtype="<f4")

dump_res = sdw.write_sealed_dump(
    store=store,
    upstream_repo="org/test-ref",
    upstream_commit="2de7036f1a9c4b8e7d5a3f2190c8b7a6e5d4c3b2",
    producer_script=Path({str(script_file)!r}),
    producer_run_id="run-dump-1",
    cases={{"case_01": {{"f32_x": x_f32, "f32_out": y_f32}}}},
    arm_runtimes={{"f32": arm_f32}},
    out_dir=Path({str(dump_dir)!r}),
)
assert len(dump_res.dump_sha256) == 64

def _identity(v):
    return v

cc_records = []
for side in ("ours", "reference"):
    with compared_call(side=side, frameworks=["none"]) as cc:
        cc.call(_identity, y_f32)
    cc_records.extend(cc.records)

_ev_sha, ev_res = ev.write_cell_evidence(
    store=store,
    record_id="rec-no-pyarrow",
    cell_id="cell-01",
    run_id="run-ev-1",
    ours_arrays={{"out": y_f32}},
    reference_arrays={{"out": y_f32}},
    input_sha256={{"ours": ["a" * 64], "reference": ["a" * 64]}},
    compared_calls=cc_records,
    ref_env_blob_sha256=ref_env_sha,
)
assert ev_res["schema_version"] == ev.CELL_EVIDENCE_SCHEMA_VERSION
assert "pyarrow" not in sys.modules, "pyarrow imported after exercising writer functions"
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
