'''
Tests for the Speaker Calibration plot, including the tone sensitivity
(``tone_sens.csv``) that is saved when a calibration is validated.
'''
import json

import enaml
import numpy as np
import pandas as pd
import pytest

from cftscal.objects import CFTSSpeakerCalibration


FREQUENCY = np.array([0.0, 1000.0, 2000.0, 4000.0])


def _calibration(path, tones=None, day=1):
    '''
    Write a made-up Golay calibration and return it.

    Parameters
    ----------
    path : pathlib.Path
        Folder to create.
    tones : {None, dict}
        Sensitivity for each tone frequency. If None, the calibration was
        never validated, so no tone file is written.
    day : int
        Day of the month it was run. Calibrations with the same name and date
        are considered the same one, so give each its own when making several.
    '''
    path.mkdir()
    (path / 'metadata.json').write_text(json.dumps({
        'datetime': f'2026-07-{day:02d}T00:00:00',
        'microphone': 'GRAS-40DP',
        'method': 'golay',
    }))
    pd.DataFrame({
        'n_bits': 14,
        'output_gain': -20.0,
        'frequency': FREQUENCY,
        'sens': [90.0, 100.0, 101.0, 102.0],
    }).to_csv(path / 'golay_sens.csv', index=False)
    if tones is not None:
        # Same layout as validate_spl in calibration_mixins.enaml, which saves
        # the row number as an unnamed first column.
        pd.DataFrame({
            'channel_name': 'cal_microphone',
            'frequency': list(tones),
            'sens': list(tones.values()),
        }).to_csv(path / 'tone_sens.csv')
    return CFTSSpeakerCalibration('SPK1', path)


@pytest.fixture
def manager(qt_app):
    with enaml.imports():
        from cftscal.plugins.speaker.view import SpeakerPlotManager
    return SpeakerPlotManager()


def test_load_tone_sens(tmp_path):
    cal = _calibration(tmp_path / 'a', {2000.0: 101.5, 1000.0: 99.5})
    sens = cal.load_tone_sens()
    assert sens.to_dict() == {1000.0: 99.5, 2000.0: 101.5}
    assert list(sens.index) == [1000.0, 2000.0]


def test_load_tone_sens_not_validated(tmp_path):
    assert _calibration(tmp_path / 'a').load_tone_sens() is None


def test_tones_hidden_by_default(manager, tmp_path):
    manager.notify(_calibration(tmp_path / 'a', {1000.0: 99.5}), True)
    assert manager.tone_plots == {}


def test_toggle_tones(manager, tmp_path):
    # Only the validated calibration gets points, and unticking the box
    # removes them without touching the curves.
    validated = _calibration(tmp_path / 'a', {1000.0: 99.5, 2000.0: np.nan})
    other = _calibration(tmp_path / 'b', day=2)
    manager.notify(validated, True)
    manager.notify(other, True)

    manager.show_tones = True
    assert list(manager.tone_plots) == [validated]
    plot = manager.tone_plots[validated]
    assert plot in manager.vb.addedItems
    x, y = plot.getOriginalDataset()
    np.testing.assert_allclose(x, [3])
    np.testing.assert_allclose(y, [99.5])

    manager.show_tones = False
    assert manager.tone_plots == {}
    assert plot not in manager.vb.addedItems
    assert len(manager.plots) == 2


def test_tones_follow_selection(manager, tmp_path):
    cal = _calibration(tmp_path / 'a', {1000.0: 99.5})
    manager.show_tones = True
    manager.notify(cal, True)
    assert list(manager.tone_plots) == [cal]
    manager.notify(cal, False)
    assert manager.tone_plots == {}
    assert manager.vb.addedItems == []


def test_damaged_tone_file_still_plots_calibration(manager, tmp_path):
    cal = _calibration(tmp_path / 'a')
    (cal.filename / 'tone_sens.csv').write_text('not,a,tone,file\n')
    manager.show_tones = True
    assert manager.notify(cal, True) is not None
    assert len(manager.plots) == 1
    assert manager.tone_plots == {}
