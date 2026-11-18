'''
Thevenin-equivalent source of a starship (probe) from closed-tube recordings.

With the probe driving a load of impedance Z, the probe microphone measures

    P = Ps Z / (Zs + Z)   <=>   Ps Z - Zs P = P Z

With N >= 2 loads of known impedance this is linear in (Ps, Zs) and is solved
by least squares at each frequency. The loads are rigid-terminated tubes
(couplers named ``TH-<design frequency in kHz>``, e.g. ``TH-5p6``, ``TH-32``,
or ``TH3-32`` for tube set 3, with a length of c / (2 * design frequency)). Their exact lengths
are not known, so the lengths are adjusted to minimize the least-squares
error (Allen 1986; Keefe et al. 1992; Neely & Gorga 1998).

Units. The fit stays in raw microphone volts: the drive and the microphone
are the same for the tubes and the ear, so the microphone transfer function
and the drive spectrum cancel out of Zs and of the ear impedance. Impedances
are normalized by the characteristic impedance of the calibration tube,
rho c / S. The microphone calibration is used only to express Ps in Pa.

Requirements for applying a source to an in-ear recording:

* Same probe and same hardware chain (the source includes the output
  amplifier and the input chain).
* Same stimulus: chirp parameters and level must match (checked).
* Probe hardware unchanged since the tube recordings (tip, tubing, speaker).
  This cannot be checked from the data.

Typical use::

    from cftscal import thevenin
    tubes = thevenin.load_tube_set(paths, level=-40)
    src = thevenin.fit_thevenin(tubes)
    src.save('MMM1 thevenin')
    ear = src.ear_impedance(thevenin.load_chirp_response(inear_path, level=-40))

From the command line::

    python -m cftscal.thevenin <folder with TH- recordings> --probe MMM1 \\
        --level -40 --output <folder>
'''
import argparse
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import warnings

import numpy as np
import pandas as pd
from scipy import optimize

from psiaudio import stim, util


#: Coupler names for Thevenin tubes: ``TH-<design frequency in kHz>``, with an
#: optional tube-set number after ``TH`` (e.g. ``TH-5p6``, ``TH3-32``). See also
#: cftscal.migrate_thevenin.
THEVENIN_COUPLER_PATTERN = r'(?<![A-Za-z])TH\d*-(\d+(?:[p.]\d+)?)'

#: Stimulus settings that must match between tube and in-ear recordings.
SIGNATURE_KEYS = ['hw_ao_chirp_start_frequency', 'hw_ao_chirp_end_frequency',
                  'hw_ao_chirp_duration', 'hw_ao_chirp_window',
                  'hw_ao_iti_duration']

DEFAULT_TUBE_RADIUS = 1.5e-3      # m, inner radius (4 mm OD, 0.5 mm wall)
DEFAULT_FIT_BAND = (1e3, 45e3)    # Hz, frequencies used for the length fit
DEFAULT_MIN_SNR_DB = 20           # frequencies where any tube is noisier are unreliable


################################################################################
# Calibration protocol
################################################################################
#: The chirp used for every Thevenin tube recording, by psi context item.
#: It is the in-ear calibration chirp (``cftscal.paradigms.iec``), since a
#: source applies only to in-ear recordings made with the same stimulus.
#: Those in `SIGNATURE_KEYS`, with the level, are the recording's signature
#: (see `ChirpResponse.signature`).
STIMULUS = {
    'hw_ao_chirp_start_frequency': 250.0,
    'hw_ao_chirp_end_frequency': 50000.0,
    'hw_ao_chirp_duration': 0.02,
    'hw_ao_chirp_window': 'hann',
    'hw_ao_iti_duration': 0.001,
    'hw_ao_averages': 32,
    'hw_ao_chirp_equalize': True,
    'hw_ao_chirp_max_correction': 20,
}

#: Chirp levels played, in dB re 1 Vrms, in the order of the in-ear
#: calibration: the source is fitted at the first, the second is a spare,
#: and -400 is silence.
LEVELS = (-40, -50, -400)

#: Level the source is fitted at.
LEVEL = LEVELS[0]

#: The signature every tube recording must have (`ChirpResponse.signature`).
SIGNATURE = tuple(STIMULUS[k] for k in SIGNATURE_KEYS) + (LEVEL,)

#: Tube design frequencies, as written in coupler names (``TH-5p6`` is
#: 5.6 kHz), and nominal lengths (m). The design frequency is the tube's
#: half-wave resonance, c / (2 L). Actual lengths differ slightly and are
#: fitted (see `fit_thevenin`).
NOMINAL_TUBES = (
    ('5p6', 30.3e-3),
    ('8', 21.4e-3),
    ('11p3', 15.2e-3),
    ('16', 10.7e-3),
    ('22p6', 7.6e-3),
    ('32', 5.4e-3),
)

#: Frequencies (Hz) where recordings are checked: where the source is used.
CHECK_BAND = (4e3, 16e3)

#: Two recordings of one tube agree if the RMS of their difference over
#: `CHECK_BAND` is at least this far (dB) below their RMS level. Repeats of
#: a well-seated probe were 29 to 40 dB apart; a badly seated one, 10 to
#: 15 dB.
REPEAT_TOLERANCE_DB = -20

#: A recording is noisy if fewer than this fraction of frequencies in
#: `CHECK_BAND` reach the minimum signal-to-noise ratio. Good recordings
#: had 95% or more.
MIN_SNR_FRACTION = 0.9

#: A fitted tube length further than this fraction from nominal suggests
#: the wrong tube (neighbors in a set differ by 41%). Correct tubes have
#: fitted 0.89 to 1.01 times their nominal length.
LENGTH_TOLERANCE = 0.2

#: A tube whose impedance, predicted from the other tubes, misses the model
#: by more than this (median relative error over `CHECK_BAND`) does not
#: agree with them. Good sets were 0.03 to 0.25.
LEAVE_ONE_OUT_TOLERANCE = 0.35


@dataclass(frozen=True)
class TubeSet:
    '''
    A set of Thevenin calibration tubes.

    Attributes
    ----------
    name : str
        Key in `TUBE_SETS`, saved with the calibration.
    label : str
        Description shown to the user.
    prefix : str
        Start of the tubes' coupler names (e.g. ``TH-`` for ``TH-5p6``).
    radius : float
        Inner radius of the tubes (m).
    '''
    name: str
    label: str
    prefix: str
    radius: float = DEFAULT_TUBE_RADIUS

    @property
    def tubes(self):
        '''
        list of (str, float, float)
            Coupler name, design frequency (Hz) and nominal length (m) of
            each tube, longest first.
        '''
        result = []
        for frequency, length in NOMINAL_TUBES:
            coupler = f'{self.prefix}{frequency}'
            result.append((coupler, design_frequency(coupler), length))
        return result


#: The lab's tube sets. Both are 3 mm inside diameter.
TUBE_SETS = {
    'steel': TubeSet('steel', 'Steel tubes, plastic end plate', 'TH-'),
    'brass': TubeSet('brass', 'Brass tubes, brass end plate', 'TH3-'),
}


################################################################################
# Acoustics
################################################################################
@dataclass(frozen=True)
class Air:
    '''
    Properties of air at 1 atm.
    '''
    temperature_c: float = 22.0
    gamma: float = 1.402      # ratio of specific heats
    nu: float = 0.8457        # sqrt(Prandtl number)

    @property
    def T(self):
        return self.temperature_c + 273.15

    @property
    def rho(self):
        'Density, kg/m^3'
        return 1.2929 * 273.15 / self.T

    @property
    def c(self):
        'Speed of sound, m/s'
        return 331.3 * np.sqrt(self.T / 273.15)

    @property
    def eta(self):
        'Shear viscosity, Pa s'
        return 1.846e-5 * (self.T / 300) ** 0.7

    def zc(self, radius):
        'Characteristic impedance rho c / S of a tube, Pa s / m^3'
        return self.rho * self.c / (np.pi * radius ** 2)


def tube_impedance(freq, length, radius=DEFAULT_TUBE_RADIUS, air=Air()):
    '''
    Input impedance of a rigid-terminated cylinder with first-order
    (Kirchhoff) viscothermal wall losses, normalized by rho c / S.
    Uses the exp(+j w t) convention of numpy's rfft.
    '''
    w = 2 * np.pi * np.asarray(freq, dtype=float)
    with np.errstate(divide='ignore', invalid='ignore'):
        rv = radius * np.sqrt(air.rho * w / air.eta)
        loss = (1 - 1j) / (np.sqrt(2) * rv)
    gamma = 1j * w / air.c * (1 + loss * (1 + (air.gamma - 1) / air.nu))
    zc = 1 + loss * (1 - (air.gamma - 1) / air.nu)
    return zc / np.tanh(gamma * length)


def design_frequency(coupler):
    '''
    Design frequency (Hz) of a Thevenin tube from its coupler name, e.g.
    ``TH-5p6`` -> 5600, ``TH-32`` -> 32000. Returns None if the name is not a
    Thevenin coupler.
    '''
    m = re.search(THEVENIN_COUPLER_PATTERN, coupler)
    if m is None:
        return None
    return float(m.group(1).replace('p', '.')) * 1e3


################################################################################
# Loading chirp recordings
################################################################################
@dataclass
class ChirpResponse:
    '''
    Coherent average of the chirp recordings at one level.

    Tube and in-ear calibrations use the same paradigm: a train of chirps
    separated by ``hw_ao_iti_duration``. Averaging over one full period
    (chirp + ITI) captures the ringing that spills past the end of the
    chirp. The first epoch is dropped because it is not preceded by a chirp.
    '''
    path: Path
    probe: str
    system: str               # hardware chain (e.g., starship_A)
    fs: float
    P: pd.Series              # complex, mic Vrms per frequency bin
    noise: pd.Series          # magnitude, Vrms (+/- alternating average)
    cal: object = None        # microphone calibration
    signature: tuple = ()
    coupler: str = ''
    #: Recordings averaged into this response; just `path` for one.
    runs: list = field(default_factory=list)

    def __post_init__(self):
        if not self.runs:
            self.runs = [self.path]

    @property
    def snr_db(self):
        return util.db(np.abs(self.P)) - util.db(self.noise)

    def snr_fraction(self, band=CHECK_BAND, min_snr_db=DEFAULT_MIN_SNR_DB):
        '''
        Fraction of frequencies in `band` (Hz) whose signal-to-noise ratio
        is at least `min_snr_db`.
        '''
        f = self.P.index.values
        m = (f >= band[0]) & (f <= band[1])
        return float(np.mean(self.snr_db.values[m] >= min_snr_db))

    @property
    def n_fft(self):
        'Number of samples in the averaged period.'
        freq = self.P.index.values
        return int(round(self.fs / (freq[1] - freq[0])))


def _coupler(path):
    meta = Path(path) / 'metadata.json'
    if meta.exists():
        coupler = json.loads(meta.read_text()).get('coupler')
        if coupler:
            return coupler
    m = re.search(THEVENIN_COUPLER_PATTERN, Path(path).name)
    return m.group(0) if m else ''


def load_chirp_response(path, level=None):
    '''
    Load a chirp recording (Thevenin tube or in-ear calibration).

    Parameters
    ----------
    path : path-like
        Recording folder, zip, or folder containing the zip.
    level : float, optional
        Chirp level (``hw_ao_chirp_level``). Defaults to the highest level
        in the recording. Tube and in-ear recordings must use the same level.
    '''
    from cftsdata import iec
    path = Path(path)
    fh = iec.IEC(path)
    fs = fh.hw_ai.fs
    cal = fh.hw_ai.get_calibration()
    iti = fh.get_setting('hw_ao_iti_duration')
    epochs = fh.get_epochs(extra_duration=iti)
    if level is None:
        level = epochs.index.unique('hw_ao_chirp_level').max()
    epochs = epochs.xs(level, level='hw_ao_chirp_level').iloc[1:]

    x = epochs.values
    mean = x.mean(axis=0)
    n = len(x) // 2 * 2
    sign = np.where(np.arange(n) % 2, -1, 1)[:, np.newaxis]
    noise = (x[:n] * sign).mean(axis=0)

    freq = pd.Index(util.psd_freq(mean, fs), name='frequency')
    signature = tuple(fh.get_setting(k) for k in SIGNATURE_KEYS) + (level,)
    return ChirpResponse(
        path=Path(path),
        probe=cal.attrs['name'],
        system=fh.get_setting('system'),
        fs=fs,
        P=pd.Series(util.csd(mean, detrend=None), index=freq),
        noise=pd.Series(np.abs(util.csd(noise, detrend=None)), index=freq),
        cal=cal,
        signature=signature,
        coupler=_coupler(path),
    )


def find_tube_recordings(folder, probe=None):
    '''
    Find Thevenin tube recordings anywhere under `folder`: any recording
    (folder with ``io.json``) whose coupler is named ``TH-...`` or ``TH3-...``, from
    ``metadata.json`` or else the folder name. If `probe` is given, only
    folders whose name ends in ``_<probe>`` or whose metadata names that
    starship are returned. Sorted by path (i.e., by time for timestamped
    folders).
    '''
    result = []
    for io in sorted(Path(folder).rglob('io.json')):
        path = io.parent
        if design_frequency(_coupler(path)) is None:
            continue
        if probe is not None:
            meta = path / 'metadata.json'
            starship = json.loads(meta.read_text()).get('starship') if meta.exists() else None
            if starship != probe and not path.name.endswith(f'_{probe}'):
                continue
        result.append(path)
    return result


def load_tube_set(paths, level=None, window=None, probe=None):
    '''
    Load Thevenin tube recordings, keeping the first recording for each tube.

    Parameters
    ----------
    paths : list of path-like
        Tube recordings (see `find_tube_recordings`).
    level : float, optional
        Chirp level; see `load_chirp_response`.
    window : str, optional
        Only use recordings made with this chirp window (e.g., 'hann').
    probe : str, optional
        Raise an error if a recording was made with a different probe.

    Returns
    -------
    list of (design frequency, ChirpResponse), sorted by frequency.
    '''
    result = {}
    for path in paths:
        r = load_chirp_response(path, level)
        if window is not None and r.signature[3] != window:
            continue
        F = design_frequency(r.coupler)
        if F is None:
            raise ValueError(f'{path}: {r.coupler!r} is not a Thevenin coupler')
        if probe is not None and r.probe != probe:
            raise ValueError(f'{path} was recorded with {r.probe}, not {probe}')
        result.setdefault(F, r)
    return sorted(result.items())


def signature_matches(signature, expected=SIGNATURE):
    '''
    True if a recording's stimulus `signature` (see
    `ChirpResponse.signature`) is `expected`. Numbers are compared to
    within rounding, so values read back from a file still match.
    '''
    if len(signature) != len(expected):
        return False
    for value, target in zip(signature, expected):
        if isinstance(target, str) or isinstance(value, str):
            if str(value).lower() != str(target).lower():
                return False
        elif not np.isclose(float(value), float(target)):
            return False
    return True


def repeat_difference(a, b, band=CHECK_BAND):
    '''
    How much two recordings of the same tube differ.

    Parameters
    ----------
    a, b : ChirpResponse
        Recordings of the same tube, e.g. with the probe reinserted between
        them.
    band : (float, float)
        Frequencies (Hz) compared.

    Returns
    -------
    float
        RMS of the complex difference relative to the RMS of the mean, in
        dB. Lower is better; see `REPEAT_TOLERANCE_DB`.
    '''
    f = a.P.index.values
    m = (f >= band[0]) & (f <= band[1])
    pa = a.P.values[m]
    pb = _at(b.P, f[m])
    diff = np.mean(np.abs(pa - pb) ** 2)
    level = np.mean(np.abs((pa + pb) / 2) ** 2)
    return float(util.db(np.sqrt(diff / level)))


def best_pair(responses, band=CHECK_BAND):
    '''
    The two recordings of a tube that agree best.

    Parameters
    ----------
    responses : list of ChirpResponse
        At least two recordings of the same tube.
    band : (float, float)
        Frequencies (Hz) compared; see `repeat_difference`.

    Returns
    -------
    (int, int, float)
        Indices of the two recordings in `responses` and their difference
        (dB).
    '''
    if len(responses) < 2:
        raise ValueError('Need at least two recordings to compare')
    pairs = []
    for i in range(len(responses)):
        for j in range(i + 1, len(responses)):
            pairs.append((repeat_difference(responses[i], responses[j], band), i, j))
    difference, i, j = min(pairs)
    return i, j, difference


def average_responses(responses):
    '''
    Average repeated recordings of one tube into a single response.

    The complex responses are averaged. Their noise adds as independent
    noise does, so the noise of the average of N recordings is the RMS of
    their noise divided by sqrt(N).

    Parameters
    ----------
    responses : list of ChirpResponse
        Recordings of the same tube, with the same probe, system and
        stimulus.

    Returns
    -------
    ChirpResponse
        The average. Its `runs` lists every recording averaged, and its
        `path` is the folder holding them.
    '''
    if not responses:
        raise ValueError('No recordings to average')
    for attr in ('signature', 'system', 'probe', 'fs', 'coupler'):
        values = {getattr(r, attr) for r in responses}
        if len(values) != 1:
            raise ValueError(f'Recordings have different {attr}: {values}')
    r0 = responses[0]
    freq = r0.P.index
    P = np.mean([_at(r.P, freq) for r in responses], axis=0)
    noise = np.sqrt(np.mean([_at(r.noise, freq) ** 2 for r in responses], axis=0) / len(responses))
    runs = [p for r in responses for p in r.runs]
    parents = {Path(p).parent for p in runs}
    path = parents.pop() if len(parents) == 1 else Path(r0.path)
    return ChirpResponse(
        path=path, probe=r0.probe, system=r0.system, fs=r0.fs,
        P=pd.Series(P, index=freq), noise=pd.Series(noise, index=freq),
        cal=r0.cal, signature=r0.signature, coupler=r0.coupler, runs=runs,
    )


################################################################################
# Fitting
################################################################################
def _at(series, freq):
    '''
    Values of `series` at `freq`, matching to within 0.1% of a bin so that a
    source reloaded from CSV (rounded frequencies) still lines up. Raises an
    error if the frequency grids differ (e.g., different FFT length).
    '''
    df = series.index[1] - series.index[0]
    values = series.reindex(freq, method='nearest', tolerance=df * 1e-3)
    if values.isna().any():
        raise ValueError('Frequency grids do not match; the recordings must use '
                         'the same sampling rate and stimulus period')
    return values.values


def solve_thevenin(P, Z):
    '''
    Least-squares solution of Ps Z_k - Zs P_k = P_k Z_k at each frequency.

    Parameters
    ----------
    P, Z : arrays of shape (n_loads, n_freq)

    Returns
    -------
    Ps, Zs, error : arrays of shape (n_freq,). The error is
        sum_k |residual_k|^2 / sum_k |P_k Z_k|^2. Values around 1e-3 or less
        indicate a good calibration; values approaching 1e-1 mean the loads
        are not consistent with any single Thevenin source.
    '''
    scale = np.sqrt(np.mean(np.abs(P) ** 2))   # conditioning only
    Pn = P / scale
    A = np.stack([Z, -Pn], axis=-1).transpose(1, 0, 2)    # (freq, load, 2)
    b = (Pn * Z).T[..., np.newaxis]                       # (freq, load, 1)
    AH = A.conj().transpose(0, 2, 1)
    x = np.linalg.solve(AH @ A, AH @ b)
    resid = (A @ x - b)[..., 0]
    err = np.sum(np.abs(resid) ** 2, axis=1) / np.sum(np.abs(b[..., 0]) ** 2, axis=1)
    return x[:, 0, 0] * scale, x[:, 1, 0], err


def residual_noise_floor(P, Z, Zs, noise):
    '''
    Residual expected from measurement noise alone, normalized like the error
    returned by `solve_thevenin`.

    A pressure error dP_k in load k changes that load's residual by
    -(Zs + Z_k) dP_k. Fitting two complex unknowns to N loads absorbs 2/N of
    the noise energy, leaving (N - 2) / N. `noise` is a single +/- average per
    tube, so this estimate is itself noisy.
    '''
    n = len(P)
    num = np.sum(np.abs(Zs + Z) ** 2 * noise ** 2, axis=0)
    den = np.sum(np.abs(P * Z) ** 2, axis=0)
    return (n - 2) / n * num / den


def initial_lengths(freq, P, design_freqs, air=Air()):
    'Length from the quarter-wave pressure minimum near the design frequency / 2.'
    lengths = []
    for F, p in zip(design_freqs, P):
        m = (freq > F / 2 * 0.8) & (freq < F / 2 / 0.8)
        if not m.any():
            lengths.append(air.c / (2 * F))
        else:
            lengths.append(air.c / (4 * freq[m][np.argmin(np.abs(p[m]))]))
    return np.array(lengths)


def drive_spectrum(signature, fs, n_fft, freq=None):
    '''
    Complex drive voltage (Vrms per bin) of the calibration chirp, computed
    the same way as the recordings: one chirp padded to `n_fft` samples.
    Assumes the output calibration is flat dB re 1 Vrms, so the chirp level
    is the drive level.
    '''
    f_start, f_end, duration, window, iti, level = signature
    w = stim.chirp(fs, f_start, f_end, duration, util.dbi(level), window=window)
    w = np.pad(w, (0, n_fft - len(w)))
    V = pd.Series(util.csd(w, detrend=None), index=util.psd_freq(w, fs))
    return V if freq is None else _at(V, freq)


@dataclass
class TheveninSource:
    probe: str
    system: str
    freq: np.ndarray
    Ps: np.ndarray            # complex, mic Vrms for the calibration chirp
    Zs: np.ndarray            # complex, normalized by rho c / S of the tube
    error: np.ndarray         # normalized least-squares residual
    noise_floor: np.ndarray   # residual expected from measurement noise alone
    snr_min: np.ndarray       # dB, worst tube SNR at each frequency
    Ps_pa: np.ndarray         # complex, Pa rms for the calibration chirp (mic magnitude cal only)
    Ps_per_volt: np.ndarray   # complex, Pa rms per V rms of drive
    lengths: pd.Series        # fitted tube lengths (m), by design frequency
    signature: tuple
    tube_radius: float = DEFAULT_TUBE_RADIUS
    air: Air = field(default_factory=Air)
    min_snr_db: float = DEFAULT_MIN_SNR_DB
    tube_paths: list = field(default_factory=list)
    tubes: list = field(default=None, repr=False)   # only when fitted, not when loaded

    @property
    def reliable(self):
        return self.snr_min >= self.min_snr_db

    @property
    def zc(self):
        'Characteristic impedance of the calibration tube, Pa s / m^3'
        return self.air.zc(self.tube_radius)

    @property
    def Zs_acoustic(self):
        'Source impedance, Pa s / m^3'
        return self.Zs * self.zc

    def interp(self, freq, x):
        return np.interp(freq, self.freq, x.real) + 1j * np.interp(freq, self.freq, x.imag)

    def leave_one_out(self):
        '''
        Predict each tube's impedance from a source fitted to the other tubes.
        Returns (predicted, model) arrays of shape (n_tubes, n_freq), both
        normalized by rho c / S. Requires the tube recordings.
        '''
        if self.tubes is None:
            raise ValueError('Tube recordings are not available for a loaded source')
        P = np.array([_at(r.P, self.freq) for _, r in self.tubes])
        Z = np.array([tube_impedance(self.freq, l, self.tube_radius, self.air)
                      for l in self.lengths])
        predicted = []
        for k in range(len(P)):
            keep = np.arange(len(P)) != k
            ps, zs, _ = solve_thevenin(P[keep], Z[keep])
            predicted.append(zs * P[k] / (ps - P[k]))
        return np.array(predicted), Z

    def ear_impedance(self, response):
        '''
        Ear (load) impedance from an in-ear chirp recorded with the same probe
        and stimulus: Z_ear = Zs q / (1 - q), where q = P / Ps.
        '''
        if response.probe != self.probe:
            raise ValueError(f'In-ear recording used {response.probe}, not {self.probe}')
        if tuple(response.signature) != tuple(self.signature):
            raise ValueError(f'In-ear stimulus {response.signature} does not match '
                             f'tube stimulus {self.signature}')
        if response.system != self.system:
            warnings.warn(f'{response.probe} was on {response.system} in the ear but on '
                          f'{self.system} in the tubes. The source includes the output '
                          'and input chain, so it may not transfer.')
        P = _at(response.P, self.freq)
        snr = _at(response.snr_db, self.freq)
        q = P / self.Ps
        if response.cal is not None:
            P_pa = util.dbtopa(response.cal.get_db(self.freq, np.abs(P))) * np.exp(1j * np.angle(P))
        else:
            P_pa = np.full_like(P, np.nan)
        return EarImpedance(
            probe=self.probe, system=response.system, freq=self.freq, P_pa=P_pa,
            q=q, Z=self.Zs * q / (1 - q), zc=self.zc, snr_db=snr,
            reliable=self.reliable & (snr >= self.min_snr_db),
        )

    def accuracy(self, band):
        'Summary of the fit over `band` (Hz).'
        m = (self.freq >= band[0]) & (self.freq <= band[1])
        return {
            'band_Hz': [float(b) for b in band],
            'median_fit_residual': float(np.median(self.error[m])),
            '90th_percentile_fit_residual': float(np.percentile(self.error[m], 90)),
            'median_residual_over_noise_floor': float(np.median(self.error[m] / self.noise_floor[m])),
            'fraction_reliable': float(self.reliable[m].mean()),
        }

    def to_frame(self):
        'One row per frequency, physical units.'
        Zs = self.Zs_acoustic
        return pd.DataFrame({
            'Ps_magnitude_Pa_per_V': np.abs(self.Ps_per_volt),
            'Ps_phase_rad': np.angle(self.Ps_per_volt),
            'Ps_chirp_dB_SPL': util.db(np.abs(self.Ps_pa), 20e-6),
            'Zs_real_Pa_s_per_m3': Zs.real,
            'Zs_imag_Pa_s_per_m3': Zs.imag,
            'Zs_magnitude_Pa_s_per_m3': np.abs(Zs),
            'Zs_phase_rad': np.angle(Zs),
            'reliable': self.reliable,
            'fit_residual': self.error,
            'fit_residual_noise_floor': self.noise_floor,
            'min_tube_snr_dB': self.snr_min,
            # Raw fit, needed to apply the source to in-ear recordings
            'Ps_real_mic_V': self.Ps.real,
            'Ps_imag_mic_V': self.Ps.imag,
            'Ps_real_Pa': self.Ps_pa.real,
            'Ps_imag_Pa': self.Ps_pa.imag,
        }, index=pd.Index(self.freq, name='frequency_Hz'))

    def metadata(self, band=(4e3, 16e3)):
        f_start, f_end, duration, window, iti, level = self.signature
        return {
            'probe': self.probe,
            'hardware_chain': self.system,
            'tube_recordings': [str(p) for p in self.tube_paths],
            'model': 'P = Ps * Z / (Zs + Z), least squares at each frequency over '
                     f'{len(self.lengths)} rigid-terminated tubes with viscothermal '
                     'losses; tube lengths fitted',
            'time_convention': 'exp(+j w t) (numpy rfft); positive imaginary Zs is mass-like',
            'units': {
                'Ps_magnitude_Pa_per_V': 'Pa rms per V rms of speaker drive '
                                         '(open-circuit source pressure)',
                'Ps_chirp_dB_SPL': 'Ps for the calibration chirp, dB SPL per frequency '
                                   f'bin ({self.freq[1] - self.freq[0]:.4g} Hz bins)',
                'Zs': 'SI acoustic ohms, Pa s / m^3 (1 CGS acoustic ohm = 1e5 Pa s / m^3)',
            },
            'stimulus': {
                'type': f'{window}-windowed chirp',
                'start_frequency_Hz': f_start, 'end_frequency_Hz': f_end,
                'duration_s': duration, 'iti_s': iti, 'level_dB_re_1Vrms': level,
            },
            'signature': list(self.signature),
            'acoustics': {
                'temperature_C': self.air.temperature_c, 'rho_kg_per_m3': self.air.rho,
                'c_m_per_s': self.air.c, 'tube_inner_radius_m': self.tube_radius,
                'tube_Zc_Pa_s_per_m3': self.zc,
            },
            'fitted_tube_lengths_m': {f'{F:g}': float(L) for F, L in self.lengths.items()},
            'min_snr_dB': self.min_snr_db,
            'accuracy': self.accuracy(band),
            'notes': [
                'Use values only where reliable is true.',
                'Zs does not depend on the microphone or drive calibration (they cancel).',
                'Ps magnitude uses the microphone sensitivity (magnitude only). Ps phase '
                'includes the microphone phase response and the DAC-to-ADC latency, '
                'and is not an absolute phase.',
                'Ps_magnitude_Pa_per_V assumes a flat dB re 1 Vrms output calibration.',
                f'The source describes the probe on {self.system}; it includes the '
                'output amplifier and input chain of that system.',
            ],
        }

    def save(self, folder, band=(4e3, 16e3)):
        '''
        Write ``thevenin.csv`` (one row per frequency) and ``thevenin.json``
        (how the source was measured, units, and accuracy over `band`) to
        `folder`. Reload with `TheveninSource.load`.
        '''
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        self.to_frame().to_csv(folder / 'thevenin.csv', float_format='%.9g')
        (folder / 'thevenin.json').write_text(json.dumps(self.metadata(band), indent=2))

    @classmethod
    def load(cls, folder):
        folder = Path(folder)
        df = pd.read_csv(folder / 'thevenin.csv', index_col=0)
        meta = json.loads((folder / 'thevenin.json').read_text())
        Ps_pa = df['Ps_real_Pa'].values + 1j * df['Ps_imag_Pa'].values
        acoustics = meta['acoustics']
        src = cls(
            probe=meta['probe'], system=meta['hardware_chain'], freq=df.index.values,
            Ps=df['Ps_real_mic_V'].values + 1j * df['Ps_imag_mic_V'].values,
            Zs=np.nan, error=df['fit_residual'].values,
            noise_floor=df['fit_residual_noise_floor'].values,
            snr_min=df['min_tube_snr_dB'].values, Ps_pa=Ps_pa,
            Ps_per_volt=df['Ps_magnitude_Pa_per_V'].values * np.exp(1j * df['Ps_phase_rad'].values),
            lengths=pd.Series({float(F): L for F, L in meta['fitted_tube_lengths_m'].items()},
                              name='length').rename_axis('design_frequency'),
            signature=tuple(meta['signature']),
            tube_radius=acoustics['tube_inner_radius_m'],
            air=Air(temperature_c=acoustics['temperature_C']),
            min_snr_db=meta['min_snr_dB'],
            tube_paths=[Path(p) for p in meta['tube_recordings']],
        )
        src.Zs = (df['Zs_real_Pa_s_per_m3'].values + 1j * df['Zs_imag_Pa_s_per_m3'].values) / src.zc
        return src


def fit_thevenin(tubes, band=DEFAULT_FIT_BAND, tube_radius=DEFAULT_TUBE_RADIUS,
                 air=Air(), min_snr_db=DEFAULT_MIN_SNR_DB):
    '''
    Fit the Thevenin source from tube recordings.

    Parameters
    ----------
    tubes : list of (design frequency, ChirpResponse)
        From `load_tube_set`. At least 3 tubes are needed (2 for the source
        and at least 1 to fit the lengths); 5 or more are recommended.
    band : (float, float)
        Frequency range (Hz) used for the fit. Including resonances outside
        the band of interest helps constrain the tube lengths.
    tube_radius : float
        Inner radius of the tubes (m).
    '''
    if len(tubes) < 3:
        raise ValueError(f'Need at least 3 tubes, got {len(tubes)}')
    design_freqs = np.array([F for F, _ in tubes])
    responses = [r for _, r in tubes]
    for attr in ('signature', 'system', 'probe', 'fs'):
        values = {getattr(r, attr) for r in responses}
        if len(values) != 1:
            raise ValueError(f'Tube recordings have different {attr}: {values}')
    r0 = responses[0]

    freq_all = r0.P.index.values
    m = (freq_all >= band[0]) & (freq_all <= band[1])
    freq = freq_all[m]
    P = np.array([r.P.values[m] for r in responses])
    noise = np.array([r.noise.values[m] for r in responses])
    snr = np.array([r.snr_db.values[m] for r in responses])

    def tubes_Z(lengths):
        return np.array([tube_impedance(freq, l, tube_radius, air) for l in lengths])

    def cost(lengths):
        return np.mean(solve_thevenin(P, tubes_Z(lengths))[2])

    L0 = initial_lengths(freq, P, design_freqs, air)
    fit = optimize.minimize(cost, L0, method='Nelder-Mead',
                            options=dict(xatol=1e-7, fatol=1e-12, maxiter=10000))
    Z = tubes_Z(fit.x)
    Ps, Zs, err = solve_thevenin(P, Z)

    if r0.cal is not None:
        Ps_pa = util.dbtopa(r0.cal.get_db(freq, np.abs(Ps))) * np.exp(1j * np.angle(Ps))
    else:
        Ps_pa = np.full_like(Ps, np.nan)
    V = drive_spectrum(r0.signature, r0.fs, r0.n_fft, freq)

    return TheveninSource(
        probe=r0.probe, system=r0.system, freq=freq, Ps=Ps, Zs=Zs, error=err,
        noise_floor=residual_noise_floor(P, Z, Zs, noise), snr_min=snr.min(axis=0),
        Ps_pa=Ps_pa, Ps_per_volt=Ps_pa / V,
        lengths=pd.Series(fit.x, index=pd.Index(design_freqs, name='design_frequency'),
                          name='length'),
        signature=r0.signature, tube_radius=tube_radius, air=air,
        min_snr_db=min_snr_db, tube_paths=[p for r in responses for p in r.runs],
        tubes=tubes,
    )


def tube_checks(src, nominal_lengths=None, band=CHECK_BAND):
    '''
    Check each tube of a fitted source.

    Parameters
    ----------
    src : TheveninSource
        Source returned by `fit_thevenin` (the tube recordings are needed).
    nominal_lengths : dict, optional
        Nominal length (m) by design frequency (Hz). Defaults to
        c / (2 * design frequency).
    band : (float, float)
        Frequencies (Hz) for the leave-one-out error.

    Returns
    -------
    pandas.DataFrame
        One row per tube, indexed by design frequency, with the coupler,
        nominal and fitted length (m), their ratio, the leave-one-out error
        (median relative error of the tube's impedance predicted from the
        other tubes) and ``problem``, a description of what looks wrong
        (empty if nothing does).
    '''
    predicted, model = src.leave_one_out()
    m = (src.freq >= band[0]) & (src.freq <= band[1])
    loo = np.median(np.abs(predicted[:, m] - model[:, m]) / np.abs(model[:, m]), axis=1)
    rows = []
    for (F, r), fitted, error in zip(src.tubes, src.lengths.values, loo):
        if nominal_lengths is not None and F in nominal_lengths:
            nominal = nominal_lengths[F]
        else:
            nominal = src.air.c / (2 * F)
        ratio = fitted / nominal
        problems = []
        if abs(ratio - 1) > LENGTH_TOLERANCE:
            problems.append(f'Fitted length is {ratio:.0%} of nominal. Is this the '
                            'right tube?')
        if error > LEAVE_ONE_OUT_TOLERANCE:
            problems.append(f'Does not agree with the other tubes ({error:.0%} '
                            'error). Record it again.')
        rows.append({
            'design_frequency': F, 'coupler': r.coupler,
            'nominal_length': nominal, 'fitted_length': fitted,
            'length_ratio': ratio, 'leave_one_out_error': error,
            'problem': ' '.join(problems),
        })
    return pd.DataFrame(rows).set_index('design_frequency')


################################################################################
# Ear
################################################################################
@dataclass
class EarImpedance:
    probe: str
    system: str
    freq: np.ndarray
    P_pa: np.ndarray       # complex, Pa rms
    q: np.ndarray          # P / Ps, dimensionless
    Z: np.ndarray          # normalized by rho c / S of the calibration tube
    zc: float              # rho c / S of the calibration tube, Pa s / m^3
    snr_db: np.ndarray
    reliable: np.ndarray

    @property
    def Z_acoustic(self):
        'Pa s / m^3'
        return self.Z * self.zc

    @property
    def power(self):
        'Absorbed power, W'
        return np.abs(self.P_pa) ** 2 * np.real(1 / self.Z_acoustic)

    def reflectance(self, canal_radius, air=Air()):
        Zc = air.zc(canal_radius)
        return (self.Z_acoustic - Zc) / (self.Z_acoustic + Zc)

    def absorbance(self, canal_radius, air=Air()):
        return 1 - np.abs(self.reflectance(canal_radius, air)) ** 2

    def fraction_negative_resistance(self, band=None):
        '''
        Fraction of reliable frequencies (in `band`, Hz) with Re(Z) < 0. A
        passive ear has Re(Z) >= 0, so a large fraction means the source does
        not describe this recording.
        '''
        m = self.reliable.copy()
        if band is not None:
            m &= (self.freq >= band[0]) & (self.freq <= band[1])
        return float(np.mean(np.real(self.Z[m]) < 0)) if m.any() else np.nan


################################################################################
# Plotting
################################################################################
def plot_source(src, band=None):
    'Diagnostic plots: tube responses and Ps, Zs, fit error, leave-one-out.'
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(2, 2, figsize=(11, 7.5), constrained_layout=True)
    fig.suptitle(f'{src.probe} on {src.system}: Thevenin source '
                 f'(gray = tube SNR < {src.min_snr_db} dB)')

    ax = axes[0, 0]
    if src.tubes is not None:
        for F, r in src.tubes:
            ax.plot(r.P.index, util.db(np.abs(r.P)), lw=0.7, label=f'{F / 1e3:g}k')
            ax.plot(r.noise.index, util.db(r.noise), color='0.6', lw=0.3)
    ax.plot(src.freq, util.db(np.abs(src.Ps)), 'k', lw=1.5, label='Ps')
    ax.set_ylabel('dB re 1 Vrms (mic)')
    ax.set_title('Tube responses, noise floor, and Ps')
    ax.legend(fontsize=7, ncol=2)

    ax = axes[0, 1]
    ax.plot(src.freq, util.db(np.abs(src.Zs)), 'k')
    ax.set_ylabel('|Zs| (dB re rho c / S)')
    ax2 = ax.twinx()
    ax2.plot(src.freq, np.angle(src.Zs) / np.pi, 'C1', lw=0.8)
    ax2.set_ylabel('angle(Zs) / pi', color='C1')
    ax2.set_ylim(-1, 1)
    ax.set_title('Source impedance')

    ax = axes[1, 0]
    ax.semilogy(src.freq, src.noise_floor, color='0.6', lw=0.5, label='Noise floor')
    ax.semilogy(src.freq, src.error, 'k', lw=0.8, label='Residual')
    ax.set_ylabel('Normalized residual')
    ax.set_title('Fit error vs. noise floor')
    ax.legend(fontsize=7, loc='upper left')

    ax = axes[1, 1]
    if src.tubes is not None:
        predicted, model = src.leave_one_out()
        for k, F in enumerate(src.lengths.index):
            line, = ax.plot(src.freq, util.db(np.abs(predicted[k])), lw=0.8, label=f'{F / 1e3:g}k')
            ax.plot(src.freq, util.db(np.abs(model[k])), ':', color=line.get_color())
    ax.set_ylim(-40, 40)
    ax.set_ylabel('|Z| (dB re rho c / S)')
    ax.set_title('Leave-one-out: predicted (solid) vs model (dotted)')

    mask = ~src.reliable
    edges = np.diff(np.r_[0, mask.astype(int), 0])
    spans = list(zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)))
    ticks = [1e3, 2e3, 4e3, 8e3, 16e3, 32e3]
    for ax in axes.ravel():
        ax.set_xscale('log')
        ax.set_xticks(ticks)
        ax.set_xticklabels([f'{t / 1e3:g}' for t in ticks])
        ax.set_xticks([], minor=True)
        ax.set_xlim(src.freq[0], src.freq[-1])
        ax.set_xlabel('Frequency (kHz)')
        ax.grid(True, alpha=0.3)
        for i, j in spans:
            ax.axvspan(src.freq[i], src.freq[j - 1], color='0.85', lw=0, zorder=-1)
        for f in (band or ()):
            ax.axvline(f, color='C0', ls='--', lw=0.8)
    return fig


################################################################################
# Command line
################################################################################
def main():
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument('folder', type=Path, help='Folder searched for TH- tube recordings')
    parser.add_argument('--probe', required=True, help='Probe (starship) name, e.g. MMM1')
    parser.add_argument('--output', type=Path, required=True, help='Folder to save the source in')
    parser.add_argument('--level', type=float, help='Chirp level (default: highest)')
    parser.add_argument('--window', help='Only use recordings with this chirp window')
    parser.add_argument('--tube-radius', type=float, default=DEFAULT_TUBE_RADIUS,
                        help='Inner radius of the tubes, m (default: %(default)s)')
    parser.add_argument('--temperature', type=float, default=Air.temperature_c,
                        help='Air temperature, C (default: %(default)s)')
    parser.add_argument('--plot', action='store_true', help='Also save diagnostic plots')
    args = parser.parse_args()

    paths = find_tube_recordings(args.folder, args.probe)
    tubes = load_tube_set(paths, level=args.level, window=args.window, probe=args.probe)
    print(f'Fitting {args.probe} from {len(tubes)} tubes: '
          + ', '.join(f'{F / 1e3:g} kHz' for F, _ in tubes))
    src = fit_thevenin(tubes, tube_radius=args.tube_radius,
                       air=Air(temperature_c=args.temperature))
    src.save(args.output)
    print(json.dumps(src.accuracy((4e3, 16e3)), indent=2))
    if args.plot:
        plot_source(src).savefig(args.output / 'thevenin.png', dpi=150)
    print(f'Saved to {args.output}')


if __name__ == '__main__':
    main()
