#!/usr/bin/env python
"""
ciel_tui.py — Interface gráfica de terminal (TUI) do Ciel.

Primeira versão da TUI integrada ao projeto, construída com Textual.
Equivalente funcional da CLI (cli.py), com layout visual persistente
e navegação inteiramente por teclado.

Layout
------
  Sidebar (esquerda)
    AgentCard      — nome e descrição do agente ativo
    Botões         — atalhos visuais para /tool, /task, /skill, /agente
    SessionList    — histórico de sessões recentes (DataTable com scroll)

  Chat (centro)
    RichLog        — histórico da conversa com suporte a markdown e Rich markup
    CmdSuggest     — autocomplete de comandos /
    CielInput      — campo de entrada principal

  InfoPanel (direita)
    Sessão         — id, modo safe
    Orquestrador   — modelo, tok↑↓, steps por turno
    Secundário     — modelo lido de ciel_config.json, tok↑↓ via token_tracker
    SysMonitor     — CPU, RAM e VRAM (requer psutil / pynvml)

Comandos suportados
-------------------
  /agente [nome]   troca de agente
  /task [nome]     executa task (abre modal se sem argumento)
  /skill [nome]    executa skill com modelo secundário
  /tool            lista tools ativas (modal)
  /source          indexa arquivos e URLs no knowledge base
  /history         gerencia sessões salvas (salvar, exportar, branch)
  /novo            nova sessão
  /tokens          uso de tokens da sessão
  /copiar          copia última resposta do agente
  /limpar          limpa o chat
  /limpar-temp     remove tools temporárias
  /promover        promove tool temp → permanente

Atalhos de teclado
------------------
  Ctrl+Q  sair          Ctrl+N  nova sessão     Ctrl+S  salvar
  Ctrl+L  limpar        Ctrl+B  toggle sidebar  Ctrl+Y  modal de cópia
  F1      tools         F2      tasks           F3      skills
  F4      agentes       /       foca input      Tab     cicla painéis

Dependências
------------
  textual, rich, prompt_toolkit
  agent_loop, tools_registry, agent_loader
  history_store, token_tracker
"""

from __future__ import annotations

from datetime import datetime
import json
import re

from rich.text import Text
from rich.markdown import Markdown as RichMarkdown
from rich.console import Group
from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, ScrollableContainer
from textual.reactive import reactive
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Input,
    Label,
    ListItem,
    ListView,
    OptionList,
    RichLog,
    Sparkline,
    Static,
    TextArea,
)
from textual.widgets.option_list import Option

# ── integração com o loop agêntico ───────────────────────────────────────────
from agent_loop import run_agent, AgentResult
from task_defs import max_steps_padrao
from llm.roles import PERFIL_NUVEM, normalize_perfil
from tools_registry import load_tools, tools_schema
from agent_loader import load_agent, filter_tools, filter_mcp_tools, filter_local_tools, list_agents
from tool_dispatch import UNSAFE_TOOLS, filter_unsafe, get_path_checks
from workspace import get_workspace, init_workspace
from history_store import HistoryStore, DB_PATH
from mcp.manager import MCPManager
from image_input import parse_image_input, parse_image_command, format_image_hint, IMAGE_EXTENSIONS


# ─── helpers de task (espelhados de cli.py) ───────────────────────────────────

def load_task(path) -> dict | None:
    from pathlib import Path
    path = Path(path)
    if not path.exists():
        return None
    text  = path.read_text(encoding="utf-8")
    nome = objetivo = resultado = ""
    acoes: list[str] = []
    section = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("## task:"):
            nome = s.split(":", 1)[1].strip()
        elif s.startswith("objetivo:"):
            objetivo = s.split(":", 1)[1].strip(); section = None
        elif s in ("ações:", "acoes:"):
            section = "acoes"
        elif s.startswith("resultado esperado:"):
            resultado = s.split(":", 1)[1].strip(); section = None
        elif section == "acoes" and s.startswith("-"):
            acoes.append(s[1:].strip())
    if not nome or not acoes:
        return None
    return {"nome": nome, "objetivo": objetivo, "acoes": acoes, "resultado": resultado}


def find_tasks(query: str, tasks_dir) -> list:
    from pathlib import Path
    tasks_dir = Path(tasks_dir)
    if not tasks_dir.exists():
        return []
    q = query.lower().replace(" ", "-")
    matches = [p for p in tasks_dir.glob("*.md") if q in p.stem.lower()]
    matches.sort(key=lambda p: (0 if p.stem.lower() == q else 1, p.stem))
    return matches


def build_task_prompt(task: dict) -> str:
    acoes_fmt = "\n".join(f"  {i+1}. {a}" for i, a in enumerate(task["acoes"]))
    return (
        f"Execute a seguinte task: {task['nome']}\n\n"
        f"Objetivo: {task['objetivo']}\n\n"
        f"Ações a executar em ordem:\n{acoes_fmt}\n\n"
        f"Resultado esperado: {task['resultado']}\n\n"
        f"Siga as ações na ordem indicada. Se uma ação especificar [tool: nome], "
        f"use essa tool. Caso contrário, escolha a tool mais adequada disponível."
    )


def is_trusted_task_path(task_path, tasks_dir=None) -> bool:
    """
    Retorna True se a task está dentro da pasta tasks/ padrão do projeto.
    Espelhado de cli.py — tasks externas exigem confirmação do usuário.
    """
    from pathlib import Path
    base = (Path(tasks_dir) if tasks_dir else Path("tasks")).resolve()
    try:
        Path(task_path).resolve().relative_to(base)
        return True
    except ValueError:
        return False


MAX_STEPS_TASK = 12  # fallback; o valor efetivo vem de task_defs.max_steps_padrao


# monitor de sistema — opcionais
try:
    import psutil as _psutil
    _HAS_PSUTIL = True
except ImportError:
    _HAS_PSUTIL = False

try:
    import pynvml as _pynvml
    _pynvml.nvmlInit()
    _HAS_NVML = True
except Exception:
    _HAS_NVML = False

# ─── Paleta ───────────────────────────────────────────────────────────────────

P = {
    # Paleta única do Ciel: mesma familia do web/static/style.css. O site é
    # a referencia; aqui entram os mesmos valores (16 hex, 372 usos).
    "bg":      "#080d16",
    "surface": "#0d1424",
    "panel":   "#111c30",
    "border":  "#1e2e48",
    "dim":     "#162038",
    "muted":   "#4a5e7a",
    "silver":  "#94a8c4",
    "text":    "#e2eaf5",
    "accent":  "#38bdf8",
    "accent2": "#0ea5e9",
    "gold":    "#e8c84a",   # "você" — papel, não decoração
    "green":   "#34d399",
    "crimson": "#f87171",
    "orange":  "#f59e0b",
    "cyan":    "#22d3ee",   # tools
    "hi":      "#1a3a52",   # highlight seleção
}

ASCII_LOGO = """\
  ╭──────────────╮
  │  ◈  c i e l  │
  ╰──────────────╯"""

# ─── Helpers de mensagem ─────────────────────────────────────────────────────

_WEEKDAY_PT = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]

def ts() -> str:
    now = datetime.now()
    day = _WEEKDAY_PT[now.weekday()]
    return f"{day} {now.strftime('%H:%M')}"

def msg_user(text: str) -> Text:
    t = Text()
    t.append("  você", style=f"bold {P['gold']}")
    t.append(f"  {text}", style=P["text"])
    return t

_PILL_PREVIEW_LINES = 3   # quantas linhas do pill exibir antes de truncar

def msg_user_pill(pill_content: str, prompt: str) -> Text:
    """Exibe mensagem com pill truncado + prompt do usuário."""
    lines = pill_content.splitlines()
    n_total = len(lines)
    indent = "      "   # alinha com o texto após "você  "

    t = Text()
    t.append("  você", style=f"bold {P['gold']}")
    t.append(f"  ", style="")

    # badge do pill
    t.append(f"[Colado ~{n_total} linhas]", style=f"bold {P['gold']}")
    t.append("\n", style="")

    # preview das primeiras N linhas
    preview = lines[:_PILL_PREVIEW_LINES]
    for line in preview:
        t.append(indent, style="")
        t.append(line, style=f"dim {P['silver']}")
        t.append("\n", style="")

    # rodapé: +N linhas · prompt
    hidden = n_total - _PILL_PREVIEW_LINES
    if hidden > 0:
        t.append(indent, style="")
        t.append(f"+{hidden} linhas", style=f"dim {P['muted']}")
        if prompt:
            t.append(f"  \u00b7  ", style=f"dim {P['border']}")
            t.append(prompt, style=P["text"])
    elif prompt:
        t.append(indent, style="")
        t.append(prompt, style=P["text"])

    return t

def msg_agent(agent: str, text: str, tok_in: int = 0, tok_out: int = 0) -> Group:
    header = Text()
    header.append(f"  {agent}", style=f"bold {P['accent']}")
    if tok_in or tok_out:
        header.append(f"  ↑{tok_in:,} ↓{tok_out:,}", style=f"dim {P['muted']}")
    body = RichMarkdown(text)
    return Group(header, body)

def msg_tool(tool: str, result: str, step: int = 0) -> Text:
    t = Text()
    prefix = f"step {step}" if step else "    "
    t.append(f"  {prefix}  ", style=f"dim {P['muted']}")
    t.append(tool, style=f"bold {P['cyan']}")
    indent = " " * (2 + len(prefix) + 2)
    t.append(f"\n{indent}", style="")
    t.append("└─ ", style=f"dim {P['muted']}")
    t.append(result[:100], style=f"dim {P['silver']}")
    return t

def msg_system(text: str, kind: str = "info") -> Text:
    clr  = {"info": P["silver"], "ok": P["green"], "warn": P["orange"], "err": P["crimson"]}
    icon = {"info": "─", "ok": "✓", "warn": "!", "err": "✗"}
    t = Text()
    t.append(f"  {icon[kind]} ", style=f"bold {clr[kind]}")
    t.append(text, style=clr[kind])
    return t

def msg_sep() -> Text:
    return Text("  " + "─" * 72, style=f"dim {P['dim']}")

# ─── Fake data ────────────────────────────────────────────────────────────────

FAKE_AGENTS = [
    ("general",    "Agente de propósito geral"),
    ("dev_helper", "Auxílio em desenvolvimento"),
    ("researcher", "Pesquisa e síntese de fontes"),
    ("enem_tutor", "Preparação ENEM e vestibular"),
    ("rpg_master", "Mestre de RPG narrativo"),
]
FAKE_TASKS = [
    ("noticias",     "Coleta e resume notícias do dia"),
    ("backup_docs",  "Cópia de segurança de documentos"),
    ("analise_csv",  "Análise estatística de CSV"),
    ("resumo_pdf",   "Resumo de arquivo PDF"),
]
FAKE_SKILLS = [
    ("revisao_texto",  "Revisão gramatical e estilística"),
    ("gerador_teste",  "Gera testes unitários"),
    ("tradutor",       "Tradução pt/en/es"),
]


# ─── Modal de seleção interativo ─────────────────────────────────────────────

# ─── Autocomplete de comandos ─────────────────────────────────────────────────

COMMANDS: list[tuple[str, str]] = [
    ("/tool",              "lista/inspeciona ferramentas  [F1]"),
    ("/criar agente",      "cria agente via entrevista guiada"),
    ("/criar task",        "cria task via entrevista guiada"),
    ("/task",              "escolhe e executa task        [F2]"),
    ("/task <nome>",       "executa task diretamente"),
    ("/multitask",         "executa fluxo em tasks (use --cli)"),
    ("/multitask --fluxos", "lista fluxos disponíveis"),
    ("/skill",             "ativa skill disponível        [F3]"),
    ("/agente",            "troca persona interativo      [F4]"),
    ("/agente <nome>",     "troca persona diretamente"),
    ("/model",             "modelos — local e secundário  [F5]"),
    ("/perfil",            "perfil local/nuvem da sessão"),
    ("/perfil <local|nuvem>", "troca o orquestrador da sessão"),
    ("/model <nome>",      "troca modelo Ollama direto"),
    ("/connect",           "configura provedor do modelo secundário"),
    ("/novo",              "nova sessão"),
    ("/limpar",            "limpa display"),
    ("/history",           "lista sessões salvas"),
    ("/history salvar",    "salva sessão atual"),
    ("/history exportar",  "exporta como .md"),
    ("/history <agente>",  "filtra sessões por agente"),
    ("/source <arquivo>",  "indexa na base de conhecimento"),
    ("/source --listar",   "lista fontes"),
    ("/source --global",   "fonte compartilhada"),
    ("/source --remover",  "remove fonte por id"),
    ("/source --limpar-orfas", "remove fontes órfãs"),
    ("/tokens",            "uso de tokens desta sessão"),
    ("/modo",              "modo atual (chat/build)"),
    ("/modo chat",         "volta para conversa"),
    ("/modo build",        "ativa build (exige nuvem)"),
    ("/subagente",         "lista subagentes da última execução"),
    ("/subagente t1",      "detalha subagente por id/título"),
    ("/subagente stop",    "cancela o subagente em execução"),
    ("/lab",               "lista estudos e labs salvos"),
    ("/lab salvar nome",   "copia o estudo atual para o histórico"),
    ("/preview",           "lista previews locais"),
    ("/preview stop",      "para o preview ativo, sem chamar modelo"),
    ("/copiar",            "copia última resposta"),
    ("/safe",              "toggle modo seguro"),
    ("/workspace",         "mostra workspace ativo e grants"),
    ("/workspace <path>",  "libera pasta/arquivo fora do workspace"),
    ("/limpar-temp",       "remove tools temporárias"),
    ("/promover <nome>",   "promove tool temp a permanente"),
    ("/mcp",               "lista servidores MCP e status"),
    ("/mcp -v",            "lista MCP com tools de cada servidor"),
    ("/img <arquivo>",     "envia imagem ao modelo"),
    ("/img <arquivo> <texto>", "envia imagem com prompt"),
    ("/imagem <arquivo>", "alias de /img"),
    ("/ajuda",             "lista todos os comandos"),
    ("/sair",              "encerra"),
]


# ─── Input customizado — intercepta paste multilinha ─────────────────────────

_PASTE_THRESHOLD = 4   # linhas mínimas para ativar o colapso

class CielInput(Input):
    """
    Subclasse de Input que substitui _on_paste para capturar texto
    colado com múltiplas linhas antes que o Input nativo o trunce.
    Texto curto (< _PASTE_THRESHOLD linhas) segue o comportamento padrão.
    """

    def on_paste(self, event: events.Paste) -> None:
        text = event.text or ""
        lines = text.splitlines()
        event.prevent_default()  # impede o Input nativo de inserir o texto também
        if len(lines) >= _PASTE_THRESHOLD:
            # redireciona para o app tratar como PastePill
            event.stop()
            self.app._handle_long_paste(text)
        else:
            # insere manualmente no cursor (comportamento equivalente ao padrão)
            self.insert_text_at_cursor(text.splitlines()[0] if lines else text)


class CmdSuggest(Static):
    """Autocomplete flutuante — aparece acima do input quando texto comeca com /."""

    PAGE = 8  # itens visiveis por vez

    def __init__(self, **kw):
        super().__init__("", **kw)
        self._items: list[tuple[str, str]] = []
        self._cursor: int = 0
        self._offset: int = 0  # primeiro item visivel

    def refresh_suggestions(self, query: str) -> None:
        q = query.lower()
        self._items = [(c, d) for c, d in COMMANDS if c.startswith(q)]
        self._cursor = 0
        self._offset = 0
        self._redraw()
        self.display = bool(self._items)

    def hide(self) -> None:
        self._items = []
        self.display = False

    def move(self, delta: int) -> None:
        if not self._items:
            return
        self._cursor = (self._cursor + delta) % len(self._items)
        # ajusta janela para manter cursor visivel
        if self._cursor < self._offset:
            self._offset = self._cursor
        elif self._cursor >= self._offset + self.PAGE:
            self._offset = self._cursor - self.PAGE + 1
        self._redraw()

    def current_cmd(self) -> str | None:
        if not self._items:
            return None
        return self._items[self._cursor][0]

    def _redraw(self) -> None:
        t = Text()
        total   = len(self._items)
        visible = self._items[self._offset : self._offset + self.PAGE]
        for rel, (cmd, desc) in enumerate(visible):
            i = self._offset + rel
            if i == self._cursor:
                t.append(f" {cmd:<22}", style=f"bold reverse {P['accent']}")
                t.append(f" {desc} \n", style=f"reverse {P['silver']}")
            else:
                t.append(f" {cmd:<22}", style=f"bold {P['gold']}")
                t.append(f" {desc}\n",  style=f"dim {P['silver']}")
        # indicador de scroll
        if total > self.PAGE:
            showing = f"{self._offset + 1}-{min(self._offset + self.PAGE, total)}/{total}"
            t.append(f" {'':22} {showing:>10}\n", style=f"dim {P['muted']}")
        self.update(t)


# ─── Detecção de URL ──────────────────────────────────────────────────────────

_URL_RE = re.compile(
    r'https?://[^\s]+'          # http(s)://...
    r'|www\.[^\s]+'             # www....
    r'|[^\s]+\.(com|org|net|io|dev|br|ai|app|md|pdf|txt)/[^\s]*',  # domain/path
    re.IGNORECASE,
)

def _extract_urls(text: str) -> tuple[list[str], str]:
    """Retorna (lista de URLs encontradas, texto sem as URLs)."""
    urls = _URL_RE.findall(text) if isinstance(_URL_RE.findall(text), list) else []
    # findall retorna strings quando não há grupos — garantir lista de str
    urls = [m if isinstance(m, str) else m[0] for m in _URL_RE.finditer(text)]
    urls = [m.group() for m in _URL_RE.finditer(text)]
    remainder = _URL_RE.sub("", text).strip()
    return urls, remainder


# ─── Link Chip — tag visual para URLs no input ───────────────────────────────

class LinkChip(Static):
    """
    Chip compacto exibido antes do Input quando uma URL é detectada.
    Clicável para remover. Cada instância representa uma URL.
    """

    DEFAULT_CSS = f"""
    LinkChip {{
        height: 1;
        width: auto;
        background: {P['hi']};
        color: {P['cyan']};
        padding: 0 1;
        margin: 0 1 0 0;
    }}
    LinkChip:hover {{
        background: {P['dim']};
        color: {P['crimson']};
    }}
    """

    def __init__(self, url: str, **kw) -> None:
        super().__init__(**kw)
        self.url = url
        # exibe só o domínio + "×" para não tomar espaço
        try:
            domain = url.split("//")[-1].split("/")[0]
        except Exception:
            domain = url[:24]
        self._label = f"⬡ {domain}  ×"

    def render(self) -> Text:
        t = Text(no_wrap=True, overflow="ellipsis")
        t.append(self._label, style=f"bold {P['cyan']}")
        return t

    def on_click(self) -> None:
        """Remove o chip e devolve a URL para o input."""
        self.app._remove_link_chip(self)


# ─── Paste Pill — recolhe textos longos colados ──────────────────────────────

class PastePill(Static):
    """
    Pill que substitui texto longo colado no input.
    Exibe '[Colado ~N linhas]'; clique para expandir de volta.
    """

    DEFAULT_CSS = f"""
    PastePill {{
        height: 1;
        width: auto;
        background: {P['dim']};
        color: {P['gold']};
        padding: 0 1;
        margin: 0 1 0 0;
    }}
    PastePill:hover {{
        background: {P['hi']};
        color: {P['orange']};
    }}
    """

    def __init__(self, content: str, **kw) -> None:
        super().__init__(**kw)
        self._content = content
        n = len(content.splitlines())
        self._label = f"[Colado ~{n} linhas]  ×"

    @property
    def content(self) -> str:
        return self._content

    def render(self) -> Text:
        t = Text(no_wrap=True, overflow="ellipsis")
        t.append(self._label, style=f"bold {P['gold']}")
        return t

    def on_click(self) -> None:
        """Abre modal de edição do conteúdo colado."""
        self.app._open_paste_editor(self)


# ─── Modal de edição do conteúdo colado ──────────────────────────────────────

class PasteEditModal(ModalScreen):
    """
    Modal com TextArea para visualizar e editar o conteúdo colado
    antes de confirmar. Confirmar atualiza o pill; Esc cancela.
    """

    BINDINGS = [
        Binding("escape", "dismiss", show=False),
        Binding("ctrl+g", "confirm", show=False, description="confirmar"),
        Binding("ctrl+d", "delete",  show=False, description="deletar"),
    ]

    CSS = f"""
    PasteEditModal {{
        align: center middle;
    }}
    #paste-modal-box {{
        width: 80%;
        max-width: 100;
        height: 60%;
        max-height: 40;
        background: {P['panel']};
        border: solid {P['gold']};
        layout: vertical;
        padding: 0;
    }}
    #paste-modal-header {{
        height: 2;
        background: {P['surface']};
        border-bottom: solid {P['border']};
        color: {P['gold']};
        text-style: bold;
        content-align: left middle;
        padding: 0 2;
    }}
    #paste-modal-area {{
        height: 1fr;
        background: {P['bg']};
        border: none;
        padding: 1 2;
    }}
    #paste-modal-footer {{
        height: 3;
        background: {P['surface']};
        border-top: solid {P['border']};
        layout: horizontal;
        align: right middle;
        padding: 0 2;
    }}
    #paste-btn-confirm {{
        background: {P['accent']};
        color: {P['bg']};
        border: none;
        margin: 0 1;
        min-width: 14;
    }}
    #paste-btn-confirm:hover {{
        background: {P['cyan']};
    }}
    #paste-btn-cancel {{
        background: {P['dim']};
        color: {P['silver']};
        border: none;
        margin: 0 1;
        min-width: 10;
    }}
    #paste-btn-cancel:hover {{
        background: {P['muted']};
        color: {P['text']};
    }}
    #paste-btn-delete {{
        background: {P['surface']};
        color: {P['crimson']};
        border: none;
        margin: 0 1;
        min-width: 10;
    }}
    #paste-btn-delete:hover {{
        background: {P['crimson']};
        color: {P['bg']};
    }}
    """

    def __init__(self, content: str, **kw) -> None:
        super().__init__(**kw)
        self._original = content

    def compose(self) -> ComposeResult:
        n = len(self._original.splitlines())
        with Vertical(id="paste-modal-box"):
            yield Static(
                f"  ✎  conteúdo colado  ·  {n} linhas  ·  edite e confirme",
                id="paste-modal-header",
            )
            yield TextArea(self._original, id="paste-modal-area", soft_wrap=False)
            with Horizontal(id="paste-modal-footer"):
                yield Button("Ctrl+G  confirmar", id="paste-btn-confirm", variant="primary")
                yield Button("Esc  cancelar", id="paste-btn-cancel")
                yield Button("Ctrl+D  deletar", id="paste-btn-delete")

    def on_mount(self) -> None:
        self.query_one("#paste-modal-area", TextArea).focus()

    def on_key(self, event: events.Key) -> None:
        if event.key == "ctrl+g":
            event.stop()
            self.action_confirm()
        elif event.key == "ctrl+d":
            event.stop()
            self.dismiss(("delete", ""))
        elif event.key in ("ctrl+up", "ctrl+down"):
            event.stop()
            area = self.query_one("#paste-modal-area", TextArea)
            row, col = area.cursor_location
            if event.key == "ctrl+up":
                area.cursor_location = (max(0, row - 1), col)
            else:
                last = len(area.text.splitlines()) - 1
                area.cursor_location = (min(last, row + 1), col)

    def action_confirm(self) -> None:
        text = self.query_one("#paste-modal-area", TextArea).text
        self.dismiss(("keep", text))

    def action_delete(self) -> None:
        self.dismiss(("delete", ""))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "paste-btn-confirm":
            text = self.query_one("#paste-modal-area", TextArea).text
            self.dismiss(("keep", text))
        elif event.button.id == "paste-btn-delete":
            self.dismiss(("delete", ""))
        else:
            self.dismiss(None)


class CopyModal(ModalScreen):
    """Modal de visualização do chat para seleção e cópia de texto."""

    BINDINGS = [
        Binding("ctrl+y", "dismiss", show=False),
        Binding("escape", "dismiss", show=False),
    ]

    CSS = f"""
    CopyModal {{
        background: {P['bg']};
    }}
    #copy-modal-box {{
        width: 100%;
        height: 100%;
        background: {P['bg']};
        layout: vertical;
    }}
    #copy-modal-header {{
        height: 2;
        background: {P['surface']};
        border-bottom: solid {P['gold']};
        color: {P['gold']};
        text-style: bold;
        content-align: center middle;
    }}
    #copy-modal-log {{
        width: 100%;
        height: 1fr;
        background: {P['bg']};
        padding: 1 3;
    }}
    #copy-modal-footer {{
        height: 2;
        background: {P['surface']};
        border-top: solid {P['border']};
        color: {P['muted']};
        content-align: center middle;
    }}
    """

    def __init__(self, lines: list, **kw):
        super().__init__(**kw)
        self._lines = lines

    def compose(self) -> ComposeResult:
        with Vertical(id="copy-modal-box"):
            yield Static(
                "✂  MODO SELEÇÃO — Shift+arrastar para copiar",
                id="copy-modal-header"
            )
            yield RichLog(id="copy-modal-log", highlight=False,
                         markup=False, wrap=True)
            yield Static(
                "Ctrl+Y ou Esc para voltar",
                id="copy-modal-footer"
            )

    def on_mount(self) -> None:
        log = self.query_one("#copy-modal-log", RichLog)
        for line in self._lines:
            log.write(line)


class ToolConfirmModal(ModalScreen):
    """
    Modal de confirmação de criação de tool (create_tool / create_temp_tool).
    Equivalente ao prompt [s/n/a] da CLI, adaptado para a TUI.
    Retorna: "sim" | "auto" | "nao"
    """

    BINDINGS = [
        Binding("escape", "deny", show=False),
        Binding("s", "allow_once", show=False),
        Binding("a", "allow_auto", show=False),
        Binding("n", "deny",       show=False),
    ]

    CSS = f"""
    ToolConfirmModal {{
        align: center middle;
    }}
    #tool-confirm-box {{
        width: 72;
        height: auto;
        max-height: 36;
        background: {P['panel']};
        border: solid {P['orange']};
        padding: 1 2;
    }}
    #tool-confirm-title {{
        height: 2;
        color: {P['orange']};
        text-style: bold;
        content-align: left middle;
        border-bottom: solid {P['border']};
        margin-bottom: 1;
    }}
    #tool-confirm-code {{
        height: auto;
        max-height: 16;
        background: {P['surface']};
        border: solid {P['border']};
        color: {P['silver']};
        padding: 1 2;
        margin-bottom: 1;
    }}
    #tool-confirm-hint {{
        height: 1;
        color: {P['muted']};
        content-align: left middle;
        margin-top: 1;
    }}
    #tool-confirm-btns {{
        height: 3;
        layout: horizontal;
        align: right middle;
        margin-top: 1;
        border-top: solid {P['border']};
        padding-top: 1;
    }}
    #tool-btn-sim {{
        background: {P['accent']};
        color: {P['bg']};
        text-style: none;
        border: none;
        margin: 0 1;
        min-width: 14;
    }}
    #tool-btn-auto {{
        background: {P['orange']};
        color: {P['bg']};
        text-style: none;
        border: none;
        margin: 0 1;
        min-width: 22;
    }}
    #tool-btn-nao {{
        background: {P['surface']};
        color: {P['crimson']};
        text-style: none;
        border: none;
        margin: 0 1;
        min-width: 10;
    }}
    """

    def __init__(self, tool_name: str, tool_code: str, **kw) -> None:
        super().__init__(**kw)
        self._tool_name = tool_name
        self._tool_code = tool_code

    def compose(self) -> ComposeResult:
        preview = self._tool_code[:800] + ("…" if len(self._tool_code) > 800 else "")
        with Vertical(id="tool-confirm-box"):
            yield Static(
                f"  ⚡ criar tool: {self._tool_name}",
                id="tool-confirm-title",
            )
            yield Static(preview, id="tool-confirm-code")
            yield Label(
                r"\[s] sim, só agora   \[a] auto (sessão inteira)   \[n] não   · Esc cancela",
                id="tool-confirm-hint",
            )
            with Horizontal(id="tool-confirm-btns"):
                yield Button("Sim",             id="tool-btn-sim",  variant="primary")
                yield Button("Auto (sessão)",   id="tool-btn-auto")
                yield Button("Não",             id="tool-btn-nao")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        mapping = {
            "tool-btn-sim":  "sim",
            "tool-btn-auto": "auto",
            "tool-btn-nao":  "nao",
        }
        self.dismiss(mapping.get(event.button.id, "nao"))

    def action_allow_once(self) -> None: self.dismiss("sim")
    def action_allow_auto(self) -> None: self.dismiss("auto")
    def action_deny(self)       -> None: self.dismiss("nao")


class AskUserModal(ModalScreen):
    """
    Modal genérico usado por tools INTERACTIVE (ex: entrevista_interativa)
    pra perguntar algo ao usuário em vez de input()/print() direto.
    Com opções -> botões (um por opção, também selecionável por número).
    Sem opções -> campo de texto livre.
    Retorna a resposta escolhida/digitada como string ("" se cancelado).
    """

    BINDINGS = [
        Binding("escape", "cancel", show=False),
    ]

    CSS = f"""
    AskUserModal {{
        align: center middle;
    }}
    #ask-box {{
        width: 70;
        height: auto;
        max-height: 30;
        background: {P['panel']};
        border: solid {P['accent']};
        padding: 1 2;
    }}
    #ask-title {{
        height: auto;
        color: {P['accent']};
        text-style: bold;
        content-align: left middle;
        border-bottom: solid {P['border']};
        margin-bottom: 1;
        padding-bottom: 1;
    }}
    #ask-opts {{
        height: auto;
        margin-bottom: 1;
    }}
    .ask-opt-btn {{
        width: 100%;
        background: {P['surface']};
        color: {P['silver']};
        text-style: none;
        border: none;
        margin-bottom: 1;
    }}
    #ask-input {{
        margin-bottom: 1;
    }}
    #ask-hint {{
        height: 1;
        color: {P['muted']};
        content-align: left middle;
    }}
    """

    def __init__(self, pergunta: str, opcoes: list[str] | None = None, **kw) -> None:
        super().__init__(**kw)
        self._pergunta = pergunta
        self._opcoes = list(opcoes) if opcoes else []

    def compose(self) -> ComposeResult:
        with Vertical(id="ask-box"):
            yield Static(f"  ? {self._pergunta}", id="ask-title")
            if self._opcoes:
                with Vertical(id="ask-opts"):
                    for i, opt in enumerate(self._opcoes):
                        yield Button(f"{i + 1}) {opt}", id=f"ask-opt-{i}", classes="ask-opt-btn")
                yield Label("Clique numa opção ou digite o número   · Esc cancela", id="ask-hint")
            else:
                yield Input(placeholder="Digite sua resposta…", id="ask-input")
                yield Label("Enter confirma   · Esc cancela", id="ask-hint")

    def on_mount(self) -> None:
        if not self._opcoes:
            self.query_one("#ask-input", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid.startswith("ask-opt-"):
            idx = int(bid.rsplit("-", 1)[-1])
            self.dismiss(self._opcoes[idx])

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()  # sem isso, o evento sobe até o App e dispara _dispatch()
        self.dismiss(event.value)

    def on_key(self, event) -> None:
        if self._opcoes and event.key.isdigit():
            idx = int(event.key) - 1
            if 0 <= idx < len(self._opcoes):
                self.dismiss(self._opcoes[idx])

    def action_cancel(self) -> None:
        self.dismiss("")


class WorkspaceModal(ModalScreen):
    """
    Modal de confirmação de acesso a path fora do workspace.
    Equivalente ao prompt [s/a/n] da CLI para path guard.
    Retorna: "sim" | "sempre" | "nao"
    """

    BINDINGS = [
        Binding("escape", "deny",        show=False),
        Binding("s",      "allow_once",  show=False),
        Binding("a",      "allow_always", show=False),
        Binding("n",      "deny",        show=False),
    ]

    CSS = f"""
    WorkspaceModal {{
        align: center middle;
    }}
    #ws-modal-box {{
        width: 68;
        height: auto;
        background: {P['panel']};
        border: solid {P['orange']};
        padding: 1 2;
    }}
    #ws-modal-title {{
        height: 2;
        color: {P['orange']};
        text-style: bold;
        content-align: left middle;
        border-bottom: solid {P['border']};
        margin-bottom: 1;
    }}
    #ws-modal-path {{
        height: auto;
        background: {P['surface']};
        border: solid {P['border']};
        color: {P['text']};
        padding: 1 2;
        margin-bottom: 1;
    }}
    #ws-modal-hint {{
        height: 1;
        color: {P['muted']};
        content-align: left middle;
        margin-top: 1;
    }}
    #ws-modal-btns {{
        height: 3;
        layout: horizontal;
        align: right middle;
        margin-top: 1;
        border-top: solid {P['border']};
        padding-top: 1;
    }}
    #ws-btn-sim {{
        background: {P['accent']};
        color: {P['bg']};
        text-style: none;
        border: none;
        margin: 0 1;
        min-width: 18;
    }}
    #ws-btn-sempre {{
        background: {P['orange']};
        color: {P['bg']};
        text-style: none;
        border: none;
        margin: 0 1;
        min-width: 24;
    }}
    #ws-btn-nao {{
        background: {P['surface']};
        color: {P['crimson']};
        text-style: none;
        border: none;
        margin: 0 1;
        min-width: 10;
    }}
    """

    def __init__(self, raw_path: str, need_write: bool, **kw) -> None:
        super().__init__(**kw)
        self._raw_path  = raw_path
        self._need_write = need_write

    def compose(self) -> ComposeResult:
        from pathlib import Path as _Path
        target   = _Path(self._raw_path).expanduser()
        resolved = str(target.resolve() if target.exists() else target)
        tipo     = "arquivo" if target.is_file() else ("pasta" if target.is_dir() else "caminho")
        acao     = "escrever em" if self._need_write else "ler"

        with Vertical(id="ws-modal-box"):
            yield Static(
                f"  permissão de acesso · fora do workspace",
                id="ws-modal-title",
            )
            yield Static(
                f"quer {acao} {tipo}:\n{resolved}",
                id="ws-modal-path",
            )
            yield Label(
                r"\[s] sim, só agora   \[a] sim, e lembrar   \[n] não   · Esc cancela",
                id="ws-modal-hint",
            )
            with Horizontal(id="ws-modal-btns"):
                yield Button("Sim, só essa vez",    id="ws-btn-sim",    variant="primary")
                yield Button("Sim, e lembrar",      id="ws-btn-sempre")
                yield Button("Não",                 id="ws-btn-nao")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        mapping = {
            "ws-btn-sim":    "sim",
            "ws-btn-sempre": "sempre",
            "ws-btn-nao":    "nao",
        }
        self.dismiss(mapping.get(event.button.id, "nao"))

    def action_allow_once(self)   -> None: self.dismiss("sim")
    def action_allow_always(self) -> None: self.dismiss("sempre")
    def action_deny(self)         -> None: self.dismiss("nao")


class WorkspaceGrantModal(ModalScreen):
    """
    Modal para /workspace <caminho> — permite o usuário liberar um
    path manualmente antes de iniciar uma tarefa, escolhendo entre
    leitura, leitura+escrita ou cancelar.
    Retorna: "leitura" | "escrita" | "nao"
    """

    BINDINGS = [
        Binding("escape", "deny",    show=False),
        Binding("l",      "read",    show=False),
        Binding("e",      "write",   show=False),
        Binding("n",      "deny",    show=False),
    ]

    CSS = f"""
    WorkspaceGrantModal {{
        align: center middle;
    }}
    #wsgrant-box {{
        width: 60;
        height: auto;
        background: {P['panel']};
        border: solid {P['accent']};
        padding: 1 2;
    }}
    #wsgrant-title {{
        height: 2;
        color: {P['accent']};
        text-style: bold;
        content-align: left middle;
        border-bottom: solid {P['border']};
        margin-bottom: 1;
    }}
    #wsgrant-path {{
        height: auto;
        background: {P['surface']};
        color: {P['text']};
        padding: 1 2;
        margin-bottom: 1;
    }}
    #wsgrant-hint {{
        height: 1;
        color: {P['muted']};
        content-align: left middle;
        margin-top: 1;
    }}
    #wsgrant-btns {{
        height: 3;
        layout: horizontal;
        align: right middle;
        margin-top: 1;
        border-top: solid {P['border']};
        padding-top: 1;
    }}
    #wsgrant-btn-leitura {{
        background: {P['accent']};
        color: {P['bg']};
        text-style: none;
        border: none;
        margin: 0 1;
        min-width: 14;
    }}
    #wsgrant-btn-escrita {{
        background: {P['orange']};
        color: {P['bg']};
        text-style: none;
        border: none;
        margin: 0 1;
        min-width: 22;
    }}
    #wsgrant-btn-nao {{
        background: {P['surface']};
        color: {P['crimson']};
        text-style: none;
        border: none;
        margin: 0 1;
        min-width: 12;
    }}
    """

    def __init__(self, raw_path: str, **kw) -> None:
        super().__init__(**kw)
        self._raw_path = raw_path

    def compose(self) -> ComposeResult:
        from pathlib import Path as _Path
        target   = _Path(self._raw_path).expanduser()
        resolved = str(target.resolve() if target.exists() else target)
        tipo     = "arquivo" if target.is_file() else "pasta"

        with Vertical(id="wsgrant-box"):
            yield Static(f"  liberar {tipo}", id="wsgrant-title")
            yield Static(resolved, id="wsgrant-path")
            yield Label(
                r"\[l] leitura   \[e] leitura+escrita   \[n] cancelar   · Esc cancela",
                id="wsgrant-hint",
            )
            with Horizontal(id="wsgrant-btns"):
                yield Button("Leitura",             id="wsgrant-btn-leitura", variant="primary")
                yield Button("Leitura + escrita",   id="wsgrant-btn-escrita")
                yield Button("Cancelar",            id="wsgrant-btn-nao")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        mapping = {
            "wsgrant-btn-leitura": "leitura",
            "wsgrant-btn-escrita": "escrita",
            "wsgrant-btn-nao":     "nao",
        }
        self.dismiss(mapping.get(event.button.id, "nao"))

    def action_read(self)  -> None: self.dismiss("leitura")
    def action_write(self) -> None: self.dismiss("escrita")
    def action_deny(self)  -> None: self.dismiss("nao")


class ModelModal(ModalScreen):
    """
    Modal de /model — exibe modelo local e secundário ativo,
    lista providers configurados em secrets.json e permite trocar.
    Retorna None (sem mudança) ou (pid, model, base_url) ao selecionar.
    """

    BINDINGS = [
        Binding("escape", "dismiss", show=False),
        Binding("q",      "dismiss", show=False),
    ]

    CSS = f"""
    ModelModal {{
        align: center middle;
    }}
    #model-modal-box {{
        width: 74;
        height: auto;
        max-height: 36;
        background: {P['panel']};
        border: solid {P['accent']};
        padding: 1 2;
    }}
    #model-modal-title {{
        height: 2;
        color: {P['accent']};
        text-style: bold;
        content-align: left middle;
        border-bottom: solid {P['border']};
        margin-bottom: 1;
    }}
    #model-modal-status {{
        height: auto;
        color: {P['text']};
        margin-bottom: 1;
        padding: 0 1;
    }}
    #model-modal-list {{
        height: auto;
        max-height: 12;
        background: {P['panel']};
        border: none;
        padding: 0;
    }}
    #model-modal-list > .option-list--option {{
        color: {P['silver']};
        padding: 0 1;
    }}
    #model-modal-list > .option-list--option-highlighted {{
        background: {P['hi']};
        color: {P['accent']};
    }}
    #model-modal-list > .option-list--option:hover {{
        background: {P['dim']};
        color: {P['text']};
    }}
    #model-modal-hint {{
        height: 1;
        color: {P['muted']};
        content-align: center middle;
        margin-top: 1;
        border-top: solid {P['border']};
    }}
    """

    def __init__(self, current_local: str, **kw) -> None:
        super().__init__(**kw)
        self._current_local = current_local
        self._entries: list[tuple] = []   # (secret_key, pid, model, base_url, has_key, is_active)

    def _load_entries(self) -> tuple[dict, list[tuple]]:
        """Lê ciel_config.json e secrets.json. Mesma lógica do /model na CLI."""
        import json
        from pathlib import Path
        from trust.secrets import secrets as _sm

        cfg_path = Path("ciel_config.json")
        active_cfg: dict = {}
        if cfg_path.exists():
            try:
                active_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            except Exception:
                pass

        active_pid   = active_cfg.get("provider_id", "")
        active_model = active_cfg.get("model", "")

        secret_keys = _sm.list_providers()

        def _parse_key(key: str) -> tuple[str, str]:
            if ":" in key:
                pid, mdl = key.split(":", 1)
                return pid, mdl
            fallback = _sm.load_provider(key, "") or {}
            return key, fallback.get("model", "")

        entries: list[tuple] = []
        for sk in secret_keys:
            spid, smod = _parse_key(sk)
            scfg       = _sm.load_provider(spid, smod) or {}
            surl       = scfg.get("base_url", "")
            has_key    = bool(scfg.get("api_key", "").strip())
            is_active  = (active_pid == spid and active_model == smod)
            entries.append((sk, spid, smod, surl, has_key, is_active))

        return active_cfg, entries

    def compose(self) -> ComposeResult:
        import os
        from trust.secrets import secrets as _sm

        active_cfg, self._entries = self._load_entries()
        active_pid   = active_cfg.get("provider_id", "")
        active_model = active_cfg.get("model", "")

        # ── monta texto de status ─────────────────────────────────────────
        status = Text()
        status.append(f"  {'local':<12}", style=f"dim {P['silver']}")
        status.append(f"{self._current_local}\n", style=f"bold {P['gold']}")

        via_env = os.environ.get("SECONDARY_MODEL_API_KEY", "").strip()
        if via_env:
            status.append(f"  {'secundário':<12}", style=f"dim {P['silver']}")
            status.append("via variável de ambiente\n", style=P["green"])
        elif active_pid and active_model:
            key_ok = (
                _sm.get_api_key(active_pid, active_model)
                or _sm.get_api_key(active_pid)
            )
            short = active_model.split("/")[-1]
            status.append(f"  {'secundário':<12}", style=f"dim {P['silver']}")
            if key_ok:
                status.append(f"{active_pid}", style=P["green"])
                status.append(f"  {short}", style=f"bold {P['cyan']}")
                status.append(f"  {active_cfg.get('base_url', '')}\n",
                              style=f"dim {P['muted']}")
            else:
                status.append(f"{active_pid} · {short}", style=P["orange"])
                status.append("  (chave não encontrada — use /connect)\n",
                              style=f"dim {P['muted']}")
        elif active_cfg.get("api_key", "").strip() not in ("", "SUA_CHAVE_AQUI"):
            short = active_cfg.get("model", "").split("/")[-1]
            status.append(f"  {'secundário':<12}", style=f"dim {P['silver']}")
            status.append(f"{short}", style=P["green"])
            status.append("  (config legada — ciel_config.json)\n",
                          style=f"dim {P['muted']}")
        else:
            status.append(f"  {'secundário':<12}", style=f"dim {P['silver']}")
            status.append("não configurado\n", style=f"dim {P['muted']}")

        # ── monta opções ──────────────────────────────────────────────────
        options: list[Option] = []
        for i, (sk, spid, smod, surl, has_key, is_active) in enumerate(self._entries):
            short     = smod.split("/")[-1] if smod else ""
            key_badge = "" if has_key else "  (sem chave)"
            act_badge = "  ← ativo" if is_active else ""
            label     = f"{i + 1})  {spid:<14}  {short}{key_badge}{act_badge}"
            options.append(Option(label, id=sk))

        with Vertical(id="model-modal-box"):
            yield Label("  ◈  modelo", id="model-modal-title")
            yield Static(status, id="model-modal-status")
            if options:
                yield OptionList(*options, id="model-modal-list")
                yield Label(
                    "↑↓ navegar   Enter ativar   Esc cancelar"
                    "   /connect para adicionar",
                    id="model-modal-hint",
                )
            else:
                yield Label(
                    "nenhum provider configurado — use /connect para adicionar",
                    id="model-modal-hint",
                )

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        sk = event.option.id
        # acha a entrada correspondente
        entry = next((e for e in self._entries if e[0] == sk), None)
        if entry is None:
            self.dismiss(None)
            return
        _, pid, model, base_url, _, is_active = entry
        if is_active:
            self.dismiss(None)   # já ativo, não muda nada
            return
        self.dismiss((pid, model, base_url))

    def on_key(self, event: events.Key) -> None:
        """Atalho numérico — igual ao AskUserModal."""
        if event.key.isdigit():
            idx = int(event.key) - 1
            if 0 <= idx < len(self._entries):
                _, pid, model, base_url, _, is_active = self._entries[idx]
                if not is_active:
                    self.dismiss((pid, model, base_url))
                else:
                    self.dismiss(None)


class ConnectModal(ModalScreen):
    """
    Modal de /connect — lista providers de providers.json.
    Passo 1: selecionar provider.
    Passo 2: confirmar/editar URL + model + api_key (senhas com asteriscos).
    Ao confirmar, chama SecretsManager.save_provider() e nunca exibe a chave.
    """

    BINDINGS = [
        Binding("escape", "go_back", show=False),
    ]

    CSS = f"""
    ConnectModal {{
        align: center middle;
    }}
    #connect-modal-box {{
        width: 76;
        height: auto;
        max-height: 38;
        background: {P['panel']};
        border: solid {P['cyan']};
        padding: 1 2;
    }}
    #connect-modal-title {{
        height: 2;
        color: {P['cyan']};
        text-style: bold;
        content-align: left middle;
        border-bottom: solid {P['border']};
        margin-bottom: 1;
    }}
    #connect-provider-list {{
        height: auto;
        max-height: 14;
        background: {P['panel']};
        border: none;
        padding: 0;
        margin-bottom: 1;
    }}
    #connect-provider-list > .option-list--option {{
        color: {P['silver']};
        padding: 0 1;
    }}
    #connect-provider-list > .option-list--option-highlighted {{
        background: {P['hi']};
        color: {P['cyan']};
    }}
    #connect-provider-list > .option-list--option:hover {{
        background: {P['dim']};
        color: {P['text']};
    }}
    /* ── passo 2: formulário ── */
    #connect-form {{
        height: auto;
        display: none;
    }}
    #connect-form.visible {{
        display: block;
    }}
    #connect-form-note {{
        height: auto;
        color: {P['muted']};
        margin-bottom: 1;
        padding: 0 1;
    }}
    .connect-field-label {{
        height: 1;
        color: {P['silver']};
        margin-top: 1;
        padding: 0 1;
    }}
    .connect-field-input {{
        margin-bottom: 0;
    }}
    #connect-modal-btns {{
        height: 3;
        layout: horizontal;
        align: right middle;
        margin-top: 1;
        border-top: solid {P['border']};
        padding-top: 1;
        display: none;
    }}
    #connect-modal-btns.visible {{
        display: block;
    }}
    #connect-btn-confirm {{
        background: {P['accent']};
        color: {P['bg']};
        text-style: none;
        border: none;
        margin: 0 1;
        min-width: 14;
    }}
    #connect-btn-confirm:hover {{
        background: {P['cyan']};
    }}
    #connect-btn-back {{
        background: {P['surface']};
        color: {P['silver']};
        text-style: none;
        border: none;
        margin: 0 1;
        min-width: 10;
    }}
    #connect-modal-hint {{
        height: 1;
        color: {P['muted']};
        content-align: center middle;
        margin-top: 1;
        border-top: solid {P['border']};
    }}
    """

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self._providers: list[dict] = []
        self._selected: dict | None = None   # provider escolhido no passo 1
        self._step = 1

    def _load_providers(self) -> list[dict]:
        import json
        from pathlib import Path
        for candidate in (Path("providers.json"), Path(__file__).parent / "providers.json"):
            if candidate.exists():
                try:
                    return json.loads(candidate.read_text(encoding="utf-8")).get("providers", [])
                except Exception:
                    pass
        return []

    def compose(self) -> ComposeResult:
        self._providers = self._load_providers()
        options = [
            Option(
                f"{p['name']:<24}  {p.get('notes', '')[:36]}",
                id=p["id"],
            )
            for p in self._providers
        ]

        with Vertical(id="connect-modal-box"):
            yield Label("  ⬡  /connect — provedor do modelo secundário",
                        id="connect-modal-title")

            # ── passo 1: lista de providers ───────────────────────────────
            if options:
                yield OptionList(*options, id="connect-provider-list")
            else:
                yield Label(
                    "providers.json não encontrado.",
                    id="connect-modal-hint",
                )

            # ── passo 2: formulário (oculto até seleção) ──────────────────
            with Vertical(id="connect-form"):
                yield Static("", id="connect-form-note")
                yield Label("URL base", classes="connect-field-label")
                yield Input(placeholder="https://...", id="connect-input-url",
                            classes="connect-field-input")
                yield Label("Modelo", classes="connect-field-label")
                yield Input(placeholder="nome/do/modelo", id="connect-input-model",
                            classes="connect-field-input")
                yield Label("API Key", classes="connect-field-label", id="connect-key-label")
                yield Input(placeholder="sua chave...", password=True,
                            id="connect-input-key", classes="connect-field-input")

            with Horizontal(id="connect-modal-btns"):
                yield Button("Confirmar", id="connect-btn-confirm", variant="primary")
                yield Button("Voltar",    id="connect-btn-back")

            yield Label(
                "↑↓ navegar   Enter selecionar   Esc voltar/fechar",
                id="connect-modal-hint",
            )

    def _show_form(self, provider: dict) -> None:
        """Preenche e exibe o formulário para o provider selecionado."""
        self._selected = provider
        self._step = 2
        needs_key = provider.get("needs_key", True)

        # preenche campos com defaults do provider
        self.query_one("#connect-input-url",   Input).value = provider.get("base_url", "")
        self.query_one("#connect-input-model", Input).value = provider.get("model", "")
        self.query_one("#connect-input-key",   Input).value = ""

        # esconde/mostra campo de chave
        key_label = self.query_one("#connect-key-label",  Label)
        key_input = self.query_one("#connect-input-key",  Input)
        if needs_key:
            key_label.display = True
            key_input.display = True
        else:
            key_label.display = False
            key_input.display = False

        # nota informativa
        note = Text()
        note.append(f"  {provider['name']}", style=f"bold {P['cyan']}")
        if provider.get("notes"):
            note.append(f"  ·  {provider['notes']}", style=f"dim {P['muted']}")
        if not needs_key:
            note.append("\n  sem chave necessária", style=f"dim {P['green']}")
        if provider.get("key_url"):
            note.append(f"\n  chave em: {provider['key_url']}", style=f"dim {P['muted']}")
        self.query_one("#connect-form-note", Static).update(note)

        # exibe form + botões, oculta lista
        self.query_one("#connect-provider-list", OptionList).display = False
        self.query_one("#connect-form",           Vertical).add_class("visible")
        self.query_one("#connect-modal-btns",     Horizontal).add_class("visible")

        # foca primeiro campo editável
        self.query_one("#connect-input-url", Input).focus()

    def _go_back_to_list(self) -> None:
        """Volta ao passo 1 sem perder a lista."""
        self._step = 1
        self._selected = None
        self.query_one("#connect-provider-list", OptionList).display = True
        self.query_one("#connect-form",           Vertical).remove_class("visible")
        self.query_one("#connect-modal-btns",     Horizontal).remove_class("visible")

    def _confirm(self) -> None:
        """Lê os campos e chama save_provider. Nunca devolve a chave ao caller."""
        if self._selected is None:
            return
        from trust.secrets import secrets as _sm
        from llm.client import normalize_openai_base

        pid      = self._selected["id"]
        base_url = normalize_openai_base(
            self.query_one("#connect-input-url", Input).value.strip()
        )
        model    = self.query_one("#connect-input-model", Input).value.strip()
        needs_key = self._selected.get("needs_key", True)
        api_key  = (
            self.query_one("#connect-input-key", Input).value.strip()
            if needs_key else ""
        )

        if not base_url or not model:
            return   # campos obrigatórios vazios — permanece no form

        _sm.save_provider(pid, base_url=base_url, model=model, api_key=api_key)
        # retorna só pid + model para o caller exibir confirmação
        # a chave NUNCA sai deste modal
        self.dismiss((pid, model, base_url))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        pid = event.option.id
        provider = next((p for p in self._providers if p["id"] == pid), None)
        if provider:
            self._show_form(provider)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "connect-btn-confirm":
            self._confirm()
        elif event.button.id == "connect-btn-back":
            self._go_back_to_list()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Enter num campo de Input avança para o próximo ou confirma."""
        event.stop()
        inp_id = event.input.id
        if inp_id == "connect-input-url":
            self.query_one("#connect-input-model", Input).focus()
        elif inp_id == "connect-input-model":
            needs_key = self._selected and self._selected.get("needs_key", True)
            if needs_key:
                self.query_one("#connect-input-key", Input).focus()
            else:
                self._confirm()
        elif inp_id == "connect-input-key":
            self._confirm()

    def action_go_back(self) -> None:
        if self._step == 2:
            self._go_back_to_list()
        else:
            self.dismiss(None)


class ExternalTaskModal(ModalScreen):
    """
    Confirmação de execução de task externa (fora de tasks/).
    Equivalente ao Prompt.ask [s/n] da CLI para tasks não confiáveis.
    Retorna: "sim" | "nao"
    """

    BINDINGS = [
        Binding("escape", "deny",  show=False),
        Binding("s",      "allow", show=False),
        Binding("n",      "deny",  show=False),
    ]

    CSS = f"""
    ExternalTaskModal {{
        align: center middle;
    }}
    #ext-task-box {{
        width: 68;
        height: auto;
        background: {P['panel']};
        border: solid {P['orange']};
        padding: 1 2;
    }}
    #ext-task-title {{
        height: 2;
        color: {P['orange']};
        text-style: bold;
        content-align: left middle;
        border-bottom: solid {P['border']};
        margin-bottom: 1;
    }}
    #ext-task-path {{
        height: auto;
        background: {P['surface']};
        border: solid {P['border']};
        color: {P['text']};
        padding: 1 2;
        margin-bottom: 1;
    }}
    #ext-task-hint {{
        height: 1;
        color: {P['muted']};
        content-align: left middle;
        margin-top: 1;
    }}
    #ext-task-btns {{
        height: 3;
        layout: horizontal;
        align: right middle;
        margin-top: 1;
        border-top: solid {P['border']};
        padding-top: 1;
    }}
    #ext-task-btn-sim {{
        background: {P['accent']};
        color: {P['bg']};
        text-style: none;
        border: none;
        margin: 0 1;
        min-width: 26;
    }}
    #ext-task-btn-nao {{
        background: {P['surface']};
        color: {P['crimson']};
        text-style: none;
        border: none;
        margin: 0 1;
        min-width: 12;
    }}
    """

    def __init__(self, task_path: str, **kw) -> None:
        super().__init__(**kw)
        self._task_path = task_path

    def compose(self) -> ComposeResult:
        with Vertical(id="ext-task-box"):
            yield Static("  ⚠ task externa", id="ext-task-title")
            yield Static(
                f"{self._task_path}\n\n"
                "Esta task está fora da pasta tasks/ do projeto.\n"
                "Tasks externas podem conter ações não verificadas.",
                id="ext-task-path",
            )
            yield Label(
                r"\[s] executar mesmo assim   \[n] cancelar   · Esc cancela",
                id="ext-task-hint",
            )
            with Horizontal(id="ext-task-btns"):
                yield Button("Executar mesmo assim", id="ext-task-btn-sim", variant="primary")
                yield Button("Cancelar",             id="ext-task-btn-nao")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        mapping = {"ext-task-btn-sim": "sim", "ext-task-btn-nao": "nao"}
        self.dismiss(mapping.get(event.button.id, "nao"))

    def action_allow(self) -> None: self.dismiss("sim")
    def action_deny(self)  -> None: self.dismiss("nao")


class SelectionModal(ModalScreen):
    """
    Overlay de seleção com ↑↓ Enter — usa OptionList nativo do Textual.
    Usado por /agente, /task, /skill sem argumentos.
    """

    CSS = f"""
    SelectionModal {{
        align: center middle;
    }}
    #modal-box {{
        width: 62;
        height: auto;
        max-height: 26;
        background: {P['panel']};
        border: solid {P['accent']};
        padding: 1 2;
    }}
    #modal-title {{
        height: 2;
        color: {P['accent']};
        text-style: bold;
        content-align: left middle;
        border-bottom: solid {P['border']};
        margin-bottom: 1;
    }}
    #modal-list {{
        height: auto;
        max-height: 16;
        background: {P['panel']};
        border: none;
        padding: 0;
    }}
    #modal-list > .option-list--option {{
        color: {P['silver']};
        padding: 0 1;
    }}
    #modal-list > .option-list--option-highlighted {{
        background: {P['hi']};
        color: {P['accent']};
    }}
    #modal-list > .option-list--option:hover {{
        background: {P['dim']};
        color: {P['text']};
    }}
    #modal-hint {{
        height: 1;
        color: {P['muted']};
        content-align: center middle;
        margin-top: 1;
        border-top: solid {P['border']};
    }}
    """

    BINDINGS = [
        Binding("escape", "dismiss", show=False),
        Binding("q",      "dismiss", show=False),
    ]

    def __init__(self, title: str, items: list[tuple[str, str]], **kw):
        super().__init__(**kw)
        self._title = title
        self._items = items   # [(key, description), ...]

    def compose(self) -> ComposeResult:
        with Vertical(id="modal-box"):
            yield Label(self._title, id="modal-title")
            options = [
                Option(f"{key:<22} {desc}", id=key)
                for key, desc in self._items
            ]
            yield OptionList(*options, id="modal-list")
            yield Label("↑↓ navegar   Enter selecionar   Esc cancelar", id="modal-hint")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)


class SessionModal(ModalScreen):
    """Modal ao clicar numa sessão — preview + opções."""

    CSS = f"""
    SessionModal {{
        align: center middle;
    }}
    #sess-modal-box {{
        width: 68;
        height: auto;
        max-height: 36;
        background: {P['panel']};
        border: solid {P['accent']};
        padding: 1 2;
    }}
    #sess-modal-title {{
        height: 2;
        color: {P['accent']};
        text-style: bold;
        content-align: left middle;
        border-bottom: solid {P['border']};
        margin-bottom: 1;
    }}
    #sess-preview {{
        height: auto;
        max-height: 14;
        background: {P['surface']};
        border: solid {P['border']};
        padding: 1 2;
        margin-bottom: 1;
        color: {P['silver']};
    }}
    #sess-options {{
        height: auto;
        background: {P['panel']};
        border: none;
        padding: 0;
        margin-top: 1;
    }}
    #sess-options > .option-list--option {{
        color: {P['silver']};
        padding: 0 1;
    }}
    #sess-options > .option-list--option-highlighted {{
        background: {P['hi']};
        color: {P['accent']};
    }}
    #sess-options > .option-list--option:hover {{
        background: {P['dim']};
        color: {P['text']};
    }}
    #sess-modal-hint {{
        height: 1;
        color: {P['muted']};
        content-align: center middle;
        margin-top: 1;
        border-top: solid {P['border']};
    }}
    """

    BINDINGS = [
        Binding("escape", "dismiss", show=False),
        Binding("q",      "dismiss", show=False),
    ]

    # Ações disponíveis: (id, label)
    _ACTIONS = [
        ("view",       "visualizar   carregar conversa no chat"),
        ("branch",     "branch       fork a partir desta sessão"),
        ("export",     "exportar     salvar como .md"),
        ("delete",     "deletar      remover sessão"),
        ("delete_back","deletar e voltar  remove e abre sessão anterior"),
    ]

    def __init__(self, sess_id: str, title: str, agent: str, date: str, **kw):
        super().__init__(**kw)
        self._sess_id = sess_id
        self._title   = title
        self._agent   = agent
        self._date    = date

    def compose(self) -> ComposeResult:
        with Vertical(id="sess-modal-box"):
            yield Label(
                f"sessão {self._sess_id}  ·  {self._agent}  ·  {self._date}",
                id="sess-modal-title"
            )
            # preview real: primeiras linhas do summary ou dos turns
            preview = Text()
            try:
                store = self.app._store
                sess  = store.get_session(int(self._sess_id))
                if sess and sess.get("summary"):
                    for line in sess["summary"].splitlines()[:6]:
                        preview.append(f"  {line}\n", style=f"dim {P['silver']}")
                else:
                    turns = store.get_turns(int(self._sess_id))
                    shown = 0
                    for turn in turns[:8]:
                        label = "você" if turn["role"] == "user" else self._agent
                        clr   = P["gold"] if turn["role"] == "user" else P["accent"]
                        preview.append(f"  {label}  ", style=f"bold {clr}")
                        snippet = (turn["content"] or "")[:60].replace("\n", " ")
                        preview.append(f"{snippet}\n", style=f"dim {P['silver']}")
                        shown += 1
                        if shown >= 4:
                            break
            except Exception:
                preview.append("  (sem preview disponível)\n", style=f"dim {P['muted']}")
            yield Static(preview, id="sess-preview")
            options = [
                Option(f"{label}", id=oid)
                for oid, label in self._ACTIONS
            ]
            yield OptionList(*options, id="sess-options")
            yield Label("↑↓ navegar   Enter executar   Esc cancelar", id="sess-modal-hint")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss((self._sess_id, event.option.id))


# ─── Widgets da sidebar ───────────────────────────────────────────────────────

# Ícones por tipo de agente — fallback para ◈
_AGENT_ICON: dict[str, str] = {
    "general":    "◈",
    "dev_helper": "⟨/⟩",
    "researcher": "⊕",
    "enem_tutor": "✦",
    "rpg_master": "⚔",
}

class AgentCard(Static):
    """Card do agente ativo: ícone, nome em destaque e descrição curta."""

    def __init__(self, agent: str, desc: str, **kw):
        super().__init__(**kw)
        self._agent = agent
        self._desc  = desc

    def render(self) -> Text:
        #icon  = _AGENT_ICON.get(self._agent, "◈")
        icon = ""
        t = Text(overflow="ellipsis", no_wrap=False)
        # linha de rótulo da seção
        t.append("  AGENTE\n", style=f"bold {P['muted']}")
        # ícone + nome
        t.append(f" {icon} ", style=f"bold {P['accent']}")
        t.append(f"{self._agent}\n", style=f"bold {P['text']}")
        # descrição quebrada em até 2 linhas de ~20 chars
        words = self._desc.split()
        lines, cur = [], ""
        for w in words:
            if len(cur) + len(w) + 1 > 18:
                lines.append(cur.strip())
                cur = w
            else:
                cur += (" " if cur else "") + w
        if cur:
            lines.append(cur.strip())
        for ln in lines[:2]:
            t.append(f"  {ln}\n", style=f"dim {P['muted']}")
        return t

    def update(self, agent: str, desc: str = "") -> None:
        self._agent = agent
        self._desc  = desc
        self.refresh()


class CmdButton(Static):
    """Botão de comando na sidebar — exibe /cmd e descrição."""

    DEFAULT_CSS = f"""
    CmdButton {{
        height: 1;
        padding: 0 2;
        color: {P['silver']};
    }}
    CmdButton:hover {{
        background: {P['dim']};
        color: {P['text']};
    }}
    CmdButton.active {{
        color: {P['accent']};
        text-style: bold;
    }}
    """

    def __init__(self, cmd: str, hint: str, shortcut: str = "", **kw):
        super().__init__(**kw)
        self._cmd  = cmd
        self._hint = hint

    def on_click(self) -> None:
        getattr(self.app, f"action_cmd_{self._cmd}")()

    def render(self) -> Text:
        t = Text(no_wrap=True, overflow="ellipsis")
        t.append(f"/{self._cmd:<8}", style=f"bold {P['accent']}")
        t.append(self._hint, style=f"dim {P['muted']}")
        return t


class SessionList(Widget):
    """Lista de sessões recentes com DataTable — dados reais do HistoryStore."""

    def compose(self) -> ComposeResult:
        yield Static("SESSÕES", id="sessions-hdr")
        yield DataTable(id="sessions-table", cursor_type="row", show_header=False)

    def on_mount(self) -> None:
        self._refresh_table()

    def _refresh_table(self) -> None:
        tbl = self.query_one("#sessions-table", DataTable)
        tbl.clear()
        if not tbl.columns:
            tbl.add_columns("entry")
        try:
            store = self.app._store
            if store is None:
                return
            sessions = store.list_sessions()
            current  = str(self.app._session_id) if self.app._session_id else None
            _DAYS_PT = ["Seg", "Ter", "Qua", "Qui", "Sex", "Sáb", "Dom"]
            for row in sessions[:20]:
                sid   = str(row["id"])
                title = (row["title"] or "(sem título)")
                icon  = "◉" if sid == current else "○"
                branch = "↪ " if row["parent_session_id"] else ""
                # remove prefixo "[branch] " que o history_store adiciona
                clean_title = title.removeprefix("[branch] ") if branch else title
                raw_date = (row["updated_at"] or "")
                try:
                    from datetime import datetime as _dt
                    d = _dt.fromisoformat(raw_date[:19])
                    date_str = f"{_DAYS_PT[d.weekday()]} {d.day:02d}/{d.month:02d}"
                except Exception:
                    date_str = raw_date[:10]
                TITLE_W = 20
                avail   = TITLE_W - len(branch)
                short   = clean_title[:avail] + "…" if len(clean_title) > avail else clean_title
                entry   = f"{icon} {branch}{short}"
                tbl.add_row(entry, key=sid)
        except Exception:
            pass

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        sid_str = str(event.row_key.value)
        try:
            store = self.app._store
            sess  = store.get_session(int(sid_str))
            if not sess:
                return
            title  = sess["title"] or f"sessão #{sid_str}"
            agent  = sess["agent_id"] or ""
            date   = (sess["updated_at"] or "")[:16]
            self.app.push_screen(
                SessionModal(sid_str, title, agent, date),
                callback=self._on_session_action,
            )
        except Exception:
            pass

    def _on_session_action(self, result) -> None:
        if result is None:
            return
        sess_id_str, action = result
        self.app._handle_session_action(int(sess_id_str), action, self)


class Sidebar(Widget):
    """Sidebar esquerda completa."""

    def compose(self) -> ComposeResult:
        yield AgentCard("general", "Agente de propósito geral", id="logo-card")
        yield Static("RECURSOS", id="sidebar-cmds-hdr")
        yield CmdButton("tool",   "", id="btn-tool")
        yield CmdButton("task",   "", id="btn-task")
        yield CmdButton("skill",  "", id="btn-skill")
        yield CmdButton("agente", "", id="btn-agente")
        yield SessionList(id="session-list")


# ─── Monitor de sistema ──────────────────────────────────────────────────────

class SysMonitor(Widget):
    """Monitora CPU (Sparkline) e RAM (barra de progresso). Atualiza a cada 2s."""

    _HIST  = 20   # pontos no sparkline
    _WIDTH = 16   # largura da barra de RAM em chars

    def __init__(self, **kw):
        super().__init__(**kw)
        self._cpu_hist:  list[float] = [0.0] * self._HIST

    def compose(self) -> ComposeResult:
        yield Static("", id="sys-cpu-label")
        yield Sparkline(self._cpu_hist, id="sys-cpu-spark")
        yield Static("", id="sys-ram-label")
        yield Static("", id="sys-ram-bar")
        if _HAS_NVML:
            yield Static("", id="sys-vram-label")
            yield Static("", id="sys-vram-bar")

    def on_mount(self) -> None:
        self._poll()
        self.set_interval(2.0, self._poll)

    def _make_bar(self, pct: float, clr: str) -> Text:
        fill  = round(pct / 100 * self._WIDTH)
        empty = self._WIDTH - fill
        t = Text()
        t.append("  ", style="")
        t.append("█" * fill,  style=f"bold {clr}")
        t.append("░" * empty, style=f"dim {clr}")
        return t

    def _poll(self) -> None:
        if not _HAS_PSUTIL:
            return
        # CPU — sparkline
        cpu = _psutil.cpu_percent(interval=None)
        self._cpu_hist = self._cpu_hist[1:] + [cpu]
        self.query_one("#sys-cpu-spark", Sparkline).data = self._cpu_hist
        cpu_clr = P["crimson"] if cpu >= 90 else P["orange"] if cpu >= 70 else P["green"]
        t = Text()
        t.append("  CPU  ", style=f"dim {P['silver']}")
        t.append(f"{cpu:5.1f}%", style=f"bold {cpu_clr}")
        self.query_one("#sys-cpu-label", Static).update(t)
        # RAM — label + barra
        mem     = _psutil.virtual_memory()
        used_gb = mem.used  / 1024**3
        tot_gb  = mem.total / 1024**3
        ram_clr = P["crimson"] if mem.percent >= 90 else P["orange"] if mem.percent >= 70 else P["cyan"]
        t = Text()
        t.append("  RAM  ", style=f"dim {P['silver']}")
        t.append(f"{mem.percent:5.1f}%  ", style=f"bold {ram_clr}")
        t.append(f"{used_gb:.1f}/{tot_gb:.0f}GB", style=f"dim {P['silver']}")
        self.query_one("#sys-ram-label", Static).update(t)
        self.query_one("#sys-ram-bar",   Static).update(self._make_bar(mem.percent, ram_clr))
        # VRAM (NVIDIA) — label + barra
        if _HAS_NVML:
            try:
                h    = _pynvml.nvmlDeviceGetHandleByIndex(0)
                info = _pynvml.nvmlDeviceGetMemoryInfo(h)
                used  = info.used  / 1024**3
                total = info.total / 1024**3
                pct   = used / total * 100
                vram_clr = P["crimson"] if pct >= 90 else P["orange"] if pct >= 70 else P["gold"]
                t = Text()
                t.append("  VRAM ", style=f"dim {P['silver']}")
                t.append(f"{pct:5.1f}%  ", style=f"bold {vram_clr}")
                t.append(f"{used:.1f}/{total:.0f}GB", style=f"dim {P['silver']}")
                self.query_one("#sys-vram-label", Static).update(t)
                self.query_one("#sys-vram-bar",   Static).update(self._make_bar(pct, vram_clr))
            except Exception:
                pass


# ─── Painel direito — informações de sessão e atalhos ────────────────────────

class InfoPanel(Widget):
    """Painel direito: sessão, orquestrador e modelo secundário."""

    _QUOTA_LIMIT = 100_000  # tokens — virá do config
    _QUOTA_SESS  = 4_820    # fictício por enquanto
    _QUOTA_TOTAL = 38_450   # fictício por enquanto

    def __init__(self, agent: str, model: str, **kw):
        super().__init__(**kw)
        self._agent      = agent
        self._model      = model          # orquestrador
        self._model2     = "gpt-4o-mini"  # secundário — virá do config
        self._sess_no    = "nova"
        self._safe       = False
        # orquestrador
        self._tok_in     = 0
        self._tok_out    = 0
        self._last_steps = 0
        self._max_steps  = 6
        self._cost_usd: float | None = None
        # secundário
        self._tok2_in    = 0
        self._tok2_out   = 0
        self._cost2_usd: float | None = None

    def compose(self) -> ComposeResult:
        yield Label("  SESSÃO",        id="info-sess-title")
        yield Static("",               id="info-sess-body")
        yield Static("",               id="info-orch-title")
        yield Static("",               id="info-orch-body")
        yield Static("",               id="info-mod2-title")
        yield Static("",               id="info-mod2-body")
        if _HAS_PSUTIL:
            yield Static("  SISTEMA", id="info-sys-title")
            yield SysMonitor(id="sys-monitor")

    def on_mount(self) -> None:
        self._refresh()

    def update_state(self, agent: str = "", model: str = "", model2: str = "",
                     sess_no: str = "", tok_in: int = 0, tok_out: int = 0,
                     steps: int = 0, max_steps: int = 0,
                     cost_usd: float | None = None,
                     tok2_in: int = 0, tok2_out: int = 0,
                     cost2_usd: float | None = None,
                     safe: bool | None = None) -> None:
        if agent:            self._agent   = agent
        if model:            self._model   = model
        if model2:           self._model2  = model2
        if sess_no:          self._sess_no = sess_no
        if safe is not None: self._safe    = safe
        if tok_in or tok_out:
            self._tok_in  += tok_in
            self._tok_out += tok_out
        if tok2_in or tok2_out:
            self._tok2_in  += tok2_in
            self._tok2_out += tok2_out
        if steps:     self._last_steps = steps
        if max_steps: self._max_steps  = max_steps
        if cost_usd is not None:
            self._cost_usd = (self._cost_usd or 0) + cost_usd
        if cost2_usd is not None:
            self._cost2_usd = (self._cost2_usd or 0) + cost2_usd
        self._refresh()

    def _progress_bar(self, used: int, limit: int, width: int = 14) -> tuple[str, str]:
        pct  = min(used / max(limit, 1), 1.0)
        fill = round(pct * width)
        bar  = "█" * fill + "░" * (width - fill)
        if pct >= 0.90:   clr = P["crimson"]
        elif pct >= 0.70: clr = P["orange"]
        elif pct >= 0.40: clr = P["gold"]
        else:             clr = P["green"]
        return bar, clr

    def _cost_str(self, cost: float | None) -> tuple[str, str]:
        if cost is None:
            return "— em breve", f"dim {P['muted']}"
        clr = P["green"] if cost < 0.01 else P["orange"]
        return f"~${cost:.4f}", clr

    def _refresh(self) -> None:
        # ── SESSÃO ────────────────────────────────────────────────────────
        safe_str = "ativo" if self._safe else "off"
        safe_clr = P["orange"] if self._safe else f"dim {P['muted']}"
        w = self.query_one("#info-sess-body", Static)
        t = Text()
        t.append(f"  {'id':<8}", style=f"dim {P['silver']}")
        t.append(f" #{self._sess_no}\n", style=P["text"])
        t.append(f"  {'safe':<8}", style=f"dim {P['silver']}")
        t.append(f" {safe_str}\n", style=safe_clr)
        w.update(t)

        # ── ORQUESTRADOR ──────────────────────────────────────────────────
        orch_title = self.query_one("#info-orch-title", Static)
        orch_title.update(f"  {self._model}")

        total1 = self._tok_in + self._tok_out
        steps_str = f"{self._last_steps}/{self._max_steps}" if self._last_steps else "—"
        steps_clr = P["orange"] if self._last_steps >= self._max_steps else f"dim {P['muted']}"
        cost_s, cost_c = self._cost_str(self._cost_usd)

        w = self.query_one("#info-orch-body", Static)
        t = Text()
        t.append(f"  {'tok ↑':<8}", style=f"dim {P['silver']}")
        t.append(f" {self._tok_in:,}\n", style=P["text"])
        t.append(f"  {'tok ↓':<8}", style=f"dim {P['silver']}")
        t.append(f" {self._tok_out:,}\n", style=P["text"])
        t.append(f"  {'total':<8}", style=f"dim {P['silver']}")
        t.append(f" {total1:,}\n", style=f"bold {P['accent']}")
        t.append(f"  {'steps':<8}", style=f"dim {P['silver']}")
        t.append(f" {steps_str}\n", style=steps_clr)
        t.append(f"  {'custo':<8}", style=f"dim {P['silver']}")
        t.append(f" {cost_s}\n", style=cost_c)
        w.update(t)

        # ── MOD SECUNDÁRIO ────────────────────────────────────────────────
        mod2_title = self.query_one("#info-mod2-title", Static)
        mod2_title.update(f"  {self._model2}")

        total2 = self._tok2_in + self._tok2_out
        cost2_s, cost2_c = self._cost_str(self._cost2_usd)
        bar, bar_clr = self._progress_bar(self._QUOTA_TOTAL, self._QUOTA_LIMIT)
        pct_str = f"{self._QUOTA_TOTAL / max(self._QUOTA_LIMIT, 1) * 100:.1f}%"

        w = self.query_one("#info-mod2-body", Static)
        t = Text()
        t.append(f"  {'tok ↑':<8}", style=f"dim {P['silver']}")
        t.append(f" {self._tok2_in:,}\n", style=P["text"])
        t.append(f"  {'tok ↓':<8}", style=f"dim {P['silver']}")
        t.append(f" {self._tok2_out:,}\n", style=P["text"])
        t.append(f"  {'total':<8}", style=f"dim {P['silver']}")
        t.append(f" {total2:,}\n", style=f"bold {P['accent']}")
        t.append(f"  {'custo':<8}", style=f"dim {P['silver']}")
        t.append(f" {cost2_s}\n", style=cost2_c)
        t.append(f"  ── cota\n", style=f"dim {P['muted']}")
        t.append(f"  {'sessão':<8}", style=f"dim {P['silver']}")
        t.append(f" {self._QUOTA_SESS:,}\n", style=P["text"])
        t.append(f"  {'geral':<8}", style=f"dim {P['silver']}")
        t.append(f" {self._QUOTA_TOTAL:,}\n", style=P["text"])
        t.append(f"  {'limite':<8}", style=f"dim {P['silver']}")
        t.append(f" {self._QUOTA_LIMIT:,}\n", style=f"dim {P['muted']}")
        t.append(f"  {'uso':<8}", style=f"dim {P['silver']}")
        t.append(f" {pct_str}\n", style=f"bold {bar_clr}")

        t.append(f"  ")
        t.append(bar, style=bar_clr)
        t.append(f"\n", style="")
        w.update(t)


# ─── Top bar ─────────────────────────────────────────────────────────────────

class TopBar(Static):
    def __init__(self, agent: str, model: str, **kw):
        super().__init__(**kw)
        self._agent  = agent
        self._model  = model
        self._tok_in = 0
        self._tok_out= 0

    def update_state(self, agent: str = "", model: str = "",
                     tok_in: int = 0, tok_out: int = 0) -> None:
        if agent: self._agent = agent
        if model: self._model = model
        self._tok_in  += tok_in
        self._tok_out += tok_out
        self.refresh()

    def render(self) -> Text:
        t = Text(overflow="ellipsis", no_wrap=True)
        t.append("  ◈ ciel", style=f"bold {P['accent']}")
        t.append("  │  ", style=f"dim {P['border']}")
        t.append("● ", style=P["green"])
        t.append(self._agent, style=f"bold {P['text']}")
        t.append(f"   {self._model}", style=f"dim {P['silver']}")
        t.append(f"   ↑{self._tok_in:,} ↓{self._tok_out:,}",
                 style=f"dim {P['muted']}")
        return t



# ─── App ──────────────────────────────────────────────────────────────────────

class CielTUI(App):
    TITLE = "ciel v2"

    CSS = f"""
    Screen {{
        background: {P['bg']};
        layout: vertical;
    }}

    /* ── top bar ── */
    #top-bar {{
        height: 2;
        background: {P['surface']};
        border-bottom: solid {P['border']};
        content-align: left middle;
    }}

    /* ── body ── */
    #body {{
        height: 1fr;
        layout: horizontal;
        overflow: hidden;
    }}

    /* ── sidebar ── */
    Sidebar {{
        width: 24;
        min-width: 24;
        background: {P['panel']};
        border-right: solid {P['border']};
        layout: vertical;
        overflow: hidden;
    }}

    /* agent card */
    #logo-card {{
        height: 7;
        background: {P['surface']};
        border-bottom: solid {P['border']};
        padding: 1 0 0 0;
    }}

    /* label de seção: comandos */
    #sidebar-cmds-hdr {{
        height: 2;
        background: {P['surface']};
        color: {P['muted']};
        text-style: bold;
        padding: 0 2;
        content-align: left middle;
        border-bottom: solid {P['border']};
    }}

    /* sessions */
    SessionList {{
        height: 1fr;
        layout: vertical;
        overflow-y: auto;
    }}
    #sessions-hdr {{
        height: 3;
        background: {P['surface']};
        color: {P['muted']};
        text-style: bold;
        padding: 0 2;
        content-align: left middle;
        border-top: solid {P['border']};
        border-bottom: solid {P['border']};
    }}
    #sessions-table {{
        height: 1fr;
        background: {P['panel']};
        border: none;
        color: {P['muted']};
    }}
    DataTable > .datatable--cursor {{
        background: {P['hi']};
        color: {P['accent']};
    }}

    /* ── chat ── */
    #chat-col {{
        width: 1fr;
        layout: vertical;
        background: {P['surface']};
        overflow: hidden;
    }}

    #view-banner {{
        height: 2;
        background: {P['dim']};
        color: {P['orange']};
        padding: 0 2;
        content-align: left middle;
        display: none;
    }}
    #view-banner.active {{ display: block; }}

    #chat-log {{
        height: 1fr;
        background: {P['surface']};
        padding: 1 3;
        border: none;
    }}

    #thinking {{
        height: 1;
        background: {P['surface']};
        color: {P['accent']};
        padding: 0 3;
        display: none;
    }}
    #thinking.active {{ display: block; }}

    /* ── input area ── */
    #input-wrap {{
        height: auto;
        background: {P['surface']};
        padding: 1 2 0 2;
    }}
    #chips-row {{
        height: auto;
        min-height: 0;
        layout: horizontal;
        background: {P['surface']};
        padding: 0 0 0 1;
        display: none;
    }}
    #chips-row.has-chips {{
        display: block;
        height: 1;
        margin-bottom: 1;
    }}
    CmdSuggest {{
        display: none;
        height: auto;
        background: {P['surface']};
        border: solid {P['border']};
        border-bottom: solid {P['accent']};
        margin: 0 0 1 0;
        max-height: 12;
        overflow-y: auto;
    }}

    #input-row {{
        height: 3;
        background: {P['bg']};
        border: solid {P['accent']};
        layout: horizontal;
        padding: 0 1;
        align: left middle;
    }}
    #input-row:focus-within {{
        border: solid {P['cyan']};
    }}
    #input-prefix {{
        width: auto;
        height: 1;
        background: {P['bg']};
        color: {P['accent']};
        text-style: bold;
        padding: 0 1 0 0;
    }}
    #input-row:focus-within #input-prefix {{
        color: {P['cyan']};
    }}

    Input {{
        width: 1fr;
        height: 3;
        background: {P['bg']};
        color: {P['text']};
        border: none;
        padding: 0;
    }}
    Input:focus {{ border: none; background: {P['bg']}; }}


    /* ── info panel ── */
    InfoPanel {{
        width: 22;
        min-width: 22;
        background: {P['panel']};
        border-left: solid {P['border']};
        layout: vertical;
        overflow-y: auto;
    }}
    #info-sess-title {{
        height: 2;
        width: 1fr;
        background: {P['surface']};
        color: {P['accent']};
        text-style: bold;
        content-align: left middle;
        border-bottom: solid {P['border']};
        padding: 0 2;
    }}
    #info-orch-title,
    #info-mod2-title {{
        height: 1;
        background: {P['dim']};
        color: {P['cyan']};
        text-style: bold;
        content-align: left middle;
        padding: 0 1;
    }}
    #info-sess-body,
    #info-orch-body,
    #info-mod2-body {{
        height: auto;
        padding: 1 0 0 0;
        border-bottom: solid {P['border']};
    }}

    /* ── sys monitor ── */
    #info-sys-title {{
        height: 1;
        background: {P['dim']};
        color: {P['gold']};
        text-style: bold;
        content-align: left middle;
        padding: 0 1;
        margin-top: 1;
    }}
    SysMonitor {{
        height: auto;
        padding: 1 0 1 0;
        border-bottom: solid {P['border']};
    }}
    #sys-cpu-label,
    #sys-ram-label,
    #sys-vram-label {{
        height: 1;
    }}
    #sys-cpu-spark {{
        height: 3;
        margin: 0 2;
        color: {P['green']};
    }}

    /* ── footer ── */
    Footer {{
        background: {P['panel']};
        color: {P['silver']};
    }}
    Footer > .footer--key {{
        background: {P['dim']};
        color: {P['accent']};
        text-style: bold;
    }}

    """

    BINDINGS = [
        Binding("ctrl+q", "quit",           description="sair",        show=True),
        Binding("ctrl+n", "new_session",    description="nova sessão", show=True),
        Binding("ctrl+s", "save_session",   description="salvar",      show=True),
        Binding("ctrl+l", "clear_chat",     description="limpar",      show=True),
        Binding("ctrl+b", "toggle_sidebar", description="sidebar",     show=True),
        Binding("escape", "focus_input",    show=False),
        Binding("f1",     "cmd_tool",       description="tool",        show=True),
        Binding("f2",     "cmd_task",       description="task",        show=True),
        Binding("f3",     "cmd_skill",      description="skill",       show=True),
        Binding("f4",     "cmd_agente",     description="agente",      show=True),
        Binding("/",      "focus_slash",    show=False),
        Binding("tab",    "cycle_focus",    show=False),
        Binding("ctrl+y", "toggle_select",  description="selecionar", show=False),
        Binding("ctrl+k", "edit_pill",       description="editar colado", show=False),
    ]

    # ── estado ────────────────────────────────────────────────────────────────
    current_agent: reactive[str]  = reactive("general")
    current_model: reactive[str]  = reactive("")
    safe_mode:     reactive[bool] = reactive(False)
    input_hist:    list[str]      = []
    hist_cursor:   int            = -1
    session_no:    reactive[str]  = reactive("nova")
    tok_in:        int            = 0
    tok_out:       int            = 0
    # ── estado do agente real ─────────────────────────────────────────────────
    _tools:        dict           = {}
    _schema:       list           = []
    _agent_info:   dict           = {}
    _history:      list           = []
    _store:        object         = None
    _session_id:   object         = None
    _focus_cycle:  int            = 0   # 0=chat 1=sidebar 2=info
    _sidebar_pinned: bool | None  = None  # None = auto; True/False = manual override
    _select_mode:   bool            = False  # modo seleção — desativa mouse
    _log_lines:     list            = []       # buffer para o modal de cópia
    _link_chips:    list            = []       # URLs capturadas como chips
    _paste_pill:    "PastePill | None" = None  # pill de texto colado longo
    _mcp_manager:   object          = None     # MCPManager — conecta servidores MCP

    # ── init ──────────────────────────────────────────────────────────────────

    def __init__(
        self,
        initial_agent: str = "general",
        initial_model: str = "",
        initial_perfil: str = "nuvem",
        initial_modo: str = "chat",
        safe_mode: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.current_agent        = initial_agent
        self.current_model        = initial_model
        self._local_model         = initial_model
        self.perfil               = "local"
        self.modo                 = initial_modo if initial_modo in ("chat", "build") else "chat"
        self._model_client        = None
        self._model_label         = initial_model
        self._subagent_cancel     = None
        self.safe_mode            = safe_mode
        self._trust_tool_creation = False  # True após o usuário escolher "auto"
        self._startup_notice      = ""
        self._configure_perfil(initial_perfil, initial_model)
        if self.modo == "build" and self.perfil != PERFIL_NUVEM:
            self.modo = "chat"

    def _configure_perfil(self, perfil: str, local_model: str | None = None) -> str:
        """
        Resolve o perfil da sessão e ajusta o cliente do orquestrador.
        Retorna "" em sucesso ou uma mensagem de aviso.

        Usa o mesmo runtime da CLI: se o Ollama não responder, cai para o
        provider de nuvem configurado; sem nenhum dos dois, avisa com as
        instruções de `/connect`.
        """
        from llm import runtime as llm_runtime

        perfil = normalize_perfil(perfil)
        local_model = local_model or self._local_model or ""

        res = llm_runtime.resolve_profile(
            local_model, perfil, allow_autostart=True,
        )
        self._startup_notice = "\n".join(res.notices)

        if res.needs_setup:
            self.perfil = "local"
            self._model_client = None
            self.current_model = local_model
            self._model_label = local_model
            hint = "" if res.reason == "cloud_not_configured" else " | use /connect para a nuvem"
            return " | ".join(res.notices[:2]) + hint

        self.perfil = res.perfil
        self._model_client = res.client
        if res.perfil == PERFIL_NUVEM and res.spec is not None:
            self.current_model = res.spec.model
        else:
            self.current_model = res.local_model or local_model
        self._model_label = res.label
        if res.mode == "fallback":
            if res.health is not None and not res.health.ok:
                return (
                    f"modelo local recusou a chamada ({res.health.label}) — "
                    f"usando a nuvem."
                )
            return "Ollama indisponível — usando a nuvem até ele voltar."
        return ""

    # ── compose ───────────────────────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        yield TopBar("general", self.current_model, id="top-bar")
        with Horizontal(id="body"):
            yield Sidebar(id="sidebar")
            with Vertical(id="chat-col"):
                yield Static("", id="view-banner")
                yield RichLog(id="chat-log", highlight=False,
                              markup=False, auto_scroll=True, wrap=True)
                yield Static("  ● pensando…", id="thinking")
                with Vertical(id="input-wrap"):
                    yield CmdSuggest(id="cmd-suggest")
                    yield Horizontal(id="chips-row")
                    with Horizontal(id="input-row"):
                        yield Static(">", id="input-prefix")
                        yield CielInput(placeholder="mensagem ou /comando…", id="input-box")
            yield InfoPanel("general", self.current_model, id="info-panel")
        yield Footer()

    # ── resize responsivo ─────────────────────────────────────────────────────

    def on_resize(self, event: events.Resize) -> None:
        w = event.size.width
        sb = self.query_one("#sidebar",    Sidebar)
        ip = self.query_one("#info-panel", InfoPanel)

        if self._sidebar_pinned is not None:
            # usuário forçou manualmente — respeita, só ajusta info panel
            if w < 60:
                ip.display = False
            else:
                ip.display = True
            return

        # modo automático
        if w >= 100:          # tudo visível
            sb.display = True
            ip.display = True
        elif w >= 70:         # esconde sidebar, mantém info
            sb.display = False
            ip.display = True
        else:                 # só chat
            sb.display = False
            ip.display = False

    # ── mount ─────────────────────────────────────────────────────────────────

    def _log_write(self, item) -> None:
        """Escreve no chat-log e acumula no buffer para o CopyModal."""
        log = self.query_one("#chat-log", RichLog)
        log.write(item)
        self._log_lines.append(item)

    # ── carregamento de agente e tools ───────────────────────────────────────

    def _load_agent(self, agent_name: str) -> None:
        """Carrega agent_info, tools e schema. Atualiza estado e widgets."""
        try:
            self._agent_info = load_agent(agent_name, profile=self.perfil)
        except Exception as e:
            self._log_write(msg_system(f"agente '{agent_name}' não encontrado: {e}", "err"))
            return

        all_tools = load_tools()
        tools = filter_tools(all_tools, self._agent_info.get("allowed_tools"))
        tools = filter_unsafe(tools, self.safe_mode)
        if self.perfil == PERFIL_LOCAL:
            tools = filter_local_tools(tools, self._agent_info)
        if self.perfil == PERFIL_NUVEM:
            tools.pop("secondary_model", None)

        self._tools  = tools
        self._schema = tools_schema(tools)

        # reinjeta tools MCP com o que já estiver conectado (mostra algo de
        # imediato) e, se o manager já existir, dispara em background a
        # reconexão para o escopo do agente que acabou de ser carregado —
        # desconecta servidores que não pertencem a ele e conecta só os que
        # faltam. Se o agente não usa nenhum MCP, nada é conectado e nenhuma
        # tool MCP entra no schema do orquestrador.
        if self._mcp_manager is not None:
            self._refresh_mcp_tools()
            self._mcp_connect_for_agent(self._agent_info)

        # atualiza widgets se já montados
        try:
            desc = self._agent_info.get("description", "")
            self.query_one("#logo-card",  AgentCard).update(agent_name, desc)
            self.query_one("#top-bar",    TopBar).update_state(agent=agent_name)
            self.query_one("#info-panel", InfoPanel).update_state(agent=agent_name)
        except Exception:
            pass  # widgets ainda não montados no primeiro on_mount

    def _handle_session_action(self, sess_id: int, action: str, sess_list: "SessionList") -> None:
        """Executa a ação escolhida no SessionModal com dados reais."""
        store = self._store
        if store is None:
            return
        try:
            sess = store.get_session(sess_id)
        except Exception:
            sess = None

        if action == "view":
            # carrega o histórico da sessão no chat
            try:
                turns = store.get_turns(sess_id)
                log   = self.query_one("#chat-log", RichLog)
                log.clear()
                self._log_write(msg_system(
                    f"sessão #{sess_id} — {sess['title'] or 'sem título'}", "info"))
                self._log_write(msg_sep())
                for turn in turns:
                    if turn["role"] == "user":
                        self._log_write(msg_user(turn["content"] or ""))
                    else:
                        self._log_write(msg_agent(
                            sess["agent_id"] or self.current_agent,
                            turn["content"] or "",
                        ))
                self._log_write(msg_sep())
                self._log_write(msg_system("visualização somente leitura — /novo para nova sessão", "info"))
            except Exception as e:
                self._log_write(msg_system(f"erro ao carregar sessão: {e}", "err"))

        elif action == "branch":
            # fork: nova sessão filha com resumo injetado
            try:
                from history_ui import build_context_injection
                summary = sess["summary"] if sess else ""
                title   = sess["title"]   if sess else ""
                agent_id = sess["agent_id"] if sess else self.current_agent

                new_sid = store.branch_session(
                    sess_id, agent_id,
                    title=f"[branch] {title or ''}",
                )
                self._session_id = new_sid
                self._history.clear()
                self.session_no = str(new_sid)
                self.query_one("#info-panel", InfoPanel).update_state(sess_no=str(new_sid))

                # troca agente se necessário
                if agent_id != self.current_agent:
                    try:
                        self._load_agent(agent_id)
                        self.current_agent = agent_id
                    except Exception:
                        pass

                # injeta resumo no próximo turno
                if summary:
                    from history_ui import build_context_injection
                    self._context_injection = build_context_injection(
                        summary, title or "", agent_id)
                    self._log_write(msg_system(
                        f"branch #{new_sid} criado  ·  resumo injetado no contexto", "ok"))
                else:
                    self._context_injection = None
                    self._log_write(msg_system(
                        f"branch #{new_sid} criado  ·  sem resumo disponível", "ok"))

                sess_list._refresh_table()
            except Exception as e:
                self._log_write(msg_system(f"erro ao criar branch: {e}", "err"))

        elif action == "export":
            try:
                out = store.export_markdown(sess_id)
                self._log_write(msg_system(f"exportado: {out}", "ok"))
            except Exception as e:
                self._log_write(msg_system(f"erro ao exportar: {e}", "err"))

        elif action in ("delete", "delete_back"):
            try:
                store.delete_session(sess_id)
                self._log_write(msg_system(f"sessão #{sess_id} deletada", "warn"))
                if action == "delete_back":
                    # volta para a sessão mais recente restante
                    remaining = store.list_sessions()
                    if remaining:
                        self._log_write(msg_system(
                            f"sessão #{remaining[0]['id']} disponível — use /history para retomar", "info"))
                sess_list._refresh_table()
            except Exception as e:
                self._log_write(msg_system(f"erro ao deletar: {e}", "err"))

    @work(thread=True)
    def _save_session_bg(self) -> None:
        """Gera resumo via modelo e salva sessão em background."""
        if not self._history or self._store is None:
            self.call_from_thread(
                self._log_write,
                msg_system("nenhuma conversa para salvar.", "warn"),
            )
            return

        store = self._store
        sid   = self._session_id

        # cria sessão se ainda não existir
        if sid is None:
            first_user = next(
                (e["content"] for e in self._history if e["role"] == "user"), "")
            fallback = " ".join(first_user.split()[:8]) or "sem título"
            try:
                sid = store.new_session(
                    agent_id=self._agent_info.get("id", self.current_agent),
                    title=fallback,
                )
                for entry in self._history:
                    store.append_turn(sid, entry["role"], entry["content"], entry.get("ts", ""))
                self._session_id = sid
                self.call_from_thread(
                    lambda: setattr(self, "session_no", str(sid)))
            except Exception as e:
                self.call_from_thread(
                    self._log_write,
                    msg_system(f"erro ao criar sessão: {e}", "err"),
                )
                return

        self.call_from_thread(self._log_write, msg_system("gerando resumo…", "info"))

        # gera resumo via Ollama
        try:
            import requests as _req
            conv_text = "\n".join(
                f"[{'user' if e['role'] == 'user' else 'agente'}] {e['content']}"
                for e in self._history
            )
            prompt_resumo = (
                "Você é um assistente técnico. Leia a conversa e produza um resumo "
                "estruturado em português com EXATAMENTE estas três seções:\n\n"
                "TÍTULO: (1 linha curta, máx. 60 chars)\n"
                "CONTEXTO: (1-3 frases) — o que estava sendo feito e por quê\n"
                "ESTADO: (bullets) — decisões, tools criadas, arquivos, pendências\n\n"
                f"CONVERSA:\n{conv_text[:6000]}"
            )
            from agent_loop import OLLAMA_URL
            resp = _req.post(OLLAMA_URL, json={
                "model": self.current_model,
                "messages": [
                    {"role": "system",  "content": "Responda apenas com o resumo."},
                    {"role": "user",    "content": prompt_resumo},
                ],
                "stream": False,
            }, timeout=120)
            resp.raise_for_status()
            summary_raw = resp.json()["message"]["content"].strip()

            # extrai TÍTULO
            fallback_title = " ".join(
                next((e["content"] for e in self._history if e["role"] == "user"), "").split()[:8]
            ) or "sem título"
            title_final = fallback_title
            clean_lines = []
            for line in summary_raw.splitlines():
                if line.upper().startswith(("TÍTULO:", "TITULO:")):
                    extracted = line.split(":", 1)[1].strip()
                    if extracted:
                        title_final = extracted[:60]
                else:
                    clean_lines.append(line)
            summary = "\n".join(clean_lines).strip()

            store.update_title(sid, title_final)
            store.save_summary(sid, summary)

            self.call_from_thread(
                self._log_write,
                msg_system(f"sessão #{sid} salva  ·  {title_final}", "ok"),
            )
            # atualiza sidebar
            try:
                self.call_from_thread(
                    self.query_one("#session-list", SessionList)._refresh_table)
            except Exception:
                pass

        except Exception as e:
            self.call_from_thread(
                self._log_write,
                msg_system(f"resumo falhou ({e}), sessão salva sem resumo.", "warn"),
            )

    def on_mount(self) -> None:
        # workspace padrão = cwd de onde o ciel foi chamado; recarrega grants
        # salvos em sessões anteriores (.ciel_workspace.json)
        init_workspace()

        self.query_one("#input-box", CielInput).focus()
        self._store = HistoryStore(DB_PATH)

        # store agora esta pronto - forca o refresh da sidebar
        # (SessionList.on_mount rodou antes do store ser criado)
        try:
            self.query_one("#session-list", SessionList)._refresh_table()
        except Exception:
            pass

        # lê modelo secundário do ciel_config.json (suporta formato novo com
        # provider_id e formato legado com model inline)
        try:
            from pathlib import Path
            cfg = json.loads(Path("ciel_config.json").read_text(encoding="utf-8"))
            model2_name = cfg.get("model", "")
            if model2_name:
                # exibe só a parte final do nome (ex: "deepseek-v4-flash-0731")
                short2 = model2_name.split("/")[-1]
                self.query_one("#info-panel", InfoPanel).update_state(model2=short2)
        except Exception:
            pass

        # carrega agente e tools reais
        self._load_agent(self.current_agent)
        self._refresh_skill_commands()
        self._refresh_task_commands()
        self._refresh_agent_commands()

        # ── MCP: cria o manager e injeta nas tools admin ──────────────────────
        # IMPORTANTE: connect_all()/connect_servers() usam SyncMCPClient, que
        # chama loop.run_until_complete() internamente. Isso não pode ser
        # chamado aqui porque on_mount() roda dentro do loop asyncio do
        # Textual — em Python 3.10+ isso levanta "RuntimeError: Cannot run
        # the event loop while another loop is running". A conexão real é
        # feita em _mcp_connect_for_agent() (thread separada via @work),
        # que não tem nenhum loop ativo.
        self._mcp_manager = MCPManager()

        # Injeta o manager nas tools administrativas já agora, antes de conectar,
        # para que mcp_add_server / mcp_list_servers / mcp_remove_server
        # funcionem corretamente mesmo antes do worker terminar.
        _mcp_admin_tools = ("mcp_add_server", "mcp_list_servers", "mcp_remove_server")
        for tn in _mcp_admin_tools:
            if tn in self._tools:
                self._tools[tn]["fn"].__globals__["_manager"] = self._mcp_manager

        # Dispara a conexão em background (não bloqueia o loop do Textual),
        # conectando só os servidores MCP do escopo do agente inicial — se
        # ele não usa nenhum, nada é conectado e o contexto do orquestrador
        # não é preenchido com tools que ele nunca vai chamar.
        self._mcp_connect_for_agent(self._agent_info)

        t = Text()
        t.append("\n  ciel", style=f"bold {P['accent']}")
        t.append("  agentic CLI local", style=f"dim {P['silver']}")
        self._log_write(t)
        self._log_write(msg_sep())
        self._log_write(msg_system(
            f"persona: {self.current_agent}  │  perfil: {self.perfil}"
            f"  │  modo: {self.modo}  │  modelo: {self._model_label}", "info"))
        if self.perfil == PERFIL_NUVEM:
            self._log_write(msg_system(
                f"orquestrador cloud: {self._model_label}", "ok"))
        else:
            self._log_write(msg_system(
                f"Ollama · {self.current_model}", "ok"))
        if self._startup_notice:
            self._log_write(msg_system(self._startup_notice, "warn"))
        self._log_write(msg_system(
            f"{len(self._tools)} ferramentas ativas — F1 para listar", "info"))
        self._log_write(msg_system(
            "F2 tasks   F3 skills   F4 agentes   / foca input", "info"))
        self._log_write(Text())

    # ── input ─────────────────────────────────────────────────────────────────

    def on_input_changed(self, event: Input.Changed) -> None:
        suggest = self.query_one("#cmd-suggest", CmdSuggest)
        val = event.value
        if val.startswith("/") and " " not in val:
            suggest.refresh_suggestions(val)
        else:
            suggest.hide()
        # detecta URLs digitadas/coladas e converte em chips
        if not val.startswith("/"):
            self._try_add_url_chip(event.input)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        suggest = self.query_one("#cmd-suggest", CmdSuggest)
        # Enter com suggest aberto = completar, nao submeter
        if suggest.display:
            cmd = suggest.current_cmd()
            if cmd:
                # se o comando tem subcomando (ex: "/history salvar"), insere completo
                # e adiciona espaço só se for comando base sem argumento fixo
                parts = cmd.split()
                if len(parts) == 1 or parts[-1].startswith("<"):
                    # comando simples ou com placeholder: insere base + espaço
                    event.input.value = parts[0] + " "
                else:
                    # tem subcomando fixo (ex: "salvar", "exportar"): insere completo
                    event.input.value = cmd
                event.input.cursor_position = len(event.input.value)
            suggest.hide()
            return
        text = event.value.strip()
        # monta texto final: pill + chips + texto do input
        pill_content = None
        parts = []
        if self._paste_pill:
            pill_content = self._paste_pill.content
            parts.append(pill_content)
            self._paste_pill = None
        for chip in self._link_chips:
            parts.append(chip.url)
        self._link_chips.clear()
        self._sync_chips_row()
        if text:
            parts.append(text)
        full_text = "\n".join(parts).strip() if parts else ""
        if not full_text:
            return
        event.input.value = ""
        self.input_hist.append(full_text)
        self.hist_cursor = len(self.input_hist)
        self._dispatch(full_text, pill_content=pill_content, prompt=text)

    def on_key(self, event: events.Key) -> None:
        inp     = self.query_one("#input-box",   CielInput)
        suggest = self.query_one("#cmd-suggest", CmdSuggest)
        if not inp.has_focus:
            return
        if suggest.display:
            if event.key == "up":
                suggest.move(-1); event.prevent_default()
            elif event.key == "down":
                suggest.move(1);  event.prevent_default()
            elif event.key == "tab":
                cmd = suggest.current_cmd()
                if cmd:
                    parts = cmd.split()
                    if len(parts) == 1 or parts[-1].startswith("<"):
                        inp.value = parts[0] + " "
                    else:
                        inp.value = cmd
                    inp.cursor_position = len(inp.value)
                suggest.hide(); event.prevent_default()
            elif event.key == "escape":
                suggest.hide(); event.prevent_default()
        else:
            if event.key == "up":
                self._hist_up();   event.prevent_default()
            elif event.key == "down":
                self._hist_down(); event.prevent_default()
            elif event.key == "ctrl+k":
                if self._paste_pill is not None:
                    self._open_paste_editor(self._paste_pill)
                event.prevent_default()

    def _hist_up(self) -> None:
        if not self.input_hist: return
        self.hist_cursor = max(0, self.hist_cursor - 1)
        self.query_one("#input-box", CielInput).value = self.input_hist[self.hist_cursor]

    def _hist_down(self) -> None:
        if not self.input_hist: return
        self.hist_cursor = min(len(self.input_hist), self.hist_cursor + 1)
        inp = self.query_one("#input-box", CielInput)
        inp.value = "" if self.hist_cursor == len(self.input_hist) \
                    else self.input_hist[self.hist_cursor]

    # ── chips / paste pill ────────────────────────────────────────────────────

    def _sync_chips_row(self) -> None:
        """Re-renderiza a chips-row com os chips e pill atuais."""
        row = self.query_one("#chips-row", Horizontal)
        row.remove_children()
        has = bool(self._link_chips) or (self._paste_pill is not None)
        if has:
            if self._paste_pill:
                row.mount(self._paste_pill)
            for chip in self._link_chips:
                row.mount(chip)
            row.add_class("has-chips")
        else:
            row.remove_class("has-chips")

    def _remove_link_chip(self, chip: "LinkChip") -> None:
        """Remove chip e devolve URL para o input."""
        if chip in self._link_chips:
            self._link_chips.remove(chip)
        inp = self.query_one("#input-box", CielInput)
        inp.value = (chip.url + " " + inp.value).strip()
        inp.cursor_position = len(inp.value)
        self._sync_chips_row()

    def _open_paste_editor(self, pill: "PastePill") -> None:
        """Abre o modal de edição do conteúdo do pill."""
        def on_result(result) -> None:
            if result is None:
                return  # cancelou — pill continua intacto
            action, text = result
            if action == "delete":
                # descarta o pill e limpa o input também
                self._paste_pill = None
                self._sync_chips_row()
                self.query_one("#input-box", CielInput).focus()
            else:
                # atualiza o pill com o conteúdo editado
                self._paste_pill = PastePill(text)
                self._sync_chips_row()

        self.push_screen(PasteEditModal(pill.content), on_result)

    def _expand_paste_pill(self, pill: "PastePill") -> None:
        """Legado — mantido para compatibilidade, redireciona para o editor."""
        self._open_paste_editor(pill)

    def _try_add_url_chip(self, inp: Input) -> None:
        """Detecta URLs no valor do input e as converte em chips."""
        val = inp.value
        # só processa se terminar em espaço (URL provavelmente completa)
        if not val.endswith(" "):
            return
        urls, remainder = _extract_urls(val.rstrip())
        if not urls:
            return
        for url in urls:
            self._link_chips.append(LinkChip(url))
        inp.value = remainder + (" " if remainder else "")
        inp.cursor_position = len(inp.value)
        self._sync_chips_row()

    def _handle_long_paste(self, text: str) -> None:
        """Chamado por CielInput quando um paste longo é detectado."""
        if self._paste_pill:
            combined = self._paste_pill.content + "\n" + text
            self._paste_pill = PastePill(combined)
        else:
            self._paste_pill = PastePill(text)
        self._sync_chips_row()
        # Limpa qualquer fragmento que tenha vazado pro input
        # (ocorre quando o terminal não suporta bracketed paste)
        inp = self.query_one("#input-box", CielInput)
        inp.value = ""

    def on_paste(self, event: events.Paste) -> None:
        # Tratamento real está em CielInput._on_paste → _handle_long_paste.
        pass

    # ── dispatcher ────────────────────────────────────────────────────────────

    def _dispatch(self, text: str, pill_content: str | None = None, prompt: str = "") -> None:
        log = self.query_one("#chat-log", RichLog)
        if text.startswith("/"):
            self._cmd(text, log)
        else:
            # detecta imagem inline no input normal
            inline_texto, inline_img_b64 = parse_image_input(text)
            if inline_img_b64 is not None:
                img_path_token = next(
                    (t.strip('"') for t in text.split()
                     if __import__('pathlib').Path(t.strip('"')).suffix.lower() in IMAGE_EXTENSIONS),
                    text.split()[0],
                )
                display_text = format_image_hint(img_path_token, inline_texto)
                run_input    = inline_texto or "Analise esta imagem e descreva o conteúdo relevante."
                run_img_b64  = inline_img_b64
            else:
                display_text = text
                run_input    = text
                run_img_b64  = None

            if pill_content is not None:
                self._log_write(msg_user_pill(pill_content, prompt))
            else:
                self._log_write(msg_user(display_text))

            # salva turno do usuário no histórico
            ts_str = datetime.now().strftime("%a %H:%M")
            self._history.append({"role": "user", "content": display_text, "ts": ts_str})

            # cria sessão no store na primeira mensagem real
            if self._session_id is None and self._store is not None:
                self._session_id = self._store.new_session(
                    agent_id=self._agent_info.get("id", self.current_agent),
                    title="",
                )
                auto_title = " ".join(text.split()[:8])
                self._store.update_title(self._session_id, auto_title)
                self.session_no = str(self._session_id)
                self.query_one("#info-panel", InfoPanel).update_state(
                    sess_no=str(self._session_id))
                # atualiza sidebar imediatamente com a nova sessão
                try:
                    self.query_one("#session-list", SessionList)._refresh_table()
                except Exception:
                    pass

            if self._session_id is not None:
                self._store.append_turn(self._session_id, "user", text, ts_str)

            if self.modo == "build":
                from processes import detect_process
                _proc = detect_process(text)
                if _proc is not None:
                    self._build_turn(_proc, text, log)
                    return
                self._log_write(msg_system(
                    "build: nenhum processo reconhecido; respondendo como chat.",
                    "warn",
                ))

            self._agent_turn(run_input, log, image_b64=run_img_b64)

    # ── modal helpers ─────────────────────────────────────────────────────────

    def _run_task_by_name(self, name: str, log: RichLog) -> None:
        """Resolve o .md, monta o task_prompt estruturado e despacha para _agent_turn."""
        from pathlib import Path
        tasks_dir = Path("tasks")

        # tenta caminho direto primeiro; depois busca por stem
        task_path = Path(name) if name.endswith(".md") else tasks_dir / f"{name}.md"
        if not task_path.exists():
            candidates = find_tasks(name, tasks_dir)
            if not candidates:
                self._log_write(msg_system(
                    f"task '{name}' não encontrada em tasks/", "err"
                ))
                return
            task_path = candidates[0]  # melhor match

        task = load_task(task_path)
        if not task:
            self._log_write(msg_system(
                f"arquivo '{task_path.name}' não segue o formato de task", "err"
            ))
            return

        # ── checagem de tools ausentes (espelhado da CLI) ─────────────────
        tools_sugeridas = []
        for acao in task["acoes"]:
            m = re.search(r"\[tool:\s*(\w+)\]", acao)
            if m:
                tools_sugeridas.append(m.group(1))
        tools_ausentes = [t for t in tools_sugeridas if t not in self._tools]
        if tools_ausentes:
            self._log_write(msg_system(
                f"⚠ tools ausentes nesta task: {', '.join(tools_ausentes)}"
                f"  ·  o agente tentará criar as tools necessárias.", "warn"
            ))

        n_acoes = len(task["acoes"])
        _task_steps = max_steps_padrao(self.perfil)
        try:
            _task_proprio = int(task.get("max_steps") or 0)
        except (TypeError, ValueError):
            _task_proprio = 0
        if _task_proprio > 0:
            _task_steps = _task_proprio
        self._log_write(msg_system(
            f"task: {task['nome']}  │  {n_acoes} ações  │  até {_task_steps} steps",
            "info",
        ))

        # ── registra turno do usuário no histórico ────────────────────────
        # _agent_turn passa history[:-1] ao run_agent — sem este append, o
        # último turno do agente seria descartado do contexto e o comando
        # da task não ficaria salvo na sessão (bug silencioso).
        ts_str = datetime.now().strftime("%a %H:%M")
        self._history.append({"role": "user", "content": f"/task {task['nome']}", "ts": ts_str})
        if self._session_id is not None:
            self._store.append_turn(self._session_id, "user", f"/task {task['nome']}", ts_str)

        task_prompt = build_task_prompt(task)
        self._agent_turn(task_prompt, log, max_steps=_task_steps)

    def _open_task_modal(self) -> None:
        from pathlib import Path
        tasks_dir = Path("tasks")
        task_items: list[tuple[str, str]] = []
        if tasks_dir.exists():
            for p in sorted(tasks_dir.glob("*.md")):
                # lê objetivo da primeira linha "objetivo: ..." se existir
                try:
                    obj = ""
                    for line in p.read_text(encoding="utf-8").splitlines():
                        if line.strip().startswith("objetivo:"):
                            obj = line.split(":", 1)[1].strip()[:60]
                            break
                except Exception:
                    obj = ""
                task_items.append((p.stem, obj))
        if not task_items:
            task_items = [("(nenhuma task encontrada)", "")]

        def on_result(choice):
            if choice and choice != "(nenhuma task encontrada)":
                log = self.query_one("#chat-log", RichLog)
                self._run_task_by_name(choice, log)

        self.set_focus(None)
        self.push_screen(
            SelectionModal("  /task — escolha uma tarefa", task_items),
            on_result,
        )

    def _open_agent_modal(self) -> None:
        def on_result(choice):
            if choice:
                try:
                    self._load_agent(choice)
                    self.current_agent = choice
                    self._history.clear()
                    self._session_id = None
                    self.session_no  = "nova"
                    self._log_write(msg_system(f"persona trocada para '{choice}'", "ok"))
                    self._log_write(msg_system(f"{len(self._tools)} tools ativas", "info"))
                except Exception as e:
                    self._log_write(msg_system(f"erro ao carregar '{choice}': {e}", "err"))

        try:
            agent_names = list_agents()
            agent_items = []
            for name in agent_names:
                try:
                    info = load_agent(name, profile=self.perfil)
                    desc = info.get("description", "")[:60]
                except Exception:
                    desc = ""
                agent_items.append((name, desc))
        except Exception:
            agent_items = [(self.current_agent, "")]

        self.set_focus(None)
        self.push_screen(
            SelectionModal("  /agente — escolha uma persona", agent_items),
            on_result,
        )

    def _open_skill_modal(self) -> None:
        def on_result(choice):
            if choice:
                log = self.query_one("#chat-log", RichLog)
                self._log_write(msg_system(f"skill '{choice}' ativada", "ok"))
        self.set_focus(None)
        self.push_screen(
            SelectionModal("  /skill — escolha uma habilidade", FAKE_SKILLS),
            on_result,
        )

    def _open_tool_modal(self) -> None:
        items = [
            (name, meta.get("description", "")[:60])
            for name, meta in self._tools.items()
        ]
        if not items:
            items = [("(nenhuma tool carregada)", "")]

        def on_result(choice):
            if choice and choice in self._tools:
                cat = self._tools[choice].get("categoria", "permanente")
                self._log_write(msg_system(f"tool '{choice}' — ativa  ○  {cat}", "ok"))

        self.set_focus(None)
        self.push_screen(
            SelectionModal("  /tool — ferramentas disponíveis", items),
            on_result,
        )

    # ── comandos ─────────────────────────────────────────────────────────────

    def _cmd(self, raw: str, log: RichLog) -> None:
        self._log_write(msg_user(raw))
        parts = raw.split()
        verb  = parts[0].lower()

        if verb in ("/ajuda", "/help"):
            cmds = [
                ("/tool",                 "lista/inspeciona ferramentas  [F1]"),
                ("/criar agente",         "cria agente via entrevista guiada"),
                ("/criar task",           "cria task via entrevista guiada"),
                ("/task",                 "escolhe e executa task        [F2]"),
                ("/task <nome>",          "executa task diretamente"),
                ("/multitask",            "executa fluxo em tasks (CLI nesta fase)"),
                ("/skill",                "ativa skill disponível        [F3]"),
                ("/agente",               "troca persona interativo      [F4]"),
                ("/agente <nome>",        "troca persona diretamente"),
                ("/model",                "modelos — local e secundário  [F5]"),
                ("/model <nome>",         "troca modelo local direto"),
                ("/perfil",               "perfil local/nuvem da sessão"),
                ("/perfil <local|nuvem>", "troca o orquestrador da sessão"),
                ("/modo",                 "modo atual (chat/build)"),
                ("/modo <chat|build>",    "troca o modo da sessão"),
                ("/subagente",            "lista subagentes da última execução"),
                ("/subagente <id|titulo>", "detalha um subagente"),
                ("/subagente stop",       "cancela o subagente em execução"),
                ("/lab",                  "lista estudos e labs salvos"),
                ("/lab salvar <nome>",     "copia o estudo atual para o histórico"),
                ("/preview",              "lista previews locais"),
                ("/preview stop",         "para preview sem chamar modelo"),
                ("/connect",             "configura provedor do modelo secundário"),
                ("/novo",                 "nova sessão"),
                ("/limpar",               "limpa display"),
                ("/history",              "lista sessões salvas"),
                ("/history salvar",       "salva sessão atual"),
                ("/history exportar",     "exporta como .md"),
                ("/history <agente>",    "filtra sessões por agente"),
                ("/source <arquivo>",     "indexa na base de conhecimento"),
                ("/source --listar",      "lista fontes"),
                ("/source --global <f>",  "fonte compartilhada"),
                ("/tokens",               "uso de tokens desta sessão"),
                ("/copiar",               "copia última resposta"),
                ("/safe",                 "toggle modo seguro"),
                ("/workspace",            "mostra workspace ativo e grants"),
                ("/workspace <caminho>",  "libera pasta/arquivo fora do workspace"),
                ("/limpar-temp",          "remove tools temporárias"),
                ("/promover <nome>",      "promove tool temp a permanente"),
                ("/mcp",                  "lista servidores MCP e status"),
                ("/mcp -v",               "lista MCP com tools de cada servidor"),
                ("/img <arquivo> [texto]", "envia imagem ao modelo"),
                ("/imagem <arquivo> [texto]", "alias de /img"),
                ("/sair",                 "encerra"),
            ]
            t = Text()
            t.append("\n  comandos disponíveis\n", style=f"bold {P['accent']}")
            for c, d in cmds:
                t.append(f"  {c:<28}", style=f"bold {P['gold']}")
                t.append(f"{d}\n",     style=f"dim {P['silver']}")
            self._log_write(t)

        elif verb == "/tool":
            # sem argumento: abre modal; com argumento: inspeciona
            if len(parts) < 2:
                self._open_tool_modal()
            else:
                name = parts[1]
                if name in self._tools:
                    cat = self._tools[name].get("categoria", "permanente")
                    self._log_write(msg_system(f"tool '{name}' — ativa  ○  {cat}", "ok"))
                else:
                    self._log_write(msg_system(f"tool '{name}' não encontrada", "err"))

        elif verb == "/tools":
            # alias para compatibilidade com v1
            self._open_tool_modal()

        elif verb == "/criar":
            _CRIAR_OPCOES = {"agente": "criar_agente", "task": "criar_task"}
            arg = parts[1].lower() if len(parts) > 1 else ""
            if not arg or arg not in _CRIAR_OPCOES:
                opcoes_str = "  ·  ".join(_CRIAR_OPCOES.keys())
                self._log_write(msg_system(
                    f"uso: /criar <tipo>  ·  tipos disponíveis: {opcoes_str}", "warn"
                ))
            else:
                from pathlib import Path as _Path
                task_name = _CRIAR_OPCOES[arg]
                task_path = _Path("tasks/.ciel") / f"{task_name}.md"
                if not task_path.exists():
                    self._log_write(msg_system(
                        f"task interna '{task_name}' não encontrada em tasks/.ciel/", "err"
                    ))
                else:
                    self._run_task_by_name(str(task_path), log)

        elif verb == "/task":
            if len(parts) < 2:
                self._open_task_modal()
            else:
                # suporta nomes com espaço e caminhos diretos
                name = " ".join(parts[1:])
                from pathlib import Path as _P
                _task_path = _P(name) if name.endswith(".md") else _P("tasks") / f"{name}.md"

                if not is_trusted_task_path(_task_path):
                    # task externa: pede confirmação via modal (equivalente
                    # ao Prompt.ask [s/n] da CLI para tasks fora de tasks/)
                    _resolved = str(_task_path.resolve())

                    def _on_trust(choice: str | None) -> None:
                        if choice == "sim":
                            _log = self.query_one("#chat-log", RichLog)
                            self._run_task_by_name(name, _log)
                        else:
                            self._log_write(msg_system("execução cancelada.", "warn"))

                    self.push_screen(ExternalTaskModal(_resolved), _on_trust)
                else:
                    self._run_task_by_name(name, log)

        elif verb == "/multitask":
            # Fase 1: o runner do multitask está integrado na CLI.
            # Na TUI, o painel/status dedicado entra na fase de UI.
            self._log_write(msg_system(
                "multitask está disponível na CLI nesta fase — "
                "rode `python ciel.py --cli` e use /multitask --fluxos",
                "warn",
            ))

        elif verb == "/skill":
            if len(parts) < 2:
                self._open_skill_modal()
            else:
                # raw.split(None, 2) para separar nome do prompt (que pode ter espaços)
                from pathlib import Path
                raw_parts  = raw.split(None, 2)
                skill_name = raw_parts[1].strip()
                skill_prompt = raw_parts[2].strip() if len(raw_parts) > 2 else ""
                skill_path = Path("skills") / f"{skill_name}.md"

                if not skill_path.exists():
                    self._log_write(msg_system(
                        f"skill '{skill_name}' não encontrada em skills/", "err"
                    ))
                elif not skill_prompt:
                    # /skill <nome> — exibe conteúdo da skill
                    content = skill_path.read_text(encoding="utf-8")
                    preview = content[:800] + ("…" if len(content) > 800 else "")
                    t = Text()
                    t.append(f"\n  skill: {skill_name}\n", style=f"bold {P['accent']}")
                    t.append(f"  {'─' * 60}\n", style=f"dim {P['muted']}")
                    for line in preview.splitlines():
                        t.append(f"  {line}\n", style=P["text"])
                    self._log_write(t)
                else:
                    # /skill <nome> <prompt> — injeta instrução e executa
                    if self.perfil == PERFIL_NUVEM:
                        from skill_loader import load_text
                        skill_text = load_text(skill_name) or ""
                        injected = (
                            f"{skill_prompt}\n\n"
                            f"## Skill ativa: {skill_name}\n\n{skill_text}"
                        )
                    else:
                        injected = (
                            f"{skill_prompt}\n\n"
                            f"[instrução do sistema: use a tool secondary_model"
                            f" com skill=\"{skill_name}\"]"
                        )
                    self._log_write(msg_system(
                        f"skill: {skill_name}  │  {skill_prompt[:60]}", "info"
                    ))
                    self._agent_turn(injected, log)

        elif verb == "/agente":
            if len(parts) < 2:
                self._open_agent_modal()
            else:
                nome = parts[1]
                try:
                    self._load_agent(nome)
                    self.current_agent = nome
                    self._history.clear()
                    self._session_id = None
                    self.session_no  = "nova"
                    self._log_write(msg_system(f"persona trocada para '{nome}'", "ok"))
                    self._log_write(msg_system(f"{len(self._tools)} tools ativas", "info"))
                except Exception as e:
                    self._log_write(msg_system(f"agente '{nome}' não encontrado: {e}", "err"))

        elif verb == "/modo":
            arg = parts[1].lower() if len(parts) > 1 else ""
            if not arg:
                self._log_write(msg_system(
                    f"modo atual: {self.modo}  ·  perfil: {self.perfil}", "info"
                ))
            elif arg not in ("chat", "build"):
                self._log_write(msg_system(
                    "uso: /modo chat  ·  /modo build", "warn"
                ))
            elif arg == "build" and self.perfil != PERFIL_NUVEM:
                self._log_write(msg_system(
                    "modo build exige perfil nuvem; use /perfil nuvem antes.",
                    "warn",
                ))
            else:
                self.modo = arg
                self._log_write(msg_system(
                    f"modo: {self.modo}  ·  perfil: {self.perfil}", "ok"
                ))

        elif verb == "/preview":
            from tools import preview_manager

            sub = parts[1].lower() if len(parts) > 1 else "listar"
            if sub in ("listar", "list", "ls"):
                self._log_write(msg_system(preview_manager.list_all(), "info"))
            elif sub in ("start", "iniciar"):
                if len(parts) < 3:
                    self._log_write(msg_system(
                        "uso: /preview start <pasta> [porta]", "warn"
                    ))
                else:
                    try:
                        porta = int(parts[3]) if len(parts) > 3 else 8765
                    except ValueError:
                        porta = 8765
                    self._log_write(msg_system(
                        preview_manager.start(parts[2], porta), "info"
                    ))
            elif sub in ("stop", "parar", "encerrar"):
                alvo = parts[2] if len(parts) > 2 else ""
                if alvo in ("all", "todos"):
                    ativos = preview_manager.active()
                    for preview_id in ativos:
                        self._log_write(msg_system(
                            preview_manager.stop(preview_id), "info"
                        ))
                    if not ativos:
                        self._log_write(msg_system("Nenhum preview ativo.", "warn"))
                elif alvo:
                    if alvo.startswith("preview-"):
                        self._log_write(msg_system(
                            preview_manager.stop(alvo), "info"
                        ))
                    elif alvo.isdigit():
                        self._log_write(msg_system(
                            preview_manager.stop(port=int(alvo)), "info"
                        ))
                    else:
                        self._log_write(msg_system(
                            f"Preview '{alvo}' não encontrado.", "warn"
                        ))
                else:
                    ativos = preview_manager.active()
                    if len(ativos) == 1:
                        self._log_write(msg_system(
                            preview_manager.stop(next(iter(ativos))), "info"
                        ))
                    elif not ativos:
                        self._log_write(msg_system("Nenhum preview ativo.", "warn"))
                    else:
                        self._log_write(msg_system(
                            "Há mais de um preview; use "
                            "/preview stop <id|porta|todos>.\n"
                            + preview_manager.list_all(),
                            "warn",
                        ))
            else:
                self._log_write(msg_system(
                    "uso: /preview [listar|start <pasta> [porta]"
                    "|stop [id|porta|todos]]",
                    "warn",
                ))

        elif verb == "/lab":
            from pathlib import Path
            from tools.save_lab import run as salvar_lab

            if len(parts) > 1 and parts[1].lower() in ("salvar", "guardar", "save"):
                nome = " ".join(parts[2:])
                self._log_write(msg_system(salvar_lab(nome), "info"))
            else:
                linhas = []
                for base in (
                    Path("data/labs/estudo"),
                    Path("data/labs/_arquivo"),
                    Path("data/labs/estudos"),
                ):
                    if not base.is_dir():
                        continue
                    for item in sorted(base.iterdir()):
                        if item.is_dir():
                            count = sum(1 for p in item.rglob("*") if p.is_file())
                            linhas.append(f"{item.name} · {count} arquivos · {item}")
                self._log_write(msg_system(
                    "\n".join(linhas) or "nenhum estudo encontrado.", "info"
                ))

        elif verb == "/subagente" and len(parts) > 1 and parts[1].lower() in (
            "stop", "parar", "cancelar",
        ):
            if self._subagent_cancel is not None:
                self._subagent_cancel.set()
                self._log_write(msg_system(
                    "cancelamento solicitado; o subagente para no próximo step.",
                    "warn",
                ))
            else:
                self._log_write(msg_system("nenhum subagente em execução.", "warn"))

        elif verb == "/subagente":
            import json as _json
            from board import BoardStore

            args = parts[1:]
            runs = BoardStore()
            run_id = args[0] if args and runs.exists(args[0]) else ""
            chave = args[1] if run_id and len(args) > 1 else (
                args[-1] if args and not run_id else ""
            )
            try:
                board_sub = runs.load(run_id) if run_id else runs.latest()
            except Exception:
                board_sub = None
            if board_sub is None:
                self._log_write(msg_system("nenhuma execução encontrada.", "warn"))
            else:
                sub_dir = runs.run_dir(board_sub.id) / "subagents"
                registros = []
                if sub_dir.is_dir():
                    for path in sorted(sub_dir.glob("*.json")):
                        try:
                            registros.append((path, _json.loads(
                                path.read_text(encoding="utf-8")
                            )))
                        except Exception:
                            pass
                if not registros:
                    self._log_write(msg_system(
                        f"nenhum subagente em {board_sub.id}.", "warn"
                    ))
                elif chave:
                    alvo = chave.lower()
                    found = next(
                        (
                            (p, d) for p, d in registros
                            if alvo in (str(d.get("id", p.stem)).lower(),
                                        str(d.get("titulo", "")).lower())
                        ),
                        None,
                    )
                    if found is None:
                        self._log_write(msg_system(
                            f"subagente '{chave}' não encontrado.", "warn"
                        ))
                    else:
                        self._log_write(msg_system(
                            _json.dumps(found[1], ensure_ascii=False, indent=2),
                            "info",
                        ))
                else:
                    linhas = [f"run: {board_sub.id}"]
                    for path, data in registros:
                        linhas.append(
                            f"{data.get('id', path.stem)} · "
                            f"{data.get('titulo', '')} · "
                            f"{data.get('agente', '')} · "
                            f"{data.get('status', '')} · "
                            f"↑{data.get('tokens_in', 0)} "
                            f"↓{data.get('tokens_out', 0)}"
                        )
                    self._log_write(msg_system("\n".join(linhas), "info"))

        elif verb == "/perfil":
            arg = parts[1].lower() if len(parts) > 1 else ""
            if not arg:
                self._log_write(msg_system(
                    f"perfil atual: {self.perfil}  ·  modo: {self.modo}"
                    f"  ·  {self._model_label}",
                    "info",
                ))
            elif arg not in ("local", "nuvem", "cloud", "build"):
                self._log_write(msg_system(
                    "uso: /perfil local  ·  /perfil nuvem", "warn"
                ))
            else:
                warning = self._configure_perfil(arg)
                if self.perfil != PERFIL_NUVEM and self.modo == "build":
                    self.modo = "chat"
                    warning = warning or "modo build exige nuvem; voltando para chat."
                self._reload_tools(log)
                self.query_one("#top-bar", TopBar).update_state(
                    model=self.current_model
                )
                self.query_one("#info-panel", InfoPanel).update_state(
                    model=self.current_model,
                    model2=self._model_label if self.perfil == PERFIL_NUVEM else "",
                )
                if warning:
                    self._log_write(msg_system(warning, "warn"))
                else:
                    self._log_write(msg_system(
                        f"perfil: {self.perfil}  ·  modo: {self.modo}"
                        f"  ·  {self._model_label}",
                        "ok",
                    ))

        elif verb == "/model":
            if len(parts) >= 2:
                # /model <nome> — troca modelo local direto, sem modal
                self._local_model = parts[1]
                if self.perfil == "local":
                    self.current_model = parts[1]
                    try:
                        from trust.model_manager import save_local_model
                        save_local_model(parts[1])
                    except Exception:
                        pass
                self.query_one("#top-bar",    TopBar).update_state(model=self.current_model)
                self.query_one("#info-panel", InfoPanel).update_state(model=self.current_model)
                self._log_write(msg_system(f"modelo local trocado para '{parts[1]}'", "ok"))
            else:
                # /model sem args — abre ModelModal
                def _on_model_result(result) -> None:
                    if result is None:
                        return
                    pid, chosen_model, chosen_url = result
                    from trust.model_manager import activate_provider
                    err = activate_provider(pid, chosen_model, chosen_url)
                    if err:
                        self._log_write(msg_system(f"erro ao salvar config: {err}", "err"))
                        return
                    short = chosen_model.split("/")[-1]
                    self.query_one("#info-panel", InfoPanel).update_state(model2=short)
                    self._log_write(msg_system(
                        f"secundário → {pid} · {short}  "
                        f"(salvo em ciel_config.json)", "ok"
                    ))

                self.set_focus(None)
                self.push_screen(ModelModal(self.current_model), _on_model_result)

        elif verb == "/connect":
            def _on_connect_result(result) -> None:
                if result is None:
                    return
                pid, model, base_url = result
                short = model.split("/")[-1]
                self._log_write(msg_system(
                    f"✓ {pid} · {short} configurado  "
                    f"(chave salva em ~/.ciel/secrets.json)", "ok"
                ))

            self.set_focus(None)
            self.push_screen(ConnectModal(), _on_connect_result)

        elif verb == "/novo":
            self.session_no  = "nova"
            self._session_id = None
            self._history.clear()
            self.tok_in = self.tok_out = 0
            self.query_one("#info-panel", InfoPanel).update_state(sess_no="nova")
            log.clear()
            self._link_chips.clear()
            self._paste_pill = None
            self._sync_chips_row()
            self._log_write(msg_system(
                f"nova sessão  │  persona: {self.current_agent}  │  modelo: {self.current_model}", "ok"))

        elif verb == "/limpar":
            log.clear()

        elif verb == "/tokens":
            t = Text()
            t.append("\n  tokens desta sessão\n", style=f"bold {P['accent']}")
            t.append(f"  entrada   {self.tok_in:>8,}\n",  style=P["cyan"])
            t.append(f"  saída     {self.tok_out:>8,}\n", style=P["cyan"])
            t.append(f"  total     {self.tok_in + self.tok_out:>8,}\n",
                     style=f"bold {P['text']}")
            self._log_write(t)

        elif verb == "/safe":
            self.safe_mode = not self.safe_mode
            estado = "ativado" if self.safe_mode else "desativado"
            self._log_write(msg_system(f"modo seguro {estado}", "warn"))

        elif verb == "/source":
            sub = parts[1] if len(parts) > 1 else ""

            if not sub:
                self._log_write(msg_system(
                    "uso: /source <arquivo|url> [--global] | --listar | --remover <id> | --limpar-orfas",
                    "warn",
                ))

            elif sub == "--listar":
                aid = self._agent_info.get("id", self.current_agent)
                sid = str(self._session_id) if self._session_id else None
                try:
                    from knowledge.db import list_sources
                    sources = list_sources(agent_id=aid, session_id=sid)
                    if not sources:
                        self._log_write(msg_system("nenhuma fonte indexada", "info"))
                    else:
                        t = Text()
                        t.append(f"\n  {len(sources)} fonte(s) indexada(s)\n",
                                 style=f"bold {P['accent']}")
                        for s in sources:
                            escopo = "compartilhada" if s["session_id"] == "_shared" \
                                     else f"sessão {s['session_id']}"
                            t.append(f"  id={s['id']}  ", style=f"bold {P['cyan']}")
                            t.append(f"{s['filename']}  ", style=P["text"])
                            t.append(f"({s['n_chunks']} chunks · {escopo})\n",
                                     style=f"dim {P['muted']}")
                            if s.get("summary"):
                                resumo = s["summary"][:80].replace("\n", " ")
                                t.append(f"         ↳ {resumo}…\n",
                                         style=f"dim {P['silver']}")
                        self._log_write(t)
                except Exception as e:
                    self._log_write(msg_system(f"erro ao listar fontes: {e}", "err"))

            elif sub == "--limpar-orfas":
                try:
                    from knowledge.db import cleanup_orphan_sources
                    n = cleanup_orphan_sources()
                    if n:
                        self._log_write(msg_system(
                            f"{n} sessão(ões) órfã(s) removida(s) do knowledge.db", "ok"
                        ))
                    else:
                        self._log_write(msg_system("nenhuma fonte órfã encontrada", "info"))
                except Exception as e:
                    self._log_write(msg_system(f"erro ao limpar órfãs: {e}", "err"))

            elif sub == "--remover":
                if len(parts) < 3 or not parts[2].isdigit():
                    self._log_write(msg_system("uso: /source --remover <id>", "warn"))
                else:
                    source_id = int(parts[2])
                    aid = self._agent_info.get("id", self.current_agent)
                    try:
                        from knowledge.db import get_source, delete_source
                        from pathlib import Path as _Path
                        source = get_source(source_id)
                        if not source:
                            self._log_write(msg_system(
                                f"fonte id={source_id} não encontrada", "err"
                            ))
                        elif source["agent_id"] != aid:
                            self._log_write(msg_system(
                                f"fonte id={source_id} não pertence ao agente '{aid}'", "err"
                            ))
                        else:
                            filepath = source.get("filepath", "")
                            cache_path = _Path(filepath)
                            if "cache" in cache_path.parts:
                                try:
                                    cache_path.unlink(missing_ok=True)
                                    if cache_path.parent.exists() and \
                                       not any(cache_path.parent.iterdir()):
                                        cache_path.parent.rmdir()
                                except Exception:
                                    pass
                            delete_source(source_id)
                            self._log_write(msg_system(
                                f"fonte removida (id={source_id} · {source['filename']})", "ok"
                            ))
                    except Exception as e:
                        self._log_write(msg_system(f"erro ao remover fonte: {e}", "err"))

            else:
                # /source <arquivo|url> [--global]
                eh_global = "--global" in parts
                partes_sem_flag = [p for p in parts[1:] if p != "--global"]
                caminho = " ".join(partes_sem_flag)
                self._run_source(caminho, eh_global, log)

        elif verb == "/history":
            sub = parts[1] if len(parts) > 1 else ""
            if sub == "salvar":
                self._save_session_bg()
            elif sub == "exportar":
                if self._session_id is not None and self._store is not None:
                    try:
                        out = self._store.export_markdown(self._session_id)
                        self._log_write(msg_system(f"exportado: {out}", "ok"))
                    except Exception as e:
                        self._log_write(msg_system(f"erro ao exportar: {e}", "err"))
                else:
                    self._log_write(msg_system("nenhuma sessão ativa para exportar", "warn"))
            else:
                # /history <agente> filtra por agente; sem arg lista todos
                agent_filter = sub if sub else None
                try:
                    sessions = self._store.list_sessions(agent_filter) if self._store else []
                    if not sessions:
                        msg = f"nenhuma sessão salva para '{agent_filter}'" if agent_filter else "nenhuma sessão salva ainda"
                        self._log_write(msg_system(msg, "info"))
                    else:
                        titulo = f"histórico — {agent_filter}" if agent_filter else "histórico — todos os agentes"
                        t = Text()
                        t.append(f"\n  {titulo}\n", style=f"bold {P['accent']}")
                        for row in sessions[:15]:
                            date  = (row["updated_at"] or "")[:16]
                            title = (row["title"] or "(sem título)")[:38]
                            agent = row["agent_id"] or ""
                            t.append(f"  {date}  ", style=f"dim {P['muted']}")
                            t.append(f"{title:<38}", style=P["text"])
                            t.append(f"  {agent}\n", style=f"dim {P['silver']}")
                        t.append("\n  use a sidebar para retomar, branch ou deletar\n",
                                 style=f"dim {P['muted']}")
                        self._log_write(t)
                except Exception as e:
                    self._log_write(msg_system(f"erro ao listar sessões: {e}", "err"))

        elif verb == "/copiar":
            agent_entries = [e for e in self._history if e["role"] == "agent"]
            if not agent_entries:
                self._log_write(msg_system("nenhuma resposta para copiar ainda", "warn"))
            else:
                texto = agent_entries[-1]["content"]
                try:
                    import pyperclip
                    pyperclip.copy(texto)
                    preview = texto[:60].replace("\n", " ")
                    self._log_write(msg_system(f"copiado: \"{preview}…\"", "ok"))
                except Exception:
                    self._log_write(msg_system(
                        "clipboard não disponível — instale xclip ou xsel no Linux",
                        "warn",
                    ))

        elif verb in ("/limpar-temp", "/limptemp"):
            from pathlib import Path
            temp_dir = Path("tools/temp")
            removidas = []
            if temp_dir.exists():
                for f in temp_dir.glob("*.py"):
                    if f.name != "__init__.py":
                        f.unlink()
                        removidas.append(f.stem)
            if removidas:
                self._reload_tools(log)
                self._log_write(msg_system(
                    f"tools temp removidas: {', '.join(removidas)}", "ok"
                ))
            else:
                self._log_write(msg_system("nenhuma tool temporária encontrada", "info"))

        elif verb == "/promover":
            if len(parts) < 2:
                self._log_write(msg_system("uso: /promover <nome-tool>", "warn"))
            else:
                from pathlib import Path
                tool_name = parts[1].removesuffix(".py")
                dst = Path("tools") / f"{tool_name}.py"

                # procura em tools/temp/ e no fallback tools/tools/temp/ (bug do agente)
                candidates = [
                    Path("tools/temp")       / f"{tool_name}.py",
                    Path("tools/tools/temp") / f"{tool_name}.py",
                ]
                src = next((p for p in candidates if p.exists()), None)

                if src is None:
                    self._log_write(msg_system(
                        f"tool temp '{tool_name}' não encontrada em tools/temp/", "err"
                    ))
                elif dst.exists():
                    self._log_write(msg_system(
                        f"já existe uma tool permanente com esse nome: '{tool_name}'", "warn"
                    ))
                else:
                    src.rename(dst)
                    self._reload_tools(log)
                    self._log_write(msg_system(
                        f"'{tool_name}' promovida para tools permanentes", "ok"
                    ))

        elif verb == "/mcp":
            verbose = len(parts) > 1 and parts[1] == "-v"
            if self._mcp_manager is None:
                self._log_write(msg_system("MCP manager não inicializado.", "warn"))
            else:
                servers = self._mcp_manager.list_servers()
                if not servers:
                    self._log_write(msg_system(
                        "nenhum servidor MCP configurado  ·  use mcp_add_server para adicionar",
                        "info",
                    ))
                else:
                    allowed_servers = self._agent_info.get("allowed_mcp_servers")  # None = todos
                    def _server_active(name: str) -> bool:
                        return allowed_servers is None or name in allowed_servers

                    t = Text()
                    t.append(f"\n  servidores MCP ({len(servers)})\n",
                             style=f"bold {P['accent']}")
                    for s in servers:
                        icon   = "●" if s["connected"] else "○"
                        color  = P["green"] if s["connected"] else P["crimson"]
                        active = _server_active(s["name"])
                        t.append(f"  {icon} ", style=f"bold {color}")
                        t.append(f"{s['name']}", style=f"bold {P['text']}")
                        t.append(f"  [{s['type']}]", style=f"dim {P['muted']}")
                        if active:
                            t.append(f"  ativo", style=f"bold {P['green']}")
                        else:
                            t.append(
                                f"  desativado ({self._agent_info['id']})",
                                style=f"dim {P['muted']}",
                            )
                        t.append(f"  {s['status']}\n", style=f"dim {P['silver']}")
                        if verbose and s.get("tools"):
                            for tool_name in s["tools"]:
                                if active:
                                    t.append(f"      • {tool_name}\n",
                                             style=f"dim {P['cyan']}")
                                else:
                                    t.append(f"      • {tool_name}  ✗\n",
                                             style=f"dim {P['muted']}")
                        if s.get("error"):
                            t.append(f"    ⚠ {s['error']}\n",
                                     style=f"dim {P['orange']}")
                    self._log_write(t)

        elif verb == "/sair":
            self._log_write(msg_system("encerrando…", "info"))
            if self._mcp_manager is not None:
                self._mcp_manager.disconnect_all()
            self.set_timer(0.4, self.exit)

        elif verb == "/workspace":
            if len(parts) < 2:
                # /workspace — exibe status
                lines = get_workspace().status_lines()
                t = Text()
                t.append("\n  workspace\n", style=f"bold {P['accent']}")
                for line in lines:
                    t.append(f"  {line}\n", style=P["text"])
                self._log_write(t)
            else:
                # /workspace <caminho> — abre WorkspaceGrantModal inline
                from pathlib import Path as _Path
                raw_path = " ".join(parts[1:])
                target   = _Path(raw_path).expanduser()
                if not target.exists():
                    self._log_write(msg_system(
                        f"'{raw_path}' não existe.", "err"
                    ))
                else:
                    def _grant_result(choice: str | None) -> None:
                        if not choice or choice == "nao":
                            self._log_write(msg_system("cancelado.", "warn"))
                            return
                        write = (choice == "escrita")
                        grant = get_workspace().add_grant(target, write=write)
                        perms = "leitura+escrita" if grant.write else "somente leitura"
                        tipo  = "arquivo" if target.is_file() else "pasta"
                        self._log_write(msg_system(
                            f"{tipo} liberado ({perms}): {grant.root}", "ok"
                        ))

                    self.push_screen(WorkspaceGrantModal(raw_path), _grant_result)

        elif verb in ("/img", "/imagem"):
            cmd_result = parse_image_command(raw)
            if cmd_result is None or cmd_result[1] is None:
                self._log_write(msg_system(
                    f"uso: /img <arquivo.png|jpg|webp…> [texto]  "
                    f"· extensões: {', '.join(sorted(IMAGE_EXTENSIONS))}", "warn"))
            else:
                img_texto, img_b64 = cmd_result
                prompt = img_texto or "Analise esta imagem e descreva o conteúdo relevante."
                label  = format_image_hint(raw.split(None, 2)[1], img_texto)
                self._log_write(msg_user(label))
                ts_str = datetime.now().strftime("%a %H:%M")
                self._history.append({"role": "user", "content": label, "ts": ts_str})
                if self._session_id is not None:
                    self._store.append_turn(self._session_id, "user", label, ts_str)
                self._agent_turn(prompt, log, image_b64=img_b64)

        else:
            self._log_write(msg_system(
                f"comando desconhecido: '{verb}'.  /ajuda lista os comandos.", "warn"))

    @work(thread=True)
    def _run_source(self, caminho: str, eh_global: bool, log: RichLog) -> None:
        """Indexa um arquivo ou URL em background."""
        from pathlib import Path as _Path
        aid = self._agent_info.get("id", self.current_agent)

        if eh_global:
            sid = "_shared"
        else:
            if self._session_id is None:
                # cria sessão automaticamente se não existir
                if self._store:
                    from datetime import datetime as _dt
                    new_id = self._store.new_session(
                        agent_id=aid,
                        title=f"sessão {_dt.now().strftime('%d/%m %H:%M')}",
                    )
                    self._session_id = new_id
                    self.call_from_thread(
                        self._log_write,
                        msg_system(f"sessão criada (id={new_id})", "info"),
                    )
            sid = str(self._session_id) if self._session_id else "_shared"

        escopo = "compartilhada" if eh_global else f"sessão {sid}"
        eh_url = caminho.startswith(("http://", "https://"))

        self.call_from_thread(
            self._log_write,
            msg_system(f"{'baixando e ' if eh_url else ''}indexando '{caminho}'…", "info"),
        )

        try:
            if eh_url:
                from knowledge.ingest_url import ingest_url
                source_id = ingest_url(url=caminho, agent_id=aid,
                                       session_id=sid, verbose=False)
            else:
                from knowledge.ingest import ingest
                source_id = ingest(filepath=caminho, agent_id=aid,
                                   session_id=sid, verbose=False)

            self.call_from_thread(
                self._log_write,
                msg_system(
                    f"{'URL' if eh_url else 'fonte'} indexada "
                    f"(id={source_id} · {escopo})", "ok"
                ),
            )
        except FileNotFoundError:
            self.call_from_thread(
                self._log_write,
                msg_system(f"arquivo não encontrado: '{caminho}'", "err"),
            )
        except (ValueError, RuntimeError) as e:
            self.call_from_thread(
                self._log_write,
                msg_system(f"erro: {e}", "err"),
            )
        except Exception as e:
            self.call_from_thread(
                self._log_write,
                msg_system(f"erro ao indexar: {e}", "err"),
            )

    def _refresh_skill_commands(self) -> None:
        """Popula COMMANDS com as skills disponíveis em skills/ dinamicamente."""
        from pathlib import Path
        # remove entradas de skill antigas para não duplicar
        global COMMANDS
        COMMANDS[:] = [(c, d) for c, d in COMMANDS if not c.startswith("/skill ")]
        skills_dir = Path("skills")
        if skills_dir.exists():
            for sk in sorted(skills_dir.glob("*.md")):
                COMMANDS.append((f"/skill {sk.stem}", f"skill: {sk.stem}"))

    def _refresh_task_commands(self) -> None:
        """Popula COMMANDS com as tasks disponíveis em tasks/ dinamicamente."""
        from pathlib import Path
        global COMMANDS
        COMMANDS[:] = [(c, d) for c, d in COMMANDS if not c.startswith("/task ")]
        tasks_dir = Path("tasks")
        if tasks_dir.exists():
            for tk in sorted(tasks_dir.glob("*.md")):
                COMMANDS.append((f"/task {tk.stem}", f"task: {tk.stem}"))

    def _refresh_agent_commands(self) -> None:
        """Popula COMMANDS com os agentes disponíveis dinamicamente."""
        global COMMANDS
        COMMANDS[:] = [(c, d) for c, d in COMMANDS if not c.startswith("/agente ")]
        try:
            for name in list_agents():
                COMMANDS.append((f"/agente {name}", f"agente: {name}"))
        except Exception:
            pass

    def _reload_tools(self, log: RichLog) -> None:
        """Recarrega tools do disco e atualiza self._tools / self._schema."""
        new_tools = load_tools()
        filtered  = filter_tools(new_tools, self._agent_info.get("allowed_tools"))
        filtered  = filter_unsafe(filtered, self.safe_mode)
        if self.perfil == PERFIL_LOCAL:
            filtered = filter_local_tools(filtered, self._agent_info)
        if self.perfil == PERFIL_NUVEM:
            filtered.pop("secondary_model", None)
        self._tools  = filtered
        self._schema = tools_schema(filtered)
        # reinjeta tools MCP (do que já estiver conectado) pra não perdê-las no reload
        if self._mcp_manager is not None:
            self._refresh_mcp_tools()

    def _refresh_mcp_tools(self) -> None:
        """
        Reinjeta em self._tools/self._schema as tools MCP atualmente
        conectadas, filtradas pelo allowed_mcp_servers do agente ativo.
        Não conecta nem desconecta nada — só reflete o estado atual do
        manager. Usada após load_tools()/troca de agente e ao final da
        (re)conexão em background (_mcp_connect_for_agent).
        """
        if self._mcp_manager is None:
            return
        self._tools.update(filter_mcp_tools(
            self._mcp_manager.all_tools(),
            self._agent_info.get("allowed_mcp_servers"),
        ))
        self._schema = tools_schema(self._tools)
        _mcp_admin_tools = ("mcp_add_server", "mcp_list_servers", "mcp_remove_server")
        for tn in _mcp_admin_tools:
            if tn in self._tools:
                self._tools[tn]["fn"].__globals__["_manager"] = self._mcp_manager

    # ── workers ───────────────────────────────────────────────────────────────

    @work(thread=True, exclusive=True, group="mcp_connect")
    def _mcp_connect_for_agent(self, agent_info: dict) -> None:
        """
        (Re)conecta em background só os servidores MCP do escopo do agente
        informado — equivalente ao _connect_agent_mcp() do cli.py.

        allowed_mcp_servers == []    → não conecta nada (agente sem MCP no
                                        escopo — não enche o contexto do
                                        orquestrador com tools que ele nunca
                                        vai chamar)
        allowed_mcp_servers == None  → conecta todos (retrocompat.)
        allowed_mcp_servers == [...] → conecta só os listados

        Desconecta tudo antes de reconectar no escopo do novo agente, para
        que uma troca de agente (via /agente, modal ou branch de sessão)
        limpe as tools MCP do agente anterior — mesmo comportamento do
        cli.py. `exclusive=True` cancela uma reconexão anterior ainda em
        andamento se o usuário trocar de agente de novo rapidamente.

        Roda em thread separada (não no loop asyncio do Textual) porque
        SyncMCPClient usa loop.run_until_complete() internamente — o que
        falha se já houver um loop rodando na thread corrente (Python 3.10+).
        """
        if self._mcp_manager is None:
            return

        allowed = agent_info.get("allowed_mcp_servers")  # [] | None | [...]

        self._mcp_manager.disconnect_all()

        if allowed is not None and len(allowed) == 0:
            # agente sem MCP no escopo — não conecta nada
            self._refresh_mcp_tools()
            self.call_from_thread(
                self._log_write,
                msg_system("MCP: nenhum servidor no escopo deste agente", "info"),
            )
            return

        mcp_results = (
            self._mcp_manager.connect_all() if allowed is None
            else self._mcp_manager.connect_servers(allowed)
        )

        self._refresh_mcp_tools()

        if not mcp_results:
            return

        ok_count   = sum(1 for v in mcp_results.values() if v)
        fail_count = len(mcp_results) - ok_count

        if ok_count:
            self.call_from_thread(
                self._log_write,
                msg_system(f"MCP: {ok_count} servidor(es) conectado(s)", "ok"),
            )

        if fail_count:
            failed_names = [k for k, v in mcp_results.items() if not v]
            self.call_from_thread(
                self._log_write,
                msg_system(
                    f"MCP: {fail_count} servidor(es) não conectaram: {failed_names}", "warn"
                ),
            )

    def _modal_confirm_tool(self, tool_name: str, tool_code: str) -> bool:
        """
        Abre ToolConfirmModal na thread principal e bloqueia o worker até
        o usuário escolher. Retorna True se aprovado (sim ou auto).
        auto também registra trust_tool_creation para o resto da sessão.

        Rechecado a cada chamada (não decidido uma vez só no início do
        turno) — se o usuário escolher "auto" no meio de uma tarefa que
        cria mais de uma tool, a segunda chamada já não pergunta de novo.
        """
        if getattr(self, "_trust_tool_creation", False):
            return True

        import threading
        event  = threading.Event()
        result = [False]

        def on_result(choice: str | None) -> None:
            if choice == "auto":
                self._trust_tool_creation = True
            result[0] = choice in ("sim", "auto")
            event.set()

        self.call_from_thread(
            lambda: self.push_screen(
                ToolConfirmModal(tool_name, tool_code), on_result
            )
        )
        event.wait()
        return result[0]

    def _modal_confirm_path(self, raw_path: str, need_write: bool) -> bool:
        """
        Abre WorkspaceModal na thread principal e bloqueia o worker até
        o usuário escolher. Retorna True se aprovado (sim ou sempre).
        sempre persiste o grant via workspace.add_grant.
        """
        import threading
        event  = threading.Event()
        result = [False]

        def on_result(choice: str | None) -> None:
            if choice == "sempre":
                from pathlib import Path as _Path
                from workspace import get_workspace as _gws
                target = _Path(raw_path).expanduser()
                resolved = target.resolve() if target.exists() else target
                _gws().add_grant(resolved, write=need_write)
                result[0] = True
            elif choice == "sim":
                result[0] = True
            else:
                result[0] = False
            event.set()

        self.call_from_thread(
            lambda: self.push_screen(
                WorkspaceModal(raw_path, need_write), on_result
            )
        )
        event.wait()
        return result[0]

    def _modal_ask_user(self, pergunta: str, opcoes: list[str] | None = None) -> str:
        """
        Abre AskUserModal na thread principal e bloqueia o worker até o
        usuário responder. Usado por tools INTERACTIVE (ex:
        entrevista_interativa) via on_ask_user injetado no run_agent.
        """
        import threading
        event  = threading.Event()
        result = [""]

        def on_result(resposta: str | None) -> None:
            result[0] = resposta or ""
            event.set()

        self.call_from_thread(
            lambda: self.push_screen(
                AskUserModal(pergunta, opcoes), on_result
            )
        )
        event.wait()
        return result[0]

    @work(thread=True)
    def _build_turn(self, process, user_text: str, log: RichLog) -> None:
        """Executa um processo nativo do build dentro da TUI."""
        from board import BoardStore
        from multitask.flow import build_board, load_flow
        from multitask.runner import run_board

        self.call_from_thread(self._set_thinking, True)
        try:
            flow = load_flow(process.flow)
            board = build_board(
                flow, objetivo=user_text, perfil=self.perfil,
            )
        except Exception as exc:
            self.call_from_thread(self._set_thinking, False)
            self.call_from_thread(
                log.write,
                msg_system(f"build: não foi possível montar o plano: {exc}", "err"),
            )
            return

        self.call_from_thread(
            log.write,
            msg_system(
                f"processo: {process.titulo}  ·  {len(board.tasks())} tasks  "
                f"·  run {board.id}",
                "info",
            ),
        )
        for phase in board.fases:
            self.call_from_thread(
                log.write,
                msg_system(
                    f"  {phase.nome}: "
                    + ", ".join(t.titulo for t in phase.tasks),
                    "info",
                ),
            )

        store = BoardStore()
        try:
            store.create(board)
        except Exception:
            store.save(board)

        def on_step(step: int, label: str, content: str, status: str) -> None:
            if status in ("tool", "error", "parse_error"):
                self.call_from_thread(
                    log.write, msg_tool(label, content, step)
                )

        def on_model_start(step: int) -> None:
            self.call_from_thread(self._set_thinking, True)

        def on_model_end(step: int) -> None:
            self.call_from_thread(self._set_thinking, False)

        def on_limit(step: int, t_in: int, t_out: int) -> None:
            self.call_from_thread(
                log.write,
                msg_system("⚠ limite de steps da task atingido.", "warn"),
            )

        def on_error(kind: str, message: str) -> None:
            self.call_from_thread(
                log.write,
                msg_system(f"build: erro de {kind}: {message}", "err"),
            )

        def on_event(event: dict) -> None:
            tipo = event.get("tipo")
            if tipo == "fase_iniciada":
                self.call_from_thread(
                    log.write,
                    msg_system(f"fase › {event.get('fase', '')}", "info"),
                )
            elif tipo == "task_iniciada":
                self.call_from_thread(
                    log.write,
                    msg_system(
                        f"task {event.get('indice')}/{event.get('total')}  "
                        f"{event.get('titulo', '')}",
                        "info",
                    ),
                )
            elif tipo == "task_concluida":
                self.call_from_thread(
                    log.write,
                    msg_system(
                        f"✓ {event.get('titulo', '')}  "
                        f"{str(event.get('resumo') or '')[:90]}",
                        "ok",
                    ),
                )
            elif tipo == "task_falhou":
                self.call_from_thread(
                    log.write,
                    msg_system(
                        f"✗ {event.get('titulo', '')}  "
                        f"{str(event.get('erro') or '')[:100]}",
                        "err",
                    ),
                )
            elif tipo == "fase_revisada":
                self.call_from_thread(
                    log.write,
                    msg_system(
                        f"revisão da fase {event.get('fase', '')}: "
                        f"{str(event.get('resumo') or '')[:90]}",
                        "info",
                    ),
                )
            elif tipo == "fase_revisao_falhou":
                self.call_from_thread(
                    log.write,
                    msg_system(
                        f"revisão falhou em {event.get('fase', '')}", "warn"
                    ),
                )

        callbacks = {
            "on_step": on_step,
            "on_model_start": on_model_start,
            "on_model_end": on_model_end,
            "on_limit": on_limit,
            "on_error": on_error,
            "on_confirm_tool": self._modal_confirm_tool,
            "on_confirm_path": self._modal_confirm_path,
            "on_ask_user": self._modal_ask_user,
        }

        import threading
        cancel = threading.Event()
        self._subagent_cancel = cancel
        try:
            result = run_board(
                board, self._tools, self._schema, self._agent_info,
                store=store,
                model="" if self._model_client is not None else self.current_model,
                model_client=self._model_client,
                session_id=(
                    str(self._session_id) if self._session_id else None
                ),
                max_steps_per_task=max_steps_padrao(self.perfil),
                mcp_manager=self._mcp_manager,
                callbacks=callbacks,
                on_event=on_event,
                profile=self.perfil,
                revisar_fases=(self.perfil == PERFIL_NUVEM),
                cancel_event=cancel,
            )
        except Exception as exc:
            self._subagent_cancel = None
            self.call_from_thread(self._set_thinking, False)
            self.call_from_thread(
                log.write,
                msg_system(f"build: execução falhou: {exc}", "err"),
            )
            return
        self._subagent_cancel = None

        self.tok_in += result.tokens_in
        self.tok_out += result.tokens_out
        self.call_from_thread(self._set_thinking, False)
        self.call_from_thread(
            self.query_one("#info-panel", InfoPanel).update_state,
            tok_in=result.tokens_in,
            tok_out=result.tokens_out,
            steps=len(result.tasks_ok) + len(result.tasks_fail),
        )
        self.call_from_thread(
            self.query_one("#top-bar", TopBar).update_state,
            tok_in=result.tokens_in,
            tok_out=result.tokens_out,
        )
        status_style = "ok" if result.ok else "err"
        self.call_from_thread(
            log.write,
            msg_system(
                f"build {result.status} · "
                f"{len(result.tasks_ok)}/{len(board.tasks())} tasks · "
                f"↑{result.tokens_in} ↓{result.tokens_out}",
                status_style,
            ),
        )
        self.call_from_thread(log.write, Text(result.message))
        self.call_from_thread(log.write, msg_sep())

        ts_str = datetime.now().strftime("%a %H:%M")
        self._history.append({
            "role": "agent", "content": result.message, "ts": ts_str,
        })
        if self._session_id is not None and self._store is not None:
            self._store.append_turn(
                self._session_id, "agent", result.message, ts_str
            )

    @work(thread=True)
    def _agent_turn(self, user_text: str, log: RichLog, max_steps: int = 6, image_b64: str | None = None) -> None:
        """Worker real: chama run_agent com callbacks thread-safe."""
        self.call_from_thread(self._set_thinking, True)

        # zera contador do secundario para este turno
        try:
            import token_tracker
            token_tracker.reset()
        except Exception:
            pass

        # ── callbacks de segurança ────────────────────────────────────────────
        # _modal_confirm_tool já checa self._trust_tool_creation internamente
        # a cada chamada — não decide aqui pra não perder um "auto" escolhido
        # no meio da mesma tarefa (duas criações de tool no mesmo turno).
        _confirm_tool = self._modal_confirm_tool
        _confirm_path = self._modal_confirm_path

        # ── callbacks injetados no run_agent ──────────────────────────────────

        def on_step(step: int, label: str, content: str, status: str) -> None:
            if status in ("tool", "error", "parse_error"):
                # secondary_model: extrai skill= e mostra preview do prompt
                if label == "secondary_model" and "skill=" in content:
                    import re as _re
                    m = _re.search(r'skill=["\']?([^\s"\'},]+)', content)
                    skill_tag = f"  [skill: {m.group(1)}]" if m else ""
                    prompt_preview = content[:80].replace("\n", " ")
                    display_label = f"secondary_model{skill_tag}"
                    self.call_from_thread(log.write, msg_tool(display_label, prompt_preview, step))
                else:
                    self.call_from_thread(log.write, msg_tool(label, content, step))

        def on_done(message: str, steps: int, t_in: int, t_out: int) -> None:
            self.tok_in  += t_in
            self.tok_out += t_out
            self.call_from_thread(self._set_thinking, False)
            self.call_from_thread(
                log.write,
                msg_agent(self.current_agent, message, t_in, t_out),
            )
            self.call_from_thread(log.write, msg_sep())
            self.call_from_thread(log.write, Text())
            self.call_from_thread(
                self.query_one("#info-panel", InfoPanel).update_state,
                tok_in=t_in, tok_out=t_out, steps=steps,
            )
            self.call_from_thread(
                self.query_one("#top-bar", TopBar).update_state,
                tok_in=t_in, tok_out=t_out,
            )
            ts_str = datetime.now().strftime("%a %H:%M")
            self._history.append({"role": "agent", "content": message, "ts": ts_str})
            if self._session_id is not None:
                self._store.append_turn(self._session_id, "agent", message, ts_str)

        def on_limit(steps: int, t_in: int, t_out: int) -> None:
            self.tok_in  += t_in
            self.tok_out += t_out
            self.call_from_thread(self._set_thinking, False)
            self.call_from_thread(
                self.query_one("#info-panel", InfoPanel).update_state,
                tok_in=t_in, tok_out=t_out, steps=steps,
            )
            self.call_from_thread(
                self.query_one("#top-bar", TopBar).update_state,
                tok_in=t_in, tok_out=t_out,
            )
            self.call_from_thread(
                log.write,
                msg_system("⚠ limite de steps atingido sem conclusão.", "warn"),
            )
            self.call_from_thread(log.write, msg_sep())

        def on_error(kind: str, message: str) -> None:
            self.call_from_thread(self._set_thinking, False)
            label = "conexão" if kind == "connection" else "parse"
            self.call_from_thread(
                log.write,
                msg_system(f"erro de {label}: {message}", "err"),
            )

        # ── contexto: exclui o turno atual (já passado via user_text) ─────────
        context = self._history[:-1] if self._history else []

        result: AgentResult = run_agent(
            user_text,
            self._tools,
            self._schema,
            "" if self._model_client is not None else self.current_model,
            self._agent_info,
            history=context,
            image_b64=image_b64,
            session_id=str(self._session_id) if self._session_id else None,
            mcp_manager=self._mcp_manager,
            model_client=self._model_client,
            profile=self.perfil,
            on_step=on_step,
            on_done=on_done,
            on_limit=on_limit,
            on_error=on_error,
            max_steps=max_steps,
            on_confirm_tool=_confirm_tool,
            on_confirm_path=_confirm_path,
            on_ask_user=self._modal_ask_user,
        )

        # le tokens acumulados do modelo secundario neste turno
        try:
            import token_tracker
            t2_in, t2_out = token_tracker.get()
            if t2_in or t2_out:
                self.call_from_thread(
                    self.query_one("#info-panel", InfoPanel).update_state,
                    tok2_in=t2_in, tok2_out=t2_out,
                )
        except Exception:
            pass

        # reload de tools se o agente criou uma nova durante o turno
        if result.status == "done":
            self._refresh_task_commands()
            self._refresh_agent_commands()
            self._refresh_skill_commands()
            new_tools = load_tools()
            filtered  = filter_tools(new_tools, self._agent_info.get("allowed_tools"))
            filtered  = filter_unsafe(filtered, self.safe_mode)
            if self.perfil == PERFIL_LOCAL:
                filtered = filter_local_tools(filtered, self._agent_info)
            changed = set(filtered) != {
                k for k in self._tools
                if not (k.startswith("mcp_") and "__" in k)
            }
            self._tools  = filtered
            self._schema = tools_schema(filtered)
            # reinjeta tools MCP (do que já estiver conectado) para não
            # perdê-las no reload automático — não conecta nada novo aqui
            if self._mcp_manager is not None:
                self._refresh_mcp_tools()
            if changed:
                self.call_from_thread(
                    log.write,
                    msg_system(f"{len(filtered)} tools ativas (recarregadas)", "ok"),
                )

        elif result.status == "needs_tool":
            p     = result.proposal or {}
            nome  = p.get("nome", "?")
            desc  = p.get("descricao", "?")
            params = ", ".join(
                f"{x['nome']} ({x.get('tipo','str')})"
                for x in p.get("parametros", [])
            ) or "nenhum"
            t = Text()
            t.append("\n  ⚡ auto tool — proposta\n", style=f"bold {P['gold']}")
            t.append(f"  nome:   {nome}\n",           style=P["text"])
            t.append(f"  o que:  {desc}\n",           style=P["silver"])
            t.append(f"  params: {params}\n",         style=P["silver"])
            t.append(
                "\n  responda 'criar tool' para confirmar.\n",
                style=f"dim {P['muted']}",
            )
            self.call_from_thread(self._set_thinking, False)
            self.call_from_thread(log.write, t)
            self.call_from_thread(log.write, msg_sep())

    def _set_thinking(self, active: bool) -> None:
        w = self.query_one("#thinking")
        if active: w.add_class("active")
        else:      w.remove_class("active")

    # ── actions ───────────────────────────────────────────────────────────────

    def action_toggle_select(self) -> None:
        """Abre modal de cópia com o conteúdo do chat."""
        self.push_screen(CopyModal(list(self._log_lines)))

    def action_edit_pill(self) -> None:
        """Ctrl+E — abre o editor do paste pill sem precisar clicar nele."""
        if self._paste_pill is not None:
            self._open_paste_editor(self._paste_pill)

    def action_quit(self) -> None:
        if self._mcp_manager is not None:
            self._mcp_manager.disconnect_all()
        self.exit()

    def on_unmount(self) -> None:
        """
        Rede de segurança: roda no desmonte da app (Textual chama isso ao
        sair, inclusive em caminhos de saída que não passam por
        action_quit — ex.: um crash não tratado durante a sessão). Sem
        isso, subprocessos MCP e a _read_loop() ficam pendentes quando o
        event loop fecha, gerando os warnings de "Event loop is closed" /
        "Task was destroyed but it is pending!" no encerramento — o mesmo
        problema corrigido no cli.py via atexit. disconnect_all() é seguro
        chamar de novo mesmo se action_quit já rodou (_disconnect_entry só
        age se entry.client não for None).
        """
        if self._mcp_manager is not None:
            self._mcp_manager.disconnect_all()
    def action_clear_chat(self)  -> None: self.query_one("#chat-log", RichLog).clear()
    def action_focus_input(self) -> None: self.query_one("#input-box", CielInput).focus()

    def action_new_session(self) -> None:
        self._cmd("/novo", self.query_one("#chat-log", RichLog))

    def action_save_session(self) -> None:
        self._cmd("/history salvar", self.query_one("#chat-log", RichLog))

    def action_toggle_sidebar(self) -> None:
        sb = self.query_one("#sidebar", Sidebar)
        if self._sidebar_pinned is None:
            # primeira vez: fixa no estado oposto ao atual
            self._sidebar_pinned = not sb.display
        else:
            # alterna; se chegou ao estado original do auto, volta ao auto
            self._sidebar_pinned = not self._sidebar_pinned
        sb.display = self._sidebar_pinned

    # F1–F4: dispara os modais diretamente pelo teclado
    def action_cmd_tool(self)   -> None: self._open_tool_modal()
    def action_cmd_task(self)   -> None: self._open_task_modal()
    def action_cmd_skill(self)  -> None: self._open_skill_modal()
    def action_cmd_agente(self) -> None: self._open_agent_modal()

    def action_focus_slash(self) -> None:
        """/ foca o input e pré-digita /"""
        inp = self.query_one("#input-box", CielInput)
        inp.focus()
        if not inp.value.startswith("/"):
            inp.value = "/"
            inp.cursor_position = len(inp.value)

    def action_cycle_focus(self) -> None:
        """Tab circula pelos painéis visíveis."""
        sb = self.query_one("#sidebar",    Sidebar)
        ip = self.query_one("#info-panel", InfoPanel)
        inp = self.query_one("#input-box", CielInput)

        # monta lista dos alvos visíveis
        targets = [inp]
        if sb.display:
            targets.append(self.query_one("#sessions-table", DataTable))
        if ip.display:
            targets.append(ip)

        # encontra posição atual e avança
        focused = self.focused
        try:
            idx = targets.index(focused)
        except ValueError:
            idx = -1
        next_widget = targets[(idx + 1) % len(targets)]
        next_widget.focus()


if __name__ == "__main__":
    CielTUI().run()