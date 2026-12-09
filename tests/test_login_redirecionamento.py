"""Endereço do SEI que redireciona: o /login diz para onde e não manda "tentar de novo".

Caso real (SEI-MG, dez/2026): `https://sei.mg.gov.br/...` responde 301 para
`https://www.sei.mg.gov.br/...`. O cliente não segue redirecionamento (a senha iria
a um host não validado), e o /login mostrava "o SEI respondeu HTTP 301 ao login...
Tente de novo em alguns minutos": usuários repetiram o login 17 vezes em três dias
e entenderam que o erro era do servidor do MCP.
"""
import asyncio
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
os.environ.setdefault("JWT_SECRET", "x" * 48)

import mcp_seipro.auth as auth  # noqa: E402
from mcp_seipro.limite_login import LIMITE  # noqa: E402
from mcp_seipro.sei_client import (  # noqa: E402
    SEIClient, SEIEnderecoRedirecionado, _endereco_redirecionado,
)
from mcp_seipro.server import _classificar_erro  # noqa: E402
from mcp_seipro.sessao_cache import CACHE  # noqa: E402
from sei_simulado import SENHA_CERTA, URL, SEISimulado, creds, instalar  # noqa: E402
from test_login_confere_senha import _app, _codigos, _pendente, _post  # noqa: E402

URL_WWW = URL.replace("https://sei.", "https://www.sei.")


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
    sim.redirecionar = (301, URL_WWW + "/autenticar")
    instalar(monkeypatch, sim)
    return sim


def test_autenticar_levanta_erro_com_o_endereco_sugerido(sei):
    with pytest.raises(SEIEnderecoRedirecionado) as e:
        asyncio.run(SEIClient(**creds()).autenticar())
    assert e.value.status == 301
    assert e.value.sugestao == URL_WWW
    assert URL_WWW in str(e.value)
    assert sei.logins == 1  # não seguiu o redirecionamento


def test_login_troca_o_campo_pelo_endereco_novo_sem_emitir_codigo(sei):
    sid = _pendente()
    r = _post(sid, SENHA_CERTA)
    assert r.status_code == 400, r.text
    assert f'value="{URL_WWW}"' in r.text
    assert "HTTP 301" in r.text and "redireciona" in r.text
    assert "tente de novo em alguns minutos" not in r.text.lower()
    assert not _codigos()
    assert f"pending:{sid}" in auth._auth_codes

    # Reenviado com o endereço sugerido, o login passa na mesma sessão.
    sei.redirecionar = None
    r = _app().post("/login", data={**creds(), "sei_url": URL_WWW, "session": sid})
    assert r.status_code == 200, r.text
    assert len(_codigos()) == 1


def test_redirecionamento_nao_conta_como_senha_recusada(sei):
    sid = _pendente()
    for _ in range(LIMITE.max_falhas + 1):
        assert _post(sid, SENHA_CERTA).status_code == 400
    assert sei.logins == LIMITE.max_falhas + 1  # nunca virou 429


def test_destino_em_outro_site_e_mostrado_mas_nao_preenchido(sei):
    sei.redirecionar = (302, "https://outro.exemplo.com/api/v2/autenticar")
    sid = _pendente()
    r = _post(sid, SENHA_CERTA)
    assert r.status_code == 400
    assert "https://outro.exemplo.com/api/v2/autenticar" in r.text
    assert f'value="{URL}"' in r.text  # o campo continua com o que o usuário digitou
    assert "TI do órgão" in r.text


def _resp(status, location, url=URL + "/autenticar"):
    req = httpx.Request("POST", url)
    headers = {"location": location} if location is not None else {}
    return httpx.Response(status, headers=headers, request=req)


def test_regras_da_sugestao():
    assert _endereco_redirecionado(_resp(200, None)) is None
    # Location relativo, mesmo host: sugere
    e = _endereco_redirecionado(_resp(308, "/outro/api/v2/autenticar"))
    assert e.sugestao == "https://sei.exemplo.gov.br/outro/api/v2"
    # http no destino: não sugere (o /login exige https)
    e = _endereco_redirecionado(_resp(301, "http://sei.exemplo.gov.br/api/v2/autenticar"))
    assert e.sugestao is None
    # destino que não é o /autenticar (ex.: página inicial): não sugere
    e = _endereco_redirecionado(_resp(302, "https://www.sei.exemplo.gov.br/"))
    assert e.sugestao is None and e.destino == "https://www.sei.exemplo.gov.br/"
    # sem Location
    e = _endereco_redirecionado(_resp(301, None))
    assert e.sugestao is None and e.destino == ""
    # o caminho inverso (www → sem www) também é o mesmo site
    e = _endereco_redirecionado(_resp(301, URL + "/autenticar", url=URL_WWW + "/autenticar"))
    assert e.sugestao == URL
    # sufixo de nome que não é subdomínio não conta como mesmo site
    e = _endereco_redirecionado(_resp(301, "https://xsei.exemplo.gov.br/api/v2/autenticar"))
    assert e.sugestao is None


def test_classificacao_nas_tools():
    e = SEIEnderecoRedirecionado(301, URL_WWW + "/autenticar", URL_WWW)
    assert _classificar_erro(str(e))["erro_origem"] == "sei_endereco"
