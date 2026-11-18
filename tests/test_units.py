'''
Tests for showing recorded signals in their calibration's units
(`cftscal.units`): pascals and dB SPL for a microphone, volts and dB re 1 V
for a channel calibrated as unity.
'''
import enaml
import numpy as np
import pytest

from psiaudio import util
from psiaudio.calibration import FlatCalibration, InterpCalibration

from cftscal.plugins.input_recording import measure_sound as ms
from cftscal.units import (
    PRESSURE, VOLTAGE, amplitude_units, level_units, repair_reference,
    shared_units, signal_units,
)

with enaml.imports():
    from cftscal.plugins.input_recording.view import (
        analysis_row_labels, region_levels, region_metadata,
        transpose_analysis,
    )


################################################################################
# Units of a calibration
################################################################################
@pytest.mark.parametrize('calibration, expected', [
    (FlatCalibration.from_mv_pa(50), PRESSURE),
    (InterpCalibration.from_spl([1e3, 2e3], [90, 90]), PRESSURE),
    (FlatCalibration.unity(), VOLTAGE),
    # Saved before the reference was set: volts, as get_level treats it.
    (FlatCalibration(sensitivity=0), VOLTAGE),
])
def test_signal_units(calibration, expected):
    assert signal_units(calibration) is expected


def test_unsupported_reference_raises():
    with pytest.raises(ValueError, match='not supported'):
        signal_units(FlatCalibration.as_attenuation())


def test_repair_reference_old_starship_microphone():
    # A starship microphone's calibration saved before it said it was in dB
    # SPL: get_level gave values ~94 dB too high.
    cal = InterpCalibration([1e3, 2e3], [100, 100],
                            attrs={'class': 'cftscal.objects.CFTSStarshipCalibration'})
    assert repair_reference(cal) is cal
    assert signal_units(cal) is PRESSURE
    # 1 V at 100 dB SPL/V is 100 dB SPL.
    assert util.patodb(cal.get_level(1.0)) == pytest.approx(100)


def test_repair_reference_leaves_others():
    unity = FlatCalibration(sensitivity=0, attrs={'class': 'something.Else'})
    assert repair_reference(unity).reference is None
    no_attrs = FlatCalibration(sensitivity=0)
    assert repair_reference(no_attrs).reference is None


def test_to_db():
    assert PRESSURE.to_db(1.0) == pytest.approx(93.98, abs=0.01)
    assert VOLTAGE.to_db(1.0) == pytest.approx(0)
    assert VOLTAGE.from_db_spl(PRESSURE.to_db(0.5)) == \
        pytest.approx(VOLTAGE.to_db(0.5))


def test_combined_units():
    assert shared_units([PRESSURE, PRESSURE]) is PRESSURE
    assert shared_units([PRESSURE, VOLTAGE]) is None
    assert shared_units([]) is None
    assert amplitude_units([PRESSURE, VOLTAGE]) == 'Pa, V'
    assert amplitude_units([]) == 'Pa'
    assert level_units([VOLTAGE]) == 'dB re 1 V'
    assert level_units([PRESSURE, VOLTAGE]) == 'dB SPL, dB re 1 V'


################################################################################
# Analysis table
################################################################################
def _tone(rms, fs=48000, seconds=1):
    t = np.arange(int(fs * seconds)) / fs
    return rms * np.sqrt(2) * np.sin(2 * np.pi * 1000 * t)


def test_levels_in_volts():
    y = _tone(1.0)
    levels = region_levels(y, y, VOLTAGE)
    assert levels['rms'] == pytest.approx(0, abs=0.01)
    assert levels['pe'] == pytest.approx(0, abs=0.01)
    # The same signal taken as pascals is ~94 dB higher.
    assert region_levels(y, y)['rms'] == pytest.approx(93.98, abs=0.01)


def _entry(units, rms=60.0):
    return {'color': 'red', 'recording': 'r', 'channel': 'Ch 0',
            'duration': 1.0, 'rms': rms, 'dba': rms, 'pe': rms, 'peak': rms,
            'max_pa': 0.5, 'min_pa': -0.5, 'units': units}


def test_row_labels_in_pascals_are_unchanged():
    assert analysis_row_labels([_entry(PRESSURE)]) == \
        ['', 'Dur (s)', 'dB SPL', 'dBA', 'peSPL', 'Peak SPL', 'Max (Pa)',
         'Min (Pa)']
    # Nothing plotted, or entries made before units were tracked.
    assert analysis_row_labels([]) == analysis_row_labels([_entry(PRESSURE)])


def test_row_labels_in_volts():
    assert analysis_row_labels([_entry(VOLTAGE)]) == \
        ['', 'Dur (s)', 'dB re 1 V', 'dBA re 1 V', 'pe dB re 1 V',
         'Peak dB re 1 V', 'Max (V)', 'Min (V)']


def test_mixed_units_label_each_cell():
    analysis = [_entry(PRESSURE, 94.0), _entry(VOLTAGE, -20.0)]
    labels = analysis_row_labels(analysis)
    assert labels[2:] == ['RMS level', 'A-weighted level',
                          'Peak-equivalent level', 'Peak level', 'Max', 'Min']
    rows, _ = transpose_analysis(analysis)
    rms = rows[2]
    assert rms == {'c0': '94.0 dB SPL', 'c1': '-20.0 dB re 1 V'}
    maximum = rows[6]
    assert maximum == {'c0': '0.500 Pa', 'c1': '0.500 V'}
    # Durations have no unit to add.
    assert rows[1] == {'c0': '1.00', 'c1': '1.00'}


def test_shared_units_cells_have_no_unit():
    rows, _ = transpose_analysis([_entry(VOLTAGE), _entry(VOLTAGE)])
    assert rows[2] == {'c0': '60.0', 'c1': '60.0'}


################################################################################
# Measure Sound emulation
################################################################################
def test_measure_sound_levels_in_volts():
    fs = 48000
    y = _tone(0.1, fs)
    pa = ms.levels(y, fs)
    volts = ms.levels(y, fs, VOLTAGE)
    offset = VOLTAGE.to_db(1.0) - PRESSURE.to_db(1.0)
    for key in ('rms', 'pe', 'peak', 'dba'):
        assert volts[key] == pytest.approx(pa[key] + offset)
    assert volts['rms'] == pytest.approx(VOLTAGE.to_db(0.1), abs=0.01)


################################################################################
# Exported regions
################################################################################
class _Recording:
    sensors = {'ai0': {'label': 'Ch 0'}, 'ai1': {'label': 'Ch 1'}}
    generator = 'speaker'
    filename = 'recording'

    class datetime:
        @staticmethod
        def isoformat():
            return '2026-11-18T10:00:00'


def test_exported_region_units():
    entry = {'item': _Recording(), 'region': (0, 1),
             'channels': [('ai0', np.zeros(4)), ('ai1', np.zeros(4))],
             'units': {'ai0': PRESSURE, 'ai1': PRESSURE}}
    assert region_metadata(entry, {})['units'] == 'Pa'
    entry['units'] = {'ai0': PRESSURE, 'ai1': VOLTAGE}
    assert region_metadata(entry, {})['units'] == {'ai0': 'Pa', 'ai1': 'V'}
    # Regions from before units were tracked were in pascals.
    del entry['units']
    assert region_metadata(entry, {})['units'] == 'Pa'
