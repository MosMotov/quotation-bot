"""Password gate for the entire web application when external access is enabled."""
import base64
import binascii
import hashlib
import hmac
from urllib.parse import urlsplit

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import PlainTextResponse


class WebPasswordGate(BaseHTTPMiddleware):
    def __init__(self, app, username, password):
        super().__init__(app)
        self.expected = hashlib.sha256(f'{username}:{password}'.encode()).digest()

    async def dispatch(self, request, call_next):
        credentials = b''
        scheme, _, value = request.headers.get('authorization', '').partition(' ')
        if scheme.lower() == 'basic' and len(value) <= 4096:
            try:
                credentials = base64.b64decode(value, validate=True)
            except (ValueError, binascii.Error):
                pass
        if not hmac.compare_digest(hashlib.sha256(credentials).digest(), self.expected):
            return PlainTextResponse('Please sign in to Quotation.', status_code=401, headers={
                'WWW-Authenticate': 'Basic realm="Quotation", charset="UTF-8"',
                'Cache-Control': 'no-store'})
        if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
            # Browsers resend Basic credentials automatically, so reject cross-site mutations.
            origin = urlsplit(request.headers.get('origin', ''))
            if origin.scheme not in {'http', 'https'} or origin.netloc != request.headers.get('host'):
                return PlainTextResponse('Same-origin request required.', status_code=403)
        response = await call_next(request)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        return response
