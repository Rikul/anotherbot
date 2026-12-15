"""How replies and messages are shown: markdown or raw, sanitizing, copy, theme.

Replies render as markdown (marked + DOMPurify, both vendored) unless the
header switch is on Raw; either way the original text is kept, so switching
and copying always use what the model sent.
"""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e

MARKDOWN_REPLY = """# Title

**bold** and `code`

- one
- two

| a | b |
|---|---|
| 1 | 2 |"""


def test_replies_render_as_markdown_by_default(chat, fake_llm):
    fake_llm.reply(MARKDOWN_REPLY)

    chat.send("show me markdown")

    bubble = chat.ai_messages.last
    expect(bubble.get_by_role("heading", name="Title")).to_be_visible()
    expect(bubble.locator("strong")).to_have_text("bold")
    expect(bubble.locator("code")).to_have_text("code")
    expect(bubble.get_by_role("listitem")).to_have_text(["one", "two"])
    expect(bubble.get_by_role("cell", name="2")).to_be_visible()
    expect(chat.markdown_button).to_have_attribute("aria-pressed", "true")
    expect(chat.raw_button).to_have_attribute("aria-pressed", "false")


def test_raw_mode_shows_the_source_and_is_remembered(chat, fake_llm):
    fake_llm.reply("**bold** reply")
    chat.send("hi")
    bubble = chat.ai_messages.last
    expect(bubble.locator("strong")).to_have_text("bold")

    chat.raw_button.click()

    expect(bubble).to_have_text("**bold** reply")
    expect(bubble.locator("strong")).to_have_count(0)
    expect(chat.raw_button).to_have_attribute("aria-pressed", "true")
    expect(chat.markdown_button).to_have_attribute("aria-pressed", "false")

    # New replies come in raw too, and the choice survives a reload.
    fake_llm.reply("_second_")
    chat.send("again")
    expect(chat.ai_messages.last).to_have_text("_second_")
    chat.page.reload()
    chat.wait_connected()
    expect(chat.ai_messages).to_have_text(["**bold** reply", "_second_"])
    expect(chat.raw_button).to_have_attribute("aria-pressed", "true")

    chat.markdown_button.click()

    expect(chat.ai_messages.first.locator("strong")).to_have_text("bold")
    expect(chat.ai_messages.last.locator("em")).to_have_text("second")


HOSTILE_REPLY = """<script>window.__pwned = 1</script>
<img src="x" onerror="window.__pwned = 2">
<iframe src="/"></iframe>
<b onclick="window.__pwned = 3">bold html</b>

![remote pic](http://example.invalid/pic.png)

[a link](https://example.invalid/page)"""


def test_reply_html_is_sanitized_and_nothing_loads(chat, fake_llm):
    remote = []
    chat.page.on(
        "request",
        lambda r: remote.append(r.url) if "example.invalid" in r.url else None,
    )
    fake_llm.reply(HOSTILE_REPLY)

    chat.send("<b>not bold</b>")

    bubble = chat.ai_messages.last
    expect(bubble).to_contain_text("bold html")
    for tag in ("script", "img", "iframe", "b", "[onclick]", "[onerror]"):
        expect(bubble.locator(tag)).to_have_count(0)
    # A markdown image becomes a link, fetched only if clicked; links open in a new tab.
    pic = bubble.get_by_role("link", name="remote pic")
    expect(pic).to_have_attribute("href", "http://example.invalid/pic.png")
    link = bubble.get_by_role("link", name="a link")
    expect(link).to_have_attribute("target", "_blank")
    expect(link).to_have_attribute("rel", "noopener noreferrer")
    # The user's own text is shown as typed, never as HTML.
    expect(chat.user_messages.last).to_have_text("<b>not bold</b>")
    expect(chat.user_messages.last.locator("b")).to_have_count(0)

    chat.raw_button.click()
    expect(bubble).to_contain_text("<script>window.__pwned = 1</script>")
    expect(bubble.locator("script")).to_have_count(0)

    chat.page.wait_for_timeout(500)  # let anything that would load try to
    assert chat.page.evaluate("window.__pwned") is None
    assert remote == []


def test_copy_button_copies_the_source(chat, fake_llm):
    chat.page.context.grant_permissions(
        ["clipboard-read", "clipboard-write"], origin=chat.bot.url
    )
    fake_llm.reply("**bold** text")
    chat.send("hi")
    row = chat.ai_rows.last
    copy = row.get_by_role("button", name="Copy reply")

    row.hover()
    copy.click()

    expect(row.get_by_role("button", name="Copied")).to_be_visible()
    assert chat.page.evaluate("navigator.clipboard.readText()") == "**bold** text"
    expect(copy).to_be_attached(timeout=5000)  # back to "Copy reply" after a moment


# Plain http://<lan-ip> (e.g. Docker) is not a secure context, so there is no
# Clipboard API; the copy button falls back to a hidden textarea.
NO_CLIPBOARD_API = """
Object.defineProperty(Navigator.prototype, 'clipboard', { get: () => undefined });
document.addEventListener('copy', () => {
    const el = document.activeElement;
    window.__copied = el && 'value' in el
        ? el.value.slice(el.selectionStart, el.selectionEnd)
        : String(document.getSelection());
});
"""


def test_copy_falls_back_without_the_clipboard_api(page, open_chat, fake_llm):
    page.add_init_script(NO_CLIPBOARD_API)
    chat = open_chat()
    assert page.evaluate("navigator.clipboard") is None
    fake_llm.reply("**line one**\n\nline two")
    chat.send("hi")
    row = chat.ai_rows.last

    row.hover()
    row.get_by_role("button", name="Copy reply").click()

    expect(row.get_by_role("button", name="Copied")).to_be_visible()
    assert page.evaluate("window.__copied") == "**line one**\n\nline two"


def test_theme_toggle_is_remembered(chat):
    html = chat.page.locator("html")
    expect(html).to_have_attribute("data-theme", "dark")

    chat.theme_button.click()

    expect(html).to_have_attribute("data-theme", "light")
    chat.page.reload()
    chat.wait_connected()
    expect(html).to_have_attribute("data-theme", "light")
    chat.theme_button.click()
    expect(html).to_have_attribute("data-theme", "dark")
