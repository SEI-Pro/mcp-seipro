"""Endereço que não é a API do wssei: erro claro, sem "tente de novo" e sem contar como senha errada.

Casos reais (dez/2026, log de produção):
  - tela de login do SIP colada como URL do SEI (`sei.al.gov.br/sip/login.php`):
    200 com página em ISO-8859-1 → o `resp.json()` estourava com UnicodeDecodeError
    e o /login mostrava "erro inesperado (UnicodeDecodeError)... tente de novo";
  - caminho do wssei bloqueado no servidor do órgão (403 HTML "administrative
    rules"): caía em SEICredencialRecusada e contava como senha errada;
  - URLs que com certeza não são a API (…/autenticar, `;siglaorgao:`, .php de
    página, link em markdown) — agora recusadas antes de a senha sair do MCP.
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
os.environ.setdefault("JWT_SECRET", "x" * 48)

import mcp_seipro.auth as auth  # noqa: E402
from mcp_seipro.limite_login import LIMITE  # noqa: E402
from mcp_seipro.seguranca import erro_formato_url_wssei  # noqa: E402
from mcp_seipro.sei_client import SEIClient, SEIRespostaNaoWssei  # noqa: E402
from mcp_seipro.server import _classificar_erro  # noqa: E402
from mcp_seipro.sessao_cache import CACHE  # noqa: E402
from sei_simulado import SENHA_CERTA, URL, SEISimulado, creds, instalar  # noqa: E402
from test_login_confere_senha import _app, _codigos, _pendente, _post  # noqa: E402

PAGINA_SIP = (
    '<!DOCTYPE html>\n<html lang="pt-br"><head><title>Sistema de Permiss\xf5es</title>'
    "</head><body>Usu\xe1rio</body></html>"
).encode("iso-8859-1")
PAGINA_403 = b"<html><body><h1>403 Forbidden</h1> Request forbidden by administrative rules. </body></html>"


@pytest.fixture(autouse=True)
def _estado(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "x" * 48)
    for d in (auth._clients, auth._auth_codes, auth._sessoes_revogadas, auth._refresh_usados):
        d.clear()
    LIMITE.limpar()
    CACHE.limpar()

    async def url_ok(url):
        return None
    monkeypatch.setattr(auth, "validar_url_sei", url_ok)
    yield
    LIMITE.limpar()
    CACHE.limpar()


@pytest.fixture
def sei(monkeypatch):
    sim = SEISimulado()
    instalar(monkeypatch, sim)
    return sim


def _login(sid, url):
    return _app().post("/login", data={**creds(SENHA_CERTA), "sei_url": url, "session": sid})


# ------------------------------------------------------- resposta que não é JSON

def test_pagina_iso_8859_1_vira_erro_de_endereco_e_nao_unicode(sei):
    sei.autenticar_html = (200, PAGINA_SIP)
    with pytest.raises(SEIRespostaNaoWssei) as e:
        asyncio.run(SEIClient(**creds()).autenticar())
    assert "Sistema de Permissões" in str(e.value)
    assert "/sei/modulos/wssei/controlador_ws.php/api/v2" in str(e.value)


def test_login_mostra_a_pagina_recebida_sem_mandar_tentar_de_novo(sei):
    sei.autenticar_html = (200, PAGINA_SIP)
    sid = _pendente()
    r = _post(sid, SENHA_CERTA)
    assert r.status_code == 400, r.text
    assert "não respondeu como a API do módulo wssei" in r.text
    assert "Sistema de Permissões" in r.text
    assert "UnicodeDecodeError" not in r.text
    assert "tente de novo em alguns minutos" not in r.text.lower()
    assert not _codigos()
    assert f"pending:{sid}" in auth._auth_codes


def test_403_html_sem_cloudflare_nao_conta_como_senha_errada(sei):
    sei.autenticar_html = (403, PAGINA_403)
    sid = _pendente()
    for _ in range(LIMITE.max_falhas + 1):
        r = _post(sid, SENHA_CERTA)
        assert r.status_code == 400, r.text
    assert "O SEI recusou o login" not in r.text
    assert "senha não chegou a ser conferida" in r.text
    assert sei.logins == LIMITE.max_falhas + 1  # nunca virou 429


def test_403_json_do_wssei_continua_sendo_recusa(sei):
    sei.autenticar_status = 403
    sid = _pendente()
    r = _post(sid, SENHA_CERTA)
    assert r.status_code == 400
    assert "O SEI recusou o login: Acesso negado!" in r.text


def test_classificacao_nas_tools():
    e = SEIRespostaNaoWssei(200, URL + "/autenticar", "text/html", "Sistema de Permissões")
    assert _classificar_erro(str(e))["erro_origem"] == "sei_endereco"


# --------------------------------------------------- formato, antes da senha sair

@pytest.mark.parametrize("url", [
    "https://sei.al.gov.br/sip/login.php",
    "https://sei.ibama.gov.br/controlador_externo.php?acao=usuario_externo_logar",
    "https://sei.sistemas.ro.gov.br/sei/ws/SeiWS.php",
    "https://sei.ebserh.gov.br/sei/modulos/mod-wssei/controlador_ws.php/api/v2;siglaorgao: Hucam",
    "https://sei.portovelho.ro.gov.br/sei/modulos/wssei/controlador_ws.php/api/v2] (https://x)",
    "https://apigateway.exemplo.com.br/sei/1.0%20?apikey=abc",
    "https://sei.unir.br",
    "https://sei.unir.br/sei/",
])
def test_formato_recusado_sem_tocar_no_sei(sei, url):
    sid = _pendente()
    r = _login(sid, url)
    assert r.status_code == 400, r.text
    assert sei.chamadas == []  # a senha não saiu do MCP
    assert f"pending:{sid}" in auth._auth_codes


@pytest.mark.parametrize("url, sugerida", [
    (URL + "/autenticar", URL),
    (URL + "/autenticar/", URL),
    (URL.rsplit("/api/v2", 1)[0], URL),
])
def test_correcao_certa_volta_preenchida(sei, url, sugerida):
    r = _login(_pendente(), url)
    assert r.status_code == 400
    assert f'value="{sugerida}"' in r.text
    assert sei.chamadas == []


def test_palpite_nao_e_preenchido():
    msg, sugerida = erro_formato_url_wssei("https://sip.unir.br/sip/login.php")
    assert sugerida is None  # o host da API é outro (sei.unir.br): só no texto
    assert "https://sip.unir.br/sei/modulos/wssei/controlador_ws.php/api/v2" in msg


@pytest.mark.parametrize("url", [
    URL,
    URL + "/",
    "https://sei.ebserh.gov.br/sei/modulos/mod-wssei/controlador_ws.php/api/v2",
    "https://apigateway.exemplo.com.br/apiman-gateway/governoeletronico/sei/1.0?apikey=abc",
    "https://wssei.orgao.gov.br",  # API na raiz de host próprio
])
def test_enderecos_validos_passam(url):
    assert erro_formato_url_wssei(url) is None
