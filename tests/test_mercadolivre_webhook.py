import io
import json
import logging
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timezone
from unittest.mock import patch


class ImportCursor:
    def fetchone(self):
        return None

    def fetchall(self):
        return []


class ImportConnection:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def execute(self, *args, **kwargs):
        return ImportCursor()


with patch.dict(os.environ, {
    'DATABASE_URL': 'postgresql://test:test@localhost/test',
    'ADMIN_USERNAME': 'test-admin',
    'ADMIN_PASSWORD': 'test-password',
    'FLASK_SECRET_KEY': 'test-session-key',
}), patch('psycopg.connect', return_value=ImportConnection()):
    import app as ml_app


class WebhookCursor:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return self.row


class WebhookConnection:
    def __init__(self, store):
        self.store = store

    def __enter__(self):
        self.store.lock.acquire()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.store.lock.release()
        return False

    def execute(self, query, params=None):
        statement = ' '.join(query.split()).lower()
        params = params or ()

        if statement.startswith('insert into mercadolivre_webhook_notifications'):
            (
                notification_key,
                external_id,
                topic,
                resource,
                user_id,
                application_id,
                attempts,
                sent_at,
                received_at,
            ) = params
            if notification_key in self.store.by_key:
                return WebhookCursor()
            self.store.next_id += 1
            record = {
                'id': self.store.next_id,
                'notification_key': notification_key,
                'external_id': external_id,
                'topic': topic,
                'resource': resource,
                'user_id': user_id,
                'application_id': application_id,
                'attempts': attempts,
                'sent_at': sent_at,
                'received_at': received_at,
                'status': 'pendente',
            }
            self.store.by_key[notification_key] = record
            self.store.records.append(record)
            return WebhookCursor(row=(record['id'],))

        return WebhookCursor()


class WebhookStore:
    def __init__(self):
        self.by_key = {}
        self.records = []
        self.next_id = 0
        self.lock = threading.RLock()

    def connect(self):
        return WebhookConnection(self)


class CountingStream(io.RawIOBase):
    def __init__(self, data):
        self._stream = io.BytesIO(data)
        self.bytes_read = 0

    def readable(self):
        return True

    def read(self, size=-1):
        chunk = self._stream.read(size)
        self.bytes_read += len(chunk)
        return chunk


class MercadoLivreWebhookTests(unittest.TestCase):
    client_id = '2069392825111111'

    def setUp(self):
        self.store = WebhookStore()
        self.connection_patch = patch.object(
            ml_app,
            'obter_conexao',
            self.store.connect
        )
        self.config_patch = patch.object(
            ml_app,
            'MERCADOLIVRE_CLIENT_ID',
            self.client_id
        )
        self.connection_patch.start()
        self.config_patch.start()
        self.client = ml_app.app.test_client()

    def tearDown(self):
        self.config_patch.stop()
        self.connection_patch.stop()

    def payload(self, **overrides):
        base = {
            '_id': 'f9f08571-1f65-4c46-9e0a-c0f43faa1557',
            'resource': '/seller-promotions/offers/MLB111111-123',
            'user_id': 123456789,
            'topic': 'public_offers',
            'application_id': int(self.client_id),
            'attempts': 1,
            'sent': '2026-12-28T12:00:00.000Z',
            'received': '2026-12-28T12:00:00.050Z',
        }
        base.update(overrides)
        return base

    def test_accepts_public_offers_without_csrf_persists_and_dispatches(self):
        with (
            patch.object(ml_app, 'encaminhar_notificacao_mercadolivre', return_value=False) as dispatch,
            patch.object(ml_app, 'obter_token_mercadolivre') as get_token,
            patch.object(ml_app, '_abrir_requisicao_token_mercadolivre') as token_http,
        ):
            response = self.client.post('/webhook/mercadolivre', json=self.payload())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b'EVENT_RECEIVED')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
        self.assertEqual(len(self.store.records), 1)
        record = self.store.records[0]
        self.assertEqual(record['topic'], 'public_offers')
        self.assertEqual(record['resource'], '/seller-promotions/offers/MLB111111-123')
        self.assertEqual(record['user_id'], '123456789')
        self.assertEqual(record['application_id'], self.client_id)
        self.assertEqual(record['attempts'], 1)
        self.assertEqual(record['status'], 'pendente')
        self.assertEqual(record['sent_at'].tzinfo, timezone.utc)
        self.assertEqual(record['received_at'].tzinfo, timezone.utc)
        dispatch.assert_called_once_with(record['id'], 'public_offers')
        get_token.assert_not_called()
        token_http.assert_not_called()

    def test_accepts_public_candidates_persists_and_dispatches(self):
        body = self.payload(
            _id='a1b2c3d4-e5f6-7890-abcd-ef0123456789',
            topic='public_candidates',
            resource='/seller-promotions/candidates/MLB987654-456',
            application_id=self.client_id,
            user_id='987654321',
        )
        with patch.object(ml_app, 'encaminhar_notificacao_mercadolivre', return_value=False) as dispatch:
            response = self.client.post('/webhook/mercadolivre', json=body)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.store.records), 1)
        record = self.store.records[0]
        self.assertEqual(record['topic'], 'public_candidates')
        self.assertEqual(record['resource'], '/seller-promotions/candidates/MLB987654-456')
        self.assertEqual(record['user_id'], '987654321')
        self.assertEqual(record['status'], 'pendente')
        dispatch.assert_called_once_with(record['id'], 'public_candidates')

    def test_rejects_invalid_payloads_without_persisting_or_dispatching(self):
        invalid_cases = [
            [],
            'not-a-dict',
            self.payload(application_id=None),
            self.payload(application_id=True),
            self.payload(application_id='abc'),
            self.payload(topic=''),
            self.payload(topic=123),
            self.payload(resource='https://evil.example/steal'),
            self.payload(resource='//evil.example/path'),
            self.payload(resource='/seller-promotions/../users/me'),
            self.payload(resource='/seller-promotions/offers/1?extra=1'),
            self.payload(resource='seller-promotions/offers/1'),
            self.payload(user_id=0),
            self.payload(user_id=-1),
            self.payload(user_id=True),
            self.payload(user_id='123abc'),
            self.payload(_id=''),
            self.payload(_id='bad\nid'),
            self.payload(attempts=0),
            self.payload(attempts=True),
            self.payload(sent='2026-12-28T12:00:00'),
            self.payload(received='not-a-timestamp'),
        ]
        with patch.object(ml_app, 'encaminhar_notificacao_mercadolivre') as dispatch:
            non_json = self.client.post(
                '/webhook/mercadolivre',
                data='plain-text',
                content_type='text/plain'
            )
            self.assertEqual(non_json.status_code, 400)

            for case in invalid_cases:
                response = self.client.post('/webhook/mercadolivre', json=case)
                self.assertEqual(response.status_code, 400, msg=f'Payload deveria falhar: {case!r}')

        self.assertFalse(self.store.records)
        dispatch.assert_not_called()

    def test_rejects_oversized_payload_with_content_length_without_reading_body(self):
        raw_body = (
            '{"a":"' + ('x' * (ml_app.MERCADOLIVRE_WEBHOOK_MAX_BODY_BYTES + 10)) + '"}'
        ).encode('utf-8')
        stream = CountingStream(raw_body)
        with patch.object(ml_app, 'encaminhar_notificacao_mercadolivre') as dispatch:
            response = self.client.post(
                '/webhook/mercadolivre',
                content_type='application/json',
                environ_overrides={
                    'CONTENT_LENGTH': str(len(raw_body)),
                    'wsgi.input': stream,
                }
            )
            oversized_json = self.client.post(
                '/webhook/mercadolivre',
                data=raw_body,
                content_type='application/json'
            )

        self.assertEqual(response.status_code, 413)
        self.assertEqual(oversized_json.status_code, 413)
        self.assertEqual(stream.bytes_read, 0)
        self.assertFalse(self.store.records)
        dispatch.assert_not_called()

    def test_rejects_oversized_payload_without_content_length_without_reading_full_body(self):
        max_bytes = ml_app.MERCADOLIVRE_WEBHOOK_MAX_BODY_BYTES
        for content_type, body_size in (
            ('application/json', max_bytes + 1),
            ('application/json', max_bytes * 2),
            ('text/plain', max_bytes * 2),
        ):
            raw_body = b'{' + (b'x' * (body_size - 2)) + b'}'
            stream = CountingStream(raw_body)
            with patch.object(ml_app, 'encaminhar_notificacao_mercadolivre') as dispatch:
                response = self.client.post(
                    '/webhook/mercadolivre',
                    content_type=content_type,
                    environ_overrides={
                        'CONTENT_LENGTH': None,
                        'HTTP_TRANSFER_ENCODING': 'chunked',
                        'wsgi.input_terminated': True,
                        'wsgi.input': stream,
                    }
                )

            self.assertEqual(response.status_code, 413)
            self.assertEqual(stream.bytes_read, max_bytes + 1)
            self.assertFalse(self.store.records)
            dispatch.assert_not_called()

    def test_missing_content_length_without_input_terminated_returns_400(self):
        raw_body = b'x' * (ml_app.MERCADOLIVRE_WEBHOOK_MAX_BODY_BYTES + 10)
        stream = CountingStream(raw_body)
        with patch.object(ml_app, 'encaminhar_notificacao_mercadolivre') as dispatch:
            response = self.client.post(
                '/webhook/mercadolivre',
                content_type='application/json',
                environ_overrides={
                    'CONTENT_LENGTH': None,
                    'wsgi.input': stream,
                }
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(stream.bytes_read, 0)
        self.assertFalse(self.store.records)
        dispatch.assert_not_called()

    def test_accepts_valid_payload_at_exact_body_size_limit(self):
        max_bytes = ml_app.MERCADOLIVRE_WEBHOOK_MAX_BODY_BYTES
        base_with_cl = json.dumps(self.payload(_id='exact-limit-with-cl')).encode('utf-8')
        padded_with_cl = base_with_cl + (b' ' * (max_bytes - len(base_with_cl)))
        self.assertEqual(len(padded_with_cl), max_bytes)

        base_chunked = json.dumps(self.payload(_id='exact-limit-chunked')).encode('utf-8')
        padded_chunked = base_chunked + (b' ' * (max_bytes - len(base_chunked)))
        self.assertEqual(len(padded_chunked), max_bytes)
        stream = CountingStream(padded_chunked)

        with patch.object(ml_app, 'encaminhar_notificacao_mercadolivre', return_value=False) as dispatch:
            res_with_cl = self.client.post(
                '/webhook/mercadolivre',
                data=padded_with_cl,
                content_type='application/json'
            )
            res_chunked = self.client.post(
                '/webhook/mercadolivre',
                content_type='application/json',
                environ_overrides={
                    'CONTENT_LENGTH': None,
                    'HTTP_TRANSFER_ENCODING': 'chunked',
                    'wsgi.input_terminated': True,
                    'wsgi.input': stream,
                }
            )

        self.assertEqual(res_with_cl.status_code, 200)
        self.assertEqual(res_with_cl.data, b'EVENT_RECEIVED')
        self.assertEqual(res_chunked.status_code, 200)
        self.assertEqual(res_chunked.data, b'EVENT_RECEIVED')
        self.assertEqual(stream.bytes_read, max_bytes)
        self.assertEqual(len(self.store.records), 2)
        self.assertEqual(dispatch.call_count, 2)

    def test_instagram_webhook_is_not_affected_by_mercadolivre_body_limit(self):
        self.assertIsNone(ml_app.app.config.get('MAX_CONTENT_LENGTH'))
        payload = {
            'entry': [{'id': 'instagram-account-id', 'changes': []}],
            'padding': 'x' * (ml_app.MERCADOLIVRE_WEBHOOK_MAX_BODY_BYTES + 1024),
        }
        with patch.object(ml_app, 'salvar_instagram_id') as save_account_id:
            response = self.client.post('/webhook', json=payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b'EVENT_RECEIVED')
        save_account_id.assert_called_once_with('instagram-account-id')

    def test_ignores_mismatched_application_id_with_http_200_and_safe_log(self):
        captured_logs = io.StringIO()
        handler = logging.StreamHandler(captured_logs)
        ml_app.app.logger.addHandler(handler)
        try:
            with patch.object(ml_app, 'encaminhar_notificacao_mercadolivre') as dispatch:
                response = self.client.post(
                    '/webhook/mercadolivre',
                    json=self.payload(application_id=9999999999999999)
                )
        finally:
            ml_app.app.logger.removeHandler(handler)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b'EVENT_IGNORED')
        self.assertFalse(self.store.records)
        dispatch.assert_not_called()
        log_output = captured_logs.getvalue()
        self.assertNotIn('9999999999999999', log_output)
        self.assertNotIn(self.client_id, log_output)

    def test_ignores_unsupported_topic_with_http_200(self):
        with patch.object(ml_app, 'encaminhar_notificacao_mercadolivre') as dispatch:
            response = self.client.post(
                '/webhook/mercadolivre',
                json=self.payload(topic='orders_v2', resource='/orders/123')
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b'EVENT_IGNORED')
        self.assertFalse(self.store.records)
        dispatch.assert_not_called()

    def test_deduplicates_notification_by_external_id_even_with_higher_attempts(self):
        with patch.object(ml_app, 'encaminhar_notificacao_mercadolivre', return_value=False) as dispatch:
            first = self.client.post('/webhook/mercadolivre', json=self.payload(attempts=1))
            second = self.client.post('/webhook/mercadolivre', json=self.payload(attempts=2))

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(self.store.records), 1)
        dispatch.assert_called_once()

    def test_deduplicates_notification_without_external_id(self):
        body = self.payload()
        del body['_id']
        with patch.object(ml_app, 'encaminhar_notificacao_mercadolivre', return_value=False) as dispatch:
            first = self.client.post('/webhook/mercadolivre', json=body)
            second = self.client.post('/webhook/mercadolivre', json=body)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(self.store.records), 1)
        self.assertIsNone(self.store.records[0]['external_id'])
        dispatch.assert_called_once()

    def test_concurrent_duplicate_notifications_persist_and_dispatch_once(self):
        def send(_):
            return ml_app.app.test_client().post(
                '/webhook/mercadolivre',
                json=self.payload()
            ).status_code

        with patch.object(ml_app, 'encaminhar_notificacao_mercadolivre', return_value=False) as dispatch:
            with ThreadPoolExecutor(max_workers=2) as executor:
                statuses = list(executor.map(send, range(2)))

        self.assertEqual(statuses, [200, 200])
        self.assertEqual(len(self.store.records), 1)
        dispatch.assert_called_once()

    def test_dispatch_failure_keeps_event_pending_and_returns_http_200(self):
        captured_logs = io.StringIO()
        handler = logging.StreamHandler(captured_logs)
        ml_app.app.logger.addHandler(handler)
        try:
            with patch.object(
                ml_app,
                'encaminhar_notificacao_mercadolivre',
                side_effect=RuntimeError('redis://:secret-password@broker:6379/0')
            ):
                response = self.client.post('/webhook/mercadolivre', json=self.payload())
        finally:
            ml_app.app.logger.removeHandler(handler)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.store.records), 1)
        self.assertEqual(self.store.records[0]['status'], 'pendente')
        self.assertNotIn('secret-password', captured_logs.getvalue())
        self.assertNotIn('secret-password', response.get_data(as_text=True))

    def test_returns_503_when_client_id_is_not_configured(self):
        with (
            patch.object(ml_app, 'MERCADOLIVRE_CLIENT_ID', None),
            patch.object(ml_app, 'encaminhar_notificacao_mercadolivre') as dispatch,
        ):
            response = self.client.post('/webhook/mercadolivre', json=self.payload())

        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b'MERCADOLIVRE_CLIENT_ID', response.data)
        self.assertFalse(self.store.records)
        dispatch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
