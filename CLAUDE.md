# mcp-seipro — Contexto para Claude Code

## O que é

MCP Server para o SEI (Sistema Eletrônico de Informações) via API REST mod-wssei v2 + scraper HTTP do frontend web (modo híbrido).
~116 tools cobrindo processos, documentos, tramitação, assinatura, blocos, marcadores, acompanhamento, credenciamento, modelos e mais.
Funciona com qualquer instância SEI que tenha o módulo mod-wssei v2 instalado.

## Stack

- Python 3.11+, FastMCP (mcp SDK 1.12+), httpx, BeautifulSoup, markdownify, pdfplumber, pytesseract
- Transport: stdio (local) ou Streamable HTTP + OAuth (remoto: `https://mcp.seipro.io`, na VPS KVM4)
- Configuração: variáveis de ambiente (SEI_URL, SEI_USUARIO, SEI_SENHA, SEI_ORGAO)

## Produção (mcp.seipro.io)

- Roda na VPS Hostinger KVM4 desde 2026-10-24: pilha em `/srv/mcp-seipro`, publicação com `/srv/mcp-seipro/deploy/deploy.sh [commit]` como root, depois de `git pull` no clone `/home/pedro/mcp-seipro`. Arranjo completo em `deploy/README.md`.
- Log do app no journald do host (`journalctl -t mcp-seipro`, 7 dias): o `compose.sh logs app` só vê o contêiner atual, e cada deploy o recria
- **Nunca `railway up` no projeto `mcp-seipro` do Railway**: o serviço de lá é o proxy de transição (`deploy/railway-proxy/`), e o upload do código abriria um segundo servidor com outro `JWT_SECRET`.
- `JWT_SECRET` (em `/srv/mcp-seipro/env/app.env`) sela tokens e clientes OAuth: trocá-lo desconecta todo mundo. Instâncias de terceiros: guia da Hostinger em `deploy/vps/README.md` (compose com Caddy, independente do `deploy/` da oficial).
- DNS de `seipro.io` na Cloudflare (token em `~/.config/cloudflare/pedrohsoares.env` no Mac do Pedro).

## Arquivos principais

- `src/mcp_seipro/server.py` — FastMCP server com ~116 tools + helpers (_resolver_documento, _resolver_processo)
- `src/mcp_seipro/sei_client.py` — Cliente REST assíncrono para mod-wssei v2 (auth automática, auto-reauth 401/403, cache de metadados TTL 1h)
- `src/mcp_seipro/sei_web_client.py` — Cliente HTTP scraper do frontend web do SEI (login SIP, sessão persistente, parser de inbox/árvore/histórico)
- `src/mcp_seipro/html_utils.py` — html_to_text, html_to_markdown, pdf_to_text, pdf_to_markdown (com OCR fallback), sanitize_iso8859
- `src/mcp_seipro/sei_styles.py` — Dicionário de 39 estilos CSS do SEI + helpers (html_referencia_sei, html_destinatario)

## Convenções importantes

### API do SEI
- O `protocoloFormatado` (número SEI que o usuário vê) é DIFERENTE do `id` interno do documento
- A pesquisa Solr (`/processo/pesquisar?palavrasChave=`) funciona em produção para resolver número SEI → processo → id
- Documentos recém-criados podem não estar indexados no Solr ainda
- Paginação usa `start` como número de PÁGINA (0-indexed), não offset
- `listar_usuarios` filtra por unidade com parâmetro `unidade={id}` (a API ignora `filter` para nomes)
- `assuntos` no `criar_processo` precisa ser JSON: `[{"id":"876"}]`
- `alterar_processo` exige TODOS os campos (busca dados atuais primeiro)
- Hipóteses legais com sufixo (S) = sigiloso, sem = restrito

### Estilos CSS do SEI para documentos
- Corpo de Despachos: `Paragrafo_Numerado_Nivel1` (autonumera 1. 2. 3.)
- Títulos de Notas Técnicas: `Item_Nivel1/2/3/4` (≈ H1/H2/H3/H4)
- Alíneas: `Item_Alinea_Letra` — NUNCA escrever a) b) no texto
- Incisos: `Item_Inciso_Romano` — NUNCA escrever I - II - no texto
- Destinatário: `Texto_Alinhado_Esquerda` com span `ancoraSei interessadoSeiPro data-id`
- Referências SEI: span `ancoraSei` com `id="lnkSei{id_documento}"`
- `sei_editar_secao` preenche seções somenteLeitura automaticamente

### Compatibilidade de versão do mod-wssei
- **Todos os ~116 endpoints existem desde o mod-wssei 2.0.0** (SEI 4.0.x)
- Exceções: `sei_listar_relacionamentos` (`GET /processo/{id}/relacionamentos`) requer **mod-wssei 3.0.2+** (SEI 5.0.x); `sei_remover_marcador_processo` (`POST /marcador/processo/{id}/remover`) usa rota que **o mod-wssei oficial não tem** (conferido até a 3.0.6) — vem de `patches/mod-wssei-remover-marcador.patch`, que o órgão aplica. Sem a rota, a tool diz que ela não respondeu como rota do wssei (404/405/500 sem JSON `sucesso`)
- O filtro por usuário gerador em `GET /processo/pesquisar` (`idUsuarioGerador1..3`) também **não está no oficial até a 3.0.6** — vem de `patches/mod-wssei-pesquisar-usuario-gerador.patch` (master/3.0.x, aplica na 3.0.6) ou `patches/mod-wssei-pesquisar-usuario-gerador-2.2.1.patch` (SEI 4.1.x, aplica na 2.2.0 e 2.2.1). Sem o patch, o MCP filtra no cliente (ver seção abaixo)
- **Marcador vazio NÃO remove** no SEI 4+: `AndamentoMarcadorRN::cadastrar/alterar` recusam com "Marcador não informado." (o `gerenciar` do SEI 3.1, que tratava id nulo como remoção, sumiu quando o processo passou a ter vários marcadores). Remoção é `AndamentoMarcadorRN::remover`, que grava o andamento de remoção mesmo sem o marcador estar no processo e não filtra por unidade — o patch confere antes
- Tabela de compatibilidade SEI ↔ mod-wssei:
  - SEI 4.0.x → mod-wssei 2.0.x (131 endpoints)
  - SEI 4.1.1 → mod-wssei 2.2.0 (131 endpoints, correções de bugs)
  - SEI 5.0.x → mod-wssei 3.0.1 (131 endpoints, compat PHP 8.2)
  - SEI 5.0.x → mod-wssei 3.0.2 (132 endpoints, +relacionamentos)
- Diferenças entre versões são majoritariamente correções de bugs e encoding, não endpoints novos
- v3.0.x corrigiu `iconv()` → `mb_convert_encoding()` para compatibilidade PHP 8.2
- v3.0.2 adicionou campo `dataHora` na resposta de `listar_assinaturas`
- Se um endpoint falhar com erro inesperado, usar `sei_versao` para verificar a versão instalada
- Funcionalidades que dependem do core SEI (ex: credenciamento) podem não funcionar se o órgão não habilitou processos sigilosos

### Arquitetura híbrida REST + Web scraper
- **SEIWebClient** (sei_web_client.py) faz login via formulário SIP, captura `infra_hash` da cadeia de redirects e mantém sessão persistente
- Login web requer enviar `sbmLogin=Acessar` (par name=value do botão submit) — sem ele o backend PHP ignora o POST silenciosamente
- O token CSRF é dinâmico (`hdnToken<hash>`) e precisa ser capturado do GET inicial da página de login
- `infra_hash` é `sha256(params + sessionSecret)` — válido enquanto a sessão SIP viver, reaproveitado entre chamadas
- Visualização Detalhada forçada via POST `hdnTipoVisualizacao=D` no form de procedimento_controlar
- Especificação extraída do `onmouseover` do link do processo (`infraTooltipMostrar('Especificação','Tipo')`) — disponível INDEPENDENTE da configuração de colunas do painel
- Labels de documentos parseados via regex: "Despacho GPF 2874369" → tipo=Despacho, sigla=GPF, numero=2874369
- Tools com caminho web: `sei_arvore_processo`, `sei_listar_atividades`, `sei_consultar_processo` (híbrida). `sei_listar_processos` e `sei_listar_documentos` perderam o caminho web ao ganhar saída tipada (o formato do scraper não cabe no schema); a árvore via web segue em `sei_arvore_processo`
- **Desde jun/2026 (SSO Microsoft da ANTAQ) o scraper web não loga mais → essas tools rodam por REST por padrão.** O caminho web virou opt-in via `SEI_WEB_SCRAPER=1` (gate `_web_scraper_enabled()` no server.py). Bug corrigido nesse processo: `listar_atividades` REST exige o param `procedimento` (não `protocolo`)

### List view enxuta de `sei_listar_processos` (para consumo por agente)
- `src/mcp_seipro/shaping.py` (`shape_processo_resumido`) converte o payload bruto da wssei (payload de tela de detalhe, ~28 flags "S"/"N", ciências = 29% dos bytes) numa list view tipada. Reduz ~82% o payload. Spec: `docs/spec_listar_processos.md`, testes: `tests/test_shaping.py`
- **D-1 (crítico):** `usuarioAtribuido`/`unidade` de topo da wssei NÃO é a atribuição na unidade consultada. `atribuido_unidade_atual` é derivado resolvendo por id contra `dadosAbertura.unidades[i]`↔`lista[i]` (paralelos) + regra "aberto só na unidade" + `atributos.unidade`. **Exige `sei_trocar_unidade` antes**, senão vem `null`
- Flags viram boolean; textos passam por `html.unescape`; `prazo` extraído em ISO; hex removido do nome do marcador. `incluir_detalhe=true` reanexa ciências/anotações; `apenas_contar=true` dá contagem barata
- `sei_resumo_processos` mantém REST direto (precisa dos flags estruturados de status para agrupamento)
- Cache in-memory TTL 1h no SEIClient para: `pesquisar_tipos_processo`, `listar_unidades_usuario`, `pesquisar_marcadores`

### Pesquisa de processos/documentos (`sei_pesquisar_processos`)
- **O `start` do `/processo/pesquisar` é OFFSET no Solr, não página.** `montaConsultaSolr` faz `$parametros->start = getNumPaginaAtual()` direto. O cliente agora recebe `pagina` e envia `pagina * limit`; antes `pagina=1` repetia a página 0 deslocada em uma linha (relato TJRR, dez/2026). `tem_proxima` passou a usar o `total` do Solr, não `len(itens) >= limit`
- O Solr indexa documentos **e** processos: a resposta traz uma linha por documento (dados do processo repetidos) e linhas de processo sem documento. `resumir_item` (pesquisa.py) achata os campos: `id_documento` nulo = linha de processo; `documento` `[]` vira `null` (PHP codifica `array()` vazio como lista e array associativo como objeto). `resumido=false` devolve o item bruto com `documento` normalizado
- **Filtro por usuário gerador**: a tela web usa 3 campos (`IdUsuarioGerador1..3` no core, `id_usu_ger` no Solr), mas o wssei oficial não expunha. A tool aceita `usuarios_geradores` (até 3, separados por vírgula; sigla, nome completo ou id):
  - **com o patch** (`patches/mod-wssei-pesquisar-usuario-gerador.patch` para master/3.0.x, aplica na 3.0.6; `...-2.2.1.patch` para SEI 4.1.x, aplica na 2.2.0/2.2.1), o filtro vai ao Solr e o total é exato. O patch valida os ids com `FILTER_VALIDATE_INT` na rota e `(int)` na RN (sintaxe Solr no valor não entra na consulta) e aceita `-1`, usado pela sonda
  - **sem o patch**, o MCP sonda com `idUsuarioGerador1=-1` (total 0 = suporta; cacheado 1 h) e faz fallback: varre em páginas de 1.000, filtra por id/sigla/nome no cliente, com teto de 50 páginas (50 mil itens) e `truncado=true` explícito. O Slim ignora parâmetro desconhecido em silêncio — mandar o filtro às cegas devolveria resultado não filtrado como se tivesse filtrado
  - `apenas_contar=true` devolve totais por usuário: 3 requisições `limit=1` com o patch; varredura única no fallback
- **`limit` máximo 1000**: acima disso o wssei monta resposta de vários MB e pode dar 504 (relato TJRR). Com a paginação corrigida, não é preciso pedir milhares de uma vez
- `sei_pesquisar_usuarios` mandava `filter`, mas `/usuario/pesquisar` lê `palavrachave` (e ignora `limit`/`start`; devolve no máximo 50). Corrigido — é o caminho para resolver sigla/nome → id do filtro
- PR upstream preparado, ainda **não enviado**: corpo em `patches/mod-wssei-pesquisar-usuario-gerador-PR.md` e passo a passo em `patches/mod-wssei-COMO-PUBLICAR-PR.md`
- Testes: `tests/test_pesquisar_processos.py`

### WAF / Cloudflare (sei.antaq.gov.br) — bloqueio de borda
- Desde a migração SEI 3.1 → 5 (jun/2026), **todo o domínio sei.antaq.gov.br está atrás de um Cloudflare Managed Challenge** (header `cf-mitigated: challenge`, página "Just a moment...", `server: cloudflare`)
- Afeta REST (`/sei/modulos/wssei/...`) E o frontend web (`/sip/login.php`, `/sei/`) — as DUAS metades da arquitetura híbrida
- O 403 vem da BORDA, antes de chegar ao wssei → ocorre com QUALQUER credencial. **Não é erro de login, de versão do mod-wssei nem do MCP** — nenhuma mudança de código resolve
- Browsers passam automaticamente (executam o JS challenge e obtêm cookie `cf_clearance`); clientes httpx/sem-JS levam 403
- Diagnóstico rápido: `.venv/bin/python scripts/diag_conectividade.py`
- Código já detecta e levanta `SEICloudflareBlocked` (REST) / `RuntimeError` claro (web) em vez de 403 opaco
- **Correção definitiva (lado ANTAQ/infra)**: regra de bypass no Cloudflare para `/sei/modulos/wssei/` (e `/sip/login.php` se usar scraper), idealmente com header secreto; depois configurar `SEI_EXTRA_HEADERS`
- Escape hatch temporário/frágil: `SEI_CF_CLEARANCE` (cookie do browser, expira e é atrelado a IP+UA)
- **Transporte auto-detectável (multi-órgão), `SEI_TRANSPORT`**:
  - `auto` (PADRÃO) — começa em httpx; ao detectar o desafio do Cloudflare (`_handle_cloudflare` → `_is_cloudflare_challenge`), **escala sozinho** para o browser (Playwright) via `_escalate_to_browser`, re-autentica e refaz a chamada. **Órgãos sem WAF nunca escalam — funciona como sempre funcionou.** Se o Playwright não estiver instalado, levanta `SEICloudflareBlocked` (genérico, sem hardcode de órgão).
  - `httpx` — força httpx (nunca escala). `browser` — força o Chromium desde o início (pula a 1ª tentativa httpx; útil em deploy dedicado a um órgão sabidamente atrás de CF).
  - `browser_transport.py` roteia o REST por um Chromium real que resolve o desafio; serializa chamadas, pesado. Extra `playwright` + `playwright install chromium`; na imagem `--build-arg INSTALL_BROWSER=true` (a instância oficial usa). Testes: `tests/test_transport.py`. Cobre só o SEIClient REST — o SEIWebClient (scraper, opt-in) ainda cai no CF.

### WAF do Cloudflare bloqueia ESCRITA por conteúdo (distinto do desafio)
- Além do Managed Challenge, o Cloudflare da ANTAQ tem **managed rules (WAF) que inspecionam o CORPO do POST**. O `POST /documento/secao/alterar` leva **403 "Attention Required"** quando o HTML das seções casa um padrão do ruleset — ex.: o conteúdo real de um template de Despacho. Payload benigno (mesmo grande, 22KB) passa; por isso "alguns docs editam, outros dão 403"
- É **bloqueio DURO** (`server: cloudflare`, 403, sem `cf-mitigated: challenge`) → o **browser-transport NÃO contorna** (ele passa o *challenge*, não o *managed-rule block*). Detectado por `_is_cloudflare_waf_block` → levanta `SEICloudflareBlocked` com mensagem específica de WAF; não re-autentica à toa
- **O gatilho é QUALQUER cor hexadecimal em atributo `style`** — não é o base64, não é o tamanho. Medido ao vivo em 30/07/2026 no doc 2979052 (NT 105). Refutou as hipóteses anteriores: 60 KB de HTML benigno **passa**; 21 KB de texto liso no lugar do brasão **bloqueia**. Primeiro caso isolado: `#333` do rodapé (seção dinâmica 742), em `<hr style="…border-top:medium double #333" />` — trocar por `black` passa; remover `double`, `medium` ou os `;` não resolve. Segundo caso, no dia seguinte: dois `color:#000000` no corpo (seção 740) deixaram o documento inescrevível de novo. É falso-positivo de managed rule sobre o `#` (marcador de comentário SQL) dentro de atributo — vem do template do SEI **e** de conteúdo colado, então não é problema de um documento só
- **Bissecção por prefixo mente; use remoção por janelas.** Truncar prefixo corta no meio de tag/palavra e produz fronteira artificial (num caso o limite caiu em `oportunam|ente`). Remover janelas de mesmo tamanho em offsets diferentes distingue o que interessa: se só uma ou duas remoções fazem passar, há culpado local; se quase todas passam, é score acumulativo. Foi assim que as duas cores `#000000` apareceram. Vale também checar **determinismo** (repetir o mesmo payload 3×) antes de concluir qualquer coisa — evita ler flutuação de score como padrão
- **Correção estrutural** (`sei_editar_secao`): seções com `DinamicaSecaoDocumento == "S"` vão **VAZIAS** no POST, sempre — não como fallback. `EditorRN::montarConteudoSecao` (core do SEI, idêntico em 3.1.7 e 5.0.x) usa `ConteudoOriginal` **lido do banco** para seção dinâmica e nem consulta o que veio no POST. Reenviá-las era mandar ~45% de bytes que o servidor descarta — e era por ali que o gatilho entrava. Critério é `SinDinamica`, **não** `somenteLeitura`: uma seção `somenteLeitura='S'` com `SinDinamica='N'` cai no ramo `else` e grava o que enviamos, então esvaziá-la **apagaria** a seção. Verificação pós-escrita relê e falha alto se alguma dinâmica voltou vazia (o SEI não regenerou)
- **Correção definitiva (lado ANTAQ/infra):** exceção de WAF para `/sei/modulos/wssei/` (ou desabilitar as managed rules nesse path). Verificado ao vivo 01/07/2026 no proc de teste 50300.018905/2018-67
- `_request` agora inclui o **corpo da resposta** no erro HTTP (`_raise_http_with_body`) — antes o `raise_for_status` engolia o `mensagem`/`exception` do wssei (ex.: "Conteúdo do documento incompleto")

### Normalização de entidades + escada de tentativas em `sei_editar_secao`
- **Entidades HTML são desescapadas antes do POST** (`normalizar_entidades_html` em html_utils.py) em TODAS as seções — inclusive nas relidas do próprio SEI, que é onde elas nascem e se acumulam a cada ciclo ler→reenviar. O SEI aceita UTF-8 literal. `&nbsp;` → ` ` (sobrevive ao ISO-8859-1). As **estruturais** (`&lt; &gt; &amp; &quot; &apos;` + numéricas equivalentes) são preservadas — desescapá-las viraria texto em marcação. Validado ao vivo: payload do doc 2953648 saiu com **zero** entidades
- **Sonda de WAF não-destrutiva** (`_waf_localizar_gatilho`): a chave é que `EditorRN::adicionarVersaoInterno` valida `versao` contra a última do documento e **lança a exceção ANTES de qualquer escrita** (o wssei manda `SinIgnorarNovaVersao='N'`). Logo, um POST com `versao=999999999` atravessa o WAF com o **corpo real** e o SEI o recusa sem tocar no documento. Isso permite bissectar o gatilho em produção sem o risco que inviabilizava a ideia (gravar conteúdo truncado). No 403-WAF a tool esvazia uma seção por vez até o corpo passar, depois bissecta por prefixo dentro da culpada, e reporta seção + posição + trecho. Limitado a `_MAX_SONDAS_WAF=14` e best-effort — diagnóstico nunca mascara o erro original
- **Envio parcial é impossível** — verificado no core: `adicionarVersaoInterno` compara a contagem de seções enviadas com a do banco e lança `Conteúdo do documento incompleto` se vier menos, além de exigir cada `idSecaoModelo` presente. Não existe PATCH de uma seção só; a docstring está certa
- **`dry_run=True`** devolve o payload exato (todas as seções normalizadas + bytes por seção + total) sem POST — isola o gatilho numa chamada só
- **Degrau 2 da escada: cores hexadecimais → `rgb()`.** No 403-WAF, `_converter_cores_hex` reescreve as cores **só dentro do valor de `style`** e refaz o POST; a troca renderiza idêntico. Restringir ao `style` é obrigatório: um regex solto casaria entidades numéricas (`&#233;`) e corromperia o texto. Validado ao vivo — tentativa 1 barrada, tentativa 2 com `rgb()` gravou
- **Âncora SEI: o TEXTO do link tem que ser o `protocoloFormatado` do id.** `EditorRN::processarLinkProtocolo` compara `arrProtocolos[id]` com o texto e, se diferirem, **descarta a tag** deixando só o texto. `idProtocolo` abrange **processos**, não só documentos — `<a id="lnkSei2378553">50300.004460/2024-86</a>` é válido porque 2378553 é o id do processo
- **`validar_referencias=True`** (padrão) parte do TEXTO do link (que é o que o usuário vê) e pergunta ao SEI qual id lhe corresponde. **Não opina sobre âncora de processo** (texto `NNNNN.NNNNNN/AAAA-NN`): a rota de consulta é de documento, e a versão anterior avisava nesses casos por colisão de namespace — chegou a induzir a "correção" de uma âncora correta, que o SEI então descartou e o link sumiu do documento. Avisos vão em `_avisos`, nunca bloqueiam a edição
- **`idSecaoModelo` inexistente não vira mais falso sucesso**: antes o POST gravava as seções atuais (no-op) e retornava sucesso. Agora: erro se NENHUM modelo informado existe (com a lista dos disponíveis); aviso em `_avisos` se só alguns

### Resolver nº SEI → id interno sem Solr
- `GET /documento/interno/formatado/consultar/{protocoloFormatado}` (ProtocoloRN::consultarRN0186) resolve **direto no banco** → funciona para documento **recém-criado**, que o Solr ainda não indexou. É a estratégia 1 de `_resolver_documento` (Solr virou a 2, id direto a 3)
- Retorna `idDocumento` (id interno), `nomeDocumento`, `protocolo` (= idProcedimento). NÃO devolve o discriminador I/X — o tipo vem da listagem do processo
- Validado ao vivo em SEI 5.0.4 / wssei 3.0.2: `2953648` → `3242105`

### `sei_listar_documentos`: ordem, paginação e list view
- A listagem do wssei é sempre ASC por sequência e **sem parâmetro de ordem** (`setOrdNumSequencia(ASC)`); `start` é PÁGINA. Para `ordem='desc'` ou offset alto, o cliente pagina o processo inteiro (`listar_documentos_todos`, teto de 25 páginas) e ordena client-side
- A resposta do wssei traz `total` (`getNumTotalRegistros`) — exposto como `total`, com `retornados`/`tem_proxima` (faltam documentos depois do recorte) e `truncado` (só o teto de 25 páginas lidas)
- `resumido=True` (padrão) → id, protocoloFormatado, tipo, tipo_documento, unidade, nome, assinado, cancelado, acesso. O bruto (`resumido=False`) estoura a janela em processos grandes. **Não há data na listagem** — o wssei não a devolve nesse endpoint; use `sei_consultar_documento_interno` (campo `dataElaboracao`)

### Upload de documento externo por base64
- `sei_criar_documento_externo` aceita `arquivo_base64` + `nome_arquivo` (aceita data URI) além de `arquivo_path` — que só serve para arquivos no disco do SERVIDOR onde o MCP roda. `alterar_documento_externo` idem, via `arquivo_bytes`
- `_post_multipart` no cliente dá ao upload o mesmo tratamento de borda/re-auth do `_request` (antes o upload usava `_client.post` cru e engolia Cloudflare/403)
- Teto: `SEI_MAX_UPLOAD_BASE64_MB` (padrão 50 MB). O limite do SEI **não** serve de teto prático — na ANTAQ `SEI_TAM_MB_DOC_EXTERNO` = **5124 MB**

### 403 do WAF ≠ 403 de autenticação
- Os dois chegam como 403 e pedem ações OPOSTAS. `SEIAcessoNegado` (nova exceção) é levantada quando o 403/401 sobrevive à re-autenticação e o corpo é JSON do wssei → é o SEI recusando (unidade/permissão). Se o corpo não é JSON e `server: cloudflare`, vira `SEICloudflareBlocked` (borda)
- As respostas de erro das tools agora trazem `erro_origem` (`cloudflare_waf` | `cloudflare_borda` | `sei_acesso`) e `erro_acao` (`_classificar_erro` no server.py)

### Resolução de id nas tools de seção (número SEI ≠ id interno)
- `sei_listar_secoes` e `sei_editar_secao` agora resolvem via `_resolver_documento` (igual `sei_ler_documento`) — antes tratavam o argumento como id interno cru → passar um `protocoloFormatado` retornava **outro documento silenciosamente** (colisão de namespace: ambos são inteiros de magnitude parecida)
- Ambas ecoam `_documento_resolvido` ({id_documento, nome, protocoloFormatado, idProcedimento}) — `nomeDocumento` (ex.: "Despacho 2949729") é o rótulo mais inequívoco. No `consultar_documento_interno`, o campo `protocolo` é o **idProcedimento** (não o nº do doc), e o nº SEI do doc sai do fim de `nomeDocumento`

### Saída tipada (`outputSchema` + `structuredContent`)
- Tool com retorno `-> str` gera o schema `{"result": string}`, e o Claude entrega ao modelo o `structuredContent`: o modelo lia JSON escapado dentro de string (`\n`, `\"`). Com modelo Pydantic no retorno, o schema descreve a forma real e a resposta cai 13–35%
- Tipadas até agora: `sei_listar_processos`, `sei_listar_documentos`, `sei_consultar_processo`, `sei_ler_documento`. Modelos em `src/mcp_seipro/saidas.py`; testes pelo protocolo em memória em `tests/test_saidas_tipadas.py` (chamar a função direto NÃO exercita a validação do SDK)
- **Erro em tool tipada é exceção** (`_falhar` → `ToolError` → `isError`), nunca `return _error(...)`: o SDK valida o retorno contra o schema e um `{"error": ...}` viraria "Output validation error". O texto leva o mesmo JSON (`erro_origem`/`erro_acao`), com o prefixo "Error executing tool X:"
- Modelos com `extra="allow"` (Pydantic descarta em silêncio campo não declarado) e `coerce_numbers_to_str` (a wssei manda id ora string, ora número). Chave com `_` inicial (`_nota`, `_aviso_acesso`) é alias
- `sei_ler_documento` devolve `CallToolResult` montado à mão: `content` com o documento em markdown puro, `structuredContent` com `{conteudo, liberado, aviso_acesso, bloqueio}`. Gate de restrito retendo conteúdo = `liberado=false` (não é erro)
- `sei_listar_documentos(resumido=False)` agora mantém a list view e põe o item da wssei em `bruto`, em vez de trocar a forma do item

### Tool annotations e o gate de aprovação do cliente ("No approval received")
- O "No approval received" é o **gate de aprovação por-ferramenta do CLIENTE** (ex.: Claude.ai), NÃO do código nem do SEI. O servidor não tem flag de "requires confirmation" — só sinaliza via **tool annotations** (hints MCP). Claude.ai **não suporta elicitation** → confirmações têm que ser parâmetro (ex.: `confirmar_acesso_restrito`), nunca prompt interativo
- `_aplicar_tool_annotations()` (fim do server.py) aplica `title` e `ToolAnnotations` às ~116 tools por **convenção de nome** (`sei_<verbo>_...`), sem anotar decorators à mão: leitura (`listar/pesquisar/consultar/buscar/ler/arvore/gerar/baixar/estilos/resumo/versao/parametros/verificar/historico/sugestao`) → `readOnlyHint=true` (cliente tende a auto-aprovar); escrita que apaga, sobrescreve ou não se desfaz (`excluir/remover/retirar/cancelar/cassar/renunciar/desativar/alterar/editar/assinar/enviar/concluir`) → `destructiveHint=true` (critério do diretório da Anthropic: "modifica ou apaga dado"; o cliente sempre pede confirmação); `alterar/editar` também `idempotentHint=true`; escritas aditivas (criar, incluir, anotar, registrar…) → `destructiveHint=false`. Todas com `openWorldHint=true`. Respeita annotation já declarada no decorator. **Tool nova precisa de título em `_TITULOS_TOOLS`** — o teste falha sem ele. Testes: `tests/test_annotations.py`, `tests/test_texto_ao_modelo.py` (instruções/descrições/respostas descrevem, não mandam o modelo usar memória)
- Diretório de conectores da Anthropic: avaliado em set/2026 e **descartado** — a policy exige ser dono (ou proxy autorizado) da API chamada, e o SEI é dos órgãos. A parte técnica (OAuth DCR+PKCE, 401 com `resource_metadata`, Streamable HTTP) já atendia. Política de privacidade do MCP: `PRIVACY.md`
- Ressalva: annotations são *hints* — muitos clientes pedem aprovação em escrita de qualquer forma. Correção garantida do prompt é do lado do usuário: marcar o conector como "Permitir sempre" no Claude.ai

### Estado verificado (atualização) — SEI 5.0.4 / wssei 3.0.2
- **REST login/senha via `/autenticar` VOLTOU A FUNCIONAR.** O bug `ConfiguracaoMdWSSEI not found` (abaixo) foi corrigido pela TI da ANTAQ. No transporte `auto` (padrão) o MCP detecta o CF e escala p/ browser sozinho — validado: token + `versao` {sei:5.0.4, wssei:3.0.2} + 258 unidades
- **O Cloudflare CONTINUA ativo na borda** → httpx puro leva 403, e o modo `auto` escala automaticamente (ou regra de bypass no WAF, ainda pendente)
- **Login do frontend web virou SSO Microsoft (Entra ID).** A página `/sip/login.php` só expõe "Entrar com Microsoft" (`acaoLogin(11,'Microsoft')` → `login_sso.php`); NÃO há mais campos usuário/senha. POST local é rejeitado. → O **scraper web (SEIWebClient) ficou inoperante**; usar REST. O REST `/autenticar` NÃO é afetado (caminho de auth separado, ainda aceita login/senha local)
- Automatizar o login Microsoft via Playwright esbarra em MFA/2FA + Conditional Access (IP de datacenter) — frágil e desnecessário pro core. Se o scraper for mesmo necessário, padrão viável é persistir sessão (`storage_state`) após login manual, não automação headless de senha

### Bug de instalação do wssei no SEI 5 da ANTAQ (lado servidor) — RESOLVIDO
- (Histórico) Pós-migração SEI 5 (jun/2026), `POST /autenticar` retornava **500** mesmo passando o Cloudflare: `Class "ConfiguracaoMdWSSEI" not found` em `MdWsSeiUsuarioRN.php:88` (`getTokenSecret()`)
- Causa: o arquivo de config do módulo (`<raiz>/sei/config/mod-wssei/ConfiguracaoMdWSSEI.php`) não foi recriado na migração — não é versionado (`.gitignore` do pengovbr/mod-wssei), é criado copiando `ConfiguracaoMdWSSEI.exemplo.php` (passo 6 do `docs/INSTALACAO.md`)
- Ocorria ANTES de validar credenciais → "falha com qualquer credencial". Corrigido pela TI da ANTAQ (arquivo recriado). Mantido aqui como referência caso reincida após updates do módulo

### Anuência para ler restritos (`access_control.py`)
- Três caminhos: caixa opcional no `/login` (sessão OAuth, **só nível 1**), `confirmar_acesso_restrito=true` (uma leitura) e `SEI_PERMITIR_RESTRITOS` (servidor inteiro, níveis 1 e 2; para instalação local, exposta no `manifest.json`)
- A caixa vira `anuencia_restritos` no payload do token, **fora de `sei`** (aquele dict vira kwargs do SEIClient); o refresh preserva. Token sem o campo = sem anuência. Nenhuma tool a concede
- Com autorização prévia, o `_aviso_acesso` sai compacto (sem `riscos` nem instrução): o texto longo manda pedir consentimento, e o modelo perguntaria de novo
- `/processo/consultar` devolve só o **id** da hipótese legal (o documento traz o nome): `_nome_hipotese` troca pelo nome no aviso, com a lista cacheada 1 h; o campo `hipoteseLegal` segue com o id, que a escrita usa
- Vale o nível do **documento**: a consulta do wssei não traz o nível do processo. Testes: `tests/test_anuencia_restritos.py`

### Segurança do modo HTTP (OAuth, deploy remoto)
- `auth.py`: tokens são **AES-256-GCM** (`s2.` + nonce‖ciphertext, chave via HKDF de `JWT_SECRET`), não mais base64+HMAC — a senha ficava legível no token. `JWT_SECRET` < 32 bytes → servidor não sobe
- Access 1 h, refresh 14 d **rotativo** (reuso fora de 30 s revoga a sessão inteira), teto de sessão 30 d. `/revoke` derruba a sessão (`sid`). Estado de revogação é **em memória** (restart esquece)
- `client_id` do registro dinâmico é **selado** (`c2.` + metadados criptografados) → sobrevive a restart sem banco. Sem isso, com access curto, todo deploy forçaria relogin
- `redirect_uri` só https em `OAUTH_ALLOWED_REDIRECT_HOSTS` (padrão claude.ai, claude.com) ou http loopback. A tela de login mostra cliente e destino; tudo escapado e servido com CSP sem script
- `seguranca.py`: URL do SEI no login exige https, host em `SEI_ALLOWED_HOSTS` (se definido) e IPs só públicos (anti-SSRF). `SEI_EXTRA_HEADERS`/`SEI_CF_CLEARANCE` só vão ao host de `SEI_URL` (ou `SEI_SECRET_HOSTS`)
- `arquivo_path` desabilitado em modo HTTP (era leitura arbitrária de arquivos do servidor, ex. `/proc/self/environ`). Testes: `tests/test_seguranca_http.py`

### Logins no SEI (modo HTTP): conferência no /login, cache por sessão, re-login
- **Restrição que governa:** senha errada repetida BLOQUEIA a conta no SEI. Nenhum caminho pode ter laço de tentativa de login; testes só contra SEI simulado (`tests/sei_simulado.py`)
- **Token do wssei leva a senha** criptografada e o wssei **refaz o login no SIP a cada requisição** (`MdWsSeiUsuarioRN::autenticarToken`). A chave dele é `sha1(TokenSecret + Ymd)` → o token morre quando a data do servidor do SEI vira. Senha trocada no SIP = toda requisição com o token velho vira um login recusado
- `POST /login` confere a senha com UMA chamada a `SEIClient.autenticar()`: recusa → 400 com o formulário; limite estourado → 429 sem tocar no SEI; borda/rede/SEI fora → 503 e **nenhum código emitido** (`auth._conferir_senha`). O cliente da conferência é fechado
- **Endereço do SEI que redireciona** (SEI-MG: `sei.mg.gov.br` → 301 → `www.sei.mg.gov.br`): o cliente NÃO segue redirect (a senha iria a host não validado). `_login_wssei` levanta `SEIEnderecoRedirecionado` (depois do teste de 2FA, que também é 3xx); o /login responde 400, não conta no limite e, se o destino é o mesmo site em https e termina em `/autenticar`, volta com o campo URL já trocado. Nas tools: `erro_origem: sei_endereco`. Antes era 503 "HTTP 301... tente de novo", lido pelos usuários como erro do mcp.seipro.io. Testes: `tests/test_login_redirecionamento.py`
- **Endereço que não é a API do wssei**: o `/autenticar` só lê JSON via `_json_do_wssei`; resposta < 500 sem JSON (página HTML, inclusive ISO-8859-1, que antes estourava `UnicodeDecodeError` no `resp.json()`) levanta `SEIRespostaNaoWssei` com o `<title>` da página. Vale também para 401/403 HTML sem Cloudflare (ex.: SEI-AL bloqueia `/sei/modulos/wssei/` com 403 "administrative rules"), que antes virava `SEICredencialRecusada` e contava como senha errada. Antes disso, `erro_formato_url_wssei` (seguranca.py) recusa no /login, **sem a senha sair do MCP**, o que com certeza não é a API: `.php` de página (login.php, controlador_externo.php, SeiWS.php), `/autenticar` no fim, `;` ou espaço no caminho, raiz de host `sei.*`/`sip.*`. Só preenche o campo quando a correção é certa (tirar `/autenticar`, pôr `/api/v2`); o caminho típico vai só no texto. Testes: `tests/test_login_endereco_errado.py`
- `limite_login.py`: 3 recusas por (host, órgão, usuário) em 15 min → recusa sem requisição ao SEI. Vale para o /login **e** para as tools. Login em andamento ocupa vaga; sucesso não zera
- `sessao_cache.py`: `SEIClient` autenticado por `sid` OAuth (estável no refresh), TTL 30 min, LRU 32 entradas / 3 com Chromium (contêiner de 1280 MB). Despejo fecha httpx/browser só quando o último request devolve o empréstimo (lifespan HTTP roda por request). Revogação invalida. **Senha recusada marca a sessão**: as chamadas seguintes recebem a mesma "Falha na autenticação SEI" sem requisição — só um /login novo sai disso
- `nova_chamada()`: `_unidade_ativa` e cache de marcadores **não** atravessam chamadas — a unidade atual é gravada por USUÁRIO no SEI (`InfraDadoUsuario`) e pode mudar em outra sessão/navegador
- Re-login em 401/403 (`_renovar_token_ou_negar`): token com menos de `SEI_RELOGIN_IDADE_MIN_S` (60 s) → acesso negado direto; mais velho → re-login uma vez, sob trava (chamadas concorrentes reaproveitam o token novo)
- Cache e limite são **por processo**. Com N workers: até N logins por sessão e N × 3 recusas por janela. Hoje é um processo só (uvicorn sem `--workers`), e o estado OAuth em memória já supõe isso

### 2FA obrigatória no SIP bloqueia a API (TJRR, dez/2026)
- Com "Autenticação em 2 Fatores = Obrigatória" no sistema SEI (ou perfil com 2FA), o `/autenticar` responde **302 para `/sip/login.php?...&msg=O sistema SEI requer o uso da autenticação em dois fatores.`** A senha passa em `SipWS::autenticarCompleto`; a recusa vem ao abrir a sessão (`LoginRN::loginInterno` → `validar2FatoresObrigatorio`, core 5.0.0)
- Sem saída no MCP: o SipWS não recebe código 2FA e o token do wssei refaz o login a cada requisição. Issue aberta: pengovbr/mod-wssei#89. Exceções do próprio SIP: login web com código, SSO com 2FA, ou **pausa de 2FA do usuário** (admin do SIP, prazo máximo `SIP_2_FATORES_TEMPO_DIAS_PAUSA_USUARIO`)
- O MCP detecta o redirecionamento (`_redirecionamento_ao_sip` → `SEILoginBarradoNoSip`, `erro_origem: sei_2fa`): no `/login` vira 403 com a mensagem do SIP e **não conta** no limite de recusas. No browser-transport o `fetch()` seguiria o 302; `_build_response` devolve um 302 sintético quando `redirected` (nenhuma rota do wssei redireciona). Testes: `tests/test_login_2fa.py`
- A interface SOAP nativa (`SeiWS`, 67 operações) não substitui: autentica o sistema cadastrado (sigla + identificação do serviço, IP/chave), não o usuário, e não tem assinatura, caixa do usuário, pesquisa, edição de seção nem conteúdo do documento (`consultarDocumento` dá metadados + `LinkAcesso`)

### Acentos nas rotas de escrita (TJRR, dez/2026: "RelatÃ³rios")
- O middleware do wssei converte o corpo com `mb_convert_encoding($item, 'ISO-8859-1')` **sem dizer a origem**: com o PHP em ISO-8859-1 (o que o manual do SEI manda) é operação nula, e o UTF-8 vai cru ao banco. Não era só a anotação: toda rota sem conversão explícita (andamento, marcador, bloco, acompanhamento, documento, sobrestamento, cargo do `/documento/assinar`)
- **Cada servidor faz 0, 1 ou 2 conversões**: 0 = PHP em ISO; 1 = PHP em UTF-8 (**ANTAQ**, com wssei 3.0.2); 2 = PHP em UTF-8 com wssei 3.0.4+ (o `EncodingMiddleware` passou a ser registrado duas vezes). Nunca fixar uma codificação: o que conserta o TJRR quebra a ANTAQ
- `charset_sei.py` + `SEIClient._conversoes_do_servidor`: sonda só de leitura (busca "ação" em `/serie/externo/pesquisar` com 0, 1 e 2 codificações), cache de 1 h, só quando há acento. `/processo/criar`, `/contato/criar` e o `cargo` das assinaturas em bloco (só 3.x) têm uma conversão explícita a mais. `login`/`senha`/`usuario` ficam intocados
- Travessão, aspas curvas e reticências viram ASCII (o SEI descarta os bytes 0x80-0x9F em alguns campos); o resto fora do ISO vira entidade numérica
- Upload: multipart montado à mão, porque o nome do arquivo não passa pelo middleware (vai sempre em ISO-8859-1) e o `FormData` do browser só produz UTF-8
- Anotação em bloco: o campo é `anotacao`; com `descricao` o wssei respondia sucesso e gravava NULL
- **Buscas (GET)**: a query string passa pelo mesmo middleware → `_request` a codifica com a mesma sonda (`charset_sei.consulta`). Sonda indeterminada = segue em UTF-8 (na escrita, o padrão é ISO)
- Os `utf8_decode` do filtro de contato/assunto/hipótese no wssei 2.x ficam em métodos `listar*` **só da API v1**: as rotas v2 não têm conversão extra
- `/processo/tipo/listar` e `/documento/tipo/pesquisar` comparam o filtro no PHP (e na 3.0.5+ tipo de processo acentuado nunca casa) → filtro com acento é aplicado no cliente (`_pesquisar_tipos`; `start` ali é posição contada de 1)
- `/processo/listar` e `/protocolomodelo/listar` **ignoram** `filter` (visto no código da 3.0.6)
- Simular a ANTAQ num SEI local: `mbstring.internal_encoding=UTF-8`, mantendo `default_charset=ISO-8859-1` (com `default_charset=UTF-8` o próprio SEI devolve nomes corrompidos)
- Testes: `tests/test_charset_escrita.py`, `tests/test_busca_acentos.py`

### Alterar processo/documento: o wssei remonta o registro a partir do POST
- O que não vai no corpo é **apagado**. `alterar_processo` reenvia especificação, assuntos, **interessados** e a **observação da unidade atual**; a tool converte `""` (campo omitido) em `None`
- A unidade atual só vem em `IdUnidadeAtual` do `/autenticar` → `SEIClient.unidade_atual()` faz um login novo na hora (só quando há observação a preservar ou criar). `POST /observacao/` exige `unidade`; há uma observação por unidade e processo
- Anotação: o wssei só aceita prioridade `S`/`N`; qualquer outro valor vira `N` em silêncio
- Documento: o wssei sobrescreve descrição, nível, hipótese, grau, assuntos, interessados, destinatários e observação (no externo também número, tipo, data, tipo de conferência e remetente — sem tipo, recusa). `_campos_para_alterar_documento` parte do `/documento/{interno,externo}/consultar` (completo desde o 2.0.0, textos com escape de HTML) e troca só o informado; se a consulta falha, não grava
- Testes: `tests/test_alterar_processo_observacao.py`, `tests/test_alterar_documento.py`

### Limitações conhecidas
- **Cancelar/excluir DOCUMENTO não existe na API**: o mod-wssei (conferido no master, 3.x) não tem rota nem RN para isso — as únicas rotas "cancelar" são `/bloco/assinatura/{id}/disponibilizacao/cancelar` e `/processo/{protocolo}/cancelar/sobrestamento`. Uma minuta indesejada só sai pela interface web (ou pelo scraper, hoje inoperante por SSO). Não há como fechar esse ciclo de erro do agente sem mudança no módulo
- Cancelar assinatura: a função `DocumentoRN::cancelarAssinaturaInternoControlado` existe no core SEI (linha 4026) mas NÃO está exposta na API REST
- `sei_marcar_nao_lido` usa workaround de enviar processo para a própria unidade
- Upload de doc externo: multipart/form-data com campo `anexo`, requer `dataElaboracao`
- Web scraper aborta se detectar CAPTCHA ou 2FA na página de login
- Colunas da Detalhada dependem da configuração do painel do usuário (mas especificação sempre vem do tooltip)
- `sei_listar_documentos` e `sei_arvore_processo` via web não retornam flags de status (assinado, cancelado, etc.) — para isso usar `sei_consultar_documento_externo` ou `sei_consultar_documento_interno` (REST) por documento

## Ambientes testados

- Produção: https://sei.antaq.gov.br/sei/modulos/wssei/controlador_ws.php/api/v2
- Treinamento: https://treinamentosei.antaq.gov.br/sei/modulos/wssei/controlador_ws.php/api/v2 (instável)

## Plano futuro

Ver `.claude/plans/roadmap.md` para o plano completo de ecossistema (interface web, mobile, SaaS, plugins).
