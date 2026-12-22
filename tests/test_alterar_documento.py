"""sei_alterar_documento_interno e _externo.

Os POST /documento/{interno,externo}/{id}/alterar do wssei remontam o documento
a partir do corpo: o que não vai é apagado, e o externo sem tipo é recusado
("Tipo do documento não informado"). Conferido no banco de um SEI 5.0.0 com
wssei 3.0.6.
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

# Forma do /documento/.../consultar: textos com escape de HTML.
INTERNO = {
    "idSerie": "290",
    "numero": "",
    "idTipoConferencia": "",
    "nivelAcesso": "1",
    "idHipoteseLegal": "4",
    "grauSigilo": "",
    "descricao": "Minuta &quot;A&quot; &lt;1&gt; &amp;amp;",
    "dataElaboracao": "10/12/2026",
    "observacao": "da minha &amp; unidade",
    "assuntos": [{"id": "6"}, {"id": "8"}],
    "interessados": [{"id": "31"}, {"id": "32"}],
    "destinatarios": [{"id": "41"}],
    "observacoesUnidades": [{"id": "9", "descricao": "de outra"}],
}
EXTERNO = {
    **INTERNO,
    "idSerie": "349",
    "numero": "N-7 &amp; 8",
    "idTipoConferencia": "2",
    "remetente": {"id": "51", "nome": "R"},
}


class _Servidor(SEISimulado):
    def __init__(self):
        super().__init__()
        self.documentos = {"interno": dict(INTERNO), "externo": dict(EXTERNO)}
        self.recusar_consulta = False
        self.posts: dict[str, dict[str, str]] = {}
        self.corpos: dict[str, bytes] = {}
        self.responder = self._responder

    def _responder(self, caminho, request):
        for tipo, doc in self.documentos.items():
            if caminho == f"/documento/{tipo}/consultar/5":
                corpo = (
                    {"sucesso": False, "mensagem": "Acesso negado"}
                    if self.recusar_consulta else {"sucesso": True, "data": doc}
                )
                return httpx.Response(200, json=corpo, request=request)
        if request.method != "POST" or not caminho.startswith("/documento/"):
            return None
        self.corpos[caminho] = request.content
        if "urlencoded" in request.headers.get("content-type", ""):
            self.posts[caminho] = {
                k: v[0] for k, v in parse_qs(request.content.decode(), keep_blank_values=True).items()
            }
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


@pytest.mark.parametrize("tipo", ["interno", "externo"])
def test_mudar_so_o_nivel_preserva_o_resto(sei, tipo):
    _rodar(f"alterar_documento_{tipo}", "5", nivel_acesso="1")
    enviado = sei.posts[f"/documento/{tipo}/5/alterar"]
    assert enviado["descricao"] == 'Minuta "A" <1> &amp;'  # um só nível de escape
    assert enviado["observacao"] == "da minha & unidade"
    assert enviado["assuntos"] == "6,8"
    assert enviado["interessados"] == "31,32"
    assert enviado["destinatarios"] == "41"
    assert enviado["nivelAcesso"] == "1"
    assert enviado["idHipoteseLegal"] == "4"


def test_externo_reenvia_o_que_identifica_o_documento(sei):
    _rodar("alterar_documento_externo", "5", descricao="nova")
    enviado = sei.posts["/documento/externo/5/alterar"]
    assert enviado["descricao"] == "nova"
    assert enviado["idSerie"] == "349"
    assert enviado["numero"] == "N-7 & 8"
    assert enviado["dataElaboracao"] == "10/12/2026"
    assert enviado["idTipoConferencia"] == "2"
    assert enviado["remetente"] == "51"
    assert enviado["nivelAcesso"] == "1"


def test_substituir_o_arquivo_tambem_reenvia_os_metadados(sei):
    _rodar("alterar_documento_externo", "5", arquivo_bytes=b"%PDF", nome_arquivo="a.pdf")
    corpo = sei.corpos["/documento/externo/5/alterar"]
    for campo, valor in [("idSerie", b"349"), ("assuntos", b"6,8"), ("remetente", b"51")]:
        assert f'name="{campo}"'.encode() + b"\r\n\r\n" + valor + b"\r\n" in corpo


def test_tornar_publico_nao_leva_a_hipotese_antiga(sei):
    _rodar("alterar_documento_interno", "5", nivel_acesso="0")
    enviado = sei.posts["/documento/interno/5/alterar"]
    assert enviado["nivelAcesso"] == "0"
    assert enviado["idHipoteseLegal"] == ""
    assert enviado["descricao"]


def test_campos_vazios_no_sei_continuam_vazios(sei):
    sei.documentos["interno"].update(
        descricao="", observacao=None, assuntos=[], interessados=[], destinatarios=[],
    )
    _rodar("alterar_documento_interno", "5", nivel_acesso="1")
    enviado = sei.posts["/documento/interno/5/alterar"]
    for campo in ("descricao", "observacao", "assuntos", "interessados", "destinatarios"):
        assert enviado[campo] == ""


@pytest.mark.parametrize("tipo", ["interno", "externo"])
def test_sem_conseguir_ler_o_documento_nada_e_gravado(sei, tipo):
    sei.recusar_consulta = True
    with pytest.raises(Exception, match="Acesso negado"):
        _rodar(f"alterar_documento_{tipo}", "5", nivel_acesso="1")
    assert sei.corpos == {}


@pytest.mark.parametrize("tipo", ["interno", "externo"])
def test_tool_com_campos_omitidos_preserva(sei, monkeypatch, tipo):
    cliente = SEIClient(**creds())
    monkeypatch.setattr(server, "_get_client", lambda ctx: cliente)
    asyncio.run(getattr(server, f"sei_alterar_documento_{tipo}")("5", nivel_acesso="1"))
    enviado = sei.posts[f"/documento/{tipo}/5/alterar"]
    assert enviado["descricao"] and enviado["observacao"]
