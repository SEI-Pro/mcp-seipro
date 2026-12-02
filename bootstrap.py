#!/usr/bin/env python3
"""
Bootstrap para o MCP SEI Pro (Desktop Extension).

Na primeira execucao, cria um venv em ~/.mcp-seipropro/.venv e instala
as dependencias. Quando o .mcpb e atualizado para outra versao, reinstala o
pacote no mesmo venv. Nas demais execucoes, apenas executa o servidor.

Este script usa apenas a stdlib do Python.
"""

import os
import platform
import subprocess
import sys
from pathlib import Path

VENV_HOME = Path.home() / ".mcp-seipropro"
VENV_DIR = VENV_HOME / ".venv"
IS_WINDOWS = platform.system() == "Windows"
PYTHON = VENV_DIR / "Scripts" / "python.exe" if IS_WINDOWS else VENV_DIR / "bin" / "python"
MCP_SEIPRO = VENV_DIR / "Scripts" / "mcp-seipro.exe" if IS_WINDOWS else VENV_DIR / "bin" / "mcp-seipro"
SRC_DIR = Path(__file__).resolve().parent
# Versao instalada no venv. Sem este registro, quem atualizava o .mcpb
# continuava rodando o pacote da primeira instalacao.
VERSAO_INSTALADA = VENV_HOME / "versao-instalada"


def versao_do_pacote():
    """Versao do pyproject.toml que acompanha este .mcpb ("" se nao der para ler)."""
    try:
        import tomllib

        with open(SRC_DIR / "pyproject.toml", "rb") as f:
            return str(tomllib.load(f)["project"]["version"])
    except Exception:
        return ""


def instalar(versao):
    subprocess.run(
        [str(PYTHON), "-m", "pip", "install", "--quiet", "--upgrade", str(SRC_DIR)],
        check=True,
    )
    VERSAO_INSTALADA.write_text(versao, encoding="utf-8")


def setup(versao):
    """Cria venv e instala o pacote na primeira execucao."""
    print("SEI Pro: configurando ambiente (primeira execucao)...", file=sys.stderr)
    VENV_HOME.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [sys.executable, "-m", "venv", str(VENV_DIR)],
        check=True,
    )
    instalar(versao)
    print("SEI Pro: ambiente configurado.", file=sys.stderr)


def versao_registrada():
    try:
        return VERSAO_INSTALADA.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def main():
    versao = versao_do_pacote()
    if not MCP_SEIPRO.exists():
        setup(versao)
    elif versao and versao != versao_registrada():
        print(f"SEI Pro: atualizando para a versao {versao}...", file=sys.stderr)
        instalar(versao)

    if IS_WINDOWS:
        # No Windows, os.execv cria um processo novo e mata o atual.
        # O cliente MCP monitora o PID original e fecha ao detectar a saída.
        # subprocess.call mantém o processo-pai vivo enquanto o filho roda.
        sys.exit(subprocess.call([str(MCP_SEIPRO)]))
    else:
        os.execv(str(MCP_SEIPRO), [str(MCP_SEIPRO)])


if __name__ == "__main__":
    main()
