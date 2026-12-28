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
from functools import wraps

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
GRAPH_API_VERSION = 'v27.0'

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


@app.route('/auth/instagram/callback')
def instagram_callback():
    code = request.args.get('code')
    error = request.args.get('error')

    if error:
        return f'Erro na autorização: {error}'
    if not code:
        return 'Código de autorização não recebido.', 400
    return f'Código de autorização recebido: {code}'


@app.route('/auth/mercadolivre/callback')
def mercadolivre_callback():
    error = request.args.get('error')
    if error:
        return 'A autorização do Mercado Livre não foi concluída.', 400

    if not request.args.get('code'):
        return 'Código de autorização do Mercado Livre não recebido.', 400

    return 'Código de autorização do Mercado Livre recebido.'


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
