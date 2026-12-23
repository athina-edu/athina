"""One confirmation page for actions that cannot be undone or that email people.

The links that lead there are plain GET links; only the form on the page acts.
"""
from django.shortcuts import render


def confirm_page(request, title, points, action, cancel_url, danger=True):
    return render(request, 'ui/confirm.html', {
        'title': title, 'points': points, 'action': action, 'cancel_url': cancel_url,
        'danger': danger})
