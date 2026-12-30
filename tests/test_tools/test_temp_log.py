"""Testes do registro de uso das tools temporárias (temp_log)."""

from datetime import datetime

from tools import create_temp_tool, temp_log

_HEADER = (
    "# Temp Tools Log\n\n"
    "| tool | criada | usos | último uso |\n"
    "|------|--------|------|------------|\n"
)


def _log_com(tmp_path, monkeypatch, linhas=""):
    caminho = tmp_path / "temp-log.md"
    caminho.write_text(_HEADER + linhas, encoding="utf-8")
    monkeypatch.setattr(temp_log, "TEMP_LOG", caminho)
    return caminho


def _data_fixa(monkeypatch):
    class _DatetimeFixo:
        @classmethod
        def now(cls):
            return datetime(2026, 1, 2, 10, 0, 0)

    monkeypatch.setattr(temp_log, "datetime", _DatetimeFixo)


def test_temp_log_usa_o_mesmo_arquivo_que_create_temp_tool():
    """Regressão: o uso deve cair no mesmo log em que a tool é criada."""
    assert temp_log.TEMP_LOG == create_temp_tool.TEMP_LOG


def test_run_incrementa_uso_e_atualiza_ultimo_uso(tmp_path, monkeypatch):
    caminho = _log_com(tmp_path, monkeypatch, "| calc | 2026-01-01 | 1 | - |\n")
    _data_fixa(monkeypatch)

    resultado = temp_log.run("calc")

    assert resultado == "Uso registrado: 'calc' (2x)."
    assert "| calc | 2026-01-01 | 2 | 2026-01-02 |" in caminho.read_text(encoding="utf-8")


def test_run_adiciona_tool_que_ainda_nao_esta_no_log(tmp_path, monkeypatch):
    caminho = _log_com(tmp_path, monkeypatch)
    _data_fixa(monkeypatch)

    resultado = temp_log.run("nova_tool")

    assert resultado == "Uso registrado: 'nova_tool' (1x)."
    assert "| nova_tool | ? | 1 | 2026-01-02 |" in caminho.read_text(encoding="utf-8")


def test_run_sem_log_retorna_mensagem_sem_excecao(tmp_path, monkeypatch):
    monkeypatch.setattr(temp_log, "TEMP_LOG", tmp_path / "nao-existe.md")

    assert temp_log.run("calc") == "temp-log.md não encontrado. Tool 'calc' não registrada."


def test_aviso_de_promocao_ao_atingir_o_limite(tmp_path, monkeypatch):
    _log_com(tmp_path, monkeypatch, "| calc | 2026-01-01 | 4 | - |\n")
    _data_fixa(monkeypatch)

    resultado = temp_log.run("calc")

    assert "(5x)" in resultado
    assert "/promover calc" in resultado
