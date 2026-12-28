import os
import re
import unittest
from io import BytesIO
from unittest.mock import patch

from flask import session as flask_session


class FakeCursor:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def fetchone(self):
        return None

    def fetchall(self):
        return []

    def executemany(self, *args, **kwargs):
        return self


class FakeConnection:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def execute(self, *args, **kwargs):
        return FakeCursor()

    def cursor(self):
        return FakeCursor()


with patch.dict(os.environ, {
    'DATABASE_URL': 'postgresql://test:test@localhost/test',
    'ADMIN_USERNAME': 'test-admin',
    'ADMIN_PASSWORD': 'test-password',
    'FLASK_SECRET_KEY': 'test-session-key',
}), patch('psycopg.connect', return_value=FakeConnection()):
    import app as instagram_app

instagram_app.obter_conexao = FakeConnection


class InstagramAutomationTests(unittest.TestCase):
    def test_post_url_is_canonicalized_and_query_string_removed(self):
        self.assertEqual(
            instagram_app.normalizar_url_instagram(
                'https://www.instagram.com/reel/AbC_123/?igsh=tracking'
            ),
            'https://www.instagram.com/reel/AbC_123/'
        )

    def test_keyword_matching_ignores_case_and_accents_but_respects_word_boundaries(self):
        self.assertTrue(
            instagram_app.comentario_corresponde(
                'ME MANDA o link, por favor!',
                ['manda o link']
            )
        )
        self.assertTrue(
            instagram_app.comentario_corresponde('Eu QUERO!', ['quero'])
        )
        self.assertFalse(
            instagram_app.comentario_corresponde('querosene', ['quero'])
        )

    def test_comment_uses_configured_post_product_and_shared_whatsapp_link(self):
        with (
            patch.object(instagram_app, 'obter_publicacao', return_value={
                'nome_produto': 'Bola',
                'link_produto': 'https://loja.example/bola',
                'palavras_chave': ['quero'],
            }),
            patch.object(instagram_app, 'obter_configuracao', return_value='https://chat.whatsapp.com/grupo'),
            patch.object(instagram_app, 'obter_respostas_comentarios', return_value=[
                'Resposta pública A',
                'Resposta pública B',
            ]),
            patch.object(instagram_app, 'registrar_comentario'),
            patch.object(instagram_app, 'reivindicar_envio', return_value=True),
            patch.object(instagram_app, 'curtir_comentario', return_value=True) as curtida,
            patch.object(instagram_app, 'enviar_resposta_publica', return_value=True) as resposta_publica,
            patch.object(instagram_app, 'enviar_resposta_privada', return_value=True) as direct,
            patch.object(instagram_app, 'atualizar_status_envio'),
        ):
            instagram_app.processar_comentario('ig-account', 'comment-1', 'media-1', 'EU QUERO!')

        curtida.assert_called_once_with('ig-account', 'comment-1')
        self.assertEqual(resposta_publica.call_count, 1)
        self.assertIn(resposta_publica.call_args.args[1], ['Resposta pública A', 'Resposta pública B'])
        direct.assert_called_once_with(
            'ig-account',
            'comment-1',
            'Bola',
            'https://loja.example/bola',
            'https://chat.whatsapp.com/grupo'
        )

    def test_direct_contains_product_and_shared_whatsapp_buttons(self):
        with patch.object(instagram_app, 'enviar_requisicao_meta', return_value=True) as request_meta:
            sucesso = instagram_app.enviar_resposta_privada(
                'ig-account',
                'comment-1',
                'Bicicleta',
                'https://loja.example/bicicleta',
                'https://chat.whatsapp.com/grupo'
            )

        self.assertTrue(sucesso)
        url, payload = request_meta.call_args.args
        self.assertIn('/ig-account/messages', url)
        buttons = payload['message']['attachment']['payload']['buttons']
        self.assertEqual(
            buttons,
            [
                {
                    'type': 'web_url',
                    'url': 'https://loja.example/bicicleta',
                    'title': 'VER PRODUTO',
                },
                {
                    'type': 'web_url',
                    'url': 'https://chat.whatsapp.com/grupo',
                    'title': 'OFERTAS NO WHATSAPP',
                },
            ]
        )
        self.assertIn(
            'grupo de ofertas no WhatsApp',
            payload['message']['attachment']['payload']['text']
        )
        self.assertLessEqual(len(buttons[1]['title']), 20)

    def test_direct_without_whatsapp_has_only_product_button(self):
        with patch.object(instagram_app, 'enviar_requisicao_meta', return_value=True) as request_meta:
            sucesso = instagram_app.enviar_resposta_privada(
                'ig-account',
                'comment-2',
                'Bicicleta',
                'https://loja.example/bicicleta'
            )

        self.assertTrue(sucesso)
        payload = request_meta.call_args.args[1]
        self.assertEqual(
            payload['message']['attachment']['payload']['buttons'],
            [{'type': 'web_url', 'url': 'https://loja.example/bicicleta', 'title': 'VER PRODUTO'}]
        )
        self.assertNotIn('grupo de ofertas no WhatsApp', payload['message']['attachment']['payload']['text'])

    def test_comment_sends_direct_when_whatsapp_link_is_not_configured(self):
        with (
            patch.object(instagram_app, 'obter_publicacao', return_value={
                'nome_produto': 'Bola',
                'link_produto': 'https://loja.example/bola',
                'palavras_chave': ['quero'],
            }),
            patch.object(instagram_app, 'obter_configuracao', return_value=''),
            patch.object(instagram_app, 'obter_respostas_comentarios', return_value=[
                'Resposta pública A',
            ]),
            patch.object(instagram_app, 'registrar_comentario'),
            patch.object(instagram_app, 'reivindicar_envio', return_value=True),
            patch.object(instagram_app, 'curtir_comentario', return_value=True),
            patch.object(instagram_app, 'enviar_resposta_publica', return_value=True),
            patch.object(instagram_app, 'enviar_resposta_privada', return_value=True) as direct,
            patch.object(instagram_app, 'atualizar_status_envio'),
        ):
            instagram_app.processar_comentario('ig-account', 'comment-2', 'media-1', 'EU QUERO!')

        direct.assert_called_once_with(
            'ig-account',
            'comment-2',
            'Bola',
            'https://loja.example/bola',
            ''
        )

    def test_comment_like_uses_instagram_user_likes_endpoint(self):
        with patch.object(instagram_app, 'enviar_requisicao_meta', return_value=True) as request_meta:
            sucesso = instagram_app.curtir_comentario('ig-account', 'comment-3')

        self.assertTrue(sucesso)
        url, payload = request_meta.call_args.args
        self.assertEqual(
            url,
            f'https://graph.facebook.com/{instagram_app.GRAPH_API_VERSION}/ig-account/likes'
        )
        self.assertEqual(payload, {'comment_id': 'comment-3'})

    def test_comment_without_matching_keyword_is_not_liked(self):
        with (
            patch.object(instagram_app, 'obter_publicacao', return_value={
                'palavras_chave': ['quero'],
            }),
            patch.object(instagram_app, 'curtir_comentario') as curtida,
        ):
            instagram_app.processar_comentario('ig-account', 'comment-6', 'media-1', 'Olá!')

        curtida.assert_not_called()

    def test_meta_request_returns_false_when_api_reports_unsuccessful_operation(self):
        with (
            patch.object(instagram_app, 'INSTAGRAM_ACCESS_TOKEN', 'test-token'),
            patch('urllib.request.urlopen', return_value=BytesIO(b'{"success": false}')),
        ):
            sucesso = instagram_app.enviar_requisicao_meta(
                'https://graph.facebook.com/example',
                {'comment_id': 'comment-5'}
            )

        self.assertFalse(sucesso)

    def test_comment_like_failure_does_not_block_reply_or_direct(self):
        with (
            patch.object(instagram_app, 'obter_publicacao', return_value={
                'nome_produto': 'Bola',
                'link_produto': 'https://loja.example/bola',
                'palavras_chave': ['quero'],
            }),
            patch.object(instagram_app, 'obter_configuracao', return_value=''),
            patch.object(instagram_app, 'obter_respostas_comentarios', return_value=['Resposta pública']),
            patch.object(instagram_app, 'registrar_comentario'),
            patch.object(instagram_app, 'reivindicar_envio', return_value=True),
            patch.object(instagram_app, 'curtir_comentario', return_value=False),
            patch.object(instagram_app, 'enviar_resposta_publica', return_value=True) as resposta_publica,
            patch.object(instagram_app, 'enviar_resposta_privada', return_value=True) as direct,
            patch.object(instagram_app, 'atualizar_status_envio') as atualizar_status,
        ):
            instagram_app.processar_comentario('ig-account', 'comment-4', 'media-1', 'EU QUERO!')

        resposta_publica.assert_called_once()
        direct.assert_called_once()
        atualizar_status.assert_any_call('comment-4', 'curtida', False)

    def test_saving_one_response_without_whatsapp_is_valid(self):
        with instagram_app.app.test_request_context(
            '/admin/configuracoes',
            method='POST',
            data={
                '_csrf_token': 'csrf-token',
                'link_whatsapp': '',
                'respostas': ['Resposta A'],
            }
        ):
            flask_session['admin_logged_in'] = True
            flask_session['_csrf_token'] = 'csrf-token'
            with patch.object(instagram_app, 'salvar_configuracao_painel') as save:
                response = instagram_app.salvar_configuracoes()

        self.assertEqual(response.status_code, 302)
        save.assert_called_once_with('', ['Resposta A'])

    def test_saving_more_than_five_responses_is_rejected(self):
        with instagram_app.app.test_request_context(
            '/admin/configuracoes',
            method='POST',
            data={
                '_csrf_token': 'csrf-token',
                'link_whatsapp': '',
                'respostas': [
                    'Resposta 1',
                    'Resposta 2',
                    'Resposta 3',
                    'Resposta 4',
                    'Resposta 5',
                    'Resposta 6',
                ],
            }
        ):
            flask_session['admin_logged_in'] = True
            flask_session['_csrf_token'] = 'csrf-token'
            with patch.object(instagram_app, 'salvar_configuracao_painel') as save:
                response = instagram_app.salvar_configuracoes()

        self.assertEqual(response.status_code, 302)
        save.assert_not_called()

    def test_saving_panel_configuration_uses_cursor_batch_insert(self):
        instagram_app.salvar_configuracao_painel(
            'https://chat.whatsapp.com/grupo',
            [
                'Resposta pública 1',
                'Resposta pública 2',
                'Resposta pública 3',
                'Resposta pública 4',
                'Resposta pública 5',
            ]
        )

    def test_webhook_stores_account_id_before_processing_changes(self):
        client = instagram_app.app.test_client()
        with patch.object(instagram_app, 'salvar_instagram_id') as save_account_id:
            response = client.post('/webhook', json={
                'entry': [{'id': 'instagram-account-id', 'changes': []}]
            })

        self.assertEqual(response.status_code, 200)
        save_account_id.assert_called_once_with('instagram-account-id')

    def test_mercadolivre_callback_redirects_with_flash_when_not_configured(self):
        client = instagram_app.app.test_client()
        response = client.get(
            '/auth/mercadolivre/callback?code=private-authorization-code'
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/admin'))
        self.assertNotIn(b'private-authorization-code', response.data)
        self.assertNotIn('private-authorization-code', response.headers['Location'])
        with client.session_transaction() as flask_session:
            flashes = flask_session.get('_flashes', [])
        self.assertIn(
            ('error', 'A integração do Mercado Livre não está configurada corretamente.'),
            flashes
        )

    def test_mercadolivre_callback_rejects_provider_error_without_valid_state(self):
        with (
            patch.object(instagram_app, 'MERCADOLIVRE_CLIENT_ID', 'test-client-id'),
            patch.object(instagram_app, 'MERCADOLIVRE_CLIENT_SECRET', 'test-client-secret'),
            patch.object(
                instagram_app,
                'MERCADOLIVRE_REDIRECT_URI',
                'https://app.example.test/auth/mercadolivre/callback'
            ),
            patch.object(
                instagram_app,
                'MERCADOLIVRE_TOKEN_ENCRYPTION_KEY',
                'MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY='
            ),
        ):
            response = instagram_app.app.test_client().get(
                '/auth/mercadolivre/callback?error=access_denied'
            )

        self.assertEqual(response.status_code, 400)
        self.assertNotIn(b'access_denied', response.data)
        self.assertIn(
            'Resposta OAuth inválida ou expirada.'.encode(),
            response.data
        )

    def test_mercadolivre_callback_rejects_missing_state_and_code(self):
        with (
            patch.object(instagram_app, 'MERCADOLIVRE_CLIENT_ID', 'test-client-id'),
            patch.object(instagram_app, 'MERCADOLIVRE_CLIENT_SECRET', 'test-client-secret'),
            patch.object(
                instagram_app,
                'MERCADOLIVRE_REDIRECT_URI',
                'https://app.example.test/auth/mercadolivre/callback'
            ),
            patch.object(
                instagram_app,
                'MERCADOLIVRE_TOKEN_ENCRYPTION_KEY',
                'MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY='
            ),
        ):
            response = instagram_app.app.test_client().get('/auth/mercadolivre/callback')

        self.assertEqual(response.status_code, 400)
        self.assertIn(
            'Resposta OAuth inválida ou expirada.'.encode(),
            response.data
        )

    def test_admin_requires_login_and_accepts_configured_credentials(self):
        client = instagram_app.app.test_client()
        response = client.get('/admin')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login', response.headers['Location'])

        login_page = client.get('/login')
        self.assertIn(b'/static/css/login.css', login_page.data)
        login_css = client.get('/static/css/login.css')
        self.assertEqual(login_css.status_code, 200)
        login_css.close()
        token = re.search(
            rb'name="_csrf_token" value="([^"]+)"',
            login_page.data
        ).group(1).decode()
        response = client.post('/login', data={
            '_csrf_token': token,
            'username': 'test-admin',
            'password': 'test-password',
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('/admin'))

        dashboard = client.get('/admin')
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b'Painel de automa', dashboard.data)
        self.assertIn(b'action="/auth/mercadolivre/authorize"', dashboard.data)
        self.assertIn(b'method="post"', dashboard.data)
        self.assertIn(b'Conectar conta do Mercado Livre', dashboard.data)
        self.assertEqual(dashboard.data.count(b'<textarea id="resposta-'), 1)
        self.assertIn(b'Adicionar outra resposta', dashboard.data)
        self.assertIn('serão curtidos'.encode(), dashboard.data)
        self.assertIn(b'/static/css/dashboard.css', dashboard.data)
        self.assertIn(b'/static/js/dashboard.js', dashboard.data)
        self.assertNotIn(b'<style>', dashboard.data)
        dashboard_css = client.get('/static/css/dashboard.css')
        self.assertEqual(dashboard_css.status_code, 200)
        dashboard_css.close()
        dashboard_js = client.get('/static/js/dashboard.js')
        self.assertEqual(dashboard_js.status_code, 200)
        dashboard_js.close()


if __name__ == '__main__':
    unittest.main()
