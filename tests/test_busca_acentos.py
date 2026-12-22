"""Buscas GET com acento em servidor SEI com PHP em ISO-8859-1.

O middleware do wssei converte a query string como converte o corpo (ver
test_charset_escrita.py). Os tipos de processo e de documento são a exceção: o
wssei compara o filtro no PHP, supondo UTF-8, e a partir da 3.0.5 nome acentuado
de tipo de processo nunca casa. Conferido num SEI 5.0.0 com wssei 3.0.2 e 3.0.6,
e no código do wssei 2.0.0 a 3.0.6.
"""
import asyncio
import os
import re
import sys
from urllib.parse import unquote_to_bytes

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
os.environ.setdefault("SEI_URL", "https://exemplo.gov.br/api/v2")

from mcp_seipro.sei_client import SEIClient  # noqa: E402
from sei_simulado import SEISimulado, creds, instalar  # noqa: E402

SONDA = "/serie/externo/pesquisar"
TIPOS = ["Ouvidoria: Solicitação", "Solicita&ccedil;&atilde;o de Cópia", "Ofício", "Memorando"]


def _parametros(request) -> dict[str, bytes]:
    pares = (p.partition(b"=") for p in request.url.query.split(b"&") if p)
    return {k.decode(): unquote_to_bytes(v.replace(b"+", b" ")) for k, _, v in pares}


def _converter(bruto: bytes, vezes: int) -> bytes:
    for _ in range(vezes):
        bruto = bruto.decode("utf-8", "replace").encode("iso-8859-1", "replace")
    return bruto


class _Servidor(SEISimulado):
    def __init__(self, conversoes: int):
        super().__init__()
        self.n = conversoes
        self.recebido: dict[str, dict[str, str]] = {}
        self.sonda_status = 200
        self.responder = self._responder

    def _responder(self, caminho, request):
        if request.method != "GET":
            return None

        def ok(data, total=None):
            corpo = {"sucesso": True, "data": data, "total": len(data or []) if total is None else total}
            return httpx.Response(200, json=corpo, request=request)

        bruto = _parametros(request)
        texto = {k: _converter(v, self.n).decode("iso-8859-1") for k, v in bruto.items()}
        if caminho == SONDA and texto.get("limit") == "1":
            if self.sonda_status != 200:
                return httpx.Response(self.sonda_status, content=b"erro", request=request)
            return ok([{"id": "1", "nome": "Informação"}] if texto["filter"] == "ação" else None)
        self.recebido[caminho] = texto
        if caminho in ("/processo/tipo/listar", "/documento/tipo/pesquisar"):
            return ok([{"id": str(i), "nome": n} for i, n in enumerate(TIPOS)])
        return ok([])


@pytest.fixture(params=[0, 1, 2], ids=["php-iso", "php-utf8", "php-utf8-3.0.4+"])
def sei(request, monkeypatch):
    sim = _Servidor(request.param)
    instalar(monkeypatch, sim)
    return sim


def _rodar(metodo, *a, **kw):
    async def _go():
        return await getattr(SEIClient(**creds()), metodo)(*a, **kw)
    return asyncio.run(_go())


@pytest.mark.parametrize("metodo,rota,campo", [
    ("pesquisar_tipos_conferencia", "/documento/tipoconferencia/pesquisar", "filter"),
    ("pesquisar_tipos_documento_externo", SONDA, "filter"),
    ("pesquisar_unidades", "/unidade/pesquisar", "filter"),
    ("pesquisar_outras_unidades", "/unidade/outras/pesquisar", "filter"),
    ("pesquisar_textos_padrao", "/unidade/textopadrao/interno/pesquisar", "filter"),
    ("pesquisar_usuarios", "/usuario/pesquisar", "palavrachave"),
    ("pesquisar_hipoteses_legais", "/hipoteseLegal/pesquisar", "filter"),
    ("pesquisar_marcadores", "/marcador/pesquisar", "filter"),
    ("listar_grupos_acompanhamento", "/grupoacompanhamento/listar", "filter"),
    ("pesquisar_blocos_internos", "/bloco/interno/pesquisar", "filter"),
    ("pesquisar_blocos_assinatura", "/bloco/assinatura/pesquisar", "filter"),
    ("pesquisar_assuntos", "/processo/assunto/pesquisar", "filter"),
    ("pesquisar_contatos", "/contato/pesquisar", "filter"),
])
def test_filtro_chega_com_acentos(sei, metodo, rota, campo):
    _rodar(metodo, filtro="ação à Conceição")
    assert sei.recebido[rota][campo] == "ação à Conceição"


def test_pesquisa_solr_com_acentos(sei):
    _rodar("pesquisar_processos", palavras_chave="licitação", descricao="revisão")
    recebido = sei.recebido["/processo/pesquisar"]
    assert (recebido["palavrasChave"], recebido["descricao"]) == ("licitação", "revisão")


def test_sem_acento_nao_sonda(sei):
    _rodar("pesquisar_contatos", filtro="maria")
    assert SONDA not in sei.chamadas
    assert sei.recebido["/contato/pesquisar"]["filter"] == "maria"


@pytest.mark.parametrize("status", [500])
def test_sonda_indeterminada_mantem_o_envio_em_utf8(monkeypatch, status):
    """Sem saber o charset, a busca segue como antes: UTF-8, que a ANTAQ entende."""
    sim = _Servidor(1)
    sim.sonda_status = status
    instalar(monkeypatch, sim)
    _rodar("pesquisar_contatos", filtro="Conceição")
    assert sim.recebido["/contato/pesquisar"]["filter"] == "Conceição"


@pytest.mark.parametrize("metodo,rota", [
    ("pesquisar_tipos_processo", "/processo/tipo/listar"),
    ("pesquisar_tipos_documento", "/documento/tipo/pesquisar"),
])
def test_tipos_com_acento_sao_filtrados_no_cliente(sei, metodo, rota):
    r = _rodar(metodo, filtro="SOLICITAÇÃO")
    assert [t["id"] for t in r["tipos"]] == ["0", "1"]
    assert r["total_itens"] == 2
    assert not {"filter", "start", "limit"} & set(sei.recebido[rota])


def test_tipos_filtrados_no_cliente_respeitam_start_e_limit(sei):
    # no wssei destas rotas, start é a posição do primeiro item, contada de 1
    r = _rodar("pesquisar_tipos_processo", filtro="çã", start=2, limit=1)
    assert [t["id"] for t in r["tipos"]] == ["1"]
    assert r["total_itens"] == 2


@pytest.mark.parametrize("metodo,rota", [
    ("pesquisar_tipos_processo", "/processo/tipo/listar"),
    ("pesquisar_tipos_documento", "/documento/tipo/pesquisar"),
])
def test_tipos_sem_acento_continuam_filtrados_no_sei(sei, metodo, rota):
    _rodar(metodo, filtro="memo")
    assert sei.recebido[rota]["filter"] == "memo"
