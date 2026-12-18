"""`daspull.readers` on small synthetic block files, one per file layout."""

from __future__ import annotations

import subprocess
import sys

import numpy as np
import pytest

from daspull.datasets.acquisition import AcquisitionSelectionError

h5py = pytest.importorskip("h5py")
readers = pytest.importorskip("daspull.readers")


def test_import_daspull_does_not_load_the_readers():
    # The readers' dependencies are an optional extra, so the core package must not need them.
    code = "import sys, daspull; print('daspull.readers' in sys.modules, 'h5py' in sys.modules)"
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout
    assert out.split() == ["False", "False"]


def test_every_reader_names_a_configured_dataset():
    from daspull.datasets import DATASETS

    assert set(readers.READERS) <= set(DATASETS)


def test_unknown_dataset_is_refused(tmp_path):
    with pytest.raises(ValueError, match="no reader"):
        readers.read_block(tmp_path / "x.h5", "valencia")


def test_foresee_takes_settings_from_the_config(tmp_path):
    raw = np.arange(12, dtype=np.float32).reshape(3, 4)
    path = tmp_path / "block.hdf5"
    with h5py.File(path, "w") as f:
        f["raw"] = raw
    sample = readers.read_block(path, "foresee")
    np.testing.assert_array_equal(sample.segments[0], raw)
    assert (sample.gauge_m, sample.ds_m, sample.dt_s) == (10, 2, 1 / 125)


def _quakeflow_file(path, unit="microstrain/s"):
    with h5py.File(path, "w") as f:
        d = f.create_dataset("data", data=np.ones((2, 5), dtype=np.float32))
        d.attrs.update(gauge_length_m=8.1676, dx_m=5.1048, dt_s=0.01, unit=unit)


def test_gordas_2_needs_an_acquisition_selection(tmp_path):
    path = tmp_path / "block.h5"
    _quakeflow_file(path)
    with pytest.raises(AcquisitionSelectionError):
        readers.read_block(path, "gordas_2")
    sample = readers.read_block(path, "gordas_2", channel_spacing=5.105)
    np.testing.assert_array_equal(sample.segments[0], np.full((2, 5), 1000.0))
    assert sample.unit == "nanostrain/s"


def test_quakeflow_file_with_a_foreign_unit_is_refused(tmp_path):
    path = tmp_path / "block.h5"
    _quakeflow_file(path, unit="strain")
    with pytest.raises(ValueError, match="microstrain"):
        readers.read_block(path, "mars")


def test_ridgecrest_trace_length_comes_from_the_file_size(tmp_path):
    n_traces, n_samples = 1250, 7
    traces = np.zeros(
        n_traces, dtype=[("header", "V240"), ("data", "<f4", (n_samples,))]
    )
    traces["data"] = np.arange(n_samples, dtype=np.float32)
    path = tmp_path / "block.segy"
    with open(path, "wb") as f:
        f.write(b"\0" * 3600)
        f.write(traces.tobytes())
    sample = readers.read_block(path, "ridgecrest_north")
    assert sample.segments[0].shape == (n_traces, n_samples)
    # a linear phase ramp is a constant strain rate
    np.testing.assert_allclose(
        sample.segments[0], sample.segments[0][0, 0], rtol=1e-5
    )  # float32


def test_das4microseism_splits_at_position_jumps(tmp_path):
    scipy_io = pytest.importorskip("scipy.io")
    pos = np.array([0, 4, 8, 12, 500, 504, 508], dtype=float)
    path = tmp_path / "block.mat"
    scipy_io.savemat(
        path,
        {
            "info_GL_m": [[8.16]],
            "x1_position_m": pos[None, :],
            "info_sampling_frequency_Hz": [[50.0]],
            "data": np.random.default_rng(0).normal(size=(7, 10)),
        },
    )
    sample = readers.read_block(path, "das4microseism")
    assert [s.shape[0] for s in sample.segments] == [4, 3]
    assert sample.ds_m == 4.0
    np.testing.assert_array_equal(sample.channel_x_m, pos)


def test_stanford_3_reads_segy_and_needs_a_selection(tmp_path):
    segyio = pytest.importorskip("segyio")
    path = tmp_path / "block.sgy"
    spec = segyio.spec()
    spec.format, spec.samples, spec.tracecount = 5, list(range(6)), 3
    with segyio.create(str(path), spec) as f:
        f.bin.update({segyio.BinField.Interval: 10000})  # 10 ms
        for i in range(3):
            f.header[i] = {segyio.TraceField.TRACE_SEQUENCE_LINE: i + 1}
            f.trace[i] = np.arange(6, dtype=np.float32) * (i + 1)
    with pytest.raises(AcquisitionSelectionError):
        readers.read_block(path, "stanford_3")
    sample = readers.read_block(path, "stanford_3", gauge_length=4, sampling_rate=100)
    assert (sample.gauge_m, sample.ds_m, sample.dt_s) == (4, 8.16, 0.01)
    np.testing.assert_allclose(
        sample.segments[0], np.arange(1, 4)[:, None] * 100.0 * np.ones((3, 6))
    )
