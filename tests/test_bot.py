"""The whole path from a Telegram update to the messages sent back, with a pretend Telegram and scripted AI."""
import pytest

from app import llm
from app.agent import Agent
from app.bot import Bot
from app.data import load, write_db
from app.metrics import Metrics
from app.store import Store
from tests.test_agent import ZOM, Script, call, say


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def call(self, method, files=None, **data):
        if method != "sendChatAction":
            self.sent.append((method, data, files))
        return {"message_id": 1}

    def download(self, file_id):
        return b"audio"

    def texts(self):
        return [d["text"] for m, d, _ in self.sent if m == "sendMessage"]


@pytest.fixture(scope="module")
def m():
    book = load()
    write_db(book)
    return Metrics(book)


def make(m, tmp_path, *steps):
    script = Script(*steps)
    tg = FakeTelegram()
    return Bot(tg, Agent(m, script), Store(tmp_path / "ops.db")), tg, script


def msg(text=None, chat=7, **kw):
    return {"message": {"chat": {"id": chat, "type": "private"}, **({"text": text} if text else {}), **kw}}


def press(data, chat=7):
    return {"callback_query": {"id": "1", "data": data, "message": {"chat": {"id": chat, "type": "private"}}}}


GOOD = say("Zomato paid **₹23,00,066.65** in October. Fees & timing explain most of it.")


def test_question_source_and_pdf(m, tmp_path):
    bot, tg, _ = make(m, tmp_path, ZOM, GOOD)
    bot.handle(msg("How much did Zomato pay in October?"))
    t = tg.texts()[-1]
    assert "<b>₹23,00,066.65</b>" in t and "Fees &amp; timing" in t and "Source: Aggregator payouts (40 rows)" in t
    bot.handle(press("src:1"))
    assert "Excel rows" in tg.texts()[-1]
    bot.handle(press("pdf:1"))
    method, _, files = tg.sent[-1]
    assert method == "sendDocument" and files["document"][1].startswith(b"%PDF")


def test_other_people_cannot_open_my_answer(m, tmp_path):
    bot, tg, _ = make(m, tmp_path, ZOM, GOOD)
    bot.handle(msg("Zomato?"))
    bot.handle(press("src:1", chat=8))
    assert "no longer have" in tg.texts()[-1]


def test_memory_and_new(m, tmp_path):
    bot, _, script = make(m, tmp_path, ZOM, GOOD, say("Yes."), say("Hello."))
    bot.handle(msg("Zomato October?"))
    bot.handle(msg("sure?"))
    assert any(x["content"] == "Zomato October?" for x in script.seen[-1])
    bot.handle(msg("/new"))
    bot.handle(msg("hi"))
    assert len(script.seen[-1]) == 2          # only the system prompt and the new message


def test_voice_note(m, tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "x")
    monkeypatch.setattr(llm, "transcribe", lambda audio: "Zomato October?")
    bot, tg, _ = make(m, tmp_path, ZOM, GOOD)
    bot.handle(msg(voice={"file_id": "f", "duration": 4}))
    assert "I heard: Zomato October?" in tg.texts()[0] and "₹23,00,066.65" in tg.texts()[1]


def test_pdf_on_request_uses_last_answer(m, tmp_path):
    bot, tg, _ = make(m, tmp_path, ZOM, GOOD, call("attach_pdf"), say("Here is the PDF."))
    bot.handle(msg("Zomato?"))
    bot.handle(msg("send that as a pdf"))
    assert tg.sent[-1][0] == "sendDocument"


def test_crash_limits_and_odd_messages(m, tmp_path):
    bot, tg, _ = make(m, tmp_path, RuntimeError("boom"))
    bot.handle(msg("x"))
    assert "something went wrong" in tg.texts()[-1]
    bot.handle(msg(sticker={}))
    assert "type your question" in tg.texts()[-1]
    bot.limit = 0
    bot.handle(msg("x"))
    assert "limit" in tg.texts()[-1]
    bot.allowed = {"1"}
    bot.handle(msg("x"))
    assert "private" in tg.texts()[-1]


def test_start(m, tmp_path):
    bot, tg, _ = make(m, tmp_path)
    bot.handle(msg("/start"))
    assert len(tg.sent[-1][1]["reply_markup"]["inline_keyboard"]) == 4


def test_health_page_answers_hosts_and_uptime_monitors():
    import socket
    import httpx
    from app.bot import serve_health
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    serve_health(port)
    assert httpx.get(f"http://127.0.0.1:{port}/").text == "ok"
    assert httpx.head(f"http://127.0.0.1:{port}/").status_code == 200
