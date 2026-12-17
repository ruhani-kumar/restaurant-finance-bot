"""Telegram bot. Run with: python -m app.bot

Uses long polling, so it needs no public address: it works the same on a laptop and on a server.
"""
import html
import logging
import os
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
from dotenv import load_dotenv

from . import llm, report
from .agent import Agent, Answer, source_line
from .data import ROOT, load, write_db
from .fmt import day, row_ranges
from .metrics import Metrics
from .store import Store

log = logging.getLogger("bot")
EXAMPLES = ["How much did Zomato pay us in October, and does it match our sales?", "Which vendors haven't we paid, and how much do we owe them?",
            "Which outlet did best last month?", "Which vendors are overdue, and what happens to cash if we pay them all this week?"]
MAX_VOICE_SECONDS, MAX_QUESTION = 120, 800


class Telegram:
    def __init__(self, token):
        self.token, self.http = token, httpx.Client(timeout=70)

    def call(self, method, files=None, **data):
        """Never raises and never logs the address, because the address contains the bot token."""
        for attempt in range(3):
            try:
                url = f"https://api.telegram.org/bot{self.token}/{method}"
                r = self.http.post(url, data=data, files=files) if files else self.http.post(url, json=data)
                d = r.json()
            except (httpx.HTTPError, ValueError) as x:
                log.warning("Telegram %s failed: %s", method, type(x).__name__)
                time.sleep(2 ** attempt)
                continue
            if d.get("ok"):
                return d["result"]
            if d.get("error_code") == 429:
                time.sleep(min(d.get("parameters", {}).get("retry_after", 2), 30))
                continue
            log.warning("Telegram %s refused: %s", method, d.get("description"))
            return None
        return None

    def download(self, file_id):
        f = self.call("getFile", file_id=file_id)
        if not f:
            return None
        try:
            r = self.http.get(f"https://api.telegram.org/file/bot{self.token}/{f['file_path']}")
            return r.content if r.status_code == 200 else None
        except httpx.HTTPError:
            return None


def to_html(text):
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html.escape(text, quote=False))


def clip(text, n=3900):
    return text if len(text) <= n else text[:n].rsplit("\n", 1)[0] + "\n…"


class Bot:
    def __init__(self, tg, agent, store):
        self.tg, self.agent, self.store = tg, agent, store
        self.locks = defaultdict(threading.Lock)
        self.admin = os.getenv("ADMIN_CHAT_ID")
        self.allowed = {x.strip() for x in (os.getenv("ALLOWED_CHAT_IDS") or "").split(",") if x.strip()}
        self.limit = int(os.getenv("DAILY_LIMIT_PER_CHAT") or 60)

    # ---------- sending ----------
    def send(self, chat, text, buttons=None):
        extra = {"reply_markup": {"inline_keyboard": buttons}} if buttons else {}
        body = to_html(clip(text))
        return self.tg.call("sendMessage", chat_id=chat, text=body, parse_mode="HTML", link_preview_options={"is_disabled": True}, **extra) \
            or self.tg.call("sendMessage", chat_id=chat, text=clip(text), **extra)          # if Telegram dislikes the formatting

    def send_pdf(self, chat, saved):
        self.tg.call("sendChatAction", chat_id=chat, action="upload_document")
        pdf = report.build(saved["question"], saved["text"], saved["results"], self.agent.m.as_of)
        self.tg.call("sendDocument", files={"document": ("namma-oota-answer.pdf", pdf, "application/pdf")}, chat_id=str(chat))

    def alert(self, text):
        if self.admin:
            self.send(self.admin, "⚠️ " + text)

    # ---------- receiving ----------
    def handle(self, u):
        msg = u.get("message") or (u.get("callback_query") or {}).get("message")
        if not msg or msg["chat"]["type"] != "private":
            return
        chat = msg["chat"]["id"]
        with self.locks[chat]:          # one question at a time per person, so follow-ups stay in order
            try:
                if self.allowed and str(chat) not in self.allowed:
                    self.send(chat, "This assistant is private. Ask the owner to add you.")
                elif "callback_query" in u:
                    self.button(chat, u["callback_query"])
                else:
                    self.message(chat, msg)
            except Exception:
                log.exception("Could not handle a message")
                self.send(chat, "Sorry, something went wrong on my side. Please try again.")
                self.alert("A message failed. See the server log.")

    def message(self, chat, msg):
        text, kind = (msg.get("text") or "").strip(), "text"
        voice = msg.get("voice") or msg.get("audio")
        if voice:
            kind = "voice"
            text = self.listen(chat, voice)
            if not text:
                return
        if not text:
            self.send(chat, "Please type your question or send a voice note.")
        elif text.startswith("/"):
            self.command(chat, text.split()[0].split("@")[0].lower())
        else:
            self.answer(chat, text[:MAX_QUESTION], kind)

    def listen(self, chat, voice):
        if not os.getenv("GROQ_API_KEY"):
            self.send(chat, "Voice notes aren't set up yet. Please type your question.")
            return None
        if voice.get("duration", 0) > MAX_VOICE_SECONDS:
            self.send(chat, "That voice note is too long. Please keep it under two minutes.")
            return None
        self.tg.call("sendChatAction", chat_id=chat, action="typing")
        audio = self.tg.download(voice["file_id"])
        try:
            text = llm.transcribe(audio) if audio else ""
        except (httpx.HTTPError, ValueError, KeyError) as x:
            log.warning("Transcription failed: %s", type(x).__name__)
            text = ""
        if not text:
            self.send(chat, "I couldn't make out that voice note. Please try again or type it.")
            return None
        self.send(chat, f"🎙 I heard: {text}")          # so a misheard question is obvious
        return text

    def command(self, chat, cmd):
        if cmd in ("/start", "/help"):
            m = self.agent.m
            self.send(chat, "👋 Ask me about sales, Swiggy and Zomato payouts, vendor dues, cash and petty cash for all 8 outlets. Type or send a voice note, in English or Hinglish.\n\n"
                      f"I have data from {day(m.start)} to {day(m.as_of)}. Every number is calculated from your sheet when you ask, and **Show source** tells you which rows it came from.\n\nTry one:",
                      [[{"text": q[:60] + ("…" if len(q) > 60 else ""), "callback_data": f"ex:{i}"}] for i, q in enumerate(EXAMPLES)])
        elif cmd == "/new":
            self.store.forget(chat)
            self.send(chat, "Done. I've cleared our conversation, so your next question starts fresh.")
        elif cmd == "/checks":
            self.answer(chat, "What problems did you find in the data?", "text")
        else:
            self.send(chat, "I don't know that command. Just ask your question, or send /help.")

    def answer(self, chat, question, kind):
        if self.store.asked_today(chat) >= self.limit:
            self.send(chat, "You've reached today's question limit. It resets at 5:30 AM IST.")
            return
        stop = threading.Event()

        def typing():
            while not stop.is_set():
                self.tg.call("sendChatAction", chat_id=chat, action="typing")
                stop.wait(4.5)
        threading.Thread(target=typing, daemon=True).start()
        try:
            a = self.agent.ask(question, self.store.history(chat))
        except Exception as x:
            self.store.save(chat, Answer(question, "", guard="failed", error=type(x).__name__), kind)
            raise
        finally:
            stop.set()
        saved = self.store.save(chat, a, kind)
        log.info("answered id=%s guard=%s provider=%s seconds=%s calls=%s", saved, a.guard, a.provider, a.seconds, a.calls)
        line = source_line(a, self.agent.m.as_of)
        buttons = [[{"text": "🔎 Show source", "callback_data": f"src:{saved}"}, {"text": "📄 PDF", "callback_data": f"pdf:{saved}"}]] if a.results else None
        self.send(chat, clip(a.text, 3500) + (f"\n\n{line}" if line else ""), buttons)
        if a.pdf:
            s = self.store.get(chat, saved) if a.results else self.store.get(chat)
            if s:
                self.send_pdf(chat, s)
        if a.guard in ("fallback", "offline"):
            self.alert(f"Answer {saved} used the '{a.guard}' path. Question: {question[:200]}")

    def button(self, chat, q):
        self.tg.call("answerCallbackQuery", callback_query_id=q["id"])
        what, _, n = (q.get("data") or "").partition(":")
        if not n.isdigit():
            return
        if what == "ex" and int(n) < len(EXAMPLES):
            self.send(chat, f"❓ {EXAMPLES[int(n)]}")
            self.answer(chat, EXAMPLES[int(n)], "text")
            return
        saved = self.store.get(chat, int(n))
        if not saved:
            self.send(chat, "I no longer have that answer. Please ask again.")
        elif what == "pdf":
            self.send_pdf(chat, saved)
        elif what == "src":
            self.send(chat, sources_text(saved["results"]))


def sources_text(results):
    out = ["🔎 **Where these numbers came from**"]
    for r in results:
        out.append(f"\n**{r.title}**")
        for s in r.sources:
            rows = row_ranges(s.rows)
            if len(rows) > 220:
                rows = rows[:220].rsplit(",", 1)[0] + ", … (full list in the PDF)"
            out.append(f"• {s.sheet}: {s.how}." + (f" Excel rows {rows}." if rows else ""))
        out += [f"ℹ️ {n}" for n in r.notes]
    return "\n".join(out)


def serve_health(port):
    """Hosts such as Render and Railway expect something to answer on PORT."""
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(b"ok")

        do_HEAD = do_GET          # uptime monitors ask with HEAD

        def log_message(self, *_):
            pass
    threading.Thread(target=HTTPServer(("0.0.0.0", port), H).serve_forever, daemon=True).start()


def main():
    load_dotenv(ROOT / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)          # its INFO lines include the bot token
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is missing. Add it to the .env file.")
    if os.getenv("PORT"):          # open this first: loading the workbook is slow on a small server
        serve_health(int(os.environ["PORT"]))
    book = load()
    write_db(book)
    tg = Telegram(token)
    me = tg.call("getMe")
    if not me:
        raise SystemExit("Telegram rejected the bot token. Copy it again from @BotFather.")
    if not llm.available():
        log.warning("No AI key found: only a few common questions will work.")
    tg.call("setMyCommands", commands=[{"command": "new", "description": "Start a fresh conversation"},
                                       {"command": "checks", "description": "Problems found in the data"}, {"command": "help", "description": "What I can answer"}])
    bot = Bot(tg, Agent(Metrics(book)), Store())
    log.info("Running as @%s with %s", me["username"], llm.available())
    offset = 0
    with ThreadPoolExecutor(8) as pool:
        while True:
            updates = tg.call("getUpdates", offset=offset, timeout=50, allowed_updates=["message", "callback_query"])
            if updates is None:
                time.sleep(3)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                pool.submit(bot.handle, u)


if __name__ == "__main__":
    main()
