# accounts/views.py
from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect, get_object_or_404
from django.http import JsonResponse, Http404
from django.contrib.auth.models import User
from django.contrib.auth.hashers import make_password
from django.contrib import messages
from django.urls import reverse
from django.utils import timezone
from athina_web.assignments.confirm import confirm_page
from .models import UserProfile
from .forms import FacultyCreateForm, TACreateForm, TAAssignForm
from .resend_email import send_email_safe
import requests as http_requests
import ipaddress
import hashlib
import logging
import re
import secrets
import socket
import string
from urllib.parse import urlparse


def _generate_password(length=16):
    """Generate a secure random password."""
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
    while True:
        pw = ''.join(secrets.choice(alphabet) for _ in range(length))
        # Ensure it has at least one of each type
        if (any(c.islower() for c in pw) and any(c.isupper() for c in pw)
                and any(c.isdigit() for c in pw) and any(c in "!@#$%^&*" for c in pw)):
            return pw


def _is_public_ip(ip):
    """True when `ip` is a globally routable address.

    ``ipaddress``'s own predicates cover the cases that matter here and, unlike
    a hand-written regex, cannot be fooled by alternate notations of the same
    address (``2130706433``, ``[::1]``, ``0x7f.0.0.1``) because they are parsed
    into an address object first.
    """
    return not (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def _check_outbound_url(url):
    """Validate a user-supplied URL against SSRF.

    Returns ``(error, resolved_host)``. ``error`` is a message suitable for the
    browser, or ``None`` when the URL is acceptable. ``resolved_host`` is the
    first address the hostname resolved to.

    Hostnames are resolved and every address they map to is checked, not just
    the literal the caller typed: ``localhost`` is an obvious block, but a
    name such as ``attacker.example`` that resolves to ``127.0.0.1`` or
    ``169.254.169.254`` is the attack this is guarding against.
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return "Invalid URL format.", None

    if parsed.scheme not in ('https', 'http'):
        return "Only http/https URLs are allowed.", None

    hostname = parsed.hostname or ''
    if not hostname:
        return "Invalid URL format.", None

    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(hostname, None)}
    except (socket.gaierror, UnicodeError):
        return "Could not resolve that hostname.", None
    if not addresses:
        return "Could not resolve that hostname.", None

    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return "Invalid URL format.", None
        if not _is_public_ip(ip):
            return "Internal/private URLs are not allowed.", None

    return None, addresses.pop()


def _get_user_role(user):
    """Get the role of a user from their profile."""
    try:
        return user.profile.role
    except UserProfile.DoesNotExist:
        if user.is_superuser:
            return UserProfile.ROLE_ADMIN
        return UserProfile.ROLE_FACULTY


def _change_password(request):
    """Change the signed-in user's password if the form asks for it."""
    from django.contrib import messages as django_messages
    current_password = request.POST.get('current_password', '')
    new_password = request.POST.get('new_password', '')
    confirm_password = request.POST.get('confirm_password', '')

    if new_password:
        if not current_password:
            django_messages.error(request, "Please enter your current password to change it.")
        elif not request.user.check_password(current_password):
            django_messages.error(request, "Current password is incorrect.")
        elif new_password != confirm_password:
            django_messages.error(request, "New passwords do not match.")
        elif len(new_password) < 8:
            django_messages.error(request, "New password must be at least 8 characters.")
        else:
            request.user.set_password(new_password)
            request.user.save()
            # Re-authenticate so the session doesn't expire
            from django.contrib.auth import login
            login(request, request.user)
            django_messages.success(request, "Password changed successfully.")


@login_required
def profile(request):
    """Display and edit the current user's GitLab, GitHub credentials, and password."""
    from django.contrib import messages as django_messages
    user_profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if request.method == "POST" and request.POST.get('section') == 'password':
        # Its own form, so changing a password never touches the settings.
        if not request.POST.get('new_password'):
            django_messages.error(request, "Enter a new password.")
        _change_password(request)
        return redirect('accounts:profile')
    if request.method == "POST":
        # GitLab
        user_profile.gitlab_enabled = request.POST.get('gitlab_enabled') == 'on'
        user_profile.gitlab_url = request.POST.get('gitlab_url', 'gitlab.com').strip() or 'gitlab.com'
        user_profile.gitlab_username = request.POST.get('gitlab_username', '').strip()
        user_profile.gitlab_token = request.POST.get('gitlab_token', '').strip()
        # GitHub
        user_profile.github_enabled = request.POST.get('github_enabled') == 'on'
        user_profile.github_username = request.POST.get('github_username', '').strip()
        user_profile.github_token = request.POST.get('github_token', '').strip()
        # LLM (AI Feedback)
        user_profile.llm_enabled = request.POST.get('llm_enabled') == 'on'
        user_profile.llm_endpoint_url = request.POST.get('llm_endpoint_url', 'https://api.openai.com/v1').strip() or 'https://api.openai.com/v1'
        user_profile.llm_api_key = request.POST.get('llm_api_key', '').strip()
        user_profile.llm_model = request.POST.get('llm_model', 'gpt-4o-mini').strip() or 'gpt-4o-mini'
        user_profile.notify_students = request.POST.get('notify_students') == 'on'
        user_profile.notification_api_key = request.POST.get('notification_api_key', '').strip()
        user_profile.notification_from_email = request.POST.get('notification_from_email', '').strip()
        user_profile.notification_reply_to = request.POST.get('notification_reply_to', '').strip()
        # Display: 'auto' follows the browser, otherwise an IANA zone name. Reject
        # anything that is not a real zone so a bad value cannot break date rendering.
        from athina_web.accounts.middleware import valid_timezone
        tz_value = request.POST.get('timezone', 'auto').strip() or 'auto'
        if tz_value != 'auto' and not valid_timezone(tz_value):
            django_messages.error(request, "Unrecognized timezone '%s'; keeping the previous setting."
                                 % tz_value)
        else:
            user_profile.timezone = tz_value
        user_profile.save()

        # GitLab application students sign in with (exams and coding recorder)
        if 'gitlab_app_id' in request.POST and user_profile.role != UserProfile.ROLE_TA:
            from athina_web.recorder.signin import save_gitlab_app
            problem = save_gitlab_app(request.user.id, request.POST['gitlab_app_id'],
                                      request.POST.get('gitlab_app_secret', ''),
                                      'gitlab_app_git' in request.POST,
                                      request.build_absolute_uri('/').rstrip('/'))
            if problem:
                django_messages.error(request, "Student sign-in was not changed. " + problem)

        # Refresh .env files for all assignments owned by this user
        from athina_web.assignments.views import _refresh_env_for_user
        _refresh_env_for_user(request.user.id)

        _change_password(request)
        django_messages.success(request, "Profile saved.")
        return redirect('accounts:profile')
    active_providers = user_profile.get_active_providers()
    from django.urls import reverse
    from django.utils import timezone as django_timezone
    from athina_web.recorder.models import GitLabApp
    return render(request, 'accounts/profile.html', {
        # The secret itself is never sent back to the browser.
        "gitlab_app": GitLabApp.objects.filter(owner=request.user).first(),
        "vscode_page": request.build_absolute_uri(reverse('recorder:connect')),
        "gitlab_app_callback": request.build_absolute_uri(reverse('recorder:connect_callback')),
        "user_profile": user_profile,
        "active_providers": active_providers,
        # The zone actually used to render this page: the template shows it and the
        # browser script reloads once if it differs from its own zone while the
        # preference is 'auto'.
        "tz_used": str(django_timezone.get_current_timezone()),
    })


@login_required
@login_required
def llm_models(request):
    """Fetch available models from the user's LLM endpoint."""
    endpoint_url = request.GET.get('endpoint_url', '').strip().rstrip('/')
    api_key = request.GET.get('api_key', '').strip()

    if not endpoint_url or not api_key:
        return JsonResponse({"models": [], "error": "Enter endpoint URL and API key first."})

    # SSRF protection. Checking the hostname against a list of literal strings
    # is not enough: a name that resolves to a private/loopback/link-local
    # address, or an encoded form such as 2130706433 / [::1], slips straight
    # past it. Resolve the name and validate every address it maps to, and do
    # the same again on the URL that is actually requested so a redirect chain
    # cannot land somewhere internal after the first check passed.
    error, _resolved = _check_outbound_url(endpoint_url)
    if error:
        return JsonResponse({"models": [], "error": error}, status=400)

    try:
        url = "%s/models" % endpoint_url
        error, _ = _check_outbound_url(url)
        if error:
            return JsonResponse({"models": [], "error": error}, status=400)
        headers = {
            "Authorization": "Bearer %s" % api_key,
        }
        # Redirects are disabled: following one would re-introduce the SSRF
        # that the checks above just closed (it would go straight to
        # urllib3's connection layer, bypassing our validation).
        resp = http_requests.get(url, headers=headers, timeout=15,
                                 allow_redirects=False)
        if resp.status_code != 200:
            return JsonResponse({"models": [], "error": "API returned status %d" % resp.status_code})

        data = resp.json()
        models = []
        for m in data.get('data', []):
            models.append({
                "id": m.get('id', ''),
                "owned_by": m.get('owned_by', ''),
            })
        # Sort by id
        models.sort(key=lambda x: x['id'])
        return JsonResponse({"models": models, "error": None})
    except Exception:
        # Never echo the exception: it can carry the endpoint URL (with the
        # API key in the query string) or internal hostnames back to the
        # browser. Log it instead and return a generic message.
        logging.getLogger('athina_web').exception(
            "Error listing LLM models")
        return JsonResponse({"models": [], "error": "Could not reach the LLM endpoint."})


@login_required
def test_resend(request):
    """Send a test email through Resend using the credentials in the POST body.

    Lets faculty verify their Resend API key and from-address before relying on
    student notifications. The email is sent to the current user's own address.
    """
    from athina_web.accounts.resend_email import send_email, ResendError

    api_key = request.POST.get('api_key', '').strip()
    from_email = request.POST.get('from_email', '').strip()
    reply_to = request.POST.get('reply_to', '').strip()
    to_email = request.POST.get('to_email', '').strip() or request.user.email

    if not api_key:
        return JsonResponse({"ok": False, "error": "Enter your Resend API key first."}, status=400)
    if not to_email:
        return JsonResponse({"ok": False, "error": "No recipient address available."}, status=400)

    try:
        message_id = send_email(
            api_key=api_key,
            to=to_email,
            subject="[Athina] Resend test email",
            text=("This is a test email from Athina.\n\n"
                  "If you received this, your Resend API key and sender address are "
                  "configured correctly and student notifications will be delivered."),
            html=("<p>This is a test email from <strong>Athina</strong>.</p>"
                  "<p>If you received this, your Resend API key and sender address are "
                  "configured correctly and student notifications will be delivered.</p>"),
            from_email=from_email or None,
            reply_to=reply_to or None,
        )
        return JsonResponse({"ok": True, "id": message_id, "to": to_email})
    except ResendError as e:
        # The message can quote Resend's own response body, so it is logged
        # rather than echoed to the browser. Faculty only need to know the
        # request was rejected, and the log has the detail.
        logging.getLogger('athina_web').warning(
            "Resend test email failed: %s", e)
        return JsonResponse({
            "ok": False,
            "error": "Resend rejected the test email. "
                     "Check the API key and sender address.",
        }, status=400)
    except Exception:
        logging.getLogger('athina_web').exception(
            "Unexpected error while sending a test email")
        return JsonResponse({"ok": False, "error": "Could not send the test email."}, status=400)


@login_required
def gitlab_repos(request):
    """Repositories for the picker on the assignment form, as JSON.

    Without `q`: the ones that changed most recently. With `q` (three letters or
    more): the matches. GitLab does the searching, because fetching every
    repository of a busy account takes many slow requests.
    """
    from django.core.cache import cache

    user_profile, _ = UserProfile.objects.get_or_create(user=request.user)
    provider = request.GET.get('provider', 'gitlab')
    query = request.GET.get('q', '').strip()[:100]
    if query and len(query) < REPO_QUERY_MIN:
        return JsonResponse({"repos": [], "more": False, "error": "Type at least three letters."})
    find = {'gitlab': _find_gitlab_repos, 'github': _find_github_repos}.get(provider)
    if find is None:
        return JsonResponse({"repos": [], "error": "Unknown provider: %s" % provider})

    # Changing the account on the profile page must not show the old one's list.
    account = '|'.join([user_profile.gitlab_url, user_profile.gitlab_token,
                        user_profile.github_token, query.lower()])
    cache_key = "repos_%d_%s_%s" % (request.user.id, provider,
                                    hashlib.sha256(account.encode()).hexdigest())
    result = cache.get(cache_key)
    if result is None:
        try:
            repos = find(user_profile, query)
        except _RepoError as error:
            return JsonResponse({"repos": [], "error": str(error)})
        except Exception:
            logging.getLogger('athina_web').exception("Error listing repositories")
            return JsonResponse({"repos": [], "error": "the Git server did not answer"})
        result = {"repos": repos[:REPO_LIMIT], "more": len(repos) > REPO_LIMIT, "error": None}
        cache.set(cache_key, result, 120)
    return JsonResponse(result)


REPO_QUERY_MIN = 3
REPO_LIMIT = 20
REPO_RECENT = 6


class _RepoError(Exception):
    """A reason the person can act on."""


def _find_gitlab_repos(profile, query):
    if not profile.gitlab_enabled or not profile.gitlab_token or not profile.gitlab_username:
        raise _RepoError("turn on GitLab in your profile first")
    params = {"membership": "true", "simple": "true", "order_by": "last_activity_at",
              "per_page": REPO_LIMIT + 1 if query else REPO_RECENT}
    if query:
        # Namespaces too, so that "csci-330/sql" finds that group's repositories.
        params.update(search=query, search_namespaces="true")
    reply = http_requests.get("https://%s/api/v4/projects" % profile.gitlab_url, params=params,
                              headers={"PRIVATE-TOKEN": profile.gitlab_token}, timeout=15)
    if not reply.ok:
        raise _RepoError("GitLab answered with error %d" % reply.status_code)
    return [{"name": p["name"], "http_url": p.get("http_url_to_repo", ""),
             "full_path": p.get("path_with_namespace", p["name"])} for p in reply.json()]


def _find_github_repos(profile, query):
    """GitHub cannot search "everything I have access to", so its list is
    fetched once, kept for five minutes and searched here."""
    from django.core.cache import cache
    if not profile.github_enabled or not profile.github_token:
        raise _RepoError("turn on GitHub in your profile first")
    key = "github_all_" + hashlib.sha256(profile.github_token.encode()).hexdigest()
    everything = cache.get(key)
    if everything is None:
        def page(number, size):
            reply = http_requests.get(
                "https://api.github.com/user/repos", timeout=15,
                params={"per_page": size, "page": number, "sort": "pushed"},
                headers={"Authorization": "token %s" % profile.github_token,
                         "Accept": "application/vnd.github.v3+json"})
            if not reply.ok:
                raise _RepoError("GitHub answered with error %d" % reply.status_code)
            return [{"name": r["name"], "http_url": r.get("clone_url", ""),
                     "full_path": r["full_name"]} for r in reply.json()]
        if not query:
            return page(1, REPO_RECENT)
        everything = []
        for number in range(1, 21):
            batch = page(number, 100)
            everything += batch
            if len(batch) < 100:
                break
        cache.set(key, everything, 300)
    if not query:
        return everything[:REPO_RECENT]
    return [r for r in everything if query.lower() in r["full_path"].lower()]


# =========================================================================
#  User management views
# =========================================================================

@login_required
def user_list(request):
    """List users based on role. Admin sees all, Faculty sees TAs assigned to them."""
    user_profile = _get_user_profile_or_403(request.user)

    if request.user.is_superuser or user_profile.role == UserProfile.ROLE_ADMIN:
        users = User.objects.select_related('profile').exclude(
            id=request.user.id).order_by('username')
    elif user_profile.role == UserProfile.ROLE_FACULTY:
        # Faculty sees TAs whose profile.managed_by includes this faculty user
        users = User.objects.filter(
            profile__role=UserProfile.ROLE_TA,
            profile__managed_by=request.user
        ).select_related('profile').order_by('username')
    else:
        users = User.objects.none()

    # Tell the template who is reset/delete-able rather than re-deriving the
    # permission rules in template logic (easy to get wrong with `and`/`or`).
    manageable_ids = {u.pk for u in users if _can_manage_user(request.user, user_profile, u)}

    return render(request, 'accounts/user_list.html', {
        "users": users,
        "user_profile": user_profile,
        "manageable_ids": manageable_ids,
        "can_invite": request.user.is_superuser or user_profile.role == UserProfile.ROLE_FACULTY,
    })


@login_required
def create_user(request):
    """Create a new user (Faculty by admin, TA by faculty)."""
    user_profile = _get_user_profile_or_403(request.user)

    if request.user.is_superuser or user_profile.role == UserProfile.ROLE_ADMIN:
        # Admin can create Faculty (default) or TA (via ?role=ta)
        requested_role = request.GET.get('role', 'faculty')
        if requested_role == 'ta':
            form_class = TACreateForm
            target_role = UserProfile.ROLE_TA
            template = 'accounts/create_ta.html'
        else:
            form_class = FacultyCreateForm
            target_role = UserProfile.ROLE_FACULTY
            template = 'accounts/create_faculty.html'
    elif user_profile.role == UserProfile.ROLE_FACULTY:
        form_class = TACreateForm
        target_role = UserProfile.ROLE_TA
        template = 'accounts/create_ta.html'
    else:
        raise Http404

    if request.method == "POST":
        form = form_class(request.POST)
        if form.is_valid():
            username = form.cleaned_data['username']
            email = form.cleaned_data['email']
            # Defaults to the email prefix when left blank (see BaseUserCreateForm).
            gitlab_username = form.cleaned_data.get('gitlab_username') or email.split('@')[0]
            password = _generate_password()

            new_user = User.objects.create(
                username=username,
                email=email,
                password=make_password(password),
                is_active=True,
            )
            profile, _ = UserProfile.objects.get_or_create(user=new_user)
            profile.role = target_role
            profile.gitlab_username = gitlab_username
            # The password was chosen for them, not by them: require a change at
            # first login. Keep the plaintext briefly so it can be emailed.
            profile.must_change_password = True
            profile.temp_password = password
            profile.temp_password_created_at = timezone.now()
            profile.save()

            messages.success(request, "Account created successfully.")
            return render(request, 'accounts/user_created.html', {
                "new_user": new_user,
                "new_profile": profile,
                "password": password,
            })
    else:
        form = form_class()

    return render(request, template, {"form": form})


@login_required
def assign_tas(request):
    """Faculty: assign TAs to themselves."""
    user_profile = _get_user_profile_or_403(request.user)
    if user_profile.role != UserProfile.ROLE_FACULTY and not request.user.is_superuser:
        raise Http404

    if request.method == "POST":
        form = TAAssignForm(faculty_user=request.user, data=request.POST)
        if form.is_valid():
            # MultipleChoiceField yields strings; normalise to ints so the
            # membership test below compares like with like.
            selected_ids = set(int(i) for i in form.cleaned_data['tas'])
            selected_users = User.objects.filter(id__in=selected_ids)

            # Work out who is being unassigned BEFORE changing anything: their
            # GitLab access has to be revoked separately, or they keep Maintainer
            # rights over every student repository.
            previously_assigned = set(
                UserProfile.objects.filter(role=UserProfile.ROLE_TA,
                                           managed_by=request.user)
                .values_list('user_id', flat=True))
            removed_ids = previously_assigned - selected_ids

            # Set managed_by on each TA's profile pointing to this faculty user
            for ta in selected_users:
                ta_profile, _ = UserProfile.objects.get_or_create(user=ta)
                ta_profile.managed_by.add(request.user)
            # Remove this faculty from any TA that was unselected
            for ta_profile in UserProfile.objects.filter(role=UserProfile.ROLE_TA):
                if ta_profile.user_id not in selected_ids:
                    ta_profile.managed_by.remove(request.user)

            # Propagate the change to GitLab: ensure the faculty owner and all
            # assigned TAs are members of each course group they own, and revoke
            # anyone just unassigned.
            from athina_web.assignments.views import sync_faculty_course_members
            courses_synced, _members_ensured, members_removed = sync_faculty_course_members(
                request.user, removed_ta_ids=removed_ids)

            if courses_synced:
                message = "TA assignments updated. GitLab access updated for %d course%s." % (
                    courses_synced, '' if courses_synced == 1 else 's')
                if members_removed:
                    message += " Removed the access of %d unassigned TA%s." % (
                        members_removed, '' if members_removed == 1 else 's')
                messages.success(request, message)
            else:
                messages.success(request, "TA assignments updated.")
            return redirect('accounts:user_list')
    else:
        form = TAAssignForm(faculty_user=request.user)

    return render(request, 'accounts/assign_tas.html', {"form": form})


@login_required
def edit_user(request, user_id):
    """Edit a user's GitLab username (admin: anyone, faculty: their TAs).

    The GitLab username is what lets the grading/group-sync code add the user to
    course groups, so it is the one field worth correcting after creation.
    """
    user_profile = _get_user_profile_or_403(request.user)
    target = get_object_or_404(User, pk=user_id)

    if not _can_manage_user(request.user, user_profile, target):
        raise Http404

    target_profile = _profile_for(target)

    if request.method == "POST":
        gitlab_username = request.POST.get('gitlab_username', '').strip()
        if not gitlab_username:
            # Same convention as account creation: fall back to the email prefix.
            gitlab_username = target.email.split('@')[0]
        target_profile.gitlab_username = gitlab_username
        target_profile.save()
        messages.success(request, "Updated GitLab username for %s." % target.username)
        return redirect('accounts:user_list')

    return render(request, 'accounts/edit_user.html', {
        "target": target, "target_profile": target_profile,
    })


@login_required
def delete_user(request, user_id):
    """Delete a user (admin can delete anyone, faculty can delete their TAs)."""
    user_profile = _get_user_profile_or_403(request.user)
    target = get_object_or_404(User, pk=user_id)

    if not _can_manage_user(request.user, user_profile, target):
        raise Http404

    username = target.username
    if request.method != 'POST':
        from athina_web.assignments.models import Course
        points = ['They can no longer log in. This cannot be undone.']
        owned = Course.objects.filter(owner=target.pk).count()
        if owned:
            points.append('They own %d course%s. Those stay, but only administrators can open them.'
                          % (owned, '' if owned == 1 else 's'))
        return confirm_page(request, 'Delete the account of %s?' % username, points,
                            'Delete account', reverse('accounts:user_list'))
    target.delete()
    messages.success(request, "User %s deleted." % username)
    return redirect('accounts:user_list')


@login_required
def reset_password(request, user_id):
    """Reset another user's password.

    Admins may reset anyone; faculty may reset TAs assigned to them. A new
    random password is generated and shown once so it can be passed on.
    """
    user_profile = _get_user_profile_or_403(request.user)
    target = get_object_or_404(User, pk=user_id)

    # An admin resetting their own password via this page would be confusing;
    # they should use the profile page, which also verifies the old password.
    if target.pk == request.user.pk:
        messages.error(request, "Use your profile page to change your own password.")
        return redirect('accounts:user_list')

    if not _can_manage_user(request.user, user_profile, target):
        raise Http404

    if request.method != "POST":
        # Require a POST so the reset can't be triggered by a stray GET/link.
        return render(request, 'accounts/password_reset_confirm.html', {
            "target": target,
            "target_profile": _profile_for(target),
        })

    password = _generate_password()
    target.set_password(password)
    target.save(update_fields=['password'])

    # Store the plaintext briefly so it can be emailed, and require the user to
    # replace it at next login.
    target_profile = _profile_for(target)
    target_profile.temp_password = password
    target_profile.temp_password_created_at = timezone.now()
    target_profile.must_change_password = True
    target_profile.save(update_fields=['temp_password', 'temp_password_created_at',
                                       'must_change_password'])

    # A password reset is a security event — leave an audit trail.
    logging.getLogger('athina_web').info(
        "Password reset for user '%s' (id=%s) by '%s' (id=%s)",
        target.username, target.pk, request.user.username, request.user.pk)

    return render(request, 'accounts/password_reset_done.html', {
        "target": target,
        "target_profile": target_profile,
        "password": password,
    })


def _profile_for(user):
    """Return the user's profile, creating a default one if absent."""
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return profile


def _site_url(request):
    """Absolute base URL of this Athina instance, for links in emails.

    Derived from the request rather than a setting: the same image is deployed on
    several hosts and `ATHINA_WEB_URL` is only exported to the grading container,
    so it is not available here. Behind nginx, is_secure() is true thanks to
    SECURE_PROXY_SSL_HEADER, which keeps the scheme correct.
    """
    return request.build_absolute_uri('/').rstrip('/')


def _faculty_courses_for(ta_user):
    """Names of the courses a TA assists with, for the email's {course_list}."""
    from athina_web.assignments.models import Course
    try:
        faculty_ids = list(ta_user.profile.managed_by.values_list('id', flat=True))
    except UserProfile.DoesNotExist:
        return []
    if not faculty_ids:
        return []
    return list(Course.objects.filter(owner__in=faculty_ids)
                .order_by('name').values_list('name', flat=True))


@login_required
def password_change_required(request):
    """Landing page for a user who must choose a new password before proceeding."""
    profile = _profile_for(request.user)
    if not profile.must_change_password:
        # Nothing to do — they have already changed it.
        return redirect('home')

    if request.method == "POST":
        new_password = request.POST.get('new_password', '')
        confirm_password = request.POST.get('confirm_password', '')

        if len(new_password) < 8:
            messages.error(request, "New password must be at least 8 characters.")
        elif new_password != confirm_password:
            messages.error(request, "New passwords do not match.")
        elif request.user.check_password(new_password):
            messages.error(request, "Please choose a password different from the "
                                    "temporary one you were given.")
        else:
            request.user.set_password(new_password)
            request.user.save()
            profile.must_change_password = False
            # The plaintext has served its purpose; do not keep it.
            profile.temp_password = ''
            profile.temp_password_created_at = None
            profile.save(update_fields=['must_change_password', 'temp_password',
                                        'temp_password_created_at'])
            logging.getLogger('athina_web').info(
                "User '%s' (id=%s) set their own password after an admin reset",
                request.user.username, request.user.pk)
            # Keep the session valid after the password hash changes.
            from django.contrib.auth import update_session_auth_hash
            update_session_auth_hash(request, request.user)
            messages.success(request, "Your password has been set.")
            return redirect('home')

    return render(request, 'accounts/password_change_required.html', {
        "profile": profile,
    })


def _issue_temp_password(user):
    """Generate a new temporary password for `user`, store it, and require a change.

    Returns the plaintext password. Shared by the "Reset & send" button and the
    bulk "generate for those missing one" path so both leave the account in the
    same state: a fresh, sendable password that must be replaced at next login.
    """
    password = _generate_password()
    user.set_password(password)
    user.save(update_fields=['password'])

    profile = _profile_for(user)
    profile.temp_password = password
    profile.temp_password_created_at = timezone.now()
    profile.must_change_password = True
    profile.save(update_fields=['temp_password', 'temp_password_created_at',
                                'must_change_password'])
    return password


@login_required
def ta_invite(request, user_id=None):
    """Compose and send the TA account email, with a live preview.

    With no `user_id` this is the "compose and send to all my TAs" page; with one
    it targets a single TA. The same page serves both, so the faculty member sees
    exactly what will go out either way.
    """
    from . import ta_email

    actor_profile = _get_user_profile_or_403(request.user)
    if actor_profile.role != UserProfile.ROLE_FACULTY and not request.user.is_superuser:
        raise Http404

    # Default to the TAs this faculty member supervises.
    recipients = list(User.objects.filter(
        profile__role=UserProfile.ROLE_TA,
        profile__managed_by=request.user).select_related('profile').order_by('username'))
    single_target = None
    if user_id is not None:
        single_target = get_object_or_404(User, pk=user_id)
        if not _can_manage_user(request.user, actor_profile, single_target):
            raise Http404
        recipients = [single_target]

    if request.method == "POST":
        subject_template = request.POST.get('subject', '')
        body_template = request.POST.get('body', '')
        save_as_default = request.POST.get('save_as_default') == 'on'

        if save_as_default:
            actor_profile.welcome_email_subject = subject_template
            actor_profile.welcome_email_body = body_template
            actor_profile.save(update_fields=['welcome_email_subject', 'welcome_email_body'])
            messages.success(request, "Saved as your default message for future TAs.")

        site_url = _site_url(request)
        faculty_name = request.user.get_full_name() or request.user.username
        sent = 0
        failed = []
        generated = []

        for ta in recipients:
            profile = _profile_for(ta)
            if not ta.email:
                failed.append("%s (no email address)" % ta.username)
                continue
            if not profile.temp_password_is_fresh():
                # Django cannot re-derive a password from its hash, so a stale or
                # missing one cannot be emailed. Rather than make the faculty
                # member click "Reset & send" once per TA, issue a new one here:
                # the whole point of this page is to get them a password.
                _issue_temp_password(ta)
                # `ta.profile` returns Django's *cached* related object, which is
                # the very instance we are holding — so it still shows the old
                # value. Refresh in place or the email goes out saying the
                # password is unavailable.
                profile.refresh_from_db()
                generated.append(ta.username)

            context = ta_email.build_credentials_context(
                user=ta, profile=profile, site_url=site_url,
                faculty_name=faculty_name, courses=_faculty_courses_for(ta))
            subject, body = ta_email.compose_ta_email(
                subject_template=subject_template, body_template=body_template,
                context=context)
            message_id = send_email_safe(
                api_key=actor_profile.notification_api_key,
                to=ta.email,
                subject=subject,
                text=body,
                from_email=actor_profile.notification_from_email or None,
                reply_to=actor_profile.notification_reply_to or None,
            )
            if message_id is None:
                failed.append("%s (delivery failed)" % ta.username)
            else:
                sent += 1
                logging.getLogger('athina_web').info(
                    "Sent account credentials to TA '%s' (%s) by '%s' (resend_id=%s)",
                    ta.username, ta.email, request.user.username, message_id)

        if sent:
            summary = "Sent credentials to %d TA%s." % (sent, '' if sent == 1 else 's')
            if generated:
                summary += (" New temporary passwords were generated for: %s. "
                            "They must be changed at first login."
                            % ", ".join(generated))
            messages.success(request, summary)
        if failed:
            messages.error(request, "Could not email: " + ", ".join(failed))

        if sent or failed:
            if user_id is not None:
                return redirect('accounts:ta_invite_one', user_id=user_id)
            return redirect('accounts:ta_invite')

    # GET: show the faculty's saved template, or the built-in default.
    subject_template = actor_profile.welcome_email_subject or ta_email.DEFAULT_SUBJECT
    body_template = actor_profile.welcome_email_body or ta_email.DEFAULT_BODY

    # Preview as a specific TA when one was chosen, else as a representative sample.
    site_url = _site_url(request)
    faculty_name = request.user.get_full_name() or request.user.username
    if single_target is not None:
        preview_context = ta_email.build_credentials_context(
            user=single_target, profile=_profile_for(single_target),
            site_url=site_url, faculty_name=faculty_name,
            courses=_faculty_courses_for(single_target))
        preview_name = single_target.username
        if not _profile_for(single_target).temp_password_is_fresh():
            preview_context['password'] = '(a new temporary password)'
    else:
        preview_context = ta_email.sample_context()
        # The sample only supplies example *person* values: the site URL and the
        # sender's name must be real, or the faculty member cannot tell whether
        # the link and sign-off in their message are correct.
        preview_context['site_url'] = site_url
        preview_context['faculty_name'] = faculty_name
        preview_name = None

    preview_subject, preview_body = ta_email.compose_ta_email(
        subject_template=subject_template, body_template=body_template,
        context=preview_context)

    has_email_config = bool(actor_profile.notification_api_key)
    needs_password = [ta for ta in recipients
                      if not _profile_for(ta).temp_password_is_fresh()]
    return render(request, 'accounts/ta_invite.html', {
        "recipients": recipients,
        "single_target": single_target,
        "subject_template": subject_template,
        "body_template": body_template,
        "preview_subject": preview_subject,
        "preview_body": preview_body,
        "preview_name": preview_name,
        "placeholders": ta_email.PLACEHOLDERS,
        "default_subject": ta_email.DEFAULT_SUBJECT,
        "default_body": ta_email.DEFAULT_BODY,
        "has_email_config": has_email_config,
        "saved_subject": actor_profile.welcome_email_subject,
        "saved_body": actor_profile.welcome_email_body,
        # Handed to the page as JSON (json_script) for the "restore" buttons.
        # Interpolating these straight into the script would need manual quoting
        # and escaping, which is how a syntax error crept in and silently broke
        # the button once already.
        "email_defaults": {
            "default_subject": ta_email.DEFAULT_SUBJECT,
            "default_body": ta_email.DEFAULT_BODY,
            "saved_subject": actor_profile.welcome_email_subject or '',
            "saved_body": actor_profile.welcome_email_body or '',
            "values": {key: str(value) for key, value in preview_context.items()},
        },
        # TAs with no sendable password. Sending generates one for them, so warn
        # before they click rather than after.
        "needs_password": needs_password,
    })


@login_required
def ta_invite_generate_missing(request):
    """Issue temporary passwords for every TA who lacks a sendable one.

    Sending already does this per recipient, but doing it up front lets the
    faculty member see the recipients table in a fully "ready to send" state
    before committing to an email.
    """
    actor_profile = _get_user_profile_or_403(request.user)
    if actor_profile.role != UserProfile.ROLE_FACULTY and not request.user.is_superuser:
        raise Http404
    if request.method != "POST":
        return redirect('accounts:ta_invite')

    targets = User.objects.filter(
        profile__role=UserProfile.ROLE_TA,
        profile__managed_by=request.user).select_related('profile')

    generated = []
    skipped = 0
    for ta in targets:
        if not ta.email:
            skipped += 1
            continue
        if _profile_for(ta).temp_password_is_fresh():
            continue
        _issue_temp_password(ta)
        generated.append(ta.username)

    if generated:
        messages.success(request, "Generated new temporary passwords for %d TA%s: %s. "
                                  "They must be changed at first login."
                         % (len(generated), '' if len(generated) == 1 else 's', ", ".join(generated)))
    else:
        messages.info(request, "Every TA already has a valid temporary password.")
    if skipped:
        messages.warning(request, "Skipped because they have no email address: %d." % skipped)
    return redirect('accounts:ta_invite')


@login_required
def ta_invite_reset(request, user_id):
    """Reset a TA's password, then go straight to the compose page.

    Combines the two steps a faculty member would otherwise perform separately:
    without this, `{password}` has nothing to substitute and the email would say
    the password is unavailable.
    """
    actor_profile = _get_user_profile_or_403(request.user)
    target = get_object_or_404(User, pk=user_id)
    if not _can_manage_user(request.user, actor_profile, target):
        raise Http404

    if request.method != 'POST':
        return confirm_page(
            request, 'Give %s a new temporary password?' % target.username,
            ['Their current password stops working at once, and they choose a new one at the '
             'next login. Next, you review the email with the temporary password.'],
            'Create temporary password', reverse('accounts:ta_invite_one', args=[target.pk]))
    _issue_temp_password(target)

    logging.getLogger('athina_web').info(
        "Password reset for TA '%s' by '%s'; prompted to send credentials",
        target.username, request.user.username)
    messages.success(request, "New temporary password generated for %s. "
                              "Review the message and send." % target.username)
    return redirect('accounts:ta_invite_one', user_id=target.pk)


def _can_manage_user(actor, actor_profile, target):
    """Can `actor` manage (reset password / delete) `target`?

    Admins and superusers may manage anyone. Faculty may manage only TAs
    assigned to them. Everything else is denied.
    """
    if actor.is_superuser or actor_profile.role == UserProfile.ROLE_ADMIN:
        return True
    if actor_profile.role == UserProfile.ROLE_FACULTY:
        target_profile = _profile_for(target)
        return (target_profile.role == UserProfile.ROLE_TA and
                actor in target_profile.managed_by.all())
    return False


def _get_user_profile_or_403(user):
    """Get or create user profile, raise 404 if not faculty/admin."""
    profile, _ = UserProfile.objects.get_or_create(user=user)
    if user.is_superuser or profile.role in (UserProfile.ROLE_ADMIN, UserProfile.ROLE_FACULTY, UserProfile.ROLE_TA):
        return profile
    raise Http404
