from atom.api import set_default, List, Typed

from psi import get_config

from ..settings import CalibrationSettings, InputSettings, InputAmplifierReference



class InputAmplifierCalibrationSettings(CalibrationSettings):

    available_inputs = List(Typed(InputSettings, ())) \
        .tag(persist=True, selected='selected_input')
    selected_input = Typed(InputSettings, ())
    settings_filename = set_default('input-amplifier.json')

    #: The psi paradigm that runs the calibration. The view's Settings
    #: drop-down (`PreferenceSelector`) picks its preferences.
    paradigm = 'cftscal.paradigms.input_amplifier_calibration'

    def __init__(self, inputs):
        settings = []
        for label, name in inputs.items():
            setting = InputSettings(
                input_name=name,
                input_label=label,
                sensor=InputAmplifierReference(),
            )
            settings.append(setting)
        self.available_inputs = settings
        self.selected_input = self.available_inputs[0]

    def run_calibration(self, ai):
        pathname = self._make_path(
            'input_amplifier', ai.group_path, ai.sensor.name, '{date_time}',
        )
        env_prefix = f'CFTSCAL_INPUT_AMPLIFIER_{ai.input_name.upper()}'
        env = {
            **ai.get_env_vars(include_cal=False, env_prefix='CFTSCAL_INPUT_AMPLIFIER'),
            **ai.sensor.get_env_vars(include_cal=False, env_prefix=env_prefix),
        }
        metadata = {
            'sensor_id': ai.sensor.name,
            'input_channel': ai.input_label,
            'total_gain': ai.sensor.gain,
            'freq_lb': ai.sensor.freq_lb,
            'freq_ub': ai.sensor.freq_ub,
            'filt_60Hz': ai.sensor.filt_60Hz,
        }
        self._run_cal(pathname, self.paradigm,
                      env, metadata=metadata)
