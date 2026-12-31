"""O que sai pro Sentry e pros logs do servidor (agent/observability.py)."""
import logging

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


def registro_de_acesso(caminho: str) -> logging.LogRecord:
    """Uma linha do log de acesso no formato do uvicorn."""
    return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                             ("1.2.3.4:5555", "GET", caminho, "1.1", 200), None)


def test_log_de_acesso_nao_guarda_o_link_assinado():
    record = registro_de_acesso("/webhook/dashboard?user_id=7&exp=1767225600&sig=abc123")

    observability.HideQueryString().filter(record)

    assert record.getMessage() == '1.2.3.4:5555 - "GET /webhook/dashboard HTTP/1.1" 200'


def test_log_de_acesso_nao_guarda_o_verify_token_da_meta():
    record = registro_de_acesso("/webhook/whatsapp?hub.mode=subscribe&hub.verify_token=segredo&hub.challenge=1")

    observability.HideQueryString().filter(record)

    assert "segredo" not in record.getMessage()


def test_log_que_nao_e_de_acesso_passa_igual():
    record = logging.LogRecord("agent", logging.INFO, "", 0, "texto %s", ("qualquer?coisa",), None)

    assert observability.HideQueryString().filter(record) is True
    assert record.getMessage() == "texto qualquer?coisa"
