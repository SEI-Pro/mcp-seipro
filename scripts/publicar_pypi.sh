#!/usr/bin/env bash
# Publica no PyPI o wheel e o sdist da versão do pyproject.toml, já gerados em dist/.
#
#   uv build --out-dir dist && scripts/publicar_pypi.sh
#
# O token não fica no repositório nem no histórico do shell: vem do Keychain do macOS
# (serviço "pypi-mcp-seipro", conta "__token__") e passa ao uv só pelo ambiente deste
# processo. Para gravar ou trocar o token, com ele na área de transferência:
#   printf 'add-generic-password -U -s pypi-mcp-seipro -a __token__ -w %s\n' "$(pbpaste)" | security -i
set -euo pipefail
cd "$(dirname "$0")/.."

versao="$(python3 -c 'import tomllib;print(tomllib.load(open("pyproject.toml","rb"))["project"]["version"])')"
shopt -s nullglob
arquivos=(dist/mcp_seipro-"$versao"-py3-none-any.whl dist/mcp_seipro-"$versao".tar.gz)
if [ "${#arquivos[@]}" -ne 2 ] || [ ! -f "${arquivos[0]}" ] || [ ! -f "${arquivos[1]}" ]; then
  echo "ERRO: faltam os pacotes da versão $versao em dist/ (rode: uv build --out-dir dist)" >&2
  exit 1
fi

UV_PUBLISH_TOKEN="$(security find-generic-password -s pypi-mcp-seipro -a __token__ -w)" || {
  echo "ERRO: token do PyPI não encontrado no Keychain (serviço pypi-mcp-seipro)" >&2
  exit 1
}
export UV_PUBLISH_TOKEN
echo "Publicando mcp-seipro $versao no PyPI..."
uv publish "${arquivos[@]}"
