'''
Tests for the Thevenin Calibration workspace: the session that records each
tube and fits the source (``plugins/thevenin/session.py``), its settings,
the loader that lists accepted sessions, and the wizard.

psi is not run. The session is given a runner that creates the recording
folder the way `CalibrationSettings._run_cal` does, and a loader that
returns synthetic recordings of tubes driven by a known source.
'''
import json
from pathlib import Path

import enaml
import numpy as np
import pytest
import yaml

from cftscal import thevenin as th
from cftscal.objects import (
    CalibrationManager, CFTSTheveninCalibration, CFTSTheveninLoader, Thevenin,
)
from cftscal.plugins.thevenin import session as session_module
from cftscal.plugins.thevenin.session import (
    TheveninSession, TubeRecording, tube_preferences,
)
from cftscal.plugins.thevenin.settings import TheveninCalibrationSettings

from .test_thevenin import SIGNATURE, make_tubes


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv('CFTSCAL_ROOT', str(tmp_path))
    return tmp_path


class FakePsi:
    '''
    Stands in for psi and the recordings it makes.

    Each run creates a folder with ``metadata.json``, as
    `CalibrationSettings._run_cal` does. Loading it returns the synthetic
    recording of the tube named in the metadata, multiplied by the next
    value in `scales` (1 when it is empty), so a test can make a recording
    differ from the others.
    '''

    def __init__(self):
        tubes, self.lengths = make_tubes()
        self.responses = {r.coupler: r for _, r in tubes}
        self.scales = []
        self.signature = SIGNATURE
        self.calls = []
        self.record_nothing = False
        self.count = 0

    def run(self, path, paradigm, env, metadata, extra_args):
        self.calls.append((path, paradigm, env, metadata, extra_args))
        if self.record_nothing:
            return None
        self.count += 1
        path = Path(str(path).replace('{date_time}', f'20260101-0000{self.count:02d}'))
        path.mkdir(parents=True)
        (path / 'metadata.json').write_text(json.dumps(metadata))
        return path

    def load(self, path, level):
        assert level == th.LEVEL
        metadata = json.loads((Path(path) / 'metadata.json').read_text())
        r = self.responses[metadata['coupler']]
        scale = self.scales.pop(0) if self.scales else 1
        return th.ChirpResponse(**{
            **vars(r), 'P': r.P * scale, 'path': Path(path), 'runs': [Path(path)],
            'signature': self.signature,
        })


@pytest.fixture
def psi():
    return FakePsi()


@pytest.fixture
def session(root, psi):
    return TheveninSession(
        path=root / 'thevenin' / 'MMM9' / '20260101-000000',
        starship='MMM9', connection_name='starship_X',
        connection_label='Starship X', gain=40, output='primary',
        tube_set=th.TUBE_SETS['steel'], temperature=22,
        env={'CFTSCAL_TEST_STARSHIP': 'starship_X'},
        runner=psi.run, loader=psi.load,
    )


def record_all(session, repeats=2):
    for tube in session.tubes:
        for _ in range(repeats):
            session.record(tube)


def thevenin_manager():
    manager = CalibrationManager(Thevenin)
    manager.loaders.append(CFTSTheveninLoader())
    return manager


################################################################################
# Stimulus
################################################################################
def test_preferences_set_the_stimulus():
    prefs = tube_preferences('secondary')
    items = {}
    for group in prefs['context']['parameters'].values():
        items.update(group)
    s = th.STIMULUS
    for name in ('hw_ao_chirp_start_frequency', 'hw_ao_chirp_end_frequency',
                 'hw_ao_chirp_duration', 'hw_ao_iti_duration', 'hw_ao_averages',
                 'hw_ao_chirp_max_correction'):
        assert eval(items[name]['expression']) == s[name]
        assert items[name]['rove'] is False
    # Enum parameters are saved by their key in the drop-down
    assert items['hw_ao_chirp_window']['selected'] == 'Hann'
    assert items['hw_ao_chirp_equalize']['selected'] == 'yes'
    assert items['system_output']['selected'] == 'secondary'
    # The level is roved over the in-ear calibration's levels
    assert items['hw_ao_chirp_level']['rove'] is True
    settings = prefs['context']['selectors']['default']['settings']
    assert [s['hw_ao_chirp_level'] for s in settings] == list(th.LEVELS)
    # Round trip through a preferences file
    assert yaml.safe_load(yaml.safe_dump(prefs)) == prefs


################################################################################
# Recording
################################################################################
def test_session_lists_the_tube_set(session):
    assert [t.coupler for t in session.tubes] == \
        ['TH-5p6', 'TH-8', 'TH-11p3', 'TH-16', 'TH-22p6', 'TH-32']
    assert session.tubes[1].nominal_length == pytest.approx(21.4e-3)
    assert session.tubes[1].design_frequency == 8000
    assert session.fit_page == 7
    # Nothing is saved until a tube is recorded
    assert not session.path.exists()


def test_record_runs_psi_with_the_stimulus(session, psi):
    tube = session.tubes[1]
    session.record(tube)
    path, paradigm, env, metadata, extra_args = psi.calls[0]
    # The in-ear calibration, as for Starship Check
    assert paradigm == 'cftscal.paradigms.iec'
    assert Path(path).parent == session.path / 'tubes' / 'TH-8'
    assert env == session.env
    assert extra_args == ['-p', str(session.preferences_path)]
    assert yaml.safe_load(session.preferences_path.read_text()) == tube_preferences('primary')
    assert metadata['coupler'] == 'TH-8'
    assert metadata['starship'] == 'MMM9'
    assert metadata['tube_set'] == 'steel'
    assert metadata['thevenin_session'] == session.path.name
    assert metadata['design_frequency'] == 8000
    assert len(tube.responses) == 1
    assert not tube.complete
    assert 'record again' in tube.status


def test_two_agreeing_recordings_complete_a_tube(session):
    tube = session.tubes[1]
    session.record(tube)
    session.record(tube)
    assert tube.complete
    assert tube.pair == (0, 1)
    assert tube.status.startswith('Done')


def test_disagreeing_recordings_need_another(session, psi):
    tube = session.tubes[1]
    # The second recording is 50% louder: the probe was not seated the same
    psi.scales = [1, 1.5, 1.01]
    session.record(tube)
    session.record(tube)
    assert not tube.complete
    assert tube.difference > th.REPEAT_TOLERANCE_DB
    assert 'do not agree' in tube.status
    session.record(tube)
    assert tube.complete
    assert tube.pair == (0, 2)
    # The two that agree are averaged
    np.testing.assert_allclose(tube.response().P.values,
                               psi.responses['TH-8'].P.values * 1.005)


def test_recording_with_another_stimulus_is_rejected(session, psi):
    tube = session.tubes[1]
    psi.signature = SIGNATURE[:-1] + (-30,)
    assert session.record(tube) is None
    assert tube.responses == []
    assert len(tube.rejected) == 1
    assert 'stimulus was changed' in session.message


def test_unreadable_recording_is_rejected(session, psi):
    def broken(path, level):
        raise OSError('no zarr here')
    session.loader = broken
    tube = session.tubes[1]
    assert session.record(tube) is None
    assert 'no zarr here' in tube.rejected[0][1]


def test_nothing_recorded(session, psi):
    psi.record_nothing = True
    tube = session.tubes[1]
    assert session.record(tube) is None
    assert tube.responses == [] and tube.rejected == []
    assert session.message == 'Nothing was recorded.'


################################################################################
# Fitting and saving
################################################################################
def test_fit_needs_three_tubes(session):
    for tube in session.tubes[:2]:
        session.record(tube)
        session.record(tube)
    assert not session.can_fit()
    session.record(session.tubes[2])
    assert not session.can_fit()
    session.record(session.tubes[2])
    assert session.can_fit()


def test_skipped_tubes_are_left_out(session):
    record_all(session)
    session.tubes[0].skipped = True
    assert len(session.tubes_to_fit()) == 5
    session.fit()
    assert 5600 not in session.source.lengths.index


def test_fit_and_accept(session, psi, root):
    record_all(session)
    session.fit()
    assert session.fit_error == ''
    np.testing.assert_allclose(session.source.lengths.values, psi.lengths, rtol=1e-4)
    assert (session.checks['problem'] == '').all()
    # Each length is checked against the tube's nominal length
    assert session.checks.loc[8000, 'nominal_length'] == pytest.approx(21.4e-3)

    session.accept()
    assert session.accepted
    metadata = json.loads((session.path / 'metadata.json').read_text())
    assert metadata['starship'] == 'MMM9'
    assert metadata['tube_set'] == 'steel'
    assert metadata['output'] == 'primary'
    assert metadata['gain'] == 40
    assert metadata['temperature'] == 22
    assert metadata['tubes']['TH-8'] == [
        'tubes/TH-8/20260101-000003', 'tubes/TH-8/20260101-000004',
    ]
    assert set(metadata['accuracy']) >= {'median_fit_residual', 'fraction_reliable'}

    # Listed as a calibration of the starship, and loads as a source
    objects = thevenin_manager().list_objects_and_calibrations()
    [(obj, calibrations)] = objects
    assert obj.name == 'MMM9'
    [calibration] = calibrations
    assert isinstance(calibration, CFTSTheveninCalibration)
    assert calibration.problem is None
    assert calibration.tube_set == 'steel'
    source = calibration.load()
    np.testing.assert_allclose(source.Zs, session.source.Zs, rtol=1e-6)


def test_accept_requires_a_fit(session):
    with pytest.raises(ValueError, match='Fit'):
        session.accept()


def test_abandoned_session_is_not_a_calibration(session):
    tube = session.tubes[1]
    session.record(tube)
    session.record(tube)
    # The recordings are kept ...
    assert len(list((session.path / 'tubes' / 'TH-8').iterdir())) == 2
    # ... but there is no calibration
    assert list(thevenin_manager().list_objects_and_calibrations()) == []


def test_recording_again_clears_the_fit(session):
    record_all(session)
    session.fit()
    assert session.source is not None
    session.record(session.tubes[0])
    assert session.source is None and session.checks is None


################################################################################
# Settings
################################################################################
CONNECTIONS = {'Starship A': 'starship_A', 'Starship B': 'starship_B'}


def test_settings_select_the_first_connection(root):
    settings = TheveninCalibrationSettings(CONNECTIONS)
    assert settings.selected_starship is settings.starship_connections[0]
    assert settings.selected_starship.connection_name == 'starship_A'


def test_settings_round_trip(root):
    settings = TheveninCalibrationSettings(CONNECTIONS)
    settings.tube_set = 'brass'
    settings.temperature = 24.5
    settings.starship_connections[1].output = 'secondary'
    settings.starship_connections[1].gain = 20
    config = settings.get_config()
    restored = TheveninCalibrationSettings(CONNECTIONS)
    restored.set_config(config)
    assert restored.tube_set == 'brass'
    assert restored.temperature == 24.5
    assert restored.starship_connections[1].output == 'secondary'
    assert restored.starship_connections[1].gain == 20


def test_new_session(root, monkeypatch):
    settings = TheveninCalibrationSettings(CONNECTIONS)
    settings.tube_set = 'brass'
    settings.temperature = 23
    starship = settings.starship_connections[1]
    starship.starship = 'MMM9'
    starship.output = 'secondary'
    monkeypatch.setattr(type(starship), 'get_env_vars',
                        lambda self, include_cal=True: {'include_cal': include_cal})
    session = settings.new_session(starship)
    assert session.path.parent == root / 'thevenin' / 'MMM9'
    assert session.env == {'include_cal': True}
    assert session.tube_set is th.TUBE_SETS['brass']
    assert session.tubes[0].coupler == 'TH3-5p6'
    assert session.temperature == 23
    assert session.output == 'secondary'
    assert session.connection_label == 'Starship B'


def test_new_session_needs_a_starship(root):
    settings = TheveninCalibrationSettings(CONNECTIONS)
    settings.selected_starship.starship = ''
    with pytest.raises(ValueError, match='Select a starship'):
        settings.new_session()


################################################################################
# Wizard
################################################################################
def process_events():
    from enaml.qt.QtWidgets import QApplication
    QApplication.processEvents()


def _buttons(widget, text):
    return [w for w in widget.traverse()
            if type(w).__name__ == 'PushButton' and w.text == text]


def _visible(widget, text):
    return [b for b in _buttons(widget, text) if b.proxy.widget.isVisible()]


@pytest.fixture
def wizard(qt_app, session):
    with enaml.imports():
        from cftscal.plugins.thevenin.wizard import TheveninWizard
    dialog = TheveninWizard(session=session)
    dialog.show()
    process_events()
    yield dialog
    dialog.destroy()


def test_wizard_walks_through_the_tubes(wizard, session, qt_app):
    [start] = _visible(wizard, 'Start >')
    start.clicked(False)
    process_events()
    assert session.page == 1

    tube = session.tubes[0]
    [record] = _visible(wizard, 'Record')
    [next_button] = _visible(wizard, 'Next >')
    assert not next_button.enabled
    record.clicked(False)
    record.clicked(False)
    process_events()
    assert tube.complete
    assert next_button.enabled
    next_button.clicked(False)
    process_events()
    assert session.page == 2

    # Record the rest, then go to the fit from the last tube
    for tube in session.tubes[1:]:
        session.record(tube)
        session.record(tube)
    session.page = len(session.tubes)
    process_events()
    [next_button] = _visible(wizard, 'Next >')
    next_button.clicked(False)
    process_events()
    assert session.page == session.fit_page
    assert session.source is not None

    [accept] = _visible(wizard, 'Accept and save')
    assert accept.enabled
    accept.clicked(False)
    assert session.accepted
    assert (session.path / 'thevenin.json').exists()


def test_empty_starship_list_is_explained(root, monkeypatch):
    with enaml.imports():
        from cftscal.plugins.thevenin.view import no_starships_text

    class NoStarships:
        def list_names(self):
            return []

    # The real manager reads the calibration folder found at import.
    monkeypatch.setattr('cftscal.plugins.thevenin.settings.starship_manager',
                        NoStarships())
    settings = TheveninCalibrationSettings(CONNECTIONS)
    starship = settings.starship_connections[0]
    assert starship.available_starships == []
    assert 'No calibrated starships' in no_starships_text(starship)
    starship.available_starships = ['MMM9']
    assert no_starships_text(starship) == ''


################################################################################
# Wizard text
################################################################################
def test_identical_recordings(session):
    # A digital loopback records exactly the same thing twice.
    tube = session.tubes[1]
    session.record(tube)
    session.record(tube)
    assert tube.difference == -np.inf
    assert 'identical' in tube.status


def test_message_is_cleared_on_another_page(session):
    session.page = 2
    session.record(session.tubes[1])
    assert session.message
    session.page = 3
    assert session.message == ''


def test_summary_has_line_breaks(session):
    from cftscal.plugins.thevenin.text import INTRODUCTION, session_summary
    # Written in Python, not in the .enaml file, where Enaml would keep the
    # escapes in f-strings literally.
    escape = chr(92) + 'n'   # a backslash and an n
    assert escape not in session_summary(session)
    assert len(session_summary(session).splitlines()) == 3
    assert escape not in INTRODUCTION


def test_fit_summary_follows_the_fit(session):
    from cftscal.plugins.thevenin.text import fit_summary, tubes_with_problems
    assert 'Only 0 tubes' in fit_summary(session, None, None, '')
    record_all(session)
    session.fit()
    text = fit_summary(session, session.source, session.checks, session.fit_error)
    assert text.startswith('Fitted from 6 tubes')
    assert 'No problems found' in text
    assert tubes_with_problems(session.tubes, session.checks) == []
    # Between the fit setting its checks and its source
    assert fit_summary(session, session.source, None, '') == ''


def test_wizard_fit_text_updates(wizard, session):
    # The text is bound to the fit's results: it used to stay at
    # "Only 0 tubes are done" above a finished fit.
    with enaml.imports():
        from cftscal.plugins.thevenin.wizard import go_to_fit
    record_all(session)
    go_to_fit(session, wizard.fit_plots)
    process_events()
    texts = [w.text for w in wizard.traverse() if type(w).__name__ == 'Label']
    assert any(t.startswith('Fitted from 6 tubes') for t in texts)
    assert not any(t.startswith('Only') for t in texts)
