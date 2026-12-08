'''
The strobed IR sensor's emitter waveform.
'''
from types import SimpleNamespace

import enaml
import numpy as np
from psiaudio.stim import SquareWaveFactory, ToneFactory

with enaml.imports():
    from cftscal.paradigms.ir_sensor import configure_wavegen, strobe_generator


def output(type_code, fs=10000):
    return SimpleNamespace(fs=fs, channel=SimpleNamespace(type_code=type_code),
                           callback=None, active=False)


def test_digital_emitter_gets_a_square_wave():
    for type_code in ('hw_do', 'sw_do'):
        generator = strobe_generator(output(type_code), 500)
        assert isinstance(generator, SquareWaveFactory)
        wave = generator.next(10000)
        assert set(np.unique(wave)) == {0, 1}
        assert wave.mean() == 0.5
        assert np.all(np.diff(np.flatnonzero(np.diff(wave) > 0)) == 20)


def test_analog_emitter_gets_a_tone():
    assert isinstance(strobe_generator(output('hw_ao'), 500), ToneFactory)


def test_configure_wavegen_gives_each_output_its_own_generator():
    outputs = {'a_wavegen': output('hw_do'), 'b_wavegen': output('hw_ao')}
    controller = SimpleNamespace(get_output=outputs.__getitem__)
    workbench = SimpleNamespace(get_plugin=lambda name: controller)
    configure_wavegen(['a', 'b'], 500, SimpleNamespace(workbench=workbench))
    assert all(o.active for o in outputs.values())
    square = outputs['a_wavegen'].callback(100, 'a_wavegen')
    tone = outputs['b_wavegen'].callback(100, 'b_wavegen')
    assert set(np.unique(square)) == {0, 1}
    assert len(np.unique(tone)) > 2
