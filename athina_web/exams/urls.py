from django.urls import path

from . import staff_views as staff
from . import student_views as student

urlpatterns = [
    # Students. Everything they need is under take/, for one proxy exception.
    path('take/<uuid:public_id>/', student.take, name='take'),
    path('take/<uuid:public_id>/sign-in/', student.sign_in, name='sign_in'),
    path('take/<uuid:public_id>/results/', student.results, name='results'),
    path('take/<uuid:public_id>/image/<int:number>/', student.question_image, name='image'),
    path('take/<uuid:public_id>/api/seb/', student.seb),
    path('take/<uuid:public_id>/api/consent/', student.consent),
    path('take/<uuid:public_id>/api/prepare/', student.prepare),
    path('take/<uuid:public_id>/api/begin/', student.begin),
    path('take/<uuid:public_id>/api/save/', student.save),
    path('take/<uuid:public_id>/api/events/', student.events),
    path('take/<uuid:public_id>/api/media/', student.media),
    path('take/<uuid:public_id>/api/submit/', student.submit),
    # Instructors and TAs.
    path('site/', staff.site, name='site'),
    path('new/<int:course_id>/', staff.create, name='create'),
    path('<int:exam_id>/', staff.detail, name='detail'),
    path('<int:exam_id>/edit/', staff.edit, name='edit'),
    path('<int:exam_id>/duplicate/', staff.duplicate, name='duplicate'),
    path('<int:exam_id>/delete/', staff.delete, name='delete'),
    path('<int:exam_id>/grades.csv', staff.grades, name='grades'),
    path('<int:exam_id>/sign-in/', staff.sign_in_settings, name='sign_in_settings'),
    path('<int:exam_id>/questions/', staff.questions, name='questions'),
    path('<int:exam_id>/questions/new/', staff.question, name='question_new'),
    path('<int:exam_id>/questions/<int:question_id>/', staff.question, name='question'),
    path('<int:exam_id>/questions/<int:question_id>/delete/', staff.question_delete,
         name='question_delete'),
    path('<int:exam_id>/questions/<int:question_id>/picture/', staff.question_picture,
         name='question_picture'),
    path('<int:exam_id>/pools/<int:pool_id>/delete/', staff.pool_delete, name='pool_delete'),
    path('<int:exam_id>/students/<int:student_id>/', staff.override, name='override'),
    path('<int:exam_id>/reference-photos/', staff.references, name='references'),
    path('<int:exam_id>/reference-photos/<int:student_id>/', staff.reference_picture,
         name='reference_picture'),
    path('<int:exam_id>/attempts/<int:attempt_id>/', staff.attempt, name='attempt'),
    path('<int:exam_id>/attempts/<int:attempt_id>/media/<int:media_id>/', staff.media, name='media'),
    path('<int:exam_id>/attempts/<int:attempt_id>/decide/', staff.decide, name='decide'),
    path('<int:exam_id>/attempts/<int:attempt_id>/grade/', staff.grade_answer, name='grade_answer'),
    path('<int:exam_id>/attempts/<int:attempt_id>/action/', staff.attempt_action,
         name='attempt_action'),
    path('<int:exam_id>/attempts/<int:attempt_id>/export/', staff.export, name='export'),
]
