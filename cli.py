"""
CLI interativa do agente — TUI com rich.
Mantém histórico da conversa, mostra steps em tempo real e tools carregadas.

Uso:
  python cli.py
  python cli.py --agent csv_manager
  python cli.py --agent general --perfil local --model gemma3:1b
  python cli.py --agent dev_helper --safe
  python cli.py --list-agents
"""

import sys
import os
import json
import atexit
import base64
import re
import inspect
import argparse
import threading
from pathlib import Path
from datetime import datetime

import pyperclip
import requests
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.rule import Rule
from rich.markup import escape
from rich.live import Live
from rich.prompt import Prompt
from rich.spinner import Spinner

from llm import runtime as llm_runtime
from llm.client import normalize_openai_base
from llm.roles import PERFIL_LOCAL, PERFIL_NUVEM, normalize_perfil
from processes import detect_process, get_process, list_processes
from rich.theme import Theme
from rich.markdown import Markdown
from prompt_toolkit import prompt as pt_prompt
from prompt_toolkit.completion import WordCompleter
from prompt_toolkit.styles import Style as PtStyle

from tools_registry import load_tools, tools_schema, get_missing_optional_tools, get_broken_tools, get_shadowed_tools
from agent_loader import load_agent, filter_tools, filter_mcp_tools, filter_local_tools, list_agents
from history_store import HistoryStore, DB_PATH
from history_ui import SessionPicker, build_context_injection
from mcp.manager import MCPManager
from image_input import parse_image_input, parse_image_command, format_image_hint, IMAGE_EXTENSIONS
from environment import check_environment
from tool_dispatch import filter_unsafe
from workspace import get_workspace, init_workspace
from agent_loop import run_agent, AgentResult
from task_runner import run_task
from task_defs import (
    TASKS_DIR_DEFAULT,
    build_task_prompt,
    find_tasks,
    is_trusted_task_path,
    load_task,
    max_steps_padrao,
)

# ── config ────────────────────────────────────────────────────────────────────
OLLAMA_URL       = "http://localhost:11434/api/chat"
DEFAULT_MODEL    = ""   # resolvido do config/seleção local; nuvem é o padrão
DEFAULT_AGENT    = "general"
MAX_STEPS        = 6
MAX_STEPS_TASK   = 12
MAX_STEPS_TASK_NUVEM = 15  # escrita longa no perfil nuvem; 12 + checagem no limite
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


def _task_max_steps(task: dict, perfil: str = "local") -> int:
    """Steps da task: `max_steps:` do arquivo > default do config/perfil."""
    passos = max_steps_padrao(perfil)
    try:
        proprio = int(task.get("max_steps") or 0)
    except (TypeError, ValueError):
        proprio = 0
    return proprio if proprio > 0 else passos



# ── paleta ────────────────────────────────────────────────────────────────────
# Inspirada nos personagens Ciel e Rimuru (Tensura)
# Para mudar a paleta inteira, edite só este dict.
CIEL_THEME = Theme({
    "border": "bright_black",
    "user":   "cyan",
    "agent":  "green",
    "tool":   "yellow",
    "muted":  "bright_black",
    "ok":     "green",
    "err":    "red",
    "warn":   "yellow",
})

CLR_BORDER  = "border"
CLR_USER    = "user"
CLR_AGENT   = "agent"
CLR_TOOL    = "tool"
CLR_STEP    = "muted"
CLR_OK      = "ok"
CLR_ERR     = "err"
CLR_WARN    = "warn"

console = Console(theme=CIEL_THEME)

# ── perfil da sessão ─────────────────────────────────────────────────────────
# perfil: "local" = orquestrador no Ollama (comportamento histórico)
#         "nuvem" = orquestrador no provider secundário (sem secondary_model)
# modo:   "chat" = conversa/tarefa normal
#         "build" = construção: escolhe um processo nativo e executa com checks
_SESSION = {
    "perfil": "local",
    "modo": "chat",
    "label": DEFAULT_MODEL,
    "client": None,
    "roles": None,
    # modelo local efetivo (pode vir do config quando --model não é passado)
    "local_model": DEFAULT_MODEL,
    # perfil "auto": reavalia o Ollama a cada turno
    "auto_refresh": True,
    # última resolução do llm/runtime.py (usada para reavaliar sem reiniciar)
    "resolution": None,
    "local_miss": 0,
    "warned_local_down": False,
    # True quando o usuário está tentando o perfil local — mesmo que ele
    # esteja temporariamente em fallback. Decide o que `/model` lista.
    "local_intent": True,
}


def _resolve_session_roles(
    local_model: str,
    perfil: str | None = None,
    *,
    allow_autostart: bool = True,
    force_probe: bool = True,
):
    """
    Resolve o perfil efetivo (local, nuvem ou fallback automático).

    Nunca levanta: devolve `llm.runtime.ProfileResolution`. Quem chama decide
    se mostra o painel de configuração (`needs_setup`) ou segue.
    """
    return llm_runtime.resolve_profile(
        local_model,
        perfil,
        allow_autostart=allow_autostart,
        force_probe=force_probe,
    )


def _apply_profile_resolution(
    res, *, auto_refresh: bool, local_intent: bool | None = None
) -> None:
    """Atualiza `_SESSION` a partir de uma resolução do runtime."""
    if local_intent is None:
        local_intent = res.perfil == PERFIL_LOCAL
    _SESSION.update({
        "perfil": res.perfil,
        "label": res.label,
        "client": res.client,
        "roles": res.roles,
        "resolution": res,
        "auto_refresh": auto_refresh,
        "local_model": res.local_model or _SESSION.get("local_model") or "",
        "local_miss": 0,
        "local_intent": local_intent,
        "config_signature": _config_signature(),
    })


def _config_signature():
    """Assinatura dos campos que mudam o provider/modelo ativo."""
    try:
        from llm.roles import read_config
        cfg = read_config()
        return (
            cfg.get("provider_id"),
            cfg.get("base_url"),
            cfg.get("model"),
            cfg.get("local_model"),
        )
    except Exception:
        return None


def _persist_local_model(model: str) -> None:
    """Guarda o último modelo local usado para o próximo `/perfil local`."""
    model = (model or "").strip()
    if not model:
        return
    try:
        from trust.model_manager import load_active_config, save_local_model
        atual = str(load_active_config().get("local_model") or "").strip()
        if atual != model:
            save_local_model(model)
            _SESSION["config_signature"] = _config_signature()
    except Exception:
        pass


def _start_local_warmup(model: str) -> None:
    """
    Carrega o modelo local em segundo plano ao entrar no perfil local.

    O primeiro chat do Ollama inclui o load na RAM; aquecer antes tira esse
    custo do primeiro turno. Roda em thread daemon, então não bloqueia o CLI.
    """
    model = (model or "").strip()
    if not model:
        return
    try:
        from llm.roles import read_config
        cfg = read_config()
        if cfg.get("local_warmup", True) is False:
            return
        try:
            timeout = float(cfg.get("local_timeout") or 600)
        except (TypeError, ValueError):
            timeout = 600.0
        keep_alive = str(cfg.get("local_keep_alive") or "30m")
        base = llm_runtime.ollama_base_from_config(cfg)
        warm_ctx = 12288 if cfg.get("local_enxuto", True) is not False else 24576
    except Exception:
        return

    def _run() -> None:
        try:
            llm_runtime.warm_up_local_model(
                base, model, timeout=timeout, keep_alive=keep_alive,
                num_ctx=warm_ctx,
            )
        except Exception:
            pass

    threading.Thread(
        target=_run, name="ciel-local-warmup", daemon=True
    ).start()
    console.print(
        "  [muted]aquecendo o modelo local em segundo plano…[/muted]\n"
    )


def _resolution_warning_lines(res) -> list[str]:
    """Formata os avisos do runtime para o bloco pós-header."""
    if not res.notices:
        return []
    icon = "[ok]✓[/ok]" if res.mode == "local" else "[warn]~[/warn]"
    return [
        f"{icon}  [muted]{escape(line)}[/muted]"
        for line in res.notices
    ]


def _print_setup_resolution(res) -> None:
    """Painel de instruções quando não há modelo local nem provider de nuvem."""
    console.print()
    console.print(Panel(
        "\n".join(f"  {escape(line)}" for line in res.notices),
        title=f"[{CLR_ERR}]{escape(res.setup_title)}[/{CLR_ERR}]",
        border_style=CLR_ERR,
        padding=(0, 1),
        expand=False,
    ))
    console.print()


def _print_resolution_notices(res) -> None:
    for line in _resolution_warning_lines(res):
        console.print(f"  {line}")
    if res.notices:
        console.print()


def _prompt_user(prompt: str, completer=None, style=None) -> str:
    """Prompt interativo; em stdin não-TTY (pipe/benchmark) usa input()."""
    if not sys.stdin.isatty():
        return input(prompt)
    return pt_prompt(prompt, completer=completer, style=style)


def _run_agent_session(
    user_input: str,
    tools: dict,
    schema: list,
    model: str,
    agent_info: dict,
    **kwargs,
):
    """run_agent com o modelo/perfil da sessão (local ou nuvem)."""
    client = _SESSION.get("client")
    if client is not None:
        model = ""
    kwargs.setdefault("profile", _SESSION.get("perfil", "local"))
    return run_agent(
        user_input, tools, schema, model, agent_info,
        model_client=client, **kwargs,
    )

def _process_summary(result, process_id: str) -> str:
    """Resumo curto de um processo: o log fica no run, não na resposta."""
    board = result.board
    tasks = board.tasks()
    ok = [t for t in tasks if t.status == "concluida"]
    fail = [t for t in tasks if t.status == "falhou"]
    process = get_process(process_id)
    titulo = process.titulo if process else process_id
    status_label = {
        "concluida": "concluída",
        "falhou": "falhou",
        "pausada": "pausada",
    }.get(result.status, result.status)

    lines = [
        f"**{titulo}** — {status_label} · {len(ok)}/{len(tasks)} tasks",
    ]

    if ok:
        lines.append("")
        lines.append("**O que foi feito:**")
        for task in ok[:8]:
            resumo = (task.resumo or "").splitlines()[0][:160]
            lines.append(f"- **{task.titulo}** — {resumo}")

    artifacts = []
    for task in tasks:
        for item in task.artefatos:
            path = str(item.get("path", ""))
            if path and path not in artifacts:
                artifacts.append(path)
    if artifacts:
        lines.append("")
        lines.append("**Arquivos:**")
        lines.extend(f"- `{path}`" for path in artifacts[:12])

    checks_ok = sum(1 for t in tasks if t.checagem_ok is True)
    checks_total = sum(1 for t in tasks if t.checagem is not None)
    if checks_total:
        lines.append("")
        lines.append(f"**Verificação:** {checks_ok}/{checks_total} tasks com check ok")

    como_testar = str(board.meta.get("como_testar") or "").strip()
    if como_testar:
        lines.append("")
        lines.append(f"**Como testar:** {como_testar}")

    if fail:
        lines.append("")
        lines.append("**Falhas:** " + ", ".join(t.titulo for t in fail))

    lines.append("")
    lines.append(f"Detalhes: `data/runs/{board.id}/`")
    return "\n".join(lines)


def _run_skill_board_cli(
    name: str,
    tools,
    schema,
    agent_info,
    args,
    session_flags,
    console,
    current_session_id,
    mcp_manager,
):
    """Executa uma skill absorvida como board; usado por /replicar e /multitask --skill."""
    from board import BoardStore
    from multitask.runner import run_board
    from multitask.skill_board import SkillBoardError, build_skill_board

    try:
        board = build_skill_board(
            name, perfil=_SESSION.get("perfil", "local"),
        )
    except SkillBoardError as exc:
        console.print(f"  [err]{escape(str(exc))}[/err]\n")
        return None

    tbl = Table(box=None, show_header=True, padding=(0, 1))
    tbl.add_column("task", style="tool", no_wrap=True)
    tbl.add_column("fase", style="muted")
    tbl.add_column("checks", style="muted")
    phase_by_id = {
        task.id: phase.nome
        for phase in board.fases
        for task in phase.tasks
    }
    for task in board.tasks():
        checks = task.checagem
        n_checks = len(checks) if isinstance(checks, list) else (1 if checks else 0)
        tbl.add_row(
            f"{task.id} {task.titulo}",
            phase_by_id.get(task.id, ""),
            str(n_checks),
        )
    console.print()
    console.print(tbl)
    console.print()
    confirmar = Prompt.ask(
        "  executar a skill?", choices=["s", "n"], default="s",
    )
    if confirmar.lower() != "s":
        return None

    store = BoardStore()
    store.create(board)
    callbacks = _make_run_callbacks(session_flags)
    callbacks.pop("_on_queue_action", None)

    def on_event(event):
        tipo = event.get("tipo")
        if tipo == "task_iniciada":
            console.print(
                f"  [user]task {event.get('indice')}/{event.get('total')}"
                f"[/user] {escape(str(event.get('titulo', '')))}"
            )
        elif tipo == "task_concluida":
            console.print(
                f"  [ok]✓[/ok] {escape(str(event.get('titulo', '')))}"
            )
        elif tipo == "task_falhou":
            console.print(
                f"  [err]✗[/err] {escape(str(event.get('titulo', '')))}"
            )

    resultado = run_board(
        board, tools, schema, agent_info,
        store=store,
        model="" if _SESSION.get("client") is not None else args.model,
        model_client=_SESSION.get("client"),
        session_id=(
            str(current_session_id) if current_session_id else None
        ),
        max_steps_per_task=max_steps_padrao(_SESSION.get("perfil")),
        mcp_manager=mcp_manager,
        callbacks=callbacks,
        on_event=on_event,
        profile=_SESSION.get("perfil", "local"),
        revisar_fases=(_SESSION.get("perfil") == PERFIL_NUVEM),
    )
    console.print()
    console.print(Panel(
        escape(resultado.message or ""),
        title=f"[user]skill {name}[/user]",
        border_style=CLR_USER,
        padding=(0, 1),
    ))
    console.print(
        f"  [muted]{resultado.status} · {len(resultado.tasks_ok)} tasks ok "
        f"· ↑{resultado.tokens_in} ↓{resultado.tokens_out}[/muted]\n"
    )
    return resultado


# ── nome da ferramenta ────────────────────────────────────────────────────────
NAME = "Ciel CLI"   # altere aqui quando decidir o nome definitivo
VERSION = "1.0.0"

def _banner() -> str:
    """Banner minimalista: ponto + nome em negrito."""
    return (
        f"  [bold white]{NAME}[/bold white] "
        f"[muted](V{VERSION})[/muted]"
    )


# ── helpers de display ────────────────────────────────────────────────────────

def header(model: str, agent_name: str, tools: dict, safe: bool = False, clear: bool = True):
    if not clear:
        return
    console.clear()

    n_perm = sum(1 for v in tools.values() if v.get("categoria", "permanente") == "permanente")
    n_temp = len(tools) - n_perm
    tools_line = f"{len(tools)} tools"
    if n_temp:
        tools_line += f"  [muted]({n_perm} permanentes · {n_temp} temp)[/muted]"

    safe_badge = "  [tool]⚠ modo seguro[/tool]\n" if safe else ""
    perfil = _SESSION.get("perfil", "local")
    modo = _SESSION.get("modo", "chat")
    display_model = _SESSION.get("label") or model

    ws = get_workspace()
    ws_display = str(ws.default_root)
    home = str(Path.home())
    if ws_display.startswith(home):
        ws_display = "~" + ws_display[len(home):]
    ws_extra = (
        f"  [muted](+{len(ws.grants)} liberado{'s' if len(ws.grants) != 1 else ''} · /workspace)[/muted]"
        if ws.grants else "  [muted](/workspace pra liberar outra pasta)[/muted]"
    )

    ascii_art = """
             ██████╗██╗███████╗██╗     
            ██╔════╝██║██╔════╝██║     
            ██║     ██║█████╗  ██║     
            ██║     ██║██╔══╝  ██║     
            ╚██████╗██║███████╗███████╗
             ╚═════╝╚═╝╚══════╝╚══════╝
    """

    content = (
        f"{_banner()}\n"
        f"\n"
        f"{safe_badge}"
        f"  [muted]agent:[/muted] [user]{agent_name}[/user]   "
        f"[muted]perfil:[/muted] [white]{perfil}[/white]   "
        f"[muted]modo:[/muted] [white]{modo}[/white]\n"
        f"  [muted]model:[/muted] [white]{display_model}[/white]\n"
        f"  [muted]tools:[/muted] [tool]{tools_line}[/tool]\n"
        f"  [muted]workspace:[/muted] [white]{ws_display}[/white]{ws_extra}\n"
        f"{ascii_art}"
        f"\n"
        f"  [muted]/  comandos  ·  tab  completar  ·  /ajuda  ajuda[/muted] \n"
    )
    console.print(Panel(
        content,
        border_style=CLR_BORDER,
        padding=(0, 1),
        expand=False,
    ))
    console.print()


def print_history_entry(role: str, content: str, ts: str = "", tokens_in: int = 0, tokens_out: int = 0):
    if role == "user":
        label = f"[{CLR_USER}]você[/{CLR_USER}]"
        style = CLR_USER
    else:
        label = f"[{CLR_AGENT}]agente[/{CLR_AGENT}]"
        style = CLR_AGENT

    ts_str = f" [muted]{ts}[/muted]" if ts else ""
    
    # tokens alinhados à direita — só exibe se tiver valor
    if tokens_in or tokens_out:
        tok_str = f"[muted]↑{tokens_in:,} ↓{tokens_out:,}[/muted]"
        width = console.width
        # calcula espaço entre label+ts e tokens
        label_plain = f"{role}  {ts}"  # aproximação do tamanho real
        pad = width - len(label_plain) - len(f"↑{tokens_in:,} ↓{tokens_out:,}") - 2
        header_line = f"{label}{ts_str}{' ' * max(pad, 4)}{tok_str}"
    else:
        header_line = f"{label}{ts_str}"

    console.print(header_line)
    if role == "agent":
        console.print(Panel(Markdown(content), border_style=style, padding=(0, 1)))
    else:
        console.print(Panel(escape(content), border_style=style, padding=(0, 1)))
    console.print()


def print_step(step: int, label: str, content: str, color: str = CLR_STEP):
    console.print(
        f"  [{color}]step {step} › {label}[/{color}]  "
        f"[muted]{escape(content[:120])}[/muted]"
    )

def print_subaction(label: str, content: str, color: str = CLR_STEP):
    """Renderiza uma sub-ação de fila indentada abaixo do step corrente."""
    console.print(
        f"    [{color}]› {label}[/{color}]  "
        f"[muted]{escape(content[:100])}[/muted]"
    )

def print_subaction_result(content: str, color: str = CLR_STEP):
    """Renderiza o resultado de uma sub-ação."""
    console.print(f"    [muted]› resultado  {escape(content[:100])}[/muted]")

def print_subaction_done(total: int, failed: int = 0):
    """Renderiza linha de fechamento da fila."""
    if failed:
        console.print(
            f"    [{CLR_WARN}]› fila concluída  "
            f"{total} ações ({total - failed} ok · {failed} com erro)[/{CLR_WARN}]"
        )
    else:
        console.print(
            f"    [{CLR_OK}]› fila concluída  {total} ações executadas[/{CLR_OK}]"
        )


def print_rule(label: str = ""):
    console.print(Rule(label, style=CLR_BORDER))


def print_agent_footer(n_steps: int):
    """Rodapé discreto com o número de steps usados pelo agente."""
    if n_steps > 1:
        console.print(f"  [muted]{n_steps} steps[/muted]\n")


def print_turn_separator():
    """Separador sutil entre rodadas (user + agente)."""
    console.print(Rule(style=CLR_BORDER))
    console.print()


def print_agents_list():
    """Imprime os agentes disponíveis e sai."""
    agents = list_agents()
    console.print("\n[bold white]Agentes disponíveis:[/bold white]")
    for a in agents:
        try:
            info = load_agent(a)
            console.print(f"  [tool]{a}[/tool]  [muted]{info['description'][:70]}[/muted]")
        except Exception:
            console.print(f"  [tool]{a}[/tool]")
    console.print()


def print_auto_tool_proposal(proposal: dict):
    """Exibe a proposta de nova tool de forma legível."""
    nome   = proposal.get("nome", "?")
    desc   = proposal.get("descricao", "?")
    params = proposal.get("parametros", [])

    console.print()
    console.print(Panel(
        f"[bold]Nome:[/bold] [tool]{nome}[/tool]\n"
        f"[bold]O que faz:[/bold] {desc}\n"
        f"[bold]Parâmetros:[/bold] "
        + (", ".join(f"[user]{p['nome']}[/user] ({p.get('tipo','str')})" for p in params) or "nenhum"),
        title="[tool]⚡ Auto Tool — proposta do agente[/tool]",
        border_style=CLR_WARN,
        padding=(0, 1),
    ))
    console.print()


# ── display do multitask ──────────────────────────────────────────────────────

_MULTITASK_ICONS = {
    "concluida": "[ok]✓[/ok]",
    "falhou": "[err]✗[/err]",
    "pendente": "[muted]○[/muted]",
    "em_andamento": "[tool]▶[/tool]",
    "pulada": "[muted]↷[/muted]",
}


def _multitask_check_label(checagem) -> str:
    if not checagem:
        return ""
    if isinstance(checagem, dict):
        return str(checagem.get("tipo") or "check")
    if isinstance(checagem, list):
        return f"{len(checagem)} checks"
    return "manual"


def _multitask_command_check_count(board) -> int:
    """Quantas checagens do quadro executam comandos locais."""
    count = 0

    def visit(check) -> None:
        nonlocal count
        if isinstance(check, list):
            for item in check:
                visit(item)
        elif isinstance(check, dict):
            tipo = str(check.get("tipo") or check.get("type") or "").lower()
            if tipo in ("comando", "cmd", "command", "shell", "exit", "exec"):
                count += 1

    for task in board.tasks():
        visit(task.checagem)
    return count


def _print_multitask_plan(
    board,
    *,
    model_label: str,
    perfil: str,
    is_resume: bool = False,
) -> None:
    """Painel do plano/execução, sem executar nada."""
    progress = board.progress()
    origem = (
        "livre (planejador)"
        if board.meta.get("planner")
        else (board.fluxo or "(manual)")
    )
    lines = [
        f"  [muted]origem:[/muted] {escape(origem)}",
        f"  [muted]run:[/muted] {board.id}",
        f"  [muted]objetivo:[/muted] {escape(board.objetivo)}",
        f"  [muted]modelo:[/muted] {model_label}   "
        f"[muted]perfil:[/muted] {perfil}   "
        f"[muted]formato:[/muted] {board.entrega.get('formato', 'markdown')}",
        f"  [muted]tasks:[/muted] {progress['total']} "
        f"em {len(board.fases)} fase(s)",
        "",
    ]

    cmd_checks = _multitask_command_check_count(board)
    if cmd_checks:
        lines.insert(
            len(lines) - 1,
            f"  [warn]⚠ {cmd_checks} checagem(ns) de comando "
            f"(executam código local)[/warn]",
        )

    for phase in board.fases:
        lines.append(f"  [tool]{escape(phase.nome)}[/tool]")
        for task in phase.tasks:
            dep = (
                f"  [muted]← {', '.join(task.depende_de)}[/muted]"
                if task.depende_de else ""
            )
            check = _multitask_check_label(task.checagem)
            check_str = f"  [muted]· {escape(check)}[/muted]" if check else ""
            lines.append(
                f"    {_MULTITASK_ICONS.get(task.status, '○')} "
                f"{escape(task.titulo)}{dep}{check_str}"
            )

    console.print(Panel(
        "\n".join(lines),
        title=f"[tool]{'retomar' if is_resume else 'plano'} multitask[/tool]",
        border_style=CLR_BORDER,
        padding=(0, 1),
    ))
    console.print()


def _print_plan_errors(errors: list[str]) -> None:
    shown = errors[:12]
    body = "\n".join(f"  • {escape(str(error))}" for error in shown)
    if len(errors) > len(shown):
        body += f"\n  [muted]… +{len(errors) - len(shown)} erro(s)[/muted]"
    console.print(Panel(
        body,
        title="[err]plano rejeitado[/err]",
        border_style=CLR_ERR,
        padding=(0, 1),
    ))
    console.print()


# ── core do agente ────────────────────────────────────────────────────────────
#
# build_system_prompt, parse_response, call_model e _ask_model_for_tool_proposal
# saíram daqui — agora vivem só em agent_loop.py (fonte única de verdade do
# loop agêntico). build_first_message fica: cobre um caso que agent_loop.py
# não trata (usuário colando o CAMINHO de uma imagem como texto puro, sem
# passar image_b64 explícito), então normalizamos aqui antes de chamar
# run_agent — ver _resolve_input_and_image mais abaixo.

def build_first_message(user_input: str, image_b64: str | None = None) -> dict:
    # imagem passada diretamente (ex: vinda do servidor web)
    if image_b64:
        return {
            "role": "user",
            "content": user_input or "Descreva e analise esta imagem.",
            "images": [image_b64],
        }
    # imagem referenciada por path no input (modo CLI)
    path = Path(user_input.strip())
    if path.exists() and path.suffix.lower() in IMAGE_EXTENSIONS:
        with open(path, "rb") as f:
            img_b64 = base64.b64encode(f.read()).decode()
        return {
            "role": "user",
            "content": "Extraia os dados relevantes desta imagem e adicione ao CSV.",
            "images": [img_b64],
        }
    return {"role": "user", "content": user_input}


def _resolve_input_and_image(user_input: str, image_b64: str | None = None) -> tuple[str, str | None]:
    """
    Normaliza (texto, imagem_base64) pro run_agent de agent_loop.py.

    Preserva o único bit de lógica que build_first_message tinha e que
    agent_loop.py não reproduz: se o próprio user_input for o CAMINHO de
    uma imagem (sem image_b64 já vindo explícito, ex.: de /img), converte
    automaticamente pra base64 e troca o texto por uma instrução padrão.
    """
    msg = build_first_message(user_input, image_b64=image_b64)
    images = msg.get("images")
    return msg["content"], (images[0] if images else None)


# load_task, find_tasks, is_trusted_task_path e build_task_prompt saíram
# daqui — vivem em task_defs.py (sem dependência de UI), importados no topo.
# Mantidos reexportados neste módulo para não quebrar task_runner, testes
# e qualquer chamador que ainda faça `from cli import load_task`.


def _run_agent_callbacks(session_flags: dict, interactive: bool = True) -> dict:
    """Retorna callbacks compatíveis com run_agent (sem _on_queue_action)."""
    cb = _make_run_callbacks(session_flags, interactive)
    cb.pop("_on_queue_action", None)
    return cb


def _make_run_callbacks(session_flags: dict, interactive: bool = True) -> dict:
    """
    Monta os 6 callbacks visuais/de seguranca que agent_loop.run_agent()
    injeta durante o loop. Substitui o antigo run_agent local desta CLI —
    a logica do loop em si (chamada ao modelo, dispatch de tool, reload de
    registry apos create_tool/mcp_add_server/mcp_remove_server) agora mora
    inteira em agent_loop.py; aqui so decidimos COMO mostrar cada evento
    com Rich, exatamente como antes.

    session_flags: mesmo dict mutavel de sempre (chave "trust_tool_creation").
                   Passe o MESMO objeto em toda chamada da sessao pra "auto"
                   valer ate o fim dela (padrao identico ao que a TUI faz
                   via self._trust_tool_creation) — e um dict *novo* (ex:
                   {"trust_tool_creation": True}) quando quiser forcar
                   confianca so pra aquela chamada, sem afetar a sessao.
    interactive: quando False (--task headless), nunca abre prompt — tools
                 que exigem confirmacao e paths fora do workspace sao
                 recusados automaticamente (a nao ser que ja estejam
                 confiados via session_flags/--auto).
    """
    _live_holder: dict = {}

    def on_model_start(step: int) -> None:
        _texto = (
            " [muted]modelo local: carregando/gerando…[/muted]"
            if _SESSION.get("perfil") == PERFIL_LOCAL
            else " [muted]pensando…[/muted]"
        )
        live = Live(
            Spinner("dots", text=_texto),
            console=console,
            refresh_per_second=10,
            transient=True,
        )
        live.start()
        _live_holder["live"] = live

    def on_model_end(step: int) -> None:
        live = _live_holder.pop("live", None)
        if live is not None:
            live.stop()

    def on_step(step: int, label: str, content: str, status: str) -> None:
        # "bloqueado"/"recusado" chegam com status="error" (agent_loop trata
        # negacao do usuario como uma falha de execucao da tool), mas aqui
        # sempre foram amarelo (aviso), nao vermelho (erro) — mantem a cor
        # pelo label pra nao perder essa distincao visual.
        if label in ("bloqueado", "recusado"):
            color = CLR_WARN
        elif status == "tool":
            color = CLR_TOOL
        elif status in ("error", "parse_error"):
            color = CLR_ERR
        elif status == "done":
            color = CLR_OK
        else:  # "model"
            color = CLR_STEP
        print_step(step, label, content, color)

    _queue_failed = 0  # contador de falhas na fila atual

    def on_queue_action(
        action_idx: int,
        total: int,
        label: str,
        content: str,
        status: str,
    ) -> None:
        """Callback para sub-ações de fila — renderiza indentado abaixo do step."""
        nonlocal _queue_failed
        if status == "result":
            print_subaction_result(content, CLR_OK)
            if action_idx == total:
                print_subaction_done(total, _queue_failed)
                _queue_failed = 0  # reset para próxima fila
        elif status in ("error", "parse_error"):
            _queue_failed += 1
            print_subaction_result(content, CLR_ERR)
            if action_idx == total:
                print_subaction_done(total, _queue_failed)
                _queue_failed = 0
        else:  # tool, model, done
            color = CLR_TOOL if status == "tool" else CLR_STEP
            print_subaction(label, content, color)

    def on_steps_exhausted(max_steps: int, t_in: int, t_out: int) -> None:
        print_rule()
        console.print(f"  [{CLR_WARN}]steps esgotados — verificando se uma nova tool resolveria...[/{CLR_WARN}]")

    def on_confirm_tool(tool_name: str, tool_code: str) -> bool:
        """
        create_tool/create_temp_tool pedem confirmacao antes de rodar.
        A mensagem de "recusado" (ou "bloqueado" no caso headless) ja sai
        sozinha via on_step logo depois que este callback retorna False —
        nao duplica print aqui, so a UI de confirmacao em si.
        """
        if session_flags.get("trust_tool_creation"):
            return True
        if not interactive:
            return False

        from rich.syntax import Syntax

        truncated  = len(tool_code) > 600
        code_shown = tool_code[:600] if truncated else tool_code
        syntax = Syntax(code_shown, "python", theme="monokai", line_numbers=False, word_wrap=True)
        console.print(Panel(
            syntax,
            title=f"[warn]{tool_name}[/warn]",
            border_style=CLR_WARN,
            padding=(0, 1),
            subtitle="[muted]… truncado …[/muted]" if truncated else None,
        ))
        console.print()
        console.print(
            f"  [{CLR_OK}]\[s][/{CLR_OK}] sim   "
            f"  [{CLR_ERR}]\[n][/{CLR_ERR}] nao   "
            f"  [{CLR_WARN}]\[a][/{CLR_WARN}] auto [muted](confia pro resto da sessão)[/muted]\n"
        )
        raw = Prompt.ask(
            f"  [{CLR_WARN}]permitir criação/execução desse código?[/{CLR_WARN}]",
            choices=["s", "n", "a"],
            default="n",
        ).strip().lower()

        if raw in ("auto", "a"):
            session_flags["trust_tool_creation"] = True
            return True
        return raw in ("sim", "s")

    def on_confirm_path(raw_path: str, need_write: bool) -> bool:
        """
        Path fora do workspace. Mesma logica de sempre — so nao imprime
        mais a mensagem de negacao aqui: agent_loop chama on_step("bloqueado",
        ...) automaticamente depois de um retorno False.
        """
        if not interactive:
            return False

        target   = Path(raw_path).expanduser()
        resolved = target.resolve() if target.exists() else target
        tipo = "arquivo" if resolved.is_file() else ("pasta" if resolved.is_dir() else "caminho")
        acao = "escrever em" if need_write else "ler"
        console.print(Panel(
            f"quer {acao} {tipo}:\n[white]{escape(str(resolved))}[/white]",
            title="[warn]permissão de acesso · fora do workspace[/warn]",
            border_style=CLR_WARN,
            padding=(0, 1),
        ))
        console.print()
        console.print(
            f"  [{CLR_OK}]\[s][/{CLR_OK}] sim, só essa vez   "
            f"  [{CLR_WARN}]\[a][/{CLR_WARN}] sim, e lembrar [muted](/workspace)[/muted]   "
            f"  [{CLR_ERR}]\[n][/{CLR_ERR}] nao\n"
        )
        raw = Prompt.ask(
            f"  [{CLR_WARN}]permitir?[/{CLR_WARN}]",
            choices=["s", "a", "n"],
            default="n",
        ).strip().lower()

        if raw in ("a", "auto", "sempre"):
            get_workspace().add_grant(resolved, write=need_write)
            return True
        return raw in ("s", "sim")

    def on_ask_user(pergunta: str, opcoes: list[str] | None = None) -> str:
        """
        Callback injetado em tools INTERACTIVE (ex: entrevista_interativa).
        A tool nao usa input()/print() diretamente — chama isso, que decide
        como perguntar de acordo com o harness (aqui: lista numerada no
        terminal; na TUI vira um modal com botoes).
        """
        console.print()
        console.print(f"  [tool]?[/tool] {escape(pergunta)}")
        if opcoes:
            for i, opt in enumerate(opcoes, 1):
                console.print(f"    [muted]{i})[/muted] {escape(str(opt))}")
            while True:
                escolha = Prompt.ask("  Escolha (número)").strip()
                try:
                    idx = int(escolha) - 1
                    if 0 <= idx < len(opcoes):
                        return opcoes[idx]
                except ValueError:
                    pass
                console.print(f"  [{CLR_ERR}]Opção inválida, tente de novo.[/{CLR_ERR}]")
        return Prompt.ask("  Resposta")

    def on_done(msg: str, steps: int, t_in: int, t_out: int) -> None:
        # garante que não sobrou nenhum live ativo
        live = _live_holder.pop("live", None)
        if live is not None:
            live.stop()

    return {
        "on_step": on_step,
        "_on_queue_action": on_queue_action,  # extraído pelo chamador, não vai pro run_agent
        "on_model_start": on_model_start,
        "on_model_end": on_model_end,
        "on_done": on_done,  
        "on_limit": on_steps_exhausted,   # agent_loop espera on_limit, não on_steps_exhausted
        "on_confirm_tool": on_confirm_tool,
        "on_confirm_path": on_confirm_path,
        "on_ask_user": on_ask_user,
    }


def _is_cloud_model_error(message: str) -> bool:
    """True quando a falha veio do provider de nuvem, não do Ollama local."""
    low = (message or "").lower()
    if "cliente de modelo" in low or "chat/completions" in low:
        return True
    if _SESSION.get("client") is not None and "ollama" not in low:
        return True
    return False


def _provider_label() -> str:
    """Nome legível do provider ativo (para a mensagem de erro)."""
    res = _SESSION.get("resolution")
    spec = getattr(res, "spec", None)
    provider = (getattr(spec, "provider", "") or "").strip()
    return provider or "provider"


def _model_error_hint(message: str) -> str:
    """Traduz a falha do modelo sem assumir que o Ollama inteiro caiu."""
    low = (message or "").lower()
    cloud = _is_cloud_model_error(message)
    provider = _provider_label()

    if cloud:
        if "401" in low or "403" in low or "forbidden" in low or "unauthorized" in low:
            return (
                f"O provider de nuvem '{provider}' recusou a chave "
                f"(HTTP 401/403). Atualize a API key com /connect ou escolha "
                f"outro provider com /model."
            )
        if "402" in low or "payment required" in low or "credits" in low:
            return (
                f"O provider de nuvem '{provider}' está sem crédito/plano "
                f"(HTTP 402). Use /connect para outro provider ou /model para "
                f"escolher um já conectado."
            )
        if "429" in low or "rate limit" in low:
            return (
                f"O provider de nuvem '{provider}' atingiu o limite de uso "
                f"(HTTP 429). Aguarde ou troque com /model."
            )
        if "404" in low or "not found" in low:
            return (
                f"O provider de nuvem '{provider}' não encontrou o modelo. "
                f"Escolha outro com /model ou reconfigure com /connect."
            )
        if "timeout" in low or "timed out" in low:
            return (
                f"O provider de nuvem '{provider}' demorou demais. "
                f"Tente novamente ou troque com /model."
            )
        return (
            f"O provider de nuvem '{provider}' falhou. "
            f"Use /model para trocar ou /connect para atualizar a credencial."
        )

    if "402" in low or "payment required" in low or "credits" in low:
        return (
            "O modelo local recusou por falta de crédito/plano (HTTP 402). "
            "Use /model --local para escolher outro modelo local ou /perfil nuvem."
        )
    if "401" in low or "403" in low or "unauthorized" in low or "forbidden" in low:
        return (
            "O modelo local recusou a autenticação/permissão do Ollama. "
            "Verifique o login no ollama.com ou use outro modelo com /model --local."
        )
    if "404" in low or "not found" in low or "não encontrado" in low:
        return (
            "O modelo não existe mais no Ollama. "
            "Escolha outro com /model --local ou baixe com 'ollama pull <modelo>'."
        )
    if "timeout" in low or "timed out" in low:
        return (
            "O modelo demorou demais para responder. No primeiro load isso é "
            "comum; aumente 'local_timeout' no ciel_config.json (padrão 600s) "
            "ou escolha um modelo menor com /model --local."
        )
    if "connection" in low or "refused" in low or "conexão" in low:
        return "O Ollama não está respondendo. Inicie o serviço e tente novamente."
    return "O modelo não conseguiu responder. Use /model ou /perfil nuvem."


def _resolve_result_message(result: AgentResult) -> str:
    """Mostra a causa real da falha em vez de culpar sempre o Ollama."""
    if result.status == "error":
        mensagem = (result.message or "").strip()
        dica = _model_error_hint(mensagem)
        if mensagem:
            return f"{mensagem}\n\n{dica}"
        return dica
    return result.message


def _print_agent_result_feedback(result: AgentResult) -> None:
    """
    Feedback visual que, no run_agent antigo, saia de dentro do próprio loop
    ao terminar (erro ou "done") — vale pra QUALQUER chamada de
    run_agent, incluindo as aninhadas de _handle_auto_tool (criar tool e
    reexecutar a tarefa), não só a do turno "principal".
    """
    if result.status == "error":
        # o detalhe + dica aparecem no bloco da resposta (via
        # _resolve_result_message); aqui só sinaliza que o turno falhou.
        console.print(f"\n  [{CLR_ERR}]✗ falha no modelo[/{CLR_ERR}]\n")
    elif result.status == "done":
        print_rule()
        print_agent_footer(result.steps)


def _finish_agent_turn(
    result: AgentResult,
    user_input: str,
    tools: dict,
    schema: list,
    model: str,
    agent_info: dict,
    history: list[dict],
    safe: bool,
    session_flags: dict,
    interactive: bool = True,
) -> tuple[str, dict, list]:
    """
    Trata o AgentResult de uma chamada a run_agent: erro de conexao,
    proposta de auto tool (delega a _handle_auto_tool) ou mensagem final.
    Retorna (mensagem_final, tools_atualizado, schema_atualizado) — tools/
    schema so mudam de fato quando o status e "needs_tool".
    """
    _print_agent_result_feedback(result)

    if result.status == "needs_tool":
        return _handle_auto_tool(
            result.proposal, user_input, tools, schema,
            model, agent_info, history, safe=safe,
            session_flags=session_flags, interactive=interactive,
        )

    return _resolve_result_message(result), tools, schema


# ── loop principal da CLI ─────────────────────────────────────────────────────

def _build_create_instruction(proposal: dict) -> str:
    """Monta a instrução de criação de tool a partir da proposta."""
    params_desc = "; ".join(
        f"{p['nome']} ({p.get('tipo', 'str')}): {p.get('descricao', '')}"
        for p in proposal.get("parametros", [])
    )
    return (
        f"Crie a tool '{proposal['nome']}' que: {proposal['descricao']}. "
        + (f"Parâmetros: {params_desc}." if params_desc else "Sem parâmetros além dos necessários.")
    )


def _reload_tools(agent_info: dict, safe: bool) -> tuple[dict, list]:
    """Recarrega tools locais do disco e devolve (tools, schema) filtrados.
    Não inclui tools MCP — use _reload_tools_with_mcp quando o mcp_manager
    estiver disponível para incluir e filtrar servers MCP também.
    """
    all_tools = load_tools()
    tools     = filter_tools(all_tools, agent_info["allowed_tools"])
    tools     = filter_unsafe(tools, safe)
    if normalize_perfil(_SESSION.get("perfil")) == PERFIL_LOCAL:
        tools = filter_local_tools(tools, agent_info)
    if normalize_perfil(_SESSION.get("perfil")) == PERFIL_NUVEM:
        # no perfil nuvem o próprio orquestrador é o modelo da API; chamar o
        # secondary_model seria chamar a si mesmo.
        tools.pop("secondary_model", None)
    return tools, tools_schema(tools)


def _apply_mcp_tools(tools: dict, mcp_manager, agent_info: dict) -> None:
    """
    Injeta tools MCP no dict de tools já filtrado, respeitando
    allowed_mcp_servers do agente. Modifica tools in-place.

    allowed_mcp_servers=None  → todos os servidores visíveis
    allowed_mcp_servers=[]    → nenhum servidor MCP injetado
    allowed_mcp_servers=[...] → só os servidores listados
    """
    if mcp_manager is None:
        return
    allowed_servers = agent_info.get("allowed_mcp_servers")  # None = todos
    mcp_tools = filter_mcp_tools(mcp_manager.all_tools(), allowed_servers)
    tools.update(mcp_tools)


def _connect_agent_mcp(
    mcp_manager,
    agent_info: dict,
    tools: dict,
    show_spinner: bool = False,
) -> None:
    """
    Conecta apenas os servidores MCP listados no agente ativo e injeta
    suas tools em `tools` (in-place). Atualiza o schema depois.

    - allowed_mcp_servers == []       → não conecta nada (ex: general)
    - allowed_mcp_servers == None     → conecta todos (retrocompat.)
    - allowed_mcp_servers == ["x"]    → conecta só "x"

    Desconecta servidores que não pertencem ao agente antes de conectar,
    para que uma troca de agente limpe as tools do anterior.
    """
    allowed = agent_info.get("allowed_mcp_servers")  # [] | None | [...]

    # agente sem MCP (ex: "nenhum" virou [] no agent_loader) — não faz nada
    if allowed is not None and len(allowed) == 0:
        return

    def _do_connect():
        if allowed is None:
            # retrocompatibilidade: agente sem restrição conecta tudo
            return mcp_manager.connect_all()
        return mcp_manager.connect_servers(allowed)

    if show_spinner:
        servers_label = ", ".join(allowed) if allowed else "todos"
        with Live(
            Spinner("dots", text=f" [muted]conectando MCP: {servers_label}…[/muted]"),
            console=console,
            refresh_per_second=10,
            transient=True,
        ):
            mcp_results = _do_connect()
    else:
        mcp_results = _do_connect()

    if not mcp_results:
        return

    ok_count   = sum(1 for v in mcp_results.values() if v)
    fail_count = len(mcp_results) - ok_count

    if ok_count:
        _apply_mcp_tools(tools, mcp_manager, agent_info)

    if fail_count:
        failed_names = [k for k, v in mcp_results.items() if not v]
        console.print(
            f"  [warn]MCP: {fail_count} servidor(es) não conectaram: "
            f"{failed_names}[/warn]\n"
        )


def _handle_auto_tool(
    proposal: dict,
    user_input: str,
    tools: dict,
    schema: list,
    model: str,
    agent_info: dict,
    history: list[dict],
    safe: bool,
    session_flags: dict | None = None,
    interactive: bool = True,
) -> tuple[str, dict, list]:
    """
    Lida com o status="needs_tool" de um AgentResult.

    Pergunta ao usuário entre 3 opções:
      [s] salvar permanente  → tools/<nome>.py  via create_tool
      [t] temporária         → tools/temp/<nome>.py via create_temp_tool
      [n] não criar          → falha normal

    Retorna (mensagem_final, tools_atualizado, schema_atualizado).
    """
    session_flags = session_flags if session_flags is not None else {}

    tool_name = proposal["nome"]
    print_auto_tool_proposal(proposal)

    console.print(
        f"  [bold]{tool_name}[/bold]\n"
        f"  [{CLR_OK}]\[s][/{CLR_OK}] salvar permanente   "
        f"  [{CLR_WARN}]\[t][/{CLR_WARN}] tool temporária   "
        f"  [{CLR_ERR}]\[n][/{CLR_ERR}] não criar\n"
    )
    confirm = Prompt.ask(
        f"[{CLR_WARN}]O que fazer?[/{CLR_WARN}]",
        choices=["s", "t", "n"],
        default="n",
    ).strip().lower()

    if confirm == "n":
        return "⚠ Tarefa não concluída — tool necessária não foi criada.", tools, schema

    # ── decide qual tool de criação usar ─────────────────────────────────────
    is_temp          = (confirm == "t")
    create_tool_name = "create_temp_tool" if is_temp else "create_tool"
    tipo_label       = "temporária" if is_temp else "permanente"

    # verifica se a tool de criação está disponível
    if create_tool_name not in tools:
        console.print(f"  [{CLR_ERR}]tool '{create_tool_name}' não encontrada no registry.[/{CLR_ERR}]")
        return f"⚠ Criação falhou — '{create_tool_name}' não disponível.", tools, schema

    console.print(f"\n  [{CLR_WARN}]criando tool {tipo_label}...[/{CLR_WARN}]")

    create_instruction = _build_create_instruction(proposal)
    # instrução extra pra tool temporária — garante que o modelo usa a tool certa
    if is_temp:
        create_instruction += " Use a tool 'create_temp_tool' para salvar."

    # o usuário já aprovou explicitamente via [s/t/n] acima — passa um
    # trust_state novo (não o session_flags da sessão) só pra essa chamada,
    # pra não repetir o prompt genérico de confirmação aqui nem vazar
    # "confia sempre" pro resto da sessão sem o usuário ter escolhido "auto".
    print_rule("executando")
    create_result = _run_agent_session(
        create_instruction,
        tools,
        schema,
        model,
        agent_info,
        history=None,  # contexto isolado — não contamina histórico da tarefa
        **_run_agent_callbacks({"trust_tool_creation": True}, interactive=interactive),
    )

    create_msg = create_result.message if create_result.status != "needs_tool" else "?"
    console.print(f"  [{CLR_OK}]resultado: {escape(str(create_msg)[:120])}[/{CLR_OK}]\n")

    # ── recarrega e valida ────────────────────────────────────────────────────
    tools_antes        = set(tools.keys())
    new_tools, new_schema = _reload_tools(agent_info, safe)
    tools_novas        = set(new_tools.keys()) - tools_antes

    from tools_registry import TOOLS_DIR, TOOLS_TEMP_DIR
    console.print(f"  [muted]registry: {TOOLS_DIR} | temp: {TOOLS_TEMP_DIR}[/muted]")
    console.print(f"  [muted]tools novas detectadas: {tools_novas or 'nenhuma'}[/muted]\n")

    # aceita o nome da proposta OU qualquer tool nova que apareceu no registry
    tool_criada = tool_name if tool_name in new_tools else (
        next(iter(tools_novas)) if len(tools_novas) == 1 else None
    )

    if not tool_criada:
        tools_dir  = TOOLS_TEMP_DIR if is_temp else TOOLS_DIR
        candidatos = list(tools_dir.glob(f"*{tool_name}*.py"))
        if candidatos:
            console.print(
                f"  [{CLR_WARN}]arquivo encontrado mas não importado: "
                f"{candidatos[0].name} — verifique erros de sintaxe.[/{CLR_WARN}]"
            )
        else:
            console.print(f"  [{CLR_ERR}]nenhum arquivo criado em {tools_dir}[/{CLR_ERR}]")
        return "⚠ Criação da tool falhou — tarefa não concluída.", new_tools, new_schema

    categoria = new_tools[tool_criada].get("categoria", "permanente")
    console.print(
        f"  [{CLR_OK}]tool '{tool_criada}' [{categoria}] carregada. "
        f"Reexecutando tarefa original...[/{CLR_OK}]\n"
    )

    # ── reexecuta tarefa original ─────────────────────────────────────────────
    print_rule("executando")
    retry_result = _run_agent_session(
        user_input,
        new_tools,
        new_schema,
        model,
        agent_info,
        history=history[:-1],
        **_run_agent_callbacks(session_flags, interactive=interactive),
    )

    # registra uso no temp-log se for temporária e executou com sucesso
    # (equivalente ao isinstance(retry_result, str) de antes: só "needs_tool"
    # não conta como uma mensagem final)
    if is_temp and retry_result.status != "needs_tool" and "temp_log" in new_tools:
        try:
            new_tools["temp_log"]["fn"](tool_criada)
        except Exception:
            pass

    # se o retry também pedir tool, não entra em loop
    if retry_result.status == "needs_tool":
        return "⚠ Tarefa não concluída mesmo após criar a tool.", new_tools, new_schema

    if retry_result.status == "done":
        print_rule()
        print_agent_footer(retry_result.steps)

    return _resolve_result_message(retry_result), new_tools, new_schema


def _save_session(
    store: "HistoryStore",
    history: list[dict],
    agent_info: dict,
    model: str,
    agent_id: str,
    console: "Console",
    existing_session_id: int | None = None,
) -> int:
    """
    Salva (ou atualiza) a sessão atual no banco.
    Pede ao modelo um resumo estruturado da conversa (com título embutido).
    Retorna o session_id (novo ou existente).
    """
    # título provisório: primeiras 8 palavras do primeiro turno user
    # (substituído pelo título do resumo se o modelo gerar um)
    first_user  = next((e["content"] for e in history if e["role"] == "user"), "")
    fallback_title = " ".join(first_user.split()[:8]) if first_user else "sem título"

    if existing_session_id is None:
        sid = store.new_session(agent_id, fallback_title)
        # persiste todos os turnos da sessão de uma vez
        for entry in history:
            store.append_turn(sid, entry["role"], entry["content"], entry.get("ts", ""))
    else:
        sid = existing_session_id
        # turnos já foram salvos em tempo real
        sess = store.get_session(sid)
        if sess and not sess["title"]:
            store.update_title(sid, fallback_title)

    # gera resumo + título via modelo
    console.print("  [muted]gerando resumo da sessão…[/muted]")
    try:
        conv_text = "\n".join(
            f"[{'user' if e['role'] == 'user' else 'agente'}] {e['content']}"
            for e in history
        )
        prompt_resumo = (
            "Você é um assistente técnico. Leia a conversa abaixo e produza um resumo "
            "estruturado em português com EXATAMENTE estas três seções:\n\n"
            "TÍTULO: (1 linha curta, máx. 60 chars) — título descritivo da sessão\n"
            "CONTEXTO: (1-3 frases) — o que estava sendo feito e por quê\n"
            "ESTADO: (lista de bullets) — decisões tomadas, tools criadas, arquivos "
            "modificados, problemas resolvidos, pendências\n\n"
            "Seja objetivo e específico. Máximo de 320 palavras.\n\n"
            f"CONVERSA:\n{conv_text[:6000]}"
        )
        messages = [
            {"role": "system", "content": "Responda apenas com o resumo, sem introdução."},
            {"role": "user",   "content": prompt_resumo},
        ]
        import requests as _req
        payload  = {"model": model, "messages": messages, "stream": False}
        resp     = _req.post(OLLAMA_URL, json=payload, timeout=120)
        resp.raise_for_status()
        summary_raw = resp.json()["message"]["content"].strip()

        # extrai o título da primeira linha "TÍTULO: ..."
        title_from_summary = fallback_title
        summary_lines = summary_raw.splitlines()
        clean_lines   = []
        for line in summary_lines:
            if line.upper().startswith("TÍTULO:") or line.upper().startswith("TITULO:"):
                extracted = line.split(":", 1)[1].strip()
                if extracted:
                    title_from_summary = extracted[:60]
            else:
                clean_lines.append(line)
        summary = "\n".join(clean_lines).strip()

        store.update_title(sid, title_from_summary)
        store.save_summary(sid, summary)
        console.print(
            f"  [ok]sessão #{sid} salva.[/ok] "
            f"[muted]{title_from_summary}[/muted]\n"
        )
    except Exception as e:
        console.print(f"  [tool]resumo falhou ({e}), sessão salva sem resumo.[/tool]\n")

    return sid


def run_task_headless(task_path: Path, args) -> int:
    """
    Executa uma task sem abrir o loop interativo.
    Retorna 0 em sucesso, 1 em erro — adequado para cron e scripts.

    Saída: só texto puro, sem rich, para que logs de cron sejam legíveis.
    """
    import logging
    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(message)s",
        level=logging.INFO,
        stream=sys.stdout,
    )
    log = logging.getLogger("ciel.task")
    init_workspace()

    # ── perfil + fallback (mesma decisão da CLI interativa) ────────────────
    _res = llm_runtime.resolve_profile(args.model, None, allow_autostart=True)
    if _res.needs_setup:
        log.error("nenhum modelo disponível: %s", " | ".join(_res.notices))
        return 1
    _apply_profile_resolution(_res, auto_refresh=False)
    for _notice in _res.notices:
        log.info("%s", _notice)
    run_model = "" if _res.client is not None else _res.local_model
    log.info("perfil: %s · modelo: %s", _res.perfil, _res.label)

    # ── carrega task ───────────────────────────────────────────────────────
    task = load_task(task_path)
    if not task:
        log.error("Arquivo '%s' não segue o formato de task.", task_path)
        return 1

    if not is_trusted_task_path(task_path):
        log.error(
            "Task '%s' está fora da pasta tasks/ do projeto. "
            "O modo headless (--task) só executa tasks do próprio projeto "
            "por segurança — use o modo interativo para tasks externas.",
            task_path,
        )
        return 1

    log.info("task: %s (%d ações)", task["nome"], len(task["acoes"]))

    # ── carrega agente e tools ─────────────────────────────────────────────
    try:
        agent_info = load_agent(args.agent, profile=_res.perfil)
    except FileNotFoundError as e:
        log.error("%s", e)
        return 1

    all_tools = load_tools()
    tools     = filter_tools(all_tools, agent_info["allowed_tools"])

    tools = filter_unsafe(tools, args.safe)
    if normalize_perfil(_SESSION.get("perfil")) == PERFIL_LOCAL:
        tools = filter_local_tools(tools, agent_info)
    if normalize_perfil(_SESSION.get("perfil")) == PERFIL_NUVEM:
        tools.pop("secondary_model", None)

    # ── MCP: conecta só os servidores do agente ───────────────────────────
    mcp_manager = MCPManager()
    _connect_agent_mcp(mcp_manager, agent_info, tools, show_spinner=False)

    _mcp_admin_tools = ("mcp_add_server", "mcp_list_servers", "mcp_remove_server")
    for tn in _mcp_admin_tools:
        if tn in tools:
            tools[tn]["fn"].__globals__["_manager"] = mcp_manager

    schema = tools_schema(tools)
    log.info("tools carregadas: %d", len(tools))

    # ── valida tools sugeridas ─────────────────────────────────────────────
    tools_ausentes = []
    for acao in task["acoes"]:
        m = re.search(r"\[tool:\s*(\w+)\]", acao)
        if m and m.group(1) not in tools:
            tools_ausentes.append(m.group(1))
    if tools_ausentes:
        log.warning("tools sugeridas ausentes: %s (o agente tentará suprir)", tools_ausentes)

    # ── executa ────────────────────────────────────────────────────────────
    task_prompt = build_task_prompt(task)
    _task_steps = _task_max_steps(task, _SESSION.get("perfil", "local"))
    use_queue = not getattr(args, "no_queue", False)
    try:
        if use_queue:
            _callbacks = _make_run_callbacks({"trust_tool_creation": args.auto}, interactive=False)
            _on_queue = _callbacks.pop("_on_queue_action", None)
            result = run_task(
                task, tools, schema, run_model, agent_info,
                max_steps=_task_steps,
                mcp_manager=mcp_manager,
                model_client=_res.client,
                profile=_res.perfil,
                on_queue_action=_on_queue,
                **_callbacks,
            )
        else:
            result = run_agent(
                task_prompt, tools, schema, run_model, agent_info,
                max_steps=_task_steps,
                mcp_manager=mcp_manager,
                model_client=_res.client,
                profile=_res.perfil,
                **_run_agent_callbacks({"trust_tool_creation": args.auto}, interactive=False),
            )
    except Exception as e:
        log.error("run_agent falhou: %s", e)
        return 1
    finally:
        mcp_manager.disconnect_all()

    if result.status == "needs_tool":
        log.error("task incompleta — tool necessária não disponível: %s", result)
        return 1

    log.info("tokens: ↑%d ↓%d", result.tokens_in, result.tokens_out)
    log.info("resultado:\n%s", result.message)
    return 0


def _local_model_panel(current_model: str, status) -> str | None:
    """
    Lista os modelos que rodam no Ollama desta máquina e devolve o escolhido.

    Modelos `:cloud` (remotos) ficam de fora: eles dependem da conta no
    ollama.com e são justamente os que costumam devolver 402. Para usar um
    provedor externo, o caminho é `/perfil nuvem` + `/model`.
    """
    local_models = list(status.local_models)

    body: list[str] = []
    if not status.running:
        body += [
            "  [err]Ollama offline[/err]  "
            f"[muted]{escape(status.base_url)}[/muted]",
            "",
            "  [muted]inicie o serviço e tente de novo: ollama serve[/muted]",
        ]
    elif not local_models:
        body += [
            "  [warn]nenhum modelo local instalado[/warn]",
            "",
            "  [muted]baixe um com:[/muted]  [tool]ollama pull gemma3:1b[/tool]",
            "  [muted]ou configure a nuvem:[/muted]  [tool]/perfil nuvem[/tool]",
        ]
    else:
        for i, name in enumerate(local_models):
            marker = "  [ok]← atual[/ok]" if name == current_model else ""
            body.append(
                f"  [{CLR_OK}]{i + 1:2}[/{CLR_OK}]  [tool]{escape(name)}[/tool]{marker}"
            )
        if current_model and current_model not in local_models:
            _tag = "remoto" if status.is_remote(current_model) else "não instalado"
            body += [
                "",
                f"  [muted]atual:[/muted] [tool]{escape(current_model)}[/tool]  "
                f"[warn]({_tag})[/warn]",
            ]

    try:
        from trust.model_manager import get_secondary_status
        _secondary = get_secondary_status()
        _current_res = _SESSION.get("resolution")
        if _current_res is not None and _current_res.mode == "fallback":
            body += [
                "",
                f"  [muted]provider do fallback:[/muted] {_secondary.label}",
                "  [muted]trocar de provider: /perfil nuvem, depois /model[/muted]",
            ]
        else:
            body += [
                "",
                f"  [muted]secundário (tool secondary_model):[/muted] {_secondary.label}",
                "  [muted]/connect configura esse provider de nuvem[/muted]",
            ]
    except Exception:
        pass

    console.print()
    console.print(Panel(
        "\n".join(body),
        title="[tool]modelos locais do Ollama[/tool]",
        border_style=CLR_BORDER,
        padding=(0, 1),
        expand=False,
    ))
    console.print()

    if not local_models:
        return None

    _sel = Prompt.ask(
        "  Número do modelo local (Enter = manter atual)", default=""
    ).strip()
    if not _sel:
        console.print("  [muted]sem alterações.[/muted]\n")
        return None

    try:
        _idx = int(_sel) - 1
        assert 0 <= _idx < len(local_models)
    except Exception:
        console.print(f"  [{CLR_ERR}]opção inválida.[/{CLR_ERR}]\n")
        return None

    _chosen = local_models[_idx]
    if _chosen == current_model:
        console.print("  [muted]já é o modelo atual.[/muted]\n")
        return None
    return _chosen


def _connect_provider_flow() -> bool:
    """
    Fluxo interativo de `/connect` (também usado por `--connect` e pelo
    onboarding quando nenhum modelo está disponível).

    Só salva a credencial em ~/.ciel/secrets.json — ativar continua sendo
    papel do `/model` (ou do fallback automático, que já lê os conectados).
    """
    import getpass as _getpass
    from trust.secrets import secrets as _sm
    from trust.model_manager import activate_provider

    _res_atual = _SESSION.get("resolution")
    _em_fallback = _res_atual is not None and _res_atual.mode == "fallback"
    _orquestrador_cloud = _SESSION.get("perfil") == PERFIL_NUVEM
    console.print()
    if _em_fallback:
        console.print(
            "  [muted]fallback ativo: o provider conectado está sendo usado "
            "como orquestrador até o Ollama local voltar.[/muted]"
        )
    elif _orquestrador_cloud:
        console.print(
            "  [muted]perfil nuvem: o provider conectado vira o orquestrador "
            "da sessão.[/muted]"
        )
    else:
        console.print(
            "  [muted]perfil local: o provider atende a tool secondary_model. "
            "Para usá-lo como orquestrador, /perfil nuvem.[/muted]"
        )

    _prov_path = Path(__file__).parent / "providers.json"
    try:
        _prov_list = json.loads(_prov_path.read_text(encoding="utf-8"))["providers"]
        # `/connect` é para modelos de fora; o Ollama local é escolhido em /model.
        _prov_list = [p for p in _prov_list if p.get("id") != "ollama"]
    except Exception:
        console.print(f"  [{CLR_ERR}]providers.json não encontrado.[/{CLR_ERR}]\n")
        return False

    console.print()
    console.print(Panel(
        "\n".join(
            f"  [{CLR_OK}]{i+1:2}[/{CLR_OK}]  [white]{p['name']}[/white]"
            + (f"  [muted]({p['notes']})[/muted]" if p.get("notes") else "")
            for i, p in enumerate(_prov_list)
        ),
        title="[tool]conectar provedor[/tool]",
        border_style=CLR_BORDER,
        padding=(0, 1),
    ))
    console.print()

    _idx_str = Prompt.ask("  Número do provedor (Enter = cancelar)").strip()
    if not _idx_str:
        console.print("  [muted]cancelado.[/muted]\n")
        return False
    try:
        _idx = int(_idx_str) - 1
        assert 0 <= _idx < len(_prov_list)
    except Exception:
        console.print(f"  [{CLR_ERR}]opção inválida.[/{CLR_ERR}]\n")
        return False

    _prov = _prov_list[_idx]
    _pid = _prov["id"]

    # base_url — usa default ou pede se for custom/vazio
    _default_url = _prov.get("base_url", "")
    if _default_url and _pid != "custom":
        _base_url = _default_url
        console.print(f"  [muted]url:[/muted] {escape(_base_url)}")
    else:
        _base_url = Prompt.ask("  URL base da API").strip()

    # aceita a URL completa do endpoint e guarda só a raiz versionada
    _raw_base = _base_url
    _base_url = normalize_openai_base(_base_url)
    if _base_url and _base_url != _raw_base:
        console.print(
            f"  [muted]base ajustada para:[/muted] {escape(_base_url)}"
        )

    # model — sempre pede, mostra default como sugestão
    _default_model = _prov.get("model", "")
    _suggested = [m for m in (_prov.get("suggested_models") or []) if m]
    if _suggested:
        console.print(
            "  [muted]sugestões gratuitas:[/muted] "
            + "  ·  ".join(escape(m) for m in _suggested)
        )
    _model_prompt = "  Modelo" + (
        f" [muted](Enter = {_default_model})[/muted]" if _default_model else ""
    )
    console.print()
    console.print(_model_prompt)
    _model_name = Prompt.ask("  ❯").strip() or _default_model

    # api key — mascarada, sempre pede se o provedor precisar
    _api_key = ""
    if _prov.get("needs_key", True):
        if _prov.get("key_url"):
            console.print(
                f"  [muted]obtenha sua chave em: {escape(str(_prov['key_url']))}[/muted]"
            )
        console.print()
        _api_key = _getpass.getpass("  API key (oculta): ").strip()

    if not _base_url or not _model_name:
        console.print(f"  [{CLR_ERR}]URL e modelo são obrigatórios.[/{CLR_ERR}]\n")
        return False

    try:
        _sm.save_provider(_pid, base_url=_base_url, model=_model_name, api_key=_api_key)
    except Exception as exc:
        console.print(f"  [{CLR_ERR}]erro ao salvar credencial: {escape(str(exc))}[/{CLR_ERR}]\n")
        return False

    console.print(
        f"  [{CLR_OK}]✓[/{CLR_OK}] [white]{escape(_prov['name'])}[/white] "
        f"configurado — modelo: [tool]{escape(_model_name)}[/tool]"
    )
    console.print(
        "  [muted]credenciais salvas em ~/.ciel/secrets.json "
        "(chave não exibida)[/muted]"
    )

    _act_err = activate_provider(_pid, _model_name, _base_url)
    if _act_err:
        console.print(
            f"  [{CLR_WARN}]~[/{CLR_WARN}] [muted]credencial salva, mas não foi "
            f"possível ativar em ciel_config.json: {escape(str(_act_err))}[/muted]"
        )
    else:
        console.print(
            "  [muted]provider ativo em ciel_config.json[/muted]"
        )

    if _em_fallback:
        console.print(
            "  [muted]provider ativo no fallback. /model escolhe o modelo "
            "local · /perfil nuvem fixa a nuvem[/muted]"
        )
    elif _orquestrador_cloud:
        console.print(
            "  [muted]use /model para trocar entre os providers conectados; "
            "/perfil local volta ao Ollama[/muted]"
        )
    else:
        console.print(
            "  [muted]o provider atende a tool secondary_model. "
            "/model escolhe o modelo local · /perfil nuvem usa o provider "
            "como orquestrador[/muted]"
        )
    console.print()
    return True


def _offer_cloud_setup(local_model: str, perfil_arg: str | None):
    """
    Oferece rodar o `/connect` na hora em que o startup não achou modelo.

    Retorna uma nova `ProfileResolution` se o usuário conectou algo e a
    resolução passou a funcionar; `None` caso contrário.
    """
    if not sys.stdin.isatty():
        return None

    console.print(
        "  [tool]Configurar um provedor de nuvem agora?[/tool]  "
        "[muted](grátis · NVIDIA Build, OpenRouter…)[/muted]"
    )
    try:
        _answer = Prompt.ask(
            "  conectar", choices=["s", "n"], default="s"
        ).strip().lower()
    except (EOFError, KeyboardInterrupt):
        return None
    if _answer != "s":
        return None

    try:
        _connected = _connect_provider_flow()
    except (EOFError, KeyboardInterrupt):
        return None
    if not _connected:
        return None

    return _resolve_session_roles(
        local_model, perfil_arg,
        allow_autostart=False,
        force_probe=True,
    )


def main():
    parser = argparse.ArgumentParser(description="Agent CLI")
    parser.add_argument("--model",       default="",  help="modelo Ollama do perfil local (default: último usado/configurado)")
    parser.add_argument("--perfil",      choices=["local", "nuvem", "cloud", "build"], default=None,
                        help="perfil de modelo da sessão: local | nuvem (default: ciel_config.json)")
    parser.add_argument("--modo",        choices=["chat", "build"], default=None,
                        help="modo da sessão: chat | build (build exige perfil nuvem)")
    parser.add_argument("--agent",       default=DEFAULT_AGENT,  help="persona do agente (nome do .md em /agents)")
    parser.add_argument("--safe",        action="store_true",    help="desabilita tools de execução arbitrária")
    parser.add_argument("--auto",         action="store_true",    help="não pede confirmação antes de create_tool/create_temp_tool rodarem (mesmo que escolher auto no prompt)")
    parser.add_argument("--list-agents", action="store_true",    help="lista agentes disponíveis e sai")
    parser.add_argument("--connect",     action="store_true",    help="configura um provider de nuvem e sai (não precisa de modelo local)")
    parser.add_argument("--task",        metavar="TASK",         help="executa task headless e sai (nome ou caminho .md)")
    parser.add_argument("--no-queue",    action="store_true",    default=False, help="desativa o task_runner (run_agent direto, comportamento antigo)")
    args = parser.parse_args()

    # `--connect` é onboarding de nuvem: não exige Ollama nem agente.
    if args.connect:
        try:
            _ok = _connect_provider_flow()
        except (EOFError, KeyboardInterrupt):
            _ok = False
        sys.exit(0 if _ok else 1)

    # ── contadores de sessão ───────────────────────────────────────────────
    session_tokens_in  = 0
    session_tokens_out = 0

    # dict mutável — o mesmo objeto é passado em toda chamada de run_agent
    # nesta sessão, então escolher "auto" no prompt de confirmação (ou
    # passar --auto) vale até o fim da sessão, não só do turno atual.
    session_flags = {"trust_tool_creation": args.auto}

    # workspace padrão = pasta de onde o ciel foi chamado (cwd) — não a
    # pasta de instalação. Extra grants salvos em sessões anteriores (via
    # /workspace) são recarregados aqui e aparecem no banner logo abaixo.
    init_workspace()

    # ── verificação de ambiente ───────────────────────────────────────────
    # O runtime decide o perfil antes de qualquer bloqueio: se o Ollama não
    # puder atender, o provider de nuvem configurado assume (fallback). Sem
    # Ollama E sem provider, o startup oferece o `/connect` na hora.
    # Avisos informativos são guardados e exibidos após o header.
    # Pulado em --list-agents (não precisa do Ollama); --task tem a própria
    # resolução de perfil dentro de run_task_headless().
    _env_warnings: list[str] = []
    if not args.list_agents and not args.task:
        _modo = args.modo or "chat"
        _perfil_arg = args.perfil
        _explicit_model = (args.model or "").strip()
        if _modo == "build" and _perfil_arg is None:
            _perfil_arg = "nuvem"

        _res = _resolve_session_roles(args.model, _perfil_arg)

        if _res.needs_setup:
            _print_setup_resolution(_res)
            _res = _offer_cloud_setup(args.model, _perfil_arg)
            if _res is None or _res.needs_setup:
                if _res is not None:
                    _print_setup_resolution(_res)
                console.print(
                    "  [muted]dica: [tool]python ciel.py --connect[/tool] "
                    "configura um provider sem abrir a sessão.[/muted]\n"
                )
                sys.exit(1)

        if _modo == "build" and _res.perfil != PERFIL_NUVEM:
            console.print(
                "  [err]✗[/err] o modo build exige o perfil nuvem.\n"
                "  [muted]use --perfil nuvem (ou /perfil nuvem) e tente de novo.[/muted]\n"
            )
            sys.exit(1)

        _apply_profile_resolution(_res, auto_refresh=_res.mode != "cloud")
        if _res.local_model and _res.perfil == PERFIL_LOCAL:
            args.model = _res.local_model
            _start_local_warmup(_res.local_model)
        # Só grava o que o usuário pediu explicitamente; o primeiro modelo
        # achado automaticamente não vira "último usado".
        if _explicit_model and _res.local_model:
            _persist_local_model(_res.local_model)
        _SESSION["modo"] = _modo
        _env_warnings.extend(_resolution_warning_lines(_res))
        _env_warnings.extend(check_environment(
            model=args.model,
            profile=_SESSION["perfil"],
            resolution=_res,
        ))

    if args.list_agents:
        print_agents_list()
        sys.exit(0)

    # ── modo headless: executa task e sai ─────────────────────────────────
    if args.task:
        TASKS_DIR = Path("tasks")
        raw = args.task
        task_path = Path(raw) if raw.endswith(".md") else TASKS_DIR / f"{raw}.md"
        if not task_path.exists():
            # tenta busca por nome parcial
            candidates = find_tasks(raw, TASKS_DIR)
            if not candidates:
                print(f"[erro] task não encontrada: '{raw}'", file=sys.stderr)
                sys.exit(1)
            if len(candidates) > 1:
                print(f"[erro] ambíguo — tasks encontradas: {[c.stem for c in candidates]}", file=sys.stderr)
                sys.exit(1)
            task_path = candidates[0]
        sys.exit(run_task_headless(task_path, args))

    # carrega agente
    try:
        agent_info = load_agent(args.agent, profile=_SESSION["perfil"])
    except FileNotFoundError as e:
        console.print(f"[err]Erro:[/err] {e}")
        sys.exit(1)

    # carrega e filtra tools
    all_tools = load_tools()
    tools = filter_tools(all_tools, agent_info["allowed_tools"])
    tools = filter_unsafe(tools, args.safe)
    if _SESSION["perfil"] == PERFIL_LOCAL:
        tools = filter_local_tools(tools, agent_info)
    if _SESSION["perfil"] == PERFIL_NUVEM:
        tools.pop("secondary_model", None)

    # ── aviso de tools opcionais sem dependência (EXTRA = True) ──────────────
    _missing = get_missing_optional_tools()
    if _missing:
        _count = len(_missing)
        _env_warnings.append(
            f"[warn]~[/warn]  [muted]tools opcionais: {_count} não instalada{'s' if _count > 1 else ''}"
            f"  ·  /tools-extras[/muted]"
        )

    # ── erro real: tools core com ImportError inesperado ─────────────────────
    _broken = get_broken_tools()
    if _broken:
        _bnames = "  ·  ".join(f"{t} ({m})" for t, m in _broken[:3])
        _bextra = f"  (e {len(_broken) - 3} mais)" if len(_broken) > 3 else ""
        _env_warnings.append(
            f"[err]✗[/err]  [muted]deps ausentes em tools core: {_bnames}{_bextra}"
            f"  ·  verifique requirements.txt[/muted]"
        )

    # ── aviso: mesmo nome em tools/ e tools/temp/ (tools/ sempre vence) ───────
    _shadowed = get_shadowed_tools()
    if _shadowed:
        _snames = "  ·  ".join(_shadowed[:3])
        _sextra = f"  (e {len(_shadowed) - 3} mais)" if len(_shadowed) > 3 else ""
        _env_warnings.append(
            f"[warn]~[/warn]  [muted]duplicada em tools/temp/: {_snames}{_sextra}"
            f"  ·  tools/ tem prioridade, a de temp/ está inerte[/muted]"
        )

    # ── header aparece imediatamente, antes de qualquer conexão MCP ─────────────
    mcp_manager = MCPManager()

    # rede de segurança: garante disconnect_all() em QUALQUER saída do
    # processo — /sair já chama isso explicitamente, mas Ctrl+C no prompt
    # (pt_prompt) sai via sys.exit(0) direto, sem passar por lá, e uma
    # exceção não tratada durante o turno também pulava o cleanup. Sem
    # desconectar, os subprocessos MCP e a _read_loop() ficam pendentes
    # quando o interpretador fecha o event loop, gerando os warnings de
    # "Event loop is closed" / "Task was destroyed but it is pending!" no
    # encerramento. disconnect_all() é seguro chamar mais de uma vez
    # (_disconnect_entry só age se entry.client não for None), então não
    # há problema em rodar de novo aqui mesmo se /sair já rodou antes.
    atexit.register(mcp_manager.disconnect_all)

    schema  = tools_schema(tools)
    history: list[dict] = []

    # ── history store ─────────────────────────────────────────────────────────
    store = HistoryStore(DB_PATH)
    current_session_id: int | None = None   # None até o user salvar ou digitar algo
    context_injection: str | None  = None   # resumo de sessão anterior (branch)

    header(args.model, agent_info["name"], tools, safe=args.safe)

    # ── avisos de ambiente (modelo secundário não configurado, etc.) ──────────
    for warning in _env_warnings:
        console.print(f"  {warning}")
    if _env_warnings:
        console.print()

    # ── MCP: conecta só os servidores do agente ativo, pós-banner ───────────
    _connect_agent_mcp(mcp_manager, agent_info, tools, show_spinner=True)
    schema = tools_schema(tools)  # recalcula após possível injeção de tools MCP

    # injeta referência ao manager nas tools administrativas MCP
    # cada tool usa _manager = None + _get_manager() como fallback;
    # aqui sobrescrevemos _manager no escopo global da função para que
    # todas usem o mesmo manager instanciado acima (com o tools dict ativo)
    _mcp_admin_tools = ("mcp_add_server", "mcp_list_servers", "mcp_remove_server")
    for tool_name in _mcp_admin_tools:
        if tool_name in tools:
            tools[tool_name]["fn"].__globals__["_manager"] = mcp_manager

    # ── prompt_toolkit: autocomplete ──────────────────────────────────────────
    CMDS = [
        "/sair", "/limpar", "/novo", "/criar", "/criar agente", "/criar task", "/criar canal whatsapp", "/task", "/tools", "/agente",
        "/modo chat", "/modo build", "/processo", "/processo app_web", "/processo web_projeto", "/processo landing_page", "/processo --retomar", "/processo --analisar",
        "/replicar",
        "/skill import", "/skill run", "/multitask --skill",
        "/subagente",
        "/lab", "/lab salvar",
        "/preview", "/preview start", "/preview stop", "/preview listar",
        "/source", "/source --listar","/source --remover","/source --global","/source --limpar-orfas","/skill", "/limpar-temp",
        "/promover ", "/copiar", "/tokens", "/ajuda",
        "/history", "/history salvar", "/history exportar",
        "/mcp", "/mcp -v",
        "/analisar",
        "/img", "/imagem",
        "/model", "/perfil", "/connect", "/tools-extras",
    ]
    pt_style = PtStyle.from_dict({"prompt": "ansibrightcyan bold"})

    def make_completer(tools_dict: dict) -> WordCompleter:
        tool_names  = list(tools_dict.keys())
        agent_names = [f"/agente {a}" for a in list_agents()]
        task_names   = [f"/task {p.stem}" for p in Path("tasks").glob("*.md")] if Path("tasks").exists() else []
        skill_names    = [f"/skill {p.stem}"    for p in Path("skills").glob("*.md")] if Path("skills").exists() else []
        analisar_names = [f"/analisar {p.stem}" for p in Path("skills").glob("*.md")] if Path("skills").exists() else []
        flow_names     = [f"/multitask {p.stem}" for p in Path("flows").glob("*.md")] if Path("flows").exists() else []
        return WordCompleter(
            CMDS + tool_names + agent_names + task_names
            + skill_names + analisar_names + flow_names,
            sentence=True,
        )

    completer = make_completer(tools)

    def _refresh_profile_if_needed() -> None:
        """
        Reconhece mudanças do Ollama sem reiniciar o Ciel.

        - perfil local e o Ollama desapareceu → fallback para nuvem
          (timeout isolado espera 2 falhas; "connection refused" cai na hora);
        - perfil em fallback e o Ollama voltou → retoma o local sozinho.
        """
        nonlocal tools, schema, completer, agent_info

        if not _SESSION.get("auto_refresh"):
            return
        current = _SESSION.get("resolution")
        if current is None:
            return

        new = llm_runtime.refresh_profile(
            current,
            _SESSION.get("local_model") or args.model,
            allow_autostart=False,
            # sonda fresca: é isso que faz o Ollama subido agora ser
            # reconhecido já no próximo turno, sem reiniciar
            probe_ttl=0.0,
        )
        if new is None:
            return

        if new.needs_setup:
            if not _SESSION.get("warned_local_down"):
                _SESSION["warned_local_down"] = True
                _print_setup_resolution(new)
            return

        if (new.mode, new.perfil, new.label) == (
            current.mode, current.perfil, current.label
        ):
            return

        if current.mode == "local" and new.mode in ("fallback", "local-missing"):
            # "connection refused" é definitivo; timeout pode ser transitório
            definitive = (
                new.reason == "model_missing"
                or "refused" in ((new.ollama.error if new.ollama else "") or "")
            )
            if not definitive:
                misses = int(_SESSION.get("local_miss", 0)) + 1
                _SESSION["local_miss"] = misses
                if misses < 2:
                    return

        _apply_profile_resolution(
            new,
            auto_refresh=True,
            local_intent=(
                True if new.perfil == PERFIL_LOCAL
                else bool(_SESSION.get("local_intent"))
            ),
        )
        if new.local_model:
            args.model = new.local_model
        _SESSION["warned_local_down"] = False

        # skills e regras de comportamento mudam entre local/nuvem
        try:
            agent_info = load_agent(args.agent, profile=new.perfil)
        except FileNotFoundError:
            pass

        tools, schema = _reload_tools(agent_info, args.safe)
        _apply_mcp_tools(tools, mcp_manager, agent_info)
        schema = tools_schema(tools)
        completer = make_completer(tools)

        if new.mode == "local":
            console.print(
                f"  [ok]✓[/ok] Ollama voltou — perfil local reativado "
                f"[muted]({escape(new.label)})[/muted]\n"
            )
        else:
            _print_resolution_notices(new)

    def _reload_provider_config_if_needed() -> None:
        """
        Detecta edição externa do `ciel_config.json` (provider/model) e recria
        o cliente sem exigir reiniciar o Ciel.
        """
        nonlocal tools, schema, completer, agent_info

        sig = _config_signature()
        if sig is None or sig == _SESSION.get("config_signature"):
            return
        _SESSION["config_signature"] = sig

        current = _SESSION.get("resolution")
        if current is None or _SESSION.get("perfil") != PERFIL_NUVEM:
            return   # perfil local já é reavaliado por _refresh_profile_if_needed

        if current.mode == "fallback":
            new = _resolve_session_roles(
                args.model, PERFIL_LOCAL, allow_autostart=False,
            )
        else:
            new = _resolve_session_roles(
                args.model, PERFIL_NUVEM, allow_autostart=False,
            )

        if new.needs_setup:
            _print_setup_resolution(new)
            return

        _apply_profile_resolution(
            new,
            auto_refresh=new.mode != "cloud",
            local_intent=bool(_SESSION.get("local_intent")),
        )
        if new.local_model:
            args.model = new.local_model

        try:
            agent_info = load_agent(args.agent, profile=new.perfil)
        except FileNotFoundError:
            pass
        tools, schema = _reload_tools(agent_info, args.safe)
        _apply_mcp_tools(tools, mcp_manager, agent_info)
        schema = tools_schema(tools)
        completer = make_completer(tools)

        console.print(
            f"  [ok]✓[/ok] configuração recarregada — "
            f"[muted]{escape(new.label)}[/muted]\n"
        )

    while True:
        try:
            user_input = _prompt_user(
                f"{'build' if _SESSION.get('modo') == 'build' else _SESSION['perfil']} ❯ ",
                completer=completer, style=pt_style,
            ).strip()
        except (KeyboardInterrupt, EOFError):
            console.print("\n[muted]até mais.[/muted]")
            sys.exit(0)

        if not user_input:
            continue

        # Reavalia agora, depois que o usuário voltou ao terminal: se ele
        # subiu o Ollama enquanto o prompt estava parado, o turno já usa o
        # perfil local (sem precisar sair e entrar do Ciel).
        _reload_provider_config_if_needed()
        _refresh_profile_if_needed()

        # ── modo build: linguagem natural escolhe um processo nativo ──────
        if _SESSION.get("modo") == "build" and not user_input.startswith("/"):
            _processo = detect_process(user_input)
            if _processo is not None:
                _SESSION["processo_ativo"] = _processo.id
                console.print(
                    f"  [tool]processo:[/tool] [white]{_processo.titulo}[/white]  "
                    f"[muted]{_processo.descricao}[/muted]\n"
                )
                user_input = f"/multitask {_processo.flow} {user_input}"
            else:
                console.print(
                    "  [muted]build: nenhum processo reconhecido; "
                    "respondendo como chat.[/muted]\n"
                )

        if user_input == "/sair":
            # pergunta se quer salvar antes de sair (só se tiver histórico não salvo)
            if history and current_session_id is None:
                console.print("  [muted]salvar esta conversa antes de sair?[/muted] \\[s/n] ", end="")
                try:
                    confirm_save = input().strip().lower()
                except (KeyboardInterrupt, EOFError):
                    confirm_save = "n"
                if confirm_save == "s":
                    current_session_id = _save_session(
                        store, history, agent_info, args.model, args.agent, console
                    )
            console.print("[muted]até mais.[/muted]")
            store.close()
            mcp_manager.disconnect_all()
            break

        if user_input == "/limpar":
            # só limpa a tela — não toca histórico nem sessão
            header(args.model, agent_info["name"], tools, safe=args.safe)
            continue

        if user_input == "/novo":
            # nova sessão: pergunta se salva, descarta histórico e reseta estado
            if history and current_session_id is None:
                console.print("  [muted]salvar a conversa antes de iniciar nova sessão?[/muted] \\[s/n] ", end="")
                try:
                    confirm_save = input().strip().lower()
                except (KeyboardInterrupt, EOFError):
                    confirm_save = "n"
                if confirm_save == "s":
                    _save_session(
                        store, history, agent_info, args.model, args.agent, console
                    )
            history.clear()
            current_session_id = None
            context_injection  = None
            header(args.model, agent_info["name"], tools, safe=args.safe)
            continue

        if user_input == "/tools":
            tbl = Table(box=None, show_header=False, padding=(0, 1))
            tbl.add_column(style="tool",       no_wrap=True)
            tbl.add_column(style="user",         no_wrap=True, min_width=11)
            tbl.add_column(style="muted")
            for name, meta in sorted(tools.items()):
                cat  = meta.get("categoria", "permanente")
                cat_label = f"[temp]" if cat == "temp" else ""
                desc = meta["description"].split("\n")[0][:55]
                tbl.add_row(f"⚙ {name}", cat_label, desc)
            console.print(Panel(tbl, title="[tool]tools[/tool]", border_style=CLR_BORDER, padding=(0,1)))
            console.print()
            continue

        if user_input == "/workspace":
            console.print(Panel(
                "\n".join(f"• {l}" for l in get_workspace().status_lines()),
                title="[tool]workspace[/tool]",
                border_style=CLR_BORDER,
                padding=(0, 1),
            ))
            console.print()
            continue

        if user_input.startswith("/workspace "):
            raw_input_path = user_input[len("/workspace "):].strip()
            target = Path(raw_input_path).expanduser()
            if not target.exists():
                console.print(f"  [{CLR_ERR}]'{raw_input_path}' não existe.[/{CLR_ERR}]")
                console.print()
                continue
            tipo = "arquivo" if target.is_file() else "pasta"
            console.print(Panel(
                f"liberar {tipo}:\n[white]{escape(str(target.resolve()))}[/white]",
                title="[tool]workspace[/tool]",
                border_style=CLR_WARN,
                padding=(0, 1),
            ))
            console.print()
            console.print(
                f"  [{CLR_OK}]\\[l][/{CLR_OK}] leitura   "
                f"  [{CLR_WARN}]\\[e][/{CLR_WARN}] leitura+escrita   "
                f"  [{CLR_ERR}]\\[n][/{CLR_ERR}] cancelar\n"
            )
            raw = Prompt.ask(
                f"  [{CLR_WARN}]permissão[/{CLR_WARN}]",
                choices=["l", "e", "n"],
                default="l",
            ).strip().lower()
            if raw in ("n", "nao", "não", "cancelar"):
                console.print("  [muted]cancelado.[/muted]")
                console.print()
                continue
            write = raw in ("e", "escrita")
            grant = get_workspace().add_grant(target, write=write)
            perms = "leitura+escrita" if grant.write else "somente leitura"
            console.print(f"  [{CLR_OK}]✓[/{CLR_OK}] {tipo} liberado ({perms}): {grant.root}")
            console.print()
            continue

        # ── /modo — alterna chat normal e construção com processos ────────
        if user_input.startswith("/modo"):
            partes = user_input.split(None, 1)
            arg_modo = partes[1].strip().lower() if len(partes) > 1 else ""
            if not arg_modo:
                console.print(Panel(
                    f"  [muted]modo atual:[/muted] "
                    f"[white]{_SESSION.get('modo', 'chat')}[/white]\n"
                    f"  [muted]perfil:[/muted] [white]{_SESSION['perfil']}[/white]\n\n"
                    "  [tool]/modo chat[/tool]   conversa e tarefas normais\n"
                    "  [tool]/modo build[/tool]  construção: escolhe um processo nativo\n\n"
                    "  [muted]build exige perfil nuvem. Use /perfil nuvem.[/muted]",
                    title="[tool]modo[/tool]",
                    border_style=CLR_BORDER,
                    padding=(0, 1),
                    expand=False,
                ))
                console.print()
                continue
            if arg_modo not in ("chat", "build"):
                console.print("  [tool]uso:[/tool] /modo chat  ·  /modo build\n")
                continue
            if arg_modo == "build" and _SESSION["perfil"] != PERFIL_NUVEM:
                console.print(
                    "  [warn]modo build exige perfil nuvem. "
                    "Use /perfil nuvem primeiro.[/warn]\n"
                )
                continue
            _SESSION["modo"] = arg_modo
            console.print(
                f"  [{CLR_OK}]✓[/{CLR_OK}] modo: "
                f"[white]{arg_modo}[/white]\n"
            )
            continue

        # ── /perfil — alterna entre orquestrador local e nuvem ────────────
        if user_input.startswith("/perfil"):
            partes = user_input.split(None, 1)
            arg_perfil = partes[1].strip().lower() if len(partes) > 1 else ""

            if not arg_perfil:
                roles = _SESSION.get("roles")
                spec = getattr(roles, "orchestrator", None)
                _ollama = llm_runtime.probe_ollama(timeout=1.0, force=True)
                _ollama_line = (
                    f"  [muted]ollama:[/muted] "
                    f"{'[ok]● online[/ok]' if _ollama.running else '[err]○ offline[/err]'}"
                    f"  [muted]{escape(_ollama.base_url)}[/muted]"
                )
                if _ollama.running:
                    _model_ok = _ollama.has_model(
                        _SESSION.get("local_model") or args.model
                    )
                    _ollama_line += (
                        f"  ·  [muted]{len(_ollama.models)} modelo(s)[/muted]"
                        + ("" if _model_ok else "  [warn](modelo atual não instalado)[/warn]")
                    )

                body = [
                    f"  [muted]perfil atual:[/muted] "
                    f"[white]{_SESSION['perfil']}[/white]   "
                    f"[muted]modo:[/muted] [white]{_SESSION.get('modo', 'chat')}[/white]",
                    f"  [muted]modelo:[/muted] "
                    f"{_SESSION.get('label') or args.model}",
                    _ollama_line,
                    "",
                    "  [tool]/perfil local[/tool]   Ollama local + tool secondary_model",
                    "  [tool]/perfil nuvem[/tool]   orquestrador no provider de API",
                    "  [tool]/modo build[/tool]     construção com processos nativos",
                    "",
                    "  [muted]se o Ollama não responder ou o modelo recusar a "
                    "chamada, o perfil local cai para a nuvem configurada[/muted]",
                    "  [muted]a troca vale para esta sessão; para iniciar em "
                    "nuvem use --perfil nuvem[/muted]",
                ]
                if spec is not None:
                    body.insert(2, f"  [muted]orquestrador:[/muted] {spec.label}")
                _current_res = _SESSION.get("resolution")
                _health = getattr(_current_res, "health", None)
                if _health is not None and not _health.ok:
                    _detail = " ".join((_health.detail or "").split())[:120]
                    body.insert(3, (
                        f"  [muted]saúde do modelo:[/muted] "
                        f"[err]{escape(_health.label)}[/err]"
                        + (f"  [muted]{escape(_detail)}[/muted]" if _detail else "")
                    ))
                if _current_res is not None and _current_res.mode == "fallback":
                    body.append(
                        "  [warn]fallback automático ativo[/warn]  "
                        "[muted](/perfil local quando o Ollama voltar)[/muted]"
                    )
                console.print(Panel(
                    "\n".join(body),
                    title="[tool]perfil[/tool]",
                    border_style=CLR_BORDER,
                    padding=(0, 1),
                    expand=False,
                ))
                console.print()
                continue

            if arg_perfil not in ("local", "nuvem", "cloud", "build"):
                console.print(
                    "  [tool]uso:[/tool] /perfil local  ·  /perfil nuvem\n"
                )
                continue

            arg_norm = normalize_perfil(arg_perfil)
            _res = _resolve_session_roles(
                args.model, arg_norm,
                allow_autostart=arg_norm == PERFIL_LOCAL,
            )

            if _res.needs_setup:
                _print_setup_resolution(_res)
                console.print(
                    "  [muted]dica: [tool]/connect[/tool] configura um provider "
                    "sem sair do Ciel.[/muted]\n"
                )
                continue

            _apply_profile_resolution(
                _res,
                auto_refresh=arg_norm == PERFIL_LOCAL,
                local_intent=arg_norm == PERFIL_LOCAL,
            )
            if _res.local_model:
                args.model = _res.local_model
                if _res.mode == "local":
                    _start_local_warmup(_res.local_model)

            if _res.perfil != PERFIL_NUVEM and _SESSION.get("modo") == "build":
                _SESSION["modo"] = "chat"
                console.print(
                    "  [warn]modo build exige perfil nuvem — voltando para chat.[/warn]"
                )

            # o prompt do agente (skills/regras) depende do perfil
            try:
                agent_info = load_agent(args.agent, profile=_SESSION["perfil"])
            except FileNotFoundError:
                pass

            tools, schema = _reload_tools(agent_info, args.safe)
            _apply_mcp_tools(tools, mcp_manager, agent_info)
            schema = tools_schema(tools)
            header(
                args.model, agent_info["name"], tools,
                safe=args.safe, clear=False,
            )
            completer = make_completer(tools)

            console.print(
                f"  [{CLR_OK}]✓[/{CLR_OK}] perfil: "
                f"[white]{_SESSION['perfil']}[/white]  ·  "
                f"[muted]{escape(str(_SESSION['label']))}[/muted]"
            )
            if _SESSION["perfil"] == PERFIL_NUVEM:
                console.print(
                    "  [muted]secondary_model oculto nesta sessão; "
                    "o chat usa o provider cloud como orquestrador.[/muted]"
                )
            _print_resolution_notices(_res)
            console.print()
            continue

        if user_input == "/model" or user_input.startswith("/model "):
            _current_res = _SESSION.get("resolution")
            _arg = user_input[len("/model"):].strip()
            _force_local = _arg in ("--local", "local")
            _em_fallback = (
                _current_res is not None and _current_res.mode == "fallback"
            )
            # Perfil local lista o Ollama. No fallback, /model sem argumento
            # mostra providers (é o perfil nuvem); /model --local (ou um nome)
            # abre os modelos locais para recuperar o local.
            _local_intent = (
                _SESSION.get("perfil") != PERFIL_NUVEM
                or bool(_SESSION.get("local_intent"))
                or _force_local
                or (_em_fallback and bool(_arg) and not _arg.startswith("-"))
            )

            # ── perfil local: escolhe entre os modelos do Ollama ───────────
            if _local_intent:
                _wanted = "" if _force_local else _arg
                if not _wanted:
                    _ollama_status = llm_runtime.probe_ollama(
                        timeout=1.0, force=True
                    )
                    _wanted = _local_model_panel(
                        _SESSION.get("local_model") or args.model,
                        _ollama_status,
                    )
                    if not _wanted:
                        continue

                _res = _resolve_session_roles(
                    _wanted, PERFIL_LOCAL,
                    allow_autostart=False,
                    force_probe=True,
                )
                if _res.needs_setup or _res.mode != "local":
                    if _res.needs_setup:
                        _print_setup_resolution(_res)
                    else:
                        _print_resolution_notices(_res)
                    console.print(
                        f"  [warn]'{escape(_wanted)}' não pôde ser usado — "
                        f"mantendo o modelo atual.[/warn]\n"
                    )
                    continue

                args.model = _wanted
                _apply_profile_resolution(_res, auto_refresh=True, local_intent=True)
                _persist_local_model(_wanted)
                _start_local_warmup(_wanted)
                _SESSION["warned_local_down"] = False
                console.print(
                    f"  [{CLR_OK}]✓[/{CLR_OK}] modelo local: "
                    f"[tool]{escape(_wanted)}[/tool]\n"
                )
                continue

            # ── perfil nuvem: providers externos (comportamento atual) ─────
            if user_input.startswith("/model "):
                console.print(
                    "  [muted]no perfil nuvem, /model sem argumento escolhe "
                    "o provider. Para trocar o modelo local, use /perfil local.[/muted]\n"
                )
                continue

            from trust.model_manager import (
                list_configured_providers,
                get_secondary_status,
                activate_provider,
            )

            _entries = [
                entry for entry in list_configured_providers()
                if entry.provider_id != "ollama"
            ]
            _status  = get_secondary_status()
            _ollama  = llm_runtime.probe_ollama(timeout=1.0, force=True)
            _local_model = _SESSION.get("local_model") or args.model
            _current_res = _SESSION.get("resolution")

            if _ollama.running:
                _local_state = f"[ok]● online[/ok]  [muted]{len(_ollama.models)} modelo(s)[/muted]"
                if not _ollama.has_model(_local_model):
                    _local_state += "  [warn](modelo não instalado)[/warn]"
                _health = getattr(_current_res, "health", None)
                if _health is not None and not _health.ok:
                    _local_state += f"  [warn]({escape(_health.label)})[/warn]"
            else:
                _local_state = f"[err]○ offline[/err]  [muted]{escape(_ollama.base_url)}[/muted]"

            _body_lines = [
                f"  [muted]local      [/muted]  [tool]{escape(_local_model)}[/tool]"
                f"  {_local_state}",
                f"  [muted]secundário [/muted]  {_status.label}",
            ]
            if _current_res is not None and _current_res.mode == "fallback":
                _body_lines.append(
                    "  [warn]perfil atual em fallback[/warn]  "
                    "[muted](Ollama indisponível)[/muted]"
                )
                _body_lines.append(
                    "  [muted]modelos locais do Ollama: [/muted]"
                    "[tool]/model --local[/tool]"
                )

            if _entries:
                _body_lines += ["", "  [muted]providers configurados:[/muted]"]
                for _i, _e in enumerate(_entries):
                    _key_badge = "" if _e.has_key else "  [muted](sem chave)[/muted]"
                    _act_badge = "  [ok]← ativo[/ok]" if _e.is_active else ""
                    _body_lines.append(
                        f"  [{CLR_OK}]{_i + 1:2}[/{CLR_OK}]"
                        f"  [white]{_e.provider_id}[/white]"
                        f"  [tool]{_e.short_model}[/tool]"
                        f"{_key_badge}{_act_badge}"
                    )
                _body_lines += ["", "  [muted]/connect[/muted]  adicionar ou atualizar provider"]
                _body_lines.append(
                    "  [muted]modelos do Ollama: /perfil local, depois /model[/muted]"
                )
            else:
                _body_lines += [
                    "",
                    "  [muted]nenhum provider configurado"
                    " — use[/muted] [tool]/connect[/tool] [muted]para adicionar[/muted]",
                ]

            console.print()
            console.print(Panel(
                "\n".join(_body_lines),
                title="[tool]modelo[/tool]",
                border_style=CLR_BORDER,
                padding=(0, 1),
                expand=False,
            ))
            console.print()

            if not _entries:
                continue

            _sel = Prompt.ask(
                "  Número para ativar (Enter = manter atual)",
                default="",
            ).strip()

            if not _sel:
                console.print("  [muted]sem alterações.[/muted]")
                console.print()
                continue

            try:
                _sel_idx = int(_sel) - 1
                assert 0 <= _sel_idx < len(_entries)
            except Exception:
                console.print(f"  [{CLR_ERR}]opção inválida.[/{CLR_ERR}]")
                console.print()
                continue

            _chosen = _entries[_sel_idx]
            if _chosen.is_active:
                console.print("  [muted]já é o provider ativo.[/muted]")
                console.print()
                continue

            _err = activate_provider(_chosen.provider_id, _chosen.model, _chosen.base_url)
            if _err:
                console.print(f"  [{CLR_ERR}]erro ao salvar: {_err}[/{CLR_ERR}]")
            else:
                console.print(
                    f"  [{CLR_OK}]✓[/{CLR_OK}] modelo secundário atualizado  "
                    f"[white]{_chosen.provider_id}[/white] · [tool]{_chosen.short_model}[/tool]"
                )
                console.print(
                    "  [muted]salvo em ciel_config.json"
                    " · chave lida de ~/.ciel/secrets.json[/muted]"
                )
                _current_res = _SESSION.get("resolution")
                if _current_res is not None and _current_res.mode == "fallback":
                    _new_res = _resolve_session_roles(
                        args.model, "local",
                        allow_autostart=False,
                    )
                    if not _new_res.needs_setup and _new_res.mode == "fallback":
                        _apply_profile_resolution(
                            _new_res,
                            auto_refresh=True,
                            local_intent=bool(_SESSION.get("local_intent")),
                        )
                        console.print(
                            f"  [{CLR_OK}]✓[/{CLR_OK}] fallback agora usa: "
                            f"[muted]{escape(_new_res.label)}[/muted]"
                        )
                elif _SESSION.get("perfil") == PERFIL_NUVEM:
                    # troca de provider no perfil nuvem precisa recriar o
                    # cliente do orquestrador agora — senão a sessão continua
                    # batendo no provider/chave antigos até reiniciar.
                    _new_res = _resolve_session_roles(
                        args.model, PERFIL_NUVEM,
                        allow_autostart=False,
                        force_probe=True,
                    )
                    if not _new_res.needs_setup:
                        _apply_profile_resolution(_new_res, auto_refresh=False)
                        console.print(
                            f"  [{CLR_OK}]✓[/{CLR_OK}] orquestrador agora usa: "
                            f"[muted]{escape(_new_res.label)}[/muted]"
                        )
                else:
                    # perfil local: o provider ativo atende o secondary_model
                    try:
                        from llm.roles import load_roles
                        _SESSION["roles"] = load_roles(
                            args.model, perfil=PERFIL_LOCAL
                        )
                    except Exception:
                        pass
            console.print()
            continue

        if user_input == "/connect":
            # ── configuração de provedor de modelo secundário ──────────────
            if _connect_provider_flow():
                _current_res = _SESSION.get("resolution")
                if _current_res is not None and _current_res.mode == "fallback":
                    # o provider recém-conectado pode ser o novo fallback
                    _new_res = _resolve_session_roles(
                        args.model, "local",
                        allow_autostart=False,
                        force_probe=True,
                    )
                    if not _new_res.needs_setup and _new_res.mode == "fallback":
                        _apply_profile_resolution(
                            _new_res,
                            auto_refresh=True,
                            local_intent=bool(_SESSION.get("local_intent")),
                        )
                        console.print(
                            f"  [{CLR_OK}]✓[/{CLR_OK}] fallback atualizado: "
                            f"[muted]{escape(_new_res.label)}[/muted]"
                        )
                        console.print()
                elif _SESSION.get("perfil") == PERFIL_NUVEM:
                    # perfil nuvem explícito: o provider ativo é o orquestrador
                    _new_res = _resolve_session_roles(
                        args.model, PERFIL_NUVEM,
                        allow_autostart=False,
                        force_probe=True,
                    )
                    if not _new_res.needs_setup:
                        _apply_profile_resolution(_new_res, auto_refresh=False)
                        console.print(
                            f"  [{CLR_OK}]✓[/{CLR_OK}] orquestrador atualizado: "
                            f"[muted]{escape(_new_res.label)}[/muted]"
                        )
                        console.print()
                else:
                    # perfil local: o provider ativo atende o secondary_model
                    try:
                        from llm.roles import load_roles
                        _SESSION["roles"] = load_roles(
                            args.model, perfil=PERFIL_LOCAL
                        )
                    except Exception:
                        pass
                _SESSION["config_signature"] = _config_signature()
            continue

        if user_input == "/tools-extras":
            # tools extras carregadas com sucesso (EXTRA = True no módulo)
            _loaded_extras = {
                name: meta for name, meta in tools.items()
                if meta.get("extra", False)
            }
            # tools extras que falharam por dep ausente
            _missing_extras = {name: mod for name, mod in get_missing_optional_tools()}

            tbl = Table(box=None, show_header=False, padding=(0, 1))
            tbl.add_column(no_wrap=True)
            tbl.add_column(style="tool", no_wrap=True)
            tbl.add_column(style="muted")

            # exibe carregadas primeiro, depois as ausentes
            for _tname, _tmeta in sorted(_loaded_extras.items()):
                _desc = _tmeta["description"].split("\n")[0][:52]
                _reqs = "  ·  ".join(_tmeta.get("requirements", []))
                _reqs_str = f"  [muted]({_reqs})[/muted]" if _reqs else ""
                tbl.add_row("[ok]✓[/ok]", _tname, f"{_desc}{_reqs_str}")

            for _tname, _tmod in sorted(_missing_extras.items()):
                tbl.add_row("[muted]○[/muted]", _tname, f"falta: {_tmod}")

            console.print(Panel(
                tbl,
                title="[tool]tools opcionais[/tool]",
                border_style=CLR_BORDER,
                padding=(0, 1),
                expand=False,
            ))
            console.print(
                f"  [muted]para instalar:[/muted]  pip install -r requirements-extras.txt\n"
                f"  [muted]ativar / desativar tools  →  em breve[/muted]\n"
            )
            continue

        if user_input in ("/mcp", "/mcp -v"):
            verbose = user_input == "/mcp -v"
            servers = mcp_manager.list_servers()
            if not servers:
                console.print("  [muted]nenhum servidor MCP configurado.[/muted]")
                console.print("  [muted]use mcp_add_server para adicionar.[/muted]\n")
            else:
                allowed_servers = agent_info.get("allowed_mcp_servers")  # None = todos
                def _server_active(name: str) -> bool:
                    return allowed_servers is None or name in allowed_servers

                tbl = Table(box=None, show_header=False, padding=(0, 1))
                tbl.add_column(style="ok",    no_wrap=True)
                tbl.add_column(style="tool",  no_wrap=True)
                tbl.add_column(style="muted", no_wrap=True)
                tbl.add_column(style="muted", no_wrap=True)
                tbl.add_column(style="muted")
                for s in servers:
                    icon   = "●" if s["connected"] else "○"
                    active = _server_active(s["name"])
                    agent_badge = (
                        f"[ok]ativo[/ok]"
                        if active else
                        f"[muted]desativado ({agent_info['id']})[/muted]"
                    )
                    tbl.add_row(icon, s["name"], f"[{s['type']}]", agent_badge, s["status"])
                    if verbose and s["tools"]:
                        for t in s["tools"]:
                            tool_badge = "" if active else "[muted]✗[/muted]"
                            tbl.add_row("", f"  • {t}", "", tool_badge, "")
                    if s["error"]:
                        tbl.add_row("", f"  ⚠ {s['error']}", "", "", "")
                console.print(Panel(tbl, title="[tool]MCP servers[/tool]", border_style=CLR_BORDER, padding=(0,1)))
            console.print()
            continue

        if user_input == "/agente":
            n = len(history)
            hist_info = f"{n} mensagens no histórico" if n else "histórico vazio"
            console.print(
                f"  [ok]{agent_info['name']}[/ok]  "
                f"[muted]{agent_info['description']}[/muted]\n"
                f"  [muted]{hist_info}[/muted]\n"
            )
            continue

        if user_input == "/tokens":
            total = session_tokens_in + session_tokens_out
            console.print(
                f"\n  [muted]tokens desta sessão:[/muted]\n"
                f"  [user]entrada:[/user]  {session_tokens_in:,}\n"
                f"  [user]saída:[/user]    {session_tokens_out:,}\n"
                f"  [user]total:[/user]    {total:,}\n"
            )
            continue

        if user_input.startswith("/agente "):
            novo_nome = user_input.split(" ", 1)[1].strip()
            if not novo_nome:
                continue

            # mesmo agente — só informa
            if novo_nome == agent_info.get("id", args.agent):
                console.print(
                    f"  [muted]agente atual já é '{novo_nome}'.[/muted]\n"
                )
                continue

            # tenta carregar antes de perguntar
            try:
                novo_agent_info = load_agent(
                    novo_nome, profile=_SESSION["perfil"]
                )
            except FileNotFoundError:
                agentes_disponiveis = list_agents()
                console.print(
                    f"  [{CLR_ERR}]agente '{novo_nome}' não encontrado.[/{CLR_ERR}]\n"
                    f"  [muted]disponíveis: {', '.join(agentes_disponiveis)}[/muted]\n"
                )
                continue

            # confirmação com info do histórico atual
            n = len(history)
            hist_aviso = (
                f"{n} mensagem{'ns' if n != 1 else ''} serão descartadas"
                if n else "histórico vazio"
            )
            console.print(
                f"  trocar para [ok]{novo_agent_info['name']}[/ok]? "
                f"[muted]{hist_aviso}.[/muted] \\[s/n] ",
                end=" "
            )
            try:
                confirm = input().strip().lower()
            except (KeyboardInterrupt, EOFError):
                confirm = "n"

            if confirm != "s":
                console.print("  [muted]cancelado.[/muted]\n")
                continue

            # pergunta se quer salvar o histórico atual antes de descartar
            if history and current_session_id is None:
                console.print(
                    "  [muted]salvar a conversa atual antes de trocar?[/muted] \\[s/n] ",
                    end=""
                )
                try:
                    confirm_save = input().strip().lower()
                except (KeyboardInterrupt, EOFError):
                    confirm_save = "n"
                if confirm_save == "s":
                    _save_session(
                        store, history, agent_info, args.model, args.agent, console
                    )

            # troca efetiva — nova sessão
            agent_info = novo_agent_info
            args.agent = novo_nome
            tools, schema = _reload_tools(agent_info, args.safe)
            # desconecta servidores do agente anterior e conecta os do novo
            mcp_manager.disconnect_all()
            _connect_agent_mcp(mcp_manager, agent_info, tools, show_spinner=True)
            schema = tools_schema(tools)
            history.clear()
            current_session_id = None
            context_injection  = None
            header(args.model, agent_info["name"], tools, safe=args.safe)
            completer = make_completer(tools)
            continue

        # ── /history ──────────────────────────────────────────────────────────
        if user_input in ("/history", ) or user_input.startswith("/history "):
            parts   = user_input.split(None, 1)
            subcmd  = parts[1].strip() if len(parts) > 1 else ""

            # /history salvar
            if subcmd == "salvar":
                if not history:
                    console.print("  [muted]nenhuma conversa para salvar.[/muted]\n")
                else:
                    current_session_id = _save_session(
                        store, history, agent_info, args.model, args.agent,
                        console, existing_session_id=current_session_id,
                    )
                continue

            # /history exportar
            if subcmd == "exportar":
                if current_session_id is None:
                    console.print("  [tool]salve a conversa primeiro com /history salvar[/tool]\n")
                else:
                    try:
                        out = store.export_markdown(current_session_id)
                        console.print(f"  [ok]exportado:[/ok] [white]{out}[/white]\n")
                    except Exception as e:
                        console.print(f"  [err]erro ao exportar: {e}[/err]\n")
                continue

            # /history <agent> ou /history (todas)
            agent_filter = subcmd if subcmd and subcmd not in ("salvar", "exportar") else None
            sessions = store.list_sessions(agent_filter)

            if not sessions:
                msg = f"nenhuma sessão salva para '{agent_filter}'." if agent_filter else "nenhuma sessão salva ainda."
                console.print(f"  [muted]{msg}[/muted]\n")
                continue

            title_line = f"histórico — {agent_filter}" if agent_filter else "histórico — todos os agentes"
            picked = SessionPicker(sessions, title=title_line).run()

            if picked is None:
                console.print("  [muted]cancelado.[/muted]\n")
                continue

            # mostra a conversa selecionada
            turns = store.get_turns(picked["id"])
            session_title = picked["title"] or f"sessão #{picked['id']}"
            console.print()
            console.print(f"[muted]══ {session_title} ══[/muted]\n")
            for turn in turns:
                print_history_entry(turn["role"], turn["content"], turn["ts"])

            # pergunta o que fazer com ela
            console.print(
                "  [muted]"
                "[b] branch (retomar com resumo)   "
                "[e] exportar .md   "
                "[d] deletar   "
                "[enter] voltar"
                "[/muted]\n"
            )
            try:
                action = input("  ação: ").strip().lower()
            except (KeyboardInterrupt, EOFError):
                action = ""

            if action == "b":
                # ramifica: nova sessão filha, injeta resumo no contexto
                summary = picked["summary"]
                if not summary:
                    console.print(
                        "  [tool]esta sessão não tem resumo. "
                        "O branch vai iniciar sem contexto anterior.[/tool]\n"
                    )
                    context_injection = None
                else:
                    context_injection = build_context_injection(
                        summary, picked["title"] or "", picked["agent_id"]
                    )
                    console.print(
                        f"  [ok]resumo injetado no contexto.[/ok] "
                        f"[muted](~{len(summary.split())} palavras)[/muted]\n"
                    )

                # troca de agente se necessário
                if picked["agent_id"] != agent_info.get("id", args.agent):
                    try:
                        agent_info = load_agent(
                            picked["agent_id"], profile=_SESSION["perfil"]
                        )
                        args.agent = picked["agent_id"]
                        tools, schema = _reload_tools(agent_info, args.safe)
                        _apply_mcp_tools(tools, mcp_manager, agent_info)
                        schema = tools_schema(tools)
                        completer = make_completer(tools)
                        console.print(f"  [ok]agente trocado para '{agent_info['name']}'[/ok]\n")
                    except FileNotFoundError:
                        console.print(
                            f"  [tool]agente '{picked['agent_id']}' não encontrado, "
                            f"mantendo agente atual.[/tool]\n"
                        )

                history.clear()
                current_session_id = store.branch_session(
                    picked["id"], agent_info.get("id", args.agent),
                    title=f"[branch] {picked['title'] or ''}"
                )
                header(args.model, agent_info["name"], tools, safe=args.safe, clear=False)
                if context_injection:
                    console.print(
                        Panel(
                            f"[muted]{escape(context_injection[:400])}…[/muted]",
                            title="[user]contexto injetado[/user]",
                            border_style=CLR_BORDER,
                            padding=(0, 1),
                        )
                    )
                    console.print()

            elif action == "e":
                try:
                    out = store.export_markdown(picked["id"])
                    console.print(f"  [ok]exportado:[/ok] [white]{out}[/white]\n")
                except Exception as e:
                    console.print(f"  [err]erro: {e}[/err]\n")

            elif action == "d":
                console.print(f"  [err]deletar sessão '{picked['title']}'?[/err] \\[s/n] ", end="")
                try:
                    confirm_del = input().strip().lower()
                except (KeyboardInterrupt, EOFError):
                    confirm_del = "n"
                if confirm_del == "s":
                    store.delete_session(picked["id"])
                    console.print("  [muted]sessão removida.[/muted]\n")
                else:
                    console.print("  [muted]cancelado.[/muted]\n")
            continue

        # ── /source ──────────────────────────────────────────────────────────
        if user_input == "/source --listar":
            aid = agent_info.get("id", args.agent)
            sid = str(current_session_id) if current_session_id else None

            from knowledge.db import list_sources
            sources = list_sources(agent_id=aid, session_id=sid)

            if not sources:
                console.print("  [muted]nenhuma fonte indexada.[/muted]\n")
            else:
                console.print(f"  [white]{len(sources)} fonte(s):[/white]\n")
                for s in sources:
                    escopo = "[tool]compartilhada[/tool]" if s["session_id"] == "_shared" else f"[muted]sessão {s['session_id']}[/muted]"
                    console.print(
                        f"  [user]id={s['id']}[/user]  {s['filename']}  "
                        f"({s['n_chunks']} chunks · {escopo})"
                    )
                    if s.get("summary"):
                        resumo = s["summary"][:80].replace("\n", " ")
                        console.print(f"         [muted]↳ {resumo}…[/muted]")
                console.print()
            continue
        if user_input == "/source --limpar-orfas":
            from knowledge.db import cleanup_orphan_sources
            n = cleanup_orphan_sources()
            if n:
                console.print(f"  [ok]✓ {n} sessão(ões) órfã(s) removida(s) do knowledge.db[/ok]\n")
            else:
                console.print("  [muted]nenhuma fonte órfã encontrada.[/muted]\n")
            continue

        if user_input.startswith("/source --remover "):
            partes = user_input.split()
            if len(partes) < 3 or not partes[2].isdigit():
                console.print("  [tool]uso: /source --remover <id>[/tool]\n")
                continue

            source_id = int(partes[2])
            aid = agent_info.get("id", args.agent)

            from knowledge.db import get_source, delete_source
            source = get_source(source_id)

            if not source:
                console.print(f"  [err]fonte id={source_id} não encontrada.[/err]\n")
            elif source["agent_id"] != aid:
                console.print(f"  [err]fonte id={source_id} não pertence ao agente '{aid}'.[/err]\n")
            else:
                # se for cache de URL, apaga o arquivo local
                filepath = source.get("filepath", "")
                cache_path = Path(filepath)
                if "cache" in cache_path.parts:
                    try:
                        cache_path.unlink(missing_ok=True)
                        # remove a pasta da sessão se ficou vazia
                        if cache_path.parent.exists() and not any(cache_path.parent.iterdir()):
                            cache_path.parent.rmdir()
                    except Exception:
                        pass
                delete_source(source_id)
                console.print(
                    f"  [ok]✓ fonte removida[/ok] "
                    f"[muted](id={source_id} · {source['filename']})[/muted]\n"
                )
            continue

        if user_input.startswith("/source "):
            partes = user_input.split()
            eh_global = "--global" in partes
            partes_sem_flag = [p for p in partes[1:] if p != "--global"]
            print(partes, " ", partes_sem_flag)

            if not partes_sem_flag:
                console.print("  [tool]uso: /source <arquivo|url> [--global][/tool]\n")
                continue

            caminho = " ".join(partes_sem_flag)
            aid = agent_info.get("id", args.agent)

            if eh_global:
                sid = "_shared"
            else:
                if current_session_id is None:
                    current_session_id = store.new_session(
                        agent_id=aid,
                        title=f"sessão {datetime.now().strftime('%d/%m %H:%M')}",
                    )
                    console.print(f"  [muted]sessão criada (id={current_session_id})[/muted]")
                sid = str(current_session_id)

            escopo = "compartilhada" if eh_global else f"sessão {sid}"

            # ── NOVO: detecta URL ──────────────────────────────────────────
            eh_url = caminho.startswith(("http://", "https://"))

            if eh_url:
                console.print(f"  [muted]baixando e indexando '{caminho}'…[/muted]")
                console.print(f"  [muted]debug: agent_id='{aid}' session_id='{sid}'[/muted]")
                try:
                    from knowledge.ingest_url import ingest_url
                    source_id = ingest_url(
                        url        = caminho,
                        agent_id   = aid,
                        session_id = sid,
                        verbose    = False,
                    )
                    console.print(
                        f"  [ok]✓ URL indexada[/ok] "
                        f"[muted](id={source_id} · {escopo})[/muted]\n"
                    )
                except ValueError as e:
                    console.print(f"  [err]URL inválida: {e}[/err]\n")
                except RuntimeError as e:
                    console.print(f"  [err]erro ao baixar URL: {e}[/err]\n")
                except Exception as e:
                    console.print(f"  [err]erro ao indexar: {e}[/err]\n")
            # ── comportamento original: arquivo local ──────────────────────
            else:
                console.print(f"  [muted]indexando '{caminho}'…[/muted]")
                console.print(f"  [muted]debug: agent_id='{aid}' session_id='{sid}'[/muted]")
                try:
                    from knowledge.ingest import ingest
                    source_id = ingest(
                        filepath   = caminho,
                        agent_id   = aid,
                        session_id = sid,
                        verbose    = False,
                    )
                    console.print(
                        f"  [ok]✓ fonte indexada[/ok] "
                        f"[muted](id={source_id} · {escopo})[/muted]\n"
                    )
                except FileNotFoundError:
                    console.print(f"  [err]arquivo não encontrado: '{caminho}'[/err]\n")
                except Exception as e:
                    console.print(f"  [err]erro ao indexar: {e}[/err]\n")
            continue        

        # ── /skill ───────────────────────────────────────────────────────────
        if user_input == "/skill":
            SKILLS_DIR = Path("skills")
            if not SKILLS_DIR.exists() or not list(SKILLS_DIR.glob("*.md")):
                console.print("  [muted]nenhuma skill disponível em skills/[/muted]\n")
            else:
                console.print("\n[tool]skills disponíveis:[/tool]")
                for sk in sorted(SKILLS_DIR.glob("*.md")):
                    # extrai descrição (primeira linha não-título)
                    try:
                        lines = sk.read_text(encoding="utf-8").splitlines()
                        desc = ""
                        past = False
                        for ln in lines:
                            s = ln.strip()
                            if not past:
                                if s.startswith("#"):
                                    past = True
                                continue
                            if s:
                                desc = s[:70]
                                break
                    except Exception:
                        desc = ""
                    console.print(f"  [user]{sk.stem}[/user]  [muted]{desc}[/muted]")
                console.print()
            continue

        _skill_sub = (
            user_input.split(None, 2)[1].lower()
            if user_input.startswith("/skill ") and len(user_input.split(None, 2)) > 1
            else ""
        )
        if user_input.startswith("/skill ") and _skill_sub not in (
            "run", "import", "list", "listar",
        ):
            partes       = user_input.split(None, 2)   # ['/skill', nome, prompt?]
            skill_name   = partes[1].strip() if len(partes) > 1 else ""
            skill_prompt = partes[2].strip() if len(partes) > 2 else ""
            skill_path   = Path("skills") / f"{skill_name}.md"

            if not skill_name:
                console.print("  [tool]uso: /skill <nome> <prompt>[/tool]\n")
                continue

            if not skill_path.exists():
                console.print(f"  [err]skill '{skill_name}' não encontrada em skills/[/err]\n")
                continue

            # /skill <nome> sem prompt — só exibe a skill
            if not skill_prompt:
                content = skill_path.read_text(encoding="utf-8")
                console.print(Panel(
                    escape(content[:800]) + ("[muted]…[/muted]" if len(content) > 800 else ""),
                    title=f"[tool]skill: {skill_name}[/tool]",
                    border_style=CLR_BORDER,
                    padding=(0, 1),
                ))
                console.print()
                continue

            # /skill <nome> <prompt> — delega ao agente com skill ativa

            if _SESSION.get("perfil") == PERFIL_NUVEM:
                # no perfil nuvem o orquestrador é o modelo principal: a skill
                # entra no prompt dele, não numa chamada ao secondary_model.
                from skill_loader import load_text

                skill_text = load_text(skill_name) or ""
                injected = f"{skill_prompt}\n\n## Skill ativa: {skill_name}\n\n{skill_text}"
            else:
                # Monta um prompt que instrui o orquestrador a usar a skill
                injected = (
                    f"{skill_prompt}\n\n"
                    f"[instrução do sistema: use a tool secondary_model "
                    f"com skill=\"{skill_name}\"]"
                )

            ts = datetime.now().strftime("%a %H:%M")
            history.append({"role": "user", "content": f"/skill {skill_name} {skill_prompt}", "ts": ts})
            print_history_entry("user", f"[skill: {skill_name}] {skill_prompt}", ts)

            if current_session_id is not None:
                store.append_turn(current_session_id, "user", injected, ts)

            agent_result = _run_agent_session(
                injected, tools, schema, args.model, agent_info,
                history=history[:-1],
                session_id=str(current_session_id) if current_session_id else None,
                **_run_agent_callbacks(session_flags),
            )
            t_in  = agent_result.tokens_in
            t_out = agent_result.tokens_out
            session_tokens_in  += t_in
            session_tokens_out += t_out

            result, tools, schema = _finish_agent_turn(
                agent_result, injected, tools, schema,
                args.model, agent_info, history, safe=args.safe,
                session_flags=session_flags,
            )
            header(args.model, agent_info["name"], tools, safe=args.safe, clear=False)
            completer = make_completer(tools)

            ts = datetime.now().strftime("%a %H:%M")
            history.append({"role": "agent", "content": result, "ts": ts})
            print_history_entry("agent", result, ts, t_in, t_out)
            print_turn_separator()

            if current_session_id is not None:
                store.append_turn(current_session_id, "agent", result, ts)
            continue

        if user_input in ("/ajuda", "/help", "/?"):
            console.print(Panel(
                "  [tool]/sair[/tool]                    encerra (pergunta se salva)\n"
                "  [tool]/limpar[/tool]                  limpa a tela\n"
                "  [tool]/novo[/tool]                    nova sessão (pergunta se salva)\n"
                "  [tool]/criar agente[/tool]             cria agente novo via entrevista guiada\n"
                "  [tool]/criar task[/tool]               cria task nova via entrevista guiada\n"
                "  [tool]/criar canal whatsapp[/tool]     configura o canal WhatsApp (bot e/ou MCP)\n"
                "  [tool]/task[/tool]                    lista tasks disponíveis\n"
                "  [tool]/task [white]<nome ou prompt>[/white][/tool]  executa task pelo nome ou busca\n"
                "  [tool]/task [white]<arquivo.md>[/white][/tool]      executa task por caminho direto\n"
                "  [tool]/multitask [white]<fluxo> <objetivo>[/white][/tool]  planeja/executa um fluxo em tasks\n"
                "  [tool]/multitask [white]<objetivo>[/white][/tool]          objetivo livre: planejador monta o plano\n"
                "  [tool]/multitask --fluxos[/tool]           lista fluxos disponíveis em flows/\n"
                "  [tool]/multitask --listar[/tool]           lista execuções e status\n"
                "  [tool]/multitask --retomar <id>[/tool]     retoma execução pausada\n"
                "  [tool]/tools[/tool]                   lista as tools ativas\n"
                "  [tool]/agente[/tool]                  mostra agente e histórico atual\n"
                "  [tool]/agente [white]<nome>[/white][/tool]         troca de agente (nova sessão)\n"
                "  [tool]/source [white]<arquivo>[/white][/tool]        indexa arquivo nas fontes do agente\n"
                "  [tool]/source [white]--listar[/white][/tool]           lista fontes com IDs disponíveis\n"
                "  [tool]/source [white]--remover <id>[/white][/tool]     remove uma fonte pelo ID\n"
                "  [tool]/source [white]--limpar-orfas[/white][/tool]    remove fontes de sessões deletadas\n"
                "  [tool]/source [white]--global <arquivo>[/white][/tool] indexa como fonte compartilhada\n"
                "  [tool]/img [white]<arquivo> [texto][/white][/tool]    envia imagem ao modelo (alias: /imagem)\n"
                "  [tool]/imagem [white]<arquivo> [texto][/white][/tool]  envia imagem ao modelo\n"
                "  [tool]/skill[/tool]                   lista skills disponíveis\n"
                "  [tool]/skill [white]<nome>[/white][/tool]            exibe conteúdo da skill\n"
                "  [tool]/skill [white]<nome> <prompt>[/white][/tool]   executa prompt usando a skill\n"
                "  [tool]/skill import [white]<caminho>[/white][/tool]  compila skill (--executar/--forcar)\n"
                "  [tool]/skill run [white]<nome>[/white][/tool]        executa skill absorvida como board\n"
                "  [tool]/multitask --skill [white]<nome>[/white][/tool] executa skill pelo multitask\n"
                "  [tool]/analisar [white]<caminho>[/white][/tool]       alias legado de /skill import\n"
                "  [tool]/limpar-temp[/tool]             remove tools temporárias\n"
                "  [tool]/promover[/tool]                promove tool temp → permanente\n"
                "  [tool]/tokens[/tool]                  Mostra tokens gastos na sessão atual\n"
                "  [tool]/copiar[/tool]                  copia última resposta do agente\n"
                "  [tool]/history[/tool]                 lista todas as sessões salvas\n"
                "  [tool]/history [white]<agente>[/white][/tool]      filtra sessões por agente\n"
                "  [tool]/history salvar[/tool]          salva/atualiza sessão atual\n"
                "  [tool]/history exportar[/tool]        exporta sessão atual como .md\n"
                "  [tool]/model[/tool]                   exibe e configura modelos local e secundário\n"
                "  [tool]/perfil[/tool]                  mostra o perfil atual (local/nuvem)\n"
                "  [tool]/perfil [white]local|nuvem[/white][/tool]    troca o orquestrador da sessão\n"
                "  [tool]/modo [white]chat|build[/white][/tool]      modo da sessão (build exige nuvem)\n"
                "  [tool]/processo[/tool]                lista e executa processos nativos do Ciel\n"
                "  [tool]/processo --analisar [id][/tool]  analisa uma execução (sem modelo no local)\n"
                "  [tool]/replicar <skill>[/tool]       executa uma skill absorvida como board\n"
                "  [tool]/subagente [run] [task][/tool] lista/detalha resultados de subagentes\n"
                "  [tool]/lab[/tool]                    lista estudos; /lab salvar <nome> preserva\n"
                "  [tool]/preview[/tool]                 lista/para previews locais sem chamar o modelo\n"
                "  [tool]/tools-extras[/tool]            tools opcionais e exemplos disponíveis\n"
                "  [tool]/ajuda[/tool]                   este menu",
                title="[white]comandos[/white]",
                border_style=CLR_BORDER,
                padding=(0, 1),
                expand=False,
            ))
            console.print()
            continue

        if user_input == "/limpar-temp":
            temp_dir = Path("tools/temp")
            removidas = []
            for f in temp_dir.glob("*.py"):
                if f.name != "__init__.py":
                    f.unlink()
                    removidas.append(f.stem)
            tools, schema = _reload_tools(agent_info, args.safe)
            header(args.model, agent_info["name"], tools, safe=args.safe, clear=False)
            completer = make_completer(tools)
            if removidas:
                console.print(f"[muted]tools temp removidas: {', '.join(removidas)}[/muted]\n")
            else:
                console.print("[muted]nenhuma tool temporária encontrada.[/muted]\n")
            continue

        if user_input.startswith("/promover "):
            tool_name = user_input.split(" ", 1)[1].strip()
            src = Path("tools/temp") / f"{tool_name}.py"
            dst = Path("tools") / f"{tool_name}.py"
            if not src.exists():
                console.print(f"[err]Tool temp '{tool_name}' não encontrada.[/err]\n")
            elif dst.exists():
                console.print(f"[tool]Já existe uma tool permanente com esse nome: {tool_name}[/tool]\n")
            else:
                src.rename(dst)
                tools, schema = _reload_tools(agent_info, args.safe)
                header(args.model, agent_info["name"], tools, safe=args.safe, clear=False)
                completer = make_completer(tools)
                console.print(f"[ok]'{tool_name}' promovida para tools permanentes.[/ok]\n")
            continue

        # ── /analisar — absorção de skill externa (Grande Sábio) ─────────────
        if user_input.startswith("/analisar"):
            partes = user_input.split(None, 1)
            arg    = partes[1].strip() if len(partes) > 1 else ""

            if not arg:
                console.print(
                    "\n  [tool]uso:[/tool] /analisar [white]<caminho>[/white]\n"
                    "  [muted]exemplos:[/muted]\n"
                    "    /analisar skills/externa/\n"
                    "    /analisar ~/downloads/minha-skill.md\n"
                )
                continue

            if "skill_import" not in tools:
                console.print(
                    "  [err]tool 'skill_import' não encontrada.[/err]\n"
                    "  [muted]verifique se tools/skill_import.py está no registry.[/muted]\n"
                )
                continue

            console.print(
                f"\n  [user]Grande Sábio[/user] "
                f"[muted]analisando '{arg}'…[/muted]\n"
            )

            try:
                resultado = tools["skill_import"]["fn"](path=arg)
            except Exception as e:
                resultado = f"Erro ao executar skill_import: {e}"

            console.print(
                Panel(
                    escape(resultado),
                    title="[user]Grande Sábio — absorção concluída[/user]",
                    border_style=CLR_USER,
                    padding=(0, 1),
                )
            )
            console.print()

            # recarrega registry sem limpar a tela — usuário vê o resultado
            tools, schema = _reload_tools(agent_info, args.safe)
            _apply_mcp_tools(tools, mcp_manager, agent_info)
            schema = tools_schema(tools)
            completer = make_completer(tools)

            # mostra só o delta: quantas tools existem agora
            n_perm = sum(1 for v in tools.values() if v.get("categoria", "permanente") == "permanente")
            n_temp = len(tools) - n_perm
            tools_line = f"{len(tools)} tools"
            if n_temp:
                tools_line += f"  ({n_perm} permanentes · {n_temp} temp)"
            console.print(f"  [muted]registry atualizado · {tools_line}[/muted]\n")
            continue

        # ── /criar — atalho para tasks internas do sistema (.ciel/) ────────────
        if user_input.startswith("/criar"):
            partes = user_input.split(None, 1)
            arg    = partes[1].strip().lower() if len(partes) > 1 else ""

            _CRIAR_OPCOES = {"agente": "criar_agente", "task": "criar_task", "canal whatsapp": "criar_canal_whatsapp"}

            if not arg or arg not in _CRIAR_OPCOES:
                opcoes_str = "  ·  ".join(f"[tool]{k}[/tool]" for k in _CRIAR_OPCOES)
                console.print(f"\n  [tool]uso:[/tool] /criar [white]<tipo>[/white]")
                console.print(f"  [muted]tipos disponíveis:[/muted] {opcoes_str}\n")
                continue

            task_name = _CRIAR_OPCOES[arg]
            task_path = Path("tasks/.ciel") / f"{task_name}.md"

            if not task_path.exists():
                console.print(
                    f"  [err]task interna '{task_name}' não encontrada em tasks/.ciel/[/err]\n"
                    f"  [muted]verifique se o arquivo existe: {task_path}[/muted]\n"
                )
                continue

            task = load_task(task_path)
            if not task:
                console.print(f"  [err]'{task_path.name}' não segue o formato de task.[/err]\n")
                continue

            _task_steps = _task_max_steps(task, _SESSION.get("perfil", "local"))
            console.print(
                f"\n  [user]criar:[/user] {arg}  "
                f"[muted]{len(task['acoes'])} ações · até {_task_steps} steps[/muted]\n"
            )

            task_prompt = build_task_prompt(task)
            ts = datetime.now().strftime("%a %H:%M")
            history.append({"role": "user", "content": f"/criar {arg}", "ts": ts})

            agent_result = _run_agent_session(
                task_prompt, tools, schema, args.model, agent_info,
                history=history[:-1],
                session_id=str(current_session_id) if current_session_id else None,
                max_steps=_task_steps,
                mcp_manager=mcp_manager,
                **_run_agent_callbacks(session_flags),
            )
            t_in  = agent_result.tokens_in
            t_out = agent_result.tokens_out
            session_tokens_in  += t_in
            session_tokens_out += t_out

            result, tools, schema = _finish_agent_turn(
                agent_result, task_prompt, tools, schema,
                args.model, agent_info, history, safe=args.safe,
                session_flags=session_flags,
            )
            header(args.model, agent_info["name"], tools, safe=args.safe, clear=False)

            ts = datetime.now().strftime("%a %H:%M")
            history.append({"role": "agent", "content": result, "ts": ts})
            print_history_entry("agent", result, ts, t_in, t_out)
            print_turn_separator()

            if current_session_id is not None:
                store.append_turn(current_session_id, "agent", result, ts)
            completer = make_completer(tools)  # pega o agente/task recém-criado no Tab
            continue

        # ── /preview — servidor estático local, sem chamar modelo ─────────────
        if user_input.startswith("/preview"):
            from tools import preview_manager

            partes = user_input.split()
            sub = partes[1].lower() if len(partes) > 1 else "listar"
            if sub in ("listar", "list", "ls"):
                console.print(preview_manager.list_all())
            elif sub in ("start", "iniciar"):
                if len(partes) < 3:
                    console.print(
                        "  [tool]uso: /preview start <pasta> [porta][/tool]"
                    )
                else:
                    porta = 8765
                    if len(partes) > 3:
                        try:
                            porta = int(partes[3])
                        except ValueError:
                            porta = 8765
                    console.print(preview_manager.start(partes[2], porta))
            elif sub in ("stop", "parar", "encerrar"):
                alvo = partes[2] if len(partes) > 2 else ""
                if alvo in ("all", "todos"):
                    ativos = preview_manager.active()
                    if not ativos:
                        console.print("Nenhum preview ativo.")
                    else:
                        for preview_id in ativos:
                            console.print(preview_manager.stop(preview_id))
                elif alvo:
                    if alvo.startswith("preview-"):
                        console.print(preview_manager.stop(alvo))
                    elif alvo.isdigit():
                        console.print(preview_manager.stop(port=int(alvo)))
                    else:
                        console.print(f"Preview '{alvo}' não encontrado.")
                else:
                    ativos = preview_manager.active()
                    if len(ativos) == 1:
                        console.print(preview_manager.stop(next(iter(ativos))))
                    elif not ativos:
                        console.print("Nenhum preview ativo.")
                    else:
                        console.print(
                            "Há mais de um preview; use "
                            "/preview stop <id|porta|todos>.\n"
                            + preview_manager.list_all()
                        )
            else:
                console.print(
                    "  [tool]uso:[/tool] /preview [listar|start <pasta> [porta]"
                    "|stop [id|porta|todos]]"
                )
            continue

        # ── /replicar — atalho para executar skill absorvida ─────────────────
        if user_input.startswith("/replicar"):
            nome_skill = user_input[len("/replicar"):].strip()
            if not nome_skill:
                console.print(
                    "  [tool]uso:[/tool] /replicar <skill>\n"
                    "  [muted]equivalente a /skill run <skill>.[/muted]\n"
                )
                continue
            _run_skill_board_cli(
                nome_skill, tools, schema, agent_info, args,
                session_flags, console, current_session_id, mcp_manager,
            )
            continue

        # ── /skill — listar, usar, importar e executar ───────────────────────
        if user_input.strip() in ("/skill", "/skill list", "/skill listar"):
            skills_dir = Path("skills")
            nomes = sorted(p.stem for p in skills_dir.glob("*.md")) if skills_dir.exists() else []
            if nomes:
                console.print("  [tool]skills:[/tool] " + ", ".join(nomes) + "\n")
            else:
                console.print("  [muted]nenhuma skill em skills/[/muted]\n")
            continue

        if user_input.startswith("/skill "):
            partes = user_input.split(None, 2)
            sub = partes[1].strip().lower() if len(partes) > 1 else ""

            if sub == "run":
                nome_skill = partes[2].strip() if len(partes) > 2 else ""
                if not nome_skill:
                    console.print("  [tool]uso:[/tool] /skill run <nome>\n")
                else:
                    _run_skill_board_cli(
                        nome_skill, tools, schema, agent_info, args,
                        session_flags, console, current_session_id,
                        mcp_manager,
                    )
                continue

            if sub == "import":
                import shlex

                raw = user_input[len("/skill import"):].strip()
                if not raw:
                    console.print(
                        "  [tool]uso:[/tool] /skill import <caminho> "
                        "[--executar] [--forcar]\n"
                    )
                    continue
                tokens = shlex.split(raw)
                flags = {t for t in tokens if t.startswith("--")}
                paths = [t for t in tokens if not t.startswith("--")]
                if not paths:
                    console.print("  [err]informe o caminho da skill.[/err]\n")
                    continue
                origem = paths[0]
                executar = "--executar" in flags
                forcar = "--forcar" in flags
                import re as _re
                from tools.skill_import import run as importar_skill

                nome = _re.sub(r"[^\w\-]", "-", Path(origem).stem).strip("-").lower()
                meta_path = Path("skills") / f"{nome}_meta.json"
                if meta_path.exists() and not forcar:
                    console.print(
                        f"  [muted]skill já absorvida: {nome} "
                        f"({meta_path})[/muted]\n"
                        "  [muted]use --forcar para recompilar.[/muted]\n"
                    )
                else:
                    console.print(
                        f"\n  [user]skill import[/user] "
                        f"[muted]{escape(origem)}[/muted]\n"
                    )
                    confirmar_import = Prompt.ask(
                        "  isso escreve tasks/tools e pode instalar requirements; continuar?",
                        choices=["s", "n"], default="n",
                    )
                    if confirmar_import.lower() != "s":
                        continue
                    resultado = importar_skill(origem)
                    console.print(Panel(
                        escape(resultado),
                        title=f"[user]skill import — {nome}[/user]",
                        border_style=CLR_USER,
                        padding=(0, 1),
                    ))
                    console.print()
                    tools, schema = _reload_tools(agent_info, args.safe)
                    _apply_mcp_tools(tools, mcp_manager, agent_info)
                    schema = tools_schema(tools)
                    completer = make_completer(tools)
                if executar:
                    _run_skill_board_cli(
                        nome, tools, schema, agent_info, args,
                        session_flags, console, current_session_id,
                        mcp_manager,
                    )
                continue

        # ── /processo — receitas nativas (usa o motor multitask por baixo) ─
        if user_input.startswith("/processo"):
            arg_processo = user_input[len("/processo"):].strip()
            if not arg_processo or arg_processo in ("--listar", "listar"):
                tbl = Table(box=None, show_header=True, padding=(0, 1))
                tbl.add_column("processo", style="tool", no_wrap=True)
                tbl.add_column("o que faz", style="muted")
                for p in list_processes():
                    tbl.add_row(p.id, p.descricao)
                console.print()
                console.print(tbl)
                console.print(
                    "\n  [muted]uso:[/muted] /processo <nome> \"objetivo\"  "
                    "·  no modo build, fale em linguagem natural\n"
                )
                continue

            if arg_processo.startswith("--analisar"):
                from board import BoardNotFound, BoardStore
                from multitask.analisar import analyze_board

                alvo = arg_processo[len("--analisar"):].strip()
                runs = BoardStore()
                try:
                    board_analise = runs.load(alvo) if alvo else runs.latest()
                except BoardNotFound:
                    board_analise = None
                if board_analise is None:
                    console.print(
                        "  [err]nenhuma execução encontrada para analisar.[/err]\n"
                    )
                    continue
                _client = _SESSION.get("client")
                _analise = analyze_board(
                    board_analise, _client,
                    model="" if _client is not None else args.model,
                )
                console.print()
                console.print(Panel(
                    escape(_analise.texto),
                    title=f"[user]análise — {board_analise.objetivo[:60]}[/user]",
                    border_style=CLR_USER,
                    padding=(0, 1),
                ))
                if _analise.usou_modelo:
                    console.print(
                        f"  [muted]tokens do analista: "
                        f"↑{_analise.tokens_in} ↓{_analise.tokens_out}[/muted]"
                    )
                console.print()
                continue

            if arg_processo.startswith("--retomar"):
                _SESSION["processo_ativo"] = "retomada"
                user_input = f"/multitask {arg_processo}"
            else:
                partes = arg_processo.split(None, 1)
                _processo = get_process(partes[0])
                if _processo is None:
                    console.print(
                        f"  [err]processo '{escape(partes[0])}' não existe.[/err]\n"
                        "  [muted]use /processo para listar.[/muted]\n"
                    )
                    continue

                _objetivo = (
                    partes[1].strip() if len(partes) > 1 else _processo.descricao
                )
                _SESSION["processo_ativo"] = _processo.id
                console.print(
                    f"  [tool]processo:[/tool] [white]{_processo.titulo}[/white]\n"
                )
                user_input = f"/multitask {_processo.flow} {_objetivo}"

        # ── /lab — lista e preserva estudos ─────────────────────────────────
        if user_input.startswith("/lab"):
            from tools.save_lab import run as salvar_lab

            partes = user_input.split(None, 2)
            sub = partes[1].lower() if len(partes) > 1 else ""
            if sub in ("salvar", "guardar", "save"):
                nome = user_input.split(None, 2)[2].strip() if len(partes) > 2 else ""
                console.print()
                console.print(escape(salvar_lab(nome)))
                console.print()
                continue

            bases = [
                Path("data/labs/estudo"),
                Path("data/labs/_arquivo"),
                Path("data/labs/estudos"),
            ]
            tbl = Table(box=None, show_header=True, padding=(0, 1))
            tbl.add_column("estudo", style="tool")
            tbl.add_column("local")
            tbl.add_column("arquivos", justify="right")
            for base in bases:
                if not base.is_dir():
                    continue
                for item in sorted(base.iterdir()):
                    if not item.is_dir():
                        continue
                    count = sum(1 for p in item.rglob("*") if p.is_file())
                    tbl.add_row(item.name, str(item), str(count))
            console.print()
            console.print(tbl)
            console.print(
                "  [muted]salvar: /lab salvar meu_estudo[/muted]\n"
            )
            continue

        # ── /subagente — inspeciona resultados de subagentes ──────────────────
        if user_input.startswith("/subagente"):
            import json as _json
            import re as _re
            from board import BoardStore

            partes = user_input.split()[1:]
            if partes and partes[0].lower() == "status":
                partes = partes[1:]
            runs = BoardStore()

            run_id = ""
            chave = ""
            if partes and runs.exists(partes[0]):
                run_id = partes[0]
                chave = partes[1] if len(partes) > 1 else ""
            elif partes:
                # /subagente <task> ou /subagente <algo> <task>
                chave = partes[-1]
            try:
                board_sub = runs.load(run_id) if run_id else runs.latest()
            except Exception:
                board_sub = None
            if board_sub is None:
                console.print("  [err]nenhuma execução encontrada.[/err]\n")
                continue
            sub_dir = runs.run_dir(board_sub.id) / "subagents"
            if not sub_dir.is_dir():
                console.print(
                    f"  [muted]nenhum subagente em {board_sub.id}.[/muted]\n"
                )
                continue

            registros = []
            for path in sorted(sub_dir.glob("*.json")):
                try:
                    data = _json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                registros.append((path, data))

            def _slug(value: str) -> str:
                raw = _re.sub(r"[^\w\-]+", "-", (value or "").lower())
                return raw.strip("-")

            if chave:
                alvo = _slug(chave)
                encontrado = None
                for path, data in registros:
                    candidatos = {
                        str(data.get("id", path.stem)),
                        str(data.get("titulo", "")),
                    }
                    if any(_slug(c) == alvo for c in candidatos if c):
                        encontrado = (path, data)
                        break
                if encontrado is None:
                    console.print(
                        f"  [err]subagente '{chave}' não encontrado em "
                        f"{board_sub.id}.[/err]\n"
                    )
                    continue
                path, data = encontrado
                console.print(Panel(
                    escape(_json.dumps(data, ensure_ascii=False, indent=2)),
                    title=f"[user]subagente {data.get('id', path.stem)}[/user]",
                    border_style=CLR_USER,
                    padding=(0, 1),
                ))
                continue

            tbl = Table(box=None, show_header=True, padding=(0, 1))
            tbl.add_column("task", style="tool")
            tbl.add_column("titulo")
            tbl.add_column("agente")
            tbl.add_column("status")
            tbl.add_column("tok in/out")
            tbl.add_column("par")
            for path, data in registros:
                tbl.add_row(
                    str(data.get("id", path.stem)),
                    str(data.get("titulo", "")),
                    str(data.get("agente", "")),
                    str(data.get("status", "")),
                    f"{data.get('tokens_in', 0)}/{data.get('tokens_out', 0)}",
                    "sim" if data.get("parallel") else "",
                )
            console.print()
            console.print(tbl)
            console.print(f"  [muted]run: {board_sub.id}[/muted]\n")
            continue

        if user_input.startswith("/multitask"):
            _proc_ativo = _SESSION.pop("processo_ativo", None)
            from board import (
                BoardError, BoardLocked, BoardNotFound, BoardStore,
                RUN_CONCLUIDA, RUN_FALHOU, RUN_PAUSADA,
                TASK_PENDENTE, default_orcamento,
            )
            from llm.roles import load_roles
            from multitask.flow import (
                FlowError, build_board, command_checks,
                is_trusted_flow_path, list_flows, load_flow,
            )
            from multitask.planner import PlannerUnavailable, generate_board
            from multitask.runner import reset_interrupted_tasks, run_board

            arg      = user_input[len("/multitask"):].strip()
            parts_mt = arg.split()
            runs     = BoardStore()

            if parts_mt and parts_mt[0] == "--skill":
                nome_skill = parts_mt[1] if len(parts_mt) > 1 else ""
                if not nome_skill:
                    console.print(
                        "  [tool]uso:[/tool] /multitask --skill <nome>\n"
                    )
                else:
                    _run_skill_board_cli(
                        nome_skill, tools, schema, agent_info, args,
                        session_flags, console, current_session_id,
                        mcp_manager,
                    )
                continue

            # visão geral / listagens
            if not arg or arg in ("--listar", "-l", "--fluxos"):
                flows = list_flows()
                execs = runs.list_runs() if arg != "--fluxos" else []

                body = ["  [muted]fluxos em flows/[/muted]"]
                if flows:
                    for f in flows:
                        body.append(
                            f"  [user]{f['name']}[/user]  "
                            f"[muted]{escape(str(f['objetivo'])[:64])}  "
                            f"({f['tasks']} tasks)[/muted]"
                        )
                else:
                    body.append("  [muted]nenhum fluxo ainda — crie flows/<nome>.md[/muted]")

                if arg != "--fluxos":
                    body += ["", "  [muted]execuções[/muted]"]
                    if execs:
                        for r in execs:
                            body.append(
                                f"  [white]{r['id']}[/white]  "
                                f"[muted]{r['status']} · "
                                f"{r['concluidas']}/{r['total']} tasks · "
                                f"{escape(str(r['objetivo'])[:48])}[/muted]"
                            )
                    else:
                        body.append("  [muted]nenhuma execução ainda[/muted]")

                body += [
                    "",
                    "  [muted]/multitask <fluxo> <objetivo>  ·  "
                    "/multitask <objetivo> (planejador)  ·  "
                    "/multitask --retomar <id>[/muted]",
                ]
                console.print(Panel(
                    "\n".join(body),
                    title="[tool]multitask[/tool]",
                    border_style=CLR_BORDER,
                    padding=(0, 1),
                ))
                console.print()
                continue

            if parts_mt[0].startswith("--") and parts_mt[0] != "--retomar":
                console.print(
                    "  [tool]uso:[/tool] /multitask <fluxo|objetivo>  ·  "
                    "/multitask --fluxos  ·  /multitask --listar  ·  "
                    "/multitask --retomar <id>\n"
                )
                continue

            # ── retomar execução existente ────────────────────────────────
            is_resume = False
            if parts_mt[0] == "--retomar":
                if len(parts_mt) < 2:
                    console.print("  [tool]uso: /multitask --retomar <id>[/tool]\n")
                    continue

                run_id = parts_mt[1]
                try:
                    board = runs.load(run_id)
                except (BoardNotFound, BoardError) as exc:
                    console.print(f"  [err]{escape(str(exc))}[/err]\n")
                    continue

                if board.status == RUN_CONCLUIDA:
                    console.print(
                        f"  [muted]execução '{run_id}' já está concluída.[/muted]\n"
                    )
                    continue

                reset_interrupted_tasks(board)
                pending = [t for t in board.tasks() if t.status == TASK_PENDENTE]
                if not pending:
                    console.print(
                        f"  [muted]nada pendente em '{run_id}' "
                        f"(status: {board.status}).[/muted]\n"
                    )
                    continue

                if board.status == RUN_FALHOU:
                    console.print(
                        "  [warn]esta execução falhou antes; só as tasks "
                        "pendentes serão tentadas.[/warn]\n"
                    )
                is_resume = True

            # ── fluxo predefinido OU objetivo livre ───────────────────────
            flow = None
            is_free_plan = False
            planner_tokens = [0, 0]
            manual_replans = 0
            max_manual_replans = 0

            if not is_resume:
                flow_name = parts_mt[0]
                flow_path = (
                    Path(flow_name) if flow_name.endswith(".md")
                    else Path("flows") / f"{flow_name}.md"
                )

                if flow_path.exists():
                    try:
                        flow = load_flow(flow_name)
                    except FlowError as exc:
                        console.print(f"  [err]{escape(str(exc))}[/err]\n")
                        continue

                    objetivo_override = arg[len(flow_name):].strip()

                    if not is_trusted_flow_path(flow.path):
                        cmd_checks = command_checks(flow)
                        warn = [
                            f"  [warn]fluxo externo:[/warn] "
                            f"{escape(str(flow.path))}",
                            f"  [muted]{len(flow.tasks)} tasks · "
                            f"{sum(1 for t in flow.tasks if t.get('checagem'))} "
                            f"checagem(ns)[/muted]",
                        ]
                        if cmd_checks:
                            warn.append(
                                f"  [err]{len(cmd_checks)} checagem(ns) "
                                f"executam comandos neste computador.[/err]"
                            )
                        console.print(Panel(
                            "\n".join(warn),
                            title="[warn]⚠ fluxo fora de flows/[/warn]",
                            border_style=CLR_WARN,
                            padding=(0, 1),
                        ))
                        console.print()
                        raw_trust = Prompt.ask(
                            f"  [{CLR_WARN}]usar este fluxo?[/{CLR_WARN}]",
                            choices=["s", "n"],
                            default="n",
                        ).strip().lower()
                        if raw_trust != "s":
                            console.print("  [muted]cancelado.[/muted]\n")
                            continue

                    try:
                        board = build_board(
                            flow, objetivo=objetivo_override or None
                        )
                    except FlowError as exc:
                        console.print(
                            f"  [err]fluxo inválido: {escape(str(exc))}[/err]\n"
                        )
                        continue

                else:
                    # objetivo livre: o planejador (modelo secundário) monta
                    # o plano; validação e correção do plano são por código.
                    is_free_plan = True
                    orcamento = default_orcamento()
                    roles = load_roles(args.model)

                    if roles.planner is None:
                        console.print(
                            "  [err]planejador não configurado.[/err]\n"
                            "  [muted]use /connect para configurar o modelo "
                            "secundário, ou /multitask --fluxos para usar um "
                            "fluxo escrito à mão.[/muted]\n"
                        )
                        continue

                    try:
                        plan = generate_board(
                            arg,
                            roles=roles,
                            tools=tools,
                            agent_info=agent_info,
                            orcamento=orcamento,
                            on_attempt=lambda n, t: console.print(
                                f"  [muted]planejando… tentativa {n}/{t}[/muted]"
                            ),
                        )
                    except PlannerUnavailable as exc:
                        console.print(f"  [err]{escape(str(exc))}[/err]\n")
                        continue

                    planner_tokens[0] += plan.tokens_in
                    planner_tokens[1] += plan.tokens_out
                    session_tokens_in += plan.tokens_in
                    session_tokens_out += plan.tokens_out

                    if not plan.ok:
                        _print_plan_errors(plan.errors)
                        continue

                    board = plan.board
                    if plan.model:
                        console.print(
                            f"  [muted]plano gerado por {escape(plan.model)} "
                            f"em {plan.attempts} tentativa(s)[/muted]\n"
                        )
                    max_manual_replans = max(
                        0, int(board.orcamento.get("max_replans", 2) or 0)
                    )

            # ── modelo + plano + confirmação ──────────────────────────────
            canceled = False
            while True:
                roles = load_roles(
                    args.model,
                    perfil=board.perfil or _SESSION.get("perfil") or None,
                )
                effective_perfil = (
                    normalize_perfil(board.perfil)
                    if board.perfil else roles.perfil
                )
                use_cloud = (
                    effective_perfil == PERFIL_NUVEM
                    and roles.worker is not None
                    and not roles.worker.is_local
                )
                model_spec = roles.worker if use_cloud else None
                model_client = (
                    model_spec.client() if model_spec is not None else None
                )
                run_model = "" if model_client is not None else args.model
                model_label = (
                    model_spec.label if model_spec is not None
                    else f"local · {args.model}"
                )

                if is_free_plan:
                    board.meta["planner_tokens_in"] = planner_tokens[0]
                    board.meta["planner_tokens_out"] = planner_tokens[1]

                _print_multitask_plan(
                    board,
                    model_label=model_label,
                    perfil=effective_perfil,
                    is_resume=is_resume,
                )

                choices = ["s", "n"]
                hint = (
                    f"  [{CLR_OK}]\\[s][/{CLR_OK}] executar   "
                    f"[{CLR_ERR}]\\[n][/{CLR_ERR}] cancelar"
                )
                if is_free_plan and max_manual_replans > 0:
                    choices.append("r")
                    hint += (
                        f"   [{CLR_WARN}]\\[r][/{CLR_WARN}] refazer o plano"
                    )
                console.print(hint + "\n")

                raw_confirm = Prompt.ask(
                    f"  [{CLR_WARN}]escolha[/{CLR_WARN}]",
                    choices=choices,
                    default="s",
                ).strip().lower()

                if raw_confirm == "s":
                    break
                if raw_confirm == "n":
                    canceled = True
                    break

                # refazer o plano com feedback do usuário
                if manual_replans >= max_manual_replans:
                    console.print(
                        f"  [warn]limite de {max_manual_replans} "
                        f"replanejamento(s) atingido.[/warn]\n"
                    )
                    continue

                feedback = Prompt.ask(
                    "  o que ajustar no plano?"
                ).strip()
                if not feedback:
                    continue

                manual_replans += 1
                try:
                    plan = generate_board(
                        arg,
                        roles=roles,
                        tools=tools,
                        agent_info=agent_info,
                        orcamento=board.orcamento,
                        feedback=feedback,
                        on_attempt=lambda n, t: console.print(
                            f"  [muted]replanejando… tentativa {n}/{t}[/muted]"
                        ),
                    )
                except PlannerUnavailable as exc:
                    console.print(f"  [err]{escape(str(exc))}[/err]\n")
                    continue

                planner_tokens[0] += plan.tokens_in
                planner_tokens[1] += plan.tokens_out
                session_tokens_in += plan.tokens_in
                session_tokens_out += plan.tokens_out

                if not plan.ok:
                    _print_plan_errors(plan.errors)
                    console.print(
                        "  [muted]mantendo o plano anterior.[/muted]\n"
                    )
                    continue

                board = plan.board

            if canceled:
                console.print("  [muted]cancelado.[/muted]\n")
                continue

            # ── sessão de histórico ──────────────────────────────────────
            if board.sessao_id:
                try:
                    current_session_id = int(board.sessao_id)
                except (TypeError, ValueError):
                    pass

            if (
                current_session_id is not None
                and store.get_session(current_session_id) is None
            ):
                current_session_id = None

            if current_session_id is None:
                current_session_id = store.new_session(
                    agent_id=agent_info.get("id", args.agent),
                    title=f"multitask: {board.objetivo[:60]}",
                )
            board.sessao_id = current_session_id

            if is_resume:
                runs.save(board)
            else:
                runs.create(board)

            ts = datetime.now().strftime("%a %H:%M")
            history.append({"role": "user", "content": user_input, "ts": ts})
            if current_session_id is not None:
                store.append_turn(current_session_id, "user", user_input, ts)

            # ── execução ─────────────────────────────────────────────────
            _callbacks = _make_run_callbacks(session_flags)
            _callbacks.pop("_on_queue_action", None)

            def on_multitask_event(event):
                tipo = event.get("tipo")
                if tipo == "fase_iniciada":
                    console.print(
                        f"\n  [tool]fase › "
                        f"{escape(str(event.get('fase', '')))}[/tool]"
                    )
                elif tipo == "task_iniciada":
                    console.print(
                        f"  [user]task {event.get('indice')}/{event.get('total')}"
                        f"[/user] {escape(str(event.get('titulo', '')))}"
                    )
                elif tipo == "task_concluida":
                    resumo = str(event.get("resumo") or "")[:90]
                    console.print(
                        f"  [ok]✓[/ok] {escape(str(event.get('titulo', '')))}  "
                        f"[muted]{escape(resumo)}[/muted]"
                    )
                    if event.get("checagem_ok") is True and not event.get("correcoes"):
                        console.print(
                            f"  [muted]✓ checagem: "
                            f"{escape(str(event.get('checagem', '')))}[/muted]"
                        )
                elif tipo == "task_falhou":
                    erro = str(event.get("erro") or "")[:120]
                    console.print(
                        f"  [err]✗[/err] {escape(str(event.get('titulo', '')))}  "
                        f"[muted]{escape(erro)}[/muted]"
                    )
                elif tipo == "checagem_falhou":
                    console.print(
                        f"  [warn]✗ checagem:[/warn] "
                        f"{escape(str(event.get('erro', '')))}"
                    )
                elif tipo == "correcao_iniciada":
                    console.print(
                        f"  [warn]↻ correção "
                        f"{event.get('tentativa')}/{event.get('max')}[/warn]"
                    )
                elif tipo == "task_corrigida":
                    n_corr = int(event.get("correcoes") or 0)
                    label = "correção" if n_corr == 1 else "correções"
                    console.print(
                        f"  [ok]✓ checagem ok após "
                        f"{n_corr} {label}[/ok]"
                    )
                elif tipo == "fase_revisada":
                    resumo = str(event.get("resumo") or "")[:100]
                    mudancas = event.get("mudancas") or []
                    console.print(
                        f"  [muted]revisão da fase: {escape(resumo)}[/muted]"
                    )
                    if mudancas:
                        console.print(
                            f"  [muted]  {len(mudancas)} ajuste(s) no plano[/muted]"
                        )
                elif tipo == "fase_revisao_falhou":
                    erros = "; ".join(str(e) for e in event.get("erros") or [])
                    console.print(
                        f"  [warn]revisão da fase falhou:[/warn] "
                        f"{escape(erros[:150])}"
                    )
                elif tipo == "run_pausada":
                    console.print(
                        f"  [warn]pausada:[/warn] "
                        f"{escape(str(event.get('motivo', '')))}"
                    )

            try:
                mt_result = run_board(
                    board, tools, schema, agent_info,
                    store=runs,
                    model=run_model,
                    model_client=model_client,
                    session_id=(
                        str(current_session_id) if current_session_id else None
                    ),
                    max_steps_per_task=max_steps_padrao(effective_perfil),
                    mcp_manager=mcp_manager,
                    callbacks=_callbacks,
                    on_event=on_multitask_event,
                    profile=effective_perfil,
                    revisar_fases=(effective_perfil == PERFIL_NUVEM),
                )
            except BoardLocked as exc:
                console.print(f"  [err]{escape(str(exc))}[/err]\n")
                continue
            except KeyboardInterrupt:
                console.print("  [warn]interrompido.[/warn]\n")
                continue
            except Exception as exc:
                console.print(
                    f"  [err]falha na execução: {escape(str(exc))}[/err]\n"
                )
                continue

            t_in, t_out = mt_result.tokens_in, mt_result.tokens_out
            session_tokens_in  += t_in
            session_tokens_out += t_out

            try:
                p_in = int(mt_result.board.meta.get("planner_tokens_in") or 0)
                p_out = int(mt_result.board.meta.get("planner_tokens_out") or 0)
            except (TypeError, ValueError):
                p_in = p_out = 0

            ts = datetime.now().strftime("%a %H:%M")
            try:
                (runs.run_dir(mt_result.board.id) / "relatorio.md").write_text(
                    mt_result.message, encoding="utf-8"
                )
            except Exception:
                pass
            _out_msg = (
                _process_summary(mt_result, _proc_ativo)
                if _proc_ativo
                else mt_result.message
            )
            history.append({"role": "agent", "content": _out_msg, "ts": ts})
            print_history_entry(
                "agent", _out_msg, ts,
                t_in + p_in, t_out + p_out,
            )
            print_turn_separator()

            if current_session_id is not None:
                store.append_turn(current_session_id, "agent", _out_msg, ts)

            if mt_result.status == RUN_PAUSADA:
                console.print(
                    f"  [muted]para retomar:[/muted] "
                    f"/processo --retomar {mt_result.board.id}\n"
                )
            elif mt_result.status == RUN_FALHOU:
                console.print(
                    f"  [muted]execução falhou · quadro em "
                    f"data/runs/{mt_result.board.id}/[/muted]\n"
                )

            completer = make_completer(tools)
            continue

        # Tasks
        if user_input.startswith("/task"):
            TASKS_DIR = Path("tasks")
            partes    = user_input.split(None, 1)
            arg       = partes[1].strip() if len(partes) > 1 else ""

            if not arg:
                # lista todas as tasks disponíveis
                if TASKS_DIR.exists():
                    tasks_disponiveis = sorted(TASKS_DIR.glob("*.md"))
                    if tasks_disponiveis:
                        console.print("\n[tool]tasks disponíveis:[/tool]")
                        for t in tasks_disponiveis:
                            td = load_task(t)
                            obj = td["objetivo"][:60] if td else "formato inválido"
                            console.print(f"  [user]{t.stem}[/user]  [muted]{obj}[/muted]")
                        console.print()
                    else:
                        console.print("  [muted]nenhuma task em tasks/[/muted]\n")
                else:
                    console.print("  [muted]pasta tasks/ não encontrada.[/muted]\n")
                continue

            # tenta carregar como arquivo direto
            task_path = Path(arg) if arg.endswith(".md") else TASKS_DIR / f"{arg}.md"

            if task_path.exists():
                candidates = [task_path]
            else:
                # busca por prompt livre
                candidates = find_tasks(arg, TASKS_DIR)

            if not candidates:
                console.print(f"  [err]nenhuma task encontrada para '{arg}'[/err]\n")
                continue

            if len(candidates) > 1:
                console.print(f"\n[tool]tasks encontradas:[/tool]")
                for i, c in enumerate(candidates, 1):
                    console.print(f"  [{CLR_OK}]{i}[/{CLR_OK}] {c.stem}")
                escolha = Prompt.ask(
                    f"[{CLR_WARN}]qual executar?[/{CLR_WARN}]",
                    choices=[str(i) for i in range(1, len(candidates) + 1)],
                )
                task_path = candidates[int(escolha) - 1]
            else:
                task_path = candidates[0]

            task = load_task(task_path)
            if not task:
                console.print(f"  [err]arquivo '{task_path.name}' não segue o formato de task.[/err]\n")
                continue

            if not is_trusted_task_path(task_path):
                console.print(Panel(
                    f"[white]{task_path.resolve()}[/white]\n\n"
                    f"[muted]Esta task está fora da pasta tasks/ do projeto.\n"
                    f"Tasks externas podem conter ações não verificadas.[/muted]",
                    title=f"[warn]⚠ task externa[/warn]",
                    border_style=CLR_WARN,
                    padding=(0, 1),
                ))
                console.print()
                raw = Prompt.ask(
                    f"  [{CLR_WARN}]executar mesmo assim?[/{CLR_WARN}]",
                    choices=["s", "n"], default="n",
                ).strip().lower()
                if raw != "s":
                    console.print("  [muted]cancelado.[/muted]\n")
                    continue
                console.print()

            # valida tools sugeridas antes de executar
            tools_sugeridas = []
            for acao in task["acoes"]:
                import re as _re
                m = _re.search(r"\[tool:\s*(\w+)\]", acao)
                if m:
                    tools_sugeridas.append(m.group(1))

            tools_ausentes = [t for t in tools_sugeridas if t not in tools]
            if tools_ausentes:
                console.print(
                    f"  [tool]⚠ tools ausentes nesta task: "
                    f"{', '.join(tools_ausentes)}[/tool]\n"
                    f"  [muted]o agente tentará criar as tools necessárias.[/muted]\n"
                )

            _perfil_task = _SESSION.get("perfil", "local")
            _task_steps = _task_max_steps(task, _perfil_task)

            console.print(
                f"\n  [user]task:[/user] {task['nome']}  "
                f"[muted]{len(task['acoes'])} ações · até {_task_steps} steps[/muted]\n"
            )

            task_prompt = build_task_prompt(task)
            ts = datetime.now().strftime("%a %H:%M")
            history.append({"role": "user", "content": f"/task {task['nome']}", "ts": ts})

            _callbacks = _make_run_callbacks(session_flags)
            _on_queue = _callbacks.pop("_on_queue_action", None)
            _use_client = _SESSION.get("client")
            _task_model = "" if _use_client is not None else args.model
            if getattr(args, "no_queue", False):
                agent_result = _run_agent_session(
                    task_prompt, tools, schema, args.model, agent_info,
                    history=history[:-1],
                    session_id=str(current_session_id) if current_session_id else None,
                    max_steps=_task_steps,
                    mcp_manager=mcp_manager,
                    **_callbacks,
                )
            else:
                agent_result = run_task(
                    task, tools, schema, _task_model, agent_info,
                    history=history[:-1],
                    session_id=str(current_session_id) if current_session_id else None,
                    max_steps=_task_steps,
                    mcp_manager=mcp_manager,
                    model_client=_use_client,
                    profile=_SESSION.get("perfil", "local"),
                    on_queue_action=_on_queue,
                    **_callbacks,
                )
            t_in  = agent_result.tokens_in
            t_out = agent_result.tokens_out
            session_tokens_in  += t_in
            session_tokens_out += t_out

            result, tools, schema = _finish_agent_turn(
                agent_result, task_prompt, tools, schema,
                args.model, agent_info, history, safe=args.safe,
                session_flags=session_flags,
            )
            header(args.model, agent_info["name"], tools, safe=args.safe, clear=False)
            completer = make_completer(tools)

            ts = datetime.now().strftime("%a %H:%M")
            history.append({"role": "agent", "content": result, "ts": ts})
            print_history_entry("agent", result, ts, t_in, t_out)
            print_turn_separator()

            if current_session_id is not None:
                store.append_turn(current_session_id, "agent", result, ts)

            continue

        # ── /img e /imagem — envio explícito de imagem ───────────────────────
        if user_input.lower().startswith("/img ") or user_input.lower().startswith("/imagem "):
            cmd_result = parse_image_command(user_input)

            if cmd_result is None:
                console.print(
                    "  [tool]uso: /img <arquivo.png|jpg|webp…> [texto opcional][/tool]\n"
                    "  [muted]exemplo: /img screenshot.png o que está errado aqui?[/muted]\n"
                )
                continue

            img_texto, img_b64 = cmd_result
            if img_b64 is None:
                console.print(
                    f"  [err]arquivo não encontrado ou não pôde ser lido.[/err]\n"
                    f"  [muted]extensões suportadas: {', '.join(sorted(IMAGE_EXTENSIONS))}[/muted]\n"
                )
                continue

            prompt_final  = img_texto or "Analise esta imagem e descreva o conteúdo relevante."
            if _SESSION.get("perfil") == PERFIL_NUVEM:
                console.print(
                    "  [warn]imagens no perfil nuvem ainda não são suportadas; "
                    "use /perfil local para analisar imagens.[/warn]\n"
                )
                continue
            history_label = format_image_hint(user_input.split()[1], img_texto)

            ts = datetime.now().strftime("%a %H:%M")
            history.append({"role": "user", "content": history_label, "ts": ts})
            print_history_entry("user", history_label, ts)

            if current_session_id is not None:
                store.append_turn(current_session_id, "user", history_label, ts)

            agent_result = _run_agent_session(
                prompt_final, tools, schema, args.model, agent_info,
                history=history[:-1],
                image_b64=img_b64,
                context_injection=context_injection,
                session_id=str(current_session_id) if current_session_id else None,
                mcp_manager=mcp_manager,
                **_run_agent_callbacks(session_flags),
            )
            t_in  = agent_result.tokens_in
            t_out = agent_result.tokens_out
            session_tokens_in  += t_in
            session_tokens_out += t_out

            result, tools, schema = _finish_agent_turn(
                agent_result, prompt_final, tools, schema,
                args.model, agent_info, history, safe=args.safe,
                session_flags=session_flags,
            )
            header(args.model, agent_info["name"], tools, safe=args.safe, clear=False)
            completer = make_completer(tools)

            ts = datetime.now().strftime("%a %H:%M")
            history.append({"role": "agent", "content": result, "ts": ts})
            print_history_entry("agent", result, ts, t_in, t_out)
            print_turn_separator()

            if current_session_id is not None:
                store.append_turn(current_session_id, "agent", result, ts)

            context_injection = None
            continue

        if user_input == "/copiar":
            agent_entries = [e for e in history if e["role"] == "agent"]
            if not agent_entries:
                console.print("  [muted]nenhuma resposta para copiar.[/muted]\n")
            else:
                texto = agent_entries[-1]["content"]
                try:
                    pyperclip.copy(texto)
                    console.print("  [muted]última resposta copiada.[/muted]\n")
                except pyperclip.PyperclipException:
                    console.print(
                        "  [tool]clipboard não disponível neste ambiente.[/tool]\n"
                        "  [muted]instale xclip ou xsel no Linux, ou verifique permissões.[/muted]\n"
                    )
            continue

        # ── detecta imagem inline no input normal ────────────────────────────
        inline_texto, inline_img_b64 = parse_image_input(user_input)

        if inline_img_b64 is not None:
            img_path_token = next(
                (t.strip('"') for t in user_input.split()
                 if Path(t.strip('"')).suffix.lower() in IMAGE_EXTENSIONS),
                user_input.split()[0],
            )
            history_content = format_image_hint(img_path_token, inline_texto)
            run_input       = inline_texto or "Analise esta imagem e descreva o conteúdo relevante."
            run_img_b64     = inline_img_b64
            if _SESSION.get("perfil") == PERFIL_NUVEM:
                console.print(
                    "  [warn]imagens no perfil nuvem ainda não são suportadas — "
                    "seguindo só com o texto. Use /perfil local para visão.[/warn]\n"
                )
                run_img_b64 = None
        else:
            history_content = user_input
            run_input       = user_input
            run_img_b64     = None

        ts = datetime.now().strftime("%a %H:%M")
        history.append({"role": "user", "content": history_content, "ts": ts})
        print_history_entry("user", history_content, ts)

        # salva turno do user em tempo real (se sessão já existir)
        if current_session_id is not None:
            store.append_turn(current_session_id, "user", history_content, ts)
            # título automático: primeiras 8 palavras do primeiro user_input
            sess = store.get_session(current_session_id)
            if sess and not sess["title"]:
                auto_title = " ".join(history_content.split()[:8])
                store.update_title(current_session_id, auto_title)

        # history[:-1] exclui o turno atual (já passado via user_input)
        agent_result = _run_agent_session(
            run_input, tools, schema, args.model, agent_info,
            history=history[:-1],
            image_b64=run_img_b64,
            context_injection=context_injection,
            session_id=str(current_session_id) if current_session_id else None,
            mcp_manager=mcp_manager,
            **_run_agent_callbacks(session_flags),
        )
        t_in  = agent_result.tokens_in
        t_out = agent_result.tokens_out
        session_tokens_in  += t_in
        session_tokens_out += t_out

        # _finish_agent_turn trata: erro de conexão, proposta de auto tool
        # (delega a _handle_auto_tool) e resposta normal — devolve string final.
        result, tools, schema = _finish_agent_turn(
            agent_result, run_input, tools, schema,
            args.model, agent_info, history, safe=args.safe,
            session_flags=session_flags,
        )
        # sempre atualiza header/completer: idempotente no caso normal,
        # necessário quando _finish_agent_turn criou tools novas via auto tool.
        header(args.model, agent_info["name"], tools, safe=args.safe, clear=False)
        completer = make_completer(tools)

        ts = datetime.now().strftime("%a %H:%M")
        history.append({"role": "agent", "content": result, "ts": ts})
        print_history_entry("agent", result, ts, t_in, t_out)
        print_turn_separator()

        # salva turno do agente em tempo real
        if current_session_id is not None:
            store.append_turn(current_session_id, "agent", result, ts)

        # limpa injection depois do primeiro turno (já foi usado)
        context_injection = None


if __name__ == "__main__":
    main()
