"""Codificação dos textos enviados ao wssei, no corpo e na query string.

O SEI grava em ISO-8859-1, mas o corpo chega em UTF-8 e quem converte é o
servidor. O wssei faz isso num middleware com `mb_convert_encoding($item,
'ISO-8859-1')`, sem dizer a origem: o PHP assume a codificação interna, que vem
do `default_charset` do php.ini. Com `default_charset = ISO-8859-1`, que é o que
o manual do SEI manda, origem e destino são iguais, nada é convertido, e
"Relatórios" em UTF-8 é gravado "RelatÃ³rios" (relato do TJRR, dez/2026).

Com o PHP em UTF-8 (caso da ANTAQ) a conversão acontece, e mandar ISO-8859-1 é
que estragaria o texto. Do wssei 3.0.4 em diante o middleware roda duas vezes
(no app e no grupo de rotas) e converte duas vezes. E algumas rotas ainda
convertem o campo explicitamente de UTF-8 (`_CONVERSAO_EXPLICITA`).

Então cada campo passa por N conversões UTF-8 → ISO-8859-1, e `codificar`
aplica as mesmas N codificações UTF-8 para que o texto chegue certo ao banco. O
N do middleware não se deduz da versão: `SEIClient._conversoes_do_servidor` mede.

A query string passa pelo mesmo middleware. As buscas não têm conversão
explícita nas rotas v2: os `utf8_decode` do filtro de contato, assunto e
hipótese legal no wssei 2.x estão em métodos que só a API v1 chama. A exceção
são os tipos de processo e de documento (`SEIClient._pesquisar_tipos`).
"""

import mimetypes
import re
import secrets
import unicodedata
from typing import Any, Optional
from urllib.parse import urlencode

# Pontuação fora do ISO-8859-1 que tem equivalente direto. O SEI descarta em
# alguns campos os bytes 0x80-0x9F do Windows-1252, então não dá para enviá-los.
_TIPOGRAFIA = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"',
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-",
    "\u2015": "-", "\u2212": "-", "\u2022": "-", "\u2026": "...",
    "\u2002": " ", "\u2003": " ", "\u2009": " ", "\u202f": " ",
    "\u200b": "", "\u200e": "", "\u200f": "", "\u2060": "", "\ufeff": "",
})

# Credenciais seguem como sempre foram: mudar os bytes da senha poderia virar
# recusa de login, e recusa repetida bloqueia a conta no SEI.
CAMPOS_INTOCADOS = frozenset({"login", "senha", "usuario"})

# Rotas em que o wssei converte o campo explicitamente de UTF-8, além do
# middleware (MdWsSeiServicosV2.php, conferido da 2.0.0 à 3.0.6). As seções de
# documento também, mas vão como JSON só com ASCII (\uXXXX).
_CONVERSAO_EXPLICITA = (
    (re.compile(r"^/processo/criar$"), frozenset({"especificacao", "observacoes"})),
    (re.compile(r"^/contato/criar$"), frozenset({"nome"})),
)
# O cargo das assinaturas em bloco só passou a ser convertido na 3.0.0.
_CONVERSAO_EXPLICITA_V3 = (
    (re.compile(r"^/bloco/assinatura/(\d+/assinar|assinar/documentos)$"), frozenset({"cargo"})),
)


def para_latin1(texto: str) -> bytes:
    """Texto como o SEI o grava. O que não existe em ISO-8859-1 e não tem
    equivalente vira entidade numérica, como um navegador faz ao enviar um
    formulário nesse charset."""
    texto = unicodedata.normalize("NFC", texto).translate(_TIPOGRAFIA)
    return texto.encode("iso-8859-1", "xmlcharrefreplace")


def codificar(texto: str, conversoes: int) -> bytes:
    """Bytes que chegam ao banco certos depois de `conversoes` UTF-8 → ISO-8859-1."""
    bruto = para_latin1(texto)
    for _ in range(conversoes):
        bruto = bruto.decode("iso-8859-1").encode("utf-8")
    return bruto


def precisa_codificar(data: Any) -> bool:
    """Só textos com caractere não ASCII dependem do charset do servidor."""
    return isinstance(data, dict) and any(
        isinstance(v, str) and not v.isascii()
        for k, v in data.items() if k not in CAMPOS_INTOCADOS
    )


def depende_da_versao(path: str) -> bool:
    return any(rota.match(path) for rota, _ in _CONVERSAO_EXPLICITA_V3)


def codificar_campos(
    path: str, data: dict, conversoes: int, wssei_major: Optional[int] = None,
) -> dict:
    """Troca os textos não ASCII de `data` pelos bytes que a rota espera."""
    tabelas = _CONVERSAO_EXPLICITA
    if wssei_major is None or wssei_major >= 3:
        tabelas += _CONVERSAO_EXPLICITA_V3
    explicitos = frozenset().union(*(campos for rota, campos in tabelas if rota.match(path)))
    return {
        k: codificar(v, conversoes + (k in explicitos))
        if isinstance(v, str) and not v.isascii() and k not in CAMPOS_INTOCADOS else v
        for k, v in data.items()
    }


def consulta(params: dict, conversoes: int) -> str:
    """Query string de um GET, com os textos não ASCII já codificados."""
    return urlencode({
        k: codificar(v, conversoes) if isinstance(v, str) and not v.isascii() else v
        for k, v in params.items()
    })


def formulario(data: dict) -> bytes:
    """Corpo application/x-www-form-urlencoded (aceita valores em bytes)."""
    return urlencode({k: "" if v is None else v for k, v in data.items()}).encode("ascii")


def multipart(data: dict, campo: str, nome: str, conteudo: bytes) -> tuple[bytes, str]:
    """(corpo, Content-Type) de um upload com valores em bytes já codificados.

    Montado à mão porque nem o httpx nem o FormData do navegador mandam o nome
    do arquivo em outra codificação, e o wssei o grava sem converter: vai em
    ISO-8859-1 em qualquer servidor.
    """
    limite = secrets.token_hex(16)
    corpo = bytearray()
    for k, v in data.items():
        valor = v if isinstance(v, bytes) else ("" if v is None else str(v)).encode("utf-8")
        corpo += (f'--{limite}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n').encode()
        corpo += valor + b"\r\n"
    nome = re.sub(r"[\r\n\0]", "", nome).replace('"', "%22")
    tipo = mimetypes.guess_type(nome)[0] or "application/octet-stream"
    corpo += f'--{limite}\r\nContent-Disposition: form-data; name="{campo}"; filename="'.encode()
    corpo += para_latin1(nome) + f'"\r\nContent-Type: {tipo}\r\n\r\n'.encode()
    corpo += conteudo + f"\r\n--{limite}--\r\n".encode()
    return bytes(corpo), f"multipart/form-data; boundary={limite}"
