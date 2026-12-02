#!/usr/bin/env python3

"""
Common helpers shared by AWG instrument drivers.

.. This file is a part of MAHOS project, which is released under the 3-Clause BSD license.
.. See included LICENSE file or https://github.com/ToyotaCRDL/mahos/blob/main/LICENSE for details.

"""

from __future__ import annotations

import typing as T

import numpy as np

from mahos.msgs.inst.awg_msgs import TriggerType
import mahos.util.validation as V


def norm_trigger_type(tt) -> TriggerType:
    """Normalize a TriggerType, its name, or its value to TriggerType."""

    if isinstance(tt, TriggerType):
        return tt
    if isinstance(tt, str):
        return TriggerType[tt.upper()]
    if isinstance(tt, int) and not isinstance(tt, bool):
        return TriggerType(tt)
    raise ValueError(f"invalid trigger_type: {tt!r}")


def unknown_keys(params: dict, allowed: T.Iterable[str]) -> list[str]:
    """Return keys in `params` that are not in `allowed`."""

    allowed = set(allowed)
    return [k for k in params if k not in allowed]


def digital_level(name: str, value) -> bool:
    """Validate and normalize one digital level."""

    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    V.check_num(value, f"digital channel {name!r} level")
    if value in (0, 1):
        return bool(value)
    raise ValueError(f"digital channel {name!r}: level must be bool, 0, or 1; got {value!r}")


def expand_digital(name: str, value, n_expected: int | None) -> np.ndarray:
    """Expand a logical digital channel to a bool array.

    Accepts a bool/0-1 array or a compact RLE list of (value, n_samples) pairs.

    """

    is_rle = (
        isinstance(value, (list, tuple)) and len(value) > 0 and isinstance(value[0], (list, tuple))
    )
    if is_rle:
        levels = []
        counts = []
        for run in value:
            if not isinstance(run, (list, tuple)) or len(run) != 2:
                raise ValueError(
                    f"digital channel {name!r}: each RLE entry must be "
                    f"(value, n_samples); got {run!r}"
                )
            level, count = run
            levels.append(digital_level(name, level))
            count = int(V.check_nonneg_int(count, f"digital channel {name!r} RLE n_samples"))
            counts.append(count)

        total = sum(counts)
        if n_expected is not None and total != n_expected:
            raise ValueError(
                f"digital channel {name!r} has {total} RLE samples, expected {n_expected}"
            )
        return np.repeat(np.asarray(levels, dtype=bool), counts)

    raw = np.asarray(value)
    if raw.ndim != 1:
        raise ValueError(f"digital channel {name!r} must be 1-D, got shape {raw.shape}")
    if n_expected is not None and raw.size != n_expected:
        raise ValueError(f"digital channel {name!r} has {raw.size} samples, expected {n_expected}")
    if raw.dtype.kind == "b":
        return np.ascontiguousarray(raw)
    if raw.dtype.kind in "iuf":
        if raw.dtype.kind == "f" and not np.all(np.isfinite(raw)):
            raise ValueError(f"digital channel {name!r} contains a non-finite value")
        if not np.all((raw == 0) | (raw == 1)):
            raise ValueError(f"digital channel {name!r} contains a value other than 0 or 1")
        return np.ascontiguousarray(raw, dtype=bool)
    raise ValueError(
        f"digital channel {name!r} must contain bool or numeric 0/1 values; got dtype {raw.dtype}"
    )


def parse_amplitudes(
    raw, analog_channels: tuple[int, ...], default: int | float = 100, integer: bool = False
) -> dict[int, V.Number]:
    """Normalize per-channel amplitude configuration.

    :param raw: a number applied to every channel, or a mapping channel index (int or
        numeric string) to amplitude.
    :param default: amplitude for channels missing in a mapping.
    :param integer: require integer amplitudes.

    """

    check = V.check_int if integer else V.check_num
    if not isinstance(raw, dict):
        amplitude = check(raw, "amplitude_mV")
        return {channel: amplitude for channel in analog_channels}

    normalized = {}
    for key, value in raw.items():
        if isinstance(key, (int, np.integer)) and not isinstance(key, (bool, np.bool_)):
            channel = int(V.check_int(key, "amplitude_mV channel"))
        elif isinstance(key, str) and key in {str(ch) for ch in analog_channels}:
            channel = int(key)
        else:
            raise ValueError(
                f"invalid amplitude_mV channel {key!r}; available: {list(analog_channels)}"
            )
        if channel not in analog_channels:
            raise ValueError(
                f"invalid amplitude_mV channel {channel}; available: {list(analog_channels)}"
            )
        if channel in normalized:
            raise ValueError(f"duplicate amplitude_mV configuration for channel {channel}")
        normalized[channel] = check(value, f"amplitude_mV[{key!r}]")

    return {channel: normalized.get(channel, default) for channel in analog_channels}
