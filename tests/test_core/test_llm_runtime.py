"""
tests/test_core/test_llm_runtime.py

Cobre a decisão de perfil do `llm/runtime.py` sem rede e sem tocar no
`ciel_config.json` real: Ollama mockado, config temporário e SecretsManager
falso.
"""

import json
from pathlib import Path

import pytest

from llm import runtime
from llm.client import OpenAICompatClient
from llm.roles import PERFIL_LOCAL, PERFIL_NUVEM


class FakeSecrets:
    def __init__(self, providers: dict | None = None):
        self.providers = providers or {}

    def list_providers(self) -> list[str]:
        return sorted(self.providers.keys())

    def load_provider(self, name: str, model: str = "") -> dict | None:
        key = f"{name}:{model}" if model else name
        if key in self.providers:
            return self.providers[key]
        if name in self.providers:
            return self.providers[name]
        for key, value in self.providers.items():
            if key.startswith(f"{name}:"):
                return value
        return None

    def get_api_key(self, name: str, model: str = "") -> str:
        cfg = self.load_provider(name, model) or {}
        return cfg.get("api_key", "")


def write_config(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "ciel_config.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def make_status(running: bool, models=(), remote=()):
    return runtime.OllamaStatus(
        running=running,
        models=tuple(models),
        remote_models=tuple(remote),
        base_url="http://localhost:11434",
    )


NV_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
NV_SECRETS = FakeSecrets({
    f"nvidia:{NV_MODEL}": {
        "base_url": "https://integrate.api.nvidia.com/v1",
        "model": NV_MODEL,
        "api_key": "nvapi-segredo",
    },
})


@pytest.fixture(autouse=True)
def clear_cache():
    runtime.clear_probe_cache()
    yield
    runtime.clear_probe_cache()


# ── nomes de modelo ───────────────────────────────────────────────────────

class TestModelMatching:
    def test_tag_exato_conta(self):
        assert runtime.model_available("gemma4:cloud", ["gemma4:cloud", "qwen3:8b"])

    def test_tag_diferente_nao_conta(self):
        # o bug antigo: gemma4:cloud "existia" porque gemma4:e2b estava instalado
        assert not runtime.model_available("gemma4:cloud", ["gemma4:e2b-it-qat"])

    def test_sem_tag_usa_latest(self):
        assert runtime.model_available("llama3.2", ["llama3.2:latest"])
        assert not runtime.model_available("llama3.2", ["llama3.2:3b"])

    def test_vazio_nao_conta(self):
        assert not runtime.model_available("", ["x:latest"])


# ── escolha do provider ───────────────────────────────────────────────────

class TestPickCloudSpec:
    def test_prefere_nvidia(self):
        from llm.roles import ModelSpec

        ollama = ModelSpec(role="", provider="ollama", model="x")
        groq = ModelSpec(role="", provider="groq", model="llama")
        nvidia = ModelSpec(role="", provider="nvidia", model="nvidia/nemotron-x")
        assert runtime.pick_cloud_spec([ollama, groq, nvidia]).provider == "nvidia"

    def test_sem_candidatos(self):
        assert runtime.pick_cloud_spec([]) is None


class TestWarmup:
    def test_warmup_monta_payload_do_ollama_sem_rodar_modelo(self, monkeypatch):
        captured = {}

        class FakeResp:
            status_code = 200

        def fake_post(url, json=None, timeout=None):
            captured.update(url=url, json=json, timeout=timeout)
            return FakeResp()

        monkeypatch.setattr(runtime._session, "post", fake_post)

        assert runtime.warm_up_local_model(
            "http://localhost:11434", "gemma3:1b",
        ) is True
        assert captured["url"].endswith("/api/generate")
        assert captured["json"]["model"] == "gemma3:1b"
        assert captured["json"]["keep_alive"] == "30m"
        assert captured["json"]["options"]["num_ctx"] == 12288

    def test_warmup_ignora_modelo_remoto(self, monkeypatch):
        monkeypatch.setattr(
            runtime._session, "post",
            lambda *a, **k: pytest.fail("não deve chamar Ollama"),
        )
        assert runtime.warm_up_local_model(
            "https://integrate.api.nvidia.com/v1", "gemma4:cloud",
        ) is False


# ── resolução ─────────────────────────────────────────────────────────────

class TestResolveProfile:
    def test_sem_perfil_config_padrao_e_nuvem_sem_sondar_ollama(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {})
        monkeypatch.setattr(
            runtime, "probe_ollama",
            lambda *a, **k: pytest.fail("não deve sondar o Ollama no perfil nuvem"),
        )

        res = runtime.resolve_profile(
            "", config_path=cfg, secrets_manager=FakeSecrets(),
            allow_autostart=False,
        )

        assert res.perfil == PERFIL_NUVEM
        assert res.mode == "cloud-missing"
        assert res.local_model == ""

    def test_perfil_local_explicito_usa_modelo_local(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {"local_model": "gemma3:1b"})
        monkeypatch.setattr(
            runtime, "probe_ollama",
            lambda *a, **k: make_status(True, ["gemma3:1b", "qwen3:8b"]),
        )

        res = runtime.resolve_profile(
            "", PERFIL_LOCAL, config_path=cfg, secrets_manager=FakeSecrets(),
            allow_autostart=False,
        )

        assert res.mode == "local"
        assert res.local_model == "gemma3:1b"

    def test_local_sem_modelo_salvo_pega_primeiro_local(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {})
        monkeypatch.setattr(
            runtime, "probe_ollama",
            lambda *a, **k: make_status(
                True, ["qwen3:8b", "gemma4:cloud"], remote=["gemma4:cloud"],
            ),
        )

        res = runtime.resolve_profile(
            "", PERFIL_LOCAL, config_path=cfg, secrets_manager=FakeSecrets(),
            allow_autostart=False,
        )

        assert res.mode == "local"
        assert res.local_model == "qwen3:8b"
        assert any("primeiro modelo local" in line for line in res.notices)

    def test_local_salvo_remoto_nao_e_usado(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {"local_model": "gemma4:cloud"})
        monkeypatch.setattr(
            runtime, "probe_ollama",
            lambda *a, **k: make_status(
                True, ["qwen3:8b", "gemma4:cloud"], remote=["gemma4:cloud"],
            ),
        )

        res = runtime.resolve_profile(
            "", PERFIL_LOCAL, config_path=cfg, secrets_manager=FakeSecrets(),
            allow_autostart=False,
        )

        assert res.mode == "local"
        assert res.local_model == "qwen3:8b"

    def test_local_ok(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {})
        monkeypatch.setattr(
            runtime, "probe_ollama", lambda *a, **k: make_status(True, ["gemma4:cloud"])
        )

        res = runtime.resolve_profile(
            "gemma4:cloud", PERFIL_LOCAL, config_path=cfg, secrets_manager=FakeSecrets(),
            allow_autostart=False,
        )

        assert res.perfil == PERFIL_LOCAL
        assert res.mode == "local"
        assert res.client is None
        assert res.label == "gemma4:cloud"
        assert res.ok

    def test_ollama_down_cai_para_nuvem_do_config(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {
            "provider_id": "nvidia",
            "base_url": "https://integrate.api.nvidia.com/v1",
            "model": NV_MODEL,
        })
        monkeypatch.setattr(runtime, "probe_ollama", lambda *a, **k: make_status(False))

        res = runtime.resolve_profile(
            "gemma4:cloud", PERFIL_LOCAL, config_path=cfg, secrets_manager=NV_SECRETS,
            allow_autostart=False,
        )

        assert res.perfil == PERFIL_NUVEM
        assert res.mode == "fallback"
        assert res.reason == "ollama_down"
        assert res.spec.provider == "nvidia"
        assert res.spec.model == NV_MODEL
        assert isinstance(res.client, OpenAICompatClient)
        assert any("/perfil local" in line for line in res.notices)

    def test_modelo_ausente_cai_para_nuvem_com_motivo(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {
            "provider_id": "nvidia",
            "base_url": "https://integrate.api.nvidia.com/v1",
            "model": NV_MODEL,
        })
        monkeypatch.setattr(
            runtime, "probe_ollama",
            lambda *a, **k: make_status(True, ["gemma4:e2b-it-qat"]),
        )

        res = runtime.resolve_profile(
            "gemma4:cloud", PERFIL_LOCAL, config_path=cfg, secrets_manager=NV_SECRETS,
            allow_autostart=False,
        )

        assert res.mode == "fallback"
        assert res.reason == "model_missing"
        assert any("gemma4:cloud" in line for line in res.notices)

    def test_modelo_remoto_com_402_cai_para_nuvem(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {
            "provider_id": "nvidia",
            "base_url": "https://integrate.api.nvidia.com/v1",
            "model": NV_MODEL,
        })
        monkeypatch.setattr(
            runtime, "probe_ollama",
            lambda *a, **k: make_status(
                True, ["gemma4:cloud"], remote=["gemma4:cloud"],
            ),
        )
        monkeypatch.setattr(
            runtime, "probe_model_health",
            lambda *a, **k: runtime.ModelHealth(
                ok=False, status_code=402,
                detail="Payment Required", kind="http",
            ),
        )

        res = runtime.resolve_profile(
            "gemma4:cloud", PERFIL_LOCAL, config_path=cfg, secrets_manager=NV_SECRETS,
            allow_autostart=False, force_probe=True,
        )

        assert res.mode == "fallback"
        assert res.reason == "model_unavailable"
        assert res.health.status_code == 402
        assert any("402" in line for line in res.notices)

    def test_modelo_remoto_saudavel_fica_local(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {})
        monkeypatch.setattr(
            runtime, "probe_ollama",
            lambda *a, **k: make_status(
                True, ["gemma4:cloud"], remote=["gemma4:cloud"],
            ),
        )
        monkeypatch.setattr(
            runtime, "probe_model_health",
            lambda *a, **k: runtime.ModelHealth(ok=True, status_code=200),
        )

        res = runtime.resolve_profile(
            "gemma4:cloud", PERFIL_LOCAL, config_path=cfg, secrets_manager=FakeSecrets(),
            allow_autostart=False,
        )

        assert res.mode == "local"
        assert res.health is not None and res.health.ok

    def test_modelos_remotos_nao_entram_na_lista_local(self):
        status = make_status(
            True,
            ["gemma3:1b", "gemma4:cloud"],
            remote=["gemma4:cloud"],
        )
        assert status.local_models == ("gemma3:1b",)
        assert status.is_remote("gemma4:cloud")

    def test_sem_ollama_e_sem_nuvem_pede_setup(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {})
        monkeypatch.setattr(runtime, "probe_ollama", lambda *a, **k: make_status(False))

        res = runtime.resolve_profile(
            "gemma4:cloud", PERFIL_LOCAL, config_path=cfg, secrets_manager=FakeSecrets(),
            allow_autostart=False,
        )

        assert res.needs_setup
        assert res.mode == "local-missing"
        assert res.reason == "ollama_down"
        text = "\n".join(res.notices)
        assert "/connect" in text
        assert "docs/secondary-model.md" in text

    def test_fallback_desligado_mantem_bloqueio(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {"fallback_nuvem": False})
        monkeypatch.setattr(runtime, "probe_ollama", lambda *a, **k: make_status(False))

        res = runtime.resolve_profile(
            "gemma4:cloud", PERFIL_LOCAL, config_path=cfg, secrets_manager=NV_SECRETS,
            allow_autostart=False,
        )

        assert res.mode == "local-missing"
        assert res.needs_setup

    def test_perfil_nuvem_sem_provider_pede_setup(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {})
        monkeypatch.setattr(runtime, "probe_ollama", lambda *a, **k: make_status(True, ["x"]))

        res = runtime.resolve_profile(
            "gemma4:cloud", PERFIL_NUVEM,
            config_path=cfg, secrets_manager=FakeSecrets(),
            allow_autostart=False,
        )

        assert res.mode == "cloud-missing"
        assert res.needs_setup

    def test_provider_ollama_nao_vira_orquestrador_cloud(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {
            "provider_id": "ollama",
            "base_url": "http://localhost:11434/v1",
            "model": "llama3.2",
        })
        monkeypatch.setattr(runtime, "probe_ollama", lambda *a, **k: make_status(True, ["llama3.2"]))

        res = runtime.resolve_profile(
            "gemma4:cloud", PERFIL_NUVEM,
            config_path=cfg, secrets_manager=FakeSecrets(),
            allow_autostart=False,
        )

        assert res.mode == "cloud-missing"
        assert res.needs_setup

    def test_usa_provider_conectado_quando_config_nao_tem_ativo(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {})
        monkeypatch.setattr(runtime, "probe_ollama", lambda *a, **k: make_status(False))

        res = runtime.resolve_profile(
            "gemma4:cloud", PERFIL_LOCAL, config_path=cfg, secrets_manager=NV_SECRETS,
            allow_autostart=False,
        )

        assert res.mode == "fallback"
        assert res.spec.provider == "nvidia"
        assert res.spec.model == NV_MODEL

    def test_autostart_sobe_o_ollama_e_mantem_local(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {})

        monkeypatch.setattr(runtime, "probe_ollama", lambda *a, **k: make_status(False))
        monkeypatch.setattr(
            runtime, "start_ollama",
            lambda *a, **k: make_status(True, ["gemma4:cloud"]),
        )

        res = runtime.resolve_profile(
            "gemma4:cloud", PERFIL_LOCAL, config_path=cfg, secrets_manager=FakeSecrets(),
            allow_autostart=True,
        )

        assert res.mode == "local"
        assert res.autostarted is True
        assert any("iniciado automaticamente" in line for line in res.notices)


# ── reavaliação sem reiniciar ─────────────────────────────────────────────

class TestRefreshProfile:
    def test_local_sumiu_cai_para_nuvem(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {
            "provider_id": "nvidia",
            "base_url": "https://integrate.api.nvidia.com/v1",
            "model": NV_MODEL,
        })
        local = runtime.ProfileResolution(
            perfil=PERFIL_LOCAL,
            local_model="gemma4:cloud",
            mode="local",
            ollama=make_status(True, ["gemma4:cloud"]),
        )
        monkeypatch.setattr(runtime, "probe_ollama", lambda *a, **k: make_status(False))

        new = runtime.refresh_profile(
            local, "gemma4:cloud", config_path=cfg, secrets_manager=NV_SECRETS,
        )

        assert new is not None
        assert new.mode == "fallback"
        assert new.perfil == PERFIL_NUVEM

    def test_local_remoto_que_passou_a_dar_402_cai_para_nuvem(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {
            "provider_id": "nvidia",
            "base_url": "https://integrate.api.nvidia.com/v1",
            "model": NV_MODEL,
        })
        local = runtime.ProfileResolution(
            perfil=PERFIL_LOCAL,
            local_model="gemma4:cloud",
            label="gemma4:cloud",
            mode="local",
            ollama=make_status(
                True, ["gemma4:cloud"], remote=["gemma4:cloud"],
            ),
        )
        monkeypatch.setattr(
            runtime, "probe_ollama",
            lambda *a, **k: make_status(
                True, ["gemma4:cloud"], remote=["gemma4:cloud"],
            ),
        )
        monkeypatch.setattr(
            runtime, "probe_model_health",
            lambda *a, **k: runtime.ModelHealth(
                ok=False, status_code=402, detail="Payment Required", kind="http",
            ),
        )

        new = runtime.refresh_profile(
            local, "gemma4:cloud", config_path=cfg, secrets_manager=NV_SECRETS,
        )

        assert new is not None
        assert new.mode == "fallback"
        assert new.reason == "model_unavailable"

    def test_nuvem_volta_para_local_quando_ollama_retorna(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {})
        fallback = runtime.ProfileResolution(
            perfil=PERFIL_NUVEM,
            local_model="gemma4:cloud",
            mode="fallback",
            ollama=make_status(False),
        )
        monkeypatch.setattr(
            runtime, "probe_ollama",
            lambda *a, **k: make_status(True, ["gemma4:cloud"]),
        )

        new = runtime.refresh_profile(
            fallback, "gemma4:cloud", config_path=cfg, secrets_manager=FakeSecrets(),
        )

        assert new is not None
        assert new.mode == "local"
        assert new.perfil == PERFIL_LOCAL

    def test_nada_mudou(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {})
        local = runtime.ProfileResolution(
            perfil=PERFIL_LOCAL,
            local_model="gemma4:cloud",
            mode="local",
            ollama=make_status(True, ["gemma4:cloud"]),
        )
        monkeypatch.setattr(
            runtime, "probe_ollama",
            lambda *a, **k: make_status(True, ["gemma4:cloud"]),
        )

        assert runtime.refresh_profile(
            local, "gemma4:cloud", config_path=cfg, secrets_manager=FakeSecrets(),
        ) is None

    def test_reconhece_ollama_que_subiu_depois(self, tmp_path, monkeypatch):
        cfg = write_config(tmp_path, {})
        fallback = runtime.ProfileResolution(
            perfil=PERFIL_NUVEM,
            local_model="gemma4:cloud",
            mode="fallback",
            ollama=make_status(False),
        )
        estado = {"status": make_status(False)}

        def fake_probe(*args, **kwargs):
            return estado["status"]

        monkeypatch.setattr(runtime, "probe_ollama", fake_probe)

        # ainda fora: mantém o fallback
        assert runtime.refresh_profile(
            fallback, "gemma4:cloud", config_path=cfg, secrets_manager=FakeSecrets(),
        ) is None

        # Ollama subiu: o próximo refresh devolve o perfil local
        estado["status"] = make_status(True, ["gemma4:cloud"])
        new = runtime.refresh_profile(
            fallback, "gemma4:cloud", config_path=cfg, secrets_manager=FakeSecrets(),
        )
        assert new is not None
        assert new.mode == "local"
