"""Shared page furniture: versioned assets and the header with section tabs."""
import functools
import hashlib
from pathlib import Path

from django import template
from django.conf import settings
from django.templatetags.static import static
from django.urls import reverse
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from athina_web.assignments.icons import ICONS

register = template.Library()

STATIC_ROOT = Path(settings.BASE_DIR) / 'athina_web/static'


@functools.lru_cache(maxsize=None)
def _version(name):
    try:
        return hashlib.sha256((STATIC_ROOT / name).read_bytes()).hexdigest()[:12]
    except OSError:
        return ''


@register.simple_tag
def asset(name):
    """Address of a script or style that changes when the file does, so browsers
    never combine a new page with an old cached style."""
    version = _version(name)
    return static(name) + ('?v=' + version if version else '')


@register.simple_tag
def icon(name):
    """A line icon. Decorative: the words beside it carry the meaning."""
    return format_html('<svg class="icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">{}</svg>',
                       mark_safe(ICONS[name]))


@register.filter
def percent(part, whole):
    return round(100 * part / whole) if whole else 0


@register.inclusion_tag('ui/side_nav.html', takes_context=True)
def side_nav(context):
    """The sidebar: every course, and the work inside the one being looked at."""
    from athina_web.assignments.models import Assignment, Course
    from athina_web.assignments.views import _get_visible_courses, _user_can_manage_courses
    from athina_web.exams.models import Exam
    request = context['request']
    user, path = request.user, request.path
    assignment, exam, course = (context.get(name) for name in ('assignment', 'exam', 'course'))
    item = None
    if isinstance(exam, Exam) and exam.pk:
        item, course = 'exam-%d' % exam.pk, exam.course
    elif isinstance(assignment, Assignment) and assignment.pk:
        item, course = 'assignment-%d' % assignment.pk, assignment.course
    work = []
    if isinstance(course, Course) and course.pk:
        work = [{'key': 'assignment-%d' % a.pk, 'name': a.name, 'icon': 'file-code',
                 'url': reverse('assignments:assignment_view', args=[a.pk])}
                for a in course.assignments.order_by('-active', 'name')]
        work += [{'key': 'exam-%d' % e.pk, 'name': e.name, 'icon': 'clipboard-check',
                  'url': reverse('exams:detail', args=[e.pk])} for e in course.exams.all()]
    else:
        course = None
    place = ('users' if path.startswith('/accounts/users/') else
             'profile' if path == reverse('accounts:profile') else
             'dashboard' if path == reverse('assignments:assignments') else '')
    shown = _get_visible_courses(user).order_by('name')
    return {'request': request, 'user': user, 'csrf_token': context.get('csrf_token'),
            'courses': [c for c in shown if not c.archived_at or c == course], 'course': course,
            'work': work, 'item': item, 'place': place,
            'can_see_users': _user_can_manage_courses(user)}


def _tab(key, label, name, **kwargs):
    return {'key': key, 'label': label, 'url': reverse(name, kwargs=kwargs)}


@register.inclusion_tag('ui/header.html', takes_context=True)
def assignment_header(context, assignment, here=''):
    from athina_web.assignments.views import _user_can_manage_courses
    user, pk = context['request'].user, assignment.pk
    tabs = [_tab('grades', 'Grades', 'assignments:assignment_view', assignment_id=pk)]
    if assignment.course_id:
        tabs += [_tab('repositories', 'Repositories', 'assignments:assignment_students', assignment_id=pk)]
        if assignment.is_group_assignment or here == 'groups' or assignment.groups.exists():
            tabs += [_tab('groups', 'Groups', 'assignments:assignment_groups', assignment_id=pk)]
        tabs += [_tab('process', 'Coding process', 'recorder:panel', assignment_id=pk)]
    tabs += [_tab('files', 'Files', 'filemanager:index', inner_path=assignment.name),
             _tab('log', 'Log', 'assignments:assignment_log', assignment_id=pk)]
    if _user_can_manage_courses(user) and (user.is_superuser or assignment.owner == user.id) \
            and not (assignment.course and assignment.course.archived_at):
        tabs += [_tab('settings', 'Settings', 'assignments:assignment_edit', assignment_id=pk)]
    return {'name': assignment.name, 'course': assignment.course, 'tabs': tabs, 'here': here,
            'label': 'Assignment', 'state': '' if assignment.active else 'Inactive'}


@register.inclusion_tag('ui/header.html', takes_context=True)
def course_header(context, course, here=''):
    from athina_web.assignments.views import _user_can_manage_students
    tabs = [_tab('overview', 'Assignments', 'assignments:course_detail', course_id=course.pk),
            _tab('students', 'Students', 'assignments:student_list', course_id=course.pk)]
    if _user_can_manage_students(context['request'].user, course):
        tabs += [_tab('banks', 'Question banks', 'exams:banks', course_id=course.pk),
                 _tab('settings', 'Settings', 'assignments:course_edit', course_id=course.pk)]
    return {'name': course.name, 'tabs': tabs, 'here': here, 'label': 'Course',
            'state': 'Archived' if course.archived_at else ''}


@register.inclusion_tag('ui/header.html', takes_context=True)
def exam_header(context, exam, here=''):
    from athina_web.assignments.views import _user_can_manage_students
    from athina_web.exams.staff_views import _can_see_media
    tabs = [_tab('results', 'Results', 'exams:detail', exam_id=exam.pk)]
    manage = _user_can_manage_students(context['request'].user, exam.course)
    if manage:
        tabs += [_tab('questions', 'Questions', 'exams:questions', exam_id=exam.pk),
                 _tab('settings', 'Settings and monitoring', 'exams:edit', exam_id=exam.pk)]
    if _can_see_media(context['request'].user, exam.course):
        tabs += [_tab('references', 'Reference photos', 'exams:references', exam_id=exam.pk)]
    if manage:
        tabs += [_tab('sign-in', 'Student sign-in', 'exams:sign_in_settings', exam_id=exam.pk)]
    state = 'Draft' if not exam.published else 'Open' if exam.is_open else 'Not open now'
    return {'name': exam.name, 'course': exam.course, 'tabs': tabs, 'here': here,
            'label': exam.get_kind_display(), 'state': state, 'live': exam.published and exam.is_open}


@register.filter
def control(field):
    """Render a form field's input with the look of its kind, whatever the form
    class set. Classes that are already there stay."""
    kind = getattr(field.field.widget, 'input_type', '')
    wanted = {'checkbox': '', 'radio': '', 'file': 'form-control-file'}.get(kind, 'form-control')
    classes = field.field.widget.attrs.get('class', '').split()
    if wanted and wanted not in classes:
        classes.append(wanted)
    return field.as_widget(attrs={'class': ' '.join(classes)} if classes else None)
