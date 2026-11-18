from atom.api import List, Typed, set_default

from ..input_recording.settings import InputRecordingSettings
from ..settings import OutputSettings, PlaybackCalibrationReference


class PlayRecordSettings(InputRecordingSettings):
    '''
    Input Recording, plus an output to play a stimulus through while
    recording.

    Everything about the inputs (slots, sensors, generator, target folder)
    is inherited unchanged. The output is picked with its calibration
    (`PlaybackCalibrationReference`: a speaker, a nominal sensitivity, or
    unity), which sets the unit the stimulus levels are in. The stimulus
    itself is chosen and set in psi's experiment window.
    '''

    available_outputs = List(Typed(OutputSettings, ())) \
        .tag(persist=True, selected='selected_output')
    selected_output = Typed(OutputSettings, ())
    settings_filename = set_default('play-record.json')

    recording_subfolder = 'play-record'
    paradigm = 'cftscal.paradigms.play_record'

    def __init__(self, inputs, outputs):
        super().__init__(inputs)
        settings = []
        for label, name in outputs.items():
            setting = OutputSettings(
                output_label=label,
                output_name=name,
                generator=PlaybackCalibrationReference(),
            )
            # Record enables once the calibration is complete (see
            # InputRecordingSettings._readiness_tick).
            for member in ('name', 'device_type', 'sensitivity'):
                setting.generator.observe(member, self._bump_readiness_tick)
            settings.append(setting)
        self.available_outputs = settings
        # Not the bare Atom default, whose generator is not a
        # PlaybackCalibrationReference (see CLAUDE.md).
        self.selected_output = settings[0]

    def _observe_selected_output(self, change):
        self._bump_readiness_tick(change)

    def ready_to_record(self):
        return super().ready_to_record() \
            and self.selected_output.generator.is_configured()

    def run_input_recording(self):
        if not self.selected_output.generator.is_configured():
            raise ValueError('Select a calibration for the output.')
        super().run_input_recording()

    def extra_env(self):
        # The output and its calibration (CFTSCAL_OUTPUT and
        # CFTSCAL_OUTPUT_<NAME>), read by the paradigm's `objects.Output`.
        return self.selected_output.get_env_vars()

    def extra_metadata(self):
        output = self.selected_output
        return {
            'output': {
                'name': output.output_name,
                'label': output.output_label,
                'calibration': output.generator.display_name(),
            },
        }
