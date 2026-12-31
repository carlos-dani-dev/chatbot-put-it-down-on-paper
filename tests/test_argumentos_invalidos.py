"""Argumentos fora do formato vindos da LLM (ex.: carga "80kg", série que não é objeto, plan_id
numérico): em todos os agentes o erro volta pra LLM como resultado da ferramenta, pra ela corrigir
ou explicar, em vez de derrubar a mensagem inteira. E carga com vírgula decimal ("80,5") é aceita.
"""
from decimal import Decimal

from sqlalchemy import select

from agent.agents import idle as idle_agent
from agent.agents import planning as planning_agent
from agent.agents import session as session_agent
from agent.agents import session_setup as session_setup_agent
from agent.context.session import build_context
from agent.models import WorkoutSet
from agent.repos import session_repo
from agent.tools import session as session_tools


def series(db):
    return db.scalars(select(WorkoutSet)).all()


def erro_devolvido(fake, tool: str) -> str:
    """O erro que o código devolveu pra LLM na 2ª chamada, como resultado da ferramenta."""
    result = fake.tool_results(1)[tool]
    assert result["ok"] is False
    return result["error"]


# ---------------------------------------------------------------- vírgula decimal

def test_carga_com_virgula_decimal_e_registrada(db, user, start_workout):
    ws = start_workout()

    r = session_tools.log_sets(db, user, ws, build_context(db, user, ws), exercise_id="new",
                               new_exercise_name="Supino", sets=[{"weight_kg": "80,5", "reps": 8}])

    assert r["ok"] is True and r["sets_logged"] == [{"weight_kg": 80.5, "reps": 8}]
    assert [s.weight_kg for s in series(db)] == [Decimal("80.5")]


def test_carga_com_ponto_e_numero_continuam_iguais(db, user, start_workout):
    ws = start_workout()

    r = session_tools.log_sets(db, user, ws, build_context(db, user, ws), exercise_id="new",
                               new_exercise_name="Supino", sets=[{"weight_kg": "62.5", "reps": 8},
                                                                 {"weight_kg": 70, "reps": 6}])

    assert r["sets_logged"] == [{"weight_kg": 62.5, "reps": 8}, {"weight_kg": 70.0, "reps": 6}]


# ---------------------------------------------------------------- session

def test_session_carga_que_nao_e_numero_volta_pra_llm(db, user, start_workout, make_plan, gemini, exercise_id):
    ws = start_workout(make_plan())
    ex = exercise_id(build_context(db, user, ws), "Agachamento livre")
    fake = gemini.script(
        gemini.call("log_sets", exercise_id=ex, sets=[{"weight_kg": "80kg", "reps": 8}]),
        gemini.text("Não entendi a carga, pode mandar só o número?"),
    )

    resposta, estado = session_agent.handle(db, user, "agachamento 80kg 8")

    assert erro_devolvido(fake, "log_sets").startswith("Argumentos inválidos para log_sets")
    assert (resposta.text, estado) == ("Não entendi a carga, pode mandar só o número?", "session")
    assert series(db) == []


def test_session_serie_que_nao_e_objeto_volta_pra_llm(db, user, start_workout, make_plan, gemini, exercise_id):
    ws = start_workout(make_plan())
    ex = exercise_id(build_context(db, user, ws), "Agachamento livre")
    fake = gemini.script(
        gemini.call("log_sets", exercise_id=ex, sets=["80kg x 8"]),  # AttributeError: str não tem .get
        gemini.text("Pode repetir a série?"),
    )

    resposta, _ = session_agent.handle(db, user, "agachamento 80kg 8")

    assert "Argumentos inválidos" in erro_devolvido(fake, "log_sets")
    assert resposta.text == "Pode repetir a série?" and series(db) == []


# ---------------------------------------------------------------- planning

def test_planning_series_que_nao_sao_numero_voltam_pra_llm(db, user, gemini):
    fake = gemini.script(
        gemini.call("add_to_draft", name="Peito", exercises=[{"name": "Supino", "target_sets": "3 séries"}]),
        gemini.text("Quantas séries de supino?"),
    )

    resposta, estado = planning_agent.handle(db, user, "plano peito: supino 3 séries")

    assert "Argumentos inválidos para add_to_draft" in erro_devolvido(fake, "add_to_draft")
    assert (resposta.text, estado) == ("Quantas séries de supino?", "planning")
    assert "plan_draft" not in (user.state_data or {})  # nada entrou no rascunho


# ---------------------------------------------------------------- idle

def test_idle_plan_id_numerico_volta_pra_llm(db, user, make_plan, gemini):
    plano = make_plan("Perna")
    fake = gemini.script(
        gemini.call("list_plan_exercises", plan_id=plano.id),  # int em vez de "plan:N": AttributeError
        gemini.text("Qual plano você quer ver?"),
    )

    resposta, estado = idle_agent.handle(db, user, "o que tem no perna?")

    assert "Argumentos inválidos para list_plan_exercises" in erro_devolvido(fake, "list_plan_exercises")
    assert (resposta.text, estado) == ("Qual plano você quer ver?", "idle")


# ---------------------------------------------------------------- session_setup

def test_session_setup_plan_id_numerico_volta_pra_llm(db, user, make_plan, gemini):
    plano = make_plan("Perna")
    fake = gemini.script(
        gemini.call("start_session_with_plan", plan_id=plano.id),
        gemini.text("Qual treino vamos fazer?"),
    )

    resposta, estado = session_setup_agent.handle(db, user, "vou de perna")

    assert "Argumentos inválidos para start_session_with_plan" in erro_devolvido(fake, "start_session_with_plan")
    assert (resposta.text, estado) == ("Qual treino vamos fazer?", "session_setup")
    assert session_repo.get_open_session(db, user) is None
