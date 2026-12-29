"""Cliente REST genérico para o mod-wssei v2 do SEI."""

import asyncio
import base64
import html as html_lib
import json
import logging
import os
import re
import time
import unicodedata
from typing import Any, Optional
from urllib.parse import quote, urlsplit

import httpx

from mcp_seipro import charset_sei
from mcp_seipro.pesquisa import casa_usuario, documento_do_item, normalizar_texto

logger = logging.getLogger(__name__)

# Filtro por usuário gerador sem o patch no módulo: varre a pesquisa em páginas
# de 1.000 e filtra no MCP. O teto evita baixar um órgão inteiro por acidente;
# quando ele é atingido, a resposta sai com truncado=true (nunca em silêncio).
_TAMANHO_PAGINA_FILTRO_CLIENTE = 1000
_MAX_CONSULTAS_FILTRO_CLIENTE = 50


class SEICloudflareBlocked(Exception):
    """A requisição foi barrada por um desafio do Cloudflare na borda.

    O tráfego NÃO chegou ao módulo wssei: o 403 vem do WAF (Managed Challenge /
    JS challenge), não do SEI nem do MCP — por isso ocorre com qualquer
    credencial. No transporte 'auto' (padrão), o MCP tenta contornar sozinho via
    browser (Playwright); este erro só sobe se o bypass não estiver disponível.
    """


class SEIAcessoNegado(Exception):
    """401/403 vindo do SEI (autenticação/permissão), NÃO da borda.

    Distinto de SEICloudflareBlocked: aqui a requisição CHEGOU ao wssei e foi o
    SEI que recusou — credencial inválida, sessão sem permissão na unidade
    atual, ou acesso restrito ao protocolo. O tratamento é oposto ao do WAF:
    trocar de unidade / conferir credencial resolve; mexer em transporte, não.
    """

    def __init__(self, mensagem: str, status: int = 403, corpo: str = ""):
        super().__init__(mensagem)
        self.status = status
        self.corpo = corpo
        self.origem = "sei"


class SEICredencialRecusada(Exception):
    """O SEI recusou o login (POST /autenticar): `sucesso=false` ou 401/403 do wssei.

    O texto começa SEMPRE com "Falha na autenticação SEI: " — consumidores
    classificam o erro por esse prefixo. Subclasse de Exception, então quem já
    capturava `Exception` continua vendo a mesma mensagem.

    `repetida=True` é a recusa reapresentada sem tocar no SEI (ver
    SEIClient._credencial_recusada): repetir senha errada bloqueia a conta.
    """

    def __init__(self, mensagem_sei: Any, *, repetida: bool = False):
        self.mensagem_sei = str(mensagem_sei or "").strip() or "(sem mensagem)"
        texto = f"Falha na autenticação SEI: {self.mensagem_sei}"
        if repetida:
            texto += (
                " — o SEI já recusou o login desta sessão; para não somar "
                "tentativas que podem bloquear a conta, o MCP não tenta de novo. "
                "Reconecte o MCP para informar a senha outra vez."
            )
        super().__init__(texto)
        self.repetida = repetida


class SEILoginBarradoNoSip(Exception):
    """O SEI não abriu a sessão: o wssei respondeu com redirecionamento à tela de login do SIP.

    Caso medido (dez/2026, TJRR; também pengovbr/mod-wssei#89): com a 2FA
    obrigatória no SIP, o `/autenticar` passa por `SipWS::autenticarCompleto`
    (usuário e senha conferem) e, ao abrir a sessão, `LoginRN::loginInterno` →
    `validar2FatoresObrigatorio` recusa. A sessão vira um 302 para
    `/sip/login.php?...&msg=O sistema SEI requer o uso da autenticação em dois
    fatores.`. O SipWS não recebe código de 2FA e o token do wssei refaz o login
    a cada requisição: o MCP não tem como atender à exigência.

    Não é senha errada (por isso NÃO herda de SEICredencialRecusada e não conta
    no limite de recusas): a senha passou antes da recusa.
    """

    def __init__(self, mensagem_sip: str):
        self.mensagem_sip = (mensagem_sip or "").strip()
        self.exige_2fa = "dois fatores" in self.mensagem_sip.lower()
        citado = f" Mensagem do SIP: “{self.mensagem_sip}”." if self.mensagem_sip else ""
        if self.exige_2fa:
            texto = (
                "O SEI deste órgão exige autenticação em dois fatores (2FA) e não "
                "abriu a sessão pela API. A senha não foi recusada." + citado + " "
                "O módulo wssei, por onde o SEI Pro acessa o SEI, não tem como "
                "receber o código de 2FA (pengovbr/mod-wssei#89, em aberto); "
                "enquanto a exigência valer para este usuário, repetir o login não "
                "muda o resultado. No SIP, o administrador do órgão pode pausar a "
                "2FA de um usuário por prazo limitado."
            )
        else:
            texto = (
                "O SEI não abriu a sessão pela API: o wssei redirecionou para a "
                "tela de login do SIP." + citado
            )
        super().__init__(texto)


class SEIEnderecoRedirecionado(Exception):
    """O /autenticar respondeu com redirecionamento: o endereço do SEI informado não é o que atende.

    Caso medido (dez/2026, SEI-MG): `https://sei.mg.gov.br/...` responde 301 para
    `https://www.sei.mg.gov.br/...`. O cliente NÃO segue o redirecionamento: a
    senha iria a um host que não passou pela validação de URL (seguranca.py), e
    301/302 ainda transformariam o POST em GET. Quem adota o endereço novo é o
    usuário. Antes isto caía no genérico "HTTP 301 ... tente de novo em alguns
    minutos", que levava a repetir o login e parecia erro do servidor do MCP.

    `sugestao` é a URL base do wssei no destino, preenchida só quando o destino
    é o mesmo site (mesmo host ou subdomínio de um do outro), em https, e
    termina em /autenticar. Fora disso, None: o destino é mostrado, não proposto.
    """

    def __init__(self, status: int, destino: str, sugestao: Optional[str]):
        self.status = status
        self.destino = destino
        self.sugestao = sugestao
        if sugestao:
            texto = (
                f"O endereço do SEI informado redireciona (HTTP {status}) para outro "
                "endereço, e o SEI Pro não segue redirecionamento no login. Use o "
                f"endereço para onde o SEI aponta: {sugestao}"
            )
        else:
            para = f" para {destino}" if destino else ""
            texto = (
                f"O endereço do SEI informado redireciona (HTTP {status}){para}, e o "
                "SEI Pro não segue redirecionamento no login. Confira com a TI do "
                "órgão o endereço do módulo wssei"
            )
        super().__init__(texto + ". Repetir com o mesmo endereço não muda o resultado.")


class SEIRespostaNaoWssei(Exception):
    """O /autenticar respondeu, mas não com JSON do wssei: o endereço não é a API do módulo.

    Casos medidos (dez/2026): a URL da tela de login do SIP colada como URL do SEI
    (`https://sei.al.gov.br/sip/login.php` → 200 com a página "Sistema de
    Permissões" em ISO-8859-1, que fazia o `resp.json()` estourar com
    UnicodeDecodeError e o /login mostrar "erro inesperado... tente de novo"); e o
    caminho `/sei/modulos/wssei/` bloqueado no servidor do órgão (403 HTML de
    "administrative rules"), que caía em SEICredencialRecusada e contava como
    senha errada sem a senha ter sido conferida.

    Não herda de SEICredencialRecusada: não conta no limite de recusas.
    """

    def __init__(self, status: int, url: str, content_type: str, titulo: str):
        self.status = status
        self.titulo = titulo
        partes = urlsplit(url)
        caminho = partes.path.lower()
        tipo = (content_type.split(";")[0].strip() or "sem Content-Type")
        oque = f"a página “{titulo}”" if titulo else f"conteúdo {tipo}"
        texto = (
            "O endereço do SEI informado não respondeu como a API do módulo wssei: "
            f"devolveu {oque} (HTTP {status})."
        )
        if "login.php" in caminho:
            texto += " Esse é o endereço de uma tela de login, não o da API."
        elif status in (401, 403):
            texto += (
                " A senha não chegou a ser conferida pelo SEI. Se o endereço estiver "
                "certo, quem respondeu foi outro componente do servidor do órgão "
                "(por exemplo, uma regra que bloqueia o caminho do wssei): confira "
                "com a TI do órgão."
            )
        if partes.hostname:
            texto += (
                " O endereço da API costuma ser "
                f"https://{partes.hostname}/sei/modulos/wssei/controlador_ws.php/api/v2."
            )
        super().__init__(texto + " Repetir com o mesmo endereço não muda o resultado.")


def _json_do_wssei(resp: httpx.Response) -> Optional[dict]:
    """O corpo como dict JSON, ou None se não for JSON (HTML, texto, ISO-8859-1...)."""
    try:
        dados = json.loads(resp.content)
    except ValueError:  # inclui UnicodeDecodeError (subclasse de ValueError)
        return None
    return dados if isinstance(dados, dict) else None


def _titulo_html(resp: httpx.Response) -> str:
    try:
        texto = resp.text
    except Exception:  # noqa: BLE001
        texto = resp.content.decode("iso-8859-1", "replace")
    m = re.search(r"<title[^>]*>(.*?)</title>", texto, re.I | re.S)
    if not m:
        return ""
    titulo = " ".join(html_lib.unescape(m.group(1)).split())
    return titulo[:80] + ("…" if len(titulo) > 80 else "")


def _mesmo_site(a: str, b: str) -> bool:
    a, b = a.lower().rstrip("."), b.lower().rstrip(".")
    return bool(a and b) and (a == b or a.endswith("." + b) or b.endswith("." + a))


def _endereco_redirecionado(resp: httpx.Response) -> Optional[SEIEnderecoRedirecionado]:
    """Se o /autenticar respondeu 3xx, a exceção que descreve para onde. None = não é 3xx."""
    if not resp.is_redirect:
        return None
    location = resp.headers.get("location", "").strip()
    if not location:
        return SEIEnderecoRedirecionado(resp.status_code, "", None)
    try:
        destino = resp.request.url.join(location)
    except Exception:  # noqa: BLE001 — Location malformado: mostra como veio
        return SEIEnderecoRedirecionado(resp.status_code, location, None)
    sugestao = None
    caminho = destino.path.rstrip("/")
    if (
        destino.scheme == "https"
        and caminho.endswith("/autenticar")
        and _mesmo_site(destino.host, resp.request.url.host)
    ):
        sugestao = str(destino.copy_with(
            path=caminho[: -len("/autenticar")], query=None, fragment=None,
        ))
    return SEIEnderecoRedirecionado(resp.status_code, str(destino), sugestao)


def _redirecionamento_ao_sip(resp: httpx.Response) -> Optional[str]:
    """Se `resp` é um redirecionamento à tela de login do SIP, devolve o `msg` dele.

    None = não é esse caso. "" = é, mas sem mensagem. A API do wssei não
    redireciona em resposta normal; quem redireciona é a sessão do SEI ao ser
    recusada pelo SIP (ver SEILoginBarradoNoSip).
    """
    from urllib.parse import unquote_to_bytes, urlsplit

    if not resp.is_redirect:
        return None
    location = resp.headers.get("location", "")
    partes = urlsplit(location)
    if not partes.path.rstrip("/").endswith("login.php"):
        return None
    for par in partes.query.split("&"):
        chave, _, valor = par.partition("=")
        if chave != "msg":
            continue
        bruto = unquote_to_bytes(valor.replace("+", " "))
        try:
            return bruto.decode("utf-8")
        except UnicodeDecodeError:
            return bruto.decode("iso-8859-1")  # o SIP é ISO-8859-1
    return ""


class SEILoginSuspenso(SEICredencialRecusada):
    """Login NÃO tentado: o usuário atingiu o limite de recusas recentes.

    Levantado antes de qualquer requisição ao SEI (ver limite_login.py).
    """

    def __init__(self, segundos_restantes: float, max_falhas: int, janela_s: float):
        self.segundos_restantes = max(0.0, float(segundos_restantes))
        minutos = max(1, int(-(-self.segundos_restantes // 60)))
        Exception.__init__(
            self,
            "Falha na autenticação SEI: login suspenso pelo MCP — o SEI recusou "
            f"{max_falhas} logins deste usuário nos últimos {int(janela_s // 60)} "
            "min. Para não bloquear a conta, nenhuma tentativa será enviada ao "
            f"SEI pelos próximos ~{minutos} min.",
        )
        self.mensagem_sei = ""
        self.repetida = False


# Abaixo desta idade, um 401/403 com o token NÃO é tratado como expiração: o
# token acabou de ser emitido, re-logar seria um login a mais (e, se a senha
# mudou, uma falha de senha a mais) para chegar ao mesmo "acesso negado".
_RELOGIN_IDADE_MIN_S = float(os.environ.get("SEI_RELOGIN_IDADE_MIN_S", "60"))

# Chaves do cache de metadados que dependem da unidade atual.
_CACHE_POR_UNIDADE = ("marcadores:",)


def _sem_acentos(texto: str) -> str:
    """Para comparar nomes sem distinguir acento nem maiúsculas."""
    return "".join(
        c for c in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(c)
    ).casefold()


class SEIClient:
    """Cliente REST assíncrono para qualquer instância do SEI com mod-wssei v2."""

    def __init__(self, **kwargs):
        self.base_url = kwargs.get("sei_url", os.environ.get("SEI_URL", "")).rstrip("/")
        self._usuario = kwargs.get("sei_usuario", os.environ.get("SEI_USUARIO", ""))
        self._senha = kwargs.get("sei_senha", os.environ.get("SEI_SENHA", ""))
        self._orgao = kwargs.get("sei_orgao", os.environ.get("SEI_ORGAO", "0"))
        self._contexto = kwargs.get("sei_contexto", os.environ.get("SEI_CONTEXTO", ""))
        self._token: Optional[str] = None
        # Instante (monotonic) em que o token atual foi emitido — decide se um
        # 401/403 pode ser expiração (re-login) ou não (acesso negado direto).
        self._token_emitido_em: Optional[float] = None
        self._relogin_idade_min = float(
            kwargs.get("relogin_idade_min_s", _RELOGIN_IDADE_MIN_S)
        )
        # Um login por vez: chamadas concorrentes no mesmo cliente esperam o
        # login em andamento em vez de fazer o seu.
        self._auth_lock = asyncio.Lock()
        # Mensagem da recusa do SEI. Uma vez preenchida, autenticar() não toca
        # mais no SEI: as credenciais deste cliente não mudam, e cada nova
        # tentativa com senha errada conta para o bloqueio da conta.
        self._credencial_recusada: Optional[str] = None
        # Última falha de autenticar(): None | "credencial" | "suspenso" | "outra".
        # Lida pelo cache de sessões (sessao_cache.py) para invalidar a entrada.
        self.falha_autenticacao: Optional[str] = None
        # Limite de recusas por usuário (limite_login.GuardaLogin), opcional.
        self._guarda_login = kwargs.get("guarda_login")
        self._unidade_ativa: Optional[str] = None
        self._id_usuario: Optional[str] = None
        # Unidade atual informada pelo último login (ver unidade_atual).
        self._unidade_do_login: Optional[str] = None
        self._id_orgao_usuario: Optional[str] = None
        # Cache de metadados estáticos (TTL 1 hora). Evita chamadas REST
        # repetidas de ~3-5 s cada para dados que raramente mudam.
        self._cache: dict[str, tuple[float, Any]] = {}
        self._cache_ttl: float = 3600.0  # 1 hora

        # Leitura de arquivo do disco do servidor (arquivo_path). No modo HTTP
        # o servidor passa False: ali quem chama é remoto e arquivo_path seria
        # leitura arbitrária de arquivos do servidor (/proc/self/environ...).
        self._permitir_arquivo_local = bool(kwargs.get("permitir_arquivo_local", True))

        verify_ssl = kwargs.get("sei_verify_ssl", os.environ.get("SEI_VERIFY_SSL", "true"))
        if isinstance(verify_ssl, str):
            verify_ssl = verify_ssl.lower() != "false"

        # User-Agent de browser + headers extras. SEI_EXTRA_HEADERS permite
        # enviar um header secreto combinado numa regra de bypass do WAF
        # (Cloudflare) — solução correta quando o domínio está atrás de
        # Managed Challenge. Aceita JSON {"X-Chave":"..."} ou "K:V,K2:V2".
        default_headers = {
            "User-Agent": kwargs.get(
                "sei_user_agent",
                os.environ.get(
                    "SEI_USER_AGENT",
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                ),
            ),
        }
        # Os valores do AMBIENTE (header secreto, cf_clearance) são segredos do
        # operador, criados para um host específico. Só acompanham requisições a
        # esse host — no modo HTTP a URL vem do usuário e poderia apontar para
        # um servidor que os coletasse. Ver seguranca.host_recebe_segredos.
        from .seguranca import host_recebe_segredos
        segredos_env = host_recebe_segredos(self.base_url)
        extra_headers = self._parse_extra_headers(
            kwargs.get(
                "sei_extra_headers",
                os.environ.get("SEI_EXTRA_HEADERS", "") if segredos_env else "",
            )
        )
        default_headers.update(extra_headers)

        # Escape hatch temporário: cookie cf_clearance obtido manualmente num
        # browser para atravessar o desafio do Cloudflare. Frágil (expira e é
        # atrelado a IP+UA) — a solução correta é a regra de bypass no WAF.
        cookies = None
        cf_clearance = kwargs.get(
            "sei_cf_clearance",
            os.environ.get("SEI_CF_CLEARANCE", "") if segredos_env else "",
        )
        if cf_clearance:
            cookies = {"cf_clearance": cf_clearance}

        # Transporte (genérico / multi-órgão):
        #   auto (padrão) — começa em httpx; se detectar um desafio do Cloudflare
        #     na borda, escala AUTOMATICAMENTE para o browser (Playwright), se
        #     disponível. Órgãos sem WAF nunca escalam — funciona como sempre.
        #   httpx   — força httpx (nunca escala).
        #   browser — força o transporte via browser desde o início.
        self._verify_ssl = verify_ssl
        self._default_headers = default_headers
        self._extra_headers = extra_headers
        self._transport_mode = kwargs.get(
            "sei_transport", os.environ.get("SEI_TRANSPORT", "auto")
        ).lower()
        self._old_httpx = None  # httpx anterior, guardado p/ fechar após escalar

        if self._transport_mode == "browser":
            from .browser_transport import BrowserClient
            self._client = BrowserClient(
                self.base_url,
                user_agent=default_headers["User-Agent"],
                verify=verify_ssl,
                extra_headers=self._extra_headers,
            )
            logger.info("SEIClient: transporte via browser (forçado por SEI_TRANSPORT=browser)")
        else:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(120.0, connect=10.0, read=90.0),
                verify=verify_ssl,
                headers=default_headers,
                cookies=cookies,
            )

    @staticmethod
    def _parse_extra_headers(raw: str) -> dict:
        """Converte SEI_EXTRA_HEADERS (JSON ou 'K:V,K2:V2') em dict de headers."""
        if not raw:
            return {}
        raw = raw.strip()
        if raw.startswith("{"):
            try:
                obj = json.loads(raw)
                return {str(k): str(v) for k, v in obj.items()}
            except (ValueError, AttributeError):
                logger.warning("SEI_EXTRA_HEADERS não é JSON válido — ignorado")
                return {}
        headers = {}
        for pair in raw.split(","):
            if ":" in pair:
                k, v = pair.split(":", 1)
                headers[k.strip()] = v.strip()
        return headers

    @staticmethod
    def _is_cloudflare_challenge(resp: httpx.Response) -> bool:
        """Detecta o desafio (Managed Challenge / JS) do Cloudflare."""
        if resp.headers.get("cf-mitigated", "").lower() == "challenge":
            return True
        if (
            "cloudflare" in resp.headers.get("server", "").lower()
            and resp.status_code in (403, 429, 503)
        ):
            snippet = (resp.text or "")[:2000].lower()
            return (
                "just a moment" in snippet
                or "challenges.cloudflare.com" in snippet
                or "cf-chl" in snippet
            )
        return False

    def _is_browser_client(self) -> bool:
        return type(self._client).__name__ == "BrowserClient"

    def _escalate_to_browser(self) -> bool:
        """Troca o transporte httpx pelo browser (Playwright) em runtime.

        Retorna False se o Playwright não estiver instalado (não há como escalar).
        """
        try:
            import playwright  # noqa: F401
            from .browser_transport import BrowserClient
        except ImportError:
            return False
        self._old_httpx = self._client  # fechado em close()
        self._client = BrowserClient(
            self.base_url,
            user_agent=self._default_headers.get("User-Agent", ""),
            verify=self._verify_ssl,
            extra_headers=self._extra_headers,
        )
        self._token = None  # sessão nova → re-autentica pelo browser
        logger.warning(
            "Cloudflare detectado — escalando automaticamente para transporte "
            "via browser (Playwright)."
        )
        return True

    async def _handle_cloudflare(self, resp: httpx.Response) -> bool:
        """Trata uma resposta que pode ser um desafio do Cloudflare.

        - Não é desafio → retorna False.
        - É desafio e conseguiu escalar p/ browser (modo auto/browser) → retorna
          True (o chamador deve refazer a requisição).
        - É desafio e não há como escalar → levanta SEICloudflareBlocked.
        """
        if not self._is_cloudflare_challenge(resp):
            return False
        if (
            self._transport_mode != "httpx"
            and not self._is_browser_client()
            and self._escalate_to_browser()
        ):
            return True
        self._raise_cloudflare(resp)
        return False  # inalcançável (acima levanta)

    def _raise_cloudflare(self, resp: httpx.Response) -> None:
        """Levanta um erro claro de bloqueio pelo Cloudflare (genérico)."""
        ray = resp.headers.get("cf-ray", "?")
        if self._is_browser_client():
            raise SEICloudflareBlocked(
                "O desafio do Cloudflare barrou até o transporte via browser "
                "(Playwright). O desafio pode ter endurecido — tente "
                "SEI_BROWSER_HEADLESS=false, ou peça ao órgão uma regra de bypass "
                f"no WAF para /sei/modulos/wssei/. (cf-ray={ray})"
            )
        raise SEICloudflareBlocked(
            "Requisição barrada por um desafio do Cloudflare (Managed Challenge) "
            "na borda, antes de chegar ao wssei — ocorre com qualquer credencial "
            "e não é erro de login nem do MCP.\n"
            "O bypass automático via browser não está disponível: instale o extra "
            "'playwright' (pip install '.[browser]' && playwright install "
            "chromium) e o MCP contorna o desafio sozinho (modo auto). "
            "Alternativas: regra de bypass no WAF do órgão para /sei/modulos/wssei/ "
            "(+ header em SEI_EXTRA_HEADERS), ou cookie em SEI_CF_CLEARANCE. "
            f"(cf-ray={ray})"
        )

    @staticmethod
    def _is_cloudflare_waf_block(resp: httpx.Response) -> bool:
        """Detecta um BLOQUEIO de regra de WAF (managed rule) do Cloudflare.

        Diferente do desafio JS: é um bloqueio DURO ("Attention Required" /
        "you have been blocked") que inspeciona o corpo e NÃO é contornável por
        browser. Tipicamente disparado pelo conteúdo de um POST (ex.: HTML de
        seções de documento que casa o ruleset de segurança).
        """
        if "cloudflare" not in resp.headers.get("server", "").lower():
            return False
        if resp.status_code != 403:
            return False
        if resp.headers.get("cf-mitigated", "").lower() == "challenge":
            return False  # isso é desafio, tratado por _handle_cloudflare
        snippet = (resp.text or "")[:2000].lower()
        return (
            "attention required" in snippet
            or "you have been blocked" in snippet
            or "/cdn-cgi/styles/cf" in snippet
        )

    def _raise_if_waf_block(self, resp: httpx.Response) -> None:
        """Se for bloqueio de WAF do Cloudflare, levanta erro claro e específico."""
        if not self._is_cloudflare_waf_block(resp):
            return
        raise SEICloudflareBlocked(
            "O Cloudflare bloqueou a requisição por uma REGRA DE WAF (managed "
            "rule) que inspeciona o CORPO do POST — NÃO é o desafio JS, então o "
            "transporte via browser não contorna. Ocorre quando o conteúdo HTML "
            "enviado (ex.: seções de documento) casa um padrão do ruleset de "
            "segurança do Cloudflare; por isso alguns documentos editam e outros "
            "dão 403. Correção (lado do órgão/infra): exceção de WAF para o path "
            "/sei/modulos/wssei/ (ou desabilitar as managed rules nesse path). "
            f"(cf-ray={resp.headers.get('cf-ray', '?')})"
        )

    @staticmethod
    def _veio_da_borda(resp: httpx.Response) -> bool:
        """`server: cloudflare` e corpo que não é JSON do wssei → fabricado na borda."""
        corpo = (resp.text or "").strip()
        return (
            "cloudflare" in resp.headers.get("server", "").lower()
            and not corpo.startswith("{")
        )

    @staticmethod
    def _raise_acesso_negado(resp: httpx.Response) -> None:
        """401/403 que sobreviveu à re-autenticação: separa borda de SEI.

        O 403 chega igual nos dois casos, mas pedem tratamento oposto — por isso
        a mensagem diz de onde veio e o que fazer. Desafio e managed-rule já
        foram descartados antes (_handle_cloudflare / _raise_if_waf_block).
        """
        corpo = (resp.text or "").strip()
        corpo_curto = corpo[:600] + ("…" if len(corpo) > 600 else "")
        ray = resp.headers.get("cf-ray", "")

        if SEIClient._veio_da_borda(resp):
            # Sem JSON do wssei no corpo → a resposta foi fabricada na borda.
            raise SEICloudflareBlocked(
                f"{resp.status_code} devolvido pela BORDA (Cloudflare) — a "
                "requisição não chegou ao wssei, e o corpo não é JSON do SEI. "
                "Não é erro de credencial: repetir com outro login dá o mesmo "
                "resultado. Caminhos: regra de bypass no WAF do órgão para "
                "/sei/modulos/wssei/, SEI_TRANSPORT=browser, ou SEI_CF_CLEARANCE."
                + (f" (cf-ray={ray})" if ray else "")
            )

        raise SEIAcessoNegado(
            f"{resp.status_code} do SEI (autenticação/permissão), não do WAF: a "
            "requisição chegou ao wssei e foi recusada lá. Confira se a "
            "credencial é válida e se a UNIDADE ATUAL tem acesso ao protocolo "
            "(sei_trocar_unidade). Resposta do SEI: " + (corpo_curto or "(vazia)"),
            status=resp.status_code,
            corpo=corpo,
        )

    @staticmethod
    def _raise_http_with_body(resp: httpx.Response) -> None:
        """Como raise_for_status, mas inclui o CORPO da resposta na mensagem.

        O wssei devolve JSON com `mensagem`/`exception` no corpo de erros HTTP;
        o raise_for_status padrão os descarta e mostra só o status.
        """
        if resp.status_code < 400:
            return
        body = (resp.text or "").strip()
        if len(body) > 900:
            body = body[:900] + "…"
        raise httpx.HTTPStatusError(
            f"{resp.status_code} {resp.reason_phrase} em {resp.request.url} :: {body}",
            request=resp.request,
            response=resp,
        )

    def _cache_get(self, key: str) -> Any:
        """Retorna valor cacheado se TTL não expirou, senão None."""
        entry = self._cache.get(key)
        if entry is None:
            return None
        ts, val = entry
        if time.monotonic() - ts > self._cache_ttl:
            del self._cache[key]
            return None
        return val

    def _cache_set(self, key: str, val: Any) -> None:
        self._cache[key] = (time.monotonic(), val)

    async def _get_headers(self) -> dict:
        if not self._token:
            async with self._auth_lock:
                if not self._token:  # outra chamada pode ter logado enquanto esta esperava
                    await self._autenticar_sem_trava()
        return {"token": self._token}

    def _idade_token(self) -> Optional[float]:
        if self._token_emitido_em is None:
            return None
        return time.monotonic() - self._token_emitido_em

    async def _renovar_token_ou_negar(self, resp: httpx.Response, token_usado: Optional[str]) -> None:
        """401/403 com token: decide entre re-login (uma vez) e acesso negado direto.

        - Outra chamada já trocou o token enquanto esta voava → só refazer, sem login.
        - Token emitido há menos de `_relogin_idade_min` s → não pode ser
          expiração: levanta o acesso negado sem re-logar.
        - Token mais velho → pode ter expirado (o wssei troca a chave do token a
          cada dia) → re-login, uma vez.
        Retornando sem exceção, o chamador refaz a requisição com self._token.
        """
        async with self._auth_lock:
            if self._token and self._token != token_usado:
                return
            idade = self._idade_token()
            if idade is not None and idade < self._relogin_idade_min:
                logger.info(
                    "%s com token emitido há %.0fs: acesso negado, sem re-login.",
                    resp.status_code, idade,
                )
                self._raise_acesso_negado(resp)
            logger.info("Token recusado (%s), re-autenticando uma vez...", resp.status_code)
            await self._autenticar_sem_trava()

    async def _conversoes_do_servidor(self) -> Optional[int]:
        """Quantas vezes o middleware do wssei converte o texto de UTF-8 para ISO.

        0, 1 ou 2, conforme o PHP e a versão do wssei (ver charset_sei); None se
        a sonda não determinar. Sonda só
        de leitura: procura "ação" nos tipos de documento externo com 0, 1 e 2
        codificações UTF-8; a que acha algo é a que chega certa ao banco. Vale
        1 h por cliente e só roda quando há acento a enviar.
        """
        cached = self._cache_get("conversoes_do_servidor")
        if cached is not None:
            return cached
        for n in range(3):
            termo = quote(charset_sei.codificar("ação", n))
            try:
                resp = await self._request(
                    "GET", f"/serie/externo/pesquisar?limit=1&start=0&filter={termo}"
                )
                achou = bool(resp.json().get("data"))
            except (httpx.HTTPStatusError, ValueError, AttributeError) as e:
                logger.warning("Sonda de charset do SEI falhou: %s", e)
                break
            if achou:
                self._cache_set("conversoes_do_servidor", n)
                return n
        logger.warning("Charset do SEI não determinado.")
        return None

    async def _codificar_campos(self, path: str, data: dict) -> dict:
        """Deixa os textos acentuados de `data` na codificação que a rota espera."""
        major = None
        if charset_sei.depende_da_versao(path) and not str(data.get("cargo", "")).isascii():
            try:
                major = int(str((await self.versao()).get("wssei")).split(".")[0])
            except ValueError:
                logger.warning("Versão do wssei não identificada; supondo 3.x.")
        conversoes = await self._conversoes_do_servidor()
        if conversoes is None:
            conversoes = 0  # ISO-8859-1, o padrão do manual do SEI
        return charset_sei.codificar_campos(path, data, conversoes, major)

    async def _codificar_consulta(self, path: str, params: dict) -> tuple[str, Optional[dict]]:
        """(path, params) de um GET com acento, na codificação que o wssei espera.

        O middleware converte a query string como converte o corpo. Sem saber o
        charset, a busca segue em UTF-8, como o httpx a manda.
        """
        conversoes = await self._conversoes_do_servidor()
        if conversoes is None:
            return path, params
        return f"{path}?{charset_sei.consulta(params, conversoes)}", None

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        """Faz request com re-autenticação automática em caso de 401/403."""
        if charset_sei.precisa_codificar(kwargs.get("data")):
            campos = await self._codificar_campos(path, kwargs.pop("data"))
            kwargs["content"] = charset_sei.formulario(campos)
            kwargs.setdefault("headers", {})["Content-Type"] = "application/x-www-form-urlencoded"
        if method == "GET" and charset_sei.precisa_codificar(kwargs.get("params")):
            path, kwargs["params"] = await self._codificar_consulta(path, kwargs["params"])
        headers = await self._get_headers()
        kwargs.setdefault("headers", {}).update(headers)
        resp = await self._client.request(method, f"{self.base_url}{path}", **kwargs)
        if await self._handle_cloudflare(resp):
            # escalou p/ browser: re-autentica e refaz a requisição
            kwargs["headers"].update(await self._get_headers())
            resp = await self._client.request(method, f"{self.base_url}{path}", **kwargs)
            await self._handle_cloudflare(resp)
        # Bloqueio de WAF (managed rule) NÃO é expiração de token — erro claro,
        # sem re-autenticar à toa (o retry daria 403 de novo).
        self._raise_if_waf_block(resp)
        if resp.status_code in (401, 403):
            await self._renovar_token_ou_negar(resp, kwargs["headers"].get("token"))
            kwargs["headers"].update({"token": self._token})
            resp = await self._client.request(method, f"{self.base_url}{path}", **kwargs)
            await self._handle_cloudflare(resp)
            self._raise_if_waf_block(resp)
            if resp.status_code in (401, 403):
                # Sobreviveu à re-autenticação e não é desafio nem managed rule:
                # é recusa de acesso do próprio SEI (ou 403 cru da borda).
                self._raise_acesso_negado(resp)
        # O wssei refaz o login a cada requisição: uma 2FA ligada depois da
        # emissão do token aparece aqui, não no /autenticar.
        self._raise_if_sessao_barrada(resp)
        self._raise_http_with_body(resp)  # inclui o corpo do wssei no erro
        return resp

    @staticmethod
    def _raise_if_sessao_barrada(resp: httpx.Response) -> None:
        msg = _redirecionamento_ao_sip(resp)
        if msg is not None:
            raise SEILoginBarradoNoSip(msg)

    async def autenticar(self) -> str:
        """Autentica no SEI e obtém token. UMA requisição ao /autenticar, sem retry.

        Levanta SEICredencialRecusada se o SEI recusar; daí em diante este
        cliente não envia mais a senha (ver _credencial_recusada).
        """
        async with self._auth_lock:
            return await self._autenticar_sem_trava()

    async def _autenticar_sem_trava(self) -> str:
        """Corpo de autenticar(); o chamador segura self._auth_lock."""
        if self._credencial_recusada is not None:
            self.falha_autenticacao = "credencial"
            raise SEICredencialRecusada(self._credencial_recusada, repetida=True)
        guarda = self._guarda_login
        if guarda is not None:
            try:
                guarda.reservar()  # SEILoginSuspenso → nada vai ao SEI
            except SEILoginSuspenso:
                self.falha_autenticacao = "suspenso"
                raise
        recusada = False
        try:
            token = await self._login_wssei()
        except SEICredencialRecusada as e:
            recusada = True
            self._credencial_recusada = e.mensagem_sei
            self.falha_autenticacao = "credencial"
            raise
        except BaseException:
            self.falha_autenticacao = "outra"
            raise
        finally:
            if guarda is not None:
                guarda.liberar(recusada=recusada)
        self.falha_autenticacao = None
        return token

    async def _login_wssei(self) -> str:
        data_login = {
            "usuario": self._usuario,
            "senha": self._senha,
            "orgao": self._orgao,
            "contexto": self._contexto,
        }
        resp = await self._client.post(f"{self.base_url}/autenticar", data=data_login)
        if await self._handle_cloudflare(resp):
            # escalou p/ browser: refaz o login pelo novo transporte (o 1º POST
            # parou no desafio da borda, não chegou ao SEI)
            resp = await self._client.post(f"{self.base_url}/autenticar", data=data_login)
            await self._handle_cloudflare(resp)
        self._raise_if_sessao_barrada(resp)  # 302 ao SIP (2FA): antes do genérico abaixo
        redirecionado = _endereco_redirecionado(resp)
        if redirecionado is not None:
            raise redirecionado
        if resp.status_code in (401, 403):
            self._raise_if_waf_block(resp)
            if self._veio_da_borda(resp):
                self._raise_acesso_negado(resp)  # → SEICloudflareBlocked
        data = _json_do_wssei(resp)
        if data is None and resp.status_code < 500:
            # Página HTML (tela de login colada como URL, caminho bloqueado no
            # servidor do órgão...): não foi o wssei que respondeu. 5xx sem JSON
            # segue como indisponibilidade (raise_for_status abaixo).
            raise SEIRespostaNaoWssei(
                resp.status_code, str(resp.request.url),
                resp.headers.get("content-type", ""), _titulo_html(resp),
            )
        if resp.status_code in (401, 403):
            raise SEICredencialRecusada(
                data.get("mensagem") or f"HTTP {resp.status_code} em /autenticar"
            )
        resp.raise_for_status()
        if not data.get("sucesso"):
            raise SEICredencialRecusada(data.get("mensagem"))
        payload = data["data"]
        self._token = payload["token"]
        self._token_emitido_em = time.monotonic()
        login_data = payload.get("loginData") or {}
        id_usuario = login_data.get("IdUsuario") or login_data.get("idUsuario")
        if id_usuario is not None:
            self._id_usuario = str(id_usuario)
        id_orgao_usuario = login_data.get("IdOrgao") or login_data.get("idOrgao")
        if id_orgao_usuario is not None:
            self._id_orgao_usuario = str(id_orgao_usuario)
        unidade = login_data.get("IdUnidadeAtual") or login_data.get("idUnidadeAtual")
        self._unidade_do_login = str(unidade) if unidade else None
        logger.info("Autenticação SEI bem-sucedida")
        return self._token

    # ------------------------------------------------------------------
    # Sistema — versão, órgãos, contextos
    # Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
    # Podem não existir em instalações mais antigas.
    # ------------------------------------------------------------------

    async def versao(self) -> dict:
        """Retorna versão do SEI e do módulo wssei."""
        resp = await self._request("GET", "/versao")
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao obter versão: {data.get('mensagem')}")
        return data.get("data", {})

    async def listar_orgaos(self) -> list[dict]:
        """Lista órgãos da instalação do SEI."""
        resp = await self._request("GET", "/orgao/listar")
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar órgãos: {data.get('mensagem')}")
        return data.get("data", [])

    async def listar_contextos(self, id_orgao: str) -> list[dict]:
        """Lista contextos disponíveis para um órgão."""
        resp = await self._request("GET", f"/contexto/listar/{id_orgao}")
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar contextos: {data.get('mensagem')}")
        return data.get("data", [])

    async def consultar_processo(self, protocolo_formatado: str) -> dict:
        """Consulta processo pelo número formatado (versão minimalista).

        Endpoint mod-wssei: GET /processo/consultar?protocoloFormatado=
        Backend: ProcedimentoINT::pesquisarDigitadoRI1023()

        Retorna apenas: {IdProcedimento, ProtocoloProcedimentoFormatado, NomeTipoProcedimento}.
        Para dados completos (especificacao, assuntos, interessados, etc.) use
        `consultar_processo_completo()`.
        """
        resp = await self._request(
            "GET",
            "/processo/consultar",
            params={"protocoloFormatado": protocolo_formatado},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao consultar processo: {data.get('mensagem')}")
        return data["data"]

    async def consultar_processo_completo(self, protocolo_formatado: str) -> dict:
        """Consulta processo com TODOS os campos disponíveis na REST.

        Faz a sequência de 2 chamadas que o mod-wssei expõe:

        1. GET /processo/consultar?protocoloFormatado=  → id + nome do tipo
           (apiConsultarProcessoDigitado, ~3 campos)
        2. GET /processo/consultar/{id}                  → especificacao,
           assuntos, interessados, observacoes, nivelAcesso, hipoteseLegal,
           grauSigilo (consultarProcessoConectado, ~8 campos)

        Combina ambos em um único dict. Use quando precisar de dados ricos
        do processo (a chamada minimalista `consultar_processo` retorna
        apenas 3 campos).
        """
        # call 1
        resp1 = await self._request(
            "GET",
            "/processo/consultar",
            params={"protocoloFormatado": protocolo_formatado},
        )
        j1 = resp1.json()
        if not j1.get("sucesso"):
            raise Exception(f"Erro ao consultar processo: {j1.get('mensagem')}")
        d1 = j1["data"]

        id_proc = d1.get("IdProcedimento")
        if not id_proc:
            return d1

        # call 2 — endpoint /consultar/{id} retorna o conjunto rico
        resp2 = await self._request("GET", f"/processo/consultar/{id_proc}")
        j2 = resp2.json()
        if not j2.get("sucesso"):
            # se a segunda call falhar, retorna pelo menos a primeira
            return d1
        rich = j2.get("data", {}) or {}

        # merge: rich tem campos como especificacao, assuntos, interessados, ...
        # d1 tem IdProcedimento, ProtocoloProcedimentoFormatado, NomeTipoProcedimento
        return {**d1, **rich}

    async def listar_documentos_pagina(
        self, id_procedimento: str, limit: int = 200, start: int = 0
    ) -> dict:
        """Uma página de documentos do processo, com o total do servidor.

        `start` é o número da PÁGINA (0-indexed), não offset — é assim que o
        wssei repassa para `setNumPaginaAtual`.
        Retorna {documentos: [...], total: N} — `total` é `getNumTotalRegistros`
        do wssei, ou seja, quantos documentos o processo tem ao todo.
        """
        resp = await self._request(
            "GET",
            f"/documento/listar/{id_procedimento}",
            params={"limit": limit, "start": start},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar documentos: {data.get('mensagem')}")
        itens = data.get("data", []) or []
        total = data.get("total")
        return {
            "documentos": itens,
            "total": int(total) if str(total).isdigit() else len(itens),
        }

    async def listar_documentos(
        self, id_procedimento: str, limit: int = 200, start: int = 0
    ) -> list[dict]:
        """Lista documentos de um processo.
        Retorna array de: {id, atributos: {tipoDocumento, tipo, protocoloFormatado, ...}}
        """
        return (await self.listar_documentos_pagina(id_procedimento, limit, start))["documentos"]

    async def listar_documentos_todos(
        self, id_procedimento: str, max_paginas: int = 25, tam_pagina: int = 200
    ) -> dict:
        """Lista TODOS os documentos do processo, paginando até esgotar.

        Necessário porque a listagem do wssei é ordenada por sequência crescente
        e sem parâmetro de ordem: para ver os documentos MAIS RECENTES de um
        processo antigo é preciso ter a coleção inteira.
        Retorna {documentos, total, truncado, paginas_lidas}.
        """
        pagina = await self.listar_documentos_pagina(id_procedimento, tam_pagina, 0)
        docs = list(pagina["documentos"])
        total = pagina["total"]
        lidas = 1
        while len(docs) < total and lidas < max_paginas:
            proxima = await self.listar_documentos_pagina(id_procedimento, tam_pagina, lidas)
            novos = proxima["documentos"]
            if not novos:
                break
            docs.extend(novos)
            total = proxima["total"] or total
            lidas += 1
        return {
            "documentos": docs,
            "total": total,
            "truncado": len(docs) < total,
            "paginas_lidas": lidas,
        }

    async def consultar_documento_interno_formatado(self, protocolo_formatado: str) -> dict:
        """Consulta um documento pelo protocoloFormatado (o número SEI visível).

        Resolve nº SEI → id interno direto no banco (ProtocoloRN::consultarRN0186),
        sem depender da indexação do Solr — por isso funciona para documentos
        recém-criados. Retorna o mesmo payload de consultar_documento_interno
        (idDocumento, nomeDocumento, protocolo=idProcedimento, …).
        """
        resp = await self._request(
            "GET", f"/documento/interno/formatado/consultar/{protocolo_formatado}"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(
                f"Documento {protocolo_formatado} não encontrado: {data.get('mensagem')}"
            )
        return data["data"]

    async def consultar_documento_interno(self, id_documento: str) -> dict:
        """Consulta metadados de um documento interno pelo id.
        Retorna: id, tipo, unidade geradora, assinaturas, etc.
        """
        resp = await self._request(
            "GET", f"/documento/interno/consultar/{id_documento}"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao consultar documento {id_documento}: {data.get('mensagem')}")
        return data["data"]

    async def consultar_documento_externo(self, id_documento: str) -> dict:
        """Consulta metadados de um documento externo pelo id.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "GET", f"/documento/externo/consultar/{id_documento}"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao consultar documento externo {id_documento}: {data.get('mensagem')}")
        return data["data"]

    async def _campos_para_alterar_documento(
        self, tipo: str, id_documento: str,
        descricao: str, nivel_acesso: str, id_hipotese_legal: str,
    ) -> dict:
        """Corpo completo do /documento/{tipo}/{id}/alterar.

        O wssei remonta o documento a partir do POST: o que não vai é apagado, e
        o externo sem tipo, número e data é recusado. Parte-se do que o SEI tem
        hoje (textos vêm com escape de HTML) e troca-se só o que foi informado.
        """
        consultar = (
            self.consultar_documento_externo if tipo == "externo"
            else self.consultar_documento_interno
        )
        atual = await consultar(id_documento)

        def texto(chave: str) -> str:
            return html_lib.unescape(str(atual.get(chave) or ""))

        def ids(chave: str) -> str:
            return ",".join(str(item["id"]) for item in atual.get(chave) or [])

        campos = {
            chave: texto(chave)
            for chave in ("descricao", "observacao", "nivelAcesso", "idHipoteseLegal", "grauSigilo")
        }
        campos.update({chave: ids(chave) for chave in ("assuntos", "interessados", "destinatarios")})
        if tipo == "externo":
            campos.update(
                {c: texto(c) for c in ("idSerie", "numero", "dataElaboracao", "idTipoConferencia")}
            )
            campos["remetente"] = str((atual.get("remetente") or {}).get("id") or "")

        if descricao:
            campos["descricao"] = descricao
        if nivel_acesso:
            campos["nivelAcesso"] = nivel_acesso
            # O que só vale para o nível anterior não acompanha a mudança.
            if nivel_acesso == "0":
                campos["idHipoteseLegal"] = ""
            if nivel_acesso != "2":
                campos["grauSigilo"] = ""
        if id_hipotese_legal:
            campos["idHipoteseLegal"] = id_hipotese_legal
        return campos

    async def alterar_documento_interno(
        self,
        id_documento: str,
        descricao: str = "",
        nivel_acesso: str = "",
        id_hipotese_legal: str = "",
    ) -> dict:
        """Altera metadados de um documento interno (não o conteúdo).

        O que não for informado é mantido.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        payload = await self._campos_para_alterar_documento(
            "interno", id_documento, descricao, nivel_acesso, id_hipotese_legal,
        )
        resp = await self._request(
            "POST", f"/documento/interno/{id_documento}/alterar", data=payload
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao alterar documento interno: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def alterar_documento_externo(
        self,
        id_documento: str,
        descricao: str = "",
        nivel_acesso: str = "",
        id_hipotese_legal: str = "",
        arquivo_path: str = "",
        arquivo_bytes: bytes = b"",
        nome_arquivo: str = "",
    ) -> dict:
        """Altera metadados de um documento externo (e opcionalmente substitui o arquivo).

        O que não for informado é mantido. O arquivo de substituição aceita
        caminho local (`arquivo_path`) ou conteúdo em memória (`arquivo_bytes` +
        `nome_arquivo`).
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        payload = await self._campos_para_alterar_documento(
            "externo", id_documento, descricao, nivel_acesso, id_hipotese_legal,
        )

        if arquivo_path or arquivo_bytes:
            nome, conteudo = self._ler_arquivo(
                arquivo_path, arquivo_bytes, nome_arquivo, self._permitir_arquivo_local
            )
            resp = await self._post_multipart(
                f"/documento/externo/{id_documento}/alterar", payload, (nome, conteudo)
            )
        else:
            resp = await self._request(
                "POST", f"/documento/externo/{id_documento}/alterar", data=payload
            )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao alterar documento externo: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def pesquisar_tipos_conferencia(
        self, filtro: str = "", limit: int = 50, start: int = 0
    ) -> dict:
        """Pesquisa tipos de conferência para documentos externos.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        params: dict = {"limit": limit, "start": start}
        if filtro:
            params["filter"] = filtro
        resp = await self._request("GET", "/documento/tipoconferencia/pesquisar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao pesquisar tipos de conferência: {data.get('mensagem')}")
        return self._paginated(data, "tipos", data.get("data", []), start, limit)

    async def sugestao_assuntos_documento(self, id_serie: str) -> list[dict]:
        """Lista sugestões de assuntos para um tipo de documento (série).
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request("GET", f"/documento/assunto/sugestao/{id_serie}/listar")
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar sugestões de assunto: {data.get('mensagem')}")
        return data.get("data", [])

    async def listar_blocos_documento(self, id_documento: str) -> list[dict]:
        """Lista blocos de assinatura em que um documento está incluído.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "GET", f"/documento/{id_documento}/bloco/assinatura/listar"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar blocos do documento: {data.get('mensagem')}")
        return data.get("data", [])

    async def pesquisar_tipos_documento_externo(
        self, filtro: str = "", limit: int = 50, start: int = 0
    ) -> dict:
        """Pesquisa tipos de documento para documentos externos (séries externas).
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        params: dict = {"limit": limit, "start": start}
        if filtro:
            params["filter"] = filtro
        resp = await self._request("GET", "/serie/externo/pesquisar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao pesquisar tipos de doc externo: {data.get('mensagem')}")
        return self._paginated(data, "tipos", data.get("data", []), start, limit)

    async def parametros_upload(self) -> dict:
        """Retorna parâmetros de upload (extensões permitidas, tamanhos máximos).
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request("GET", "/upload/parametros")
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao obter parâmetros de upload: {data.get('mensagem')}")
        return data.get("data", {})

    async def listar_assinaturas(self, id_documento: str) -> list[dict]:
        """Lista assinaturas de um documento."""
        resp = await self._request(
            "GET", f"/documento/listar/assinaturas/{id_documento}"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar assinaturas: {data.get('mensagem')}")
        return data.get("data", [])

    async def visualizar_documento_interno(self, id_documento: str) -> str:
        """Visualiza conteúdo HTML de documento interno (tipoDocumento=I)."""
        resp = await self._request("GET", f"/documento/{id_documento}/interno/visualizar")
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao visualizar documento {id_documento}: {data.get('mensagem')}")
        return data["data"]

    async def baixar_anexo(self, id_documento: str) -> bytes:
        """Baixa anexo de documento externo (tipoDocumento=X). Retorna bytes."""
        resp = await self._request("GET", f"/documento/baixar/anexo/{id_documento}")
        content_type = resp.headers.get("content-type", "")
        if "json" in content_type:
            data = resp.json()
            if not data.get("sucesso"):
                raise Exception(f"Erro ao baixar anexo {id_documento}: {data.get('mensagem')}")
            return base64.b64decode(data["data"])
        return resp.content

    async def criar_documento_interno(
        self,
        id_procedimento: str,
        id_serie: str,
        descricao: str = "",
        nivel_acesso: str = "0",
        id_unidade: str = "",
    ) -> dict:
        """Cria documento interno (nativo) em um processo SEI.
        Retorna: {idDocumento, protocoloDocumentoFormatado}
        """
        resp = await self._request(
            "POST",
            f"/documento/{id_procedimento}/interno/criar",
            data={
                "idSerie": id_serie,
                "numero": "",
                "descricao": descricao,
                "dataElaboracao": "",
                "nivelAcesso": nivel_acesso,
                "idHipoteseLegal": "",
                "grauSigilo": "",
                "idUnidadeGeradoraProtocolo": id_unidade,
                "assuntos": "",
                "interessados": "",
                "remetente": "",
                "destinatarios": "",
                "observacao": "",
                "idTextoPadraoInterno": "",
                "idTipoConferencia": "",
                "protocoloDocumentoModelo": "",
            },
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao criar documento interno: {data.get('mensagem')}")
        return data["data"]

    async def listar_secao_documento(self, id_documento: str) -> dict:
        """Lista seções de um documento interno.
        Retorna: {secoes: [{id, idSecaoModelo, conteudo, ...}], ultimaVersaoDocumento: N}
        """
        resp = await self._request(
            "GET",
            "/documento/secao/listar",
            params={"id": id_documento},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar seções do documento {id_documento}: {data.get('mensagem')}")
        return data.get("data", {})

    async def alterar_secao_documento(
        self,
        id_documento: str,
        secoes: list[dict],
        versao: str = "1",
    ) -> dict:
        """Altera conteúdo HTML das seções de um documento interno.
        secoes: [{id, idSecaoModelo, conteudo}, ...]
        """
        secoes_json = json.dumps(secoes)
        resp = await self._request(
            "POST",
            "/documento/secao/alterar",
            data={
                "documento": id_documento,
                "secoes": secoes_json,
                "versao": versao,
            },
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao alterar seção do documento {id_documento}: {data.get('mensagem')}")
        return data.get("data", {})

    # ------------------------------------------------------------------
    # Usuário e unidades
    # ------------------------------------------------------------------

    async def listar_unidades_usuario(self) -> list[dict]:
        """Lista unidades às quais o usuário autenticado tem acesso.
        Resultado cacheado por 1 hora (raramente muda)."""
        cached = self._cache_get("unidades_usuario")
        if cached is not None:
            return cached
        resp = await self._request("GET", "/usuario/unidades")
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar unidades: {data.get('mensagem')}")
        result = data.get("data", [])
        self._cache_set("unidades_usuario", result)
        return result

    async def pesquisar_usuarios(
        self, filtro: str = "", id_orgao: str = "", limit: int = 50, start: int = 0
    ) -> dict:
        """Pesquisa usuários por palavra-chave no órgão.
        Diferente de listar_usuarios que filtra client-side — este usa
        o endpoint /usuario/pesquisar que busca no servidor.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        params: dict = {"limit": limit, "start": start}
        if filtro:
            # A rota do wssei lê `palavrachave`; `filter` era ignorado (o
            # endpoint devolvia os primeiros 50 usuários do órgão).
            params["palavrachave"] = filtro
        if id_orgao:
            params["orgao"] = id_orgao
        resp = await self._request("GET", "/usuario/pesquisar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao pesquisar usuários: {data.get('mensagem')}")
        return self._paginated(data, "usuarios", data.get("data", []), start, limit)

    async def trocar_unidade(self, id_unidade: str) -> dict:
        """Troca a unidade ativa do usuário."""
        resp = await self._request(
            "POST", "/usuario/alterar/unidade", data={"unidade": id_unidade}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao trocar unidade: {data.get('mensagem')}")
        self._unidade_ativa = id_unidade
        self._limpar_cache_da_unidade()
        return {"mensagem": data.get("mensagem")}

    async def unidade_atual(self) -> str:
        """Id da unidade em que o SEI vai executar a próxima chamada.

        O SEI a guarda por usuário e ela muda em outra sessão ou no navegador;
        o wssei só a informa no /autenticar. Por isso faz um login novo: gravar
        na unidade errada é pior que o custo da requisição.
        """
        async with self._auth_lock:
            await self._autenticar_sem_trava()
        if not self._unidade_do_login:
            raise Exception("O login no SEI não informou a unidade atual (IdUnidadeAtual).")
        return self._unidade_do_login

    def _limpar_cache_da_unidade(self) -> None:
        """Descarta metadados cacheados que dependem da unidade (ex.: marcadores)."""
        for chave in [k for k in self._cache if k.startswith(_CACHE_POR_UNIDADE)]:
            self._cache.pop(chave, None)

    def nova_chamada(self) -> None:
        """Zera o estado que, antes do cache de sessões, morria a cada chamada.

        No modo HTTP o cliente agora sobrevive entre chamadas de tool (mesma
        sessão OAuth). A unidade atual, porém, é gravada no SEI por USUÁRIO
        (InfraDadoUsuario) e pode ser trocada por outra sessão ou pelo
        navegador entre duas chamadas — então a crença local sobre ela não é
        reaproveitada: cada chamada começa como antes, sem `_unidade_ativa` e
        sem os metadados que dependem da unidade. Token e metadados por usuário
        continuam.
        """
        self._unidade_ativa = None
        self._limpar_cache_da_unidade()

    async def pesquisar_unidades(
        self, filtro: str = "", limit: int = 50, start: int = 0
    ) -> dict:
        """Pesquisa unidades disponíveis no SEI."""
        params: dict = {"limit": limit, "start": start}
        if filtro:
            params["filter"] = filtro
        resp = await self._request("GET", "/unidade/pesquisar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao pesquisar unidades: {data.get('mensagem')}")
        return self._paginated(data, "unidades", data.get("data", []), start, limit)

    async def pesquisar_outras_unidades(
        self, filtro: str = "", limit: int = 50, start: int = 0
    ) -> dict:
        """Pesquisa unidades excluindo a unidade atual.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        params: dict = {"limit": limit, "start": start}
        if filtro:
            params["filter"] = filtro
        resp = await self._request("GET", "/unidade/outras/pesquisar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao pesquisar outras unidades: {data.get('mensagem')}")
        return self._paginated(data, "unidades", data.get("data", []), start, limit)

    async def pesquisar_textos_padrao(
        self, filtro: str = "", limit: int = 50, start: int = 0
    ) -> dict:
        """Pesquisa textos padrão internos disponíveis na unidade.
        Textos padrão são modelos reutilizáveis para preencher documentos.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        params: dict = {"limit": limit, "start": start}
        if filtro:
            params["filter"] = filtro
        resp = await self._request("GET", "/unidade/textopadrao/interno/pesquisar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao pesquisar textos padrão: {data.get('mensagem')}")
        return self._paginated(data, "textos", data.get("data", []), start, limit)

    async def listar_usuarios(
        self, filtro: str = "", id_unidade: str = "", apenas_unidade: bool = True
    ) -> dict:
        """Lista usuários.

        - apenas_unidade=True (padrão): só usuários com permissão na unidade
          informada (ou na unidade ativa se id_unidade for vazio).
          Usa o parâmetro 'unidade' da API.
        - apenas_unidade=False: todos os usuários do órgão.
        O filtro por nome/sigla é aplicado client-side.
        """
        params: dict = {"limit": 1000, "start": 0}
        if apenas_unidade:
            unid = id_unidade or self._unidade_ativa
            if unid:
                params["unidade"] = unid
        resp = await self._request("GET", "/usuario/listar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar usuários: {data.get('mensagem')}")

        usuarios = data.get("data", [])

        if filtro:
            filtro_lower = filtro.lower()
            usuarios = [
                u for u in usuarios
                if filtro_lower in u.get("nome", "").lower()
                or filtro_lower in u.get("sigla", "").lower()
            ]

        return {
            "usuarios": usuarios,
            "total_itens": len(usuarios),
        }

    # ------------------------------------------------------------------
    # Processos — listar, pesquisar, criar, enviar, concluir, reabrir, atribuir
    # ------------------------------------------------------------------

    async def listar_processos(
        self,
        limit: int = 50,
        start: int = 0,
        tipo: str = "",
        usuario: str = "",
        apenas_meus: str = "",
        filtro: str = "",
    ) -> dict:
        """Lista processos da caixa da unidade atual.
        Retorna: {data: [...], total: N}
        """
        params: dict = {"limit": limit, "start": start}
        if tipo:
            params["tipo"] = tipo
        if usuario:
            params["usuario"] = usuario
        if apenas_meus:
            params["apenasMeus"] = apenas_meus
        if filtro:
            params["filter"] = filtro
        resp = await self._request("GET", "/processo/listar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar processos: {data.get('mensagem')}")
        return self._paginated(data, "processos", data.get("data", []), start, limit)

    async def pesquisar_processos(
        self,
        palavras_chave: str = "",
        descricao: str = "",
        busca_rapida: str = "",
        data_inicio: str = "",
        data_fim: str = "",
        sta_tipo_data: str = "",
        id_unidade_geradora: str = "",
        id_assunto: str = "",
        grupo: str = "",
        limit: int = 50,
        pagina: int = 0,
        ids_usuarios_geradores: list[str] | None = None,
    ) -> dict:
        """Pesquisa processos/documentos via Solr.

        O wssei repassa `start` direto ao Solr, onde ele é OFFSET, não número
        de página. Aqui `pagina` é página (0, 1, 2...) e o offset é calculado:
        mandar a página crua fazia pagina=1 repetir a página 0 deslocada em
        uma linha (relato TJRR, dez/2026).
        """
        limit = max(1, int(limit))
        pagina = max(0, int(pagina))
        params: dict = {"limit": limit, "start": pagina * limit}
        if palavras_chave:
            params["palavrasChave"] = palavras_chave
        if descricao:
            params["descricao"] = descricao
        if busca_rapida:
            params["buscaRapida"] = busca_rapida
        if data_inicio:
            params["dataInicio"] = data_inicio
        if data_fim:
            params["dataFim"] = data_fim
        if sta_tipo_data:
            params["staTipoData"] = sta_tipo_data
        if id_unidade_geradora:
            params["idUnidadeGeradora"] = id_unidade_geradora
        if id_assunto:
            params["idAssunto"] = id_assunto
        if grupo:
            params["grupo"] = grupo
        if ids_usuarios_geradores:
            # O patch do mod-wssei lê até 3 ids, como os 3 campos da tela web.
            # Normaliza para inteiro: "0123" não passa no FILTER_VALIDATE_INT
            # do módulo e faria o filtro ser ignorado em silêncio.
            for i, uid in enumerate(ids_usuarios_geradores[:3], 1):
                if uid is None or str(uid).strip() == "":
                    continue
                try:
                    uid_int = int(str(uid).strip())
                except (TypeError, ValueError):
                    raise ValueError(
                        f"id de usuário gerador inválido: {uid!r} — informe o "
                        "id numérico (veja sei_pesquisar_usuarios)."
                    ) from None
                params[f"idUsuarioGerador{i}"] = str(uid_int)
        resp = await self._request("GET", "/processo/pesquisar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(self._mensagem_erro_pesquisa(data, resp))
        itens = data.get("data", []) or []
        result = self._paginated(data, "processos", itens, pagina, limit)
        if data.get("total") not in (None, ""):
            result["tem_proxima"] = pagina * limit + len(itens) < result["total_itens"]
        return result

    @staticmethod
    def _mensagem_erro_pesquisa(data: dict, resp: httpx.Response) -> str:
        """Mensagem útil mesmo quando o wssei devolve `{"error": ""}`."""
        motivo = data.get("mensagem") or data.get("error")
        if isinstance(motivo, str):
            motivo = motivo.strip()
        if not motivo:
            motivo = "o wssei não informou o motivo"
        return f"Erro ao pesquisar processos (HTTP {resp.status_code}): {motivo}"

    async def suporta_filtro_usuario_gerador(self) -> bool:
        """Detecta se o módulo tem o patch de filtro por usuário gerador.

        Sonda não destrutiva: id -1 não existe (ids são positivos). Num módulo
        com o patch a consulta casa zero registros; sem o patch o parâmetro é
        ignorado e `total` é o acervo acessível. A resposta é cacheada por 1 h.
        """
        cached = self._cache_get("suporta_filtro_usuario_gerador")
        if cached is not None:
            return cached
        resp = await self._request(
            "GET", "/processo/pesquisar",
            params={"limit": 1, "start": 0, "idUsuarioGerador1": "-1"},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(self._mensagem_erro_pesquisa(data, resp))
        try:
            suporta = int(data.get("total")) == 0
        except (TypeError, ValueError):
            suporta = False
        self._cache_set("suporta_filtro_usuario_gerador", suporta)
        return suporta

    @staticmethod
    def _sigla_bruta(usuario: dict) -> str:
        """`/usuario/pesquisar` devolve a sigla como 'Nome (sigla)'."""
        sigla = str(usuario.get("sigla") or "").strip()
        if sigla.endswith(")") and "(" in sigla:
            return sigla.rsplit("(", 1)[1][:-1].strip()
        return sigla

    async def resolver_usuarios_geradores(self, valores: list[str]) -> list[tuple[str, str]]:
        """Converte sigla/nome/id em (id, rótulo), para o filtro no servidor.

        Nome e sigla são comparados exatamente (sem caixa/acentos). Se houver
        mais de um usuário com o mesmo nome, exige o id — melhor erro do que
        filtrar pelo usuário errado.
        """
        resolvidos: dict[str, str] = {}
        for valor in valores:
            token = str(valor).strip()
            if not token or token in resolvidos:
                continue
            if token.isdigit():
                resolvidos[str(int(token))] = token
                continue
            r = await self.pesquisar_usuarios(filtro=token, limit=50)
            alvo = normalizar_texto(token)
            candidatos: list[tuple[str, str]] = []
            for usuario in r.get("usuarios", []):
                uid = str(usuario.get("id_usuario") or "").strip()
                if not uid:
                    continue
                sigla = self._sigla_bruta(usuario)
                campos = {
                    normalizar_texto(uid),
                    normalizar_texto(sigla),
                    normalizar_texto(usuario.get("sigla")),
                    normalizar_texto(usuario.get("nome")),
                }
                if alvo in campos:
                    candidatos.append((uid, sigla or token))
            ids = {uid for uid, _ in candidatos}
            if len(ids) == 1:
                resolvidos[candidatos[0][0]] = candidatos[0][1]
            elif len(ids) > 1:
                nomes = "; ".join(f"{uid} ({sigla})" for uid, sigla in candidatos)
                raise ValueError(
                    f"Usuário gerador '{token}' é ambíguo ({nomes}); informe o id."
                )
            else:
                raise ValueError(
                    f"Usuário gerador '{token}' não encontrado em /usuario/pesquisar. "
                    "Informe a sigla exata ou o id (veja sei_pesquisar_usuarios)."
                )
        return list(resolvidos.items())

    async def pesquisar_processos_filtrado_usuarios(
        self,
        *,
        usuarios: list[str],
        pagina: int = 0,
        limit: int = 50,
        apenas_contar: bool = False,
        **filtros,
    ) -> dict:
        """Pesquisa com filtro por usuário gerador, no servidor ou no cliente.

        Com o patch no mod-wssei, o filtro vai na consulta Solr (rápido e com
        total exato). Sem o patch, o MCP varre o período em páginas de 1.000 e
        filtra pelo id/sigla/nome — o tráfego até o SEI continua, mas o cliente
        recebe só o necessário; a varredura tem teto e nunca trunca em silêncio.
        """
        usuarios = list(dict.fromkeys(
            str(u).strip() for u in usuarios if str(u).strip()
        ))
        if not usuarios:
            if apenas_contar:
                r = await self.pesquisar_processos(limit=1, pagina=0, **filtros)
                return {
                    "total": r["total_itens"], "fonte": "servidor",
                    "consultas": 1, "truncado": False,
                }
            return await self.pesquisar_processos(
                limit=limit, pagina=pagina, **filtros
            )

        if await self.suporta_filtro_usuario_gerador():
            resolvidos = await self.resolver_usuarios_geradores(usuarios)
            ids = [uid for uid, _ in resolvidos]
            if apenas_contar:
                totais = []
                for uid, rotulo in resolvidos:
                    r = await self.pesquisar_processos(
                        limit=1, pagina=0, ids_usuarios_geradores=[uid], **filtros
                    )
                    totais.append({"usuario": rotulo, "id_usuario": uid,
                                   "quantidade": r["total_itens"]})
                return {
                    "totais": totais,
                    "total": sum(t["quantidade"] for t in totais),
                    "fonte": "servidor",
                    "consultas": len(resolvidos),
                    "truncado": False,
                }
            r = await self.pesquisar_processos(
                limit=limit, pagina=pagina, ids_usuarios_geradores=ids, **filtros
            )
            r["filtro_usuarios_geradores"] = {
                "informado": usuarios, "ids": ids, "fonte": "servidor",
                "consultas": 1, "truncado": False,
            }
            return r

        return await self._pesquisar_filtro_cliente(
            usuarios=usuarios, pagina=pagina, limit=limit,
            apenas_contar=apenas_contar, filtros=filtros,
        )

    async def _pesquisar_filtro_cliente(
        self, *, usuarios: list[str], pagina: int, limit: int,
        apenas_contar: bool, filtros: dict,
    ) -> dict:
        """Varre a pesquisa em páginas e filtra por usuário no MCP."""
        tam = _TAMANHO_PAGINA_FILTRO_CLIENTE
        itens: list[dict] = []
        vistos: set[tuple] = set()
        consultas = 0
        total_bruto = None
        esgotado = False
        while consultas < _MAX_CONSULTAS_FILTRO_CLIENTE:
            r = await self.pesquisar_processos(limit=tam, pagina=consultas, **filtros)
            consultas += 1
            lote = r.get("processos", []) or []
            total_bruto = r.get("total_itens")
            novos = 0
            for item in lote:
                doc = documento_do_item(item) or {}
                chave = (item.get("idProcedimento"), doc.get("idDocumento"),
                         item.get("dataGeracao"), item.get("idUsuarioGerador"))
                if chave not in vistos:
                    vistos.add(chave)
                    itens.append(item)
                    novos += 1
            if not lote:
                esgotado = True
                break
            if total_bruto is not None and consultas * tam >= total_bruto:
                esgotado = True
                break
            if novos == 0:
                # O servidor repetiu a página (start ignorado): parar como
                # truncado, para não entrar em laço nem mentir o total.
                break

        filtrados = [i for i in itens if casa_usuario(i, usuarios)]
        base = {
            "fonte": "cliente", "consultas": consultas,
            "truncado": not esgotado,
        }
        if apenas_contar:
            totais = [
                {"usuario": token,
                 "quantidade": sum(1 for i in filtrados if casa_usuario(i, [token]))}
                for token in usuarios
            ]
            return {
                "totais": totais, "total": len(filtrados),
                "total_parcial": not esgotado, **base,
            }

        inicio = pagina * limit
        da_pagina = filtrados[inicio:inicio + limit]
        resultado = {
            "processos": da_pagina,
            "pagina_atual": pagina,
            "itens_pagina": len(da_pagina),
            "total_itens": len(filtrados),
            "tem_proxima": (not esgotado) or (inicio + limit < len(filtrados)),
            "filtro_usuarios_geradores": {"informado": usuarios, **base},
        }
        if not esgotado:
            resultado["total_itens_parcial"] = True
        return resultado

    async def alterar_processo(
        self,
        id_procedimento: str,
        especificacao: str | None = None,
        nivel_acesso: str | None = None,
        hipotese_legal: str | None = None,
        observacao: str | None = None,
    ) -> dict:
        """Altera metadados de um processo (especificação, nível de acesso, etc.).
        A API exige todos os campos — busca os atuais e sobrescreve os alterados.
        """
        # Buscar dados atuais do processo
        proc = await self.consultar_processo_por_id(id_procedimento)

        # Montar payload com dados atuais + alterações
        na = nivel_acesso if nivel_acesso is not None else proc.get("nivelAcesso", "0")

        # Se mudando para público, limpar hipótese legal
        if na == "0":
            hl = ""
        else:
            hl = hipotese_legal if hipotese_legal is not None else proc.get("hipoteseLegal", "")

        # Assuntos: reenviar os existentes (a API exige)
        assuntos_atuais = proc.get("assuntos", [])
        assuntos_ids = ",".join(str(a.get("id", "")) for a in assuntos_atuais)

        # O POST remonta o processo: observação e interessados que não forem
        # reenviados são apagados.
        if observacao is None:
            observacao = ""
            if proc.get("observacoes"):
                unidade = await self.unidade_atual()
                observacao = next((
                    # reenviada sem o htmlspecialchars, como a especificação
                    html_lib.unescape(o.get("observacao") or "")
                    for o in proc["observacoes"] if str(o.get("unidade")) == unidade
                ), "")
        interessados = ",".join(str(i["id"]) for i in proc.get("interessados") or [])

        payload = {
            "idTipoProcesso": proc.get("tipoProcesso", ""),
            "especificacao": (
                especificacao if especificacao is not None
                # o wssei devolve o texto com htmlspecialchars; reenviá-lo assim
                # gravaria "&quot;" no lugar de aspas
                else html_lib.unescape(proc.get("especificacao") or "")
            ),
            "nivelAcesso": na,
            "idHipoteseLegal": hl,
            "grauSigilo": proc.get("grauSigilo", ""),
            "observacao": observacao,
            "assuntos": assuntos_ids,
            "interessados": interessados,
        }

        resp = await self._request(
            "POST", f"/processo/{id_procedimento}/alterar", data=payload
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao alterar processo: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def consultar_processo_por_id(self, id_procedimento: str) -> dict:
        """Consulta processo pelo IdProcedimento (id interno)."""
        resp = await self._request("GET", f"/processo/consultar/{id_procedimento}")
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao consultar processo: {data.get('mensagem')}")
        return data["data"]

    async def pesquisar_hipoteses_legais(
        self, filtro: str = "", limit: int = 50, start: int = 0
    ) -> dict:
        """Pesquisa hipóteses legais para processos/documentos restritos ou sigilosos."""
        params: dict = {"limit": limit, "start": start}
        if filtro:
            params["filter"] = filtro
        resp = await self._request("GET", "/hipoteseLegal/pesquisar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao pesquisar hipóteses legais: {data.get('mensagem')}")
        return self._paginated(data, "hipoteses", data.get("data", []), start, limit)

    async def nomes_hipoteses_legais(self) -> dict[str, str]:
        """{id: nome} das hipóteses legais do órgão (cache de 1 hora)."""
        nomes = self._cache_get("nomes_hipoteses_legais")
        if nomes is None:
            dados = await self.pesquisar_hipoteses_legais(limit=500)
            nomes = {str(h.get("id")): " ".join(str(h.get("nome") or "").split())
                     for h in dados["hipoteses"]}
            self._cache_set("nomes_hipoteses_legais", nomes)
        return nomes

    async def pesquisar_tipos_processo(
        self, filtro: str = "", favoritos: str = "", limit: int = 50, start: int = 0
    ) -> dict:
        """Pesquisa tipos de processo disponíveis.
        Resultado cacheado por 1 hora quando chamado sem filtros (metadado estático)."""
        cache_key = f"tipos_processo:{filtro}:{favoritos}:{limit}:{start}"
        if not filtro and not favoritos:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached
        params: dict = {"limit": limit, "start": start}
        if filtro:
            params["filter"] = filtro
        if favoritos:
            params["favoritos"] = favoritos
        data = await self._pesquisar_tipos("/processo/tipo/listar", params)
        if not data.get("sucesso"):
            raise Exception(f"Erro ao pesquisar tipos de processo: {data.get('mensagem')}")
        result = self._paginated(data, "tipos", data.get("data", []), start, limit)
        if not filtro and not favoritos:
            self._cache_set(cache_key, result)
        return result

    async def _pesquisar_tipos(self, path: str, params: dict) -> dict:
        """Tipos de processo ou de documento; filtro com acento é aplicado aqui.

        Nestas duas rotas o wssei compara o filtro no próprio PHP, supondo
        UTF-8, e a partir da 3.0.5 nome acentuado de tipo de processo nunca casa,
        seja qual for a codificação enviada. Sem filtro o wssei devolve todos.
        `start` e `limit` repetem o corte do wssei: start é contado de 1.
        """
        filtro = params.get("filter", "")
        if filtro.isascii():
            return (await self._request("GET", path, params=params)).json()
        resto = {k: v for k, v in params.items() if k not in ("filter", "start", "limit")}
        data = (await self._request("GET", path, params=resto)).json()
        if data.get("sucesso"):
            alvo = _sem_acentos(filtro)
            achados = [
                t for t in data.get("data") or []
                if alvo in _sem_acentos(html_lib.unescape(t.get("nome") or ""))
            ]
            data["total"] = len(achados)
            inicio, limite = int(params.get("start") or 0), int(params.get("limit") or 0)
            achados = achados[max(inicio - 1, 0):]
            data["data"] = achados[:limite] if limite else achados
        return data

    async def criar_processo(
        self,
        tipo_processo: str,
        especificacao: str = "",
        assuntos: str = "",
        interessados: str = "",
        observacoes: str = "",
        nivel_acesso: str = "0",
        hipotese_legal: str = "",
    ) -> dict:
        """Cria novo processo no SEI.
        assuntos e interessados devem ser JSON arrays de objetos com campo "id".
        Ex: '[{"id":"876"}]'
        Retorna: {IdProcedimento, ProtocoloFormatado}
        """
        # Converter IDs simples para formato JSON esperado pela API
        if assuntos and not assuntos.startswith("["):
            ids = [a.strip() for a in assuntos.split(",")]
            assuntos = json.dumps([{"id": i} for i in ids])
        if interessados and not interessados.startswith("["):
            ids = [i.strip() for i in interessados.split(",")]
            interessados = json.dumps([{"id": i} for i in ids])

        resp = await self._request(
            "POST",
            "/processo/criar",
            data={
                "tipoProcesso": tipo_processo,
                "especificacao": especificacao,
                "assuntos": assuntos,
                "interessados": interessados,
                "observacoes": observacoes,
                "nivelAcesso": nivel_acesso,
                "hipoteseLegal": hipotese_legal,
                "grauSigilo": "",
            },
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao criar processo: {data.get('mensagem')}")
        return data["data"]

    async def enviar_processo(
        self,
        numero_processo: str,
        unidades_destino: str,
        manter_aberto: str = "N",
        remover_anotacao: str = "N",
        enviar_email: str = "N",
        data_retorno: str = "",
        dias_retorno: str = "",
        dias_uteis_retorno: str = "S",
        reabrir: str = "N",
    ) -> dict:
        """Envia (tramita) processo para outra(s) unidade(s)."""
        payload: dict = {
            "numeroProcesso": numero_processo,
            "unidadesDestino": unidades_destino,
            "sinManterAbertoUnidade": manter_aberto,
            "sinRemoverAnotacao": remover_anotacao,
            "sinEnviarEmailNotificacao": enviar_email,
            "sinReabrir": reabrir,
        }
        if data_retorno:
            payload["dataRetornoProgramado"] = data_retorno
        if dias_retorno:
            payload["diasRetornoProgramado"] = dias_retorno
            payload["sinDiasUteisRetornoProgramado"] = dias_uteis_retorno
        resp = await self._request("POST", "/processo/enviar", data=payload)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao enviar processo: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def concluir_processo(self, numero_processo: str) -> dict:
        """Conclui processo na unidade atual."""
        resp = await self._request(
            "POST", "/processo/concluir", data={"numeroProcesso": numero_processo}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao concluir processo: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def reabrir_processo(self, id_procedimento: str) -> dict:
        """Reabre processo concluído na unidade."""
        resp = await self._request("POST", f"/processo/reabrir/{id_procedimento}")
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao reabrir processo: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def atribuir_processo(self, numero_processo: str, id_usuario: str) -> dict:
        """Atribui processo a um usuário da unidade."""
        resp = await self._request(
            "POST",
            "/processo/atribuir",
            data={"numeroProcesso": numero_processo, "usuario": id_usuario},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao atribuir processo: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    # ------------------------------------------------------------------
    # Documentos — assinar, pesquisar tipos
    # ------------------------------------------------------------------

    async def assinar_documento(
        self,
        id_documento: str,
        login: str,
        senha: str,
        cargo: str,
        orgao: str = "",
        id_usuario: str = "",
    ) -> dict:
        """Assina documento eletronicamente."""
        payload = {
            "documento": id_documento,
            "login": login,
            "senha": senha,
            "cargo": cargo,
            "orgao": orgao or self._orgao,
        }
        if id_usuario:
            payload["usuario"] = id_usuario
        resp = await self._request(
            "POST",
            "/documento/assinar",
            data=payload,
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao assinar documento: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def pesquisar_tipos_documento(
        self,
        filtro: str = "",
        favoritos: str = "",
        aplicabilidade: str = "",
        limit: int = 50,
        start: int = 0,
    ) -> dict:
        """Pesquisa tipos de documento (séries) disponíveis.
        Retorna: {data: [{id, nome}, ...], total: N}
        """
        params: dict = {"limit": limit, "start": start}
        if filtro:
            params["filter"] = filtro
        if favoritos:
            params["favoritos"] = favoritos
        if aplicabilidade:
            params["aplicabilidade"] = aplicabilidade
        data = await self._pesquisar_tipos("/documento/tipo/pesquisar", params)
        if not data.get("sucesso"):
            raise Exception(f"Erro ao pesquisar tipos de documento: {data.get('mensagem')}")
        return self._paginated(data, "tipos", data.get("data", []), start, limit)

    # ------------------------------------------------------------------
    # Ciência
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Sobrestamento
    # ------------------------------------------------------------------

    async def sobrestar_processo(
        self, id_procedimento: str, motivo: str, protocolo_vinculado: str = ""
    ) -> dict:
        """Sobresta um processo. Motivo é obrigatório."""
        payload = {"motivo": motivo}
        if protocolo_vinculado:
            payload["protocoloDestino"] = protocolo_vinculado
        resp = await self._request(
            "POST", f"/processo/{id_procedimento}/sobrestar/processo", data=payload
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao sobrestar processo: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def remover_sobrestamento(self, id_procedimento: str) -> dict:
        """Remove sobrestamento de um processo."""
        resp = await self._request(
            "POST", f"/processo/{id_procedimento}/cancelar/sobrestamento"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao remover sobrestamento: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    # ------------------------------------------------------------------
    # Ciência
    # ------------------------------------------------------------------

    async def dar_ciencia_documento(self, id_documento: str) -> dict:
        """Dá ciência em um documento."""
        resp = await self._request(
            "POST", "/documento/ciencia", data={"documento": id_documento}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao dar ciência no documento: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def dar_ciencia_processo(self, id_procedimento: str) -> dict:
        """Dá ciência em um processo."""
        resp = await self._request(
            "POST", f"/processo/{id_procedimento}/ciencia"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao dar ciência no processo: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def listar_ciencias_documento(self, id_documento: str) -> list[dict]:
        """Lista ciências registradas em um documento."""
        resp = await self._request(
            "GET", f"/documento/listar/ciencia/{id_documento}"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar ciências do documento: {data.get('mensagem')}")
        return data.get("data", [])

    async def listar_ciencias_processo(self, id_procedimento: str) -> list[dict]:
        """Lista ciências registradas em um processo."""
        resp = await self._request(
            "GET", f"/processo/{id_procedimento}/ciencia/listar"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar ciências do processo: {data.get('mensagem')}")
        return data.get("data", [])

    # ------------------------------------------------------------------
    # Anotação
    # ------------------------------------------------------------------

    async def criar_anotacao(
        self,
        protocolo: str,
        descricao: str,
        prioridade: str = "N",
    ) -> dict:
        """Cria anotação (post-it) em um processo.

        O wssei só entende prioridade "S" ou "N"; outro valor ele grava como "N"
        sem avisar. "1" é o antigo padrão desta tool, que significava normal.
        """
        valor = str(prioridade).strip().upper()
        if valor not in ("S", "N", "1", ""):
            raise ValueError(f"Prioridade inválida: {prioridade!r}. Use S (prioridade) ou N (normal).")
        prioridade = "S" if valor == "S" else "N"
        resp = await self._request(
            "POST",
            "/anotacao/",
            data={
                "protocolo": protocolo,
                "descricao": descricao,
                "prioridade": prioridade,
            },
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao criar anotação: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    @staticmethod
    def _paginated(data: dict, items_key: str, itens: list, pagina: int, limit: int) -> dict:
        """Monta resposta paginada com metadados."""
        try:
            total = int(data.get("total", 0))
        except (ValueError, TypeError):
            total = len(itens)
        return {
            items_key: itens,
            "pagina_atual": pagina,
            "itens_pagina": len(itens),
            "total_itens": total,
            "tem_proxima": len(itens) >= limit,
        }

    # ------------------------------------------------------------------
    # Marcador
    # ------------------------------------------------------------------

    async def pesquisar_marcadores(self, filtro: str = "", limit: int = 50, start: int = 0) -> dict:
        """Pesquisa marcadores disponíveis na unidade.
        Resultado cacheado por 1 hora quando chamado sem filtros."""
        cache_key = f"marcadores:{filtro}:{limit}:{start}"
        if not filtro:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached
        params: dict = {"limit": limit, "start": start}
        if filtro:
            params["filter"] = filtro
        resp = await self._request("GET", "/marcador/pesquisar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao pesquisar marcadores: {data.get('mensagem')}")
        result = self._paginated(data, "marcadores", data.get("data", []), start, limit)
        if not filtro:
            self._cache_set(cache_key, result)
        return result

    async def listar_cores_marcador(self) -> list[dict]:
        """Lista cores disponíveis para marcadores."""
        resp = await self._request("GET", "/marcador/cores/listar")
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar cores: {data.get('mensagem')}")
        return data.get("data", [])

    async def criar_marcador(self, nome: str, id_cor: str) -> dict:
        """Cria marcador na unidade atual."""
        resp = await self._request(
            "POST", "/marcador/criar", data={"nome": nome, "idCor": id_cor}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao criar marcador: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def alterar_marcador(self, id_marcador: str, nome: str, id_cor: str) -> dict:
        """Altera nome e/ou cor de um marcador."""
        resp = await self._request(
            "POST", f"/marcador/{id_marcador}/alterar",
            data={"nome": nome, "idCor": id_cor},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao alterar marcador: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def excluir_marcadores(self, ids: str) -> dict:
        """Exclui marcador(es). IDs separados por vírgula."""
        resp = await self._request(
            "POST", "/marcador/excluir", data={"marcadores": ids}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao excluir marcadores: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def desativar_marcadores(self, ids: str) -> dict:
        """Desativa marcador(es) sem excluir. IDs separados por vírgula."""
        resp = await self._request(
            "POST", "/marcador/desativar", data={"marcadores": ids}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao desativar marcadores: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def reativar_marcadores(self, ids: str) -> dict:
        """Reativa marcador(es) desativados. IDs separados por vírgula."""
        resp = await self._request(
            "POST", "/marcador/reativar", data={"marcadores": ids}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao reativar marcadores: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def marcar_processo(self, id_procedimento: str, id_marcador: str, texto: str = "") -> dict:
        """Adiciona marcador a um processo."""
        resp = await self._request(
            "POST", f"/marcador/processo/{id_procedimento}/marcar",
            data={"marcador": id_marcador, "texto": texto},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao marcar processo: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def remover_marcador_processo(self, id_procedimento: str, id_marcador: str) -> dict:
        """Remove um marcador de um processo (na unidade atual).

        A rota NÃO existe no mod-wssei oficial (conferido até a 3.0.6) — vem do
        patch `patches/mod-wssei-remover-marcador.patch`, que chama
        `AndamentoMarcadorRN::remover` do core. O wssei responde JSON com
        `sucesso` em toda rota que conhece; rota ausente cai no Slim sem error
        middleware (404/405/500 sem esse JSON), e é isso que se distingue aqui.
        """
        caminho = f"/marcador/processo/{id_procedimento}/remover"
        try:
            resp = await self._request("POST", caminho, data={"marcador": id_marcador})
            data = resp.json()
        except (httpx.HTTPStatusError, ValueError) as e:
            r = getattr(e, "response", None)
            try:
                data = r.json() if r is not None else None
            except ValueError:
                data = None
            if not (isinstance(data, dict) and "sucesso" in data):
                status = r.status_code if r is not None else "200 sem JSON"
                raise Exception(
                    f"POST {caminho} não respondeu como rota do wssei (HTTP {status}, "
                    "sem o JSON 'sucesso' que o módulo devolve nas rotas que conhece). "
                    "O mod-wssei oficial não tem remoção de marcador (conferido até a "
                    "3.0.6): a rota vem de um patch que o órgão precisa aplicar. Daqui "
                    "não dá para afirmar se a rota falta nesta instalação ou se outra "
                    "coisa respondeu no lugar; sei_versao mostra a versão instalada. "
                    "Sem a rota, o marcador só sai pela interface web do SEI."
                ) from e
        if not data.get("sucesso"):
            raise Exception(f"Erro ao remover marcador do processo: {data.get('mensagem')}")
        return data.get("data") or {"mensagem": data.get("mensagem")}

    async def consultar_marcador_processo(self, id_procedimento: str) -> list[dict]:
        """Consulta marcadores de um processo."""
        resp = await self._request("GET", f"/marcador/processo/{id_procedimento}/consultar")
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao consultar marcador: {data.get('mensagem')}")
        return data.get("data", [])

    # ------------------------------------------------------------------
    # Acompanhamento Especial
    # ------------------------------------------------------------------

    async def acompanhar_processo(
        self, id_procedimento: str, id_grupo: str = "", observacao: str = ""
    ) -> dict:
        """Adiciona acompanhamento especial em um processo."""
        payload: dict = {"protocolo": id_procedimento}
        if id_grupo:
            payload["grupo"] = id_grupo
        if observacao:
            payload["observacao"] = observacao
        resp = await self._request("POST", "/processo/acompanhar", data=payload)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao acompanhar processo: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def consultar_acompanhamento(self, id_procedimento: str) -> dict:
        """Consulta acompanhamento de um processo."""
        resp = await self._request(
            "GET", "/processo/acompanhamento/consultar",
            params={"protocolo": id_procedimento},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao consultar acompanhamento: {data.get('mensagem')}")
        return data.get("data", {})

    async def excluir_acompanhamento(self, id_acompanhamento: str) -> dict:
        """Remove acompanhamento especial."""
        resp = await self._request(
            "POST", f"/processo/acompanhamento/{id_acompanhamento}/excluir"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao excluir acompanhamento: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def criar_grupo_acompanhamento(self, nome: str) -> dict:
        """Cria grupo de acompanhamento especial."""
        resp = await self._request(
            "POST", "/grupoacompanhamento/cadastrar", data={"nome": nome}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao criar grupo: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def alterar_grupo_acompanhamento(self, id_grupo: str, nome: str) -> dict:
        """Altera nome de um grupo de acompanhamento."""
        resp = await self._request(
            "POST", f"/grupoacompanhamento/{id_grupo}/alterar", data={"nome": nome}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao alterar grupo: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def excluir_grupo_acompanhamento(self, ids_grupos: str) -> dict:
        """Exclui grupo(s) de acompanhamento. IDs separados por vírgula."""
        resp = await self._request(
            "POST", "/grupoacompanhamento/excluir", data={"grupos": ids_grupos}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao excluir grupo: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def listar_grupos_acompanhamento(self, filtro: str = "", limit: int = 50) -> dict:
        """Lista grupos de acompanhamento disponíveis."""
        params: dict = {"limit": limit}
        if filtro:
            params["filter"] = filtro
        resp = await self._request("GET", "/grupoacompanhamento/listar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar grupos: {data.get('mensagem')}")
        return {"grupos": data.get("data", []), "total": data.get("total")}

    # ------------------------------------------------------------------
    # Bloco Interno
    # ------------------------------------------------------------------

    async def criar_bloco_interno(self, descricao: str) -> dict:
        """Cria bloco interno."""
        resp = await self._request("POST", "/bloco/interno/criar", data={"descricao": descricao})
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao criar bloco interno: {data.get('mensagem')}")
        return data.get("data", {})

    async def incluir_processo_bloco_interno(self, id_bloco: str, protocolos: str) -> dict:
        """Inclui processo(s) em bloco interno."""
        resp = await self._request(
            "POST", f"/bloco/interno/{id_bloco}/processos/incluir",
            data={"protocolos": protocolos},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao incluir no bloco: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def retirar_processo_bloco_interno(self, id_bloco: str, protocolos: str) -> dict:
        """Remove processo(s) de bloco interno."""
        resp = await self._request(
            "POST", f"/bloco/interno/{id_bloco}/processos/retirar",
            data={"protocolos": protocolos},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao retirar do bloco: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def listar_processos_bloco_interno(
        self, id_bloco: str, limit: int = 200
    ) -> list[dict]:
        """Lista processos de um bloco interno.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "GET", f"/bloco/interno/{id_bloco}/processos/listar",
            params={"limit": limit},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar processos do bloco: {data.get('mensagem')}")
        return data.get("data", [])

    async def alterar_bloco_interno(self, id_bloco: str, descricao: str) -> dict:
        """Altera descrição de um bloco interno.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "POST", f"/bloco/interno/{id_bloco}/alterar",
            data={"descricao": descricao},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao alterar bloco interno: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def excluir_blocos_internos(self, ids: str) -> dict:
        """Exclui bloco(s) interno(s). IDs separados por vírgula.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "POST", "/bloco/interno/excluir", data={"blocos": ids}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao excluir blocos internos: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def concluir_blocos_internos(self, ids: str) -> dict:
        """Conclui bloco(s) interno(s). IDs separados por vírgula.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "POST", "/bloco/interno/concluir", data={"blocos": ids}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao concluir blocos internos: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def reabrir_bloco_interno(self, id_bloco: str) -> dict:
        """Reabre bloco interno concluído.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "POST", f"/bloco/interno/{id_bloco}/reabrir"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao reabrir bloco interno: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def anotar_processo_bloco_interno(
        self, id_bloco: str, protocolo: str, descricao: str
    ) -> dict:
        """Cria anotação em processo dentro de um bloco interno.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "POST", "/bloco/interno/anotacao/cadastrar",
            data={"bloco": id_bloco, "protocolo": protocolo, "anotacao": descricao},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao anotar no bloco interno: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def alterar_anotacao_bloco_interno(
        self, id_bloco: str, protocolo: str, descricao: str
    ) -> dict:
        """Altera anotação de processo em um bloco interno.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "POST", "/bloco/interno/anotacao/alterar",
            data={"bloco": id_bloco, "protocolo": protocolo, "anotacao": descricao},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao alterar anotação do bloco interno: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def pesquisar_blocos_internos(self, filtro: str = "", limit: int = 50, start: int = 0) -> dict:
        """Pesquisa blocos internos."""
        params: dict = {"limit": limit, "start": start}
        if filtro:
            params["filter"] = filtro
        resp = await self._request("GET", "/bloco/interno/pesquisar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao pesquisar blocos: {data.get('mensagem')}")
        return self._paginated(data, "blocos", data.get("data", []), start, limit)

    # ------------------------------------------------------------------
    # Bloco de Assinatura
    # ------------------------------------------------------------------

    async def criar_bloco_assinatura(self, descricao: str, unidades: str = "") -> dict:
        """Cria bloco de assinatura."""
        payload: dict = {"descricao": descricao}
        if unidades:
            payload["unidades"] = unidades
        resp = await self._request("POST", "/bloco/assinatura/criar", data=payload)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao criar bloco de assinatura: {data.get('mensagem')}")
        return data.get("data", {})

    async def incluir_documento_bloco_assinatura(self, id_bloco: str, documentos: str) -> dict:
        """Inclui documento(s) em bloco de assinatura."""
        resp = await self._request(
            "POST", f"/bloco/assinatura/{id_bloco}/documentos/incluir",
            data={"documentos": documentos},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao incluir no bloco: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def disponibilizar_bloco_assinatura(self, id_bloco: str) -> dict:
        """Disponibiliza bloco de assinatura para as unidades."""
        resp = await self._request(
            "POST", f"/bloco/assinatura/{id_bloco}/disponibilizar"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao disponibilizar bloco: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def cancelar_disponibilizacao_bloco_assinatura(self, id_bloco: str) -> dict:
        """Cancela disponibilização de bloco de assinatura."""
        resp = await self._request(
            "POST", f"/bloco/assinatura/{id_bloco}/disponibilizacao/cancelar"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao cancelar disponibilização: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def pesquisar_blocos_assinatura(self, filtro: str = "", limit: int = 50, start: int = 0) -> dict:
        """Pesquisa blocos de assinatura."""
        params: dict = {"limit": limit, "start": start}
        if filtro:
            params["filter"] = filtro
        resp = await self._request("GET", "/bloco/assinatura/pesquisar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao pesquisar blocos: {data.get('mensagem')}")
        return self._paginated(data, "blocos", data.get("data", []), start, limit)

    async def listar_documentos_bloco_assinatura(self, id_bloco: str, limit: int = 200) -> list[dict]:
        """Lista documentos de um bloco de assinatura."""
        resp = await self._request(
            "GET", f"/bloco/assinatura/{id_bloco}/documentos/listar",
            params={"limit": limit},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar documentos do bloco: {data.get('mensagem')}")
        return data.get("data", [])

    async def retirar_documento_bloco_assinatura(self, id_bloco: str, documentos: str) -> dict:
        """Retira documento(s) de bloco de assinatura."""
        resp = await self._request(
            "POST", f"/bloco/assinatura/{id_bloco}/documentos/retirar",
            data={"documentos": documentos},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao retirar do bloco: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def alterar_bloco_assinatura(self, id_bloco: str, descricao: str) -> dict:
        """Altera descrição de um bloco de assinatura.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "POST", f"/bloco/assinatura/{id_bloco}/alterar",
            data={"descricao": descricao},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao alterar bloco de assinatura: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def excluir_blocos_assinatura(self, ids: str) -> dict:
        """Exclui bloco(s) de assinatura. IDs separados por vírgula.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "POST", "/bloco/assinatura/excluir", data={"blocos": ids}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao excluir blocos de assinatura: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def concluir_blocos_assinatura(self, ids: str) -> dict:
        """Conclui bloco(s) de assinatura. IDs separados por vírgula.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "POST", "/bloco/assinatura/concluir", data={"blocos": ids}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao concluir blocos de assinatura: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def reabrir_bloco_assinatura(self, id_bloco: str) -> dict:
        """Reabre bloco de assinatura concluído.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "POST", f"/bloco/assinatura/{id_bloco}/reabrir"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao reabrir bloco de assinatura: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def retornar_bloco_assinatura(self, id_bloco: str) -> dict:
        """Retorna bloco de assinatura para a unidade de origem.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "POST", f"/bloco/assinatura/{id_bloco}/retornar"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao retornar bloco de assinatura: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def anotar_documento_bloco_assinatura(
        self, id_bloco: str, documento: str, descricao: str
    ) -> dict:
        """Cria anotação em documento dentro de um bloco de assinatura.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "POST", "/bloco/assinatura/anotacao/cadastrar",
            data={"bloco": id_bloco, "documento": documento, "anotacao": descricao},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao anotar no bloco de assinatura: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def alterar_anotacao_bloco_assinatura(
        self, id_bloco: str, documento: str, descricao: str
    ) -> dict:
        """Altera anotação de documento em um bloco de assinatura.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "POST", "/bloco/assinatura/anotacao/alterar",
            data={"bloco": id_bloco, "documento": documento, "anotacao": descricao},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao alterar anotação do bloco: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    # ------------------------------------------------------------------
    # Atribuição — remover
    # ------------------------------------------------------------------

    async def remover_atribuicao(self, id_procedimento: str) -> dict:
        """Remove atribuição de um processo (desatribui). Usa IdProcedimento."""
        resp = await self._request(
            "POST", f"/processo/{id_procedimento}/remover/atribuicao"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao remover atribuição: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    # ------------------------------------------------------------------
    # Receber processo
    # ------------------------------------------------------------------

    async def receber_processo(self, id_procedimento: str) -> dict:
        """Recebe processo na unidade atual (confirma recebimento)."""
        resp = await self._request(
            "POST", "/processo/receber", data={"procedimento": id_procedimento}
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao receber processo: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    # ------------------------------------------------------------------
    # Documento externo (upload)
    # ------------------------------------------------------------------

    async def _post_multipart(self, path: str, data: dict, arquivo: tuple) -> httpx.Response:
        """POST multipart com o mesmo tratamento de borda/re-auth do _request.

        `arquivo` é (nome, bytes). Mantém os bytes em memória para poder repetir
        a requisição após re-autenticar (um file object já teria sido consumido).
        """
        nome, conteudo = arquivo
        url = f"{self.base_url}{path}"
        if charset_sei.precisa_codificar(data):
            data = await self._codificar_campos(path, data)
        corpo, tipo = charset_sei.multipart(data, "anexo", nome, conteudo)

        async def _enviar() -> tuple[Optional[str], httpx.Response]:
            headers = await self._get_headers()
            return headers.get("token"), await self._client.post(
                url, headers={**headers, "Content-Type": tipo}, content=corpo,
            )

        token_usado, resp = await _enviar()
        if await self._handle_cloudflare(resp):
            token_usado, resp = await _enviar()
            await self._handle_cloudflare(resp)
        self._raise_if_waf_block(resp)
        if resp.status_code in (401, 403):
            await self._renovar_token_ou_negar(resp, token_usado)
            _, resp = await _enviar()
            await self._handle_cloudflare(resp)
            self._raise_if_waf_block(resp)
            if resp.status_code in (401, 403):
                self._raise_acesso_negado(resp)
        self._raise_if_sessao_barrada(resp)
        self._raise_http_with_body(resp)
        return resp

    @staticmethod
    def _ler_arquivo(
        arquivo_path: str = "", arquivo_bytes: bytes = b"", nome_arquivo: str = "",
        permitir_local: bool = True,
    ) -> tuple[str, bytes]:
        """Resolve a origem do anexo para (nome, bytes).

        Aceita caminho local (útil no servidor) OU bytes já em memória (o único
        caminho possível quando quem chama a tool está do outro lado da rede).
        """
        import os

        if arquivo_bytes:
            if not nome_arquivo:
                raise Exception(
                    "nome_arquivo é obrigatório ao enviar o conteúdo em memória "
                    "(o SEI usa a extensão para determinar o tipo do anexo)."
                )
            return os.path.basename(nome_arquivo), arquivo_bytes
        if not arquivo_path:
            raise Exception("Informe arquivo_path ou arquivo_bytes + nome_arquivo.")
        if not permitir_local:
            raise Exception(
                "arquivo_path está desabilitado neste servidor (modo remoto). "
                "Envie o conteúdo em base64."
            )
        if not os.path.exists(arquivo_path):
            raise Exception(f"Arquivo não encontrado: {arquivo_path}")
        with open(arquivo_path, "rb") as f:
            return os.path.basename(nome_arquivo or arquivo_path), f.read()

    async def criar_documento_externo(
        self,
        id_procedimento: str,
        id_serie: str,
        arquivo_path: str = "",
        descricao: str = "",
        nivel_acesso: str = "0",
        id_unidade: str = "",
        arquivo_bytes: bytes = b"",
        nome_arquivo: str = "",
        data_elaboracao: str = "",
    ) -> dict:
        """Cria documento externo com upload de arquivo em um processo SEI.

        O anexo pode vir de `arquivo_path` (caminho local ao servidor) ou de
        `arquivo_bytes` + `nome_arquivo` (conteúdo em memória).
        Retorna: {idDocumento, protocoloDocumentoFormatado}
        """
        from datetime import datetime

        nome, conteudo = self._ler_arquivo(
            arquivo_path, arquivo_bytes, nome_arquivo, self._permitir_arquivo_local
        )
        resp = await self._post_multipart(
            f"/documento/{id_procedimento}/externo/criar",
            {
                "idSerie": id_serie,
                "numero": "",
                "descricao": descricao,
                "dataElaboracao": data_elaboracao or datetime.now().strftime("%d/%m/%Y"),
                "nivelAcesso": nivel_acesso,
                "idHipoteseLegal": "",
                "grauSigilo": "",
                "idUnidadeGeradoraProtocolo": id_unidade,
                "assuntos": "",
                "interessados": "",
                "remetente": "",
                "destinatarios": "",
                "observacao": "",
                "idTextoPadraoInterno": "",
                "idTipoConferencia": "",
                "protocoloDocumentoModelo": "",
            },
            (nome, conteudo),
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao criar documento externo: {data.get('mensagem')}")
        return data["data"]

    # ------------------------------------------------------------------
    # Retorno programado
    # ------------------------------------------------------------------

    async def agendar_retorno_programado(
        self, numero_processo: str, data_retorno: str = "",
        dias_retorno: str = "", dias_uteis: str = "S",
    ) -> dict:
        """Agenda retorno programado para um processo."""
        payload: dict = {"numeroProcesso": numero_processo}
        if data_retorno:
            payload["dataRetornoProgramado"] = data_retorno
        if dias_retorno:
            payload["diasRetornoProgramado"] = dias_retorno
            payload["sinDiasUteisRetornoProgramado"] = dias_uteis
        resp = await self._request(
            "POST", "/processo/agendar/retorno/programado", data=payload
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao agendar retorno: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    # ------------------------------------------------------------------
    # Consultas adicionais de processo
    # ------------------------------------------------------------------

    async def listar_sobrestamentos(self, id_procedimento: str) -> list[dict]:
        """Lista histórico de sobrestamentos de um processo."""
        resp = await self._request(
            "GET", f"/processo/listar/sobrestamento/{id_procedimento}"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar sobrestamentos: {data.get('mensagem')}")
        return data.get("data", [])

    async def listar_unidades_processo(self, id_procedimento: str) -> list[dict]:
        """Lista unidades onde o processo está aberto."""
        resp = await self._request(
            "GET", f"/processo/listar/unidades/{id_procedimento}"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar unidades: {data.get('mensagem')}")
        return data.get("data", [])

    async def listar_interessados(self, id_procedimento: str) -> list[dict]:
        """Lista interessados de um processo."""
        resp = await self._request(
            "GET", f"/processo/{id_procedimento}/interessados/listar"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar interessados: {data.get('mensagem')}")
        return data.get("data", [])

    async def pesquisar_assuntos(
        self, filtro: str = "", limit: int = 50, start: int = 0
    ) -> dict:
        """Pesquisa assuntos disponíveis para processos.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        params: dict = {"limit": limit, "start": start}
        if filtro:
            params["filter"] = filtro
        resp = await self._request("GET", "/processo/assunto/pesquisar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao pesquisar assuntos: {data.get('mensagem')}")
        return self._paginated(data, "assuntos", data.get("data", []), start, limit)

    async def sugestao_assuntos_processo(self, id_tipo_processo: str) -> list[dict]:
        """Lista sugestões de assuntos para um tipo de processo.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "GET", f"/processo/assunto/sugestao/{id_tipo_processo}/listar"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar sugestões de assunto: {data.get('mensagem')}")
        return data.get("data", [])

    async def consultar_atribuicao(self, id_procedimento: str) -> dict:
        """Consulta atribuição atual de um processo.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "GET", f"/processo/{id_procedimento}/consultar/atribuicao"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao consultar atribuição: {data.get('mensagem')}")
        return data.get("data", {})

    async def verificar_acesso(self, id_procedimento: str) -> dict:
        """Verifica se o usuário tem acesso a um processo.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        resp = await self._request(
            "GET", f"/processo/verifica/acesso/{id_procedimento}"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao verificar acesso: {data.get('mensagem')}")
        return data.get("data", {})

    async def listar_relacionamentos(self, id_procedimento: str) -> list[dict]:
        """Lista processos relacionados.
        REQUER mod-wssei 3.0.2+ (SEI 5.0.x). Não disponível em versões anteriores.
        """
        resp = await self._request(
            "GET", f"/processo/{id_procedimento}/relacionamentos"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar relacionamentos: {data.get('mensagem')}")
        return data.get("data", [])

    async def listar_meus_acompanhamentos(
        self, limit: int = 50, start: int = 0
    ) -> dict:
        """Lista processos acompanhados pelo usuário.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        params: dict = {"limit": limit, "start": start}
        resp = await self._request(
            "GET", "/processo/listar/meus/acompanhamentos", params=params
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar acompanhamentos: {data.get('mensagem')}")
        return self._paginated(data, "acompanhamentos", data.get("data", []), start, limit)

    async def listar_acompanhamentos_unidade(
        self, limit: int = 50, start: int = 0
    ) -> dict:
        """Lista processos acompanhados na unidade atual.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        params: dict = {"limit": limit, "start": start}
        resp = await self._request(
            "GET", "/processo/listar/acompanhamentos", params=params
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar acompanhamentos da unidade: {data.get('mensagem')}")
        return self._paginated(data, "acompanhamentos", data.get("data", []), start, limit)

    async def alterar_acompanhamento(
        self, id_procedimento: str, id_grupo: str = "", observacao: str = ""
    ) -> dict:
        """Altera acompanhamento especial de um processo.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        payload: dict = {"protocolo": id_procedimento}
        if id_grupo:
            payload["grupo"] = id_grupo
        if observacao:
            payload["observacao"] = observacao
        resp = await self._request(
            "POST", "/processo/acompanhamento/alterar", data=payload
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao alterar acompanhamento: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    # ------------------------------------------------------------------
    # Credenciamento (processos sigilosos)
    # Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
    # ------------------------------------------------------------------

    async def listar_credenciamentos(self, id_procedimento: str) -> list[dict]:
        """Lista credenciamentos de acesso a um processo sigiloso."""
        resp = await self._request(
            "GET", f"/processo/{id_procedimento}/credenciamento/listar"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar credenciamentos: {data.get('mensagem')}")
        return data.get("data", [])

    async def conceder_credenciamento(
        self, id_procedimento: str, id_usuario: str
    ) -> dict:
        """Concede credenciamento de acesso a um processo sigiloso."""
        resp = await self._request(
            "POST", f"/processo/{id_procedimento}/credenciamento/conceder",
            data={"usuario": id_usuario},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao conceder credenciamento: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def renunciar_credenciamento(self, id_procedimento: str) -> dict:
        """Renuncia ao credenciamento de acesso a um processo sigiloso."""
        resp = await self._request(
            "POST", f"/processo/{id_procedimento}/credenciamento/renunciar"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao renunciar credenciamento: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def cassar_credenciamento(
        self, id_procedimento: str, id_usuario: str
    ) -> dict:
        """Cassa credenciamento de acesso de um usuário a processo sigiloso."""
        resp = await self._request(
            "POST", f"/processo/{id_procedimento}/credenciamento/cassar",
            data={"usuario": id_usuario},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao cassar credenciamento: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    # ------------------------------------------------------------------
    # Andamento
    # ------------------------------------------------------------------

    async def listar_atividades(
        self, id_procedimento: str, limit: int = 50, start: int = 0
    ) -> dict:
        """Lista histórico de atividades/andamentos de um processo.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        O endpoint exige o parâmetro `procedimento` (id interno), não `protocolo`.
        """
        params: dict = {"procedimento": id_procedimento, "limit": limit, "start": start}
        resp = await self._request("GET", "/atividade/listar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar atividades: {data.get('mensagem')}")
        return self._paginated(data, "atividades", data.get("data", []), start, limit)

    async def registrar_andamento(
        self, id_procedimento: str, descricao: str
    ) -> dict:
        """Registra andamento (atividade) em um processo."""
        resp = await self._request(
            "POST", "/atividade/lancar/andamento/processo",
            data={"protocolo": id_procedimento, "descricao": descricao},
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao registrar andamento: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    # ------------------------------------------------------------------
    # Contato
    # ------------------------------------------------------------------

    async def pesquisar_contatos(self, filtro: str = "", limit: int = 50) -> dict:
        """Pesquisa contatos no SEI."""
        params: dict = {"limit": limit}
        if filtro:
            params["filter"] = filtro
        resp = await self._request("GET", "/contato/pesquisar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao pesquisar contatos: {data.get('mensagem')}")
        return {"contatos": data.get("data", []), "total": data.get("total")}

    async def criar_contato(
        self, nome: str, tipo: str = "", email: str = "", telefone: str = ""
    ) -> dict:
        """Cria novo contato no SEI.
        Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
        """
        payload: dict = {"nome": nome}
        if tipo:
            payload["tipo"] = tipo
        if email:
            payload["email"] = email
        if telefone:
            payload["telefone"] = telefone
        resp = await self._request("POST", "/contato/criar", data=payload)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao criar contato: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    # ------------------------------------------------------------------
    # Assinante — listar signatários e órgãos
    # Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
    # ------------------------------------------------------------------

    async def listar_assinantes(self) -> list[dict]:
        """Lista signatários (cargos/funções) disponíveis na unidade atual."""
        resp = await self._request("GET", "/assinante/listar")
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar assinantes: {data.get('mensagem')}")
        return data.get("data", [])

    async def listar_orgaos_assinante(self) -> list[dict]:
        """Lista órgãos disponíveis para assinatura."""
        resp = await self._request("GET", "/assinante/orgao")
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar órgãos para assinatura: {data.get('mensagem')}")
        return data.get("data", [])

    # ------------------------------------------------------------------
    # Observação de unidade
    # Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
    # ------------------------------------------------------------------

    async def criar_observacao(
        self, id_procedimento: str, descricao: str
    ) -> dict:
        """Cria observação da unidade em um processo (diferente de anotação).
        Observação é visível apenas para a unidade, anotação é post-it individual.
        """
        unidade = await self.unidade_atual()
        resp = await self._request(
            "POST", "/observacao/",
            data={"protocolo": id_procedimento, "descricao": descricao, "unidade": unidade},
        )
        data = resp.json()
        if not data.get("sucesso"):
            mensagem = data.get("mensagem")
            if "ak1_observacao" in str(mensagem):
                mensagem = (
                    "a unidade já tem uma observação neste processo; para substituí-la, "
                    "use sei_alterar_processo com o campo observacao."
                )
            raise Exception(f"Erro ao criar observação: {mensagem}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    # ------------------------------------------------------------------
    # Modelos de documento
    # Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
    # ------------------------------------------------------------------

    async def listar_grupos_modelos(self, limit: int = 50, start: int = 0) -> dict:
        """Lista grupos de modelos de documento disponíveis."""
        params: dict = {"limit": limit, "start": start}
        resp = await self._request("GET", "/protocolomodelo/grupo/listar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar grupos de modelos: {data.get('mensagem')}")
        return self._paginated(data, "grupos", data.get("data", []), start, limit)

    async def listar_modelos(
        self, id_grupo: str = "", filtro: str = "", limit: int = 50, start: int = 0
    ) -> dict:
        """Lista modelos de documento disponíveis."""
        params: dict = {"limit": limit, "start": start}
        if id_grupo:
            params["grupo"] = id_grupo
        if filtro:
            params["filter"] = filtro
        resp = await self._request("GET", "/protocolomodelo/listar", params=params)
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar modelos: {data.get('mensagem')}")
        return self._paginated(data, "modelos", data.get("data", []), start, limit)

    # ------------------------------------------------------------------
    # Marcador — histórico
    # Disponível desde mod-wssei 2.0.0 (SEI 4.0.x).
    # ------------------------------------------------------------------

    async def historico_marcador_processo(self, id_procedimento: str) -> list[dict]:
        """Lista histórico de marcadores de um processo."""
        resp = await self._request(
            "GET", f"/marcador/processo/{id_procedimento}/historico/listar"
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao listar histórico de marcadores: {data.get('mensagem')}")
        return data.get("data", [])

    # ------------------------------------------------------------------
    # Bloco de assinatura — assinar
    # ------------------------------------------------------------------

    async def assinar_bloco(
        self, id_bloco: str, login: str, senha: str,
        cargo: str, orgao: str = "", id_usuario: str = "",
    ) -> dict:
        """Assina todos os documentos de um bloco de assinatura."""
        payload = {
            "orgao": orgao or self._orgao,
            "cargo": cargo,
            "login": login,
            "senha": senha,
        }
        if id_usuario:
            payload["usuario"] = id_usuario
        resp = await self._request(
            "POST", f"/bloco/assinatura/{id_bloco}/assinar", data=payload
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao assinar bloco: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def assinar_documentos_bloco(
        self, login: str, senha: str, cargo: str,
        documentos: str, orgao: str = "", id_usuario: str = "",
    ) -> dict:
        """Assina documentos específicos (de um ou mais blocos)."""
        payload = {
            "orgao": orgao or self._orgao,
            "cargo": cargo,
            "login": login,
            "senha": senha,
            "documentos": documentos,
        }
        if id_usuario:
            payload["usuario"] = id_usuario
        resp = await self._request(
            "POST", "/bloco/assinatura/assinar/documentos", data=payload
        )
        data = resp.json()
        if not data.get("sucesso"):
            raise Exception(f"Erro ao assinar documentos: {data.get('mensagem')}")
        return data.get("data", {"mensagem": data.get("mensagem")})

    async def close(self):
        await self._client.aclose()
        if self._old_httpx is not None:
            try:
                await self._old_httpx.aclose()
            except Exception:
                pass
            self._old_httpx = None
