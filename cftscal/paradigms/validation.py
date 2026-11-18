'''
Helpers for the tone validation that follows a calibration.
'''
import logging

import numpy as np

log = logging.getLogger(__name__)


def playable_frequencies(frequencies, channels):
    '''
    The validation frequencies the hardware can play and record.

    A tone at or above half a channel's sampling rate (the Nyquist
    frequency) cannot be played or recorded on it, and is outside any
    calibration measured on it. The default validation range goes to
    50 kHz, which is fine at 100 kHz but not on a sound card at 44.1 or
    48 kHz.

    Parameters
    ----------
    frequencies : array-like
        Validation frequencies (Hz).
    channels : list
        Output and input channels used (each with an ``fs``).

    Returns
    -------
    numpy.ndarray
        The frequencies below the lowest Nyquist frequency of `channels`.
    '''
    frequencies = np.asarray(frequencies, dtype=float)
    nyquist = min(c.fs for c in channels) / 2
    keep = frequencies < nyquist
    if not keep.all():
        log.warning('Skipping validation at %s Hz: above the Nyquist '
                    'frequency (%g Hz)', frequencies[~keep], nyquist)
    return frequencies[keep]
