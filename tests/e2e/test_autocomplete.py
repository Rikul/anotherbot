"""Slash-command autocomplete in the message box.

Typing "/" lists the agent's commands (from /api/commands, skills included);
after a command that takes a conversation ID it lists conversations. Tab or
Enter accept, the arrows move, a click accepts, Escape closes until the
input changes.
"""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e


def test_slash_lists_commands_and_typing_filters_them(chat):
    chat.input.fill("/")

    expect(chat.suggestions).to_be_visible()
    expect(chat.input).to_have_attribute("aria-expanded", "true")
    labels = chat.suggestion_labels.all_inner_texts()
    for name in ("/help", "/load", "/new", "/stop", "/whoami"):
        assert name in labels
    assert labels == sorted(labels)
    assert "/ask" not in labels  # this agent never asks before tools

    chat.input.fill("/lo")

    # commands and skills (long-tasks is a built-in skill) together
    expect(chat.suggestion_labels).to_have_text(["/load", "/long-tasks"])
    load = chat.suggestion_options.first
    expect(load).to_contain_text("<id>")  # the argument hint
    expect(load).to_contain_text("Load a conversation")

    chat.input.fill("hello /lo")  # only at the start of the message
    expect(chat.suggestions).to_be_hidden()
    expect(chat.input).to_have_attribute("aria-expanded", "false")


def test_tab_accepts_then_offers_conversations(bot_unstarted, open_chat):
    alpha = bot_unstarted.seed_conversation("Alpha", [("user", "q-alpha")])
    beta = bot_unstarted.seed_conversation("Beta", [("user", "q-beta")])
    chat = open_chat()

    chat.input.fill("/lo")
    chat.input.press("Tab")

    expect(chat.input).to_have_value("/load ")  # room for the argument
    expect(chat.suggestion_labels).to_have_text([str(beta), str(alpha)])
    expect(chat.suggestion_options.first).to_contain_text("Beta")

    chat.input.press_sequentially("alp")  # a word of the name matches too

    expect(chat.suggestion_labels).to_have_text([str(alpha)])
    chat.input.press("Enter")  # accepts, doesn't send
    expect(chat.input).to_have_value(f"/load {alpha}")
    expect(chat.suggestions).to_be_hidden()  # the only match is what's typed
    expect(chat.user_messages).to_have_text(["q-beta"])

    chat.input.press("Enter")  # now it sends

    expect(chat.user_messages).to_have_text(["q-alpha"])
    expect(chat.active_conversation).to_contain_text("Alpha")


def test_rename_leaves_room_for_the_name(bot_unstarted, open_chat):
    conv = bot_unstarted.seed_conversation("Alpha")
    chat = open_chat()

    chat.input.fill("/rename ")
    chat.input.press("Tab")

    expect(chat.input).to_have_value(f"/rename {conv} ")


def test_arrows_move_and_escape_closes(chat):
    chat.input.fill("/")
    options = chat.suggestion_options
    count = options.count()
    assert count > 3

    expect(options.first).to_have_attribute("aria-selected", "true")
    chat.input.press("ArrowDown")
    expect(options.nth(1)).to_have_attribute("aria-selected", "true")
    expect(options.first).to_have_attribute("aria-selected", "false")
    chat.input.press("ArrowUp")
    chat.input.press("ArrowUp")  # wraps around
    expect(options.nth(count - 1)).to_have_attribute("aria-selected", "true")
    expect(chat.input).to_have_attribute(
        "aria-activedescendant", f"cmd-opt-{count - 1}"
    )

    chat.input.press("Escape")

    expect(chat.suggestions).to_be_hidden()
    expect(chat.input).to_have_value("/")
    chat.input.press_sequentially("he")  # a change opens it again
    expect(chat.suggestion_labels).to_have_text(["/help"])

    chat.page.locator("#messages-wrap").click()  # and leaving the box closes it
    expect(chat.suggestions).to_be_hidden()


def test_click_accepts_a_suggestion(chat):
    chat.input.fill("/he")

    chat.suggestion_options.filter(has_text="/help").click()

    expect(chat.input).to_have_value("/help")
    expect(chat.input).to_be_focused()
    expect(chat.suggestions).to_be_hidden()

    chat.input.press("Enter")

    expect(chat.system_messages.last).to_contain_text("/load")
    chat.expect_idle()  # a command is not a turn


def test_skills_are_listed_and_run_as_a_turn(bot_unstarted, open_chat, fake_llm):
    bot_unstarted.add_skill("greeter", "Say hello to someone.")
    chat = open_chat()

    chat.input.fill("/gr")

    expect(chat.suggestion_labels).to_have_text(["/greeter"])
    expect(chat.suggestion_options.first).to_contain_text("skill: Say hello to someone")

    step = fake_llm.hold("Hello, Bob!")
    chat.input.fill("/greeter Bob")
    chat.input.press("Enter")

    step.wait_started()
    chat.expect_working()  # unlike other commands, a skill runs a turn
    prompt = fake_llm.requests[-1]["messages"][-1]["content"]
    assert prompt == 'Use the "greeter" skill for this request:\n\nBob'

    step.release()

    expect(chat.ai_messages).to_have_text(["Hello, Bob!"])
    chat.expect_idle()
    # This tab knew the turn was its own, so it kept what was typed instead
    # of reloading the history (which has the skill prompt).
    expect(chat.user_messages).to_have_text(["/greeter Bob"])
