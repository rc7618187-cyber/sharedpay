import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

from django.core.cache import cache


def generate_mfa_secret():
    """Generate a cryptographically random 160-bit Base32 TOTP shared secret."""
    return base64.b32encode(secrets.token_bytes(20)).decode('ascii')


def get_totp_uri(user, secret, issuer='SharePay'):
    """Build a standard otpauth:// provisioning URI for authenticator apps."""
    label = quote(f'{issuer}:{user.email}')
    return f'otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}&digits=6&period=30'


def totp_code_for_timestamp(secret, for_time=None, step_seconds=30, digits=6):
    """Compute an RFC 6238 HMAC-SHA1 TOTP code for a given Base32 secret and timestamp."""
    if not secret:
        return ''
    cleaned_secret = ''.join(str(secret).strip().upper().split())
    padding = '=' * ((8 - len(cleaned_secret) % 8) % 8)
    key = base64.b32decode(cleaned_secret + padding, casefold=True)
    current_time = time.time() if for_time is None else float(for_time)
    counter = int(current_time // step_seconds)
    msg = struct.pack('>Q', counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack('>I', digest[offset : offset + 4])[0] & 0x7FFFFFFF
    otp = binary % (10**digits)
    return f'{otp:0{digits}d}'


def verify_totp_code(secret, code, *, window=1, step_seconds=30, user_id=None, for_time=None):
    """
    Validate a 6-digit TOTP code against the given secret with constant-time comparison
    and single-use step replay protection when user_id is supplied.
    """
    if not secret or not code:
        return False
    normalized = ''.join(ch for ch in str(code) if ch.isdigit())
    if len(normalized) != 6 or str(code).strip().replace(' ', '').replace('-', '') != normalized:
        return False

    base_time = time.time() if for_time is None else float(for_time)
    base_step = int(base_time // step_seconds)
    for offset in range(-window, window + 1):
        candidate_step = base_step + offset
        if candidate_step < 0:
            continue
        expected = totp_code_for_timestamp(
            secret,
            for_time=candidate_step * step_seconds,
            step_seconds=step_seconds,
        )
        if hmac.compare_digest(expected, normalized):
            if user_id is not None:
                replay_key = f'mfa_totp_used:{user_id}:{candidate_step}'
                if not cache.add(replay_key, 1, timeout=step_seconds * (window + 2)):
                    return False
            return True
    return False
