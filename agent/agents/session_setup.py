"""Agente de tool-calling pro estado `session_setup`."""
import logging

from google.genai import types

from agent import llm_call
from agent.shared import (
    ARNALDO_STYLE_RULES,
    SESSION_SETUP_FEATURES,
    _fix_whatsapp_bold,
    arnaldo_header,
    plans_with_ids,
    enter_idle,
    enter_planning,
)
from agent.schemas.replies import TextReply

from ..tools import session_setup as tools_mod
from ..context.session_setup import build_context

logger = logging.getLogger("agent.session_setup")

_TEMPERATURE = 0.1
_MAX_TOOL_ROUNDS = 3


def _system_prompt(ctx) -> str:
    return (
        arnaldo_header("escolhendo como começar o treino de agora.", SESSION_SETUP_FEATURES)
        + f"Planos de treino salvos, com os IDs entre colchetes: {plans_with_ids(ctx.plans)}\n\n"
        f"Últimas mensagens trocadas com a pessoa, para contexto (pode estar vazio):\n{ctx.history}\n\n"
        "Regras importantes:\n"
        "- Pra se referir a um plano específico, use SEMPRE o plan_id exato oferecido pela "
        "ferramenta, nunca invente um ID.\n"
        "- Se a pessoa quer treinar livre, chame start_free_session.\n"
        "- Se a pessoa quer seguir um plano salvo específico, chame start_session_with_plan.\n"
        "- Se a pessoa quer voltar/desistir, chame go_back.\n"
        "- Se a pessoa claramente quer mexer nos planos em vez de treinar agora, chame go_to_planning.\n"
        "- Se a pessoa perguntar sobre resultados/progresso/histórico de treinos, não existe ferramenta "
        "pra isso aqui: responda em texto explicando que pra ver os resultados a pessoa precisa "
        "terminar de escolher o treino (ou voltar) e chegar no menu principal.\n"
        "- Sua resposta final só pode afirmar o que uma ferramenta confirmou.\n"
        "- NUNCA mencione o identificador técnico (como 'plan:1') na resposta final; fale sempre "
        "só pelo nome.\n"
        "- Se não entender, peça pra escolher entre *Treinar com um plano* (citando os nomes dos "
        "planos salvos) ou *Treino livre*.\n"
        + ARNALDO_STYLE_RULES
    )


def handle(db, user, text, button_id=None):
    if not text:
        ctx = build_context(db, user)
        plans_line = ", ".join(p.name for p in ctx.plans) or "nenhum plano salvo"
        return TextReply(f"Qual treino vamos fazer? Planos salvos: {plans_line}, ou *treino livre*."), "session_setup"

    client = llm_call.make_client()
    contents = [types.Content(role="user", parts=[types.Part(text=text)])]

    for _round in range(_MAX_TOOL_ROUNDS):
        ctx = build_context(db, user)
        declarations = tools_mod.build_declarations(ctx)
        config = types.GenerateContentConfig(
            system_instruction=_system_prompt(ctx),
            temperature=_TEMPERATURE,
            tools=[types.Tool(function_declarations=declarations)],
        )
        response = llm_call.generate(client, contents=contents, config=config, label="session_setup")
        candidate = response.candidates[0] if response.candidates else None
        parts = candidate.content.parts if (candidate and candidate.content and candidate.content.parts) else []
        function_calls = [p.function_call for p in parts if p.function_call is not None]

        if not function_calls:
            final_text = _fix_whatsapp_bold((response.text or "").strip() or "🤔 Não consegui entender, pode repetir?")
            return TextReply(final_text), "session_setup"

        fc = function_calls[0]
        args = dict(fc.args or {})
        logger.info("agent.session_setup tool_call user=%s name=%s args=%s", user.phone_number, fc.name, args)

        if fc.name == "go_back":
            return enter_idle(db, user)
        if fc.name == "go_to_planning":
            return enter_planning(db, user)

        impl = tools_mod.TOOL_IMPLS.get(fc.name)
        if impl is None:
            result = {"ok": False, "error": f"Ferramenta desconhecida: {fc.name}"}
        else:
            try:
                result = impl(db, user, ctx, **args)
            # argumento fora do formato (ex.: carga "80kg", série que não é objeto): o erro
            # volta pra LLM corrigir, em vez de derrubar a mensagem inteira
            except (TypeError, ValueError, AttributeError) as exc:
                result = {"ok": False, "error": f"Argumentos inválidos para {fc.name}: {exc}"}

        logger.info("agent.session_setup tool_result user=%s name=%s result=%s", user.phone_number, fc.name, result)

        if result.get("ok") and result.get("next_state") == "session":
            plan_name = result.get("plan_name")
            title = f"Treino *{plan_name}*" if plan_name else "Treino livre"
            msg = (
                f"💪 {title} iniciado! Bora!\n\n"
                "*Registrar séries*: me manda o exercício, a carga e as repetições "
                "(ex.: supino 80kg 8 reps)\n"
                + ("*Ver desempenho anterior*: pergunta como foi da última vez num exercício\n" if plan_name else "")
                + "*Finalizar treino*: é só avisar quando acabar"
            )
            return TextReply(msg), "session"

        contents.append(candidate.content)
        response_parts = [types.Part(function_response=types.FunctionResponse(name=fc.name, response=result))]
        contents.append(types.Content(role="user", parts=response_parts))

    return TextReply("🤔 Tive dificuldade pra processar isso, pode tentar de novo?"), "session_setup"
