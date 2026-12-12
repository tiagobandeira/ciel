"""
environment.py — Verificação de ambiente do Ciel.

Chamado pela CLI depois que `llm/runtime.py` decidiu o perfil efetivo. O
runtime já resolveu o fallback (Ollama → provider de nuvem); aqui ficam só os
avisos e o caso legado de chamada direta, sem resolução.

Uso:
    from environment import check_environment
    warnings = check_environment(model="gemma4:cloud", resolution=res)
    # warnings é uma lista de strings para exibir após o header principal
"""

import os

from llm import runtime as llm_runtime
from llm.roles import PERFIL_NUVEM, normalize_perfil
import sys

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.theme import Theme

# ── tema idêntico ao cli.py ───────────────────────────────────────────────────
_THEME = Theme({
    "border": "bright_black",
    "muted":  "bright_black",
    "ok":     "green",
    "err":    "red",
    "warn":   "yellow",
})
_console = Console(theme=_THEME)

ENV_KEY_NAME     = "SECONDARY_MODEL_API_KEY"
TIMEOUT          = 3   # segundos — check rápido, não deve travar o startup


# ── helpers internos ──────────────────────────────────────────────────────────

def _check_ollama_running() -> tuple[bool, list[str]]:
    """
    Tenta acessar /api/tags do Ollama.
    Retorna (rodando, lista_de_modelos).
    """
    status = llm_runtime.probe_ollama(
        llm_runtime.ollama_base_from_config(),
        timeout=TIMEOUT,
        force=True,
    )
    return status.running, list(status.models)


def _model_exists(requested: str, available: list[str]) -> bool:
    """
    Verifica se o modelo solicitado está realmente disponível.

    `gemma4:cloud` NÃO conta como presente só porque `gemma4:e2b` está
    instalado — o Ollama falharia ao carregar. Sem tag, vale o `:latest`.
    """
    return llm_runtime.model_available(requested, available)


def _check_secondary_config() -> list[str]:
    """
    Verifica configuração do modelo secundário.
    Retorna lista de avisos (vazia = configurado ou não necessário).

    Ordem de verificação:
      1. env var SECONDARY_MODEL_API_KEY → ok, sem aviso
      2. secrets.json (via /connect) com provider ativo → ok
      3. ciel_config.json com api_key inline (legado) → ok
      4. Nada configurado → aviso informativo (não bloqueante)
    """
    # 1. env var tem prioridade
    if os.environ.get(ENV_KEY_NAME, "").strip():
        return []

    # 2. secrets.json via model_manager
    try:
        from trust.model_manager import get_secondary_status
        status = get_secondary_status()
        if status.configured and status.has_key:
            return []
        if status.configured and not status.has_key:
            # provider ativo mas sem chave — aviso mais específico
            return [
                f"[warn]~[/warn]  [muted]modelo secundário sem chave"
                f"  ·  /connect para configurar[/muted]"
            ]
    except Exception:
        pass

    # 4. nada configurado — aviso genérico e informativo
    return [
        "[warn]~[/warn]  [muted]sem modelo secundário"
        "  ·  /connect para configurar[/muted]"
    ]


def _print_setup_resolution(resolution) -> None:
    """Mostra as instruções de uma resolução que não conseguiu um modelo."""
    lines = "\n".join(f"  {escape(line)}" for line in resolution.notices)
    _console.print(Panel(
        f"[err]✗[/err] {escape(resolution.setup_title)}\n\n{lines}",
        border_style="err",
        padding=(0, 2),
    ))


# ── função principal ──────────────────────────────────────────────────────────

def check_environment(
    model: str = "",
    profile: str = "local",
    *,
    resolution=None,
) -> list[str]:
    """
    Verifica o ambiente antes de iniciar o Ciel.

    Perfil `nuvem`: não exige Ollama; exige um provider secundário
    configurado (o orquestrador é o modelo cloud).
    Perfil `local`: comportamento histórico — Ollama é bloqueante, a menos
    que `resolution` já tenha decidido o fallback para nuvem.

    `resolution` é o `llm.runtime.ProfileResolution` do startup. Quando
    presente, evita sondar o Ollama de novo e evita sair em loop quando o
    fallback já foi aplicado.

    Retorna lista de strings de aviso (modelo secundário) para
    o chamador exibir após o header principal. Lista vazia = sem avisos.
    Cada string é uma linha única — sem quebras internas.
    """
    profile = normalize_perfil(profile)

    if profile == PERFIL_NUVEM:
        if resolution is not None and not resolution.needs_setup:
            return []

        try:
            from llm.roles import load_roles

            roles = load_roles(model, perfil=PERFIL_NUVEM)
            spec = roles.orchestrator
        except Exception as exc:
            _console.print(Panel(
                f"[err]✗[/err] não foi possível resolver o perfil nuvem\n"
                f"\n  [muted]{exc}[/muted]",
                border_style="err",
                padding=(0, 2),
            ))
            sys.exit(1)

        if spec is None or spec.is_local:
            _console.print(Panel(
                "[err]✗[/err] perfil nuvem exige um provider secundário\n"
                "\n"
                "  Configure com [muted]/connect[/muted] "
                "(ou [muted]python ciel.py --connect[/muted]).\n"
                "  Modelos gratuitos: nemotron e GLM (NVIDIA Build), "
                "':free' (OpenRouter).\n"
                "  Para usar o Ollama local: [muted]--perfil local[/muted]\n"
                "  Guia: [muted]docs/secondary-model.md[/muted]",
                border_style="err",
                padding=(0, 2),
            ))
            sys.exit(1)

        return []

    # ── resolução já decidida pelo runtime ──────────────────────────────────
    if resolution is not None:
        if resolution.needs_setup:
            _print_setup_resolution(resolution)
            sys.exit(1)

        if resolution.mode == "fallback":
            # o orquestrador é o provider cloud; nada de Ollama neste turno
            return []

        if resolution.mode == "local":
            # o runtime já validou serviço + modelo
            return _check_secondary_config()

    # ── 1. Ollama acessível? ──────────────────────────────────────────────────
    running, available_models = _check_ollama_running()
    _base = llm_runtime.ollama_base_from_config()

    if not running:
        _console.print(Panel(
            f"[err]✗[/err] Ollama não acessível em [muted]{escape(_base)}[/muted]\n"
            "\n"
            "  Se já instalado, inicie o serviço:\n"
            "  [muted]Windows/macOS[/muted]  procure o ícone do Ollama na bandeja do sistema\n"
            "  [muted]Linux       [/muted]  ollama serve\n"
            "\n"
            "  Se não instalado: [muted]https://ollama.com/download[/muted]\n"
            "\n"
            "  [warn]Sem Ollama?[/warn] configure um provider de nuvem gratuito:\n"
            "  [muted]/connect[/muted]  ou  [muted]python ciel.py --connect[/muted]\n"
            "  Modelos recomendados: nemotron e GLM (NVIDIA Build).\n"
            "  Guia: [muted]docs/secondary-model.md[/muted]",
            border_style="err",
            padding=(0, 2),
        ))
        sys.exit(1)

    # ── 2. Algum modelo disponível? ───────────────────────────────────────────
    if not available_models:
        _console.print(Panel(
            "[err]✗[/err] Nenhum modelo encontrado no Ollama\n"
            "\n"
            "  Baixe o modelo padrão (requer cadastro em ollama.com):\n"
            "  [muted]ollama pull gemma4:cloud[/muted]\n"
            "\n"
            "  Ou um modelo local (~3.5 GB, roda offline):\n"
            "  [muted]ollama pull gemma4:e2b-it-qat[/muted]\n"
            "\n"
            "  Ou configure a nuvem: [muted]/connect[/muted] · "
            "[muted]docs/secondary-model.md[/muted]",
            border_style="err",
            padding=(0, 2),
        ))
        sys.exit(1)

    # ── 3. Modelo solicitado existe? ──────────────────────────────────────────
    if not _model_exists(model, available_models):
        models_fmt = "  ".join(available_models) or "nenhum"
        _console.print(Panel(
            f"[err]✗[/err] Modelo [warn]{model}[/warn] não encontrado no Ollama\n"
            "\n"
            f"  Disponíveis: [muted]{models_fmt}[/muted]\n"
            "\n"
            f"  Baixe com:  [muted]ollama pull {model}[/muted]\n"
            f"  Ou use:     [muted]python ciel.py --model {available_models[0]}[/muted]\n"
            "\n"
            "  Sem modelo local? [muted]/connect[/muted] configura a nuvem\n"
            "  [muted]docs/secondary-model.md[/muted]",
            border_style="err",
            padding=(0, 2),
        ))
        sys.exit(1)

    # ── 4. Modelo secundário configurado? (não bloqueante) ────────────────────
    return _check_secondary_config()