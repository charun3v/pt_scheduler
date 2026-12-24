import time

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.http import JsonResponse
from django.shortcuts import redirect

from .models import AuditLog


class InactivityLogoutMiddleware:
    """Enforce server-side automatic logout after a period of user inactivity."""

    SESSION_KEY = '_last_activity_ts'

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        timeout = int(getattr(settings, 'INACTIVITY_TIMEOUT_SECONDS', 300) or 0)
        if timeout > 0 and getattr(request, 'user', None) and request.user.is_authenticated:
            path_info = request.path_info or ''
            if not path_info.rstrip('/').endswith('/logout'):
                now = time.time()
                last_activity = request.session.get(self.SESSION_KEY)
                if last_activity is not None:
                    try:
                        elapsed = now - float(last_activity)
                    except (TypeError, ValueError):
                        elapsed = 0.0
                    if elapsed > timeout:
                        user = request.user
                        AuditLog.objects.create(
                            user=user,
                            action="USER_AUTO_LOGOUT",
                            details=(
                                f"User {user.username} automatically logged out after "
                                f"{timeout // 60} minutes of inactivity."
                            ),
                            ip_address=request.META.get('REMOTE_ADDR'),
                        )
                        logout(request)
                        is_ajax = (
                            request.headers.get('X-Requested-With') == 'XMLHttpRequest'
                            or '/api/' in path_info
                            or 'application/json' in request.headers.get('Accept', '')
                        )
                        if is_ajax:
                            return JsonResponse(
                                {
                                    'success': False,
                                    'session_expired': True,
                                    'error': 'Session expired due to 5 minutes of inactivity. Please log in again.',
                                },
                                status=401,
                            )
                        messages.warning(
                            request,
                            "You have been automatically logged out after 5 minutes of inactivity. Please log in again.",
                        )
                        return redirect('login')
                request.session[self.SESSION_KEY] = now

        return self.get_response(request)
