"""
llm/runtime.py — detecção do runtime local (Ollama) e fallback para nuvem.

Por que este módulo existe
--------------------------
A CLI tratava o Ollama como dependência bloqueante: sem ele, `sys.exit(1)`.
Isso deixava o Ciel inutilizável para quem já tem um provider de nuvem
configurado (`/connect`) e tornava obrigatório reiniciar o processo depois de
subir o Ollama manualmente.

Aqui ficam as decisões, sem Rich/Textual/print:

  * `probe_ollama()`   → o serviço responde? quais modelos tem?
  * `start_ollama()`   → tenta subir `ollama serve` e espera o /api/tags
  * `resolve_profile()`→ perfil efetivo da sessão: local, nuvem ou fallback
  * `refresh_profile()`→ reavaliação leve, para reconhecer o Ollama que
                          voltou (ou caiu) sem reiniciar o Ciel

O fallback usa, nesta ordem:
  1. o provider ativo do `ciel_config.json` (o que `/model` ativa);
  2. um provider já conectado em `~/.ciel/secrets.json` (o que `/connect` salva),
     priorizando NVIDIA Build / OpenRouter / Groq e modelos gratuitos
     recomendados (nemotron, GLM, deepseek, qwen);
  3. nada — devolve `needs_setup=True` com instruções.

Nenhuma chave é impressa ou devolvida fora do `ModelSpec` (que já tem
`api_key` com `repr=False`).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import requests

from llm.client import (
    DEFAULT_OLLAMA_BASE,
    BaseClient,
)
from llm.roles import (
    PERFIL_LOCAL,
    PERFIL_NUVEM,
    ModelSpec,
    RoleConfig,
    list_configured_specs,
    load_roles,
    normalize_perfil,
    read_config,
    secondary_spec,
)

PROBE_TIMEOUT   = 1.2      # segundos — check rápido, não deve travar o startup
PROBE_TTL       = 5.0      # cache curto para não martelar o Ollama a cada turno
AUTOSTART_WAIT  = 10.0     # tempo máximo esperando o `ollama serve` subir
_LOCAL_HOSTS    = {"localhost", "127.0.0.1", "0.0.0.0", "::1", ""}

# providers recomendados para o fallback (ordem importa)
_RECOMMENDED_PROVIDERS = ("nvidia", "openrouter", "groq", "9router")
_RECOMMENDED_MODELS    = ("nemotron", "glm", "deepseek", "qwen", "llama")

# `trust_env=False`: proxy do sistema não intercepta localhost. Esse era um
# jeito silencioso de o Ollama parecer fora do ar mesmo rodando.
_session = requests.Session()
_session.trust_env = False

# base_url normalizada -> (timestamp, OllamaStatus)
_PROBE_CACHE: dict[str, tuple[float, "OllamaStatus"]] = {}
# (base_url, modelo) -> (timestamp, ModelHealth)
_HEALTH_CACHE: dict[tuple[str, str], tuple[float, "ModelHealth"]] = {}


# ── status do Ollama ──────────────────────────────────────────────────────

@dataclass(frozen=True)
class OllamaStatus:
    """Resultado de uma sondagem do Ollama."""

    running: bool
    models: tuple[str, ...] = ()
    # modelos cujo `remote_host`/`remote_model` aparece no /api/tags
    remote_models: tuple[str, ...] = ()
    base_url: str = DEFAULT_OLLAMA_BASE
    error: str = ""
    checked_at: float = 0.0

    def has_model(self, model: str) -> bool:
        return model_available(model, self.models)

    def is_remote(self, model: str) -> bool:
        wanted = _norm_model(model)
        return any(_norm_model(item) == wanted for item in self.remote_models)

    @property
    def local_models(self) -> tuple[str, ...]:
        """Modelos que rodam de fato nesta máquina (sem os `:cloud`)."""
        return tuple(
            item for item in self.models if not self.is_remote(item)
        )

    @property
    def summary(self) -> str:
        if not self.running:
            return f"offline em {self.base_url}"
        return f"online em {self.base_url} ({len(self.models)} modelo(s))"


@dataclass(frozen=True)
class ModelHealth:
    """Resultado de uma chamada mínima ao modelo (não só ao serviço)."""

    ok: bool
    status_code: int = 0
    detail: str = ""
    kind: str = ""   # ok | http | connection | timeout

    @property
    def label(self) -> str:
        if self.ok:
            return "ok"
        if self.status_code:
            return f"HTTP {self.status_code}"
        return self.kind or "falhou"


@dataclass(frozen=True)
class ProfileResolution:
    """Perfil efetivo de uma sessão, já com papéis e cliente prontos."""

    perfil: str
    roles: RoleConfig | None = None
    spec: ModelSpec | None = None
    client: BaseClient | None = field(default=None, repr=False)
    label: str = ""
    local_model: str = ""
    mode: str = "local"       # local | cloud | fallback | local-missing | cloud-missing
    reason: str = "ok"        # ok | ollama_down | model_missing | model_unavailable | cloud_not_configured
    ollama: OllamaStatus | None = None
    health: ModelHealth | None = None
    notices: tuple[str, ...] = ()
    autostarted: bool = False

    @property
    def needs_setup(self) -> bool:
        return self.mode in ("local-missing", "cloud-missing")

    @property
    def ok(self) -> bool:
        return not self.needs_setup

    @property
    def is_cloud(self) -> bool:
        return self.perfil == PERFIL_NUVEM

    @property
    def setup_title(self) -> str:
        if self.mode == "cloud-missing":
            return "perfil nuvem sem provedor"
        if self.reason == "model_unavailable":
            return "modelo local recusou a chamada"
        if self.reason in ("model_missing", "ollama_down"):
            return "modelo local indisponível"
        return "sem Ollama e sem nuvem"


# ── nomes de modelo ───────────────────────────────────────────────────────

def _norm_model(name: str) -> str:
    return (name or "").strip().lower()


def model_available(requested: str, available) -> bool:
    """
    `True` só quando o Ollama realmente conseguiria carregar `requested`.

    A regra antiga aceitava qualquer tag do mesmo nome-base, então
    `gemma4:cloud` "existia" quando só havia `gemma4:e2b-it-qat` — o startup
    passava e a chamada falhava depois. Aqui o tag explícito precisa bater;
    sem tag, vale o `:latest` implícito do Ollama.
    """
    req = _norm_model(requested)
    if not req:
        return False

    names = tuple(_norm_model(item) for item in (available or ()) if item)
    if req in names:
        return True

    if req.endswith(":latest"):
        return req[: -len(":latest")] in names
    if ":" not in req:
        return f"{req}:latest" in names
    return False


def suggest_models(requested: str, available, limit: int = 6) -> tuple[str, ...]:
    """Modelos instalados da mesma família (só para a mensagem de ajuda)."""
    base = _norm_model(requested).split(":", 1)[0]
    if not base:
        return ()
    matches = [item for item in (available or ()) if _norm_model(item).split(":", 1)[0] == base]
    return tuple(matches[:limit])


# ── URL do Ollama ─────────────────────────────────────────────────────────

def normalize_ollama_base(base_url: str | None) -> str:
    """Aceita `http://host:11434`, `.../api/chat`, `.../api/tags` ou `.../v1`."""
    base = (base_url or DEFAULT_OLLAMA_BASE).strip().rstrip("/")
    for suffix in ("/api/chat", "/api/tags", "/api", "/v1"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
            break
    return base or DEFAULT_OLLAMA_BASE


def ollama_base_from_config(cfg: dict | None = None, env: dict | None = None) -> str:
    """Resolve a URL do Ollama: config → CIEL_OLLAMA_URL → default."""
    env = os.environ if env is None else env
    cfg = cfg or {}
    return normalize_ollama_base(
        cfg.get("ollama_url") or env.get("CIEL_OLLAMA_URL") or DEFAULT_OLLAMA_BASE
    )


def _candidate_bases(base_url: str) -> tuple[str, ...]:
    """Tenta localhost e 127.0.0.1 — alguns setups resolvem só um dos dois."""
    base = normalize_ollama_base(base_url)
    try:
        host = (urlparse(base).hostname or "").lower()
    except Exception:
        host = ""

    candidates = [base]
    if host == "localhost":
        candidates.append(base.replace("localhost", "127.0.0.1", 1))
    elif host == "127.0.0.1":
        candidates.append(base.replace("127.0.0.1", "localhost", 1))
    return tuple(dict.fromkeys(candidates))


def _is_local_base(base_url: str) -> bool:
    try:
        return (urlparse(normalize_ollama_base(base_url)).hostname or "").lower() in _LOCAL_HOSTS
    except Exception:
        return False


# ── sondagem ──────────────────────────────────────────────────────────────

def _fetch_tags(base_url: str, timeout: float) -> OllamaStatus:
    url = f"{normalize_ollama_base(base_url)}/api/tags"
    # localhost: sem proxy do sistema; host remoto: respeita o ambiente
    http = _session if _is_local_base(base_url) else requests
    resp = http.get(url, timeout=timeout, headers={"Accept": "application/json"})
    resp.raise_for_status()
    data = resp.json()

    models: list[str] = []
    remote: list[str] = []
    entries: list[tuple[int, str]] = []
    for item in (data.get("models") or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("model") or "").strip()
        if not name:
            continue
        entries.append((int(item.get("size") or 0), name))
        # Ollama marca modelos que executam em ollama.com com remote_host.
        if item.get("remote_host") or item.get("remote_model"):
            remote.append(name)

    # menor primeiro: o /model local e a escolha automática do perfil local
    # tendem a usar o modelo mais leve (menos RAM e menos tempo de load).
    entries.sort(key=lambda pair: (pair[0] <= 0, pair[0], pair[1].lower()))
    models = [name for _, name in entries]

    return OllamaStatus(
        running=True,
        models=tuple(models),
        remote_models=tuple(remote),
        base_url=normalize_ollama_base(base_url),
        checked_at=time.monotonic(),
    )


def probe_ollama(
    base_url: str | None = None,
    *,
    timeout: float = PROBE_TIMEOUT,
    ttl: float = 0.0,
    force: bool = False,
) -> OllamaStatus:
    """
    Pergunta `/api/tags` com timeout curto.

    `ttl > 0` reaproveita o último resultado por alguns segundos. `force=True`
    ignora o cache (usado depois de tentar subir o serviço e em `/model`).
    """
    base = normalize_ollama_base(base_url)
    now = time.monotonic()

    if not force and ttl > 0:
        cached = _PROBE_CACHE.get(base)
        if cached is not None and now - cached[0] <= ttl:
            return cached[1]

    last_error = ""
    for candidate in _candidate_bases(base):
        try:
            status = _fetch_tags(candidate, timeout)
            status = OllamaStatus(
                running=True,
                models=status.models,
                remote_models=status.remote_models,
                base_url=base,
                checked_at=now,
            )
            _PROBE_CACHE[base] = (now, status)
            return status
        except requests.Timeout:
            last_error = "timeout"
        except requests.ConnectionError:
            last_error = "connection refused"
        except Exception as exc:  # JSON inválido, HTTP 4xx/5xx…
            last_error = str(exc)[:160]

    status = OllamaStatus(
        running=False,
        base_url=base,
        error=last_error,
        checked_at=now,
    )
    _PROBE_CACHE[base] = (now, status)
    return status


def probe_model_health(
    base_url: str | None,
    model: str,
    *,
    timeout: float = 10.0,
    ttl: float = 60.0,
    force: bool = False,
) -> ModelHealth:
    """
    Verifica se o **modelo** responde, não só se o serviço está de pé.

    Isso pega o caso do `gemma4:cloud`: ele aparece no `/api/tags`, mas o
    Ollama devolve HTTP 402 (modelo remoto pago/expirado) na chamada. Sem
    essa prova, o Ciel achava que o local estava saudável e só descobria no
    primeiro turno.

    Faz uma chamada mínima (`num_predict=1`) e nunca levanta.
    """
    base = normalize_ollama_base(base_url)
    wanted = _norm_model(model)
    key = (base, wanted)
    now = time.monotonic()

    if not force and ttl > 0:
        cached = _HEALTH_CACHE.get(key)
        if cached is not None and now - cached[0] <= ttl:
            return cached[1]

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "stream": False,
        "options": {"num_predict": 1},
    }
    http = _session if _is_local_base(base) else requests

    try:
        resp = http.post(f"{base}/api/chat", json=payload, timeout=timeout)
    except requests.Timeout:
        health = ModelHealth(ok=False, detail="timeout", kind="timeout")
    except requests.RequestException as exc:
        health = ModelHealth(
            ok=False,
            detail=str(exc)[:300],
            kind="connection",
        )
    else:
        if resp.status_code == 200:
            health = ModelHealth(ok=True, status_code=200, kind="ok")
        else:
            detail = ""
            try:
                detail = (resp.text or "").strip()
                data = resp.json()
                if isinstance(data, dict):
                    detail = str(data.get("error") or detail)
            except Exception:
                pass
            health = ModelHealth(
                ok=False,
                status_code=resp.status_code,
                detail=(detail or resp.reason or "")[:400],
                kind="http",
            )

    _HEALTH_CACHE[key] = (now, health)
    return health


def warm_up_local_model(
    base_url: str | None,
    model: str,
    *,
    timeout: float = 600.0,
    num_ctx: int = 12288,
    keep_alive: str = "30m",
) -> bool:
    """
    Carrega o modelo local em segundo plano, sem gerar resposta útil.

    O primeiro `chat` do Ollama inclui o load do modelo na RAM. Aquecer antes
    (na troca para o perfil local) tira esse custo do primeiro turno. Usa o
    mesmo `num_ctx` de degrau do agent_loop (12288) para o Ollama não recarregar
    quando a primeira mensagem chegar.
    """
    base = normalize_ollama_base(base_url)
    if not _is_local_base(base) or not model:
        return False

    payload = {
        "model": model,
        "prompt": "ok",
        "stream": False,
        "keep_alive": keep_alive,
        "options": {"num_ctx": int(num_ctx), "num_predict": 1},
    }
    try:
        resp = _session.post(f"{base}/api/generate", json=payload, timeout=timeout)
        return resp.status_code == 200
    except requests.RequestException:
        return False


def clear_probe_cache() -> None:
    """Invalida o cache de sondagem (usado por testes e por `/model`)."""
    _PROBE_CACHE.clear()
    _HEALTH_CACHE.clear()


# ── subir o Ollama ────────────────────────────────────────────────────────

def _ollama_executable() -> str:
    """PATH primeiro; depois os caminhos usuais de instalação."""
    found = shutil.which("ollama")
    if found:
        return found

    candidates: list[Path] = []
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            candidates.append(Path(local) / "Programs" / "Ollama" / "ollama.exe")
        for var in ("ProgramFiles", "ProgramFiles(x86)"):
            root = os.environ.get(var)
            if root:
                candidates.append(Path(root) / "Ollama" / "ollama.exe")
    else:
        candidates.extend([
            Path("/usr/local/bin/ollama"),
            Path("/usr/bin/ollama"),
            Path.home() / ".local" / "bin" / "ollama",
        ])

    for path in candidates:
        try:
            if path.is_file():
                return str(path)
        except OSError:
            continue
    return ""


def start_ollama(
    base_url: str | None = None,
    *,
    wait: float = AUTOSTART_WAIT,
    timeout: float = PROBE_TIMEOUT,
) -> OllamaStatus:
    """
    Tenta subir `ollama serve` em background e espera ficar acessível.

    Nunca levanta: devolve o último `OllamaStatus`. Só age quando a URL é
    local — para um Ollama em outra máquina, quem administra é o host.
    """
    base = normalize_ollama_base(base_url)
    status = probe_ollama(base, timeout=timeout, force=True)
    if status.running:
        return status

    if not _is_local_base(base):
        return OllamaStatus(
            running=False,
            base_url=base,
            error="URL do Ollama não é local; não é possível iniciar automaticamente",
        )

    executable = _ollama_executable()
    if not executable:
        return OllamaStatus(
            running=False,
            base_url=base,
            error="ollama não encontrado no PATH",
        )

    parsed = urlparse(base)
    host = parsed.hostname or "127.0.0.1"
    if host in ("localhost", "::1", "0.0.0.0"):
        host = "127.0.0.1"
    port = parsed.port or 11434

    env = os.environ.copy()
    # o filho precisa escutar exatamente na URL que estamos sondando; um
    # OLLAMA_HOST herdado de outra sessão apontaria para outra porta.
    env["OLLAMA_HOST"] = f"{host}:{port}"

    popen_kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
        "close_fds": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True

    try:
        subprocess.Popen([executable, "serve"], **popen_kwargs)
    except (OSError, ValueError) as exc:
        return OllamaStatus(
            running=False,
            base_url=base,
            error=f"falha ao iniciar ollama serve: {exc}",
        )

    deadline = time.monotonic() + max(0.0, float(wait))
    sleep_for = 0.4
    while time.monotonic() < deadline:
        time.sleep(sleep_for)
        status = probe_ollama(base, timeout=timeout, force=True)
        if status.running:
            return status
        sleep_for = min(sleep_for * 1.4, 1.5)

    return OllamaStatus(
        running=False,
        base_url=base,
        error=f"ollama serve não respondeu em {wait:.0f}s",
    )


# ── escolha do provider de nuvem ──────────────────────────────────────────

def pick_cloud_spec(specs: list[ModelSpec]) -> ModelSpec | None:
    """Escolhe o provider mais adequado para o fallback."""
    if not specs:
        return None

    specs = [spec for spec in specs if not spec.is_local]
    if not specs:
        return None

    def rank(spec: ModelSpec):
        provider = (spec.provider or "").strip().lower()
        try:
            provider_rank = _RECOMMENDED_PROVIDERS.index(provider)
        except ValueError:
            provider_rank = len(_RECOMMENDED_PROVIDERS)

        model = (spec.model or "").lower()
        model_rank = 0 if any(hint in model for hint in _RECOMMENDED_MODELS) else 1
        return (provider_rank, model_rank, model)

    return min(specs, key=rank)


def _cloud_spec(
    *,
    config_path: str | Path | None = None,
    secrets_manager=None,
    env: dict | None = None,
) -> tuple[ModelSpec | None, str]:
    """Provider ativo do config ou, na falta dele, um já conectado."""
    active = secondary_spec(
        config_path=config_path,
        secrets_manager=secrets_manager,
        env=env,
    )
    if active is not None and not active.is_local:
        return active, "config"

    candidates = list_configured_specs(
        config_path=config_path,
        secrets_manager=secrets_manager,
        env=env,
    )
    chosen = pick_cloud_spec(candidates)
    return (chosen, "secrets") if chosen is not None else (None, "")


def _health_label(health: ModelHealth | None) -> str:
    """Resumo de uma falha de modelo para a mensagem do usuário."""
    if health is None:
        return "sem resposta"
    label = health.label
    detail = " ".join((health.detail or "").split())
    return f"{label} — {detail[:220]}" if detail else label


def _fallback_notices(
    reason: str,
    local_model: str,
    status: OllamaStatus,
    spec: ModelSpec,
    origin: str,
    *,
    health: ModelHealth | None = None,
    autostart_attempted: bool = False,
) -> tuple[str, ...]:
    if reason == "model_unavailable":
        lines = [
            f"O modelo '{local_model}' está listado no Ollama, mas recusou a chamada "
            f"({_health_label(health)}).",
            "Isso costuma acontecer com modelo remoto pago/expirado (ex.: ':cloud').",
        ]
    elif reason == "model_missing":
        if local_model:
            lines = [f"O modelo '{local_model}' não está instalado no Ollama."]
        else:
            lines = ["Nenhum modelo local instalado no Ollama."]
        same_family = suggest_models(local_model, status.local_models)
        if same_family:
            lines.append("Da mesma família: " + ", ".join(same_family))
    else:
        lines = [f"O Ollama não respondeu em {status.base_url}."]
        if autostart_attempted:
            lines.append(
                "Tentei iniciar 'ollama serve' automaticamente, mas o serviço "
                "não respondeu."
            )

    lines.append(f"Usando o perfil nuvem: {spec.label}.")
    if origin == "secrets":
        lines.append("Provider escolhido entre os já conectados em ~/.ciel/secrets.json.")

    if reason in ("model_unavailable", "model_missing"):
        lines.append(
            "Escolher outro modelo local: /model --local   ·   "
            "fixar a nuvem: /perfil nuvem"
        )
        lines.append(
            "O Ciel volta ao perfil local quando você selecionar um modelo "
            "que responda."
        )
    else:
        lines.append(
            "Voltar ao local: /perfil local   ·   trocar de provider: /connect"
        )
        lines.append("Quando o Ollama voltar, o Ciel retoma o perfil local sozinho.")
    return tuple(lines)


def _setup_notices(
    reason: str,
    local_model: str,
    status: OllamaStatus | None,
    *,
    health: ModelHealth | None = None,
    autostart_attempted: bool = False,
) -> tuple[str, ...]:
    if reason == "cloud_not_configured":
        return (
            "O perfil nuvem exige um provedor configurado.",
            "Rode /connect (ou 'python ciel.py --connect') e escolha NVIDIA Build, OpenRouter ou outro.",
            "Modelos gratuitos recomendados: nemotron e GLM (NVIDIA Build); modelos ':free' (OpenRouter).",
            "Para usar o Ollama local: --perfil local",
            "Guia: docs/secondary-model.md",
        )

    if reason == "model_unavailable":
        lines = [
            f"O modelo '{local_model}' está listado no Ollama, mas recusou a chamada "
            f"({_health_label(health)}).",
            "Modelos ':cloud' dependem de conta/plano no ollama.com e podem ficar pagos.",
            "Escolha outro modelo local: /model  ·  ou baixe um: ollama pull <modelo>",
        ]
    elif reason == "model_missing":
        if local_model:
            lines = [f"O modelo '{local_model}' não está instalado no Ollama."]
        else:
            lines = ["Nenhum modelo local instalado no Ollama."]
        if status is not None and status.local_models:
            locais = list(status.local_models)
            shown = ", ".join(locais[:10])
            more = "" if len(locais) <= 10 else f" (+{len(locais) - 10})"
            lines.append(f"Modelos locais disponíveis: {shown}{more}")
            same_family = suggest_models(local_model, locais)
            if same_family:
                lines.append("Da mesma família: " + ", ".join(same_family))
        else:
            lines.append(
                "Nenhum modelo local instalado no Ollama "
                "(modelos ':cloud' remotos não contam)."
            )
        lines.append(
            "Use um modelo local: --model <nome>  ·  ou baixe: "
            f"ollama pull {local_model or '<modelo>'}"
        )
    else:
        lines = [
            f"O Ollama não está acessível em {status.base_url if status else DEFAULT_OLLAMA_BASE}.",
            "Inicie o Ollama (app na bandeja do sistema ou 'ollama serve').",
            "Se não estiver instalado: https://ollama.com/download",
        ]
        if autostart_attempted:
            lines.append(
                "Tentei iniciar 'ollama serve' automaticamente, mas o serviço "
                "não respondeu."
            )

    lines.append("Ou use a nuvem (grátis): /connect  ·  python ciel.py --connect")
    lines.append(
        "Modelos gratuitos recomendados: nemotron e GLM (NVIDIA Build); "
        "modelos ':free' (OpenRouter)."
    )
    lines.append("Guia: docs/secondary-model.md")
    return tuple(lines)


# ── resolução e reavaliação ───────────────────────────────────────────────

def _autostart_enabled(cfg: dict) -> bool:
    return cfg.get("ollama_autostart", True) is not False


def _model_check_enabled(cfg: dict) -> bool:
    return cfg.get("ollama_model_check", True) is not False


def choose_local_model(
    explicit: str,
    saved: str,
    status: OllamaStatus,
) -> tuple[str, str]:
    """
    Decide qual modelo local usar quando o usuário pede o perfil local.

    Ordem: `--model` explícito → último modelo salvo em `local_model` →
    primeiro modelo que roda nesta máquina. Modelos remotos (`:cloud`) não
    entram como escolha automática: o perfil local é para modelo na RAM.
    """
    explicit = (explicit or "").strip()
    saved = (saved or "").strip()
    locais = list(status.local_models)

    if explicit:
        return explicit, ""

    if saved and saved in locais:
        return saved, ""

    if saved:
        if locais:
            return locais[0], (
                f"O modelo local salvo '{saved}' não está disponível; "
                f"usando '{locais[0]}'."
            )
        return "", ""

    if locais:
        return locais[0], f"Usando o primeiro modelo local disponível: {locais[0]}."

    return "", ""


def _fallback_enabled(cfg: dict) -> bool:
    return cfg.get("fallback_nuvem", True) is not False


def resolve_profile(
    local_model: str = "",
    perfil: str | None = None,
    *,
    config_path: str | Path | None = None,
    secrets_manager=None,
    env: dict | None = None,
    allow_autostart: bool = True,
    autostart_wait: float | None = None,
    probe_ttl: float = 0.0,
    force_probe: bool = False,
) -> ProfileResolution:
    """
    Decide o perfil efetivo da sessão.

    `perfil=None` usa o `"perfil"` do config; sem essa chave, o padrão é
    **nuvem** — o perfil local só roda quando o usuário pede, porque carregar
    um modelo local na RAM é bloqueante.

    Pedir `local` não é mais bloqueante: se o Ollama/modelo não puder atender,
    o provider de nuvem configurado assume e a resolução marca
    `mode="fallback"`.
    """
    cfg = read_config(config_path)
    explicit_local = (local_model or "").strip()
    saved_local = str(cfg.get("local_model") or "").strip()
    # no perfil nuvem não sondamos o Ollama; o modelo local só é resolvido
    # quando o usuário troca para local.
    local_model_eff = explicit_local or saved_local

    if perfil is not None:
        requested = normalize_perfil(perfil)
    elif str(cfg.get("perfil") or "").strip():
        requested = normalize_perfil(cfg.get("perfil"))
    else:
        requested = PERFIL_NUVEM

    base = ollama_base_from_config(cfg, env)

    if requested == PERFIL_NUVEM:
        spec, origin = _cloud_spec(
            config_path=config_path,
            secrets_manager=secrets_manager,
            env=env,
        )
        if spec is None:
            return ProfileResolution(
                perfil=PERFIL_NUVEM,
                roles=load_roles(
                    local_model_eff,
                    config_path=config_path,
                    secrets_manager=secrets_manager,
                    ollama_url=base,
                    env=env,
                    perfil=PERFIL_NUVEM,
                ),
                local_model=local_model_eff,
                mode="cloud-missing",
                reason="cloud_not_configured",
                notices=_setup_notices(
                    "cloud_not_configured", local_model_eff, None
                ),
            )

        return ProfileResolution(
            perfil=PERFIL_NUVEM,
            roles=load_roles(
                local_model_eff,
                config_path=config_path,
                secrets_manager=secrets_manager,
                ollama_url=base,
                env=env,
                perfil=PERFIL_NUVEM,
                secondary_override=spec,
            ),
            spec=spec,
            client=spec.client(),
            label=spec.label,
            local_model=local_model_eff,
            mode="cloud",
            reason="ok",
        )

    status = probe_ollama(base, ttl=probe_ttl, force=force_probe)

    autostarted = False
    autostart_attempted = False
    if (
        not status.running
        and allow_autostart
        and _autostart_enabled(cfg)
        and _is_local_base(base)
    ):
        autostart_attempted = True
        wait = autostart_wait
        if wait is None:
            try:
                wait = float(cfg.get("ollama_start_timeout") or AUTOSTART_WAIT)
            except (TypeError, ValueError):
                wait = AUTOSTART_WAIT
        status = start_ollama(base, wait=wait)
        autostarted = status.running

    local_model_eff, pick_notice = choose_local_model(
        explicit_local, saved_local, status
    )

    health: ModelHealth | None = None
    model_ok = (
        status.running
        and bool(local_model_eff)
        and model_available(local_model_eff, status.models)
    )

    # Modelos `:cloud` aparecem no /api/tags mesmo quando a conta não pode
    # mais usá-los (HTTP 402). Só uma chamada mínima revela isso.
    if model_ok and status.is_remote(local_model_eff) and _model_check_enabled(cfg):
        try:
            health_timeout = float(cfg.get("ollama_model_check_timeout") or 10)
        except (TypeError, ValueError):
            health_timeout = 10.0
        health = probe_model_health(
            base,
            local_model_eff,
            timeout=health_timeout,
            force=force_probe,
        )
        if not health.ok:
            model_ok = False

    if model_ok:
        local_roles = load_roles(
            local_model_eff,
            config_path=config_path,
            secrets_manager=secrets_manager,
            ollama_url=base,
            env=env,
            perfil=PERFIL_LOCAL,
        )
        notices_list: list[str] = []
        if pick_notice:
            notices_list.append(pick_notice)
        if autostarted:
            notices_list.append(
                f"Ollama iniciado automaticamente em {status.base_url} "
                f"({len(status.models)} modelo(s))."
            )
        return ProfileResolution(
            perfil=PERFIL_LOCAL,
            roles=local_roles,
            spec=local_roles.orchestrator,
            label=local_model_eff,
            local_model=local_model_eff,
            mode="local",
            reason="ok",
            ollama=status,
            health=health,
            notices=tuple(notices_list),
            autostarted=autostarted,
        )

    if health is not None and not health.ok:
        reason = "model_unavailable"
    elif status.running:
        reason = "model_missing"
    else:
        reason = "ollama_down"

    if _fallback_enabled(cfg):
        spec, origin = _cloud_spec(
            config_path=config_path,
            secrets_manager=secrets_manager,
            env=env,
        )
        if spec is not None:
            return ProfileResolution(
                perfil=PERFIL_NUVEM,
                roles=load_roles(
                    local_model_eff,
                    config_path=config_path,
                    secrets_manager=secrets_manager,
                    ollama_url=base,
                    env=env,
                    perfil=PERFIL_NUVEM,
                    secondary_override=spec,
                ),
                spec=spec,
                client=spec.client(),
                label=spec.label,
                local_model=local_model_eff,
                mode="fallback",
                reason=reason,
                ollama=status,
                health=health,
                notices=(
                    ((pick_notice,) if pick_notice else ())
                    + _fallback_notices(
                        reason, local_model_eff, status, spec, origin,
                        health=health,
                        autostart_attempted=autostart_attempted,
                    )
                ),
                autostarted=autostarted,
            )

    return ProfileResolution(
        perfil=PERFIL_LOCAL,
        roles=load_roles(
            local_model_eff,
            config_path=config_path,
            secrets_manager=secrets_manager,
            ollama_url=base,
            env=env,
            perfil=PERFIL_LOCAL,
        ),
        local_model=local_model_eff,
        mode="local-missing",
        reason=reason,
        ollama=status,
        health=health,
        notices=(
            ((pick_notice,) if pick_notice else ())
            + _setup_notices(
                reason, local_model_eff, status,
                health=health,
                autostart_attempted=autostart_attempted,
            )
        ),
        autostarted=autostarted,
    )


def _only_if_changed(
    current: ProfileResolution,
    new: ProfileResolution | None,
) -> ProfileResolution | None:
    """Devolve `new` só quando perfil/modelo/modo realmente mudaram."""
    if new is None:
        return None

    def key(res: ProfileResolution):
        return (res.mode, res.perfil, res.label or res.local_model)

    if key(new) == key(current):
        return None
    return new


def refresh_profile(
    current: ProfileResolution | None,
    local_model: str = "",
    *,
    config_path: str | Path | None = None,
    secrets_manager=None,
    env: dict | None = None,
    allow_autostart: bool = False,
    timeout: float = PROBE_TIMEOUT,
    probe_ttl: float = 3.0,
) -> ProfileResolution | None:
    """
    Reavalia uma sessão em andamento.

    Retorna `None` quando nada mudou; caso contrário, a nova resolução.
    É o que permite reconhecer o Ollama que subiu depois do Ciel sem
    reiniciar o processo — e cair para a nuvem se ele desaparecer.
    """
    if current is None or current.mode == "cloud":
        return None

    cfg = read_config(config_path)
    base = current.ollama.base_url if current.ollama else ollama_base_from_config(cfg, env)
    model = (current.local_model or local_model or "").strip()

    status = probe_ollama(
        base,
        timeout=timeout,
        ttl=probe_ttl,
        force=probe_ttl <= 0,
    )
    local_ok = status.running and model_available(model, status.models)

    if current.mode == "local":
        # resolve_profile revalida também a saúde de modelo remoto (cache
        # curto), então um gemma4:cloud que passou a devolver 402 cai para
        # a nuvem sem esperar o turno falhar.
        return _only_if_changed(current, resolve_profile(
            model,
            PERFIL_LOCAL,
            config_path=config_path,
            secrets_manager=secrets_manager,
            env=env,
            allow_autostart=allow_autostart,
            probe_ttl=probe_ttl,
            force_probe=False,
        ))

    # fallback / local-missing / cloud-missing
    if local_ok:
        return _only_if_changed(current, resolve_profile(
            model,
            PERFIL_LOCAL,
            config_path=config_path,
            secrets_manager=secrets_manager,
            env=env,
            allow_autostart=False,
            probe_ttl=probe_ttl,
            force_probe=False,
        ))

    if current.mode == "fallback":
        return None

    # ainda sem local: pode ser que o usuário tenha configurado a nuvem
    return _only_if_changed(current, resolve_profile(
        model,
        PERFIL_LOCAL,
        config_path=config_path,
        secrets_manager=secrets_manager,
        env=env,
        allow_autostart=False,
        probe_ttl=probe_ttl,
        force_probe=False,
    ))


__all__ = [
    "AUTOSTART_WAIT",
    "PROBE_TIMEOUT",
    "PROBE_TTL",
    "ModelHealth",
    "OllamaStatus",
    "ProfileResolution",
    "clear_probe_cache",
    "model_available",
    "normalize_ollama_base",
    "ollama_base_from_config",
    "pick_cloud_spec",
    "probe_model_health",
    "probe_ollama",
    "refresh_profile",
    "resolve_profile",
    "start_ollama",
    "suggest_models",
    "warm_up_local_model",
]
