"""Switching between the free AI services, tested without calling them."""
import time

import pytest

from app import llm


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(llm, "PATIENCE", 0.05)
    monkeypatch.setattr(llm, "_failed", {})
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)


def fake(**plan):
    """plan: provider -> (seconds to answer, works)"""
    asked = []

    def post(name, messages, tools):
        asked.append(name)
        delay, works = plan[name]
        llm_wait(delay)
        return (({"content": name}, name, 1), "") if works else (None, "HTTP 503")
    return post, asked


def llm_wait(s):
    end = time.perf_counter() + s
    while time.perf_counter() < end:
        pass


def test_only_the_first_is_asked_when_it_is_quick():
    post, asked = fake(a=(0, True), b=(0, True))
    assert llm.chat([], None, ["a", "b"], post)[1] == "a" and asked == ["a"]


def test_failure_moves_on_and_is_remembered():
    post, asked = fake(a=(0, False), b=(0, True))
    assert llm.chat([], None, ["a", "b"], post)[1] == "b" and asked == ["a", "b"]
    assert llm.chat([], None, ["a", "b"], post)[1] == "b" and asked == ["a", "b", "b"]          # goes straight to the one that works


def test_slow_one_is_overtaken():
    post, _ = fake(a=(1, True), b=(0, True))
    assert llm.chat([], None, ["a", "b"], post)[1] == "b"


def test_all_down_or_no_keys():
    post, asked = fake(a=(0, False), b=(0, False))
    with pytest.raises(llm.AIDown, match="503"):
        llm.chat([], None, ["a", "b"], post)
    assert len(asked) == 6
    with pytest.raises(llm.AIDown, match="no AI key"):
        llm.chat([], None, [])
