"""Шаги сценария «Запросить помощь» поверх любого UcsAdapter. Возвращают dict-результат для jobs.result."""
from .ucs.base import Button, UcsAdapter, UcsError, UcsMessage

HELP_BUTTON = "Запросить Помощь"
UNIREST_BUTTON = "Unirest"
# Тексты бота UCS, зафиксированы на рабочем прогоне 30.12.2026
COMMENT_PROMPT = "С чем помочь"
REQUEST_ACCEPTED = "Отправил запрос"
CANCEL_COMMAND, CANCELLED = "/cancel", "Действие отменено"


def _norm(s: str) -> str:
    return " ".join(s.split()).casefold()


def find_button(msg: UcsMessage | None, text: str) -> Button | None:
    if not msg:
        return None
    want = _norm(text)
    for b in msg.buttons:
        if _norm(b.text) == want:
            return b
    return None


def _snapshot(msg: UcsMessage | None) -> dict | None:
    if msg is None:
        return None
    return {"ref": msg.ref, "text": msg.text, "buttons": [b.text for b in msg.buttons],
            # по callback_data видно, привязана ли кнопка UCS к конкретному инциденту
            "button_data": [b.data.decode(errors="replace").replace("\x00", "�") if b.data else None for b in msg.buttons]}


async def lookup_incident(ucs: UcsAdapter, incident_no: str) -> dict:
    card = await ucs.send_incident(incident_no)
    # По ТЗ: нет карточки со статусом и inline-меню → номер введён неверно
    if card is None or not card.buttons:
        return {"outcome": "invalid_number", "reply": _snapshot(card)}
    if find_button(card, HELP_BUTTON) is None:
        return {"outcome": "no_help_button", "reply": _snapshot(card)}
    return {"outcome": "ok", "card_ref": card.ref, "card_text": card.text,
            "number_in_card": incident_no.casefold() in card.text.casefold(), "reply": _snapshot(card)}


async def request_help(ucs: UcsAdapter, card_ref: str) -> dict:
    card = await ucs.get_message(card_ref)
    help_btn = find_button(card, HELP_BUTTON)
    if card is None or help_btn is None:
        return {"outcome": "no_help_button", "reply": _snapshot(card)}
    menu = await ucs.click(card, help_btn)
    uni = find_button(menu, UNIREST_BUTTON)
    if uni is None:
        return {"outcome": "no_unirest", "reply": _snapshot(menu)}
    # Инженер вопрос уже видит; здесь убеждаемся, что UCS действительно готов принять комментарий
    prompt = await ucs.click(menu, uni, expect=COMMENT_PROMPT)
    ready = prompt is not None and prompt.contains(COMMENT_PROMPT)
    return {"outcome": "ok" if ready else "no_comment_prompt", "menu": _snapshot(menu), "reply": _snapshot(prompt)}


async def send_comment(ucs: UcsAdapter, comment: str) -> dict:
    ref, reply = await ucs.send_text(comment, expect=REQUEST_ACCEPTED)
    accepted = reply is not None and reply.contains(REQUEST_ACCEPTED)
    return {"outcome": "ok" if accepted else "unconfirmed", "sent_ref": ref, "reply": _snapshot(reply)}


async def reset_dialog(ucs: UcsAdapter) -> None:
    """Вывести UCS из ожидания комментария, иначе следующий номер инцидента уйдёт комментарием в чужую заявку."""
    _, reply = await ucs.send_text(CANCEL_COMMAND, expect=CANCELLED)
    if reply is None or not reply.contains(CANCELLED):
        raise UcsError("бот UCS не подтвердил отмену незавершённого диалога")
