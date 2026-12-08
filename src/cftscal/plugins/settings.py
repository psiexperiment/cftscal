import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess

from atom.api import set_default, Atom, Dict, Enum, Float, Int, List, Str, Typed

from psi import get_config as get_setting, save_config as save_settings
from psi.experiment.util import list_preferences
from psi.util import get_tagged_members, get_tagged_values


from cftscal.objects import (
    generic_microphone_manager, input_amplifier_manager, input_manager,
    inear_manager, measurement_microphone_manager, output_manager,
    speaker_manager, starship_manager, unity_manager, CalibrationManager,
    NominalInputCalibration, NominalSpeakerCalibration, UnityInputCalibration,
    UnityOutputCalibration,
)

from cftscal.util import resolve_io


#: Command-line options that give psi a preferences file to start from.
PREFERENCE_ARGS = ('-p', '--preferences')


def paradigm_name(experiment):
    '''
    Name psi files a paradigm's preferences under.

    Parameters
    ----------
    experiment : str
        The paradigm as passed to psi, with or without the module it is
        defined in (e.g., ``'cftscal.paradigms.play_record'`` or
        ``'play_record'``).

    Returns
    -------
    str
        The paradigm's own name (e.g., ``'play_record'``), which is the
        folder its preferences are saved in under ``PSI_SETTINGS_ROOT``.
    '''
    return experiment.rsplit('.', 1)[-1]


def _merge_picker_list(obj, list_attr, source):
    '''
    Union a discovered ``source`` iterable into ``obj.<list_attr>`` and
    re-assign, so a picker's dropdown shows both disk-discovered options
    and anything the user added via "+" in previous sessions.

    Standard shape for every reference-picker's ``__init__``:

        _merge_picker_list(self, 'available_x', self.get_available_x())

    Also called from ``refresh_available()`` methods so widget-side
    observers can re-run the merge after a new acquisition.
    '''
    persisted = set(getattr(obj, list_attr))
    discovered = set(source)
    setattr(obj, list_attr, sorted(persisted | discovered))


class PersistentSettings(Atom):

    def get_persistence(self):
        config = get_tagged_values(self, 'persist')
        for k, v in config.items():
            if isinstance(v, PersistentSettings):
                config[k] = v.get_persistence()
            if v and isinstance(v, (list, tuple)) and isinstance(v[0], PersistentSettings):
                config[k] = [i.get_persistence() for i in v]
        return config

    def set_persistence(self, config):
        for name in get_tagged_members(self, 'persist'):
            if name in config:
                obj = getattr(self, name)
                if hasattr(obj, 'set_persistence'):
                    obj.set_persistence(config[name])
                else:
                    setattr(self, name, config[name])


class CalibrationSettings(Atom):

    settings_filename = Str()
    data_path = Typed(Path)

    #: Preferences file each paradigm starts from, by paradigm name (e.g.,
    #: ``{'play_record': 'toneburst'}``). Saved preferences are files in
    #: ``PSI_SETTINGS_ROOT/preferences/<paradigm>/``, made in psi's
    #: experiment window with Configuration > Preferences > Save. Only the
    #: file's name is kept, as in abts's launcher, so the choice works on
    #: any computer that has a file of that name. A paradigm that isn't
    #: listed, or is listed with '', starts from psi's own
    #: ``default.preferences``.
    paradigm_preferences = Dict().tag(persist=True)

    #: Bumped after every run of psi, which may have saved new preferences
    #: files. `PreferenceSelector` reads it to refresh its list.
    preferences_tick = Int()

    def list_preferences(self, experiment):
        '''
        Names of the preferences files saved for a paradigm.

        Parameters
        ----------
        experiment : str
            The paradigm (see `paradigm_name`).

        Returns
        -------
        list of str
            File names without folder or extension, sorted. psi's
            ``default.preferences`` is left out: it is what runs when no
            file is selected.
        '''
        return [p.stem for p in list_preferences(paradigm_name(experiment))]

    def get_preference(self, experiment):
        '''
        Name of the preferences file selected for a paradigm, or '' for
        psi's default.
        '''
        return self.paradigm_preferences.get(paradigm_name(experiment), '')

    def set_preference(self, experiment, name):
        '''
        Select the preferences file a paradigm starts from.

        Parameters
        ----------
        experiment : str
            The paradigm (see `paradigm_name`).
        name : str
            The file's name without folder or extension, as
            `list_preferences` gives it, or '' for psi's default.
        '''
        # A new dict, not an in-place change, so that observers are told.
        preferences = dict(self.paradigm_preferences)
        preferences[paradigm_name(experiment)] = name or ''
        self.paradigm_preferences = preferences

    def preference_path(self, experiment):
        '''
        The preferences file selected for a paradigm.

        Returns
        -------
        Path or None
            The file, or None to start from psi's default (nothing is
            selected, or the selected file has since been deleted or
            renamed).
        '''
        name = self.get_preference(experiment)
        if not name:
            return None
        for path in list_preferences(paradigm_name(experiment)):
            if path.stem == name:
                return path
        return None

    def _default_data_path(self):
        # Resolved on demand: the module-level constant this used to read
        # was captured at import and never reassigned, so a calibration
        # started after the folder was changed in the GUI still wrote to
        # the old location.
        return Path(get_setting('CFTSCAL_ROOT'))

    def _make_path(self, subfolder, group_path, *parts):
        '''
        Build an on-disk output path for a new calibration.

        Parameters
        ----------
        subfolder : str
            Plugin's calibration subfolder ("microphone", "speaker", …).
        group_path : str
            Target folder for the calibration, sourced from the currently
            selected target (InputSettings, OutputSettings,
            StarshipSettings, or InEarSettings) via its ``group_path``
            attribute.  Required — callers pass e.g. ``ai.group_path``
            explicitly.
        *parts : str
            Additional path segments; conventionally ``(device_name,
            filename)`` for the legacy layout where each calibration
            lives under a device-name folder.

        Behavior depends on ``group_path``:

        - Empty (shown as "(auto create from ...)") → legacy layout:
          ``data_path / subfolder / device_name / filename``.
        - Set (e.g. ``"Lab1"`` or ``"Lab1/MMM0"``) → the selected folder
          IS the object dir; only the filename (last part) is appended:
          ``data_path / subfolder / group_path / filename``.
        '''
        path = self.data_path / subfolder
        group = (group_path or '').strip().strip('/').strip('\\')
        if group:
            path = path / group
            if parts:
                # Only the filename (last part) is appended; the
                # device-name middle segment is dropped.
                path = path / parts[-1]
        else:
            for part in parts:
                path = path / part
        return path

    def save_config(self):
        # One table per plugin under CFTSCAL_PLUGIN, rather than one JSON
        # file per plugin under the psi config folder. Read-modify-write
        # of the whole table: psi.save_config replaces the value it is
        # given, so the other plugins' entries have to be carried over.
        plugins = dict(get_setting('CFTSCAL_PLUGIN'))
        plugins[self.settings_filename] = self.get_config()
        save_settings({'CFTSCAL_PLUGIN': plugins})

    def load_config(self):
        config = get_setting('CFTSCAL_PLUGIN').get(self.settings_filename)
        if config:
            self.set_config(config)

    def get_config(self):
        config = {}
        for k, v in get_tagged_values(self, 'persist').items():
            if isinstance(v, list):
                if v and isinstance(v[0], PersistentSettings):
                    config[k] = {o.id: o.get_persistence() for o in v}
                    selected_member = self.members()[k].metadata.get('selected')
                    if selected_member is not None:
                        config[selected_member] = getattr(self, selected_member).id
                else:
                    # Empty list, or a plain list of scalars (e.g. str,
                    # like SensorDevice.available_devices/
                    # StarshipCalibrationSettings.available_couplers) --
                    # no .id-keyed structure or selected= companion
                    # applies, so persist it directly.
                    config[k] = list(v)
            elif isinstance(v, PersistentSettings):
                config[k] = v.get_persistence()
            else:
                config[k] = v
        return config

    def set_config(self, config):
        for name, value in get_tagged_values(self, 'persist').items():
            if name not in config:
                continue
            if isinstance(value, list):
                # Which restore path applies is read off the shape of
                # what was actually persisted (get_config() above always
                # writes a List[PersistentSettings] as an {id: ...} dict,
                # anything else -- including an empty list -- as a plain
                # list), not off whether `value` (the CURRENT in-memory
                # list) happens to be empty right now -- a plain list
                # member like available_couplers starts empty on every
                # fresh __init__, so branching on `value` would skip
                # restoring it entirely on every single load.
                persisted = config[name]
                if isinstance(persisted, dict):
                    for obj in value:
                        if obj.id in persisted:
                            obj.set_persistence(persisted[obj.id])
                    selected_member = self.members()[name].metadata.get('selected')
                    if selected_member in config:
                        selected_id = config[selected_member]
                        for obj in value:
                            if obj.id == selected_id:
                                setattr(self, selected_member, obj)
                else:
                    setattr(self, name, persisted)
            elif isinstance(value, PersistentSettings):
                value.set_persistence(config[name])
            else:
                setattr(self, name, config[name])

    def _run_cal(self, filename, experiment, env=None, metadata=None,
                 extra_args=None):
        '''
        Run a psi experiment and save it as a calibration.

        Parameters
        ----------
        filename : path-like
            Folder psi saves the data in. ``{date_time}`` in it is replaced
            with the time the run started.
        experiment : str
            Paradigm to run, e.g. ``'cftscal.paradigms.iec'``.
        env : dict, optional
            Environment variables for psi (e.g. which hardware to use).
        metadata : dict, optional
            Saved to ``metadata.json`` in the folder, with the date and
            time, if psi saved anything.
        extra_args : list of str, optional
            More command-line arguments for ``psi-main``, e.g.
            ``['-p', 'file.preferences']`` to start from those settings.
            Without a ``-p`` here, the run starts from the preferences file
            selected for the paradigm (`set_preference`), if any.

        Returns
        -------
        Path or None
            The folder the data was saved in, or None if nothing was
            recorded (the folder is then removed).
        '''
        if env is None:
            env = {}
        env = {**os.environ, **env}

        # Substitute {date_time} ourselves so the directory name is known
        # up-front.  psi refuses to launch into a non-empty directory, so we
        # DO NOT create the directory here — psi creates it itself.  After
        # psi returns we either write metadata.json into it (if any data was
        # recorded) or prune it (if the user aborted before acquisition).
        now = dt.datetime.now()
        filename = Path(str(filename).replace(
            '{date_time}', now.strftime('%Y%m%d-%H%M%S')
        ))

        # 'psi-main' rather than 'psi': when frozen (PyInstaller), 'psi'
        # isn't on PATH, but psi-main.exe is bundled as a sibling of
        # cftscal-main.exe, and Windows' CreateProcess searches the
        # calling exe's own directory (and auto-appends .exe) before
        # PATH -- so the bare name resolves there with no path/extension
        # handling needed here. Unfrozen, it resolves via PATH to the
        # psi-main console-script entry point (same target as `psi`).
        manifest, io_env = resolve_io()
        env.update(io_env)
        args = ['psi-main', experiment, str(filename), '--io', manifest]
        extra_args = list(extra_args or [])
        args.extend(extra_args)
        # A caller that fixes the preferences itself (e.g., the Thevenin
        # wizard's tube stimulus) takes precedence over the selection.
        if not any(a in PREFERENCE_ARGS for a in extra_args):
            preference = self.preference_path(experiment)
            if preference is not None:
                args.extend(['-p', str(preference)])
        print(json.dumps(env, indent=2))
        print(' '.join(args))

        try:
            # Explicit stdin/stderr instead of the default (inherit parent's
            # handles): a frozen console app's stdio handles aren't always
            # real, duplicable Win32 handles depending on how it was
            # launched, and subprocess tries to DuplicateHandle() them for
            # the child before it even looks up `psi-main` -- failing
            # with `OSError: [WinError 50] The request is not supported`
            # regardless of whether `psi_exe` itself is valid.
            try:
                subprocess.check_output(
                    args, env=env, stdin=subprocess.DEVNULL,
                    stderr=subprocess.STDOUT,
                )
            except subprocess.CalledProcessError as e:
                # check_output's own exception message is just the exit
                # code and argv -- it discards e.output (psi-main's actual
                # stdout/stderr, captured above). Fold it back in so the
                # real failure reason reaches whatever displays this
                # exception (enaml's unhandled-exception traceback/dialog)
                # instead of a bare "returned non-zero exit status 1".
                output = e.output.decode(errors='replace') if e.output else '(no output captured)'
                raise RuntimeError(
                    f'psi-main failed (exit {e.returncode}):\n{output}'
                ) from e
        finally:
            # Runs on both clean exit and subprocess failure.  Any raised
            # CalledProcessError still propagates after this cleanup.
            # Preferences may have been saved from within the experiment.
            self.preferences_tick += 1
            if filename.exists():
                if not any(filename.iterdir()):
                    shutil.rmtree(filename, ignore_errors=True)
                elif metadata is not None:
                    # psi/psidata may have already written their own
                    # metadata.json into this folder (run provenance:
                    # hostname/timestamp/version). Merge on top of it
                    # rather than clobbering it -- our fields are what
                    # cftscal's calibration classes read, but psi's are
                    # still worth keeping around.
                    meta_file = filename / 'metadata.json'
                    existing = {}
                    if meta_file.exists():
                        try:
                            existing = json.loads(meta_file.read_text())
                        except (OSError, json.JSONDecodeError):
                            existing = {}
                    meta = {
                        **existing,
                        'datetime': now.isoformat(),
                        **metadata,
                    }
                    meta_file.write_text(
                        json.dumps(meta, indent=2, sort_keys=True)
                    )
        return filename if filename.exists() else None


class CalibrationSource(PersistentSettings):
    '''
    Anything an output's calibration can come from: a
    :class:`GeneratorSettings` naming the device being calibrated, or a
    :class:`CalibrationReference` picking the calibration an experiment
    uses. See ``OutputSettings.generator``.
    '''

    def get_calibration(self):
        raise NotImplementedError


class GeneratorSettings(CalibrationSource):

    #: Name of generator.
    name = Str().tag(persist=True)

    #: List of available generators.
    available_generators = List().tag(persist=True)

    def _default_name(self):
        try:
            return self.available_generators[0]
        except IndexError:
            return ''

    def get_calibration(self):
        '''
        The calibration set as current for the generator called `name`.
        '''
        return output_manager.get_object(self.name).get_current_calibration()


class PistonphoneSettings(GeneratorSettings):

    frequency = Float(1e3).tag(persist=True)
    level = Float(114).tag(persist=True)

    def get_env_vars(self):
        return {
            'CFTSCAL_PISTONPHONE_LEVEL': str(self.level),
            'CFTSCAL_PISTONPHONE_FREQUENCY': str(self.frequency),
        }


class SpeakerSettings(GeneratorSettings):

    #: Name of the actual speaker. This is not necessarily the same as the
    #: channel in the IO manifest. For example, one can connect a different
    #: speaker to the same channel, so the name may indicate which of
    #: several speakers available in the lab that is currently connected.
    #:
    #: Uses the inherited ``available_generators`` list for its picker —
    #: consistent with PistonphoneSettings and any other GeneratorSettings
    #: subclass.  What differs is the source: SpeakerSettings' ``__init__``
    #: merges in speaker_manager.list_names() so the dropdown shows
    #: existing calibrated speakers.
    name = Str().tag(persist=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.refresh_available()

    def refresh_available(self):
        _merge_picker_list(
            self, 'available_generators', self.get_available_generators(),
        )

    def get_available_generators(self):
        return sorted(speaker_manager.list_names())


class CalibrationReference(CalibrationSource):
    '''
    Picks an existing calibration to load in an experiment, for any kind of
    device: a sensor (see :class:`SensorReference`, which adds its gain) or
    an output such as a speaker (see :class:`SpeakerCalibrationReference`).

    ``name`` is a fully-qualified calibration path (e.g. ``"MMM0"`` or
    ``"Bramhall/MMM"``) that ``get_manager().get_object(name)`` resolves
    to a calibrated object. Subclasses say which manager by overriding
    ``get_manager()``; :class:`MultiTypeCalibrationReference` (below)
    instead switches it based on a ``device_type`` selection.
    '''
    #: Current selection: a fully-qualified calibration path.
    name = Str().tag(persist=True)

    #: NOT persisted, deliberately -- unlike SensorDevice.available_devices
    #: (free-form labels with no other source of truth), every name here
    #: is backed by a real calibration and always resurfaces on its own
    #: via get_available_references() on the next refresh, regardless of
    #: whether this list was ever saved to disk. Persisting it would only
    #: ever have one effect: letting a stale name -- from a calibration
    #: since deleted, renamed, or moved -- linger in the dropdown forever,
    #: indistinguishable from a real option (worse for the SensorView
    #: instances shown in "static" mode, which have no "+"/"-" to remove
    #: it again). Only the selection itself needs to survive a reload; if
    #: a restored ``name`` is no longer among the freshly-discovered
    #: options, resolve_object() raises LookupError at launch time, which
    #: every plugin's click handler already turns into a warning dialog.
    available_references = List()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.refresh_available()

    def get_manager(self):
        raise NotImplementedError

    def get_available_references(self):
        return sorted(self.get_manager().list_names())

    def resolve_object(self):
        return self.get_manager().get_object(self.name)

    def get_calibration(self):
        '''Resolve this selection to an actual ``Calibration`` object.

        Default routes through the manager: ``resolve_object()`` plus
        the object's pinned "current" calibration. Overridden by
        :class:`MultiTypeCalibrationReference` for the types that have no
        on-disk object to pin a "current" calibration in (see
        ``CalibratedObject._object_dir``) and are resolved directly
        instead.'''
        return self.resolve_object().get_current_calibration()

    def is_configured(self):
        '''Whether a calibration has been picked.'''
        return bool(self.name)

    def display_name(self):
        '''Human-readable label for this selection.'''
        return self.name

    def refresh_available(self):
        '''Refresh the picker list from disk. Called from ``__init__``,
        from ``set_persistence()`` (below), and from widget observers
        after a new calibration is recorded -- _merge_picker_list's
        union is with whatever's already in memory from one of those
        earlier calls, not with anything persisted, so a name that's
        stopped being discoverable naturally drops out on the next
        refresh instead of lingering.'''
        _merge_picker_list(
            self, 'available_references', self.get_available_references(),
        )

    def set_persistence(self, config):
        # available_references itself is never restored here (not
        # persisted -- see the field's own comment) -- this override
        # exists to restore the persisted selection via the inherited
        # PersistentSettings.set_persistence(), then refresh the picker
        # list against current disk state on the same load path __init__
        # already uses, in case anything's changed since this object was
        # constructed.
        super().set_persistence(config)
        self.refresh_available()


class MultiTypeCalibrationReference(CalibrationReference):
    '''
    Draws from any of several differently-typed managers rather than one
    fixed manager, e.g. a speaker or starship for an output.

    Picking ``device_type`` narrows ``available_references``/
    ``resolve_object()`` to that type's own manager, so names/paths never
    need cross-type disambiguation the way a single flat merged list
    would -- each manager already produces correct ``folder/name`` paths
    entirely on its own.

    Types in ``INSTANCELESS_TYPES`` are resolved without picking an
    instance. Here that is only ``'Nominal'``, which has no backing
    manager/instance at all: the user instead types a nominal
    ``sensitivity`` (in ``SENSITIVITY_UNIT``) directly, e.g. read off a
    device's spec sheet when no measured calibration exists for it.
    Subclasses offering it implement ``nominal_calibration()``.

    ``SensorView`` (``cftscal/plugins/widgets.enaml``) shows a type picker
    for these, and hides the instance picker for the instanceless types,
    showing a sensitivity field instead for ``'Nominal'``.
    '''
    #: Type name -> the manager its calibrations are drawn from.
    TYPE_MANAGERS = {}

    #: Selectable types, in dropdown order. 'Nominal' is appended to
    #: TYPE_MANAGERS' keys by subclasses offering it, since it has no
    #: manager to draw from -- get_manager() is never reached for it.
    DEVICE_TYPES = []

    #: Types resolved without picking an instance (see class docstring).
    INSTANCELESS_TYPES = ('Nominal',)

    #: Which kind of device this reference resolves a calibration for.
    #: Subclasses redeclare it as an ``Enum(*DEVICE_TYPES)``.
    device_type = Str().tag(persist=True)

    #: Nominal sensitivity in `SENSITIVITY_UNIT`, used only when
    #: device_type == 'Nominal' -- see the class docstring.
    sensitivity = Float(1.0).tag(persist=True)

    #: Unit of `sensitivity`, shown next to its field by ``SensorView``.
    SENSITIVITY_UNIT = ''

    def get_manager(self):
        return self.TYPE_MANAGERS[self.device_type]

    def get_available_references(self):
        # No instance list to populate a picker with (see class docstring).
        if self.device_type in self.INSTANCELESS_TYPES:
            return []
        return super().get_available_references()

    def get_calibration(self):
        if self.device_type == 'Nominal':
            return self.nominal_calibration()
        return super().get_calibration()

    def nominal_calibration(self):
        '''
        The calibration for `sensitivity`, when device_type is 'Nominal'.
        '''
        raise NotImplementedError

    def is_configured(self):
        if self.device_type == 'Nominal':
            return self.sensitivity > 0
        return super().is_configured()

    def display_name(self):
        # No instance name to show, so show the name of the calibration
        # they resolve to -- the same text experiments report as the
        # calibration in use.
        if self.device_type in self.INSTANCELESS_TYPES:
            return self.get_calibration().name
        return super().display_name()

    def switch_type(self, new_type):
        '''Explicit, UI-triggered type change -- clears the now-invalid
        name/option list for the old type. Deliberately not wired up as
        an ``_observe_device_type`` handler: ``set_persistence()``
        restores ``device_type`` via plain ``setattr`` alongside ``name``,
        and their relative order isn't guaranteed, so an observer-based
        clear could run *after* ``name`` was already correctly restored
        and wipe it back out. Keeping the clear-on-switch behavior in an
        explicit method callers opt into (the widget, on user action)
        avoids that hazard entirely.'''
        self.device_type = new_type
        self.name = ''
        self.available_references = []
        self.refresh_available()


class SensorSettings(PersistentSettings):
    '''
    Abstract base for :class:`SensorReference` and :class:`SensorDevice`.

    Exposes the two fields every ``InputSettings.sensor`` caller reads:
    ``name`` (the current selection — a calibration path for references,
    a device identifier for devices) and ``gain`` (preamp / power-supply
    gain applied during the recording).  Subclasses diverge on what
    ``name`` semantically identifies and how the picker's list is
    populated; ``InputSettings.sensor`` is ``Typed(SensorSettings)`` so
    either role can be plugged in per plugin.

    Not intended for direct instantiation — the two roles are
    ``SensorReference`` (loads existing calibrations by path) and
    ``SensorDevice`` (labels a physical device being calibrated).
    '''
    #: Current selection.  Interpretation depends on the subclass —
    #: a fully-qualified calibration path for SensorReference, a
    #: free-form device identifier for SensorDevice.
    name = Str().tag(persist=True)

    #: Preamp / power-supply gain in dB during the recording.  Same
    #: field on both roles — for a reference picker it captures the
    #: gain applied at experiment time; for a device it's the gain
    #: applied at calibration time (saved to metadata.json).
    gain = Float(0).tag(persist=True)

    def __init__(self, *args, **kwargs):
        if type(self) is SensorSettings:
            raise TypeError(
                'SensorSettings is abstract — construct SensorReference '
                '(to load existing calibrations by path) or SensorDevice '
                '(to label a physical device being calibrated).'
            )
        super().__init__(*args, **kwargs)

    def is_configured(self):
        '''Whether this sensor holds enough information to record/launch
        against. Default is "an instance has been picked"; overridden by
        :class:`MultiTypeSensorReference` for its Unity/Nominal sensor
        types, which are configured without ever picking a ``name``.'''
        return bool(self.name)

    def display_name(self):
        '''Human-readable label for this selection -- e.g. for the
        calibration tree's "Sensor" column. Default is just ``name``;
        overridden by :class:`MultiTypeSensorReference` for its
        Unity/Nominal sensor types, which have no meaningful ``name``.'''
        return self.name


class SensorReference(SensorSettings, CalibrationReference):
    '''
    Picks an existing calibration for a sensor, plus the gain it records
    with (see :class:`CalibrationReference` for picking the calibration).
    Pair with :class:`SensorDevice` -- pick one based on whether the
    plugin is loading an existing calibration or labelling a new one.

    Subclasses that only ever draw from one calibration type (e.g.
    :class:`MeasurementMicrophoneReference`) override ``get_manager()``.
    :class:`MultiTypeSensorReference` (below) instead switches which
    manager ``get_manager()`` returns based on a ``device_type``
    selection, for plugins (input_recording) where a channel might be
    wired to any of several differently-typed calibrations.
    '''

    def get_manager(self):
        return input_manager


class MeasurementMicrophoneReference(SensorReference):

    def get_manager(self):
        return measurement_microphone_manager


class GenericMicrophoneReference(SensorReference):

    def get_manager(self):
        return generic_microphone_manager


class SensorDevice(SensorSettings):
    '''
    Tracks metadata about a physical sensor being calibrated.

    ``name`` is a free-form device identifier (serial number, asset tag,
    etc.) — written into ``metadata.json`` when a calibration is
    recorded, purely for tracking which physical unit was used.
    Multiple labs can share the same physical device via its ID while
    maintaining their own separate calibrations (each identified by
    :class:`SensorReference` paths); those two concepts are
    intentionally decoupled.

    ``available_devices`` is a purely user-managed list — the "+"
    button appends; no manager auto-populates.  Device IDs have no
    relationship to on-disk calibration paths.
    '''
    #: Persistent user-managed list of device identifiers.
    available_devices = List().tag(persist=True)


class InputAmplifierReference(SensorReference):

    #: Total linear gain applied by the amplifier.  Previously modeled as
    #: two orthogonal controls (a fine ``gain`` dial and a coarse
    #: ``gain_mult`` x10/x1000 switch, multiplied together as
    #: ``total_gain``) mirroring the amp's physical knobs -- but nothing
    #: downstream ever consumed the two factors separately (get_env_vars
    #: only ever sent their product), so the split just added a second
    #: dropdown to the UI for no benefit. ``gain`` now holds the combined
    #: value directly; the picker offers every value achievable via
    #: either physical switch position (see InputAmplifierView's `gains`).
    freq_lb = Float(10).tag(persist=True)
    freq_ub = Float(10000).tag(persist=True)
    #: Whether the amplifier's 60Hz notch filter is engaged. Historically
    #: modeled as 'input'/'output' (mirroring the physical switch's "IN
    #: circuit"/"OUT of circuit" labeling); renamed to the clearer 'on'/
    #: 'off' -- see migrate_metadata.py's _parse_input_amplifier for the
    #: legacy-value translation applied to old recordings' metadata.
    filt_60Hz = Enum('on', 'off').tag(persist=True)

    def get_manager(self):
        return input_amplifier_manager

    def get_env_vars(self, env_prefix, include_cal=True):
        return {
            f'{env_prefix}_GAIN': str(self.gain),
            f'{env_prefix}_FREQ_LB': str(self.freq_lb),
            f'{env_prefix}_FREQ_UB': str(self.freq_ub),
            f'{env_prefix}_FILT_60Hz': self.filt_60Hz,
        }


class MultiTypeSensorReference(MultiTypeCalibrationReference,
                               SensorReference):
    '''
    A sensor whose calibration can be any of several types -- used by
    input_recording, where a channel might be wired to a measurement mic,
    generic mic, or starship probe mic (a starship's probe mic is a
    perfectly normal frequency-dependent calibration too). See
    :class:`MultiTypeCalibrationReference` for how the types work.

    Besides 'Nominal' (a sensitivity in mV/Pa), ``'Unity'`` needs no
    instance either: it has exactly one possible instance (``'unity'``),
    so picking the type already fully determines the calibration.
    '''
    TYPE_MANAGERS = {
        'Meas. Mic.': measurement_microphone_manager,
        'Generic Mic.': generic_microphone_manager,
        'Starship': starship_manager,
        'Unity': unity_manager,
    }

    DEVICE_TYPES = list(TYPE_MANAGERS.keys()) + ['Nominal']

    INSTANCELESS_TYPES = ('Unity', 'Nominal')

    device_type = Enum(*DEVICE_TYPES).tag(persist=True)

    SENSITIVITY_UNIT = 'mV/Pa'

    def get_calibration(self):
        if self.device_type == 'Unity':
            return UnityInputCalibration()
        return super().get_calibration()

    def nominal_calibration(self):
        return NominalInputCalibration(self.sensitivity)

    def is_configured(self):
        if self.device_type == 'Unity':
            return True
        return super().is_configured()


class MicrophoneCalibrationReference(MultiTypeSensorReference):
    '''
    Picks the calibration for a microphone an experiment records from: a
    calibrated generic or measurement microphone, or (e.g., before any
    microphone has been calibrated) 'Unity' or a 'Nominal' sensitivity.

    Used by launchers such as abts's. The default type, 'Generic Mic.', is
    what they offered before they had a choice of type.
    '''
    TYPE_MANAGERS = {
        'Generic Mic.': generic_microphone_manager,
        'Meas. Mic.': measurement_microphone_manager,
        'Unity': unity_manager,
    }
    DEVICE_TYPES = list(TYPE_MANAGERS.keys()) + ['Nominal']

    device_type = Enum(*DEVICE_TYPES).tag(persist=True)


class SpeakerCalibrationReference(MultiTypeCalibrationReference):
    '''
    Picks the calibration for the speaker an experiment plays through: a
    calibrated speaker, or (e.g., before the speaker has been calibrated) a
    'Nominal' sensitivity, the dB SPL the speaker plays at 1 Vrms (see
    `NominalSpeakerCalibration`).

    There is no 'Unity' type: with a unity calibration, a level of 60 dB SPL
    would ask for 1000 Vrms.
    '''
    TYPE_MANAGERS = {
        'Speaker': speaker_manager,
    }
    DEVICE_TYPES = list(TYPE_MANAGERS.keys()) + ['Nominal']

    device_type = Enum(*DEVICE_TYPES).tag(persist=True)

    sensitivity = Float(110).tag(persist=True)

    SENSITIVITY_UNIT = 'dB SPL at 1 Vrms'

    def nominal_calibration(self):
        return NominalSpeakerCalibration(self.sensitivity)


class PlaybackCalibrationReference(SpeakerCalibrationReference):
    '''
    Picks the calibration for an output a stimulus is played through when it
    need not be a speaker (Play and Record): a calibrated speaker, a
    'Nominal' sensitivity, or 'Unity', which puts levels in dB re 1 Vrms
    (e.g., for an IR emitter, or a loopback).

    `SpeakerCalibrationReference` leaves 'Unity' out because a speaker
    level such as 60 dB SPL would then ask for 1000 Vrms. Here the levels
    are labeled dB re 1 Vrms when Unity is picked (see
    `psiaudio.calibration.BaseCalibration.get_level_unit`), and a sound card
    refuses a stimulus beyond full scale before playing it.
    '''
    DEVICE_TYPES = SpeakerCalibrationReference.DEVICE_TYPES + ['Unity']

    INSTANCELESS_TYPES = ('Nominal', 'Unity')

    device_type = Enum(*DEVICE_TYPES).tag(persist=True)

    def get_calibration(self):
        if self.device_type == 'Unity':
            return UnityOutputCalibration()
        return super().get_calibration()

    def is_configured(self):
        if self.device_type == 'Unity':
            return True
        return super().is_configured()


class InputSettings(PersistentSettings):

    @property
    def id(self):
        return self.input_name

    #: Name of input channel as defined in IO manifest. This is not supposed to
    #: be settable.
    input_name = Str().tag(persist=True)

    #: Label of input channel as defined in IO manifest
    input_label = Str()

    #: Sensor attached to input channel — either a SensorReference (for
    #: plugins that pick an existing calibration) or a SensorDevice (for
    #: plugins that label a physical device being calibrated).  Plugins
    #: specify the concrete type via the ``sensor=`` constructor arg.
    sensor = Typed(SensorSettings, factory=SensorReference).tag(persist=True)

    #: Per-channel target folder for new calibrations.  Different input
    #: channels can be pointed at different labs/studies, so switching
    #: channels in the plugin view swaps in that channel's saved value.
    group_path = Str().tag(persist=True)

    def get_env_vars(self, include_cal=True, env_prefix='CFTSCAL_INPUT'):
        # NOTE: the bare `env_prefix` key below is only meaningful to the
        # old single-channel initialize_input() handler
        # (cftscal/paradigms/objects.enaml). input_recording's
        # multi-channel run_input_recording() calls this once per active
        # channel and merges the results, so that bare key ends up
        # holding whichever channel's call happened last -- harmless,
        # since the multi-channel paradigm side only reads
        # CFTSCAL_INPUT_CHANNELS and the per-channel-namespaced keys below.
        env = {
            env_prefix: self.input_name,
            f'{env_prefix}_{self.input_name.upper()}_GAIN': str(self.sensor.gain),
        }
        if include_cal:
            # Only ever reached for a SensorReference-backed sensor --
            # every SensorDevice-based caller (e.g. microphone's
            # calibrate-a-new-device channels) already passes
            # include_cal=False, since there's no existing calibration
            # to resolve yet.
            cal = self.sensor.get_calibration()
            env[f'{env_prefix}_{self.input_name.upper()}'] = cal.to_string()
        return env


class OutputSettings(PersistentSettings):

    @property
    def id(self):
        return self.output_name

    #: Name of output as defined in IO manifest
    output_name = Str()

    #: Label of output as defined in IO manifest
    output_label = Str()

    #: What is attached to the output and how its calibration is found:
    #: a `GeneratorSettings` (e.g., `SpeakerSettings`, naming the speaker
    #: being calibrated) or a `CalibrationReference` such as
    #: `SpeakerCalibrationReference` (picking the calibration an experiment
    #: plays with).
    generator = Typed(CalibrationSource, factory=GeneratorSettings)         .tag(persist=True)

    #: Per-output target folder for new calibrations.  Same semantics as
    #: InputSettings.group_path — the plugin view's picker swaps in
    #: whichever output is currently selected.
    group_path = Str().tag(persist=True)

    def get_env_vars(self, include_cal=True, env_prefix='CFTSCAL_OUTPUT'):
        env = {
            env_prefix: self.output_name,
        }
        if include_cal:
            cal = self.generator.get_calibration()
            env[f'{env_prefix}_{self.output_name.upper()}'] = cal.to_string()
        return env


class StarshipSettings(PersistentSettings):

    @property
    def id(self):
        return self.connection_name

    connection_name = Str()
    connection_label = Str()

    starship = Str().tag(persist=True)
    gain = Float(40).tag(persist=True)

    #: Per-starship target folder for new calibrations.  Same semantics
    #: as InputSettings.group_path — swaps when the plugin's selected
    #: starship connection changes.
    group_path = Str().tag(persist=True)

    #: Persistent list of starship names, populated via the standard
    #: merge pattern.  Subclasses override ``get_available_starships``
    #: to change the source (e.g. InEarSettings combines two managers).
    available_starships = List().tag(persist=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.refresh_available()

    def refresh_available(self):
        _merge_picker_list(
            self, 'available_starships', self.get_available_starships(),
        )

    def get_available_starships(self):
        return sorted(starship_manager.list_names(loader_label='CFTSStarshipLoader'))

    def _default_starship(self):
        try:
            return self.available_starships[0]
        except IndexError:
            return ''

    def get_env_vars(self, include_cal=True):
        env = {
            'CFTSCAL_TEST_STARSHIP': self.connection_name,
            f'CFTSCAL_STARSHIP_{self.connection_name.upper()}_GAIN': str(self.gain),
        }
        if include_cal:
            starship = starship_manager.get_object(self.starship)
            cal = starship.get_current_calibration()
            env[f'CFTSCAL_STARSHIP_{self.connection_name.upper()}'] = cal.to_string()
        return env


class InEarSettings(StarshipSettings):

    #: Coupler/ear-mold identifier (e.g. "C1") -- historically called
    #: "ear", but it's really identifying the coupler, not an anatomical
    #: ear or animal. Which output of that coupler this recording used
    #: is now the separate `output` field below, rather than encoded as
    #: a "-secondary" suffix baked into this string.
    coupler = Str().tag(persist=True)

    #: Whether this recording is of the coupler's primary or secondary
    #: output.
    output = Enum('primary', 'secondary').tag(persist=True)

    #: Persistent list of coupler identifiers, populated via the standard
    #: merge pattern.  Same merge pattern as available_starships.
    available_couplers = List().tag(persist=True)

    def refresh_available(self):
        # Chain to StarshipSettings' refresh (which will re-merge
        # available_starships via polymorphic dispatch to *our*
        # get_available_starships), then extend with the coupler list.
        # Any future work added to StarshipSettings.refresh_available is
        # picked up automatically.
        super().refresh_available()
        _merge_picker_list(
            self, 'available_couplers', self.get_available_couplers(),
        )

    def get_available_couplers(self):
        return sorted(inear_manager.get_property('coupler'))

    def get_available_starships(self):
        # Override — inear picker combines both managers' names.
        return sorted(
            starship_manager.list_names() + inear_manager.list_names()
        )
