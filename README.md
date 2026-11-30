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
- [x] Uma resposta pública aleatória entre cinco frases compartilhadas
- [x] Direct com links do produto da publicação e do grupo compartilhado do WhatsApp
- [x] Painel administrativo com login para cadastrar publicações e configurações
- [x] Aplicação hospedada no Render
- [x] Funcionamento independente do computador local

## Painel administrativo

Acesse `/login` no endereço do serviço Render. No painel:

1. Configure o link do grupo do WhatsApp e as cinco respostas públicas.
2. Cadastre cada publicação colando sua URL, o nome e link do produto e as palavras-chave. Separe as palavras-chave por vírgula.
3. Ao receber um comentário com uma palavra-chave cadastrada, a aplicação responde publicamente com uma das cinco frases e envia um direct com botões para o produto daquela publicação e para o grupo do WhatsApp.

O painel usa estas variáveis de ambiente no Render:

- `ADMIN_USERNAME`: usuário para entrar no painel
- `ADMIN_PASSWORD`: senha forte para entrar no painel
- `FLASK_SECRET_KEY`: chave aleatória usada para proteger a sessão do painel

Não coloque essas credenciais no código nem no Git. Defina-as em **Render → serviço → Environment**. A chave de sessão pode ser gerada localmente com `python -c "import secrets; print(secrets.token_hex(32))"` e copiada para o Render.

O painel localiza o ID da conta a partir do webhook recebido. Se necessário, também é possível configurar `INSTAGRAM_ACCOUNT_ID` no Render para que as publicações possam ser localizadas antes de um novo webhook.

## Banco de dados

O projeto utiliza PostgreSQL para armazenar os comentários processados e evitar que o mesmo comentário seja tratado mais de uma vez.

## Variáveis de ambiente

As credenciais e configurações são armazenadas em variáveis de ambiente, evitando a exposição de informações sensíveis no código.

Principais variáveis utilizadas:

- `INSTAGRAM_ACCESS_TOKEN`
- `WEBHOOK_VERIFY_TOKEN`
- `DATABASE_URL`

## Deploy

A aplicação está hospedada na plataforma Render, permitindo que o webhook receba notificações e processe comentários mesmo quando o computador local está desligado.

## Status do projeto

Em desenvolvimento contínuo.

A aplicação já está funcionando em produção, com recebimento de comentários e envio automático de mensagens privadas. Novas funcionalidades e melhorias serão implementadas conforme a evolução do projeto.

## Autor

Desenvolvido para fins de aprendizado e aplicação prática de integração com APIs utilizando Python.