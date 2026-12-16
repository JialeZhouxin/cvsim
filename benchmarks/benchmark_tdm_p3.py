# ruff: noqa: E402
"""P3B TDM 基准：对照矩阵、分段计时、内存分项、分组探针与展开预算。

运行方式（仓库根目录）::

    uv run --no-sync python -m benchmarks.benchmark_tdm_p3 --profile smoke \
        --output .probe-p3-bench/smoke.json

本模块在导入 NumPy 前把 BLAS/OpenMP 线程固定为 1。大展开默认只做估算；
只有显式传入 ``--run-expanded``、同时满足内存与时间预算时才在独立子进程执行。
"""

from __future__ import annotations

import os

# 必须在导入 numpy/scipy 前固定线程，保证计时与进程峰值可比。
for _thread_var in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS"):
    os.environ[_thread_var] = "1"

import argparse
import base64
import cProfile
import json
import math
import pickle
import platform
import pstats
import re
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, cast

import numpy as np
import scipy

from benchmarks.tdm_group_probe import (
    measure_merge,
    measure_scan,
    trace_groups,
)
from cvsim.tdm.budget import estimate_state_footprint, estimate_stream_memory
from cvsim.tdm.compiler import Plan, compile_network
from cvsim.tdm.config import (
    RunConfig,
    config_fingerprint,
)
from cvsim.tdm.expanded import (
    ESTIMATE_TEMPORARY_COPIES,
    estimate_expanded_memory,
    run_expanded,
)
from cvsim.tdm.moments import (
    MomentQuery,
    MomentResult,
    finalize_moments,
    initialize_moments,
    moment_fingerprint,
)
from cvsim.tdm.network import (
    Connection,
    Instance,
    Network,
    beamsplitter,
    coherent_source,
    delay,
    discard,
    homodyne,
    keep,
    phase_shifter,
)
from cvsim.tdm.runtime import RunState, initialize, step_slot
from cvsim.tdm.xingqi import (
    XingqiSpec,
    build_xingqi_network,
    xingqi_nullifier_db,
    xingqi_nullifier_query,
    xingqi_nullifier_terms,
    xingqi_output_query,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = Path("docs/architecture/cvsim-p3-benchmark-report.json")
DEFAULT_BUDGET_BYTES = 512 * 1024 * 1024
DEFAULT_TIME_BUDGET_S = 300.0
DEFAULT_EXPANDED_TIME_COEFF = 1.0e-5
CALIBRATION_SAFETY_FACTOR = 1.5
P0_FIXTURE_REL = "tests/fixtures/p0/xingqi_reference.json"
P2_REPORT_REL = "docs/architecture/cvsim-p2-benchmark-report.json"

FACTOR_FIELDS: tuple[str, ...] = (
    "network",
    "slots",
    "gate_impl",
    "check_policy",
    "history",
    "observe",
    "measurement_mode",
    "quadrature",
    "query_kind",
    "window_mode",
    "window_start",
    "sliding_period",
    "sliding_last",
    "archive",
    "seed",
    "repeat",
    "readout_offset",
    "long_delay",
)


@dataclass(frozen=True)
class Case:
    name: str
    group: str
    network: str = "xingqi"
    slots: int = 4
    gate_impl: str = "local"
    check_policy: str = "slot"
    history: str = "bounded"
    observe: tuple[str, ...] = ()
    measurement_mode: str = "mean"
    quadrature: str = "x"
    query_kind: str | None = "nullifier"
    window_mode: str = "fixed"
    window_start: int | None = None
    sliding_period: int = 1
    sliding_last: int | None = None
    archive: bool = False
    seed: int = 0
    repeat: int = 0
    readout_offset: int | None = None
    long_delay: int | None = None
    compare_to: str | None = None
    changed_factor: str | None = None
    purpose: str = ""


def case_factors(case: Case) -> dict[str, Any]:
    """Return only the physical/run factors used for single-factor pairing."""

    return {name: getattr(case, name) for name in FACTOR_FIELDS}


def _case_payload(case: Case) -> dict[str, Any]:
    payload = asdict(case)
    payload["observe"] = list(case.observe)
    return payload


def build_cases(profile: str) -> list[Case]:
    """Build smoke or full benchmark case list."""

    if profile not in ("smoke", "full"):
        raise ValueError(f"unknown profile {profile!r}; expected 'smoke' or 'full'")
    if profile == "smoke":
        base: dict[str, Any] = {
            "group": "comparison_xingqi_small",
            "network": "xingqi_small",
            "slots": 8,
            "gate_impl": "local",
            "check_policy": "slot",
            "history": "bounded",
            "observe": (),
            "measurement_mode": "mean",
            "quadrature": "x",
            "query_kind": "nullifier",
            "window_start": 2,
            "readout_offset": 2,
            "long_delay": 2,
        }
        return [
            Case(name="smoke_xq_small_base", **base),
            Case(
                name="smoke_xq_small_dense",
                **{**base, "gate_impl": "dense"},
                compare_to="smoke_xq_small_base",
                changed_factor="gate_impl",
            ),
            Case(
                name="smoke_xq_small_strict",
                **{**base, "check_policy": "strict"},
                compare_to="smoke_xq_small_base",
                changed_factor="check_policy",
            ),
            Case(
                name="smoke_xq_small_full_history",
                **{**base, "history": "full"},
                compare_to="smoke_xq_small_base",
                changed_factor="history",
            ),
            Case(
                name="smoke_xq_small_outputs",
                **{**base, "query_kind": "outputs"},
                compare_to="smoke_xq_small_base",
                changed_factor="query_kind",
            ),
            Case(
                name="smoke_xq_small_sliding",
                **{**base, "window_mode": "sliding"},
                compare_to="smoke_xq_small_base",
                changed_factor="window_mode",
            ),
            Case(
                name="smoke_xq_small_archive",
                **{**base, "archive": True},
                compare_to="smoke_xq_small_base",
                changed_factor="archive",
            ),
            Case(
                name="smoke_xq133_short",
                group="smoke_133_modes",
                network="xingqi",
                slots=2,
                gate_impl="local",
                check_policy="slot",
                history="bounded",
                observe=(),
                measurement_mode="mean",
                quadrature="x",
                query_kind=None,
                purpose="133 模短程冒烟，不执行完整窗口",
            ),
            Case(
                name="smoke_two_path_sample",
                group="sampling",
                network="two_path",
                slots=4,
                gate_impl="local",
                check_policy="slot",
                history="bounded",
                observe=(),
                measurement_mode="sample",
                seed=0,
                repeat=0,
                query_kind=None,
                purpose="两路单轮采样冒烟",
            ),
        ]

    full: list[Case] = []
    # 1) P2 四槽阶梯与固定 slot/bounded 的 dense/local 配对。
    xq4_base: dict[str, Any] = {
        "group": "xingqi_4slots",
        "network": "xingqi",
        "slots": 4,
        "observe": (),
        "measurement_mode": "mean",
        "quadrature": "x",
        "query_kind": None,
        "window_start": 0,
    }
    full.extend(
        [
            Case(
                name="xq4_dense_strict_full",
                **{**xq4_base, "gate_impl": "dense", "check_policy": "strict", "history": "full"},
                purpose="P2 四槽阶梯基线",
            ),
            Case(
                name="xq4_local_strict_full",
                **{**xq4_base, "gate_impl": "local", "check_policy": "strict", "history": "full"},
                compare_to="xq4_dense_strict_full",
                changed_factor="gate_impl",
            ),
            Case(
                name="xq4_local_slot_full",
                **{**xq4_base, "gate_impl": "local", "check_policy": "slot", "history": "full"},
                compare_to="xq4_local_strict_full",
                changed_factor="check_policy",
            ),
            Case(
                name="xq4_local_slot_bounded",
                **{**xq4_base, "gate_impl": "local", "check_policy": "slot", "history": "bounded"},
                compare_to="xq4_local_slot_full",
                changed_factor="history",
            ),
            Case(
                name="xq4_dense_slot_bounded",
                **{**xq4_base, "gate_impl": "dense", "check_policy": "slot", "history": "bounded"},
                compare_to="xq4_local_slot_bounded",
                changed_factor="gate_impl",
                purpose="固定 slot/bounded 的 dense/local 配对",
            ),
        ]
    )

    # 2) 257 槽星启版 x 轴：同一基例共享给 dense/local、目标维度、归档对照。
    xq257_base: dict[str, Any] = {
        "group": "xingqi_257_shared",
        "network": "xingqi",
        "slots": 257,
        "gate_impl": "local",
        "check_policy": "slot",
        "history": "bounded",
        "observe": (),
        "measurement_mode": "mean",
        "quadrature": "x",
        "query_kind": "nullifier",
        "window_start": 128,
    }
    full.extend(
        [
            Case(
                name="xq257_local_slot_bounded_nullifier_x",
                **xq257_base,
                purpose="133 模 257 槽物理与长度基线",
            ),
            Case(
                name="xq257_dense_slot_bounded_nullifier_x",
                **{**xq257_base, "gate_impl": "dense"},
                compare_to="xq257_local_slot_bounded_nullifier_x",
                changed_factor="gate_impl",
            ),
            Case(
                name="xq257_local_slot_bounded_outputs_x",
                **{**xq257_base, "query_kind": "outputs"},
                compare_to="xq257_local_slot_bounded_nullifier_x",
                changed_factor="query_kind",
                purpose="八输出与两零化子投影对账",
            ),
            Case(
                name="xq257_local_slot_bounded_nullifier_archive",
                **{**xq257_base, "archive": True},
                compare_to="xq257_local_slot_bounded_nullifier_x",
                changed_factor="archive",
                purpose="显式应用层归档",
            ),
        ]
    )

    # 3) p 轴物理回归与固定窗口长度扫描（257 共享上面的基例）。
    full.append(
        Case(
            name="xq257_local_slot_bounded_nullifier_p",
            group="physics_p",
            network="xingqi",
            slots=257,
            gate_impl="local",
            check_policy="slot",
            history="bounded",
            observe=(),
            measurement_mode="mean",
            quadrature="p",
            query_kind="nullifier",
            window_start=128,
            purpose="257 槽 p 轴物理回归",
        )
    )
    xq514_fixed = Case(
        name="xq514_local_slot_bounded_fixed_nullifier_x",
        group="window_514",
        network="xingqi",
        slots=514,
        gate_impl="local",
        check_policy="slot",
        history="bounded",
        observe=(),
        measurement_mode="mean",
        quadrature="x",
        query_kind="nullifier",
        window_mode="fixed",
        window_start=128,
        purpose="固定窗口 514 槽，含窗口完成后的无目标尾段",
    )
    full.extend(
        [
            xq514_fixed,
            Case(
                name="xq514_local_slot_bounded_sliding_nullifier_x",
                group="window_514",
                network="xingqi",
                slots=514,
                gate_impl="local",
                check_policy="slot",
                history="bounded",
                observe=(),
                measurement_mode="mean",
                quadrature="x",
                query_kind="nullifier",
                window_mode="sliding",
                window_start=128,
                sliding_period=1,
                purpose="从槽 128 开始的逐槽滑窗，514 槽持续稳态",
                compare_to="xq514_local_slot_bounded_fixed_nullifier_x",
                changed_factor="window_mode",
            ),
            Case(
                name="xq1028_local_slot_bounded_fixed_nullifier_x",
                group="window_1028",
                network="xingqi",
                slots=1028,
                gate_impl="local",
                check_policy="slot",
                history="bounded",
                observe=(),
                measurement_mode="mean",
                quadrature="x",
                query_kind="nullifier",
                window_start=128,
                purpose="固定窗口 1028 槽有界性",
            ),
        ]
    )

    # 4) 单轮采样：两路与四路各一次，固定种子和事件身份。
    full.extend(
        [
            Case(
                name="sample_two_path",
                group="sampling",
                network="two_path",
                slots=8,
                gate_impl="local",
                check_policy="slot",
                history="bounded",
                observe=(),
                measurement_mode="sample",
                seed=0,
                repeat=0,
                query_kind=None,
                purpose="两路单轮采样",
            ),
            Case(
                name="sample_xingqi4",
                group="sampling",
                network="xingqi",
                slots=4,
                gate_impl="local",
                check_policy="slot",
                history="bounded",
                observe=(),
                measurement_mode="sample",
                seed=0,
                repeat=0,
                query_kind=None,
                purpose="四路单轮采样",
            ),
        ]
    )
    return full


def summarize(samples_s: Sequence[float]) -> dict[str, Any]:
    """Summarize positive timing samples; empty input has ``None`` timings."""

    values: list[float] = []
    for sample in samples_s:
        if isinstance(sample, bool):
            raise ValueError(f"invalid timing sample {sample!r}")
        value = float(sample)
        if not math.isfinite(value) or value <= 0.0:
            raise ValueError(f"timing sample must be positive and finite, got {sample!r}")
        values.append(value)
    if not values:
        return {
            "count": 0,
            "min_s": None,
            "median_s": None,
            "p95_s": None,
            "max_s": None,
            "mean_s": None,
        }
    return {
        "count": len(values),
        "min_s": min(values),
        "median_s": float(statistics.median(values)),
        "p95_s": float(np.percentile(values, 95)),
        "max_s": max(values),
        "mean_s": float(statistics.fmean(values)),
    }


def make_unrun_result(case: Case, reason: str) -> dict[str, Any]:
    """Build a not-run case entry without fabricating elapsed measurements."""

    return {
        "name": case.name,
        "case": _case_payload(case),
        "status": "not_run",
        "reason": reason,
        "elapsed_s": None,
        "timing": {
            "slot": summarize([]),
            "run": summarize([]),
            "warmup": {"count": 0, "slots": 0, "included_in_samples": False},
            "slot_p95_s": None,
            "run_range_s": None,
            "run_tail_claim": False,
        },
        "physics_check": None,
        "memory": None,
        "segments": {"compile_s": None, "init_s": None, "finalize_s": None},
    }


def _positive_elapsed_s(start_ns: int) -> float:
    return max(time.perf_counter_ns() - start_ns, 1) / 1e9


def _sanitize_text(text: str) -> str:
    """Remove absolute repo/user paths from free-form error text."""

    cleaned = text
    for path in (str(REPO_ROOT), str(Path.home()), str(Path.cwd())):
        if path and path not in (".", "/"):
            cleaned = cleaned.replace(path, ".")
            cleaned = cleaned.replace(path.replace("\\", "/"), ".")
    cleaned = re.sub(r"(?i)\b[A-Za-z]:[\\/]", "", cleaned)
    return re.sub(r"(?i)\bUsers[\\/][^\\/\s\"']+", "Users/<user>", cleaned)


def _relative_display(path: Path) -> str:
    try:
        resolved = path.resolve()
        return resolved.relative_to(REPO_ROOT).as_posix()
    except (ValueError, OSError):
        return path.name


def _peak_working_set_bytes() -> dict[str, int]:
    """Windows process memory counters via ctypes psapi GetProcessMemoryInfo."""

    if sys.platform != "win32":
        raise RuntimeError("process peak measurement is implemented for Windows only")
    import ctypes
    from ctypes import wintypes

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    counters = PROCESS_MEMORY_COUNTERS()
    counters.cb = ctypes.sizeof(counters)
    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
        wintypes.DWORD,
    ]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    ok = psapi.GetProcessMemoryInfo(
        kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
    )
    if not ok:
        raise OSError("GetProcessMemoryInfo failed")
    return {
        "peak_working_set_bytes": int(counters.PeakWorkingSetSize),
        "working_set_bytes": int(counters.WorkingSetSize),
        "peak_pagefile_bytes": int(counters.PeakPagefileUsage),
    }


def _available_memory_bytes() -> dict[str, Any]:
    """Read physical memory counters; explicit source and fallback."""

    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(status)
        ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
        if ok:
            return {
                "source": "Windows GlobalMemoryStatusEx",
                "total_physical_bytes": int(status.ullTotalPhys),
                "available_physical_bytes": int(status.ullAvailPhys),
                "memory_load_percent": int(status.dwMemoryLoad),
                "available_pagefile_bytes": int(status.ullAvailPageFile),
            }
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")  # type: ignore[attr-defined]
        available_pages = os.sysconf("SC_AVPHYS_PAGES")  # type: ignore[attr-defined]
        total_pages = os.sysconf("SC_PHYS_PAGES")  # type: ignore[attr-defined]
        return {
            "source": "os.sysconf",
            "total_physical_bytes": int(total_pages * page_size),
            "available_physical_bytes": int(available_pages * page_size),
            "memory_load_percent": None,
            "available_pagefile_bytes": None,
        }
    except (AttributeError, OSError, ValueError):
        return {
            "source": "unavailable",
            "total_physical_bytes": None,
            "available_physical_bytes": None,
            "memory_load_percent": None,
            "available_pagefile_bytes": None,
        }


def _git_info() -> dict[str, Any]:
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=10,
        )
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=10,
        )
        commit_value = commit.stdout.strip() if commit.returncode == 0 else None
        dirty = bool(status.stdout.strip()) if status.returncode == 0 else None
        return {"commit": commit_value, "dirty": dirty}
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "dirty": None}


def _numpy_blas_info() -> dict[str, Any]:
    result: dict[str, Any] = {}
    try:
        config = np.__config__.show(mode="dicts")
    except Exception:
        config = None
    if isinstance(config, Mapping):
        deps = config.get("Build Dependencies")
        if isinstance(deps, Mapping):
            for key in ("blas", "lapack"):
                entry = deps.get(key)
                if isinstance(entry, Mapping):
                    result[key] = {
                        "name": entry.get("name"),
                        "version": entry.get("version"),
                    }
        result["simd_extensions"] = sorted(
            str(key) for key in config.get("SIMD Extensions", {})
        ) if isinstance(config.get("SIMD Extensions"), Mapping) else None
    result["numpy_build"] = {
        "openblas_configuration": None,
    }
    try:
        info = np.__config__.CONFIG
        if isinstance(info, Mapping):
            result["numpy_build"]["openblas_configuration"] = info.get(
                "OPENBLAS"
            ) or info.get("openblas configuration")
    except Exception:
        pass
    return result


def _environment_info() -> dict[str, Any]:
    try:
        cpu_model = platform.processor() or platform.machine()
    except Exception:
        cpu_model = platform.machine()
    return {
        "platform": sys.platform,
        "system": platform.platform(),
        "machine": platform.machine(),
        "cpu": cpu_model,
        "cpu_count": os.cpu_count(),
        "python": sys.version,
        "python_version": platform.python_version(),
        "numpy": np.__version__,
        "scipy": scipy.__version__,
        "blas": _numpy_blas_info(),
        "threads": {
            name: os.environ.get(name)
            for name in (
                "OPENBLAS_NUM_THREADS",
                "MKL_NUM_THREADS",
                "OMP_NUM_THREADS",
                "NUMEXPR_NUM_THREADS",
            )
        },
        "threads_fixed_before_numeric_import": True,
        "git": _git_info(),
        "available_resources": _available_memory_bytes(),
        "process_isolation": {
            "peak_measurement": (
                "Windows isolated child PeakWorkingSetSize via ctypes psapi "
                "GetProcessMemoryInfo"
            ),
            "expanded_execution": "subprocess child process with pickle network payload",
            "platform": sys.platform,
        },
    }


def _two_path_loop(d: int = 3, *, alpha: complex = 0.7) -> Network:
    return Network(
        instances=(
            coherent_source("src", alpha),
            beamsplitter("bs", -math.pi / 4, 0.0),
            homodyne("hd", 0.0),
            delay("dly", d),
        ),
        connections=(
            Connection(source=("src", "out"), target=("bs", "in0")),
            Connection(source=("bs", "out0"), target=("hd", "in")),
            Connection(source=("bs", "out1"), target=("dly", "in")),
            Connection(source=("dly", "out"), target=("bs", "in1")),
        ),
        name="two_path_loop",
    )


def _six_path_network() -> Network:
    instances = (
        coherent_source("s0", 0.31 + 0.11j),
        coherent_source("s1", -0.27 + 0.19j),
        coherent_source("s2", 0.23 - 0.29j),
        coherent_source("s3", 0.41 + 0.07j),
        coherent_source("s4", -0.17 - 0.23j),
        coherent_source("s5", 0.29 - 0.13j),
        beamsplitter("bs01", -math.pi / 4, 0.0),
        beamsplitter("bs23", -math.pi / 4, 0.0),
        beamsplitter("bs45", -math.pi / 4, 0.0),
        beamsplitter("mix", -math.pi / 4, 0.3),
        delay("dly", 2),
        phase_shifter("ph", 0.37),
        homodyne("hd_a", 0.2),
        homodyne("hd_b", -0.15),
        discard("dis_a"),
        discard("dis_b"),
        keep("keep_a"),
        keep("keep_b"),
    )
    connections = (
        Connection(source=("s0", "out"), target=("bs01", "in0")),
        Connection(source=("s1", "out"), target=("bs01", "in1")),
        Connection(source=("s2", "out"), target=("bs23", "in0")),
        Connection(source=("s3", "out"), target=("bs23", "in1")),
        Connection(source=("s4", "out"), target=("bs45", "in0")),
        Connection(source=("s5", "out"), target=("bs45", "in1")),
        Connection(source=("bs01", "out0"), target=("mix", "in0")),
        Connection(source=("bs23", "out0"), target=("mix", "in1")),
        Connection(source=("bs01", "out1"), target=("hd_a", "in")),
        Connection(source=("bs23", "out1"), target=("dis_a", "in")),
        Connection(source=("bs45", "out0"), target=("dly", "in")),
        Connection(source=("bs45", "out1"), target=("ph", "in")),
        Connection(source=("dly", "out"), target=("hd_b", "in")),
        Connection(source=("ph", "out"), target=("keep_b", "in")),
        Connection(source=("mix", "out0"), target=("dis_b", "in")),
        Connection(source=("mix", "out1"), target=("keep_a", "in")),
    )
    return Network(instances=instances, connections=connections, name="six_path")


def _xingqi_small_spec(
    long_delay: int | None = None, readout_offset: int | None = None
) -> XingqiSpec:
    return XingqiSpec(
        long_delay=2 if long_delay is None else long_delay,
        readout_offset=2 if readout_offset is None else readout_offset,
        name="xingqi_small_bench",
    )


def _build_plan_and_spec(case: Case) -> tuple[Plan, XingqiSpec | None]:
    if case.network == "xingqi":
        spec = XingqiSpec.for_case("baseline")
        plan = compile_network(build_xingqi_network(spec, quadrature=case.quadrature))
        return plan, spec
    if case.network == "xingqi_small":
        spec = _xingqi_small_spec(case.long_delay, case.readout_offset)
        plan = compile_network(build_xingqi_network(spec, quadrature=case.quadrature))
        return plan, spec
    if case.network == "two_path":
        return compile_network(_two_path_loop(3)), None
    if case.network == "six_path":
        return compile_network(_six_path_network()), None
    raise ValueError(f"unknown network {case.network!r}")


def _config_for_case(case: Case, *, budget_bytes: int | None = None) -> RunConfig:
    return RunConfig(
        measurement_mode=cast(
            Literal["sample", "replay", "mean"], case.measurement_mode
        ),
        seed=case.seed,
        repeat=case.repeat,
        observe=case.observe,
        gate_impl=cast(Literal["dense", "local"], case.gate_impl),
        check_policy=cast(Literal["strict", "slot"], case.check_policy),
        history=cast(Literal["full", "bounded"], case.history),
        budget_bytes=budget_bytes,
    )


def _build_query_for_case(
    case: Case, spec: XingqiSpec | None
) -> MomentQuery | None:
    if case.query_kind is None:
        return None
    if spec is None:
        raise ValueError(
            f"case {case.name!r}: query_kind requires an xingqi-family network"
        )
    start = spec.readout_offset if case.window_start is None else case.window_start
    if case.query_kind == "nullifier":
        base = xingqi_nullifier_query(spec, case.quadrature, start_slot=start)
    elif case.query_kind == "outputs":
        base = xingqi_output_query(spec, case.quadrature, start_slot=start)
    else:
        raise ValueError(f"unknown query_kind {case.query_kind!r}")
    if case.window_mode == "fixed":
        return base
    if case.window_mode == "sliding":
        return MomentQuery(
            name=f"{base.name}_sliding",
            targets=base.targets,
            sliding_first=start,
            sliding_last=case.sliding_last,
            sliding_period=case.sliding_period,
        )
    raise ValueError(f"unknown window_mode {case.window_mode!r}")


@dataclass(frozen=True)
class _PreparedCase:
    case: Case
    plan: Plan
    config: RunConfig
    query: MomentQuery | None
    spec: XingqiSpec | None
    compile_s: float


def _prepare_case(case: Case) -> _PreparedCase:
    began = time.perf_counter_ns()
    plan, spec = _build_plan_and_spec(case)
    compile_s = _positive_elapsed_s(began)
    config = _config_for_case(case)
    query = _build_query_for_case(case, spec)
    return _PreparedCase(
        case=case,
        plan=plan,
        config=config,
        query=query,
        spec=spec,
        compile_s=compile_s,
    )


def _query_starts_at(query: MomentQuery, slot: int) -> bool:
    if query.starts:
        return slot in query.starts
    first = query.sliding_first
    if first is None or slot < first:
        return False
    last = query.sliding_last
    if last is not None and slot > last:
        return False
    return (slot - first) % query.sliding_period == 0


def _query_window_span(query: MomentQuery) -> int:
    max_offset = 0
    for target in query.targets:
        for term in target.terms:
            max_offset = max(max_offset, int(term.offset))
    return max_offset + 1


def _query_first_start(query: MomentQuery) -> int | None:
    if query.starts:
        return min(query.starts)
    return query.sliding_first


def _query_schedule_summary(query: MomentQuery) -> dict[str, Any]:
    return {
        "name": query.name,
        "starts": list(query.starts),
        "sliding_first": query.sliding_first,
        "sliding_last": query.sliding_last,
        "sliding_period": query.sliding_period,
        "window_span_slots": _query_window_span(query),
        "target_names": [target.name for target in query.targets],
        "target_count": len(query.targets),
        "fingerprint": moment_fingerprint((query,)),
    }


def _array_metrics(state: RunState) -> dict[str, int]:
    tdm = state.tdm
    v_bytes = int(tdm.state.V.nbytes)
    mean_bytes = int(tdm.state.rbar.nbytes)
    pending = 0
    retained = 0
    if state.moment_state is not None:
        for window in state.moment_state.pending.values():
            pending += int(
                window.mean.nbytes + window.covariance.nbytes + window.cross.nbytes
            )
        for result in state.moment_state.results:
            retained += int(result.mean.nbytes + result.covariance.nbytes)
    slice_bytes = sum(
        int(value.state.V.nbytes + value.state.rbar.nbytes)
        for value in state.slices.values()
    )
    return {
        "covariance_bytes": v_bytes,
        "mean_bytes": mean_bytes,
        "live_state_total_bytes": v_bytes + mean_bytes,
        "moment_pending_arrays_bytes": pending,
        "moment_retained_arrays_bytes": retained,
        "slice_arrays_bytes": slice_bytes,
        "runtime_arrays_bytes": v_bytes + mean_bytes + pending + retained + slice_bytes,
    }


def _state_metrics(state: RunState) -> dict[str, Any]:
    tdm = state.tdm
    record_status = Counter(
        str(getattr(record, "status", "unknown"))
        for record in tdm.records.values()
    )
    arrays = _array_metrics(state)
    try:
        in_flight = len(tdm.in_flight)
    except TypeError:
        in_flight = len(tuple(tdm.in_flight))
    return {
        "slot": state.slot,
        "active_modes_end": tdm.nmode,
        "active_modes_peak": state.active_peak,
        "queue_modes_in_flight_end": in_flight,
        "delay_available_end": len(state.delay_available),
        "pending_controls_end": len(state.pending_controls),
        "records_len_end": len(tdm.records),
        "record_status_counts_end": dict(record_status),
        "container_lengths_end": {
            "logs": len(state.logs),
            "readouts": len(state.readouts),
            "consumed": len(state.consumed),
            "named_outputs": len(state.named_outputs),
            "slices": len(state.slices),
            "moment_pending": (
                len(state.moment_state.pending) if state.moment_state else 0
            ),
            "moment_results_retained": (
                len(state.moment_state.results) if state.moment_state else 0
            ),
        },
        "container_peaks": dict(state.container_peaks),
        "arrays": arrays,
        "readouts_end": len(state.readouts),
        "logs_end": len(state.logs),
        "slices_end": len(state.slices),
    }


def _moment_result_summary(result: MomentResult) -> dict[str, Any]:
    valid = bool(result.valid)
    return {
        "query": result.query,
        "start_slot": int(result.start_slot),
        "end_slot": int(result.end_slot),
        "valid": valid,
        "reason": result.reason,
        "target_names": list(result.target_names),
        "mean": (
            [float(value) for value in result.mean] if valid else None
        ),
        "covariance": (
            [[float(value) for value in row] for row in result.covariance]
            if valid
            else None
        ),
    }


def run_stream(
    plan: Plan,
    config: RunConfig,
    slots: int,
    *,
    query: MomentQuery | None = None,
    archive_delivered: bool = False,
    finalize: bool = True,
    collect_results: bool = False,
    keep_state: bool = False,
    collect_readout_keys: bool = False,
) -> dict[str, Any]:
    """Run one streaming pass with slot timing, segments, memory and windows."""

    if isinstance(slots, bool) or not isinstance(slots, int) or slots < 1:
        raise ValueError(f"slots must be a positive integer, got {slots!r}")
    queries = (query,) if query is not None else None
    run_began = time.perf_counter_ns()
    init_began = time.perf_counter_ns()
    if queries is not None:
        state = initialize_moments(plan, config, queries)
    else:
        state = initialize(plan, config)
    init_s = _positive_elapsed_s(init_began)

    slot_times: list[float] = []
    slot_infos: list[dict[str, Any]] = []
    delivered_logs = 0
    delivered_readouts = 0
    delivered_moment_results = 0
    completed_valid_windows = 0
    archived_chunks = 0
    archived_moment_array_bytes = 0
    archive_elapsed_ns = 0
    delivery_elapsed_ns = 0
    pending_in_slot_peak = 0
    pending_slot_end_peak = 0
    result_summaries: list[dict[str, Any]] = []
    readout_key_summaries: list[dict[str, Any]] = []
    valid_results: list[MomentResult] = []
    archived: list[Any] = []

    for _ in range(slots):
        slot = state.slot
        before_pending = (
            len(state.moment_state.pending)
            if state.moment_state is not None
            else 0
        )
        new_start = (
            1 if query is not None and _query_starts_at(query, slot) else 0
        )
        step_began = time.perf_counter_ns()
        step_result = step_slot(plan, state)
        slot_times.append(_positive_elapsed_s(step_began))

        delivery_began = time.perf_counter_ns()
        state = step_result.state
        delivered_logs += len(step_result.events)
        delivered_readouts += len(step_result.records)
        if collect_readout_keys:
            for record in step_result.records:
                key = getattr(record, "key", None)
                value = getattr(record, "value", None)
                if key is None:
                    continue
                if isinstance(value, complex):
                    encoded_value: Any = {
                        "real": float(value.real),
                        "imag": float(value.imag),
                    }
                elif value is not None:
                    encoded_value = float(value)
                else:
                    encoded_value = None
                readout_key_summaries.append(
                    {
                        "instance": key.instance,
                        "port": key.port,
                        "slot": int(key.slot),
                        "op": key.op,
                        "value": encoded_value,
                    }
                )
        delivered_moment_results += len(step_result.moment_results)
        for moment_result in step_result.moment_results:
            if moment_result.valid:
                completed_valid_windows += 1
            result_summaries.append(_moment_result_summary(moment_result))
            if collect_results and moment_result.valid:
                valid_results.append(moment_result)
        delivery_elapsed_ns += max(time.perf_counter_ns() - delivery_began, 1)
        if archive_delivered:
            archive_began = time.perf_counter_ns()
            archived.append(
                (
                    tuple(step_result.events),
                    tuple(step_result.records),
                    tuple(step_result.moment_results),
                )
            )
            archived_chunks += 1
            for moment_result in step_result.moment_results:
                archived_moment_array_bytes += int(
                    moment_result.mean.nbytes + moment_result.covariance.nbytes
                )
            archive_elapsed_ns += max(time.perf_counter_ns() - archive_began, 1)

        after_pending = (
            len(state.moment_state.pending)
            if state.moment_state is not None
            else 0
        )
        pending_in_slot_peak = max(
            pending_in_slot_peak, before_pending + new_start, after_pending
        )
        pending_slot_end_peak = max(pending_slot_end_peak, after_pending)
        slot_infos.append(
            {
                "slot": slot,
                "before_pending": before_pending,
                "new_start": new_start,
                "after_pending": after_pending,
                "delivered_results": len(step_result.moment_results),
            }
        )

    pre_finalize_arrays = _array_metrics(state)
    pre_finalize_pending = (
        len(state.moment_state.pending)
        if state.moment_state is not None
        else 0
    )
    finalize_invalid_results = 0
    finalize_s: float | None = None
    if query is not None and finalize:
        finalize_began = time.perf_counter_ns()
        finalized = finalize_moments(plan, state)
        state = finalized.state
        finalize_invalid_results = len(finalized.moment_results)
        finalize_s = _positive_elapsed_s(finalize_began)
    run_elapsed_s = _positive_elapsed_s(run_began)

    # Segment by query schedule and per-slot pending state.
    segment_names: list[str] = []
    if query is None:
        segment_names = ["steady"] * slots
    else:
        first_start = _query_first_start(query)
        span = _query_window_span(query)
        for info in slot_infos:
            slot = int(info["slot"])
            if first_start is not None and slot < first_start:
                segment_names.append("warmup")
            elif (
                first_start is not None
                and slot < first_start + span
                and info["before_pending"] + info["new_start"] > 0
            ):
                segment_names.append("first_window")
            elif (
                info["before_pending"] > 0
                or info["after_pending"] > 0
                or info["delivered_results"] > 0
                or (query.sliding_first is not None and _query_starts_at(query, slot))
            ):
                segment_names.append("steady")
            else:
                segment_names.append("tail_no_pending")
    segment_times: dict[str, list[float]] = defaultdict(list)
    for kind, elapsed in zip(segment_names, slot_times, strict=True):
        segment_times[kind].append(elapsed)
    segment_slot_counts = {
        kind: len(segment_times.get(kind, []))
        for kind in ("warmup", "first_window", "steady", "tail_no_pending")
    }
    segments = {
        kind: summarize(segment_times.get(kind, []))
        for kind in ("warmup", "first_window", "steady", "tail_no_pending")
    }
    segments["all_slots"] = summarize(slot_times)

    arrays_after = _array_metrics(state)
    try:
        stream_estimate: dict[str, Any] | None = estimate_stream_memory(
            plan, config, queries, slots=slots
        )
    except Exception as exc:  # pragma: no cover - diagnostic only
        stream_estimate = {"error": _sanitize_text(str(exc))}
    footprint: dict[str, Any]
    try:
        footprint = estimate_state_footprint(state)
    except Exception as exc:  # pragma: no cover - diagnostic only
        footprint = {"error": _sanitize_text(str(exc))}
    archive_info = {
        "enabled": bool(archive_delivered),
        "archived_chunk_count": archived_chunks,
        "delivered_log_records": delivered_logs,
        "delivered_readout_records": delivered_readouts,
        "delivered_moment_results": delivered_moment_results,
        "archived_moment_array_bytes": archived_moment_array_bytes,
        "note": (
            "调用方归档单独列账，不计入运行时活跃态或 bounded 容器；"
            "完整历史模式的容器计数另见 container_lengths_end"
        ),
    }
    memory = {
        "live_state": {
            "covariance_bytes": arrays_after["covariance_bytes"],
            "mean_bytes": arrays_after["mean_bytes"],
            "total_bytes": arrays_after["live_state_total_bytes"],
        },
        "arrays": arrays_after,
        "pre_finalize_arrays": pre_finalize_arrays,
        "runtime_arrays_bytes": arrays_after["runtime_arrays_bytes"],
        "container_lengths_end": {
            "logs": len(state.logs),
            "readouts": len(state.readouts),
            "consumed": len(state.consumed),
            "named_outputs": len(state.named_outputs),
            "slices": len(state.slices),
            "moment_pending": (
                len(state.moment_state.pending) if state.moment_state else 0
            ),
            "moment_results_retained": (
                len(state.moment_state.results) if state.moment_state else 0
            ),
        },
        "container_peaks": dict(state.container_peaks),
        "state_metrics": _state_metrics(state),
        "estimate_state_footprint": footprint,
        "estimate_stream_memory": stream_estimate,
        "archive": archive_info,
        "scope": {
            "runtime_arrays": "ndarray.nbytes (V, rbar, moment arrays, slices)",
            "caller_archive": "kept separately by caller, counted in archive block",
            "process_peak": "measured in isolated child process, not here",
        },
    }
    if query is not None:
        window_stats: dict[str, Any] = {
            "query": _query_schedule_summary(query),
            "window_span_slots": _query_window_span(query),
            "first_start_slot": _query_first_start(query),
            "completed_valid_windows": completed_valid_windows,
            "delivered_moment_results": delivered_moment_results,
            "finalize_invalid_windows": finalize_invalid_results,
            "pending_in_slot_peak": pending_in_slot_peak,
            "pending_slot_end_peak": pending_slot_end_peak,
            "pending_before_finalize": pre_finalize_pending,
            "pending_after_finalize": (
                len(state.moment_state.pending)
                if state.moment_state is not None
                else 0
            ),
        }
    else:
        window_stats = {
            "query": None,
            "completed_valid_windows": 0,
            "delivered_moment_results": 0,
            "pending_in_slot_peak": 0,
            "pending_slot_end_peak": 0,
            "pending_before_finalize": 0,
            "pending_after_finalize": 0,
        }
    timing = {
        "slot": summarize(slot_times),
        "segments": segments,
        "segment_slot_counts": segment_slot_counts,
        "init_s": init_s,
        "finalize_s": finalize_s,
        "delivery_s": max(delivery_elapsed_ns, 1) / 1e9,
        "archive_s": (
            max(archive_elapsed_ns, 1) / 1e9 if archive_delivered else None
        ),
        "run_elapsed_s": run_elapsed_s,
    }
    output: dict[str, Any] = {
        "status": "measured",
        "timing": timing,
        "slot_times_s": slot_times,
        "segment_times_s": {
            kind: list(segment_times.get(kind, []))
            for kind in ("warmup", "first_window", "steady", "tail_no_pending")
        },
        "memory": memory,
        "window_stats": window_stats,
        "moment_results_summary": result_summaries,
        "readout_key_summaries": readout_key_summaries,
        "delivered": {
            "log_records": delivered_logs,
            "readout_records": delivered_readouts,
            "moment_results": delivered_moment_results,
        },
        "config_version": config_fingerprint(plan, config),
        "plan_version": plan.version,
    }
    if keep_state:
        output["_final_state"] = state
    if collect_results:
        output["moment_results"] = valid_results
    return output


def projection_probe(
    plan: Plan,
    config: RunConfig,
    compact_query: MomentQuery,
    output_query: MomentQuery,
    weights: np.ndarray | Sequence[Sequence[float]],
    *,
    slots: int,
) -> dict[str, Any]:
    """Compare direct compact targets with the projection of output covariance."""

    weight_matrix = np.asarray(weights, dtype=float)
    if weight_matrix.ndim != 2:
        raise ValueError("weights must be a 2-D matrix")
    compact_run = run_stream(
        plan,
        config,
        slots,
        query=compact_query,
        finalize=True,
        collect_results=True,
    )
    output_run = run_stream(
        plan,
        config,
        slots,
        query=output_query,
        finalize=True,
        collect_results=True,
    )
    compact_results = {
        int(result.start_slot): result
        for result in compact_run.get("moment_results", [])
        if result.valid
    }
    output_results = {
        int(result.start_slot): result
        for result in output_run.get("moment_results", [])
        if result.valid
    }
    common_starts = sorted(set(compact_results) & set(output_results))
    max_mean_diff = 0.0
    max_cov_diff = 0.0
    target_names_ok = True
    for start in common_starts:
        compact = compact_results[start]
        outputs = output_results[start]
        if (
            weight_matrix.shape
            != (len(compact.target_names), len(outputs.target_names))
        ):
            raise ValueError(
                "weights shape does not match compact/output target counts"
            )
        projected_mean = weight_matrix @ outputs.mean
        projected_cov = weight_matrix @ outputs.covariance @ weight_matrix.T
        max_mean_diff = max(
            max_mean_diff,
            float(np.max(np.abs(projected_mean - compact.mean))),
        )
        max_cov_diff = max(
            max_cov_diff,
            float(np.max(np.abs(projected_cov - compact.covariance))),
        )
    compact_stats = compact_run["window_stats"]
    output_stats = output_run["window_stats"]
    valid = bool(common_starts) and target_names_ok
    if max_mean_diff > 1e-10 or max_cov_diff > 1e-10:
        valid = False
    return {
        "valid": valid,
        "windows": len(common_starts),
        "compare_starts": common_starts,
        "max_abs_diff_mean": max_mean_diff,
        "max_abs_diff_covariance": max_cov_diff,
        "target_names_ok": target_names_ok,
        "compact_query": _query_schedule_summary(compact_query),
        "output_query": _query_schedule_summary(output_query),
        "pending_in_slot_peak": compact_stats["pending_in_slot_peak"],
        "pending_slot_end_peak": compact_stats["pending_slot_end_peak"],
        "compact_pending_in_slot_peak": compact_stats["pending_in_slot_peak"],
        "compact_pending_slot_end_peak": compact_stats["pending_slot_end_peak"],
        "output_pending_in_slot_peak": output_stats["pending_in_slot_peak"],
        "output_pending_slot_end_peak": output_stats["pending_slot_end_peak"],
        "tolerances": {"mean": 1e-10, "covariance": 1e-10},
    }


def _log_tuples(logs: Sequence[Any]) -> tuple[Any, ...]:
    return tuple(
        (
            entry.action,
            entry.slot,
            entry.instance,
            entry.port,
            entry.key,
            entry.mode,
            entry.due_slot,
            entry.detail,
        )
        for entry in logs
    )


def _compare_final_states(
    expanded_state: Any, stream_state: Any
) -> dict[str, Any]:
    expanded_ids = tuple(sorted(expanded_state.mode_ids))
    stream_ids = tuple(sorted(stream_state.mode_ids))
    same_modes = expanded_ids == stream_ids
    max_cov_diff: float | None = None
    max_mean_diff: float | None = None
    if same_modes:
        if expanded_ids:
            reduced_expanded = expanded_state.reduced(expanded_ids)
            reduced_stream = stream_state.reduced(stream_ids)
            max_cov_diff = float(
                np.max(np.abs(reduced_expanded.V - reduced_stream.V))
            )
            max_mean_diff = float(
                np.max(np.abs(reduced_expanded.rbar - reduced_stream.rbar))
            )
        else:
            max_cov_diff = 0.0
            max_mean_diff = 0.0
    return {
        "same_live_modes": same_modes,
        "expanded_mode_count": len(expanded_ids),
        "step_mode_count": len(stream_ids),
        "max_abs_final_covariance_diff": max_cov_diff,
        "max_abs_final_mean_diff": max_mean_diff,
    }


def expanded_probe(
    plan: Plan, slots: int, budget_bytes: int | None = 1_000_000
) -> dict[str, Any]:
    """Run finite-window dense expansion and compare with step conditional path."""

    if isinstance(slots, bool) or not isinstance(slots, int) or slots < 1:
        raise ValueError(f"slots must be a positive integer, got {slots!r}")
    if budget_bytes is not None and (
        isinstance(budget_bytes, bool)
        or not isinstance(budget_bytes, int)
        or budget_bytes < 0
    ):
        raise ValueError(f"budget_bytes must be a non-negative integer, got {budget_bytes!r}")
    config = RunConfig(
        measurement_mode="mean",
        observe=(),
        gate_impl="dense",
        check_policy="strict",
        history="full",
        budget_bytes=budget_bytes,
    )
    estimate = estimate_expanded_memory(plan, slots)
    began = time.perf_counter_ns()
    expanded = run_expanded(plan, slots, config)
    expanded_elapsed_s = _positive_elapsed_s(began)

    stream_began = time.perf_counter_ns()
    stream_state = initialize(plan, config)
    for _ in range(slots):
        stream_state = step_slot(plan, stream_state).state
    stream_elapsed_s = _positive_elapsed_s(stream_began)

    expanded_keys = set(expanded.readouts)
    stream_keys = set(stream_state.readouts)
    same_readout_keys = expanded_keys == stream_keys
    max_readout_diff = 0.0
    if same_readout_keys:
        for key in expanded_keys:
            diff = abs(
                complex(expanded.readouts[key]) - complex(stream_state.readouts[key])
            )
            max_readout_diff = max(max_readout_diff, float(diff))
    else:
        max_readout_diff = float("inf")

    state_comparison = _compare_final_states(expanded.final_state, stream_state.tdm)
    expanded_logs = _log_tuples(expanded.logs)
    stream_logs = _log_tuples(stream_state.logs)
    logs_equal = expanded_logs == stream_logs
    max_cov = state_comparison["max_abs_final_covariance_diff"]
    max_mean = state_comparison["max_abs_final_mean_diff"]
    physics_ok = bool(
        same_readout_keys
        and logs_equal
        and state_comparison["same_live_modes"]
        and max_cov is not None
        and max_mean is not None
        and max_cov <= 1e-10
        and max_mean <= 1e-10
        and max_readout_diff <= 1e-12
    )
    result_is_moment = isinstance(expanded, MomentResult)
    return {
        "result_kind": "expanded_dense",
        "result_type": type(expanded).__name__,
        "is_moment_result": result_is_moment,
        "has_moment_query": False,
        "note": (
            "有限窗口稠密条件轨迹结果，不是无条件 MomentResult；"
            "不能把它当作无条件零化子统计"
        ),
        "slots": slots,
        "total_modes": estimate["total_modes"],
        "single_matrix_bytes": estimate["single_matrix_bytes"],
        "estimated_peak_bytes": estimate["estimated_peak_bytes"],
        "budget_bytes": budget_bytes,
        "elapsed_s": expanded_elapsed_s,
        "stream_conditional_elapsed_s": stream_elapsed_s,
        "readout_count": len(expanded.readouts),
        "log_count": len(expanded.logs),
        "final_modes": state_comparison["expanded_mode_count"],
        "final_state_arrays_bytes": int(
            expanded.final_state.state.V.nbytes
            + expanded.final_state.state.rbar.nbytes
        ),
        "run_config": {
            "measurement_mode": config.measurement_mode,
            "observe": list(config.observe),
            "gate_impl": config.gate_impl,
            "gate_path": "apply_optical_gate (dense)",
            "check_policy": config.check_policy,
            "history": config.history,
            "budget_bytes": budget_bytes,
        },
        "bounded_history_supported": False,
        "comparison": {
            "same_readouts": same_readout_keys,
            "max_abs_readout_diff": max_readout_diff,
            "logs_equal": logs_equal,
            "expanded_log_count": len(expanded.logs),
            "stream_log_count": len(stream_state.logs),
            **state_comparison,
            "physics_check": {
                "passed": physics_ok,
                "tolerances": {
                    "covariance": 1e-10,
                    "mean": 1e-10,
                    "readout": 1e-12,
                },
            },
        },
        "config_version": expanded.config_version,
    }


def _network_for_pickle(network: Network) -> Network:
    """Copy a Network with plain dict params so it can cross a subprocess."""

    instances: list[Instance] = []
    for instance in network.instances:
        clone = object.__new__(Instance)
        object.__setattr__(clone, "id", instance.id)
        object.__setattr__(clone, "kind", instance.kind)
        object.__setattr__(clone, "ports", instance.ports)
        object.__setattr__(clone, "params", dict(instance.params))
        object.__setattr__(
            clone, "direct_dependencies", tuple(instance.direct_dependencies)
        )
        instances.append(clone)
    return Network(
        instances=tuple(instances),
        connections=network.connections,
        clock_period_s=network.clock_period_s,
        bases=network.bases,
        name=network.name,
    )


def _child_utf8_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _execute_expanded_isolated(
    plan: Plan,
    slots: int,
    budget_bytes: int | None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Execute expanded_probe in a fresh subprocess and return its JSON."""

    network = _network_for_pickle(plan.network)
    payload = {
        "network_pickle_b64": base64.b64encode(pickle.dumps(network)).decode("ascii"),
        "slots": int(slots),
        "budget_bytes": budget_bytes,
    }
    timeout = None if timeout_s is None else max(5.0, float(timeout_s))
    wall_began = time.perf_counter_ns()
    proc = subprocess.run(
        [sys.executable, "-m", "benchmarks.benchmark_tdm_p3", "--isolated-expanded"],
        input=base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii"),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_child_utf8_env(),
        cwd=REPO_ROOT,
        check=False,
        timeout=timeout,
    )
    wall_s = _positive_elapsed_s(wall_began)
    if proc.returncode != 0:
        raise RuntimeError(
            "isolated expanded child failed: "
            + _sanitize_text((proc.stderr or proc.stdout)[-1500:])
        )
    try:
        result = cast(dict[str, Any], json.loads(proc.stdout))
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            "isolated expanded child did not emit JSON: "
            + _sanitize_text(proc.stdout[-1500:])
        ) from exc
    result["parent_wall_s"] = wall_s
    return result


def _isolated_expanded_main() -> None:
    raw = sys.stdin.read().strip()
    if not raw:
        raise SystemExit("missing isolated expanded payload")
    payload = json.loads(base64.b64decode(raw).decode("utf-8"))
    network = pickle.loads(base64.b64decode(payload["network_pickle_b64"]))
    plan = compile_network(network)
    result = expanded_probe(
        plan, int(payload["slots"]), payload.get("budget_bytes")
    )
    print(json.dumps(result, ensure_ascii=True))


def assess_expansion(
    plan: Plan,
    slots: int,
    budget_bytes: int | None,
    time_budget_s: float | None,
    *,
    allow_execution: bool = False,
    calibration: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assess dense expanded memory/time budgets; execute only when allowed.

    Returns the first-layer kernel estimate plus explicit breakdown fields,
    rejection evidence, and optional isolated subprocess measurement result.
    """

    if not isinstance(plan, Plan):
        raise ValueError("plan must be a compiled Plan")
    if isinstance(slots, bool) or not isinstance(slots, int) or slots < 1:
        raise ValueError(f"slots must be a positive integer, got {slots!r}")
    if budget_bytes is not None and (
        isinstance(budget_bytes, bool)
        or not isinstance(budget_bytes, int)
        or budget_bytes < 0
    ):
        raise ValueError("budget_bytes must be a non-negative integer or None")
    if time_budget_s is not None and (
        isinstance(time_budget_s, bool)
        or not isinstance(time_budget_s, (int, float))
        or not math.isfinite(float(time_budget_s))
        or float(time_budget_s) < 0
    ):
        raise ValueError("time_budget_s must be a non-negative finite number or None")

    kernel_estimate = estimate_expanded_memory(plan, slots)
    total_modes = int(kernel_estimate["total_modes"])
    single_bytes = int(kernel_estimate["single_matrix_bytes"])
    peak_bytes = int(kernel_estimate["estimated_peak_bytes"])
    temporary_copies = int(ESTIMATE_TEMPORARY_COPIES)
    extra_temp_bytes = single_bytes * temporary_copies
    mean_bytes = 16 * total_modes

    calibration_entries = list(calibration or [])
    coefficients: list[float] = []
    for entry in calibration_entries:
        modes_value = entry.get("total_modes")
        slots_value = entry.get("slots")
        elapsed_value = entry.get("elapsed_s")
        if (
            isinstance(modes_value, int)
            and modes_value > 0
            and isinstance(slots_value, int)
            and slots_value > 0
            and isinstance(elapsed_value, (int, float))
            and math.isfinite(float(elapsed_value))
            and float(elapsed_value) > 0.0
        ):
            coefficients.append(
                float(elapsed_value) / (modes_value * modes_value * slots_value)
            )
    if coefficients:
        coeff = max(coefficients)
        safety = CALIBRATION_SAFETY_FACTOR
        model_source = "calibration_max_with_safety_factor"
    else:
        coeff = DEFAULT_EXPANDED_TIME_COEFF
        safety = 1.0
        model_source = "default_rough_constant"
    budget_fits = True if budget_bytes is None else budget_bytes >= peak_bytes
    budget_margin = None if budget_bytes is None else budget_bytes - peak_bytes
    time_estimate_s = coeff * safety * total_modes * total_modes * slots
    time_fits = (
        True
        if time_budget_s is None
        else time_estimate_s <= float(time_budget_s)
    )

    source_count = max(len(plan.sources), 1)
    delay_modes = sum(int(value) for value in plan.delays.values())

    def slots_for_modes(max_modes: int) -> int:
        if max_modes < delay_modes:
            return 0
        return max((max_modes - delay_modes) // source_count, 0)

    budget_max_modes = (
        math.isqrt(budget_bytes // (32 * (1 + temporary_copies)))
        if budget_bytes is not None and budget_bytes >= 0
        else None
    )
    budget_max_slots = (
        slots_for_modes(budget_max_modes)
        if budget_max_modes is not None
        else None
    )
    time_max_slots: int | None = None
    if time_budget_s is not None and coeff * safety > 0.0:
        # Binary search the largest slot count whose rough time estimate fits.
        low, high = 0, max(int(slots), 1)
        while True:
            est = coeff * safety * high * (
                high * source_count + delay_modes
            ) ** 2
            if est > float(time_budget_s):
                break
            high *= 2
            if high > 10_000_000:
                break
        while low < high:
            mid = (low + high + 1) // 2
            est = coeff * safety * mid * (
                mid * source_count + delay_modes
            ) ** 2
            if est <= float(time_budget_s):
                low = mid
            else:
                high = mid - 1
        time_max_slots = low
    time_max_modes = (
        time_max_slots * source_count + delay_modes
        if time_max_slots is not None
        else None
    )

    estimate: dict[str, Any] = dict(kernel_estimate)
    estimate.update(
        {
            "temporary_copies": temporary_copies,
            "extra_temporary_bytes": extra_temp_bytes,
            "mean_vector_bytes": mean_bytes,
            "budget_fits": budget_fits,
            "budget_margin_bytes": budget_margin,
            "time_estimate_s": time_estimate_s,
            "time_fits": time_fits,
            "time_estimate_model": {
                "coefficient_s_per_mode2_slot": coeff,
                "safety_factor": safety,
                "source": model_source,
                "calibration_entries": len(calibration_entries),
                "calibration_observed_max_modes": max(
                    (
                        int(entry["total_modes"])
                        for entry in calibration_entries
                        if isinstance(entry.get("total_modes"), int)
                    ),
                    default=None,
                ),
            },
        }
    )
    available = _available_memory_bytes()
    peak_scope_note = (
        "estimated_peak_bytes is the kernel dense-copy estimate "
        "(single matrix plus three temporary copies), not whole-process peak; "
        "it excludes stepwise initial-mode growth, BLAS workspace, validation "
        "temporaries, logs, slices, returned state and allocator overhead"
    )

    status = "estimated"
    execution_status = "not_run"
    reason: str | None = None
    allocation_attempted = False
    elapsed_s: float | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    rejection_evidence: dict[str, Any] | None = None
    if not budget_fits:
        status = "rejected"
        reason = "memory_budget_exceeded"
        rejection_evidence = {
            "kind": "memory",
            "budget_bytes": budget_bytes,
            "required_estimated_peak_bytes": peak_bytes,
            "shortfall_bytes": None
            if budget_bytes is None
            else peak_bytes - budget_bytes,
            "max_modes_by_budget_estimate": budget_max_modes,
            "max_slots_by_budget_estimate": budget_max_slots,
            "observed_max_expanded_modes": max(
                (
                    int(entry["total_modes"])
                    for entry in calibration_entries
                    if isinstance(entry.get("total_modes"), int)
                ),
                default=None,
            ),
        }
    elif not time_fits:
        status = "rejected"
        reason = "time_budget_exceeded"
        rejection_evidence = {
            "kind": "time",
            "time_budget_s": float(time_budget_s) if time_budget_s is not None else None,
            "estimated_time_s": time_estimate_s,
            "max_slots_by_time_estimate": time_max_slots,
            "max_modes_by_time_estimate": time_max_modes,
            "max_slots_by_budget_estimate": budget_max_slots,
            "observed_max_expanded_modes": max(
                (
                    int(entry["total_modes"])
                    for entry in calibration_entries
                    if isinstance(entry.get("total_modes"), int)
                ),
                default=None,
            ),
            "fallback": (
                "large expanded run not executed; streaming bounded 133-mode "
                "comparisons and small-window expanded probes remain available"
            ),
        }
    elif not allow_execution:
        status = "estimated"
        reason = "explicit_run_not_requested"
    else:
        allocation_attempted = True
        try:
            child_result = _execute_expanded_isolated(
                plan,
                slots,
                budget_bytes,
                timeout_s=(
                    float(time_budget_s) if time_budget_s is not None else None
                ),
            )
        except Exception as exc:
            status = "failed"
            execution_status = "failed"
            reason = "child_process_failed"
            error = _sanitize_text(str(exc))
        else:
            result = child_result
            elapsed_s = float(child_result.get("elapsed_s", 0.0))
            if not math.isfinite(elapsed_s) or elapsed_s <= 0.0:
                elapsed_s = float(child_result.get("parent_wall_s", 0.0))
            status = "measured"
            execution_status = "measured"
            reason = None

    return {
        "status": status,
        "execution_status": execution_status,
        "reason": reason,
        "error": error,
        "slots": slots,
        "budget_bytes": budget_bytes,
        "time_budget_s": time_budget_s,
        "run_requested": bool(allow_execution),
        "allocation_attempted": allocation_attempted,
        "elapsed_s": elapsed_s,
        "total_modes": total_modes,
        "single_matrix_bytes": single_bytes,
        "estimated_peak_bytes": peak_bytes,
        "temporary_copies": temporary_copies,
        "extra_temporary_bytes": extra_temp_bytes,
        "mean_vector_bytes": mean_bytes,
        "estimate": estimate,
        "peak_scope_note": peak_scope_note,
        "available_memory": available,
        "budget_max_modes_estimate": budget_max_modes,
        "budget_max_slots_estimate": budget_max_slots,
        "time_max_slots_estimate": time_max_slots,
        "rejection_evidence": rejection_evidence,
        "result": result,
    }


def _execute_case_once(
    prepared: _PreparedCase, *, keep_state: bool = False
) -> dict[str, Any]:
    case = prepared.case
    result = run_stream(
        prepared.plan,
        prepared.config,
        case.slots,
        query=prepared.query,
        archive_delivered=case.archive,
        finalize=True,
        collect_results=False,
        keep_state=keep_state,
        collect_readout_keys=case.measurement_mode == "sample",
    )
    result["compile_s"] = prepared.compile_s
    return result


def _non_none_summary(values: Sequence[float | None]) -> dict[str, Any]:
    positives = [float(value) for value in values if value is not None]
    return summarize(positives)


def _assemble_case_result(
    case: Case,
    prepared: _PreparedCase,
    formal_runs: Sequence[dict[str, Any]],
    warmup_runs: Sequence[dict[str, Any]],
    *,
    repeats_requested: int,
    repeats_actual: int,
    physics_check: dict[str, Any] | None = None,
    adaptive_extra_repeats: int = 0,
) -> dict[str, Any]:
    if not formal_runs:
        return make_unrun_result(case, "no formal run recorded")
    slot_samples = [
        float(value)
        for run in formal_runs
        for value in run["slot_times_s"]
    ]
    run_samples = [
        float(run["timing"]["run_elapsed_s"]) for run in formal_runs
    ]
    slot_summary = summarize(slot_samples)
    run_summary = summarize(run_samples)
    warmup: dict[str, Any] = {
        "count": len(warmup_runs),
        "slots": len(warmup_runs) * case.slots,
        "included_in_samples": False,
    }
    if warmup_runs:
        warmup["run_elapsed_s"] = [
            float(run["timing"]["run_elapsed_s"]) for run in warmup_runs
        ]
    segment_summaries: dict[str, Any] = {}
    for kind in ("warmup", "first_window", "steady", "tail_no_pending"):
        times = [
            float(value)
            for run in formal_runs
            for value in run.get("segment_times_s", {}).get(kind, [])
        ]
        segment_summaries[kind] = summarize(times)
    segment_summaries["all_slots"] = slot_summary
    segment_slot_counts = dict(formal_runs[0]["timing"]["segment_slot_counts"])
    segments = {
        "compile_s": prepared.compile_s,
        "init_s": _non_none_summary(
            [run["timing"]["init_s"] for run in formal_runs]
        ),
        "finalize_s": _non_none_summary(
            [run["timing"]["finalize_s"] for run in formal_runs]
        ),
        "delivery_s": _non_none_summary(
            [run["timing"]["delivery_s"] for run in formal_runs]
        ),
        "archive_s": _non_none_summary(
            [run["timing"]["archive_s"] for run in formal_runs]
        ),
        "slot_segments": segment_summaries,
        "segment_slot_counts": segment_slot_counts,
        "wall_note": (
            "run_elapsed_s 覆盖初始化、逐槽执行（含交付/可选归档）与最终结算；"
            "compile 与预热不计入正式样本"
        ),
    }
    timing = {
        "slot": slot_summary,
        "run": run_summary,
        "slot_p95_s": slot_summary["p95_s"],
        "run_range_s": (
            [run_summary["min_s"], run_summary["max_s"]]
            if run_summary["count"]
            else None
        ),
        "run_tail_claim": False,
        "warmup": warmup,
        "repeats_requested": int(repeats_requested),
        "repeats_actual": int(repeats_actual),
        "adaptive_extra_repeats": int(adaptive_extra_repeats),
        "slot_samples_s": slot_samples,
        "run_samples_s": run_samples,
        "note": (
            "槽内 P95 来自逐槽计时样本；完整运行只有少量重复，"
            "run_range 不能用来声称尾延迟可靠"
        ),
    }
    first = formal_runs[0]
    identifiers = {
        "network_name": case.network,
        "plan_version": prepared.plan.version,
        "config_version": first["config_version"],
        "config_fingerprint": config_fingerprint(prepared.plan, prepared.config),
        "run_config": {
            "measurement_mode": prepared.config.measurement_mode,
            "seed": prepared.config.seed,
            "repeat": prepared.config.repeat,
            "observe": list(prepared.config.observe),
            "gate_impl": prepared.config.gate_impl,
            "check_policy": prepared.config.check_policy,
            "history": prepared.config.history,
            "budget_bytes": prepared.config.budget_bytes,
        },
        "query": (
            _query_schedule_summary(prepared.query)
            if prepared.query is not None
            else None
        ),
        "archive_delivered": case.archive,
    }
    output: dict[str, Any] = {
        "name": case.name,
        "case": _case_payload(case),
        "status": "measured",
        "reason": None,
        "elapsed_s": run_summary["median_s"],
        "timing": timing,
        "segments": segments,
        "identifiers": identifiers,
        "memory": first["memory"],
        "window_stats": first["window_stats"],
        "moment_results_summary": first["moment_results_summary"],
        "readout_key_summaries": first["readout_key_summaries"],
        "delivered": first["delivered"],
        "physics_check": physics_check,
    }
    if "_final_state" in first:
        output["_final_state"] = first["_final_state"]
    return output


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def run_case(
    case: Case,
    *,
    repeats: int = 1,
    warmup: bool = True,
    keep_state: bool = False,
) -> dict[str, Any]:
    """Run one case with one excluded warmup run and ``repeats`` formal runs."""

    if not _is_positive_int(repeats):
        raise ValueError(f"repeats must be a positive integer, got {repeats!r}")
    prepared = _prepare_case(case)
    warmup_runs: list[dict[str, Any]] = []
    if warmup:
        warmup_runs.append(_execute_case_once(prepared, keep_state=False))
    formal_runs = [
        _execute_case_once(prepared, keep_state=keep_state)
        for _ in range(repeats)
    ]
    return _assemble_case_result(
        case,
        prepared,
        formal_runs,
        warmup_runs,
        repeats_requested=repeats,
        repeats_actual=repeats,
    )


def _load_p0_reference() -> dict[str, Any]:
    path = REPO_ROOT / P0_FIXTURE_REL
    document = json.loads(path.read_text(encoding="utf-8"))
    cases = {case["id"]: case for case in document["cases"]}
    return {
        "path": P0_FIXTURE_REL,
        "tolerance_db": float(cases["baseline"]["expected"]["tolerance_db"]),
        "tolerance_var": float(cases["baseline"]["expected"]["tolerance_var"]),
        "baseline_expected": cases["baseline"]["expected"],
        "baseline_case": cases["baseline"],
    }


def _select_valid_summary(
    case_result: Mapping[str, Any], start_slot: int | None
) -> dict[str, Any] | None:
    valid = [
        summary
        for summary in case_result.get("moment_results_summary", [])
        if summary.get("valid")
    ]
    if not valid:
        return None
    if start_slot is None:
        return cast(dict[str, Any], valid[0])
    for summary in valid:
        if int(summary["start_slot"]) == int(start_slot):
            return cast(dict[str, Any], summary)
    return None


def _nullifier_projection_weights(
    quadrature: str, readout_offset: int, output_target_names: Sequence[str]
) -> tuple[list[str], np.ndarray]:
    spec = XingqiSpec.for_case("baseline")
    if readout_offset != spec.readout_offset:
        spec = XingqiSpec(readout_offset=readout_offset, name="xingqi_reference")
    output_query = xingqi_output_query(spec, quadrature, start_slot=0)
    query_names = [target.name for target in output_query.targets]
    target_index = {
        (target.terms[0].instance, target.terms[0].offset): idx
        for idx, target in enumerate(output_query.targets)
    }
    actual_index = {name: idx for idx, name in enumerate(output_target_names)}
    column_for_term: dict[tuple[str, int], int] = {}
    for key, query_idx in target_index.items():
        name = query_names[query_idx]
        if name not in actual_index:
            raise ValueError(
                f"output target {name!r} missing from result target names"
            )
        column_for_term[key] = actual_index[name]
    terms = xingqi_nullifier_terms(quadrature, readout_offset=readout_offset)
    names = list(terms)
    weights = np.zeros((len(names), len(output_target_names)), dtype=float)
    for row, name in enumerate(names):
        for instance, offset, weight in terms[name]:
            column = column_for_term[(instance, int(offset))]
            weights[row, column] += float(weight)
    return names, weights


def _physics_xingqi(
    case: Case, case_result: Mapping[str, Any], reference: Mapping[str, Any]
) -> dict[str, Any] | None:
    if case.query_kind is None or case.network != "xingqi":
        return None
    expected = reference["baseline_expected"]
    tol_db = float(reference["tolerance_db"])
    tol_var = float(reference["tolerance_var"])
    start_slot = 128 if case.window_start is None else case.window_start
    summary = _select_valid_summary(case_result, start_slot)
    if summary is None:
        return {
            "case": case.name,
            "reference": P0_FIXTURE_REL,
            "reference_case": "baseline",
            "query": case.query_kind,
            "quadrature": case.quadrature,
            "passed": False,
            "reason": "no_valid_window_result",
            "tolerance_db": tol_db,
            "tolerance_var": tol_var,
        }
    target_names = list(summary["target_names"])
    covariance = np.asarray(summary["covariance"], dtype=float)
    mean = np.asarray(summary["mean"], dtype=float)
    if case.query_kind == "nullifier":
        if case.quadrature == "x":
            expected_index = {"delta_x_1": 1, "delta_x_2": 3}
        else:
            expected_index = {"delta_p_1": 0, "delta_p_2": 2}
        measured_db: dict[str, float] = {}
        max_db_diff = 0.0
        for idx, target_name in enumerate(target_names):
            variance = float(covariance[idx, idx])
            value = xingqi_nullifier_db(variance)
            measured_db[target_name] = value
            expected_index_value = expected_index.get(target_name)
            if expected_index_value is None:
                return {
                    "case": case.name,
                    "reference": P0_FIXTURE_REL,
                    "reference_case": "baseline",
                    "query": case.query_kind,
                    "quadrature": case.quadrature,
                    "passed": False,
                    "reason": f"unexpected_target_{target_name}",
                    "tolerance_db": tol_db,
                    "tolerance_var": tol_var,
                }
            max_db_diff = max(
                max_db_diff,
                abs(value - float(expected["nullifier_db"][expected_index_value])),
            )
        max_mean_diff = float(np.max(np.abs(mean))) if mean.size else 0.0
        passed = bool(
            len(target_names) == 2
            and max_db_diff <= tol_db
            and max_mean_diff <= 1e-12
        )
        return {
            "case": case.name,
            "reference": P0_FIXTURE_REL,
            "reference_case": "baseline",
            "query": case.query_kind,
            "quadrature": case.quadrature,
            "window_start_slot": int(summary["start_slot"]),
            "measured_db": measured_db,
            "measured_variances": {
                name: float(covariance[idx, idx])
                for idx, name in enumerate(target_names)
            },
            "max_abs_db_diff": max_db_diff,
            "max_abs_mean_diff": max_mean_diff,
            "tolerance_db": tol_db,
            "tolerance_mean": 1e-12,
            "passed": passed,
            "reference_sources": [P0_FIXTURE_REL, P2_REPORT_REL],
        }
    if case.query_kind == "outputs":
        if case.quadrature != "x" or int(summary["start_slot"]) != 128:
            return {
                "case": case.name,
                "reference": P0_FIXTURE_REL,
                "reference_case": "baseline",
                "query": case.query_kind,
                "quadrature": case.quadrature,
                "passed": False,
                "reason": "unsupported_outputs_reference",
                "tolerance_db": tol_db,
                "tolerance_var": tol_var,
            }
        order = (
            "A_0",
            "B_0",
            "C_0",
            "D_0",
            "A_1",
            "B_1",
            "C_128",
            "D_128",
        )
        port_var = expected["port_var_x"]
        max_port_diff = max(
            abs(float(covariance[0, 0]) - float(port_var["A_0"])),
            abs(float(covariance[1, 1]) - float(port_var["B_0"])),
        )
        names, weights = _nullifier_projection_weights(
            "x", 128, target_names
        )
        projected = weights @ covariance @ weights.T
        projected_mean = weights @ mean
        expected_x_indices = {"delta_x_1": 1, "delta_x_2": 3}
        max_projection_db_diff = 0.0
        projected_vars: dict[str, float] = {}
        for idx, name in enumerate(names):
            variance = float(projected[idx, idx])
            projected_vars[name] = variance
            max_projection_db_diff = max(
                max_projection_db_diff,
                abs(
                    xingqi_nullifier_db(variance)
                    - float(expected["nullifier_db"][expected_x_indices[name]])
                ),
            )
        max_mean_diff = float(np.max(np.abs(mean))) if mean.size else 0.0
        max_projected_mean = (
            float(np.max(np.abs(projected_mean))) if projected_mean.size else 0.0
        )
        names_ok = target_names == list(order)
        passed = bool(
            names_ok
            and max_port_diff <= tol_var
            and max_projection_db_diff <= tol_db
            and max_mean_diff <= 1e-12
            and max_projected_mean <= 1e-12
        )
        return {
            "case": case.name,
            "reference": P0_FIXTURE_REL,
            "reference_case": "baseline",
            "query": case.query_kind,
            "quadrature": case.quadrature,
            "window_start_slot": int(summary["start_slot"]),
            "target_names_ok": names_ok,
            "max_abs_port_var_diff": max_port_diff,
            "projected_variances": projected_vars,
            "max_abs_projection_db_diff": max_projection_db_diff,
            "max_abs_mean_diff": max_mean_diff,
            "max_abs_projected_mean_diff": max_projected_mean,
            "tolerance_db": tol_db,
            "tolerance_var": tol_var,
            "passed": passed,
            "reference_sources": [P0_FIXTURE_REL, P2_REPORT_REL],
        }
    return None


def _compare_summary_windows(
    result_a: Mapping[str, Any],
    result_b: Mapping[str, Any],
    *,
    start_slot: int,
) -> dict[str, Any]:
    summary_a = _select_valid_summary(result_a, start_slot)
    summary_b = _select_valid_summary(result_b, start_slot)
    if summary_a is None or summary_b is None:
        return {
            "compared_start_slot": start_slot,
            "passed": False,
            "reason": "missing_valid_window",
            "max_abs_covariance_diff": None,
            "max_abs_mean_diff": None,
        }
    cov_a = np.asarray(summary_a["covariance"], dtype=float)
    cov_b = np.asarray(summary_b["covariance"], dtype=float)
    mean_a = np.asarray(summary_a["mean"], dtype=float)
    mean_b = np.asarray(summary_b["mean"], dtype=float)
    cov_diff = float(np.max(np.abs(cov_a - cov_b))) if cov_a.size else 0.0
    mean_diff = float(np.max(np.abs(mean_a - mean_b))) if mean_a.size else 0.0
    return {
        "compared_start_slot": start_slot,
        "target_names_equal": summary_a["target_names"] == summary_b["target_names"],
        "max_abs_covariance_diff": cov_diff,
        "max_abs_mean_diff": mean_diff,
        "tolerance_covariance": 1e-10,
        "tolerance_mean": 1e-10,
        "passed": bool(
            summary_a["target_names"] == summary_b["target_names"]
            and cov_diff <= 1e-10
            and mean_diff <= 1e-10
        ),
    }


def _projection_cross_check(
    compact_result: Mapping[str, Any],
    outputs_result: Mapping[str, Any],
    *,
    start_slot: int,
) -> dict[str, Any]:
    compact_summary = _select_valid_summary(compact_result, start_slot)
    outputs_summary = _select_valid_summary(outputs_result, start_slot)
    if compact_summary is None or outputs_summary is None:
        return {"passed": False, "reason": "missing_valid_window"}
    target_names = list(outputs_summary["target_names"])
    names, weights = _nullifier_projection_weights("x", 128, target_names)
    if names != list(compact_summary["target_names"]):
        return {
            "passed": False,
            "reason": "target_order_mismatch",
            "projected_names": names,
            "compact_names": compact_summary["target_names"],
        }
    compact_cov = np.asarray(compact_summary["covariance"], dtype=float)
    compact_mean = np.asarray(compact_summary["mean"], dtype=float)
    output_cov = np.asarray(outputs_summary["covariance"], dtype=float)
    output_mean = np.asarray(outputs_summary["mean"], dtype=float)
    projected_cov = weights @ output_cov @ weights.T
    projected_mean = weights @ output_mean
    cov_diff = float(np.max(np.abs(projected_cov - compact_cov)))
    mean_diff = float(np.max(np.abs(projected_mean - compact_mean)))
    return {
        "compared_start_slot": start_slot,
        "projection_weights_shape": list(weights.shape),
        "max_abs_covariance_diff": cov_diff,
        "max_abs_mean_diff": mean_diff,
        "tolerance_covariance": 1e-10,
        "tolerance_mean": 1e-10,
        "passed": bool(cov_diff <= 1e-10 and mean_diff <= 1e-10),
    }


def _final_state_equivalence(
    state_a: Any, state_b: Any
) -> dict[str, Any]:
    comparison = _compare_final_states(state_a, state_b)
    max_cov = comparison["max_abs_final_covariance_diff"]
    max_mean = comparison["max_abs_final_mean_diff"]
    passed = bool(
        comparison["same_live_modes"]
        and max_cov is not None
        and max_mean is not None
        and max_cov <= 1e-10
        and max_mean <= 1e-10
    )
    return {
        **comparison,
        "tolerance_covariance": 1e-10,
        "tolerance_mean": 1e-10,
        "passed": passed,
    }


def _group_cases_by_timing(cases: Sequence[Case]) -> dict[str, list[Case]]:
    groups: dict[str, list[Case]] = {}
    for case in cases:
        groups.setdefault(case.group, []).append(case)
    return groups


def _relative_spread(samples: Sequence[float]) -> float:
    if len(samples) < 2:
        return 0.0
    median = float(statistics.median(samples))
    if median <= 0.0:
        return float("inf")
    return (max(samples) - min(samples)) / median


def _run_timing_suite(
    cases: Sequence[Case],
    *,
    repeats: int,
    adaptive_max_extra: int = 0,
    adaptive_threshold: float = 0.30,
) -> dict[str, dict[str, Any]]:
    """Warm up each case once, then alternate formal order per repeat."""

    if not _is_positive_int(repeats):
        raise ValueError(f"repeats must be a positive integer, got {repeats!r}")
    if isinstance(adaptive_max_extra, bool) or adaptive_max_extra < 0:
        raise ValueError("adaptive_max_extra must be a non-negative integer")
    groups = _group_cases_by_timing(cases)
    prepared: dict[str, _PreparedCase] = {}
    warmups: dict[str, list[dict[str, Any]]] = {case.name: [] for case in cases}
    formal: dict[str, list[dict[str, Any]]] = {case.name: [] for case in cases}
    extra_counts: dict[str, int] = {case.name: 0 for case in cases}

    for group_cases in groups.values():
        for case in group_cases:
            prepared[case.name] = _prepare_case(case)
            # Each case gets one excluded warmup run before any formal sample.
            warmups[case.name].append(
                _execute_case_once(prepared[case.name], keep_state=False)
            )
        for repeat_index in range(repeats):
            order = (
                list(group_cases)
                if repeat_index % 2 == 0
                else list(reversed(group_cases))
            )
            for case in order:
                formal[case.name].append(
                    _execute_case_once(
                        prepared[case.name],
                        keep_state=not formal[case.name],
                    )
                )

    for extra_index in range(adaptive_max_extra):
        unstable = [
            case
            for case in cases
            if extra_counts[case.name] < adaptive_max_extra
            and _relative_spread(
                [float(run["timing"]["run_elapsed_s"]) for run in formal[case.name]]
            )
            > adaptive_threshold
        ]
        if not unstable:
            break
        order = (
            unstable if (repeats + extra_index) % 2 == 0 else list(reversed(unstable))
        )
        for case in order:
            formal[case.name].append(
                _execute_case_once(prepared[case.name], keep_state=False)
            )
            extra_counts[case.name] += 1

    results: dict[str, dict[str, Any]] = {}
    for case in cases:
        repeats_actual = len(formal[case.name])
        results[case.name] = _assemble_case_result(
            case,
            prepared[case.name],
            formal[case.name],
            warmups[case.name],
            repeats_requested=repeats,
            repeats_actual=repeats_actual,
            adaptive_extra_repeats=extra_counts[case.name],
        )
    return results


def _physics_cross_checks(
    results: Mapping[str, dict[str, Any]],
    reference: Mapping[str, Any],
) -> dict[str, Any]:
    for case_result in results.values():
        case_data = case_result.get("case")
        if not isinstance(case_data, Mapping):
            continue
        case = Case(**{**case_data, "observe": tuple(case_data["observe"])})
        if case_result.get("status") == "measured":
            case_result["physics_check"] = _physics_xingqi(case, case_result, reference)

    checks: dict[str, Any] = {}

    def final_state_pair(name_a: str, name_b: str, label: str) -> None:
        a = results.get(name_a)
        b = results.get(name_b)
        if a is None and b is None:
            return
        if not a or not b or "_final_state" not in a or "_final_state" not in b:
            checks[label] = {
                "case_a": name_a,
                "case_b": name_b,
                "passed": False,
                "reason": "missing_final_state",
            }
            return
        state_a = a["_final_state"].tdm
        state_b = b["_final_state"].tdm
        checks[label] = {
            "case_a": name_a,
            "case_b": name_b,
            **_final_state_equivalence(state_a, state_b),
        }

    def window_pair(
        name_a: str, name_b: str, start_slot: int, label: str
    ) -> None:
        a = results.get(name_a)
        b = results.get(name_b)
        if a is None and b is None:
            return
        if not a or not b:
            checks[label] = {
                "case_a": name_a,
                "case_b": name_b,
                "passed": False,
                "reason": "missing_case",
            }
            return
        checks[label] = {
            "case_a": name_a,
            "case_b": name_b,
            **_compare_summary_windows(a, b, start_slot=start_slot),
        }

    final_state_pair(
        "xq4_dense_strict_full",
        "xq4_local_strict_full",
        "dense_local_xq4_final_state",
    )
    final_state_pair(
        "xq257_local_slot_bounded_nullifier_x",
        "xq257_dense_slot_bounded_nullifier_x",
        "dense_local_xq257_final_state",
    )
    window_pair(
        "xq257_local_slot_bounded_nullifier_x",
        "xq257_dense_slot_bounded_nullifier_x",
        128,
        "dense_local_xq257_window_128",
    )
    base_257 = results.get("xq257_local_slot_bounded_nullifier_x")
    outputs_257 = results.get("xq257_local_slot_bounded_outputs_x")
    if base_257 is not None and outputs_257 is not None:
        checks["outputs_projection_xq257"] = {
            "compact_case": "xq257_local_slot_bounded_nullifier_x",
            "outputs_case": "xq257_local_slot_bounded_outputs_x",
            **_projection_cross_check(base_257, outputs_257, start_slot=128),
        }
    elif base_257 is not None or outputs_257 is not None:
        checks["outputs_projection_xq257"] = {
            "passed": False,
            "reason": "missing_case",
        }
    window_pair(
        "xq257_local_slot_bounded_nullifier_x",
        "xq514_local_slot_bounded_fixed_nullifier_x",
        128,
        "fixed514_matches_257_window_128",
    )
    window_pair(
        "xq257_local_slot_bounded_nullifier_x",
        "xq1028_local_slot_bounded_fixed_nullifier_x",
        128,
        "fixed1028_matches_257_window_128",
    )
    window_pair(
        "xq514_local_slot_bounded_fixed_nullifier_x",
        "xq514_local_slot_bounded_sliding_nullifier_x",
        128,
        "sliding514_matches_fixed_window_128",
    )

    sliding = results.get("xq514_local_slot_bounded_sliding_nullifier_x")
    if sliding is not None:
        stats = sliding.get("window_stats", {})
        checks["sliding_pending_peak_514"] = {
            "case": "xq514_local_slot_bounded_sliding_nullifier_x",
            "pending_in_slot_peak": stats.get("pending_in_slot_peak"),
            "pending_slot_end_peak": stats.get("pending_slot_end_peak"),
            "window_span_slots": stats.get("window_span_slots"),
            "expected_in_slot_peak": 129,
            "expected_slot_end_peak": 128,
            "passed": bool(
                stats.get("pending_in_slot_peak") == 129
                and stats.get("pending_slot_end_peak") == 128
            ),
        }
    fixed514 = results.get("xq514_local_slot_bounded_fixed_nullifier_x")
    if fixed514 is not None:
        counts = fixed514.get("segments", {}).get("segment_slot_counts", {})
        checks["fixed514_segments"] = {
            "case": "xq514_local_slot_bounded_fixed_nullifier_x",
            "segment_slot_counts": counts,
            "expected_tail_no_pending": 257,
            "passed": counts.get("tail_no_pending") == 257,
        }
    fixed1028 = results.get("xq1028_local_slot_bounded_fixed_nullifier_x")
    if fixed1028 is not None:
        counts = fixed1028.get("segments", {}).get("segment_slot_counts", {})
        checks["fixed1028_segments"] = {
            "case": "xq1028_local_slot_bounded_fixed_nullifier_x",
            "segment_slot_counts": counts,
            "expected_tail_no_pending": 771,
            "passed": counts.get("tail_no_pending") == 771,
        }

    base_archive = results.get("xq257_local_slot_bounded_nullifier_x")
    archive_case = results.get("xq257_local_slot_bounded_nullifier_archive")
    if base_archive is not None and archive_case is not None:
        base_memory = base_archive.get("memory", {})
        archive_memory = archive_case.get("memory", {})
        archive_info = archive_memory.get("archive", {})
        checks["archive_not_live_state"] = {
            "base_case": "xq257_local_slot_bounded_nullifier_x",
            "archive_case": "xq257_local_slot_bounded_nullifier_archive",
            "archive_enabled": archive_info.get("enabled"),
            "archived_chunk_count": archive_info.get("archived_chunk_count"),
            "expected_chunks": 257,
            "archived_moment_array_bytes": archive_info.get(
                "archived_moment_array_bytes"
            ),
            "runtime_arrays_equal": (
                base_memory.get("runtime_arrays_bytes")
                == archive_memory.get("runtime_arrays_bytes")
            ),
            "live_state_equal": (
                base_memory.get("live_state")
                == archive_memory.get("live_state")
            ),
            "archive_container_lengths": archive_memory.get(
                "container_lengths_end"
            ),
            "passed": bool(
                archive_info.get("enabled") is True
                and archive_info.get("archived_chunk_count") == 257
                and int(archive_info.get("archived_moment_array_bytes", 0)) > 0
                and base_memory.get("runtime_arrays_bytes")
                == archive_memory.get("runtime_arrays_bytes")
                and base_memory.get("live_state") == archive_memory.get("live_state")
            ),
        }
    max_db = 0.0
    max_port = 0.0
    max_proj = 0.0
    max_mean = 0.0
    for case_result in results.values():
        pc = case_result.get("physics_check")
        if not isinstance(pc, Mapping):
            continue
        if pc.get("max_abs_db_diff") is not None:
            max_db = max(max_db, float(pc["max_abs_db_diff"]))
        if pc.get("max_abs_projection_db_diff") is not None:
            max_db = max(max_db, float(pc["max_abs_projection_db_diff"]))
        if pc.get("max_abs_port_var_diff") is not None:
            max_port = max(max_port, float(pc["max_abs_port_var_diff"]))
        if pc.get("max_abs_projection_db_diff") is not None:
            max_proj = max(max_proj, float(pc["max_abs_projection_db_diff"]))
        if pc.get("max_abs_mean_diff") is not None:
            max_mean = max(max_mean, float(pc["max_abs_mean_diff"]))
    return {
        "p0_reference": {
            "path": P0_FIXTURE_REL,
            "tolerance_db": float(reference["tolerance_db"]),
            "tolerance_var": float(reference["tolerance_var"]),
        },
        "xingqi_cases": {
            name: case_result["physics_check"]
            for name, case_result in results.items()
            if case_result.get("physics_check") is not None
        },
        "cross_checks": checks,
        "max_differences": {
            "max_abs_nullifier_or_projection_db_diff": max_db,
            "max_abs_port_variance_diff": max_port,
            "max_abs_projection_db_diff": max_proj,
            "max_abs_mean_diff": max_mean,
        },
        "all_xingqi_passed": all(
            bool(pc.get("passed"))
            for pc in (
                case_result.get("physics_check")
                for case_result in results.values()
            )
            if pc is not None
        ),
        "all_cross_checks_passed": all(
            bool(check.get("passed")) for check in checks.values()
        ),
    }


def _compact_trace_summary(trace: Any) -> dict[str, Any]:
    if trace.slots:
        max_peak = max(slot.peak_modes for slot in trace.slots)
        max_grouped = max(
            slot.peak_groups.grouped_covariance_bytes for slot in trace.slots
        )
        max_single = max(
            slot.peak_groups.single_covariance_bytes for slot in trace.slots
        )
        max_savings = max(
            slot.peak_groups.single_covariance_bytes
            - slot.peak_groups.grouped_covariance_bytes
            for slot in trace.slots
        )
    else:
        max_peak = 0
        max_grouped = 0
        max_single = 0
        max_savings = 0
    return {
        "plan_version": trace.version,
        "slots_traced": len(trace.slots),
        "max_peak_modes": max_peak,
        "max_grouped_covariance_bytes": max_grouped,
        "max_single_covariance_bytes": max_single,
        "max_grouping_savings_bytes": max_savings,
        "merge_count": trace.merge_count,
        "same_group_merge_count": trace.same_group_merge_count,
        "distinct_group_merge_count": trace.distinct_merge_count,
        "merge_frequency": [
            {"sizes": [int(a), int(b)], "count": int(count)}
            for (a, b), count in trace.merge_frequency.items()
        ],
        "distinct_merge_frequency": [
            {"sizes": [int(a), int(b)], "count": int(count)}
            for (a, b), count in trace.distinct_merge_frequency.items()
        ],
    }


def _group_probe_section(profile: str) -> dict[str, Any]:
    two_path = compile_network(_two_path_loop(3))
    six_path = compile_network(_six_path_network())
    xingqi_spec = XingqiSpec.for_case("baseline")
    xingqi_plan = compile_network(build_xingqi_network(xingqi_spec, quadrature="x"))

    traces: dict[str, Any] = {
        "two_path": trace_groups(two_path, 8),
        "six_path": trace_groups(six_path, 8),
    }
    if profile == "full":
        traces["xingqi_baseline"] = trace_groups(xingqi_plan, 1028)
    else:
        traces["xingqi_baseline"] = trace_groups(xingqi_plan, 132)

    expected_table: dict[str, dict[int, dict[str, Any]]] = {
        "two_path": {
            7: {
                "peak_modes": 4,
                "peak_group_sizes": [2, 1, 1],
                "grouped_covariance_bytes": 192,
                "single_covariance_bytes": 512,
            }
        },
        "six_path": {
            7: {
                "peak_modes": 22,
                "peak_group_sizes": [4, 2, 2, 2] + [1] * 12,
                "grouped_covariance_bytes": 1280,
                "single_covariance_bytes": 15488,
            }
        },
        "xingqi_baseline": {
            0: {
                "peak_modes": 133,
                "peak_group_sizes": [6] + [1] * 127,
                "grouped_covariance_bytes": 5216,
                "single_covariance_bytes": 566048,
            },
            127: {
                "peak_modes": 133,
                "peak_group_sizes": [133],
                "grouped_covariance_bytes": 566048,
                "single_covariance_bytes": 566048,
            },
            128: {
                "peak_modes": 133,
                "peak_group_sizes": [133],
                "grouped_covariance_bytes": 566048,
                "single_covariance_bytes": 566048,
            },
            256: {
                "peak_modes": 133,
                "peak_group_sizes": [133],
                "grouped_covariance_bytes": 566048,
                "single_covariance_bytes": 566048,
            },
            513: {
                "peak_modes": 133,
                "peak_group_sizes": [133],
                "grouped_covariance_bytes": 566048,
                "single_covariance_bytes": 566048,
            },
            1027: {
                "peak_modes": 133,
                "peak_group_sizes": [133],
                "grouped_covariance_bytes": 566048,
                "single_covariance_bytes": 566048,
            },
        },
    }

    compact: dict[str, Any] = {}
    selected_rows: dict[str, Any] = {}
    checks: list[dict[str, Any]] = []
    for trace_name, trace in traces.items():
        compact[trace_name] = _compact_trace_summary(trace)
        selected_indices = sorted(expected_table[trace_name])
        rows: list[dict[str, Any]] = []
        for slot_index in selected_indices:
            if slot_index >= len(trace.slots):
                continue
            slot_summary = trace.slot(slot_index).summary()
            expected = expected_table[trace_name][slot_index]
            actual = {
                "peak_modes": int(slot_summary["peak_modes"]),
                "peak_group_sizes": list(slot_summary["peak_groups"]["sizes"]),
                "grouped_covariance_bytes": int(
                    slot_summary["peak_groups"]["grouped_covariance_bytes"]
                ),
                "single_covariance_bytes": int(
                    slot_summary["peak_groups"]["single_covariance_bytes"]
                ),
            }
            matches = all(actual[key] == value for key, value in expected.items())
            checks.append(
                {
                    "trace": trace_name,
                    "slot": slot_index,
                    "expected": expected,
                    "actual": actual,
                    "matches_plan_table": matches,
                }
            )
            rows.append(
                {
                    "slot": slot_index,
                    "expected": expected,
                    "matches_plan_table": matches,
                    "peak": slot_summary["peak_groups"],
                    "end": slot_summary["end_groups"],
                    "peak_modes": slot_summary["peak_modes"],
                    "end_modes": slot_summary["end_modes"],
                    "merge_count": slot_summary["merge_count"],
                }
            )
        selected_rows[trace_name] = rows

    distinct_merge_frequency: Counter[tuple[int, int]] = Counter()
    for trace in traces.values():
        for pair, count in trace.distinct_merge_frequency.items():
            distinct_merge_frequency[pair] += int(count)
    observed_pairs = [
        list(pair) for pair, _ in distinct_merge_frequency.most_common(5)
    ]
    synthetic_large = [127, 6]
    merge_pairs = list(observed_pairs)
    if synthetic_large not in merge_pairs:
        merge_pairs.append(synthetic_large)
    merge_repeats = 5 if profile == "full" else 3
    merge_result = measure_merge(merge_pairs, merge_repeats)

    scan_inputs = {
        "six_path_slot7": [4, 2, 2, 2] + [1] * 12,
        "xingqi_slot0": [6] + [1] * 127,
        "small_mixed": [2, 1, 1],
    }
    scan_repeats = 3 if profile == "full" else 2
    scan_results = {
        name: measure_scan(sizes, scan_repeats)
        for name, sizes in scan_inputs.items()
    }

    merge_entry_by_pair: dict[tuple[int, int], dict[str, Any]] = {
        (min(int(entry["pair"][0]), int(entry["pair"][1])),
         max(int(entry["pair"][0]), int(entry["pair"][1]))): entry
        for entry in merge_result["entries"]
    }
    copy_cost_estimates: dict[str, Any] = {}
    for trace_name, trace in traces.items():
        distinct_records = [
            record for record in trace.merge_records if not record.same_group
        ]
        per_slot_cost: dict[int, float] = defaultdict(float)
        measured_events = 0
        unmeasured_events = 0
        worst_peak_extra: int | None = None
        for record in distinct_records:
            pair = (
                min(record.left_size, record.right_size),
                max(record.left_size, record.right_size),
            )
            entry = merge_entry_by_pair.get(pair)
            if entry is None:
                unmeasured_events += 1
                continue
            measured_events += 1
            per_slot_cost[record.slot] += float(entry["timing"]["median_s"])
            peak_extra = int(entry["peak_extra_bytes"])
            worst_peak_extra = (
                peak_extra
                if worst_peak_extra is None
                else max(worst_peak_extra, peak_extra)
            )
        positive_slot_costs = [value for value in per_slot_cost.values() if value > 0.0]
        copy_cost_estimates[trace_name] = {
            "distinct_merge_count": trace.distinct_merge_count,
            "same_group_merge_count": trace.same_group_merge_count,
            "measured_distinct_merge_count": measured_events,
            "unmeasured_distinct_merge_count": unmeasured_events,
            "measured_pair_coverage": (
                measured_events / len(distinct_records)
                if distinct_records
                else 1.0
            ),
            "active_merge_slots": len(positive_slot_costs),
            "estimated_total_merge_copy_cost_s": sum(per_slot_cost.values()),
            "estimated_merge_copy_cost_per_active_slot_s": summarize(
                positive_slot_costs
            ),
            "worst_measured_peak_extra_bytes": worst_peak_extra,
            "uncertainties": [
                "仅累计已测组对的 xxpp 复制中位耗时；未测组对未估算",
                "不含 Python 调度、分配器缓存、校验、BLAS 工作区和完整分组执行器开销",
                "同组合并（same_group）不计复制成本，只记录结构事实",
                "不能把微基准复制成本当作整机耗时差或加速比",
            ],
        }

    steady_sizes = selected_rows["xingqi_baseline"][-1]["peak"]["sizes"]
    steady_single = 32 * sum(steady_sizes) ** 2
    steady_grouped = 32 * sum(size * size for size in steady_sizes)

    def selected_savings(trace_name: str, slot_index: int) -> int | None:
        for row in selected_rows[trace_name]:
            if row["slot"] == slot_index:
                peak = row["peak"]
                return int(peak["single_covariance_bytes"]) - int(
                    peak["grouped_covariance_bytes"]
                )
        return None

    per_topology_judgement = {
        "two_path": {
            "slot": 7,
            "potential_savings_bytes": selected_savings("two_path", 7),
            "max_single_covariance_bytes": compact["two_path"][
                "max_single_covariance_bytes"
            ],
            "max_grouped_covariance_bytes": compact["two_path"][
                "max_grouped_covariance_bytes"
            ],
            "copy_cost_estimate": copy_cost_estimates["two_path"],
            "judgement": (
                "两路模式数很小，潜在节约只有数百字节，复制与映射开销占比不具优势；"
                "维持单组稠密存储"
            ),
        },
        "six_path": {
            "slot": 7,
            "potential_savings_bytes": selected_savings("six_path", 7),
            "max_single_covariance_bytes": compact["six_path"][
                "max_single_covariance_bytes"
            ],
            "max_grouped_covariance_bytes": compact["six_path"][
                "max_grouped_covariance_bytes"
            ],
            "copy_cost_estimate": copy_cost_estimates["six_path"],
            "judgement": (
                "六路冷启动存在多组，潜在节约较大但绝对矩阵仍小；"
                "仅值得后续在更大网络验证，当前不据此宣布整机加速"
            ),
        },
        "xingqi_baseline": {
            "cold_slot": 0,
            "steady_slot": 1027,
            "cold_slot_savings_bytes": selected_savings("xingqi_baseline", 0),
            "steady_slot_savings_bytes": selected_savings(
                "xingqi_baseline", 1027
            ),
            "max_single_covariance_bytes": compact["xingqi_baseline"][
                "max_single_covariance_bytes"
            ],
            "max_grouped_covariance_bytes": compact["xingqi_baseline"][
                "max_grouped_covariance_bytes"
            ],
            "copy_cost_estimate": copy_cost_estimates["xingqi_baseline"],
            "judgement": (
                "星启四源稳态为单个 133 模大组，分组后协方差仍为 566048 B，"
                "无存储收益且需付出组间交叉检查与合并复制；建议维持单组稠密存储"
            ),
        },
    }
    return {
        "status": "measured",
        "trace_profiles": {
            name: {
                "slots": len(trace.slots),
                "max_peak_modes": compact[name]["max_peak_modes"],
                "merge_count": compact[name]["merge_count"],
                "same_group_merge_count": compact[name][
                    "same_group_merge_count"
                ],
                "distinct_group_merge_count": compact[name][
                    "distinct_group_merge_count"
                ],
            }
            for name, trace in traces.items()
        },
        "structure_summary": compact,
        "plan_table_rows": selected_rows,
        "plan_table_checks": {
            "all_matched": all(check["matches_plan_table"] for check in checks),
            "rows": checks,
        },
        "merge_microbenchmark": {
            "note": (
                "只测结构化 xxpp 合并、索引重排、替换映射和临时复制成本；"
                "不宣布整机加速；observed_merge_pairs 只取不同组之间的合并，"
                "same_group 合并不需要复制"
            ),
            "observed_merge_pairs": observed_pairs,
            "synthetic_large_pair": synthetic_large,
            **merge_result,
        },
        "copy_cost_estimates": copy_cost_estimates,
        "per_topology_judgement": per_topology_judgement,
        "scan_microbenchmark": {
            "note": (
                "x 全在前 p 全在后；完整扫描所有组间 x/p 交叉块，"
                "非零判定严格用 != 0.0，微小非零也视为相关"
            ),
            "results": scan_results,
        },
        "structure_conclusion": {
            "xingqi_steady_group_sizes": steady_sizes,
            "xingqi_steady_single_covariance_bytes": steady_single,
            "xingqi_steady_grouped_covariance_bytes": steady_grouped,
            "xingqi_steady_grouping_gain_bytes": steady_single - steady_grouped,
            "xingqi_steady_has_cross_block_scan_need": len(steady_sizes) > 1,
            "note": (
                "星启稳态为单个 133 模大组，分组后协方差仍是 566048 B，"
                "没有存储或检查收益；分组仅用于结构评估，未改生产执行器"
            ),
        },
    }


def _categorize_profile_symbol(module: str, name: str, filename: str) -> str:
    text = f"{module} {name} {filename}".lower()
    if "validate" in text or "_validation" in text:
        return "validation"
    if "apply_optical_gate" in text or "optical_gate" in text or "gate" in text:
        return "gates"
    if "moment" in text:
        return "moments"
    if "measure" in text or "sampling" in text or "homodyne" in text:
        return "measurement"
    if "copy" in text or "deepcopy" in text or "concatenate" in text:
        return "copy"
    if "remove" in text or "delete" in text or "discard" in text or "drop" in text:
        return "remove"
    if "delay" in text or "queue" in text or "inflight" in text or "in_flight" in text:
        return "queues"
    return "other"


def _profile_slot_call(
    case: Case,
    *,
    target_slot: int,
    label: str,
) -> dict[str, Any]:
    prepared = _prepare_case(case)
    if prepared.query is not None:
        state = initialize_moments(prepared.plan, prepared.config, (prepared.query,))
    else:
        state = initialize(prepared.plan, prepared.config)
    for _ in range(target_slot):
        state = step_slot(prepared.plan, state).state
    profiler = cProfile.Profile()
    began = time.perf_counter_ns()
    profiler.enable()
    step_slot(prepared.plan, state)
    profiler.disable()
    wall_s = _positive_elapsed_s(began)
    stats = pstats.Stats(profiler)
    entries: list[dict[str, Any]] = []
    categories: dict[str, float] = {}
    total_tt = 0.0
    raw_stats = getattr(stats, "stats", {})
    for (filename, line, func_name), (cc, nc, tt, ct, _callers) in raw_stats.items():
        if isinstance(func_name, str):
            qualname = func_name
            module_name = ""
        else:
            qualname = getattr(func_name, "__qualname__", str(func_name))
            module_name = getattr(func_name, "__module__", "") or ""
        clean_filename = _sanitize_text(str(filename)).replace("\\", "/")
        category = _categorize_profile_symbol(module_name, qualname, clean_filename)
        categories[category] = categories.get(category, 0.0) + float(tt)
        total_tt += float(tt)
        entries.append(
            {
                "function": qualname,
                "module": module_name,
                "file": clean_filename,
                "line": int(line),
                "primitive_calls": int(cc),
                "total_calls": int(nc),
                "tottime_s": float(tt),
                "cumtime_s": float(ct),
                "category": category,
            }
        )
    entries.sort(key=lambda entry: (-entry["tottime_s"], entry["function"]))
    return {
        "label": label,
        "case": case.name,
        "slot_index": target_slot,
        "wall_s": wall_s,
        "total_profiled_own_time_s": total_tt,
        "categories_own_time_s": {
            key: float(value) for key, value in sorted(categories.items())
        },
        "top_by_tottime": entries[:20],
        "note": (
            "按函数自身耗时 tottime_s 排序与归类，未把 cumtime_s 跨函数相加"
        ),
    }


def _profiling_section(profile: str) -> dict[str, Any]:
    if profile != "full":
        return {
            "status": "not_run",
            "reason": "smoke profile does not run cProfile sampling",
            "profiles": [],
        }
    cases = {case.name: case for case in build_cases("full")}
    base_case = cases["xq257_local_slot_bounded_nullifier_x"]
    profiles = [
        _profile_slot_call(base_case, target_slot=0, label="cold_slot_0"),
        _profile_slot_call(base_case, target_slot=128, label="steady_slot_128"),
    ]
    return {
        "status": "measured",
        "method": "cProfile per representative slot call after unprofiled warmup",
        "profiles": profiles,
    }


def _isolated_case_main(case_name: str, profile: str) -> None:
    cases = {case.name: case for case in build_cases(profile)}
    if case_name not in cases:
        raise SystemExit(f"unknown isolated case {case_name!r} for profile {profile!r}")
    baseline_peak = _peak_working_set_bytes()
    prepared = _prepare_case(cases[case_name])
    result = _execute_case_once(prepared, keep_state=False)
    peak = _peak_working_set_bytes()
    memory = result.get("memory", {})
    payload = {
        "case": case_name,
        "profile": profile,
        "status": "measured",
        "baseline_process_memory": baseline_peak,
        "peak_process_memory": peak,
        "peak_working_set_bytes": peak["peak_working_set_bytes"],
        "baseline_working_set_bytes": baseline_peak["working_set_bytes"],
        "peak_pagefile_bytes": peak["peak_pagefile_bytes"],
        "run_elapsed_s": result["timing"]["run_elapsed_s"],
        "slot_timing": result["timing"]["slot"],
        "runtime_arrays_bytes": memory.get("runtime_arrays_bytes"),
        "live_state": memory.get("live_state"),
        "archive": memory.get("archive"),
        "container_lengths_end": memory.get("container_lengths_end"),
        "tool": "Windows psapi GetProcessMemoryInfo (isolated child process)",
    }
    print(json.dumps(payload, ensure_ascii=True, default=_json_default))


def _execute_case_isolated(case: Case, profile: str) -> dict[str, Any]:
    began = time.perf_counter_ns()
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "benchmarks.benchmark_tdm_p3",
                "--isolated-case",
                case.name,
                "--isolated-profile",
                profile,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_child_utf8_env(),
            cwd=REPO_ROOT,
            check=False,
            timeout=600,
        )
    except Exception as exc:
        return {
            "case": case.name,
            "profile": profile,
            "status": "failed",
            "reason": "child_process_failed",
            "error": _sanitize_text(str(exc)),
        }
    wall_s = _positive_elapsed_s(began)
    if proc.returncode != 0:
        return {
            "case": case.name,
            "profile": profile,
            "status": "failed",
            "reason": "child_process_failed",
            "error": _sanitize_text((proc.stderr or proc.stdout)[-1500:]),
            "parent_wall_s": wall_s,
        }
    try:
        payload = cast(dict[str, Any], json.loads(proc.stdout))
    except json.JSONDecodeError:
        return {
            "case": case.name,
            "profile": profile,
            "status": "failed",
            "reason": "child_output_not_json",
            "error": _sanitize_text(proc.stdout[-1500:]),
            "parent_wall_s": wall_s,
        }
    payload["parent_wall_s"] = wall_s
    return payload


def _isolated_process_peaks_section(profile: str) -> dict[str, Any]:
    cases = {case.name: case for case in build_cases(profile)}
    if profile == "smoke":
        names = ["smoke_xq133_short"]
    else:
        names = [
            "xq257_local_slot_bounded_nullifier_x",
            "xq257_local_slot_bounded_nullifier_archive",
            "xq514_local_slot_bounded_sliding_nullifier_x",
        ]
    entries = [_execute_case_isolated(cases[name], profile) for name in names]
    return {
        "status": "measured"
        if any(entry.get("status") == "measured" for entry in entries)
        else "failed",
        "scope_note": (
            "每个条目在独立子进程执行一次，读取进程 PeakWorkingSetSize；"
            "子进程导入 NumPy/SciPy 的基线也会计入峰值，不能与数组字节直接相减"
        ),
        "entries": entries,
    }


def _run_expansion_probes(
    budget_bytes: int | None, time_budget_s: float | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    calibration: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    xingqi_small_spec = _xingqi_small_spec(2, 2)
    probe_plans = {
        "two_path": compile_network(_two_path_loop(3)),
        "xingqi_small": compile_network(
            build_xingqi_network(xingqi_small_spec, quadrature="x")
        ),
    }
    probe_slots = {
        "two_path": [2, 4, 8],
        "xingqi_small": [2, 4, 8, 12, 16, 24, 32],
    }
    for network_name, plan in probe_plans.items():
        for slots in probe_slots[network_name]:
            assessed = assess_expansion(
                plan,
                slots,
                budget_bytes,
                time_budget_s,
                allow_execution=True,
                calibration=calibration,
            )
            entry: dict[str, Any] = {
                "network": network_name,
                "slots": slots,
                "status": assessed["status"],
                "execution_status": assessed["execution_status"],
                "reason": assessed["reason"],
                "error": assessed["error"],
                "total_modes": assessed["total_modes"],
                "single_matrix_bytes": assessed["single_matrix_bytes"],
                "estimated_peak_bytes": assessed["estimated_peak_bytes"],
                "time_estimate_s": assessed["estimate"]["time_estimate_s"],
                "allocation_attempted": assessed["allocation_attempted"],
                "elapsed_s": assessed["elapsed_s"],
            }
            child_result = assessed.get("result")
            if isinstance(child_result, Mapping):
                comparison = child_result.get("comparison", {})
                entry.update(
                    {
                        "result_kind": child_result.get("result_kind"),
                        "result_type": child_result.get("result_type"),
                        "is_moment_result": child_result.get("is_moment_result"),
                        "has_moment_query": child_result.get("has_moment_query"),
                        "final_modes": child_result.get("final_modes"),
                        "final_state_arrays_bytes": child_result.get(
                            "final_state_arrays_bytes"
                        ),
                        "readout_count": child_result.get("readout_count"),
                        "log_count": child_result.get("log_count"),
                        "stream_conditional_elapsed_s": child_result.get(
                            "stream_conditional_elapsed_s"
                        ),
                        "max_abs_final_covariance_diff": comparison.get(
                            "max_abs_final_covariance_diff"
                        ),
                        "max_abs_final_mean_diff": comparison.get(
                            "max_abs_final_mean_diff"
                        ),
                        "max_abs_readout_diff": comparison.get(
                            "max_abs_readout_diff"
                        ),
                        "physics_check": comparison.get("physics_check"),
                    }
                )
                if entry["elapsed_s"] is not None:
                    calibration.append(
                        {
                            "network": network_name,
                            "slots": slots,
                            "total_modes": int(assessed["total_modes"]),
                            "elapsed_s": float(assessed["elapsed_s"]),
                        }
                    )
            entries.append(entry)
    return entries, calibration


def _expansion_section(
    profile: str,
    *,
    budget_bytes: int | None,
    time_budget_s: float | None,
    run_expanded: bool,
    results: Mapping[str, dict[str, Any]],
    output_path: Path | None,
) -> dict[str, Any]:
    baseline_spec = XingqiSpec.for_case("baseline")
    baseline_plan = compile_network(
        build_xingqi_network(baseline_spec, quadrature="x")
    )
    calibration: list[dict[str, Any]] = []
    probe_entries: list[dict[str, Any]] = []
    if profile == "full":
        probe_entries, calibration = _run_expansion_probes(
            budget_bytes, time_budget_s
        )
    large = assess_expansion(
        baseline_plan,
        257,
        budget_bytes,
        time_budget_s,
        allow_execution=bool(run_expanded) and profile == "full",
        calibration=calibration,
    )
    observed_max = max(
        (entry["total_modes"] for entry in probe_entries if entry["status"] == "measured"),
        default=None,
    )
    fallback_streaming = None
    streaming_case = results.get("xq257_local_slot_bounded_nullifier_x")
    if streaming_case is not None:
        fallback_streaming = {
            "case": "xq257_local_slot_bounded_nullifier_x",
            "status": streaming_case.get("status"),
            "slots": streaming_case.get("case", {}).get("slots"),
            "mode_count_estimate": 4 * 257 + 129,
            "run_elapsed_s": streaming_case.get("elapsed_s"),
            "slot_p95_s": streaming_case.get("timing", {}).get("slot_p95_s"),
            "live_state_bytes": streaming_case.get("memory", {})
            .get("live_state", {})
            .get("total_bytes"),
            "physics_check_passed": bool(
                (streaming_case.get("physics_check") or {}).get("passed")
            ),
            "note": (
                "1157 模大展开未执行时，133 模有界流式对照与局部展开探针作为回退证据；"
                "流式 133 模条件路径不替代无条件跨槽统计"
            ),
        }
    explicit_small_evidence = {
        "run_expanded_flag": bool(run_expanded),
        "profile": profile,
        "probe_entries_count": len(probe_entries),
        "measured_probe_count": sum(
            1 for entry in probe_entries if entry["status"] == "measured"
        ),
        "max_observed_expanded_modes": observed_max,
        "large_expansion_executed": bool(large.get("execution_status") == "measured"),
        "note": (
            "full 档的完整展开小规模对账在独立子进程执行；"
            "smoke 档不执行任何展开探针"
        ),
    }
    return {
        "status": large["status"],
        "execution_status": large["execution_status"],
        "reason": large["reason"],
        "error": large["error"],
        "mode_count_formula": (
            "baseline xingqi window: 4 * slots + (128 + 1); "
            "slots=257 gives 1157 modes"
        ),
        "temporary_copies_scope_note": large["peak_scope_note"],
        "calibration_probes": probe_entries,
        "explicit_run_evidence": explicit_small_evidence,
        "large_expansion_1157_modes": large,
        "fallback_evidence": fallback_streaming,
    }


def _skipped_full_cases() -> list[tuple[Case, str]]:
    return [
        (
            Case(
                name="xq257_local_strict_bounded_nullifier_x",
                group="skipped_long_combinations",
                network="xingqi",
                slots=257,
                gate_impl="local",
                check_policy="strict",
                history="bounded",
                observe=(),
                measurement_mode="mean",
                quadrature="x",
                query_kind="nullifier",
                window_start=128,
            ),
            (
                "长程严格校验组合未纳入 full 计时：严格校验成本高，"
                "核心矩阵由 4 槽阶梯与 dense/local、slot/strict、"
                "full/bounded 单因素对照覆盖"
            ),
        ),
        (
            Case(
                name="xq257_dense_strict_full_nullifier_x",
                group="skipped_long_combinations",
                network="xingqi",
                slots=257,
                gate_impl="dense",
                check_policy="strict",
                history="full",
                observe=(),
                measurement_mode="mean",
                quadrature="x",
                query_kind="nullifier",
                window_start=128,
            ),
            (
                "稠密严格完整历史组合未纳入 full 计时："
                "其单因素影响已由 dense/local 与 strict/slot 等对照分解"
            ),
        ),
        (
            Case(
                name="xq514_local_strict_bounded_fixed_nullifier_x",
                group="skipped_long_combinations",
                network="xingqi",
                slots=514,
                gate_impl="local",
                check_policy="strict",
                history="bounded",
                observe=(),
                measurement_mode="mean",
                quadrature="x",
                query_kind="nullifier",
                window_start=128,
            ),
            "514 槽严格校验组合未纳入 full 计时：保留 fixed/sliding 与 257/514/1028 长度对照",
        ),
        (
            Case(
                name="xq1028_dense_slot_bounded_fixed_nullifier_x",
                group="skipped_long_combinations",
                network="xingqi",
                slots=1028,
                gate_impl="dense",
                check_policy="slot",
                history="bounded",
                observe=(),
                measurement_mode="mean",
                quadrature="x",
                query_kind="nullifier",
                window_start=128,
            ),
            "1028 槽稠密组合未纳入 full 计时：长度扫描保持 local/slot/bounded 单一因素",
        ),
    ]


def _comparison_matrix(
    cases: Sequence[Case], results: Mapping[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    by_name = {case.name: case for case in cases}
    matrix: list[dict[str, Any]] = []
    for case in cases:
        if not case.compare_to:
            continue
        base_result = results.get(case.compare_to)
        variant_result = results.get(case.name)
        if not base_result or not variant_result:
            continue
        if base_result.get("status") != "measured" or variant_result.get("status") != "measured":
            continue
        base_case = by_name.get(case.compare_to)
        diff_keys = []
        if base_case is not None:
            base_factors = case_factors(base_case)
            variant_factors = case_factors(case)
            diff_keys = sorted(
                key
                for key in FACTOR_FIELDS
                if base_factors[key] != variant_factors[key]
            )
        base_slot = base_result["timing"]["slot"]
        variant_slot = variant_result["timing"]["slot"]
        base_run = base_result["timing"]["run"]
        variant_run = variant_result["timing"]["run"]
        base_slot_median = base_slot["median_s"]
        variant_slot_median = variant_slot["median_s"]
        base_run_median = base_run["median_s"]
        variant_run_median = variant_run["median_s"]
        matrix.append(
            {
                "base": case.compare_to,
                "variant": case.name,
                "changed_factor": case.changed_factor,
                "changed_factors_diff": diff_keys,
                "single_factor_ok": diff_keys == [case.changed_factor],
                "slot_median_base_s": base_slot_median,
                "slot_median_variant_s": variant_slot_median,
                "slot_median_ratio": (
                    variant_slot_median / base_slot_median
                    if base_slot_median and variant_slot_median
                    else None
                ),
                "slot_p95_base_s": base_slot["p95_s"],
                "slot_p95_variant_s": variant_slot["p95_s"],
                "run_median_base_s": base_run_median,
                "run_median_variant_s": variant_run_median,
                "run_median_ratio": (
                    variant_run_median / base_run_median
                    if base_run_median and variant_run_median
                    else None
                ),
                "run_range_base_s": base_result["timing"]["run_range_s"],
                "run_range_variant_s": variant_result["timing"]["run_range_s"],
                "variant_physics_check": variant_result.get("physics_check"),
                "purpose": case.purpose,
            }
        )
    return matrix


def _sampling_section(
    cases: Sequence[Case], results: Mapping[str, dict[str, Any]]
) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    for case in cases:
        if case.measurement_mode != "sample":
            continue
        result = results.get(case.name)
        if result is None:
            entries.append(
                {
                    "case": case.name,
                    "status": "not_run",
                    "seed": case.seed,
                    "repeat": case.repeat,
                }
            )
            continue
        summaries = result.get("readout_key_summaries", [])
        unique_keys = {
            (
                entry.get("instance"),
                entry.get("port"),
                entry.get("slot"),
                entry.get("op"),
            )
            for entry in summaries
        }
        entries.append(
            {
                "case": case.name,
                "status": result.get("status"),
                "network": case.network,
                "slots": case.slots,
                "seed": case.seed,
                "repeat": case.repeat,
                "delivered": result.get("delivered"),
                "readout_key_count": len(summaries),
                "unique_readout_keys": len(unique_keys),
                "readout_key_samples": summaries[:200],
                "readout_key_samples_truncated": len(summaries) > 200,
                "slot_median_s": result.get("timing", {})
                .get("slot", {})
                .get("median_s"),
                "run_elapsed_s": result.get("elapsed_s"),
                "note": "单轮采样只报告事件身份与交付计数，不把单轮样本当作尾延迟证明",
            }
        )
    return {
        "status": "measured" if entries else "not_run",
        "entries": entries,
    }


def _memory_breakdown(
    cases: Sequence[Case], results: Mapping[str, dict[str, Any]]
) -> dict[str, Any]:
    breakdown: dict[str, Any] = {}
    for case in cases:
        result = results.get(case.name)
        if result is None:
            continue
        memory = result.get("memory")
        if not isinstance(memory, Mapping):
            breakdown[case.name] = {"status": result.get("status")}
            continue
        breakdown[case.name] = {
            "status": result.get("status"),
            "live_state": memory.get("live_state"),
            "arrays": memory.get("arrays"),
            "runtime_arrays_bytes": memory.get("runtime_arrays_bytes"),
            "archive": memory.get("archive"),
            "container_lengths_end": memory.get("container_lengths_end"),
            "container_peaks": memory.get("container_peaks"),
            "estimate_state_footprint": memory.get("estimate_state_footprint"),
            "estimate_stream_memory": memory.get("estimate_stream_memory"),
        }
    return breakdown


def _segmented_timing_summary(
    cases: Sequence[Case], results: Mapping[str, dict[str, Any]]
) -> dict[str, Any]:
    return {
        case.name: results[case.name].get("segments")
        for case in cases
        if case.name in results
    }


def _json_default(value: Any) -> Any:
    if isinstance(value, Path):
        return _relative_display(value)
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    if hasattr(value, "__dataclass_fields__"):
        return asdict(value)
    raise TypeError(f"object of type {type(value).__name__} is not JSON serializable")


def run_all(
    profile: str,
    *,
    repeats: int,
    budget_bytes: int | None,
    time_budget_s: float | None,
    run_expanded: bool = False,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Run the requested benchmark profile and assemble the report JSON."""

    if profile not in ("smoke", "full"):
        raise ValueError(f"unknown profile {profile!r}")
    if not _is_positive_int(repeats):
        raise ValueError(f"repeats must be a positive integer, got {repeats!r}")
    overall_began = time.perf_counter_ns()
    cases = build_cases(profile)
    results = _run_timing_suite(
        cases,
        repeats=repeats,
        adaptive_max_extra=(2 if profile == "full" and repeats >= 3 else 0),
        adaptive_threshold=0.30,
    )
    reference = _load_p0_reference()
    physics = _physics_cross_checks(results, reference)

    group_probe = _group_probe_section(profile)
    profiling = _profiling_section(profile)
    isolated_peaks = _isolated_process_peaks_section(profile)
    expansion = _expansion_section(
        profile,
        budget_bytes=budget_bytes,
        time_budget_s=time_budget_s,
        run_expanded=run_expanded,
        results=results,
        output_path=output_path,
    )

    skipped_entries: list[dict[str, Any]] = []
    if profile == "full":
        for skipped_case, reason in _skipped_full_cases():
            skipped_entries.append(make_unrun_result(skipped_case, reason))

    for result in results.values():
        result.pop("_final_state", None)

    all_case_results = [results[case.name] for case in cases] + skipped_entries
    comparison_matrix = _comparison_matrix(cases, results)
    sampling = _sampling_section(cases, results)
    memory_breakdown = _memory_breakdown(cases, results)
    segmented_timing = _segmented_timing_summary(cases, results)
    wall_seconds = _positive_elapsed_s(overall_began)
    output_display = (
        _relative_display(output_path) if output_path is not None else None
    )
    measured_case_names = [
        case.name for case in cases if results[case.name].get("status") == "measured"
    ]
    measurement_coverage = {
        "xingqi_133_full_slot_and_long": {
            "status": "measured" if profile == "full" else "not_run",
            "cases": [
                "xq257_local_slot_bounded_nullifier_x",
                "xq257_local_slot_bounded_nullifier_p",
                "xq257_local_slot_bounded_outputs_x",
                "xq514_local_slot_bounded_fixed_nullifier_x",
                "xq514_local_slot_bounded_sliding_nullifier_x",
                "xq1028_local_slot_bounded_fixed_nullifier_x",
            ]
            if profile == "full"
            else [],
            "reference": P2_REPORT_REL,
        },
        "statistics_overhead": {
            "status": "measured",
            "comparison_entries": len(comparison_matrix),
            "sections": [
                "comparison_matrix",
                "segmented_timing",
                "memory_breakdown",
                "profiling",
            ],
        },
        "grouping_scale_merge_scan": {
            "status": group_probe.get("status"),
            "plan_table_all_matched": group_probe.get("plan_table_checks", {}).get(
                "all_matched"
            ),
            "sections": [
                "group_probe.structure_summary",
                "group_probe.copy_cost_estimates",
                "group_probe.merge_microbenchmark",
                "group_probe.scan_microbenchmark",
            ],
        },
        "expanded_1157_workspace": {
            "status": expansion.get("status"),
            "execution_status": expansion.get("execution_status"),
            "reason": expansion.get("reason"),
            "max_observed_expanded_modes": expansion.get(
                "explicit_run_evidence", {}
            ).get("max_observed_expanded_modes"),
            "large_expansion_marked_not_run": (
                expansion.get("execution_status") != "measured"
            ),
        },
        "actual_measured_scope": {
            "profile": profile,
            "measured_case_count": len(measured_case_names),
            "not_run_case_count": len(skipped_entries),
            "measured_cases": measured_case_names,
        },
    }
    return {
        "mode": "benchmark_tdm_p3",
        "profile": profile,
        "environment": _environment_info(),
        "parameters": {
            "profile": profile,
            "repeats": repeats,
            "budget_bytes": budget_bytes,
            "time_budget_s": time_budget_s,
            "run_expanded": bool(run_expanded),
            "adaptive_extra_repeats_max": (
                2 if profile == "full" and repeats >= 3 else 0
            ),
            "adaptive_threshold": 0.30,
            "warmup_included_in_samples": False,
            "formal_order": "alternating forward/reverse per repeat inside each timing group",
            "reference_fixture": P0_FIXTURE_REL,
            "reference_p2_report": P2_REPORT_REL,
        },
        "measurement_scope": {
            "slot_p95": "逐槽计时样本的 P95，只描述槽内延迟分布",
            "run_timing": "每次完整运行的墙钟总时长；重复次数有限，不声称尾延迟",
            "run_tail_claim": False,
            "zero_elapsed_reported": False,
            "expanded_estimate_scope": (
                "单矩阵加三份临时副本的核内估算，不是整进程峰值"
            ),
            "process_peak_scope": (
                "独立子进程 PeakWorkingSetSize，包含解释器与库导入基线"
            ),
            "production_grouping_changed": False,
        },
        "output": output_display,
        "wall_seconds": wall_seconds,
        "cases": all_case_results,
        "comparison_matrix": comparison_matrix,
        "skipped_cases": [
            {
                "name": entry["name"],
                "status": entry["status"],
                "reason": entry["reason"],
                "elapsed_s": entry["elapsed_s"],
            }
            for entry in skipped_entries
        ],
        "physics_checks": physics,
        "measurement_coverage": measurement_coverage,
        "group_probe": group_probe,
        "profiling": profiling,
        "expansion": expansion,
        "isolated_process_peaks": isolated_peaks,
        "sampling": sampling,
        "memory_breakdown": memory_breakdown,
        "segmented_timing": segmented_timing,
        "notes": [
            "每个对照变体与基例只改变 changed_factor 一个因素",
            "预热运行不计入正式样本，正式重复交替正反顺序",
            "大展开默认仅根据预算估算；只有显式请求且通过内存与时间预算才在独立子进程执行",
            "分组探针只给结构估算与复制成本，不宣布整机加速，也不改生产执行器",
            "报告路径均为仓库相对路径，不写入绝对用户路径",
        ],
    }


def _write_report(report: Mapping[str, Any], output_path: Path) -> Path:
    path = output_path
    if not path.is_absolute():
        path = REPO_ROOT / path
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(
        report,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
        default=_json_default,
    )
    path.write_text(text + "\n", encoding="utf-8")
    return path


def _print_report_summary(report: Mapping[str, Any], written: Path) -> None:
    profile = report["profile"]
    cases = report["cases"]
    measured = [case for case in cases if case.get("status") == "measured"]
    print(f"profile={profile} cases={len(cases)} measured={len(measured)}")
    for case in measured:
        timing = case.get("timing", {})
        slot = timing.get("slot", {})
        print(
            f"  {case['name']}: slot_median={slot.get('median_s')} "
            f"slot_p95={slot.get('p95_s')} run_median={case.get('elapsed_s')} "
            f"run_count={timing.get('run', {}).get('count')} "
            f"slot_count={slot.get('count')}"
        )
    skipped = report.get("skipped_cases", [])
    if skipped:
        print(f"  skipped_cases={len(skipped)}")
    physics = report.get("physics_checks", {})
    print(
        "physics: "
        f"xingqi_all_passed={physics.get('all_xingqi_passed')} "
        f"cross_all_passed={physics.get('all_cross_checks_passed')} "
        f"max_differences={physics.get('max_differences')}"
    )
    group = report.get("group_probe", {})
    table = group.get("plan_table_checks", {})
    print(f"group_probe: plan_table_all_matched={table.get('all_matched')}")
    expansion = report.get("expansion", {})
    large = expansion.get("large_expansion_1157_modes", {})
    print(
        "expansion: "
        f"status={large.get('status')} execution={large.get('execution_status')} "
        f"reason={large.get('reason')} total_modes={large.get('total_modes')} "
        f"single_matrix_bytes={large.get('single_matrix_bytes')} "
        f"estimated_peak_bytes={large.get('estimated_peak_bytes')} "
        f"max_observed_expanded_modes="
        f"{expansion.get('explicit_run_evidence', {}).get('max_observed_expanded_modes')}"
    )
    print(f"wrote={_relative_display(written)}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="P3B TDM benchmark and expansion probe")
    parser.add_argument("--profile", choices=("smoke", "full"), default="smoke")
    parser.add_argument("--repeats", type=int, default=None)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--budget-bytes", type=int, default=DEFAULT_BUDGET_BYTES)
    parser.add_argument("--time-budget-s", type=float, default=DEFAULT_TIME_BUDGET_S)
    parser.add_argument("--run-expanded", action="store_true")
    parser.add_argument(
        "--isolated-expanded",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--isolated-case",
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--isolated-profile",
        choices=("smoke", "full"),
        default="full",
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)
    if args.isolated_expanded:
        _isolated_expanded_main()
        return 0
    if args.isolated_case is not None:
        _isolated_case_main(args.isolated_case, args.isolated_profile)
        return 0
    repeats = (
        args.repeats
        if args.repeats is not None
        else (3 if args.profile == "full" else 1)
    )
    if not _is_positive_int(repeats):
        parser.error("--repeats must be a positive integer")
    if args.budget_bytes < 0:
        parser.error("--budget-bytes must be non-negative")
    if not math.isfinite(float(args.time_budget_s)) or args.time_budget_s < 0:
        parser.error("--time-budget-s must be non-negative and finite")
    if args.profile == "smoke" and args.run_expanded:
        print(
            "warning: smoke profile never executes large expanded run; "
            "use --profile full --run-expanded for explicit execution"
        )
    output_path = args.output
    report = run_all(
        args.profile,
        repeats=repeats,
        budget_bytes=args.budget_bytes,
        time_budget_s=float(args.time_budget_s),
        run_expanded=bool(args.run_expanded),
        output_path=output_path,
    )
    written = _write_report(report, output_path)
    _print_report_summary(report, written)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

