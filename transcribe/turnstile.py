"""Cloudflare Turnstile verification.

Transcription is expensive - every accepted upload occupies a CPU core for a
while - so the point of the challenge is to keep automated traffic from
queueing work. Verification therefore fails closed: if we cannot confirm a
token, the upload is refused.

Leaving the secret unset disables the check entirely, which is what local
development wants.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger(__name__)

VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"
TIMEOUT_SECONDS = 10

# Cloudflare's codes are aimed at developers; these are aimed at whoever is
# staring at the upload form.
_MESSAGES = {
    "missing-input-response": "Please complete the verification challenge and try again.",
    "invalid-input-response": "That verification has expired. Please try again.",
    "timeout-or-duplicate": "That verification has already been used. Please try again.",
    "bad-request": "The verification could not be processed. Please reload the page.",
}

_GENERIC = "Verification failed. Please reload the page and try again."


def is_enabled(secret: str | None) -> bool:
    return bool(secret and secret.strip())


def verify(
    token: str | None,
    secret: str,
    *,
    remote_ip: str | None = None,
) -> tuple[bool, str]:
    """Check a Turnstile token. Returns (ok, message_for_the_user)."""
    if not token:
        return False, _MESSAGES["missing-input-response"]

    payload = {"secret": secret, "response": token}
    if remote_ip:
        payload["remoteip"] = remote_ip

    data = urllib.parse.urlencode(payload).encode()
    request = urllib.request.Request(
        VERIFY_URL,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            body = json.load(response)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        # Failing open here would hand an attacker a trivial bypass: block the
        # siteverify call and the challenge disappears.
        log.warning("Turnstile verification unreachable: %s", exc)
        return False, "Could not reach the verification service. Please try again shortly."

    if body.get("success"):
        return True, ""

    codes = body.get("error-codes") or []
    log.info("Turnstile rejected a token: %s", codes)

    # A bad secret is our problem, not the visitor's - say something useful in
    # the log and something neutral on screen.
    if "invalid-input-secret" in codes or "missing-input-secret" in codes:
        log.error(
            "Turnstile secret key is missing or wrong - check MUSICAL_TURNSTILE_SECRET"
        )
        return False, _GENERIC

    for code in codes:
        if code in _MESSAGES:
            return False, _MESSAGES[code]

    return False, _GENERIC
