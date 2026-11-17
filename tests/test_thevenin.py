import numpy as np
import pandas as pd
import pytest

from cftscal import thevenin
from cftscal.thevenin import Air, ChirpResponse, TheveninSource, tube_impedance

FS = 100e3
N_FFT = 2100
SIGNATURE = (250.0, 50e3, 0.02, 'hann', 0.001, -40)
DESIGN_FREQS = [5.6e3, 8e3, 11.3e3, 16e3, 22.6e3, 32e3]


def true_source(freq):
    # Smooth, causal-looking source: a resonant speaker behind a small cavity.
    Ps = 0.01 / (1 + 1j * freq / 20e3) * np.exp(-2j * np.pi * freq * 50e-6)
    Zs = (0.5 + 1j * freq / 10e3) * 3
    return Ps, Zs


def make_tubes(noise=0.0, seed=0):
    rng = np.random.default_rng(seed)
    freq = np.fft.rfftfreq(N_FFT, 1 / FS)
    Ps, Zs = true_source(freq)
    air = Air()
    tubes, lengths = [], []
    for F in DESIGN_FREQS:
        # True length differs from the design length by up to 3%
        L = air.c / (2 * F) * (1 + rng.uniform(-0.03, 0.03))
        lengths.append(L)
        with np.errstate(all='ignore'):
            Z = tube_impedance(freq, L, air=air)
            P = Ps * Z / (Zs + Z)
        P[0] = 0
        P = P + noise * (rng.normal(size=P.shape) + 1j * rng.normal(size=P.shape))
        r = ChirpResponse(
            path=f'TH-{F / 1e3:g}', probe='MMM9', system='starship_X', fs=FS,
            P=pd.Series(P, index=freq), noise=pd.Series(np.full(len(freq), 1e-9), index=freq),
            signature=SIGNATURE, coupler=f'TH-{F / 1e3:g}'.replace('.', 'p'),
        )
        tubes.append((F, r))
    return tubes, np.array(lengths)


@pytest.fixture(scope='module')
def fitted():
    tubes, lengths = make_tubes()
    return thevenin.fit_thevenin(tubes), lengths


def test_design_frequency():
    assert thevenin.design_frequency('TH-5p6') == 5600
    assert thevenin.design_frequency('TH-32') == 32000
    assert thevenin.design_frequency('20240312-141705_TH-11p3_MMM1') == 11300
    assert thevenin.design_frequency('TH3-22p6') == 22600
    assert thevenin.design_frequency('20241016-103725_TH3-11p3_MMM5') == 11300
    assert thevenin.design_frequency('ER10B') is None
    assert thevenin.design_frequency('ETH-5') is None


def test_fit_recovers_source(fitted):
    src, lengths = fitted
    Ps, Zs = true_source(src.freq)
    np.testing.assert_allclose(src.lengths.values, lengths, rtol=1e-4)
    np.testing.assert_allclose(src.Ps, Ps, rtol=1e-4)
    np.testing.assert_allclose(src.Zs, Zs, rtol=1e-4)
    assert np.median(src.error) < 1e-8


def test_leave_one_out(fitted):
    src, _ = fitted
    predicted, model = src.leave_one_out()
    m = (src.freq > 2e3) & (src.freq < 40e3)
    # Away from tube resonances the prediction matches the model
    ratio = np.abs(predicted[:, m] / model[:, m])
    assert np.median(np.abs(ratio - 1)) < 1e-4


def test_ear_impedance(fitted):
    src, _ = fitted
    Ps, Zs = true_source(src.freq)
    Z_ear = 2 - 1j * 5e3 / src.freq
    P = Ps * Z_ear / (Zs + Z_ear)
    freq = src.tubes[0][1].P.index
    r = ChirpResponse(
        path='inear', probe='MMM9', system='starship_X', fs=FS,
        P=pd.Series(np.interp(freq, src.freq, P.real) + 1j * np.interp(freq, src.freq, P.imag), index=freq),
        noise=pd.Series(np.full(len(freq), 1e-9), index=freq), signature=SIGNATURE,
    )
    ear = src.ear_impedance(r)
    np.testing.assert_allclose(ear.Z, Z_ear, rtol=1e-4)
    assert ear.fraction_negative_resistance() == 0

    with pytest.raises(ValueError, match='does not match'):
        src.ear_impedance(ChirpResponse(**{**vars(r), 'signature': SIGNATURE[:-1] + (-30,)}))
    with pytest.warns(UserWarning, match='may not transfer'):
        src.ear_impedance(ChirpResponse(**{**vars(r), 'system': 'starship_Y'}))


def test_drive_spectrum_level():
    V = thevenin.drive_spectrum(SIGNATURE, FS, N_FFT)
    # Parseval: the per-bin rms values add up to the rms over the padded period
    n_chirp = int(FS * SIGNATURE[2])
    rms_padded = 10 ** (SIGNATURE[-1] / 20) * np.sqrt(n_chirp / N_FFT)
    assert np.sqrt(np.sum(np.abs(V) ** 2)) == pytest.approx(rms_padded, rel=0.01)


def test_save_load(fitted, tmp_path):
    src, _ = fitted
    src.save(tmp_path)
    loaded = TheveninSource.load(tmp_path)
    np.testing.assert_allclose(loaded.Ps, src.Ps, rtol=1e-8)
    np.testing.assert_allclose(loaded.Zs, src.Zs, rtol=1e-8)
    np.testing.assert_allclose(loaded.Ps_per_volt, src.Ps_per_volt, rtol=1e-6, equal_nan=True)
    np.testing.assert_allclose(loaded.lengths.values, src.lengths.values)
    assert loaded.lengths.index.tolist() == src.lengths.index.tolist()
    assert loaded.signature == src.signature
    assert loaded.probe == src.probe and loaded.system == src.system
    assert loaded.tubes is None

    # A reloaded source (rounded frequencies) still applies to recordings
    _, r = src.tubes[0]
    np.testing.assert_allclose(loaded.ear_impedance(r).Z, src.ear_impedance(r).Z, rtol=1e-6)


def test_too_few_tubes():
    tubes, _ = make_tubes()
    with pytest.raises(ValueError, match='at least 3'):
        thevenin.fit_thevenin(tubes[:2])
