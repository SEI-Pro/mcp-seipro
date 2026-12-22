"""alterar_processo, observação da unidade e anotação.

O POST /processo/{id}/alterar do wssei remonta o processo a partir do corpo: o
que não vai é apagado (especificação, observação da unidade, interessados).
Conferido no banco de um SEI 5.0.0 com wssei 3.0.6.
"""
import asyncio
import os
import sys
from urllib.parse import parse_qs

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
os.environ.setdefault("SEI_URL", "https://exemplo.gov.br/api/v2")

from mcp_seipro import server  # noqa: E402
from mcp_seipro.sei_client import SEIClient  # noqa: E402
from sei_simulado import SEISimulado, creds, instalar  # noqa: E402

PROCESSO = {
    "especificacao": "Especificacao &quot;A&quot;",
    "tipoProcesso": "7",
    "assuntos": [{"id": "6"}, {"id": "8"}],
    "interessados": [{"id": "31", "nome": "A"}, {"id": "32", "nome": "B"}],
    "nivelAcesso": "1",
    "hipoteseLegal": "4",
    "grauSigilo": "",
    "observacoes": [
        {"unidade": "999", "observacao": "de outra unidade"},
        {"unidade": "110", "observacao": "da minha &amp; atual"},
    ],
}


class _Servidor(SEISimulado):
    def __init__(self):
        super().__init__()
        self.processo = dict(PROCESSO)
        self.posts: dict[str, dict[str, str]] = {}
        self.mensagem_observacao = None
        self.responder = self._responder

    def _responder(self, caminho, request):
        if caminho.startswith("/processo/consultar/"):
            return httpx.Response(200, json={"sucesso": True, "data": self.processo}, request=request)
        if request.method != "POST":
            return None
        self.posts[caminho] = {
            k: v[0] for k, v in parse_qs(request.content.decode(), keep_blank_values=True).items()
        }
        if caminho == "/observacao/" and self.mensagem_observacao:
            return httpx.Response(
                200, json={"sucesso": False, "mensagem": self.mensagem_observacao}, request=request
            )
        return httpx.Response(200, json={"sucesso": True, "data": {}}, request=request)


@pytest.fixture
def sei(monkeypatch):
    sim = _Servidor()
    instalar(monkeypatch, sim)
    return sim


def _rodar(metodo, *a, **kw):
    async def _go():
        return await getattr(SEIClient(**creds()), metodo)(*a, **kw)
    return asyncio.run(_go())


def test_mudar_so_o_nivel_de_acesso_preserva_o_resto(sei):
    _rodar("alterar_processo", "5", nivel_acesso="1")
    enviado = sei.posts["/processo/5/alterar"]
    assert enviado["observacao"] == "da minha & atual"
    assert enviado["especificacao"] == 'Especificacao "A"'
    assert enviado["interessados"] == "31,32"
    assert enviado["assuntos"] == "6,8"
    assert enviado["idHipoteseLegal"] == "4"


def test_unidade_sem_observacao_nao_herda_a_de_outra(sei):
    sei.processo["observacoes"] = [PROCESSO["observacoes"][0]]
    _rodar("alterar_processo", "5", nivel_acesso="1")
    assert sei.posts["/processo/5/alterar"]["observacao"] == ""


def test_processo_sem_observacao_nao_gasta_login(sei):
    sei.processo["observacoes"] = []
    _rodar("alterar_processo", "5", nivel_acesso="1")
    assert sei.logins == 1


def test_observacao_informada_substitui(sei):
    _rodar("alterar_processo", "5", observacao="nova")
    assert sei.posts["/processo/5/alterar"]["observacao"] == "nova"


def test_tool_nao_apaga_campos_nao_informados(sei, monkeypatch):
    """A tool recebe "" nos campos omitidos; "" não pode virar apagamento."""
    cliente = SEIClient(**creds())
    monkeypatch.setattr(server, "_get_client", lambda ctx: cliente)

    async def _resolver(client, processo):
        return "5"
    monkeypatch.setattr(server, "_resolver_processo", _resolver)
    asyncio.run(server.sei_alterar_processo("5", especificacao="outra"))
    enviado = sei.posts["/processo/5/alterar"]
    assert enviado["especificacao"] == "outra"
    assert enviado["nivelAcesso"] == "1"
    assert enviado["idHipoteseLegal"] == "4"
    assert enviado["observacao"] == "da minha & atual"


def test_criar_observacao_envia_a_unidade_atual(sei):
    _rodar("criar_observacao", "5", "texto")
    assert sei.posts["/observacao/"] == {"protocolo": "5", "descricao": "texto", "unidade": "110"}


def test_criar_observacao_quando_ja_existe_explica_o_caminho(sei):
    sei.mensagem_observacao = "Duplicate entry &#039;110-5&#039; for key &#039;observacao.ak1_observacao&#039;"
    with pytest.raises(Exception, match="sei_alterar_processo"):
        _rodar("criar_observacao", "5", "texto")


@pytest.mark.parametrize("entrada,enviada", [
    ({}, "N"), ({"prioridade": "S"}, "S"), ({"prioridade": "s"}, "S"),
    ({"prioridade": "N"}, "N"), ({"prioridade": "1"}, "N"), ({"prioridade": ""}, "N"),
])
def test_prioridade_da_anotacao(sei, entrada, enviada):
    _rodar("criar_anotacao", "5", "x", **entrada)
    assert sei.posts["/anotacao/"]["prioridade"] == enviada


def test_prioridade_desconhecida_e_recusada(sei):
    with pytest.raises(ValueError):
        _rodar("criar_anotacao", "5", "x", prioridade="alta")
    assert "/anotacao/" not in sei.posts
