import logging
log = logging.getLogger(__name__)

import inspect
import os
import re
import unicodedata
from functools import partial

from psi import get_config
from psi.application import get_default_io, initialize_io_manifest
from psi.controller.api import (
    Channel, HardwareAIChannel, HardwareAOChannel, HardwareDOChannel
)


#: CFTSCAL_IO value meaning the audio device chosen by CFTSCAL_DEVICE_NAME,
#: CFTSCAL_DEVICE_HOSTAPI and CFTSCAL_SAMPLE_RATE.
IO_SOUND_CARD = 'sound-card'

#: CFTSCAL_IO value meaning this machine's own IO manifest,
#: <PSI_IO_ROOT>/<hostname>.enaml.
IO_DEFAULT = 'default'

#: The manifest psi builds for a single sound card from the
#: PSI_SOUND_DEVICE_* environment variables.
SOUND_CARD_MANIFEST = \
    'psi.controller.engines.soundcard.standard_io.AutoSoundCardManifest'


def slugify(text):
    '''
    Turn free-form text into a string that is safe to use as a folder name.

    Accented letters are converted to their plain ASCII equivalent (or
    dropped if they have none), everything is lowercased, and every run of
    characters other than letters and digits -- spaces, slashes, colons,
    and so on -- becomes a single hyphen. Leading and trailing hyphens are
    removed.

    Lowercasing is deliberate: Windows folder names are case-insensitive,
    so "Lab B" and "lab b" are the same folder there anyway. Lowercasing
    makes that explicit, so the folder's name doesn't depend on whichever
    spelling happened to be typed first.

    Parameters
    ----------
    text : str
        Text to convert, e.g. what the user typed into a field.

    Returns
    -------
    slug : str
        The converted text. Empty if ``text`` contained no letters or
        digits at all, so callers should be ready to supply a fallback.

    Examples
    --------
    >>> slugify('Bench speaker #3 (Lab B)')
    'bench-speaker-3-lab-b'
    >>> slugify('Café/Left: 1 kHz')
    'cafe-left-1-khz'
    '''
    text = unicodedata.normalize('NFKD', text)
    text = text.encode('ascii', 'ignore').decode('ascii').lower()
    return re.sub(r'[^a-z0-9]+', '-', text).strip('-')


def natural_sort_key(text):
    '''
    Sort key that orders the numbers in `text` by value, not digit by digit.

    Plain sorting puts "Output 10" before "Output 2", since it compares the
    characters "1" and "2". Use this as the `key` of `sorted` to get
    "Output 1", "Output 2", ..., "Output 10" instead. Letters are compared
    without regard to case.

    Parameters
    ----------
    text : str
        Text to sort, such as a channel label.

    Returns
    -------
    key : tuple
        The text split into pieces, each run of digits as an integer.

    Examples
    --------
    >>> sorted(['Output 10', 'Output 2', 'Output 1'], key=natural_sort_key)
    ['Output 1', 'Output 2', 'Output 10']
    '''
    # Splitting on a captured group of digits always puts text at the even
    # positions and numbers at the odd ones, so pieces at the same position
    # are always the same type and compare cleanly.
    pieces = re.split(r'(\d+)', text)
    return tuple(int(p) if i % 2 else p.casefold()
                 for i, p in enumerate(pieces))


def device_query(name, hostapi):
    '''
    The "<name>, <host API>" string identifying an audio device.

    sounddevice matches this exactly against its own "<name>, <host API>"
    for each device, so it resolves to the one intended device even when
    the bare name substring-matches several (the same device exposed
    through several drivers). Never an index, which shifts whenever the
    set of devices changes. Falls back to the bare name if the host API is
    unknown.
    '''
    return f'{name}, {hostapi}' if hostapi else name


#: Host APIs to take the default output device from, best first. On Windows,
#: PortAudio's own default is the MME device, which adds more latency than
#: the same device through WASAPI.
DEFAULT_OUTPUT_HOSTAPIS = ['Windows WASAPI']


def default_output_device():
    '''
    The computer's default sound output: what the operating system plays
    sounds through (e.g., set in Windows' Sound settings).

    Returns
    -------
    device : str
        The device, as `device_query` names it (e.g., "Headphones (Realtek(R)
        Audio), Windows WASAPI").
    fs : int
        Its sampling rate. A shared-mode device (e.g., through WASAPI) only
        plays at the rate the operating system set for it.

    Raises
    ------
    ValueError
        If the computer has no sound output.
    '''
    import sounddevice as sd
    hostapis = sd.query_hostapis()
    index = None
    for name in DEFAULT_OUTPUT_HOSTAPIS:
        for hostapi in hostapis:
            if hostapi['name'] == name and hostapi['default_output_device'] >= 0:
                index = hostapi['default_output_device']
                break
        if index is not None:
            break
    try:
        if index is None:
            device = sd.query_devices(kind='output')
        else:
            device = sd.query_devices(index)
    except sd.PortAudioError as e:
        raise ValueError('This computer has no sound output.') from e
    hostapi = hostapis[device['hostapi']]['name']
    return device_query(device['name'], hostapi), int(device['default_samplerate'])


def resolve_io():
    '''
    The IO manifest to run psi with, and the environment it needs.

    This is the one place CFTSCAL_IO is interpreted. cftscal's own
    calibrations and every launcher built on it (cfts, abts, noise-exp)
    pass the result to psi as ``--io``, and `io_manifest`, which fills the
    launchers' channel choices, loads the same thing -- so the channels a
    user picks from are the channels the experiment then runs on.

    Returns
    -------
    manifest : str
        The value for psi's ``--io``.
    env : dict
        Environment variables the manifest reads. Empty except for the
        sound card, whose manifest is configured entirely from them.

    Raises
    ------
    ValueError
        If no manifest is configured, or CFTSCAL_IO is 'default' and this
        machine has no IO manifest of its own.
    '''
    io = get_config('CFTSCAL_IO').strip()
    if io == IO_SOUND_CARD:
        rate = get_config('CFTSCAL_SAMPLE_RATE')
        env = {
            'PSI_SOUND_DEVICE_NAME': device_query(
                get_config('CFTSCAL_DEVICE_NAME'),
                get_config('CFTSCAL_DEVICE_HOSTAPI')),
            'PSI_SOUND_DEVICE_FS': str(int(rate)),
        }
        return SOUND_CARD_MANIFEST, env
    if io == IO_DEFAULT:
        return str(get_default_io()), {}
    if not io:
        raise ValueError(
            'No IO manifest is selected. Choose the hardware in cftscal\'s '
            'workspace settings, or set CFTSCAL_IO.')
    return io, {}


NO_OUTPUT_ERROR = '''
No output channels could be found in the IO manifest. To use this plugin, you
must have at least one analog output channel.
'''

# Cache IO manifest on load because this can sometimes be slow on some systems
# (e.g., TDT).
IO_MANIFEST = None


def reset_io_manifest():
    """Clear the cached IO manifest so the next call reloads from current settings."""
    global IO_MANIFEST
    IO_MANIFEST = None


def io_manifest():
    '''
    The IO manifest `resolve_io` selects, loaded into this process.
    '''
    global IO_MANIFEST
    if IO_MANIFEST is None:
        manifest, env = resolve_io()
        # The sound card manifest reads its device from the environment
        # when it is instantiated, here as much as in a psi subprocess.
        os.environ.update(env)
        # initialize_io_manifest rather than load_io_manifest(...)(): the
        # manifest is Enaml, so the hardware is not touched until it is
        # instantiated. Doing the instantiation ourselves put the interesting
        # failure outside psi's error handling, and a missing sound card
        # surfaced as a bare ValueError from sounddevice that named neither
        # the manifest nor the setting that chose the device.
        IO_MANIFEST = initialize_io_manifest(manifest)
    return IO_MANIFEST


def list_outputs(raise_error=True, digital=False):
    '''
    List the hardware output channels in the IO manifest.

    Parameters
    ----------
    raise_error : bool
        If True, raise a ValueError when there are none (or the IO manifest
        can't be loaded). If False, return an empty dict instead.
    digital : bool
        If True, list hardware-timed digital outputs as well as analog ones
        (e.g., for an IR emitter on a digital line).

    Returns
    -------
    dict
        Maps each channel's label to its name.
    '''
    outputs = {}
    try:
        manifest = io_manifest()
    except ValueError as e:
        if raise_error:
            raise
        else:
            return outputs

    types = (HardwareAOChannel, HardwareDOChannel) if digital \
        else HardwareAOChannel
    for obj in manifest.traverse():
        if isinstance(obj, types):
            outputs[obj.label] = obj.name

    if len(outputs) == 0 and raise_error:
        raise ValueError(NO_OUTPUT_ERROR)

    return outputs


def output_channel_name(name):
    '''
    The full name psi connects an output to, e.g. 'hw_ao::speaker_1'.

    cftscal passes output channels to paradigms by their bare name (e.g.,
    `CFTSCAL_OUTPUT=ir_emitter`), but psi names each channel with its type
    in front. This finds out whether the channel is an analog or a digital
    output.

    Parameters
    ----------
    name : str
        The output channel's name in the IO manifest. A name that already
        has a type in front (e.g. 'hw_do::ir_emitter') is returned as is.

    Returns
    -------
    str
        'hw_ao::<name>' or 'hw_do::<name>'.
    '''
    if '::' in name:
        return name
    for obj in io_manifest().traverse():
        if isinstance(obj, (HardwareAOChannel, HardwareDOChannel)) \
                and obj.name == name:
            return f'{obj.type_code}::{name}'
    valid = ', '.join(list_outputs(raise_error=False, digital=True).values())
    raise ValueError(f'No output channel named "{name}" in the IO manifest. '
                     f'Valid outputs are {valid}.')


NO_INPUT_ERROR = '''
No input channels could be found in the IO manifest. To use this plugin, you must
have at least one analog input channel.
'''


def list_inputs(raise_error=True):
    inputs = {}
    try:
        manifest = io_manifest()
    except ValueError as e:
        if raise_error:
            raise
        else:
            return inputs

    for obj in manifest.traverse():
        if isinstance(obj, HardwareAIChannel):
            inputs[obj.label] = obj.name
    if len(inputs) == 0 and raise_error:
        raise ValueError(NO_INPUT_ERROR)
    return inputs


NO_STARSHIP_ERROR = '''
No starship could be found in the IO manifest. To use this plugin, you must
have an analog input channel named starship_ID_microphone and two analog output
channels named starship_ID_primary and starship_ID_secondary. ID is the name of
the starship that will appear in any drop-down selectors where you can select
which starship to use (assuming your system is configured for more than one
starship).
'''

def list_starship_connections(raise_error=True):
    '''
    List all starships found in the IO Manifest
    '''
    starships = {}
    for name in list_connections('hw_ai', 'starship', raise_error=raise_error).values():
        _, starship_id, starship_input = name.split('_')
        starships.setdefault(starship_id, []).append(starship_input)

    for name in list_connections('hw_ao', 'starship', raise_error=raise_error).values():
        _, starship_id, starship_output = name.split('_')
        starships.setdefault(starship_id, []).append(starship_output)

    choices = {}
    for name, channels in starships.items():
        for c in ('microphone', 'primary', 'secondary'):
            if c not in channels:
                raise ValueError(f'Must define starship_{name}_{c} channel')
        choices[name] = f'starship_{name}'

    if len(choices) == 0 and raise_error:
        raise ValueError(NO_STARSHIP_ERROR)

    return choices



NO_DEVICE_ERROR = '''
No channel supporting {} could be found in the IO manifest. To use this plugin,
you must add {} as a supported device to at least one channel via the
supported_devices list attribute on that channel.
'''


valid_type_codes = [
    'hw_ai',
    'hw_ao',
    'hw_di',
    'hw_do',
    'sw_ai',
    'sw_ao',
    'sw_di',
    'sw_do',
]


def list_connections(channel_type_code, device_types, label_fmt=None,
                     as_expression=False, raise_error=True):
    '''
    List the channels in the IO manifest that can connect to a device.

    Parameters
    ----------
    channel_type_code : str or list of str
        The type(s) of channel to look at (e.g., 'hw_ao', or
        ['hw_ao', 'hw_do'] for an IR emitter that can be on an analog or a
        digital output).
    device_types : str or list of str
        A channel qualifies if any of these is in its `supported_devices`.
    label_fmt : callable, optional
        Applied to each channel's label.
    as_expression : bool
        If True, quote each name so that it evaluates to a string in a
        context expression.
    raise_error : bool
        If True, raise a ValueError when nothing qualifies.

    Returns
    -------
    dict
        Maps each channel's (formatted) label to its name.
    '''
    channel_type_codes = [channel_type_code] \
        if isinstance(channel_type_code, str) else list(channel_type_code)
    for type_code in channel_type_codes:
        if type_code not in valid_type_codes:
            raise ValueError(f'Invalid channel type code: {type_code}')
    if isinstance(device_types, str):
        device_types = [device_types]
    if label_fmt is None:
        label_fmt = lambda x: x
    choices = {}

    try:
        manifest = io_manifest()
    except ValueError as e:
        if raise_error:
            raise
        else:
            return choices

    for obj in manifest.traverse():
        if isinstance(obj, Channel):
            if obj.type_code in channel_type_codes:
                for device_type in device_types:
                    if device_type in obj.supported_devices:
                        label = label_fmt(obj.label)
                        if as_expression:
                            # Wrap name in quotation marks so that `eval` returns a
                            # string when this is passed through the context
                            # expression evaluation system.
                            name = f'"{obj.name}"'
                        else:
                            name = obj.name
                        choices[label] = name
                        break

    if len(choices) == 0 and raise_error:
        info = ', '.join(device_types)
        raise ValueError(NO_DEVICE_ERROR.format(info, info))
    return choices


list_speaker_connections = \
    partial(list_connections, 'hw_ao', 'speaker')
list_measurement_microphone_connections = \
    partial(list_connections, 'hw_ai', 'measurement_microphone')
list_generic_microphone_connections = \
    partial(list_connections, 'hw_ai', ['generic_microphone', 'measurement_microphone'])
list_input_amplifier_connections = \
    partial(list_connections, 'hw_ai', 'input_amplifier')


#: How each channel type code reads in a sentence.
CHANNEL_KINDS = {
    'hw_ai': 'analog input',
    'hw_ao': 'analog output',
    'hw_di': 'digital input',
    'hw_do': 'digital output',
    'sw_ai': 'software analog input',
    'sw_ao': 'software analog output',
    'sw_di': 'software digital input',
    'sw_do': 'software digital output',
}


def describe_requirement(probe):
    '''
    Say, in plain language, what a hardware probe looks for.

    A calibration plugin lists the probes it needs in its manifest's
    ``settings_config`` and loads only when every one of them finds
    something in the IO manifest. This turns one of those probes back into
    a sentence for Workspace Settings, so the explanation always matches
    the check that is actually made.

    Parameters
    ----------
    probe : callable
        One of the ``list_*`` functions in this module, or a
        ``functools.partial`` of :func:`list_connections`.

    Returns
    -------
    str
        What the IO manifest must contain for the probe to succeed. May
        span several lines.
    '''
    if probe is list_inputs:
        return 'at least one analog input channel'
    if probe is list_outputs:
        return 'at least one analog output channel'
    if probe is list_starship_connections:
        # On several lines: it is too long for one.
        return ('a starship: these channels, each with "starship" in its '
                'supported devices\n'
                'starship_<ID>_microphone (analog input)\n'
                'starship_<ID>_primary (analog output)\n'
                'starship_<ID>_secondary (analog output)')
    if isinstance(probe, partial) and probe.func is list_connections:
        bound = inspect.signature(list_connections) \
            .bind_partial(*probe.args, **probe.keywords).arguments
        type_codes = bound.get('channel_type_code')
        if isinstance(type_codes, str):
            type_codes = [type_codes]
        kind = ' or '.join(CHANNEL_KINDS.get(t, t) for t in type_codes or []) \
            or 'a'
        device_types = bound.get('device_types', [])
        if isinstance(device_types, str):
            device_types = [device_types]
        devices = ' or '.join(f'"{d}"' for d in device_types)
        article = 'an' if kind[0] in 'aeiou' else 'a'
        return f'{article} {kind} channel with {devices} in its supported devices'
    # A probe this function doesn't know: name it, at least.
    name = getattr(probe, '__name__', None) or repr(probe)
    return f'hardware found by {name}'


def check_requirement(probe):
    '''
    Whether a hardware probe finds anything in the current IO manifest.

    Parameters
    ----------
    probe : callable
        As for :func:`describe_requirement`.

    Returns
    -------
    bool
        True if it does. False if it finds nothing or the IO manifest can't
        be loaded (the plugin is then not loaded either).
    '''
    try:
        return bool(probe(raise_error=False))
    except Exception:
        log.debug('Hardware probe %r failed', probe, exc_info=True)
        return False


def show_connections():
    print(f'Looking for connections in {resolve_io()[0]}')
    fn_list = {
        'Starship': list_starship_connections,
        'Input Amplifier': list_input_amplifier_connections,
        'Speaker': list_speaker_connections,
        'Measurement Microphone': list_measurement_microphone_connections,
        'Generic Microphone': list_generic_microphone_connections,
        'Input': list_inputs,
    }

    for name, fn in fn_list.items():
        try:
            options = fn()
            print('============================================')
            print(f' {name} ')
            print('============================================')
            for k, v in options.items():
                print(f' * {k}: {v}')
        except ValueError as e:
            print(e)


if __name__ == '__main__':
    show_connections()
