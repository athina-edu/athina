from django.urls import path

from . import api, app_api, appsignin, signin, views

urlpatterns = [
    # Reachable by students without an Athina account.
    path('setup/<uuid:public_id>/', views.setup, name='setup'),
    path('connect/', signin.connect, name='connect'),
    path('connect/athina.vsix', appsignin.download, name='extension'),
    path('connect/callback/', signin.connect_callback, name='connect_callback'),
    path('api/token/', api.token, name='api_token'),
    path('api/status/', api.status, name='api_status'),
    path('api/events/', api.events, name='api_events'),
    path('api/ai-statement/', api.ai_statement, name='api_ai_statement'),
    path('api/app/token/', app_api.token, name='app_token'),
    path('api/app/work/', app_api.work, name='app_work'),
    path('api/app/feedback/', app_api.feedback, name='app_feedback'),
    path('api/app/git/', app_api.git, name='app_git'),
    path('api/app/signout/', app_api.sign_out, name='app_signout'),
    # Instructors and TAs.
    path('<int:assignment_id>/', views.panel, name='panel'),
    path('<int:assignment_id>/settings/', views.settings_page, name='settings'),
    path('<int:assignment_id>/<int:student_id>/', views.student_page, name='student'),
    path('<int:assignment_id>/<int:student_id>/events/<uuid:session_uuid>/',
         views.student_events, name='events'),
    path('<int:assignment_id>/<int:student_id>/export/', views.export, name='export'),
    path('<int:assignment_id>/<int:student_id>/hold/', views.hold, name='hold'),
    path('<int:assignment_id>/<int:student_id>/exempt/', views.exempt, name='exempt'),
    path('<int:assignment_id>/<int:student_id>/disconnect/', views.disconnect, name='disconnect'),
    path('<int:assignment_id>/<int:student_id>/delete/', views.delete, name='delete'),
]
