"""Funções puras da pesquisa de processos/documentos (`/processo/pesquisar`).

O endpoint é um proxy do Solr e devolve uma linha por documento indexado (e
também processos sem documento). O campo `documento` é `[]` quando não há
documento e um objeto quando há — o PHP codifica `array()` vazio como lista e
array associativo como objeto. Aqui a forma é normalizada para o agente não ter
de tratar os dois casos.
"""
from __future__ import annotations

import unicodedata
from typing import Any


def normalizar_texto(valor: Any) -> str:
    """Minúsculas, sem acentos e com espaços normalizados, para comparar nomes."""
    texto = unicodedata.normalize("NFKD", str(valor or ""))
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    return " ".join(texto.casefold().split())


def documento_do_item(item: dict) -> dict | None:
    """Extrai o documento do item, aceitando `[]`, `{}` ou uma lista com objeto."""
    doc = item.get("documento")
    if isinstance(doc, dict):
        return doc or None
    if isinstance(doc, list):
        for candidato in doc:
            if isinstance(candidato, dict):
                return candidato
    return None


def resumir_item(item: dict) -> dict:
    """List view de uma linha da pesquisa, com o documento em campos planos.

    `id_documento` nulo significa que a linha é de um processo (não de um
    documento). Assim o agente distingue os dois casos sem inspecionar tipos.
    """
    doc = documento_do_item(item)
    return {
        "id_processo": item.get("idProcedimento"),
        "protocolo_processo": item.get("protocoloFormatadoProcedimento"),
        "tipo_processo": item.get("nomeTipoProcedimento"),
        "unidade_geradora": item.get("siglaUnidadeGeradora"),
        "id_usuario_gerador": item.get("idUsuarioGerador"),
        "usuario_gerador": item.get("siglaUsuarioGerador"),
        "nome_usuario_gerador": item.get("nomeUsuarioGerador"),
        "data": item.get("dataGeracao"),
        "id_documento": doc.get("idDocumento") if doc else None,
        "protocolo_documento": doc.get("protocoloFormatadoDocumento") if doc else None,
        "tipo_documento": doc.get("nomeSerieDocumento") if doc else None,
        "numero_documento": doc.get("numeroDocumento") if doc else None,
        "situacao_documento": doc.get("staDocumento") if doc else None,
        "anexo": doc.get("dadosAnexo") if doc else None,
    }


def normalizar_item_bruto(item: dict) -> dict:
    """Item da wssei com `documento` sempre objeto ou null (nunca lista vazia)."""
    novo = dict(item)
    novo["documento"] = documento_do_item(item)
    return novo


def casa_usuario(item: dict, tokens: list[str]) -> bool:
    """True se a linha foi gerada por um dos usuários informados.

    Compara id, sigla e nome completo, sem diferenciar caixa/acentos. É o
    fallback para instâncias do mod-wssei sem o filtro no servidor.
    """
    alvos = {normalizar_texto(t) for t in tokens if str(t).strip()}
    if not alvos:
        return True
    campos = {
        normalizar_texto(item.get("idUsuarioGerador")),
        normalizar_texto(item.get("siglaUsuarioGerador")),
        normalizar_texto(item.get("nomeUsuarioGerador")),
    }
    return bool(alvos & campos)
