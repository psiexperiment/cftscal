'''
Tests for Play and Record (`cftscal.plugins.play_record` and the
`play_record` paradigm): Input Recording plus an output to play a stimulus
through.
'''
import enaml
import pytest

from cftscal.objects import (
    CFTSPlayRecordLoader, CFTSPlayRecording, UnityOutputCalibration,
    output_manager, play_record_manager,
)
from cftscal.plugins.input_recording.settings import InputRecordingSettings
from cftscal.plugins.play_record.settings import PlayRecordSettings
from cftscal.plugins.settings import (
    PlaybackCalibrationReference, SpeakerCalibrationReference,
)


INPUTS = {'Ch 0': 'ai0', 'Ch 1': 'ai1'}
OUTPUTS = {'Out 0': 'ao0', 'Out 1': 'ao1'}


def make_settings():
    settings = PlayRecordSettings(INPUTS, OUTPUTS)
    # A sensor that needs nothing on file, and a generator, so the inputs
    # are ready to record.
    settings.available_inputs[0].sensor.switch_type('Unity')
    settings.generator.name = 'speaker'
    return settings


@pytest.fixture
def captured(monkeypatch):
    captured = {}

    def fake_run_cal(self, pathname, experiment, env=None, metadata=None):
        captured.update(pathname=pathname, experiment=experiment, env=env,
                        metadata=metadata)

    monkeypatch.setattr(InputRecordingSettings, '_run_cal', fake_run_cal)
    return captured


################################################################################
# Output calibration
################################################################################
def test_playback_reference_offers_unity():
    assert PlaybackCalibrationReference.DEVICE_TYPES == \
        SpeakerCalibrationReference.DEVICE_TYPES + ['Unity']
    # Still not offered where a speaker is expected.
    assert 'Unity' not in SpeakerCalibrationReference.DEVICE_TYPES


def test_playback_reference_unity():
    reference = PlaybackCalibrationReference()
    reference.switch_type('Unity')
    assert reference.is_configured()
    assert reference.get_available_references() == []
    calibration = reference.get_calibration()
    assert isinstance(calibration, UnityOutputCalibration)
    assert reference.display_name() == 'Unity (dB re 1 Vrms)'
    assert calibration.load().get_level_unit() == 'dB re 1 Vrms'


def test_unity_output_calibration_round_trips():
    # This is how the paradigm's objects.Output gets it from the environment.
    string = UnityOutputCalibration().to_string()
    assert isinstance(output_manager.from_string(string), UnityOutputCalibration)


def test_playback_reference_nominal_is_db_spl():
    reference = PlaybackCalibrationReference()
    reference.switch_type('Nominal')
    reference.sensitivity = 100
    assert reference.get_calibration().load().get_level_unit() == 'dB SPL'


################################################################################
# Settings
################################################################################
def test_outputs_get_playback_references():
    settings = PlayRecordSettings(INPUTS, OUTPUTS)
    assert [o.output_name for o in settings.available_outputs] == ['ao0', 'ao1']
    assert all(isinstance(o.generator, PlaybackCalibrationReference)
               for o in settings.available_outputs)
    # Explicitly selected (not the bare Atom default; see CLAUDE.md).
    assert settings.selected_output is settings.available_outputs[0]


def test_ready_needs_output_calibration():
    settings = make_settings()
    reference = settings.selected_output.generator
    reference.switch_type('Speaker')
    # No speaker picked yet.
    assert not settings.ready_to_record()
    reference.switch_type('Unity')
    assert settings.ready_to_record()


def test_readiness_follows_output_calibration():
    # Record's `enabled` binding re-evaluates on _readiness_tick.
    settings = make_settings()
    tick = settings._readiness_tick
    settings.selected_output.generator.switch_type('Unity')
    assert settings._readiness_tick > tick
    tick = settings._readiness_tick
    settings.selected_output = settings.available_outputs[1]
    assert settings._readiness_tick > tick


def test_run_without_output_calibration_raises(captured):
    settings = make_settings()
    settings.selected_output.generator.switch_type('Speaker')
    with pytest.raises(ValueError, match='calibration for the output'):
        settings.run_input_recording()
    assert captured == {}


def test_run_passes_output_and_records_into_own_folder(captured):
    settings = make_settings()
    settings.selected_output = settings.available_outputs[1]
    settings.selected_output.generator.switch_type('Unity')
    settings.run_input_recording()

    assert captured['experiment'] == 'cftscal.paradigms.play_record'
    assert captured['pathname'] == (
        settings.data_path / 'play-record' / 'speaker' / '{date_time}'
    )
    env = captured['env']
    # The inputs, as for Input Recording...
    assert env['CFTSCAL_INPUT_CHANNELS'] == 'ai0'
    # ...and the output with its calibration, for objects.Output.
    assert env['CFTSCAL_OUTPUT'] == 'ao1'
    assert env['CFTSCAL_OUTPUT_AO1'] == UnityOutputCalibration().to_string()
    assert captured['metadata']['output'] == {
        'name': 'ao1',
        'label': 'Out 1',
        'calibration': 'Unity (dB re 1 Vrms)',
    }
    assert captured['metadata']['generator'] == 'speaker'


def test_input_recording_is_unchanged(captured):
    # Generalizing InputRecordingSettings must not change what it runs.
    settings = InputRecordingSettings(INPUTS)
    settings.available_inputs[0].sensor.switch_type('Unity')
    settings.generator.name = 'speaker'
    settings.run_input_recording()
    assert captured['experiment'] == 'cftscal.paradigms.input_recording'
    assert captured['pathname'].parent.parent.name == 'input-recording'
    assert 'CFTSCAL_OUTPUT' not in captured['env']
    assert 'output' not in captured['metadata']


################################################################################
# Recordings
################################################################################
def test_recordings_have_their_own_folder():
    assert CFTSPlayRecordLoader.subfolder == 'play-record'
    assert CFTSPlayRecordLoader.cal_class is CFTSPlayRecording
    assert [type(loader) for loader in play_record_manager.loaders] == \
        [CFTSPlayRecordLoader]


def test_recording_reports_output(tmp_path):
    import json
    path = tmp_path / '20250101-120000_speaker'
    path.mkdir()
    output = {'name': 'ao1', 'label': 'Out 1', 'calibration': 'Unity'}
    (path / 'metadata.json').write_text(json.dumps({
        'datetime': '2025-01-01T12:00:00',
        'generator': 'speaker',
        'sensors': {'ai0': {'label': 'Ch 0', 'sensor': 'unity'}},
        'output': output,
    }))
    recording = CFTSPlayRecording('speaker', path)
    assert recording.problem is None
    assert recording.output == output


def test_recording_without_output_is_flagged(tmp_path):
    import json
    path = tmp_path / '20250101-120000_speaker'
    path.mkdir()
    (path / 'metadata.json').write_text(json.dumps({
        'datetime': '2025-01-01T12:00:00', 'generator': 'speaker',
    }))
    assert 'output' in CFTSPlayRecording('speaker', path).problem


################################################################################
# Paradigm
################################################################################
def find(node, klass):
    found = []
    for child in node.children:
        if isinstance(child, klass):
            found.append(child)
        found.extend(find(child, klass))
    return found


def play_record_plugins():
    import cftscal.paradigms  # noqa: F401 (registers the paradigms)
    from psi.experiment.api import paradigm_manager
    return paradigm_manager.paradigms['play_record'].plugins


def test_play_record_plugins_are_all_loaded():
    # psi leaves out plugins that are neither required nor selected; the
    # stimulus was once left out that way, silently.
    for plugin in play_record_plugins():
        assert plugin.required or plugin.selected, plugin._manifest


def test_play_record_records_like_input_recording():
    import cftscal.paradigms  # noqa: F401
    from psi.experiment.api import paradigm_manager
    recording = [p._manifest for p in
                 paradigm_manager.paradigms['input_recording'].plugins]
    play_record = [p._manifest for p in play_record_plugins()]
    assert play_record[:len(recording)] == recording


def test_stimulus_plays_through_the_selected_output():
    # The stimulus has to target the output objects.Output declares (the
    # IR sensor paradigm once broke by targeting the Output's id instead).
    from psi.controller.api import MUXOutput, QueuedEpochOutput
    outputs = set()
    stimulus = None
    for plugin in play_record_plugins():
        if plugin._manifest == 'cftscal.paradigms.objects.Output':
            outputs.update(o.name for o in find(plugin.manifest, MUXOutput))
            # The calibration sets what the levels are in, so it's required.
            assert plugin.manifest.required_vars == ['name', 'calibration']
        elif plugin._manifest == 'cftscal.paradigms.play_record.StimulusManifest':
            stimulus, = find(plugin.manifest, QueuedEpochOutput)
    assert stimulus.target_name in outputs
    assert stimulus.configurable


def test_stimuli_offered():
    from psi.token.block import Block
    for plugin in play_record_plugins():
        if plugin._manifest == 'cftscal.paradigms.play_record.StimulusManifest':
            tokens = [b for b in find(plugin.manifest, Block)
                      if not isinstance(b.parent, Block)]
    assert [t.name for t in tokens] == \
        ['tone_burst', 'noise_burst', 'chirp', 'click', 'wav_file']


def test_stimulus_averages():
    import numpy as np
    with enaml.imports():
        from cftscal.paradigms.play_record import stimulus_averages
    assert stimulus_averages(0) == np.inf
    assert stimulus_averages(5) == 5


################################################################################
# View
################################################################################
def test_view_shows_output(qt_app, tmp_path, monkeypatch):
    monkeypatch.setenv('CFTSCAL_ROOT', str(tmp_path))
    with enaml.imports():
        from enaml.widgets.api import Window
        from cftscal.plugins.input_recording.view import InputRecordingView
        from cftscal.plugins.play_record.view import PlayRecordView
        from cftscal.plugins.widgets import SensorView
    settings = make_settings()
    view = PlayRecordView(settings=settings)
    assert view.recording_manager is play_record_manager
    assert view.recording_subfolder == 'play-record'
    assert set(view.extra_columns) == {'Output', 'Output calibration'}
    window = Window()
    view.set_parent(window)
    window.show()
    try:
        # The output's calibration picker is drawn (Input Recording's
        # sensors have no device_type of a playback reference).
        sensors = [w.sensor for w in view.traverse()
                   if isinstance(w, SensorView)]
        assert settings.selected_output.generator in sensors
    finally:
        window.close()

    # Input Recording's own view is unchanged.
    plain = InputRecordingView(settings=InputRecordingSettings(INPUTS))
    assert not plain.show_output
    assert plain.recording_subfolder == 'input-recording'
    assert plain.extra_columns == {}
