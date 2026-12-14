"""Dashboard carousel images uploaded from a computer or phone.

Images are stored in the shop's own database, which lives on the persistent data disk with the rest of the shop's
data: they survive restarts and redeploys, travel with the shop's data, and one shop can never read another's.
Every upload is checked by decoding it (the file name and browser type are not trusted), re-encoded, resized to
at most 1920 x 1080 and stripped of metadata such as GPS location.
"""
import hashlib
import json
from io import BytesIO

from PIL import Image, ImageOps, UnidentifiedImageError

from app.tenant_db import get_conn

MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_PIXELS = 40_000_000          # refuse decompression bombs before decoding
MAX_SIZE = (1920, 1080)
FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_PENDING = 10                 # uploaded but not (yet) used by a saved slide


class CarouselImageError(ValueError):
    pass


def _table(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS carousel_images (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        content BLOB NOT NULL,
        mime TEXT NOT NULL,
        width INTEGER NOT NULL,
        height INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        created_at TEXT DEFAULT (datetime('now')))""")


def process(data, filename=""):
    """Validate an uploaded image and return (bytes, mime, width, height), compressed for the carousel."""
    if not data:
        raise CarouselImageError("Choose an image to upload.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise CarouselImageError("The image is larger than 5 MB. Choose a smaller image.")
    ext = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in (filename or "") else ""
    if filename and ext not in EXTENSIONS:
        raise CarouselImageError("Use a JPG, JPEG, PNG or WEBP image.")
    try:
        with Image.open(BytesIO(data)) as probe:
            kind = probe.format
            if kind not in FORMATS:
                raise CarouselImageError("Use a JPG, JPEG, PNG or WEBP image.")
            if probe.width * probe.height > MAX_PIXELS:
                raise CarouselImageError("The image has too many pixels. Use a smaller image.")
            probe.verify()                       # detects truncated or corrupt files
        with Image.open(BytesIO(data)) as image:
            image.load()
            image = ImageOps.exif_transpose(image)   # phone photos keep their orientation
            has_alpha = image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info)
            image = image.convert("RGBA" if has_alpha else "RGB")
            image.thumbnail(MAX_SIZE, Image.LANCZOS)
            out = BytesIO()
            # WEBP keeps transparency and is far smaller than PNG; no metadata is written.
            image.save(out, "WEBP", quality=82, method=4)
            content = out.getvalue()
            return content, "image/webp", image.width, image.height
    except CarouselImageError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise CarouselImageError("This file is not a valid JPG, PNG or WEBP image.") from exc


def save_image(tid, data, filename=""):
    content, mime, width, height = process(data, filename)
    conn = get_conn(tid)
    try:
        _table(conn)
        image_id = conn.execute(
            "INSERT INTO carousel_images (content, mime, width, height, sha256) VALUES (?,?,?,?,?)",
            (content, mime, width, height, hashlib.sha256(content).hexdigest())).lastrowid
        _bound_pending(conn)
        conn.commit()
        return {"id": image_id, "width": width, "height": height, "bytes": len(content)}
    finally:
        conn.close()


def _bound_pending(conn):
    """Keep at most MAX_PENDING images that no saved slide uses (the newest), so repeated uploads or cancelled edits
    can never accumulate. Images used by the saved carousel are never deleted here."""
    row = conn.execute("SELECT value FROM settings WHERE key='carousel_slides'").fetchone()
    try:
        used = [s["image_id"] for s in json.loads(row["value"]) if isinstance(s.get("image_id"), int)] if row and row["value"] else []
    except (ValueError, TypeError, AttributeError):
        used = []
    used = used or [0]           # ids start at 1; "NOT IN (NULL)" would match nothing
    marks = ",".join("?" * len(used))
    conn.execute(f"""DELETE FROM carousel_images WHERE id NOT IN ({marks}) AND id NOT IN (
        SELECT id FROM carousel_images WHERE id NOT IN ({marks}) ORDER BY id DESC LIMIT ?)""", [*used, *used, MAX_PENDING])


def get_image(tid, image_id):
    conn = get_conn(tid)
    try:
        _table(conn)
        row = conn.execute("SELECT content, mime, sha256 FROM carousel_images WHERE id=?", (image_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def existing_ids(tid, ids):
    ids = [i for i in ids if isinstance(i, int)]
    if not ids:
        return set()
    conn = get_conn(tid)
    try:
        _table(conn)
        marks = ",".join("?" * len(ids))
        return {row[0] for row in conn.execute(f"SELECT id FROM carousel_images WHERE id IN ({marks})", ids)}
    finally:
        conn.close()


def remove_unused(tid, keep_ids):
    """Delete this shop's carousel images that no saved slide uses (replaced, removed or never saved)."""
    conn = get_conn(tid)
    try:
        _table(conn)
        keep = [i for i in keep_ids if isinstance(i, int)]
        if keep:
            conn.execute(f"DELETE FROM carousel_images WHERE id NOT IN ({','.join('?' * len(keep))})", keep)
        else:
            conn.execute("DELETE FROM carousel_images")
        conn.commit()
    finally:
        conn.close()
