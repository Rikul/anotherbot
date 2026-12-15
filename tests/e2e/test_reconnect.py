"""Connecting, reconnecting and frame ordering, with scripted WebSocket frames.

On connect the server replays the agent's state (the last busy frame and a
running turn's frames so far) while the tab loads the history over HTTP.
``app.js`` holds frames until the history is on screen, leaves out a
replayed reply the history already has, drops frames for a conversation
the tab isn't showing, and resets and reconnects when the socket drops.
The real server rarely produces these orderings on cue, so these tests
script the frames (``fake_socket``) and keep the real bot for HTTP.
"""

import pytest
import requests
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e


def busy(running, conv, replay=False):
    frame = {"type": "busy", "busy": running, "stopped": False, "conversation_id": conv}
    if replay:
        frame["replay"] = True
    return frame


def line(text, conv):
    """A status line or thinking text of a turn."""
    return {"type": "message", "content": text, "conversation_id": conv}


def reply(text, conv):
    """A turn's final reply."""
    return {"type": "message", "content": text, "conversation_id": conv, "final": True}


def message_ids(bot, conv):
    data = requests.get(f"{bot.url}/api/messages?conv_id={conv}", timeout=5).json()
    return [m["id"] for m in data["messages"]]


def test_replayed_reply_already_in_the_history_is_shown_once(
    bot_unstarted, open_chat, fake_socket
):
    # The reply is stored as it is sent, so a tab connecting just then loads
    # a history that already ends with it, while the replay sends it again.
    conv = bot_unstarted.seed_conversation("Main", [("user", "q"), ("assistant", "R")])
    bot_unstarted.start()
    reply_id = message_ids(bot_unstarted, conv)[-1]
    fake_socket.on_connect = [
        busy(True, conv, replay=True),
        line("> calculator [add]...", conv),
        reply("R", conv),
        {"type": "trajectory", "message_id": reply_id, "conversation_id": conv},
        busy(False, conv),
    ]

    chat = open_chat()

    expect(chat.user_messages).to_have_text(["q"])
    # Not repeated, and the turn's status line isn't added below its reply.
    expect(chat.ai_messages).to_have_text(["R"])
    chat.expect_idle()
    # The trajectory frame still finds the reply: the row from the history.
    expect(chat.trajectory_buttons(chat.ai_rows.last)).to_have_count(1)


def test_frames_held_during_loading_land_below_the_history(
    bot_unstarted, open_chat, fake_socket
):
    conv = bot_unstarted.seed_conversation("Main", [("user", "q")])
    fake_socket.on_connect = [
        busy(True, conv, replay=True),
        line("Working on it", conv),
        reply("Done", conv),  # not in the history yet: sent before it was stored
    ]

    chat = open_chat()

    expect(chat.messages).to_have_text(["q", "Working on it", "Done"])
    chat.expect_working()

    fake_socket.send(busy(False, conv))

    chat.expect_idle()
    expect(chat.messages).to_have_count(3)


def test_a_turn_started_while_loading_reloads_the_history_first(
    bot_unstarted, open_chat, fake_socket, page
):
    # A busy frame that isn't the replay (no "replay") means a turn started
    # after the tab asked for the history, so that history lacks the turn's
    # message: the tab loads it again, and the frames after it wait for that.
    conv = bot_unstarted.seed_conversation(
        "Main", [("user", "q-old"), ("assistant", "a-old"), ("user", "q-new")]
    )
    fake_socket.on_connect = [busy(True, conv), line("Step one", conv)]
    loads = []

    def history_from_before_the_turn(route):
        response = route.fetch()
        data = response.json()
        loads.append(len(data["messages"]))
        if len(loads) == 1:  # the first load predates the turn's message
            data["messages"] = data["messages"][:-1]
        route.fulfill(response=response, json=data)

    page.route("**/api/messages?*", history_from_before_the_turn)

    chat = open_chat()

    # The reloaded history brings the turn's message, once, above its frames.
    expect(chat.messages).to_have_text(["q-old", "a-old", "q-new", "Step one"])
    chat.expect_working()
    assert len(loads) == 2


def test_frames_for_another_conversation_are_left_out(
    bot_unstarted, open_chat, fake_socket
):
    other = bot_unstarted.seed_conversation("Other", [("user", "q-other")])
    main = bot_unstarted.seed_conversation("Main", [("user", "q-main")])
    chat = open_chat()
    expect(chat.active_conversation).to_contain_text("Main")

    fake_socket.send(line("not for this tab", other))
    fake_socket.send(reply("nor this", other))
    fake_socket.send(line("for this tab", main))  # frames arrive in order

    expect(chat.ai_messages).to_have_text(["for this tab"])
    expect(chat.user_messages).to_have_text(["q-main"])


def test_a_dropped_connection_resets_then_reconnects_and_catches_up(
    bot_unstarted, open_chat, fake_socket
):
    conv = bot_unstarted.seed_conversation("Main", [("user", "q"), ("assistant", "R")])
    fake_socket.on_connect = [busy(True, conv, replay=True)]
    chat = open_chat()
    chat.expect_working()
    chat.input.fill("draft")
    expect(chat.send_button).to_be_enabled()

    fake_socket.on_connect = [busy(True, conv, replay=True), line("still going", conv)]
    fake_socket.drop()

    # Disconnected: nothing can be sent and the working state is cleared
    # (the server replays it on reconnect) ...
    expect(chat.send_button).to_be_disabled()
    chat.expect_idle()

    # ... and about a second later it reconnects and catches up, once.
    expect(chat.send_button).to_be_enabled()
    chat.expect_working()
    expect(chat.messages).to_have_text(["q", "R", "still going"])
    assert len(fake_socket.connections) == 2
    expect(chat.input).to_have_value("draft")  # what was being typed survives


def test_a_turn_that_never_started_clears_the_working_state(open_chat, fake_socket):
    chat = open_chat()  # in the test body: fake_socket must be in place first

    chat.send("hello")
    # The dots show as soon as the message is sent; the Stop button only
    # once the server says the turn started, which here it never does.
    expect(chat.thinking).to_be_visible()
    expect(chat.stop_button).to_be_hidden()
    fake_socket.wait_for_received({"type": "message", "content": "hello"})

    # e.g. the bot is restarting: the message was refused, no turn will run
    fake_socket.send(
        {
            "type": "message",
            "content": "Restarting, please send that again in a few seconds.",
            "not_started": True,
        }
    )

    expect(chat.ai_messages).to_have_text(
        ["Restarting, please send that again in a few seconds."]
    )
    expect(chat.thinking).to_be_hidden()
