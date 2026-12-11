# -*- coding: utf-8 -*-
from io import StringIO
import os

from django.conf import settings
from django.core.management import call_command

import mock
import pytest

from olympia import amo
from olympia.amo.tests import addon_factory, TestCase
from olympia.addons.models import Addon
from olympia.applications.models import AppVersion
from olympia.files.models import File, WebextPermission
from olympia.files.tests.test_models import UploadTest
from olympia.files.utils import parse_addon
from olympia.versions.models import Version
from olympia.users.models import UserProfile


class TestWebextExtractPermissions(UploadTest):
    def setUp(self):
        super(TestWebextExtractPermissions, self).setUp()
        for version in ('3.0', '3.6', '3.6.*', '4.0b6'):
            AppVersion(application=amo.FIREFOX.id, version=version).save()
        for version in ('60.0', '60.*', '*'):
            AppVersion(application=amo.THUNDERBIRD.id, version=version).save()
        self.platform = amo.PLATFORM_ALL.id
        self.addon = Addon.objects.create(guid='guid@jetpack',
                                          type=amo.ADDON_EXTENSION,
                                          name='xxx')
        self.version = Version.objects.create(addon=self.addon)
        UserProfile.objects.create(pk=settings.TASK_USER_ID)

    def test_extract(self):
        upload = self.get_upload('webextension_with_id.xpi')
        parsed_data = parse_addon(upload, user=mock.Mock())
        # Remove the permissions from the parsed data so they aren't added.
        pdata_permissions = parsed_data.pop('permissions')
        pdata_cscript = parsed_data.pop('content_scripts')
        file_ = File.from_upload(upload, self.version, self.platform,
                                 parsed_data=parsed_data)
        assert WebextPermission.objects.count() == 0
        assert file_.webext_permissions_list == []

        call_command('extract_permissions')

        file_ = File.objects.get(id=file_.id)
        assert WebextPermission.objects.get(file=file_)
        permissions_list = file_.webext_permissions_list
        assert len(permissions_list) == 8
        assert permissions_list == [
            # first 5 are 'permissions'
            u'http://*/*', u'https://*/*', 'bookmarks', 'made up permission',
            'https://google.com/',
            # last 3 are 'content_scripts' matches we treat the same
            '*://*.mozilla.org/*', '*://*.mozilla.com/*',
            'https://*.mozillians.org/*']
        assert permissions_list[0:5] == pdata_permissions
        assert permissions_list[5:8] == [x for y in [
            cs['matches'] for cs in pdata_cscript] for x in y]

    def test_force_extract(self):
        upload = self.get_upload('webextension_with_id.xpi')
        parsed_data = parse_addon(upload, user=mock.Mock())
        # change the permissions so we can tell they've been re-parsed.
        parsed_data['permissions'].pop()
        file_ = File.from_upload(upload, self.version, self.platform,
                                 parsed_data=parsed_data)
        assert WebextPermission.objects.count() == 1
        assert len(file_.webext_permissions_list) == 7

        call_command('extract_permissions', force=True)

        file_ = File.objects.get(id=file_.id)
        assert WebextPermission.objects.get(file=file_)
        assert len(file_.webext_permissions_list) == 8


class TestBackfillExperimentFlags(TestCase):
    def make_file(self, filename, **fields):
        addon = addon_factory(
            version_kw={'application': amo.THUNDERBIRD.id},
            file_kw=dict(fields, filename=filename, is_webextension=True))
        file_ = addon.current_version.current_file
        file_.update(hash=file_.generate_hash())
        return file_

    @mock.patch('olympia.files.management.commands.backfill_experiment_flags.index_addons.delay')
    def test_unreadable_manifests_do_not_stop_repairs(self, reindex):
        unsupported = self.make_file('webextension.xpi')
        path = unsupported.current_file_path
        unsupported.update(filename='unsupported.txt')
        os.rename(path, unsupported.current_file_path)
        corrupt = self.make_file('webextension.xpi')
        with open(corrupt.current_file_path, 'wb') as archive:
            archive.write(b'Incomplete archive')
        corrupt.update(hash=corrupt.generate_hash())
        experiment = self.make_file('experiment_inside_webextension.xpi')
        reindex.reset_mock()

        stderr = StringIO()
        call_command('backfill_experiment_flags', apply=True, stderr=stderr)
        for file_ in (unsupported, corrupt):
            assert 'Skipped file {}:'.format(file_.pk) in stderr.getvalue()
            assert not file_.reload().is_experiment
        assert experiment.reload().strict_compatibility
        reindex.assert_called_once_with([experiment.version.addon_id])

    @mock.patch('olympia.files.management.commands.backfill_experiment_flags.index_addons.delay')
    def test_verified_repairs_and_rerun(self, reindex):
        theme = self.make_file('theme_experiment_inside_webextension.xpi')
        # Historical versions can be missing their application compatibility row.
        theme.version.apps.all().delete()
        api = self.make_file('experiment_inside_webextension.xpi', is_experiment=True)
        ordinary = self.make_file('webextension.xpi')
        mismatch = self.make_file('theme_experiment_inside_webextension.xpi')
        mismatch.update(hash='sha256:incorrect')
        reindex.reset_mock()  # Add-on creation also schedules indexing.

        stdout, stderr = StringIO(), StringIO()
        call_command('backfill_experiment_flags', stdout=stdout, stderr=stderr)
        assert 'Skipped file {}:'.format(mismatch.pk) in stderr.getvalue()
        assert 'File {} (add-on {}):'.format(theme.pk, theme.version.addon_id) in stdout.getvalue()
        assert ('2 experiment files (1 missing is_experiment, 2 missing strict_compatibility), '
                'updated 0, skipped 1') in stdout.getvalue()
        assert not theme.reload().is_experiment
        assert not api.reload().strict_compatibility
        reindex.assert_not_called()

        reindex.side_effect = RuntimeError('broker unavailable')
        with pytest.raises(RuntimeError, match='broker unavailable'):
            call_command('backfill_experiment_flags', apply=True, stderr=stderr)
        for file_ in (theme, api):
            file_.reload()
            assert file_.is_experiment and file_.strict_compatibility
        for file_ in (ordinary, mismatch):
            file_.reload()
            assert not file_.is_experiment and not file_.strict_compatibility
        reindex.reset_mock()
        reindex.side_effect = None
        stdout = StringIO()
        call_command('backfill_experiment_flags', apply=True, stdout=stdout, stderr=stderr)
        assert 'updated 0' in stdout.getvalue()
        reindex.assert_called_once_with(sorted([theme.version.addon_id, api.version.addon_id]))
