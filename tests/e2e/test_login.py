"""Login with ``WEB_PASSWORD``: the login page, the session cookie, logout.

Without a password there is no login at all (the bot then only listens on
localhost).
"""

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import ChatPage, LoginPage

pytestmark = pytest.mark.e2e

PASSWORD = "s3cret-pass"


@pytest.fixture
def secured_bot(bot_unstarted):
    bot_unstarted.start({"WEB_PASSWORD": PASSWORD})
    return bot_unstarted


def log_in(page, bot) -> ChatPage:
    page.goto(bot.url)
    LoginPage(page).log_in(PASSWORD)
    chat = ChatPage(page, bot)
    chat.wait_connected()
    return chat


def test_the_ui_needs_a_login(page, secured_bot):
    login = LoginPage(page)

    page.goto(secured_bot.url)

    expect(page).to_have_url(f"{secured_bot.url}/login")
    expect(login.password).to_be_focused()

    login.log_in("wrong")

    expect(login.error).to_have_text("Wrong password.")
    expect(page).to_have_url(f"{secured_bot.url}/login")
    expect(login.submit).to_be_enabled()  # ready to try again

    login.log_in(PASSWORD)

    expect(page).to_have_url(f"{secured_bot.url}/")
    chat = ChatPage(page, secured_bot)
    chat.wait_connected()
    expect(chat.logout_button).to_be_visible()


def test_the_session_lasts_until_logout(page, secured_bot, fake_llm):
    chat = log_in(page, secured_bot)
    fake_llm.reply("hi there")
    chat.send("hello")
    expect(chat.ai_messages).to_have_text(["hi there"])

    page.reload()
    chat.wait_connected()
    expect(chat.ai_messages).to_have_text(["hi there"])
    page.goto(f"{secured_bot.url}/login")  # already logged in: back to the chat
    expect(page).to_have_url(f"{secured_bot.url}/")
    chat.wait_connected()

    chat.logout_button.click()

    expect(page).to_have_url(f"{secured_bot.url}/login")
    page.goto(secured_bot.url)
    expect(page).to_have_url(f"{secured_bot.url}/login")
    assert page.request.get(f"{secured_bot.url}/api/conversations").status == 401


def test_an_expired_session_goes_back_to_the_login(page, secured_bot):
    chat = log_in(page, secured_bot)

    page.context.clear_cookies()  # e.g. the cookie expired
    chat.send("/help")  # its reply makes the page call the API

    expect(page).to_have_url(f"{secured_bot.url}/login")


def test_without_a_password_there_is_no_login(chat):
    expect(chat.logout_button).to_be_hidden()
    assert chat.page.request.get(f"{chat.bot.url}/login").status == 404
