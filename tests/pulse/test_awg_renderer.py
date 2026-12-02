#!/usr/bin/env python3

"""
Tests for mahos_dq.meas.awg_renderer.

.. This file is a part of MAHOS project, which is released under the 3-Clause BSD license.
.. See included LICENSE file or https://github.com/ToyotaCRDL/mahos/blob/main/LICENSE for details.

"""

import os

import numpy as np
import pytest

from mahos.inst.awg.keysight import Keysight_M8190A
from mahos.inst.awg_file import load_sequence, load_waveforms
from mahos.msgs.inst.awg_msgs import AWGStep, DigitalTiming, TriggerType
from mahos.msgs.inst.pg_msgs import AnalogChannel as A
from mahos.msgs.inst.pg_msgs import Block, Blocks
from mahos_dq.meas.awg_renderer import AWGRenderer
from mahos_dq.meas.awg_renderer import renderer_kernel as K


class RecordingAWG:
    def __init__(self):
        self.amplitudes = []
        self.waveforms = []
        self.file_waveforms = []
        self.sequences = []
        self.digital_min_duration = None
        self.file_sequences = []
        self.set_amplitude_result = True
        self.configure_result = True

    def get_digital_timing(self, sample_rate):
        return DigitalTiming(sample_rate, self.digital_min_duration)

    def set_amplitude(self, channel, amplitude_mV):
        self.amplitudes.append((channel, amplitude_mV))
        return self.set_amplitude_result

    def configure_waveforms(
        self, analog, digital, rate, trigger_type=TriggerType.IMMEDIATE, n_runs=None
    ):
        self.waveforms.append(
            {
                "analog": analog,
                "digital": digital,
                "rate": rate,
                "trigger_type": trigger_type,
                "n_runs": n_runs,
            }
        )
        return self.configure_result

    def configure_sequence(
        self, segments, steps, rate, trigger_type=TriggerType.IMMEDIATE, n_runs=None
    ):
        self.sequences.append(
            {
                "segments": segments,
                "steps": steps,
                "rate": rate,
                "trigger_type": trigger_type,
                "n_runs": n_runs,
            }
        )
        return self.configure_result

    def configure_sequence_file(
        self, file_name, rate, trigger_type=TriggerType.IMMEDIATE, n_runs=None
    ):
        segments, steps = load_sequence(os.path.join(self.file_transport_dir, file_name))
        self.file_sequences.append(
            {
                "file_name": file_name,
                "segments": segments,
                "steps": steps,
                "rate": rate,
                "trigger_type": trigger_type,
                "n_runs": n_runs,
            }
        )
        return self.configure_result

    def configure_waveforms_file(
        self, file_name, rate, trigger_type=TriggerType.IMMEDIATE, n_runs=None
    ):
        analog, digital = load_waveforms(os.path.join(self.file_transport_dir, file_name))
        self.file_waveforms.append(
            {
                "file_name": file_name,
                "analog": analog,
                "digital": digital,
                "rate": rate,
                "trigger_type": trigger_type,
                "n_runs": n_runs,
            }
        )
        return self.configure_result


def make_bounds(**overrides):
    bounds = {
        "analog_channels": (0, 1),
        "sample_rate": (1.0, 10.0e9),
        "amplitude_mV": (1, 500),
        "load_impedance": 50.0,
        "memory_samples": 1024,
        "granularity": (1, 1),
    }
    bounds.update(overrides)
    return bounds


def test_render_flat_synthesizes_phase_coherent_tone_and_digital_track():
    blocks = Blocks(
        [
            Block(
                "pulse",
                [(("mw", "laser", A("mw_phase", 0.0)), 2), (None, 2)],
            )
        ]
    )
    params = K.RenderParams(
        tones=[K.MWTone("mw", "mw_phase", freq=1.0, power=-10.0)],
        analog_channels=(0,),
        num_logical_mw=1,
    )

    result = K.render_flat(blocks, pg_freq=4.0, rate=8.0, params=params, granularity=(1, 1))

    expected = np.zeros(8)
    expected[:4] = np.sin(2.0 * np.pi * np.arange(4) / 8.0)
    np.testing.assert_allclose(result.analog[0], expected, atol=1e-15)
    np.testing.assert_array_equal(result.digital["laser"], [True] * 4 + [False] * 4)
    assert result.digital_rle()["laser"] == [(True, 4), (False, 4)]
    assert result.rendered_samples == 8
    assert result.actual_samples == 8
    assert result.max_rounding_error_sec == 0.0


def test_render_flat_resets_local_phase_at_each_mw_pulse():
    blocks = Blocks(
        [
            Block(
                "pulses",
                [
                    (("mw", A("mw_phase", 30.0)), 2),
                    (None, 1),
                    (("mw", A("mw_phase", 30.0)), 2),
                ],
            )
        ]
    )
    params = K.RenderParams(
        tones=[K.MWTone("mw", "mw_phase", freq=1.0, power=-10.0)],
        local_phase=True,
    )

    result = K.render_flat(blocks, pg_freq=10.0, rate=10.0, params=params, granularity=(1, 1))

    pulse = np.sin(2.0 * np.pi * np.arange(2) / 10.0 + np.pi / 6.0)
    np.testing.assert_allclose(result.analog[0], [pulse[0], pulse[1], 0.0, *pulse], atol=1e-15)


def test_render_flat_keeps_local_carrier_contiguous_across_blocks_and_phase_changes():
    blocks = Blocks(
        [
            Block("first", [(("mw", A("mw_phase", 0.0)), 2)]),
            Block("second", [(("mw", A("mw_phase", 90.0)), 2)]),
        ]
    )
    params = K.RenderParams(
        tones=[K.MWTone("mw", "mw_phase", freq=1.0, power=-10.0)],
        local_phase=True,
    )

    result = K.render_flat(blocks, pg_freq=8.0, rate=8.0, params=params, granularity=(1, 1))

    expected = np.concatenate(
        (
            np.sin(2.0 * np.pi * np.arange(2) / 8.0),
            np.sin(2.0 * np.pi * np.arange(2, 4) / 8.0 + np.pi / 2.0),
        )
    )
    np.testing.assert_allclose(result.analog[0], expected, atol=1e-15)


def test_render_flat_resets_logical_mw_tones_independently():
    blocks = Blocks(
        [
            Block(
                "two_tones",
                [
                    (("mw", A("mw_phase", 0.0)), 1),
                    (("mw", "mw1", A("mw_phase", 0.0), A("mw1_phase", 0.0)), 2),
                ],
            )
        ]
    )
    params = K.RenderParams(
        tones=[
            K.MWTone("mw", "mw_phase", freq=1.0, power=-10.0, awg_channel=0),
            K.MWTone("mw1", "mw1_phase", freq=1.0, power=-10.0, awg_channel=1),
        ],
        analog_channels=(0, 1),
        num_logical_mw=2,
        local_phase=True,
    )

    result = K.render_flat(blocks, pg_freq=8.0, rate=8.0, params=params, granularity=(1, 1))

    phase = 2.0 * np.pi * np.arange(3) / 8.0
    np.testing.assert_allclose(result.analog[0], np.sin(phase), atol=1e-15)
    np.testing.assert_allclose(result.analog[1], [0.0, 0.0, np.sin(np.pi / 4.0)], atol=1e-15)


def test_render_flat_supports_two_physical_channels_and_logical_mw_channels():
    blocks = Blocks(
        [
            Block(
                "two_tones",
                [
                    (("mw", "mw1", A("mw_phase", 0.0), A("mw1_phase", 90.0)), 4),
                ],
            )
        ]
    )
    params = K.RenderParams(
        tones=[
            K.MWTone("mw", "mw_phase", freq=1.0, power=-10.0, awg_channel=0),
            K.MWTone("mw1", "mw1_phase", freq=1.0, power=-10.0, awg_channel=1),
        ],
        analog_channels=(0, 1),
        num_logical_mw=2,
    )

    result = K.render_flat(blocks, pg_freq=4.0, rate=4.0, params=params, granularity=(1, 1))

    phase = 2.0 * np.pi * np.arange(4) / 4.0
    np.testing.assert_allclose(result.analog[0], np.sin(phase), atol=1e-15)
    np.testing.assert_allclose(result.analog[1], np.sin(phase + np.pi / 2.0), atol=1e-15)
    assert result.amplitude_mV[0] == pytest.approx(100.0)
    assert result.amplitude_mV[1] == pytest.approx(100.0)


def test_render_flat_pads_to_granularity_and_encodes_padding_low():
    blocks = Blocks([Block("digital", [("laser", 2), (None, 2)])])

    result = K.render_flat(
        blocks,
        pg_freq=1.0,
        rate=1.0,
        params=K.RenderParams(tones=[], analog_channels=(1,), num_logical_mw=1),
        granularity=(8, 4),
    )

    assert result.rendered_samples == 4
    assert result.actual_samples == 8
    np.testing.assert_array_equal(result.analog[1], np.zeros(8))
    assert result.digital_rle()["laser"] == [(True, 2), (False, 6)]


def test_render_flat_raises_when_positive_interval_collapses():
    blocks = Blocks([Block("collapse", [("laser", 1), (None, 1)])])

    with pytest.raises(ValueError, match="positive interval collapsed"):
        K.render_flat(
            blocks,
            pg_freq=2.0,
            rate=1.0,
            params=K.RenderParams(tones=[]),
            granularity=(1, 1),
        )


@pytest.mark.parametrize(
    ("blocks", "params", "message"),
    [
        (
            Blocks([Block("unknown", [("mw_i", 1)])]),
            K.RenderParams(tones=[]),
            "unknown channel",
        ),
        (
            Blocks([Block("logical", [("mw1", 1)])]),
            K.RenderParams(
                tones=[K.MWTone("mw1", "mw1_phase", 1.0, -10.0)],
                num_logical_mw=1,
            ),
            "invalid logical MW channels",
        ),
    ],
)
def test_render_flat_rejects_invalid_channels(blocks, params, message):
    with pytest.raises(ValueError, match=message):
        K.render_flat(blocks, pg_freq=2.0, rate=2.0, params=params, granularity=(1, 1))


def test_renderer_renders_and_uploads_two_channels():
    awg = RecordingAWG()
    renderer = AWGRenderer(awg, channels=(1, 0))
    blocks = Blocks(
        [
            Block(
                "pulse",
                [
                    (("mw", "laser", A("mw_phase", 0.0)), 2),
                    (("mw1", "trigger", A("mw1_phase", 90.0)), 2),
                    (None, 4),
                ],
            )
        ]
    )
    tones = [
        K.MWTone("mw", "mw_phase", 1.0, -10.0, awg_channel=0),
        K.MWTone("mw1", "mw1_phase", 2.0, -10.0, awg_channel=1),
    ]

    meta = renderer.render(
        blocks,
        pg_freq=8.0,
        tones=tones,
        num_logical_mw=2,
        params={"awg": {"rate": 8.0}},
        bounds=make_bounds(granularity=(8, 8)),
    )

    assert meta == {
        "form": "waveforms",
        "analog_channels": (0, 1),
        "amplitude_mV": {0: 100, 1: 100},
        "sample_rate": 8.0,
        "rendered_samples": 8,
        "actual_samples": 8,
        "rendered_duration": 1.0,
        "actual_duration": 1.0,
        "max_rounding_error_sec": 0.0,
    }
    assert renderer.upload(trigger_type=TriggerType.SOFTWARE, n_runs=3)
    assert awg.amplitudes == [(0, 100), (1, 100)]
    assert len(awg.waveforms) == 1
    upload = awg.waveforms[0]
    assert tuple(upload["analog"]) == (0, 1)
    assert upload["digital"]["laser"] == [(True, 2), (False, 6)]
    assert upload["digital"]["trigger"] == [(False, 2), (True, 2), (False, 4)]
    assert upload["rate"] == 8.0
    assert upload["trigger_type"] == TriggerType.SOFTWARE
    assert upload["n_runs"] == 3
    assert renderer.get_meta_data()["trigger_type"] == str(TriggerType.SOFTWARE)
    assert renderer.get_meta_data()["n_runs"] == 3


def test_renderer_validates_amplitude_and_total_memory():
    blocks = Blocks([Block("pulse", [(("mw", A("mw_phase", 0.0)), 8)])])
    tones = [K.MWTone("mw", "mw_phase", 1.0, -10.0)]

    with pytest.raises(ValueError, match="exceeds the amplitude limit"):
        AWGRenderer(RecordingAWG()).render(
            blocks,
            pg_freq=8.0,
            tones=tones,
            num_logical_mw=1,
            params={"awg": {"rate": 8.0}},
            bounds=make_bounds(amplitude_mV=(1, 99)),
        )

    with pytest.raises(ValueError, match="across 2 channels"):
        AWGRenderer(RecordingAWG(), channels=(0, 1)).render(
            blocks,
            pg_freq=8.0,
            tones=tones,
            num_logical_mw=1,
            params={"awg": {"rate": 8.0}},
            bounds=make_bounds(memory_samples=15),
        )


def test_renderer_validates_digital_min_duration_across_replay_boundary():
    awg = RecordingAWG()
    awg.digital_min_duration = 2e-9
    renderer = AWGRenderer(awg)
    bounds = make_bounds()

    with pytest.raises(ValueError, match="shorter than digital_min_duration"):
        renderer.render(
            Blocks([Block("short", [("laser", 1), (None, 7)])]),
            pg_freq=1e9,
            tones=[],
            num_logical_mw=1,
            params={"awg": {"rate": 1e9}},
            bounds=bounds,
        )

    meta = renderer.render(
        Blocks([Block("wrapped", [(None, 1), ("laser", 6), (None, 1)])]),
        pg_freq=1e9,
        tones=[],
        num_logical_mw=1,
        params={"awg": {"rate": 1e9}},
        bounds=bounds,
    )
    assert meta["actual_samples"] == 8


def test_renderer_upload_requires_render_and_propagates_instrument_failure():
    awg = RecordingAWG()
    renderer = AWGRenderer(awg)
    assert not renderer.upload()

    renderer.render(
        Blocks([Block("digital", [("laser", 8)])]),
        pg_freq=8.0,
        tones=[],
        num_logical_mw=1,
        params={"awg": {"rate": 8.0}},
        bounds=make_bounds(),
    )
    awg.configure_result = False
    assert not renderer.upload()


@pytest.mark.parametrize("remove_file", [True, False])
def test_renderer_file_transport_and_cleanup(tmp_path, remove_file):
    awg = RecordingAWG()
    awg.file_transport_dir = str(tmp_path)
    renderer = AWGRenderer(
        awg,
        channels=(0, 1),
        file_transport_dir=str(tmp_path),
        remove_transport_file=remove_file,
    )
    renderer.render(
        Blocks([Block("digital", [("laser", 4), (None, 4)])]),
        pg_freq=8.0,
        tones=[],
        num_logical_mw=1,
        params={"awg": {"rate": 8.0}},
        bounds=make_bounds(),
    )

    assert renderer.upload(file_transport=True)
    assert renderer.get_meta_data()["transport"] == "file"
    upload = awg.file_waveforms[0]
    assert tuple(upload["analog"]) == (0, 1)
    assert upload["digital"]["laser"] == [(True, 4), (False, 4)]
    assert (tmp_path / upload["file_name"]).exists() is (not remove_file)


def test_renderer_file_transport_cleanup_on_failure(tmp_path):
    awg = RecordingAWG()
    awg.file_transport_dir = str(tmp_path)
    awg.configure_result = False
    renderer = AWGRenderer(awg, file_transport_dir=str(tmp_path), remove_transport_file=True)
    renderer.render(
        Blocks([Block("digital", [(None, 8)])]),
        pg_freq=8.0,
        tones=[],
        num_logical_mw=1,
        params={"awg": {"rate": 8.0}},
        bounds=make_bounds(),
    )

    assert not renderer.upload(file_transport=True)
    assert not list(tmp_path.iterdir())


def expand_sequence(result: K.SequenceResult) -> tuple[dict, dict]:
    """Expand a rendered sequence into flat analog arrays and digital RLE lists."""

    segs = {seg.name: (seg, n) for seg, n in zip(result.segments, result.segment_samples)}
    channels = tuple(result.segments[0].analog)
    analog = {
        ch: np.concatenate(
            [np.tile(segs[st.segment][0].analog[ch], st.Nrep) for st in result.steps]
        )
        for ch in channels
    }
    names = sorted({name for seg in result.segments for name in seg.digital})
    return analog, K.expand_sequence_digital(result, names)


def sequence_blocks(mw_rep: bool = False) -> Blocks:
    rep_pattern = [(("mw", A("mw_phase", 0.0)), 8)] if mw_rep else [(None, 8)]
    return Blocks(
        [
            Block("init", [("laser", 6), (None, 2)]),
            Block("rep", rep_pattern, Nrep=3),
            Block(
                "op",
                [(("mw", A("mw_phase", 90.0)), 3), (None, 2), (("mw", A("mw_phase", 0.0)), 3)],
            ),
            Block("read", [(("laser", "trigger"), 4), (None, 4)]),
        ]
    )


@pytest.mark.parametrize("local_phase", [False, True])
@pytest.mark.parametrize("mw_rep", [False, True])
def test_render_sequence_matches_flat(local_phase, mw_rep):
    # 2 Hz carrier at 8 Hz: an 8-sample repeated block spans integer cycles.
    params = K.RenderParams(
        tones=[K.MWTone("mw", "mw_phase", freq=2.0 if mw_rep else 1.3, power=-10.0)],
        local_phase=local_phase,
    )
    blocks = sequence_blocks(mw_rep)
    flat = K.render_flat(blocks, pg_freq=8.0, rate=8.0, params=params, granularity=(1, 1))
    seq = K.render_sequence(
        blocks, pg_freq=8.0, rate=8.0, params=params, segment_granularity=(8, 4)
    )

    assert [seg.name for seg in seq.segments] == ["0:init", "1:rep", "2:op", "3:read"]
    assert seq.steps == [
        AWGStep("0:init"),
        AWGStep("1:rep", Nrep=3),
        AWGStep("2:op"),
        AWGStep("3:read"),
    ]
    assert seq.segment_samples == [8, 8, 8, 8]
    assert seq.memory_samples == 32
    assert seq.rendered_samples == flat.rendered_samples == 48
    analog, digital = expand_sequence(seq)
    np.testing.assert_allclose(analog[0], flat.analog[0], atol=1e-12)
    assert digital == flat.digital_rle()


def test_render_sequence_maps_trigger_and_rejects_granularity():
    params = K.RenderParams()
    blocks = Blocks([Block("a", [("laser", 8)]), Block("b", [(None, 8)], Nrep=2, trigger=True)])
    seq = K.render_sequence(blocks, 8.0, 8.0, params, segment_granularity=(8, 8))
    assert seq.steps[1] == AWGStep("1:b", Nrep=2, trigger=True)
    assert seq.has_trigger()
    # the flat form still rejects trigger-wait blocks.
    with pytest.raises(ValueError, match="trigger=True"):
        K.render_flat(blocks, 8.0, 8.0, params, granularity=(1, 1))

    with pytest.raises(ValueError, match="segment granularity"):
        K.render_sequence(blocks, 8.0, 8.0, params, segment_granularity=(8, 3))
    with pytest.raises(ValueError, match="segment granularity"):
        K.render_sequence(blocks, 8.0, 8.0, params, segment_granularity=(16, 8))
    # a repeated block must be an integer number of AWG samples.
    with pytest.raises(ValueError, match="not an integer"):
        K.render_sequence(Blocks([Block("r", [(None, 3)], Nrep=2)]), 2.0, 3.0, params, (1, 1))


def test_render_sequence_rejects_repeated_mw_breaking_phase():
    params = K.RenderParams(tones=[K.MWTone("mw", "mw_phase", freq=1.3, power=-10.0)])
    with pytest.raises(ValueError, match="carrier cycles"):
        K.render_sequence(sequence_blocks(mw_rep=True), 8.0, 8.0, params, (8, 4))


def test_renderer_sequence_form_render_upload_and_preview():
    awg = RecordingAWG()
    renderer = AWGRenderer(awg)
    tones = [K.MWTone("mw", "mw_phase", 1.3, -10.0)]
    common = dict(pg_freq=8.0, tones=tones, num_logical_mw=1)
    bounds = make_bounds(
        granularity=(64, 64), has_sequence_mode=True, segment_granularity=(8, 4), max_loops=10
    )
    blocks = sequence_blocks()

    meta = renderer.render(
        blocks, params={"awg": {"rate": 8.0, "form": "sequence"}}, bounds=bounds, **common
    )
    assert meta["form"] == "sequence"
    assert meta["actual_samples"] == meta["rendered_samples"] == 48
    assert meta["n_segments"] == meta["n_steps"] == 4
    assert meta["memory_samples"] == 32

    assert renderer.upload(trigger_type=TriggerType.SOFTWARE)
    upload = awg.sequences[0]
    assert [st.Nrep for st in upload["steps"]] == [1, 3, 1, 1]
    assert upload["trigger_type"] == TriggerType.SOFTWARE
    assert not awg.waveforms

    preview = renderer.waveform_msg([0], marker_freq=8.0, max_samples=20)
    flat = K.render_flat(
        blocks, 8.0, 8.0, K.RenderParams(tones=tones, amplitude_mV={0: 100.0}), (1, 1)
    )
    assert preview.preview_samples == 20
    np.testing.assert_allclose(preview.analog[0][1], flat.analog[0][:20], atol=1e-6)
    assert preview.digital["laser"] == [(True, 6), (False, 14)]


def test_renderer_sequence_form_rejects_invalid():
    awg = RecordingAWG()
    renderer = AWGRenderer(awg)
    common = dict(pg_freq=8.0, tones=[], num_logical_mw=1)
    seq_params = {"awg": {"rate": 8.0, "form": "sequence"}}
    blocks = Blocks([Block("a", [("laser", 8)]), Block("b", [(None, 8)], trigger=True)])
    bounds = make_bounds(has_sequence_mode=True, segment_granularity=(8, 8))

    with pytest.raises(ValueError, match="does not support"):
        renderer.render(blocks, params=seq_params, bounds=make_bounds(), **common)
    with pytest.raises(ValueError, match="awg.form"):
        renderer.render(
            blocks, params={"awg": {"rate": 8.0, "form": "x"}}, bounds=bounds, **common
        )
    for key, value in (("max_steps", 1), ("max_segments", 1), ("memory_samples", 8)):
        with pytest.raises(ValueError):
            renderer.render(
                blocks, params=seq_params, bounds=dict(bounds, **{key: value}), **common
            )
    rep = Blocks([Block("a", [("laser", 8)], Nrep=5)])
    with pytest.raises(ValueError, match="Nrep"):
        renderer.render(rep, params=seq_params, bounds=dict(bounds, max_loops=4), **common)

    # short low interval across a step boundary.
    short = Blocks([Block("a", [("laser", 7), (None, 1)]), Block("b", [("laser", 8)])])
    awg.digital_min_duration = 0.25
    with pytest.raises(ValueError, match="digital_min_duration"):
        renderer.render(short, params=seq_params, bounds=bounds, **common)
    awg.digital_min_duration = None

    # trigger-wait blocks require a non-IMMEDIATE trigger type.
    renderer.render(blocks, params=seq_params, bounds=bounds, **common)
    assert not renderer.upload()
    # file transport requires file_transport_dir.
    assert not renderer.upload(trigger_type=TriggerType.SOFTWARE, file_transport=True)
    assert renderer.upload(trigger_type=TriggerType.SOFTWARE)


class DirectAWG:
    """Minimal AWGInterface-like adapter calling an Instrument directly."""

    def __init__(self, inst):
        self.inst = inst

    def get_digital_timing(self, sample_rate):
        return self.inst.get("digital_timing", sample_rate)

    def set_amplitude(self, channel, amplitude_mV):
        return self.inst.set("amplitude", (channel, amplitude_mV))

    def configure_sequence(self, segments, steps, rate, trigger_type, n_runs):
        params = {
            "segments": segments,
            "steps": steps,
            "rate": rate,
            "trigger_type": trigger_type,
            "n_runs": n_runs,
        }
        return self.inst.configure(params, "sequence")


def test_renderer_sequence_form_with_keysight_m8190a_mock():
    inst = Keysight_M8190A("awg", {"mock": True})
    try:
        bounds = inst.get("bounds")
        renderer = AWGRenderer(DirectAWG(inst))
        # 1 GHz at 8 GS/s: 6 carrier cycles per 48-sample vector.
        tones = [K.MWTone("mw", "mw_phase", 1e9, 0.0)]
        blocks = Blocks(
            [
                Block("init", [("laser", 4800), (None, 4800)]),
                Block("wait", [(None, 960)], Nrep=10),
                Block("op", [(("mw", A("mw_phase", 0.0)), 480), (None, 480)]),
                Block("read", [(("laser", "trigger"), 4800), (None, 4800)]),
            ]
        )
        meta = renderer.render(
            blocks,
            pg_freq=8e9,
            tones=tones,
            num_logical_mw=1,
            params={"awg": {"rate": 8e9, "form": "sequence"}},
            bounds=bounds,
        )
        assert meta["n_steps"] == 4
        assert renderer.upload()
        assert inst.get("length") == meta["actual_samples"] == 9600 * 2 + 960 * 10 + 960
        assert inst.get("waveform_info")["n_steps"] == 4
    finally:
        inst.close()


@pytest.mark.parametrize("remove_file", [True, False])
def test_renderer_sequence_form_file_transport(tmp_path, remove_file):
    awg = RecordingAWG()
    awg.file_transport_dir = str(tmp_path)
    renderer = AWGRenderer(
        awg, file_transport_dir=str(tmp_path), remove_transport_file=remove_file
    )
    tones = [K.MWTone("mw", "mw_phase", 1.3, -10.0)]
    params = {"awg": {"rate": 8.0, "form": "sequence", "file_transport": True}}
    bounds = make_bounds(has_sequence_mode=True, segment_granularity=(8, 4))
    renderer.render(
        sequence_blocks(),
        pg_freq=8.0,
        tones=tones,
        num_logical_mw=1,
        params=params,
        bounds=bounds,
    )

    assert renderer.upload(trigger_type=TriggerType.SOFTWARE, file_transport=True)
    assert renderer.get_meta_data()["transport"] == "file"
    assert not awg.sequences
    upload = awg.file_sequences[0]
    res = renderer._pending[0]
    assert upload["steps"] == res.steps
    assert upload["trigger_type"] == TriggerType.SOFTWARE
    for loaded, rendered in zip(upload["segments"], res.segments):
        assert loaded.name == rendered.name
        assert loaded.digital == rendered.digital
        np.testing.assert_array_equal(loaded.analog[0], rendered.analog[0])
    assert (tmp_path / upload["file_name"]).exists() is (not remove_file)


def test_render_sequence_rejects_local_phase_pulse_continuing_into_repeated_block():
    params = K.RenderParams(
        tones=[K.MWTone("mw", "mw_phase", freq=2.0, power=-10.0)], local_phase=True
    )
    mw = ("mw", A("mw_phase", 0.0))
    blocks = Blocks([Block("a", [(None, 4), (mw, 4)]), Block("rep", [(mw, 4), (None, 4)], Nrep=3)])
    with pytest.raises(ValueError, match="continues"):
        K.render_sequence(blocks, 8.0, 8.0, params, (8, 4))
    # fine if the pulse does not continue from the previous block.
    blocks[0] = Block("a", [(mw, 4), (None, 4)])
    K.render_sequence(blocks, 8.0, 8.0, params, (8, 4))


@pytest.mark.parametrize("form", ["waveforms", "sequence"])
def test_renderer_prefers_memory_per_channel(form):
    blocks = Blocks([Block("pulse", [(("mw", A("mw_phase", 0.0)), 8)])])
    tones = [K.MWTone("mw", "mw_phase", 1.0, -10.0)]
    common = dict(
        pg_freq=8.0,
        tones=tones,
        num_logical_mw=1,
        params={"awg": {"rate": 8.0, "form": form}},
    )
    base = make_bounds(has_sequence_mode=True, segment_granularity=(8, 8))

    # total memory would reject 2 x 8 samples, but each channel holds 8.
    meta = AWGRenderer(RecordingAWG(), channels=(0, 1)).render(
        blocks, bounds=dict(base, memory_samples=15, memory_per_channel=8), **common
    )
    assert meta["actual_samples"] == 8

    # total memory would accept 8 samples on one channel, but each channel holds only 7.
    with pytest.raises(ValueError, match="per channel"):
        AWGRenderer(RecordingAWG()).render(
            blocks, bounds=dict(base, memory_samples=14, memory_per_channel=7), **common
        )
