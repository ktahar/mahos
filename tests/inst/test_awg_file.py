#!/usr/bin/env python3

"""
Tests for mahos.inst.awg_file.

.. This file is a part of MAHOS project, which is released under the 3-Clause BSD license.
.. See included LICENSE file or https://github.com/ToyotaCRDL/mahos/blob/main/LICENSE for details.

"""

import h5py
import numpy as np
import pytest

from mahos.inst.awg_file import load_sequence, load_waveforms, save_sequence, save_waveforms
from mahos.msgs.inst.awg_msgs import AWGSegment, AWGStep


def test_waveforms_round_trip(tmp_path):
    path = str(tmp_path / "w.h5")
    save_waveforms(path, {0: np.linspace(-1, 1, 8)}, {"laser": [(True, 3), (False, 5)]})
    analog, digital = load_waveforms(path)
    np.testing.assert_array_equal(analog[0], np.linspace(-1, 1, 8))
    assert digital == {"laser": [(True, 3), (False, 5)]}


def test_sequence_round_trip(tmp_path):
    path = str(tmp_path / "s.h5")
    segments = [
        AWGSegment("0:init", {0: np.zeros(4), 1: np.ones(4)}, {"laser": [(True, 4)]}),
        AWGSegment("1:wait", {0: np.zeros(8), 1: np.zeros(8)}),
    ]
    steps = [AWGStep("0:init"), AWGStep("1:wait", Nrep=5, trigger=True), AWGStep("0:init")]
    save_sequence(path, segments, steps)

    loaded_segments, loaded_steps = load_sequence(path)
    assert loaded_steps == steps
    assert [s.name for s in loaded_segments] == ["0:init", "1:wait"]
    np.testing.assert_array_equal(loaded_segments[0].analog[1], np.ones(4))
    assert loaded_segments[0].digital == {"laser": [(True, 4)]}
    assert loaded_segments[1].digital == {}

    with pytest.raises(ValueError, match="format"):
        load_waveforms(path)


def test_sequence_rejects_invalid(tmp_path):
    seg = AWGSegment("a", {0: np.zeros(4)})
    with pytest.raises(ValueError, match="unknown segment"):
        save_sequence(str(tmp_path / "x.h5"), [seg], [AWGStep("b")])
    with pytest.raises(ValueError, match="duplicate"):
        save_sequence(str(tmp_path / "x.h5"), [seg, seg], [AWGStep("a")])

    path = str(tmp_path / "s.h5")
    save_sequence(path, [seg], [AWGStep("a")])
    with h5py.File(path, "r+") as f:
        del f["steps/segment"]
        f["steps"].create_dataset("segment", data=np.array([1], dtype=np.uint64))
    with pytest.raises(ValueError, match="unknown segment index"):
        load_sequence(path)
