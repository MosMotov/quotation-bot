import hashlib
from pathlib import Path

from PIL import Image, ImageSequence, UnidentifiedImageError


class EmailImageError(ValueError):
    pass


def stage_email_images(email, directory):
    attachments = email.get("image_attachments", [])
    if len(attachments) > 10:
        raise EmailImageError("Email contains more than 10 images; split the enquiry for review.")
    arguments = []
    total = 0
    staged_total = 0
    seen = set()
    for index, attachment in enumerate(attachments, 1):
        path = Path(attachment["stored_path"])
        size = path.stat().st_size
        total += size
        if size > 20 * 1024 * 1024 or total > 40 * 1024 * 1024:
            raise EmailImageError("Email images exceed the analysis size limit.")
        content = path.read_bytes()
        checksum = hashlib.sha256(content).hexdigest()
        expected_hash = attachment.get("sha256")
        if expected_hash and checksum != expected_hash:
            raise EmailImageError("Stored email image checksum does not match.")
        if checksum in seen:
            continue
        seen.add(checksum)
        if content[:6] in (b"GIF87a", b"GIF89a"):
            try:
                with Image.open(path) as image:
                    if len(arguments) // 2 + image.n_frames > 10:
                        raise EmailImageError("Email contains more than 10 image frames; split the enquiry for review.")
                    for frame_number, frame in enumerate(ImageSequence.Iterator(image), 1):
                        target = Path(directory) / f"email-image-{index}-frame-{frame_number}.png"
                        frame.convert("RGBA").save(target)
                        converted_size = target.stat().st_size
                        staged_total += converted_size
                        if converted_size > 20 * 1024 * 1024 or staged_total > 40 * 1024 * 1024:
                            raise EmailImageError("Converted email images exceed the analysis size limit.")
                        arguments.extend(["--image", str(target.resolve())])
            except (OSError, UnidentifiedImageError, Image.DecompressionBombError):
                raise EmailImageError("Invalid GIF attachment; provide a readable image.") from None
            continue
        if content.startswith(b"\x89PNG\r\n\x1a\n"):
            suffix = ".png"
        elif content.startswith(b"\xff\xd8\xff"):
            suffix = ".jpg"
        elif content[:4] == b"RIFF" and content[8:12] == b"WEBP":
            suffix = ".webp"
        else:
            raise EmailImageError("Unsupported or invalid email image; use PNG, JPEG, WebP or GIF.")
        if len(arguments) // 2 >= 10:
            raise EmailImageError("Email contains more than 10 image frames; split the enquiry for review.")
        target = Path(directory) / f"email-image-{index}{suffix}"
        staged_total += size
        if staged_total > 40 * 1024 * 1024:
            raise EmailImageError("Converted email images exceed the analysis size limit.")
        target.write_bytes(content)
        arguments.extend(["--image", str(target.resolve())])
    return arguments
