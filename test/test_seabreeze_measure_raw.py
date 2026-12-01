"""Offline UV–Vis frame retention and queued Tiled readback coverage."""

import secrets
import time

import numpy as np
import pytest

from AFL.automation.APIServer.Driver import Driver
from AFL.automation.instrument.SeabreezeUVVis import SeabreezeUVVis


class FakeDetector:
    integration_time_micros_limits = (1_000, 10_000_000)

    def __init__(self, corrections=(False, False)):
        self.corrections = corrections
        self.integration_time = 200_000
        self.exposures = []
        self.frames = []
        self.fail = False

    def integration_time_micros(self, value):
        self.integration_time = value
        self.exposures.append(value)

    def intensities(self, *, correct_dark_counts, correct_nonlinearity):
        assert (correct_dark_counts, correct_nonlinearity) == self.corrections
        self.frames.append(self.integration_time)
        if self.fail:
            raise OSError("detector disconnected")
        offset = 2 * (len(self.frames) - 1)
        return np.array([9000, 10 + offset, 20 + offset, 30 + offset])


@pytest.fixture
def driver(monkeypatch):
    # Run the real AFL configuration and dispatch, replacing only the SeaBreeze
    # constructor/device and guarding against entry into reference processing.
    driver = SeabreezeUVVis.__new__(SeabreezeUVVis)
    Driver.__init__(driver, name="SeabreezeUVVis", defaults=driver.gather_defaults(),
                    overrides={"exposure": 0.2, "correct_dark_counts": True,
                               "correct_nonlinearity": True, "use_dark_spectrum": True,
                               "air": "missing-air-id", "dark": "missing-dark-id",
                               "reference": "missing-reference-id"})
    driver.spectrometer = FakeDetector()
    driver.wavelengths = np.array([190.0, 250.0, 500.0, 1000.0])
    driver.device_description = "offline fake"

    def forbidden(*args, **kwargs):
        pytest.fail("Raw acquisition must not access references or reduction")

    for name in ("measure", "reduce", "_reference_locator", "_load_reference",
                 "_has_reference", "_save_reference"):
        monkeypatch.setattr(driver, name, forbidden)
    return driver


def assert_raw_dataset(dataset, frames):
    assert set(dataset.data_vars) == {"all_spectra", "spectrum_raw", "spectrum_raw_std"}
    assert dataset["all_spectra"].dims == ("frame", "wavelength")
    assert dataset["spectrum_raw"].dims == ("wavelength",)
    assert "wavelength" in dataset.coords
    assert dataset.wavelength.attrs["units"] == "nm"
    np.testing.assert_array_equal(dataset.wavelength, [250, 500, 1000])
    np.testing.assert_array_equal(dataset.all_spectra, frames)
    np.testing.assert_array_equal(dataset.spectrum_raw, np.mean(frames, axis=0))
    np.testing.assert_array_equal(dataset.spectrum_raw_std, np.std(frames, axis=0))
    for name in dataset.data_vars:
        assert dataset[name].attrs["units"] == "counts"


def test_raw_defaults_bypass_references_and_keep_full_axis(driver):
    config_before = driver.config.config.copy()
    dataset = driver.measure_raw()
    assert_raw_dataset(dataset, [[10, 20, 30]])
    assert dataset.attrs["exposure_seconds"] == 0.1
    assert dataset.attrs["n_frames"] == 1
    assert driver.spectrometer.exposures == [100_000, 200_000]
    assert driver.config.config == config_before


@pytest.mark.parametrize("kwargs, field", [
    ({"n_frames": 0}, "n_frames"), ({"n_frames": True}, "n_frames"),
    ({"n_frames": 1.5}, "n_frames"), ({"exposure": 0}, "exposure"),
    ({"exposure": True}, "exposure"), ({"exposure": float("nan")}, "exposure"),
    ({"exposure": 1e308}, "exposure"), ({"exposure": 0.0000001}, "exposure"),
    ({"exposure": 0.0005}, "exposure"), ({"exposure": 11}, "exposure"),
])
def test_raw_rejects_bad_arguments_without_hardware_io(driver, kwargs, field):
    with pytest.raises(ValueError, match=field):
        driver.measure_raw(**kwargs)
    assert driver.spectrometer.exposures == driver.spectrometer.frames == []


def test_raw_restores_exposure_after_failed_read(driver):
    driver.spectrometer.fail = True
    with pytest.raises(OSError, match="disconnected"):
        driver.measure_raw(exposure=0.15)
    assert driver.spectrometer.exposures == [150_000, 200_000]
    assert driver.config["exposure"] == 0.2


def queued_tiled_round_trip(driver, monkeypatch, tmp_path, task):
    from flask_jwt_extended import create_access_token
    from tiled.client import Context, from_context
    from tiled.catalog import in_memory
    from tiled.server.app import build_app
    from AFL.automation.APIServer.APIServer import APIServer
    from AFL.automation.APIServer.data.DataTiled import DataTiled

    app = build_app(in_memory(writable_storage=tmp_path / "arrays"))
    with Context.from_app(app) as context:
        client = from_context(context, structure_clients="dask")
        client.create_container(key="run_documents")
        # Substitute only the connection, not the catalog, serialization or writes.
        monkeypatch.setattr("tiled.client.from_uri", lambda *a, **kw: client)
        data = DataTiled("offline fixture", None, tmp_path / "backup")
        data["sample_uuid"] = "offline-raw-sample"
        server = APIServer("offline-raw", data=data)
        server.add_standard_routes()
        server.create_queue(driver)
        http = server.app.test_client()
        server.app.config["JWT_SECRET_KEY"] = secrets.token_hex(32)
        with server.app.app_context():
            token = create_access_token(identity="offline-test")
        assert task["task_name"] in http.get("/get_queued_commands").get_json()

        response = http.post("/enqueue", json=task,
                             headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        task_id = response.get_data(as_text=True)
        assert server.task_queue.qsize() == 1
        server.init()
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                history, _, _ = http.get("/get_queue").get_json()
                record = next((entry for entry in history if entry["uuid"] == task_id), None)
                if record is not None:
                    break
                time.sleep(0.02)
            else:
                pytest.fail(f"Missing queue completion for {task_id}")
        finally:
            # Unblock a waiting daemon with a stop sentinel. This AFL revision's
            # terminate implementation omits MutableQueue.put's required loc.
            daemon = server.queue_daemon
            daemon.stop = True
            daemon.paused = False
            monkeypatch.setattr(daemon, "terminate", lambda: None)
            server.task_queue.put(None, loc=0)
            daemon.join(timeout=5)
            assert not daemon.is_alive()

        assert record["meta"]["exit_state"] == "Success!", record
        assert record["meta"]["tiled_status"] == "written", data.last_tiled_error
        assert record["meta"]["tiled_entry_id"] == task_id
        dataset = client["run_documents"][task_id].read().load()
        assert dataset.attrs["uuid"] == task_id
        assert dataset.attrs["task_name"] == task["task_name"]
        assert dataset.attrs["sample_uuid"] == "offline-raw-sample"
        assert not (tmp_path / "backup").exists()
        if task["task_name"] == "save_reference":
            # The production reduction reader must still resolve the newly active entry.
            slot = task["reference_name"]
            mean, std = driver._load_reference(slot)
            np.testing.assert_array_equal(mean, dataset.spectrum_raw)
            np.testing.assert_array_equal(std, dataset.spectrum_raw_std)
        return task_id, dataset


def test_queued_raw_round_trips_through_tiled(driver, monkeypatch, tmp_path):
    _, dataset = queued_tiled_round_trip(
        driver, monkeypatch, tmp_path,
        {"task_name": "measure_raw", "n_frames": 2, "exposure": 0.125},
    )
    assert_raw_dataset(dataset, [[10, 20, 30], [12, 22, 32]])
    assert driver.spectrometer.frames == [125_000, 125_000]
    assert dataset.attrs["exposure_seconds"] == 0.125
    assert dataset.attrs["n_frames"] == 2
    assert driver.config["air"] == "missing-air-id"
    assert driver.config["dark"] == "missing-dark-id"
    assert driver.config["reference"] == "missing-reference-id"


@pytest.mark.parametrize("slot", ["dark", "reference"])
@pytest.mark.parametrize("source", ["local", "tiled"])
def test_queued_calibration_registers_and_keeps_frames(slot, source, monkeypatch, tmp_path):
    local_path = tmp_path / f"{slot}.npz"
    locators = {name: f"old-{name}-id" for name in ("dark", "reference", "air")}
    if source == "local":
        locators[slot] = str(local_path)
    driver = SeabreezeUVVis.__new__(SeabreezeUVVis)
    Driver.__init__(driver, name="SeabreezeUVVis", defaults=driver.gather_defaults(),
                    overrides={**locators, "exposure": 0.2, "correct_dark_counts": True,
                               "correct_nonlinearity": True})
    driver.spectrometer = FakeDetector(corrections=(True, True))
    driver.wavelengths = np.array([190.0, 250.0, 500.0, 1000.0])
    driver.device_description = "offline fake"
    driver._reference_cache = {}
    task_id, dataset = queued_tiled_round_trip(
        driver, monkeypatch, tmp_path,
        {"task_name": "save_reference", "reference_name": slot, "n_frames": 2,
         "exposure": 0.1250005},
    )
    assert driver.config[slot] == task_id
    assert all(driver.config[name] == locators[name] for name in locators if name != slot)
    assert driver.spectrometer.frames == [125_000, 125_000]
    assert driver.spectrometer.exposures == [125_000]
    assert dataset.attrs["mode"] == "reference"
    assert dataset.attrs["reference_name"] == slot
    assert dataset.attrs[f"{slot}_source"] == source
    assert dataset.attrs[f"{slot}_locator"] == locators[slot]
    if source == "local":
        with np.load(local_path) as archive:
            assert set(archive.files) == {"wavelength", "spectrum_mean", "spectrum_std"}
            np.testing.assert_array_equal(archive["wavelength"], dataset.wavelength)
            np.testing.assert_array_equal(archive["spectrum_mean"], dataset.spectrum_raw)
            np.testing.assert_array_equal(archive["spectrum_std"], dataset.spectrum_raw_std)
    assert_raw_dataset(dataset, [[10, 20, 30], [12, 22, 32]])
    assert dataset.attrs["exposure_seconds"] == 0.125
    assert dataset.attrs["n_frames"] == 2
