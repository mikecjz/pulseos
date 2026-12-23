"""The ``mrzero-dwi`` engine: ``pulseos.sim/1`` over MCP for spin-echo DWI sequences (see :mod:`.dwi`).

Started as ``mrzero-mcp serve --engine mrzero-dwi``; same package, environment and image as ``mrzero``.
``simulate`` returns a ``dwi`` result: per-(b, direction) images, the trace per b, the ADC maps, the
truth and the in-FOV / per-source split, with a metrics table.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from importlib.metadata import version
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError

PROTOCOL = "pulseos.sim/1"
ENGINE = "mrzero-dwi"


def write_parts(root: Path, key: str, arrays: dict, meta: dict) -> dict:
    """Write arrays (complex64 as ``.c64``, float32 as ``.f32``) and ``meta.json`` under ``root/<key>``, atomically."""
    import numpy as np

    target = root / key
    if target.exists() and (target / "meta.json").exists():
        return json.loads((target / "meta.json").read_text())["parts"]
    root.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{key[:12]}-", dir=root))
    parts = {}
    try:
        for name, array in arrays.items():
            if np.iscomplexobj(array):
                file, dtype, kind = f"{name}.c64", "<c8", "complex64"
            else:
                file, dtype, kind = f"{name}.f32", "<f4", "float32"
            np.ascontiguousarray(array, dtype=dtype).tofile(staging / file)
            parts[name] = {"file": file, "shape": list(array.shape), "dtype": kind}
        (staging / "meta.json").write_text(json.dumps({**meta, "parts": parts}, allow_nan=False))
        for child in staging.iterdir():
            os.chmod(child, 0o644)
        os.chmod(staging, 0o755)
        try:
            os.rename(staging, target)
        except OSError:
            # Only a completed concurrent writer makes a failed rename safe.
            if not (target / "meta.json").is_file():
                raise
    finally:
        if staging.exists():
            for child in staging.iterdir():
                child.unlink()
            staging.rmdir()
    return parts


def _clean(value):
    """JSON-safe: NaN/inf -> None, numpy scalars -> Python."""
    import math

    import numpy as np

    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, (np.floating, np.integer)):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def build_dwi_server(out: Path, phantom_dir: Path, device: str):
    import anyio
    import torch

    from .dwi import PELVIS, Cancelled, DwiError, DwiSettings, list_builtin, simulate_dwi
    from .phantoms import PhantomLibrary

    library = PhantomLibrary(phantom_dir)
    gpu_lock = threading.Lock()
    mcp = FastMCP("mrzero-dwi-mcp", instructions="PulseOS DWI simulation engine (MRzero-Core + Bloch weights). Tool contract pulseos.sim/1.")
    gpu_name = torch.cuda.get_device_name() if device.startswith("cuda") else None

    def info() -> dict[str, Any]:
        return {
            "protocol": PROTOCOL,
            "engine": ENGINE,
            "title": "MRzero DWI (spin echo, Bloch-weighted selective RF)",
            "version": version("mrzero-mcp"),
            "engineVersion": f"{version('MRzeroCore')}+mrzero-mcp.{version('mrzero-mcp')}+mr0lib",
            "mrzeroCoreVersion": version("MRzeroCore"),
            "torchVersion": torch.__version__,
            "device": device,
            "gpu": gpu_name,
            "license": "AGPL-3.0-only",
            "source": "https://github.com/mikecjz/pulseos/tree/main/sims/mrzero-mcp",
        }

    def phantoms() -> list[dict]:
        # Keep the DWI catalog in sync with the voxel library, excluding the zero-D tubes.
        return [maps.info() for maps in library.all() if maps.id != "tubes"] + list_builtin()

    @mcp.tool(description="Engine name, versions, compute device and license.")
    def engine_info() -> dict[str, Any]:
        return info()

    @mcp.tool(description="Phantoms this engine can simulate, with their content hashes.")
    def list_phantoms() -> dict[str, Any]:
        return {"phantoms": phantoms()}

    @mcp.tool(name="simulate", description="Simulate one slice of a spin-echo diffusion Pulseq .seq on a phantom: MRzero for encoding and relaxation, "
              "Bloch-computed weights for the selective excitation/refocusing and the fat-suppression prep. Settings: convention (siemens_xa | builder), "
              "slice (mm) or sliceIndex into SlicePositions, bValues, b0 (use the phantom's B0 map), dummyShots, normalise. Writes a dwi result.")
    async def simulate_tool(seqText: str, seqHash: str, phantom: str, resultKey: str, ctx: Context,
                            settings: dict[str, Any] | None = None, params: dict[str, Any] | None = None) -> dict[str, Any]:
        import re

        if not re.match(r"^[0-9a-f]{64}$", resultKey):
            raise ToolError("resultKey must be 64 lowercase hex digits")
        try:
            parsed = DwiSettings.parse(settings)
            maps = None if phantom in PELVIS else library.get(phantom)
        except KeyError as error:
            raise ToolError(f'unknown phantom "{phantom}"; phantoms: {", ".join(p["id"] for p in phantoms())}') from error
        except DwiError as error:
            raise ToolError(str(error)) from error
        phantom_info = next((p for p in phantoms() if p["id"] == phantom), None)
        if phantom_info is None:
            raise ToolError(f'phantom "{phantom}" is not available for DWI')
        cancel = threading.Event()
        last = [0.0]

        def progress(done: int, total: int, message: str) -> None:
            if cancel.is_set():
                raise Cancelled()
            now = time.monotonic()
            if done == total or now - last[0] >= 0.1:
                last[0] = now
                try:
                    anyio.from_thread.run(ctx.report_progress, done, total, message)
                except Exception:  # noqa: BLE001 - best effort
                    pass

        def work():
            with gpu_lock:
                if cancel.is_set():
                    raise Cancelled()
                started = time.perf_counter()
                result = simulate_dwi(seqText, phantom, maps, parsed, device, progress)
                result.timing["totalMs"] = (time.perf_counter() - started) * 1e3
                stats = _clean(result.stats)
                meta = _clean({"protocol": PROTOCOL, "kind": "dwi", "engine": info(), "phantom": phantom_info, "seqHash": seqHash,
                               "settings": settings or {}, "dwi": stats, "timing": result.timing, "warnings": result.warnings,
                               "device": device, "phantomHash": phantom_info["hash"],
                               **({"slice": result.slice} if result.slice else {})})
                parts = write_parts(out, resultKey, result.arrays, meta)
                if device.startswith("cuda"):
                    torch.cuda.empty_cache()
                return result, stats, parts

        try:
            result, stats, parts = await anyio.to_thread.run_sync(work, abandon_on_cancel=True)
        except anyio.get_cancelled_exc_class():
            cancel.set()
            raise
        except Cancelled as error:
            raise ToolError("the simulation was cancelled") from error
        except DwiError as error:
            raise ToolError(str(error)) from error
        except Exception as error:  # noqa: BLE001
            raise ToolError(f"engine error: {type(error).__name__}: {error}") from error
        return _clean({"kind": "dwi", "resultKey": resultKey, "parts": parts, "dwi": stats, "timing": result.timing,
                       "warnings": result.warnings, "device": device, "phantomHash": phantom_info["hash"],
                       **({"slice": result.slice} if result.slice else {})})

    return mcp
