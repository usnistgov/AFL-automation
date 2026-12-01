import sys
import types

import numpy as np
import pytest

from AFL.automation.instrument.SeabreezeUVVis import SeabreezeUVVis


@pytest.fixture
def seabreeze_sdk(monkeypatch):
    class _SeaBreezeError(Exception):
        pass

    state = types.SimpleNamespace(
        error_type=_SeaBreezeError,
        devices=[],
        backend=None,
        discovery_calls=0,
        opened_devices=[],
        spectrometers=[],
        discovery_error=None,
        open_error=None,
        wavelength_error=None,
        exposure_error=None,
    )

    class _SeaBreeze:
        @staticmethod
        def use(backend):
            state.backend = backend

    def list_devices():
        state.discovery_calls += 1
        if state.discovery_error is not None:
            raise state.discovery_error
        return state.devices

    class _Spectrometer:
        def __init__(self, device):
            state.opened_devices.append(device)
            device.is_open = True
            if state.open_error is not None:
                raise state.open_error
            self.device = device
            self.model = device.model
            self.serial_number = device.serial_number
            self.integration_time = None
            state.spectrometers.append(self)

        def wavelengths(self):
            if state.wavelength_error is not None:
                raise state.wavelength_error
            return np.array([400.0, 500.0, 600.0])

        def integration_time_micros(self, value):
            if state.exposure_error is not None:
                raise state.exposure_error
            self.integration_time = value

        def close(self):
            self.device.close()

    spectrometers = types.ModuleType("seabreeze.spectrometers")
    spectrometers.SeaBreezeError = _SeaBreezeError
    spectrometers.Spectrometer = _Spectrometer
    spectrometers.list_devices = list_devices
    module = sys.modules[SeabreezeUVVis.__module__]
    monkeypatch.setattr(module, "seabreeze", _SeaBreeze())
    monkeypatch.setitem(sys.modules, "seabreeze.spectrometers", spectrometers)
    return state


def _spectrometer_device(serial="TEST-USB-001", model="USB4000", is_open=False):
    device = types.SimpleNamespace(
        model=model, serial_number=serial, is_open=is_open, closed=False
    )

    def close():
        device.is_open = False
        device.closed = True

    device.close = close
    return device


def test_init_raises_actionable_error_when_seabreeze_cannot_load(monkeypatch):
    class _MissingSeaBreeze:
        @staticmethod
        def use(backend):
            raise ModuleNotFoundError("No module named 'seabreeze'")

    module = sys.modules[SeabreezeUVVis.__module__]
    monkeypatch.setattr(module, "seabreeze", _MissingSeaBreeze())

    with pytest.raises(RuntimeError, match="SeaBreeze could not be loaded") as error:
        SeabreezeUVVis()

    assert "AFL-automation[seabreeze]" in str(error.value)


@pytest.mark.parametrize("backend", ["cseabreeze", "pyseabreeze"])
@pytest.mark.parametrize("device_serial", [None, "TEST-USB-001"])
def test_init_raises_actionable_error_when_no_spectrometer_is_detected(
    seabreeze_sdk, capsys, backend, device_serial
):
    with pytest.raises(RuntimeError, match="did not detect any spectrometers") as error:
        SeabreezeUVVis(backend=backend, device_serial=device_serial)

    assert "USB" in str(error.value)
    assert seabreeze_sdk.backend == backend
    assert seabreeze_sdk.opened_devices == []
    assert "Connected UV-Vis" not in capsys.readouterr().out


@pytest.mark.parametrize("error_type", ["seabreeze", PermissionError, ImportError])
def test_init_reports_usb_discovery_failures(seabreeze_sdk, error_type):
    if error_type == "seabreeze":
        error_type = seabreeze_sdk.error_type
    cause = error_type("USB discovery failed")
    seabreeze_sdk.discovery_error = cause

    with pytest.raises(RuntimeError, match="could not discover UV-Vis") as error:
        SeabreezeUVVis()

    assert error.value.__cause__ is cause
    assert "permissions" in str(error.value)
    assert seabreeze_sdk.opened_devices == []


@pytest.mark.parametrize("backend", ["cseabreeze", "pyseabreeze"])
def test_init_reports_first_available_device_and_initializes_it(seabreeze_sdk, capsys, backend):
    busy_device = _spectrometer_device(serial="TEST-BUSY", is_open=True)
    available_device = _spectrometer_device()
    seabreeze_sdk.devices = [busy_device, available_device]

    driver = SeabreezeUVVis(backend=backend, overrides={"exposure": 0.2})

    assert seabreeze_sdk.backend == backend
    assert seabreeze_sdk.discovery_calls == 1
    assert seabreeze_sdk.opened_devices == [available_device]
    assert driver.spectrometer.integration_time == 200_000
    np.testing.assert_array_equal(driver.wavelengths, [400.0, 500.0, 600.0])
    message = "Connected UV-Vis spectrometer: USB4000 (serial TEST-USB-001)."
    assert message in capsys.readouterr().out
    assert driver.status() == [message]


def test_init_connects_to_requested_serial_number(seabreeze_sdk, capsys):
    requested_device = _spectrometer_device(serial="TEST-USB-002", model="FLAME-S")
    seabreeze_sdk.devices = [_spectrometer_device(), requested_device]

    driver = SeabreezeUVVis(device_serial="TEST-USB-002")

    assert seabreeze_sdk.opened_devices == [requested_device]
    assert driver.spectrometer.serial_number == "TEST-USB-002"
    assert "FLAME-S (serial TEST-USB-002)" in capsys.readouterr().out


def test_init_rejects_missing_serial_and_lists_detected_devices(seabreeze_sdk):
    seabreeze_sdk.devices = [_spectrometer_device()]

    with pytest.raises(RuntimeError, match="did not detect the requested spectrometer") as error:
        SeabreezeUVVis(device_serial="TEST-MISSING")

    assert "TEST-MISSING" in str(error.value)
    assert "USB4000 (serial TEST-USB-001)" in str(error.value)
    assert seabreeze_sdk.opened_devices == []


@pytest.mark.parametrize("device_serial", [None, "TEST-USB-001"])
def test_init_rejects_devices_already_in_use(seabreeze_sdk, device_serial):
    seabreeze_sdk.devices = [_spectrometer_device(is_open=True)]

    with pytest.raises(RuntimeError, match="already in use"):
        SeabreezeUVVis(device_serial=device_serial)

    assert seabreeze_sdk.opened_devices == []


@pytest.mark.parametrize("failure_stage", ["open_error", "wavelength_error", "exposure_error"])
def test_init_rejects_device_that_cannot_be_initialized(seabreeze_sdk, capsys, failure_stage):
    seabreeze_sdk.devices = [_spectrometer_device()]
    cause = seabreeze_sdk.error_type("Device disconnected")
    setattr(seabreeze_sdk, failure_stage, cause)

    with pytest.raises(RuntimeError, match="Could not initialize UV-Vis spectrometer") as error:
        SeabreezeUVVis()

    assert error.value.__cause__ is cause
    assert "USB4000 (serial TEST-USB-001)" in str(error.value)
    assert "Connected UV-Vis" not in capsys.readouterr().out
    assert seabreeze_sdk.devices[0].closed


class _Array:
    def __init__(self, value):
        self.value = value

    def __getitem__(self, key):
        assert key == ()
        return self.value


class _LazyArray:
    """Minimal dask-like array that materializes through NumPy conversion."""

    def __init__(self, value):
        self.value = value
        self.converted = False

    def __array__(self, dtype=None):
        self.converted = True
        return np.asarray(self.value, dtype=dtype)


class _TiledClient:
    def __init__(self, entries):
        self.entries = entries

    def __getitem__(self, key):
        if key == "run_documents":
            return self.entries
        raise KeyError(key)


def test_load_tiled_reference_uses_configured_tiled_locator():
    raw = np.array([1.0, 2.0])
    raw_std = np.array([0.1, 0.2])
    lazy_raw = _LazyArray(raw)
    lazy_raw_std = _LazyArray(raw_std)
    client = _TiledClient({
        "entry-123": {
            "spectrum_raw": _Array(lazy_raw),
            "spectrum_raw_std": _Array(lazy_raw_std),
        }
    })
    driver = object.__new__(SeabreezeUVVis)
    driver.config = {"air": "entry-123"}
    driver.data = types.SimpleNamespace(tiled_client=client)

    spectrum, spectrum_std = driver._load_tiled_reference("air")

    np.testing.assert_array_equal(spectrum, raw)
    np.testing.assert_array_equal(spectrum_std, raw_std)
    assert isinstance(spectrum, np.ndarray)
    assert isinstance(spectrum_std, np.ndarray)
    assert lazy_raw.converted
    assert lazy_raw_std.converted


def test_load_local_reference_uses_npz_locator(tmp_path):
    driver = object.__new__(SeabreezeUVVis)
    driver.config = {"reference": "reference.npz"}
    driver._reference_cache = {}
    driver._reference_directory = tmp_path
    driver.wavelengths = np.array([0.0, 400.0, 500.0])
    saved_path = driver._save_reference(
        np.array([12.0, 15.0]),
        np.array([0.2, 0.3]),
        "reference",
    )
    driver._reference_cache = {}

    spectrum, spectrum_std = driver._load_reference("reference")

    assert driver._reference_source("reference") == "local"
    assert saved_path == tmp_path / "reference.npz"
    np.testing.assert_array_equal(spectrum, [12.0, 15.0])
    np.testing.assert_array_equal(spectrum_std, [0.2, 0.3])


def test_reference_path_accepts_an_absolute_custom_location(tmp_path):
    driver = object.__new__(SeabreezeUVVis)
    custom_path = tmp_path / "custom" / "reference.npz"
    driver.config = {"reference": str(custom_path)}
    driver._reference_directory = tmp_path / "uvvis"

    assert driver._reference_path("reference") == custom_path


def test_save_reference_path_uses_existing_reference_filename(tmp_path):
    driver = object.__new__(SeabreezeUVVis)
    driver.config = {"reference": str(tmp_path / "uvvis" / "reference_spectrum.npz"),
                     "exposure": 0.2}
    driver._reference_cache = {}
    driver._reference_directory = tmp_path / "uvvis"
    driver.wavelengths = np.array([0.0, 400.0, 500.0])
    driver._acquire_spectra = lambda n_frames: np.array([[10.0, 20.0]])
    log_messages = []
    driver.log_info = log_messages.append

    dataset = driver.save_reference(path=str(tmp_path / "custom-references"))
    expected_path = tmp_path / "custom-references" / "reference_spectrum.npz"

    assert driver.config["reference"] == str(expected_path)
    assert expected_path.is_file()
    assert dataset.attrs["reference_path"] == str(expected_path)
    assert dataset.attrs["exposure_seconds"] == 0.2
    assert dataset.attrs["n_frames"] == 1
    np.testing.assert_array_equal(dataset.all_spectra, [[10.0, 20.0]])
    assert str(expected_path) in log_messages[-1]


def test_tiled_locator_requires_tiled_connection():
    driver = object.__new__(SeabreezeUVVis)
    driver.config = {"dark": "QD-reference"}

    with pytest.raises(ValueError, match="requires an initialized Tiled connection"):
        driver._load_reference("dark")


def test_reference_locator_must_be_nonempty():
    driver = object.__new__(SeabreezeUVVis)
    driver.config = {"reference": ""}

    with pytest.raises(ValueError, match="must be a non-empty string"):
        driver._reference_source("reference")


def test_measure_uses_measure_mode_and_only_raw_spectrum_names(tmp_path):
    driver = object.__new__(SeabreezeUVVis)
    driver.config = {
        "reference": "reference.npz",
        "air": "air.npz",
        "dark": "dark.npz",
        "save_single_scan": False,
    }
    driver._reference_cache = {}
    driver._reference_directory = tmp_path
    driver.wavelengths = np.array([0.0, 400.0, 500.0])
    driver._acquire_spectra = lambda n_frames: np.array(
        [[10.0, 20.0], [14.0, 24.0]]
    )

    dataset = driver.measure(n_frames=2)

    assert dataset.attrs["mode"] == "measure"
    assert "spectrum_raw" in dataset
    assert "spectrum_raw_std" in dataset
    assert "spectrum" not in dataset
    assert "spectrum_std" not in dataset


def test_measure_attaches_reduction_results_from_reduce(tmp_path):
    driver = object.__new__(SeabreezeUVVis)
    driver.config = {
        "reference": "reference.npz",
        "air": "air.npz",
        "dark": "dark.npz",
        "save_single_scan": False,
    }
    driver._reference_cache = {}
    driver._reference_directory = tmp_path
    driver.wavelengths = np.array([0.0, 400.0, 500.0])
    driver._acquire_spectra = lambda n_frames: np.array(
        [[10.0, 20.0], [14.0, 24.0]]
    )
    driver.reduce = lambda *args, **kwargs: {
        "transmission": np.array([0.5, 0.6]),
        "transmission_std": np.array([0.01, 0.02]),
        "extinction": np.array([0.3, 0.2]),
        "extinction_std": np.array([0.01, 0.02]),
    }

    dataset = driver.measure(n_frames=2, reduced=True)

    np.testing.assert_array_equal(dataset["transmission"], [0.5, 0.6])
    np.testing.assert_array_equal(dataset["extinction"], [0.3, 0.2])


def test_measure_limits_dataset_and_reduction_to_requested_wavelengths(tmp_path):
    driver = object.__new__(SeabreezeUVVis)
    driver.config = {
        "reference": "reference.npz",
        "air": "air.npz",
        "dark": "dark.npz",
        "save_single_scan": False,
    }
    driver._reference_cache = {}
    driver._reference_directory = tmp_path
    driver.wavelengths = np.array([0.0, 400.0, 500.0, 600.0])
    driver._acquire_spectra = lambda n_frames: np.array(
        [[10.0, 20.0, 30.0], [14.0, 24.0, 34.0]]
    )
    captured = {}

    def reduce(data_mean, data_std, **kwargs):
        captured["mean"] = data_mean
        captured["mask"] = kwargs["wavelength_mask"]
        return {
            "transmission": np.array([0.5, 0.6]),
            "transmission_std": np.array([0.01, 0.02]),
            "extinction": np.array([0.3, 0.2]),
            "extinction_std": np.array([0.01, 0.02]),
        }

    driver.reduce = reduce

    dataset = driver.measure(n_frames=2, reduced=True, wavelengths=[450, 650])

    np.testing.assert_array_equal(dataset["wavelength"], [500.0, 600.0])
    np.testing.assert_array_equal(dataset["all_spectra"], [[20.0, 30.0], [24.0, 34.0]])
    np.testing.assert_array_equal(captured["mean"], [22.0, 32.0])
    np.testing.assert_array_equal(captured["mask"], [False, True, True])


@pytest.mark.parametrize(
    "wavelengths",
    ([500], [500, 500], [600, 500], (400, 500), ["400", 500], [1200, 1300]),
)
def test_measure_rejects_invalid_wavelength_ranges(tmp_path, wavelengths):
    driver = object.__new__(SeabreezeUVVis)
    driver.config = {
        "reference": "reference.npz",
        "air": "air.npz",
        "dark": "dark.npz",
        "save_single_scan": False,
    }
    driver._reference_cache = {}
    driver._reference_directory = tmp_path
    driver.wavelengths = np.array([0.0, 400.0, 500.0])
    driver._acquire_spectra = lambda n_frames: np.array([[10.0, 20.0]])

    with pytest.raises(ValueError, match="wavelengths"):
        driver.measure(n_frames=1, wavelengths=wavelengths)


def test_post_tiled_finalize_updates_tiled_locator():
    driver = object.__new__(SeabreezeUVVis)
    driver.config = {"air": "old-entry"}
    driver.log_info = lambda message: None

    driver.post_tiled_finalize(
        {"task_name": "save_reference", "reference_name": "air"},
        "entry-123",
    )

    assert driver.config["air"] == "entry-123"


def test_post_tiled_finalize_saves_dark_entry_id():
    driver = object.__new__(SeabreezeUVVis)
    driver.config = {"dark": "old-dark-entry"}

    driver.post_tiled_finalize(
        {"task_name": "measure", "set_dark": True},
        "dark-entry-123",
    )

    assert driver.config["dark"] == "dark-entry-123"


def test_post_tiled_finalize_promotes_local_save_reference_to_tiled():
    driver = object.__new__(SeabreezeUVVis)
    driver.config = {"reference": "reference.npz"}
    driver.log_info = lambda message: None

    driver.post_tiled_finalize(
        {"task_name": "save_reference", "reference_name": "reference"},
        "entry-123",
    )

    assert driver.config["reference"] == "entry-123"


def test_reduce_subtracts_dark_from_sample_and_reference():
    driver = object.__new__(SeabreezeUVVis)
    driver.config = {"use_dark_spectrum": True}
    sample = np.array([50.0, 30.0])
    sample_std = np.array([2.0, 3.0])
    reference = np.array([90.0, 50.0])
    reference_std = np.array([4.0, 5.0])
    dark = np.array([10.0, 10.0])
    dark_std = np.array([1.0, 2.0])
    driver._load_reference = lambda name: {
        "reference": (reference, reference_std),
        "dark": (dark, dark_std),
    }[name]

    result = driver.reduce(sample, sample_std)

    numerator = sample - dark
    denominator = reference - dark
    expected_transmission = numerator / (denominator + 1e-3)
    expected_std = np.sqrt(
        (sample_std / denominator) ** 2
        + (numerator * reference_std / denominator**2) ** 2
        + ((sample - reference) * dark_std / denominator**2) ** 2
    )
    np.testing.assert_allclose(result["transmission"], expected_transmission)
    np.testing.assert_allclose(result["transmission_std"], expected_std)
    np.testing.assert_allclose(result["extinction"], -np.log10(expected_transmission))
    np.testing.assert_allclose(result["transmission"], expected_transmission)

    transmission_only = driver.reduce(sample, sample_std, absorbance=False)

    assert set(transmission_only) == {"transmission", "transmission_std"}

    absorbance_only = driver.reduce(sample, sample_std, transmission=False)

    assert set(absorbance_only) == {"extinction", "extinction_std"}
    with pytest.raises(ValueError, match="At least one"):
        driver.reduce(
            sample,
            sample_std,
            transmission=False,
            absorbance=False,
        )


def test_dark_spectrum_subtraction_is_disabled_by_default():
    assert SeabreezeUVVis.defaults["use_dark_spectrum"] is False


def test_reduce_can_skip_dark_spectrum_with_a_per_call_override():
    driver = object.__new__(SeabreezeUVVis)
    driver.config = {"use_dark_spectrum": True}
    sample = np.array([50.0, 30.0])
    sample_std = np.array([2.0, 3.0])
    reference = np.array([90.0, 50.0])
    reference_std = np.array([4.0, 5.0])

    def load_reference(name):
        if name == "dark":
            raise AssertionError("dark spectrum should not be loaded")
        return reference, reference_std

    driver._load_reference = load_reference
    result = driver.reduce(sample, sample_std, use_dark_spectrum=False)

    expected_transmission = sample / (reference + 1e-3)
    expected_std = np.sqrt(
        (sample_std / reference) ** 2
        + (sample * reference_std / reference**2) ** 2
    )
    np.testing.assert_allclose(result["transmission"], expected_transmission)
    np.testing.assert_allclose(result["transmission_std"], expected_std)
