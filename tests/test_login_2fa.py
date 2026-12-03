"""2FA obrigatória no SIP: o wssei não abre a sessão e responde 302 para /sip/login.php.

Caso real (TJRR, dez/2026; pengovbr/mod-wssei#89). A senha passou em
SipWS::autenticarCompleto e a recusa vem depois, ao abrir a sessão do SEI. O MCP
tem de dizer isso com clareza — antes caía no genérico "tente de novo em alguns
minutos" — e não pode contar como senha recusada no limite de tentativas.
"""
import asyncio
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
os.environ.setdefault("JWT_SECRET", "x" * 48)

import mcp_seipro.auth as auth  # noqa: E402
from mcp_seipro.browser_transport import BrowserClient  # noqa: E402
from mcp_seipro.limite_login import LIMITE  # noqa: E402
from mcp_seipro.sei_client import (  # noqa: E402
    SEIClient, SEILoginBarradoNoSip, _redirecionamento_ao_sip,
)
from mcp_seipro.server import _classificar_erro  # noqa: E402
from mcp_seipro.sessao_cache import CACHE  # noqa: E402
from sei_simulado import MSG_2FA, SENHA_CERTA, SEISimulado, creds, instalar  # noqa: E402
from test_login_confere_senha import _codigos, _pendente, _post  # noqa: E402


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
    sim.exige_2fa = True
    instalar(monkeypatch, sim)
    return sim


def test_autenticar_levanta_erro_de_2fa_com_a_mensagem_do_sip(sei):
    with pytest.raises(SEILoginBarradoNoSip) as e:
        asyncio.run(SEIClient(**creds()).autenticar())
    assert e.value.exige_2fa
    assert e.value.mensagem_sip == MSG_2FA  # ISO-8859-1 decodificado, com acentos
    assert "dois fatores" in str(e.value) and "não foi recusada" in str(e.value)
    assert sei.logins == 1


def test_login_mostra_2fa_sem_emitir_codigo_e_sem_contar_recusa(sei):
    sid = _pendente()
    for _ in range(LIMITE.max_falhas + 1):
        r = _post(sid, SENHA_CERTA)
        assert r.status_code == 403, r.text
    assert "dois fatores" in r.text
    assert "O SEI recusou o login" not in r.text
    assert "tente de novo em alguns minutos" not in r.text.lower()
    assert not _codigos()
    assert f"pending:{sid}" in auth._auth_codes
    # senha certa não entra no limite: nenhuma das tentativas virou 429
    assert sei.logins == LIMITE.max_falhas + 1


def test_2fa_ligada_depois_do_token_aparece_na_tool(sei):
    sei.exige_2fa = False
    cli = SEIClient(**creds())

    async def cenario():
        await cli.versao()
        sei.exige_2fa = True  # o wssei refaz o login a cada requisição
        await cli.versao()

    with pytest.raises(SEILoginBarradoNoSip):
        asyncio.run(cenario())


def test_redirecionamento_que_nao_e_do_sip_nao_e_confundido():
    req = httpx.Request("POST", "https://x.gov.br/api/v2/autenticar")
    outro = httpx.Response(302, headers={"location": "https://x.gov.br/outra"}, request=req)
    assert _redirecionamento_ao_sip(outro) is None
    normal = httpx.Response(200, json={"sucesso": True}, request=req)
    assert _redirecionamento_ao_sip(normal) is None
    sem_msg = httpx.Response(302, headers={"location": "/sip/login.php?sigla_sistema=SEI"},
                             request=req)
    assert _redirecionamento_ao_sip(sem_msg) == ""
    utf8 = httpx.Response(302, headers={"location": "/sip/login.php?msg=autentica%C3%A7%C3%A3o"},
                          request=req)
    assert _redirecionamento_ao_sip(utf8) == "autenticação"


def test_mensagem_generica_quando_o_sip_nao_fala_em_2fa():
    e = SEILoginBarradoNoSip("Usuário sem permissão.")
    assert not e.exige_2fa
    assert "tela de login do SIP" in str(e)
    assert _classificar_erro(str(e))["erro_origem"] == "sei_sessao"


def test_classificacao_do_erro_de_2fa():
    c = _classificar_erro(str(SEILoginBarradoNoSip(MSG_2FA)))
    assert c["erro_origem"] == "sei_2fa"


def test_browser_devolve_302_quando_o_fetch_seguiu_redirecionamento():
    destino = "https://sei.exemplo.gov.br/sip/login.php?msg=O%20sistema%20SEI%20requer%20o%20uso%20da%20autentica%E7%E3o%20em%20dois%20fatores."
    resp = BrowserClient._build_response(
        "POST", "https://sei.exemplo.gov.br/api/v2/autenticar",
        {"status": 200, "headers": {}, "b64": "", "redirected": True, "url": destino},
    )
    assert resp.status_code == 302
    assert _redirecionamento_ao_sip(resp) == MSG_2FA
