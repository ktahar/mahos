#!/usr/bin/env python3

"""
Tests for mahos.inst.awg.keysight.

.. This file is a part of MAHOS project, which is released under the 3-Clause BSD license.
.. See included LICENSE file or https://github.com/ToyotaCRDL/mahos/blob/main/LICENSE for details.

"""

import numpy as np
import pytest

from mahos.inst.awg_file import save_sequence, save_waveforms
from mahos.inst.awg.keysight import (
    select_dac_mode,
    MockSCPI,
    check_boundary_gaps,
    Keysight_M8190A,
    SequenceEntry,
    check_linear_playtime,
    check_sample_marker,
    encode_sequence_table,
    pack_samples,
    sync_marker_effect,
    unpack_samples,
)
from mahos.msgs.inst.awg_msgs import AWGSegment, AWGStep, TriggerType

VEC = 48  # precision mode memory vector
FLAT = 257 * VEC


def make_awg(**conf):
    c = {"mock": True}
    c.update(conf)
    return Keysight_M8190A("awg", c)


@pytest.fixture
def awg():
    inst = make_awg()
    yield inst
    inst.close()


def uploaded(inst, ch: int, segment_id: int) -> np.ndarray:
    """Concatenate uploaded words of a segment from MockSCPI blocks."""

    prefix = f":TRAC{ch + 1}:DATA {segment_id},"
    chunks = [
        np.frombuffer(payload, dtype="<i2")
        for cmd, payload in inst._core._inst.blocks
        if cmd.startswith(prefix)
    ]
    return np.concatenate(chunks)


def sequence_table(inst, ch: int) -> np.ndarray:
    blocks = [p for cmd, p in inst._core._inst.blocks if cmd.startswith(f":STAB{ch + 1}:DATA")]
    return np.frombuffer(blocks[-1], dtype="<u4").reshape(-1, 6)


def commands(inst) -> list[str]:
    return inst._core._inst.commands


def waveform_params(n=FLAT, **overrides):
    params = {
        "analog": {0: np.zeros(n)},
        "digital": {},
        "rate": 8e9,
        "trigger_type": TriggerType.IMMEDIATE,
        "n_runs": None,
    }
    params.update(overrides)
    return params


@pytest.mark.parametrize("dac_bits", [14, 12])
def test_pack_samples_roundtrip(dac_bits):
    analog = np.array([-1.0, -0.5, 0.0, 0.5, 1.0])
    smp = np.array([False, True, False, True, False])
    sync = np.array([True, False, False, True, True])

    packed = pack_samples(analog, smp, sync, dac_bits)
    restored, smp2, sync2 = unpack_samples(packed, dac_bits)

    assert packed.dtype == np.int16
    np.testing.assert_array_equal(smp2, smp)
    np.testing.assert_array_equal(sync2, sync)
    np.testing.assert_allclose(restored, analog, atol=1.0 / 2 ** (dac_bits - 1))
    full = 2 ** (dac_bits - 1) - 1
    assert int(packed[-1]) >> (16 - dac_bits) == full
    assert int(packed[0]) >> (16 - dac_bits) == -full


def test_pack_samples_rejects_over_range():
    with pytest.raises(ValueError):
        pack_samples(np.array([1.1]))


def test_sync_marker_effect():
    track = np.zeros(4 * VEC, dtype=bool)
    track[VEC + 5 : 3 * VEC] = True
    effective, delay, lost = sync_marker_effect(track, VEC)
    assert delay == VEC - 5
    assert not lost
    assert effective[2 * VEC] and not effective[2 * VEC - 1]

    track = np.zeros(4 * VEC, dtype=bool)
    track[VEC + 5 : VEC + 10] = True
    _, _, lost = sync_marker_effect(track, VEC)
    assert lost

    _, delay, _ = sync_marker_effect(np.repeat([False, True], 2 * VEC), VEC)
    assert delay == 0


def test_check_sample_marker():
    track = np.repeat([False, True, False, True, False], [10, 50, 96, 40, 10])
    violations, ext = check_sample_marker(track, min_gap=96, granularity=40)
    assert violations == []
    assert ext == 30  # 50 -> 80

    track = np.repeat([False, True, False, True], [10, 40, 95, 40])
    violations, _ = check_sample_marker(track, min_gap=96, granularity=40)
    assert violations == [(50, 95)]


def test_encode_sequence_table():
    entries = [SequenceEntry(1, 2), SequenceEntry(2, 1, "conditional", marker_enable=False)]
    words = encode_sequence_table(entries, sequence_loops=5).reshape(-1, 6)

    assert words[0, 0] == (1 << 28) | (1 << 24)
    assert list(words[0, 1:]) == [5, 2, 1, 0, 0xFFFFFFFF]
    assert words[1, 0] == (1 << 30) | (1 << 16)
    assert list(words[1, 1:4]) == [0, 1, 2]


def test_check_linear_playtime():
    min_n = 257 * VEC
    small, big = 130 * VEC, 300 * VEC
    lengths = [small, small, big, small]

    # adjacent small segments in front of a big one, last group exempt.
    entries = [SequenceEntry(1), SequenceEntry(2), SequenceEntry(3), SequenceEntry(4)]
    assert check_linear_playtime(lengths, entries, min_n) == []
    # loop count multiplies the playtime.
    assert check_linear_playtime(lengths, [SequenceEntry(1, 2), SequenceEntry(3)], min_n) == []
    # non-adjacent small segment.
    msgs = check_linear_playtime(lengths, [SequenceEntry(4), SequenceEntry(1, 2)], min_n)
    assert len(msgs) == 1
    # conditional small segment satisfies the requirement by itself.
    entries = [SequenceEntry(4, 1, "conditional"), SequenceEntry(1, 2)]
    assert check_linear_playtime(lengths, entries, min_n) == []


def test_configure_immediate_waveform_and_lifecycle(awg):
    n = FLAT
    laser = [(False, 100), (True, 3000), (False, n - 3100)]
    trigger = [(True, 200), (False, n - 200)]
    analog = 0.5 * np.sin(np.arange(n) / 10)
    assert awg.configure(
        waveform_params(analog={0: analog}, digital={"laser": laser, "trigger": trigger}),
        "waveforms",
    )

    cmds = commands(awg)
    assert ":INST:COUP:STAT 1" in cmds  # trigger marker is on channel 1
    assert ":INIT:CONT1:STAT 1" in cmds and ":INIT:CONT2:STAT 1" in cmds
    assert ":TRAC1:DWID WPR" in cmds
    assert f":TRAC1:DEF 1,{n}" in cmds and f":TRAC2:DEF 1,{n}" in cmds
    assert ":FUNC1:MODE STS" in cmds
    assert ":DAC1:VOLT:AMPL 0.350000" in cmds

    a0, smp0, _ = unpack_samples(uploaded(awg, 0, 1))
    a1, smp1, _ = unpack_samples(uploaded(awg, 1, 1))
    np.testing.assert_allclose(a0, analog, atol=1e-3)
    np.testing.assert_array_equal(a1, 0.0)
    assert smp0.sum() == 3000 and smp0[100]
    assert smp1.sum() == 200 and smp1[0]

    table = sequence_table(awg, 0)
    assert table.shape == (1, 6)
    assert table[0, 1] == 1  # sequence loops

    assert awg.get("length") == n
    assert awg.get("offsets") == [0]
    assert awg.get("sample_rate") == 8e9
    info = awg.get("waveform_info")
    assert info["sample_marker_max_extension"] == 0  # 3000 and 200 are multiples of 40
    assert info["sync_marker_max_delay"] == 0

    assert awg.start()
    assert cmds[-1] == ":INIT:IMM1"
    assert awg.stop()
    assert awg.get("finished")


def test_configure_finite_immediate_runs(awg):
    assert awg.configure(waveform_params(n_runs=3), "waveforms")
    cmds = commands(awg)
    assert ":INIT:CONT1:STAT 0" in cmds
    assert ":TRIG:BEG1:HWD 1" in cmds
    assert sequence_table(awg, 0)[0, 1] == 3
    assert awg.start()
    assert cmds[-2:] == [":INIT:IMM1", ":TRIG:BEG1"]


@pytest.mark.parametrize(
    "trigger_type, slope",
    [
        (TriggerType.SOFTWARE, None),
        (TriggerType.HARDWARE_RISING, "POS"),
        (TriggerType.HARDWARE_FALLING, "NEG"),
    ],
)
def test_configure_triggered_modes(awg, trigger_type, slope):
    assert awg.configure(waveform_params(trigger_type=trigger_type), "waveforms")
    cmds = commands(awg)
    assert ":INIT:CONT1:STAT 0" in cmds
    assert (f":TRIG:BEG1:HWD {int(slope is None)}") in cmds
    if slope is not None:
        assert f":ARM:TRIG:SLOP {slope}" in cmds
    assert awg.start()
    assert awg.set("trigger")
    # coupled channels: one start event (sending one per channel duplicates it).
    assert cmds[-2:] == [":INIT:IMM1", ":TRIG:BEG1"]

    assert not awg.configure(waveform_params(trigger_type=trigger_type, n_runs=2), "waveforms")


@pytest.mark.parametrize(
    "overrides",
    [
        {"n": FLAT - VEC},  # below flat minimum
        {"n": FLAT + 1},  # not a vector multiple
        {"rate": 100e6},
        {"rate": 9e9},
        {"analog": {2: np.zeros(FLAT)}},
        {"digital": {"unknown": [(False, FLAT)]}},
        {"digital": {"laser": [(True, 40), (False, 95), (True, 40), (False, FLAT - 175)]}},
        {"analog": {0: np.full(FLAT, 1.5)}},
        {"extra": 1},
    ],
)
def test_configure_waveforms_rejects_invalid_inputs(awg, overrides):
    n = overrides.pop("n", FLAT)
    params = waveform_params(n=n)
    params.update(overrides)
    assert not awg.configure(params, "waveforms")


def test_sync_marker_route_reports_delay():
    inst = make_awg(
        markers={
            "laser": {"channel": 0, "type": "sample"},
            "trigger": {"channel": 0, "type": "sync"},
        }
    )
    try:
        trigger = [(False, 10), (True, 2 * VEC), (False, FLAT - 10 - 2 * VEC)]
        assert inst.configure(waveform_params(digital={"trigger": trigger}), "waveforms")
        assert ":INST:COUP:STAT 0" in commands(inst)
        assert not any(c.startswith(":TRAC2:DEF") for c in commands(inst))
        info = inst.get("waveform_info")
        assert info["sync_marker_max_delay"] == VEC - 10
        assert info["active_channels"] == [0]
        _, _, sync = unpack_samples(uploaded(inst, 0, 1))
        assert sync[10]
    finally:
        inst.close()


def test_configure_sequence(awg):
    small, big = 130 * VEC, 300 * VEC
    segments = [
        AWGSegment("a", {0: np.zeros(small)}, {"laser": [(True, small)]}),
        AWGSegment("b", {0: np.full(small, 0.1)}),
        AWGSegment("c", {0: np.zeros(big)}),
    ]
    steps = [AWGStep("a"), AWGStep("b"), AWGStep("c", Nrep=4), AWGStep("c")]
    params = {"segments": segments, "steps": steps, "rate": 8e9}
    assert awg.configure(params, "sequence")

    table = sequence_table(awg, 0)
    assert table.shape == (4, 6)
    assert list(table[:, 3]) == [1, 2, 3, 3]
    assert list(table[:, 2]) == [1, 1, 4, 1]
    assert all((table[:, 0] >> 16) & 0xF == 0)  # auto
    assert ":INIT:CONT1:STAT 1" in commands(awg)
    assert awg.get("offsets") == [0, small, 2 * small, 2 * small + 4 * big]
    assert awg.get("length") == 2 * small + 5 * big


def test_configure_sequence_wait_steps(awg, capsys):
    n = 130 * VEC
    segments = [
        AWGSegment("a", {0: np.zeros(n)}, {"laser": [(True, n - 2 * VEC), (False, 2 * VEC)]}),
        AWGSegment("b", {0: np.zeros(n)}, {"laser": [(True, n)]}),
    ]
    # wait before step 1 and 2: entries 0 and 1 hold their last sample (Repeat).
    steps = [AWGStep("a"), AWGStep("b", Nrep=2, trigger=True), AWGStep("a", trigger=True)]
    params = {"segments": segments, "steps": steps, "rate": 8e9, "trigger_type": "SOFTWARE"}
    capsys.readouterr()
    assert awg.configure(params, "sequence")
    table = sequence_table(awg, 0)
    assert list((table[:, 0] >> 16) & 0xF) == [2, 2, 0]
    assert list(table[:, 2]) == [1, 2, 1]
    # first step does not wait: continuous mode.
    assert ":INIT:CONT1:STAT 1" in commands(awg)
    # only segment "b" ends with the laser high, which goes low while waiting.
    out = capsys.readouterr().out.splitlines()
    low = [line for line in out if "go low" in line]
    assert len(low) == 1 and "step 2" in low[0] and "'laser'" in low[0]
    assert not [line for line in out if "analog" in line and "waits" in line]

    # trigger() while running a sequence with waiting steps -> advancement event.
    awg._core._inst.query = lambda cmd: str(2 << 19) if "SEQ:STAT" in cmd else "0"
    assert awg.start()
    assert awg.set("trigger")
    cmds = commands(awg)
    assert cmds[-1] == ":TRIG:ADV1" and ":TRIG:ADV2" not in cmds
    assert awg.set("advance")
    assert commands(awg)[-2:] == [":TRIG:ADV1", ":TRIG:ADV1"]


def test_configure_sequence_first_step_wait(awg):
    n = 130 * VEC
    segments = [AWGSegment("a", {0: np.zeros(n)}), AWGSegment("b", {0: np.zeros(n)})]
    steps = [AWGStep("a", trigger=True), AWGStep("b", trigger=True)]
    params = {
        "segments": segments,
        "steps": steps,
        "rate": 8e9,
        "trigger_type": TriggerType.HARDWARE_RISING,
    }
    assert awg.configure(params, "sequence")
    cmds = commands(awg)
    assert ":INIT:CONT1:STAT 0" in cmds and ":TRIG:ADV1:HWD 0" in cmds
    table = sequence_table(awg, 0)
    assert list((table[:, 0] >> 16) & 0xF) == [2, 0]

    # trigger() while waiting for the start trigger -> start event.
    awg._core._inst.query = lambda cmd: str(1 << 19) if "SEQ:STAT" in cmd else "0"
    assert awg.start()
    assert awg.set("trigger")
    cmds = commands(awg)
    assert cmds[-1] == ":TRIG:BEG1" and ":TRIG:BEG2" not in cmds


def test_configure_sequence_rejects_invalid(awg):
    small = 130 * VEC
    segs = [AWGSegment("a", {0: np.zeros(small)}), AWGSegment("b", {0: np.zeros(small)})]
    base = {"rate": 8e9}

    # linear playtime violation: b then a (not adjacent)
    params = dict(base, segments=segs, steps=[AWGStep("b"), AWGStep("a"), AWGStep("b")])
    assert not awg.configure(params, "sequence")
    inst = make_awg(strict_linear_playtime=False)
    try:
        assert inst.configure(params, "sequence")
    finally:
        inst.close()

    for steps in (
        [AWGStep("x")],
        [AWGStep("a", Nrep=0)],
        [AWGStep("a", trigger="yes")],  # type: ignore[arg-type]
        [AWGStep("a"), AWGStep("b", trigger=True)],  # IMMEDIATE with a waiting step
    ):
        assert not awg.configure(dict(base, segments=segs, steps=steps), "sequence")
    # non-IMMEDIATE without waiting steps
    steps = [AWGStep("a"), AWGStep("b")]
    params = dict(base, segments=segs, steps=steps, trigger_type="SOFTWARE")
    assert not awg.configure(params, "sequence")
    dup = [AWGSegment("a", {0: np.zeros(small)})] * 2
    assert not awg.configure(dict(base, segments=dup, steps=[AWGStep("a")]), "sequence")
    short = [AWGSegment("a", {0: np.zeros(4 * VEC)})]
    assert not awg.configure(dict(base, segments=short, steps=[AWGStep("a")]), "sequence")


def test_without_sequence_option_uses_arbitrary_mode():
    inst = make_awg(mock_options="002,14B")
    try:
        assert not inst.get("bounds")["has_sequence_mode"]
        assert inst.configure(waveform_params(n_runs=2), "waveforms")
        cmds = commands(inst)
        assert ":FUNC1:MODE ARB" in cmds and ":TRAC1:COUN 2" in cmds
        seg = [AWGSegment("a", {0: np.zeros(FLAT)})]
        params = {"segments": seg, "steps": [AWGStep("a")], "rate": 8e9}
        assert not inst.configure(params, "sequence")
    finally:
        inst.close()


def test_init_rejects_unavailable_options():
    with pytest.raises(ValueError):
        make_awg(mock_options="002,12G,SEQ", dac_mode="precision")  # requires 14B
    with pytest.raises(ValueError):
        make_awg(mock_options="002,14B,SEQ", route="ac")
    inst = make_awg(
        mock_options="001,14B,SEQ", markers={"laser": {"channel": 0, "type": "sample"}}
    )
    assert inst.get("bounds")["analog_channels"] == (0,)
    inst.close()


def test_amplitude_bounds(awg):
    assert awg.get("bounds")["amplitude_mV"] == (175.0, 350.0)
    assert awg.set("amplitude", (0, 200))
    assert not awg.set("amplitude", (0, 100))
    assert not awg.set("amplitude", (0, 400))
    assert not awg.set("amplitude", (2, 200))
    assert awg.configure(waveform_params(), "waveforms")
    assert ":DAC1:VOLT:AMPL 0.400000" in commands(awg)


def test_configure_waveforms_file(tmp_path):
    inst = make_awg(file_transport_dir=str(tmp_path))
    try:
        path = tmp_path / "waveforms.h5"
        laser = [(False, 96), (True, 480), (False, FLAT - 576)]
        save_waveforms(str(path), {0: np.zeros(FLAT)}, {"laser": laser})
        params = {"file_name": path.name, "rate": 8e9, "trigger_type": TriggerType.SOFTWARE}
        assert inst.configure(params, "waveforms_file")
        assert inst.get("waveform_info")["label"] == "waveforms_file"
        _, smp, _ = unpack_samples(uploaded(inst, 0, 1))
        np.testing.assert_array_equal(smp, np.repeat([False, True, False], [96, 480, FLAT - 576]))
        assert not inst.configure({"file_name": "../waveforms.h5", "rate": 8e9}, "waveforms_file")
    finally:
        inst.close()


def test_configure_sequence_file(tmp_path):
    inst = make_awg(file_transport_dir=str(tmp_path))
    try:
        n = 130 * VEC
        segments = [
            AWGSegment("a", {0: np.zeros(n)}, {"laser": [(True, VEC * 4), (False, n - VEC * 4)]}),
            AWGSegment("b", {0: np.full(n, 0.1)}),
        ]
        steps = [AWGStep("a"), AWGStep("b", Nrep=3, trigger=True)]
        path = tmp_path / "sequence.h5"
        save_sequence(str(path), segments, steps)
        params = {"file_name": path.name, "rate": 8e9, "trigger_type": TriggerType.SOFTWARE}
        assert inst.configure(params, "sequence_file")
        assert inst.get("waveform_info")["label"] == "sequence_file"
        table = sequence_table(inst, 0)
        assert list(table[:, 2]) == [1, 3]
        assert list((table[:, 0] >> 16) & 0xF) == [2, 0]
        _, smp, _ = unpack_samples(uploaded(inst, 0, 1))
        assert smp[: VEC * 4].all() and not smp[VEC * 4 :].any()

        bad = {"file_name": "../sequence.h5", "rate": 8e9, "trigger_type": "SOFTWARE"}
        assert not inst.configure(bad, "sequence_file")
        # a flat waveform file is not a sequence file.
        save_waveforms(str(tmp_path / "flat.h5"), {0: np.zeros(FLAT)}, {})
        assert not inst.configure({"file_name": "flat.h5", "rate": 8e9}, "sequence_file")
    finally:
        inst.close()


def test_bounds_and_digital_timing(awg):
    bounds = awg.get("bounds")
    assert bounds["analog_channels"] == (0, 1)
    assert bounds["sample_rate"] == (125e6, 8e9)
    assert bounds["granularity"] == (FLAT, VEC)
    assert bounds["segment_granularity"] == (5 * VEC, VEC)
    assert bounds["linear_playtime_samples"] == FLAT
    # total across the two channels (each channel has its own 128M memory).
    assert bounds["memory_samples"] == 2 * 128 * 1024**2
    assert bounds["memory_per_channel"] == 128 * 1024**2
    assert bounds["has_sequence_mode"]
    assert bounds["digital_lines"] == {
        "laser": {"channel": 0, "type": "sample"},
        "trigger": {"channel": 1, "type": "sample"},
    }
    assert "digital_min_duration" not in bounds
    assert awg.get("digital_timing", 8e9) == (8e9, pytest.approx(96 / 8e9))
    # the minimum gap is 96 samples at every rate.
    assert awg.get("digital_timing", 0.5e9) == (0.5e9, pytest.approx(96 / 0.5e9))
    assert awg.get("digital_timing", 0.125e9) == (0.125e9, pytest.approx(96 / 0.125e9))


def test_check_boundary_gaps():
    # edges: (leading low, trailing low, all low, n)
    edges = [(0, 30, False, 240), (30, 0, False, 240), (240, 240, True, 240)]
    assert check_boundary_gaps(edges, [(0, 1), (1, 1)], False, 96) == [(1, 60)]
    # an all-low segment in between extends the gap.
    assert check_boundary_gaps(edges, [(0, 1), (2, 1), (1, 1)], False, 96) == []
    # replays of a segment and the wrap-around.
    assert check_boundary_gaps([(30, 30, False, 240)], [(0, 3)], False, 96) == [(0, 60)]
    assert check_boundary_gaps([(30, 30, False, 240)], [(0, 1)], False, 96) == []
    assert check_boundary_gaps([(30, 30, False, 240)], [(0, 1)], True, 96) == [(0, 60)]


def test_sample_marker_gaps_across_boundaries(awg):
    n = FLAT  # each segment satisfies the linear playtime by itself
    segments = [
        AWGSegment("a", {0: np.zeros(n)}, {"laser": [(True, n - 30), (False, 30)]}),
        AWGSegment("b", {0: np.zeros(n)}, {"laser": [(False, 30), (True, n - 30)]}),
        AWGSegment("c", {0: np.zeros(n)}),
    ]
    params = {"segments": segments, "rate": 8e9}
    assert not awg.configure(dict(params, steps=[AWGStep("a"), AWGStep("b")]), "sequence")
    steps = [AWGStep("a"), AWGStep("c"), AWGStep("b")]
    assert awg.configure(dict(params, steps=steps), "sequence")

    # flat waveform: the wrap-around gap matters only when replayed back-to-back.
    laser = [(False, 30), (True, FLAT - 60), (False, 30)]
    flat = waveform_params(digital={"laser": laser})
    assert not awg.configure(flat, "waveforms")
    assert not awg.configure(dict(flat, n_runs=2), "waveforms")
    assert awg.configure(dict(flat, n_runs=1), "waveforms")
    assert awg.configure(dict(flat, trigger_type=TriggerType.SOFTWARE), "waveforms")


def test_configure_sequence_finite_runs(awg):
    n = 130 * VEC
    segments = [AWGSegment("a", {0: np.zeros(n)}), AWGSegment("b", {0: np.zeros(n)})]
    params = {"segments": segments, "steps": [AWGStep("a"), AWGStep("b")], "rate": 8e9}
    assert awg.configure(dict(params, n_runs=3), "sequence")
    assert ":INIT:CONT1:STAT 0" in commands(awg)
    table = sequence_table(awg, 0)
    assert table[0, 1] == 3  # sequence loops (first entry)
    assert awg.start()
    assert commands(awg)[-1].startswith(":TRIG:BEG")


def test_single_channel_default_markers():
    inst = make_awg(mock_options="001,14B,SEQ")
    try:
        assert inst.get("bounds")["analog_channels"] == (0,)
        assert inst.get("bounds")["digital_lines"]["trigger"] == {"channel": 0, "type": "sync"}
    finally:
        inst.close()


def test_init_failure_closes_session(monkeypatch):
    closed = []
    monkeypatch.setattr(MockSCPI, "close", lambda self: closed.append(True))
    with pytest.raises(ValueError):
        make_awg(dac_mode="speed", mock_options="002,14B")
    assert closed


def test_memory_per_channel_limit(awg):
    awg.memory_per_channel = 2 * FLAT
    assert awg.configure(waveform_params(n=2 * FLAT), "waveforms")
    assert not awg.configure(waveform_params(n=2 * FLAT + VEC), "waveforms")
    segments = [AWGSegment("a", {0: np.zeros(FLAT)}), AWGSegment("b", {0: np.zeros(FLAT + VEC)})]
    params = {"segments": segments, "steps": [AWGStep("a"), AWGStep("b")], "rate": 8e9}
    assert not awg.configure(params, "sequence")


def test_single_channel_memory():
    inst = make_awg(mock_options="001,14B,SEQ")
    try:
        bounds = inst.get("bounds")
        assert bounds["memory_samples"] == bounds["memory_per_channel"] == 128 * 1024**2
    finally:
        inst.close()


def test_select_dac_mode():
    assert select_dac_mode(None, ["002", "14B", "SEQ"]) == "precision"
    assert select_dac_mode(None, ["002", "12G", "SEQ"]) == "speed"
    assert select_dac_mode(None, ["002", "14B", "12G"]) == "precision"
    assert select_dac_mode("Speed", ["002", "14B", "12G"]) == "speed"
    with pytest.raises(ValueError, match="requires option -14B"):
        select_dac_mode("precision", ["002", "12G"])
    with pytest.raises(ValueError, match="must be one of"):
        select_dac_mode("fast", ["002", "12G"])
    with pytest.raises(ValueError, match="no DAC mode option"):
        select_dac_mode(None, ["002", "SEQ"])


def test_speed_only_instrument_selects_speed_mode():
    inst = make_awg(mock_options="002,12G,SEQ")
    try:
        bounds = inst.get("bounds")
        assert bounds["granularity"] == (257 * 64, 64)
        assert bounds["segment_granularity"] == (5 * 64, 64)
        assert bounds["sample_rate"] == (125e6, 12e9)
        assert inst.get("digital_timing", 12e9).min_duration == pytest.approx(128 / 12e9)
        n = 257 * 64
        assert inst.configure(waveform_params(n=n, rate=12e9), "waveforms")
        assert ":TRAC1:DWID WSP" in commands(inst)
    finally:
        inst.close()


@pytest.mark.parametrize("rate", [8e9, 0.5e9, 0.25e9])
def test_sample_marker_extension_independent_of_rate(awg, rate):
    # measured on hardware: widths round up to the granularity (40 in precision mode)
    # counted from the rising edge, at every rate.
    laser = [(False, 1000), (True, 41), (False, FLAT - 1041)]
    assert awg.configure(waveform_params(digital={"laser": laser}, rate=rate), "waveforms")
    assert awg.get("waveform_info")["sample_marker_max_extension"] == 39


def test_configure_sequence_warns_held_analog(awg, capsys):
    n = 130 * VEC
    segments = [AWGSegment("a", {0: 0.5 * np.ones(n)}), AWGSegment("b", {0: np.zeros(n)})]
    steps = [AWGStep("a"), AWGStep("b", trigger=True)]
    params = {"segments": segments, "steps": steps, "rate": 8e9, "trigger_type": "SOFTWARE"}
    capsys.readouterr()
    assert awg.configure(params, "sequence")
    out = capsys.readouterr().out.splitlines()
    held = [line for line in out if "non-zero last analog" in line]
    assert len(held) == 1 and "step 1" in held[0] and "[0]" in held[0]
    assert not [line for line in out if "go low" in line]
