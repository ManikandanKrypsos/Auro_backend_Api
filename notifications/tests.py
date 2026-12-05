from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from . import push, service
from .models import DeviceToken, Notification

URL = '/api/notifications/device-tokens/'


def _user(name, role):
    return get_user_model().objects.create_user(username=name, email=f'{name}@example.test',
                                                password='unused-test-pw', role=role)


class DeviceTokenEndpointTests(APITestCase):
    def setUp(self):
        self.user = _user('th', 'therapist')
        self.client.force_authenticate(self.user)

    def test_register_and_refresh(self):
        r = self.client.post(URL, {'token': 'tok-1', 'platform': 'android'}, format='json')
        self.assertEqual(r.status_code, 201, r.data)
        r = self.client.post(URL, {'token': 'tok-1', 'platform': 'android'}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(DeviceToken.objects.filter(token='tok-1').count(), 1)
        r = self.client.get(URL)
        self.assertEqual([d['platform'] for d in r.data], ['android'])

    def test_validation(self):
        r = self.client.post(URL, {'token': '', 'platform': 'blackberry'}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(set(r.data), {'token', 'platform'})

    def test_token_moves_to_new_user(self):
        self.client.post(URL, {'token': 'shared', 'platform': 'ios'}, format='json')
        other = _user('rec', 'reception')
        self.client.force_authenticate(other)
        self.client.post(URL, {'token': 'shared', 'platform': 'ios'}, format='json')
        self.assertEqual(DeviceToken.objects.get(token='shared').user_id, other.id)

    def test_delete_and_logout_deactivate(self):
        self.client.post(URL, {'token': 'a', 'platform': 'web'}, format='json')
        r = self.client.delete(URL, {'token': 'a'}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertFalse(DeviceToken.objects.get(token='a').is_active)
        self.client.post(URL, {'token': 'b', 'platform': 'web'}, format='json')
        self.client.delete(f'{URL}?token=b')
        self.assertFalse(DeviceToken.objects.get(token='b').is_active)
        self.client.post(URL, {'token': 'c', 'platform': 'web'}, format='json')
        self.client.post('/api/users/logout/', {'refresh_token': 'not-a-real-token', 'device_token': 'c'},
                         format='json')
        self.assertFalse(DeviceToken.objects.get(token='c').is_active)


class _Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body, self.text = status, body or {}, str(body or '')

    def json(self):
        return self._body


@override_settings(FCM_PUSH_INLINE=True)
@mock.patch.dict('os.environ', {'FCM_SERVICE_ACCOUNT_JSON': '{"project_id": "demo"}'})
@mock.patch.object(push, '_access_token', return_value=('access', 'demo'))
class PushOnNotifyTests(APITestCase):
    def setUp(self):
        self.therapist = _user('th', 'therapist')
        DeviceToken.objects.create(user=self.therapist, token='good', platform='android')
        DeviceToken.objects.create(user=self.therapist, token='gone', platform='ios')

    def _notify(self):
        with self.captureOnCommitCallbacks(execute=True):
            service.notify([self.therapist], 'appointment_booked', 'New appointment: Pat on 5 Dec.',
                           {'appointment_id': 42, 'patient_id': 'P-1'})
        return Notification.objects.get(recipient=self.therapist)

    def test_pushes_feed_fields_and_drops_dead_tokens(self, _token):
        sent = []

        def fake_send(session, access, project, message):
            sent.append(message)
            return _Resp(200) if message['token'] == 'good' else _Resp(404, {'error': {'status': 'NOT_FOUND'}})

        with mock.patch.object(push, '_send_one', side_effect=fake_send):
            n = self._notify()
        self.assertEqual({m['token'] for m in sent}, {'good', 'gone'})
        msg = next(m for m in sent if m['token'] == 'good')
        self.assertEqual(msg['data']['id'], str(n.id))
        self.assertEqual(msg['data']['type'], 'appointment_booked')
        self.assertEqual(msg['data']['message'], n.message)
        self.assertEqual(msg['data']['appointment_id'], '42')
        self.assertEqual(msg['data']['unread_count'], '1')
        self.assertEqual(msg['notification']['title'], 'New appointment')
        self.assertTrue(all(isinstance(v, str) for v in msg['data'].values()))
        self.assertFalse(DeviceToken.objects.get(token='gone').is_active)
        self.assertTrue(DeviceToken.objects.get(token='good').is_active)

    def test_inactive_tokens_and_failures_dont_break_notify(self, _token):
        DeviceToken.objects.update(is_active=False)
        with mock.patch.object(push, '_send_one') as send:
            self._notify()
        send.assert_not_called()
        DeviceToken.objects.update(is_active=True)
        with mock.patch.object(push, '_send_one', side_effect=RuntimeError('network down')):
            with self.captureOnCommitCallbacks(execute=True):
                created = service.notify([self.therapist], 'appointment_cancelled', 'Cancelled.', {})
        self.assertEqual(created, 1)


class PushDisabledTests(APITestCase):
    @mock.patch.dict('os.environ', {'FCM_SERVICE_ACCOUNT_JSON': '', 'FCM_SERVICE_ACCOUNT_FILE': '',
                                    'GOOGLE_APPLICATION_CREDENTIALS': ''})
    def test_no_push_without_config(self):
        therapist = _user('th', 'therapist')
        DeviceToken.objects.create(user=therapist, token='t', platform='android')
        with mock.patch.object(push, '_send_one') as send:
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                service.notify([therapist], 'appointment_booked', 'x', {})
        self.assertEqual(callbacks, [])
        send.assert_not_called()
