"""
tests/test_core/test_consumo_api.py

Contrato de GET /api/consumo (Ajustes → consumo e painel da sessão), uso
persistido por sessão e bloqueio quando a cota da sessão é atingida.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def amb(monkeypatch, tmp_path):
    import contexto
    import server

    monkeypatch.setattr(server, "_is_authenticated", lambda: True)
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server, "CONFIG_PATH", tmp_path / "ciel_config.json")
    monkeypatch.setattr(server, "USO_PATH", tmp_path / "data" / "session_usage.json")
    monkeypatch.setattr(contexto, "CONFIG_PATH", tmp_path / "ciel_config.json")
    monkeypatch.setattr(server, "state", SimpleNamespace(
        perfil="local", model="gemma4:cloud", model_label="local · gemma4:cloud",
        session_id=12, tokens_in=100, tokens_out=20,
        reload_tools_for_request=lambda: None,
    ))
    (tmp_path / "data").mkdir(parents=True)
    server.app.config.update(TESTING=True)
    return server, server.app.test_client(), tmp_path


def _gravar_uso(raiz, dados):
    (raiz / "data" / "session_usage.json").write_text(
        json.dumps(dados), encoding="utf-8")


class TestConsumo:
    def test_contrato(self, amb):
        _, cliente, raiz = amb
        (raiz / "data" / "secondary_quota.json").write_text(
            json.dumps({"12": {"tokens": 1_000, "chars": 3_000}}), encoding="utf-8")
        (raiz / "data" / "secondary_limite.json").write_text(
            json.dumps({"origem": "provedor", "subtipo": "rate_limit",
                        "detalhe": "HTTP 429"}), encoding="utf-8")

        r = cliente.get("/api/consumo")
        dados = r.get_json()

        assert r.status_code == 200
        assert dados["perfil"] == "local"
        assert dados["contexto"]["teto_tokens"] == 100_000
        assert dados["contexto"]["teto_perfil"] == 100_000
        assert dados["contexto"]["anexo"]["previa_chars"] == 2_000
        assert dados["contexto"]["avisos"] == [0.8, 0.95]
        assert dados["sessao"]["id"] == 12
        assert dados["sessao"]["entrada"] == 0
        assert dados["sessao"]["cota_tokens"] == 1_000_000
        assert dados["sessao"]["pct_cota"] == 0
        assert dados["secundario"]["cota_tokens"] == 1_000_000
        assert dados["secundario"]["usado_tokens"] == 1_000
        assert dados["secundario"]["restante"] == 999_000
        assert dados["secundario"]["pct"] == 0.1
        assert dados["limite"]["origem"] == "provedor"

    def test_quota_secundaria_legada_em_chars(self, amb):
        _, cliente, raiz = amb
        (raiz / "data" / "secondary_quota.json").write_text(
            json.dumps({"12": 9_000}), encoding="utf-8")

        dados = cliente.get("/api/consumo").get_json()

        assert dados["secundario"]["usado_tokens"] == 3_000

    def test_sem_limite_registrado(self, amb):
        _, cliente, _ = amb

        assert cliente.get("/api/consumo").get_json()["limite"] is None

    def test_exige_login(self, amb, monkeypatch):
        servidor, cliente, _ = amb
        monkeypatch.setattr(servidor, "_is_authenticated", lambda: False)

        assert cliente.get("/api/consumo").status_code == 401


class TestUsoDaSessao:
    def test_acumula_e_persiste(self, amb):
        servidor, cliente, _ = amb

        servidor._registrar_uso(12, 1_000, 50)
        servidor._registrar_uso(12, 2_000, 100)

        uso = servidor._uso_da_sessao(12)
        assert uso["entrada"] == 3_000
        assert uso["saida"] == 150
        assert uso["ultimo_entrada"] == 2_000
        assert uso["pico_entrada"] == 2_000

        dados = cliente.get("/api/consumo").get_json()["sessao"]
        assert dados["entrada"] == 3_000
        assert dados["ultimo_entrada"] == 2_000
        assert dados["pico_entrada"] == 2_000
        assert dados["pct_cota"] == 0.3
        assert dados["pct_contexto"] == round(2_000 / 100_000 * 100, 1)

    def test_pico_nao_e_a_soma_dos_steps(self, amb):
        """Task de 3 chamadas: a janela é o pico (última), não 3 × prompt."""
        servidor, cliente, _ = amb

        servidor._registrar_uso(12, 36_000, 400, pico=13_000)

        uso = servidor._uso_da_sessao(12)
        assert uso["entrada"] == 36_000        # cota da sessão: soma
        assert uso["pico_entrada"] == 13_000   # janela: uma chamada
        dados = cliente.get("/api/consumo").get_json()["sessao"]
        assert dados["pct_contexto"] == round(13_000 / 100_000 * 100, 1)

    def test_sessao_diferente_nao_soma(self, amb):
        servidor, _, _ = amb
        servidor._registrar_uso(12, 1_000, 10)
        servidor._registrar_uso(13, 5_000, 10)

        assert servidor._uso_da_sessao(12)["entrada"] == 1_000
        assert servidor._uso_da_sessao(13)["entrada"] == 5_000

    def test_arquivo_corrompido_nao_quebra(self, amb):
        servidor, _, raiz = amb
        (raiz / "data" / "session_usage.json").write_text("{nao é json", encoding="utf-8")

        assert servidor._uso_da_sessao(12)["entrada"] == 0

    def test_aviso_publicado_uma_vez_por_faixa(self, amb, monkeypatch):
        servidor, _, _ = amb
        publicados = []
        monkeypatch.setattr(servidor.ui_bus, "publish",
                            lambda tipo, **d: publicados.append((tipo, d)))
        servidor._registrar_uso(12, 800_000, 0)

        uso = servidor._uso_da_sessao(12)
        servidor._avisar_cota_sessao(12, uso, 1_000_000)
        servidor._avisar_cota_sessao(12, servidor._uso_da_sessao(12), 1_000_000)

        assert len(publicados) == 1
        assert publicados[0][0] == "cota"
        assert publicados[0][1]["aviso"] == 0.8
        assert publicados[0][1]["pct"] == 80.0
        assert servidor._uso_da_sessao(12)["aviso"] == 0.8


class TestBloqueioDaSessao:
    def test_cota_atingida_bloqueia_o_turno(self, amb):
        _, cliente, raiz = amb
        _gravar_uso(raiz, {"12": {"entrada": 1_000_000, "saida": 0}})

        r = cliente.post("/api/chat", json={
            "message": "oi", "session_id": 12, "turn_id": "t1",
        })
        dados = r.get_json()

        assert r.status_code == 429
        assert "cota da sessão" in dados["error"]
        assert dados["limite"]["tipo"] == "sessao"
        assert dados["limite"]["origem"] == "sessao"
        assert dados["limite"]["usado"] == 1_000_000
        assert dados["limite"]["teto"] == 1_000_000
        assert dados["limite"]["config"] == "contexto.cota_sessao_tokens"

    def test_comando_continua_liberado(self, amb, monkeypatch):
        servidor, cliente, raiz = amb
        _gravar_uso(raiz, {"12": {"entrada": 1_000_000, "saida": 0}})
        chamado = {}

        def fake_handle(user_input, **kwargs):
            chamado["cmd"] = user_input
            return "sessão salva", False

        monkeypatch.setattr(servidor, "handle_command", fake_handle)

        r = cliente.post("/api/chat", json={
            "message": "/history salvar", "session_id": 12, "turn_id": "t2",
        })

        assert r.status_code == 200
        assert chamado["cmd"].startswith("/history")

class TestAvisoDeLimite:
    """O que o /api/chat devolve em `limite` para o chat mostrar o aviso."""

    def test_steps(self):
        import server

        fake = SimpleNamespace(
            status="limit", message="⚠ Limite de steps atingido sem conclusão.",
            steps=12, tokens_in=30_000, tokens_out=500, budget_tokens=0,
        )
        lim = server._limite_do_resultado(fake, 12, "local")

        assert lim["tipo"] == "steps"
        assert lim["usado"] == 12
        assert lim["teto"] == 12
        assert lim["config"] == "tarefas.max_steps"

    def test_orcamento_de_tokens(self):
        import server

        fake = SimpleNamespace(
            status="limit",
            message="⚠ Orçamento de tokens da task atingido (36000).",
            steps=4, tokens_in=35_000, tokens_out=1_000, budget_tokens=36_000,
        )
        lim = server._limite_do_resultado(fake, 12, "nuvem")

        assert lim["tipo"] == "tokens"
        assert lim["teto"] == 36_000
        assert lim["usado"] == 36_000
        assert lim["config"] == "tarefas.max_tokens_por_task"

    def test_contexto_do_provedor_nao_vira_ollama_mudo(self):
        import server

        fake = SimpleNamespace(
            status="error",
            message="Erro de conexão com o cliente de modelo: 400 maximum context length",
            steps=2, tokens_in=5_000, tokens_out=100,
            last_tokens_in=13_500, context_peak_chars=0,
        )
        lim = server._limite_do_resultado(fake, 12, "local")

        assert lim["tipo"] == "contexto"
        assert lim["usado"] == 13_500
        assert lim["config"] == "contexto.teto_tokens.local"

    def test_turno_normal_nao_tem_limite(self):
        import server

        fake = SimpleNamespace(status="done", message="ok", steps=1)
        assert server._limite_do_resultado(fake, 9, "local") is None


class TestSessaoDaTask:
    """/task consome tokens sem passar pelo turno normal: precisa de sessão."""

    def test_garantir_sessao_cria_uma_vez(self, amb):
        servidor, _, _ = amb
        servidor.state.session_id = None
        criadas = []

        class Store:
            def new_session(self, agent_id, title="", parent_session_id=None):
                criadas.append(title)
                return 77

        servidor.state.store = Store()
        servidor.state.agent_id = "general"

        assert servidor._garantir_sessao("task x") == 77
        assert servidor._garantir_sessao("outra") == 77
        assert len(criadas) == 1

    def test_task_registra_uso_na_sessao(self, amb, monkeypatch):
        servidor, _, _ = amb
        estado = servidor.state
        estado.session_id = None
        estado.history = []
        estado.tools = {}
        estado.schema = []
        estado.agent_info = {"id": "general"}
        estado.base_url = ""
        estado.model_client = None
        estado.agent_id = "general"
        estado.tokens_in = 0
        estado.tokens_out = 0

        class Store:
            def __init__(self):
                self.turns = []

            def new_session(self, agent_id, title="", parent_session_id=None):
                return 77

            def append_turn(self, *args, **kwargs):
                self.turns.append(args)

        estado.store = Store()
        fake = SimpleNamespace(status="done", message="ok", steps=1,
                               tokens_in=120, tokens_out=8)
        monkeypatch.setattr(servidor, "run_agent", lambda *a, **k: fake)

        task = next(Path("tasks").glob("*.md"))
        reply, changed = servidor.handle_command(f"/task {task.stem}")

        assert estado.session_id == 77
        assert servidor._uso_da_sessao(77)["entrada"] == 120
        assert "ok" in reply

    def _preparar(self, servidor):
        estado = servidor.state
        estado.session_id = 12
        estado.history = []
        estado.tools = {}
        estado.schema = []
        estado.agent_info = {"id": "general"}
        estado.base_url = ""
        estado.model_client = None
        estado.agent_id = "general"
        estado.tokens_in = 0
        estado.tokens_out = 0

        class Store:
            def append_turn(self, *args, **kwargs):
                pass

        estado.store = Store()
        return estado

    def test_task_que_bate_no_limite_devolve_aviso(self, amb, monkeypatch):
        servidor, _, _ = amb
        self._preparar(servidor)
        fake = SimpleNamespace(
            status="limit", message="⚠ Limite de steps atingido sem conclusão.",
            steps=12, tokens_in=15_000, tokens_out=100,
        )
        monkeypatch.setattr(servidor, "run_agent", lambda *a, **k: fake)

        task = next(Path("tasks").glob("*.md"))
        limite_out = {}
        reply, changed = servidor.handle_command(
            f"/task {task.stem}", limite_out=limite_out)

        assert "Limite de steps" in reply
        assert limite_out["limite"] == {
            "tipo": "steps",
            "origem": "tarefa",
            "detalhe": "⚠ Limite de steps atingido sem conclusão.",
            "usado": 12,
            "teto": 12,
            "config": "tarefas.max_steps",
        }

    def test_task_usa_max_steps_do_config(self, amb, monkeypatch):
        servidor, _, raiz = amb
        self._preparar(servidor)
        (raiz / "ciel_config.json").write_text(
            json.dumps({"tarefas": {"max_steps": 20}}), encoding="utf-8")
        capturado = {}

        def fake_run(*args, **kwargs):
            capturado.update(kwargs)
            return SimpleNamespace(status="done", message="ok", steps=2,
                                   tokens_in=10, tokens_out=2)

        monkeypatch.setattr(servidor, "run_agent", fake_run)

        task = next(Path("tasks").glob("*.md"))
        servidor.handle_command(f"/task {task.stem}")

        assert capturado["max_steps"] == 20
class TestCompressaoDaSessao:
    """POST /api/session/compress: resumo + reset da cota sem trocar de id."""

    def _preparar(self, servidor, tmp_path):
        from history_store import HistoryStore

        store = HistoryStore(db_path=tmp_path / "compress.db")
        sid = store.new_session("general", "conversa")
        store.append_turn(sid, "user", "oi")
        store.append_turn(sid, "agent", "olá")
        servidor.state.store = store
        servidor.state.session_id = sid
        servidor.state.history = [
            {"role": "user", "content": "oi"},
            {"role": "agent", "content": "olá"},
        ]
        servidor.state.agent_id = "general"
        servidor.state.agent_info = {"id": "general"}
        servidor.state.model = "gemma4:cloud"
        servidor._registrar_uso(sid, 900_000, 0)
        return store, sid

    def test_comprime_e_zera_cota(self, amb, monkeypatch):
        servidor, cliente, tmp = amb
        store, sid = self._preparar(servidor, tmp)

        def fake_save(*args, **kwargs):
            store.save_summary(sid, "resumo feito")
            return sid

        monkeypatch.setattr(servidor, "_save_session", fake_save)

        r = cliente.post("/api/session/compress", json={"session_id": sid})
        dados = r.get_json()

        assert r.status_code == 200
        assert dados["session_id"] == sid
        assert dados["compressed_upto"] == store.get_turns(sid)[-1]["id"]
        assert store.get_session(sid)["summary"] == "resumo feito"
        assert servidor._uso_da_sessao(sid)["entrada"] == 0
        assert "[contexto comprimido" in servidor.state.history[0]["content"]
        store.close()

    def test_resumo_falhou_502(self, amb, monkeypatch):
        servidor, cliente, tmp = amb
        store, sid = self._preparar(servidor, tmp)
        monkeypatch.setattr(servidor, "_save_session",
                            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("sem modelo")))

        r = cliente.post("/api/session/compress", json={"session_id": sid})

        assert r.status_code == 502
        assert "começar uma nova" in r.get_json()["error"]
        store.close()

    def test_sem_historico_400(self, amb):
        servidor, cliente, _ = amb
        servidor.state.session_id = 12
        servidor.state.history = []

        assert cliente.post("/api/session/compress", json={}).status_code == 400

    def test_exige_login(self, amb, monkeypatch):
        servidor, cliente, _ = amb
        monkeypatch.setattr(servidor, "_is_authenticated", lambda: False)

        assert cliente.post("/api/session/compress", json={}).status_code == 401