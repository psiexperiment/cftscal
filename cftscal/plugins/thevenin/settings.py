import datetime as dt

from atom.api import set_default, Enum, Float, List, Str, Typed

from cftscal import thevenin as th
from cftscal.objects import starship_manager

from ..settings import CalibrationSettings, StarshipSettings
from .session import TheveninSession


class TheveninStarshipSettings(StarshipSettings):
    '''
    A starship connection, with the starship's output the source is measured
    for.
    '''

    #: Which of the starship's two speakers the chirp is played through.
    output = Enum('primary', 'secondary').tag(persist=True)

    def get_available_starships(self):
        # Any starship with a probe-tube microphone calibration, which the
        # recordings need (unlike StarshipSettings, which lists only those
        # calibrated by cftscal).
        return sorted(starship_manager.list_names())


class TheveninCalibrationSettings(CalibrationSettings):
    '''
    Settings of the Thevenin Calibration workspace, and the start of a
    calibration (`new_session`).
    '''

    starship_connections = List(Typed(TheveninStarshipSettings, ())) \
        .tag(persist=True, selected='selected_starship')
    selected_starship = Typed(TheveninStarshipSettings, ())

    #: Key of the tube set in `cftscal.thevenin.TUBE_SETS`.
    tube_set = Enum(*th.TUBE_SETS).tag(persist=True)

    #: Air temperature (C) in the tubes.
    temperature = Float(22.0).tag(persist=True)

    settings_filename = set_default('thevenin.json')

    def __init__(self, starship_connections):
        settings = []
        for label, name in starship_connections.items():
            setting = TheveninStarshipSettings(
                connection_name=name,
                connection_label=label,
            )
            settings.append(setting)
        self.starship_connections = settings
        self.selected_starship = self.starship_connections[0]

    def new_session(self, starship=None):
        '''
        Start a Thevenin calibration of a starship.

        Parameters
        ----------
        starship : TheveninStarshipSettings, optional
            Connection, starship, gain and output to use. Defaults to the
            selected connection.

        Returns
        -------
        TheveninSession
            The calibration, with the settings fixed. Nothing is saved
            until the first tube is recorded.

        Raises
        ------
        ValueError
            If no starship is selected.
        LookupError
            If the starship has no probe-tube microphone calibration.
        '''
        if starship is None:
            starship = self.selected_starship
        if not starship.starship:
            raise ValueError('Select a starship first.')
        # Raises an error now, rather than in psi, if the starship has no
        # calibration.
        env = starship.get_env_vars(include_cal=True)
        timestamp = dt.datetime.now().strftime('%Y%m%d-%H%M%S')
        path = self._make_path('thevenin', starship.group_path,
                               starship.starship, timestamp)
        return TheveninSession(
            path=path,
            starship=starship.starship,
            connection_name=starship.connection_name,
            connection_label=starship.connection_label,
            gain=starship.gain,
            output=starship.output,
            tube_set=th.TUBE_SETS[self.tube_set],
            temperature=self.temperature,
            env=env,
            runner=self._run_cal,
        )
