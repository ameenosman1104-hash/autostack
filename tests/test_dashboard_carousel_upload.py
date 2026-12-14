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


# ── In Chrome ───────────────────────────────────────────────────────────────

@pytest.fixture
def live(app, client, auth_headers, tmp_path):
    make_admin()
    files = {"small": tmp_path / "shop-front.png", "phone": tmp_path / "IMG_2041.jpg", "gif": tmp_path / "anim.gif"}
    files["small"].write_bytes(image_bytes("PNG", size=(1200, 400), color=(10, 200, 90)))
    files["phone"].write_bytes(image_bytes("JPEG", size=(4000, 3000), noise=True, quality=95))
    files["gif"].write_bytes(image_bytes("GIF"))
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


def _edit_upload_and_save(page, live):
    page.click("text=Edit Carousel Images")
    slide1, slide2 = page.locator(".carousel-slide-editor").nth(0), page.locator(".carousel-slide-editor").nth(1)
    expect(slide1.locator(".slide-choose")).to_have_text("Choose File")
    # A file that is not an allowed type is refused before uploading.
    slide1.locator(".slide-file").set_input_files(str(live["files"]["gif"]))
    expect(slide1.locator(".slide-status")).to_have_text("Use a JPG, JPEG, PNG or WEBP image.")
    # Small image: previewed, uploaded, ready.
    slide1.locator(".slide-file").set_input_files(str(live["files"]["small"]))
    expect(slide1.locator(".slide-status")).to_contain_text("Image ready")
    expect(slide1.locator(".slide-preview-img")).to_be_visible()
    expect(slide1.locator(".slide-choose")).to_have_text("Replace Image")
    expect(slide1.locator(".slide-remove")).to_be_visible()
    slide1.locator('input[name="slide_title_1"]').fill("Shop front")
    slide1.locator('input[name="slide_sub_1"]').fill("Uploaded from this device")
    # A photo over 5 MB is compressed in the browser, then accepted.
    slide2.locator(".slide-file").set_input_files(str(live["files"]["phone"]))
    expect(slide2.locator(".slide-status")).to_contain_text("Image ready", timeout=20000)
    kb = int(slide2.locator(".slide-status").inner_text().split("(")[1].split(" KB")[0])
    assert kb < 5 * 1024
    slide2.locator('input[name="slide_title_2"]').fill("Phone photo")
    page.click("#save-carousel")
    page.wait_for_load_state()
    slides = json.loads(get_setting(TID, "carousel_slides"))
    assert [s["title"] for s in slides] == ["Shop front", "Phone photo"] and all(s.get("image_id") for s in slides)
    return slides


def test_upload_preview_replace_remove_on_desktop(live):
    with sync_playwright() as p:
        browser, page, errors = _login(p, live, {"width": 1366, "height": 800})
        page.goto(live["base"] + "/")
        slides = _edit_upload_and_save(page, live)
        first = page.locator("#dashCarousel .carousel-item img").first
        expect(first).to_have_attribute("src", slides[0]["url"])
        assert page.evaluate("document.querySelector('#dashCarousel .carousel-item img').naturalWidth") == 1200
        # Remove slide 2's image and keep slide 1: one slide remains, and the URL option still works.
        page.click("text=Edit Carousel Images")
        slide2, slide3 = page.locator(".carousel-slide-editor").nth(1), page.locator(".carousel-slide-editor").nth(2)
        slide2.locator(".slide-remove").click()
        expect(slide2.locator(".slide-preview-empty")).to_be_visible()
        expect(slide2.locator(".slide-choose")).to_have_text("Choose File")
        slide3.locator(".slide-url").fill(live["base"] + "/static/icons/icon-192.png")
        slide3.locator('input[name="slide_title_3"]').fill("Link slide")
        page.click("#save-carousel"); page.wait_for_load_state()
        saved = json.loads(get_setting(TID, "carousel_slides"))
        assert [s["title"] for s in saved] == ["Shop front", "Link slide"] and "image_id" not in saved[1]
        assert not errors, errors
        browser.close()


def test_upload_works_on_a_phone(live):
    with sync_playwright() as p:
        browser, page, errors = _login(p, live, {"width": 390, "height": 844})
        page.goto(live["base"] + "/")
        expect(page.locator(".carousel-edit-bar")).to_be_visible()             # editable even though phones hide the carousel
        _edit_upload_and_save(page, live)
        page.click("text=Edit Carousel Images")
        card = page.locator(".carousel-slide-editor").first
        expect(card.locator(".slide-preview-img")).to_be_visible()             # modal finished opening
        box, preview = card.bounding_box(), card.locator(".slide-preview").bounding_box()
        assert preview["width"] > box["width"] * 0.8                             # full-width preview on a phone
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        assert not errors, errors
        browser.close()
