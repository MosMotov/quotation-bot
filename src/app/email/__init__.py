"""Email provider adapters and polling worker."""

from app.email.provider import EmailProvider, ProviderAttachment, ProviderEmail

__all__ = ["EmailProvider", "ProviderAttachment", "ProviderEmail"]
