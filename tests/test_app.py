"""O app.py: só aceita webhook assinado pela Meta; o usuário nunca fica sem resposta quando algo
falha; o que não é texto (reação, áudio, imagem...) é tratado antes dos agentes; nada de telefone
nem texto nos logs; e a página de resultados sai com cabeçalhos que não deixam guardá-la nem embuti-la.

Passa pelo caminho de uma mensagem inteiro — trava do usuário, termos, agente, envio — com o banco
em memória, o Gemini falso e um WhatsApp falso que só anota o que seria enviado.
"""
import asyncio
import hashlib
import hmac
import json
import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import agent.config

# importar agent.app liga o Sentry se o .env da máquina tiver SENTRY_DSN: desliga antes
agent.config.settings.sentry_dsn = ""

from agent import app, terms  # noqa: E402
from agent.models import Base, ChatMessage, User  # noqa: E402
from agent.observability import pseudonym  # noqa: E402
from agent.providers.meta import MetaProvider  # noqa: E402
from agent.repos import plan_repo, session_repo  # noqa: E402
from agent.schemas.meta_schema import IncomingMessage  # noqa: E402
from agent.signing import sign_result_link  # noqa: E402
from agent.tools import session as session_tools  # noqa: E402

PHONE = "5586999990001"


class FakeWhatsApp:
    """Anota cada envio como (tipo, texto). `fail_on` faz os envios daqueles tipos falharem."""

    def __init__(self, fail_on=()):
        self.sent: list[tuple[str, str]] = []
        self.read: list[str] = []  # ids marcados como lidos
        self.fail_on = set(fail_on)

    def _send(self, kind, text):
        if kind in self.fail_on:
            raise RuntimeError(f"a Meta recusou o envio ({kind})")
        self.sent.append((kind, text))

    def mark_as_read_with_typing(self, message_id): self.read.append(message_id)
    def send_message(self, to, text): self._send("text", text)
    def send_interactive_buttons(self, to, text, buttons): self._send("buttons", text)
    def send_interactive_list(self, to, text, label, rows): self._send("list", text)
    def send_cta_url_button(self, to, text, button_text, url): self._send("cta", text)


@pytest.fixture
def banco(monkeypatch):
    """Banco em memória no lugar do SessionLocal do app (e do llm_usage, que grava o consumo)."""
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    event.listen(engine, "connect", lambda conn, _record: conn.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(app, "SessionLocal", Session)
    monkeypatch.setattr("agent.llm_usage.SessionLocal", Session)
    yield Session
    engine.dispose()


@pytest.fixture
def whatsapp(monkeypatch):
    def _install(**kwargs) -> FakeWhatsApp:
        fake = FakeWhatsApp(**kwargs)
        monkeypatch.setattr(app, "provider", fake)
        return fake
    return _install


def criar_usuario(Session, state="idle", com_plano=False, treino_aberto=False) -> int | None:
    """Usuário que já aceitou os termos. Devolve o id do exercício do plano (se houver)."""
    with Session.begin() as db:
        user = User(phone_number=PHONE, state=state, terms_version=terms.TERMS_VERSION, onboarding_completed=True)
        db.add(user)
        db.flush()
        if not com_plano:
            return None
        plan = plan_repo.save_plan(db, user, {"name": "Peito", "items": [{"name": "Supino", "target_sets": 3}]})
        if treino_aberto:
            session_repo.start_session(db, user, plan.id)
        return plan_repo.get_plan_exercises(db, plan.id)[0][1].id


def situacao(Session) -> tuple[str | None, list[str]]:
    """(estado do usuário, papéis das mensagens gravadas). Estado None: o usuário nem foi criado."""
    with Session() as db:
        user = db.scalar(select(User).where(User.phone_number == PHONE))
        if user is None:
            return None, []
        roles = [m.role for m in db.scalars(select(ChatMessage).order_by(ChatMessage.id))]
        return user.state, roles


def enviar(text=None, tipo="text", message_id="wamid.1"):
    app._process_and_reply(IncomingMessage(PHONE, tipo, text=text, message_id=message_id))


@pytest.fixture
def menus(monkeypatch):
    """Conta as chamadas à LLM dos menus (idle_menu) — o caminho que uma mensagem vazia fazia."""
    chamadas = []
    monkeypatch.setattr("agent.shared._generate", lambda prompt: chamadas.append(prompt) or "menu")
    return chamadas


def recebida(message: dict):
    """O webhook da Meta com uma mensagem, interpretado pelo provider de verdade."""
    payload = {"entry": [{"changes": [{"value": {"messages": [{"from": PHONE, "id": "wamid.9", **message}]}}]}]}
    return asyncio.run(MetaProvider("token", "phone-id", "verify").parse_incoming(payload))


# ---------------------------------------------------------------- falha no processamento

def test_erro_inesperado_no_agente_avisa_o_usuario(banco, whatsapp, gemini, monkeypatch):
    """Uma ferramenta quebra de um jeito que o agente não trata (um bug, não argumento inválido):
    a mensagem é desfeita, mas o usuário recebe o aviso em vez de ficar sem resposta."""
    ex = criar_usuario(banco, state="session", com_plano=True, treino_aberto=True)
    zap = whatsapp()

    def log_sets_com_bug(*_args, **_kwargs):
        raise RuntimeError("bug simulado na ferramenta")

    monkeypatch.setitem(session_tools.TOOL_IMPLS, "log_sets", log_sets_com_bug)
    gemini.script(gemini.call("log_sets", exercise_id=f"ex:{ex}", sets=[{"weight_kg": 80, "reps": 8}]))

    enviar("supino 80kg 8 reps")

    assert zap.sent == [("text", app.ERROR_TEXT)]
    assert situacao(banco) == ("session", [])  # nada foi gravado: dá pra mandar de novo


def test_erro_do_pedido_no_gemini_avisa_o_usuario(banco, whatsapp, gemini):
    criar_usuario(banco)
    zap = whatsapp()
    gemini.script(gemini.error(400, "pedido inválido"))

    enviar("quero ver meus planos")

    assert zap.sent == [("text", app.ERROR_TEXT)]


def test_llm_indisponivel_continua_avisando(banco, whatsapp, gemini):
    criar_usuario(banco)
    zap = whatsapp()
    gemini.script(*[gemini.error(503)] * 4)

    enviar("quero ver meus planos")

    assert zap.sent == [("text", app.ERROR_TEXT)]


def test_modelo_principal_descontinuado_quem_responde_e_o_reserva(banco, whatsapp, gemini):
    criar_usuario(banco)
    zap = whatsapp()
    fake = gemini.script(gemini.error(404, "model not found"), gemini.text("Você ainda não tem planos salvos."))

    enviar("quero ver meus planos")

    assert fake.models_used() == [app.llm_call.PRIMARY_MODEL, app.llm_call.FALLBACK_MODEL]
    assert zap.sent == [("text", "Você ainda não tem planos salvos.")]


# ---------------------------------------------------------------- falha no envio

def test_falha_ao_enviar_a_resposta_avisa_o_usuario(banco, whatsapp, gemini):
    """A lista de treinos é recusada pelo WhatsApp depois que o estado já mudou: o usuário ao menos
    fica sabendo que algo deu errado."""
    criar_usuario(banco, com_plano=True)
    zap = whatsapp(fail_on={"list"})
    gemini.script(gemini.call("start_session"))

    enviar("bora treinar")

    assert zap.sent == [("text", app.ERROR_TEXT)]
    assert situacao(banco)[0] == "session_setup"


def test_se_ate_o_aviso_falha_nada_quebra(banco, whatsapp, gemini):
    """WhatsApp fora do ar: nem a resposta nem o aviso saem, e a tarefa termina sem exceção."""
    criar_usuario(banco)
    zap = whatsapp(fail_on={"text"})
    gemini.script(gemini.text("oi"))

    enviar("oi")  # não levanta

    assert zap.sent == []


# ---------------------------------------------------------------- sem falha

def test_resposta_normal_nao_manda_aviso(banco, whatsapp, gemini):
    criar_usuario(banco)
    zap = whatsapp()
    gemini.script(gemini.text("Você ainda não tem planos salvos."))

    enviar("quero ver meus planos")

    assert zap.sent == [("text", "Você ainda não tem planos salvos.")]


# ---------------------------------------------------------------- reação: ignorada

def test_reacao_e_reconhecida_pelo_provider():
    msg = recebida({"type": "reaction", "reaction": {"message_id": "wamid.bot", "emoji": "👍"}})
    assert (msg.message_type, msg.text) == ("reaction", None)


def test_reacao_nao_recebe_resposta_nem_chega_no_agente(banco, whatsapp, menus):
    criar_usuario(banco)
    zap = whatsapp()

    app._process_and_reply(recebida({"type": "reaction", "reaction": {"message_id": "wamid.bot", "emoji": "👍"}}))

    assert zap.sent == [] and menus == []
    assert zap.read == []  # o "digitando..." apareceria sem resposta nenhuma depois
    assert situacao(banco) == ("idle", [])


# ---------------------------------------------------------------- áudio, imagem e outros: aviso fixo

@pytest.mark.parametrize("message", [
    {"type": "audio", "audio": {"id": "m1", "mime_type": "audio/ogg"}},
    {"type": "image", "image": {"id": "m2", "mime_type": "image/jpeg"}},
    {"type": "sticker", "sticker": {"id": "m3"}},
    {"type": "location", "location": {"latitude": -5.09, "longitude": -42.8}},
])
def test_o_que_nao_e_texto_recebe_o_aviso_fixo_sem_llm(banco, whatsapp, menus, message):
    criar_usuario(banco)
    zap = whatsapp()

    app._process_and_reply(recebida(message))

    assert zap.sent == [("text", app.TEXT_ONLY_TEXT)]
    assert zap.read == ["wamid.9"]
    assert menus == []
    assert situacao(banco) == ("idle", [])  # nada gravado, estado igual


def test_audio_no_meio_do_treino_nao_mexe_no_treino(banco, whatsapp):
    criar_usuario(banco, state="session", com_plano=True, treino_aberto=True)
    zap = whatsapp()

    enviar(tipo="audio")

    assert zap.sent == [("text", app.TEXT_ONLY_TEXT)]
    assert situacao(banco) == ("session", [])


def test_varias_figurinhas_nao_gastam_llm(banco, whatsapp, menus):
    """Antes, cada figurinha no menu gerava um menu com a LLM e não contava no limite diário."""
    criar_usuario(banco)
    zap = whatsapp()

    for i in range(40):
        enviar(tipo="unknown", message_id=f"wamid.s{i}")

    assert menus == [] and len(zap.sent) == 40


def test_aviso_de_so_texto_falhando_nao_quebra(banco, whatsapp):
    zap = whatsapp(fail_on={"text"})
    enviar(tipo="audio")  # não levanta
    assert zap.sent == []


def test_quem_ainda_nao_existe_e_manda_audio_so_recebe_o_aviso(banco, whatsapp):
    """O usuário nem é criado: as boas-vindas vêm na primeira mensagem de texto."""
    zap = whatsapp()

    enviar(tipo="audio")

    assert zap.sent == [("text", app.TEXT_ONLY_TEXT)]
    assert situacao(banco) == (None, [])


def test_toque_em_botao_continua_chegando_no_agente(banco, whatsapp, gemini):
    """interactive (botão/lista) é entendido: segue pro fluxo normal."""
    criar_usuario(banco, com_plano=True)
    zap = whatsapp()
    gemini.script(gemini.call("start_session"))

    app._process_and_reply(IncomingMessage(PHONE, "interactive", text="Começar treino", message_id="wamid.b"))

    assert zap.sent[0][0] == "list"  # a lista de treinos, resposta do agente


# ---------------------------------------------------------------- webhook: só com a assinatura da Meta

SEGREDO = "segredo-de-teste-do-app"


class WhatsAppAssinado(MetaProvider):
    """O provider de verdade (confere a assinatura e interpreta o JSON), só com os envios anotados."""

    def __init__(self, app_secret=SEGREDO):
        super().__init__("token", "phone-id", "verify", app_secret=app_secret)
        self.sent: list[str] = []

    def mark_as_read_with_typing(self, message_id): pass
    def send_message(self, to, text): self.sent.append(text)
    def send_interactive_buttons(self, to, text, buttons): self.sent.append(text)
    def send_interactive_list(self, to, text, label, rows): self.sent.append(text)
    def send_cta_url_button(self, to, text, button_text, url): self.sent.append(text)


def corpo(texto="oi", telefone=PHONE) -> bytes:
    """O JSON como a Meta manda: acentos escapados (\\u00e9), que é o que ela assina."""
    msg = {"from": telefone, "id": "wamid.w1", "type": "text", "text": {"body": texto}}
    return json.dumps({"entry": [{"changes": [{"value": {"messages": [msg]}}]}]}).encode()


def assinatura(body: bytes, segredo: str = SEGREDO) -> str:
    return "sha256=" + hmac.new(segredo.encode(), body, hashlib.sha256).hexdigest()


def postar(body: bytes, header: str | None):
    headers = {"content-type": "application/json"}
    if header is not None:
        headers["x-hub-signature-256"] = header
    return TestClient(app.app).post("/webhook/whatsapp", content=body, headers=headers)


@pytest.fixture
def meta(monkeypatch):
    def _install(**kwargs) -> WhatsAppAssinado:
        fake = WhatsAppAssinado(**kwargs)
        monkeypatch.setattr(app, "provider", fake)
        return fake
    return _install


def test_webhook_assinado_e_processado(banco, meta, gemini):
    criar_usuario(banco)
    zap = meta()
    gemini.script(gemini.text("Oi! Bora treinar?"))
    body = corpo("oi, tudo bem? é sério")

    r = postar(body, assinatura(body))

    assert r.status_code == 200
    assert zap.sent == ["Oi! Bora treinar?"]


@pytest.mark.parametrize("header", [
    None,                                    # sem assinatura: o ataque da prova de conceito
    "sha256=" + "0" * 64,                    # assinatura inventada
    assinatura(corpo("oi"), "outro-segredo"),  # assinada com outra chave
    "sha1=abc",                              # formato antigo
])
def test_webhook_sem_assinatura_valida_e_recusado_sem_tocar_no_banco(banco, meta, header):
    zap = meta()

    r = postar(corpo("oi"), header)

    assert r.status_code == 401
    assert zap.sent == [] and situacao(banco) == (None, [])  # o usuário nem foi criado


def test_webhook_com_corpo_alterado_depois_de_assinado_e_recusado(banco, meta):
    meta()
    assinado = corpo("oi")

    r = postar(corpo("exclui meu plano"), assinatura(assinado))

    assert r.status_code == 401


def test_webhook_aceite_dos_termos_forjado_nao_passa(banco, meta):
    """A prova de conceito da auditoria: o botão de aceite em nome de outra pessoa, sem assinatura."""
    meta()
    msg = {"from": PHONE, "id": "wamid.f", "type": "interactive",
           "interactive": {"type": "button_reply", "button_reply": {"id": terms.ACCEPT_BUTTON, "title": "x"}}}
    body = json.dumps({"entry": [{"changes": [{"value": {"messages": [msg]}}]}]}).encode()

    assert postar(body, None).status_code == 401
    assert situacao(banco) == (None, [])


def test_sem_segredo_configurado_recusa_tudo(banco, meta):
    """Sem META_APP_SECRET o bot para, em vez de voltar a aceitar qualquer requisição."""
    meta(app_secret="")
    body = corpo("oi")

    assert postar(body, assinatura(body, "")).status_code == 401


# ---------------------------------------------------------------- logs sem telefone nem texto

def test_log_do_recebimento_nao_tem_telefone_nem_texto(banco, meta, gemini, caplog):
    criar_usuario(banco)
    meta()
    gemini.script(gemini.text("ok"))
    body = corpo("tenho hérnia de disco")
    caplog.set_level(logging.INFO)

    postar(body, assinatura(body))

    assert PHONE not in caplog.text and "hérnia" not in caplog.text
    assert f"de={pseudonym(PHONE)}" in caplog.text and "texto=<21 caracteres>" in caplog.text


def test_log_de_quem_ainda_nao_aceitou_tambem_nao_tem_o_texto(banco, meta, caplog):
    """A Política promete não guardar o conteúdo antes do aceite — o log do servidor incluído."""
    meta()
    body = corpo("meu nome é Maria")
    caplog.set_level(logging.INFO)

    postar(body, assinatura(body))

    assert "Maria" not in caplog.text and PHONE not in caplog.text


# ---------------------------------------------------------------- documentação automática desligada

@pytest.mark.skipif(app.settings.enable_docs, reason="ENABLE_DOCS=1 no .env desta máquina")
@pytest.mark.parametrize("rota", ["/docs", "/redoc", "/openapi.json"])
def test_documentacao_automatica_desligada(rota):
    assert TestClient(app.app).get(rota).status_code == 404


# ---------------------------------------------------------------- página de resultados

def test_pagina_de_resultados_nao_pode_ser_guardada_nem_embutida(banco):
    criar_usuario(banco)
    with banco() as db:
        user_id = db.scalar(select(User.id).where(User.phone_number == PHONE))
    link = sign_result_link(user_id)

    r = TestClient(app.app).get("/webhook/dashboard", params=link)

    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-frame-options"] == "DENY"
    assert PHONE not in r.text and "(86) 9••••-0001" in r.text


@pytest.mark.parametrize("params", [{"user_id": "1", "exp": "1", "sig": "x"}, {}])
def test_link_invalido_tambem_sai_sem_cache(banco, params):
    r = TestClient(app.app).get("/webhook/dashboard", params=params)

    assert r.status_code == 403 and r.headers["cache-control"] == "no-store"
