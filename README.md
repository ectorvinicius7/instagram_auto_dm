# Instagram Auto DM

Aplicação desenvolvida em Python para automatizar o envio de mensagens privadas no Instagram a partir de comentários em publicações.

O sistema utiliza a API oficial do Instagram da Meta para identificar comentários com palavras-chave específicas e enviar automaticamente uma mensagem privada ao usuário.

## Objetivo

Facilitar a interação com usuários do Instagram por meio da automação de respostas privadas, reduzindo a necessidade de atendimento manual.

## Tecnologias utilizadas

- Python
- Flask
- PostgreSQL
- API do Instagram (Meta)
- Webhooks
- Gunicorn
- Render

## Funcionalidades

- [x] Estrutura da aplicação Flask
- [x] Endpoint inicial da aplicação
- [x] Configuração e verificação do webhook da Meta
- [x] Recebimento de notificações de comentários
- [x] Palavras-chave configuráveis para cada publicação
- [x] Integração com PostgreSQL
- [x] Registro de comentários processados para evitar duplicidade
- [x] Uma resposta pública aleatória entre uma e cinco frases compartilhadas
- [x] Curtida automática nos comentários elegíveis
- [x] Direct com o link do produto e, opcionalmente, o grupo compartilhado do WhatsApp
- [x] Painel administrativo com login para cadastrar publicações e configurações
- [x] Aplicação hospedada no Render
- [x] Funcionamento independente do computador local

## Painel administrativo

Acesse `/login` no endereço do serviço Render. No painel:

1. Cadastre uma resposta pública obrigatória e, se quiser, adicione até quatro. O link do grupo do WhatsApp é opcional.
2. Cadastre cada publicação colando sua URL, o nome e link do produto e as palavras-chave. Separe as palavras-chave por vírgula.
3. Ao receber um comentário com uma palavra-chave cadastrada, a aplicação curte o comentário, responde publicamente com uma das frases configuradas e envia um direct com o link do produto daquela publicação. Se o link do WhatsApp estiver configurado, o direct também inclui um botão para o grupo de ofertas.

A curtida usa o endpoint User Likes da Instagram API com Facebook Login. O token precisa ter as permissões `instagram_basic` e `instagram_manage_engagement`; esse recurso não está disponível com Instagram Login. Se a curtida falhar, o app ainda tenta publicar a resposta e enviar o direct.

O painel usa estas variáveis de ambiente no Render:

- `ADMIN_USERNAME`: usuário para entrar no painel
- `ADMIN_PASSWORD`: senha forte para entrar no painel
- `FLASK_SECRET_KEY`: chave aleatória usada para proteger a sessão do painel

Não coloque essas credenciais no código nem no Git. Defina-as em **Render → serviço → Environment**. A chave de sessão pode ser gerada localmente com `python -c "import secrets; print(secrets.token_hex(32))"` e copiada para o Render.

O painel localiza o ID da conta a partir do webhook recebido. Se necessário, também é possível configurar `INSTAGRAM_ACCOUNT_ID` no Render para que as publicações possam ser localizadas antes de um novo webhook.

## Estrutura do front-end

- `templates/`: páginas HTML renderizadas pelo Flask/Jinja
- `static/css/`: estilos das telas de login e do painel
- `static/js/`: interações do painel, como adicionar e remover respostas

O Python continua responsável pelas rotas, regras de negócio, banco de dados e integração com a Meta.

## OAuth do Mercado Livre

Configure estas variáveis no ambiente local ou no Render:

- `MERCADOLIVRE_CLIENT_ID`: ID do aplicativo criado no Mercado Livre
- `MERCADOLIVRE_CLIENT_SECRET`: segredo do aplicativo
- `MERCADOLIVRE_REDIRECT_URI`: URI HTTPS cadastrada no aplicativo, terminando em `/auth/mercadolivre/callback`
- `MERCADOLIVRE_TOKEN_ENCRYPTION_KEY`: chave Fernet usada para criptografar tokens e dados temporários OAuth no PostgreSQL

Gere uma chave de criptografia com:

```sh
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Guarde essa chave com segurança e mantenha a mesma chave configurada após reinícios e
deploys; sem ela, os tokens armazenados não podem ser descriptografados. Não a coloque no
código nem no Git.

Cadastre no aplicativo do Mercado Livre a URI completa do serviço, por exemplo
`https://<domínio-do-serviço>/auth/mercadolivre/callback`. O valor configurado em
`MERCADOLIVRE_REDIRECT_URI` deve corresponder exatamente à URI cadastrada. No painel
administrativo, use **Conectar conta do Mercado Livre** para iniciar a autorização.

O fluxo usa `state` de uso único associado à sessão administrativa e PKCE S256. Os tokens
são criptografados no PostgreSQL e renovados antes da expiração; a renovação salva o novo
access token e o novo refresh token na mesma transação. Se o refresh token for revogado,
será necessário conectar a conta novamente pelo painel.

## Banco de dados

O projeto utiliza PostgreSQL para armazenar os comentários processados e evitar que o mesmo comentário seja tratado mais de uma vez.

## Variáveis de ambiente

As credenciais e configurações são armazenadas em variáveis de ambiente, evitando a exposição de informações sensíveis no código.

Principais variáveis utilizadas:

- `INSTAGRAM_ACCESS_TOKEN`
- `WEBHOOK_VERIFY_TOKEN`
- `DATABASE_URL`
- `MERCADOLIVRE_CLIENT_ID`
- `MERCADOLIVRE_CLIENT_SECRET`
- `MERCADOLIVRE_REDIRECT_URI`
- `MERCADOLIVRE_TOKEN_ENCRYPTION_KEY`

## Deploy

A aplicação está hospedada na plataforma Render, permitindo que o webhook receba notificações e processe comentários mesmo quando o computador local está desligado.

## Status do projeto

Em desenvolvimento contínuo.

A aplicação já está funcionando em produção, com recebimento de comentários e envio automático de mensagens privadas. Novas funcionalidades e melhorias serão implementadas conforme a evolução do projeto.

## Autor

Desenvolvido para fins de aprendizado e aplicação prática de integração com APIs utilizando Python.