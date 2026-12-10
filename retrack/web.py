"""The Retrack web UI: on this computer only, or hosted for testers (RETRACK_HOSTED=1).

    python -m retrack.web            # checks against the real MLC API (needs MLC_USERNAME/MLC_PASSWORD)
    python -m retrack.web --mock     # sample data: nothing leaves the computer
    RETRACK_HOSTED=1 python -m retrack.web   # hosted mode (Render): see hosting.py

The flow, one page per step (pages are built in web_pages.py):
  GET  /                        upload a spreadsheet (.csv or .xlsx, any columns)
  POST /upload                  saves it in a private session folder, reads it
  GET  /s/<id>/columns          confirm the column mapping
  POST /s/<id>/columns          converts the rows with that mapping and starts the free check in
                                the background (it never calls the AI)
  POST /s/<id>/scan             runs the free check again (the "Try again" after an MLC error)
  POST /s/<id>/recheck          after checkout: AI search for paid red songs it was off for
  GET  /s/<id>/progress         "Checking 37 of 120…" (refreshes itself)
  GET  /s/<id>/status           the same, as JSON, for the page's script
  GET  /s/<id>/results          the report, with songs to tick for the fix pack
  POST /s/<id>/fix              the ticked songs -> the pay page ("N songs × $X = $Total")
  POST /s/<id>/pay              needs the attestation checkbox -> Stripe Checkout (or Pay (demo))
  GET  /s/<id>/paid             Stripe sends the customer back here; we ask Stripe if it's paid
  GET  /s/<id>/fixes            the on-screen fix pack (paid songs only). The first visit after
                                paying runs the AI checks on the paid songs ("Working out…")
  GET  /s/<id>/fixes.xlsx       Retrack_Fixes_YYYYMMDD.xlsx; also bulk_match.csv and, after
  POST /s/<id>/template         an uploaded MLC template, bulk_work_registration.xlsx
  GET  /s/<id>/time_left        how long the fix page has left (the page's script asks)
  GET  /privacy                 what leaves this computer, and how payments work
  GET  /health                  "ok", for Render's health check (no invite code needed, nor for
                                /privacy, /invite and the Stripe webhook)
  GET/POST /invite              hosted only: the invite code, kept in a cookie
  POST /stripe/webhook          Stripe says a checkout was paid (signed; the only POST without
                                the Origin check, because Stripe isn't a browser)
  POST /s/<id>/delete           "Delete my files now"
  GET  /s/<id>/report.html, /s/<id>/import_problems.csv, /template.csv  downloads

Every rule is a call to the existing modules: importer (reading, mapping,
cleanup), checker (verdicts), fixes (what can be fixed, price, attestation,
the pack itself) and privacy (what leaves the computer). This file only
wires them to web pages.

Safety: it listens on 127.0.0.1 only, refuses POSTs from other websites
(Origin check), serves nothing but its own pages, and keeps uploads in
sessions.SessionStore, which deletes them when the server stops.

Hosted (RETRACK_HOSTED=1): it listens on 0.0.0.0:$PORT, the Origin must be one of
RETRACK_ORIGIN, every page but /health and the Stripe webhook needs the invite code,
and each IP address is rate-limited on uploads, checks and payments (hosting.py).
"""

import argparse
import json
import os
import re
import signal
import sys
import threading
import time
import webbrowser
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import requests

from . import hosting
from . import web_pages as pages
from .ai import (DAILY_LIMIT_ENV, AIConfigError, DailySpend, MeteredClient, daily_limit_from_env)
from .checker import RED, check_row, load_catalog, needs_ai_after_checkout
from .env import load_env
from .fixes import (ADDON_PRICE_USD, ADDONS, AI_SEARCH, FIX_PRICE_USD, SMART_NAMES, UNRESOLVED, FixPackError, addon_applies,
                    addons_offered, bulk_match_name, confirm, fixes_workbook_name, open_template, order_total,
                    plan_fixes, sold_kind, split_for_template, write_bulk_match, write_fixes_workbook,
                    write_template_copy)
from .payments import (DEMO, LIVE, TEST, WEBHOOK_EVENTS, PaymentConfigError, PaymentError, WebhookError,
                       checkout_from_event, payments_from_env, verify_webhook)
from .importer import (FIELDS, REQUIRED, CatalogImportError, FieldMap, HeaderRuleMapper, clean_mapping,
                       convert, read_table, sample_rows, write_catalog, write_problems)
from .mlc_client import MLCAuthError, MLCClient, MLCError, MockClient
from .name_matcher import ClaudeNameMatcher, MockNameMatcher
from .preview import HOST, PORT, port_busy_message, run_until_stopped
from .report import render_html
from .sessions import SessionStore
from .work_search import MAX_SEARCHES, ClaudeWorkSearcher, MockWorkSearcher

MAX_UPLOAD_BYTES = 5_000_000  # a big .xlsx catalog is well under this
MAX_FORM_BYTES = 200_000      # the non-file forms (columns, ticked songs)
MAX_SONGS = 500               # each song is at least 2 API calls, so keep one check to minutes
TEMPLATE_CSV = "title,artist,isrc,writers\r\n"
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
EXPIRED_TEXT = "Your files were deleted for your privacy. Please upload again."
SESSION_PATH = re.compile(r"^/s/([A-Za-z0-9_-]{22})/(columns|check|scan|recheck|progress|status|results|fix|pay|paid|"
                          r"fixes|fixes\.xlsx|bulk_match\.csv|template|bulk_work_registration\.xlsx|"
                          r"delete|time_left|report\.html|import_problems\.csv)$")
WEBHOOK_PATH = "/stripe/webhook"
# Hosted: which POSTs count against which per-IP limit (hosting.RATE_LIMITS).
# /recheck can both run AI search and start a checkout, so it counts as both.
RATE_LIMITED = {"columns": ("scan",), "scan": ("scan",), "recheck": ("scan", "pay"), "pay": ("pay",)}
MAX_WEBHOOK_BYTES = 1_000_000


class UploadError(Exception):
    """Something wrong with what was sent. The message is shown to the user."""


# ---- Reading what the browser sent ----------------------------------------------------------

def parse_multipart(content_type, body):
    """A multipart/form-data body -> {field name: [values]}. Files come back as
    (filename, bytes), other fields as text.

    Browsers send file uploads in "multipart" format. Python's email parser
    understands it (emails with attachments use it too), so we borrow it
    instead of adding a dependency.
    """
    if not content_type.startswith("multipart/form-data"):
        raise UploadError("Choose a file, then press Upload.")
    message = BytesParser(policy=HTTP).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1") + b"\r\n\r\n" + body)
    fields = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        data = part.get_payload(decode=True) or b""
        filename = part.get_filename()
        value = (filename, data) if filename is not None else data.decode("utf-8", "replace")
        fields.setdefault(name, []).append(value)
    return fields


def read_upload(content_type, body):
    """The uploaded catalog: (filename, bytes)."""
    for value in parse_multipart(content_type, body).get("catalog", []):
        if isinstance(value, tuple) and value[1]:
            return value
    raise UploadError("Choose a .csv or .xlsx file, then press Upload.")


def report_download_name(filename):
    """The downloaded report keeps the user's original file name (without its extension):
    "Retrack Test_ NOFX - Sheet1.csv" -> "Retrack Test_ NOFX - Sheet1 - Retrack report.html".
    Only the headings on screen use the tidied catalog_title()."""
    stem = Path(filename or "").stem.strip()
    return f"{stem} - Retrack report.html" if stem else "Retrack report.html"


def attachment(name):
    """A Content-Disposition header value that's safe for any file name (RFC 6266):
    a plain-ASCII filename= for old browsers, and the exact name, UTF-8 encoded, in filename*=."""
    plain = "".join(c if " " <= c <= "~" and c not in '"\\/' else "_" for c in name)
    return f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"


def check_file_type(filename):
    suffix = Path(filename).suffix.lower()
    if suffix not in (".csv", ".xlsx"):
        hint = {".xls": "That’s an older Excel file. In Excel choose File, Save As, Excel Workbook (.xlsx).",
                ".numbers": "In Numbers choose File, Export To, Excel or CSV.",
                ".pdf": "Retrack needs the spreadsheet itself, not a PDF of it."}.get(suffix, "")
        raise UploadError(f"Retrack reads .csv and .xlsx files, and this is “{Path(filename).name}”. "
                          f"{hint} From Google Sheets use File, Download, CSV.".strip())


# ---- Watching Claude, so a silent fallback is reported -------------------------------------
#
# The Claude matchers are fail-safe: when Claude doesn't answer they say "no
# match" and the check carries on. These thin wrappers count those times so the
# results page can say so. They change no answer.

UNAVAILABLE = ("unavailable", "no answer")


class WatchedNameMatcher:
    def __init__(self, inner, session):
        self.inner, self.session = inner, session

    def same_person(self, a, b):
        verdict = self.inner.same_person(a, b)
        if any(word in verdict.reason for word in UNAVAILABLE):
            self.session.claude_failures += 1
        return verdict


class WatchedWorkSearcher:
    def __init__(self, inner, session):
        self.inner, self.session = inner, session

    def suggest_queries(self, title, writers):
        queries = self.inner.suggest_queries(title, writers)
        if queries is None:
            self.session.claude_failures += 1
        return queries

    def judge(self, title, writers, candidate):
        verdict = self.inner.judge(title, writers, candidate)
        if any(word in verdict.reason for word in UNAVAILABLE):
            self.session.claude_failures += 1
        return verdict


# ---- The check, in the background -----------------------------------------------------------

MLC_LOGIN_FAILED = ("Retrack couldn’t log in to The MLC",
                    "The MLC turned down Retrack’s login. Check MLC_USERNAME and MLC_PASSWORD in your "
                    ".env file, then stop Retrack (Ctrl+C) and start it again. Your file is fine.")
# Hosted, the tester can't fix the login or restart anything: say what they can do.
MLC_LOGIN_FAILED_HOSTED = ("Retrack couldn’t log in to The MLC",
                           "The MLC turned down Retrack’s login, so the check can’t run right now. "
                           "Your file is fine. Please try again later.")
MLC_DOWN = ("The MLC didn’t answer",
            "Nothing is wrong with your file. The MLC’s service may be busy or down. "
            "Wait a few minutes, then press Try the check again.")
AI_MISSING = ("The AI checks aren’t set up",
              "Smart names and AI search need an API key for the AI service (ANTHROPIC_API_KEY, see "
              "docs/SETUP.md). Turn both checks off to go on without them, or set the key and restart Retrack.")
ADDON_NOT_NEEDED = {
    "ai_search": ("AI search isn’t needed for these songs",
                  "AI search is only for red songs, and none of the songs you ticked is red. Untick it, "
                  "then press the button again. Nothing was charged."),
    "smart_names": ("Smart names isn’t needed for these songs",
                    "Smart names is only for songs with a writer missing at The MLC, and none of the songs "
                    "you ticked has one. Untick it, then press the button again. Nothing was charged."),
}
NO_AI_CONSENT = ("Tick AI search first",
                 "These songs can only be placed with AI search, which sends their titles and writer names "
                 "to an AI service. Tick the box to allow it, then press the button again.")
FINISH_MLC_DOWN = ("The MLC didn’t answer while Retrack was working out your songs, so some of them "
                   "need checking by hand. Nothing you paid for is lost.")
FINISH_NO_AI = ("The AI service isn’t set up, so Retrack couldn’t run the extra checks. "
                "Those songs need checking by hand.")


def log_mlc_failure(e, log=None):
    """Tell the person running Retrack why an MLC call failed: endpoint, HTTP status and
    The MLC's message. The page only says "didn't answer"; the terminal says why.
    MLCError never holds the username, password or token (MLCClient blanks them out)."""
    log = log or (lambda line: print(line, file=sys.stderr))
    if isinstance(e, MLCError) and hosting.is_hosted() and e.endpoint not in (None, "/oauth/token"):
        # Hosted logs are kept by Render: a search's error message could quote the ISRC or
        # title we sent, so log only the endpoint and status. (Login errors hold no catalog data.)
        status = f"HTTP {e.status}" if e.status is not None else "no HTTP answer"
        log(f"MLC call failed: POST {e.endpoint} -> {status}")
    elif isinstance(e, MLCError):
        log(f"MLC call failed: {e.details()}")
    elif isinstance(e, requests.RequestException):  # only from a client that doesn't wrap them
        log(f"MLC call failed: no answer ({type(e).__name__})")


def run_scan(session, make_client, name_matcher, work_searcher, on_done=None):
    """Check the rows listed in session.todo, updating session.done as it goes.
    Runs in its own thread.

    session.phase says which job this is:
      "scan"   - the free check of every row. Web UI: no AI at all (both are None).
      "finish" - after checkout: only paid songs, again, with the AI checks turned on.
                 AI search runs only for red songs. Their old results are replaced.
    on_done() runs at the end of a finish (it logs what the AI cost).
    """
    try:
        client = make_client()
        for i in session.todo:
            if session.cancelled:  # "Delete my files now" was pressed
                return
            before = session.results[i]
            # Each add-on runs only on the songs an order paid for it (add-ons are per order).
            # In the free scan both are None anyway.
            matcher = name_matcher if session.has_addon(SMART_NAMES, i) else None
            searcher = (work_searcher if before is not None and before.status == RED
                        and session.has_addon(AI_SEARCH, i) else None)
            session.results[i] = check_row(session.rows[i], client, matcher, searcher)
            session.done += 1
        session.state = "done"
    except Exception as e:
        log_mlc_failure(e)
        if session.phase == "finish":
            # The songs are paid for: never strand them on an error page. Keep what we
            # have; the fix page says which songs need checking by hand, and why.
            session.finish_problem = FINISH_MLC_DOWN
            session.state = "done"
        elif isinstance(e, MLCAuthError):
            session.fail(*(MLC_LOGIN_FAILED_HOSTED if hosting.is_hosted() else MLC_LOGIN_FAILED))
        elif isinstance(e, (MLCError, requests.RequestException)):
            session.fail(*MLC_DOWN)
        else:  # a bug: say so plainly instead of hanging on "Checking…"
            again = "try again later" if hosting.is_hosted() else "restart Retrack"
            session.fail("Something went wrong inside Retrack",
                         f"Your file is fine. Press Try the check again; if it happens again, "
                         f"{again}. ({type(e).__name__})")
    finally:
        if session.phase == "finish":
            session.finished |= set(session.todo)
            if on_done:
                on_done()


# ---- Paid or not: one test, used by the return page, _sync_order() and the webhook ----------

def order_is_paid(session, checkout):
    """The only test for "paid": Stripe says so, about the order we created for this session.

    Every part must match what Retrack stored when it created the checkout: the
    Checkout Session id, our session id (client_reference_id), "paid", and the amount.
    """
    order = session.order
    return (order is not None and checkout.id == order["checkout_id"]
            and checkout.client_reference_id == session.id
            and checkout.payment_status == "paid"
            and checkout.amount_total == order["amount"])


def mark_paid(session, songs, addons=(), covers=None):
    """Unlock these songs and add-ons. Callers only call it once per paid order.

    Each newly paid song also adds MAX_SEARCHES AI calls to what this session may
    use after checkout: the per-order AI limit (see ai.py).

    Add-ons are per order: each one covers that order's songs only (`covers`, which is
    the order's songs, or for an add-on bought on its own on the fix page, the paid
    songs it was bought for). Covered songs that were already worked out go back to
    be worked out again with the add-on.
    """
    covers = list(songs if covers is None else covers)
    new = set(songs) - set(session.paid_songs)
    session.ai_budget.add_songs(len(new), MAX_SEARCHES)
    session.paid_songs = sorted(set(session.paid_songs) | set(songs))
    for a in addons:
        newly = set(covers) - session.addon_songs[a]
        session.addon_songs[a] |= set(covers)
        session.finished -= {i for i in newly if addon_applies(a, session.results[i])}
        session.settings = dict(session.settings, **{a: True})
    session.addon_purchases += list(addons)
    session.order = None


def unlock_order(session):
    """Stripe confirmed the open order: unlock what it was for."""
    order = session.order
    mark_paid(session, order["songs"], order.get("addons", []), order.get("covers"))


# ---- The server ------------------------------------------------------------------------------

class Config:
    """Everything the handler needs, passed in (dependency injection), so tests can
    swap the MLC and Claude for fakes."""

    def __init__(self, make_client, mock, sessions, make_name_matcher, make_work_searcher, payments,
                 webhook_secret="", log=None, make_claude=None, daily=None, limiter=None):
        self.payments = payments  # payments.StripePayments or DemoPayments
        self.webhook_secret = webhook_secret  # STRIPE_WEBHOOK_SECRET: checks Stripe's signature
        self.log = log or (lambda line: print(line, file=sys.stderr))  # event types and counts only
        self.deleted_session_events = 0
        self.make_client = make_client
        self.mock = mock
        self.sessions = sessions
        # The AI: make_claude() makes the raw API client; the two factories take the
        # (metered) client and return a matcher or searcher. daily holds today's AI spend.
        self.make_name_matcher = make_name_matcher
        self.make_work_searcher = make_work_searcher
        self.make_claude = make_claude or _anthropic_client
        self.daily = daily if daily is not None else DailySpend(daily_limit_from_env(os.environ))
        # Hosted only: per-IP limits on uploads, checks, payments and invite-code guesses.
        self.limiter = limiter if limiter is not None else hosting.RateLimiter()


def _anthropic_client():
    import anthropic  # imported here so --mock works without the anthropic package

    return anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from the environment


def make_handler(config):
    mock = config.mock

    class Handler(BaseHTTPRequestHandler):
        # -- sending --
        def _send(self, status, body, content_type="text/html; charset=utf-8", headers=()):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if hosting.is_hosted():
                # Always HTTPS from now on, and never shown inside another site's frame.
                self.send_header("Strict-Transport-Security", "max-age=31536000")
                self.send_header("X-Frame-Options", "DENY")
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, location, headers=()):
            self.send_response(303)  # "see other": after a form post, go to this page with GET
            self.send_header("Location", location)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _from_another_site(self):
            # Any website you visit could try to post a form to localhost. Browsers
            # say where a request came from in the Origin header, so refuse anything
            # that isn't this page. (This guards against "cross-site request forgery".)
            origin = self.headers.get("Origin")
            if hosting.is_hosted():
                # Hosted: only RETRACK_ORIGIN (no setting: refuse every POST). Every browser sends
                # Origin on a form POST, so a missing one is refused too.
                return not origin or origin.rstrip("/") not in hosting.allowed_origins()
            if not origin or origin == "null":
                return origin == "null"
            port = self.server.server_port
            return origin not in (f"http://localhost:{port}", f"http://127.0.0.1:{port}")

        def _body(self, limit):
            length = int(self.headers.get("Content-Length") or 0)
            if length > limit:
                self.close_connection = True  # don't read a huge body we won't use
                raise UploadError(f"That’s too big: Retrack takes files up to {limit // 1_000_000 or 1} MB. "
                                  "Check that you picked your catalog, not a recording.")
            return self.rfile.read(length)

        def _form(self):
            return parse_qs(self._body(MAX_FORM_BYTES).decode("utf-8", "replace"))

        def _gone(self, session_id=""):
            if config.sessions.expired(session_id):
                return self._send(410, pages.error_page(
                    "This check has ended", EXPIRED_TEXT, mock,
                    action='<a class="btn" href="/">Upload again</a>'))
            when = ("after 60 minutes, when you press Delete my files now, or when Retrack restarts"
                    if hosting.is_hosted() else "when you press Delete my files now or stop it")
            self._send(404, pages.error_page(
                "This check has ended",
                f"Retrack deletes files {when}, so this page "
                "is no longer here. Upload your spreadsheet again to start a new check.", mock))

        # -- hosted: the invite code and the rate limits --
        def _locked_out(self):
            """Hosted, without the invite cookie: send them to /invite. Returns True if it did."""
            if not hosting.is_hosted() or hosting.cookie_is_valid(self.headers.get("Cookie")):
                return False
            self._redirect("/invite")
            return True

        def _ip(self):
            return hosting.client_ip(self.headers.get("X-Forwarded-For"), self.client_address[0])

        def _rate_limited(self, *actions):
            """Hosted: count this attempt for each action; if one is over its limit, say so (429).
            The IP address is only a key in memory: it's never logged or stored on disk."""
            if not hosting.is_hosted():
                return False
            ip = self._ip()
            if all(config.limiter.allow(ip, a) for a in actions):
                return False
            self._send(429, pages.error_page(
                "Too many tries", "That’s a lot of attempts from your connection in a short time. "
                "Wait a while, then try again. Nothing was charged.", mock), headers=[("Retry-After", "900")])
            return True

        def get_invite(self, error=None, status=200):
            if not hosting.is_hosted():
                return self._redirect("/")
            self._send(status, pages.invite_page(mock, error=error))

        def post_invite(self):
            if not hosting.is_hosted():
                return self._redirect("/")
            if self._rate_limited("invite"):
                return
            code = (self._form().get("code") or [""])[0]
            if not hosting.code_is_right(code):
                return self.get_invite(error=("That code didn’t work",
                                              "Check the invite code you were sent, then try again."), status=403)
            self._redirect("/", headers=[("Set-Cookie", hosting.invite_cookie())])

        # -- routing --
        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/health":  # Render's health check: no invite code, no catalog data
                return self._json(200, {"ok": True})
            if url.path == "/invite":
                return self.get_invite()
            if url.path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")  # no icon; just don't log an error
            if url.path == "/privacy":  # public, so testers can read it before entering the code
                return self._send(200, pages.privacy_page(mock, config.payments.mode))
            if self._locked_out():
                return
            if url.path in ("/", "/index.html"):
                notice = (f"Your files were deleted from {pages.where_words()}."
                          if url.query == "deleted=1" else "")
                return self._send(200, pages.home_page(mock, notice=notice))
            if url.path == "/template.csv":
                return self._send(200, TEMPLATE_CSV, "text/csv; charset=utf-8",
                                  [("Content-Disposition", 'attachment; filename="retrack-template.csv"')])
            match = SESSION_PATH.match(url.path)
            if not match:
                return self.send_error(404, "Nothing here. Retrack is at /")
            session = config.sessions.get(match.group(1))
            if session is None:
                return self._gone(match.group(1))
            getattr(self, "get_" + re.sub(r"[^a-z]", "_", match.group(2)), self._not_found)(session)

        def do_POST(self):
            url = urlsplit(self.path)
            if url.path == WEBHOOK_PATH:
                # Stripe's servers aren't a browser and send no Origin header, so this one route
                # skips the Origin check. Its protection is the signature check instead.
                return self.post_stripe_webhook()
            if self._from_another_site():
                return self.send_error(403, "Only the Retrack page itself can send this.")
            try:
                if url.path == "/invite":
                    return self.post_invite()
                if self._locked_out():
                    return
                if url.path == "/upload":
                    if self._rate_limited("upload"):
                        return
                    return self.post_upload()
                match = SESSION_PATH.match(url.path)
                if not match:
                    return self.send_error(404)
                session = config.sessions.get(match.group(1))
                if session is None:
                    return self._gone(match.group(1))
                actions = RATE_LIMITED.get(match.group(2), ())
                if actions and self._rate_limited(*actions):
                    return
                getattr(self, "post_" + re.sub(r"[^a-z]", "_", match.group(2)), self._not_found)(session)
            except UploadError as e:
                self._send(400, pages.home_page(mock, error=("Retrack couldn’t use that", str(e))))

        def _not_found(self, session=None):
            self.send_error(404)

        # -- 1. upload --
        def post_upload(self):
            body = self._body(MAX_UPLOAD_BYTES)
            filename, data = read_upload(self.headers.get("Content-Type", ""), body)
            check_file_type(filename)
            session = config.sessions.create(filename, data)
            try:
                session.table = read_table(session.upload_path)
            except CatalogImportError as e:
                config.sessions.delete(session.id)  # nothing to keep
                message = str(e).replace(session.upload_path.name, session.filename)  # their name, not ours
                raise UploadError(f"{message} Check that it’s your catalog spreadsheet, then try again.")
            if not session.table.rows:
                config.sessions.delete(session.id)
                raise UploadError("Your file has headers but no songs under them. Check that you "
                                  "exported the whole catalog, then try again.")
            session.mapping = HeaderRuleMapper().map_columns(session.table.headers, sample_rows(session.table))
            session.proposed = {f: FieldMap(list(m.columns), m.confidence) for f, m in session.mapping.items()}
            self._redirect(f"/s/{session.id}/columns")

        # -- 2. columns --
        def get_columns(self, session):
            self._send(200, pages.columns_page(session, mock))

        def post_columns(self, session):
            if session.state == "running":
                return self._redirect(f"/s/{session.id}/progress")
            form = self._form()
            n = len(session.table.headers)
            chosen = {}
            for f in FIELDS:
                raw = form.get("map_writers", []) if f == "writers" else form.get(f"map_{f}", [])[:1]
                cols = [int(v) for v in raw if v.isdigit() and int(v) < n]
                kept = cols == session.proposed[f].columns  # unchanged: keep the rules' confidence
                chosen[f] = FieldMap(cols, session.proposed[f].confidence if kept else 1.0)
            session.mapping = clean_mapping(chosen, n)

            missing = [pages.FIELD_LABELS[f] for f in REQUIRED if not session.mapping[f].columns]
            if missing:
                return self._send(400, pages.columns_page(session, mock, error=(
                    "Pick the missing columns",
                    f"Retrack needs a column for {' and '.join(missing)} to check your songs. "
                    "Choose it from the list, then press Next.")))

            # Same path as the command line: convert, save catalog.csv, read it back with
            # load_catalog. So the web UI checks exactly what `python -m retrack` would.
            session.import_result = convert(session.table, session.mapping)
            write_catalog(session.import_result.rows, session.folder / "catalog.csv")
            write_problems(session.import_result.problems, session.folder / "import_problems.csv")
            rows = load_catalog(session.folder / "catalog.csv")
            if not rows:
                return self._send(400, pages.columns_page(session, mock, error=(
                    "No songs with a valid ISRC",
                    "None of the rows had an ISRC Retrack could use. Check that the ISRC column is the "
                    "right one; ISRCs look like CC-XXX-YY-NNNNN.")))
            if len(rows) > MAX_SONGS:
                return self._send(400, pages.columns_page(session, mock, error=(
                    "That’s a lot of songs at once",
                    f"Your file has {len(rows)} songs; Retrack checks up to {MAX_SONGS} at a time. "
                    "Split the spreadsheet into parts and upload each one.")))
            session.rows, session.state = rows, "ready"
            self._start_free_check(session)

        # -- the free check, and the extra checks after checkout --
        def _start_free_check(self, session):
            # The free check never calls the AI: no name matcher, no work searcher.
            # The extra checks are chosen on the pay step and run only after checkout.
            session.results = [None] * len(session.rows)
            self._start(session, list(range(len(session.rows))))

        def _ai_tools(self, session, smart_names, ai_search):
            """The AI checks to run after checkout, as (name matcher, work searcher), or
            None if the AI service isn't set up. Every call goes through a MeteredClient:
            it enforces the order's and the day's limits and counts the tokens."""
            client = None
            if not mock:  # --mock: offline stand-ins, no AI client is ever made
                try:
                    client = MeteredClient(config.make_claude(), session.ai_budget, config.daily)
                except Exception:  # no anthropic package, no API key...
                    return None
            name_matcher = (WatchedNameMatcher(config.make_name_matcher(client), session)
                            if smart_names else None)
            work_searcher = (WatchedWorkSearcher(config.make_work_searcher(client), session)
                             if ai_search else None)
            return name_matcher, work_searcher

        def _start(self, session, todo, name_matcher=None, work_searcher=None, phase="scan"):
            session.todo, session.done, session.phase = todo, 0, phase
            session.error, session.claude_failures, session.state = None, 0, "running"
            on_done = None
            if phase == "finish":
                session.ai_budget.start_run()
                on_done = lambda: self._log_ai_usage(session, len(todo))
            threading.Thread(target=run_scan, daemon=True,
                             args=(session, config.make_client, name_matcher, work_searcher, on_done)).start()
            self._redirect(f"/s/{session.id}/progress")

        def _log_ai_usage(self, session, songs):
            """What one order's AI checks cost, for the terminal. Counts and dollars only."""
            if mock:
                return
            line = (f"AI usage for one order ({songs} {'song' if songs == 1 else 'songs'}): "
                    f"{session.ai_budget.usage.summary()}. Today: about ${config.daily.spent_usd:.4f} "
                    f"of ${config.daily.limit_usd:.2f}.")
            if session.ai_budget.limit_hit:
                line += " Some AI calls were skipped because a limit was reached."
            config.log(line)

        def _finish_paid_songs(self, session):
            """The first visit to the fixes after paying: run the AI checks the user turned on,
            on the newly paid songs only. Returns True if a run started (we've redirected)."""
            pending = [i for i in session.paid_songs if i not in session.finished]
            if not pending:
                return False
            # Per song: only the add-ons an order paid for that song.
            todo = [i for i in pending if needs_ai_after_checkout(session.results[i],
                                                                  session.has_addon(SMART_NAMES, i),
                                                                  session.has_addon(AI_SEARCH, i))]
            if todo:
                tools = self._ai_tools(session, any(session.has_addon(SMART_NAMES, i) for i in todo),
                                       any(session.has_addon(AI_SEARCH, i) for i in todo))
                if tools is not None:
                    self._start(session, todo, *tools, phase="finish")
                    return True
                session.finish_problem = FINISH_NO_AI
            session.finished |= set(pending)  # nothing to run for these
            return False

        def get_check(self, session):
            # There's no Check step any more (the Columns step starts the check). An old
            # link or the Back button lands wherever this session is now.
            self._redirect(f"/s/{session.id}/{'columns' if session.state in ('columns', 'ready') else 'progress'}")

        def post_scan(self, session):
            """Run the free check again: the "Try again" after The MLC failed."""
            if session.state == "running":
                return self._redirect(f"/s/{session.id}/progress")
            if session.state == "columns":
                return self._redirect(f"/s/{session.id}/columns")
            self._start_free_check(session)

        def post_recheck(self, session):
            """On the fix page: add AI search for the paid red songs nobody could place yet.

            AI search is a paid add-on. Not bought yet: its own small checkout (that add-on
            only, ADDON_PRICE_USD), then it runs on those songs. Already bought: it runs
            again without any charge. Only with the box ticked (the user's OK to send).
            """
            if self._need_paid(session):
                return
            if session.state != "done":
                return self._redirect(f"/s/{session.id}/progress")
            form = self._form()
            todo = [i for i in session.paid_songs if sold_kind(session.results[i]) == UNRESOLVED]
            if not todo:
                return self._redirect(f"/s/{session.id}/fixes")
            if "ai_search" not in form:  # the box is the user's OK to send titles and writer names
                return self._send_fixes(session, 400, recheck_error=NO_AI_CONSENT)
            if not mock and self._ai_tools(session, smart_names=False, ai_search=True) is None:
                return self._send_fixes(session, 503, recheck_error=AI_MISSING)  # before any charge
            uncovered = [i for i in todo if not session.has_addon(AI_SEARCH, i)]
            if not uncovered:  # their order already paid for AI search: run it again, never charge twice
                tools = self._ai_tools(session, smart_names=False, ai_search=True)
                return self._start(session, todo, *tools, phase="finish")
            error = self._checkout(session, [], [AI_SEARCH], cancel_path="fixes", covers=uncovered)
            if error:
                self._send_fixes(session, 502, recheck_error=error)

        def get_progress(self, session):
            if session.state == "done":
                return self._redirect(f"/s/{session.id}/{'fixes' if session.phase == 'finish' else 'results'}")
            if session.state == "failed":
                title, message = session.error
                retry = (f'<form method="post" action="/s/{session.id}/scan">'
                         '<button class="btn" type="submit">Try the check again</button></form>'
                         f'<a href="/s/{session.id}/columns">Back to the columns</a>'
                         '<a href="/">Upload a different file</a>')
                return self._send(502, pages.error_page(title, message, mock, step="report", action=retry))
            if session.state in ("columns", "ready"):
                return self._redirect(f"/s/{session.id}/columns")
            self._send(200, pages.progress_page(session, mock))

        def get_status(self, session):
            done_page = "fixes" if session.phase == "finish" else "results"
            nxt = {"done": done_page, "failed": "progress", "columns": "columns",
                   "ready": "columns"}.get(session.state, "progress")
            self._send(200, json.dumps({"state": session.state, "done": session.done, "total": session.total,
                                        "text": pages.progress_text(session), "next": f"/s/{session.id}/{nxt}"}),
                       "application/json")

        # -- 4. report --
        def get_results(self, session):
            if session.state != "done":
                return self._redirect(f"/s/{session.id}/progress")
            self._sync_order(session)
            notice = (parse_qs(urlsplit(self.path).query).get("checkout") or [""])[0]
            self._send(200, pages.results_page(session, mock, notice=notice))

        def get_report_html(self, session):
            if session.state != "done":
                return self._redirect(f"/s/{session.id}/progress")
            html = render_html(session.results, catalog_name=session.filename, mock=mock)
            self._send(200, html, headers=[("Content-Disposition", attachment(report_download_name(session.filename)))])

        def get_import_problems_csv(self, session):
            path = session.folder / "import_problems.csv"
            if not path.exists():
                return self._not_found()
            self._send(200, path.read_bytes(), "text/csv; charset=utf-8",
                       [("Content-Disposition", 'attachment; filename="import_problems.csv"')])

        # -- 5. fix pack: tick songs -> confirm -> pay -> verify -> fixes --
        def _chosen(self, session, values):
            n = len(session.results)
            chosen = sorted({int(v) for v in values if v.isdigit() and int(v) < n})
            return [i for i in chosen if sold_kind(session.results[i])]

        def _paid_plan(self, session):
            return plan_fixes([session.results[i] for i in session.paid_songs], sell_red=True)

        def _base_url(self):
            """Where Stripe should send the customer back: this same Retrack, as the browser sees it."""
            if hosting.is_hosted():
                return hosting.public_base_url()  # never the Host header: a visitor could set it
            port = self.server.server_port
            host = self.headers.get("Host", "")
            return f"http://{host}" if host in (f"localhost:{port}", f"127.0.0.1:{port}") else f"http://localhost:{port}"

        def _sync_order(self, session):
            """If an order is open, ask Stripe about it (covers a customer who paid but never
            made it back to the return page). Quietly does nothing if Stripe doesn't answer."""
            if session.order is None or config.payments.mode == DEMO:
                return
            try:
                checkout = config.payments.retrieve(session.order["checkout_id"])
            except PaymentError:
                return
            if order_is_paid(session, checkout):
                unlock_order(session)

        def _order_from_form(self, session, form):
            """The songs and add-ons a form asks for, checked against the rules.

            Returns (songs, addons, error). Songs already paid for are dropped (never charged
            again). Add-ons are per order: each covers this order's songs. An add-on none of
            the songs needs (it was shown disabled) can't be bought: that's an error.
            """
            songs = [i for i in self._chosen(session, form.get("song", [])) if i not in session.paid_songs]
            asked = [a for a in ADDONS if a in form]  # per order: a new order pays for its own
            offered = addons_offered([session.results[i] for i in songs])
            for a in asked:
                if a not in offered:
                    return songs, [], ADDON_NOT_NEEDED[a]
            return songs, asked, None

        def _ai_set_up(self, addons):
            """Say now, before paying, if an add-on was chosen but the AI isn't set up."""
            if not addons or mock:
                return True
            try:
                config.make_claude()
                return True
            except Exception:  # no anthropic package, no API key...
                return False

        def _results_again(self, session, status, form, error=None):
            """The results page again, keeping what was ticked."""
            selected = self._chosen(session, form.get("song", []))
            addons = [a for a in ADDONS if a in form]
            self._send(status, pages.results_page(session, mock, error=error, selected=selected, addons=addons))

        def post_fix(self, session):
            if session.state != "done":
                return self._redirect(f"/s/{session.id}/progress")
            form = self._form()
            if "select_all" in form:  # the no-JS "Select all songs" button: tick every song, nothing else
                every = [i for i, r in enumerate(session.results) if sold_kind(r) and i not in session.paid_songs]
                form = dict(form, song=[str(i) for i in every])
                return self._results_again(session, 200, form)
            chosen, addons, error = self._order_from_form(session, form)
            if not chosen:
                return self._results_again(session, 400, form, error=(
                    "No songs ticked", "Tick at least one song to fix, then press Review my fix pack."))
            if error:
                return self._results_again(session, 400, form, error=error)
            if not self._ai_set_up(addons):
                return self._results_again(session, 503, form, error=AI_MISSING)
            plan = plan_fixes([session.results[i] for i in chosen], sell_red=True)
            self._send(200, pages.pay_page(session, plan, chosen, mock, config.payments.mode, addons=addons))

        def post_pay(self, session):
            if session.state != "done":
                return self._redirect(f"/s/{session.id}/progress")
            form = self._form()
            chosen, addons, error = self._order_from_form(session, form)
            if not chosen:
                return self._redirect(f"/s/{session.id}/{'fixes' if session.paid_songs else 'results'}")
            if error:  # a disabled add-on sent anyway: charge nothing
                return self._results_again(session, 400, form, error=error)
            plan = plan_fixes([session.results[i] for i in chosen], sell_red=True)

            # No attestation, no fix pack: checked here, on the server, not just by the
            # checkbox's "required" attribute (which a browser or script can skip).
            if form.get("attest") != ["yes"]:
                return self._send(400, pages.pay_page(session, plan, chosen, mock, config.payments.mode,
                                                      addons=addons, error=(
                    "No confirmation, no fix pack",
                    "Tick the box to confirm you reviewed the data and control the shares, then press "
                    "the button again. Nothing was charged.")))
            if not self._ai_set_up(addons):
                return self._send(503, pages.pay_page(session, plan, chosen, mock, config.payments.mode,
                                                      addons=addons, error=AI_MISSING))
            session.attestation = confirm("ticked the confirmation box on the Retrack page")
            error = self._checkout(session, chosen, addons, cancel_path="results?checkout=canceled")
            if error:
                self._send(502, pages.pay_page(session, plan, chosen, mock, config.payments.mode,
                                               addons=addons, error=error))

        def _checkout(self, session, songs, addons, cancel_path, covers=None):
            """Pay for these songs and add-ons: one order, one Checkout Session.

            Demo mode unlocks straight away. Otherwise: reuse the open checkout for the same
            order (never a second charge), close it if the order changed, or create one with
            a line for the songs and a line per add-on. Redirects, and returns None; if Stripe
            fails, returns the (title, message) to show instead.
            """
            covers = list(songs if covers is None else covers)
            if config.payments.mode == DEMO:
                mark_paid(session, songs, addons, covers)
                return self._redirect(f"/s/{session.id}/fixes")
            songs_list = [session.results[i] for i in songs]
            amount = round(order_total(songs_list, addons) * 100)  # in cents, for checking Stripe's total
            order = session.order
            try:
                if order is not None:
                    checkout = config.payments.retrieve(order["checkout_id"])
                    if order_is_paid(session, checkout):  # already paid in another tab
                        unlock_order(session)
                        return self._redirect(f"/s/{session.id}/fixes")
                    same = (order["songs"] == songs and order.get("addons", []) == addons
                            and order.get("covers", order["songs"]) == covers)
                    if same and checkout.status == "open":
                        return self._redirect(checkout.url)  # the same order: reuse it, never a second charge
                    if checkout.status == "open":
                        config.payments.expire(checkout.id)  # a different order replaces it: close the old one
                session.orders_placed += 1
                base = self._base_url()
                checkout = config.payments.create_checkout(
                    reference=session.id, quantity=len(songs), unit_amount_cents=round(FIX_PRICE_USD * 100),
                    addons=[(a, round(ADDON_PRICE_USD * 100)) for a in addons],
                    success_url=f"{base}/s/{session.id}/paid?checkout_session_id={{CHECKOUT_SESSION_ID}}",
                    cancel_url=f"{base}/s/{session.id}/{cancel_path}",
                    idempotency_key=f"retrack-{session.id}-order-{session.orders_placed}")
            except PaymentError as e:
                if e.retry:  # a network blip or an outage: trying again can work
                    return ("Stripe didn’t answer",
                            f"Nothing was charged. Wait a minute and press the button again. ({e})")
                # Stripe said no to the request itself: retrying gets the same answer
                where = ("Please try again later." if hosting.is_hosted()
                         else "The details are in the terminal where Retrack is running.")
                return ("Stripe rejected the payment setup", "Stripe rejected the payment setup. "
                        f"Nothing was charged. {where}")
            session.order = {"songs": songs, "addons": addons, "covers": covers, "checkout_id": checkout.id,
                             "url": checkout.url, "amount": amount}
            self._redirect(checkout.url)
            return None

        def get_paid(self, session):
            """Stripe sends the customer back here. The URL proves nothing: ask Stripe."""
            query = parse_qs(urlsplit(self.path).query)
            checkout_id = (query.get("checkout_session_id") or [""])[0]
            order = session.order
            if order is None and session.paid_songs:
                return self._redirect(f"/s/{session.id}/fixes")  # already verified (a reload)
            if order is None or checkout_id != order["checkout_id"]:
                return self._send(400, pages.error_page(
                    "That payment link doesn’t match this check",
                    "Retrack couldn’t find a payment for this check behind that link, so nothing was unlocked. "
                    "Go back to your results and try again; you won’t be charged twice.", mock, step="fix",
                    action=f'<a class="btn" href="/s/{session.id}/results">Back to the results</a>'))
            try:
                checkout = config.payments.retrieve(checkout_id)
            except PaymentError:
                return self._send(502, pages.error_page(
                    "Stripe didn’t answer", "If you paid, your payment is safe. Reload this page in a minute.",
                    mock, step="fix"))
            if order_is_paid(session, checkout):
                unlock_order(session)
                return self._redirect(f"/s/{session.id}/fixes")
            if checkout.client_reference_id != session.id or checkout.id != order["checkout_id"]:
                return self._send(400, pages.error_page(
                    "That payment link doesn’t match this check", "Nothing was unlocked.", mock, step="fix"))
            notice = "processing" if checkout.status == "complete" else "failed"
            self._redirect(f"/s/{session.id}/results?checkout={notice}")

        def _need_paid(self, session):
            if session.paid_songs:
                return False
            self._send(402, pages.error_page(
                "Pay first to see the fixes",
                "Your results are free. The fixes for each song show here once the payment is done.",
                mock, step="fix", action=f'<a class="btn" href="/s/{session.id}/results">Back to the results</a>'))
            return True

        # -- Stripe webhook --
        def _json(self, status, data):
            self._send(status, json.dumps(data), "application/json")

        def post_stripe_webhook(self):
            """Stripe tells us a checkout was paid. Same checks as the return page; safe to repeat."""
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_WEBHOOK_BYTES:
                self.close_connection = True
                return self._json(413, {"error": "too large"})
            payload = self.rfile.read(length)  # the raw bytes: the signature is over exactly these
            try:
                event = verify_webhook(payload, self.headers.get("Stripe-Signature"), config.webhook_secret)
            except WebhookError as e:
                return self._json(400, {"error": str(e)})
            if event.type not in WEBHOOK_EVENTS:
                return self._json(200, {"received": True, "ignored": True})
            event_type, checkout = checkout_from_event(event)
            session = config.sessions.get(checkout.client_reference_id)
            if session is None:
                # Its 60 minutes are up and its files are gone. Acknowledge, so Stripe stops
                # retrying, and log only the event type and a count: never any catalog data.
                config.deleted_session_events += 1
                config.log(f"Stripe webhook: {event_type} for a Retrack session that's already deleted "
                           f"({config.deleted_session_events} so far).")
                return self._json(200, {"received": True})
            if order_is_paid(session, checkout):
                unlock_order(session)
                return self._json(200, {"received": True, "unlocked": True})
            # Already unlocked (a repeat), or it doesn't match the order we stored: unlock nothing.
            # 200 either way, so Stripe doesn't retry something that will never match.
            return self._json(200, {"received": True, "unlocked": False})

        def get_time_left(self, session):
            seconds = config.sessions.seconds_left(session)
            self._json(200, {"seconds": seconds, "text": pages.time_left_text(seconds)})

        def _send_fixes(self, session, status=200, **kw):
            self._send(status, pages.fixes_page(session, self._paid_plan(session), mock, session.template_note,
                                                seconds_left=config.sessions.seconds_left(session),
                                                lifetime=config.sessions.lifetime, **kw))

        def get_fixes(self, session):
            self._sync_order(session)
            if self._need_paid(session):
                return
            if session.state == "running":
                return self._redirect(f"/s/{session.id}/progress")
            if self._finish_paid_songs(session):
                return
            self._send_fixes(session)

        def get_fixes_xlsx(self, session):
            if self._need_paid(session):
                return
            path = session.folder / fixes_workbook_name()
            write_fixes_workbook(self._paid_plan(session), session.attestation, path, session.addon_purchases)
            self._send(200, path.read_bytes(), XLSX_TYPE,
                       [("Content-Disposition", f'attachment; filename="{path.name}"')])

        def get_bulk_match_csv(self, session):
            if self._need_paid(session):
                return
            plan = self._paid_plan(session)
            if not plan.link:
                return self._not_found()
            name = bulk_match_name()
            write_bulk_match(plan.link, session.folder / name)  # The MLC's exact format, nothing added
            self._send(200, (session.folder / name).read_bytes(), "text/csv; charset=utf-8",
                       [("Content-Disposition", f'attachment; filename="{name}"')])

        def post_template(self, session):
            if self._need_paid(session):
                return
            plan = self._paid_plan(session)
            fields = parse_multipart(self.headers.get("Content-Type", ""), self._body(MAX_UPLOAD_BYTES))
            uploads = [v for v in fields.get("template", []) if isinstance(v, tuple) and v[1]]
            if not plan.register or not uploads:
                return self._redirect(f"/s/{session.id}/fixes")
            template = session.folder / "your_template.xlsx"
            template.write_bytes(uploads[0][1])
            try:
                _, layout = open_template(template)
                to_fill, claim_instead = split_for_template(plan.register, layout)
                if not to_fill:
                    raise FixPackError("Every song to register already has an MLC song code, and this template "
                                       "has no column for it, so there’s nothing safe to put in it.")
                write_template_copy(template, to_fill, session.folder / "bulk_work_registration.xlsx")
            except FixPackError as e:
                return self._send(400, pages.fixes_page(session, plan, mock,
                                                        seconds_left=config.sessions.seconds_left(session),
                                                        lifetime=config.sessions.lifetime, error=(
                    "Retrack couldn’t use that template", f"{e} Your fixes above are unchanged.")))
            finally:
                template.unlink(missing_ok=True)  # only the filled copy is kept
            session.template_note = (
                f" {len(claim_instead)} {'song is' if len(claim_instead) == 1 else 'songs are'} not in the copy: "
                "they already have an MLC song code and your template has no column for it, so claim them in "
                "the Portal instead of registering them twice." if claim_instead else "")
            self._redirect(f"/s/{session.id}/fixes")

        def get_bulk_work_registration_xlsx(self, session):
            if self._need_paid(session):
                return
            path = session.folder / "bulk_work_registration.xlsx"
            if not path.exists():
                return self._not_found()
            self._send(200, path.read_bytes(), XLSX_TYPE,
                       [("Content-Disposition", 'attachment; filename="bulk_work_registration.xlsx"')])

        # -- delete --
        def post_delete(self, session):
            config.sessions.delete(session.id)
            self._redirect("/?deleted=1")

        def log_message(self, format, *args):
            pass  # keep the terminal quiet

    return Handler


class RetrackServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        """A request crashed. Locally: the usual traceback, to debug. Hosted: only the kind of
        error, because Render keeps its logs and a traceback could quote catalog data."""
        if not hosting.is_hosted():
            return super().handle_error(request, client_address)
        print(f"Retrack: a request failed ({sys.exc_info()[0].__name__}).", file=sys.stderr)


def start_server(make_client, mock=False, host=HOST, port=PORT, sessions=None,
                 make_name_matcher=None, make_work_searcher=None, payments=None, webhook_secret=None, log=None,
                 make_claude=None, daily=None, limiter=None):
    """Open the port and return the server (not running yet). port=0 picks any free port.

    The server listens on `host`, which defaults to 127.0.0.1 (this computer only); main()
    passes 0.0.0.0 in hosted mode.
    """
    sessions = sessions or SessionStore()  # clears leftovers from a crashed run
    # Each factory gets the metered AI client (None with --mock) and returns a matcher/searcher.
    if make_name_matcher is None:
        make_name_matcher = ((lambda client: MockNameMatcher()) if mock
                             else (lambda client: ClaudeNameMatcher(client=client)))
    if make_work_searcher is None:
        make_work_searcher = ((lambda client: MockWorkSearcher()) if mock
                              else (lambda client: ClaudeWorkSearcher(client=client)))
    if payments is None:
        payments = payments_from_env(os.environ, mock)  # raises PaymentConfigError for an unsafe key
    if webhook_secret is None:
        webhook_secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    config = Config(make_client, mock, sessions, make_name_matcher, make_work_searcher, payments,
                    webhook_secret, log, make_claude, daily, limiter)  # daily=None: reads RETRACK_AI_DAILY_LIMIT_USD
    server = RetrackServer((host, port), make_handler(config))
    server.sessions = sessions
    server.payments = payments
    server.ai_daily = config.daily
    _start_sweeper(sessions)
    return server


def _start_sweeper(sessions, every=60):
    """Delete sessions past their 60 minutes even when nobody is using the page."""
    def loop():
        while True:
            time.sleep(every)
            sessions.sweep()
    threading.Thread(target=loop, daemon=True).start()


def main(argv=None, open_browser=webbrowser.open):
    parser = argparse.ArgumentParser(description="Run the Retrack web UI on this computer.")
    data = parser.add_mutually_exclusive_group()
    data.add_argument("--mock", action="store_true",
                      help="sample data and demo payments: fully offline, nothing leaves this computer")
    data.add_argument("--mock-mlc", action="store_true",
                      help="sample MLC data and offline AI, but real Stripe test checkout when Stripe "
                           "test keys are set (to try payments before you have MLC access)")
    parser.add_argument("--port", type=int, default=PORT, help=f"port to use (default: {PORT})")
    args = parser.parse_args(argv)
    load_env()  # .env in this folder, if there is one: no need to export variables by hand
    hosted = hosting.is_hosted()
    host, port = (hosting.HOSTED_HOST, hosting.hosted_port()) if hosted else (HOST, args.port)
    if hosted:
        sample = args.mock or args.mock_mlc  # sample MLC data: the MLC login isn't needed
        for line in hosting.startup_warnings():
            if not (sample and ("MLC_USERNAME" in line or "MLC_PASSWORD" in line)):
                print(line, file=sys.stderr)  # names the variable, never its value

    if args.mock or args.mock_mlc:
        make_client = MockClient
    else:
        try:
            MLCClient()  # fail now, with a clear message, if the login details are missing
        except MLCError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        make_client = MLCClient

    try:
        # --mock-mlc: the data side is sample data (mock=True: fake MLC, offline AI, the banner),
        # but payments come from the environment like a real run (still refusing live keys).
        payments = payments_from_env(os.environ, mock=False) if args.mock_mlc else None
        server = start_server(make_client, args.mock or args.mock_mlc, host=host, port=port, payments=payments)
    except (PaymentConfigError, AIConfigError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except OSError:
        print(port_busy_message(port))
        return 1
    if not (args.mock or args.mock_mlc):
        print(f"AI checks: up to ${server.ai_daily.limit_usd:.2f} a day ({DAILY_LIMIT_ENV}), and "
              f"{MAX_SEARCHES} AI calls per paid song. Each order's cost is logged here.")
    if server.payments.mode == TEST:
        print("Payments: Stripe test mode (no real money).")
        if not os.environ.get("STRIPE_WEBHOOK_SECRET"):
            print("Tip: set STRIPE_WEBHOOK_SECRET so Stripe can confirm payments directly (see docs/SETUP.md).")
    elif args.mock_mlc:
        print("Payments: no Stripe test keys found, so the pay button is Pay (demo).")
    elif server.payments.mode == LIVE:
        print("Payments: Stripe LIVE mode. Real cards will be charged.")
    previous = stop_on_signals()  # Render stops a deploy with SIGTERM: the files are deleted then too
    try:
        if hosted:
            return run_hosted(server)
        return run_until_stopped(server, open_browser)
    finally:
        server.sessions.delete_all()  # uploaded files never outlive the server
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def run_hosted(server):
    """Hosted: answer requests until Render stops us. No browser to open."""
    print(f"Retrack is running in hosted mode on port {server.server_port}. "
          "Restarting or redeploying deletes every session in progress.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")
    finally:
        server.server_close()
    return 0


def stop_on_signals():
    """Make every normal way of stopping the server run its clean-up.

    Ctrl+C sends SIGINT, closing the terminal window sends SIGHUP and `kill`
    sends SIGTERM. Only the first stops Python politely by default (and not
    even that when started in the background), so all three are turned into
    the same KeyboardInterrupt, which makes main() delete the uploaded files.
    Returns the old handlers so they can be put back.
    """
    def stop(signum, frame):
        raise KeyboardInterrupt

    previous = {}
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)  # SIGHUP doesn't exist on Windows
        if sig is not None:
            previous[sig] = signal.signal(sig, stop)
    return previous


if __name__ == "__main__":
    sys.exit(main())
