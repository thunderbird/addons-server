import codecs
import hashlib
import json
import mimetypes
import os
import stat
import shutil
import tempfile

from collections import OrderedDict
from datetime import timedelta

from django.conf import settings
from django.core.files.storage import default_storage as storage
from django.template.defaultfilters import filesizeformat
from django.utils.encoding import force_bytes, force_text
from django.utils.translation import gettext

import olympia.core.logger

from olympia import amo
from olympia.amo.urlresolvers import reverse
from olympia.amo.utils import rm_local_tmp_dir
from olympia.lib.cache import Message
from olympia.files.utils import (
    atomic_lock, extract_zip, get_all_files, get_sha256)

task_log = olympia.core.logger.getLogger('z.task')

# Detect denied files based on their extension.
denied_extensions = (
    'dll', 'exe', 'dylib', 'so', 'class', 'swf')

denied_magic_numbers = (
    b'MZ',  # EXE/DLL
    b'ZM',  # Alternative for EXE/DLL
    b'\x7fELF',  # UNIX ELF
    b'\xca\xfe\xba\xbe',  # Java + Mach-O (dylib)
    b'\xca\xfe\xd0\x0d',  # Java (packed)
    b'\xfe\xed\xfa\xce',  # Mach-O
    b'FWS',  # Uncompressed SWF
    b'CWS',  # ZLIB compressed SWF
)

# Leave time for flufl.lock's 10-second clock allowance before task expiry.
ARCHIVE_LOCK_LIFETIME = 280
EXTRACTED_ARCHIVE_LIFETIME = timedelta(days=7)

SYNTAX_HIGHLIGHTER_ALIAS_MAPPING = {
    'xul': 'xml',
    'rdf': 'xml',
    'jsm': 'js',
    'json': 'js',
    'htm': 'html'
}

# See settings.MINIFY_BUNDLES['js']['zamboni/files'] for more details
# as to which brushes we support.
SYNTAX_HIGHLIGHTER_SUPPORTED_LANGUAGES = frozenset([
    'css', 'html', 'java', 'javascript', 'js', 'jscript',
    'plain', 'text', 'xml', 'xhtml', 'xlst',
])


def extracted_archive_root():
    return os.path.join(settings.TMP_PATH, 'reviewer_archives')


def archive_lock(file_id):
    return atomic_lock(settings.TMP_PATH, 'file-viewer-%s' % file_id,
                       lifetime=ARCHIVE_LOCK_LIFETIME)


class FileViewer(object):
    """
    Provide access to a storage-managed file by copying it locally and
    extracting info from it. `src` is a storage-managed path and `dest` is a
    local temp path.
    """

    def __init__(self, file_obj):
        self.file = file_obj
        self.addon = self.file.version.addon
        self.src = file_obj.current_file_path
        # A replacement or signed archive can change bytes under the same ID.
        digest = hashlib.sha256(force_bytes(file_obj.hash or '')).hexdigest()
        self.archive_key = '{}-{}'.format(file_obj.pk, digest)
        self.cache_dir = os.path.join(extracted_archive_root(), self.archive_key)
        self.dest = os.path.join(self.cache_dir, 'contents')
        self.index_path = os.path.join(self.cache_dir, 'index.json')
        self._files, self.selected = None, None

    def __str__(self):
        return str(self.file.id)

    def extract(self):
        """
        Will make all the directories and extract the files.
        Raises error on nasty files.

        :returns: `True` if successfully extracted,
                  `False` in case of an existing lock.
        """
        with archive_lock(self.file.pk) as lock_attained:
            if lock_attained:
                if self.is_extracted():
                    task_log.warning(
                        'cleaning up %s as there were files lying around'
                        % self.dest)
                    self.cleanup()

                self._extract_to_cache()

        return lock_attained

    def is_prepared(self):
        return self.is_extracted() and os.path.isfile(self.index_path)

    def load_index(self):
        """Load prepared metadata without walking or hashing the archive."""
        if self._files is None:
            if not self.is_extracted():
                return False
            try:
                with open(self.index_path, encoding='utf-8') as index:
                    self._files = json.load(index, object_pairs_hook=OrderedDict)
            except FileNotFoundError:
                return False
            for path, entry in self._files.items():
                entry['full'] = os.path.join(self.dest, path)
        return True

    def prepare(self):
        """Extract and index under the same lock before signalling readiness."""
        with archive_lock(self.file.pk) as acquired:
            if not acquired:
                return False
            if self.is_prepared():
                return True
            if not self.is_extracted():
                self._extract_to_cache()
            files = self._get_files()
            for entry in files.values():
                del entry['full']
            with tempfile.NamedTemporaryFile(
                    mode='w', encoding='utf-8', dir=self.cache_dir,
                    delete=False) as index:
                temporary_index = index.name
                try:
                    json.dump(files, index)
                    os.fchmod(index.fileno(), 0o640)
                    index.close()
                    os.replace(temporary_index, self.index_path)
                finally:
                    if os.path.exists(temporary_index):
                        os.unlink(temporary_index)
            return True

    def preparation_message(self):
        return Message('file-viewer:{}'.format(self.archive_key))

    def report_preparation_error(self, exc):
        error = gettext('There was an error accessing file %s.') % self
        if settings.DEBUG:
            error = '{} {}'.format(error, exc)
        self.preparation_message().save(error)
        task_log.exception('Error preparing archive %s', self)

    def _extract_to_cache(self):
        os.makedirs(self.cache_dir, exist_ok=True)
        is_xml = self.is_search_engine() and self.src.endswith('.xml')
        if is_xml:
            extracted = tempfile.mkdtemp(dir=self.cache_dir)
        else:
            extracted = extract_zip(self.src, temp_dir=self.cache_dir)
        try:
            if is_xml:
                path = os.path.join(extracted, self.file.filename)
                with storage.open(self.src, 'rb') as source:
                    with open(path, 'wb') as target:
                        shutil.copyfileobj(source, target)
            # Both directories are on the shared volume. Publish the entire
            # tree at once so other workers only see complete extractions.
            os.chmod(extracted, 0o755)
            os.rename(extracted, self.dest)
        finally:
            if os.path.exists(extracted):
                rm_local_tmp_dir(extracted)

    def cleanup(self):
        self._files = None
        if os.path.isdir(self.cache_dir):
            rm_local_tmp_dir(self.cache_dir)

    def is_search_engine(self):
        """Is our file for a search engine?"""
        return self.file.version.addon.type == amo.ADDON_SEARCH

    def is_extracted(self):
        """If the file has been extracted or not."""
        return os.path.exists(self.dest)

    def _is_binary(self, mimetype, path, header=b''):
        """Uses the filename to see if the file can be shown in HTML or not."""
        # Re-use the denied data from amo-validator to spot binaries.
        ext = os.path.splitext(path)[1][1:]
        if ext in denied_extensions:
            return True

        if header.startswith(denied_magic_numbers):
            return True

        if mimetype:
            major, minor = mimetype.split('/')
            if major == 'image':
                return 'image'  # Mark that the file is binary, but an image.

        return False

    def read_file(self, allow_empty=False):
        """
        Reads the file. Imposes a file limit and tries to cope with
        UTF-8 and UTF-16 files appropriately. Return file contents and
        a list of error messages.
        """
        try:
            file_data = self._read_file(allow_empty)
            return file_data
        except (IOError, OSError):
            self.selected['msg'] = gettext('That file no longer exists.')
            return ''

    def _read_file(self, allow_empty=False):
        if not self.selected and allow_empty:
            return ''
        assert self.selected, 'Please select a file'
        if self.selected['size'] > settings.FILE_VIEWER_SIZE_LIMIT:
            # L10n: {0} is the file size limit of the file viewer.
            msg = gettext('File size is over the limit of {0}.').format(
                filesizeformat(settings.FILE_VIEWER_SIZE_LIMIT))
            self.selected['msg'] = msg
            return ''

        with storage.open(self.selected['full'], 'rb') as opened:
            cont = opened.read()
            codec = 'utf-16' if cont.startswith(codecs.BOM_UTF16) else 'utf-8'
            try:
                return cont.decode(codec)
            except UnicodeDecodeError:
                cont = cont.decode(codec, 'ignore')
                # L10n: {0} is the filename.
                self.selected['msg'] = (
                    gettext('Problems decoding {0}.').format(codec))
                return cont

    def select(self, file_):
        self.selected = self.get_files().get(file_)

    def is_binary(self):
        if self.selected:
            binary = self.selected['binary']
            if binary and (binary != 'image'):
                self.selected['msg'] = gettext(
                    'This file is not viewable online. Please download the '
                    'file to view the contents.')
            return binary

    def is_directory(self):
        if self.selected:
            if self.selected['directory']:
                self.selected['msg'] = gettext('This file is a directory.')
            return self.selected['directory']

    def get_default(self, key=None):
        """Gets the default file and copes with search engines."""
        if key:
            return key

        files = self.get_files()
        for manifest in ('install.rdf', 'manifest.json', 'package.json'):
            if manifest in files:
                return manifest
        return list(files.keys())[0] if files else None

    def get_files(self):
        """
        Returns an OrderedDict, ordered by the filename of all the files in the
        addon-file. Full of all the useful information you'll need to serve
        this file, build templates etc.
        """
        if not self.load_index():
            if not self.is_extracted():
                return OrderedDict()
            self._files = self._get_files()
        return self._files

    def truncate(self, filename, pre_length=15,
                 post_length=10, ellipsis=u'..'):
        """
        Truncates a filename so that
           somelongfilename.htm
        becomes:
           some...htm
        as it truncates around the extension.
        """
        root, ext = os.path.splitext(filename)
        if len(root) > pre_length:
            root = root[:pre_length] + ellipsis
        if len(ext) > post_length:
            ext = ext[:post_length] + ellipsis
        return root + ext

    def get_syntax(self, filename):
        """
        Converts a filename into a syntax for the syntax highlighter, with
        some modifications for specific common mozilla files.
        The list of syntaxes is from:
        http://alexgorbatchev.com/SyntaxHighlighter/manual/brushes/
        """
        if filename:
            short = os.path.splitext(filename)[1][1:]
            short = SYNTAX_HIGHLIGHTER_ALIAS_MAPPING.get(short, short)

            if short in SYNTAX_HIGHLIGHTER_SUPPORTED_LANGUAGES:
                return short
        return 'plain'

    def _get_files(self, locale=None):
        result = OrderedDict()

        for path in get_all_files(self.dest):
            path = force_text(path, errors='replace')
            filename = os.path.basename(path)
            short = path[len(self.dest) + 1:]
            mime, encoding = mimetypes.guess_type(filename)
            info = os.stat(path)
            directory = stat.S_ISDIR(info.st_mode)
            header = b''

            if not directory:
                with open(path, 'rb') as fobj:
                    header = fobj.read(4)
                    fobj.seek(0)
                    sha256 = get_sha256(fobj)
            else:
                sha256 = ''

            result[short] = {
                'id': self.file.id,
                'binary': self._is_binary(mime, path, header),
                'depth': short.count(os.sep),
                'directory': directory,
                'filename': filename,
                'full': path,
                'sha256': sha256,
                'mimetype': mime or 'application/octet-stream',
                'syntax': self.get_syntax(filename),
                'modified': info[stat.ST_MTIME],
                'short': short,
                'size': info.st_size,
                'truncated': self.truncate(filename),
                'version': self.file.version.version,
            }

        return result

class DiffHelper(object):

    def __init__(self, left, right):
        self.left = FileViewer(left)
        self.right = FileViewer(right)
        self.addon = self.left.addon
        self.key = None

    def __str__(self):
        return '%s:%s' % (self.left, self.right)

    def extract(self):
        self.left.extract(), self.right.extract()

    def cleanup(self):
        self.left.cleanup(), self.right.cleanup()

    def is_extracted(self):
        return self.left.is_extracted() and self.right.is_extracted()

    def load_index(self):
        return self.left.load_index() and self.right.load_index()

    def get_url(self, short):
        return reverse('files.compare',
                       args=[self.left.file.id, self.right.file.id,
                             'file', short])

    def get_files(self):
        """
        Get the files from the primary and:
        - remap any diffable ones to the compare url as opposed to the other
        - highlight any diffs
        """
        left_files = self.left.get_files()
        right_files = self.right.get_files()
        different = []
        for key, file in left_files.items():
            file['url'] = self.get_url(file['short'])
            diff = file['sha256'] != right_files.get(key, {}).get('sha256')
            file['diff'] = diff
            if diff:
                different.append(file)

        # Now mark every directory above each different file as different.
        for diff in different:
            for depth in range(diff['depth']):
                key = '/'.join(diff['short'].split('/')[:depth + 1])
                if key in left_files:
                    left_files[key]['diff'] = True

        return left_files

    def get_deleted_files(self):
        """
        Get files that exist in right, but not in left. These
        are files that have been deleted between the two versions.
        Every element will be marked as a diff.
        """
        different = OrderedDict()
        if self.right.is_search_engine():
            return different

        def keep(path):
            if path not in different:
                copy = dict(right_files[path])
                copy.update({'url': self.get_url(file['short']), 'diff': True})
                different[path] = copy

        left_files = self.left.get_files()
        right_files = self.right.get_files()
        for key, file in right_files.items():
            if key not in left_files:
                # Make sure we have all the parent directories of
                # deleted files.
                dir = key
                while os.path.dirname(dir):
                    dir = os.path.dirname(dir)
                    keep(dir)

                keep(key)

        return different

    def read_file(self):
        """Reads both selected files."""
        return [self.left.read_file(allow_empty=True),
                self.right.read_file(allow_empty=True)]

    def select(self, key):
        """
        Select a file and adds the file object to self.one and self.two
        for later fetching. Does special work for search engines.
        """
        self.key = key
        self.left.select(key)
        if key and self.right.is_search_engine():
            # There's only one file in a search engine.
            key = self.right.get_default()

        self.right.select(key)
        return self.left.selected and self.right.selected

    def is_binary(self):
        """Tells you if both selected files are binary."""
        return (self.left.is_binary() or
                self.right.is_binary())

    def is_diffable(self):
        """Tells you if the selected files are diffable."""
        if not self.left.selected and not self.right.selected:
            return False

        for obj in [self.left, self.right]:
            if obj.is_binary():
                return False
            if obj.is_directory():
                return False
        return True
