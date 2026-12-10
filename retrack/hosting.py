"""Hosted mode: running Retrack on a server (Render) for outside testers.

Locally (the default) nothing here is used: Retrack listens on 127.0.0.1 only.
With RETRACK_HOSTED=1 it instead:
  - listens on 0.0.0.0, on the port in PORT (Render sets it),
  - accepts POSTs only from the address(es) in RETRACK_ORIGIN (CSRF protection),
  - asks for the invite code in RETRACK_INVITE_CODE once, then remembers it in a
    cookie (no accounts),
  - limits how often one IP address can upload, run a check or start a payment,
  - says "Retrack's server" instead of "this computer" in the privacy copy.

The environment decides the mode (is_hosted()), so the pages, the privacy copy
and the server all agree without passing a flag through every function.
"""

import hashlib
import hmac
import os
import threading
import time
from collections import defaultdict, deque

HOSTED_ENV = "RETRACK_HOSTED"
ORIGIN_ENV = "RETRACK_ORIGIN"
INVITE_ENV = "RETRACK_INVITE_CODE"
HOSTED_HOST = "0.0.0.0"  # every network interface: Render's proxy must be able to reach us
DEFAULT_HOSTED_PORT = 10000  # Render's default when PORT isn't set
INVITE_COOKIE = "retrack_invite"

# What a hosted Retrack needs. Startup names any that are missing (never their values).
REQUIRED_VARS = (
    ORIGIN_ENV,               # without it every POST is refused
    INVITE_ENV,               # without it nobody can get in
    "MLC_USERNAME", "MLC_PASSWORD",
    "STRIPE_SECRET_KEY",      # without it the pay button is Pay (demo)
    "STRIPE_WEBHOOK_SECRET",  # the hosted endpoint's own whsec_ secret
    "ANTHROPIC_API_KEY",      # the paid add-ons
)

# Per IP address: (how many, per how many seconds). Generous for a real tester,
# tight enough that a script can't run up MLC calls, AI costs or Stripe sessions.
RATE_LIMITS = {
    "invite": (10, 15 * 60),  # wrong-code guesses
    "upload": (10, 60 * 60),
    "scan": (20, 60 * 60),    # POST /columns (starts the check), /scan, /recheck
    "pay": (20, 60 * 60),     # POST /pay and /recheck (each can start a Stripe Checkout)
}


def is_hosted(env=None):
    env = os.environ if env is None else env
    return env.get(HOSTED_ENV, "").strip() == "1"


def missing_vars(env=None):
    """The names of required variables that are unset or blank. Names only, never values."""
    env = os.environ if env is None else env
    return [name for name in REQUIRED_VARS if not env.get(name, "").strip()]


def startup_warnings(env=None):
    """Lines to print when a hosted Retrack starts. They name variables, never their values."""
    return [f"Warning: {name} is not set (see docs/SETUP.md, Hosting on Render)." for name in missing_vars(env)]


def hosted_port(env=None):
    env = os.environ if env is None else env
    value = env.get("PORT", "").strip()
    return int(value) if value.isdigit() else DEFAULT_HOSTED_PORT


def allowed_origins(env=None):
    """RETRACK_ORIGIN as a set: "https://retrack.example.com" (several allowed, comma-separated,
    e.g. the custom domain and the .onrender.com address). A trailing slash is ignored."""
    env = os.environ if env is None else env
    return {o.strip().rstrip("/") for o in env.get(ORIGIN_ENV, "").split(",") if o.strip()}


def public_base_url(env=None):
    """Where Stripe sends the customer back: the first RETRACK_ORIGIN."""
    env = os.environ if env is None else env
    first = env.get(ORIGIN_ENV, "").split(",")[0].strip().rstrip("/")
    return first


# ---- The invite code -------------------------------------------------------------------------
#
# The cookie never holds the code itself: it holds a fingerprint of it (an HMAC). Changing
# RETRACK_INVITE_CODE makes every old cookie stop working, which is how you lock testers out.

def invite_token(code):
    return hmac.new(code.encode("utf-8"), b"retrack-invite-v1", hashlib.sha256).hexdigest()


def code_is_right(entered, env=None):
    """compare_digest takes the same time whatever the guess, so timing gives nothing away."""
    env = os.environ if env is None else env
    code = env.get(INVITE_ENV, "").strip()
    if not code:
        return False  # no code set: nobody gets in (fail closed)
    return hmac.compare_digest(entered.strip().encode("utf-8"), code.encode("utf-8"))


def cookie_is_valid(cookie_header, env=None):
    env = os.environ if env is None else env
    code = env.get(INVITE_ENV, "").strip()
    if not code:
        return False
    for part in (cookie_header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == INVITE_COOKIE and hmac.compare_digest(value.encode(), invite_token(code).encode()):
            return True
    return False


def invite_cookie(env=None):
    """The Set-Cookie value after a right code.

    - No Max-Age/Expires: a session cookie, gone when the browser closes.
    - HttpOnly: page scripts can't read it.  Secure: sent over HTTPS only.
    - SameSite=Lax, not Strict: Stripe sends the customer back to /paid from stripe.com,
      and Strict would drop the cookie on that trip, so a payer would land on the invite page.
      Lax still keeps it off other sites' form POSTs (the Origin check guards those too).
    """
    env = os.environ if env is None else env
    token = invite_token(env.get(INVITE_ENV, "").strip())
    return f"{INVITE_COOKIE}={token}; Path=/; HttpOnly; Secure; SameSite=Lax"


# ---- Rate limits ------------------------------------------------------------------------------

class RateLimiter:
    """A "sliding window" per (IP, action): remember the times of recent attempts, forget
    the ones older than the window, refuse when the window is full. In memory, like the
    sessions (one Render instance, so that's enough)."""

    def __init__(self, limits=None, clock=time.monotonic):
        self.limits = dict(RATE_LIMITS if limits is None else limits)
        self.clock = clock
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, ip, action):
        if action not in self.limits:
            return True
        most, window = self.limits[action]
        now = self.clock()
        with self._lock:
            hits = self._hits[(ip, action)]
            while hits and now - hits[0] >= window:
                hits.popleft()
            if len(hits) >= most:
                return False
            hits.append(now)
            if len(self._hits) > 10_000:  # never grow without end: drop keys with nothing recent
                for key in [k for k, v in self._hits.items() if not v]:
                    del self._hits[key]
            return True


def client_ip(forwarded_for, peer):
    """The visitor's IP address behind Render's proxy.

    Render's proxy adds the address it saw to the END of X-Forwarded-For. Anything to its
    left was sent by the visitor and could be made up, so only the last entry is trusted.
    Without the header (locally, in tests) it's the address that connected.
    """
    parts = [p.strip() for p in (forwarded_for or "").split(",") if p.strip()]
    return parts[-1] if parts else peer
