"""Bounded, byte-validated Telegram image storage with server-owned paths."""
import hashlib
import warnings
from io import BytesIO
from pathlib import Path

from PIL import Image, UnidentifiedImageError

MAX_BYTES = 20 * 1024 * 1024
MAX_TOTAL_BYTES = 40 * 1024 * 1024
MAX_IMAGES = 10
FORMATS = {"PNG": (".png", "image/png"), "JPEG": (".jpg", "image/jpeg"),
           "WEBP": (".webp", "image/webp"), "GIF": (".gif", "image/gif")}


def image_references(message):
    photos = message.get("photo") or []
    if photos:
        item = max(photos, key=lambda p: p.get("width", 0) * p.get("height", 0))
        return [{"file_id": item["file_id"], "file_size": item.get("file_size"), "filename": "photo.jpg"}]
    item = message.get("document") or {}
    name = item.get("file_name", "")
    if (item.get("mime_type", "").lower() in {mime for _, mime in FORMATS.values()}
            or Path(name).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}):
        return [{"file_id": item["file_id"], "file_size": item.get("file_size"), "filename": Path(name).name}]
    return []


def store_images(gateway, output_dir, request_id, attachments):
    if len(attachments) > MAX_IMAGES:
        raise ValueError("ส่งภาพไม่เกิน 10 ภาพต่อคำขอ กรุณากด Reply แล้วส่งใหม่")
    directory = (Path(output_dir) / "enquiry-images" / str(int(request_id))).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    stored, total, frame_total = [], 0, 0
    for index, attachment in enumerate(attachments):
        if attachment.get("file_size", 0) and attachment["file_size"] > MAX_BYTES:
            raise ValueError("ภาพต้องมีขนาดไม่เกิน 20 MB กรุณากด Reply แล้วส่งภาพใหม่")
        path = Path(attachment["stored_path"]).resolve() if attachment.get("stored_path") else None
        if path is not None and not path.is_relative_to(directory):
            raise ValueError("Invalid stored image path")
        if path is not None and path.is_file():
            if path.stat().st_size > MAX_BYTES:
                raise ValueError("Stored image exceeds size limit")
            content = path.read_bytes()
        else:
            content = gateway.download_file(attachment["file_id"], max_bytes=MAX_BYTES)
        total += len(content)
        if not content or len(content) > MAX_BYTES or total > MAX_TOTAL_BYTES:
            raise ValueError("ภาพมีขนาดเกินกำหนด กรุณากด Reply แล้วส่งภาพใหม่ (20 MB/ภาพ, รวม 40 MB)")
        digest = hashlib.sha256(content).hexdigest()
        if attachment.get("sha256") and attachment["sha256"] != digest:
            raise ValueError("Stored image checksum does not match")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(BytesIO(content)) as image:
                    frames = getattr(image, "n_frames", 1)
                    frame_total += frames if image.format == "GIF" else 1
                    if (image.format not in FORMATS or image.width * image.height * frames > 40_000_000
                            or frame_total > MAX_IMAGES):
                        raise ValueError("Unsupported image format or dimensions")
                    suffix, mime = FORMATS[image.format]
                    width, height = image.size
                    image.verify()
                with Image.open(BytesIO(content)) as image:
                    image.load()
        except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise ValueError("อ่านภาพไม่ได้ กรุณากด Reply แล้วส่งภาพ PNG, JPEG, WebP หรือ GIF ที่ชัดเจนใหม่") from None
        target = directory / f"{index}-{digest}{suffix}"
        if not target.exists():
            temporary = directory / f"{index}-{digest}.tmp"
            temporary.write_bytes(content)
            temporary.replace(target)
        stored.append({**attachment, "stored_path": str(target), "sha256": digest, "file_size": len(content),
                       "mime_type": mime, "width": width, "height": height,
                       "frame_count": frames if mime == "image/gif" else 1})
    return stored
