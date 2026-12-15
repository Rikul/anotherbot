"""Attachments: staging, uploading, how sent files show, the lightbox, paste.

Files are uploaded over HTTP first (``/api/upload``); the message frame then
names them, and the agent sends them to the model as image or file parts.
History keeps ``[Attachment: <stored name>]`` markers, which the UI shows as
thumbnails (images) or download chips (other files).
"""

import base64
import re

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e

# A valid 1x1 PNG.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def png(name="dot.png"):
    return {"name": name, "mimeType": "image/png", "buffer": PNG}


def text_file(name="notes.txt", content=b"some notes\n"):
    return {"name": name, "mimeType": "text/plain", "buffer": content}


def model_user_content(fake_llm):
    """The user message of the last request the model got."""
    return fake_llm.requests[-1]["messages"][-1]["content"]


def test_sending_an_image(chat, fake_llm):
    chat.file_input.set_input_files(png())

    expect(chat.staged_files).to_have_text(["dot.png×"])
    expect(chat.send_button).to_be_enabled()  # a file alone can be sent

    fake_llm.reply("Nice dot")
    chat.input.fill("look")
    chat.send_button.click()

    expect(chat.user_messages).to_have_count(1)
    expect(chat.user_messages.first).to_contain_text("look")
    thumb = chat.thumbnails.first
    expect(thumb).to_have_accessible_name("View dot.png")
    expect(thumb.locator("img")).to_have_js_property(
        "naturalWidth", 1
    )  # served and decoded
    expect(chat.staged_files).to_have_count(0)
    expect(chat.ai_messages).to_have_text(["Nice dot"])

    text_part, image_part = model_user_content(fake_llm)
    assert text_part == {"type": "text", "text": "look"}
    assert image_part["image_url"][
        "url"
    ] == "data:image/png;base64," + base64.b64encode(PNG).decode("ascii")

    # The history has the same marker, so a reload shows the same thumbnail.
    chat.page.reload()
    chat.wait_connected()
    expect(chat.thumbnails).to_have_count(1)
    expect(chat.thumbnails.first.locator("img")).to_have_js_property("naturalWidth", 1)


def test_a_file_is_a_download_chip(chat, fake_llm):
    chat.file_input.set_input_files(text_file())
    fake_llm.reply("Read it")

    chat.send_button.click()

    chip = chat.file_chips.first
    expect(chip).to_have_text("notes.txt")  # the stored name's UUID prefix is hidden
    expect(chip).to_have_attribute(
        "href", re.compile(r"^/api/uploads/[0-9a-f]{32}_notes\.txt$")
    )
    expect(chat.thumbnails).to_have_count(0)
    expect(chat.ai_messages).to_have_text(["Read it"])
    (_text, file_part) = model_user_content(fake_llm)
    assert file_part["type"] == "file"
    assert file_part["file"]["filename"].endswith("_notes.txt")

    with chat.page.expect_download() as download_info:
        chip.click()

    download = download_info.value
    assert download.suggested_filename == "notes.txt"
    assert open(download.path(), "rb").read() == b"some notes\n"


def test_lightbox_opens_traps_focus_and_closes(chat, fake_llm):
    chat.file_input.set_input_files(png())
    fake_llm.reply("ok")
    chat.send_button.click()
    expect(chat.ai_messages).to_have_text(["ok"])
    thumb = chat.thumbnails.first
    keyboard = chat.page.keyboard

    thumb.click()

    expect(chat.lightbox).to_be_visible()
    expect(chat.lightbox).to_have_accessible_name("dot.png")
    close = chat.lightbox.get_by_role("button", name="Close")
    original = chat.lightbox.get_by_role("link", name=re.compile("Open original"))
    expect(close).to_be_focused()
    expect(original).to_have_attribute(
        "href", re.compile(r"^/api/uploads/[0-9a-f]{32}_dot\.png$")
    )
    keyboard.press("Tab")
    expect(original).to_be_focused()
    keyboard.press("Tab")  # focus stays inside the dialog
    expect(close).to_be_focused()

    keyboard.press("Escape")
    expect(chat.lightbox).to_have_count(0)
    expect(thumb).to_be_focused()

    thumb.click()
    chat.lightbox.locator("img").click()  # clicking the image keeps it open
    expect(chat.lightbox).to_be_visible()
    chat.lightbox.click(position={"x": 5, "y": 5})  # the backdrop closes it
    expect(chat.lightbox).to_have_count(0)

    thumb.click()
    close.click()
    expect(chat.lightbox).to_have_count(0)


def test_staged_files_can_be_removed(chat):
    chat.file_input.set_input_files([png("a.png"), text_file("b.txt")])
    expect(chat.staged_files).to_have_text(["a.png×", "b.txt×"])
    expect(chat.staged_files.first.locator("span")).to_have_attribute(
        "title", "a.png (70 B)"
    )

    chat.remove_staged_buttons.first.click()
    expect(chat.staged_files).to_have_text(["b.txt×"])
    chat.remove_staged_buttons.first.click()

    expect(chat.staged_files).to_have_count(0)
    expect(chat.send_button).to_be_disabled()


def test_pasted_screenshots_get_timestamped_names(chat):
    chat.paste_files([("image.png", "image/png"), ("image.png", "image/png")])

    expect(chat.staged_files).to_have_count(2)
    expect(chat.staged_files.nth(0)).to_have_text(
        re.compile(r"^pasted-\d{8}-\d{6}\.png×$")
    )
    expect(chat.staged_files.nth(1)).to_have_text(
        re.compile(r"^pasted-\d{8}-\d{6}-2\.png×$")
    )

    # A file with a real name keeps it.
    chat.paste_files([("diagram.png", "image/png")])
    expect(chat.staged_files.nth(2)).to_have_text("diagram.png×")


def test_paste_with_text_pastes_the_text_not_the_image(chat):
    # e.g. spreadsheet cells, which come with a picture of the selection
    chat.paste_files([("image.png", "image/png")], text="a\tb")

    # The paste handler runs during the (synchronous) dispatch: no wait needed.
    expect(chat.staged_files).to_have_count(0)
    chat.paste_files([("image.png", "image/png")])  # the same paste without text
    expect(chat.staged_files).to_have_count(1)


def test_too_large_upload_is_refused(chat):
    chat.file_input.set_input_files(text_file("big.txt", b"x" * (6 * 1024 * 1024)))

    chat.send_button.click()

    expect(chat.system_messages.last).to_have_text(
        "Attachment upload failed: Upload exceeds 5 MB limit"
    )
    expect(chat.user_messages).to_have_count(0)
    expect(chat.staged_files).to_have_text(["big.txt×"])  # kept, to remove or retry
    expect(chat.send_button).to_be_enabled()


def test_missing_image_falls_back_to_a_plain_chip(bot_unstarted, open_chat):
    # e.g. a CLI attachment, which never went through the web upload dir
    bot_unstarted.seed_conversation(
        "Old", [("user", f"see [Attachment: {'ab' * 16}_gone.png]")]
    )
    chat = open_chat()

    chip = chat.file_chips.first
    expect(chip).to_have_text("gone.png")
    expect(chip).to_have_attribute("title", "File not available")
    expect(chat.user_messages.first.get_by_role("link")).to_have_count(0)
    expect(chat.thumbnails).to_have_count(0)
    expect(chat.user_messages.first).to_contain_text("see")
