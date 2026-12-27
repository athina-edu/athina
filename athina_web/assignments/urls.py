from django.urls import path
from . import views
from . import override_views
from rest_framework.urlpatterns import format_suffix_patterns

urlpatterns = [
    path('', views.assignments, name='assignments'),
    # Course management
    path('courses/', views.course_list, name='course_list'),
    path('courses/new/', views.course_create, name='course_create'),
    path('courses/<int:course_id>/', views.course_detail, name='course_detail'),
    path('courses/<int:course_id>/edit/', views.course_create, name='course_edit'),
    path('courses/<int:course_id>/delete/', views.course_delete, name='course_delete'),
    # End of term
    path('courses/<int:course_id>/archive/', views.course_archive, name='course_archive'),
    path('courses/<int:course_id>/reopen/', views.course_reopen, name='course_reopen'),
    path('courses/<int:course_id>/copy/', views.course_copy, name='course_copy'),
    # Student management within a course
    path('courses/<int:course_id>/students/', views.student_list, name='student_list'),
    path('courses/<int:course_id>/students/add/', views.student_add, name='student_add'),
    path('courses/<int:course_id>/students/import/', views.student_bulk_import, name='student_bulk_import'),
    path('courses/<int:course_id>/students/provision/', views.provision_students, name='provision_students'),
    path('courses/<int:course_id>/students/provision/progress/', views.provision_progress_course, name='provision_progress_course'),
    path('courses/<int:course_id>/students/provision/progress/api/', views.provision_progress_course_api, name='provision_progress_course_api'),
    path('courses/<int:course_id>/students/notify/', views.notify_students, name='notify_students'),    path('courses/<int:course_id>/students/import/progress/', views.import_progress, name='import_progress'),
    path('courses/<int:course_id>/students/import/progress/api/', views.import_progress_api, name='import_progress_api'),
    path('courses/<int:course_id>/students/<int:student_id>/edit/', views.student_edit, name='student_edit'),
    path('courses/<int:course_id>/students/<int:student_id>/delete/', views.student_delete, name='student_delete'),
    # Assignment management
    path('new/', views.assignment_create, name='create_assignment'),
    path('<int:assignment_id>/', views.assignment_view, name='assignment_view'),
    # Per-assignment repositories: these are the assignment-scoped equivalents of
    # the course-level student routes below.
    path('<int:assignment_id>/students/', views.assignment_students, name='assignment_students'),
    # Group assignments: students in a group share one repository.
    path('<int:assignment_id>/groups/', views.assignment_groups, name='assignment_groups'),
    path('<int:assignment_id>/groups/new/', views.assignment_group_create, name='assignment_group_create'),
    # One-click empty group for the board's '+' tile (returns JSON, no reload).
    path('<int:assignment_id>/groups/quickadd/', views.assignment_group_quickcreate,
         name='assignment_group_quickcreate'),
    path('<int:assignment_id>/groups/autogroup/', views.assignment_group_autogroup, name='assignment_group_autogroup'),
    path('<int:assignment_id>/groups/random-name/', views.assignment_group_random_name, name='assignment_group_random_name'),
    path('<int:assignment_id>/groups/move/', views.assignment_group_move, name='assignment_group_move'),
    path('<int:assignment_id>/groups/<int:group_id>/edit/', views.assignment_group_edit, name='assignment_group_edit'),
    path('<int:assignment_id>/groups/<int:group_id>/delete/', views.assignment_group_delete, name='assignment_group_delete'),
    path('<int:assignment_id>/students/provision/', views.assignment_provision_students,
         name='assignment_provision_students'),
    path('<int:assignment_id>/students/provision/progress/', views.provision_progress,
         name='provision_progress'),
    path('<int:assignment_id>/students/provision/progress/api/', views.provision_progress_api,
         name='provision_progress_api'),
    path('<int:assignment_id>/students/notify/', views.assignment_notify_students,
         name='assignment_notify_students'),
    path('<int:assignment_id>/students/<int:student_id>/repo/', views.assignment_repo_edit,
         name='assignment_repo_edit'),
    path('<int:assignment_id>/gitlab-check/', views.assignment_gitlab_check,
         name='assignment_gitlab_check'),
    path('<int:assignment_id>/gitlab-check/fix/', views.assignment_gitlab_check_fix,
         name='assignment_gitlab_check_fix'),
    path('<int:assignment_id>/gitlab-check/request-accounts/',
         views.assignment_gitlab_signup_email, name='assignment_gitlab_signup_email'),
    path('<int:assignment_id>/log', views.assignment_log, name='assignment_log'),
    # Accept the trailing-slash form too: the canonical URL above omits it, so a
    # hand-typed or bookmarked ".../log/" would otherwise 404.
    path('<int:assignment_id>/log/', views.assignment_log),
    path('<int:assignment_id>/edit', views.assignment_create, name='assignment_edit'),
    path('<int:assignment_id>/delete', views.assignment_delete, name='assignment_delete'),
    path('<int:assignment_id>/force/<int:user_id>', views.assignment_force, name='assignment_force'),
    path('<int:assignment_id>/report/<int:user_id>/<str:report_type>', views.assignment_report, name='assignment_report'),
    path('<int:assignment_id>/overrides/<int:user_id>/', override_views.assignment_overrides,
         name='assignment_overrides'),
    path('<int:assignment_id>/overrides/<int:user_id>/post/', override_views.assignment_overrides_post,
         name='assignment_overrides_post'),
    path('<int:assignment_id>/guidance/<int:user_id>', views.assignment_guidance, name='assignment_guidance'),
    path('api/', views.APIView.as_view(), name="api"),
    path('webhook/', views.push_event, name="webhook"),
]

urlpatterns = format_suffix_patterns(urlpatterns)
