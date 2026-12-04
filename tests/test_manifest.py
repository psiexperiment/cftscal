'''
Tests for the plugin-loading logic in :mod:`cftscal.plugins.manifest`.

Focus on ``_CalibrationPluginManifest._get_available``'s two ways a
plugin can be considered available: hardware detection via
``settings_config`` probes (the original behavior), and a plugin's id
being force-enabled via ``WorkspaceSettings.enabled_plugins`` (the
settings-driven replacement for the removed ``--load-all`` CLI flag).
Also covers ``rank``, which keeps the Workspace menu's plugin order
matching ``TO_REGISTER`` regardless of registration timing.
'''
import enaml
with enaml.imports():
    from cftscal.plugins.manifest import (
        CalibrationPluginManifest, TO_REGISTER, _CalibrationPluginManifest,
    )


def _make_manifest(plugin_id, hardware_available):
    return _CalibrationPluginManifest(
        id=plugin_id,
        settings_config={'probe': lambda raise_error=True: hardware_available},
    )


class TestCalibrationPluginManifestAvailable:

    def test_available_when_hardware_probe_succeeds(self):
        manifest = _make_manifest('some-plugin', hardware_available=True)
        assert manifest.available is True

    def test_unavailable_when_hardware_probe_fails(self):
        manifest = _make_manifest('some-plugin', hardware_available=False)
        assert manifest.available is False

    def test_enabled_plugins_forces_availability(self, monkeypatch):
        # Even though the hardware probe fails, this plugin's id is
        # force-enabled in WorkspaceSettings -- e.g. a review-only
        # machine without the matching hardware.
        class _FakeSettings:
            enabled_plugins = ['forced-plugin']

        monkeypatch.setattr(
            'cftscal.plugins.manifest.WorkspaceSettings',
            lambda: _FakeSettings(),
        )

        forced = _make_manifest('forced-plugin', hardware_available=False)
        other = _make_manifest('other-plugin', hardware_available=False)

        assert forced.available is True
        assert other.available is False


class TestCalibrationPluginManifestRank:
    '''
    Every plugin's ActionItem-contributing Extension defaults to the
    same rank (0), so without an explicit rank, enaml.workbench.ui
    breaks ties by registration order -- which can silently drift from
    TO_REGISTER's order (e.g. reload_plugins() may register a plugin
    later than others after a settings change). ``rank`` (set by
    main.py/reload_plugins() from each plugin's TO_REGISTER position)
    fixes the Workspace menu's order deterministically.
    '''

    def _actions_extension(self, manifest):
        return next(
            e for e in manifest.children
            if getattr(e, 'id', '') == manifest.id + '.actions'
        )

    def test_rank_propagates_to_actions_extension(self):
        manifest = CalibrationPluginManifest(id='some-plugin', rank=3)
        assert self._actions_extension(manifest).rank == 3

    def test_default_rank_is_zero(self):
        manifest = CalibrationPluginManifest(id='some-plugin')
        assert self._actions_extension(manifest).rank == 0

    def test_ranks_match_to_register_order_for_every_real_plugin(self):
        # Mirrors exactly how main.py/reload_plugins() construct each
        # plugin -- rank=i from enumerate(TO_REGISTER) -- and confirms
        # it reaches the Extension for every real plugin module, not
        # just a synthetic one.
        import importlib
        with enaml.imports():
            for i, (module_name, class_name) in enumerate(TO_REGISTER):
                module = importlib.import_module(module_name)
                instance = getattr(module, class_name)(rank=i)
                assert self._actions_extension(instance).rank == i


class TestPluginInfoRequirements:
    '''
    Workspace Settings shows, in a popup beside each plugin, what it
    needs to load by itself. The text comes from the same settings_config probes that
    ``available`` checks.
    '''

    def test_every_plugin_explains_its_requirements(self, monkeypatch):
        from cftscal import util
        from psi.application import initialize_io_manifest
        manifest = initialize_io_manifest('cftscal.io.dummy_fireface.IOManifest')
        monkeypatch.setattr(util, 'IO_MANIFEST', manifest)

        with enaml.imports():
            from cftscal.plugins.manifest import list_plugin_info
        info = list_plugin_info()
        assert len(info) == len(TO_REGISTER)
        for plugin in info:
            assert plugin['requirements'], plugin['id']
            for description, found in plugin['requirements']:
                # A probe describe_requirement doesn't know falls back to
                # naming the function, which means nothing to a user.
                assert not description.startswith('hardware found by'), \
                    (plugin['id'], description)
                # The test rig declares every channel cftscal looks for.
                assert found, (plugin['id'], description)

    def test_requirements_text(self):
        with enaml.imports():
            from cftscal.plugins.workspace_view import requirements_text
        text = requirements_text([('at least one analog input channel', True),
                                  ('a starship\nstarship_<ID>_primary', False)])
        assert 'Loads automatically' in text
        # The mark is the bullet, in a column of its own.
        assert '<tr><td>✓</td><td>at least one analog input channel' \
            '</td></tr>' in text
        # Escaped, or Qt would take <ID> for a tag and drop it, and line
        # breaks kept.
        assert '<tr><td>✗</td><td>a starship<br>' \
            'starship_&lt;ID&gt;_primary</td></tr>' in text
        assert requirements_text([]) == 'Always loads.'

    def test_requirements_popup(self):
        with enaml.imports():
            from cftscal.plugins.workspace_view import RequirementsPopup
        popup = RequirementsPopup(
            requirements=[('at least one analog input channel', False)])
        popup.initialize()
        label = popup.children[0].children[0]
        assert '✗' in label.text
