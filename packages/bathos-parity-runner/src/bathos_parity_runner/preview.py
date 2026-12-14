"""Optional [compare] local numeric preview using cisternal-core[numpy].

Preview output is strictly labelled ``"preview, not a graded result"`` and is never
bundled or ingested as parity evidence.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

PREVIEW_LABEL = "preview, not a graded result"


def compute_local_preview(
    unit_dir: Path,
    *,
    atol: float = 1e-6,
    rtol: float = 1e-5,
) -> dict[str, Any]:
    """Compare ``ours`` and ``reference`` .npy outputs locally using NumPyComparisonBackend."""
    try:
        import numpy as np
        from cisternal_core.compare.numpy_backend import NumPyComparisonBackend
        from cisternal_core.compare.protocol import decode_npy_raw
    except ImportError as exc:  # pragma: no cover - tested with numpy absent
        raise RuntimeError(
            "Local preview requires the optional [compare] extra "
            "(pip/uv install 'bathos-parity-runner[compare]')"
        ) from exc

    ours_dir = unit_dir / "ours"
    ref_dir = unit_dir / "reference"
    if not ref_dir.is_dir():
        return {
            "label": PREVIEW_LABEL,
            "graded": False,
            "status": "no_reference_outputs",
            "arrays": {},
        }

    backend = NumPyComparisonBackend()
    array_metrics: dict[str, Any] = {}
    for npy_path in sorted(ours_dir.glob("*.npy")):
        ref_path = ref_dir / npy_path.name
        if not ref_path.is_file():
            continue
        o_dtype, o_shape, o_bytes = decode_npy_raw(npy_path.read_bytes())
        r_dtype, r_shape, r_bytes = decode_npy_raw(ref_path.read_bytes())
        ours_payload = np.frombuffer(o_bytes, dtype=np.dtype(o_dtype)).reshape(o_shape)
        ref_payload = np.frombuffer(r_bytes, dtype=np.dtype(r_dtype)).reshape(r_shape)
        cmp_res = backend.compare_within_tolerance(
            ours_payload,
            ref_payload,
            atol=atol,
            rtol=rtol,
        )
        array_metrics[npy_path.stem] = {
            "passed": bool(cmp_res.get("passed", False)),
            "comparison": cmp_res,
            "shape": list(o_shape),
            "dtype": str(o_dtype),
        }

    return {
        "label": PREVIEW_LABEL,
        "graded": False,
        "status": "computed",
        "arrays": array_metrics,
    }
