'''
Tests for :mod:`cftscal.plugins.widgets`.
'''
import enaml
import pytest

with enaml.imports():
    from cftscal.plugins.widgets import BasePlotManager, SensorView, _remove_selected

import pyqtgraph as pg


class TestCreatePlot:
    '''
    create_plot() must build a ``pg.PlotDataItem``, not a bare
    ``pg.PlotCurveItem`` -- autoDownsample/clipToView/downsampleMethod are
    only ever read by PlotDataItem's own getData()/updateItems(), which
    decimates to the current view range/pixel width before handing the
    reduced data down to the PlotCurveItem it wraps internally. A bare
    PlotCurveItem accepts those same constructor kwargs into self.opts but
    never looks at them again, so every point still goes straight into
    the painted path on every repaint regardless -- silently a no-op that
    made every plot built via create_plot() (input_recording foremost,
    but also inear/input_amplifier/ir_sensor/microphone/speaker/starship)
    unusably slow for a several-second, 100 kHz recording.
    '''

    def test_returns_a_plot_data_item(self):
        manager = BasePlotManager()
        color, plot = manager.create_plot()
        assert isinstance(plot, pg.PlotDataItem)
        assert not isinstance(plot, pg.PlotCurveItem)

    def test_downsampling_options_are_set(self):
        manager = BasePlotManager()
        color, plot = manager.create_plot()
        assert plot.opts['autoDownsample'] is True
        assert plot.opts['clipToView'] is True
        # 'peak' (min/max envelope per pixel bucket), not the default
        # naive 'subsample', so transients don't visually disappear.
        assert plot.opts['downsampleMethod'] == 'peak'
        assert plot.opts['skipFiniteCheck'] is True

    def test_create_empty_plots_wraps_a_plot_data_item(self):
        # create_empty_plots() is what TimePSDPlotManager.get_plots()
        # actually calls (input_recording, inear, etc.) -- lock in that
        # the same fix applies through that path too.
        manager = BasePlotManager()
        color, plots = manager.create_empty_plots()
        assert len(plots) == 1
        assert isinstance(plots[0], pg.PlotDataItem)


def _find(widget, type_name):
    '''Recursively collect descendant widgets whose type name matches.'''
    found = []
    for child in widget.children:
        if type(child).__name__ == type_name:
            found.append(child)
        found.extend(_find(child, type_name))
    return found


def _build_sensor_view(qt_app, sensor, mode):
    with enaml.imports():
        from enaml.widgets.api import Window, Container
    win = Window()
    container = Container(win)
    view = SensorView(container, sensor=sensor, mode=mode, label='X')
    # show() forces the declarative children (incl. the Conditional
    # branches) to materialize so _find() can see the resolved widgets.
    win.show()
    return view


class TestSensorViewRoles:
    '''
    SensorView renders both sensor roles: a SensorDevice (free-form
    device-ID picker bound to ``available_devices``) and a
    SensorReference (existing-calibration picker bound to
    ``available_references``).  The two branches are mutually exclusive,
    keyed on ``hasattr(sensor, 'available_devices')`` -- a regression
    here (e.g. the reference branch trying to read ``available_devices``
    off a device sensor, or vice versa) is exactly what broke when the
    generic-microphone/measurement-microphone plugins moved off their
    hand-rolled device combos onto this shared widget.
    '''

    def test_device_mode_binds_available_devices(self, qt_app):
        from cftscal.plugins.settings import SensorDevice
        dev = SensorDevice()
        dev.available_devices = ['SN001', 'SN002']
        dev.name = 'SN001'

        view = _build_sensor_view(qt_app, dev, mode='device')
        combos = _find(view, 'ObjectCombo')
        assert combos, 'device-mode SensorView rendered no combo'
        # First combo is the device picker; it must reflect
        # available_devices, not a reference list.
        device_combo = combos[0]
        assert list(device_combo.items) == ['SN001', 'SN002']
        assert device_combo.selected == 'SN001'

    def test_device_mode_has_add_remove_buttons(self, qt_app):
        from cftscal.plugins.settings import SensorDevice
        dev = SensorDevice()
        dev.available_devices = ['SN001']
        dev.name = 'SN001'

        view = _build_sensor_view(qt_app, dev, mode='device')
        buttons = _find(view, 'PushButton')
        labels = sorted(b.text for b in buttons)
        assert labels == ['+', '-'], labels

    def test_device_remove_writes_back_to_model(self, qt_app):
        # The "-" button routes through _remove_selected(device_select),
        # whose two-way `items :=` binding must propagate back to the
        # sensor's available_devices list.
        from cftscal.plugins.settings import SensorDevice
        dev = SensorDevice()
        dev.available_devices = ['SN001', 'SN002']
        dev.name = 'SN001'

        view = _build_sensor_view(qt_app, dev, mode='device')
        device_combo = _find(view, 'ObjectCombo')[0]
        _remove_selected(device_combo)
        assert dev.available_devices == ['SN002']
        assert dev.name == 'SN002'

    def test_static_reference_has_no_add_remove(self, qt_app):
        # A static reference picker exposes no +/- buttons and, crucially,
        # never touches available_devices (which it doesn't have).
        from cftscal.plugins.settings import MeasurementMicrophoneReference
        ref = MeasurementMicrophoneReference()
        assert not hasattr(ref, 'available_devices')

        view = _build_sensor_view(qt_app, ref, mode='static')
        assert _find(view, 'PushButton') == []
        # Instance combo still renders (bound to available_references).
        assert _find(view, 'ObjectCombo')

    def test_gain_only_for_sensors(self, qt_app):
        # A speaker isn't a sensor and has no gain, so only the
        # microphone gets a gain picker (with the default show_gain).
        from cftscal.plugins.settings import (
            MicrophoneCalibrationReference, SpeakerCalibrationReference,
        )
        for ref, has_gain in ((MicrophoneCalibrationReference(), True),
                              (SpeakerCalibrationReference(), False)):
            view = _build_sensor_view(qt_app, ref, mode='static')
            labels = [w.text for w in _find(view, 'Label')]
            assert ('db gain' in labels) == has_gain, type(ref).__name__

    def test_instanceless_types_hide_instance_picker(self, qt_app):
        from cftscal.plugins.settings import SpeakerCalibrationReference
        ref = SpeakerCalibrationReference()
        ref.switch_type('Nominal')
        view = _build_sensor_view(qt_app, ref, mode='static')
        # Just the type picker, then the sensitivity field.
        assert len(_find(view, 'ObjectCombo')) == 1
        assert _find(view, 'FloatField')


class TestInputRecordingSlots:
    '''
    Each slot row's sensor picker must follow the channel picked in that
    row's channel dropdown. The bindings call
    ``settings.channel_for_slot()``, and Enaml's dependency tracer cannot
    see the ``slot_channels`` read inside that method -- so without an
    explicit read of ``settings.slot_channels`` in the binding itself, the
    row kept showing the *old* channel's sensor. Any channel other than
    the first two (whose sensors were already configured) then left the
    Record button greyed out with no visible reason why.
    '''

    def _build(self, qt_app):
        with enaml.imports():
            from enaml.widgets.api import Window
            from cftscal.plugins.input_recording.view import InputRecordingView
        from cftscal.plugins.input_recording.settings import InputRecordingSettings
        settings = InputRecordingSettings({f'Ch {i}': f'ai{i}' for i in range(4)})
        win = Window()
        view = InputRecordingView(win, settings=settings)
        win.show()
        return settings, view

    def test_sensor_view_follows_slot_assignment(self, qt_app):
        settings, view = self._build(qt_app)
        settings.assign_slot(0, settings.available_inputs[2])
        sensor_view, = _find(view, 'SensorView')
        assert sensor_view.sensor is settings.available_inputs[2].sensor

    def test_record_enabled_after_configuring_reassigned_slot(self, qt_app):
        settings, view = self._build(qt_app)
        settings.generator.name = 'speaker'
        settings.assign_slot(0, settings.available_inputs[2])
        # Configure the sensor the way the user does -- through the
        # row's own sensor picker, not the settings object directly.
        sensor_view, = _find(view, 'SensorView')
        sensor_view.sensor.switch_type('Unity')
        record, = [b for b in _find(view, 'PushButton') if b.text == 'Record']
        assert record.enabled

    def test_generator_is_a_text_field(self, qt_app):
        settings, view = self._build(qt_app)
        settings.available_inputs[0].sensor.switch_type('Unity')
        record, = [b for b in _find(view, 'PushButton') if b.text == 'Record']
        field, = _find(view, 'Field')
        assert not record.enabled
        # Typing into the field (auto_sync is a submit trigger) must
        # reach the model and enable Record without needing Enter.
        assert 'auto_sync' in field.submit_triggers
        field.text = 'my lab speaker'
        assert settings.generator.name == 'my lab speaker'
        assert record.enabled


class TestGroupPathPickerLabel:
    '''
    The "no folder picked" entry tells the user what the folder will be
    created from, rather than the old, misleading "(root)".
    '''

    def _combo(self, qt_app, tmp_path, **kwargs):
        with enaml.imports():
            from enaml.widgets.api import Window
            from cftscal.plugins.widgets import GroupPathPicker
        from cftscal.plugins.input_recording.settings import InputRecordingSettings
        settings = InputRecordingSettings({'Ch 0': 'ai0'})
        settings.data_path = tmp_path
        win = Window()
        picker = GroupPathPicker(win, plugin_settings=settings,
                                 subfolder='x', **kwargs)
        win.show()
        combo, = _find(picker, 'ObjectCombo')
        return combo

    def test_names_the_auto_source(self, qt_app, tmp_path):
        combo = self._combo(qt_app, tmp_path, auto_source='Sensor ID')
        assert combo.to_string('') == '(auto create from sensor id)'
        assert combo.to_string('Lab1/MMM') == 'Lab1/MMM'

    def test_generic_label_without_auto_source(self, qt_app, tmp_path):
        combo = self._combo(qt_app, tmp_path)
        assert combo.to_string('') == '(auto create)'


class TestPreferenceSelector:
    '''
    The drop-down a workspace uses to pick the preferences file a paradigm
    starts from (see CalibrationSettings.set_preference).
    '''

    def _build(self, qt_app, tmp_path, monkeypatch):
        from psi import config as psi_config
        with enaml.imports():
            from enaml.widgets.api import Window
            from cftscal.plugins.widgets import PreferenceSelector
        from cftscal.plugins.play_record.settings import PlayRecordSettings
        root = tmp_path / 'settings' / 'preferences' / 'play_record'
        root.mkdir(parents=True)
        (root / 'toneburst.preferences').write_text('{}')
        monkeypatch.setenv('PSI_SETTINGS_ROOT', str(tmp_path / 'settings'))
        psi_config.reload_config()
        settings = PlayRecordSettings({'Ch 0': 'ai0'}, {'Out 0': 'ao0'})
        win = Window()
        selector = PreferenceSelector(win, plugin_settings=settings,
                                      paradigm=settings.paradigm)
        win.show()
        combo, = _find(selector, 'ObjectCombo')
        return settings, combo, root

    def test_lists_default_then_saved_files(self, qt_app, tmp_path,
                                            monkeypatch):
        settings, combo, root = self._build(qt_app, tmp_path, monkeypatch)
        assert combo.items == ['', 'toneburst']
        assert combo.selected == ''
        assert combo.to_string('') == 'Default'

    def test_selecting_a_file_saves_it(self, qt_app, tmp_path, monkeypatch):
        settings, combo, root = self._build(qt_app, tmp_path, monkeypatch)
        combo.selected = 'toneburst'
        assert settings.get_preference(settings.paradigm) == 'toneburst'

    def test_refreshed_after_a_run(self, qt_app, tmp_path, monkeypatch):
        # A file saved from within the experiment shows up once it ends.
        settings, combo, root = self._build(qt_app, tmp_path, monkeypatch)
        (root / 'wav.preferences').write_text('{}')
        settings.preferences_tick += 1
        assert combo.items == ['', 'toneburst', 'wav']


def _workspace(name):
    '''
    Settings and view classes for a workspace, with settings for one or
    two made-up channels.
    '''
    import importlib
    with enaml.imports():
        view_module = importlib.import_module(f'cftscal.plugins.{name}.view')
    settings_module = importlib.import_module(
        f'cftscal.plugins.{name}.settings')
    ai = {'Ch 0': 'ai0', 'Ch 1': 'ai1'}
    ao = {'Out 0': 'ao0'}
    return {
        'inear': lambda: (
            settings_module.InEarCalibrationSettings({'A': 'starship_A'}),
            view_module.InEarView),
        'input_amplifier': lambda: (
            settings_module.InputAmplifierCalibrationSettings(ai),
            view_module.InputAmplifierView),
        'input_recording': lambda: (
            settings_module.InputRecordingSettings(ai),
            view_module.InputRecordingView),
        'ir_sensor': lambda: (
            settings_module.IRSensorSettings(ai, ao),
            view_module.IRSensorView),
        'microphone': lambda: (
            settings_module.MicrophoneCalibrationSettings(ai),
            view_module.MicrophoneView),
        'microphone_generic': lambda: (
            settings_module.MicrophoneComparisonSettings(
                measurement_inputs=ai, generic_inputs={'Ch 2': 'ai2'},
                speaker_outputs=ao),
            view_module.MicrophoneComparisonView),
        'play_record': lambda: (
            settings_module.PlayRecordSettings(ai, ao),
            view_module.PlayRecordView),
        'speaker': lambda: (
            settings_module.SpeakerCalibrationSettings(ao, ai),
            view_module.SpeakerView),
        'starship': lambda: (
            settings_module.StarshipCalibrationSettings(
                {'A': 'starship_A'}, ai),
            view_module.StarshipView),
    }[name]()


@pytest.mark.parametrize('name', [
    'inear', 'input_amplifier', 'input_recording', 'ir_sensor',
    'microphone', 'microphone_generic', 'play_record', 'speaker',
    'starship',
])
def test_every_workspace_has_a_preference_selector(name, qt_app, tmp_path,
                                                   monkeypatch):
    '''
    Each workspace has a Settings drop-down for every paradigm it runs
    (Golay and chirp each get one), and the paradigm names exist.
    '''
    from psi.experiment.api import paradigm_manager
    with enaml.imports():
        from enaml.widgets.api import Window
    monkeypatch.setenv('CFTSCAL_ROOT', str(tmp_path))
    settings, view_class = _workspace(name)
    expected = sorted(getattr(settings, 'paradigms', {}).values()) \
        or [settings.paradigm]
    for paradigm in expected:
        paradigm_manager.get_paradigm(paradigm)
    win = Window()
    view = view_class(win, settings=settings)
    win.show()
    selectors = _find(view, 'PreferenceSelector')
    assert sorted(s.paradigm for s in selectors) == expected
