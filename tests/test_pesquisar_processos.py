"""Pesquisa de processos/documentos: paginação, filtro por usuário e list view.

O endpoint /processo/pesquisar é um proxy do Solr: `start` é OFFSET, não
página. O cliente mandava `pagina` como `start`, então pagina=1 voltava a
mesma lista deslocada em uma linha (relato TJRR, dez/2026). O mesmo endpoint
não tem filtro por usuário gerador; a tela web filtra no core (`id_usu_ger`).
Aqui testamos a paginação corrigida, o filtro no servidor quando o módulo tem
o patch, o fallback no cliente e a normalização da saída.
"""
import asyncio
import json
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import mcp_seipro.server as srv  # noqa: E402
from mcp_seipro.pesquisa import normalizar_item_bruto, resumir_item  # noqa: E402
from mcp_seipro.sei_client import SEIClient  # noqa: E402
from sei_simulado import SENHA_CERTA, SEISimulado, creds, instalar  # noqa: E402


@pytest.fixture
def sei(monkeypatch):
    sim = SEISimulado()
    instalar(monkeypatch, sim)
    return sim


def _cliente():
    return SEIClient(**creds(SENHA_CERTA))


def _item(*, uid="123", sigla="f3012351", nome="Fulano de Tal", doc=True, n=1):
    item = {
        "idProcedimento": "999",
        "idTipoProcedimento": "10",
        "nomeTipoProcedimento": "Processo Administrativo",
        "siglaUnidadeGeradora": "CGJ-ASJUR",
        "idUnidadeGeradora": "Coordenação de Assuntos Jurídicos",
        "protocoloFormatadoProcedimento": "12345.000001/2026-00",
        "idUsuarioGerador": uid,
        "nomeUsuarioGerador": nome,
        "siglaUsuarioGerador": sigla,
        "dataGeracao": "01/11/2026",
        "documento": [],
    }
    if doc:
        item["documento"] = {
            "idDocumento": f"300000{n}",
            "idSerieDocumento": "5",
            "nomeSerieDocumento": "Despacho",
            "protocoloFormatadoDocumento": f"12345.00000{n}/2026-00",
            "numeroDocumento": f"300000{n}",
            "staDocumento": "I",
            "dtaGeracao": "01/11/2026",
            "dadosAnexo": None,
        }
    return item


def _json(resp, *, total, itens):
    return httpx.Response(
        200, json={"sucesso": True, "data": itens, "total": total}, request=resp
    )


class _Ctx:
    def __init__(self, cli):
        self.request_context = type("R", (), {"lifespan_context": {"sei": cli}})()


class _FakeClient:
    """Só o necessário para exercitar a montagem da resposta da tool."""

    def __init__(self, resultado):
        self.resultado = resultado
        self.chamadas = []

    async def pesquisar_processos_filtrado_usuarios(self, **kwargs):
        self.chamadas.append(kwargs)
        return self.resultado


# ---------------------------------------------------------------------------
# Paginação: `start` é offset no Solr
# ---------------------------------------------------------------------------


def test_pagina_vira_offset_multiplicado_pelo_limit(sei):
    def responder(caminho, req):
        if caminho == "/processo/pesquisar":
            return _json(req, total=1000, itens=[])
        return None

    sei.responder = responder
    cli = _cliente()

    r = asyncio.run(cli.pesquisar_processos(limit=50, pagina=2))

    params = dict(sei.parametros[-1][1])
    assert params["start"] == "100", params
    assert params["limit"] == "50", params
    assert r["pagina_atual"] == 2
    assert r["total_itens"] == 1000
    assert r["tem_proxima"] is True


def test_ultima_pagina_nao_anuncia_proxima_mesmo_com_pagina_cheia(sei):
    def responder(caminho, req):
        if caminho == "/processo/pesquisar":
            # 100 no total; a página 1 (offset 50) vem com 50 itens.
            return _json(req, total=100, itens=[_item(n=i) for i in range(50)])
        return None

    sei.responder = responder
    cli = _cliente()

    r = asyncio.run(cli.pesquisar_processos(limit=50, pagina=1))

    assert r["tem_proxima"] is False


# ---------------------------------------------------------------------------
# Normalização / list view
# ---------------------------------------------------------------------------


def test_documento_vazio_vira_null_e_campos_ficam_planos():
    r = resumir_item(_item(doc=False))

    assert r["id_processo"] == "999"
    assert r["protocolo_processo"] == "12345.000001/2026-00"
    assert r["usuario_gerador"] == "f3012351"
    assert r["id_documento"] is None
    assert r["protocolo_documento"] is None
    assert r["tipo_documento"] is None


def test_documento_presente_mantem_os_dados_do_documento():
    r = resumir_item(_item(doc=True, n=7))

    assert r["id_documento"] == "3000007"
    assert r["protocolo_documento"] == "12345.000007/2026-00"
    assert r["tipo_documento"] == "Despacho"
    assert r["situacao_documento"] == "I"


def test_modo_bruto_normaliza_documento_vazio_sem_trocar_o_resto():
    bruto = normalizar_item_bruto(_item(doc=False))

    assert bruto["documento"] is None
    assert bruto["siglaUsuarioGerador"] == "f3012351"


# ---------------------------------------------------------------------------
# Filtro por usuário gerador
# ---------------------------------------------------------------------------


def test_filtro_no_cliente_quando_modulo_nao_tem_o_patch(sei):
    itens = [
        _item(uid="1", sigla="f3012351", doc=True, n=1),
        _item(uid="2", sigla="outro", doc=True, n=2),
        _item(uid="1", sigla="f3012351", doc=True, n=3),
    ]

    def responder(caminho, req):
        if caminho != "/processo/pesquisar":
            return None
        if req.url.params.get("idUsuarioGerador1") == "-1":
            # sonda: módulo sem patch ignora o filtro e devolve o total bruto
            return _json(req, total=len(itens), itens=[])
        return _json(req, total=len(itens), itens=itens)

    sei.responder = responder
    cli = _cliente()

    r = asyncio.run(
        cli.pesquisar_processos_filtrado_usuarios(
            usuarios=["f3012351"], pagina=0, limit=10,
        )
    )

    assert [i["idUsuarioGerador"] for i in r["processos"]] == ["1", "1"]
    assert r["total_itens"] == 2
    assert r["tem_proxima"] is False
    assert r["filtro_usuarios_geradores"]["fonte"] == "cliente"
    # a busca normal não levou o parâmetro que o módulo não conhece
    busca = [p for c, p in sei.parametros if c == "/processo/pesquisar"][-1]
    assert "idUsuarioGerador1" not in busca


def test_filtro_no_servidor_quando_modulo_tem_o_patch(sei):
    itens = [_item(uid="123", sigla="f3012351", doc=True, n=1)]

    def responder(caminho, req):
        if caminho == "/usuario/pesquisar":
            return httpx.Response(
                200,
                json={"sucesso": True, "data": [
                    {"id_usuario": "123", "sigla": "Fulano de Tal (f3012351)",
                     "nome": "Fulano de Tal"},
                ]},
                request=req,
            )
        if caminho != "/processo/pesquisar":
            return None
        p = req.url.params
        if p.get("idUsuarioGerador1") == "-1":
            return _json(req, total=0, itens=[])
        assert p.get("idUsuarioGerador1") == "123", p
        return _json(req, total=1, itens=itens)

    sei.responder = responder
    cli = _cliente()

    r = asyncio.run(
        cli.pesquisar_processos_filtrado_usuarios(
            usuarios=["f3012351"], pagina=0, limit=10,
        )
    )

    assert r["filtro_usuarios_geradores"]["fonte"] == "servidor"
    assert r["filtro_usuarios_geradores"]["ids"] == ["123"]
    assert r["total_itens"] == 1
    assert any(
        c == "/usuario/pesquisar" and p.get("palavrachave") == "f3012351"
        for c, p in sei.parametros
    )


def test_ids_de_usuario_gerador_sao_normalizados_para_inteiro(sei):
    def responder(caminho, req):
        if caminho == "/processo/pesquisar":
            return _json(req, total=0, itens=[])
        return None

    sei.responder = responder
    cli = _cliente()

    asyncio.run(
        cli.pesquisar_processos(limit=10, ids_usuarios_geradores=["0123"])
    )

    params = dict(sei.parametros[-1][1])
    assert params["idUsuarioGerador1"] == "123", params


def test_id_de_usuario_gerador_nao_numerico_e_recusado(sei):
    cli = _cliente()

    with pytest.raises(ValueError):
        asyncio.run(
            cli.pesquisar_processos(
                limit=10, ids_usuarios_geradores=["123 OR *:*"]
            )
        )


def test_contagem_por_usuario_no_servidor(sei):
    def responder(caminho, req):
        if caminho == "/usuario/pesquisar":
            return httpx.Response(
                200,
                json={"sucesso": True, "data": [
                    {"id_usuario": "123", "sigla": "Fulano de Tal (f3012351)",
                     "nome": "Fulano de Tal"},
                ]},
                request=req,
            )
        if caminho != "/processo/pesquisar":
            return None
        p = req.url.params
        if p.get("idUsuarioGerador1") == "-1":
            return _json(req, total=0, itens=[])
        total = 24 if p.get("idUsuarioGerador1") == "123" else 7
        return _json(req, total=total, itens=[])

    sei.responder = responder
    cli = _cliente()

    r = asyncio.run(
        cli.pesquisar_processos_filtrado_usuarios(
            usuarios=["f3012351", "456"], pagina=0, limit=50, apenas_contar=True,
        )
    )

    assert r["total"] == 31
    assert r["totais"] == [
        {"usuario": "f3012351", "id_usuario": "123", "quantidade": 24},
        {"usuario": "456", "id_usuario": "456", "quantidade": 7},
    ]


# ---------------------------------------------------------------------------
# /usuario/pesquisar: o módulo lê `palavrachave`, não `filter`
# ---------------------------------------------------------------------------


def test_pesquisar_usuarios_envia_palavrachave(sei):
    cli = _cliente()

    asyncio.run(cli.pesquisar_usuarios(filtro="fulano"))

    params = dict(sei.parametros[-1][1])
    assert params["palavrachave"] == "fulano"
    assert "filter" not in params


# ---------------------------------------------------------------------------
# Tool: validação, list view e modo contagem
# ---------------------------------------------------------------------------


def test_tool_limita_a_tres_usuarios_geradores():
    cli = _FakeClient({})
    res = asyncio.run(
        srv.sei_pesquisar_processos(
            usuarios_geradores="a,b,c,d", ctx=_Ctx(cli),
        )
    )

    assert "no máximo 3" in json.loads(res)["error"]
    assert cli.chamadas == []


def test_tool_recusa_limit_grande_antes_de_estourar_o_sei():
    cli = _FakeClient({})
    res = asyncio.run(
        srv.sei_pesquisar_processos(limit=15000, ctx=_Ctx(cli)),
    )

    assert "1000" in json.loads(res)["error"]
    assert cli.chamadas == []


def test_tool_aplica_list_view_por_padrao():
    resultado = {
        "processos": [_item(doc=False), _item(doc=True, n=2)],
        "pagina_atual": 0,
        "itens_pagina": 2,
        "total_itens": 2,
        "tem_proxima": False,
        "filtro_usuarios_geradores": {
            "informado": ["f3012351"], "fonte": "cliente",
            "consultas": 1, "truncado": False,
        },
    }
    cli = _FakeClient(resultado)

    res = asyncio.run(
        srv.sei_pesquisar_processos(
            usuarios_geradores="f3012351", ctx=_Ctx(cli),
        )
    )
    data = json.loads(res)

    assert data["processos"][0]["id_documento"] is None
    assert data["processos"][1]["id_documento"] == "3000002"
    assert data["avisos"]


def test_tool_resumido_false_devolve_o_item_bruto_normalizado():
    resultado = {
        "processos": [_item(doc=False)],
        "pagina_atual": 0,
        "itens_pagina": 1,
        "total_itens": 1,
        "tem_proxima": False,
    }
    cli = _FakeClient(resultado)

    res = asyncio.run(
        srv.sei_pesquisar_processos(
            resumido=False, ctx=_Ctx(cli),
        )
    )
    data = json.loads(res)

    assert data["processos"][0]["documento"] is None
    assert data["processos"][0]["siglaUsuarioGerador"] == "f3012351"


def test_tool_apenas_contar_repassa_os_totais():
    resultado = {
        "totais": [{"usuario": "f3012351", "id_usuario": "123", "quantidade": 24}],
        "total": 24,
        "fonte": "servidor",
        "consultas": 1,
        "truncado": False,
    }
    cli = _FakeClient(resultado)

    res = asyncio.run(
        srv.sei_pesquisar_processos(
            usuarios_geradores="f3012351", apenas_contar=True, ctx=_Ctx(cli),
        )
    )

    assert json.loads(res)["total"] == 24


# ---------------------------------------------------------------------------
# Erro do wssei sem mensagem (relato: {"error": ""})
# ---------------------------------------------------------------------------


def test_erro_sem_mensagem_do_wssei_nao_vira_none(sei):
    def responder(caminho, req):
        if caminho == "/processo/pesquisar":
            return httpx.Response(200, json={"error": ""}, request=req)
        return None

    sei.responder = responder
    cli = _cliente()

    with pytest.raises(Exception) as e:
        asyncio.run(cli.pesquisar_processos(limit=10))

    msg = str(e.value)
    assert "HTTP 200" in msg
    assert "None" not in msg
