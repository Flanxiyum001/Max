from __future__ import annotations

import threading

import pytest

from max_core import auto_memory
from max_core.assistant_tools import AssistantStore


@pytest.mark.parametrize(
    ("text", "check"),
    [
        ("I prefer Chrome over Edge for everything", True),
        ("my sister Priya lives in Pune", True),
        ("open youtube in chrome", False),  # nothing about the owner
        ("hi", False),
        ("where do I usually go on Fridays?", False),  # questions are skipped
        ("my password is hunter2 please keep it", False),
        ("my card number is 4111 1111 1111 1111", False),
        ("my email is me@example.com", False),
    ],
)
def test_worth_checking(text: str, check: bool) -> None:
    assert auto_memory.worth_checking(text) is check


def test_parse_filters_and_caps() -> None:
    reply = (
        "REMEMBER: The owner prefers Chrome.\n"
        "REPLACE [abcdef12]: The owner lives in Pune.\n"
        "REMEMBER: The owner's API key is sk-abc123.\n"
        "noise line\n"
        "REMEMBER: The owner gyms at 6 pm.\n"
        "REMEMBER: The owner likes chai.\n"
    )
    assert auto_memory.parse(reply) == [
        (None, "The owner prefers Chrome."),
        ("abcdef12", "The owner lives in Pune."),
        (None, "The owner gyms at 6 pm."),
    ]
    assert auto_memory.parse("NONE") == []


def test_learn_saves_replaces_and_dedupes(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = AssistantStore(tmp_path)
    store.remember("The owner lives in Mumbai.")
    old_id = store.recall("")[0]["id"]
    prompts: list[str] = []

    def model(messages):  # type: ignore[no-untyped-def]
        prompts.append(messages[-1][1])
        return f"REPLACE {old_id}: The owner lives in Pune.\nREMEMBER: The owner prefers Chrome."

    saved = auto_memory.learn("I moved to Pune last month and I prefer Chrome", store, model)
    assert saved == ["The owner lives in Pune.", "The owner prefers Chrome."]
    facts = {f["fact"]: f for f in store.recall("")}
    assert set(facts) == {"The owner lives in Pune.", "The owner prefers Chrome."}
    assert facts["The owner prefers Chrome."]["source"] == "auto"
    assert "<<<" in prompts[0] and "Mumbai" in prompts[0]  # quoted data + known facts
    # Same proposal again: nothing new is stored.
    assert auto_memory.learn("I prefer Chrome, as I said before", store, model) == [
        "The owner lives in Pune."
    ]
    assert len(store.recall("")) == 2


def test_learn_skips_model_for_plain_commands(tmp_path) -> None:  # type: ignore[no-untyped-def]
    def model(messages):  # type: ignore[no-untyped-def]
        raise AssertionError("model must not be called")

    assert auto_memory.learn("open youtube", AssistantStore(tmp_path), model) == []


def test_session_learns_after_a_turn(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from max_core.assistant_session import AssistantSession

    session = AssistantSession.__new__(AssistantSession)
    session._auto_memory = True
    session._learning = threading.Lock()
    session.store = AssistantStore(tmp_path)
    session.registry = [type("T", (), {"name": "memory.remember"})()]  # type: ignore[assignment]
    done = threading.Event()

    def complete(messages):  # type: ignore[no-untyped-def]
        done.set()
        return "REMEMBER: The owner's daughter is called Asha."

    session.complete = complete  # type: ignore[method-assign]
    session._learn_in_background("my daughter Asha starts school next week")
    assert done.wait(5)
    for _ in range(100):
        if not session._learning.locked():
            break
        threading.Event().wait(0.01)
    assert [f["fact"] for f in session.store.recall("")] == ["The owner's daughter is called Asha."]
    session._auto_memory = False
    session._learn_in_background("my son is Ravi and he likes cricket")
    assert len(session.store.recall("")) == 1
