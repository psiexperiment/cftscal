'''
Tests for `cftscal.paradigms.validation`: validation tones must be playable
on the hardware.
'''
import numpy as np

from cftscal.paradigms.validation import playable_frequencies


class Channel:

    def __init__(self, fs):
        self.fs = fs


def test_drops_frequencies_above_nyquist():
    # The default validation range on a 44.1 kHz sound card. 22.6 kHz was
    # validated against a probe-tube calibration that ends at 22.05 kHz.
    frequencies = [500, 11313.7, 16000, 22627.4, 32000, 45254.8]
    result = playable_frequencies(frequencies, [Channel(44100), Channel(44100)])
    np.testing.assert_array_equal(result, [500, 11313.7, 16000])


def test_lowest_sampling_rate_limits():
    result = playable_frequencies([20e3, 30e3, 40e3],
                                  [Channel(100e3), Channel(48e3)])
    np.testing.assert_array_equal(result, [20e3])


def test_keeps_everything_on_a_fast_rig():
    frequencies = [500, 45254.8]
    np.testing.assert_array_equal(
        playable_frequencies(frequencies, [Channel(100e3)]), frequencies)
