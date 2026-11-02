from pathlib import Path

from sqlalchemy import select

from app.persistence.models import EmailAttachment


def email_image_attachments(session, email_id):
    rows = session.scalars(select(EmailAttachment).where(
        EmailAttachment.email_id == email_id
    ).order_by(EmailAttachment.id)).all()
    return [{"filename": row.filename, "stored_path": row.stored_path,
             "mime_type": row.mime_type, "sha256": row.sha256}
            for row in rows if (row.mime_type or "").lower().startswith("image/")
            or Path(row.filename).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}]
