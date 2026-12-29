"""Anuência única para documentos restritos, dada na tela de login OAuth.

A caixa vale para a sessão OAuth inteira (vai selada no token, o refresh a
preserva) e só para restritos: sigiloso segue pedindo confirmação a cada
leitura. SEI_PERMITIR_RESTRITOS (instalação local) cobre os dois níveis.
"""
import asyncio
import json
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
os.environ.setdefault("JWT_SECRET", "x" * 48)

import mcp.server.auth.middleware.auth_context as auth_context  # noqa: E402
from mcp.server.auth.provider import AccessToken  # noqa: E402

import mcp_seipro.auth as auth  # noqa: E402
import mcp_seipro.server as srv  # noqa: E402
from mcp_seipro import access_control as ac  # noqa: E402
from mcp_seipro.sei_client import SEIClient  # noqa: E402
from sei_simulado import SENHA_CERTA, creds  # noqa: E402
from test_login_confere_senha import (  # noqa: E402,F401
    SENHA_ERRADA, _app, _estado, _pendente, sei,
)

ALVO = {"tipo": "documento", "id": "1", "tipo_documento": "I"}


@pytest.fixture(autouse=True)
def _sem_env(monkeypatch):
    monkeypatch.delenv("SEI_PERMITIR_RESTRITOS", raising=False)


def _logar(marcada, senha=SENHA_CERTA):
    dados = {**creds(senha, "fulano"), "session": _pendente()}
    if marcada:
        dados["anuencia_restritos"] = "true"
    return _app().post("/login", data=dados)


def _tokens(marcada):
    """Login pelo formulário + troca do código, como o cliente OAuth faz."""
    antes = set(auth._auth_codes)
    assert _logar(marcada).status_code == 200
    code = next(k for k in auth._auth_codes if k not in antes and k.startswith("code:"))[5:]
    prov = auth.SEIProOAuthProvider()

    async def trocar():
        cli = await prov.get_client(auth._auth_codes[f"code:{code}"]["client_id"])
        ac_code = await prov.load_authorization_code(cli, code)
        return prov, cli, await prov.exchange_authorization_code(cli, ac_code)
    return asyncio.run(trocar())


def _checkbox(html):
    return re.search(r'<input[^>]*name="anuencia_restritos"[^>]*>', html).group(0)


# ------------------------------------------------------------------ login/token

def test_caixa_comeca_desmarcada():
    html = _app().get("/login", params={"session": _pendente()}).text
    assert "checked" not in _checkbox(html)
    assert "{anuencia" not in html


def test_senha_errada_devolve_a_caixa_como_estava(sei):  # noqa: F811
    assert "checked" in _checkbox(_logar(True, SENHA_ERRADA).text)
    assert "checked" not in _checkbox(_logar(False, SENHA_ERRADA).text)


@pytest.mark.parametrize("marcada", [True, False])
def test_escolha_vai_no_token_e_sobrevive_ao_refresh(sei, marcada):  # noqa: F811
    prov, cli, tok = _tokens(marcada)
    assert auth.get_anuencia_from_token(tok.access_token) is marcada

    async def renovar():
        rt = await prov.load_refresh_token(cli, tok.refresh_token)
        return await prov.exchange_refresh_token(cli, rt, [])
    novo = asyncio.run(renovar())
    assert auth.get_anuencia_from_token(novo.access_token) is marcada
    # Fora das credenciais: esse dict vira kwargs do SEIClient.
    assert "anuencia_restritos" not in auth.get_sei_credentials_from_token(novo.access_token)


def test_token_sem_o_campo_nao_tem_anuencia():
    antigo = auth._selar({"typ": "access", "sei": {"sei_usuario": "x"}, "sid": "s",
                          "exp": 9e12}, "token", "s2.")
    assert auth.get_sessao_from_token(antigo)
    assert auth.get_anuencia_from_token(antigo) is False
    assert auth.get_anuencia_from_token("lixo") is False


# ------------------------------------------------------------------ gate

class _Cli:
    def __init__(self, nivel):
        self.nivel = nivel

    async def consultar_documento_interno(self, _):
        return {"nivelAcesso": self.nivel, "hipoteseLegal": "63"}


def _gate(nivel, confirmou=False):
    return asyncio.run(srv._aplicar_gate_documento(None, _Cli(nivel), "1", "I", confirmou))


def _usar_token(monkeypatch, token):
    monkeypatch.setattr(srv, "_http_mode", True)
    monkeypatch.setattr(auth_context, "get_access_token",
                        lambda: AccessToken(token=token, client_id="c", scopes=[]))


def test_gate_segue_a_anuencia_da_sessao_de_cada_chamada(sei, monkeypatch):  # noqa: F811
    com, sem = _tokens(True)[2].access_token, _tokens(False)[2].access_token
    _usar_token(monkeypatch, com)
    acao, aviso, _ = _gate("1")
    assert acao == "liberar" and aviso["hipotese_legal"] == "63"
    assert _gate("2")[0] == "bloquear", "sigiloso não entra na anuência do login"
    assert _gate("2", confirmou=True)[0] == "liberar"
    assert _gate("0") == ("liberar", None, "")
    _usar_token(monkeypatch, sem)
    assert _gate("1")[0] == "bloquear"


def test_modo_local_so_libera_pela_variavel(monkeypatch):
    monkeypatch.setattr(srv, "_http_mode", False)
    assert _gate("1")[0] == "bloquear"
    monkeypatch.setenv("SEI_PERMITIR_RESTRITOS", "true")
    assert _gate("1")[0] == _gate("2")[0] == "liberar"


# ------------------------------------------------------------------ textos

def test_aviso_autorizado_nao_manda_pedir_consentimento():
    aviso = ac.construir_disclaimer_acompanhante("1", "63", ALVO, autorizado=True)
    texto = json.dumps(aviso, ensure_ascii=False).lower()
    for termo in ("consentimento expresso", "autorização explícita", "atenção, modelo"):
        assert termo not in texto
    md = ac.prefixar_markdown(aviso, "corpo")
    cabecalho, corpo = md.split("\n\n", 1)
    assert corpo == "corpo" and "\n" not in cabecalho
    assert "Restrito" in cabecalho and "63" in cabecalho
    assert ac.prefixar_texto(aviso, "corpo").count("\n") == 2
    assert "Riscos" not in ac.envelopar_html(aviso, "<p>corpo</p>")


class _SEIHipoteses(SEIClient):
    """Só a rota de hipóteses legais, contando as requisições."""

    def __init__(self, falha=False):
        self._cache, self._cache_ttl, self.pedidos, self.falha = {}, 3600.0, 0, falha

    async def _request(self, metodo, rota, **k):
        self.pedidos += 1
        if self.falha:
            raise RuntimeError("SEI fora")
        dados = [{"id": 63, "nome": "Documento preparatório"},
                 {"id": "84", "nome": "Documento preparatório\t(S)"}]
        return type("R", (), {"json": lambda _: {"sucesso": True, "data": dados}})()


def test_codigo_da_hipotese_vira_nome():
    """/processo/consultar devolve só o id da hipótese; documento já traz o nome."""
    async def rodar():
        cli = _SEIHipoteses()
        assert await srv._nome_hipotese(cli, "63") == "Documento preparatório"
        assert await srv._nome_hipotese(cli, "84") == "Documento preparatório (S)"
        assert cli.pedidos == 1, "a lista é cacheada"
        assert await srv._nome_hipotese(cli, "999") == "999", "desconhecido fica o código"
        assert await srv._nome_hipotese(cli, "Informação pessoal") == "Informação pessoal"
        assert await srv._nome_hipotese(cli, None) is None
        assert cli.pedidos == 1
        assert await srv._nome_hipotese(_SEIHipoteses(falha=True), "63") == "63"
    asyncio.run(rodar())


def test_bloqueio_de_restrito_conta_que_ha_anuencia_unica():
    dica = " ".join(ac.construir_aviso_bloqueio("1", None, ALVO)["como_liberar"])
    assert "tela de login" in dica
    dica = " ".join(ac.construir_aviso_bloqueio("2", None, ALVO)["como_liberar"])
    assert "tela de login" not in dica


def test_extensao_local_oferece_a_opcao_desligada():
    raiz = os.path.join(os.path.dirname(__file__), "..")
    with open(os.path.join(raiz, "manifest.json"), encoding="utf-8") as f:
        m = json.load(f)
    assert m["server"]["mcp_config"]["env"]["SEI_PERMITIR_RESTRITOS"] == \
        "${user_config.sei_permitir_restritos}"
    assert m["user_config"]["sei_permitir_restritos"]["default"] is False
