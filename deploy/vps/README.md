# Como hospedar o seu próprio MCP do SEI Pro na Hostinger

Este guia mostra, passo a passo, como colocar no ar uma instância própria do **mcp-seipro** num servidor (VPS) da **[Hostinger](https://www.hostinger.com/br?REFERRALCODE=KTDFALECOTW5)**. No fim, você terá um endereço como `https://mcp.seuorgao.gov.br/mcp` para cadastrar como conector no Claude (web, desktop e celular), no ChatGPT ou em outro cliente MCP.

Não é preciso saber programar. Você vai copiar e colar alguns comandos num terminal, e o guia explica o que cada um faz. Se preferir, a seção [Instalar com a ajuda de uma IA](#instalar-com-a-ajuda-de-uma-ia) tem um prompt pronto para a sua IA conduzir a instalação com você.

> **Precisa mesmo de servidor próprio?** A instância pública **`https://mcp.seipro.io/mcp`**, mantida pelo SEI Pro, já atende qualquer órgão com o mod-wssei instalado. Um servidor próprio faz sentido quando o órgão quer o tráfego num servidor sob o seu controle, ou precisa de regras próprias (por exemplo, aceitar apenas o SEI do órgão).

## Sumário

- [O que você vai precisar](#o-que-você-vai-precisar)
- [Visão geral](#visão-geral-do-que-será-montado)
- [Passo 1 — Contratar a VPS na Hostinger](#passo-1--contratar-a-vps-na-hostinger)
- [Passo 2 — Abrir o terminal da VPS](#passo-2--abrir-o-terminal-da-vps)
- [Passo 3 — Escolher o endereço (domínio)](#passo-3--escolher-o-endereço-domínio)
- [Passo 4 — Conferir o Docker](#passo-4--conferir-o-docker)
- [Passo 5 — Baixar o mcp-seipro](#passo-5--baixar-o-mcp-seipro)
- [Passo 6 — Configurar](#passo-6--configurar)
- [Passo 7 — Subir o servidor](#passo-7--subir-o-servidor)
- [Passo 8 — Conferir se está funcionando](#passo-8--conferir-se-está-funcionando)
- [Passo 9 — Conectar no Claude](#passo-9--conectar-no-claude)
- [Instalar com a ajuda de uma IA](#instalar-com-a-ajuda-de-uma-ia)
- [Atualizar para uma versão nova](#atualizar-para-uma-versão-nova)
- [Comandos do dia a dia](#comandos-do-dia-a-dia)
- [Problemas comuns](#problemas-comuns)
- [Segurança](#segurança)

## O que você vai precisar

| Item | Para quê |
|------|----------|
| Uma conta na [Hostinger](https://www.hostinger.com/br?REFERRALCODE=KTDFALECOTW5) e um plano de **VPS** | O computador na nuvem onde o MCP vai rodar |
| Um endereço (domínio ou subdomínio), **opcional** | Ex.: `mcp.seuorgao.gov.br`. Sem domínio, dá para usar um endereço gratuito baseado no IP (Passo 3) |
| O endereço do SEI do seu órgão | Ex.: `sei.seuorgao.gov.br`, para restringir o login a ele |
| Cerca de **30 minutos** | A maior parte é esperar a VPS ser criada e o primeiro build terminar |

**Qual plano escolher?** O mcp-seipro usa pouca memória parado e chega perto de 1 GB quando precisa abrir o navegador interno (caso de SEI atrás da Cloudflare). O **KVM 1** já atende um órgão pequeno ou médio. Escolha o **KVM 2** se muitas pessoas forem usar ao mesmo tempo ou se você quiser rodar outros sistemas na mesma VPS.

## Visão geral do que será montado

```
 Claude / ChatGPT                VPS Hostinger (Docker)               SEI do órgão
┌────────────────┐  HTTPS  ┌────────────────────────────────┐  API  ┌─────────────┐
│  conector MCP  │ ──────> │  Caddy (HTTPS) ──> mcp-seipro  │ ────> │  mod-wssei  │
└────────────────┘         └────────────────────────────────┘       └─────────────┘
```

- **mcp-seipro**: o servidor MCP, que conversa com a API do SEI.
- **Caddy**: a porta de entrada. Ele obtém e renova sozinho o certificado HTTPS (cadeado no navegador), sem você configurar nada.
- Os arquivos prontos ficam nesta pasta do repositório: [`docker-compose.yml`](docker-compose.yml), [`Caddyfile`](Caddyfile) e [`exemplo.env`](exemplo.env).

**Nenhuma senha do SEI fica gravada no servidor.** Cada pessoa informa a própria URL, usuário e senha do SEI na tela de login que aparece ao conectar; esses dados viajam criptografados (AES-256-GCM) dentro do token de acesso. O servidor não tem banco de dados.

---

## Passo 1 — Contratar a VPS na Hostinger

1. Acesse **[hostinger.com/br](https://www.hostinger.com/br?REFERRALCODE=KTDFALECOTW5)** e abra o menu **VPS** (às vezes aparece como "Hospedagem VPS").
2. Escolha o plano (**KVM 1** ou **KVM 2**, veja acima) e o período. Períodos mais longos saem mais baratos por mês.
3. Conclua o pagamento e entre no **hPanel** (o painel da Hostinger).
4. O hPanel abre o assistente de configuração da VPS. Preencha assim:
   - **Localização do servidor:** escolha **Brasil**, se disponível. Fica mais perto do SEI e dos usuários.
   - **Sistema operacional:** procure, entre os aplicativos, a opção **Docker** (é um Ubuntu que já vem com o Docker instalado). Se não encontrar, escolha **Ubuntu 24.04** simples; o Passo 4 instala o Docker.
   - **Senha do root:** crie uma senha forte e **guarde num gerenciador de senhas**. É a senha de administrador do servidor.
   - **Chave SSH:** opcional. Se você não sabe o que é, pode pular.
   - Ofertas adicionais (scanner de malware, painéis etc.) não são necessárias.
5. Clique em concluir e aguarde alguns minutos até a VPS aparecer como **em execução**.
6. Na tela da VPS, anote o **endereço IP** (algo como `187.127.54.251`). Você vai usá-lo nos próximos passos.

## Passo 2 — Abrir o terminal da VPS

O terminal é onde você vai colar os comandos. Há dois jeitos:

**Jeito mais fácil — pelo navegador:** na tela da VPS no hPanel, clique em **Terminal do navegador** (ou "Browser terminal"). Abre uma janela preta já conectada como `root`.

**Pelo seu computador (SSH):** abra o Terminal (macOS/Linux) ou o PowerShell (Windows) e digite, trocando pelo IP da sua VPS:

```bash
ssh root@187.127.54.251
```

Na primeira vez ele pergunta se você confia no servidor: digite `yes` e Enter. Depois, digite a senha do root (nada aparece enquanto você digita; é normal) e Enter.

> **Dica para colar comandos:** no terminal do navegador, use o botão direito ou `Ctrl+Shift+V`. Cole **um bloco por vez** e espere terminar antes do próximo.

## Passo 3 — Escolher o endereço (domínio)

O Claude só aceita conectores com **HTTPS**, e o certificado HTTPS precisa de um nome, não só do IP. Escolha uma das opções:

### Opção A — Domínio ou subdomínio próprio (recomendada)

Use um subdomínio como `mcp.seuorgao.gov.br` (peça à TI do órgão) ou um domínio seu. É preciso criar um **registro DNS do tipo A** apontando para o IP da VPS:

| Tipo | Nome | Aponta para | TTL |
|------|------|-------------|-----|
| A | `mcp` | `187.127.54.251` (o IP da sua VPS) | 300 ou o padrão |

- **Domínio na Hostinger:** hPanel → **Domínios** → escolha o domínio → **DNS / Nameservers** → adicione o registro acima.
- **Domínio em outro lugar** (Registro.br, Cloudflare, TI do órgão): crie o mesmo registro no painel de DNS de lá. Na Cloudflare, deixe a nuvem **cinza** ("DNS only"): o proxy laranja atrapalha a emissão do certificado.

A propagação costuma levar de alguns minutos a uma hora. Para conferir, rode no terminal da VPS (trocando pelo seu domínio):

```bash
getent hosts mcp.seuorgao.gov.br
```

Se aparecer o IP da VPS, está pronto.

### Opção B — Sem domínio (para testar ou começar já)

Use o serviço gratuito [sslip.io](https://sslip.io): ele transforma o IP num nome. Troque os pontos do IP por traços e acrescente `.sslip.io`:

```
IP 187.127.54.251   →   endereço 187-127-54-251.sslip.io
```

Não é preciso configurar nada. A ressalva é que você passa a depender de um serviço de terceiros; para uso oficial de um órgão, prefira a Opção A. Se mudar de ideia depois, basta trocar o endereço no Passo 6 e subir de novo.

## Passo 4 — Conferir o Docker

O Docker é o programa que roda o mcp-seipro e o Caddy em "caixinhas" isoladas. No terminal da VPS:

```bash
docker --version && docker compose version
```

- Se aparecerem duas linhas com números de versão, pule para o Passo 5.
- Se aparecer `command not found`, instale com o script oficial do Docker (leva 1 ou 2 minutos):

```bash
curl -fsSL https://get.docker.com | sh
```

Depois rode de novo o primeiro comando para confirmar.

## Passo 5 — Baixar o mcp-seipro

```bash
apt-get update && apt-get install -y git
git clone https://github.com/SEI-Pro/mcp-seipro.git /opt/mcp-seipro
cd /opt/mcp-seipro/deploy/vps
```

O que isso faz: instala o `git` (se ainda não houver), baixa o código para a pasta `/opt/mcp-seipro` e entra na pasta com os arquivos de instalação.

## Passo 6 — Configurar

A configuração fica num arquivo chamado `.env`. Os comandos abaixo criam o arquivo a partir do modelo e preenchem tudo de uma vez. **Antes de colar, troque os dois endereços de exemplo** pelos seus:

- `mcp.seuorgao.gov.br` → o endereço escolhido no Passo 3 (sem `https://`)
- `sei.seuorgao.gov.br` → o endereço do SEI do seu órgão (só o nome, sem `https://` e sem caminho)

```bash
cd /opt/mcp-seipro/deploy/vps
cp exemplo.env .env
sed -i "s|^DOMINIO=.*|DOMINIO=mcp.seuorgao.gov.br|" .env
sed -i "s|^SEI_ALLOWED_HOSTS=.*|SEI_ALLOWED_HOSTS=sei.seuorgao.gov.br|" .env
sed -i "s|^JWT_SECRET=.*|JWT_SECRET=$(openssl rand -hex 32)|" .env
chmod 600 .env
```

O que cada linha faz:

| Linha | Efeito |
|-------|--------|
| `cp exemplo.env .env` | Cria o arquivo de configuração a partir do modelo |
| `DOMINIO=` | O endereço público do servidor. O Caddy emite o certificado para ele |
| `SEI_ALLOWED_HOSTS=` | Só aceita login no SEI desse endereço. Protege o servidor de ser usado contra outros sites. Para aceitar mais de um, separe por vírgula; `*.gov.br` aceita qualquer endereço `.gov.br` |
| `JWT_SECRET=` | Gera uma chave secreta aleatória que protege os tokens de acesso. Não precisa anotar, mas **não a compartilhe** |
| `chmod 600 .env` | Deixa o arquivo legível só pelo administrador |

Confira o resultado (o comando não mostra a chave secreta, só o tamanho dela):

```bash
grep -E '^(DOMINIO|SEI_ALLOWED_HOSTS|INSTALL_BROWSER)=' .env
awk -F= '/^JWT_SECRET=/{print "JWT_SECRET com", length($2), "caracteres"}' .env
```

Deve aparecer o seu domínio, o seu SEI, `INSTALL_BROWSER=true` e `JWT_SECRET com 64 caracteres`.

> **Prefere editar à mão?** Rode `nano .env`, altere as linhas, salve com `Ctrl+O` e Enter e saia com `Ctrl+X`.
>
> **O SEI do seu órgão não usa Cloudflare?** Troque `INSTALL_BROWSER=true` por `false`: a instalação fica uns 450 MB menor e o build mais rápido. Na dúvida, deixe `true`; o servidor só usa o navegador interno quando o SEI exige.

## Passo 7 — Subir o servidor

Ainda na pasta `/opt/mcp-seipro/deploy/vps`:

```bash
docker compose up -d --build
```

Na primeira vez leva de **5 a 10 minutos**: o Docker monta a imagem do mcp-seipro (com o navegador interno, se `INSTALL_BROWSER=true`) e baixa o Caddy. Muitas linhas vão passar na tela; é normal. Ao terminar, você volta para o prompt (`root@...:~#`).

O `-d` deixa os serviços rodando em segundo plano. Eles também voltam sozinhos se a VPS reiniciar.

## Passo 8 — Conferir se está funcionando

**1. Os dois serviços estão de pé?**

```bash
docker compose ps
```

Deve listar `mcp-seipro-app-1` com **`(healthy)`** e `mcp-seipro-caddy-1` como **`Up`**. Logo após subir, o app pode aparecer como `(health: starting)` por até um minuto.

**2. O HTTPS e a proteção por login estão ativos?** Troque pelo seu domínio:

```bash
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://mcp.seuorgao.gov.br/mcp
```

A resposta esperada é **`401`**. Ela quer dizer "o servidor está no ar, com HTTPS válido, e exige login", que é exatamente o que deve acontecer.

**3. Pelo navegador:** abra `https://mcp.seuorgao.gov.br`. Deve aparecer a página **"SEI Pro MCP Server"**, com o cadeado de site seguro.

Se algo não bateu, veja [Problemas comuns](#problemas-comuns).

## Passo 9 — Conectar no Claude

1. Acesse [claude.ai](https://claude.ai) → **Configurações** → **Conectores**.
2. Clique em **Adicionar conector personalizado**.
3. Dê um nome (ex.: `SEI Pro`) e cole a URL do seu servidor, **terminando em `/mcp`**:
   `https://mcp.seuorgao.gov.br/mcp`
4. Clique em **Conectar**. Abre a tela de login do SEI Pro, servida pelo seu servidor.
5. Preencha:
   - **URL da API do SEI**: `https://sei.seuorgao.gov.br/sei/modulos/wssei/controlador_ws.php/api/v2` (veja a dica abaixo)
   - **Usuário** e **Senha**: os mesmos do SEI
   - **Órgão**: normalmente `0`
6. Clique em **Conectar**. Pronto: o conector aparece no Claude web, no Claude Desktop e no app do celular.

> **Como descobrir a URL da API e o código do órgão:** no SEI, role a barra lateral esquerda até o fim. O QR Code do aplicativo móvel contém um link como
> `https://sei.orgao.gov.br/sei/modulos/wssei/controlador_ws.php/api/v2;siglaorgao: ORGAO;orgao: 0;contexto:`.
> A URL é a parte antes do primeiro `;` e o órgão é o número depois de `orgao:`.

Cada colega do órgão adiciona o mesmo conector e faz login com a **própria** conta do SEI. Ninguém enxerga os dados de ninguém.

O mesmo endereço funciona em outros clientes MCP com OAuth, como o ChatGPT (conectores/apps personalizados) e o Gemini.

---

## Instalar com a ajuda de uma IA

Se você usa uma IA com acesso a terminal (Claude Code, Claude Desktop com terminal, Cursor, Codex etc.), ela pode executar os comandos com você. Numa IA de conversa comum (Claude, ChatGPT, Gemini), ela vai guiar passo a passo e você cola os comandos no terminal da VPS.

**Como usar:** copie o bloco abaixo (no GitHub, use o botão de copiar no canto do bloco), preencha os três campos entre colchetes no topo e cole na sua IA.

```text
Quero instalar o servidor MCP do SEI Pro (mcp-seipro) numa VPS da Hostinger e preciso que você me conduza, um passo por vez.

MEUS DADOS
- IP da VPS: [COLE AQUI O IP, ex.: 187.127.54.251]
- Endereço público do MCP: [ex.: mcp.seuorgao.gov.br — ou, sem domínio, o IP com traços + .sslip.io, ex.: 187-127-54-251.sslip.io]
- Endereço do SEI do meu órgão: [ex.: sei.seuorgao.gov.br — só o nome, sem https://]

COMO VOCÊ DEVE TRABALHAR
- Siga o guia oficial: https://github.com/SEI-Pro/mcp-seipro/blob/main/deploy/vps/README.md . Se puder abrir links, leia-o antes de começar. Não invente passos fora dele.
- Um passo por vez: explique em uma ou duas frases o que o comando faz, mostre o comando já preenchido com os meus dados e espere eu colar a saída antes de seguir.
- Se você consegue executar comandos (tem terminal), rode-os você mesmo, mas me mostre cada comando antes. O acesso à VPS é "ssh root@IP".
- Nunca me peça para colar no chat a senha do root nem o conteúdo do JWT_SECRET. Se o SSH pedir senha, eu digito no meu terminal.
- Não desative firewall, não altere configurações do SSH e não instale nada além do que o guia pede, sem me perguntar antes.
- Se um comando falhar, leia a mensagem de erro, consulte a seção "Problemas comuns" do guia e me diga o que viu antes de propor a correção.

ROTEIRO (comandos executados na VPS, como root)
1. Conferir o DNS: "getent hosts <ENDEREÇO DO MCP>" precisa devolver o IP da VPS. Se eu usar sslip.io, pule. Se não bater, me ajude a criar o registro A (nome do subdomínio → IP) e espere propagar.
2. Conferir o Docker: "docker --version && docker compose version". Se não existir: "curl -fsSL https://get.docker.com | sh".
3. Baixar o código:
   apt-get update && apt-get install -y git
   git clone https://github.com/SEI-Pro/mcp-seipro.git /opt/mcp-seipro
   cd /opt/mcp-seipro/deploy/vps
4. Configurar (troque pelos meus dados):
   cp exemplo.env .env
   sed -i "s|^DOMINIO=.*|DOMINIO=<ENDEREÇO DO MCP>|" .env
   sed -i "s|^SEI_ALLOWED_HOSTS=.*|SEI_ALLOWED_HOSTS=<ENDEREÇO DO SEI>|" .env
   sed -i "s|^JWT_SECRET=.*|JWT_SECRET=$(openssl rand -hex 32)|" .env
   chmod 600 .env
   Conferir sem exibir o segredo:
   grep -E '^(DOMINIO|SEI_ALLOWED_HOSTS|INSTALL_BROWSER)=' .env
   awk -F= '/^JWT_SECRET=/{print "JWT_SECRET com", length($2), "caracteres"}' .env
5. Subir: "docker compose up -d --build" (de 5 a 10 minutos na primeira vez).
6. Verificar:
   docker compose ps   → app "(healthy)" e caddy "Up"
   curl -s -o /dev/null -w "%{http_code}\n" -X POST https://<ENDEREÇO DO MCP>/mcp   → precisa responder 401
   Se não der 401, olhe "docker compose logs caddy --tail 50" e "docker compose logs app --tail 50".
7. No fim, me explique como adicionar o conector no Claude (Configurações → Conectores → Adicionar conector personalizado, URL https://<ENDEREÇO DO MCP>/mcp) e o que preencher na tela de login do SEI Pro (URL da API do SEI, usuário, senha e órgão).

Comece pelo passo 1.
```

---

## Atualizar para uma versão nova

Quando sair uma versão nova do mcp-seipro, entre no terminal da VPS e rode:

```bash
cd /opt/mcp-seipro && git pull
cd deploy/vps && docker compose up -d --build
docker image prune -f
```

O primeiro comando baixa o código novo; o segundo remonta e reinicia o servidor; o terceiro apaga imagens antigas para não encher o disco. Os usuários continuam conectados, porque o `JWT_SECRET` não muda.

## Comandos do dia a dia

Todos rodam dentro de `/opt/mcp-seipro/deploy/vps` (`cd /opt/mcp-seipro/deploy/vps` antes).

| Para quê | Comando |
|----------|---------|
| Ver se está rodando | `docker compose ps` |
| Ver o log do servidor (Ctrl+C sai) | `docker compose logs -f app` |
| Ver o log do HTTPS/certificado | `docker compose logs caddy --tail 50` |
| Reiniciar | `docker compose restart` |
| Parar | `docker compose down` |
| Subir de novo | `docker compose up -d` |
| Uso de memória e CPU | `docker stats --no-stream` |

## Problemas comuns

| Sintoma | Causa provável | O que fazer |
|---------|----------------|-------------|
| `curl` dá erro de certificado (`SSL`, `certificate`) ou não conecta | O DNS ainda não aponta para a VPS, ou as portas 80/443 estão fechadas | Confira com `getent hosts SEU_DOMINIO`. Veja `docker compose logs caddy --tail 50`. Se você criou um firewall no hPanel (VPS → Segurança → Firewall), libere as portas **22, 80 e 443** |
| Log do Caddy fala em `rate limit` ou `too many certificates` | Limite de emissão do Let's Encrypt (comum com sslip.io ou após muitas tentativas) | Espere uma hora e rode `docker compose restart caddy`, ou passe para um domínio próprio (Opção A) |
| Na Cloudflare, o certificado não sai | O proxy laranja está ligado no registro DNS | Deixe o registro como **DNS only** (nuvem cinza) |
| `docker compose ps` mostra o app como `unhealthy` ou reiniciando | Erro na subida, quase sempre configuração | `docker compose logs app --tail 50`. Se aparecer `JWT_SECRET ausente ou curto`, refaça a linha do `JWT_SECRET` do Passo 6 e rode `docker compose up -d` |
| Erro `defina DOMINIO no arquivo .env` | O `.env` não foi criado ou está sem o domínio | Refaça o Passo 6, dentro de `/opt/mcp-seipro/deploy/vps` |
| `curl` responde `502` | O app ainda está iniciando ou caiu | Espere um minuto e veja `docker compose ps` e o log do app |
| Na tela de login: endereço do SEI recusado | O SEI informado não está em `SEI_ALLOWED_HOSTS` | Corrija a linha no `.env` (`nano .env`) e rode `docker compose up -d` |
| Login recusado com "Cloudflare" ou 403 | O SEI do órgão está atrás da Cloudflare | Confira se `INSTALL_BROWSER=true` no `.env`. Se estava `false`, troque e rode `docker compose up -d --build` |
| Login dá erro de autenticação em dois fatores | O SEI do órgão exige 2FA para todos | A API do SEI não aceita o código 2FA. A saída é o administrador do SIP liberar uma pausa de 2FA para o usuário |
| Build para com `no space left on device` | Disco cheio de imagens antigas | `docker system prune -af` e rode o build de novo |
| Build ou servidor morre sem mensagem (`Killed`) | Memória insuficiente | Verifique com `free -h`. Se a VPS tiver pouca RAM, use `INSTALL_BROWSER=false` (se o SEI não usa Cloudflare) ou passe para um plano maior |

## Segurança

- **Guarde a senha do root** num gerenciador de senhas. Se possível, configure uma chave SSH no hPanel e use-a no lugar da senha.
- **Não compartilhe o arquivo `.env`.** Quem tiver o `JWT_SECRET` consegue forjar tokens. Se ele vazar, gere outro (linha do `JWT_SECRET` no Passo 6) e rode `docker compose up -d`; todos os usuários precisarão reconectar o conector.
- **Mantenha `SEI_ALLOWED_HOSTS` preenchido** com o SEI do órgão. Sem ele, o servidor aceita login em qualquer SEI público.
- **Atualize o sistema** de vez em quando: `apt-get update && apt-get upgrade -y`. Atualize também o mcp-seipro ([veja acima](#atualizar-para-uma-versão-nova)).
- **Backup:** não há banco de dados nem arquivos de usuário. Se a VPS for perdida, basta repetir este guia; só o `JWT_SECRET` muda, e os usuários reconectam.
- Ajustes avançados (validade dos tokens, clientes OAuth aceitos etc.) estão na tabela de variáveis do [README principal](../../README.md#variáveis-do-modo-remoto). Acrescente-as no `.env` e rode `docker compose up -d`.
