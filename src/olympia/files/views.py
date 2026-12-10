from django import http, shortcuts
from django.db.transaction import non_atomic_requests
from django.utils.translation import gettext
from django.views.decorators.cache import cache_control, never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import condition

import olympia.core.logger

from olympia.access import acl
from olympia.lib.cache import Token
from olympia.amo.decorators import json_view
from olympia.amo.urlresolvers import reverse
from olympia.amo.utils import HttpResponseSendFile, render, urlparams
from olympia.files.decorators import (
    compare_file_view, etag, file_view, file_view_token, last_modified)
from olympia.files.tasks import queue_file_viewer

from . import forms


log = olympia.core.logger.getLogger('z.addons')


def setup_viewer(request, file_obj, ready):
    addon = file_obj.version.addon
    data = {
        'file': file_obj,
        'version': file_obj.version,
        'addon': addon,
        'status': ready,
        'selected': {},
        'validate_url': ''
    }
    is_user_a_reviewer = acl.is_reviewer(request, addon)

    if (is_user_a_reviewer or acl.check_addon_ownership(
            request, addon, dev=True, ignore_disabled=True)):

        data['validate_url'] = reverse('devhub.json_file_validation',
                                       args=[addon.slug, file_obj.id])
        data['automated_signing'] = file_obj.automated_signing

        if ready and file_obj.has_been_validated:
            data['validation_data'] = file_obj.validation.processed_validation

    if is_user_a_reviewer:
        data['file_link'] = {
            'text': gettext('Back to review'),
            'url': reverse('reviewers.review', args=[addon.slug])
        }
    else:
        data['file_link'] = {
            'text': gettext('Back to add-on'),
            'url': reverse('addons.detail', args=[addon.pk])
        }
    return data


@never_cache
@json_view
@file_view
@non_atomic_requests
def poll(request, viewer):
    ready = viewer.is_prepared()
    return {'status': ready,
            'msg': [] if ready else [viewer.preparation_message().get()]}


def check_compare_form(request, form):
    if request.method == 'POST':
        if form.is_valid():
            left = form.cleaned_data['left']
            right = form.cleaned_data.get('right')
            if right:
                url = reverse('files.compare', args=[left, right])
            else:
                url = reverse('files.list', args=[left])
        else:
            url = request.path
        return shortcuts.redirect(url)


def comparison_form(request, left, right=None):
    return forms.FileCompareForm(request.POST or None, addon=left.addon,
                                 initial={'left': left.file, 'right': right},
                                 request=request)


def prepare_viewer_page(*viewers):
    missing = [viewer for viewer in viewers if not viewer.load_index()]
    error = None
    for viewer in missing:
        if not queue_file_viewer(viewer):
            error = gettext('File preparation is temporarily unavailable.')
    return all(viewer.load_index() for viewer in missing), error


def render_viewer(request, data, type):
    if type == 'fragment':
        response = (render(request, 'files/content.html', data) if data['status']
                    else http.HttpResponse(status=202))
    else:
        response = render(request, 'files/viewer.html', data)
    if not data['status']:
        response['Cache-Control'] = 'no-store'
    return response


@csrf_exempt
@cache_control(private=True, no_cache=True)
@file_view
@non_atomic_requests
@condition(etag_func=etag, last_modified_func=last_modified)
def browse(request, viewer, key=None, type='file'):
    if request.method == 'POST':
        return check_compare_form(request, comparison_form(request, viewer))

    ready, error = prepare_viewer_page(viewer)
    data = setup_viewer(request, viewer.file, ready)
    data['preparation_error'] = error
    data['viewer'] = viewer
    data['poll_url'] = reverse('files.poll', args=[viewer.file.id])

    if ready:
        data['form'] = comparison_form(request, viewer)
        data['files'] = viewer.get_files()
        key = viewer.get_default(key)
        if key not in data['files']:
            raise http.Http404

        viewer.select(key)
        data['key'] = key
        if (not viewer.is_directory() and not viewer.is_binary()):
            data['content'] = viewer.read_file()

    return render_viewer(request, data, type)


@never_cache
@compare_file_view
@json_view
@non_atomic_requests
def compare_poll(request, diff):
    missing = [viewer for viewer in (diff.left, diff.right)
               if not viewer.is_prepared()]
    return {'status': not missing,
            'msg': [viewer.preparation_message().get() for viewer in missing]}


@csrf_exempt
@cache_control(private=True, no_cache=True)
@compare_file_view
@condition(etag_func=etag, last_modified_func=last_modified)
@non_atomic_requests
def compare(request, diff, key=None, type='file'):
    if request.method == 'POST':
        return check_compare_form(request, comparison_form(
            request, diff.left, diff.right.file))

    ready, error = prepare_viewer_page(diff.left, diff.right)
    data = setup_viewer(request, diff.left.file, ready)
    data['preparation_error'] = error
    data['diff'] = diff
    data['poll_url'] = reverse('files.compare.poll',
                               args=[diff.left.file.id,
                                     diff.right.file.id])
    if ready:
        data['form'] = comparison_form(request, diff.left, diff.right.file)
        data['files'] = diff.get_files()
        data['files_deleted'] = diff.get_deleted_files()
        key = diff.left.get_default(key)
        if key not in data['files'] and key not in data['files_deleted']:
            raise http.Http404

        diff.select(key)
        data['key'] = key
        if diff.is_diffable():
            data['left'], data['right'] = diff.read_file()

    return render_viewer(request, data, type)


@file_view
@non_atomic_requests
def redirect(request, viewer, key):
    if not viewer.is_prepared():
        return shortcuts.redirect(reverse('files.list', args=[viewer, 'file', key]))
    new = Token(data=[viewer.file.id, key])
    new.save()
    url = reverse('files.serve', args=[viewer, key])
    url = urlparams(url, token=new.token)
    return http.HttpResponseRedirect(url)


@never_cache
@file_view_token
@non_atomic_requests
def serve(request, viewer, key):
    """
    This is to serve files off of st.a.m.o, not standard a.m.o. For this we
    use token based authentication.
    """
    if not viewer.load_index():
        raise http.Http404
    files = viewer.get_files()
    obj = files.get(key)
    if not obj:
        log.warning("Couldn't find %s in archive %s", key, viewer.file.id)
        raise http.Http404
    return HttpResponseSendFile(request, obj['full'],
                                content_type=obj['mimetype'])
