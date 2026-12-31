"""O que sai pro Sentry e pros logs do servidor (agent/observability.py)."""
from agent import observability


def test_sentry_nao_recebe_as_variaveis_locais(monkeypatch):
    """As variáveis locais carregam o prompt, o histórico da conversa (ctx.history) e o JSON do
    webhook com o nome do perfil — nenhum filtro por nome de variável pegaria tudo."""
    recebido = {}
    monkeypatch.setattr(observability.settings, "sentry_dsn", "https://chave@exemplo.ingest.sentry.io/1")
    monkeypatch.setattr(observability.sentry_sdk, "init", lambda **kwargs: recebido.update(kwargs))

    observability.init_sentry()

    assert recebido["include_local_variables"] is False
    assert recebido["send_default_pii"] is False
    assert recebido["max_request_body_size"] == "never"


def test_sem_dsn_o_sentry_fica_desligado(monkeypatch):
    chamado = []
    monkeypatch.setattr(observability.settings, "sentry_dsn", "")
    monkeypatch.setattr(observability.sentry_sdk, "init", lambda **kwargs: chamado.append(kwargs))

    observability.init_sentry()

    assert chamado == []

