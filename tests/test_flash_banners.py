"""Page banners: success fades out after 4 s, information after 5 s, warnings and errors stay until closed. One
central change in base.html, so every signed-in page behaves the same. Real actions produce the banners; nothing is
sent anywhere."""
import pytest
from playwright.sync_api import expect, sync_playwright

from tests.test_dashboard_carousel_upload import _login, live  # noqa: F401
from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401

BANNER = ".flash-container .alert"
CONTRAST = """e => {
  const rgb = c => c.match(/[0-9.]+/g).slice(0, 3).map(Number);
  const lum = c => { const v = rgb(c).map(x => { x /= 255; return x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4; });
                     return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]; };
  const s = getComputedStyle(e), a = lum(s.color), b = lum(s.backgroundColor);
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
}"""


@pytest.mark.parametrize("category, colour, wait", [
    ("success", "alert-success", "4000"), ("info", "alert-info", "5000"), ("message", "alert-info", "5000"),
    ("warning", "alert-warning", None), ("danger", "alert-danger", None), ("error", "alert-info", None),
])
def test_each_kind_of_banner_gets_the_right_timing_and_keeps_its_colour(client, auth_headers, category, colour, wait):
    with client.session_transaction() as s:
        s["_flashes"] = [(category, f"A {category} banner")]
    page = client.get("/settings/").get_data(as_text=True)
    banner = page.split('<div class="flash-container">')[1].split("</div>")[0]
    assert f"A {category} banner" in banner and colour in banner and "alert-dismissible" in banner
    assert 'data-bs-dismiss="alert"' in banner                          # the close button is still there
    if wait:
        assert f'data-autohide="{wait}"' in banner
    else:
        assert "data-autohide" not in banner                            # stays until closed


def test_only_page_banners_are_timed_not_other_messages_on_the_page(client, auth_headers):
    page = client.get("/settings/").get_data(as_text=True)
    assert page.count('data-autohide="') == 0                           # no banner, so nothing is timed
    assert ".flash-container .alert[data-autohide]" in page


def visible(page):
    return [t.strip() for t in page.locator(BANNER).all_inner_texts()]


@pytest.mark.parametrize("viewport", [{"width": 1366, "height": 800}, {"width": 390, "height": 844}],
                         ids=["desktop", "phone"])
def test_banners_fade_or_stay_in_a_browser(live, viewport):
    with sync_playwright() as p:
        browser, page, errors = _login(p, live, viewport)
        page.mouse.move(1, viewport["height"] - 1)                      # pointer away from the banners

        # Success: "Settings saved." fades out after about 4 seconds.
        page.goto(live["base"] + "/settings/")
        page.click('#settingsForm button[type="submit"]'); page.wait_for_load_state()
        expect(page.locator(BANNER, has_text="Settings saved.")).to_be_visible()
        page.wait_for_timeout(3000)
        expect(page.locator(BANNER, has_text="Settings saved.")).to_be_visible()
        expect(page.locator(BANNER, has_text="Settings saved.")).to_have_count(0, timeout=3000)

        # A warning next to a success: the success goes, the warning stays until closed.
        page.goto(live["base"] + "/settings/")
        page.check("#auto-low_stock")
        page.click('#settingsForm button[type="submit"]'); page.wait_for_load_state()
        warning = page.locator(BANNER, has_text="were not switched on")
        expect(warning).to_be_visible()
        page.wait_for_timeout(6500)
        expect(warning).to_be_visible()
        expect(page.locator(BANNER, has_text="Settings saved.")).to_have_count(0)
        assert "alert-warning" in warning.get_attribute("class")         # yellow
        for theme in ("dark", "light"):                                 # readable text in both themes
            page.evaluate(f"document.documentElement.setAttribute('data-bs-theme', '{theme}')")
            assert warning.evaluate(CONTRAST) >= 7, theme
        page.evaluate("document.documentElement.setAttribute('data-bs-theme', 'dark')")
        warning.locator(".btn-close").click()                           # the manual close still works
        expect(warning).to_have_count(0)

        # An error stays until closed.
        page.goto(live["base"] + "/settings/")
        page.evaluate("""() => { const f = document.querySelector('#autoReminderLimit');
                                 f.removeAttribute('min'); f.removeAttribute('max'); f.value = '500'; }""")
        page.click('#settingsForm button[type="submit"]'); page.wait_for_load_state()
        error = page.locator(BANNER, has_text="Nothing was saved")
        expect(error).to_be_visible()
        page.wait_for_timeout(6500)
        expect(error).to_be_visible()

        # Information fades out after about 5 seconds.
        page.goto(live["base"] + "/admin/stop-impersonate"); page.wait_for_load_state()
        info = page.locator(BANNER, has_text="Returned to admin view.")
        expect(info).to_be_visible()
        page.wait_for_timeout(4000)
        expect(info).to_be_visible()
        expect(info).to_have_count(0, timeout=3000)

        # The fade is smooth, not instant.
        page.goto(live["base"] + "/settings/")
        page.click('#settingsForm button[type="submit"]'); page.wait_for_load_state()
        duration = page.locator(BANNER).first.evaluate("e => getComputedStyle(e).transitionDuration")
        assert duration == "0.6s"
        assert page.evaluate("document.documentElement.scrollWidth") <= viewport["width"] + 1
        assert not errors, errors
        browser.close()


def test_pointing_at_a_banner_pauses_it_on_desktop(live):
    with sync_playwright() as p:
        browser, page, errors = _login(p, live, {"width": 1366, "height": 800})
        page.goto(live["base"] + "/settings/")
        page.click('#settingsForm button[type="submit"]'); page.wait_for_load_state()
        saved = page.locator(BANNER, has_text="Settings saved.")
        saved.hover()
        page.wait_for_timeout(5500)
        expect(saved).to_be_visible()                                   # paused while being read
        page.mouse.move(1, 790)
        expect(saved).to_have_count(0, timeout=6000)                    # then finishes its countdown
        assert not errors, errors
        browser.close()

