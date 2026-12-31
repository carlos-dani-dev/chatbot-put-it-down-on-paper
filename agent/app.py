"""Webhook da Meta despachando pelo roteador agêntico (`agent/router.py`) —
cada estado do chatbot é tratado por um agente de tool-calling (ver `agent/agents/`).

Rodar com:
    poetry run uvicorn agent.app:app --port 8001
"""
import json
import logging
from datetime import datetime, timezone

from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from agent.config import get_provider, settings
from agent.database import engine, SessionLocal
from .commands import handle_universal_command
from agent.models import Base, User
from agent.repos import chat_message_repo
from agent.repos.user_repo import get_or_create_locked_user
from agent.schemas.replies import ButtonsReply, CtaUrlReply, ListReply, MultiTextReply

from . import billing, llm_call, terms
from .clients.mercadopago import verify_webhook_signature
from .dashboard import build_dashboard_context
from .llm_usage import end_turn, start_turn
from .router import handle_message
from .signing import verify_result_link

import sentry_sdk

from .observability import init_sentry, install_access_log_filter, pseudonym

init_sentry()  # antes de criar o app; com filtro de dados pessoais (ver agent/observability.py)
install_access_log_filter()  # o log de acesso do uvicorn sem a query (link assinado, verify_token)

templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))


logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("agent-app")
provider = get_provider()
if not settings.meta_app_secret:
    logger.error("[agent] META_APP_SECRET não configurado: todas as mensagens do WhatsApp serão recusadas")

app = FastAPI(
    title="Chatbot (agent, tool-calling)",
    description="Chatbot de treino no WhatsApp — cada estado tratado por um agente de tool-calling",
    version="0.1.0",
    docs_url="/docs" if settings.enable_docs else None,
    redoc_url="/redoc" if settings.enable_docs else None,
    openapi_url="/openapi.json" if settings.enable_docs else None,
)

app.mount("/static", StaticFiles(directory=str(Path(__file__).resolve().parent / "static")), name="static")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _process(from_number: str, text: str | None, button_id: str | None = None, message_id: str | None = None):
    start_turn(from_number)
    llm_call.start_message()
    try:
        return _process_turn(from_number, text, button_id, message_id)
    finally:
        end_turn()


def _process_turn(from_number: str, text: str | None, button_id: str | None, message_id: str | None):
    with SessionLocal.begin() as db:
        # trava o usuário até o fim desta mensagem: mensagens da mesma pessoa são processadas
        # uma de cada vez (ver get_or_create_locked_user); de pessoas diferentes, em paralelo
        user = get_or_create_locked_user(db, from_number)
        # erros desta mensagem ficam ligados ao user_id no Sentry (nunca ao telefone)
        sentry_sdk.set_user({"id": str(user.id)})
        user.last_message_at = datetime.now(timezone.utc)

        # antes do aceite dos termos o conteúdo do que a pessoa escreve não é gravado
        if text and terms.has_accepted(user):
            chat_message_repo.log_message(db, user, "user", text, wa_message_id=message_id)

        # o aceite vem antes de tudo: sem ele, nada chega na LLM nem gera Pix
        intercept_result = terms.terms_intercept(db, user, text, button_id)
        if intercept_result is None and button_id is None:
            # comandos vêm antes do limite: o /pro precisa funcionar justamente pra quem estourou
            intercept_result = handle_universal_command(db, user, text)
        if intercept_result is None:
            # vale também pra botões, que senão iriam direto pro agente (e pra LLM)
            intercept_result = billing.daily_limit_intercept(db, user)

        if intercept_result is not None:
            reply, next_state = intercept_result
        else:
            reply, next_state = handle_message(db, user, text, button_id)

        if reply is None:  # passou do limite e já foi avisado hoje: não responde
            return None
        chat_message_repo.log_message(db, user, "assistant", reply.text)
        user.state = next_state
        return reply


# vale pra qualquer falha: LLM fora do ar, erro no processamento ou no envio da resposta
ERROR_TEXT = "😕 Tive um problema pra processar isso agora. Tenta de novo em instantes?"


def _notify_error(to: str) -> None:
    """Avisa o usuário que algo falhou, pra ele não ficar sem resposta. Se o próprio aviso falhar
    (ex.: o WhatsApp fora do ar), só registra: não há mais o que fazer."""
    try:
        provider.send_message(to, ERROR_TEXT)
    except Exception:
        logger.exception(f"[agent] Falha ao avisar {pseudonym(to)} do erro")


# o que o bot entende: texto digitado e toque em botão/lista. O resto (áudio, imagem, figurinha,
# localização...) recebe este aviso fixo, sem LLM — antes ia pro agente como mensagem vazia e, no
# menu, gerava um menu com a LLM a cada figurinha, sem contar no limite diário
TEXT_ONLY_TEXT = "Por enquanto só entendo mensagens de texto 🙂"
_UNDERSTOOD_TYPES = ("text", "interactive")


def _process_and_reply(message):
    if message.message_type == "reaction":
        # um 👍 numa mensagem do bot não pede resposta. Nem marca como lida: o "digitando..." ficaria
        # aparecendo sem resposta nenhuma depois
        logger.info(f"[agent] Reação de {pseudonym(message.from_number)} ignorada")
        return

    if message.message_id:
        try:
            provider.mark_as_read_with_typing(message.message_id)
        except Exception:
            logger.exception(f"[agent] Falha ao marcar como lida/'digitando' para {pseudonym(message.from_number)}")

    if message.message_type not in _UNDERSTOOD_TYPES:
        logger.info(f"[agent] Mensagem do tipo {message.message_type} de {pseudonym(message.from_number)}: aviso de só texto")
        try:
            provider.send_message(message.from_number, TEXT_ONLY_TEXT)
        except Exception:
            logger.exception(f"[agent] Falha ao mandar o aviso de só texto para {pseudonym(message.from_number)}")
        return

    try:
        reply = _process(message.from_number, message.text, message.button_id, message.message_id)
        if reply is None:
            logger.info(f"[agent] Sem resposta para {pseudonym(message.from_number)} (limite diário, já avisado)")
            return
        if isinstance(reply, ButtonsReply):
            provider.send_interactive_buttons(message.from_number, reply.text, reply.buttons)
        elif isinstance(reply, ListReply):
            provider.send_interactive_list(message.from_number, reply.text, reply.button_label, reply.rows)
        elif isinstance(reply, CtaUrlReply):
            provider.send_cta_url_button(message.from_number, reply.text, reply.button_text, reply.url)
        elif isinstance(reply, MultiTextReply):
            for text in reply.texts:
                provider.send_message(message.from_number, text)
        else:
            provider.send_message(message.from_number, reply.text)
        logger.info(f"[agent] Resposta enviada para {pseudonym(message.from_number)}")
    except llm_call.LLMUnavailable:
        # os dois modelos falharam: a mensagem foi desfeita, mas o usuário não fica sem resposta
        logger.exception(f"[agent] LLM indisponível (principal e reserva) para {pseudonym(message.from_number)}")
        _notify_error(message.from_number)
    except Exception:
        # se a falha foi no processamento, a mensagem foi desfeita e dá pra mandar de novo; se foi no
        # envio, o estado já mudou e a resposta se perdeu — nos dois casos é melhor avisar que calar
        logger.exception(f"[agent] Falha ao processar/enviar a resposta para {pseudonym(message.from_number)}")
        _notify_error(message.from_number)


from fastapi.responses import JSONResponse
from sqlalchemy import text

@app.api_route("/healthy", methods=["GET", "HEAD"])
def health_check():
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception:
        logger.exception("[health] banco indisponível")
        return JSONResponse({"status": "Unhealthy", "database": "down"}, status_code=503)
    return {"status": "Healthy", "database": "ok"}



@app.get("/webhook/whatsapp")
async def verify_webhook(request: Request):
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")

    if mode == "subscribe" and token == settings.meta_verify_token:
        return PlainTextResponse(challenge, status_code=200)

    return PlainTextResponse("Forbidden", status_code=403)


@app.post("/webhook/whatsapp")
async def receive_wap_message(request: Request, background: BackgroundTasks):
    # a assinatura vale pros bytes exatos que a Meta mandou: confere antes de interpretar o JSON
    # (interpretar e serializar de novo mudaria os bytes, ex.: acentos que ela manda como \u00e9)
    body = await request.body()
    if not provider.verify_signature(body, request.headers.get("x-hub-signature-256")):
        logger.warning("[agent] Webhook do WhatsApp com assinatura inválida ou ausente: recusado")
        return PlainTextResponse("", status_code=401)

    try:
        raw_data = json.loads(body)
        message = await provider.parse_incoming(raw_data)
    except Exception:
        logger.exception("[agent] Falha ao interpretar o payload recebido")
        return PlainTextResponse("", status_code=200)

    if message is None:
        logger.info("[agent] Evento ignorado (status de entrega ou callback administrativo)")
        return PlainTextResponse("", status_code=200)

    logger.info(
        # nem o telefone nem o texto: o log do servidor guarda só o pseudônimo e o tamanho (o conteúdo de quem
        # aceitou os termos já fica em chat_messages; de quem não aceitou, a Política promete não guardar)
        f"[agent] Mensagem recebida | de={pseudonym(message.from_number)} | tipo={message.message_type} "
        f"| texto=<{len(message.text or '')} caracteres>"
    )

    background.add_task(_process_and_reply, message)
    return PlainTextResponse("", status_code=200)


def _notify_pro_activated(activated: billing.ProActivated) -> None:
    text = (
        "✅ Pagamento confirmado! Seu *Pro* está ativo até "
        f"{billing.format_local_time(activated.pro_until)}.\n\n"
        "Bora treinar? É só pedir pra *Começar um treino* ou *Criar um plano*. 💪"
    )
    try:
        provider.send_message(activated.phone_number, text)
    except Exception:
        # fora da janela de 24h do WhatsApp a mensagem livre é recusada — o Pro já está ativo mesmo assim
        logger.exception(f"[agent] Pro ativado, mas falhou o aviso no WhatsApp para user_id={activated.user_id}")
        return
    with SessionLocal.begin() as db:
        user = db.get(User, activated.user_id)
        if user is not None:
            chat_message_repo.log_message(db, user, "assistant", text)


@app.post("/webhook/pix")
async def pix_webhook(request: Request, background: BackgroundTasks):
    try:
        body = await request.json()
    except Exception:
        body = {}
    params = request.query_params

    kind = body.get("type") or params.get("type") or params.get("topic")
    payment_id = str((body.get("data") or {}).get("id") or params.get("data.id") or params.get("id") or "")
    if kind != "payment" or not payment_id:
        return PlainTextResponse("", status_code=200)

    if settings.mercadopago_webhook_secret:
        valid = verify_webhook_signature(
            settings.mercadopago_webhook_secret,
            request.headers.get("x-signature", ""),
            request.headers.get("x-request-id", ""),
            params.get("data.id") or payment_id,
        )
        if not valid:
            logger.warning(f"[agent] webhook Pix com assinatura inválida payment_id={payment_id}")
            return PlainTextResponse("assinatura inválida", status_code=401)

    try:
        with SessionLocal.begin() as db:
            activated = billing.apply_payment_update(db, payment_id)
    except Exception:
        logger.exception(f"[agent] falha ao processar webhook Pix payment_id={payment_id}")
        return PlainTextResponse("", status_code=500)  # o Mercado Pago reenvia o aviso

    if activated is not None:
        background.add_task(_notify_pro_activated, activated)
    return PlainTextResponse("", status_code=200)


# a página traz o histórico de treinos de uma pessoa, e a URL carrega a assinatura que a abre
RESULTS_PAGE_HEADERS = {
    "Cache-Control": "no-store",       # nenhum cache (navegador, Cloudflare, proxy) guarda a página
    "Referrer-Policy": "no-referrer",  # a URL assinada não vai junto quando a página chama outro site
    "X-Robots-Tag": "noindex",
    "X-Frame-Options": "DENY",         # nenhum outro site embute a página
}


@app.get("/webhook/dashboard")
async def show_results_page(request: Request):
    user_id = request.query_params.get("user_id")
    exp = request.query_params.get("exp")
    sig = request.query_params.get("sig")

    if not verify_result_link(user_id, exp, sig):
        return HTMLResponse("<h1>Link inválido ou expirado</h1>", status_code=403, headers=RESULTS_PAGE_HEADERS)

    with SessionLocal() as db:
        user = db.get(User, int(user_id))
        if user is None:
            return HTMLResponse("<h1>Usuário não encontrado</h1>", status_code=404, headers=RESULTS_PAGE_HEADERS)

        context = build_dashboard_context(db, user)

    return templates.TemplateResponse(request, "dashboard.html", context, headers=RESULTS_PAGE_HEADERS)