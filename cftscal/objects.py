'''
`CalibratedObject` is a named object that can have one or more calibrations
(e.g., as we recalibrate over time) associated with it. Since we may have
multiple calibration systems (e.g., the EPL CFTS vs cftscal), each
`CalibratedObject` can have one or more subclasses of `CalibrationLoader`
registered. Each `CalibrationLoader` will provide a list of calibrations for
that object that were done with that calibration system.
'''
import datetime as dt
from functools import cached_property, total_ordering
import importlib
import json
import logging
import os
from pathlib import Path
import re

import numpy as np
import pandas as pd

from psiaudio.calibration import FlatCalibration, InterpCalibration
from psiaudio import util

from psidata.api import Recording
from cftsdata.api import InearCalibration, MicrophoneCalibration

from psi import get_config

from cftscal.mat_recording import (
    file_datetime, MatFileError, MatRecording, read_mat_header,
)


log = logging.getLogger(__name__)

#: Marker file (see CalibratedObject.set_current_calibration) written
#: directly inside an object's own directory -- not inside any individual
#: calibration's directory -- naming which of that object's calibrations
#: is pinned as "current".
_CURRENT_MARKER = 'current.json'


class CorruptCalibrationError(ValueError):
    '''
    Raised when a calibration's files exist but cannot be understood (e.g.,
    ``metadata.json`` is not valid JSON, or a required field is missing).
    '''
    pass


@total_ordering
class Calibration:
    '''
    Defines the methods that need to be stubbed out for a Calibration and
    implements some specail methods to enable ordering, hashing, and converting
    to/from string for inter-process communication.

    Every subclass must provide a `name`: it identifies the calibration in the
    GUI and in the status reported to experiments (see
    `cftscal.paradigms.calibration_status.describe_calibration`), and the
    ordering, hashing and repr below are built on it.
    '''
    def load(self):
        raise NotImplementedError

    @property
    def datetime(self):
        # When the calibration was measured, or None if it never was (e.g.,
        # unity, or a nominal sensitivity from a spec sheet). Subclasses
        # backed by a measurement override this. A property rather than a
        # method, like those overrides: ordering, hashing and repr read it as
        # an attribute, and a bound method there made repr recurse through
        # the method's own repr of the calibration.
        return None

    @property
    def problem(self):
        '''
        Description of what is wrong with this calibration, or None if
        nothing is.

        The tree view marks calibrations that report a problem instead of
        refusing to open the whole workspace. Subclasses backed by files on
        disk override this.
        '''
        return None

    def _fallback_datetime(self):
        # Used for sorting only, when `datetime` cannot be read.
        return dt.datetime.min

    @property
    def sort_datetime(self):
        '''
        The datetime to sort by. Same as `datetime`, except that a
        calibration whose datetime cannot be read (see `problem`) gets a
        best guess instead of raising an error, so that one damaged
        calibration does not prevent the others from being listed.
        '''
        try:
            return self.datetime
        except Exception:
            return self._fallback_datetime()

    def __repr__(self):
        try:
            datetime = self.datetime
        except Exception:
            datetime = '?'
        return f'Calibration :: {self.name} ({datetime} - {self.label})'

    def _get_cmp_key(self, obj):
        if obj is None:
            return (None, None, None)
        return obj.name, obj.sort_datetime, obj.label

    def __lt__(self, obj):
        return self._get_cmp_key(self) < self._get_cmp_key(obj)

    def __eq__(self, obj):
        return self._get_cmp_key(self) == self._get_cmp_key(obj)

    def __hash__(self):
        return hash(self._get_cmp_key(self))

    @property
    def label(self):
        return self.__class__.__name__

    @property
    def qualname(self):
        return f'{self.__class__.__module__}.{self.__class__.__name__}'


class FileCalibration(Calibration):

    def __init__(self, name, filename):
        self.name = name
        self.filename = Path(filename)

    def _fallback_datetime(self):
        # Calibration folders are named ``YYYYMMDD-HHMMSS_...``, so the
        # folder name is a reasonable guess at when it was measured.
        prefix = self.filename.name.split('_', 1)[0]
        try:
            return dt.datetime.strptime(prefix, '%Y%m%d-%H%M%S')
        except ValueError:
            return super()._fallback_datetime()

    def to_string(self):
        return f'{self.qualname}::{self.name}::{self.filename}'

    @classmethod
    def from_string(cls, string):
        _, name, filename = string.split('::')
        return cls(name, filename)


class CFTSFileCalibration(FileCalibration):
    '''
    Base class for CFTS-generated calibrations that store per-recording
    metadata (datetime, sensor names, stimulus, etc.) in a JSON sidecar file
    inside the calibration directory.

    Subclasses expose the individual metadata fields as properties that read
    from ``self.metadata``.  ``self.metadata`` itself is cached, so per-field
    access is a cheap dict lookup.
    '''
    METADATA_FILENAME = 'metadata.json'

    #: Fields that must be present in ``metadata.json``. A calibration
    #: missing any of them is reported as having a problem (see
    #: `problem`). Subclasses add the fields their properties read without
    #: a default.
    REQUIRED_METADATA = ('datetime',)

    @cached_property
    def metadata(self):
        meta_file = self.filename / self.METADATA_FILENAME
        if not meta_file.exists():
            raise FileNotFoundError(
                f'Missing {self.METADATA_FILENAME} in {self.filename}.\n'
                f'This calibration predates the metadata-sidecar format.\n'
                f'Run `python -m cftscal.migrate_metadata` to generate '
                f'metadata files for existing calibrations.'
            )
        try:
            metadata = json.loads(meta_file.read_text())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            raise CorruptCalibrationError(
                f'Could not read {self.METADATA_FILENAME}: {e}'
            ) from e
        if not isinstance(metadata, dict):
            raise CorruptCalibrationError(
                f'{self.METADATA_FILENAME} does not contain a JSON object.'
            )
        return metadata

    @cached_property
    def datetime(self):
        try:
            return dt.datetime.fromisoformat(self.metadata['datetime'])
        except KeyError as e:
            raise CorruptCalibrationError(
                f'{self.METADATA_FILENAME} has no datetime.'
            ) from e
        except (TypeError, ValueError) as e:
            raise CorruptCalibrationError(
                f'{self.METADATA_FILENAME} has an invalid datetime: '
                f'{self.metadata["datetime"]!r}'
            ) from e

    @cached_property
    def problem(self):
        try:
            metadata = self.metadata
        except (FileNotFoundError, CorruptCalibrationError) as e:
            return str(e)
        problems = []
        missing = [k for k in self.REQUIRED_METADATA if k not in metadata]
        if missing:
            problems.append(f'{self.METADATA_FILENAME} is missing required '
                            f'field(s): {", ".join(missing)}.')
        if 'datetime' in metadata:
            try:
                self.datetime
            except CorruptCalibrationError as e:
                problems.append(str(e))
        return ' '.join(problems) or None

    @property
    def note(self):
        '''
        Free-text note the user attached to this calibration (see
        `set_note`), or ``''`` if there is none.
        '''
        return self.metadata.get('note', '')

    def set_note(self, note):
        '''
        Save a free-text note into this calibration's ``metadata.json``.

        Every other field in the file is left untouched. An empty (or
        whitespace-only) note removes the field instead of storing ``''``.

        Parameters
        ----------
        note : str
            The note to save, e.g. what was typed into the tree's
            "Edit note…" dialog.
        '''
        note = note.strip()
        # Re-read from disk rather than starting from the cached copy, so
        # the write never puts back stale values from when it was cached.
        meta_file = self.filename / self.METADATA_FILENAME
        self.__dict__.pop('metadata', None)
        metadata = dict(self.metadata)
        if note:
            metadata['note'] = note
        else:
            metadata.pop('note', None)
        meta_file.write_text(json.dumps(metadata, indent=2, sort_keys=True))
        # Keep the cached copy in step with what's now on disk.
        self.__dict__['metadata'] = metadata


@total_ordering
class CalibratedObject:
    '''
    Represents a calibrated object.

    Parameters
    ----------
    name : str
        Human-readable name of the object (e.g. the microphone or speaker
        name).  Corresponds to the directory that holds this object's
        calibration recordings.
    loaders : list
        CalibrationLoader instances that know how to find this object's
        calibrations.
    folder : str, optional
        Relative path (posix-style) from the loader's ``base_path`` to the
        object's parent directory.  Empty string (the default) means the
        object sits directly under ``base_path``.  Used by the tree view to
        group objects into user-defined lab/study/etc. folders.  Passing
        ``None`` means "no folder filter" — the object aggregates
        calibrations across every folder that has a directory of this name;
        this is the mode used by ``CalibrationManager.get_object`` so
        experiment-side lookups by name remain backwards compatible.
    '''
    def __init__(self, name, loaders, folder=None):
        self.name = name
        self.loaders = loaders
        self.folder = folder

    @property
    def path(self):
        '''
        Fully-qualified identifier: ``folder/name`` when the object lives
        under an organizational folder, or just ``name`` when it sits at
        the loader's storage root.  Two objects with the same name in
        different folders (e.g. ``Lab1/MMM0`` vs ``Lab2/MMM0``) have
        distinct paths and are treated as different calibrated objects.
        '''
        return f'{self.folder}/{self.name}' if self.folder else self.name

    def list_calibrations(self):
        calibrations = []
        for loader in self.loaders:
            calibrations.extend(
                loader.list_calibrations(self.name, folder=self.folder)
            )
        return calibrations

    def _object_dir(self):
        '''
        The on-disk directory for this object, or None if there isn't one
        unambiguously.

        Only ever resolved via a genuine `CFTSBaseLoader`-backed loader
        (a real directory-per-calibration layout with a `metadata.json`
        sidecar in each) -- `EPLStarshipLoader`'s flat `.calib` files have
        no per-object directory to place a marker in.  `self.folder is
        None` is `CalibrationManager.get_object()`'s "any folder" lookup
        mode, which is likewise ambiguous (could span several folders).
        '''
        if self.folder is None:
            return None
        for loader in self.loaders:
            if isinstance(loader, CFTSBaseLoader):
                return (loader.base_path / self.folder / self.name if self.folder
                        else loader.base_path / self.name)
        return None

    def get_pinned_calibration(self):
        '''
        Return the calibration explicitly pinned as "current" via
        `set_current_calibration()`, or None if nothing is pinned (or the
        pinned entry no longer exists on disk).

        Distinct from `get_current_calibration()`'s hard failure when
        nothing is pinned, so callers (the tree view) can tell "nothing
        pinned" from "this is it" without a try/except.
        '''
        obj_dir = self._object_dir()
        if obj_dir is None:
            return None
        marker = obj_dir / _CURRENT_MARKER
        if not marker.exists():
            return None
        try:
            pinned_name = json.loads(marker.read_text())['current']
        except (OSError, KeyError, json.JSONDecodeError):
            return None
        for cal in self.list_calibrations():
            if cal.filename.name == pinned_name:
                return cal
        return None

    def set_current_calibration(self, calibration):
        '''Pin ``calibration`` (one of this object's own) as "current".'''
        obj_dir = self._object_dir()
        if obj_dir is None:
            raise ValueError(
                f'Cannot pin a calibration for {self.path!r}: no unambiguous '
                f'on-disk location for it.'
            )
        marker = obj_dir / _CURRENT_MARKER
        marker.write_text(json.dumps({'current': calibration.filename.name}))

    def clear_current_calibration(self):
        '''Un-pin whatever calibration is currently pinned, if any.'''
        obj_dir = self._object_dir()
        if obj_dir is not None:
            (obj_dir / _CURRENT_MARKER).unlink(missing_ok=True)

    def get_current_calibration(self):
        '''
        Return the calibration to actually use for this object.

        Always requires an explicit pin (via `set_current_calibration()`)
        -- there is no fallback to "most recent by datetime". Silently
        picking whatever's newest risked an unintended (e.g. test/debug)
        recording going live unnoticed; better to fail loudly and make the
        user confirm which calibration is authoritative.
        '''
        pinned = self.get_pinned_calibration()
        if pinned is None:
            raise LookupError(
                f'No calibration is set as current for {self.path!r}. '
                f'Right-click a calibration in the tree view and choose '
                f'"Set as current".'
            )
        return pinned

    def __repr__(self):
        return f'{self.__class__.__name__} :: {self.name}'

    def __str__(self):
        return self.name

    def _get_cmp_key(self, obj):
        if obj is None:
            return None
        return (obj.folder or '', obj.name)

    def __lt__(self, obj):
        return self._get_cmp_key(self) < self._get_cmp_key(obj)

    def __eq__(self, obj):
        return self._get_cmp_key(self) == self._get_cmp_key(obj)

    def __hash__(self):
        return hash(self._get_cmp_key(self))


class CalibrationLoader:
    '''
    Provide a list of all calibrated object names and the calibrations
    associated with each object.
    '''

    def list_names(self):
        raise NotImplementedError

    def list_objects(self):
        '''
        Yield ``(folder, name)`` tuples for each calibrated object known to
        this loader.  ``folder`` is a posix-style relative path from the
        loader's storage root; the default implementation yields ``''`` for
        every object (i.e. a flat layout) so legacy loaders that do not
        support nesting continue to work.
        '''
        for name in self.list_names():
            yield '', name

    def list_calibrations(self, name, folder=None):
        '''
        Return calibrations for the object called ``name``.  ``folder`` is
        ignored by the default implementation; loaders that support nested
        folders should filter by it (``None`` means "any folder", ``''``
        means "the loader's root only", any other value means "that specific
        folder path").
        '''
        raise NotImplementedError

    def list_all_calibrations(self):
        '''
        Yield ``(folder, name, calibration)`` for every calibration known to
        this loader.

        The default implementation is ``list_objects()`` plus one
        ``list_calibrations()`` call per object -- correct for any loader,
        but wasteful for one that re-scans disk on every call (as
        ``CFTSBaseLoader`` does): that combination re-walks the whole tree
        once per object.  Callers that need *every* calibration (e.g.
        ``CalibrationManager.get_property``) should use this instead of
        looping ``list_objects()``/``list_calibrations()`` themselves --
        ``CFTSBaseLoader`` overrides it to do a single disk walk.
        '''
        for folder, name in self.list_objects():
            for cal in self.list_calibrations(name, folder=folder):
                yield folder, name, cal

    @property
    def label(self):
        return self.__class__.__name__


class CalibrationManager:

    P_NAME = re.compile(r'^(.*)\((.*)\)$')

    def __init__(self, object_class):
        self.loaders = []
        self.object_class = object_class

    def register(self, name):
        module, klass = name.rsplit('.', 1)
        loader = getattr(importlib.import_module(module), klass)()
        self.loaders.append(loader)

    @staticmethod
    def _parse_path(path):
        '''
        Split ``"folder/name"`` into ``(folder, name)``.  A bare ``"name"``
        (no slash) refers to an object at the loader's storage root and
        yields ``('', name)``.
        '''
        folder, sep, name = path.rpartition('/')
        return (folder, name) if sep else ('', path)

    def get_object(self, path):
        '''
        Look up a calibrated object by its full path.

        ``path`` is the value produced by ``list_names`` (and by
        ``CalibratedObject.path``): ``"MMM0"`` for a root-level object,
        ``"Lab1/MMM0"`` for one under an organizational folder.  Two
        objects sharing a name but living in different folders are
        distinct — dropping the folder prefix will only find the root-level
        one (or none, if no such root-level object exists).

        Raises
        ------
        LookupError
            If no loader knows about the requested ``(folder, name)``.  This
            usually means the referenced calibration was moved on disk and
            the user's stored reference is stale — surface the error at
            experiment-launch time so the user updates the reference rather
            than running with no calibration.
        '''
        folder, name = self._parse_path(path)
        loaders = []
        for loader in self.loaders:
            for f, n in loader.list_objects():
                if f == folder and n == name:
                    loaders.append(loader)
                    break
        if not loaders:
            raise LookupError(
                f'No calibrated object at path {path!r}. It may have been '
                f'moved or deleted — check the calibration selected for '
                f'this input/output in your plugin settings.'
            )
        return self.object_class(name, loaders, folder=folder)

    def list_objects(self):
        # One CalibratedObject per (folder, name) so groups in different
        # organizational folders stay visually distinct in the tree view.
        # If several loaders report the same (folder, name) — e.g. an EPL
        # loader and a CFTS loader both know about a starship — they share
        # a single CalibratedObject whose list_calibrations aggregates both.
        keyed = {}
        for loader in self.loaders:
            for folder, name in loader.list_objects():
                keyed.setdefault((folder, name), []).append(loader)
        return [
            self.object_class(name, loaders, folder=folder)
            for (folder, name), loaders in keyed.items()
        ]

    def list_objects_and_calibrations(self):
        '''
        Like ``list_objects()``, but paired with each object's own
        calibrations, computed via one ``list_all_calibrations()`` walk per
        loader.

        ``list_objects()`` followed by a per-object
        ``CalibratedObject.list_calibrations()`` loop (the ``ObjectGroup``
        tree-population pattern) re-derives the object list from scratch on
        every one of those per-object calls when the loader re-scans disk
        each call (``CFTSBaseLoader`` does) -- one full-tree rescan per
        object, same issue ``get_property`` had.  Use this instead when you
        need every object's calibrations at once (e.g. populating the
        calibration tree).

        Returns
        -------
        list of (CalibratedObject, list of Calibration)
        '''
        keyed = {}
        cals = {}
        for loader in self.loaders:
            seen = set()
            for folder, name, cal in loader.list_all_calibrations():
                key = (folder, name)
                cals.setdefault(key, []).append(cal)
                if key not in seen:
                    seen.add(key)
                    keyed.setdefault(key, []).append(loader)
        return [
            (self.object_class(name, loaders, folder=folder), cals[folder, name])
            for (folder, name), loaders in keyed.items()
        ]

    def list_names(self, loader_label=None):
        '''
        Return the fully-qualified paths of every known object.  Root-level
        objects appear as ``"MMM0"``; nested ones as ``"Lab1/MMM0"``.  This
        is what dropdowns should display so the user can pick between two
        objects that share a bare name.
        '''
        def _paths(loader):
            return [
                f'{folder}/{name}' if folder else name
                for folder, name in loader.list_objects()
            ]

        if loader_label is None:
            paths = []
            for loader in self.loaders:
                paths.extend(_paths(loader))
            return paths

        for loader in self.loaders:
            if loader.label == loader_label:
                return _paths(loader)
        else:
            loaders = ', '.join(l.label for l in self.loaders)
            raise ValueError(f'Loader {loader_label} not found. Must be one of {loaders}.')

    def from_string(self, string):
        qualname = string.split('::', 1)[0]
        module_name, class_name = qualname.rsplit('.', 1)
        module = importlib.import_module(module_name)
        klass = getattr(module, class_name)
        return klass.from_string(string)

    def get_property(self, prop_name):
        values = set()
        for loader in self.loaders:
            for folder, name, cal in loader.list_all_calibrations():
                # Skip damaged calibrations (see `Calibration.problem`)
                # rather than failing, since this is used to fill in
                # drop-downs when a workspace opens.
                try:
                    values.add(getattr(cal, prop_name))
                except Exception as e:
                    log.warning('Could not read %s from %s: %s',
                                prop_name, getattr(cal, 'filename', cal), e)
        return values


class CFTSBaseLoader(CalibrationLoader):

    def __init__(self):
        # Resolved here rather than read from a module-level constant
        # captured at import: the constant never changed after startup, so
        # a loader built after the calibration folder was changed in the
        # GUI still pointed at the previous location.
        self.base_path = Path(get_config('CFTSCAL_ROOT')) / self.subfolder
        self.base_path.mkdir(parents=True, exist_ok=True)

    def list_names(self):
        for path in self.base_path.iterdir():
            yield path.stem

    def list_calibrations(self, name, folder=None):
        return [
            self.cal_class(name, cal_dir)
            for (f, n), cal_dirs in self._walk_objects().items()
            if n == name and (folder is None or f == folder)
            for cal_dir in cal_dirs
        ]

    def list_objects(self):
        for folder, name in sorted(self._walk_objects()):
            yield folder, name

    def list_names(self):
        # Keep this returning a flat set of names for backwards compatibility
        # (some callers, e.g. the settings dropdowns, only need the names).
        return sorted({name for _, name in self._walk_objects()})

    def list_all_calibrations(self):
        # Override: one disk walk instead of the base class's
        # list_objects() + one list_calibrations() (i.e. one more walk)
        # per object.  _walk_objects() rglobs every metadata.json under
        # base_path, so re-running it once per object is O(n_objects)
        # full-tree rescans -- on a real calibration tree (hundreds of
        # recordings) that's the difference between a sub-second call and
        # a multi-minute one. See the inear plugin freeze this fixed:
        # InEarSettings.refresh_available() -> get_available_ears() ->
        # inear_manager.get_property('ear') was doing exactly that.
        for (folder, name), cal_dirs in self._walk_objects().items():
            for cal_dir in cal_dirs:
                yield folder, name, self.cal_class(name, cal_dir)

    def _walk_objects(self):
        '''
        Discover every calibrated object in this loader's storage tree.

        A "calibrated object" is any directory whose immediate children
        include at least one directory containing a ``metadata.json``
        sidecar.  Users can nest object directories arbitrarily deep beneath
        ``self.base_path`` (e.g. to group by lab or study); the returned
        ``folder`` is the posix-style relative path from ``base_path`` to
        the object's parent directory.

        Returns
        -------
        dict
            Maps ``(folder, name)`` to a list of the object's calibration
            directories.
        '''
        objects = {}
        if not self.base_path.exists():
            return objects
        for cal_path in self._calibration_paths():
            key = self._object_for(cal_path)
            if key is not None:
                objects.setdefault(key, []).append(cal_path)
        return objects

    def _calibration_paths(self):
        '''
        Every calibration under ``base_path``: for CFTS calibrations, each
        directory holding a ``metadata.json``. Subclasses whose
        calibrations are stored differently override this.
        '''
        for meta_file in self.base_path.rglob('metadata.json'):
            yield meta_file.parent

    def _object_for(self, cal_path):
        '''
        The ``(folder, name)`` of the object ``cal_path`` belongs to -- the
        directory containing it -- or None if it isn't inside an object's
        directory.
        '''
        object_dir = cal_path.parent
        try:
            rel = object_dir.parent.relative_to(self.base_path)
        except ValueError:
            return None
        folder = '' if str(rel) == '.' else rel.as_posix()
        return folder, object_dir.name


################################################################################
# Special calibration objects
################################################################################
class UnityOutputCalibration(Calibration):
    '''
    Passthrough calibration for an output: levels are in dB re 1 Vrms (on a
    sound card, re 1.0 of full scale). For playing stimuli through
    something that has no acoustic calibration (e.g., an IR emitter, or a
    loopback), where a level in dB SPL would be meaningless. Not backed by
    a loader, like `NominalSpeakerCalibration`.
    '''

    name = 'Unity (dB re 1 Vrms)'

    def load(self):
        return FlatCalibration.unity()

    def to_string(self):
        return self.qualname

    @classmethod
    def from_string(cls, string):
        return cls()


class UnityInputCalibration(Calibration):

    #: Matches the one name `UnityInputCalibrationLoader` lists.
    name = 'unity'

    def load(self):
        return FlatCalibration.unity()

    def to_string(self):
        return self.qualname

    @classmethod
    def from_string(cls, string):
        return cls()


class UnityInputCalibrationLoader(CalibrationLoader):

    def list_names(self):
        return ['unity']

    def list_calibrations(self, name, folder=None):
        return [UnityInputCalibration()]


class NominalInputCalibration(Calibration):
    '''
    A calibration built from a user-entered nominal sensitivity rather
    than a measured one -- for a device with no measured calibration on
    file, based on e.g. its spec sheet value. Not backed by a
    ``CalibrationLoader``/``CalibrationManager`` like the other
    calibration types since there's nothing on disk to discover or pin
    as "current"; ``MultiTypeSensorReference.get_calibration()``
    (``cftscal/plugins/settings.py``) constructs one directly from
    whatever the user typed into the "mV/Pa" field.
    '''

    def __init__(self, sensitivity):
        self.sensitivity = sensitivity

    @property
    def name(self):
        # There is no device name to go by, so the sensitivity is what
        # identifies it.
        return f'Nominal ({self.sensitivity:g} mV/Pa)'

    def load(self):
        return FlatCalibration.from_mv_pa(self.sensitivity)

    def to_string(self):
        return f'{self.qualname}::{self.sensitivity}'

    @classmethod
    def from_string(cls, string):
        _, sensitivity = string.split('::')
        return cls(float(sensitivity))


class NominalSpeakerCalibration(Calibration):
    '''
    A flat speaker calibration built from a nominal sensitivity (`spl`, the
    dB SPL the speaker plays at 1 Vrms) rather than a measured one -- the
    speaker counterpart of `NominalInputCalibration`, e.g. for trying out a
    paradigm before the speaker has been calibrated.

    Levels are only as accurate as that sensitivity (most headphones and
    small speakers are somewhere around 100 to 110 dB SPL at 1 Vrms). A
    higher `spl` plays more quietly. Like `NominalInputCalibration`, it is
    not backed by a loader: `SpeakerCalibrationReference.get_calibration()`
    (`cftscal/plugins/settings.py`) constructs one from what the user typed.
    '''

    def __init__(self, spl):
        self.spl = spl

    @property
    def name(self):
        # There is no speaker name to go by, so the sensitivity is what
        # identifies it.
        return f'Nominal ({self.spl:g} dB SPL at 1 Vrms)'

    def load(self):
        # Frequency-dependent rather than a FlatCalibration so that it can
        # equalize noise (e.g., the tinnitus stimuli). It is flat, so
        # extrapolating beyond these frequencies keeps it flat.
        return InterpCalibration.from_spl([10, 100e3], [self.spl] * 2)

    def to_string(self):
        return f'{self.qualname}::{self.spl}'

    @classmethod
    def from_string(cls, string):
        _, spl = string.split('::')
        return cls(float(spl))


################################################################################
# Starship calibration management
################################################################################
class Starship(CalibratedObject):
    pass


class EPLStarshipCalibration(FileCalibration):
    '''
    Wrapper around a probe tube calibration file generated by the EPL CFTS
    calibration program.
    '''

    def _get_cmp_key(self, obj):
        if obj is None:
            return (None, None, None, None)
        return obj.name, obj.sort_datetime, obj.smoothed, obj.label

    @cached_property
    def datetime(self):
        with self.filename.open() as fh:
            for line in fh:
                if line.startswith('Date: '):
                    break
        return dt.datetime.strptime(line[6:].strip(), '%m/%d/%Y %I:%M:%S %p')

    @cached_property
    def smoothed(self):
        with self.filename.open() as fh:
            for line in fh:
                if line.startswith('[Smoothing]'):
                    return True
                if line.startswith('Freq(Hz)'):
                    return False

    def load(self):
        attrs ={
            'calibration_file': str(self.filename),
            'name': self.name,
            'string': self.to_string(),
            'class': self.qualname,
        }
        with self.filename.open() as fh:
            for line in fh:
                if line.startswith('Freq(Hz)'):
                    break
            cal = pd.read_csv(fh, sep='\t', header=None)
            return InterpCalibration.from_spl(cal[0], cal[1], attrs=attrs)

    @cached_property
    def problem(self):
        try:
            self.datetime
        except Exception as e:
            return f'Could not read date from {self.filename.name}: {e}'
        return None

    def __repr__(self):
        s = 'smoothed' if self.smoothed else 'raw'
        try:
            datetime = self.datetime
        except Exception:
            datetime = '?'
        return f'Calibration :: {self.name} ({datetime} {s} - {self.label})'


class EPLStarshipLoader(CalibrationLoader):
    '''
    Interface that lists available starships and calibrations generated by the
    EPL CFTS calibration program.
    '''
    base_path = Path(r'C:\Data\Probe Tube Calibrations')

    def list_names(self):
        names = set()
        for calfile in self.base_path.glob('*_ProbeTube*.calib'):

            name = calfile.stem.rsplit('.', 1)[0].rsplit('_', 1)[0]
            names.add(f'{name} (EPL)')
        return names

    def list_calibrations(self, name, folder=None):
        if name.endswith(' (EPL)'):
            name, _ = name.rsplit(' ', 1)
        calibrations = []
        for filename in self.base_path.glob(f'{name}_ProbeTube*.calib'):
            calibration = EPLStarshipCalibration(name, filename)
            calibrations.append(calibration)
        return calibrations


class CFTSStarshipCalibration(CFTSFileCalibration):
    '''
    Wrapper around a probe tube calibration file generated by the
    psiexperiment-based CFTS calibration program.
    '''

    REQUIRED_METADATA = CFTSFileCalibration.REQUIRED_METADATA + (
        'microphone', 'coupler', 'stimulus',
    )

    @property
    def starship(self):
        # Explicit device ID, independent of which folder this
        # calibration happens to be filed under -- a target folder can
        # be pointed anywhere, so `.name` (folder-derived) isn't
        # guaranteed to match the device actually selected at record
        # time. Old calibrations without this metadata render as ''.
        return self.metadata.get('starship', '')

    @property
    def microphone(self):
        return self.metadata['microphone']

    @property
    def microphone_channel(self):
        return self.metadata.get('microphone_channel', '')

    @property
    def microphone_gain(self):
        return self.metadata.get('microphone_gain')

    @property
    def starship_channel(self):
        return self.metadata.get('starship_channel', '')

    @property
    def coupler(self):
        return self.metadata['coupler']

    @property
    def gain(self):
        return self.metadata.get('gain')

    @property
    def stimulus(self):
        return self.metadata['stimulus']

    def load(self):
        if self.stimulus == 'golay':
            return self.load_golay()
        elif self.stimulus == 'chirp':
            return self.load_chirp()

    def load_chirp(self):
        index_col = ['hw_ao_chirp_level', 'frequency']
        sens = pd.read_csv(self.filename / 'chirp_sens.csv', index_col=index_col)
        output_gain = float(sens.index.unique('hw_ao_chirp_level').max())
        s = sens.loc[output_gain]
        attrs ={
            'calibration_file': str(self.filename),
            'name': self.name,
            'string': self.to_string(),
            'class': self.qualname,
            'output_gain': output_gain,
        }
        return InterpCalibration(s.index.values, s['sens'].values,
                                 reference='SPL', attrs=attrs)

    def load_golay(self):
        index_col = ['n_bits', 'output_gain', 'frequency']
        sens = pd.read_csv(self.filename / 'golay_sens.csv', index_col=index_col)
        n_bits = int(sens.index.unique('n_bits').max())
        output_gain = float(sens.index.unique('output_gain').max())
        s = sens.loc[n_bits, output_gain]
        attrs ={
            'calibration_file': str(self.filename),
            'name': self.name,
            'string': self.to_string(),
            'class': self.qualname,
            'n_bits': n_bits,
            'output_gain': output_gain,
        }
        return InterpCalibration(s.index.values, s['sens'].values,
                                 reference='SPL', attrs=attrs)


class CFTSStarshipLoader(CFTSBaseLoader):
    subfolder = 'starship'
    cal_class = CFTSStarshipCalibration


################################################################################
# Speaker calibration management
################################################################################
class Output(CalibratedObject):
    '''
    Base class for all inputs.
    '''
    pass


class Speaker(Output):
    '''
    Base class for all speakers.
    '''
    pass


class CFTSSpeakerCalibration(CFTSFileCalibration):
    '''
    Wrapper around a speaker calibration file generated by the
    psiexperiment-based CFTS calibration program.
    '''

    REQUIRED_METADATA = CFTSFileCalibration.REQUIRED_METADATA + ('microphone', 'method')

    @property
    def speaker(self):
        # Explicit device ID, independent of which folder this
        # calibration happens to be filed under -- see
        # CFTSStarshipCalibration.starship's docstring for why `.name`
        # (folder-derived) isn't a reliable substitute.
        return self.metadata.get('speaker', '')

    @property
    def microphone(self):
        return self.metadata['microphone']

    @property
    def microphone_channel(self):
        return self.metadata.get('microphone_channel', '')

    @property
    def output_channel(self):
        return self.metadata.get('output_channel', '')

    @property
    def gain(self):
        return self.metadata.get('gain')

    @property
    def method(self):
        return self.metadata['method']

    @cached_property
    def max_frequency(self):
        return self.sens.index.unique('frequency').max()

    @cached_property
    def n_bits(self):
        return int(self.sens.index.unique('n_bits').max())

    @cached_property
    def output_gain(self):
        return float(self.sens.index.unique('output_gain').max())

    @cached_property
    def sens(self):
        index_col = ['n_bits', 'output_gain', 'frequency']
        return pd.read_csv(self.filename / 'golay_sens.csv', index_col=index_col)

    def load(self):
        s = self.sens.loc[self.n_bits, self.output_gain]
        attrs = {
            'calibration_file': str(self.filename),
            'name': self.name,
            'string': self.to_string(),
            'class': self.qualname,
            'n_bits': self.n_bits,
            'output_gain': self.output_gain,
        }
        return InterpCalibration(s.index.values, s['sens'].values,
                                 reference='SPL', attrs=attrs)


class CFTSSpeakerLoader(CFTSBaseLoader):
    subfolder = 'speaker'
    cal_class = CFTSSpeakerCalibration


################################################################################
# Amplifier calibration management
################################################################################
class InputAmplifier(CalibratedObject):
    pass


class CFTSInputAmplifierCalibration(CFTSFileCalibration):

    @property
    def sensor_id(self):
        # Explicit device ID, independent of which folder this
        # calibration happens to be filed under -- see
        # CFTSStarshipCalibration.starship's docstring for why `.name`
        # (folder-derived) isn't a reliable substitute.
        return self.metadata.get('sensor_id', '')

    @property
    def input_channel(self):
        return self.metadata.get('input_channel', '')

    @property
    def total_gain(self):
        return self.metadata.get('total_gain')

    @cached_property
    def measured_gain(self):
        sens_file = self.filename / 'amplifier_gain.json'
        gain = json.loads(sens_file.read_text())
        return gain['gain mean (linear)']

    def load_recording(self):
        return Recording(self.filename)


class CFTSInputAmplifierLoader(CFTSBaseLoader):
    subfolder = 'input_amplifier'
    cal_class = CFTSInputAmplifierCalibration


################################################################################
# Microphone calibration management
################################################################################
class Input(CalibratedObject):
    '''
    Base class for all inputs.
    '''
    pass


class Microphone(Input):
    '''
    Base class for all microphones.
    '''
    pass


class GenericMicrophone(Microphone):
    '''
    Defines a microphone that may not have a flat frequency response (e.g.,
    such as for use in monitoring ambient sound in chamber).
    '''
    pass


class MeasurementMicrophone(GenericMicrophone):
    '''
    Defines a microphone that has a flat frequency response and can be
    calibrated using a pistonphone at a single frequency.
    '''
    pass


class CFTSMicrophoneCalibration(CFTSFileCalibration):
    pass


class CFTSMeasurementMicrophoneCalibration(CFTSMicrophoneCalibration):

    REQUIRED_METADATA = CFTSFileCalibration.REQUIRED_METADATA + ('pistonphone',)

    @property
    def pistonphone(self):
        return self.metadata['pistonphone']

    @property
    def sensor_id(self):
        # Physical-device identifier (e.g. serial number).  Free-form
        # metadata for tracking which unit was used; not part of the
        # calibration's lookup identity.  Falls back to the legacy
        # ``sensor`` key so calibrations recorded during the brief window
        # when that field was named differently still render.
        return self.metadata.get('sensor_id', self.metadata.get('sensor', ''))

    @property
    def gain(self):
        # None (not 0) when unrecorded -- matching starship/speaker's own
        # gain properties -- so a truly-unknown gain isn't indistinguishable
        # from a genuinely-recorded 0 dB.
        return self.metadata.get('gain')

    @property
    def input_channel(self):
        # IO-manifest input name (e.g. "microphone_1", "ai0") the
        # calibration was recorded on.  Old calibrations without this
        # metadata render as ''.
        return self.metadata.get('input_channel', '')

    @cached_property
    def sens(self):
        try:
            sens_file = self.filename / 'microphone_sensitivity.json'
            cal = json.loads(sens_file.read_text())
            return cal['mic sens overall (mV/Pa)']
        except:
            return np.nan

    @cached_property
    def sens_db(self):
        return util.db(self.sens)

    def load(self):
        sens_file = self.filename / 'microphone_sensitivity.json'
        cal = json.loads(sens_file.read_text())
        sens = cal['mic sens overall (mV/Pa)']
        attrs = {
            'name': self.name,
            'calibration_file': str(self.filename),
            'calibration': cal,
            'string': self.to_string(),
            'class': self.qualname,
        }
        return FlatCalibration.from_mv_pa(sens, attrs=attrs)

    def load_recording(self):
        return MicrophoneCalibration(self.filename)


class CFTSGenericMicrophoneCalibration(CFTSMicrophoneCalibration):

    REQUIRED_METADATA = CFTSFileCalibration.REQUIRED_METADATA + ('stimulus',)

    @property
    def sensor_id(self):
        # Explicit device ID, independent of which folder this
        # calibration happens to be filed under -- see
        # CFTSStarshipCalibration.starship's docstring for why `.name`
        # (folder-derived) isn't a reliable substitute.
        return self.metadata.get('sensor_id', '')

    @property
    def microphone(self):
        # Falls back to the legacy `measurement_microphone` key so
        # calibrations recorded before the rename to match speaker/
        # starship's naming still render.
        return self.metadata.get(
            'microphone', self.metadata.get('measurement_microphone', ''))

    @property
    def microphone_channel(self):
        return self.metadata.get('microphone_channel', '')

    @property
    def input_channel(self):
        return self.metadata.get('input_channel', '')

    @property
    def gain(self):
        return self.metadata.get('gain')

    @property
    def speaker(self):
        return self.metadata.get('speaker', '')

    @property
    def speaker_channel(self):
        return self.metadata.get('speaker_channel', '')

    @property
    def stimulus(self):
        return self.metadata['stimulus']

    @cached_property
    def max_frequency(self):
        return self.sens.index.unique('frequency').max()

    @cached_property
    def n_bits(self):
        return int(self.sens.index.unique('n_bits').max())

    @cached_property
    def output_gain(self):
        return float(self.sens.index.unique('output_gain').max())

    @cached_property
    def sens(self):
        index_col = ['n_bits', 'output_gain', 'frequency']
        return pd.read_csv(self.filename / 'golay_sens.csv', index_col=index_col)

    def load(self):
        '''
        Load calibration that was run at the highest output gain and number of
        bits under the assumption that this represents the calibration with the
        highest SNR and resolution.
        '''
        s = self.sens.loc[self.n_bits, self.output_gain]
        attrs ={
            'calibration_file': str(self.filename),
            'name': self.name,
            'string': self.to_string(),
            'class': self.qualname,
            'n_bits': self.n_bits,
            'output_gain': self.output_gain,
        }
        return InterpCalibration(s.index.values, s['sens'].values,
                                 reference='SPL', attrs=attrs)


class CFTSMeasurementMicrophoneLoader(CFTSBaseLoader):

    subfolder = 'microphone'
    cal_class = CFTSMeasurementMicrophoneCalibration


class CFTSGenericMicrophoneLoader(CFTSBaseLoader):

    subfolder = 'microphone_generic'
    cal_class = CFTSGenericMicrophoneCalibration


################################################################################
# Managing input recordings
################################################################################
class InputRecording(CalibratedObject):
    '''
    Base class for all input devices.
    '''
    pass


class CFTSInputRecording(CFTSFileCalibration):
    '''
    Input monitor recording created by CFTS
    '''

    REQUIRED_METADATA = CFTSFileCalibration.REQUIRED_METADATA + ('generator',)

    @property
    def generator(self):
        return self.metadata['generator']

    @property
    def sensors(self):
        '''
        Mapping of recorded channel name -> ``{'label': ..., 'sensor': ...}``.

        ``label`` is the human-readable channel label shown in the
        Settings panel's dropdown (e.g. "Ch 2") -- what tables should
        display -- while the key itself is the real hardware channel
        name (e.g. "ai2"), needed to look up the recorded signal via
        ``getattr(recording, channel)``. ``sensor`` is the calibration
        name of the sensor that was attached to that channel.

        Recordings made before multi-channel support used a singular
        `sensor` key and always recorded exactly one channel under the
        fixed array name `selected_input` (see the pre-multi-channel
        `Input` manifest in cftscal/paradigms/objects.enaml). No real
        channel label was ever recorded for these, so `label` falls
        back to the synthesized channel name itself. Synthesizing the
        equivalent single-entry dict here lets `.load()`-based code
        (InputRecordingPlotManager, export_calibration) treat old and
        new recordings identically via `self.sensors.items()`.
        '''
        if 'sensors' in self.metadata:
            return self.metadata['sensors']
        return {
            'selected_input': {
                'label': 'selected_input',
                'sensor': self.metadata['sensor'],
            },
        }

    def load(self):
        return Recording(self.filename)


class CFTSInputRecordingLoader(CFTSBaseLoader):

    subfolder = 'input-recording'
    cal_class = CFTSInputRecording


class CFTSPlayRecording(CFTSInputRecording):
    '''
    Recording made by Play and Record: the inputs, recorded while a stimulus
    played through an output. Everything Input Recording shows works the
    same; the output adds what played the stimulus.
    '''

    REQUIRED_METADATA = CFTSInputRecording.REQUIRED_METADATA + ('output',)

    @property
    def output(self):
        '''
        The output the stimulus played through: ``{'name': ..., 'label':
        ..., 'calibration': ...}``, with the output's name and label in the
        IO manifest and the name of its calibration. The stimulus itself
        (waveform and settings) is saved with the data by psi.
        '''
        return self.metadata['output']


class CFTSPlayRecordLoader(CFTSBaseLoader):

    subfolder = 'play-record'
    cal_class = CFTSPlayRecording


class MatInputRecording(FileCalibration):
    '''
    A B&K PULSE recording saved as a MATLAB ``.mat`` file (the files the
    older MATLAB program, measure_sound, read; see `cftscal.mat_recording`),
    offering the same properties as `CFTSInputRecording` so Input Recording
    can plot, measure and export it the same way.

    ``filename`` is the ``.mat`` file itself rather than a directory.
    '''

    @cached_property
    def header(self):
        return read_mat_header(self.filename)

    @property
    def problem(self):
        try:
            self.header
        except MatFileError as e:
            return str(e)
        return None

    @cached_property
    def datetime(self):
        # When the file says it was recorded, else when it was last
        # modified (which copying it may have changed).
        return self.header['datetime'] or file_datetime(self.filename)

    def _fallback_datetime(self):
        try:
            return file_datetime(self.filename)
        except OSError:
            return super()._fallback_datetime()

    @property
    def generator(self):
        # PULSE files don't record what made the sound; the file's name is
        # the best description there is.
        return self.filename.stem

    @property
    def sensors(self):
        '''
        Same layout as `CFTSInputRecording.sensors`: each channel's variable
        name mapped to its ``label`` and, in place of a sensor, where its
        calibration came from.
        '''
        return {
            name: {'label': info['label'],
                   'sensor': f'.mat file ({info["unit"]})'}
            for name, info in self.header['channels'].items()
        }

    def load(self):
        return MatRecording(self.filename, self.header)


class MatInputRecordingLoader(CFTSBaseLoader):
    '''
    Lists ``.mat`` recordings saved anywhere under the Input Recording
    folder. Each belongs to the object named after the folder holding it, so
    a folder can mix cftscal recordings and ``.mat`` files. A file directly
    in the Input Recording folder is its own object, named after the file.
    '''

    subfolder = 'input-recording'
    cal_class = MatInputRecording

    def _calibration_paths(self):
        for path in self.base_path.rglob('*.mat'):
            if path.is_file():
                yield path

    def _object_for(self, cal_path):
        if cal_path.parent == self.base_path:
            return '', cal_path.stem
        return super()._object_for(cal_path)


################################################################################
# InEar calibration management
################################################################################
class InEar(CalibratedObject):
    pass


class CFTSInEarCalibration(CFTSFileCalibration):

    REQUIRED_METADATA = CFTSFileCalibration.REQUIRED_METADATA + ('starship', 'coupler')

    @property
    def starship(self):
        return self.metadata['starship']

    @property
    def coupler(self):
        return self.metadata['coupler']

    @property
    def output(self):
        return self.metadata.get('output', 'primary')

    @property
    def gain(self):
        return self.metadata.get('gain')

    @property
    def starship_channel(self):
        return self.metadata.get('starship_channel', '')

    def load_recording(self):
        return InearCalibration(self.filename)

    def load(self):
        index_col = ['hw_ao_chirp_level', 'frequency']
        sens = pd.read_csv(self.filename / 'chirp_sens.csv', index_col=index_col)
        level = int(sens.index.unique('hw_ao_chirp_level').max())
        s = sens.loc[level]
        attrs ={
            'calibration_file': str(self.filename),
            'name': self.name,
            'string': self.to_string(),
            'class': self.qualname,
            'level': level,
        }
        return InterpCalibration(s.index.values, s['norm_spl'].values,
                                 reference='SPL', attrs=attrs)


class CFTSInEarLoader(CFTSBaseLoader):
    '''
    Groups by folder, same as every other CFTS loader (see
    CFTSBaseLoader._walk_objects) -- an earlier version of this class
    overrode _walk_objects to group by the ``starship`` metadata field
    instead, so a calibration's tree position always tracked its device
    regardless of where it was filed. That made inear the only plugin
    where a lab couldn't reorganize the tree independently of device
    (every other plugin's target-folder picker can file a calibration
    anywhere; inear's REPARENT_KEY-driven migration would still put it
    back under its device folder). Reverted for consistency --
    CFTSInEarCalibration.starship (surfaced as the tree's own "Device"
    column) is what to trust for the actual device now, same as
    starship/speaker/microphone_generic/input_amplifier's own Device
    columns.
    '''
    subfolder = 'inear'
    cal_class = CFTSInEarCalibration


################################################################################
# Thevenin source calibration management
################################################################################
class Thevenin(CalibratedObject):
    pass


class CFTSTheveninCalibration(CFTSFileCalibration):
    '''
    A starship's Thevenin source, fitted by the Thevenin Calibration
    workspace from recordings in calibration tubes.

    The calibration is a session folder,
    ``thevenin/<starship>/<YYYYMMDD-HHMMSS>``, holding the source
    (``thevenin.csv`` and ``thevenin.json``, see
    `cftscal.thevenin.TheveninSource.save`), ``metadata.json``, and the
    tube recordings it was fitted from under ``tubes/<coupler>/``.
    '''

    REQUIRED_METADATA = CFTSFileCalibration.REQUIRED_METADATA + (
        'starship', 'tube_set',
    )

    @property
    def starship(self):
        return self.metadata['starship']

    @property
    def tube_set(self):
        return self.metadata['tube_set']

    @property
    def output(self):
        return self.metadata.get('output', 'primary')

    @property
    def gain(self):
        return self.metadata.get('gain')

    @property
    def starship_channel(self):
        return self.metadata.get('starship_channel', '')

    @property
    def temperature(self):
        return self.metadata.get('temperature')

    @property
    def accuracy(self):
        '''
        dict
            Accuracy of the fit (see
            `cftscal.thevenin.TheveninSource.accuracy`), or an empty dict
            if it was not saved.
        '''
        return self.metadata.get('accuracy', {})

    def load(self):
        '''
        Returns
        -------
        cftscal.thevenin.TheveninSource
            The fitted source.
        '''
        from cftscal.thevenin import TheveninSource
        return TheveninSource.load(self.filename)


class CFTSTheveninLoader(CFTSBaseLoader):
    '''
    Lists the sessions of the Thevenin Calibration workspace that were
    accepted, i.e. that have a ``thevenin.json``. A session closed before
    then has only tube recordings, each with its own ``metadata.json``,
    and is not a calibration.
    '''
    subfolder = 'thevenin'
    cal_class = CFTSTheveninCalibration

    def _calibration_paths(self):
        for source_file in self.base_path.rglob('thevenin.json'):
            yield source_file.parent


################################################################################
# Basic cal registration
################################################################################
# Only measurement microphones
measurement_microphone_manager = CalibrationManager(MeasurementMicrophone)
measurement_microphone_manager.register('cftscal.objects.CFTSMeasurementMicrophoneLoader')

# Only generic microphones
generic_microphone_manager = CalibrationManager(GenericMicrophone)
generic_microphone_manager.register('cftscal.objects.CFTSGenericMicrophoneLoader')

# All microphones
microphone_manager = CalibrationManager(GenericMicrophone)
microphone_manager.register('cftscal.objects.CFTSGenericMicrophoneLoader')
microphone_manager.register('cftscal.objects.CFTSMeasurementMicrophoneLoader')

# All inputs including passthrough inputs. Kept as the base
# SensorReference class's default resolution target (see
# cftscal/plugins/settings.py); input_recording itself picks a
# calibration type first via MultiTypeSensorReference, then resolves
# through that type's own single-type manager below -- not this one.
input_manager = CalibrationManager(Input)
input_manager.register('cftscal.objects.CFTSGenericMicrophoneLoader')
input_manager.register('cftscal.objects.CFTSMeasurementMicrophoneLoader')
input_manager.register('cftscal.objects.UnityInputCalibrationLoader')

# Single-loader manager so Unity fits the same "one manager per
# calibration type" shape MultiTypeSensorReference expects, alongside
# measurement_microphone_manager/generic_microphone_manager/
# starship_manager.
unity_manager = CalibrationManager(Input)
unity_manager.register('cftscal.objects.UnityInputCalibrationLoader')

# All outputs. Eventually we may add more outputs and/or incorporate some sort
# of passthrough output (e.g., unity/attenuation).
output_manager = CalibrationManager(Output)
output_manager.register('cftscal.objects.CFTSSpeakerLoader')

speaker_manager = CalibrationManager(Speaker)
speaker_manager.register('cftscal.objects.CFTSSpeakerLoader')

# The following items need to be examined to see if they should subclass Input/Output
input_amplifier_manager = CalibrationManager(InputAmplifier)
input_amplifier_manager.register('cftscal.objects.CFTSInputAmplifierLoader')

input_recording_manager = CalibrationManager(InputRecording)
input_recording_manager.register('cftscal.objects.CFTSInputRecordingLoader')
input_recording_manager.register('cftscal.objects.MatInputRecordingLoader')

play_record_manager = CalibrationManager(InputRecording)
play_record_manager.register('cftscal.objects.CFTSPlayRecordLoader')

inear_manager = CalibrationManager(InEar)
inear_manager.register('cftscal.objects.CFTSInEarLoader')

thevenin_manager = CalibrationManager(Thevenin)
thevenin_manager.register('cftscal.objects.CFTSTheveninLoader')

starship_manager = CalibrationManager(Starship)
starship_manager.register('cftscal.objects.EPLStarshipLoader')
starship_manager.register('cftscal.objects.CFTSStarshipLoader')


def show_objects(show_calibrations):

    def printer(d):
        for loader in d.loaders:
            print(f'  - {loader.label}')
            for name in sorted(d.list_names(loader.label)):
                print(f'    . {name}')
                if show_calibrations:
                    o = d.get_object(name)
                    for calibration in o.list_calibrations():
                        print(f'        {calibration}')

    print('Looking for calibrated objects')

    print('* Input Recordings')
    printer(input_recording_manager)

    print('* Play and Record recordings')
    printer(play_record_manager)

    print('* Starships')
    printer(starship_manager)

    print('* Measurement Microphones')
    printer(measurement_microphone_manager)

    print('* Generic Microphones')
    printer(generic_microphone_manager)

    print('* Inear')
    printer(inear_manager)

    print('* Thevenin')
    printer(thevenin_manager)

    print('* Speaker')
    printer(speaker_manager)


if __name__ == '__main__':
    from argparse import ArgumentParser
    parser = ArgumentParser()
    parser.add_argument('--show-calibrations', action='store_true')
    args = parser.parse_args()
    show_objects(args.show_calibrations)
