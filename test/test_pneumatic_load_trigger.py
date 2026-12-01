import importlib
from types import SimpleNamespace

import pytest

@pytest.fixture
def modules():
    return [importlib.import_module('AFL.automation.loading.' + name) for name in (
        'SensorPollingThread', 'SensorCallbackThread', 'LoadStopperDriver', 'PneumaticPressureSampleCell')]

class Clock:
    now = 0.0
    def monotonic(self):
        return self.now
    def sleep(self, seconds):
        self.now += seconds


class Poll:
    period = 0.05
    def __init__(self, clock, events, trace):
        self.clock, self.events, self.trace = clock, events, trace
    def is_alive(self):
        return True
    def begin_preclose_capture(self):
        self.started = self.clock.now
        self.phase = ('flow' if 'arm-down' in self.events else 'baseline')
        self.events.append(self.phase)
    def end_preclose_capture(self):
        pass
    def read_preclose_capture(self, n=None):
        rows = [(i * self.period, self.trace(self.phase, i))
                for i in range(1, int((self.clock.now-self.started+1e-9)/self.period)+1)]
        return rows if n is None else rows[-n:]

    def read_fresh_preclose_capture(self, after):
        now = self.clock.now-self.started
        return now, [row for row in self.read_preclose_capture() if row[0] > after]


@pytest.fixture
def rig(modules, monkeypatch, tmp_path):
    poll_module, cb_module, ls_module, cell_module = modules
    clock, events = Clock(), []
    for module in (cell_module, cb_module):
        monkeypatch.setattr(module, 'time', clock)
    monkeypatch.setenv('AFL_HOME', str(tmp_path))
    relays = SimpleNamespace(labels={}, getChannels=lambda: {},
        setChannels=lambda values: events.append(dict(values)))
    pc = SimpleNamespace(active=False)
    def timed(pressure, duration, block):
        events.append('pressure')
        pc.active, pc.deadline = True, clock.now + duration
    def stop():
        events.append('stop')
        pc.active = False
    pc.timed_dispense, pc.stop = timed, stop
    pc.dispenseRunning = lambda: pc.active and clock.now < pc.deadline
    def forbidden(*a, **kw):
        pytest.fail('unexpected external I/O')
    monkeypatch.setattr(cell_module.requests, 'get', forbidden)
    cell = cell_module.PneumaticPressureSampleCell(pc, relays,
        overrides={'load_timeout': 1, 'arm_move_delay': 0, 'vent_delay': 0})
    cell._arm_down = lambda: events.append('arm-down')
    cell.load_stopper = []
    cell._data = {}
    detector = cb_module.StopLoadCBv2(
        Poll(clock, events, lambda phase, i: 0.2 if phase == 'baseline' else 2.2),
        period=.05, load_object=cell, threshold_v_step=1, threshold_std=.1,
        sensorlabel='detector-a', filepath=tmp_path, data=cell.data)
    cell.load_stopper = [SimpleNamespace(sensorlabel='detector-a', stopper=detector, poll=detector.poll)]
    events.clear()
    return cell, detector, events


def test_preclose_baseline_then_early_flow_trigger(rig):
    cell, detector, events = rig
    cell.loadSample(load_dest_label='detector-a', preclose_baseline_s=.25, sampling_window_reads=4)
    assert events.index('baseline') < events.index('arm-down') < events.index('flow')
    assert events.index('pressure') < events.index('flow') < events.index('stop')
    assert cell.data['detector-a_stopper_baseline_voltage'] == pytest.approx(.2)
    assert cell.data['detector-a_elapsed_time_at_first_trigger'] == pytest.approx(.2)
    assert cell.data['load_stop_source'] == 'detector'
    assert cell.state == 'LOADED'


@pytest.mark.parametrize('selection', [
    {'preclose_baseline_s': .25}, {'sampling_window_reads': 4},
    {'preclose_baseline_s': None, 'sampling_window_reads': None},
    {'preclose_baseline_s': True, 'sampling_window_reads': 4},
    {'preclose_baseline_s': float('nan'), 'sampling_window_reads': 4},
    {'preclose_baseline_s': 0, 'sampling_window_reads': 4},
    {'preclose_baseline_s': .25, 'sampling_window_reads': 4.0},
    {'preclose_baseline_s': .25, 'sampling_window_reads': True},
    {'preclose_baseline_s': .25, 'sampling_window_reads': 0},
])
def test_invalid_arguments_before_any_actuation(rig, selection):
    cell, detector, events = rig
    with pytest.raises(ValueError):
        cell.loadSample(load_dest_label='detector-a', **selection)
    assert events == []
    assert cell.state == 'READY'


@pytest.mark.parametrize('label', ['', 'detector', 'detector-b', 'detector-a detector-b'])
def test_exact_detector_required(rig, label):
    cell, detector, events = rig
    with pytest.raises(ValueError):
        cell.loadSample(load_dest_label=label, preclose_baseline_s=.25, sampling_window_reads=4)
    assert events == []


@pytest.mark.parametrize('scenario', ['missing', 'unstable', 'nonfinite', 'inactive', 'ambiguous'])
def test_bad_baselines_do_not_actuate(rig, scenario):
    cell, detector, events = rig
    if scenario == 'inactive':
        detector.poll.is_alive = lambda: False
    elif scenario == 'ambiguous':
        cell.load_stopper *= 2
    elif scenario == 'missing':
        detector.poll.read_preclose_capture = lambda n=None: []
    elif scenario == 'nonfinite':
        detector.poll.trace = lambda phase, i: float('nan')
    else:
        detector.poll.trace = lambda phase, i: float(i % 2)
    with pytest.raises((ValueError, RuntimeError)):
        cell.loadSample(load_dest_label='detector-a', preclose_baseline_s=.25, sampling_window_reads=4)
    assert events in ([], ['baseline'])
    assert cell.state == 'READY'


def test_unchanged_legacy_load(rig):
    cell, detector, events = rig
    # Legacy quickbar text fields send the deprecated volume as a string.
    cell.refresh_quickbar()
    assert cell.quickbar.function_info['loadSample']['qb']['params'] == {
        'sampleVolume': {'label': 'Sample Volume (mL)', 'type': 'float', 'default': 0.3},
    }
    cell.execute(task_name='loadSample', sampleVolume='0.3')
    assert 'baseline' not in events and 'flow' not in events
    assert 'arm-down' in events and 'pressure' in events
    assert cell.state == 'LOADED'


def test_preclose_no_trigger_keeps_controller_timeout(rig):
    cell, detector, events = rig
    detector.poll.trace = lambda phase, i: 0.2
    cell.loadSample(load_dest_label='detector-a', preclose_baseline_s=.25, sampling_window_reads=4)
    assert 'stop' not in events
    assert cell.data['load_stop_source'] == 'controller_completed'
    assert cell.state == 'LOADED'


@pytest.mark.parametrize('first', [0.2, 2.2])
def test_window_uses_all_reads_and_rejects_unstable_prefix(rig, first):
    cell, detector, events = rig
    detector.poll.trace = lambda phase, i: .2 if phase == 'baseline' else first if i < 3 else 2.2
    cell.execute(task_name='loadSample', load_dest_label='detector-a',
                 preclose_baseline_s=.26, sampling_window_reads=4)
    expected = .3 if first == .2 else .2
    assert cell.data['detector-a_elapsed_time_at_first_trigger'] == pytest.approx(expected)


def test_delayed_legacy_stop_cannot_stop_a_new_generation(rig):
    cell, detector, events = rig
    cell.state = 'LOAD IN PROGRESS to detector-a'
    stale = cell._legacy_detector_context()
    cell.state = 'READY'
    def attempt_stale_stop(phase, i):
        if phase == 'flow':
            assert cell._legacy_detector_context() is None
            assert cell._stop_from_legacy_detector(stale, detector) is False
        return .2
    detector.poll.trace = attempt_stale_stop
    cell.loadSample(load_dest_label='detector-a', preclose_baseline_s=.25, sampling_window_reads=4)
    cell.state = 'LOAD IN PROGRESS to detector-a'
    assert cell._stop_from_legacy_detector(stale, detector) is False
    assert 'stop' not in events


def test_a_current_legacy_callback_still_stops(rig):
    cell, detector, events = rig
    cell.state = 'LOAD IN PROGRESS to detector-a'
    assert cell._stop_from_legacy_detector(cell._legacy_detector_context(), detector)
    assert events.count('stop') == 1


def test_late_read_started_before_capture_is_not_used(modules, monkeypatch):
    poll_module, *_ = modules
    clock = Clock()
    monkeypatch.setattr(poll_module, 'time', clock)
    sensor = SimpleNamespace(); poll = poll_module.SensorPollingThread(sensor)
    def read():
        if clock.now == 0:
            clock.sleep(.01)
            poll.begin_preclose_capture()
            return 9
        poll.terminate()
        return 2
    sensor.read = read
    poll.run()  # synchronous; no real sensor or thread started
    rows = poll.read_preclose_capture()
    assert len(rows) == 1 and rows[0][1] == 2
    assert not poll.is_alive()



def load(cell, sustain=.2, **kwargs):
    return cell.execute(task_name='loadSample', load_dest_label='detector-a',
                        preclose_baseline_s=.25, sampling_window_reads=4,
                        sustain_s=sustain, **kwargs)


@pytest.mark.parametrize('wave, expected', [
    (lambda i: 9 if i <= 3 else .2, None),
    (lambda i: 2 if i <= 3 or i >= 5 else .2, .45),
    (lambda i: 2 if i == 1 or i % 2 else 1.05, .25),
    (lambda i: 2 if i < 4 else -2, .4),
    (lambda i: 2 if i != 4 else float('nan'), .45),
    (lambda i: 2 if i < 4 else float('inf'), None),
    (lambda i: -2, .25),
])
def test_sustained_waveforms(rig, wave, expected):
    cell, detector, events = rig
    detector.poll.trace = lambda phase, i: .2 if phase == 'baseline' else wave(i)
    load(cell)
    assert events.count('stop') == int(expected is not None)
    if expected is None:
        assert cell.data['load_stop_source'] == 'controller_completed'
        assert 'detector-a_elapsed_time_at_confirmed_trigger' not in cell.data
    else:
        assert cell.data['load_stop_source'] == 'detector'
        assert cell.data['detector-a_elapsed_time_at_confirmed_trigger'] == pytest.approx(expected)
        assert cell.data['detector-a_elapsed_time_at_first_trigger'] == pytest.approx(expected-.2)


def test_buffer_gap_and_duplicate_reads_do_not_bridge(rig):
    cell, detector, events = rig
    poll = detector.poll
    def fresh(after):
        now = poll.clock.now-poll.started
        rows = [(t, 2.2) for t in (.05, .10, .15, .40, .45, .50, .55, .60) if t <= now+1e-9]
        return now, [row for row in rows if row[0] > after]
    poll.read_fresh_preclose_capture = fresh
    load(cell)
    assert cell.data['detector-a_elapsed_time_at_confirmed_trigger'] == pytest.approx(.60)


def test_stale_replayed_batch_is_not_evidence(rig):
    cell, detector, events = rig
    detector.poll.read_fresh_preclose_capture = lambda after: (.80, [(.05, 2.2), (.10, 2.2), (.15, 2.2), (.20, 2.2), (.25, 2.2)] if after < 0 else [])
    load(cell)
    assert events.count('stop') == 0


def test_external_stop_while_candidate_pending(rig, modules, monkeypatch):
    cell, detector, events = rig
    clock = modules[-1].time
    original = clock.sleep
    def sleep(seconds):
        original(seconds)
        if cell.state.startswith('LOAD IN PROGRESS') and clock.now-detector.poll.started > .11 and not cell.loadStoppedExternally:
            with cell._load_lock:
                cell._stop_active_load('external')
    monkeypatch.setattr(clock, 'sleep', sleep)
    load(cell)
    assert events.count('stop') == 1
    assert cell.data['load_stop_source'] == 'external'


@pytest.mark.parametrize('value', [True, False, None, '0.2', -1, float('nan'), float('inf'), 10.1, .96])
def test_invalid_sustain_before_actuation(rig, value):
    cell, detector, events = rig
    with pytest.raises(ValueError):
        load(cell, value)
    assert events == [] and cell.state == 'READY'


def test_capability_is_read_only(rig):
    cell, detector, events = rig
    name = 'get_load_trigger_capabilities'
    assert name in cell.unqueued.functions
    assert getattr(cell, name)() == {'sustain_s': {'min': 0, 'max': 10}}
    assert events == []
