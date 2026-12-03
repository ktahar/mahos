#!/usr/bin/env python3

"""
Keysight AWG instruments.

.. This file is a part of MAHOS project, which is released under the 3-Clause BSD license.
.. See included LICENSE file or https://github.com/ToyotaCRDL/mahos/blob/main/LICENSE for details.

This currently exposes the following classes for Keysight M8190A.

- :class:`Keysight_M8190A_Core`: a plain SCPI wrapper without MAHOS-server dependency.
  It can be used from standalone scripts.
- :class:`Keysight_M8190A`: the MAHOS :class:`Instrument <mahos.inst.instrument.Instrument>`
  exposing :class:`AWGInterface <mahos.inst.awg_interface.AWGInterface>` APIs.
- :class:`MockSCPI`: hardware-less SCPI transport used with conf ``mock: true``.

"""

from __future__ import annotations

import logging
import time
import typing as T
from dataclasses import dataclass

import numpy as np

from mahos.inst.instrument import Instrument
from mahos.inst.awg_file import load_sequence, load_waveforms
from mahos.inst.awg.common import (
    expand_digital,
    norm_trigger_type,
    parse_amplitudes,
    unknown_keys,
)
from mahos.msgs import param_msgs as P
from mahos.msgs.inst.awg_msgs import TriggerType, AWGSegment, AWGStep, DigitalTiming
from mahos.util.unit import dBm_to_Vpeak, Vpeak_to_dBm
from mahos.util.conf import ConfAccessorMixin
from mahos.util.param import ParamAccessor
from mahos.util.file_transport import SharedFileTransport
import mahos.util.validation as V


@dataclass(frozen=True)
class DACMode:
    """Waveform output (DAC) mode parameters of the M8190A (direct modes only).

    :ivar scpi: parameter of ``:TRACe:DWIDth``.
    :ivar option: instrument option enabling this mode.
    :ivar dac_bits: DAC resolution in bits.
    :ivar vector: memory vector size (segment granularity) in samples.
    :ivar marker_granularity: sample marker width granularity in samples. The high width
        of a sample marker pulse is rounded up to a multiple of this, counted from the
        rising edge (the falling edge is extended by up to ``marker_granularity - 1``).
    :ivar marker_min_gap: minimum low gap between sample marker pulses in samples,
        applied at every sample rate.
    :ivar max_rate: maximum sample rate in Hz.
    :ivar memory_standard: memory per channel in samples (standard).
    :ivar memory_02g: memory per channel in samples (option -02G).

    """

    scpi: str
    option: str
    dac_bits: int
    vector: int
    marker_granularity: int
    marker_min_gap: int
    max_rate: float
    memory_standard: int
    memory_02g: int


DAC_MODES = {
    "precision": DACMode("WPR", "14B", 14, 48, 40, 96, 8e9, 128 * 1024**2, 1536 * 1024**2),
    "speed": DACMode("WSP", "12G", 12, 64, 48, 128, 12e9, 128 * 1024**2, 2048 * 1024**2),
}


def select_dac_mode(requested: str | None, options: T.Iterable[str]) -> str:
    """Select the DAC mode name from the requested one and the installed options.

    If `requested` is None, the mode of the only installed DAC option is selected;
    "precision" is selected if both -14B and -12G are installed.

    :raises ValueError: if the requested mode is unknown or its option is not installed,
        or if no DAC option is installed.

    """

    options = set(options)
    if requested is not None:
        name = requested.lower()
        if name not in DAC_MODES:
            raise ValueError(f"dac_mode must be one of {list(DAC_MODES)}: {requested}")
        if DAC_MODES[name].option not in options:
            raise ValueError(f"dac_mode {name} requires option -{DAC_MODES[name].option}")
        return name
    available = [name for name, mode in DAC_MODES.items() if mode.option in options]
    if not available:
        opts = [m.option for m in DAC_MODES.values()]
        raise ValueError(f"no DAC mode option ({opts}) found in installed options {options}")
    return available[0]  # DAC_MODES lists "precision" first


#: Output routes and their amplitude range in Vpp (:OUTPut:ROUTe).
ROUTE_AMPLITUDE_VPP = {"dac": (0.35, 0.7), "dc": (0.15, 1.0), "ac": (0.1, 2.0)}

MIN_SAMPLE_RATE = 125e6
#: minimum segment length in memory vectors.
MIN_SEGMENT_VECTORS = 5
#: linear playtime requirement in memory vectors.
LINEAR_PLAYTIME_VECTORS = 257
MAX_LOOPS = 2**32 - 1
MAX_SEGMENTS = 512 * 1024
MAX_STEPS = 512 * 1024 - 1
#: SCPI restricts one transfer to 999999999 bytes.
MAX_TRANSFER_BYTES = 999_999_999

ADVANCE_MODES = {"auto": 0, "conditional": 1, "repeat": 2, "single": 3}

SEQ_STATE_IDLE = 0
SEQ_STATE_WAIT_TRIGGER = 1
SEQ_STATE_RUNNING = 2
SEQ_STATE_WAIT_ADVANCE = 3


def quantize_analog(analog: np.ndarray, dac_bits: int) -> np.ndarray:
    """Quantize full-scale fraction [-1, +1] floats to signed DAC codes (int32)."""

    a = np.asarray(analog, dtype=np.float64)
    if not np.isfinite(a).all():
        raise ValueError("Analog waveform contains infinite value")
    if (np.abs(a) > 1.0).any():
        raise ValueError("Analog waveform contains over-range value (abs(analog) > 1)")
    full_scale = 2 ** (dac_bits - 1) - 1
    return np.round(a * full_scale).astype(np.int32)


def pack_samples(
    analog: np.ndarray,
    sample_marker: np.ndarray | None = None,
    sync_marker: np.ndarray | None = None,
    dac_bits: int = 14,
) -> np.ndarray:
    """Pack analog samples and markers into M8190A int16 direct-mode words.

    The DAC code occupies the most significant `dac_bits` bits, bit 1 is the sync
    marker (SYNM), and bit 0 is the sample marker (SMPM). In speed mode (12 bits),
    bits 2 and 3 are don't-care (zero here).

    """

    codes = quantize_analog(analog, dac_bits)
    words = (codes << (16 - dac_bits)) & 0xFFFF
    for bit, track in ((1, sync_marker), (0, sample_marker)):
        if track is None:
            continue
        track = np.asarray(track, dtype=bool)
        if track.shape != codes.shape:
            raise ValueError(f"marker length {track.shape} != analog length {codes.shape}")
        words |= track.astype(np.int32) << bit
    return words.astype(np.uint16).view(np.int16)


def unpack_samples(
    data: np.ndarray, dac_bits: int = 14
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Inverse of :func:`pack_samples` (for tests and debugging).

    :returns: (analog full-scale fraction, sample marker, sync marker).

    """

    d = np.asarray(data).astype(np.int16)
    u = d.view(np.uint16)
    sample_marker = (u & 1).astype(bool)
    sync_marker = ((u >> 1) & 1).astype(bool)
    codes = d.astype(np.int32) >> (16 - dac_bits)
    analog = codes.astype(np.float64) / (2 ** (dac_bits - 1) - 1)
    return analog, sample_marker, sync_marker


def _edges(track: np.ndarray) -> np.ndarray:
    return np.flatnonzero(track[1:] != track[:-1]) + 1


def sync_marker_effect(track: np.ndarray, vector: int) -> tuple[np.ndarray, int, bool]:
    """Emulate sync marker output, which only uses the first sample of each memory vector.

    :param track: requested marker track whose length is a multiple of `vector`.
    :returns: (effective track, largest edge delay in samples, whether any pulse is lost).

    """

    track = np.asarray(track, dtype=bool)
    if track.size % vector:
        raise ValueError(f"track length {track.size} is not a multiple of vector {vector}")
    effective = np.repeat(track[::vector], vector)
    edges = _edges(track)
    if edges.size == 0:
        return effective, 0, False
    delays = (-edges) % vector
    lost = _edges(effective).size != edges.size
    return effective, int(delays.max()), bool(lost)


def check_sample_marker(track: np.ndarray, min_gap: int, granularity: int) -> tuple[list, int]:
    """Check sample marker track against hardware constraints.

    Rising edges are sample-exact, but each high width is rounded up to `granularity`
    and interior low gaps shorter than `min_gap` may merge pulses.

    :returns: (list of (start, length) of violating low gaps, largest falling-edge
        extension in samples).

    """

    track = np.asarray(track, dtype=bool)
    if track.size == 0:
        return [], 0
    bounds = np.concatenate(([0], _edges(track), [track.size]))
    violations = []
    max_ext = 0
    for i, (b, e) in enumerate(zip(bounds[:-1], bounds[1:])):
        length = int(e - b)
        if track[b]:
            max_ext = max(max_ext, (-length) % granularity)
        elif 0 < i < len(bounds) - 2 and length < min_gap:
            violations.append((int(b), length))
    return violations, max_ext


def marker_edge_runs(track: np.ndarray) -> tuple[int, int, bool]:
    """Return (leading low samples, trailing low samples, all low) of a marker track."""

    track = np.asarray(track, dtype=bool)
    if not track.any():
        return track.size, track.size, True
    return int(np.argmax(track)), int(np.argmax(track[::-1])), False


def check_boundary_gaps(
    edges: list[tuple[int, int, bool, int]],
    steps: list[tuple[int, int]],
    repeat: bool,
    min_gap: int,
) -> list[tuple[int, int]]:
    """Check sample marker low gaps spanning segment boundaries.

    Gaps inside a segment are checked by :func:`check_sample_marker`; this function checks
    the gaps formed by the trailing low run of one segment replay and the leading low run
    of the next one (including replays of the same segment and the wrap-around).

    :param edges: per segment (leading low, trailing low, all low, n_samples).
    :param steps: played steps as (segment index, replays).
    :param repeat: the sequence is replayed back-to-back (check the wrap-around).
    :returns: list of (step index, gap length) shorter than `min_gap`.

    """

    violations = []
    current = None  # low run after the last high sample (None: no high sample yet)
    for _ in range(2 if repeat else 1):
        for i, (seg, reps) in enumerate(steps):
            lead, trail, all_low, n = edges[seg]
            if all_low:
                if current is not None:
                    current += n * reps
                continue
            for _ in range(min(reps, 2)):
                if current is not None and 0 < current + lead < min_gap:
                    violations.append((i, current + lead))
                current = trail
    return sorted(set(violations))


@dataclass
class SequenceEntry:
    """One data entry of the M8190A sequence table.

    :ivar segment_id: memory segment id (1-based).
    :ivar segment_loops: segment loop count.
    :ivar segment_advance: segment advancement mode (key of ADVANCE_MODES).
    :ivar marker_enable: enable markers of this entry.

    """

    segment_id: int
    segment_loops: int = 1
    segment_advance: str = "auto"
    marker_enable: bool = True


def encode_sequence_table(
    entries: list[SequenceEntry], sequence_loops: int = 1, sequence_advance: str = "auto"
) -> np.ndarray:
    """Encode data entries forming one sequence into ``:STABle:DATA`` uint32 words.

    The first entry carries the init-sequence marker and sequence loop count;
    the last entry carries the end-sequence marker.

    """

    if not entries:
        raise ValueError("sequence must contain at least one entry")
    if not (1 <= sequence_loops <= MAX_LOOPS):
        raise ValueError(f"sequence_loops out of range: {sequence_loops}")
    words = np.zeros((len(entries), 6), dtype=np.uint32)
    for i, e in enumerate(entries):
        if not (1 <= e.segment_loops <= MAX_LOOPS):
            raise ValueError(f"segment_loops out of range: {e.segment_loops}")
        if not (1 <= e.segment_id <= MAX_SEGMENTS):
            raise ValueError(f"segment_id out of range: {e.segment_id}")
        control = ADVANCE_MODES[sequence_advance] << 20
        control |= ADVANCE_MODES[e.segment_advance] << 16
        if e.marker_enable:
            control |= 1 << 24
        if i == 0:
            control |= 1 << 28
        if i == len(entries) - 1:
            control |= 1 << 30
        words[i] = (
            control,
            sequence_loops if i == 0 else 0,
            e.segment_loops,
            e.segment_id,
            0,
            0xFFFFFFFF,
        )
    return words.ravel()


def check_linear_playtime(
    segment_lengths: list[int], entries: list[SequenceEntry], min_samples: int
) -> list[str]:
    """Conservatively check the linear playtime requirement.

    Segments are assumed to be placed in memory in the order of `segment_lengths`
    (segment id ``i`` at index ``i - 1``). Consecutive entries form one linear group
    if the next segment directly follows the previous one in memory and the
    previous entry is not looped. Every group except the last must play at least
    `min_samples`, unless it contains a non-auto (self-satisfying) entry.

    :returns: list of violation messages (empty if OK).

    """

    groups: list[list[int]] = []
    for i, e in enumerate(entries):
        if groups:
            prev = entries[groups[-1][-1]]
            if e.segment_id == prev.segment_id + 1 and prev.segment_loops == 1:
                groups[-1].append(i)
                continue
        groups.append([i])

    messages = []
    for group in groups[:-1]:
        if any(entries[i].segment_advance != "auto" for i in group):
            continue
        playtime = sum(
            segment_lengths[entries[i].segment_id - 1] * entries[i].segment_loops for i in group
        )
        if playtime < min_samples:
            messages.append(
                f"steps {group[0]}..{group[-1]} play {playtime} samples linearly, "
                f"shorter than {min_samples}"
            )
    return messages


def ieee_block(payload: bytes) -> bytes:
    """Make IEEE 488.2 definite length block."""

    n = str(len(payload))
    return f"#{len(n)}{n}".encode() + payload


class MockSCPI(object):
    """Hardware-less SCPI transport emulating a subset of M8190A queries.

    Every written command is recorded in ``commands``; binary block writes are
    recorded in ``blocks`` as (command prefix, payload bytes).

    """

    def __init__(self, options: str = "002,14B,12G,SEQ,AMP"):
        self.options = options
        self.commands: list[str] = []
        self.blocks: list[tuple[str, bytes]] = []
        self.state: dict[str, str] = {}

    def write(self, cmd: str):
        self.commands.append(cmd)
        head, _, value = cmd.partition(" ")
        self.state[head.upper()] = value

    def write_raw(self, data: bytes):
        i = data.index(b"#")
        prefix = data[:i].decode()
        ndigits = int(data[i + 1 : i + 2])
        n = int(data[i + 2 : i + 2 + ndigits])
        start = i + 2 + ndigits
        self.blocks.append((prefix.strip(), bytes(data[start : start + n])))
        self.commands.append(prefix.strip() + " <block>")

    def query(self, cmd: str) -> str:
        c = cmd.strip().upper()
        if c == "*IDN?":
            return "Keysight Technologies,M8190A,MOCK,0.0"
        if c == "*OPT?":
            return self.options
        if c == "*OPC?":
            return "1"
        if c.startswith(":SYST:ERR?"):
            return '0,"No error"'
        if c.endswith(":SEQ:STAT?"):
            return "0"
        return self.state.get(c.rstrip("?"), "0")

    def clear(self):
        pass

    def close(self):
        pass


class Keysight_M8190A_Core(object):
    """Standalone SCPI wrapper for the Keysight M8190A AWG.

    Channel indices in this class are 0-based (SCPI channel suffix is ``index + 1``).

    :param resource: VISA resource string, e.g. ``TCPIP0::localhost::hislip0::INSTR``.
        The M8190A firmware (AgM8190Firmware) must be running.
    :param transport: (optional) object with ``write``, ``write_raw``, ``query`` methods
        used instead of a pyvisa resource (e.g. :class:`MockSCPI`).
    :param timeout_ms: VISA timeout in milliseconds.
    :param logger: logger object (std logging style). Defaults to module logger.

    """

    def __init__(
        self,
        resource: str | None = None,
        transport=None,
        timeout_ms: int = 60_000,
        logger=None,
    ):
        self.resource = resource
        self.timeout_ms = timeout_ms
        self.logger = logger or logging.getLogger(__name__)
        self._inst: T.Any = transport

    def open(self):
        """Open the VISA resource (idempotent)."""

        if self._inst is None:
            if not self.resource:
                raise ValueError("resource is required")
            import pyvisa

            rm = pyvisa.ResourceManager()
            self._inst: T.Any = rm.open_resource(self.resource)
            self._inst.timeout = self.timeout_ms
            self._inst.write_termination = "\n"
            self._inst.read_termination = "\n"
            self._inst.clear()
        self.logger.info(f"Opened M8190A: {self.query('*IDN?')}")
        self.write(":FORM:BORD SWAP")
        return self

    def close(self):
        if self._inst is not None:
            try:
                self._inst.close()
            except Exception:
                self.logger.exception("Exception while closing M8190A resource.")
            self._inst = None

    def _require(self):
        if self._inst is None:
            raise RuntimeError("instrument is not opened. call open() first.")
        return self._inst

    def write(self, cmd: str):
        self._require().write(cmd)

    def query(self, cmd: str) -> str:
        return self._require().query(cmd).strip()

    def write_block(self, prefix: str, payload: bytes):
        """Write a command followed by an IEEE definite length block."""

        self._require().write_raw(prefix.encode() + ieee_block(payload) + b"\n")

    def options(self) -> set[str]:
        """Installed options (``*OPT?``) without dashes, upper-cased."""

        ret = self.query("*OPT?").strip('"')
        return {o.strip().lstrip("-").upper() for o in ret.split(",") if o.strip()}

    def drain_errors(self, max_count: int = 64) -> list[str]:
        """Read and return all errors in the error queue."""

        errors = []
        for _ in range(max_count):
            ret = self.query(":SYST:ERR?")
            try:
                code = int(ret.split(",")[0])
            except ValueError:
                errors.append(ret)
                break
            if code == 0:
                break
            errors.append(ret)
        return errors

    def opc(self) -> bool:
        return self.query("*OPC?") == "1"

    # Configuration

    def abort(self, channels: T.Iterable[int]):
        for ch in channels:
            self.write(f":ABOR{ch + 1}")

    def set_coupling(self, on: bool):
        self.write(f":INST:COUP:STAT {int(bool(on))}")

    def set_reference(self, source: str, freq: float | None = None):
        """Set reference clock source: ``"int"``, ``"axi"``, or ``"ext"``."""

        src = {"int": "INT", "internal": "INT", "axi": "AXI", "ext": "EXT", "external": "EXT"}
        key = V.check_str(source, "reference source").lower()
        if key not in src:
            raise ValueError(f"unsupported reference source: {source}")
        self.write(f":ROSC:SOUR {src[key]}")
        if src[key] == "EXT" and freq is not None:
            self.write(f":ROSC:FREQ {float(freq):.6e}")

    def set_dac_mode(self, ch: int, mode: DACMode):
        self.write(f":TRAC{ch + 1}:DWID {mode.scpi}")

    def set_sample_rate(self, rate: float, channels: T.Iterable[int] = (0,)) -> float:
        """Select internal sample clock for `channels`, set the rate, and return actual rate."""

        for ch in channels:
            self.write(f":FREQ:RAST:SOUR{ch + 1} INT")
        self.write(f":FREQ:RAST {float(rate):.12e}")
        return float(self.query(":FREQ:RAST?"))

    def configure_output(self, ch: int, route: str, amplitude_vpp: float):
        """Select output route, set amplitude, and enable the output."""

        self.write(f":OUTP{ch + 1}:ROUT {route.upper()}")
        self.set_amplitude(ch, route, amplitude_vpp)
        self.write(f":OUTP{ch + 1} 1")

    def set_amplitude(self, ch: int, route: str, amplitude_vpp: float):
        self.write(f":{route.upper()}{ch + 1}:VOLT:AMPL {float(amplitude_vpp):.6f}")

    def output_off(self, ch: int):
        self.write(f":OUTP{ch + 1} 0")

    def set_marker_levels(self, ch: int, kind: str, low: float, high: float):
        kind = {"sample": "SAMP", "sync": "SYNC"}[kind]
        self.write(f":MARK{ch + 1}:{kind}:VOLT:LOW {float(low):.4f}")
        self.write(f":MARK{ch + 1}:{kind}:VOLT:HIGH {float(high):.4f}")

    def configure_trigger(
        self,
        ch: int,
        continuous: bool,
        hardware: bool,
        slope: str = "POS",
        level: float | None = None,
        impedance: str | None = None,
        advance_source: str = "TRIG",
    ):
        """Set trigger mode of a channel.

        :param continuous: continuous mode (True) or triggered mode (False).
        :param hardware: enable hardware trigger / advancement inputs.

        """

        c = ch + 1
        self.write(f":INIT:CONT{c}:ENAB SELF")
        self.write(f":INIT:GATE{c}:STAT 0")
        self.write(f":INIT:CONT{c}:STAT {int(bool(continuous))}")
        self.write(f":TRIG:BEG{c}:HWD {int(not hardware)}")
        self.write(f":TRIG:ADV{c}:HWD {int(not hardware)}")
        self.write(f":TRIG:ENAB{c}:HWD 1")
        if hardware:
            self.write(":ARM:TRIG:SOUR EXT")
            self.write(f":ARM:TRIG:SLOP {slope}")
            if level is not None:
                self.write(f":ARM:TRIG:LEV {float(level):.4f}")
            if impedance is not None:
                self.write(f":ARM:TRIG:IMP {impedance}")
            self.write(f":TRIG:SOUR:ADV {advance_source}")

    def clear_memory(self, ch: int):
        """Delete all segments and reset the sequence table of a channel."""

        self.write(f":TRAC{ch + 1}:DEL:ALL")
        self.write(f":STAB{ch + 1}:RES")

    def upload_segment(self, ch: int, segment_id: int, words: np.ndarray, chunk_samples: int):
        """Define a segment and upload int16 words in chunks of `chunk_samples`."""

        c = ch + 1
        data = np.ascontiguousarray(words, dtype="<i2")
        self.write(f":TRAC{c}:DEF {segment_id},{data.size}")
        for offset in range(0, data.size, chunk_samples):
            chunk = data[offset : offset + chunk_samples]
            self.write_block(f":TRAC{c}:DATA {segment_id},{offset},", chunk.tobytes())

    def write_sequence_table(self, ch: int, words: np.ndarray, start_index: int = 0):
        """Write ``:STABle:DATA`` uint32 words and select sequence mode."""

        c = ch + 1
        data = np.ascontiguousarray(words, dtype="<u4")
        self.write_block(f":STAB{c}:DATA {start_index},", data.tobytes())
        self.write(f":STAB{c}:SEQ:SEL {start_index}")
        self.write(f":STAB{c}:DYN 0")
        self.write(f":FUNC{c}:MODE STS")

    def select_arbitrary(self, ch: int, segment_id: int, loops: int, marker: bool = True):
        """Select a single segment in arbitrary mode."""

        c = ch + 1
        self.write(f":TRAC{c}:SEL {segment_id}")
        self.write(f":TRAC{c}:COUN {loops}")
        self.write(f":TRAC{c}:ADV AUTO")
        self.write(f":TRAC{c}:MARK {int(bool(marker))}")
        self.write(f":FUNC{c}:MODE ARB")

    # Run control

    def start(self, ch: int):
        self.write(f":INIT:IMM{ch + 1}")

    def begin(self, ch: int):
        """Software start (trigger) event."""

        self.write(f":TRIG:BEG{ch + 1}")

    def advance(self, ch: int):
        """Software advancement event."""

        self.write(f":TRIG:ADV{ch + 1}")

    def sequencer_state(self, ch: int) -> tuple[int, int]:
        """Return (execution state, current sequence table index) of ``:STAB:SEQ:STAT?``."""

        v = int(self.query(f":STAB{ch + 1}:SEQ:STAT?"))
        return (v >> 19) & 0b11, v & ((1 << 19) - 1)


@dataclass(frozen=True)
class MarkerRoute:
    """Physical routing of a named digital output.

    :ivar channel: 0-based physical channel index.
    :ivar kind: "sample" (sample marker) or "sync" (sync marker).

    """

    channel: int
    kind: str


class Keysight_M8190A(Instrument, ConfAccessorMixin):
    """MAHOS Instrument for the Keysight M8190A AWG.

    Analog channel indices are 0-based (channel 0 is the front-panel channel 1).
    Each channel provides two digital outputs: the sample marker and the sync marker.
    The sample marker has sample-exact rising edges, but the high width of each pulse is
    rounded up to a multiple of 40 samples in precision mode or 48 in speed mode, counted
    from the rising edge (so the falling edge may be extended by up to 39 / 47 samples)
    in every segment, looped or not, and at every sample rate.
    Low gaps shorter than the minimum gap (96 / 128 samples, Table 6-2 of the User's Guide)
    are rejected at every sample rate. The minimum gap is reported as ``min_duration`` by
    ``get("digital_timing", sample_rate)``.
    The sync marker only uses the first sample of each memory vector
    (48 / 64 samples), so its edges may be delayed; the largest delay is reported by
    ``get("waveform_info")`` and logged as a warning.

    Waveforms are played in sequence mode (requires option -SEQ). Without -SEQ, flat
    waveforms are played in arbitrary mode and ``"sequence"`` is not available.
    When both channels are used, channels are coupled and programmed with the same
    sequence table. A channel used only for markers plays zero analog samples.

    In ``"sequence"``, a step with ``trigger=True`` waits for an event before starting.
    For the first step, the sequence is started in triggered mode by a start event;
    for the other steps, the previous table entry uses the "Repeat" advancement mode,
    which holds its last analog sample until an advancement event; the marker outputs
    (sample and sync) go low while waiting (verified on hardware). The trigger-to-output delay
    is deterministic up to the sync clock period (one memory vector).
    ``TriggerType.IMMEDIATE`` cannot be used with such steps, and the other types require
    at least one of them. If the first step does not wait, the sequence runs
    continuously from ``start()``.

    Segment lengths must be multiples of the memory vector (48 / 64 samples) and at
    least 5 vectors. Flat waveforms must additionally be at least ``flat_min_vectors``
    vectors. Sequences are checked against the linear playtime requirement
    (257 vectors of ascending memory addresses).

    :param resource: VISA resource string, e.g. ``TCPIP0::localhost::hislip0::INSTR``.
    :type resource: str
    :param mock: (default: False) use :class:`MockSCPI` instead of a VISA resource.
    :type mock: bool
    :param mock_options: (default: "002,14B,12G,SEQ,AMP") ``*OPT?`` response of
        :class:`MockSCPI`.
    :type mock_options: str
    :param timeout_ms: (default: 60000) VISA timeout in milliseconds.
    :type timeout_ms: int
    :param dac_mode: (optional) "precision" (14 bit, option -14B) or "speed" (12 bit,
        option -12G). If omitted, the mode of the installed option is selected
        ("precision" if both are installed).
    :type dac_mode: str
    :param route: (default: "dac") output path: "dac", "dc", or "ac".
        "dc" and "ac" require option -AMP.
    :type route: str
    :param amplitude_mV: (default: minimum of route) output amplitude, zero-to-peak
        (half of the Vpp set on the instrument). A number applies to every analog
        channel; a mapping sets values by channel index.
    :type amplitude_mV: float | dict[int, float]
    :param amp_limit_mV: (default: maximum of route) software cap for amplitude_mV.
    :type amp_limit_mV: float
    :param reference_source: (optional) reference clock source: "int", "axi", or "ext".
        If omitted, the current setting is kept.
    :type reference_source: str
    :param reference_freq: (default: 10e6) external reference frequency in Hz.
    :type reference_freq: float
    :param trigger_level: (default: 1.0) trigger input threshold in volts.
    :type trigger_level: float
    :param trigger_impedance: (default: "HIGH") trigger input impedance: "LOW" or "HIGH".
    :type trigger_impedance: str
    :param advance_source: (default: "TRIG") hardware advancement event source for
        sequence steps with ``trigger=True`` (except the first step, which is started by
        the trigger input): "TRIG", "EVEN", or "INT".
    :type advance_source: str
    :param markers: mapping marker name to a route with ``channel`` (0-based) and
        ``type`` ("sample" or "sync"). The default is
        ``{"laser": {"channel": 0, "type": "sample"},
        "trigger": {"channel": 1, "type": "sample"}}``
        (the trigger uses the channel 0 sync marker on single-channel instruments).
    :type markers: dict[str, dict]
    :param marker_low: (optional) low level of the used marker outputs in volts.
    :type marker_low: float
    :param marker_high: (optional) high level of the used marker outputs in volts.
    :type marker_high: float
    :param digital_rate_divisor: (default: 1) digital update rate reported by
        ``get_digital_timing()`` is sample rate / this value.
    :type digital_rate_divisor: int
    :param flat_min_vectors: (default: 257) minimum length of flat waveforms in memory
        vectors. The default satisfies the linear playtime requirement by itself.
    :type flat_min_vectors: int
    :param strict_linear_playtime: (default: True) reject sequences violating the linear
        playtime requirement. If False, only a warning is logged.
    :type strict_linear_playtime: bool
    :param transfer_chunk_samples: (default: 16777216) maximum samples per
        ``:TRACe:DATA`` transfer. Rounded down to a multiple of the memory vector.
    :type transfer_chunk_samples: int
    :param load_impedance: (default: 50.0) load impedance in Ohm used for
        dBm <-> voltage conversion.
    :type load_impedance: float
    :param file_transport_dir: (optional) reader-side directory for HDF5 waveform and
        sequence transport.
    :type file_transport_dir: str

    Standard API

    - ``configure(params, label)`` with labels ``"waveforms"``, ``"waveforms_file"``,
      ``"sequence"``, and ``"sequence_file"``
      (see :class:`AWGInterface <mahos.inst.awg_interface.AWGInterface>`).
      ``n_runs`` must be None for ``TriggerType.SOFTWARE`` and ``HARDWARE_*``
      (each trigger replays the pattern once; the number of accepted triggers is unlimited).
      ``trigger_level`` (optional) overrides conf["trigger_level"].
    - ``start()``, ``stop()``, ``reset()``, ``shutdown()``.
    - ``set("trigger")``: advancement event if the sequencer is running or waiting for
      advancement in a sequence with waiting steps, otherwise start event.
      ``set("advance")``: advancement event.
      ``set("amplitude", (channel, mV))``, ``set("power", (channel, dBm))``.
    - ``get("opc")``, ``get("status")``, ``get("info")``, ``get("sample_rate")``,
      ``get("waveform_info")``, ``get("finished")``, ``get("length")``,
      ``get("offsets")``, ``get("power")``, ``get("bounds")``, ``get("digital_timing")``.

    Sample marker behavior measured on hardware (speed mode only, 2026-12):

    - The high width is rounded up to a multiple of 48 samples counted from the rising
      edge (independent of the pulse position) in non-looped segments too, with the same
      48 samples at 1, 0.5, and 0.25 GS/s. Table 6-3 of the User's Guide states this only
      for looped segments, and shrinking below 1 GS/s.
    - The low time needed to separate two pulses (after the extension) was 48 samples at
      >= 1 GS/s, 24 at 0.75 GS/s, and 25 at 0.5 GS/s, so the worst-case programmed gap
      (47 + 48 = 95 samples) is within the minimum gap of 128 samples.
    - At 0.25 GS/s, a programmed gap of 1 sample still separated the pulses, but the
      edges moved (about 64 ns of low time). Gaps of >= 128 samples behave as programmed.
    - Precision mode is not measured; its values (40 and 96 samples) follow the manual.

    When both channels are used, they are coupled and share one sequencer: software
    start and advancement events are sent once, to the first channel (verified on
    hardware: sending them to both channels duplicates the event).

    """

    def __init__(self, name: str, conf: dict | None = None, prefix: str | None = None):
        Instrument.__init__(self, name, conf=conf, prefix=prefix)

        self._mock = self._conf_bool("mock", False)
        transport = MockSCPI(self._conf_str("mock_options", "002,14B,12G,SEQ,AMP"))
        if not self._mock:
            transport = None
            self.check_required_conf(["resource"])
        self._core = Keysight_M8190A_Core(
            resource=self.conf.get("resource"),
            transport=transport,
            timeout_ms=int(self._conf_pos_int("timeout_ms", 60_000)),
            logger=self.logger,
        )

        requested_mode = self._conf_str("dac_mode") if "dac_mode" in self.conf else None
        self.route = self._conf_str("route", "dac").lower()
        if self.route not in ROUTE_AMPLITUDE_VPP:
            raise ValueError(f"route must be one of {list(ROUTE_AMPLITUDE_VPP)}: {self.route}")
        vpp_min, vpp_max = ROUTE_AMPLITUDE_VPP[self.route]
        self.amp_min_mV = vpp_min * 1e3 / 2
        self.amp_limit_mV = min(
            self._conf_pos_num("amp_limit_mV", vpp_max * 1e3 / 2), vpp_max * 1e3 / 2
        )
        if self.amp_limit_mV < self.amp_min_mV:
            raise ValueError(
                f"amp_limit_mV {self.amp_limit_mV} is below route minimum {self.amp_min_mV}"
            )

        self.load_impedance = float(self._conf_pos_num("load_impedance", 50.0))
        self._trigger_conf = {
            "level": self._conf_num("trigger_level", 1.0),
            "impedance": self._conf_str("trigger_impedance", "HIGH").upper(),
            "advance_source": self._conf_str("advance_source", "TRIG").upper(),
        }
        self._marker_levels = (self.conf.get("marker_low"), self.conf.get("marker_high"))
        self.digital_rate_divisor = self._conf_pos_int("digital_rate_divisor", 1)
        self.flat_min_vectors = self._conf_pos_int("flat_min_vectors", LINEAR_PLAYTIME_VECTORS)
        self.strict_linear_playtime = self._conf_bool("strict_linear_playtime", True)
        self._chunk = min(
            self._conf_pos_int("transfer_chunk_samples", 2**24), MAX_TRANSFER_BYTES // 2
        )
        file_transport_dir = self._conf_str("file_transport_dir", "")
        self._file_transport = (
            SharedFileTransport(file_transport_dir) if file_transport_dir else None
        )

        self._core.open()
        try:
            self._setup(requested_mode)
        except Exception:
            self._core.close()
            raise

    def _setup(self, requested_mode: str | None):
        """Query options and initialize the instrument state after opening."""

        self.options = self._core.options()
        self.analog_channels = (0,) if "001" in self.options else (0, 1)
        self.has_sequence_mode = "SEQ" in self.options
        mode_name = select_dac_mode(requested_mode, self.options)
        self.mode = DAC_MODES[mode_name]
        vec = self.mode.vector
        self.chunk_samples = max(vec, self._chunk // vec * vec)
        if self.route in ("dc", "ac") and "AMP" not in self.options:
            raise ValueError(f"route {self.route} requires option -AMP")
        #: memory of each channel (channels have independent memories).
        self.memory_per_channel = (
            self.mode.memory_02g if "02G" in self.options else self.mode.memory_standard
        )
        #: total memory across channels (``memory_samples`` of the AWGInterface bounds).
        self.memory_samples = self.memory_per_channel * len(self.analog_channels)

        if len(self.analog_channels) > 1:
            default_markers = {
                "laser": {"channel": 0, "type": "sample"},
                "trigger": {"channel": 1, "type": "sample"},
            }
        else:
            # single-channel instrument (-001): only one sample marker is available.
            default_markers = {
                "laser": {"channel": 0, "type": "sample"},
                "trigger": {"channel": 0, "type": "sync"},
            }
        raw_markers = self.conf.get("markers", default_markers)
        self.markers = self._parse_marker_routes(raw_markers)

        if self.conf.get("reference_source"):
            self._core.set_reference(
                self._conf_str("reference_source"),
                float(self._conf_pos_num("reference_freq", 10e6)),
            )

        self._active: list[int] = []
        self._trigger_type = TriggerType.IMMEDIATE
        self._n_runs: int | None = None
        self._clear_bookkeeping()
        self._reset()

        amplitudes = parse_amplitudes(
            self.conf.get("amplitude_mV", self.amp_min_mV),
            self.analog_channels,
            default=self.amp_min_mV,
        )
        self.amplitude_mV: dict[int, float] = {}
        for ch, mv in amplitudes.items():
            self._validate_amplitude(mv)
            self.amplitude_mV[ch] = float(mv)

        self.logger.info(
            f"initialized ({'mock' if self._mock else 'visa'}): options {sorted(self.options)}, "
            f"mode {mode_name}, route {self.route}, amplitudes {self.amplitude_mV} mV, "
            f"markers {self.markers}."
        )

    def _parse_marker_routes(self, raw_markers: dict) -> dict[str, MarkerRoute]:
        if not isinstance(raw_markers, dict):
            raise ValueError("markers must be a mapping")
        markers = {}
        for name, value in raw_markers.items():
            if not isinstance(value, dict) or set(value) != {"channel", "type"}:
                raise ValueError(
                    f"marker {name!r} route must contain exactly 'channel' and 'type'"
                )
            ch = int(V.check_nonneg_int(value["channel"], f"marker {name!r} channel"))
            kind = V.check_str(value["type"], f"marker {name!r} type").lower()
            if ch not in self.analog_channels:
                raise ValueError(f"marker {name!r} channel {ch} not in {self.analog_channels}")
            if kind not in ("sample", "sync"):
                raise ValueError(f"marker {name!r} type must be 'sample' or 'sync': {kind}")
            markers[str(name)] = MarkerRoute(ch, kind)
        routes = list(markers.values())
        if len(set(routes)) != len(routes):
            raise ValueError(f"marker routes must be unique: {markers}")
        return markers

    def _validate_amplitude(self, amplitude_mV) -> float:
        mv = float(V.check_num(amplitude_mV, "amplitude_mV"))
        if not (self.amp_min_mV - 1e-9 <= mv <= self.amp_limit_mV + 1e-9):
            raise ValueError(
                f"amplitude {mv} mV is outside {self.amp_min_mV} .. {self.amp_limit_mV} mV "
                f"(route {self.route})"
            )
        return mv

    def _clear_bookkeeping(self):
        self._length = 0
        self._sample_rate = 0.0
        self._offsets: list[int] = []
        self._wave_info: dict = {}
        self._has_wait = False
        self._running = False

    # Waveform building

    def _parse_rate_trigger(self, p: ParamAccessor) -> tuple[float, TriggerType, int | None]:
        rate = float(p.pos_num("rate"))
        if not (MIN_SAMPLE_RATE <= rate <= self.mode.max_rate):
            raise ValueError(
                f"rate {rate} is out of range {MIN_SAMPLE_RATE} .. {self.mode.max_rate}"
            )
        trigger_type = norm_trigger_type(p.get("trigger_type", TriggerType.IMMEDIATE))
        n_runs = p.get("n_runs")
        if n_runs is not None:
            n_runs = int(p.pos_int("n_runs"))
            if n_runs > MAX_LOOPS:
                raise ValueError(f"n_runs too large: {n_runs}")
            if trigger_type != TriggerType.IMMEDIATE:
                raise ValueError(
                    f"n_runs must be None for {trigger_type.name} "
                    "(M8190A cannot limit the number of accepted triggers)"
                )
        return rate, trigger_type, n_runs

    def _check_channels(self, analog: dict) -> list[int]:
        if not isinstance(analog, dict):
            raise ValueError("analog must be a mapping channel -> samples")
        for ch in analog:
            if isinstance(ch, bool) or not isinstance(ch, (int, np.integer)):
                raise ValueError(f"analog channel keys must be integers, got {list(analog)}")
            if ch not in self.analog_channels:
                raise ValueError(f"analog channel {ch} not in {list(self.analog_channels)}")
        return sorted(int(ch) for ch in analog)

    def _active_channels(self, analog_channels: T.Iterable[int]) -> list[int]:
        return sorted(set(analog_channels) | {r.channel for r in self.markers.values()})

    def _build_segment(
        self,
        name: str,
        analog: dict,
        digital: dict | None,
        active: list[int],
        rate: float,
        stats: dict,
    ) -> tuple[int, dict[int, np.ndarray]]:
        """Build packed words for each active channel of one segment.

        :returns: (n_samples, mapping channel -> int16 words).

        """

        self._check_channels(analog)
        arrays = {}
        lengths = set()
        for ch, a in analog.items():
            a = np.asarray(a, dtype=np.float64)
            if a.ndim != 1 or a.size == 0:
                raise ValueError(f"{name}: CH{ch} analog samples must be a non-empty 1-D array")
            arrays[int(ch)] = a
            lengths.add(a.size)
        digital = digital or {}
        if not isinstance(digital, dict):
            raise ValueError(f"{name}: digital must be a mapping")
        unknown = [k for k in digital if k not in self.markers]
        if unknown:
            raise ValueError(
                f"{name}: unknown digital channel(s) {unknown}; configured: {list(self.markers)}"
            )
        if not lengths:
            if not digital:
                raise ValueError(f"{name}: segment has no analog or digital data")
            lengths.add(expand_digital(*next(iter(digital.items())), None).size)
        if len(lengths) != 1:
            raise ValueError(f"{name}: analog channel sample lengths differ: {sorted(lengths)}")
        n = lengths.pop()
        vec = self.mode.vector
        if n % vec or n < MIN_SEGMENT_VECTORS * vec:
            raise ValueError(
                f"{name}: sample count {n} violates segment granularity "
                f"(min {MIN_SEGMENT_VECTORS * vec}, step {vec})"
            )
        tracks = {k: expand_digital(k, v, n) for k, v in digital.items()}

        gap = self.mode.marker_min_gap
        gran = self.mode.marker_granularity
        words = {}
        for ch in active:
            smp = sync = None
            for mname, route in self.markers.items():
                if route.channel != ch or mname not in tracks:
                    continue
                track = tracks[mname]
                if route.kind == "sample":
                    lead, trail, all_low = marker_edge_runs(track)
                    stats["marker_edges"].setdefault(mname, []).append((lead, trail, all_low, n))
                    violations, ext = check_sample_marker(track, gap, gran)
                    if violations:
                        raise ValueError(
                            f"{name}: sample marker {mname!r} has low gaps (start, length) "
                            f"{violations[:5]} shorter than {gap} samples"
                        )
                    stats["sample_marker_max_extension"] = max(
                        stats["sample_marker_max_extension"], ext
                    )
                    smp = track
                else:
                    _, delay, lost = sync_marker_effect(track, vec)
                    stats["sync_marker_max_delay"] = max(stats["sync_marker_max_delay"], delay)
                    if lost:
                        stats["sync_marker_lost_pulse"] = True
                    sync = track
            a = arrays.get(ch, np.zeros(n))
            words[ch] = pack_samples(a, smp, sync, self.mode.dac_bits)
        return n, words

    # Programming

    def _warn_wait_levels(self, step: int, segment: str, held: dict[int, np.ndarray]):
        """Warn about the output levels while waiting for a trigger before `step`.

        Analog outputs hold the last sample of the previous segment, but marker outputs
        go low (both verified on hardware).

        """

        last = {ch: int(w[-1]) & 0xFFFF for ch, w in held.items()}
        analog = [ch for ch, u in last.items() if u >> 2]
        if analog:
            self.logger.warning(
                f"step {step} waits for a trigger while holding the non-zero last analog "
                f"sample of segment {segment!r} on channels {analog}."
            )
        bits = {"sample": 0, "sync": 1}
        markers = [
            mname
            for mname, route in self.markers.items()
            if route.channel in last and (last[route.channel] >> bits[route.kind]) & 1
        ]
        if markers:
            self.logger.warning(
                f"markers {markers} end high in segment {segment!r} but go low while "
                f"step {step} waits for a trigger (marker outputs are not held)."
            )

    def _check_marker_boundaries(
        self,
        stats: dict,
        n_segments: int,
        steps: list[tuple[int, int]],
        repeat: bool,
    ):
        """Check sample marker gaps across segment boundaries (raises ValueError)."""

        gap = self.mode.marker_min_gap
        for mname, edges in stats["marker_edges"].items():
            if len(edges) != n_segments:
                # segments without this marker are all low.
                continue
            violations = check_boundary_gaps(edges, steps, repeat, gap)
            if violations:
                raise ValueError(
                    f"sample marker {mname!r} has low gaps across segment boundaries "
                    f"(step index, length) {violations[:5]} shorter than {gap} samples"
                )

    def _program(
        self,
        segments: list[dict[int, np.ndarray]],
        entries: list[SequenceEntry],
        active: list[int],
        rate: float,
        trigger_type: TriggerType,
        n_runs: int | None,
        trigger_level: float,
        continuous: bool | None = None,
    ) -> bool:
        """Program the instrument.

        :param continuous: continuous mode (True) or triggered mode (False). If None,
            continuous mode is used only for ``TriggerType.IMMEDIATE`` with infinite runs.

        """

        used = sum(len(next(iter(seg.values()))) for seg in segments)
        if used > self.memory_per_channel:
            return self.fail_with(
                f"segments use {used:_d} samples per channel, exceeding channel memory "
                f"{self.memory_per_channel:_d}"
            )

        core = self._core
        self._reset()

        if len(self.analog_channels) > 1:
            core.set_coupling(len(active) > 1)
        for ch in active:
            core.set_dac_mode(ch, self.mode)
        actual = core.set_sample_rate(rate, active)
        if abs(actual - rate) > 1e-6 * rate:
            return self.fail_with(f"sample rate {rate} Hz is not realizable (set: {actual} Hz)")
        for ch in active:
            core.configure_output(ch, self.route, self.amplitude_mV[ch] * 2e-3)
            low, high = self._marker_levels
            if low is not None and high is not None:
                for route in self.markers.values():
                    if route.channel == ch:
                        core.set_marker_levels(ch, route.kind, low, high)

        if continuous is None:
            continuous = trigger_type == TriggerType.IMMEDIATE and n_runs is None
        hardware = trigger_type in (TriggerType.HARDWARE_RISING, TriggerType.HARDWARE_FALLING)
        slope = "NEG" if trigger_type == TriggerType.HARDWARE_FALLING else "POS"
        for ch in active:
            core.configure_trigger(
                ch,
                continuous,
                hardware,
                slope=slope,
                level=trigger_level,
                impedance=self._trigger_conf["impedance"],
                advance_source=self._trigger_conf["advance_source"],
            )

        for ch in active:
            for i, seg in enumerate(segments):
                core.upload_segment(ch, i + 1, seg[ch], self.chunk_samples)

        loops = 1 if n_runs is None else n_runs
        if self.has_sequence_mode:
            table = encode_sequence_table(entries, sequence_loops=loops)
            for ch in active:
                core.write_sequence_table(ch, table)
        else:
            if len(entries) != 1 or entries[0].segment_advance != "auto":
                return self.fail_with("sequence mode requires option -SEQ")
            for ch in active:
                core.select_arbitrary(ch, entries[0].segment_id, loops * entries[0].segment_loops)

        errors = core.drain_errors()
        if errors:
            return self.fail_with(f"instrument reported errors: {errors}")

        self._active = list(active)
        self._trigger_type = trigger_type
        self._n_runs = n_runs
        self._sample_rate = actual
        return True

    def _finish(self, label: str, lengths: list[int], entries: list[SequenceEntry], stats: dict):
        offsets = []
        total = 0
        for e in entries:
            offsets.append(total)
            total += lengths[e.segment_id - 1] * e.segment_loops
        self._length = total
        self._offsets = offsets
        self._has_wait = any(e.segment_advance != "auto" for e in entries)
        rate = self._sample_rate
        self._wave_info = {
            "label": label,
            "n_samples": total,
            "duration": total / rate,
            "sample_rate": rate,
            "trigger_type": self._trigger_type.name,
            "n_runs": self._n_runs,
            "active_channels": list(self._active),
            "n_segments": len(lengths),
            "n_steps": len(entries),
            "markers": {
                k: {"channel": r.channel, "type": r.kind} for k, r in self.markers.items()
            },
            "sample_marker_max_extension": stats["sample_marker_max_extension"],
            "sync_marker_max_delay": stats["sync_marker_max_delay"],
            "sync_marker_max_delay_sec": stats["sync_marker_max_delay"] / rate,
            "sync_marker_lost_pulse": stats["sync_marker_lost_pulse"],
        }
        if stats["sync_marker_max_delay"]:
            self.logger.warning(
                f"sync marker edges are delayed by up to {stats['sync_marker_max_delay']} "
                f"samples ({stats['sync_marker_max_delay'] / rate * 1e9:.2f} ns)."
            )
        if stats["sync_marker_lost_pulse"]:
            self.logger.warning("some sync marker pulses are shorter than a vector and lost.")
        self.logger.info(
            f"configured '{label}': {total:_d} samples ({total / rate * 1e6:.2f} us), "
            f"{len(lengths)} segment(s), {len(entries)} step(s), channels {self._active}."
        )

    @staticmethod
    def _new_stats() -> dict:
        return {
            "marker_edges": {},
            "sample_marker_max_extension": 0,
            "sync_marker_max_delay": 0,
            "sync_marker_lost_pulse": False,
        }

    # Public API: AWGInterface

    def _configure_waveforms(self, params: dict, label: str = "waveforms") -> bool:
        unknown = unknown_keys(
            params, ("analog", "digital", "rate", "trigger_type", "n_runs", "trigger_level")
        )
        if unknown:
            return self.fail_with(f"unknown param(s) for label 'waveforms': {unknown}")
        p = ParamAccessor(params)
        rate, trigger_type, n_runs = self._parse_rate_trigger(p)
        trigger_level = float(p.num("trigger_level", self._trigger_conf["level"]))
        analog = params.get("analog")
        if not isinstance(analog, dict) or not analog:
            return self.fail_with("analog must map one or more channel indices to samples")
        active = self._active_channels(self._check_channels(analog))
        stats = self._new_stats()
        n, words = self._build_segment(
            "waveform", analog, params.get("digital"), active, rate, stats
        )
        min_n = self.flat_min_vectors * self.mode.vector
        if n < min_n:
            return self.fail_with(
                f"sample count {n} violates flat waveform granularity "
                f"(min {min_n}, step {self.mode.vector})"
            )
        repeat = trigger_type == TriggerType.IMMEDIATE and (n_runs is None or n_runs > 1)
        self._check_marker_boundaries(stats, 1, [(0, 1)], repeat)
        entries = [SequenceEntry(1)]
        if not self._program([words], entries, active, rate, trigger_type, n_runs, trigger_level):
            return False
        self._finish(label, [n], entries, stats)
        return True

    def _configure_waveforms_file(self, params: dict) -> bool:
        unknown = unknown_keys(
            params, ("file_name", "rate", "trigger_type", "n_runs", "trigger_level")
        )
        if unknown:
            return self.fail_with(f"unknown param(s) for label 'waveforms_file': {unknown}")
        path = self._resolve_file(params)
        if path is None:
            return False
        analog, digital = load_waveforms(path)
        waveform_params = {k: v for k, v in params.items() if k != "file_name"}
        waveform_params.update(analog=analog, digital=digital)
        return self._configure_waveforms(waveform_params, label="waveforms_file")

    def _resolve_file(self, params: dict) -> str | None:
        if self._file_transport is None:
            self.fail_with("file_transport is not configured")
            return None
        file_name = params.get("file_name")
        try:
            return self._file_transport.resolve(str(file_name))
        except ValueError:
            self.fail_with(f"file_name must be a basename: {file_name!r}")
            return None

    def _configure_sequence_file(self, params: dict) -> bool:
        if not self.has_sequence_mode:
            return self.fail_with("sequence mode requires option -SEQ")
        unknown = unknown_keys(
            params, ("file_name", "rate", "trigger_type", "n_runs", "trigger_level")
        )
        if unknown:
            return self.fail_with(f"unknown param(s) for label 'sequence_file': {unknown}")
        path = self._resolve_file(params)
        if path is None:
            return False
        segments, steps = load_sequence(path)
        seq_params = {k: v for k, v in params.items() if k != "file_name"}
        seq_params.update(segments=segments, steps=steps)
        return self._configure_sequence(seq_params, label="sequence_file")

    def _configure_sequence(self, params: dict, label: str = "sequence") -> bool:
        if not self.has_sequence_mode:
            return self.fail_with("sequence mode requires option -SEQ")
        unknown = unknown_keys(
            params, ("segments", "steps", "rate", "trigger_type", "n_runs", "trigger_level")
        )
        if unknown:
            return self.fail_with(f"unknown param(s) for label {label!r}: {unknown}")
        p = ParamAccessor(params)
        rate, trigger_type, n_runs = self._parse_rate_trigger(p)
        trigger_level = float(p.num("trigger_level", self._trigger_conf["level"]))

        segments = [
            s if isinstance(s, AWGSegment) else AWGSegment(**s) for s in params["segments"]
        ]
        steps = [s if isinstance(s, AWGStep) else AWGStep(**s) for s in params["steps"]]
        if not segments or not steps:
            return self.fail_with("segments and steps must be non-empty")
        if len(segments) > MAX_SEGMENTS or len(steps) > MAX_STEPS:
            return self.fail_with(f"too many segments ({len(segments)}) or steps ({len(steps)})")
        ids = {}
        for i, s in enumerate(segments):
            if s.name in ids:
                return self.fail_with(f"duplicate segment name: {s.name!r}")
            ids[s.name] = i + 1

        entries = []
        waits = []
        for i, st in enumerate(steps):
            if st.segment not in ids:
                return self.fail_with(f"step {i}: unknown segment {st.segment!r}")
            nrep = int(V.check_pos_int(st.Nrep, f"step {i} Nrep"))
            if nrep > MAX_LOOPS:
                return self.fail_with(f"step {i}: Nrep too large: {nrep}")
            if not isinstance(st.trigger, (bool, np.bool_)):
                return self.fail_with(f"step {i}: trigger must be bool, got {st.trigger!r}")
            waits.append(bool(st.trigger))
            entries.append(SequenceEntry(ids[st.segment], nrep))
        if trigger_type == TriggerType.IMMEDIATE and any(waits):
            return self.fail_with("steps with trigger=True require a non-IMMEDIATE trigger_type")
        if trigger_type != TriggerType.IMMEDIATE and not any(waits):
            return self.fail_with(
                f"trigger_type {trigger_type.name} requires at least one step with trigger=True"
            )
        # wait before step i: the previous entry holds its last sample until advancement.
        for i in range(1, len(steps)):
            if waits[i]:
                entries[i - 1].segment_advance = "repeat"
        start_wait = waits[0]

        analog_channels = set()
        for s in segments:
            analog_channels.update(self._check_channels(s.analog))
        active = self._active_channels(analog_channels)
        stats = self._new_stats()
        built = [
            self._build_segment(s.name, s.analog, s.digital, active, rate, stats) for s in segments
        ]
        lengths = [n for n, _ in built]

        messages = check_linear_playtime(
            lengths, entries, LINEAR_PLAYTIME_VECTORS * self.mode.vector
        )
        if messages:
            msg = "linear playtime requirement violated: " + "; ".join(messages[:5])
            if self.strict_linear_playtime:
                return self.fail_with(msg)
            self.logger.warning(msg)

        for i in range(1, len(steps)):
            if waits[i]:
                self._warn_wait_levels(
                    i, steps[i - 1].segment, built[entries[i - 1].segment_id - 1][1]
                )

        # segments without a marker are all low: fill the missing entries.
        for mname, edges in stats["marker_edges"].items():
            if len(edges) != len(segments):
                filled = {}
                present = iter(edges)
                for i, s in enumerate(segments):
                    if mname in (s.digital or {}):
                        filled[i] = next(present)
                    else:
                        filled[i] = (lengths[i], lengths[i], True, lengths[i])
                stats["marker_edges"][mname] = [filled[i] for i in range(len(segments))]
        repeat = not start_wait and (n_runs is None or n_runs > 1)
        self._check_marker_boundaries(
            stats,
            len(segments),
            [(e.segment_id - 1, e.segment_loops) for e in entries],
            repeat,
        )

        words = [w for _, w in built]
        if not self._program(
            words,
            entries,
            active,
            rate,
            trigger_type,
            n_runs,
            trigger_level,
            continuous=not start_wait and n_runs is None,
        ):
            return False
        self._finish(label, lengths, entries, stats)
        return True

    def _reset(self):
        """Abort output, delete segments, and reset sequence tables."""

        try:
            self._core.abort(self.analog_channels)
            for ch in self.analog_channels:
                self._core.clear_memory(ch)
        finally:
            self._active = []
            self._clear_bookkeeping()

    # Standard API

    def close_resources(self):
        if getattr(self, "_core", None) is not None:
            self._core.close()

    def configure(self, params: dict, label: str = "") -> bool:
        if self.is_closed():
            return False
        params = P.unwrap(params) if params is not None else {}
        try:
            if label == "waveforms":
                return self._configure_waveforms(params)
            elif label == "waveforms_file":
                return self._configure_waveforms_file(params)
            elif label == "sequence":
                return self._configure_sequence(params)
            elif label == "sequence_file":
                return self._configure_sequence_file(params)
            else:
                return self.fail_with(f"unknown configure() label: {label!r}")
        except Exception:
            self.logger.exception(f"error in configure(label={label!r}).")
            return False

    def start(self, label: str = "") -> bool:
        if self.is_closed():
            return False
        if not self._active:
            return self.fail_with("not configured; call configure() before start().")
        try:
            # coupled channels are started together.
            self._core.start(self._active[0])
            if self._trigger_type == TriggerType.IMMEDIATE and self._n_runs is not None:
                self._core.begin(self._active[0])
            self._running = True
            return True
        except Exception:
            self.logger.exception("error in start().")
            return False

    def stop(self, label: str = "") -> bool:
        if self.is_closed():
            return False
        try:
            self._core.abort(self._active or self.analog_channels)
            self._running = False
            return True
        except Exception:
            self.logger.exception("error in stop().")
            return False

    def reset(self, label: str = "") -> bool:
        if self.is_closed():
            return False
        try:
            self._reset()
            return True
        except Exception:
            self.logger.exception("error in reset().")
            return False

    def shutdown(self) -> bool:
        """Safe stop for power-off: abort, clear memory, disable outputs, and close."""

        try:
            if not self._closed:
                self._reset()
                for ch in self.analog_channels:
                    self._core.output_off(ch)
        except Exception:
            self.logger.exception("error while stopping during shutdown().")
        self.close()
        self.logger.info("shutdown complete.")
        return True

    def _trigger(self) -> bool:
        if not self._active:
            return self.fail_with("not configured")
        # coupled channels share one sequencer: an event sent to one channel applies to
        # both, so each event is sent once (sending it per channel duplicates it).
        ch = self._active[0]
        if self.has_sequence_mode:
            state, _ = self._core.sequencer_state(ch)
            if state in (SEQ_STATE_RUNNING, SEQ_STATE_WAIT_ADVANCE) and self._has_wait:
                self._core.advance(ch)
                return True
        self._core.begin(ch)
        return True

    def set(self, key: str, value=None, label: str = "") -> bool:
        if self.is_closed():
            return False
        key = key.lower()
        try:
            if key == "trigger":
                return self._trigger()
            elif key == "advance":
                if not self._active:
                    return self.fail_with("not configured")
                self._core.advance(self._active[0])  # once for coupled channels
                return True
            elif key == "amplitude":
                if not isinstance(value, (tuple, list)) or len(value) != 2:
                    return self.fail_with("amplitude value must be (channel, amplitude_mV)")
                channel = int(value[0])
                if channel not in self.analog_channels:
                    return self.fail_with(
                        f"invalid analog channel {channel}; "
                        f"available: {list(self.analog_channels)}"
                    )
                try:
                    mv = self._validate_amplitude(value[1])
                except ValueError as e:
                    return self.fail_with(str(e))
                self.amplitude_mV[channel] = mv
                if channel in self._active:
                    self._core.set_amplitude(channel, self.route, mv * 2e-3)
                return True
            elif key == "power":
                if not isinstance(value, (tuple, list)) or len(value) != 2:
                    return self.fail_with("power value must be (channel, power_dBm)")
                channel, power = int(value[0]), float(value[1])
                mv = 1e3 * dBm_to_Vpeak(power, self.load_impedance)
                return self.set("amplitude", (channel, mv))
            else:
                return self.fail_with(f"unknown set() key: {key!r}")
        except Exception:
            self.logger.exception(f"error in set({key!r}).")
            return False

    def _get_digital_timing(self, sample_rate: float) -> DigitalTiming:
        """Digital timing at `sample_rate`: the sample marker minimum gap bounds durations."""

        min_duration = self.mode.marker_min_gap / sample_rate
        return DigitalTiming(sample_rate / self.digital_rate_divisor, min_duration)

    def _get_bounds(self) -> dict:
        vec = self.mode.vector
        return {
            "analog_channels": self.analog_channels,
            "sample_rate": (MIN_SAMPLE_RATE, self.mode.max_rate),
            "amplitude_mV": (self.amp_min_mV, self.amp_limit_mV),
            "power_dBm": Vpeak_to_dBm(self.amp_limit_mV / 1e3, self.load_impedance),
            "load_impedance": self.load_impedance,
            "memory_samples": self.memory_samples,
            "memory_per_channel": self.memory_per_channel,
            "granularity": (self.flat_min_vectors * vec, vec),
            "digital_lines": {
                k: {"channel": r.channel, "type": r.kind} for k, r in self.markers.items()
            },
            "trigger_types": [t.name for t in TriggerType],
            "has_sequence_mode": self.has_sequence_mode,
            "file_transport": self._file_transport is not None,
            "segment_granularity": (MIN_SEGMENT_VECTORS * vec, vec),
            "linear_playtime_samples": LINEAR_PLAYTIME_VECTORS * vec,
            "max_segments": MAX_SEGMENTS,
            "max_steps": MAX_STEPS,
            "max_loops": MAX_LOOPS,
        }

    def _get_status(self) -> dict:
        status = {"running": self._running, "active_channels": list(self._active)}
        if self.has_sequence_mode and self._active:
            state, index = self._core.sequencer_state(self._active[0])
            status.update(sequencer_state=state, sequence_index=index)
        return status

    def _get_finished(self) -> bool:
        if not self._running:
            return True
        if not self.has_sequence_mode:
            # arbitrary mode does not report sequencer state; only continuous never finishes.
            return False
        state, _ = self._core.sequencer_state(self._active[0])
        return state in (SEQ_STATE_IDLE, SEQ_STATE_WAIT_TRIGGER)

    def get(self, key: str, args=None, label: str = ""):
        if self.is_closed():
            return None
        key = key.lower()
        try:
            if key == "opc":
                if args:
                    time.sleep(float(args))
                return self._core.opc()
            elif key == "status":
                return self._get_status()
            elif key == "info":
                return {
                    "idn": self._core.query("*IDN?"),
                    "options": sorted(self.options),
                    "analog_channels": self.analog_channels,
                    "has_sequence_mode": self.has_sequence_mode,
                    "memory_samples": self.memory_samples,
                    "memory_per_channel": self.memory_per_channel,
                }
            elif key == "sample_rate":
                return float(self._sample_rate)
            elif key == "waveform_info":
                return dict(self._wave_info)
            elif key == "finished":
                return self._get_finished()
            elif key == "length":
                return int(self._length)
            elif key == "offsets":
                return list(self._offsets)
            elif key == "power":
                channel = 0 if args is None else int(args)
                if channel not in self.amplitude_mV:
                    self.logger.error(f"invalid analog channel {channel}")
                    return None
                return Vpeak_to_dBm(self.amplitude_mV[channel] / 1e3, self.load_impedance)
            elif key == "bounds":
                return self._get_bounds()
            elif key == "digital_timing":
                return self._get_digital_timing(float(args))
            else:
                self.logger.error(f"unknown get() key: {key!r}")
                return None
        except Exception:
            self.logger.exception(f"error in get({key!r}).")
            return None
