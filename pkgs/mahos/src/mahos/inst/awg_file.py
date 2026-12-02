#!/usr/bin/env python3

"""
HDF5 file transport for AWG waveform and sequence data.

.. This file is a part of MAHOS project, which is released under the 3-Clause BSD license.
.. See included LICENSE file or https://github.com/ToyotaCRDL/mahos/blob/main/LICENSE for details.

"""

from __future__ import annotations

import typing as T

import h5py
import numpy as np

from mahos.msgs.inst.awg_msgs import AWGSegment, AWGStep


FORMAT = "mahos.awg.waveforms"
SEQUENCE_FORMAT = "mahos.awg.sequence"
VERSION = 1


def _write_tracks(group: h5py.Group, analog: dict[int, np.ndarray], digital: dict[str, T.Any]):
    analog_group = group.create_group("analog")
    for channel, samples in analog.items():
        analog_group.create_dataset(str(channel), data=np.asarray(samples), compression=None)

    digital_group = group.create_group("digital")
    for index, (name, runs) in enumerate(digital.items()):
        track = digital_group.create_group(str(index))
        track.attrs["name"] = name
        levels, counts = zip(*runs) if runs else ((), ())
        track.create_dataset("levels", data=np.asarray(levels, dtype=bool), compression=None)
        track.create_dataset("counts", data=np.asarray(counts, dtype=np.uint64), compression=None)


def _read_tracks(
    group: h5py.Group,
) -> tuple[dict[int, np.ndarray], dict[str, list[tuple[bool, int]]]]:
    if "analog" not in group or "digital" not in group:
        raise ValueError("AWG waveform file must contain analog and digital groups")

    analog = {}
    for raw_channel, dataset in group["analog"].items():
        try:
            channel = int(raw_channel)
        except ValueError:
            raise ValueError(f"invalid analog channel dataset name: {raw_channel!r}") from None
        if raw_channel != str(channel) or channel < 0 or channel in analog:
            raise ValueError(f"invalid analog channel dataset name: {raw_channel!r}")
        analog[channel] = dataset[()]

    digital = {}
    for track in group["digital"].values():
        if "name" not in track.attrs or "levels" not in track or "counts" not in track:
            raise ValueError("invalid digital track in AWG waveform file")
        name = track.attrs["name"]
        if not isinstance(name, str) or name in digital:
            raise ValueError(f"invalid or duplicate digital track name: {name!r}")
        levels = np.asarray(track["levels"][()])
        counts = np.asarray(track["counts"][()])
        if levels.ndim != 1 or counts.ndim != 1 or levels.size != counts.size:
            raise ValueError(f"invalid RLE arrays for digital track {name!r}")
        if levels.dtype.kind == "b":
            normalized_levels = levels
        elif (
            levels.dtype.kind in "iuf"
            and np.all(np.isfinite(levels))
            and np.all((levels == 0) | (levels == 1))
        ):
            normalized_levels = levels.astype(bool)
        else:
            raise ValueError(f"invalid RLE levels for digital track {name!r}")
        if counts.dtype.kind not in "iu" or np.any(counts < 0):
            raise ValueError(f"invalid RLE counts for digital track {name!r}")
        digital[name] = [
            (bool(level), int(count)) for level, count in zip(normalized_levels, counts)
        ]
    return analog, digital


def _check_header(f: h5py.File, fmt: str):
    if f.attrs.get("format") != fmt:
        raise ValueError(f"invalid AWG file format: {f.attrs.get('format')!r}, expected {fmt!r}")
    if f.attrs.get("version") != VERSION:
        raise ValueError(f"unsupported AWG file version: {f.attrs.get('version')!r}")


def save_waveforms(file_name: str, analog: dict[int, np.ndarray], digital: dict[str, T.Any]):
    """Save analog waveforms and RLE digital tracks to an uncompressed HDF5 file."""

    with h5py.File(file_name, "w") as f:
        f.attrs["format"] = FORMAT
        f.attrs["version"] = VERSION
        _write_tracks(f, analog, digital)


def load_waveforms(
    file_name: str,
) -> tuple[dict[int, np.ndarray], dict[str, list[tuple[bool, int]]]]:
    """Load and validate analog waveforms and RLE digital tracks from an HDF5 file."""

    with h5py.File(file_name, "r") as f:
        _check_header(f, FORMAT)
        return _read_tracks(f)


def save_sequence(file_name: str, segments: list[AWGSegment], steps: list[AWGStep]):
    """Save an AWG sequence to an uncompressed HDF5 file.

    Segments are stored in order as ``segments/<index>`` groups (with the ``name``
    attribute) holding the same analog / digital layout as :func:`save_waveforms`.
    Digital tracks must be RLE lists. Steps are stored as the arrays ``steps/segment``
    (segment index), ``steps/Nrep``, and ``steps/trigger``.

    """

    index = {}
    for i, seg in enumerate(segments):
        if seg.name in index:
            raise ValueError(f"duplicate segment name: {seg.name!r}")
        index[seg.name] = i
    try:
        seg_ids = [index[st.segment] for st in steps]
    except KeyError as e:
        raise ValueError(f"step references unknown segment: {e.args[0]!r}") from None

    with h5py.File(file_name, "w") as f:
        f.attrs["format"] = SEQUENCE_FORMAT
        f.attrs["version"] = VERSION
        group = f.create_group("segments")
        for i, seg in enumerate(segments):
            g = group.create_group(str(i))
            g.attrs["name"] = seg.name
            _write_tracks(g, seg.analog, seg.digital)
        steps_group = f.create_group("steps")
        steps_group.create_dataset("segment", data=np.asarray(seg_ids, dtype=np.uint64))
        steps_group.create_dataset(
            "Nrep", data=np.asarray([st.Nrep for st in steps], dtype=np.uint64)
        )
        steps_group.create_dataset(
            "trigger", data=np.asarray([st.trigger for st in steps], dtype=bool)
        )


def load_sequence(file_name: str) -> tuple[list[AWGSegment], list[AWGStep]]:
    """Load and validate an AWG sequence saved by :func:`save_sequence`."""

    with h5py.File(file_name, "r") as f:
        _check_header(f, SEQUENCE_FORMAT)
        if "segments" not in f or "steps" not in f:
            raise ValueError("AWG sequence file must contain segments and steps groups")
        group = f["segments"]
        n = len(group)
        if sorted(group.keys()) != sorted(str(i) for i in range(n)):
            raise ValueError("segment groups must be named 0 .. N-1")
        segments = []
        for i in range(n):
            g = group[str(i)]
            name = g.attrs.get("name")
            if not isinstance(name, str):
                raise ValueError(f"invalid name of segment {i}: {name!r}")
            analog, digital = _read_tracks(g)
            segments.append(AWGSegment(name, analog, digital))

        steps_group = f["steps"]
        arrays = []
        for key in ("segment", "Nrep", "trigger"):
            if key not in steps_group:
                raise ValueError(f"AWG sequence file has no steps/{key}")
            arrays.append(np.asarray(steps_group[key][()]))
        seg_ids, nreps, triggers = arrays
        if not (seg_ids.ndim == nreps.ndim == triggers.ndim == 1) or not (
            seg_ids.size == nreps.size == triggers.size
        ):
            raise ValueError("invalid step arrays in AWG sequence file")
        if seg_ids.dtype.kind not in "iu" or nreps.dtype.kind not in "iu":
            raise ValueError("step segment and Nrep must be integers")
        if triggers.dtype.kind != "b":
            raise ValueError("step trigger must be bool")
        if np.any(seg_ids < 0) or np.any(seg_ids >= n):
            raise ValueError("step references an unknown segment index")
        steps = [
            AWGStep(segments[int(i)].name, Nrep=int(r), trigger=bool(t))
            for i, r, t in zip(seg_ids, nreps, triggers)
        ]
    return segments, steps
