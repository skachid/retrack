"""Hosted mode (RETRACK_HOSTED=1): Render, outside testers, the invite code.

Locally nothing changes (tests/test_web.py checks 127.0.0.1 and the rest). Here:
binding to 0.0.0.0:$PORT, /health, the Origin check against RETRACK_ORIGIN (the
webhook stays the only exempt route), the invite cookie, per-IP rate limits,
startup warnings that name variables but never values, logs without catalog
data, and privacy copy that says "Retrack's server" hosted and "this computer"
locally.
"""

import html
import re
import threading
from pathlib import Path

import pytest

from retrack import hosting, web
from retrack.hosting import RateLimiter, client_ip, cookie_is_valid, invite_cookie, invite_token
from retrack.mlc_client import MLCAuthError, MLCError, MockClient
from retrack.privacy import KEPT, KEPT_HOSTED, leaves_heading, privacy_items, privacy_text, where_words
from retrack.sessions import SESSION_SECONDS, SessionStore

from test_payments import fake_stripe
from test_web import SAMPLE_MAPPING, call, fixable_ids, form, multipart

ROOT = Path(__file__).parent.parent
ORIGIN = "https://retrack.test"
CODE = "let-me-in-please"


@pytest.fixture
def hosted_env(monkeypatch):
    monkeypatch.setenv("RETRACK_HOSTED", "1")
    monkeypatch.setenv("RETRACK_ORIGIN", ORIGIN)
    monkeypatch.setenv("RETRACK_INVITE_CODE", CODE)


def start(tmp_path, **kw):
    srv = web.start_server(MockClient, mock=True, port=0, sessions=SessionStore(tmp_path / "sessions"), **kw)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def hosted(tmp_path, hosted_env):
    srv = start(tmp_path)
    yield srv
    srv.shutdown(); srv.server_close(); srv.sessions.delete_all()


# A tester's browser: the invite cookie, and the Origin of the hosted page.
BROWSER = {"Cookie": f"{hosting.INVITE_COOKIE}={invite_token(CODE)}", "Origin": ORIGIN}


def get(srv, path):
    return call(srv, path, headers=BROWSER)


def post(srv, path, pairs=(), headers=BROWSER):
    return call(srv, path, *form(list(pairs)), headers=headers)


def upload(srv, headers=BROWSER):
    body, ctype = multipart([("catalog", ("catalog.csv", (ROOT / "sample_catalog.csv").read_bytes()))])
    return call(srv, "/upload", body, ctype, headers)


def checked(srv):
    status, headers, _ = upload(srv)
    assert status == 303, status
    sid = headers["Location"].split("/")[2]
    assert post(srv, f"/s/{sid}/columns", SAMPLE_MAPPING)[0] == 303
    end_state = None
    for _ in range(200):
        status, _, body = get(srv, f"/s/{sid}/status")
        import json
        end_state = json.loads(body)["state"]
        if end_state != "running":
            break
        import time
        time.sleep(0.05)
    assert end_state == "done"
    return sid


# ---- The switch, the port, the warnings ---------------------------------------------------------

def test_hosted_mode_is_off_unless_set_to_1():
    assert not hosting.is_hosted({})
    assert not hosting.is_hosted({"RETRACK_HOSTED": "0"})
    assert hosting.is_hosted({"RETRACK_HOSTED": "1"})


def test_hosted_port_comes_from_port():
    assert hosting.hosted_port({"PORT": "12345"}) == 12345
    assert hosting.hosted_port({}) == hosting.DEFAULT_HOSTED_PORT


def test_startup_warnings_name_missing_variables_never_values():
    env = {"RETRACK_ORIGIN": ORIGIN, "STRIPE_SECRET_KEY": "sk_test_SECRETVALUE", "MLC_PASSWORD": "hunter2"}
    lines = "\n".join(hosting.startup_warnings(env))
    for name in ("RETRACK_INVITE_CODE", "MLC_USERNAME", "STRIPE_WEBHOOK_SECRET", "ANTHROPIC_API_KEY"):
        assert name in lines
    for name in ("RETRACK_ORIGIN", "STRIPE_SECRET_KEY", "MLC_PASSWORD"):
        assert name not in lines  # set, so no warning
    for value in (ORIGIN, "sk_test_SECRETVALUE", "hunter2"):
        assert value not in lines


def test_main_binds_every_interface_on_port_and_warns(monkeypatch, capsys):
    monkeypatch.setenv("RETRACK_HOSTED", "1")
    monkeypatch.setenv("PORT", "12345")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_SECRETVALUE")
    seen = {}

    class FakeServer:
        server_port = 12345
        payments = type("P", (), {"mode": "demo"})()
        ai_daily = None
        sessions = SessionStore.__new__(SessionStore)

    FakeServer.sessions.delete_all = lambda: seen.setdefault("deleted", True)

    def fake_start(make_client, mock, host, port, payments):
        seen.update(host=host, port=port)
        return FakeServer()

    monkeypatch.setattr(web, "start_server", fake_start)
    monkeypatch.setattr(web, "run_hosted", lambda server: 0)
    monkeypatch.setattr(web, "run_until_stopped", lambda *a: pytest.fail("hosted mode opens no browser"))
    assert web.main(["--mock"]) == 0
    assert seen == {"host": "0.0.0.0", "port": 12345, "deleted": True}  # files deleted on stop, as locally
    err = capsys.readouterr().err
    assert "RETRACK_INVITE_CODE is not set" in err and "RETRACK_ORIGIN is not set" in err
    assert "MLC_USERNAME" not in err  # --mock: sample data needs no MLC login
    assert "whsec_SECRETVALUE" not in err and "STRIPE_WEBHOOK_SECRET" not in err


def test_locally_it_still_listens_on_this_computer_only(tmp_path):
    srv = start(tmp_path)
    try:
        assert srv.server_address[0] == "127.0.0.1"
        assert call(srv, "/")[0] == 200  # no invite code locally
    finally:
        srv.shutdown(); srv.server_close(); srv.sessions.delete_all()


def test_render_yaml_is_one_starter_instance_with_a_health_check():
    spec = (ROOT / "render.yaml").read_text()
    assert spec.count("- type: web") == 1
    assert re.search(r"^\s+plan: starter$", spec, re.M)
    assert re.search(r"^\s+numInstances: 1$", spec, re.M)  # sessions live in memory: one instance only
    assert re.search(r"^\s+healthCheckPath: /health$", spec, re.M)
    assert re.search(r'^\s+autoDeployTrigger: "off"$', spec, re.M)  # deploy by hand, when nobody is mid-order
    assert 'key: RETRACK_HOSTED\n        value: "1"' in spec
    for secret in ("RETRACK_ORIGIN", "RETRACK_INVITE_CODE", "MLC_USERNAME", "MLC_PASSWORD", "STRIPE_SECRET_KEY",
                   "STRIPE_WEBHOOK_SECRET", "ANTHROPIC_API_KEY"):
        assert re.search(rf"key: {secret}\n\s+sync: false", spec), secret  # values typed in Render, never in git


# ---- /health and the invite code -------------------------------------------------------------

def test_health_needs_no_code(hosted):
    status, headers, body = call(hosted, "/health")
    assert status == 200 and body == b'{"ok": true}'


def test_every_page_needs_the_code(hosted):
    for path in ("/", "/template.csv", "/s/aaaaaaaaaaaaaaaaaaaaaa/results"):
        status, headers, _ = call(hosted, path)
        assert status == 303 and headers["Location"] == "/invite", path
    status, headers, _ = upload(hosted, headers={"Origin": ORIGIN})  # right origin, no cookie
    assert status == 303 and headers["Location"] == "/invite"
    assert call(hosted, "/privacy")[0] == 200  # readable before getting in


def test_the_right_code_sets_a_safe_session_cookie(hosted):
    status, _, body = post(hosted, "/invite", [("code", "wrong")], headers={"Origin": ORIGIN})
    assert status == 403 and "That code didn’t work" in html.unescape(body.decode())
    status, headers, _ = post(hosted, "/invite", [("code", CODE)], headers={"Origin": ORIGIN})
    assert status == 303 and headers["Location"] == "/"
    cookie = headers["Set-Cookie"]
    for flag in ("HttpOnly", "Secure", "SameSite=Lax", "Path=/"):
        assert flag in cookie
    assert "Max-Age" not in cookie and "Expires" not in cookie  # a session cookie
    assert CODE not in cookie  # a fingerprint of the code, never the code
    value = cookie.split(";")[0]
    assert call(hosted, "/", headers={"Cookie": value})[0] == 200


def test_changing_the_code_locks_old_cookies_out(monkeypatch):
    monkeypatch.setenv("RETRACK_INVITE_CODE", "first")
    old = invite_cookie().split(";")[0]
    assert cookie_is_valid(old)
    monkeypatch.setenv("RETRACK_INVITE_CODE", "second")
    assert not cookie_is_valid(old)


def test_no_code_set_means_nobody_gets_in(monkeypatch):
    monkeypatch.delenv("RETRACK_INVITE_CODE", raising=False)
    assert not hosting.code_is_right("")
    assert not cookie_is_valid(f"{hosting.INVITE_COOKIE}={invite_token('')}")


# ---- The Origin check -------------------------------------------------------------------------

@pytest.mark.parametrize("origin", [None, "null", "https://evil.test", "http://localhost:8000", "http://retrack.test"])
def test_posts_need_retrack_origin(hosted, origin):
    headers = {"Cookie": BROWSER["Cookie"]} | ({"Origin": origin} if origin else {})
    assert upload(hosted, headers=headers)[0] == 403
    assert post(hosted, "/invite", [("code", CODE)], headers=headers)[0] == 403


def test_several_origins_and_a_trailing_slash(monkeypatch):
    monkeypatch.setenv("RETRACK_ORIGIN", "https://retrack.test/, https://retrack.onrender.com")
    assert hosting.allowed_origins() == {"https://retrack.test", "https://retrack.onrender.com"}
    assert hosting.public_base_url() == "https://retrack.test"


def test_no_origin_set_refuses_every_post(tmp_path, hosted_env, monkeypatch):
    monkeypatch.delenv("RETRACK_ORIGIN")
    srv = start(tmp_path)
    try:
        assert upload(srv)[0] == 403
    finally:
        srv.shutdown(); srv.server_close(); srv.sessions.delete_all()


def test_the_webhook_is_the_only_exempt_route(hosted):
    # No cookie, no Origin: it reaches the signature check (400), not the invite page or a 403.
    status, _, body = call(hosted, web.WEBHOOK_PATH, b"{}", "application/json", {"Stripe-Signature": "t=1,v1=bad"})
    assert status == 400 and b"error" in body
    # Paths that merely look like it are not exempt.
    assert call(hosted, web.WEBHOOK_PATH + "/x", b"{}", "application/json")[0] == 403
    assert call(hosted, "/stripe/webhook2", b"{}", "application/json")[0] == 403


def test_stripe_returns_to_retrack_origin_not_the_host_header(tmp_path, hosted_env):
    payments, fake = fake_stripe()
    srv = start(tmp_path, payments=payments)
    try:
        sid = checked(srv)
        ids = fixable_ids(get(srv, f"/s/{sid}/results")[2].decode())
        headers = dict(BROWSER, Host="attacker.test")
        status, _, _ = call(srv, f"/s/{sid}/pay", *form([("song", i) for i in ids] + [("attest", "yes")]), headers)
        assert status == 303
        params, _ = fake.created[0]
        assert params["success_url"].startswith(f"{ORIGIN}/s/{sid}/paid?")
        assert params["cancel_url"].startswith(f"{ORIGIN}/s/{sid}/")
    finally:
        srv.shutdown(); srv.server_close(); srv.sessions.delete_all()


# ---- Rate limits ------------------------------------------------------------------------------

def test_rate_limiter_forgets_old_attempts():
    now = [0.0]
    limiter = RateLimiter({"upload": (2, 60)}, clock=lambda: now[0])
    assert limiter.allow("1.1.1.1", "upload") and limiter.allow("1.1.1.1", "upload")
    assert not limiter.allow("1.1.1.1", "upload")
    assert limiter.allow("2.2.2.2", "upload")  # per IP
    now[0] = 61
    assert limiter.allow("1.1.1.1", "upload")


def test_client_ip_trusts_only_what_render_added():
    assert client_ip("6.6.6.6, 203.0.113.9", "10.0.0.1") == "203.0.113.9"  # the left part is the visitor's own
    assert client_ip(None, "127.0.0.1") == "127.0.0.1"


@pytest.mark.parametrize("action,limit_name", [("upload", "upload"), ("columns", "scan"), ("pay", "pay")])
def test_too_many_tries_get_429(tmp_path, hosted_env, action, limit_name):
    limits = {"upload": (100, 3600), "scan": (100, 3600), "pay": (100, 3600), limit_name: (1, 3600)}
    srv = start(tmp_path, limiter=RateLimiter(limits))
    try:
        if action == "upload":
            assert upload(srv)[0] == 303
            status, headers, body = upload(srv)
        else:
            status, headers, _ = upload(srv)
            sid = headers["Location"].split("/")[2]
            pairs = SAMPLE_MAPPING if action == "columns" else [("song", "0"), ("attest", "yes")]
            post(srv, f"/s/{sid}/{action}", pairs)
            status, headers, body = post(srv, f"/s/{sid}/{action}", pairs)
        assert status == 429 and "Too many tries" in body.decode() and headers["Retry-After"]
    finally:
        srv.shutdown(); srv.server_close(); srv.sessions.delete_all()


def test_wrong_invite_guesses_are_limited(tmp_path, hosted_env):
    srv = start(tmp_path, limiter=RateLimiter({"invite": (2, 900)}))
    try:
        for _ in range(2):
            post(srv, "/invite", [("code", "guess")], headers={"Origin": ORIGIN})
        assert post(srv, "/invite", [("code", CODE)], headers={"Origin": ORIGIN})[0] == 429
    finally:
        srv.shutdown(); srv.server_close(); srv.sessions.delete_all()


def test_no_rate_limits_locally(tmp_path):
    srv = start(tmp_path, limiter=RateLimiter({"upload": (0, 3600)}))
    try:
        assert upload(srv, headers={})[0] == 303
    finally:
        srv.shutdown(); srv.server_close(); srv.sessions.delete_all()


# ---- Logs: no catalog data --------------------------------------------------------------------

def test_hosted_mlc_failure_log_has_no_mlc_message(hosted_env):
    lines = []
    e = MLCError("ISRC USRC17607839 for 'Blue Hour' not valid", endpoint="/search/recordings", status=400)
    web.log_mlc_failure(e, lines.append)
    assert lines == ["MLC call failed: POST /search/recordings -> HTTP 400"]
    web.log_mlc_failure(MLCAuthError("Bad credentials", endpoint="/oauth/token", status=401), lines.append)
    assert lines[-1] == "MLC call failed: POST /oauth/token -> HTTP 401: Bad credentials"


def test_hosted_crash_log_is_the_error_type_only(hosted_env, capsys):
    server = web.RetrackServer.__new__(web.RetrackServer)
    try:
        raise KeyError("Blue Hour by Ana Example")
    except KeyError:
        server.handle_error(None, ("1.2.3.4", 1))
    err = capsys.readouterr().err
    assert err.strip() == "Retrack: a request failed (KeyError)."


def test_hosted_mlc_login_failure_tells_testers_what_they_can_do(hosted_env):
    assert ".env" not in " ".join(web.MLC_LOGIN_FAILED_HOSTED)


# ---- The privacy copy matches the mode --------------------------------------------------------

def test_privacy_items_say_where_the_file_is():
    assert privacy_items(hosted=False)[0] == KEPT
    assert privacy_items(hosted=True)[0] == KEPT_HOSTED
    hosted_text = privacy_text(hosted=True)
    assert "Retrack’s server" in hosted_text and "not kept on your computer" in hosted_text
    assert "this computer" not in hosted_text
    assert f"within {SESSION_SECONDS // 60} minutes" in KEPT_HOSTED[0]
    assert "Retrack’s server" not in privacy_text(hosted=False)
    # What goes on to The MLC and the AI service is the same in both modes.
    for sn in (False, True):
        for ai in (False, True):
            assert privacy_items(sn, ai, hosted=True)[1:] == privacy_items(sn, ai, hosted=False)[1:]
    assert where_words(True) == "Retrack’s server" and where_words(False) == "this computer"
    assert leaves_heading("did", True) == "What Retrack passed on"


def _visit_every_page(srv, headers):
    """Home, privacy, columns, results, pay and fix pages, as one tester would see them."""
    def visible(page):  # what a reader sees: no CSS or script (their comments aren't copy)
        return html.unescape(re.sub(r"<(style|script)>.*?</\1>", "", page, flags=re.S))

    def go(path, pairs=None):
        if pairs is None:
            return visible(call(srv, path, headers=headers)[2].decode())
        return visible(call(srv, path, *form(pairs), headers)[2].decode())

    seen = [go("/"), go("/privacy")]
    body, ctype = multipart([("catalog", ("catalog.csv", (ROOT / "sample_catalog.csv").read_bytes()))])
    sid = call(srv, "/upload", body, ctype, headers)[1]["Location"].split("/")[2]
    seen.append(go(f"/s/{sid}/columns"))
    call(srv, f"/s/{sid}/columns", *form(SAMPLE_MAPPING), headers)
    import time
    for _ in range(200):
        if '"done"' in call(srv, f"/s/{sid}/status", headers=headers)[2].decode():
            break
        time.sleep(0.05)
    results = go(f"/s/{sid}/results")
    ids = fixable_ids(results)
    seen += [results, go(f"/s/{sid}/fix", [("song", i) for i in ids])]
    call(srv, f"/s/{sid}/pay", *form([("song", i) for i in ids] + [("attest", "yes")]), headers)
    seen.append(go(f"/s/{sid}/fixes"))
    call(srv, f"/s/{sid}/delete", *form([]), headers)
    seen.append(go("/?deleted=1"))
    return seen


def test_hosted_pages_say_retracks_server_not_this_computer(hosted):
    for page in _visit_every_page(hosted, BROWSER):
        assert "this computer" not in page
    pages_text = " ".join(_visit_every_page(hosted, BROWSER))
    for words in (KEPT_HOSTED[0], KEPT_HOSTED[1], "What Retrack passed on", "What Retrack will pass on",
                  "Deletes your file and these results from Retrack’s server.",
                  "Your files were deleted from Retrack’s server.",
                  "What happens to your catalog on Retrack’s server"):
        assert words in pages_text, words


def test_local_pages_say_this_computer_not_retracks_server(tmp_path):
    srv = start(tmp_path)
    try:
        local = _visit_every_page(srv, {})
    finally:
        srv.shutdown(); srv.server_close(); srv.sessions.delete_all()
    joined = " ".join(local)
    assert "Retrack’s server" not in joined
    for words in (KEPT[0], "What left this computer", "Your files were deleted from this computer."):
        assert words in joined, words


# ---- Docs: the known limit and the deploy rule are written down --------------------------------

def test_known_limit_and_deploy_rule_are_documented():
    how = (ROOT / "docs" / "HOW_IT_WORKS.md").read_text()
    setup = (ROOT / "docs" / "SETUP.md").read_text()
    assert "redeploy or restart wipes in-progress sessions" in how
    assert "resets the daily AI cap" in how
    assert "deploy when nobody is mid-order" in setup.lower()
    for step in ("RETRACK_INVITE_CODE", "custom domain", "whsec_", "/stripe/webhook"):
        assert step in setup, step
