import base64
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from functools import wraps

from cryptography.fernet import Fernet, InvalidToken
import psycopg
from dotenv import load_dotenv
from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

load_dotenv()

INSTAGRAM_ACCESS_TOKEN = os.getenv('INSTAGRAM_ACCESS_TOKEN')
WEBHOOK_VERIFY_TOKEN = os.getenv('WEBHOOK_VERIFY_TOKEN')
DATABASE_URL = os.getenv('DATABASE_URL')
ADMIN_USERNAME = os.getenv('ADMIN_USERNAME')
ADMIN_PASSWORD = os.getenv('ADMIN_PASSWORD')
FLASK_SECRET_KEY = os.getenv('FLASK_SECRET_KEY')
MERCADOLIVRE_CLIENT_ID = os.getenv('MERCADOLIVRE_CLIENT_ID')
MERCADOLIVRE_CLIENT_SECRET = os.getenv('MERCADOLIVRE_CLIENT_SECRET')
MERCADOLIVRE_REDIRECT_URI = os.getenv('MERCADOLIVRE_REDIRECT_URI')
MERCADOLIVRE_TOKEN_ENCRYPTION_KEY = os.getenv('MERCADOLIVRE_TOKEN_ENCRYPTION_KEY')
GRAPH_API_VERSION = 'v27.0'
MERCADOLIVRE_CALLBACK_PATH = '/auth/mercadolivre/callback'
MERCADOLIVRE_AUTHORIZATION_URL = 'https://auth.mercadolivre.com.br/authorization'
MERCADOLIVRE_TOKEN_URL = 'https://api.mercadolibre.com/oauth/token'
MERCADOLIVRE_OAUTH_STATE_TTL_SECONDS = 600
MERCADOLIVRE_TOKEN_REFRESH_WINDOW_SECONDS = 300
MERCADOLIVRE_WEBHOOK_PATH = '/webhook/mercadolivre'
MERCADOLIVRE_WEBHOOK_TOPICS = frozenset({'public_offers', 'public_candidates'})
MERCADOLIVRE_WEBHOOK_MAX_BODY_BYTES = 65536
MERCADOLIVRE_WEBHOOK_RESOURCE_RE = re.compile(r'^/[A-Za-z0-9._~/%:-]+$')

app = Flask(__name__)
app.secret_key = FLASK_SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=os.getenv('RENDER', '').lower() == 'true',
)


def obter_conexao():
    if not DATABASE_URL:
        raise RuntimeError('DATABASE_URL não configurada.')

    return psycopg.connect(DATABASE_URL)


def inicializar_banco():
    with obter_conexao() as conexao:
        conexao.execute('''
            CREATE TABLE IF NOT EXISTS comentarios_processados (
                comment_id TEXT PRIMARY KEY,
                status TEXT NOT NULL
            )
        ''')
        conexao.execute('''
            ALTER TABLE comentarios_processados
            ADD COLUMN IF NOT EXISTS post_media_id TEXT
        ''')
        conexao.execute('''
            ALTER TABLE comentarios_processados
            ADD COLUMN IF NOT EXISTS public_status TEXT NOT NULL DEFAULT 'pendente'
        ''')
        conexao.execute('''
            ALTER TABLE comentarios_processados
            ADD COLUMN IF NOT EXISTS dm_status TEXT NOT NULL DEFAULT 'pendente'
        ''')
        conexao.execute('''
            ALTER TABLE comentarios_processados
            ADD COLUMN IF NOT EXISTS like_status TEXT NOT NULL DEFAULT 'pendente'
        ''')
        conexao.execute('''
            UPDATE comentarios_processados
            SET dm_status = 'enviado'
            WHERE status = 'enviado' AND dm_status = 'pendente'
        ''')
        conexao.execute('''
            CREATE TABLE IF NOT EXISTS publicacoes (
                media_id TEXT PRIMARY KEY,
                permalink TEXT NOT NULL UNIQUE,
                nome_produto TEXT NOT NULL,
                link_produto TEXT NOT NULL,
                palavras_chave TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        ''')
        conexao.execute('''
            CREATE TABLE IF NOT EXISTS respostas_comentarios (
                id BIGSERIAL PRIMARY KEY,
                resposta TEXT NOT NULL UNIQUE
            )
        ''')
        conexao.execute('''
            CREATE TABLE IF NOT EXISTS configuracoes (
                chave TEXT PRIMARY KEY,
                valor TEXT NOT NULL
            )
        ''')
        conexao.execute('''
            CREATE TABLE IF NOT EXISTS mercadolivre_oauth_states (
                state_hash TEXT PRIMARY KEY,
                session_hash TEXT NOT NULL,
                code_verifier_encrypted TEXT NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL,
                consumed_at TIMESTAMPTZ
            )
        ''')
        conexao.execute('''
            CREATE INDEX IF NOT EXISTS mercadolivre_oauth_states_session_expiry_idx
            ON mercadolivre_oauth_states (session_hash, expires_at)
            WHERE consumed_at IS NULL
        ''')
        conexao.execute('''
            CREATE TABLE IF NOT EXISTS mercadolivre_oauth_tokens (
                id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
                account_id TEXT NOT NULL,
                access_token_encrypted TEXT NOT NULL,
                refresh_token_encrypted TEXT NOT NULL,
                expires_at TIMESTAMPTZ NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        ''')
        conexao.execute('''
            CREATE TABLE IF NOT EXISTS mercadolivre_webhook_notifications (
                id BIGSERIAL PRIMARY KEY,
                notification_key TEXT NOT NULL UNIQUE,
                external_id TEXT,
                topic TEXT NOT NULL,
                resource TEXT NOT NULL,
                user_id TEXT NOT NULL,
                application_id TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 1 CHECK (attempts >= 1),
                sent_at TIMESTAMPTZ,
                received_at TIMESTAMPTZ,
                status TEXT NOT NULL DEFAULT 'pendente'
                    CHECK (status IN ('pendente', 'enfileirado', 'processando', 'processado', 'erro')),
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        ''')
        conexao.execute('''
            CREATE INDEX IF NOT EXISTS mercadolivre_webhook_notifications_status_created_idx
            ON mercadolivre_webhook_notifications (status, created_at)
            WHERE status = 'pendente'
        ''')
        conexao.execute('''
            CREATE INDEX IF NOT EXISTS mercadolivre_webhook_notifications_topic_resource_idx
            ON mercadolivre_webhook_notifications (topic, resource)
        ''')


inicializar_banco()


def csrf_token():
    token = session.get('_csrf_token')
    if token is None:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return token


@app.context_processor
def inject_csrf_token():
    return {'csrf_token': csrf_token}


@app.after_request
def proteger_resposta_callback_mercadolivre(resposta):
    if request.endpoint in (
        'mercadolivre_callback',
        'mercadolivre_authorize',
        'mercadolivre_webhook',
    ):
        resposta.headers['Cache-Control'] = 'no-store'
        resposta.headers['Referrer-Policy'] = 'no-referrer'
    return resposta


def validar_csrf():
    recebido = request.form.get('_csrf_token', '')
    esperado = session.get('_csrf_token', '')
    if not esperado or not hmac.compare_digest(recebido, esperado):
        abort(400, description='Token de segurança inválido. Atualize a página e tente novamente.')


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if not session.get('admin_logged_in'):
            return redirect(url_for('login'))
        return view(*args, **kwargs)

    return wrapped_view


def obter_configuracao(chave):
    with obter_conexao() as conexao:
        resultado = conexao.execute(
            'SELECT valor FROM configuracoes WHERE chave = %s',
            (chave,)
        ).fetchone()
    return resultado[0] if resultado else None


def salvar_instagram_id(instagram_id):
    with obter_conexao() as conexao:
        conexao.execute(
            '''
            INSERT INTO configuracoes (chave, valor)
            VALUES ('instagram_account_id', %s)
            ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor
            ''',
            (str(instagram_id),)
        )


def obter_instagram_id():
    return os.getenv('INSTAGRAM_ACCOUNT_ID') or obter_configuracao('instagram_account_id')


class MercadoLivreOAuthError(RuntimeError):
    def __init__(self, message, provider_error=None):
        super().__init__(message)
        self.provider_error = provider_error


class MercadoLivreConfigurationError(MercadoLivreOAuthError):
    pass


class MercadoLivreAuthorizationRequired(MercadoLivreOAuthError):
    pass


def obter_cifrador_mercadolivre():
    if not MERCADOLIVRE_TOKEN_ENCRYPTION_KEY:
        raise MercadoLivreConfigurationError(
            'MERCADOLIVRE_TOKEN_ENCRYPTION_KEY não configurada.'
        )

    try:
        return Fernet(MERCADOLIVRE_TOKEN_ENCRYPTION_KEY.encode('ascii'))
    except (UnicodeEncodeError, TypeError, ValueError):
        raise MercadoLivreConfigurationError(
            'MERCADOLIVRE_TOKEN_ENCRYPTION_KEY inválida.'
        ) from None


def validar_configuracao_mercadolivre(precisa_uri=False):
    if not MERCADOLIVRE_CLIENT_ID or not MERCADOLIVRE_CLIENT_SECRET:
        raise MercadoLivreConfigurationError(
            'Configure MERCADOLIVRE_CLIENT_ID e MERCADOLIVRE_CLIENT_SECRET.'
        )

    cifrador = obter_cifrador_mercadolivre()
    if precisa_uri:
        if not MERCADOLIVRE_REDIRECT_URI:
            raise MercadoLivreConfigurationError(
                'MERCADOLIVRE_REDIRECT_URI não configurada.'
            )

        partes = urllib.parse.urlsplit(MERCADOLIVRE_REDIRECT_URI)
        try:
            partes.port
            porta_valida = True
        except ValueError:
            porta_valida = False
        if (
            partes.scheme.lower() != 'https'
            or not partes.hostname
            or not porta_valida
            or partes.username
            or partes.password
            or partes.path != MERCADOLIVRE_CALLBACK_PATH
            or partes.query
            or partes.fragment
        ):
            raise MercadoLivreConfigurationError(
                'MERCADOLIVRE_REDIRECT_URI deve ser HTTPS e apontar para '
                f'{MERCADOLIVRE_CALLBACK_PATH}.'
            )
    return cifrador


def criptografar_token_mercadolivre(valor, cifrador=None):
    cifrador = cifrador or obter_cifrador_mercadolivre()
    return cifrador.encrypt(valor.encode('utf-8')).decode('ascii')


def descriptografar_token_mercadolivre(valor, cifrador=None):
    cifrador = cifrador or obter_cifrador_mercadolivre()
    try:
        return cifrador.decrypt(valor.encode('ascii')).decode('utf-8')
    except (InvalidToken, UnicodeEncodeError, UnicodeDecodeError):
        raise MercadoLivreConfigurationError(
            'Não foi possível descriptografar os dados OAuth do Mercado Livre; '
            'verifique a chave de criptografia configurada.'
        ) from None


def criar_estado_oauth_mercadolivre():
    cifrador = validar_configuracao_mercadolivre(precisa_uri=True)
    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode('ascii')).digest()
    ).rstrip(b'=').decode('ascii')
    session_nonce = session.get('_mercadolivre_oauth_session')
    if not session_nonce:
        session_nonce = secrets.token_urlsafe(32)
        session['_mercadolivre_oauth_session'] = session_nonce

    state_hash = hashlib.sha256(state.encode('utf-8')).hexdigest()
    session_hash = hashlib.sha256(session_nonce.encode('utf-8')).hexdigest()
    expires_at = datetime.now(timezone.utc) + timedelta(
        seconds=MERCADOLIVRE_OAUTH_STATE_TTL_SECONDS
    )
    code_verifier_encrypted = criptografar_token_mercadolivre(
        code_verifier,
        cifrador
    )

    with obter_conexao() as conexao:
        conexao.execute(
            'DELETE FROM mercadolivre_oauth_states WHERE expires_at <= NOW()'
        )
        conexao.execute(
            '''
            INSERT INTO mercadolivre_oauth_states
                (state_hash, session_hash, code_verifier_encrypted, expires_at)
            VALUES (%s, %s, %s, %s)
            ''',
            (state_hash, session_hash, code_verifier_encrypted, expires_at)
        )

    return state, code_challenge


def consumir_estado_oauth_mercadolivre(state):
    session_nonce = session.get('_mercadolivre_oauth_session')
    if not state or not session_nonce:
        return None

    state_hash = hashlib.sha256(state.encode('utf-8')).hexdigest()
    session_hash = hashlib.sha256(session_nonce.encode('utf-8')).hexdigest()
    with obter_conexao() as conexao:
        estados = conexao.execute(
            '''
            SELECT state_hash, code_verifier_encrypted
            FROM mercadolivre_oauth_states
            WHERE session_hash = %s
                AND consumed_at IS NULL
                AND expires_at > NOW()
            FOR UPDATE
            ''',
            (session_hash,)
        ).fetchall()

        verifier_encrypted = None
        for stored_state_hash, stored_verifier in estados:
            if hmac.compare_digest(stored_state_hash, state_hash):
                verifier_encrypted = stored_verifier
                break

        if verifier_encrypted is None:
            return None

        consumed = conexao.execute(
            '''
            UPDATE mercadolivre_oauth_states
            SET consumed_at = NOW()
            WHERE state_hash = %s
                AND session_hash = %s
                AND consumed_at IS NULL
                AND expires_at > NOW()
            RETURNING code_verifier_encrypted
            ''',
            (state_hash, session_hash)
        ).fetchone()
    return consumed[0] if consumed else None


class MercadoLivreNoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _abrir_requisicao_token_mercadolivre(requisicao, timeout=20):
    opener = urllib.request.build_opener(MercadoLivreNoRedirectHandler)
    return opener.open(requisicao, timeout=timeout)


def requisitar_token_mercadolivre(parametros):
    requisicao = urllib.request.Request(
        MERCADOLIVRE_TOKEN_URL,
        data=urllib.parse.urlencode(parametros).encode('utf-8'),
        headers={
            'Accept': 'application/json',
            'Content-Type': 'application/x-www-form-urlencoded',
        },
        method='POST'
    )
    try:
        with _abrir_requisicao_token_mercadolivre(requisicao, timeout=20) as resposta:
            dados = json.loads(resposta.read().decode('utf-8'))
    except urllib.error.HTTPError as erro:
        provider_error = None
        try:
            corpo = json.loads(erro.read(4096).decode('utf-8'))
            if isinstance(corpo, dict) and corpo.get('error') == 'invalid_grant':
                provider_error = 'invalid_grant'
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        raise MercadoLivreOAuthError(
            f'O Mercado Livre recusou a solicitação de token (HTTP {erro.code}).',
            provider_error=provider_error
        ) from None
    except (urllib.error.URLError, TimeoutError):
        raise MercadoLivreOAuthError(
            'Não foi possível conectar ao serviço OAuth do Mercado Livre.'
        ) from None
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise MercadoLivreOAuthError(
            'O Mercado Livre retornou uma resposta OAuth inválida.'
        ) from None

    if not isinstance(dados, dict):
        raise MercadoLivreOAuthError(
            'O Mercado Livre retornou uma resposta OAuth inválida.'
        )
    return dados


def validar_resposta_token_mercadolivre(dados, account_id=None):
    if not isinstance(dados, dict):
        raise MercadoLivreOAuthError('Resposta de token inválida.')

    access_token = dados.get('access_token')
    refresh_token = dados.get('refresh_token')
    expires_in = dados.get('expires_in')
    user_id = dados.get('user_id')
    token_type = dados.get('token_type')
    if (
        not isinstance(access_token, str)
        or not access_token
        or not isinstance(refresh_token, str)
        or not refresh_token
        or type(expires_in) is not int
        or expires_in <= 0
        or not isinstance(token_type, str)
        or token_type.casefold() != 'bearer'
        or isinstance(user_id, bool)
        or not isinstance(user_id, (str, int))
        or not str(user_id).strip()
    ):
        raise MercadoLivreOAuthError('Resposta de token inválida.')

    received_account_id = str(user_id)
    if account_id is not None and received_account_id != account_id:
        raise MercadoLivreOAuthError(
            'O Mercado Livre retornou uma conta diferente durante a renovação.'
        )
    return {
        'account_id': received_account_id,
        'access_token': access_token,
        'refresh_token': refresh_token,
        'expires_in': expires_in,
    }


def salvar_tokens_mercadolivre(tokens):
    cifrador = obter_cifrador_mercadolivre()
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=tokens['expires_in'])
    with obter_conexao() as conexao:
        conexao.execute(
            '''
            INSERT INTO mercadolivre_oauth_tokens
                (id, account_id, access_token_encrypted, refresh_token_encrypted, expires_at)
            VALUES (1, %s, %s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET
                account_id = EXCLUDED.account_id,
                access_token_encrypted = EXCLUDED.access_token_encrypted,
                refresh_token_encrypted = EXCLUDED.refresh_token_encrypted,
                expires_at = EXCLUDED.expires_at,
                updated_at = NOW()
            ''',
            (
                tokens['account_id'],
                criptografar_token_mercadolivre(tokens['access_token'], cifrador),
                criptografar_token_mercadolivre(tokens['refresh_token'], cifrador),
                expires_at,
            )
        )


def obter_token_mercadolivre():
    cifrador = validar_configuracao_mercadolivre()
    reauthorization_required = False
    access_token = None

    with obter_conexao() as conexao:
        token_row = conexao.execute(
            '''
            SELECT account_id, access_token_encrypted, refresh_token_encrypted, expires_at
            FROM mercadolivre_oauth_tokens
            WHERE id = 1
            FOR UPDATE
            '''
        ).fetchone()
        if not token_row:
            raise MercadoLivreAuthorizationRequired(
                'A conta do Mercado Livre ainda não foi autorizada.'
            )

        account_id, access_encrypted, refresh_encrypted, expires_at = token_row
        agora = datetime.now(timezone.utc)
        if expires_at > agora + timedelta(
            seconds=MERCADOLIVRE_TOKEN_REFRESH_WINDOW_SECONDS
        ):
            return descriptografar_token_mercadolivre(access_encrypted, cifrador)

        refresh_token = descriptografar_token_mercadolivre(
            refresh_encrypted,
            cifrador
        )
        try:
            resposta = requisitar_token_mercadolivre({
                'grant_type': 'refresh_token',
                'client_id': MERCADOLIVRE_CLIENT_ID,
                'client_secret': MERCADOLIVRE_CLIENT_SECRET,
                'refresh_token': refresh_token,
            })
            tokens = validar_resposta_token_mercadolivre(resposta, account_id)
        except MercadoLivreOAuthError as erro:
            if erro.provider_error != 'invalid_grant':
                raise
            conexao.execute(
                'DELETE FROM mercadolivre_oauth_tokens WHERE id = 1'
            )
            reauthorization_required = True
        else:
            novo_expires_at = datetime.now(timezone.utc) + timedelta(
                seconds=tokens['expires_in']
            )
            access_token = tokens['access_token']
            conexao.execute(
                '''
                UPDATE mercadolivre_oauth_tokens
                SET access_token_encrypted = %s,
                    refresh_token_encrypted = %s,
                    expires_at = %s,
                    updated_at = NOW()
                WHERE id = 1
                ''',
                (
                    criptografar_token_mercadolivre(
                        tokens['access_token'],
                        cifrador
                    ),
                    criptografar_token_mercadolivre(
                        tokens['refresh_token'],
                        cifrador
                    ),
                    novo_expires_at,
                )
            )

    if reauthorization_required:
        raise MercadoLivreAuthorizationRequired(
            'A autorização do Mercado Livre expirou ou foi revogada. '
            'Conecte a conta novamente.'
        )
    return access_token


def _normalizar_id_numerico_mercadolivre(valor, campo):
    if isinstance(valor, bool):
        raise ValueError(f'{campo} inválido.')
    if isinstance(valor, int):
        if valor <= 0:
            raise ValueError(f'{campo} inválido.')
        texto = str(valor)
    elif isinstance(valor, str):
        texto = valor.strip()
        if not texto.isascii() or not texto.isdigit() or int(texto) <= 0:
            raise ValueError(f'{campo} inválido.')
    else:
        raise ValueError(f'{campo} inválido.')

    if len(texto) > 64:
        raise ValueError(f'{campo} inválido.')
    return texto


def _parse_timestamp_mercadolivre(valor, campo):
    if valor is None:
        return None
    if not isinstance(valor, str):
        raise ValueError(f'{campo} inválido.')
    texto = valor.strip()
    if not texto or len(texto) > 64:
        raise ValueError(f'{campo} inválido.')
    try:
        dt = datetime.fromisoformat(texto)
    except ValueError:
        raise ValueError(f'{campo} inválido.') from None
    if dt.tzinfo is None:
        raise ValueError(f'{campo} inválido.')
    return dt.astimezone(timezone.utc)


def validar_notificacao_mercadolivre(dados, expected_application_id):
    if not isinstance(dados, dict):
        raise ValueError('Payload inválido.')

    application_id = _normalizar_id_numerico_mercadolivre(
        dados.get('application_id'),
        'application_id'
    )
    if not hmac.compare_digest(application_id, str(expected_application_id).strip()):
        return None, 'application_id_mismatch'

    topic_raw = dados.get('topic')
    if not isinstance(topic_raw, str):
        raise ValueError('topic inválido.')
    topic = topic_raw.strip()
    if not topic or len(topic) > 64:
        raise ValueError('topic inválido.')
    if topic not in MERCADOLIVRE_WEBHOOK_TOPICS:
        return None, 'unsupported_topic'

    resource_raw = dados.get('resource')
    if not isinstance(resource_raw, str):
        raise ValueError('resource inválido.')
    resource = resource_raw.strip()
    if (
        not resource
        or len(resource) > 256
        or '//' in resource
        or '..' in resource.split('/')
        or not MERCADOLIVRE_WEBHOOK_RESOURCE_RE.fullmatch(resource)
    ):
        raise ValueError('resource inválido.')

    user_id = _normalizar_id_numerico_mercadolivre(dados.get('user_id'), 'user_id')

    external_id_raw = dados.get('_id')
    external_id = None
    if external_id_raw is not None:
        if not isinstance(external_id_raw, str):
            raise ValueError('_id inválido.')
        external_id = external_id_raw.strip()
        if (
            not external_id
            or len(external_id) > 128
            or any(ord(caractere) < 32 or ord(caractere) == 127 for caractere in external_id)
        ):
            raise ValueError('_id inválido.')

    attempts_raw = dados.get('attempts')
    if attempts_raw is None:
        attempts = 1
    elif type(attempts_raw) is int and 1 <= attempts_raw <= 1000:
        attempts = attempts_raw
    else:
        raise ValueError('attempts inválido.')

    sent_at = _parse_timestamp_mercadolivre(dados.get('sent'), 'sent')
    received_at = _parse_timestamp_mercadolivre(dados.get('received'), 'received')

    if external_id is not None:
        chave_bruta = f'id:{application_id}:{external_id}'
    else:
        sent_iso = sent_at.isoformat() if sent_at else ''
        chave_bruta = f'event:{application_id}:{topic}:{resource}:{user_id}:{sent_iso}'
    notification_key = hashlib.sha256(chave_bruta.encode('utf-8')).hexdigest()

    return {
        'notification_key': notification_key,
        'external_id': external_id,
        'topic': topic,
        'resource': resource,
        'user_id': user_id,
        'application_id': application_id,
        'attempts': attempts,
        'sent_at': sent_at,
        'received_at': received_at,
    }, None


def registrar_notificacao_mercadolivre(notificacao):
    with obter_conexao() as conexao:
        resultado = conexao.execute(
            '''
            INSERT INTO mercadolivre_webhook_notifications (
                notification_key,
                external_id,
                topic,
                resource,
                user_id,
                application_id,
                attempts,
                sent_at,
                received_at,
                status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pendente')
            ON CONFLICT (notification_key) DO NOTHING
            RETURNING id
            ''',
            (
                notificacao['notification_key'],
                notificacao['external_id'],
                notificacao['topic'],
                notificacao['resource'],
                notificacao['user_id'],
                notificacao['application_id'],
                notificacao['attempts'],
                notificacao['sent_at'],
                notificacao['received_at'],
            )
        ).fetchone()
    return resultado[0] if resultado else None


def encaminhar_notificacao_mercadolivre(notification_id, topic):
    # Hook desacoplado para futuro worker Celery (ex.: task.delay(notification_id)).
    # O evento já está persistido de forma durável no PostgreSQL com status 'pendente'.
    return False


def normalizar_url_instagram(url):
    partes = urllib.parse.urlsplit(url.strip())
    if (
        partes.scheme.lower() != 'https'
        or partes.hostname not in ('instagram.com', 'www.instagram.com')
        or partes.username
        or partes.password
    ):
        raise ValueError('Informe uma URL HTTPS válida de uma publicação do Instagram.')

    correspondencia = re.fullmatch(r'/(p|reel|tv)/([A-Za-z0-9_-]+)/?', partes.path)
    if not correspondencia:
        raise ValueError('A URL deve apontar para uma publicação, Reel ou vídeo do Instagram.')

    tipo, codigo = correspondencia.groups()
    return f'https://www.instagram.com/{tipo}/{codigo}/'


def validar_url_https(url, descricao):
    partes = urllib.parse.urlsplit(url.strip())
    if (
        partes.scheme.lower() != 'https'
        or not partes.hostname
        or partes.username
        or partes.password
    ):
        raise ValueError(f'{descricao} deve ser uma URL HTTPS válida.')
    return url.strip()


def validar_link_whatsapp(url):
    url = validar_url_https(url, 'O link do grupo')
    host = urllib.parse.urlsplit(url).hostname.lower()
    if not (
        host == 'wa.me'
        or host == 'whatsapp.com'
        or host.endswith('.whatsapp.com')
    ):
        raise ValueError('Use um link de convite do WhatsApp, como chat.whatsapp.com/...')
    return url


def resolver_media_id(permalink):
    if not INSTAGRAM_ACCESS_TOKEN:
        raise RuntimeError('INSTAGRAM_ACCESS_TOKEN não configurada.')

    instagram_id = obter_instagram_id()
    if not instagram_id:
        raise RuntimeError(
            'Ainda não foi identificado o ID da conta Instagram. '
            'Peça para outra conta comentar em qualquer publicação; o próximo webhook '
            'salvará o ID automaticamente. Depois, tente cadastrar novamente. '
            'Como alternativa, configure INSTAGRAM_ACCOUNT_ID no Render.'
        )

    next_url = (
        f'https://graph.facebook.com/{GRAPH_API_VERSION}/{urllib.parse.quote(str(instagram_id), safe="")}/media?'
        + urllib.parse.urlencode({'fields': 'id,permalink', 'limit': 100})
    )
    alvo = normalizar_url_instagram(permalink)

    for _ in range(10):
        requisicao = urllib.request.Request(
            next_url,
            headers={'Authorization': f'Bearer {INSTAGRAM_ACCESS_TOKEN}'}
        )
        try:
            with urllib.request.urlopen(requisicao, timeout=20) as resposta:
                dados = json.loads(resposta.read().decode('utf-8'))
        except urllib.error.HTTPError as erro:
            detalhes = erro.read().decode('utf-8', errors='replace')
            raise RuntimeError(f'Erro da API Meta ({erro.code}): {detalhes}') from erro
        except urllib.error.URLError as erro:
            raise RuntimeError(f'Falha ao consultar as publicações da Meta: {erro.reason}') from erro

        for publicacao in dados.get('data', []):
            try:
                permalink_api = normalizar_url_instagram(publicacao.get('permalink', ''))
            except ValueError:
                continue
            if permalink_api == alvo:
                return str(publicacao['id'])

        proxima = dados.get('paging', {}).get('next')
        if not proxima:
            break
        partes_proxima = urllib.parse.urlsplit(proxima)
        if partes_proxima.scheme != 'https' or partes_proxima.hostname != 'graph.facebook.com':
            raise RuntimeError('A API Meta retornou um endereço de paginação inválido.')
        next_url = proxima

    raise ValueError(
        'Não encontrei essa publicação entre as publicações acessíveis pela API. '
        'Confira se o post pertence à conta conectada e tente novamente.'
    )


def obter_publicacao(media_id):
    with obter_conexao() as conexao:
        resultado = conexao.execute(
            '''
            SELECT media_id, permalink, nome_produto, link_produto, palavras_chave
            FROM publicacoes
            WHERE media_id = %s
            ''',
            (media_id,)
        ).fetchone()
    if not resultado:
        return None
    return {
        'media_id': resultado[0],
        'permalink': resultado[1],
        'nome_produto': resultado[2],
        'link_produto': resultado[3],
        'palavras_chave': resultado[4],
    }


def obter_publicacoes():
    with obter_conexao() as conexao:
        resultados = conexao.execute(
            '''
            SELECT media_id, permalink, nome_produto, link_produto, palavras_chave
            FROM publicacoes
            ORDER BY updated_at DESC
            '''
        ).fetchall()
    return [
        {
            'media_id': linha[0],
            'permalink': linha[1],
            'nome_produto': linha[2],
            'link_produto': linha[3],
            'palavras_chave': linha[4],
        }
        for linha in resultados
    ]


def obter_respostas_comentarios():
    with obter_conexao() as conexao:
        resultados = conexao.execute(
            'SELECT resposta FROM respostas_comentarios ORDER BY id'
        ).fetchall()
    return [linha[0] for linha in resultados]


def obter_configuracao_painel():
    return {
        'link_whatsapp': obter_configuracao('link_whatsapp') or '',
        'respostas': obter_respostas_comentarios(),
    }


def salvar_configuracao_painel(link_whatsapp, respostas):
    with obter_conexao() as conexao:
        conexao.execute(
            '''
            INSERT INTO configuracoes (chave, valor)
            VALUES ('link_whatsapp', %s)
            ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor
            ''',
            (link_whatsapp,)
        )
        conexao.execute('DELETE FROM respostas_comentarios')
        with conexao.cursor() as cursor:
            cursor.executemany(
                'INSERT INTO respostas_comentarios (resposta) VALUES (%s)',
                [(resposta,) for resposta in respostas]
            )


def salvar_publicacao(media_id, permalink, nome_produto, link_produto, palavras_chave):
    with obter_conexao() as conexao:
        conexao.execute(
            '''
            INSERT INTO publicacoes
                (media_id, permalink, nome_produto, link_produto, palavras_chave, updated_at)
            VALUES (%s, %s, %s, %s, %s, NOW())
            ON CONFLICT (media_id) DO UPDATE SET
                permalink = EXCLUDED.permalink,
                nome_produto = EXCLUDED.nome_produto,
                link_produto = EXCLUDED.link_produto,
                palavras_chave = EXCLUDED.palavras_chave,
                updated_at = NOW()
            ''',
            (media_id, permalink, nome_produto, link_produto, palavras_chave)
        )


def normalizar_texto(texto):
    sem_acentos = unicodedata.normalize('NFKD', texto.casefold())
    sem_acentos = ''.join(caractere for caractere in sem_acentos if not unicodedata.combining(caractere))
    return re.sub(r'[^a-z0-9]+', ' ', sem_acentos).strip()


def comentario_corresponde(texto, palavras_chave):
    texto_normalizado = f' {normalizar_texto(texto)} '
    return any(
        f' {normalizar_texto(palavra)} ' in texto_normalizado
        for palavra in palavras_chave
        if normalizar_texto(palavra)
    )


def registrar_comentario(comment_id, media_id):
    with obter_conexao() as conexao:
        resultado = conexao.execute(
            '''
            INSERT INTO comentarios_processados
                (comment_id, status, post_media_id, public_status, dm_status)
            VALUES (%s, 'processando', %s, 'pendente', 'pendente')
            ON CONFLICT (comment_id) DO NOTHING
            RETURNING comment_id
            ''',
            (comment_id, media_id)
        )
        return resultado.fetchone() is not None


def reivindicar_envio(comment_id, tipo):
    colunas = {
        'publico': 'public_status',
        'direct': 'dm_status',
        'curtida': 'like_status',
    }
    coluna = colunas[tipo]
    with obter_conexao() as conexao:
        resultado = conexao.execute(
            f'''
            UPDATE comentarios_processados
            SET {coluna} = 'enviando'
            WHERE comment_id = %s AND {coluna} IN ('pendente', 'falhou')
            RETURNING comment_id
            ''',
            (comment_id,)
        )
        return resultado.fetchone() is not None


def atualizar_status_envio(comment_id, tipo, sucesso):
    colunas = {
        'publico': 'public_status',
        'direct': 'dm_status',
        'curtida': 'like_status',
    }
    coluna = colunas[tipo]
    status = 'enviado' if sucesso else 'falhou'
    with obter_conexao() as conexao:
        conexao.execute(
            f'''
            UPDATE comentarios_processados
            SET {coluna} = %s
            WHERE comment_id = %s
            ''',
            (status, comment_id)
        )
        conexao.execute(
            '''
            UPDATE comentarios_processados
            SET status = CASE
                WHEN public_status = 'enviado'
                    AND dm_status = 'enviado'
                    AND like_status = 'enviado' THEN 'enviado'
                ELSE 'processando'
            END
            WHERE comment_id = %s
            ''',
            (comment_id,)
        )


def enviar_requisicao_meta(url, payload):
    if not INSTAGRAM_ACCESS_TOKEN:
        print('INSTAGRAM_ACCESS_TOKEN não configurada.')
        return False

    requisicao = urllib.request.Request(
        url,
        data=json.dumps(payload).encode('utf-8'),
        headers={
            'Authorization': f'Bearer {INSTAGRAM_ACCESS_TOKEN}',
            'Content-Type': 'application/json'
        },
        method='POST'
    )
    try:
        with urllib.request.urlopen(requisicao, timeout=20) as resposta:
            resultado = json.loads(resposta.read().decode('utf-8'))
            print(f'Retorno da API Meta: {resultado}')
            if isinstance(resultado, dict) and resultado.get('success') is False:
                print('A API Meta não concluiu a operação.')
                return False
            return True
    except urllib.error.HTTPError as erro:
        detalhes = erro.read().decode('utf-8', errors='replace')
        print(f'Erro da API Meta ({erro.code}): {detalhes}')
    except urllib.error.URLError as erro:
        print(f'Erro de conexão com a API Meta: {erro.reason}')
    return False


def enviar_resposta_publica(comment_id, mensagem):
    url = f'https://graph.facebook.com/{GRAPH_API_VERSION}/{urllib.parse.quote(comment_id, safe="")}/replies'
    return enviar_requisicao_meta(url, {'message': mensagem})


def curtir_comentario(instagram_id, comment_id):
    url = f'https://graph.facebook.com/{GRAPH_API_VERSION}/{urllib.parse.quote(str(instagram_id), safe="")}/likes'
    return enviar_requisicao_meta(url, {'comment_id': comment_id})


def enviar_resposta_privada(instagram_id, comment_id, nome_produto, link_produto, link_whatsapp=None):
    url = f'https://graph.facebook.com/{GRAPH_API_VERSION}/{urllib.parse.quote(str(instagram_id), safe="")}/messages'
    buttons = [
        {'type': 'web_url', 'url': link_produto, 'title': 'VER PRODUTO'}
    ]
    if link_whatsapp:
        buttons.append({
            'type': 'web_url',
            'url': link_whatsapp,
            'title': 'OFERTAS NO WHATSAPP'
        })

    texto = (
        f'Olá! 😊 Que bom que você se interessou por {nome_produto}. '
        'Confira o produto no botão abaixo.'
    )
    if link_whatsapp:
        texto = (
            f'Olá! 😊 Que bom que você se interessou por {nome_produto}. '
            'Acesse o produto ou o grupo de ofertas no WhatsApp pelos botões abaixo.'
        )

    payload = {
        'recipient': {'comment_id': comment_id},
        'message': {
            'attachment': {
                'type': 'template',
                'payload': {
                    'template_type': 'button',
                    'text': texto,
                    'buttons': buttons
                }
            }
        }
    }
    return enviar_requisicao_meta(url, payload)


def processar_comentario(instagram_id, comment_id, media_id, comment_text):
    publicacao = obter_publicacao(media_id)
    if not publicacao or not comentario_corresponde(comment_text, publicacao['palavras_chave']):
        print('Publicação sem configuração ou palavra-chave não identificada.')
        return

    link_whatsapp = obter_configuracao('link_whatsapp')
    respostas = obter_respostas_comentarios()
    if not respostas:
        print('Configure ao menos uma resposta pública no painel.')
        return

    registrar_comentario(comment_id, media_id)

    if reivindicar_envio(comment_id, 'curtida'):
        sucesso_curtida = curtir_comentario(instagram_id, comment_id)
        atualizar_status_envio(comment_id, 'curtida', sucesso_curtida)

    if reivindicar_envio(comment_id, 'publico'):
        mensagem_publica = random.choice(respostas)
        sucesso_publico = enviar_resposta_publica(comment_id, mensagem_publica)
        atualizar_status_envio(comment_id, 'publico', sucesso_publico)

    if reivindicar_envio(comment_id, 'direct'):
        sucesso_direct = enviar_resposta_privada(
            instagram_id,
            comment_id,
            publicacao['nome_produto'],
            publicacao['link_produto'],
            link_whatsapp
        )
        atualizar_status_envio(comment_id, 'direct', sucesso_direct)


@app.route('/')
def home():
    return 'Instagram Auto DM - Sistema funcionando!'


@app.route('/login', methods=['GET', 'POST'])
def login():
    if not ADMIN_USERNAME or not ADMIN_PASSWORD or not FLASK_SECRET_KEY:
        abort(
            503,
            description=(
                'Configure ADMIN_USERNAME, ADMIN_PASSWORD e FLASK_SECRET_KEY '
                'nas variáveis de ambiente do Render para habilitar o painel.'
            )
        )

    if request.method == 'POST':
        validar_csrf()
        usuario = request.form.get('username', '')
        senha = request.form.get('password', '')
        usuario_valido = hmac.compare_digest(usuario, ADMIN_USERNAME)
        senha_valida = hmac.compare_digest(senha, ADMIN_PASSWORD)

        if usuario_valido and senha_valida:
            session.clear()
            session['admin_logged_in'] = True
            flash('Login realizado com sucesso.', 'success')
            return redirect(url_for('admin'))

        flash('Usuário ou senha inválidos.', 'error')

    return render_template('login.html')


@app.route('/logout', methods=['POST'])
@login_required
def logout():
    validar_csrf()
    session.clear()
    return redirect(url_for('login'))


@app.route('/admin')
@login_required
def admin():
    return render_template(
        'dashboard.html',
        publicacoes=obter_publicacoes(),
        configuracao=obter_configuracao_painel(),
        editando=None,
    )


@app.route('/admin/configuracoes', methods=['POST'])
@login_required
def salvar_configuracoes():
    validar_csrf()
    try:
        link_whatsapp = request.form.get('link_whatsapp', '').strip()
        if link_whatsapp:
            link_whatsapp = validar_link_whatsapp(link_whatsapp)

        respostas_enviadas = [resposta.strip() for resposta in request.form.getlist('respostas')]
        if not respostas_enviadas or not respostas_enviadas[0]:
            raise ValueError('Preencha a primeira resposta pública.')
        if len(respostas_enviadas) > 5:
            raise ValueError('Cadastre no máximo cinco respostas públicas.')
        respostas = [resposta for resposta in respostas_enviadas if resposta]
        if len(set(respostas)) != len(respostas):
            raise ValueError('As respostas públicas precisam ser diferentes.')

        salvar_configuracao_painel(link_whatsapp, respostas)
        flash('Configurações gerais salvas.', 'success')
    except ValueError as erro:
        flash(str(erro), 'error')
    return redirect(url_for('admin'))


def ler_dados_publicacao():
    permalink = normalizar_url_instagram(request.form.get('permalink', ''))
    nome_produto = request.form.get('nome_produto', '').strip()
    link_produto = validar_url_https(request.form.get('link_produto', ''), 'O link do produto')
    palavras_chave = []
    palavras_normalizadas = set()
    for palavra in re.split(r'[,;\n]+', request.form.get('palavras_chave', '')):
        palavra = palavra.strip()
        palavra_normalizada = normalizar_texto(palavra)
        if palavra_normalizada and palavra_normalizada not in palavras_normalizadas:
            palavras_chave.append(palavra)
            palavras_normalizadas.add(palavra_normalizada)

    if not nome_produto:
        raise ValueError('Informe o nome do produto.')
    if len(nome_produto) > 100:
        raise ValueError('O nome do produto deve ter no máximo 100 caracteres.')
    if not palavras_chave:
        raise ValueError('Cadastre ao menos uma palavra-chave para a publicação.')
    if len(palavras_chave) > 30:
        raise ValueError('Cadastre no máximo 30 palavras-chave por publicação.')

    return permalink, nome_produto, link_produto, palavras_chave


@app.route('/admin/publicacoes', methods=['POST'])
@login_required
def adicionar_publicacao():
    validar_csrf()
    try:
        permalink, nome_produto, link_produto, palavras_chave = ler_dados_publicacao()
        media_id = resolver_media_id(permalink)
        salvar_publicacao(media_id, permalink, nome_produto, link_produto, palavras_chave)
        flash('Publicação cadastrada com sucesso.', 'success')
    except (ValueError, RuntimeError) as erro:
        flash(str(erro), 'error')
    return redirect(url_for('admin'))


@app.route('/admin/publicacoes/<media_id>/editar', methods=['GET', 'POST'])
@login_required
def editar_publicacao(media_id):
    publicacao = obter_publicacao(media_id)
    if not publicacao:
        abort(404)

    if request.method == 'POST':
        validar_csrf()
        try:
            permalink, nome_produto, link_produto, palavras_chave = ler_dados_publicacao()
            media_id_resolvido = resolver_media_id(permalink)
            if media_id_resolvido != media_id:
                raise ValueError('A URL informada não corresponde à publicação que está sendo editada.')
            salvar_publicacao(media_id, permalink, nome_produto, link_produto, palavras_chave)
            flash('Publicação atualizada.', 'success')
            return redirect(url_for('admin'))
        except (ValueError, RuntimeError) as erro:
            flash(str(erro), 'error')

    return render_template(
        'dashboard.html',
        publicacoes=obter_publicacoes(),
        configuracao=obter_configuracao_painel(),
        editando=publicacao,
    )


@app.route('/admin/publicacoes/<media_id>/excluir', methods=['POST'])
@login_required
def excluir_publicacao(media_id):
    validar_csrf()
    with obter_conexao() as conexao:
        conexao.execute('DELETE FROM publicacoes WHERE media_id = %s', (media_id,))
    flash('Publicação removida.', 'success')
    return redirect(url_for('admin'))


@app.route('/auth/mercadolivre/authorize', methods=['POST'])
@login_required
def mercadolivre_authorize():
    validar_csrf()
    try:
        state, code_challenge = criar_estado_oauth_mercadolivre()
    except MercadoLivreConfigurationError:
        app.logger.warning('Falha de configuração ao iniciar OAuth do Mercado Livre.')
        flash('A integração do Mercado Livre não está configurada corretamente.', 'error')
        return redirect(url_for('admin'))

    authorization_url = (
        f'{MERCADOLIVRE_AUTHORIZATION_URL}?'
        + urllib.parse.urlencode({
            'response_type': 'code',
            'client_id': MERCADOLIVRE_CLIENT_ID,
            'redirect_uri': MERCADOLIVRE_REDIRECT_URI,
            'state': state,
            'code_challenge': code_challenge,
            'code_challenge_method': 'S256',
        })
    )
    return redirect(authorization_url)


@app.route('/auth/instagram/callback')
def instagram_callback():
    code = request.args.get('code')
    error = request.args.get('error')

    if error:
        return f'Erro na autorização: {error}'
    if not code:
        return 'Código de autorização não recebido.', 400
    return f'Código de autorização recebido: {code}'


@app.route(MERCADOLIVRE_CALLBACK_PATH)
def mercadolivre_callback():
    try:
        validar_configuracao_mercadolivre(precisa_uri=True)
    except MercadoLivreConfigurationError:
        flash('A integração do Mercado Livre não está configurada corretamente.', 'error')
        return redirect(url_for('admin'))

    for campo in ('state', 'code', 'error'):
        if len(request.args.getlist(campo)) > 1:
            return 'Resposta OAuth inválida ou expirada. Inicie a autorização novamente.', 400

    verifier_encrypted = consumir_estado_oauth_mercadolivre(
        request.args.get('state', '')
    )
    if verifier_encrypted is None:
        return 'Resposta OAuth inválida ou expirada. Inicie a autorização novamente.', 400

    if not session.get('admin_logged_in'):
        flash(
            'Sua sessão expirou. Faça login novamente para conectar a conta do Mercado Livre.',
            'error'
        )
        return redirect(url_for('login'))

    if request.args.get('error'):
        flash('A autorização do Mercado Livre foi cancelada ou recusada.', 'error')
        return redirect(url_for('admin'))

    code = request.args.get('code', '').strip()
    if not code:
        return 'Código de autorização do Mercado Livre não recebido.', 400

    try:
        code_verifier = descriptografar_token_mercadolivre(verifier_encrypted)
        resposta = requisitar_token_mercadolivre({
            'grant_type': 'authorization_code',
            'client_id': MERCADOLIVRE_CLIENT_ID,
            'client_secret': MERCADOLIVRE_CLIENT_SECRET,
            'code': code,
            'redirect_uri': MERCADOLIVRE_REDIRECT_URI,
            'code_verifier': code_verifier,
        })
        tokens = validar_resposta_token_mercadolivre(resposta)
        salvar_tokens_mercadolivre(tokens)
    except MercadoLivreConfigurationError:
        flash(
            'Não foi possível processar os dados criptografados da autorização do Mercado Livre. '
            'Verifique a chave de criptografia configurada e tente novamente.',
            'error'
        )
        return redirect(url_for('admin'))
    except MercadoLivreOAuthError:
        flash('Não foi possível concluir a autorização do Mercado Livre.', 'error')
        return redirect(url_for('admin'))

    flash('Conta do Mercado Livre conectada com sucesso.', 'success')
    return redirect(url_for('admin'))


@app.route(MERCADOLIVRE_WEBHOOK_PATH, methods=['POST'])
def mercadolivre_webhook():
    if not MERCADOLIVRE_CLIENT_ID:
        return 'Webhook não configurado.', 503

    if (
        request.content_length is not None
        and request.content_length > MERCADOLIVRE_WEBHOOK_MAX_BODY_BYTES
    ):
        return 'Payload excede o limite permitido.', 413

    corpo = bytearray()
    limite_leitura = MERCADOLIVRE_WEBHOOK_MAX_BODY_BYTES + 1
    while len(corpo) < limite_leitura:
        bloco = request.stream.read(min(8192, limite_leitura - len(corpo)))
        if not bloco:
            break
        corpo.extend(bloco)

    if len(corpo) > MERCADOLIVRE_WEBHOOK_MAX_BODY_BYTES:
        return 'Payload excede o limite permitido.', 413

    if not request.is_json:
        return 'Payload inválido.', 400

    try:
        dados = request.json_module.loads(bytes(corpo))
    except ValueError:
        return 'Payload inválido.', 400

    if dados is None:
        return 'Payload inválido.', 400

    try:
        notificacao, motivo_descarte = validar_notificacao_mercadolivre(
            dados,
            MERCADOLIVRE_CLIENT_ID
        )
    except ValueError:
        app.logger.warning('Notificação do Mercado Livre rejeitada por payload inválido.')
        return 'Payload inválido.', 400

    if motivo_descarte == 'application_id_mismatch':
        app.logger.warning(
            'Notificação do Mercado Livre descartada: application_id divergente.'
        )
        return 'EVENT_IGNORED', 200

    if motivo_descarte == 'unsupported_topic':
        app.logger.info(
            'Notificação do Mercado Livre descartada: tópico não monitorado.'
        )
        return 'EVENT_IGNORED', 200

    notification_id = registrar_notificacao_mercadolivre(notificacao)
    if notification_id is None:
        return 'EVENT_RECEIVED', 200

    try:
        encaminhar_notificacao_mercadolivre(notification_id, notificacao['topic'])
    except Exception:
        app.logger.error(
            'Falha ao encaminhar notificação do Mercado Livre; evento mantido como pendente.'
        )

    return 'EVENT_RECEIVED', 200


@app.route('/webhook', methods=['GET'])
def webhook_verification():
    verify_token = request.args.get('hub.verify_token')
    challenge = request.args.get('hub.challenge')
    mode = request.args.get('hub.mode')

    if mode == 'subscribe' and verify_token == WEBHOOK_VERIFY_TOKEN:
        return challenge, 200
    return 'Token de verificação inválido', 403


@app.route('/webhook', methods=['POST'])
def webhook_receive():
    data = request.get_json(silent=True)
    if not data:
        return 'Dados inválidos', 400

    print('\n===== WEBHOOK RECEBIDO =====')
    for entry in data.get('entry', []):
        instagram_id = entry.get('id')
        if instagram_id:
            salvar_instagram_id(instagram_id)

        for change in entry.get('changes', []):
            if change.get('field') != 'comments':
                continue

            comment = change.get('value', {})
            comment_id = comment.get('comment_id') or comment.get('id')
            comment_text = comment.get('text') or ''
            media_id = (comment.get('media') or {}).get('id')
            username = (comment.get('from') or {}).get('username')

            print(f'Conta Instagram: {instagram_id}')
            print(f'ID do comentário: {comment_id}')
            print(f'Usuário: {username}')
            print(f'Comentário: {comment_text}')
            print(f'ID da publicação: {media_id}')

            if instagram_id and comment_id and media_id and comment_text:
                processar_comentario(
                    instagram_id,
                    str(comment_id),
                    str(media_id),
                    comment_text
                )
            else:
                print('Dados insuficientes para processar o comentário.')

        print('============================\n')

    return 'EVENT_RECEIVED', 200


if __name__ == '__main__':
    app.run()
