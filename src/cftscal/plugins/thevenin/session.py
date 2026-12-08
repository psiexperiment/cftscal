'''
One Thevenin calibration of a starship: recording each tube of a set twice,
fitting the source, and saving it.

This is the part of the Thevenin Calibration workspace that does the work.
The wizard (``wizard.enaml``) only shows it, so it can be tested without a
display or hardware: the psi run and the loading of its recording are
functions the session is given (`TheveninSession.runner` and
`TheveninSession.loader`).

Files are saved under ``thevenin/<starship>/<YYYYMMDD-HHMMSS>/``:

``tubes/<coupler>/<YYYYMMDD-HHMMSS>/``
    One psi run per recording.
``tube_stimulus.preferences``
    The stimulus settings every run is started with (see
    `tube_preferences`).
``thevenin.csv``, ``thevenin.json``, ``metadata.json``
    The fitted source, written when it is accepted. Only then is the
    session listed as a calibration (see `cftscal.objects.CFTSTheveninLoader`).
    A session closed earlier keeps its recordings.
'''
import datetime as dt
import json
import logging
from pathlib import Path

from atom.api import (
    Atom, Bool, Callable, Dict, Float, Int, List, Str, Typed, Value
)
import numpy as np
import yaml

from cftscal import thevenin as th

log = logging.getLogger(__name__)


#: The paradigm each tube is recorded with: the in-ear calibration, the
#: same as Starship Check (and, from the same parts, cfts's in-ear
#: calibration), so the tubes and the ears are recorded the same way. Its
#: tone validation runs only from its toolbar, so it is not used.
PARADIGM = 'cftscal.paradigms.iec'

#: Name of the preferences file in the session folder.
PREFERENCES_FILENAME = 'tube_stimulus.preferences'

#: Recordings of each tube that must agree.
REPEATS = 2

#: Minimum number of tubes to fit a source (`cftscal.thevenin.fit_thevenin`).
MIN_TUBES = 3


def tube_preferences(output='primary'):
    '''
    psi preferences that set the in-ear calibration paradigm's stimulus to
    `cftscal.thevenin.STIMULUS`.

    Parameters
    ----------
    output : {'primary', 'secondary'}
        Starship output to play the chirp through.

    Returns
    -------
    dict
        Preferences, in the format of psi's preferences files.
    '''
    s = th.STIMULUS

    def value(x):
        return {'expression': repr(x), 'rove': False}

    window = {'hann': 'Hann', 'boxcar': 'Boxcar'}[s['hw_ao_chirp_window']]
    return {
        'context': {
            'meta': {'epoch_group': ['hw_ao_chirp_level']},
            'parameters': {
                'hw_ao': {
                    'hw_ao_chirp_start_frequency': value(s['hw_ao_chirp_start_frequency']),
                    'hw_ao_chirp_end_frequency': value(s['hw_ao_chirp_end_frequency']),
                    'hw_ao_chirp_duration': value(s['hw_ao_chirp_duration']),
                    'hw_ao_chirp_window': {'selected': window, 'rove': False},
                    'hw_ao_chirp_equalize': {
                        'selected': 'yes' if s['hw_ao_chirp_equalize'] else 'no',
                        'rove': False,
                    },
                    'hw_ao_chirp_max_correction': value(s['hw_ao_chirp_max_correction']),
                    'hw_ao_chirp_audiogram_weighting': {'selected': 'none', 'rove': False},
                    'hw_ao_chirp_level': {'expression': repr(th.LEVEL), 'rove': True},
                },
                'hardware_settings': {
                    'hw_ao_iti_duration': value(s['hw_ao_iti_duration']),
                    'hw_ao_averages': value(s['hw_ao_averages']),
                    'smoothing_window': value(10),
                },
                'system_starship_settings': {
                    'system_output': {'selected': output, 'rove': False},
                },
            },
            'selectors': {
                'default': {
                    'context_item_order': ['hw_ao_chirp_level'],
                    'order': 'ascending',
                    'settings': [{'hw_ao_chirp_level': level} for level in th.LEVELS],
                },
            },
        },
    }


def difference_text(difference):
    '''
    A difference between recordings (dB, see
    `cftscal.thevenin.repeat_difference`), for the user.
    '''
    if not np.isfinite(difference):
        # Only a digital loopback records exactly the same thing twice.
        return 'identical'
    return f'{difference:.0f} dB'


class TubeRecording(Atom):
    '''
    The recordings of one tube.

    A tube is done once two of its recordings agree (see
    `cftscal.thevenin.REPEAT_TOLERANCE_DB`). Those two are averaged for the
    fit. Recordings that could not be used are listed in `rejected`.
    '''

    #: Coupler name, e.g. ``TH-8``.
    coupler = Str()

    #: Design frequency (Hz).
    design_frequency = Float()

    #: Nominal length (m).
    nominal_length = Float()

    #: The usable recordings (`cftscal.thevenin.ChirpResponse`), in order.
    responses = List()

    #: Recordings that could not be used, as (path, reason).
    rejected = List()

    #: Left out of the fit by the user.
    skipped = Bool(False)

    #: Indices in `responses` of the two that agree best, or None.
    pair = Value()

    #: Difference between those two (dB, see
    #: `cftscal.thevenin.repeat_difference`); NaN with fewer than two.
    difference = Float(np.nan)

    #: True once two recordings agree.
    complete = Bool(False)

    #: What to do next, for the user.
    status = Str()

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._update()

    @property
    def length_mm(self):
        return self.nominal_length * 1e3

    def add(self, response):
        '''
        Add a usable recording and update `pair`, `difference`, `complete`
        and `status`.
        '''
        self.responses = self.responses + [response]
        self._update()

    def reject(self, path, reason):
        '''
        Note a recording that cannot be used, and why.
        '''
        self.rejected = self.rejected + [(path, reason)]
        self._update()

    def noisy_runs(self):
        '''
        list of int
            Recordings (numbered from 1) with too little signal over
            `cftscal.thevenin.CHECK_BAND`.
        '''
        return [i + 1 for i, r in enumerate(self.responses)
                if r.snr_fraction() < th.MIN_SNR_FRACTION]

    def response(self):
        '''
        cftscal.thevenin.ChirpResponse
            Average of the two recordings that agree best.
        '''
        if not self.complete:
            raise ValueError(f'{self.coupler} does not have two recordings that agree')
        i, j = self.pair
        return th.average_responses([self.responses[i], self.responses[j]])

    def _update(self):
        n = len(self.responses)
        if n >= 2:
            i, j, difference = th.best_pair(self.responses)
            self.pair = (i, j)
            self.difference = difference
            self.complete = difference <= th.REPEAT_TOLERANCE_DB
        else:
            self.pair = None
            self.difference = np.nan
            self.complete = False

        if self.complete:
            i, j = self.pair
            status = (f'Done: recordings {i + 1} and {j + 1} agree '
                      f'({difference_text(self.difference)}).')
            noisy = [k for k in self.noisy_runs() if k - 1 in self.pair]
            if noisy:
                status += (' Recording ' + ', '.join(map(str, noisy))
                           + ' has little signal: check the seal and the '
                           'speaker.')
        elif n == 0:
            status = 'Not recorded yet.'
        elif n == 1:
            status = 'Recorded once. Remove the probe, insert it again, and record again.'
        else:
            status = (f'The recordings do not agree (best two differ by '
                      f'{difference_text(self.difference)}; they must be within '
                      f'{th.REPEAT_TOLERANCE_DB} dB). Reseat the probe and '
                      'record again.')
        self.status = status


class TheveninSession(Atom):
    '''
    One Thevenin calibration of a starship, kept in memory while the wizard
    is open. Nothing is resumed: a new session starts from the first tube.
    '''

    #: Session folder.
    path = Typed(Path)

    #: Starship name, connection and settings, fixed for the session.
    starship = Str()
    connection_name = Str()
    connection_label = Str()
    gain = Float()
    output = Str('primary')

    #: The tubes used.
    tube_set = Typed(th.TubeSet)

    #: Air temperature (C), for the speed of sound in the tubes.
    temperature = Float(22.0)

    #: Environment variables for psi (the starship and its calibration).
    env = Dict()

    #: Runs psi: called as ``runner(path, paradigm, env, metadata,
    #: extra_args)`` and returns the folder recorded into, or None.
    #: Normally `cftscal.plugins.settings.CalibrationSettings._run_cal`.
    runner = Callable()

    #: Loads a recording: ``loader(path, level)``.
    loader = Callable(th.load_chirp_response)

    #: One per tube, longest (lowest frequency) first.
    tubes = List(TubeRecording)

    #: Wizard page: 0 is the introduction, 1 to len(tubes) the tubes, and
    #: len(tubes) + 1 the fit.
    page = Int(0)

    #: Result of `fit`: the source (`cftscal.thevenin.TheveninSource`) and
    #: the check of each tube (`cftscal.thevenin.tube_checks`), or None.
    source = Value()
    checks = Value()

    #: Why the last fit failed, if it did.
    fit_error = Str()

    #: True once the source has been saved.
    accepted = Bool(False)

    #: Result of the last recording, for the user.
    message = Str()

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        if not self.tubes:
            self.tubes = [
                TubeRecording(coupler=c, design_frequency=F, nominal_length=L)
                for c, F, L in self.tube_set.tubes
            ]

    def _observe_page(self, event):
        # The message is about the tube just recorded.
        self.message = ''

    @property
    def fit_page(self):
        return len(self.tubes) + 1

    @property
    def preferences_path(self):
        return self.path / PREFERENCES_FILENAME

    def tubes_to_fit(self):
        '''
        list of TubeRecording
            Tubes that are done and not skipped.
        '''
        return [t for t in self.tubes if t.complete and not t.skipped]

    def can_fit(self):
        return len(self.tubes_to_fit()) >= MIN_TUBES

    def metadata(self, tube):
        '''
        Metadata saved with a recording of `tube`.
        '''
        return {
            'coupler': tube.coupler,
            'starship': self.starship,
            'starship_channel': self.connection_label,
            'gain': self.gain,
            'output': self.output,
            'tube_set': self.tube_set.name,
            'design_frequency': tube.design_frequency,
            'nominal_length': tube.nominal_length,
            'temperature': self.temperature,
            'thevenin_session': self.path.name,
        }

    def write_preferences(self):
        '''
        Save the stimulus settings to the session folder (see
        `tube_preferences`), creating the folder.
        '''
        self.path.mkdir(parents=True, exist_ok=True)
        text = yaml.safe_dump(tube_preferences(self.output), sort_keys=False)
        self.preferences_path.write_text(text)

    def record(self, tube):
        '''
        Record `tube` once: run psi, then load and check the recording.

        The result is described in `message`. A recording with the wrong
        stimulus, or that cannot be read, is rejected.

        Returns
        -------
        cftscal.thevenin.ChirpResponse or None
            The recording, or None if nothing usable was recorded.
        '''
        self.write_preferences()
        parent = self.path / 'tubes' / tube.coupler
        parent.mkdir(parents=True, exist_ok=True)
        run_path = self.runner(
            parent / '{date_time}', PARADIGM, self.env, self.metadata(tube),
            ['-p', str(self.preferences_path)],
        )
        # Anything recorded changes the fit.
        self.source = None
        self.checks = None
        if run_path is None:
            self.message = 'Nothing was recorded.'
            return None

        try:
            response = self.loader(run_path, th.LEVEL)
        except Exception as e:
            log.exception('Could not load %s', run_path)
            reason = f'Could not read the recording: {e}'
            tube.reject(run_path, reason)
            self.message = reason
            return None

        if not th.signature_matches(response.signature):
            reason = (
                'The stimulus was changed in psi, so this recording cannot '
                'be used. Record again without changing the settings '
                f'(expected {th.SIGNATURE}, got {tuple(response.signature)}).'
            )
            tube.reject(run_path, reason)
            self.message = reason
            return None

        tube.add(response)
        self.message = f'Recording {len(tube.responses)} of {tube.coupler} saved.'
        return response

    def fit(self):
        '''
        Fit the source to the tubes that are done (`tubes_to_fit`) and check
        each tube. Sets `source` and `checks`, or `fit_error` if the fit
        failed.
        '''
        self.source = None
        self.checks = None
        self.fit_error = ''
        tubes = self.tubes_to_fit()
        try:
            source = th.fit_thevenin(
                [(t.design_frequency, t.response()) for t in tubes],
                tube_radius=self.tube_set.radius,
                air=th.Air(temperature_c=self.temperature),
            )
            nominal = {t.design_frequency: t.nominal_length for t in tubes}
            checks = th.tube_checks(source, nominal)
        except Exception as e:
            log.exception('Could not fit the Thevenin source')
            self.fit_error = str(e)
            return
        # Checks first: the wizard shows the fit once `source` is set.
        self.checks = checks
        self.source = source

    def accept(self):
        '''
        Save the fitted source to the session folder, making the session a
        calibration.
        '''
        if self.source is None:
            raise ValueError('Fit the source before accepting it')
        self.source.save(self.path, band=th.CHECK_BAND)
        tubes = {}
        for t in self.tubes_to_fit():
            tubes[t.coupler] = [Path(p).relative_to(self.path).as_posix()
                                for p in t.response().runs]
        metadata = {
            'datetime': dt.datetime.now().isoformat(),
            'starship': self.starship,
            'starship_channel': self.connection_label,
            'gain': self.gain,
            'output': self.output,
            'tube_set': self.tube_set.name,
            'tube_radius': self.tube_set.radius,
            'temperature': self.temperature,
            'tubes': tubes,
            'skipped_tubes': [t.coupler for t in self.tubes if t.skipped],
            'accuracy': self.source.accuracy(th.CHECK_BAND),
        }
        (self.path / 'metadata.json').write_text(
            json.dumps(metadata, indent=2, sort_keys=True)
        )
        self.accepted = True
