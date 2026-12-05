"""
Push notifications over Firebase Cloud Messaging (HTTP v1 API).

Every notification row created by notifications.service.notify() is also pushed to the recipient's
active device tokens (POST /api/notifications/device-tokens/), with the same id / type / message the
feed returns. Pushing happens after the database commit, in a background thread, and never raises:
the in-app feed stays the source of truth, the app keeps polling as a fallback.

Configuration (push is simply off when neither is set):
  FCM_SERVICE_ACCOUNT_JSON   the Firebase service account key, as the JSON text itself (Render env var)
  FCM_SERVICE_ACCOUNT_FILE   or a path to that JSON file (GOOGLE_APPLICATION_CREDENTIALS also works)
  FCM_PROJECT_ID             optional; defaults to the key's project_id
Firebase console → Project settings → Service accounts → Generate new private key.
"""
import json
import logging
import os
import threading

from django.conf import settings
from django.db import close_old_connections, transaction

log = logging.getLogger('aura.notifications.push')

SCOPE = 'https://www.googleapis.com/auth/firebase.messaging'
SEND_URL = 'https://fcm.googleapis.com/v1/projects/{project}/messages:send'
TIMEOUT = 10

_lock = threading.Lock()
_creds = None
_project = None


def _service_account():
    raw = os.environ.get('FCM_SERVICE_ACCOUNT_JSON', '').strip()
    if raw:
        return json.loads(raw)
    path = os.environ.get('FCM_SERVICE_ACCOUNT_FILE') or os.environ.get('GOOGLE_APPLICATION_CREDENTIALS')
    if path and os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    return None


def enabled():
    return bool(os.environ.get('FCM_SERVICE_ACCOUNT_JSON', '').strip()
                or os.environ.get('FCM_SERVICE_ACCOUNT_FILE')
                or os.environ.get('GOOGLE_APPLICATION_CREDENTIALS'))


def _access_token():
    """A cached OAuth2 access token for FCM (refreshed when it expires)."""
    global _creds, _project
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account
    with _lock:
        if _creds is None:
            info = _service_account()
            if not info:
                return None, None
            _creds = service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])
            _project = os.environ.get('FCM_PROJECT_ID') or info.get('project_id')
        if not _creds.valid:
            _creds.refresh(Request())
        return _creds.token, _project


def build_message(token, n, unread_count=None):
    """The FCM message for one notification row: data carries the feed's fields (strings only)."""
    from .service import TYPES
    title = TYPES.get(n.type, (n.type.replace('_', ' ').capitalize(),))[0]
    data = {'id': str(n.id), 'type': n.type, 'message': n.message,
            'created_at': n.created_at.isoformat() if n.created_at else ''}
    for k, v in (n.ref or {}).items():
        if v is not None:
            data[str(k)] = str(v)
    if unread_count is not None:
        data['unread_count'] = str(unread_count)
    aps = {'sound': 'default'}
    if unread_count is not None:
        aps['badge'] = unread_count
    return {
        'token': token,
        'notification': {'title': title, 'body': n.message},
        'data': data,
        'android': {'priority': 'high'},
        'apns': {'payload': {'aps': aps}},
        'webpush': {'notification': {'title': title, 'body': n.message}},
    }


def _token_is_dead(response):
    """True when FCM says the token will never work again (uninstalled app, expired, malformed)."""
    if response.status_code == 404:
        return True
    try:
        err = response.json().get('error', {})
    except ValueError:
        return False
    codes = {d.get('errorCode') for d in err.get('details', []) if isinstance(d, dict)}
    if 'UNREGISTERED' in codes:
        return True
    return response.status_code == 400 and 'registration token' in str(err.get('message', '')).lower()


def _send_one(session, access_token, project, message):
    """Returns the requests.Response (raises on network errors)."""
    return session.post(SEND_URL.format(project=project), json={'message': message}, timeout=TIMEOUT,
                        headers={'Authorization': f'Bearer {access_token}'})


def send_for_notifications(notification_ids):
    """Push each notification to its recipient's active devices. Never raises."""
    try:
        import requests
        from .models import DeviceToken, Notification
        rows = list(Notification._base_manager.filter(id__in=notification_ids))
        if not rows:
            return 0
        tokens = {}
        for t in DeviceToken.objects.filter(user_id__in={n.recipient_id for n in rows}, is_active=True):
            tokens.setdefault(t.user_id, []).append(t)
        if not tokens:
            return 0
        access_token, project = _access_token()
        if not access_token or not project:
            return 0
        sent = 0
        with requests.Session() as session:
            for n in rows:
                devices = tokens.get(n.recipient_id) or []
                if not devices:
                    continue
                unread = Notification._base_manager.filter(recipient_id=n.recipient_id, is_read=False).count()
                for device in devices:
                    try:
                        r = _send_one(session, access_token, project, build_message(device.token, n, unread))
                    except Exception:
                        log.warning('FCM send failed for notification %s', n.id, exc_info=True)
                        continue
                    if r.status_code == 200:
                        sent += 1
                    elif _token_is_dead(r):
                        DeviceToken.objects.filter(pk=device.pk).update(is_active=False)
                    else:
                        log.warning('FCM refused notification %s (%s): %s', n.id, r.status_code, r.text[:300])
        return sent
    except Exception:
        log.exception('Push for notifications %s failed', notification_ids)
        return 0


def _run(notification_ids):
    try:
        send_for_notifications(notification_ids)
    finally:
        close_old_connections()


def push_after_commit(notification_ids):
    """Schedule the push once the notifications are committed (no-op when FCM isn't configured)."""
    ids = [i for i in notification_ids if i]
    if not ids or not enabled():
        return
    if getattr(settings, 'FCM_PUSH_INLINE', False):          # tests
        transaction.on_commit(lambda: send_for_notifications(ids))
        return
    transaction.on_commit(lambda: threading.Thread(target=_run, args=(ids,), daemon=True).start())
