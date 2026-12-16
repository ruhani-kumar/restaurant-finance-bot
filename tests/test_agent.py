"""The AI layer, tested with a scripted AI so results don't depend on a live model."""
import json

import pytest

from app.agent import Agent, source_line
from app.data import load, write_db
from app.guard import unsupported
from app.llm import AIDown
from app.metrics import Metrics


@pytest.fixture(scope="module")
def m():
    book = load()
    write_db(book)
    return Metrics(book)


def call(name, **args):
    return {"role": "assistant", "content": None, "tool_calls": [{"id": "1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def say(text):
    return {"role": "assistant", "content": text}


class Script:
    def __init__(self, *steps):
        self.steps, self.seen = list(steps), []

    def __call__(self, msgs, tools, names):
        self.seen.append([dict(x) for x in msgs])
        s = self.steps.pop(0)
        if isinstance(s, Exception):
            raise s
        return s, "test", 10


ZOM = call("payout_reconciliation", aggregator="Zomato", start="2026-10-01", end="2026-10-31")

EV = "₹23,00,066.65 ₹1,28,473.27 34.0% 41 vendors V043 ₹1,91,65,031.95"


@pytest.mark.parametrize("text", [
    "Zomato paid **₹23,00,066.65** in October 2026", "about ₹23 lakh", "₹23.0 lakh", "Rs 2300066.65", "Rs23,00,066.65", "₹1.28 lakh gap (34%)", "41 vendors as of 30 Nov 2026",
    "₹1.92 crore on 30 November", "1. Amma Meat (V043)\n2. Bill NO/CAT/260109", "from 1-7 Dec 2026", "Nov 30, 2026", "₹23,00,067"])
def test_guard_accepts(text):
    assert unsupported(text, EV) == []


@pytest.mark.parametrize("text", [
    "₹23,00,666.65", "₹24 lakh", "42 vendors", "₹1 lakh gap", "35%", "₹2.3 crore", "₹23,00,066.65 plus ₹500", "₹2026", "In Oct 2,300 orders", "margin 35%", "Rs25,00,000", "INR25,00,000", "Rs.25,00,000", "October 12%", "in October 38 payouts", "in October 12 payouts"])
def test_guard_blocks(text):
    assert unsupported(text, EV)


def test_normal_answer(m):
    a = Agent(m, Script(ZOM, say("Zomato paid **₹23,00,066.65** in October."))).ask("How much did Zomato pay us in October?")
    assert a.guard == "ok" and "₹23,00,066.65" in a.text and a.calls[0].startswith("payout_reconciliation(")
    assert "Aggregator payouts (40 rows)" in source_line(a, m.as_of)


def test_invented_number_is_sent_back_then_fixed(m):
    s = Script(ZOM, say("Zomato paid ₹25,00,000."), say("Zomato paid ₹23,00,066.65."))
    a = Agent(m, s).ask("Zomato October?")
    assert a.guard == "fixed" and a.blocked == ["₹25,00,000"] and "25,00,000" not in a.text
    assert "₹25,00,000" in s.seen[-1][-1]["content"]


def test_stubborn_ai_is_replaced_by_the_calculation(m):
    a = Agent(m, Script(ZOM, say("₹25,00,000"), say("₹26,00,000"))).ask("Zomato October?")
    assert a.guard == "fallback" and "₹23,00,066.65" in a.text and "26,00,000" not in a.text


def test_number_without_any_tool_is_blocked(m):
    a = Agent(m, Script(say("You made ₹9,99,999"), say("You made ₹9,99,999"))).ask("Profit?")
    assert a.guard == "fallback" and "9,99,999" not in a.text


def test_calculate_only_takes_known_figures(m):
    s = Script(ZOM, call("calculate", expression="2300066.65 - 123456", label="x", unit="inr"),
               call("calculate", expression="2883611 - 2300066.65", label="Gap", unit="inr"), say("The gap is ₹5,83,544.35."))
    a = Agent(m, s).ask("gap?")
    assert "cannot_answer" in s.seen[2][-1]["content"] and a.guard == "ok"


def test_follow_up_sees_the_earlier_question(m):
    s = Script(ZOM, say("Whitefield, ₹1,28,473.27."))
    h = [{"question": "Zomato October?", "text": "₹23,00,066.65", "calls": ["payout_reconciliation(aggregator=Zomato, start=2026-10-01, end=2026-10-31)"]}]
    assert Agent(m, s).ask("which outlet is worst?", h).guard == "ok"
    assert "start=2026-10-01" in s.seen[0][0]["content"] and s.seen[0][1]["content"] == "Zomato October?"


def test_bad_tool_calls_do_not_crash(m):
    s = Script(call("nope"), call("sales", outlet="Mumbai"), call("sales", start=5), call("query", sql="delete from sales", what="x"), say("I can't answer that."))
    a = Agent(m, s).ask("?")
    assert a.text == "I can't answer that." and a.results == []
    assert all("cannot_answer" in x[-1]["content"] for x in s.seen[1:])


def test_ai_down(m):
    a = Agent(m, Script(AIDown("x"))).ask("How much did Zomato pay us in October, and does it match our sales?")
    assert a.guard == "offline" and "₹23,00,066.65" in a.text
    b = Agent(m, Script(AIDown("x"))).ask("What is the meaning of life?")
    assert "try again" in b.text and not b.results
    c = Agent(m, Script(AIDown("x"))).ask("How much did Zomato pay in December?")
    assert not c.results          # must not quietly answer for another month
    d = Agent(m, Script(ZOM, AIDown("x"))).ask("Zomato?")
    assert "₹23,00,066.65" in d.text


def test_retry_repeats_the_question(m):
    """Seen live: after a blocked refusal the AI answered the previous question instead."""
    s = Script(say("I have 9 reports, not profit."), say("I don't have profit."))
    h = [{"question": "Worst outlet?", "text": "Electronic City", "calls": ["outlet_ranking()"]}]
    a = Agent(m, s).ask("Profit in December 2025?", h)
    assert a.guard == "fixed" and "Profit in December 2025?" in s.seen[-1][-1]["content"]


def test_wrong_count_of_remaining_rows_is_blocked(m):
    """Seen live: 41 vendors, 5 listed, '29 more'. 29 was in the tool result, but as something else."""
    top = "₹42,11,215.50 to 41 vendors\n" + "\n".join(f"• Vendor {c}" for c in "ABCDE")
    s = Script(call("vendor_dues"), say(top + "\n• 29 more vendors"), say(top + "\n• 36 more vendors"))
    a = Agent(m, s).ask("Who do we owe?")
    assert "29 more" in a.blocked and "36 more" in a.text and a.guard == "fixed"


def test_ai_down_halfway_still_answers_the_whole_question(m):
    s = Script(call("vendor_dues", overdue_only=True), AIDown("x"))
    a = Agent(m, s).ask("Which vendors are overdue, and what happens to cash if we pay them all?")
    assert "₹1,73,04,949.25" in a.text


def test_either_ai_can_continue_the_others_tool_calls():
    from app.llm import _clean
    f = {"id": "1", "type": "function", "function": {"name": "sales", "arguments": "{}"}}
    signed = {"role": "assistant", "tool_calls": [f | {"extra_content": {"google": {"thought_signature": "abc"}}}, f]}
    assert all("extra_content" not in c for c in _clean([signed], "groq")[0]["tool_calls"])
    back = _clean([signed], "gemini-spare")[0]["tool_calls"]
    assert back[0]["extra_content"]["google"]["thought_signature"] == "abc" and "extra_content" not in back[1]
    assert "skip" in str(_clean([{"role": "assistant", "tool_calls": [f]}], "gemini")[0]["tool_calls"][0])


def test_earlier_figures_cannot_be_reused_for_a_new_question(m):
    """Seen live: 'aur Swiggy ka?' answered with Zomato's figures, relabelled."""
    h = [{"question": "Zomato October?", "text": "Zomato paid ₹23,00,066.65", "calls": ["payout_reconciliation(aggregator=Zomato)"]}]
    s = Script(say("Swiggy paid ₹23,00,066.65."), call("payout_reconciliation", aggregator="Swiggy", start="2026-10-01", end="2026-10-31"),
               say("Swiggy paid ₹21,57,094.89."))
    a = Agent(m, s).ask("aur Swiggy ka?", h)
    assert a.guard == "fixed" and "₹21,57,094.89" in a.text and "23,00,066.65" in a.blocked[0]
    b = Agent(m, Script(call("attach_pdf"), say("PDF attached, with the ₹23,00,066.65."))).ask("send a pdf", h)
    assert b.pdf and b.guard == "ok"


def test_small_things_seen_live(m):
    a = Agent(m, Script(ZOM, ZOM, say("For 1\u201131 Oct 2026, Zomato paid ₹23,00,066.65."))).ask("Zomato October?")
    assert a.guard == "ok" and len(a.results) == 1 and "1-31 Oct" in a.text
    assert Agent(m, None).offline("which outlet has the worst gap?") is None


@pytest.mark.parametrize("q,hinglish", [("aur Swiggy ka?", True), ("pichle mahine sabse kam sale?", True), ("ज़ोमैटो ने कितना दिया?", True),
                                        ("And Swiggy?", False), ("How much do we owe Sri Renuka Dairy?", False), ("Which outlet did best last month?", False)])
def test_reply_language(m, q, hinglish):
    s = Script(say("ok"))
    Agent(m, s).ask(q)
    assert ("Hinglish" in s.seen[0][-1]["content"]) == hinglish


@pytest.mark.parametrize("q,expected", [("which outlet had the biggest gap there?", "₹1,76,307.99"), ("and for both together?", "₹2,83,978.51")])
def test_follow_up_stays_on_the_same_app(m, q, expected):
    h = [{"question": "Swiggy October?", "text": "x", "calls": ["payout_reconciliation(aggregator=Swiggy, start=2026-10-01, end=2026-10-31)"]}]
    for extra in ({}, {"aggregator": "Both"}):
        s = Script(call("payout_reconciliation", start="2026-10-01", end="2026-10-31", **extra), say(f"The gap is {expected}."))
        assert Agent(m, s).ask(q, h).guard == "ok"
