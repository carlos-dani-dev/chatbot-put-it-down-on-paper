import hashlib
import hmac
import time
import requests

from typing import Dict, Any

from ..schemas.meta_schema import IncomingMessage

DEFAULT_ATTEMPTS = 3
GRAPH_API_VERSION = "v20.0"


def _transitorio(erro: Exception) -> bool:
    if isinstance(erro, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
        return True
    if isinstance(erro, requests.exceptions.HTTPError) and erro.response is not None:
        status = erro.response.status_code
        return status >= 500 or status == 429
    return False


class MetaProvider:

    def __init__(
            self,
            access_token: str,
            phone_number_id: str,
            verify_token: str,
            attempts: int = DEFAULT_ATTEMPTS,
            app_secret: str = "",
    ):
        self.access_token = access_token
        self.phone_number_id = phone_number_id
        self.verify_token = verify_token
        self.attempts = attempts
        self.app_secret = app_secret

        self.base_url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{phone_number_id}/messages"

    def verify_signature(self, body: bytes, header: str | None) -> bool:
        """Confere o X-Hub-Signature-256 ("sha256=<hex>"): HMAC-SHA256 do corpo BRUTO com a chave
        secreta do app. Sem isso, qualquer um que conheça a URL manda mensagens em nome de qualquer
        número. Sem chave configurada, recusa tudo: melhor o bot parar do que aceitar forjado."""
        if not self.app_secret or not header or not header.startswith("sha256="):
            return False
        expected = hmac.new(self.app_secret.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, header.removeprefix("sha256="))

    async def parse_incoming(self, raw_data: Dict[str, Any]):
        try:
            value = raw_data["entry"][0]["changes"][0]["value"]
        except (KeyError, IndexError, TypeError):
            return None

        if "statuses" in value:
            return None

        messages = value.get("messages")
        if not messages:
            return None

        msg = messages[0]
        from_number = msg.get("from")
        msg_type = msg.get("type")

        text = None
        media_id = None
        media_mime_type = None
        button_id = None

        if msg_type == "text":
            text = msg["text"]["body"]
        elif msg_type == "audio":
            media_id = msg["audio"]["id"]
            media_mime_type = msg["audio"].get("mime_type")
        elif msg_type == "image":
            media_id = msg["image"]["id"]
            media_mime_type = msg["image"].get("mime_type")
        elif msg_type == "interactive":
            interactive = msg.get("interactive", {})
            reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
            button_id = reply.get("id")
            text = reply.get("title")

        # "reaction" fica com o próprio tipo: o app.py ignora reações (ver _process_and_reply)
        message_type = msg_type if msg_type in ("text", "audio", "image", "interactive", "reaction") else "unknown"

        return IncomingMessage(
            from_number=from_number,
            message_type=message_type,
            text=text,
            media_url=media_id,
            media_mime_type=media_mime_type,
            message_id=msg.get("id"),
            button_id=button_id,
        )

    def mark_as_read_with_typing(self, message_id: str) -> None:
        payload = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
            "typing_indicator": {"type": "text"},
        }
        self._send(payload)

    def send_message(self, to: str, text: str) -> None:
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "text",
            "text": {"body": text},
        }
        self._send(payload)

    def send_interactive_buttons(self, to: str, text: str, buttons: list[tuple[str, str]]) -> None:
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": text},
                "action": {
                    "buttons": [
                        {"type": "reply", "reply": {"id": button_id, "title": title}}
                        for button_id, title in buttons
                    ]
                },
            },
        }
        self._send(payload)

    def send_cta_url_button(self, to: str, text: str, button_text: str, url: str) -> None:
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "cta_url",
                "body": {"text": text},
                "action": {
                    "name": "cta_url",
                    "parameters": {"display_text": button_text, "url": url},
                },
            },
        }
        self._send(payload)

    def send_interactive_list(self, to: str, text: str, button_label: str,
                              rows: list[tuple[str, str]]) -> None:
        payload = {
            "messaging_product": "whatsapp",
            "to": to,
            "type": "interactive",
            "interactive": {
                "type": "list",
                "body": {"text": text},
                "action": {
                    "button": button_label,
                    "sections": [{
                        "title": "Treinos",
                        "rows": [{"id": row_id, "title": title} for row_id, title in rows],
                    }],
                },
            },
        }
        self._send(payload)

    def _send(self, payload: Dict[str, Any]) -> None:
        headers = {"Authorization": f"Bearer {self.access_token}"}

        for tentativa in range(self.attempts):
            try:
                response = requests.post(self.base_url, headers=headers, json=payload, timeout=30)
                response.raise_for_status()
                return
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout, requests.exceptions.HTTPError) as erro:
                ultima = tentativa == self.attempts - 1
                if ultima or not _transitorio(erro):
                    raise
                time.sleep(2**tentativa)

    def get_media_url(self, media_id: str) -> str:
        headers = {"Authorization": f"Bearer {self.access_token}"}
        response = requests.get(
            f"https://graph.facebook.com/{GRAPH_API_VERSION}/{media_id}",
            headers=headers,
            timeout=30,
        )
        response.raise_for_status()
        return response.json()["url"]

    def download_media(self, media_url: str) -> bytes:
        headers = {"Authorization": f"Bearer {self.access_token}"}
        response = requests.get(media_url, headers=headers, timeout=30)
        response.raise_for_status()
        return response.content

    def baixar_midia(self, referencia: str) -> bytes:
        url = self.get_media_url(referencia)
        return self.download_media(url)