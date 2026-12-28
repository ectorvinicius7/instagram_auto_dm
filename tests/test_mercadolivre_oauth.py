import base64
import copy
import hashlib
import io
import json
import logging
import os
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import urllib.response
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import patch

from cryptography.fernet import Fernet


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
    import app as mercadolivre_app


class OAuthCursor:
    def __init__(self, rows=None, row=None):
        self.rows = rows or []
        self.row = row

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


class OAuthConnection:
    def __init__(self, store):
        self.store = store
        self.snapshot = None

    def __enter__(self):
        self.store.lock.acquire()
        self.snapshot = (copy.deepcopy(self.store.states), copy.deepcopy(self.store.token))
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_type is not None:
            self.store.states, self.store.token = self.snapshot
        self.store.lock.release()
        return False

    def execute(self, query, params=None):
        statement = ' '.join(query.split()).lower()
        params = params or ()

        if statement.startswith('delete from mercadolivre_oauth_states'):
            now = datetime.now(timezone.utc)
            self.store.states = {
                state_hash: state
                for state_hash, state in self.store.states.items()
                if state['expires_at'] > now
            }
        elif statement.startswith('insert into mercadolivre_oauth_states'):
            state_hash, session_hash, verifier, expires_at = params
            self.store.states[state_hash] = {
                'session_hash': session_hash,
                'verifier': verifier,
                'expires_at': expires_at,
                'consumed': False,
            }
        elif statement.startswith('select state_hash, code_verifier_encrypted'):
            session_hash = params[0]
            now = datetime.now(timezone.utc)
            rows = [
                (state_hash, state['verifier'])
                for state_hash, state in self.store.states.items()
                if (
                    state['session_hash'] == session_hash
                    and not state['consumed']
                    and state['expires_at'] > now
                )
            ]
            return OAuthCursor(rows=rows)
        elif statement.startswith('update mercadolivre_oauth_states'):
            state_hash, session_hash = params
            state = self.store.states.get(state_hash)
            if (
                state
                and state['session_hash'] == session_hash
                and not state['consumed']
                and state['expires_at'] > datetime.now(timezone.utc)
            ):
                state['consumed'] = True
                return OAuthCursor(row=(state['verifier'],))
            return OAuthCursor()
        elif statement.startswith('insert into mercadolivre_oauth_tokens'):
            account_id, access_token, refresh_token, expires_at = params
            self.store.token = {
                'account_id': account_id,
                'access_token': access_token,
                'refresh_token': refresh_token,
                'expires_at': expires_at,
            }
        elif statement.startswith('select account_id, access_token_encrypted'):
            if not self.store.token:
                return OAuthCursor()
            token = self.store.token
            return OAuthCursor(row=(
                token['account_id'],
                token['access_token'],
                token['refresh_token'],
                token['expires_at'],
            ))
        elif statement.startswith('update mercadolivre_oauth_tokens'):
            if self.store.token:
                access_token, refresh_token, expires_at = params
                self.store.token.update({
                    'access_token': access_token,
                    'refresh_token': refresh_token,
                    'expires_at': expires_at,
                })
        elif statement.startswith('delete from mercadolivre_oauth_tokens'):
            self.store.token = None

        return OAuthCursor()


class OAuthStore:
    def __init__(self):
        self.states = {}
        self.token = None
        self.lock = threading.RLock()

    def connect(self):
        return OAuthConnection(self)


class MercadoLivreOAuthTests(unittest.TestCase):
    client_secret = 'test-client-secret'
    authorization_code = 'test-authorization-code'
    access_token = 'test-access-token'
    refresh_token = 'test-refresh-token'

    def setUp(self):
        self.store = OAuthStore()
        self.connection_patch = patch.object(
            mercadolivre_app,
            'obter_conexao',
            self.store.connect
        )
        self.connection_patch.start()
        self.config_patches = [
            patch.object(mercadolivre_app, 'MERCADOLIVRE_CLIENT_ID', 'test-client-id'),
            patch.object(
                mercadolivre_app,
                'MERCADOLIVRE_CLIENT_SECRET',
                self.client_secret
            ),
            patch.object(
                mercadolivre_app,
                'MERCADOLIVRE_REDIRECT_URI',
                'https://app.example.test/auth/mercadolivre/callback'
            ),
            patch.object(
                mercadolivre_app,
                'MERCADOLIVRE_TOKEN_ENCRYPTION_KEY',
                Fernet.generate_key().decode('ascii')
            ),
        ]
        for config_patch in self.config_patches:
            config_patch.start()
        self.client = mercadolivre_app.app.test_client()

    def tearDown(self):
        for config_patch in reversed(self.config_patches):
            config_patch.stop()
        self.connection_patch.stop()

    def admin_client(self):
        client = mercadolivre_app.app.test_client()
        with client.session_transaction() as flask_session:
            flask_session['admin_logged_in'] = True
            flask_session['_csrf_token'] = 'test-csrf-token'
        return client

    def begin_authorization(self, client=None):
        client = client or self.admin_client()
        response = client.post(
            '/auth/mercadolivre/authorize',
            data={'_csrf_token': 'test-csrf-token'}
        )
        query = urllib.parse.parse_qs(
            urllib.parse.urlsplit(response.headers['Location']).query
        )
        return client, response, query

    def token_response(self, access_token=None, refresh_token=None, user_id=1234):
        return {
            'access_token': access_token or self.access_token,
            'token_type': 'bearer',
            'expires_in': 21600,
            'scope': 'offline_access read write',
            'user_id': user_id,
            'refresh_token': refresh_token or self.refresh_token,
        }

    def seed_expired_tokens(self):
        fernet = Fernet(
            mercadolivre_app.MERCADOLIVRE_TOKEN_ENCRYPTION_KEY.encode('ascii')
        )
        self.store.token = {
            'account_id': '1234',
            'access_token': fernet.encrypt(b'expired-access-token').decode('ascii'),
            'refresh_token': fernet.encrypt(b'old-refresh-token').decode('ascii'),
            'expires_at': datetime.now(timezone.utc) - timedelta(seconds=1),
        }

    def callback_for(self, client, query, **params):
        callback_params = {'state': query['state'][0], **params}
        return client.get(
            '/auth/mercadolivre/callback?'
            + urllib.parse.urlencode(callback_params)
        )

    def test_authorization_route_requires_admin_login(self):
        get_response = self.client.get('/auth/mercadolivre/authorize')
        self.assertEqual(get_response.status_code, 405)

        response = self.client.post(
            '/auth/mercadolivre/authorize',
            data={'_csrf_token': 'test-csrf-token'}
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn('/login', response.headers['Location'])
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
        self.assertFalse(self.store.states)

    def test_authorization_route_requires_valid_csrf(self):
        client = self.admin_client()

        missing_csrf = client.post('/auth/mercadolivre/authorize')
        self.assertEqual(missing_csrf.status_code, 400)
        self.assertEqual(missing_csrf.headers['Cache-Control'], 'no-store')
        self.assertEqual(missing_csrf.headers['Referrer-Policy'], 'no-referrer')

        wrong_csrf = client.post(
            '/auth/mercadolivre/authorize',
            data={'_csrf_token': 'invalid-csrf-token'}
        )
        self.assertEqual(wrong_csrf.status_code, 400)
        self.assertFalse(self.store.states)

    def test_authorization_generates_session_bound_state_and_pkce_challenge(self):
        client, response, query = self.begin_authorization()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
        location = urllib.parse.urlsplit(response.headers['Location'])
        self.assertEqual(
            f'{location.scheme}://{location.netloc}{location.path}',
            mercadolivre_app.MERCADOLIVRE_AUTHORIZATION_URL
        )
        self.assertEqual(query['response_type'], ['code'])
        self.assertEqual(query['client_id'], ['test-client-id'])
        self.assertEqual(query['redirect_uri'], [
            'https://app.example.test/auth/mercadolivre/callback'
        ])
        self.assertEqual(query['code_challenge_method'], ['S256'])
        state = query['state'][0]
        self.assertEqual(len(state), 43)
        state_hash = hashlib.sha256(state.encode('utf-8')).hexdigest()
        self.assertIn(state_hash, self.store.states)
        self.assertNotIn(state, self.store.states)

        with client.session_transaction() as flask_session:
            session_nonce = flask_session['_mercadolivre_oauth_session']
        state_row = self.store.states[state_hash]
        self.assertEqual(
            state_row['session_hash'],
            hashlib.sha256(session_nonce.encode('utf-8')).hexdigest()
        )
        fernet = Fernet(
            mercadolivre_app.MERCADOLIVRE_TOKEN_ENCRYPTION_KEY.encode('ascii')
        )
        code_verifier = fernet.decrypt(state_row['verifier'].encode('ascii'))
        expected_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier).digest()
        ).rstrip(b'=').decode('ascii')
        self.assertEqual(query['code_challenge'], [expected_challenge])

    def test_callback_rejects_invalid_state(self):
        client, _, _ = self.begin_authorization()

        response = client.get(
            '/auth/mercadolivre/callback?state=not-the-issued-state&code=hidden-code'
        )

        self.assertEqual(response.status_code, 400)
        self.assertNotIn(b'hidden-code', response.data)
        self.assertFalse(self.store.token)

    def test_callback_rejects_state_from_another_session(self):
        _, _, query = self.begin_authorization()
        other_client = self.admin_client()

        response = other_client.get(
            '/auth/mercadolivre/callback?'
            + urllib.parse.urlencode({
                'state': query['state'][0],
                'code': self.authorization_code,
            })
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.store.token)

    def test_callback_rejects_expired_state(self):
        client, _, query = self.begin_authorization()
        state_hash = hashlib.sha256(query['state'][0].encode('utf-8')).hexdigest()
        self.store.states[state_hash]['expires_at'] = (
            datetime.now(timezone.utc) - timedelta(seconds=1)
        )

        response = self.callback_for(
            client,
            query,
            code=self.authorization_code
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.store.token)

    def test_callback_rejects_reused_state(self):
        client, _, query = self.begin_authorization()
        with patch.object(
            mercadolivre_app,
            '_abrir_requisicao_token_mercadolivre',
            return_value=BytesIO(json.dumps(self.token_response()).encode('utf-8'))
        ):
            first_response = self.callback_for(
                client,
                query,
                code=self.authorization_code
            )
            second_response = self.callback_for(
                client,
                query,
                code=self.authorization_code
            )

        self.assertEqual(first_response.status_code, 302)
        self.assertEqual(second_response.status_code, 400)

    def test_callback_rejects_duplicate_query_parameters(self):
        client, _, query = self.begin_authorization()
        state = query['state'][0]
        cases = [
            [('state', state), ('state', 'other-state'), ('code', self.authorization_code)],
            [('state', state), ('code', self.authorization_code), ('code', 'other-code')],
            [('state', state), ('error', 'access_denied'), ('error', 'other_error')],
        ]
        with patch.object(
            mercadolivre_app,
            '_abrir_requisicao_token_mercadolivre'
        ) as token_request:
            for params in cases:
                response = client.get(
                    '/auth/mercadolivre/callback?'
                    + urllib.parse.urlencode(params)
                )
                self.assertEqual(response.status_code, 400)
                self.assertNotIn(b'other-code', response.data)
                self.assertNotIn(b'access_denied', response.data)

        token_request.assert_not_called()
        self.assertIsNone(self.store.token)

    def test_callback_requires_admin_session_before_exchanging_code(self):
        client, _, query = self.begin_authorization()
        with client.session_transaction() as flask_session:
            flask_session.pop('admin_logged_in', None)

        with patch.object(
            mercadolivre_app,
            '_abrir_requisicao_token_mercadolivre'
        ) as token_request:
            response = self.callback_for(
                client,
                query,
                code=self.authorization_code
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/login'))
        token_request.assert_not_called()
        self.assertIsNone(self.store.token)
        state_hash = hashlib.sha256(query['state'][0].encode('utf-8')).hexdigest()
        self.assertTrue(self.store.states[state_hash]['consumed'])

    def test_callback_rejects_whitespace_code_after_consuming_valid_state(self):
        client, _, query = self.begin_authorization()
        with patch.object(
            mercadolivre_app,
            '_abrir_requisicao_token_mercadolivre'
        ) as token_request:
            response = self.callback_for(client, query, code='   ')

        self.assertEqual(response.status_code, 400)
        token_request.assert_not_called()
        state_hash = hashlib.sha256(query['state'][0].encode('utf-8')).hexdigest()
        self.assertTrue(self.store.states[state_hash]['consumed'])

    def test_callback_exchanges_code_and_persists_encrypted_tokens(self):
        client, _, query = self.begin_authorization()
        captured_logs = io.StringIO()
        handler = logging.StreamHandler(captured_logs)
        mercadolivre_app.app.logger.addHandler(handler)
        try:
            with patch.object(
                mercadolivre_app,
                '_abrir_requisicao_token_mercadolivre',
                return_value=BytesIO(json.dumps(self.token_response()).encode('utf-8'))
            ) as urlopen:
                response = self.callback_for(
                    client,
                    query,
                    code=self.authorization_code
                )
        finally:
            mercadolivre_app.app.logger.removeHandler(handler)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/admin'))
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, mercadolivre_app.MERCADOLIVRE_TOKEN_URL)
        self.assertEqual(request.method, 'POST')
        self.assertEqual(request.get_header('Content-type'), 'application/x-www-form-urlencoded')
        parameters = urllib.parse.parse_qs(request.data.decode('utf-8'))
        self.assertEqual(parameters['grant_type'], ['authorization_code'])
        self.assertEqual(parameters['client_id'], ['test-client-id'])
        self.assertEqual(parameters['client_secret'], [self.client_secret])
        self.assertEqual(parameters['code'], [self.authorization_code])
        self.assertEqual(parameters['redirect_uri'], [
            'https://app.example.test/auth/mercadolivre/callback'
        ])
        self.assertEqual(
            parameters['code_verifier'],
            [mercadolivre_app.descriptografar_token_mercadolivre(
                self.store.states[
                    hashlib.sha256(query['state'][0].encode('utf-8')).hexdigest()
                ]['verifier']
            )]
        )
        self.assertEqual(self.store.token['account_id'], '1234')
        self.assertNotIn(self.access_token, self.store.token['access_token'])
        self.assertNotIn(self.refresh_token, self.store.token['refresh_token'])
        fernet = Fernet(
            mercadolivre_app.MERCADOLIVRE_TOKEN_ENCRYPTION_KEY.encode('ascii')
        )
        self.assertEqual(
            fernet.decrypt(self.store.token['access_token'].encode('ascii')).decode(),
            self.access_token
        )
        self.assertEqual(
            fernet.decrypt(self.store.token['refresh_token'].encode('ascii')).decode(),
            self.refresh_token
        )
        self.assertNotIn(self.client_secret, response.get_data(as_text=True))
        self.assertNotIn(self.authorization_code, response.get_data(as_text=True))
        self.assertNotIn(self.access_token, captured_logs.getvalue())
        self.assertNotIn(self.refresh_token, captured_logs.getvalue())
        self.assertNotIn(self.client_secret, captured_logs.getvalue())
        with client.session_transaction() as flask_session:
            self.assertNotIn('access_token', flask_session)
            self.assertNotIn('refresh_token', flask_session)

    def test_callback_handles_user_cancellation_without_token_request(self):
        client, _, query = self.begin_authorization()
        with patch.object(mercadolivre_app, '_abrir_requisicao_token_mercadolivre') as urlopen:
            response = self.callback_for(
                client,
                query,
                error='access_denied',
                error_description='not-reflected'
            )

        self.assertEqual(response.status_code, 302)
        urlopen.assert_not_called()
        self.assertNotIn(b'access_denied', response.data)
        self.assertNotIn(b'not-reflected', response.data)

    def test_callback_rejects_missing_code_after_consuming_valid_state(self):
        client, _, query = self.begin_authorization()

        response = self.callback_for(client, query)

        self.assertEqual(response.status_code, 400)
        state_hash = hashlib.sha256(query['state'][0].encode('utf-8')).hexdigest()
        self.assertTrue(self.store.states[state_hash]['consumed'])

    def test_callback_hides_http_error_and_does_not_persist_tokens(self):
        client, _, query = self.begin_authorization()
        body = json.dumps({
            'error': 'invalid_grant',
            'description': self.client_secret,
            'refresh_token': self.refresh_token,
        }).encode('utf-8')
        http_error = urllib.error.HTTPError(
            mercadolivre_app.MERCADOLIVRE_TOKEN_URL,
            400,
            'Bad Request',
            {},
            BytesIO(body)
        )
        with patch.object(
            mercadolivre_app,
            '_abrir_requisicao_token_mercadolivre',
            side_effect=http_error
        ):
            response = self.callback_for(
                client,
                query,
                code=self.authorization_code
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/admin'))
        response_text = response.get_data(as_text=True)
        for secret in (
            self.client_secret,
            self.authorization_code,
            self.refresh_token,
        ):
            self.assertNotIn(secret, response_text)
        self.assertIsNone(self.store.token)

    def test_callback_rejects_invalid_token_response(self):
        client, _, query = self.begin_authorization()
        invalid_response = {
            'access_token': self.access_token,
            'token_type': 'bearer',
            'expires_in': 21600,
            'user_id': 1234,
        }
        with patch.object(
            mercadolivre_app,
            '_abrir_requisicao_token_mercadolivre',
            return_value=BytesIO(json.dumps(invalid_response).encode('utf-8'))
        ):
            response = self.callback_for(
                client,
                query,
                code=self.authorization_code
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/admin'))
        self.assertIsNone(self.store.token)
        self.assertNotIn(self.access_token, response.get_data(as_text=True))
        with client.session_transaction() as flask_session:
            flashes = flask_session.get('_flashes', [])
        self.assertIn(
            ('error', 'Não foi possível concluir a autorização do Mercado Livre.'),
            flashes
        )

    def test_callback_handles_invalid_json_response(self):
        client, _, query = self.begin_authorization()
        with patch.object(
            mercadolivre_app,
            '_abrir_requisicao_token_mercadolivre',
            return_value=BytesIO(b'not-json')
        ):
            response = self.callback_for(
                client,
                query,
                code=self.authorization_code
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/admin'))
        self.assertIsNone(self.store.token)
        with client.session_transaction() as flask_session:
            flashes = flask_session.get('_flashes', [])
        self.assertIn(
            ('error', 'Não foi possível concluir a autorização do Mercado Livre.'),
            flashes
        )

    def test_authorization_route_redirects_with_flash_when_not_configured(self):
        client = self.admin_client()
        with patch.object(mercadolivre_app, 'MERCADOLIVRE_CLIENT_ID', None):
            response = client.post(
                '/auth/mercadolivre/authorize',
                data={'_csrf_token': 'test-csrf-token'}
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/admin'))
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
        self.assertFalse(self.store.states)
        with client.session_transaction() as flask_session:
            flashes = flask_session.get('_flashes', [])
        self.assertEqual(
            flashes,
            [('error', 'A integração do Mercado Livre não está configurada corretamente.')]
        )
        for category, message in flashes:
            for env_name in (
                'MERCADOLIVRE_CLIENT_ID',
                'MERCADOLIVRE_CLIENT_SECRET',
                'MERCADOLIVRE_REDIRECT_URI',
                'MERCADOLIVRE_TOKEN_ENCRYPTION_KEY',
            ):
                self.assertNotIn(env_name, message)

    def test_callback_redirects_with_flash_when_not_configured(self):
        client = self.admin_client()
        with patch.object(mercadolivre_app, 'MERCADOLIVRE_TOKEN_ENCRYPTION_KEY', None):
            response = client.get('/auth/mercadolivre/callback?code=hidden-code')

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/admin'))
        self.assertNotIn(b'hidden-code', response.data)
        self.assertIsNone(self.store.token)
        with client.session_transaction() as flask_session:
            flashes = flask_session.get('_flashes', [])
        self.assertIn(
            ('error', 'A integração do Mercado Livre não está configurada corretamente.'),
            flashes
        )

    def test_callback_handles_decryption_error_without_token_request(self):
        client, _, query = self.begin_authorization()
        different_key = Fernet.generate_key().decode('ascii')
        with (
            patch.object(
                mercadolivre_app,
                'MERCADOLIVRE_TOKEN_ENCRYPTION_KEY',
                different_key
            ),
            patch.object(mercadolivre_app, '_abrir_requisicao_token_mercadolivre') as urlopen,
        ):
            response = self.callback_for(
                client,
                query,
                code=self.authorization_code
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/admin'))
        urlopen.assert_not_called()
        self.assertIsNone(self.store.token)
        response_text = response.get_data(as_text=True)
        self.assertNotIn(self.authorization_code, response_text)
        self.assertNotIn(different_key, response_text)
        with client.session_transaction() as flask_session:
            flashes = flask_session.get('_flashes', [])
        self.assertTrue(any(
            category == 'error' and 'chave de criptografia' in message
            for category, message in flashes
        ))

    def test_refresh_rotates_and_persists_both_tokens(self):
        self.seed_expired_tokens()
        payload = self.token_response(
            access_token='rotated-access-token',
            refresh_token='rotated-refresh-token'
        )
        with patch.object(
            mercadolivre_app,
            '_abrir_requisicao_token_mercadolivre',
            return_value=BytesIO(json.dumps(payload).encode('utf-8'))
        ) as urlopen:
            access_token = mercadolivre_app.obter_token_mercadolivre()

        self.assertEqual(access_token, 'rotated-access-token')
        parameters = urllib.parse.parse_qs(
            urlopen.call_args.args[0].data.decode('utf-8')
        )
        self.assertEqual(parameters['grant_type'], ['refresh_token'])
        self.assertEqual(parameters['refresh_token'], ['old-refresh-token'])
        self.assertEqual(parameters['client_secret'], [self.client_secret])
        fernet = Fernet(
            mercadolivre_app.MERCADOLIVRE_TOKEN_ENCRYPTION_KEY.encode('ascii')
        )
        self.assertEqual(
            fernet.decrypt(self.store.token['access_token'].encode('ascii')).decode(),
            'rotated-access-token'
        )
        self.assertEqual(
            fernet.decrypt(self.store.token['refresh_token'].encode('ascii')).decode(),
            'rotated-refresh-token'
        )
        self.assertGreater(self.store.token['expires_at'], datetime.now(timezone.utc))

    def test_valid_token_is_decrypted_without_refresh(self):
        fernet = Fernet(
            mercadolivre_app.MERCADOLIVRE_TOKEN_ENCRYPTION_KEY.encode('ascii')
        )
        self.store.token = {
            'account_id': '1234',
            'access_token': fernet.encrypt(b'current-access-token').decode('ascii'),
            'refresh_token': fernet.encrypt(b'current-refresh-token').decode('ascii'),
            'expires_at': datetime.now(timezone.utc) + timedelta(hours=1),
        }

        with patch.object(mercadolivre_app, '_abrir_requisicao_token_mercadolivre') as urlopen:
            access_token = mercadolivre_app.obter_token_mercadolivre()

        self.assertEqual(access_token, 'current-access-token')
        urlopen.assert_not_called()

    def test_revoked_refresh_token_is_deleted_and_requires_reauthorization(self):
        self.seed_expired_tokens()
        http_error = urllib.error.HTTPError(
            mercadolivre_app.MERCADOLIVRE_TOKEN_URL,
            400,
            'Bad Request',
            {},
            BytesIO(b'{"error":"invalid_grant"}')
        )
        with patch.object(
            mercadolivre_app,
            '_abrir_requisicao_token_mercadolivre',
            side_effect=http_error
        ):
            with self.assertRaises(
                mercadolivre_app.MercadoLivreAuthorizationRequired
            ):
                mercadolivre_app.obter_token_mercadolivre()

        self.assertIsNone(self.store.token)

    def test_refresh_network_failure_does_not_return_expired_token(self):
        self.seed_expired_tokens()
        with patch.object(
            mercadolivre_app,
            '_abrir_requisicao_token_mercadolivre',
            side_effect=urllib.error.URLError('offline')
        ):
            with self.assertRaises(mercadolivre_app.MercadoLivreOAuthError):
                mercadolivre_app.obter_token_mercadolivre()

        self.assertIsNotNone(self.store.token)

    def test_concurrent_refresh_requests_share_one_rotated_token(self):
        self.seed_expired_tokens()
        calls = []
        calls_lock = threading.Lock()

        def delayed_refresh(request, timeout):
            with calls_lock:
                calls.append(request)
            time.sleep(0.05)
            return BytesIO(json.dumps(
                self.token_response(
                    access_token='concurrent-access-token',
                    refresh_token='concurrent-refresh-token'
                )
            ).encode('utf-8'))

        with patch.object(
            mercadolivre_app,
            '_abrir_requisicao_token_mercadolivre',
            side_effect=delayed_refresh
        ):
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(
                    lambda _: mercadolivre_app.obter_token_mercadolivre(),
                    range(2)
                ))

        self.assertEqual(results, [
            'concurrent-access-token',
            'concurrent-access-token',
        ])
        self.assertEqual(len(calls), 1)

    def test_token_request_does_not_follow_http_redirects_and_keeps_timeout(self):
        calls = []

        class StubHTTPSHandler(urllib.request.HTTPSHandler):
            def https_open(self, req):
                calls.append((req.full_url, req.timeout))
                response = urllib.response.addinfourl(
                    BytesIO(b''),
                    {'Location': 'https://attacker.example/oauth/token'},
                    req.full_url,
                    code=307
                )
                response.msg = 'Temporary Redirect'
                return response

        real_build_opener = urllib.request.build_opener

        def stub_build_opener(*handlers):
            return real_build_opener(StubHTTPSHandler, *handlers)

        with patch('urllib.request.build_opener', side_effect=stub_build_opener):
            with self.assertRaises(mercadolivre_app.MercadoLivreOAuthError) as ctx:
                mercadolivre_app.requisitar_token_mercadolivre({
                    'grant_type': 'authorization_code',
                    'client_id': 'test-client-id',
                    'client_secret': self.client_secret,
                    'code': self.authorization_code,
                    'redirect_uri': 'https://app.example.test/auth/mercadolivre/callback',
                })

        self.assertEqual(calls, [(mercadolivre_app.MERCADOLIVRE_TOKEN_URL, 20)])
        self.assertIn('HTTP 307', str(ctx.exception))
        self.assertNotIn(self.client_secret, str(ctx.exception))
        self.assertNotIn(self.authorization_code, str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
