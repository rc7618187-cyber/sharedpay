import secrets


class SecurityHeadersMiddleware:
    """
    Attach a per-request cryptographic CSP nonce and strict security response
    headers (Content-Security-Policy and Permissions-Policy).
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        nonce = secrets.token_urlsafe(16)
        request.csp_nonce = nonce
        response = self.get_response(request)

        if 'Content-Security-Policy' not in response:
            csp = '; '.join(
                [
                    "default-src 'self'",
                    f"script-src 'self' https://cdn.jsdelivr.net 'nonce-{nonce}'",
                    "style-src 'self' https://cdn.jsdelivr.net https://fonts.googleapis.com 'unsafe-inline'",
                    "font-src 'self' https://cdn.jsdelivr.net https://fonts.gstatic.com data:",
                    "img-src 'self' data: https:",
                    "connect-src 'self'",
                    "frame-ancestors 'none'",
                    "base-uri 'self'",
                    "form-action 'self'",
                ]
            )
            response['Content-Security-Policy'] = csp

        response.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
        return response
