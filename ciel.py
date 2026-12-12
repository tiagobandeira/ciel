#!/usr/bin/env python
"""
ciel.py — Ponto de entrada unificado do Ciel.

Detecta automaticamente se o Textual está instalado e abre a TUI ou a CLI.
Flags explícitas sempre têm prioridade.

Uso:
    python ciel.py              # TUI se disponível, senão CLI
    python ciel.py --tui        # força TUI (erro se Textual não instalado)
    python ciel.py --cli        # força CLI
    python ciel.py --agent dev_helper
    python ciel.py --perfil local --model gemma3:1b
    python ciel.py --perfil nuvem
    python ciel.py --modo build
    python ciel.py --safe
    python ciel.py --list-agents
    python ciel.py --connect                # configura provider de nuvem (sem Ollama)
    python ciel.py --reset-password         # nova senha do web (pede confirmação)
    python ciel.py --reset-password --sim   # idem, sem confirmação (automação)

    python ciel.py bot          # Modo Bot WhatsApp (terminal fica aberto com logs)
    python ciel.py bot --safe
    python ciel.py bot --model gemma4:cloud
    python ciel.py bot --agent dev_helper
    python ciel.py bot --no-bridge     # não sobe o bridge (você roda node bridge.js)
"""

import sys
import argparse


# ── parser de argumentos ──────────────────────────────────────────────────────
# Apenas --tui/--cli são próprios deste arquivo. Todos os outros são
# repassados ao entrypoint escolhido via sys.argv, sem re-parsear.

def _parse_mode() -> tuple[str, list[str]]:
    """
    Retorna (modo, argv_restante).
    modo: "auto" | "tui" | "cli" | "bot"
    """
    # subcomando "bot" tem prioridade — `python ciel.py bot [flags]`
    if len(sys.argv) > 1 and sys.argv[1] == "bot":
        return "bot", sys.argv[2:]

    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--tui",  action="store_true", default=False)
    parser.add_argument("--cli",  action="store_true", default=False)
    known, rest = parser.parse_known_args()

    if known.tui and known.cli:
        print("ciel: --tui e --cli são mutuamente exclusivos.", file=sys.stderr)
        sys.exit(1)

    if known.tui:
        return "tui", rest
    if known.cli:
        return "cli", rest
    return "auto", rest


def _has_textual() -> bool:
    try:
        import textual  # noqa: F401
        return True
    except ImportError:
        return False


# ── launchers ─────────────────────────────────────────────────────────────────

def _launch_tui(extra_argv: list[str]) -> None:
    """Inicia a TUI. Passa argumentos restantes como configuração inicial."""
    try:
        from textual.app import App  # noqa: F401
    except ImportError:
        print(
            "ciel: Textual não encontrado.\n"
            "  Instale com:  pip install textual\n"
            "  Ou use:       python ciel.py --cli",
            file=sys.stderr,
        )
        sys.exit(1)

    # Parseia os args que a TUI aceita
    p = argparse.ArgumentParser(prog="ciel --tui", add_help=True)
    p.add_argument("--agent",  default="general",      metavar="NOME")
    p.add_argument("--model",  default="",             metavar="MODELO")
    p.add_argument("--perfil", choices=["local", "nuvem", "cloud", "build"], default="nuvem",
                   help="perfil de modelo da sessão: local | nuvem (default: nuvem)")
    p.add_argument("--modo", choices=["chat", "build"], default="chat",
                   help="modo da sessão: chat | build")
    p.add_argument("--safe",   action="store_true",    default=False)
    args = p.parse_args(extra_argv)

    if args.modo == "build":
        args.perfil = "nuvem"

    from ciel_tui import CielTUI
    app = CielTUI(
        initial_agent=args.agent,
        initial_model=args.model,
        initial_perfil=args.perfil,
        initial_modo=args.modo,
        safe_mode=args.safe,
    )
    app.run()


def _launch_cli(extra_argv: list[str]) -> None:
    """Inicia a CLI. Reconstrói sys.argv com os args restantes."""
    sys.argv = ["cli.py"] + extra_argv
    from cli import main
    main()


def _launch_bot(extra_argv: list[str]) -> None:
    """Inicia o Modo Bot WhatsApp. Terminal fica aberto com logs em tempo real."""
    sys.argv = ["bot.py"] + extra_argv
    from bot import main
    main()


# ── main ──────────────────────────────────────────────────────────────────────

def _wants_build_mode(argv: list[str]) -> bool:
    for index, token in enumerate(argv):
        if token == "--modo" and index + 1 < len(argv):
            return argv[index + 1] == "build"
        if token.startswith("--modo="):
            return token.split("=", 1)[1] == "build"
    return False


def main() -> None:
    argv = sys.argv[1:]

    # Reset de senha não abre TUI nem CLI: é comando de nível de sistema e
    # roda antes de qualquer launcher (não depende de Textual/agente/model).
    if "--reset-password" in argv:
        from auth.cli import main as reset_main
        sys.exit(reset_main([a for a in argv if a != "--reset-password"]))

    mode, rest = _parse_mode()

    if mode == "bot":
        _launch_bot(rest)
    elif mode == "tui":
        _launch_tui(rest)
    elif mode == "cli":
        _launch_cli(rest)
    else:  # auto
        # `--connect` é onboarding de nuvem: roda na CLI, sem depender da TUI
        # nem de modelo local.
        cli_only = "--connect" in rest or "--task" in rest or "--list-agents" in rest
        if _has_textual() and not _wants_build_mode(rest) and not cli_only:
            _launch_tui(rest)
        else:
            _launch_cli(rest)


if __name__ == "__main__":
    main()