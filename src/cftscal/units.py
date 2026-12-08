'''
Units of a recorded signal once its calibration is applied.

A recorded channel's calibration converts volts into the units of whatever
was recorded: pascals for a microphone (levels in dB SPL), or volts again
for a channel calibrated as unity (levels in dB re 1 V), such as an IR
detector or a loopback of an output. Code that shows or measures recorded
signals (Input Recording, Play and Record, exporting them) asks
`signal_units` which it is, rather than assuming pascals.

What a calibration converts to is its `reference` (see
`psiaudio.calibration.BaseCalibration`): 'SPL' for pascals, and 'V' (or
None, for calibrations saved before the reference was always set) for volts.
'''
from dataclasses import dataclass

from psiaudio import util


# eq=False: compared and hashed by identity (there are only these two).
@dataclass(frozen=True, eq=False)
class SignalUnits:
    '''
    The units of a calibrated signal and the labels for its measurements.

    Attributes
    ----------
    amplitude : str
        Unit of the calibrated samples, e.g. 'Pa'.
    level : str
        Unit of a level, e.g. 'dB SPL'.
    reference : float
        Amplitude (RMS) that is 0 dB, e.g. 20e-6 Pa for dB SPL.
    playback_full_scale : float
        Amplitude that plays at full volume when a recording is listened to
        (see `cftscal.plugins.input_recording.region.Player`).
    labels : dict
        Labels for the levels measured from a recording (keys as
        `region_levels` in Input Recording's view): 'rms', 'dba', 'pe',
        'peak'.
    '''
    amplitude: str
    level: str
    reference: float
    playback_full_scale: float
    labels: dict

    def to_db(self, amplitude):
        '''
        Level of an RMS amplitude (in `amplitude` units), in `level` units.
        '''
        return util.db(amplitude, self.reference)

    def from_db_spl(self, level):
        '''
        Convert a level computed as if the signal were in pascals (dB SPL),
        e.g. by a function with dB SPL built in, into `level` units.
        '''
        return level + util.db(PRESSURE.reference / self.reference)


#: A signal in pascals: a calibrated microphone.
PRESSURE = SignalUnits(
    amplitude='Pa',
    level='dB SPL',
    reference=20e-6,
    # 20 Pa: a peak of 120 dB SPL. A fixed scale, so recordings can be
    # compared by ear -- a 94 dB SPL calibrator tone plays at about -23 dB
    # re full scale.
    playback_full_scale=20.0,
    labels={'rms': 'dB SPL', 'dba': 'dBA', 'pe': 'peSPL', 'peak': 'Peak SPL'},
)

#: A signal in volts: an input calibrated as unity.
VOLTAGE = SignalUnits(
    amplitude='V',
    level='dB re 1 V',
    reference=1.0,
    playback_full_scale=1.0,
    labels={'rms': 'dB re 1 V', 'dba': 'dBA re 1 V', 'pe': 'pe dB re 1 V',
            'peak': 'Peak dB re 1 V'},
)


#: cftscal calibrations whose sensitivity is in dB SPL per volt, but which
#: were saved without saying so (`reference` None) before their loaders set
#: `reference='SPL'`. Recognized from the class saved in their `attrs`.
_ACOUSTIC_CLASSES = {
    'cftscal.objects.CFTSStarshipCalibration',
    'cftscal.objects.CFTSSpeakerCalibration',
    'cftscal.objects.CFTSInEarCalibration',
    'cftscal.objects.CFTSGenericMicrophoneCalibration',
}


def repair_reference(calibration):
    '''
    Mark a calibration saved before cftscal's acoustic calibrations recorded
    their reference as being in dB SPL.

    Recordings keep the calibration as it was when they were made. A
    starship microphone's calibration used to be saved with no reference,
    so `get_level` treated its dB SPL sensitivity as volts and gave values
    about 94 dB too high. This sets its reference to 'SPL', so it converts
    to pascals like any other microphone.

    Parameters
    ----------
    calibration : psiaudio.calibration.BaseCalibration
        Calibration as loaded from a recording. Changed in place.

    Returns
    -------
    calibration
        The same calibration.
    '''
    if calibration.reference is None:
        attrs = calibration.attrs or {}
        if attrs.get('class') in _ACOUSTIC_CLASSES:
            calibration.reference = 'SPL'
    return calibration


def signal_units(calibration):
    '''
    The units a signal is in once `calibration` is applied
    (`calibration.get_level`).

    Parameters
    ----------
    calibration : psiaudio.calibration.BaseCalibration
        The recorded channel's calibration (see `repair_reference` for one
        loaded from an older recording).

    Returns
    -------
    SignalUnits
        `PRESSURE` or `VOLTAGE`.

    Raises
    ------
    ValueError
        For a calibration that converts to something else (e.g., the
        attenuation calibrations used while calibrating a speaker), which
        `get_level` cannot convert either.
    '''
    reference = calibration.reference
    if reference == 'SPL':
        return PRESSURE
    if reference in (None, 'V'):
        return VOLTAGE
    raise ValueError(f'Recorded signals with a {reference!r} calibration '
                     'are not supported.')


def shared_units(units):
    '''
    The units shared by several signals, or None if they differ (or there
    are none).
    '''
    units = set(units)
    return units.pop() if len(units) == 1 else None


def amplitude_units(units):
    '''
    Text naming the amplitude units of several signals: 'Pa', or 'Pa, V'
    when they differ. Defaults to pascals when there are none.
    '''
    names = sorted({u.amplitude for u in units})
    return ', '.join(names) if names else PRESSURE.amplitude


def level_units(units):
    '''
    Text naming the level units of several signals: 'dB SPL', or 'dB SPL,
    dB re 1 V' when they differ. Defaults to dB SPL when there are none.
    '''
    names = sorted({u.level for u in units})
    return ', '.join(names) if names else PRESSURE.level


__all__ = [
    'SignalUnits', 'PRESSURE', 'VOLTAGE', 'repair_reference', 'signal_units',
    'shared_units', 'amplitude_units', 'level_units',
]
