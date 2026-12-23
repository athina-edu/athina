from django.shortcuts import render
from django.conf import settings
from django.http import Http404
import os
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.utils.text import get_valid_filename
from . import utils
from .forms import FileFieldForm
from django.shortcuts import redirect
import datetime
import git

# Logs are shown newest-last inside a fixed-height pane. A long grading log can
# reach several megabytes, which makes every auto-refresh re-transfer the whole
# file; cap the rendered tail instead.
MAX_LOG_LINES = 500


def _tail_lines(text, max_lines):
    """Return the last `max_lines` lines of `text` plus the number dropped."""
    if max_lines <= 0:
        return text, 0
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text, 0
    dropped = len(lines) - max_lines
    return "\n".join(lines[dropped:]), dropped


def _place(request, inner_path):
    """Where the visitor is, for the page header: the path's parts, and the
    assignment whose folder it is (its name is the first part)."""
    from athina_web.assignments.models import Assignment
    from athina_web.assignments.views import _user_can_access_course
    names = [name for name in inner_path.split('/') if name]
    parts = [{'name': name, 'path': utils.slashes_encode('/'.join(names[:n + 1]))}
             for n, name in enumerate(names)]
    assignment = Assignment.objects.select_related('course').filter(
        name=names[0], owner=utils.resolve_owner_id(request)).first() if names else None
    if assignment and assignment.owner != request.user.id \
            and not _user_can_access_course(request.user, assignment.course):
        assignment = None
    return {'parts': parts, 'assignment': assignment}


@login_required
def index(request, **kwargs):
    inner_path = kwargs.get('inner_path', None)
    inner_path, inner_path_hyphened, full_path = utils.inner_path_process(inner_path, utils.resolve_owner_id(request))
    results = []

    # Refresh git repo — always reset to remote (local changes are discarded)
    try:
        repo = git.Repo(full_path)
        repo.remote().fetch()
        repo.git.reset("--hard", "origin/master")
    except (git.exc.InvalidGitRepositoryError, git.exc.GitCommandError, git.exc.NoSuchPathError):
        pass

    if not os.path.isdir(full_path):
        raise Http404("Directory not found for this account.")

    files = os.listdir(full_path)
    for file in files:
        if os.path.isfile("%s/%s" % (full_path, file)):
            isfile = True
        else:
            isfile = False
        if inner_path == "":
            path = utils.slashes_encode("%s" % file)
        else:
            path = utils.slashes_encode("%s/%s" % (inner_path, file))
        date_modified = datetime.datetime.fromtimestamp(int(os.path.getmtime("%s/%s" % (full_path, file))), tz=datetime.timezone.utc)
        if not utils.is_private(file):
            results.append({"name": file, "path": path, "isfile": isfile, "date_modified": date_modified})

    previous_dir_path = "|".join(inner_path_hyphened.split("|")[:len(inner_path_hyphened.split("|"))-1])
    if previous_dir_path != "":
        results.append({"name": "..", "path": previous_dir_path, "isfile": False, "date_modified": ""})
    results = sorted(results, key=lambda x: (x['name'] != '..', x['isfile'], x['name'].lower()))
    return render(request, 'filemanager/filemanager.html', {"results": results, "inner_path": inner_path,
                                                            "inner_path_hyphened": inner_path_hyphened,
                                                            **_place(request, inner_path)})


@login_required
def upload(request, **kwargs):
    inner_path = kwargs.get('inner_path', None)
    inner_path, inner_path_hyphened, full_path = utils.inner_path_process(inner_path, utils.resolve_owner_id(request))
    form = FileFieldForm(request.POST, request.FILES)
    if request.method != "POST":
        return render(request, 'filemanager/upload.html', {"form": form, "inner_path_hyphened": inner_path_hyphened,
                                                           "inner_path": inner_path})
    else:
        if not os.path.isdir(full_path):
            raise Http404("Directory not found for this account.")
        files = request.FILES.getlist('file_field')
        # TODO: Prompt for an overwrite question, by default for now we overwrite
        if form.is_valid():
            # Save files on disk
            for file in files:
                safe_name = get_valid_filename(file.name)
                if utils.is_private(safe_name) or utils.is_private(os.path.realpath(os.path.join(full_path, safe_name))):
                    messages.error(request, "%s was not uploaded: Athina keeps its own settings under that name." % safe_name)
                    continue
                dest_path = os.path.join(full_path, safe_name)
                # Double-check: resolved path must still be within full_path
                if not os.path.normpath(dest_path).startswith(os.path.normpath(full_path)):
                    continue
                with open(dest_path, 'wb+') as destination:
                    for chunk in file.chunks():
                        destination.write(chunk)
        if inner_path != "":
            return redirect('filemanager:index', inner_path=inner_path_hyphened)
        else:
            return redirect('filemanager:index')


@login_required
def new_folder(request, **kwargs):
    inner_path = kwargs.get('inner_path', None)
    inner_path, inner_path_hyphened, user_dir = utils.inner_path_process(inner_path, utils.resolve_owner_id(request))

    return 1


@login_required
def view_file(request, **kwargs):
    inner_path = kwargs.get('inner_path', None)
    inner_path, inner_path_hyphened, full_path = utils.inner_path_process(inner_path, utils.resolve_owner_id(request))
    if not os.path.isfile(full_path):
        raise Http404("File not found.")
    with open(full_path, 'rb') as f:
        file_contents = f.read().decode("utf-8", "replace")
    reverse_view = kwargs.get('reverse', None)
    if reverse_view == "reverse":
        # TODO: reverse the printing of the view here
        file_contents = "\n".join(reversed(file_contents.split("\n")))
        pass
    is_log = (reverse_view == "reverse" or '.log' in os.path.basename(full_path).lower())
    truncated_lines = 0
    if is_log:
        file_contents, truncated_lines = _tail_lines(file_contents, MAX_LOG_LINES)
    return render(request, 'filemanager/view_file.html', {"file_contents": file_contents, "inner_path": inner_path,
                                                          "is_log": is_log,
                                                          "truncated_lines": truncated_lines,
                                                          "inner_path_hyphened": inner_path_hyphened,
                                                          **_place(request, inner_path)})

