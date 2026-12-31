"""O usuário nunca fica sem resposta quando algo falha (agent/app.py, `_process_and_reply`).

Passa pelo caminho de uma mensagem inteiro — trava do usuário, termos, agente, envio — com o banco
em memória, o Gemini falso e um WhatsApp falso que só anota o que seria enviado.
"""
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import agent.config

# importar agent.app liga o Sentry se o .env da máquina tiver SENTRY_DSN: desliga antes
agent.config.settings.sentry_dsn = ""

from agent import app, terms  # noqa: E402
from agent.models import Base, ChatMessage, User  # noqa: E402
from agent.repos import plan_repo, session_repo  # noqa: E402
from agent.schemas.meta_schema import IncomingMessage  # noqa: E402
from agent.tools import session as session_tools  # noqa: E402

PHONE = "5586999990001"


class FakeWhatsApp:
    """Anota cada envio como (tipo, texto). `fail_on` faz os envios daqueles tipos falharem."""

    def __init__(self, fail_on=()):
        self.sent: list[tuple[str, str]] = []
        self.fail_on = set(fail_on)

    def _send(self, kind, text):
        if kind in self.fail_on:
            raise RuntimeError(f"a Meta recusou o envio ({kind})")
        self.sent.append((kind, text))

    def mark_as_read_with_typing(self, _message_id): pass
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


def situacao(Session) -> tuple[str, list[str]]:
    """(estado do usuário, papéis das mensagens gravadas)."""
    with Session() as db:
        user = db.scalar(select(User).where(User.phone_number == PHONE))
        roles = [m.role for m in db.scalars(select(ChatMessage).order_by(ChatMessage.id))]
        return user.state, roles


def enviar(text=None, tipo="text"):
    app._process_and_reply(IncomingMessage(PHONE, tipo, text=text, message_id="wamid.1"))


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

