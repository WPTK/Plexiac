"""Typing a caption on a phone: the picture, the caption and the buttons stay on screen above the keyboard.

No test browser raises a keyboard, and iOS Safari would not resize the page for one if it did: only the visual viewport
shrinks. So the page gets a `visualViewport` of the test's own, and the test shrinks it while the caption has focus."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from .conftest import shot
from .test_editor_browser import TALL, open_editor
from .test_editor_gif_browser import open_gif
from .test_editor_strip_browser import open_strip

pytestmark = pytest.mark.browser

FAKE_VIEWPORT = """(() => {
  const fake = new EventTarget();
  const over = {};
  for (const [name, real] of [['height', () => innerHeight], ['width', () => innerWidth], ['offsetTop', () => 0], ['scale', () => 1]])
    Object.defineProperty(fake, name, { get: () => over[name] ?? real() });
  Object.defineProperty(window, 'visualViewport', { configurable: true, get: () => fake });
  window.keyboard = (values) => { Object.assign(over, values); fake.dispatchEvent(new Event('resize')); fake.dispatchEvent(new Event('scroll')); };
})();"""

# Whole inside the part of the window the keyboard leaves, and on top there.
SEEN = """(el, [top, bottom]) => { const b = el.getBoundingClientRect();
  const at = document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2);
  return b.height > 0 && b.y >= top - 1 && b.bottom <= bottom + 1 && !!at && (at === el || el.contains(at) || at.contains(el)); }"""


@pytest.fixture
def typing_page(browser, app_url):
    contexts = []

    def make(width=390, height=664, touch=True):
        context = browser.new_context(viewport={"width": width, "height": height}, has_touch=touch, is_mobile=touch, device_scale_factor=1)
        contexts.append(context)
        context.add_init_script(FAKE_VIEWPORT)
        page = context.new_page()
        page.set_default_timeout(10_000)
        return page

    yield make
    for context in contexts:
        context.close()


def settle(page) -> None:
    page.evaluate("new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(done))))")


def keyboard(page, **values) -> None:
    page.evaluate("v => window.keyboard(v)", values)
    settle(page)


def seen(page, selector: str, top: float, bottom: float) -> bool:
    return page.locator(selector).first.evaluate(SEEN, [top, bottom])


@pytest.mark.parametrize("opener, controls", [(open_editor, ["#caption", "[data-act=save]", "[data-options]"]),
                                              (open_gif, ["#caption", "#make-gif", "[data-options]"]),
                                              (open_strip, ["#caption", "[data-act=save]", "[data-options]"])],
                         ids=["meme", "gif", "strip"])
def test_the_picture_the_caption_and_the_buttons_stay_above_the_keyboard(typing_page, app_url, opener, controls):
    page = typing_page()
    opener(page, app_url, t=5000)
    page.locator("#caption").focus()
    keyboard(page, height=360)
    expect(page.locator(".pin")).to_have_css("position", "sticky")
    for strip in ("[data-scrub]", "[data-scrub-gif]", "#panels"):
        expect(page.locator(strip)).to_be_hidden()
    for selector in ["figure.pic", *controls]:
        assert seen(page, selector, 0, 360), f"{selector} is not on screen above the keyboard"
    page.evaluate(TALL)
    page.evaluate("window.scrollBy(0, 500)")
    settle(page)
    for selector in ["figure.pic", *controls]:
        assert seen(page, selector, 0, 360), f"{selector} left the screen with the script"
    shot(page, f"typing-{opener.__name__}")


def test_the_block_follows_a_visual_viewport_that_has_panned_down(typing_page, app_url):
    """iOS Safari moves the visual viewport down inside an unchanged page; the block stays at the top of what shows."""
    page = typing_page()
    open_editor(page, app_url)
    page.evaluate(TALL)
    page.locator("#caption").focus()
    page.evaluate("window.scrollBy(0, 500)")
    keyboard(page, height=360, offsetTop=120)
    for selector in ["figure.pic", "#caption", "[data-options]"]:
        assert seen(page, selector, 120, 480), f"{selector} is outside the part of the page on screen"


def test_leaving_the_caption_brings_the_frame_strip_back_and_nothing_scrolls(typing_page, app_url):
    page = typing_page()
    open_editor(page, app_url)
    before = page.locator("figure.pic").bounding_box()
    at = page.evaluate("scrollY")
    page.locator("#caption").focus()
    keyboard(page, height=360)
    assert page.evaluate("scrollY") == at
    expect(page.locator("#caption")).to_be_focused()
    page.locator("#caption").blur()
    keyboard(page, height=664)
    expect(page.locator("[data-scrub]")).to_be_visible()
    assert page.locator("figure.pic").bounding_box() == before
    assert page.evaluate("scrollY") == at


@pytest.mark.parametrize("values", [{"height": 220}, {"height": 360, "scale": 2}], ids=["no room", "zoomed"])
def test_where_the_block_would_not_fit_it_lets_go_as_before_and_comes_back(typing_page, app_url, values):
    page = typing_page()
    open_editor(page, app_url)
    page.locator("#caption").focus()
    keyboard(page, **values)
    expect(page.locator(".pin")).to_have_css("position", "static")
    expect(page.locator("[data-scrub]")).to_be_visible()
    keyboard(page, height=400, scale=1)
    expect(page.locator(".pin")).to_have_css("position", "sticky")
    expect(page.locator("[data-scrub]")).to_be_hidden()


@pytest.mark.parametrize("width, height, touch", [(1280, 800, False), (900, 800, False), (844, 390, True)],
                         ids=["desktop", "narrow desktop window", "phone on its side"])
def test_desktop_and_a_phone_on_its_side_keep_the_frame_strip_while_typing(typing_page, app_url, width, height, touch):
    page = typing_page(width, height, touch)
    open_editor(page, app_url)
    page.locator("#caption").focus()
    keyboard(page, height=height // 2)
    expect(page.locator("[data-scrub]")).to_be_visible()
    expect(page.locator(".pin")).not_to_have_css("position", "sticky")
