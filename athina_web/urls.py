"""athina_web URL Configuration

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/2.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.views import LoginView
from django.shortcuts import redirect, render
from django.urls import path, include
from django.views.generic import TemplateView



class Login(LoginView):
    """Without "keep me logged in", the session ends with the browser."""
    def form_valid(self, form):
        response = super().form_valid(form)
        if self.request.POST.get('remember_me'):
            self.request.session.set_expiry(settings.SESSION_COOKIE_AGE)
        return response


def home(request):
    """Signed-in users start at their courses; everyone else gets the welcome page."""
    if request.user.is_authenticated:
        return redirect('assignments:assignments')
    return render(request, 'home.html')


urlpatterns = [
    path('', home, name='home'),
    path('assignments/', include(('athina_web.assignments.urls', 'assignments'), namespace='assignments')),
    path('about/', TemplateView.as_view(template_name="about.html"), name='about'),
    path('admin/', admin.site.urls),
    path('accounts/login/', Login.as_view(redirect_authenticated_user=True), name='login'),
    path('accounts/', include(('athina_web.accounts.urls', 'accounts'), namespace='accounts')),
    path('accounts/', include('django_registration.backends.one_step.urls')),
    path('accounts/', include('django.contrib.auth.urls')),
    path('recorder/', include(('athina_web.recorder.urls', 'recorder'), namespace='recorder')),
    path('exams/', include(('athina_web.exams.urls', 'exams'), namespace='exams')),
    path('filemanager/', include(('athina_web.filemanager.urls', 'filemanager'), namespace='filemanager')),
]
