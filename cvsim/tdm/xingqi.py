"""四源星启版预设：只用 P1 的普通端口器件搭建。

本模块只负责把设计参数翻译成 :class:`~cvsim.tdm.network.Network`，以及
星启版专用的查询权重组装。编译器、运行时、局部更新和跨槽统计都不得知道
“四源”“星启版”或实例名；它们只看到普通的分束器、损耗、延时和零差。

约定（架构 §13.2–13.4）：

* 四源 ``S1..S4`` 依次使用 ``(-r0, +r0, -r0, +r0)``；
* 五个分束器 ``BS1..BS5`` 均取 ``theta=-π/4, phi=0``，即
  ``out0=(in0-in1)/√2, out1=(in0+in1)/√2``；
* 14 段逐段损耗的 dB 值按 :data:`XINGQI_LOSS_ORDER` 排列，每段换成功率
  透射率 ``T = 10^(-L/10)``；输出端每路再单独经过一个效率为 ``efficiency``
  的纯损耗通道（基线 0.95），不并入逐段损耗；
* 短臂延时 1 槽，长臂延时与读出偏移分开保存，默认均为 128。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from cvsim.tdm._validation import is_finite_real, is_int
from cvsim.tdm.errors import NetworkError
from cvsim.tdm.moments import MomentQuery, MomentTarget, MomentTerm
from cvsim.tdm.network import (
    Connection,
    EventKey,
    Network,
    beamsplitter,
    delay,
    displacement,
    homodyne,
    loss,
    squeezed_source,
)

XINGQI_PORTS: tuple[str, ...] = ("A", "B", "C", "D")
XINGQI_CASES: tuple[str, ...] = (
    "vacuum",
    "lossless",
    "baseline",
    "delay_127",
    "tap_a_to_b",
)
#: 14 段逐段损耗的稳定顺序（与架构 §13.3 的 4+2+2+1+1+2+2 段对应）。
XINGQI_LOSS_ORDER: tuple[str, ...] = (
    "src1",
    "src2",
    "src3",
    "src4",
    "u",
    "v",
    "r",
    "z",
    "short",
    "long",
    "A",
    "B",
    "C",
    "D",
)
SQUEEZE_DB = 10.0
SQUEEZE_R0 = SQUEEZE_DB * math.log(10.0) / 20.0
#: 理想真空参照 w^T (I/2) w（四条零化子均为 2）。
XINGQI_VACUUM_NORM = 2.0
DEFAULT_LOSS_DB: tuple[float, ...] = (
    0.20,
    0.20,
    0.20,
    0.20,
    0.07,
    0.07,
    0.11365,
    0.11365,
    0.5177338095,
    0.992727616,
    0.31365,
    0.27,
    0.27,
    0.31365,
)


def homodyne_instance(port: str) -> str:
    """Return the measurement instance id for one output port.

    Args:
        port: One of ``A``, ``B``, ``C``, ``D``.

    Returns:
        Instance id ``HD_<port>``.

    Raises:
        NetworkError: if ``port`` is not a known output name.
    """

    if port not in XINGQI_PORTS:
        raise NetworkError(
            f"xingqi: unknown output port {port!r}; expected one of {XINGQI_PORTS}",
            reason="invalid_xingqi_port",
        )
    return f"HD_{port}"


def _invalid(detail: str) -> NetworkError:
    return NetworkError(f"xingqi: {detail}", reason="invalid_xingqi_spec")


def _validated_real_tuple(name: str, value: object, length: int) -> tuple[float, ...]:
    if not isinstance(value, (tuple, list)):
        raise _invalid(f"{name} must be a sequence of {length} real numbers")
    if len(value) != length:
        raise _invalid(f"{name} must have exactly {length} entries, got {len(value)}")
    out: list[float] = []
    for item in value:
        if not is_finite_real(item):
            raise _invalid(f"{name} entries must be finite real numbers, got {item!r}")
        out.append(float(item))
    return tuple(out)


@dataclass(frozen=True)
class XingqiSpec:
    """四源星启版的可更换参数。

    Attributes:
        squeeze_r: 四个源的压缩参数（默认按 ``-r0, +r0, -r0, +r0``）。
        squeeze_phi: 四个源的压缩角（默认全 0）。
        theta: 五个分束器的混合角（默认 ``-π/4``，上出取差、下出取和）。
        phi: 五个分束器的相对相位（默认 0）。
        loss_db: 14 段逐段功率损耗（dB），顺序为 :data:`XINGQI_LOSS_ORDER`。
        efficiency: 每路输出单独的整机探测效率（``(0, 1]``，默认 0.95）。
        short_delay: 短臂整数延时（默认 1 槽）。
        long_delay: 长臂整数延时（默认 128 槽）。
        readout_offset: 零化子读出偏移 ``N``（默认 128），与物理延时独立。
        name: 网络名称（参与网络指纹）。
    """

    squeeze_r: tuple[float, float, float, float] = (
        -SQUEEZE_R0,
        SQUEEZE_R0,
        -SQUEEZE_R0,
        SQUEEZE_R0,
    )
    squeeze_phi: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
    theta: float = -math.pi / 4
    phi: float = 0.0
    loss_db: tuple[float, ...] = DEFAULT_LOSS_DB
    efficiency: float = 0.95
    short_delay: int = 1
    long_delay: int = 128
    readout_offset: int = 128
    name: str = "xingqi"

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "squeeze_r", _validated_real_tuple("squeeze_r", self.squeeze_r, 4)
        )
        object.__setattr__(
            self,
            "squeeze_phi",
            _validated_real_tuple("squeeze_phi", self.squeeze_phi, 4),
        )
        loss_db = _validated_real_tuple(
            "loss_db", self.loss_db, len(XINGQI_LOSS_ORDER)
        )
        if any(value < 0.0 for value in loss_db):
            raise _invalid("loss_db entries must be non-negative power losses in dB")
        object.__setattr__(self, "loss_db", loss_db)
        if not is_finite_real(self.theta):
            raise _invalid("theta must be a finite real angle")
        if not is_finite_real(self.phi):
            raise _invalid("phi must be a finite real angle")
        if not is_finite_real(self.efficiency) or not (
            0.0 < float(self.efficiency) <= 1.0
        ):
            raise _invalid("efficiency must be a finite real number in (0, 1]")
        for name in ("short_delay", "long_delay"):
            value = getattr(self, name)
            if not is_int(value) or value < 1:
                raise _invalid(f"{name} must be a positive integer, got {value!r}")
        if not is_int(self.readout_offset) or self.readout_offset < 0:
            raise _invalid(
                f"readout_offset must be a non-negative integer, got {self.readout_offset!r}"
            )
        if not isinstance(self.name, str) or not self.name:
            raise _invalid("name must be a non-empty string")

    @classmethod
    def for_case(cls, case_id: str) -> XingqiSpec:
        """Return the frozen parameter set of one fixed V06 reference case.

        Args:
            case_id: One of :data:`XINGQI_CASES`.

        Returns:
            A validated :class:`XingqiSpec`.

        Raises:
            NetworkError: for an unknown case id.
        """

        if case_id == "vacuum":
            return cls(squeeze_r=(0.0, 0.0, 0.0, 0.0), name="xingqi_vacuum")
        if case_id == "lossless":
            return cls(
                loss_db=(0.0,) * len(XINGQI_LOSS_ORDER),
                efficiency=1.0,
                name="xingqi_lossless",
            )
        if case_id == "baseline":
            return cls(name="xingqi_baseline")
        if case_id == "delay_127":
            return cls(long_delay=127, name="xingqi_delay_127")
        if case_id == "tap_a_to_b":
            loss_db = list(DEFAULT_LOSS_DB)
            a_index = XINGQI_LOSS_ORDER.index("A")
            b_index = XINGQI_LOSS_ORDER.index("B")
            loss_db[a_index], loss_db[b_index] = loss_db[b_index], loss_db[a_index]
            return cls(loss_db=tuple(loss_db), name="xingqi_tap_a_to_b")
        raise NetworkError(
            f"xingqi: unknown case {case_id!r}; expected one of {XINGQI_CASES}",
            reason="unknown_xingqi_case",
        )


def _wire(source: tuple[str, str], target: tuple[str, str]) -> Connection:
    return Connection(source=source, target=target)


def xingqi_nullifier_terms(
    quadrature: str, *, readout_offset: int = 128
) -> dict[str, tuple[tuple[str, int, float], ...]]:
    """Return the fixed two-nullifier linear combinations for one quadrature.

    The terms use the architecture §13.4 intermediate quantities
    ``R=q_A+q_B``, ``Z=q_C-q_D``, ``S=(-q_A+q_B)/sqrt2`` at offset 1 and
    ``L=(q_C+q_D)/sqrt2`` at offset ``readout_offset``.  For quadrature
    ``"x"`` this returns ``delta_x_1=R-S-L`` and ``delta_x_2=Z-S+L``; for
    ``"p"`` it returns ``delta_p_1=R+S+L`` and ``delta_p_2=Z+S-L``.

    Args:
        quadrature: ``"x"`` or ``"p"``.
        readout_offset: Non-negative readout offset N for the long-arm
            readouts (independent of the physical long-arm delay).

    Returns:
        Ordered dict mapping the two nullifier names to tuples of
        ``(homodyne instance, relative slot offset, real weight)``.

    Raises:
        NetworkError: for an unknown quadrature or bad readout offset.
    """

    if quadrature not in ("x", "p"):
        raise NetworkError(
            f"xingqi: quadrature must be 'x' or 'p', got {quadrature!r}",
            reason="invalid_xingqi_quadrature",
        )
    if not is_int(readout_offset) or readout_offset < 0:
        raise NetworkError(
            "xingqi: readout_offset must be a non-negative integer",
            reason="invalid_xingqi_spec",
        )
    inv = 1.0 / math.sqrt(2.0)
    r = [("HD_A", 0, 1.0), ("HD_B", 0, 1.0)]
    z = [("HD_C", 0, 1.0), ("HD_D", 0, -1.0)]
    s = [("HD_A", 1, -inv), ("HD_B", 1, inv)]
    long_term = [
        ("HD_C", int(readout_offset), inv),
        ("HD_D", int(readout_offset), inv),
    ]
    if quadrature == "p":
        first = r + s + long_term
        second = z + s + [(inst, off, -w) for inst, off, w in long_term]
        return {
            "delta_p_1": tuple(first),
            "delta_p_2": tuple(second),
        }
    first = r + [(inst, off, -w) for inst, off, w in s] + [
        (inst, off, -w) for inst, off, w in long_term
    ]
    second = z + [(inst, off, -w) for inst, off, w in s] + long_term
    return {
        "delta_x_1": tuple(first),
        "delta_x_2": tuple(second),
    }


def xingqi_nullifier_targets(
    quadrature: str, *, readout_offset: int = 128
) -> tuple[MomentTarget, MomentTarget]:
    """Build the two ordered :class:`MomentTarget` objects for one axis."""

    terms = xingqi_nullifier_terms(quadrature, readout_offset=readout_offset)
    return tuple(
        MomentTarget(
            name=name,
            terms=tuple(
                MomentTerm(instance=instance, offset=offset, weight=weight)
                for instance, offset, weight in entries
            ),
        )
        for name, entries in terms.items()
    )  # type: ignore[return-value]


def xingqi_nullifier_query(
    spec: XingqiSpec,
    quadrature: str,
    *,
    start_slot: int | None = None,
    name: str | None = None,
) -> MomentQuery:
    """Build the compact two-target nullifier :class:`MomentQuery`.

    Args:
        spec: Supplies ``readout_offset`` (N) for the long-arm readouts.
        quadrature: ``"x"`` or ``"p"`` measurement setting.
        start_slot: Window start k; defaults to ``spec.readout_offset``.
        name: Optional query name (default ``"xingqi_<quadrature>_nullifiers"``).

    Returns:
        A fixed-start query whose targets are ordered
        ``(delta_<q>_1, delta_<q>_2)``.
    """

    if not isinstance(spec, XingqiSpec):
        raise NetworkError("xingqi: spec must be a XingqiSpec", reason="invalid_xingqi_spec")
    k = spec.readout_offset if start_slot is None else start_slot
    if not is_int(k) or k < 0:
        raise NetworkError(
            "xingqi: start_slot must be a non-negative integer",
            reason="invalid_xingqi_spec",
        )
    return MomentQuery(
        name=name or f"xingqi_{quadrature}_nullifiers",
        targets=xingqi_nullifier_targets(
            quadrature, readout_offset=spec.readout_offset
        ),
        starts=(k,),
    )


def xingqi_output_query(
    spec: XingqiSpec,
    quadrature: str,
    *,
    start_slot: int | None = None,
) -> MomentQuery:
    """Build the eight-output debugging query for one quadrature.

    Targets are ordered like the P0 fixture readouts:
    ``A_k, B_k, C_k, D_k, A_{k+1}, B_{k+1}, C_{k+N}, D_{k+N}`` where
    ``N = spec.readout_offset``.
    """

    if not isinstance(spec, XingqiSpec):
        raise NetworkError("xingqi: spec must be a XingqiSpec", reason="invalid_xingqi_spec")
    if quadrature not in ("x", "p"):
        raise NetworkError(
            f"xingqi: quadrature must be 'x' or 'p', got {quadrature!r}",
            reason="invalid_xingqi_quadrature",
        )
    k = spec.readout_offset if start_slot is None else start_slot
    if not is_int(k) or k < 0:
        raise NetworkError(
            "xingqi: start_slot must be a non-negative integer",
            reason="invalid_xingqi_spec",
        )
    n = spec.readout_offset
    names = ("A_0", "B_0", "C_0", "D_0", "A_1", "B_1", f"C_{n}", f"D_{n}")
    ports = ("A", "B", "C", "D", "A", "B", "C", "D")
    offsets = (0, 0, 0, 0, 1, 1, n, n)
    targets = tuple(
        MomentTarget(
            name=name,
            terms=(
                MomentTerm(
                    instance=homodyne_instance(port), offset=offset, weight=1.0
                ),
            ),
        )
        for name, port, offset in zip(names, ports, offsets, strict=True)
    )
    return MomentQuery(
        name=f"xingqi_{quadrature}_outputs", targets=targets, starts=(k,)
    )


def xingqi_nullifier_db(
    variance: float, *, vacuum_norm: float = XINGQI_VACUUM_NORM
) -> float:
    """Convert a nullifier variance to dB with the fixed architecture norm."""

    if not is_finite_real(variance) or float(variance) <= 0.0:
        raise ValueError("nullifier variance must be a positive finite real number")
    if not is_finite_real(vacuum_norm) or float(vacuum_norm) <= 0.0:
        raise ValueError("vacuum_norm must be a positive finite real number")
    return -10.0 * math.log10(float(variance) / float(vacuum_norm))


def xingqi_nullifier_event_terms(
    spec: XingqiSpec,
    quadrature: str,
    *,
    start_slot: int | None = None,
) -> dict[str, tuple[tuple[EventKey, float], ...]]:
    """Map the two nullifiers to absolute homodyne readout event keys.

    Args:
        spec: Preset spec supplying ``readout_offset``.
        quadrature: ``"x"`` or ``"p"``.
        start_slot: Window start k; defaults to ``spec.readout_offset``.

    Returns:
        Ordered dict of ``nullifier name -> ((EventKey, weight), ...)``;
        each nullifier has six terms.
    """

    if not isinstance(spec, XingqiSpec):
        raise NetworkError("xingqi: spec must be a XingqiSpec", reason="invalid_xingqi_spec")
    k = spec.readout_offset if start_slot is None else start_slot
    if not is_int(k) or k < 0:
        raise NetworkError(
            "xingqi: start_slot must be a non-negative integer",
            reason="invalid_xingqi_spec",
        )
    terms = xingqi_nullifier_terms(quadrature, readout_offset=spec.readout_offset)
    return {
        name: tuple(
            (
                EventKey(instance, "out", k + offset, "homodyne"),
                weight,
            )
            for instance, offset, weight in entries
        )
        for name, entries in terms.items()
    }


def xingqi_output_keys(
    spec: XingqiSpec,
    *,
    start_slot: int | None = None,
) -> tuple[EventKey, ...]:
    """Return the eight homodyne readout keys of the debug window.

    Order: ``A_k, B_k, C_k, D_k, A_{k+1}, B_{k+1}, C_{k+N}, D_{k+N}``.
    These are the only events a sampling experiment needs to actually sample;
    all other homodyne inputs in the plan can be traced out.
    """

    if not isinstance(spec, XingqiSpec):
        raise NetworkError("xingqi: spec must be a XingqiSpec", reason="invalid_xingqi_spec")
    k = spec.readout_offset if start_slot is None else start_slot
    if not is_int(k) or k < 0:
        raise NetworkError(
            "xingqi: start_slot must be a non-negative integer",
            reason="invalid_xingqi_spec",
        )
    n = spec.readout_offset
    layout = (
        ("A", 0), ("B", 0), ("C", 0), ("D", 0),
        ("A", 1), ("B", 1), ("C", n), ("D", n),
    )
    return tuple(
        EventKey(homodyne_instance(port), "out", k + offset, "homodyne")
        for port, offset in layout
    )


def _validated_displacements(
    source_displacements: Sequence[complex],
) -> tuple[complex, complex, complex, complex]:
    if not isinstance(source_displacements, (tuple, list)) or len(source_displacements) != 4:
        raise NetworkError(
            "xingqi: source_displacements must have exactly 4 complex amplitudes",
            reason="invalid_xingqi_spec",
        )
    out: list[complex] = []
    for alpha in source_displacements:
        if isinstance(alpha, bool) or not isinstance(alpha, (int, float, complex)):
            raise NetworkError(
                "xingqi: source_displacements entries must be finite complex numbers",
                reason="invalid_xingqi_spec",
            )
        value = complex(alpha)
        if not (math.isfinite(value.real) and math.isfinite(value.imag)):
            raise NetworkError(
                "xingqi: source_displacements entries must be finite complex numbers",
                reason="invalid_xingqi_spec",
            )
        out.append(value)
    return tuple(out)  # type: ignore[return-value]


def build_xingqi_network(
    spec: XingqiSpec,
    *,
    quadrature: str,
    source_displacements: Sequence[complex] | None = None,
) -> Network:
    """Build the four-source network from generic P1 devices only.

    Args:
        spec: Validated four-source, loss, delay and efficiency parameters.
        quadrature: ``"x"`` sets all homodyne angles to 0; ``"p"`` sets them
            to ``π/2``. One run measures one quadrature; x and p are separate
            physical measurement settings.
        source_displacements: Optional four complex amplitudes applied by
            ordinary displacement gates immediately after each source loss
            (used for synthetic mean/sign tests). ``None`` leaves the default
            33-event topology unchanged.

    Returns:
        A :class:`~cvsim.tdm.network.Network` with 4 squeezed sources, 5
        beamsplitters, 14 per-segment losses, 4 efficiency losses, 2 delays
        and 4 homodyne detectors. It is compiled with the ordinary
        :func:`~cvsim.tdm.compiler.compile_network`.

    Raises:
        NetworkError: for a bad quadrature, non-``XingqiSpec`` input or any
            invalid spec value.
    """

    if not isinstance(spec, XingqiSpec):
        raise NetworkError(
            "xingqi: spec must be a XingqiSpec", reason="invalid_xingqi_spec"
        )
    if quadrature not in ("x", "p"):
        raise NetworkError(
            f"xingqi: quadrature must be 'x' or 'p', got {quadrature!r}",
            reason="invalid_xingqi_quadrature",
        )

    loss_db: dict[str, float] = dict(
        zip(XINGQI_LOSS_ORDER, spec.loss_db, strict=True)
    )

    def transmissivity(name: str) -> float:
        return float(10.0 ** (-float(loss_db[name]) / 10.0))

    angle = 0.0 if quadrature == "x" else math.pi / 2
    displacements = (
        None
        if source_displacements is None
        else _validated_displacements(source_displacements)
    )
    instances = []
    for index, (r_value, phi_value) in enumerate(
        zip(spec.squeeze_r, spec.squeeze_phi, strict=True), start=1
    ):
        instances.append(squeezed_source(f"S{index}", r_value, phi_value))
    for index in range(1, 5):
        instances.append(loss(f"L_src{index}", transmissivity(f"src{index}")))
    if displacements is not None:
        for index, alpha in enumerate(displacements, start=1):
            instances.append(displacement(f"DISP_src{index}", alpha))
    instances.extend(
        [
            beamsplitter("BS1", spec.theta, spec.phi),
            beamsplitter("BS2", spec.theta, spec.phi),
            loss("L_r", transmissivity("r")),
            loss("L_u", transmissivity("u")),
            loss("L_v", transmissivity("v")),
            loss("L_z", transmissivity("z")),
            beamsplitter("BS3", spec.theta, spec.phi),
            loss("L_short", transmissivity("short")),
            loss("L_long", transmissivity("long")),
            delay("DELAY_short", spec.short_delay),
            delay("DELAY_long", spec.long_delay),
            beamsplitter("BS4", spec.theta, spec.phi),
            beamsplitter("BS5", spec.theta, spec.phi),
        ]
    )
    for port in XINGQI_PORTS:
        instances.extend(
            [
                loss(f"L_{port}", transmissivity(port)),
                loss(f"E_{port}", spec.efficiency),
                homodyne(homodyne_instance(port), angle),
            ]
        )

    connections = []
    # 源 -> 源后损耗 -> BS1/BS2。
    for index in range(1, 5):
        connections.append(
            _wire((f"S{index}", "out"), (f"L_src{index}", "in"))
        )
    if displacements is None:
        connections.extend(
            [
                _wire(("L_src1", "out"), ("BS1", "in0")),
                _wire(("L_src2", "out"), ("BS1", "in1")),
                _wire(("L_src3", "out"), ("BS2", "in0")),
                _wire(("L_src4", "out"), ("BS2", "in1")),
            ]
        )
    else:
        for index in range(1, 5):
            connections.append(
                _wire((f"L_src{index}", "out"), (f"DISP_src{index}", "in"))
            )
        for index, bs, port in (
            (1, "BS1", "in0"),
            (2, "BS1", "in1"),
            (3, "BS2", "in0"),
            (4, "BS2", "in1"),
        ):
            connections.append(
                _wire((f"DISP_src{index}", "out"), (bs, port))
            )
    connections.extend(
        [
            # BS1 上出 r 直通 BS4；下出 u 与 BS2 下出 v 进 BS3。
            _wire(("BS1", "out0"), ("L_r", "in")),
            _wire(("L_r", "out"), ("BS4", "in0")),
            _wire(("BS1", "out1"), ("L_u", "in")),
            _wire(("L_u", "out"), ("BS3", "in0")),
            _wire(("BS2", "out0"), ("L_v", "in")),
            _wire(("L_v", "out"), ("BS3", "in1")),
            # BS2 下出 z 直通 BS5。
            _wire(("BS2", "out1"), ("L_z", "in")),
            _wire(("L_z", "out"), ("BS5", "in1")),
            # BS3 上出短臂 s，下出长臂 l；两条延时真实串在光路上。
            _wire(("BS3", "out0"), ("L_short", "in")),
            _wire(("L_short", "out"), ("DELAY_short", "in")),
            _wire(("DELAY_short", "out"), ("BS4", "in1")),
            _wire(("BS3", "out1"), ("L_long", "in")),
            _wire(("L_long", "out"), ("DELAY_long", "in")),
            _wire(("DELAY_long", "out"), ("BS5", "in0")),
        ]
    )
    # BS4/BS5 输出经逐段输出损耗、效率通道后进入零差。
    for port, bs, output_port in (
        ("A", "BS4", "out0"),
        ("B", "BS4", "out1"),
        ("C", "BS5", "out0"),
        ("D", "BS5", "out1"),
    ):
        connections.extend(
            [
                _wire((bs, output_port), (f"L_{port}", "in")),
                _wire((f"L_{port}", "out"), (f"E_{port}", "in")),
                _wire((f"E_{port}", "out"), (homodyne_instance(port), "in")),
            ]
        )

    return Network(
        instances=tuple(instances),
        connections=tuple(connections),
        name=f"{spec.name}:{quadrature}",
    )
