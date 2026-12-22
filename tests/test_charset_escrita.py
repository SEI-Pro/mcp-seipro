"""Acentos nas rotas de escrita (relato do TJRR, dez/2026: "RelatÃ³rios").

O servidor simulado faz com o corpo o mesmo que o wssei: N conversões UTF-8 →
ISO-8859-1 no middleware (0 com o PHP em ISO-8859-1, que é o padrão do SEI; 1 com
o PHP em UTF-8, como na ANTAQ; 2 com PHP em UTF-8 e wssei 3.0.4+) e mais uma nas
rotas de conversão explícita. O que importa é o texto que chega ao "banco".
Comportamento conferido num SEI 5.0.0 real com wssei 3.0.2 e 3.0.6.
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

from mcp_seipro import charset_sei  # noqa: E402
from mcp_seipro.browser_transport import BrowserClient  # noqa: E402
from mcp_seipro.sei_client import SEIClient  # noqa: E402
from sei_simulado import SEISimulado, creds, instalar  # noqa: E402

SONDA = "/serie/externo/pesquisar"
TEXTO = "Relatórios às ½ – “ação”"
GRAVADO = 'Relatórios às ½ - "ação"'


def _converter(bruto: bytes, vezes: int) -> bytes:
    for _ in range(vezes):
        bruto = bruto.decode("utf-8", "replace").encode("iso-8859-1", "replace")
    return bruto


class _Servidor(SEISimulado):
    def __init__(self, conversoes: int, wssei: str = "3.0.6"):
        super().__init__()
        self.n, self.wssei = conversoes, wssei
        self.banco: dict[str, dict[str, str]] = {}
        self.sonda_status = 200
        self.responder = self._responder

    def _responder(self, caminho, request):
        def ok(data):
            return httpx.Response(200, json={"sucesso": True, "data": data}, request=request)

        if caminho == SONDA:
            if self.sonda_status != 200:
                return httpx.Response(self.sonda_status, content=b"erro", request=request)
            filtro = re.search(rb"filter=([^&]*)", request.url.query).group(1)
            achou = _converter(unquote_to_bytes(filtro), self.n) == "ação".encode("latin-1")
            return ok([{"id": "1", "nome": "Informação"}] if achou else None)
        if caminho == "/versao":
            return ok({"sei": "5.0.4", "wssei": self.wssei})
        if caminho.startswith("/processo/consultar/"):
            return ok({"especificacao": "Relatórios &quot;A&quot; &amp; B", "nivelAcesso": "0"})
        if request.method != "POST":
            return None
        explicitos = set()
        if caminho == "/processo/criar":
            explicitos = {"especificacao", "observacoes"}
        elif caminho == "/contato/criar":
            explicitos = {"nome"}
        elif re.search(r"/assinar(/documentos)?$", caminho) and "bloco" in caminho:
            explicitos = {"cargo"} if self.wssei[0] == "3" else set()
        self.banco[caminho] = {
            k: _converter(v, self.n + (k in explicitos)).decode("iso-8859-1")
            for k, v in _campos(request).items()
        }
        return ok({"id": "1"})


def _campos(request) -> dict[str, bytes]:
    tipo = request.headers["content-type"]
    if tipo.startswith("application/x-www-form-urlencoded"):
        pares = (p.partition(b"=") for p in request.content.split(b"&") if p)
        return {k.decode(): unquote_to_bytes(v.replace(b"+", b" ")) for k, _, v in pares}
    limite = b"--" + tipo.split("boundary=")[1].encode()
    campos = {}
    for parte in request.content.split(limite)[1:-1]:
        cab, _, valor = parte.strip(b"\r\n").partition(b"\r\n\r\n")
        nome = re.search(rb' name="([^"]*)"', cab).group(1).decode()
        arq = re.search(rb'filename="([^"]*)"', cab)
        if arq:
            campos["_arquivo"] = valor
            # o nome do arquivo não passa pelo middleware: vai cru ao banco
            campos["_nome_cru"] = arq.group(1)
        else:
            campos[nome] = valor
    return campos


@pytest.fixture(params=[0, 1, 2], ids=["php-iso", "php-utf8", "php-utf8-3.0.4+"])
def sei(request, monkeypatch):
    sim = _Servidor(request.param)
    instalar(monkeypatch, sim)
    return sim


def _rodar(metodo, *a, **kw):
    async def _go():
        return await getattr(SEIClient(**creds()), metodo)(*a, **kw)
    return asyncio.run(_go())


@pytest.mark.parametrize("metodo,args,rota,campo", [
    ("criar_anotacao", ("5", TEXTO), "/anotacao/", "descricao"),
    ("registrar_andamento", ("5", TEXTO), "/atividade/lancar/andamento/processo", "descricao"),
    ("marcar_processo", ("5", "1", TEXTO), "/marcador/processo/5/marcar", "texto"),
    ("sobrestar_processo", ("5", TEXTO), "/processo/5/sobrestar/processo", "motivo"),
    ("criar_processo", ("1", TEXTO), "/processo/criar", "especificacao"),
    ("criar_contato", (TEXTO,), "/contato/criar", "nome"),
    # o wssei lê `anotacao`; com `descricao` respondia sucesso e gravava NULL
    ("anotar_processo_bloco_interno", ("9", "5", TEXTO), "/bloco/interno/anotacao/cadastrar", "anotacao"),
    ("alterar_anotacao_bloco_interno", ("9", "5", TEXTO), "/bloco/interno/anotacao/alterar", "anotacao"),
    ("anotar_documento_bloco_assinatura", ("9", "5", TEXTO), "/bloco/assinatura/anotacao/cadastrar", "anotacao"),
    ("alterar_anotacao_bloco_assinatura", ("9", "5", TEXTO), "/bloco/assinatura/anotacao/alterar", "anotacao"),
])
def test_texto_chega_ao_banco_com_acentos(sei, metodo, args, rota, campo):
    _rodar(metodo, *args)
    assert sei.banco[rota][campo] == GRAVADO


@pytest.mark.parametrize("wssei", ["2.2.1", "3.0.6"])
def test_cargo_nas_assinaturas(sei, wssei):
    sei.wssei = wssei
    kw = dict(login="fulano", senha="s", cargo="Técnico em Regulação")
    _rodar("assinar_documento", "7", **kw)
    _rodar("assinar_bloco", "9", **kw)
    _rodar("assinar_documentos_bloco", documentos="7", **kw)
    for rota in ("/documento/assinar", "/bloco/assinatura/9/assinar",
                 "/bloco/assinatura/assinar/documentos"):
        assert sei.banco[rota]["cargo"] == "Técnico em Regulação"


def test_upload_descricao_e_nome_do_arquivo(sei):
    _rodar("criar_documento_externo", "5", "1", descricao=TEXTO,
           arquivo_bytes=b"%PDF\r\n\xff\x00", nome_arquivo="relatório.pdf")
    reg = sei.banco["/documento/5/externo/criar"]
    assert reg["descricao"] == GRAVADO
    if sei.n == 0:  # sem conversão, o "banco" guarda os bytes recebidos
        assert reg["_nome_cru"] == "relatório.pdf"
        assert reg["_arquivo"] == "%PDF\r\n\xff\x00"


def test_alterar_processo_preserva_a_especificacao_relida(sei):
    """Mudar só o nível de acesso reenvia a especificação, que vem escapada."""
    _rodar("alterar_processo", "5", nivel_acesso="0")
    assert sei.banco["/processo/5/alterar"]["especificacao"] == 'Relatórios "A" & B'


def test_sonda_roda_uma_vez_e_so_com_acento(sei):
    async def _go():
        cli = SEIClient(**creds())
        await cli.criar_anotacao("5", "sem acento")
        assert SONDA not in sei.chamadas
        await cli.criar_anotacao("5", "ação")
        antes = sei.chamadas.count(SONDA)
        await cli.criar_anotacao("5", "ação de novo")
        assert sei.chamadas.count(SONDA) == antes == sei.n + 1
    asyncio.run(_go())


def test_sonda_indisponivel_usa_o_padrao_do_sei(monkeypatch):
    sim = _Servidor(0)
    sim.sonda_status = 500
    instalar(monkeypatch, sim)
    _rodar("criar_anotacao", "5", TEXTO)
    assert sim.banco["/anotacao/"]["descricao"] == GRAVADO


def test_credenciais_nao_mudam_de_bytes():
    dados = {"senha": "çã", "login": "joão", "usuario": "é", "cargo": "Técnico"}
    r = charset_sei.codificar_campos("/documento/assinar", dados, 0)
    assert (r["senha"], r["login"], r["usuario"]) == ("çã", "joão", "é")
    assert r["cargo"] == b"T\xe9cnico"


def test_fora_do_iso8859():
    assert charset_sei.para_latin1("a\u0303 \U0001F600 €") == b"\xe3 &#128512; &#8364;"


def test_browser_transport_envia_os_bytes_sem_alterar():
    import base64

    enviados = []

    class _Pagina:
        async def evaluate(self, _js, args):
            enviados.append(args)
            return {"status": 200, "headers": {}, "b64": ""}

    async def _go():
        cli = BrowserClient("https://sei.exemplo.gov.br/sei/x")
        cli._ready, cli._page = True, _Pagina()
        await cli.request("POST", "https://x/a", content=b"a=\xe7\x00", headers={"Content-Type": "t"})
        await cli.request("POST", "https://x/a", data={"a": "ç"})
        await cli.request("GET", "https://x/a")
    asyncio.run(_go())
    assert base64.b64decode(enviados[0][3]) == b"a=\xe7\x00"
    assert enviados[0][2]["Content-Type"] == "t"
    assert base64.b64decode(enviados[1][3]) == b"a=%C3%A7"
    assert enviados[2][3] is None
