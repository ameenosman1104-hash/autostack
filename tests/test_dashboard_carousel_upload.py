"""Dashboard carousel: images chosen from a computer or phone, validated and compressed on the server, kept in the
shop's own database (so they survive restarts and redeploys), admin-only, and never visible to another shop."""
import json
import os
import threading
from io import BytesIO

import pytest
from PIL import Image
from playwright.sync_api import expect, sync_playwright
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

from app import create_app
from app.tenant_db import get_setting
from tests.test_supplier_invoices_phase1 import app, client, auth_headers  # noqa: F401

TID, OTHER = 10, 20
PASSWORD = "carousel-browser-password"


def image_bytes(fmt="JPEG", size=(800, 400), color=(0, 160, 80), mode="RGB", noise=False, **save):
    image = Image.new(mode, size, color)
    if noise:  # a detailed photo: noise compresses poorly, like real camera images
        patch = noise if isinstance(noise, tuple) else size
        image.paste(Image.frombytes("RGB", patch, os.urandom(patch[0] * patch[1] * 3)))
    out = BytesIO()
    image.save(out, fmt, **save)
    return out.getvalue()


def make_admin(tenant=TID):
    from app.main_db import get_conn as main_conn
    conn = main_conn()
    conn.execute("UPDATE tenants SET is_admin=1, password_hash=? WHERE id=?", (generate_password_hash(PASSWORD), tenant))
    conn.commit(); conn.close()


def add_other_shop():
    from app.main_db import get_conn as main_conn
    conn = main_conn()
    conn.execute("INSERT INTO tenants (id, business_name, username, password_hash) VALUES (?, 'Other Shop', 'other', 'x')", (OTHER,))
    conn.commit(); conn.close()


def upload(client, data, name="photo.jpg", mime="image/jpeg"):
    return client.post("/carousel/images", data={"image": (BytesIO(data), name, mime)}, content_type="multipart/form-data")


def save_slides(client, **fields):
    form = {f"slide_{k}": v for k, v in fields.items()}
    return client.post("/carousel/save", data=form)


@pytest.fixture
def admin(app, client, auth_headers):
    make_admin()
    return client


# ── Upload and validation ───────────────────────────────────────────────────

@pytest.mark.parametrize("fmt, name, mime", [("JPEG", "shop.jpg", "image/jpeg"), ("JPEG", "shop.JPEG", "image/jpeg"),
                                             ("PNG", "shop.png", "image/png"), ("WEBP", "shop.webp", "image/webp")])
def test_jpg_jpeg_png_and_webp_are_accepted(admin, fmt, name, mime):
    response = upload(admin, image_bytes(fmt), name, mime)
    assert response.status_code == 201, response.json
    served = admin.get(response.json["url"])
    assert served.status_code == 200 and served.mimetype == "image/webp"
    assert Image.open(BytesIO(served.data)).size == (800, 400)


def test_large_images_are_compressed_resized_and_stripped_of_metadata(admin):
    exif = Image.Exif(); exif[0x8825] = {2: (33.0, 55.0, 0.0)}                 # GPS position
    big = image_bytes("JPEG", size=(4000, 3000), noise=(2000, 1500), quality=90, exif=exif.tobytes())
    assert len(big) > 2 * 1024 * 1024
    response = upload(admin, big)
    assert response.status_code == 201, response.json
    assert (response.json["width"], response.json["height"]) == (1440, 1080)
    assert response.json["bytes"] < len(big) / 2
    stored = Image.open(BytesIO(admin.get(response.json["url"]).data))
    assert stored.size == (1440, 1080) and not stored.getexif().get(0x8825)


def test_phone_photo_orientation_is_kept(admin):
    exif = Image.Exif(); exif[0x0112] = 6                                        # rotated 90° by the camera
    response = upload(admin, image_bytes("JPEG", size=(800, 400), exif=exif.tobytes()))
    assert (response.json["width"], response.json["height"]) == (400, 800)


def test_transparent_png_keeps_transparency(admin):
    response = upload(admin, image_bytes("PNG", mode="RGBA", color=(0, 0, 0, 0)), "logo.png", "image/png")
    stored = Image.open(BytesIO(admin.get(response.json["url"]).data))
    assert stored.mode == "RGBA" and stored.getpixel((5, 5))[3] == 0


@pytest.mark.parametrize("data, name, message", [
    (b"x" * (5 * 1024 * 1024 + 1), "huge.jpg", "larger than 5 MB"),
    (b"not an image at all", "fake.jpg", "not a valid JPG, PNG or WEBP image"),
    (image_bytes("GIF"), "anim.gif", "Use a JPG, JPEG, PNG or WEBP image"),
    (image_bytes("GIF"), "renamed.png", "Use a JPG, JPEG, PNG or WEBP image"),     # content checked, not the name
    (image_bytes("PNG"), "script.svg", "Use a JPG, JPEG, PNG or WEBP image"),
    (image_bytes("JPEG")[:400], "cut.jpg", "not a valid JPG, PNG or WEBP image"),  # truncated upload
], ids=["over-5MB", "not-an-image", "gif", "gif-renamed-png", "svg-name", "truncated"])
def test_invalid_uploads_are_refused(admin, data, name, message):
    response = upload(admin, data, name)
    assert response.status_code == 400 and message in response.json["error"]


def test_decompression_bomb_is_refused(admin):
    response = upload(admin, image_bytes("PNG", size=(9000, 9000), mode="L", color=0), "bomb.png", "image/png")
    assert response.status_code == 400 and "too many pixels" in response.json["error"]


def test_only_administrators_can_upload_or_save(app, client, auth_headers):
    assert upload(client, image_bytes()).status_code == 403
    assert save_slides(client, url_1="https://example.com/a.jpg").status_code == 403
    assert get_setting(TID, "carousel_slides", "") == ""


def test_anonymous_users_get_nothing(app, client):
    assert client.get("/carousel/images/1").status_code == 302
    assert upload(client, image_bytes()).status_code == 302


def test_csrf_is_required(app, client, auth_headers):
    make_admin()
    app.config.update(WTF_CSRF_ENABLED=True)
    assert upload(client, image_bytes()).status_code == 400


# ── Saving slides ───────────────────────────────────────────────────────────

def test_uploaded_url_title_and_subtitle_slides_save_together(admin):
    image_id = upload(admin, image_bytes()).json["id"]
    response = save_slides(admin, image_1=str(image_id), title_1="Dunlop Zone", sub_1="Premium tyres",
                           url_2="https://example.com/b.jpg", title_2="Link slide", sub_2="From a URL")
    assert response.status_code == 302
    slides = json.loads(get_setting(TID, "carousel_slides"))
    assert slides == [{"url": f"/carousel/images/{image_id}", "image_id": image_id, "title": "Dunlop Zone", "subtitle": "Premium tyres"},
                      {"url": "https://example.com/b.jpg", "title": "Link slide", "subtitle": "From a URL"}]
    page = admin.get("/").get_data(as_text=True)
    assert f'src="/carousel/images/{image_id}"' in page and "Dunlop Zone" in page and "https://example.com/b.jpg" in page


def test_replace_and_remove_clean_up_old_images(admin):
    first = upload(admin, image_bytes()).json["id"]
    save_slides(admin, image_1=str(first), title_1="One")
    second = upload(admin, image_bytes("PNG"), "new.png", "image/png").json["id"]
    save_slides(admin, image_1=str(second), title_1="One")                       # replaced
    assert admin.get(f"/carousel/images/{first}").status_code == 404
    assert admin.get(f"/carousel/images/{second}").status_code == 200
    save_slides(admin, title_1="One")                                            # removed
    assert admin.get(f"/carousel/images/{second}").status_code == 404
    assert json.loads(get_setting(TID, "carousel_slides")) == []


def stored_ids():
    from app.tenant_db import get_conn
    conn = get_conn(TID)
    ids = [row[0] for row in conn.execute("SELECT id FROM carousel_images ORDER BY id")]
    conn.close()
    return ids


def test_unsaved_uploads_are_bounded_with_no_saved_carousel(admin):
    pending = [upload(admin, image_bytes()).json["id"] for _ in range(13)]
    assert stored_ids() == pending[-10:]


def test_unsaved_uploads_are_bounded_and_saved_images_kept(admin):
    """Repeated uploads or cancelled edits keep only the 10 newest unsaved images; saved slides are never touched."""
    saved = upload(admin, image_bytes()).json["id"]
    save_slides(admin, image_1=str(saved), title_1="Saved")
    pending = [upload(admin, image_bytes("PNG"), "p.png", "image/png").json["id"] for _ in range(15)]
    assert stored_ids() == [saved, *pending[-10:]]
    assert admin.get(f"/carousel/images/{saved}").status_code == 200
    assert admin.get(f"/carousel/images/{pending[0]}").status_code == 404
    save_slides(admin, image_1=str(pending[-1]), title_1="Newest")             # the newest upload is still usable
    assert json.loads(get_setting(TID, "carousel_slides"))[0]["image_id"] == pending[-1]


def test_upload_wins_over_a_url_and_unknown_ids_are_ignored(admin):
    image_id = upload(admin, image_bytes()).json["id"]
    save_slides(admin, image_1=str(image_id), url_1="https://example.com/old.jpg", image_2="999", url_2="")
    slides = json.loads(get_setting(TID, "carousel_slides"))
    assert slides == [{"url": f"/carousel/images/{image_id}", "image_id": image_id, "title": "", "subtitle": ""}]


def test_images_stay_inside_their_shop(admin):
    add_other_shop()
    image_id = upload(admin, image_bytes()).json["id"]
    with admin.session_transaction() as session:
        session["impersonate_id"] = OTHER                                        # admin now working in the other shop
    assert admin.get(f"/carousel/images/{image_id}").status_code == 404
    save_slides(admin, image_1=str(image_id), title_1="Borrowed")                 # another shop's id is not usable
    assert json.loads(get_setting(OTHER, "carousel_slides")) == []
    with admin.session_transaction() as session:
        session.pop("impersonate_id")
    assert admin.get(f"/carousel/images/{image_id}").status_code == 200          # untouched in its own shop


def test_images_survive_a_restart(app, admin, tmp_path):
    image_id = upload(admin, image_bytes()).json["id"]
    save_slides(admin, image_1=str(image_id), title_1="Kept")
    restarted = create_app()                                                     # same data disk, fresh process state
    restarted.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    fresh = restarted.test_client()
    with fresh.session_transaction() as session:
        session["_user_id"] = str(TID); session["_fresh"] = True
    assert fresh.get(f"/carousel/images/{image_id}").status_code == 200
    assert f'src="/carousel/images/{image_id}"' in fresh.get("/").get_data(as_text=True)


# ── Automatic saving, one slide at a time ───────────────────────────────────

def save_slot(client, slot, **body):
    return client.post(f"/carousel/slides/{slot}", json=body)


def saved_slides(tid=TID):
    return json.loads(get_setting(tid, "carousel_slides") or "[]")


def test_each_slide_saves_on_its_own_and_keeps_its_position(admin):
    image_id = upload(admin, image_bytes()).json["id"]
    response = save_slot(admin, 3, image_id=image_id, title="Third", subtitle="Uploaded")
    assert response.status_code == 200
    assert response.json["slide"] == {"url": f"/carousel/images/{image_id}", "image_id": image_id,
                                      "title": "Third", "subtitle": "Uploaded", "slot": 3}
    save_slot(admin, 1, url="https://example.com/a.jpg", title="First")
    assert [(s["slot"], s["title"]) for s in saved_slides()] == [(1, "First"), (3, "Third")]
    save_slot(admin, 3, image_id=image_id, title="Third, renamed", subtitle="Uploaded")      # title change only
    assert saved_slides()[1]["title"] == "Third, renamed" and saved_slides()[0]["url"] == "https://example.com/a.jpg"
    page = admin.get("/").get_data(as_text=True)
    assert page.index("https://example.com/a.jpg") < page.index(f"/carousel/images/{image_id}")


def test_replacing_or_removing_a_slide_deletes_only_its_old_image(admin):
    one, two = (upload(admin, image_bytes()).json["id"] for _ in range(2))
    save_slot(admin, 1, image_id=one, title="One"); save_slot(admin, 2, image_id=two, title="Two")
    three = upload(admin, image_bytes("PNG"), "new.png", "image/png").json["id"]
    save_slot(admin, 1, image_id=three, title="One")                                         # replaced
    assert stored_ids() == [two, three]
    response = save_slot(admin, 2, title="Two")                                              # removed
    assert response.json["slide"] is None and stored_ids() == [three]
    assert [s["slot"] for s in saved_slides()] == [1]
    save_slot(admin, 1, url="https://example.com/x.jpg", title="One")                         # link replaces upload
    assert stored_ids() == [] and saved_slides()[0]["url"] == "https://example.com/x.jpg"


def test_slides_saved_before_positions_existed_keep_their_order(admin):
    from app.tenant_db import save_setting
    save_setting(TID, "carousel_slides", json.dumps([{"url": "https://e.com/1.jpg", "title": "A", "subtitle": ""},
                                                     {"url": "https://e.com/2.jpg", "title": "B", "subtitle": ""}]))
    assert 'value="https://e.com/2.jpg"' in admin.get("/").get_data(as_text=True)
    save_slot(admin, 2, url="https://e.com/2.jpg", title="B renamed")
    assert [(s["slot"], s["title"]) for s in saved_slides()] == [(1, "A"), (2, "B renamed")]


def test_failed_slide_saves_change_nothing(admin):
    add_other_shop()
    image_id = upload(admin, image_bytes()).json["id"]
    save_slot(admin, 1, image_id=image_id, title="Kept")
    before = saved_slides()
    for slot, body in [(1, {"url": "javascript:alert(1)"}), (1, {"image_id": 99999}), (0, {"url": "https://e.com/a.jpg"}),
                       (6, {"url": "https://e.com/a.jpg"})]:
        response = save_slot(admin, slot, **body)
        assert response.status_code == 400 and response.json["error"], (slot, body)
    assert saved_slides() == before and admin.get(f"/carousel/images/{image_id}").status_code == 200
    with admin.session_transaction() as session:
        session["impersonate_id"] = OTHER
    assert save_slot(admin, 1, image_id=image_id).status_code == 400                          # another shop's image
    assert saved_slides(OTHER) == []


def test_slide_saves_need_an_administrator_and_csrf(app, client, auth_headers):
    assert save_slot(client, 1, url="https://e.com/a.jpg").status_code == 403
    make_admin()
    app.config.update(WTF_CSRF_ENABLED=True)
    assert save_slot(client, 1, url="https://e.com/a.jpg").status_code == 400
    assert get_setting(TID, "carousel_slides", "") == ""


def test_overlapping_saves_never_overwrite_other_slides(app, admin):
    ids = [upload(admin, image_bytes()).json["id"] for _ in range(5)]
    errors = []

    def work(slot):
        client = app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = str(TID); session["_fresh"] = True
        for round_ in range(6):
            response = save_slot(client, slot, image_id=ids[slot - 1], title=f"Slide {slot} round {round_}")
            if response.status_code != 200:
                errors.append(response.get_data(as_text=True))
    threads = [threading.Thread(target=work, args=(slot,)) for slot in range(1, 6)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert not errors
    assert [(s["slot"], s["image_id"], s["title"]) for s in saved_slides()] == \
        [(slot, ids[slot - 1], f"Slide {slot} round 5") for slot in range(1, 6)]
    assert stored_ids() == ids


# ── In Chrome ───────────────────────────────────────────────────────────────

@pytest.fixture
def live(app, client, auth_headers, tmp_path):
    make_admin()
    files = {"small": tmp_path / "shop-front.png", "phone": tmp_path / "IMG_2041.jpg", "gif": tmp_path / "anim.gif"}
    files["small"].write_bytes(image_bytes("PNG", size=(1200, 400), color=(10, 200, 90)))
    files["phone"].write_bytes(image_bytes("JPEG", size=(4000, 3000), noise=True, quality=95))
    files["gif"].write_bytes(image_bytes("GIF"))
    files["fake"] = tmp_path / "broken.jpg"
    files["fake"].write_bytes(b"not really a photo")
    assert files["phone"].stat().st_size > 5 * 1024 * 1024                     # a typical large phone photo
    app.config.update(WTF_CSRF_ENABLED=True)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"base": f"http://127.0.0.1:{server.server_port}", "files": files}
    server.shutdown()


def _login(p, live, viewport):
    try:
        browser = p.chromium.launch(channel="chrome", headless=True)
    except Exception:
        browser = p.chromium.launch(headless=True)
    page = browser.new_page(viewport=viewport)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(live["base"] + "/login")
    page.fill('input[name="username"]', "testuser"); page.fill('input[name="password"]', PASSWORD)
    page.click('button[type="submit"]'); page.wait_for_load_state()
    return browser, page, errors


def wait_until(check, seconds=10):
    import time
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return
        time.sleep(0.1)
    raise AssertionError("condition not reached")


def _open_editor(page):
    page.click("text=Edit Carousel Images")
    expect(page.locator("#carouselModal .modal-title")).to_be_visible()


def _slide(page, n):
    return page.locator(".carousel-slide-editor").nth(n - 1)


def _assert_editor_scrolls_and_close_stays(page):
    """The last slide can be scrolled to with the mouse wheel or a finger, and Close stays on screen."""
    last = _slide(page, 5)
    body = page.locator("#carouselModal .modal-body").bounding_box()
    page.mouse.move(body["x"] + body["width"] / 2, body["y"] + body["height"] / 2)
    for _ in range(20):
        page.mouse.wheel(0, 500)
    page.wait_for_timeout(300)
    viewport = page.viewport_size
    box = last.locator(".slide-sub").bounding_box()
    assert box["y"] + box["height"] <= viewport["height"], box
    close = page.locator("#carouselModal .btn-close").bounding_box()
    assert 0 <= close["y"] and close["y"] + close["height"] <= viewport["height"] and close["x"] + close["width"] <= viewport["width"]
    expect(page.locator("#carouselModal .btn-close")).to_be_visible()
    page.evaluate("document.querySelector('#carouselModal .modal-body').scrollTop = 0")


def test_autosave_upload_replace_title_remove_on_desktop(live):
    with sync_playwright() as p:
        browser, page, errors = _login(p, live, {"width": 1366, "height": 768})
        page.goto(live["base"] + "/")
        _open_editor(page)
        _assert_editor_scrolls_and_close_stays(page)
        page.evaluate("""() => { window.statusSeen = [];
            new MutationObserver(() => document.querySelectorAll('.slide-status').forEach(el => statusSeen.push(el.textContent)))
              .observe(document.getElementById('carousel-editor'), {subtree: true, childList: true, characterData: true}); }""")
        s1, s2 = _slide(page, 1), _slide(page, 2)
        # Upload: saved straight away, and the dashboard carousel shows it without a page refresh.
        s1.locator(".slide-file").set_input_files(str(live["files"]["small"]))
        expect(s1.locator(".slide-status")).to_have_text("Saved successfully")
        first = saved_slides()[0]
        expect(page.locator("#dashCarousel .carousel-item img")).to_have_attribute("src", first["url"])
        expect(s1.locator(".slide-choose")).to_have_text("Replace Image")
        # Title and subtitle save once typing pauses, and the caption updates.
        s1.locator(".slide-title").type("Shop front", delay=20)
        s1.locator(".slide-sub").type("Open daily", delay=20)
        wait_until(lambda: saved_slides()[0]["subtitle"] == "Open daily")
        expect(s1.locator(".slide-status")).to_have_text("Saved successfully")
        expect(page.locator("#dashCarousel .carousel-item h3")).to_have_text("Shop front")
        expect(page.locator("#dashCarousel .carousel-item p")).to_have_text("Open daily")
        assert saved_slides()[0]["subtitle"] == "Open daily"
        # A large phone photo on slide 2 is compressed, uploaded and saved.
        s2.locator(".slide-file").set_input_files(str(live["files"]["phone"]))
        expect(s2.locator(".slide-status")).to_have_text("Saved successfully", timeout=20000)
        expect(page.locator("#dashCarousel .carousel-item")).to_have_count(2)
        # Replace slide 1: saved, the old image is gone, the title is kept.
        old = first["image_id"]
        s1.locator(".slide-file").set_input_files(str(live["files"]["phone"]))
        expect(s1.locator(".slide-status")).to_have_text("Saved successfully", timeout=20000)
        assert saved_slides()[0]["image_id"] != old and saved_slides()[0]["title"] == "Shop front"
        assert old not in stored_ids()
        # A failed upload keeps the slide's image.
        keep = saved_slides()[0]
        s1.locator(".slide-file").set_input_files(str(live["files"]["fake"]))
        expect(s1.locator(".slide-status")).to_contain_text("not a valid JPG, PNG or WEBP image")
        expect(s1.locator(".slide-preview-img")).to_have_attribute("src", keep["url"])
        assert saved_slides()[0] == keep
        # A failed save keeps the slide's image too.
        page.route("**/carousel/slides/1", lambda route: route.fulfill(status=500, body="{}", content_type="application/json"))
        s1.locator(".slide-file").set_input_files(str(live["files"]["small"]))
        expect(s1.locator(".slide-status")).to_contain_text("Save failed")
        expect(s1.locator(".slide-preview-img")).to_have_attribute("src", keep["url"])
        page.unroute("**/carousel/slides/1")
        assert saved_slides()[0] == keep
        # Remove asks first: cancelling keeps the image, confirming removes and saves.
        page.once("dialog", lambda d: d.dismiss())
        s2.locator(".slide-remove").click()
        expect(s2.locator(".slide-preview-img")).to_be_visible()
        assert len(saved_slides()) == 2
        messages = []
        page.once("dialog", lambda d: (messages.append(d.message), d.accept()))
        s2.locator(".slide-remove").click()
        expect(s2.locator(".slide-status")).to_have_text("Saved successfully")
        assert "Remove the image from slide 2" in messages[0]
        assert [s["slot"] for s in saved_slides()] == [1]
        expect(page.locator("#dashCarousel .carousel-item")).to_have_count(1)
        expect(s2.locator(".slide-choose")).to_have_text("Choose File")
        # The image URL option still saves on its own.
        s3 = _slide(page, 3)
        s3.locator(".slide-url").fill(live["base"] + "/static/icons/icon-192.png")
        s3.locator(".slide-url").press("Tab")
        expect(s3.locator(".slide-status")).to_have_text("Saved successfully")
        assert saved_slides()[1]["url"].endswith("/static/icons/icon-192.png") and "image_id" not in saved_slides()[1]
        seen = set(page.evaluate("window.statusSeen"))
        assert {"Uploading…", "Saving…", "Saved successfully"} <= seen, seen
        assert any(text.startswith("Save failed") for text in seen)
        # After a reload the editor shows what was saved.
        page.reload(); _open_editor(page)
        expect(_slide(page, 1).locator(".slide-title")).to_have_value("Shop front")
        expect(_slide(page, 3).locator(".slide-url")).to_have_value(saved_slides()[1]["url"])
        assert not errors, errors
        browser.close()


def test_autosave_and_scrolling_on_a_phone(live):
    with sync_playwright() as p:
        browser, page, errors = _login(p, live, {"width": 390, "height": 844})
        page.goto(live["base"] + "/")
        expect(page.locator(".carousel-edit-bar")).to_be_visible()             # editable even though phones hide the carousel
        _open_editor(page)
        _assert_editor_scrolls_and_close_stays(page)
        s5 = _slide(page, 5)
        s5.scroll_into_view_if_needed()
        s5.locator(".slide-file").set_input_files(str(live["files"]["phone"]))
        expect(s5.locator(".slide-status")).to_have_text("Saved successfully", timeout=20000)
        s5.locator(".slide-title").type("Last slide", delay=20)
        wait_until(lambda: saved_slides() and saved_slides()[0]["title"] == "Last slide")   # once typing pauses
        expect(s5.locator(".slide-status")).to_have_text("Saved successfully")
        assert [(s["slot"], s["title"]) for s in saved_slides()] == [(5, "Last slide")]
        preview, card = s5.locator(".slide-preview").bounding_box(), s5.bounding_box()
        assert preview["width"] > card["width"] * 0.8                             # full-width preview on a phone
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        page.locator("#carouselModal .btn-close").click()
        expect(page.locator("#carouselModal")).to_be_hidden()
        assert not errors, errors
        browser.close()
