"""Read one downloaded DAS block into an array plus its acquisition metadata.

Needs the optional ``readers`` extra (``pip install "daspull[readers]"``), and
``import daspull`` never imports this module. Each file format's library is
imported only when a block of that format is read.
"""

from __future__ import annotations

import functools
import importlib
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from .catalog import RemoteFile
from .datasets import DATASETS, DatasetSpec
from .datasets.acquisition import AcquisitionConfig

# The Stanford-1 SEG-Y GroupX/GroupY headers are not the cable positions, the
# dataset's geometry CSV (published under Stanford-3) is.
STANFORD_1_GEOMETRY = RemoteFile(
    "/Stanford-3-ODH4/Stanford-1-Campus-geometry.csv", 28397
)
GEOMETRY_CACHE_DIR = os.environ.get(
    "DASPULL_GEOMETRY_DIR", os.path.expanduser("~/.cache/daspull/geometry")
)
R_EARTH_M = 6371008.8
# A channel-position jump this many spacings wide starts a new DAS4Microseism fiber segment.
FIBER_SEGMENT_JUMP_FACTOR = 5
_UNDOCUMENTED_STRAIN_UNIT = (
    "undocumented (SEG-Y textual header is blank; differentiated to a rate, but no "
    "calibration factor is known, so it is not literally nanostrain/s)"
)


@dataclass
class Sample:
    """One block's data and the settings it was recorded with."""

    segments: list[np.ndarray]  # [(n_channels, n_samples)] one per fiber segment
    gauge_m: float
    ds_m: float
    dt_s: float
    measurement: (
        str  # quantity actually recorded: strain | strain_rate | phase | phase_shift
    )
    unit: str  # unit of `segments`, or how uncalibrated or unverified it is
    channel_x_m: np.ndarray | None = (
        None  # (n_channels,) where the dataset publishes positions
    )
    channel_y_m: np.ndarray | None = None
    channel_z_m: np.ndarray | None = None


def _require(module: str):
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise ImportError(
            f'reading this format needs {module!r}: pip install "daspull[readers]"'
        ) from exc


def read_block(
    path: str | Path,
    dataset: str | DatasetSpec,
    *,
    sampling_rate: float | None = None,
    channel_spacing: float | None = None,
    gauge_length: float | None = None,
) -> Sample:
    """
    Read one local block file of *dataset* into a `Sample`.

    Settings the file itself does not carry come from the dataset config. A
    dataset that changed settings mid-deployment needs ``sampling_rate``,
    ``channel_spacing`` or ``gauge_length`` to name the configuration the file
    was recorded with, exactly as `Dataset.list_files` does.

    Args:
        path: a block file as `Dataset.download` stores it
        dataset: dataset id or `DatasetSpec`

    Returns:
        The block, converted to a rate where the file stores strain or phase
    """
    spec = DATASETS[dataset] if isinstance(dataset, str) else dataset
    reader = READERS.get(spec.name)
    if reader is None:
        raise ValueError(
            f"no reader for {spec.name!r}; readable datasets: {', '.join(sorted(READERS))}"
        )
    configs = spec.acquisition_configs(
        sampling_rate=sampling_rate,
        channel_spacing=channel_spacing,
        gauge_length=gauge_length,
    )
    return reader(str(path), configs[0])


# ---- shared helpers -------------------------------------------------------------


def _read_segy(path: str) -> tuple[float, np.ndarray]:
    """(dt in s, (n_traces, n_samples) raw traces) of a SEG-Y file."""
    segyio = _require("segyio")
    with segyio.open(path, "r", ignore_geometry=True) as f:
        dt = f.bin[segyio.BinField.Interval] * 1e-6
        traces = f.trace.raw[:]
    return dt, traces


def _segy_channel_xy(path: str) -> tuple[np.ndarray | None, np.ndarray | None]:
    """Per-trace (GroupX, GroupY) in meters, or (None, None) when the headers are all zero."""
    segyio = _require("segyio")
    with segyio.open(path, "r", ignore_geometry=True) as f:
        scalar = f.header[0][segyio.TraceField.SourceGroupScalar]
        factor = 1.0 / abs(scalar) if scalar < 0 else float(scalar or 1)
        x = (
            np.array(f.attributes(segyio.TraceField.GroupX)[:], dtype=np.float64)
            * factor
        )
        y = (
            np.array(f.attributes(segyio.TraceField.GroupY)[:], dtype=np.float64)
            * factor
        )
    if np.all(x == 0) and np.all(y == 0):
        return None, None
    return x, y


def _read_tdms_measurement(path: str) -> np.ndarray:
    """(n_channels, n_samples) of a Silixa TDMS file's "Measurement" group."""
    nptdms = _require("nptdms")
    # FOSSA's TDMS files legitimately end with a short last chunk, and nptdms
    # warns about that on every segment read.
    _require("nptdms.log").log_manager.set_level(logging.ERROR)
    return (
        nptdms.TdmsFile.read(path)["Measurement"].as_dataframe().to_numpy(copy=False).T
    )


def _load_mat(path: str) -> dict:
    return _require("scipy.io").loadmat(path)


def _mat_channel_field(data: dict, key: str) -> np.ndarray | None:
    """A per-channel `.mat` row vector, or None if the file doesn't have it."""
    try:
        return data[key][0, :].astype(np.float64)
    except (KeyError, IndexError):
        return None


def _phase_counts_to_nanostrain(
    raw_counts, gauge_m, wavelength_nm=1550.12, refractive_index=1.46, xi=0.78
):
    """Optical phase in rad -> nanostrain for a *gauge_m* gauge length."""
    return wavelength_nm / (4 * np.pi * refractive_index * gauge_m * xi) * raw_counts


def _dt(config: AcquisitionConfig) -> float:
    return 1 / config.sampling_rate_hz


# ---- per-dataset readers ----------------------------------------------------------


def _read_das4microseism(path: str, config: AcquisitionConfig) -> Sample:
    data = _load_mat(path)
    gauge = float(data["info_GL_m"][0, 0])
    pos = data["x1_position_m"][0, :]
    dt = 1 / float(data["info_sampling_frequency_Hz"][0, 0])
    diffs = np.diff(pos)
    ds = float(np.median(diffs))

    jump_idx = np.flatnonzero(np.abs(diffs) > FIBER_SEGMENT_JUMP_FACTOR * abs(ds))
    idx_segments = np.split(np.arange(pos.shape[0]), jump_idx + 1)

    strain = data["data"]  # the file's own `info_units` confirms nanostrain
    strain_rate = np.gradient(strain, dt, axis=1)
    # Positions and depths index the unsplit array, so they line up with the
    # segments concatenated back in order.
    return Sample(
        [strain_rate[idx] for idx in idx_segments],
        gauge,
        ds,
        dt,
        measurement="strain",
        unit="nanostrain/s",
        channel_x_m=pos.astype(np.float64),
        channel_z_m=_mat_channel_field(data, "x1_recwdepthz_m"),
    )


def _read_das4whale(path: str, config: AcquisitionConfig) -> Sample:
    data = _load_mat(path)
    gauge = float(data["info_GL_m"][0, 0])
    pos = data["x1_position_m"][0, :]
    dt = 1 / float(data["info_sampling_frequency_Hz"][0, 0])
    ds = float(np.median(np.diff(pos)))

    strain = data["data"]  # the file's own `info_units` confirms nanostrain
    strain_rate = np.gradient(strain, dt, axis=1)
    return Sample(
        [strain_rate],
        gauge,
        ds,
        dt,
        measurement="strain",
        unit="nanostrain/s",
        channel_x_m=pos.astype(np.float64),
        channel_z_m=_mat_channel_field(data, "x1_recwdepthz_m"),
    )


def _read_fairbanks(path: str, config: AcquisitionConfig) -> Sample:
    strain_rate = _read_tdms_measurement(path)[
        20:4020
    ]  # the outer channels are unusable
    return Sample(
        [strain_rate],
        config.gauge_length_m,
        config.channel_spacing_m,
        _dt(config),
        measurement="strain_rate",
        unit="uncalibrated instrument counts",
    )


def _read_foresee(path: str, config: AcquisitionConfig) -> Sample:
    h5py = _require("h5py")
    with h5py.File(path, "r") as data:
        strain_rate = data["raw"][:]
    return Sample(
        [strain_rate],
        config.gauge_length_m,
        config.channel_spacing_m,
        _dt(config),
        measurement="strain_rate",
        unit="uncalibrated instrument counts",
    )


def _read_fossa(path: str, config: AcquisitionConfig) -> Sample:
    return Sample(
        [_read_tdms_measurement(path)],
        config.gauge_length_m,
        config.channel_spacing_m,
        _dt(config),
        measurement="strain_rate",
        unit="uncalibrated instrument counts",
    )


def _read_gordas_1(path: str, config: AcquisitionConfig) -> Sample:
    h5py = _require("h5py")
    with h5py.File(path, "r") as data:
        acquisition = data["Acquisition"]
        gauge = float(acquisition.attrs["GaugeLength"])
        n = float(acquisition["Custom"].attrs["Fibre Refractive Index"])
        dt = 1 / float(acquisition["Raw[0]"].attrs["OutputDataRate"])
        ds = float(acquisition.attrs["SpatialSamplingInterval"])
        # RawDataUnit confirms "rad * 2PI/2^16"
        # https://colab.research.google.com/gist/ethanfwilliams/c7c952220ac329db48f8ef159f0b169f/ooi_rca_optasense_das_intro.ipynb
        raw = acquisition["Raw[0]"]["RawData"][:] * (2 * np.pi / 2**16)

    strain = _phase_counts_to_nanostrain(raw, gauge, refractive_index=n)
    strain_rate = np.gradient(strain, dt, axis=1)
    return Sample(
        [strain_rate], gauge, ds, dt, measurement="phase", unit="nanostrain/s"
    )


def _read_quakeflow_h5(path: str, gauge: float | None = None) -> Sample:
    """A PhaseNet-DAS corpus file (GorDAS-2, MARS) in microstrain/s."""
    h5py = _require("h5py")
    with h5py.File(path, "r") as data:
        attrs = data["data"].attrs
        gauge = float(attrs["gauge_length_m"]) if gauge is None else gauge
        ds = float(attrs["dx_m"])
        dt = float(attrs["dt_s"])
        if attrs["unit"] != "microstrain/s":
            raise ValueError(f"{path}: expected microstrain/s, got {attrs['unit']!r}")
        strain_rate = data["data"][:] * 1000  # nanostrain/s
    return Sample(
        [strain_rate], gauge, ds, dt, measurement="strain_rate", unit="nanostrain/s"
    )


def _read_gordas_2(path: str, config: AcquisitionConfig) -> Sample:
    return _read_quakeflow_h5(path)


def _read_mars(path: str, config: AcquisitionConfig) -> Sample:
    # The files carry no gauge length, the config's comes from the SeaFOAM paper.
    return _read_quakeflow_h5(path, gauge=config.gauge_length_m)


def _read_porotomo_h(path: str, config: AcquisitionConfig) -> Sample:
    h5py = _require("h5py")
    with h5py.File(path, "r") as data:
        dt = float(data["das"].attrs["sampling_interval_seconds"])
        # The `long_name` attribute says "strain", but the GDR format description
        # and the radian-scale values (~0.01-0.2) show raw optical phase
        # (https://github.com/openEDI/documentation/blob/main/PoroTomo/README.md).
        raw = data["das"][:].T
        # CF-compliant per-channel UTM easting, northing and elevation
        x, y, z = (
            data[k][:].astype(np.float64) if k in data else None
            for k in ("x", "y", "z")
        )

    gauge = config.gauge_length_m
    strain_rate = np.gradient(_phase_counts_to_nanostrain(raw, gauge), dt, axis=1)
    return Sample(
        [strain_rate],
        gauge,
        config.channel_spacing_m,
        dt,
        measurement="phase",
        unit="nanostrain/s",
        channel_x_m=x,
        channel_y_m=y,
        channel_z_m=z,
    )


def _read_ridgecrest_north(path: str, config: AcquisitionConfig) -> Sample:
    # The config's gauge length (16.34 m) is from Zhai et al. 2025 (JGR, Table 1), the
    # only peer-reviewed source. The SCEDC tutorial notebook's conversion uses 8 m.
    gauge, dt = config.gauge_length_m, _dt(config)
    n_traces = config.number_of_channels
    # Fixed-size little-endian float32 traces behind the 3600-byte file header, memory-mapped.
    n_samples = ((os.path.getsize(path) - 3600) // n_traces - 240) // 4
    trace_dtype = np.dtype([("header", "V240"), ("data", "<f4", (n_samples,))])
    phase_shift = np.memmap(
        path, mode="r", dtype=trace_dtype, offset=3600, shape=(n_traces,)
    )["data"]

    strain_rate = np.gradient(
        _phase_counts_to_nanostrain(phase_shift, gauge), dt, axis=1
    )
    return Sample(
        [strain_rate],
        gauge,
        config.channel_spacing_m,
        dt,
        measurement="phase_shift",
        unit="nanostrain/s",
    )


@functools.cache
def stanford_1_channel_xy(n_traces: int) -> tuple[np.ndarray, np.ndarray]:
    """
    Per-trace east and north meters of Stanford-1 on a local tangent plane at CSV channel 1.

    Trace i is CSV channel i + 1, and traces without a CSV row are NaN. The CSV
    is downloaded once into `GEOMETRY_CACHE_DIR`.
    """
    path = os.path.join(GEOMETRY_CACHE_DIR, os.path.basename(STANFORD_1_GEOMETRY.path))
    if not os.path.exists(path):
        from .api import open_dataset

        os.makedirs(GEOMETRY_CACHE_DIR, exist_ok=True)
        downloaded = open_dataset("stanford_3").download(
            out=GEOMETRY_CACHE_DIR, files=[STANFORD_1_GEOMETRY]
        )
        os.replace(downloaded[0], path)
    ch, lon, lat = np.loadtxt(
        path, delimiter=",", skiprows=1, usecols=(1, 2, 3)
    ).T  # index, ch, long, lat
    lat0, lon0 = np.radians(lat[0]), np.radians(lon[0])
    east = (np.radians(lon) - lon0) * np.cos(lat0) * R_EARTH_M
    north = (np.radians(lat) - lat0) * R_EARTH_M
    x, y = np.full(n_traces, np.nan), np.full(n_traces, np.nan)
    trace = ch.astype(int) - 1
    keep = (trace >= 0) & (trace < n_traces)
    x[trace[keep]], y[trace[keep]] = east[keep], north[keep]
    return x, y


def _read_stanford_1(path: str, config: AcquisitionConfig) -> Sample:
    dt, strain = _read_segy(path)
    x, y = (a.copy() for a in stanford_1_channel_xy(strain.shape[0]))
    strain_rate = np.gradient(strain, dt, axis=1)
    # The cable loop turns around near channel 315 (per the dataset readme).
    return Sample(
        [strain_rate[:313, :], strain_rate[313:]],
        config.gauge_length_m,
        config.channel_spacing_m,
        dt,
        measurement="strain",
        unit=_UNDOCUMENTED_STRAIN_UNIT,
        channel_x_m=x,
        channel_y_m=y,
    )


def _read_stanford_2(path: str, config: AcquisitionConfig) -> Sample:
    dt, strain = _read_segy(path)
    x, y = _segy_channel_xy(path)
    strain_rate = np.gradient(strain, dt, axis=1)[
        25:
    ]  # the first channels are unusable
    return Sample(
        [strain_rate],
        config.gauge_length_m,
        config.channel_spacing_m,
        dt,
        measurement="strain",
        unit=_UNDOCUMENTED_STRAIN_UNIT,
        channel_x_m=x[25:] if x is not None else None,
        channel_y_m=y[25:] if y is not None else None,
    )


def _read_stanford_3(path: str, config: AcquisitionConfig) -> Sample:
    dt, strain = _read_segy(path)
    return Sample(
        [np.gradient(strain, dt, axis=1)],
        config.gauge_length_m,
        config.channel_spacing_m,
        dt,
        measurement="strain",
        unit=_UNDOCUMENTED_STRAIN_UNIT,
    )


READERS: dict[str, Callable[[str, AcquisitionConfig], Sample]] = {
    "das4microseism": _read_das4microseism,
    "das4whale": _read_das4whale,
    "fairbanks": _read_fairbanks,
    "foresee": _read_foresee,
    "fossa": _read_fossa,
    "gordas_1": _read_gordas_1,
    "gordas_2": _read_gordas_2,
    "mars": _read_mars,
    "porotomo_h": _read_porotomo_h,
    "ridgecrest_north": _read_ridgecrest_north,
    "stanford_1": _read_stanford_1,
    "stanford_2": _read_stanford_2,
    "stanford_3": _read_stanford_3,
}
