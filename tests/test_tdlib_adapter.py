"""TdlibUcsAdapter поверх поддельного клиента TDLib: без сети и без аккаунта."""
import base64

import pytest

from app import scenario
from app.config import Settings
from app.ucs.base import UcsError, UcsUnknownResult
from app.ucs.tdclient import TdError, check_settings, resolve_ucs_chat, verify_account
from app.ucs.tdlib import TdlibUcsAdapter

CHAT = 777
CARD = ["Сформировать Акт ВР", "Запросить Помощь"]


class FakeTd:
    """Чат с ботом UCS. on_text / on_click задают поведение бота."""

    def __init__(self):
        self.messages, self.sent, self.clicks = {}, [], []
        self.next_id, self.closed = 100, False
        self.send_result = "ok"
        self.on_text = lambda text: None
        self.on_click = lambda data: None

    connected = True
    page = 2  # TDLib вправе вернуть меньше запрошенного

    def history(self, from_id, limit):
        ids = sorted((i for i in self.messages if not from_id or i < from_id), reverse=True)
        return [self.messages[i] for i in ids[:min(limit, self.page)]]

    def on_update(self, h):
        self.emit = h

    async def wait_connected(self, timeout=0):
        pass

    def put(self, text, buttons=(), *, outgoing=False, message_id=None):
        if message_id is None:
            self.next_id += 1
        mid = message_id or self.next_id
        m = {"@type": "message", "id": mid, "date": 1_800_000_000, "chat_id": CHAT, "is_outgoing": outgoing,
             "content": {"@type": "messageText", "text": {"text": text}}}
        if buttons:
            m["reply_markup"] = {"@type": "replyMarkupInlineKeyboard", "rows": [[
                {"text": b, "type": {"@type": "inlineKeyboardButtonTypeCallback",
                                     "data": base64.b64encode(b.encode()).decode()}}] for b in buttons]}
        self.messages[mid] = m
        return m

    def bot_says(self, text, buttons=()):
        self.emit({"@type": "updateNewMessage", "message": self.put(text, buttons)})

    def bot_edits(self, mid, text, buttons=()):
        self.put(text, buttons, message_id=mid)
        self.emit({"@type": "updateMessageEdited", "chat_id": CHAT, "message_id": mid})

    async def request(self, q, timeout=0):
        t = q["@type"]
        if t == "getMessage":
            if q["message_id"] not in self.messages:
                raise TdError(404, "Not Found")
            return self.messages[q["message_id"]]
        if t == "getChatHistory":
            return {"messages": self.history(q["from_message_id"], q["limit"])}
        if t == "sendMessage":
            text = q["input_message_content"]["text"]["text"]
            self.sent.append(text)
            if self.send_result == "lost":
                return {"id": 5}
            if self.send_result == "failed":
                self.emit({"@type": "updateMessageSendFailed", "old_message_id": 5, "message": {"chat_id": CHAT},
                           "error": {"code": 429, "message": "Too Many Requests"}})
                return {"id": 5}
            m = self.put(text, outgoing=True)
            self.emit({"@type": "updateMessageSendSucceeded", "old_message_id": 5, "message": m})
            self.on_text(text)
            return {"id": 5}
        if t == "getCallbackQueryAnswer":
            data = base64.b64decode(q["payload"]["data"]).decode()
            self.clicks.append((q["message_id"], data))
            self.on_click(data)
            return {"@type": "callbackQueryAnswer"}
        raise AssertionError(t)


@pytest.fixture
def td():
    return FakeTd()


@pytest.fixture
def ucs(td):
    a = TdlibUcsAdapter(td)
    a._chat_id = CHAT
    a.reply_timeout, a.settle_timeout = 0.3, 0.1
    return a


async def test_full_scenario(td, ucs):
    """Как на рабочем прогоне 30.12.2026: меню и вопрос приходят правкой самой карточки."""
    def on_text(text):
        if text.startswith("нет линка"):
            td.bot_says("Отправил запрос выбранной команде\nОжидайте ответа от инженера")
        if text == "212766":
            td.bot_says("Ищу…")
            td.bot_says("Инцидент 212766, статус: в работе", CARD)

    def on_click(data):
        if data == "Запросить Помощь":
            td.bot_edits(td.next_id, "Выберите команду", ["Unirest", "IRB"])
        else:
            td.bot_edits(td.next_id, "С чем помочь?")

    td.on_text, td.on_click = on_text, on_click
    r = await scenario.lookup_incident(ucs, "212766")
    assert r["outcome"] == "ok" and r["number_in_card"] is True
    h = await scenario.request_help(ucs, r["card_ref"])
    assert h["outcome"] == "ok" and h["reply"]["text"].startswith("С чем помочь")
    assert (await scenario.send_comment(ucs, "нет линка"))["outcome"] == "ok"
    assert td.sent == ["212766", "нет линка"]
    assert [c[1] for c in td.clicks] == ["Запросить Помощь", "Unirest"]


async def test_menu_shown_by_editing_card(td, ucs):
    td.on_text = lambda t: td.bot_says("карточка", CARD)
    r = await scenario.lookup_incident(ucs, "1")
    mid = int(r["card_ref"].split(":")[1])

    def on_click(data):
        if data == "Запросить Помощь":
            td.bot_edits(mid, "карточка (запрос)", CARD)  # правка с прежними кнопками — ещё не меню
            td.bot_edits(mid, "Выберите команду", ["Unirest", "IRB"])
        else:
            td.bot_says("С чем помочь?")

    td.on_click = on_click
    assert (await scenario.request_help(ucs, r["card_ref"]))["outcome"] == "ok"
    assert [c[1] for c in td.clicks] == ["Запросить Помощь", "Unirest"]


async def test_invalid_number_and_silence(td, ucs):
    td.on_text = lambda t: td.bot_says("Не найдено")
    assert (await scenario.lookup_incident(ucs, "1"))["outcome"] == "invalid_number"
    td.on_text = lambda t: None
    assert (await scenario.lookup_incident(ucs, "2"))["outcome"] == "invalid_number"


async def test_late_events_of_previous_messages_ignored(td, ucs):
    old = td.put("старая карточка", CARD)
    td.on_text = lambda t: td.bot_edits(old["id"], "старая карточка, обновлена", CARD)
    assert (await scenario.lookup_incident(ucs, "2"))["outcome"] == "invalid_number"


async def test_send_failed_vs_unknown(td, ucs):
    td.send_result = "failed"
    with pytest.raises(UcsError) as e:
        await ucs.send_text("x", expect="ok")
    assert not isinstance(e.value, UcsUnknownResult)
    td.send_result = "lost"
    with pytest.raises(UcsUnknownResult):
        await ucs.send_text("x", expect="ok")


async def test_comment_unconfirmed_and_reset(td, ucs):
    assert (await scenario.send_comment(ucs, "x"))["outcome"] == "unconfirmed"
    td.on_text = lambda t: td.bot_says("Что-то пошло не так")
    r = await scenario.send_comment(ucs, "x")
    assert r["outcome"] == "unconfirmed" and r["reply"]["text"] == "Что-то пошло не так"
    with pytest.raises(UcsError, match="не подтвердил отмену"):
        await scenario.reset_dialog(ucs)
    td.on_text = lambda t: td.bot_says("Действие отменено")
    await scenario.reset_dialog(ucs)
    assert td.sent[-1] == "/cancel"


@pytest.mark.parametrize("bot_replies", [True, False])
async def test_callback_not_answered(td, ucs, bot_replies):
    card = td.put("карточка", CARD)

    def on_click(data):
        if bot_replies:
            td.bot_says("меню", ["Unirest"])
        raise TdError(502, "The bot is not responding")

    td.on_click = on_click
    msg = await ucs.get_message(f"{CHAT}:{card['id']}")
    if bot_replies:
        assert (await ucs.click(msg, msg.buttons[1])).text == "меню"
    else:
        with pytest.raises(UcsError, match="не отреагировал"):
            await ucs.click(msg, msg.buttons[1])


async def test_foreign_and_missing_refs(ucs):
    assert await ucs.get_message("mock:1000") is None
    assert await ucs.get_message(f"{CHAT}:999") is None


async def test_guards_account_bot_and_settings():
    class C:
        def __init__(self, **answers):
            self.answers = answers

        async def request(self, q):
            return self.answers[q["@type"]]

    s = Settings(_env_file=None, tdlib_account_id=1, ucs_bot_username="@b", tdlib_api_id=None, tdlib_api_hash="",
                 tdlib_db_key="")
    with pytest.raises(UcsError, match="не сервисному"):
        await verify_account(C(getMe={"id": 2}), s)
    chat = {"id": 9, "type": {"@type": "chatTypePrivate", "user_id": 9}}
    with pytest.raises(UcsError, match="не на бота"):
        await resolve_ucs_chat(C(searchPublicChat=chat, getUser={"type": {"@type": "userTypeRegular"}}), s)
    assert await resolve_ucs_chat(C(searchPublicChat=chat, getUser={"type": {"@type": "userTypeBot"}}), s) == 9
    with pytest.raises(UcsError, match="TDLIB_API_ID, TDLIB_API_HASH, TDLIB_DB_KEY"):
        check_settings(s)


LATE = "Задача: #212766\n\nБудет помогать: Пётр Петров (@petr)"


async def test_history_is_read_from_cursor_by_pages(td, ucs):
    first = td.put("старое")["id"]
    td.put("наше", outgoing=True)
    ids = [td.put(f"m{i}")["id"] for i in range(5)]
    assert sorted(m.message_id for m in await ucs.fetch_incoming(first)) == ids
    assert await ucs.fetch_incoming(ids[-1]) == [] and await ucs.last_message_id() == ids[-1]
    ucs.max_history_pages = 1
    with pytest.raises(UcsError, match="слишком длинная"):
        await ucs.fetch_incoming(first)
    td.connected = False
    with pytest.raises(UcsError, match="нет соединения"):
        await ucs.fetch_incoming(first)


async def test_late_reply_does_not_disturb_active_dialog(td, ucs):
    """Поздний ответ приходит в каждом ожидании чужого сценария: сценарий проходит, ответ не теряется."""
    def on_text(text):
        td.bot_says(LATE)
        if text == "555":
            td.bot_says("555, статус: в работе", CARD)
            td.card = td.next_id
        else:
            td.bot_says("Отправил запрос выбранной команде")

    def on_click(data):
        td.bot_says(LATE)
        if data == "Запросить Помощь":
            td.bot_edits(td.card, "Выберите команду", ["Unirest", "IRB"])
        else:
            td.bot_edits(td.card, "С чем помочь?")

    td.on_text, td.on_click = on_text, on_click
    r = await scenario.lookup_incident(ucs, "555")
    assert r["outcome"] == "ok"
    assert (await scenario.request_help(ucs, r["card_ref"]))["outcome"] == "ok"
    assert (await scenario.send_comment(ucs, "x"))["outcome"] == "ok"
    msgs = await ucs.fetch_incoming(0)
    assert [m.text for m in msgs if not m.consumed] == [LATE] * 4
    assert len(msgs) == 6


async def test_only_late_reply_is_not_an_answer_to_number(td, ucs):
    td.on_text = lambda t: td.bot_says(LATE)
    r = await scenario.lookup_incident(ucs, "1")
    assert r["outcome"] == "invalid_number" and r["reply"] is None


async def test_rejection_is_consumed(td, ucs):
    td.on_text = lambda t: td.bot_says("Не найдено")
    await scenario.lookup_incident(ucs, "1")
    assert [m.consumed for m in await ucs.fetch_incoming(0)] == [True]


def test_mock_mode_is_marked():
    assert "Тестовый режим" in Settings(_env_file=None, ucs_adapter="mock").mark_mode("x")
    assert Settings(_env_file=None, ucs_adapter="tdlib").mark_mode("x") == "x"
