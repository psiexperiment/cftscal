'''
Tests for :func:`cftscal.util.slugify`.
'''
import pytest

from cftscal.util import natural_sort_key, slugify


@pytest.mark.parametrize('text, expected', [
    ('MMM0', 'mmm0'),
    ('Bench speaker #3 (Lab B)', 'bench-speaker-3-lab-b'),
    # Characters Windows forbids in folder names, and '/', which would
    # otherwise create extra subfolders.
    (r'C:/a<b>c|d?e*f"g\h', 'c-a-b-c-d-e-f-g-h'),
    ('Café', 'cafe'),
    ('  --leading and trailing--  ', 'leading-and-trailing'),
    ('a   b', 'a-b'),
    ('???', ''),
    ('', ''),
])
def test_slugify(text, expected):
    assert slugify(text) == expected


@pytest.mark.parametrize('labels, expected', [
    # The order sound cards number their channels in, not "1, 10, 11, 2".
    (['Output 10', 'Output 2', 'Output 1', 'Output 19', 'Output 0'],
     ['Output 0', 'Output 1', 'Output 2', 'Output 10', 'Output 19']),
    (['Speaker 2 (right)', 'Speaker 1 (left)'],
     ['Speaker 1 (left)', 'Speaker 2 (right)']),
    # Text before the number sorts first, ignoring case.
    (['input 2', 'Input 1', 'Analog 10', 'analog 9'],
     ['analog 9', 'Analog 10', 'Input 1', 'input 2']),
    # Labels without numbers, or starting with one, still sort.
    (['b', '10 a', 'a', '9 a'], ['9 a', '10 a', 'a', 'b']),
])
def test_natural_sort_key(labels, expected):
    assert sorted(labels, key=natural_sort_key) == expected


class FakeSounddevice:
    '''
    The parts of sounddevice that `default_output_device` reads.
    '''

    class PortAudioError(Exception):
        pass

    def __init__(self, hostapis, devices, default_output):
        self.hostapis = hostapis
        self.devices = devices
        self.default_output = default_output

    def query_hostapis(self):
        return self.hostapis

    def query_devices(self, index=None, kind=None):
        if kind == 'output':
            index = self.default_output
        if index is None or index < 0:
            raise self.PortAudioError('no device')
        return self.devices[index]


def fake_sounddevice(monkeypatch, with_wasapi=True, default_output=0):
    hostapis = [{'name': 'MME', 'default_output_device': 0}]
    devices = [{'name': 'Headphones (MME)', 'hostapi': 0,
                'default_samplerate': 44100.0}]
    if with_wasapi:
        hostapis.append({'name': 'Windows WASAPI', 'default_output_device': 1})
        devices.append({'name': 'Headphones', 'hostapi': 1,
                        'default_samplerate': 96000.0})
    fake = FakeSounddevice(hostapis, devices, default_output)
    monkeypatch.setitem(__import__('sys').modules, 'sounddevice', fake)
    return fake


def test_default_output_prefers_wasapi(monkeypatch):
    from cftscal.util import default_output_device
    fake_sounddevice(monkeypatch)
    assert default_output_device() == ('Headphones, Windows WASAPI', 96000)


def test_default_output_falls_back_to_portaudio_default(monkeypatch):
    from cftscal.util import default_output_device
    fake_sounddevice(monkeypatch, with_wasapi=False)
    assert default_output_device() == ('Headphones (MME), MME', 44100)


def test_no_default_output(monkeypatch):
    from cftscal.util import default_output_device
    fake_sounddevice(monkeypatch, with_wasapi=False, default_output=-1)
    with pytest.raises(ValueError, match='no sound output'):
        default_output_device()


# Workspace Settings explains, under each plugin, what its hardware probes
# look for. These pin the wording for every kind of probe the plugins use.
from functools import partial

from cftscal import util


@pytest.mark.parametrize('probe, expected', [
    (util.list_inputs, 'at least one analog input channel'),
    (util.list_outputs, 'at least one analog output channel'),
    (util.list_measurement_microphone_connections,
     'an analog input channel with "measurement_microphone" in its '
     'supported devices'),
    (util.list_speaker_connections,
     'an analog output channel with "speaker" in its supported devices'),
    (util.list_generic_microphone_connections,
     'an analog input channel with "generic_microphone" or '
     '"measurement_microphone" in its supported devices'),
    (partial(util.list_connections, channel_type_code='hw_ao',
             device_types='ir_emitter'),
     'an analog output channel with "ir_emitter" in its supported devices'),
    # The IR sensor workspace's emitter, on an analog or a digital output.
    (partial(util.list_connections, ['hw_ao', 'hw_do'], 'ir_emitter'),
     'an analog output or digital output channel with "ir_emitter" in its '
     'supported devices'),
])
def test_describe_requirement(probe, expected):
    assert util.describe_requirement(probe) == expected


def test_describe_starship_requirement():
    text = util.describe_requirement(util.list_starship_connections)
    for channel in ('microphone', 'primary', 'secondary'):
        assert f'starship_<ID>_{channel}' in text
    assert '"starship"' in text


def test_describe_unknown_requirement():
    def list_widgets(raise_error=True):
        return {}
    assert util.describe_requirement(list_widgets) == \
        'hardware found by list_widgets'


def test_check_requirement():
    assert util.check_requirement(lambda raise_error: {'a': 'b'})
    assert not util.check_requirement(lambda raise_error: {})

    def broken(raise_error):
        raise ValueError('Must define starship_A_primary channel')
    assert not util.check_requirement(broken)


def test_check_requirement_against_manifest(monkeypatch):
    from psi.application import initialize_io_manifest
    manifest = initialize_io_manifest('cftscal.io.dummy_fireface.IOManifest')
    monkeypatch.setattr(util, 'IO_MANIFEST', manifest)
    assert util.check_requirement(util.list_inputs)
    assert util.check_requirement(util.list_starship_connections)
    assert not util.check_requirement(
        partial(util.list_connections, 'hw_ai', 'no_such_device'))


@pytest.fixture
def digital_emitter_manifest(monkeypatch):
    '''
    An IO manifest with a speaker on an analog output and an IR emitter on a
    hardware-timed digital line (as on an NI card), plus a software-timed
    digital line, which an emitter can't be strobed on.
    '''
    from types import SimpleNamespace
    from psi.controller.api import (
        HardwareAOChannel, HardwareDOChannel, SoftwareDOChannel
    )
    channels = [
        HardwareAOChannel(name='speaker_1', label='Speaker 1',
                          supported_devices=['speaker', 'ir_emitter']),
        HardwareDOChannel(name='ir_emitter', label='IR emitter',
                          supported_devices=['ir_emitter']),
        SoftwareDOChannel(name='light', label='Light',
                          supported_devices=['ir_emitter']),
    ]
    manifest = SimpleNamespace(traverse=lambda: iter(channels))
    monkeypatch.setattr(util, 'IO_MANIFEST', manifest)


def test_list_connections_of_several_types(digital_emitter_manifest):
    assert util.list_connections('hw_ao', 'ir_emitter') == \
        {'Speaker 1': 'speaker_1'}
    assert util.list_connections(['hw_ao', 'hw_do'], 'ir_emitter') == \
        {'Speaker 1': 'speaker_1', 'IR emitter': 'ir_emitter'}
    with pytest.raises(ValueError, match='Invalid channel type code'):
        util.list_connections(['hw_ao', 'hw_xx'], 'ir_emitter')


def test_list_outputs_digital(digital_emitter_manifest):
    assert util.list_outputs() == {'Speaker 1': 'speaker_1'}
    assert util.list_outputs(digital=True) == \
        {'Speaker 1': 'speaker_1', 'IR emitter': 'ir_emitter'}


def test_output_channel_name(digital_emitter_manifest):
    assert util.output_channel_name('speaker_1') == 'hw_ao::speaker_1'
    assert util.output_channel_name('ir_emitter') == 'hw_do::ir_emitter'
    assert util.output_channel_name('hw_do::ir_emitter') == 'hw_do::ir_emitter'
    # Not hardware-timed, so not an output a paradigm can play on.
    with pytest.raises(ValueError, match='Valid outputs are speaker_1, '
                       'ir_emitter'):
        util.output_channel_name('light')
