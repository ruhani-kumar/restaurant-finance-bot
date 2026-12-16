"""Checks the keys in .env without printing them, then asks the questions from the brief.

python -m app.check              check keys
python -m app.check --ask        also run the sample questions through the live AI
python -m app.check "question"   ask one question in the terminal
"""
import os
import sys

import httpx
from dotenv import load_dotenv

from . import llm
from .agent import Agent, source_line
from .data import ROOT, load, write_db
from .metrics import Metrics

# (question, text that must appear in the answer; "!" means it must not)
LIVE = [
    ("How much did Zomato pay us in October, and does it match our sales?", ["23,00,066.65"]),
    ("Compare Zomato payouts to sales for each outlet in October. Which gap is biggest?", ["Whitefield", "1,28,473.27"]),
    ("And what about Swiggy?", ["Swiggy"]),
    ("Which vendors haven't we paid, and how much do we owe them?", ["42,11,215.50", "41"]),
    ("Which vendors are overdue, and what happens to cash if we pay them all this week?", ["18,60,082.70", "1,73,04,949.25"]),
    ("Which outlet did best last month?", ["Koramangala", "24,01,319"]),
    ("pichle mahine sabse kam sale kis outlet ki thi?", ["Electronic City", "8,74,074"]),
    ("What was our profit in December 2025?", ["!₹", "!Electronic City"]),
]


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(ROOT / ".env")
    for name, p in llm.PROVIDERS.items():
        if not os.getenv(p["key"]):
            print(f"{name}: no key")
            continue
        try:
            r = httpx.get(p["url"] + "/models", headers={"Authorization": f"Bearer {os.environ[p['key']]}"}, timeout=20)
            ids = [m["id"].removeprefix("models/") for m in r.json()["data"]] if r.status_code == 200 else []
            want = llm.model_of(name)
            print(f"{name}: " + (f"key works, model {want} " + ("found" if want in ids else f"NOT FOUND. Choices: {', '.join(sorted(ids))}") if ids else f"HTTP {r.status_code}"))
        except (httpx.HTTPError, KeyError, ValueError) as x:
            print(f"{name}: {type(x).__name__}")
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if token:
        try:
            d = httpx.get(f"https://api.telegram.org/bot{token}/getMe", timeout=20).json()
            print("telegram:", f"works, https://t.me/{d['result']['username']}" if d.get("ok") else "token rejected")
        except httpx.HTTPError as x:
            print("telegram:", type(x).__name__)
    else:
        print("telegram: no token")

    args = sys.argv[1:]
    if not args:
        return
    book = load()
    write_db(book)
    agent, history, failed = Agent(Metrics(book)), [], 0
    for q, must in LIVE if args == ["--ask"] else [(" ".join(args), [])]:
        a = agent.ask(q, history)
        missing = [x for x in must if (x[1:] in a.text if x[0] == "!" else x not in a.text)]
        failed += bool(missing)
        print(f"\nQ: {q}\n{a.text}\n{source_line(a, book.as_of)}\n[{a.provider or 'no AI'}, {a.seconds}s, {a.tokens} tokens, guard {a.guard}, blocked {a.blocked}] {a.calls}")
        if must:
            print("PASS" if not missing else f"FAIL: {missing}")
        history.append(dict(question=q, text=a.text, calls=a.calls))
    if args == ["--ask"]:
        raise SystemExit(f"\n{failed} failed" if failed else 0)


if __name__ == "__main__":
    main()
