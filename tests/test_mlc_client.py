"""MLCClient's error handling and `python -m retrack mlc-check`.

No real network: FakeSession plays back scripted answers and records what was sent.
"""

import json
from types import SimpleNamespace

import pytest
import requests

from retrack import mlc_check
from retrack.__main__ import main as cli_main
from retrack.mlc_client import MLCAuthError, MLCClient, MLCError
from retrack.web import log_mlc_failure

USER, PASSWORD, TOKEN, ID_TOKEN = "label@example.com", "s3cret-pass", "tok-abc123", "id-xyz789"


def answer(status, body=None, text=None):
    """A fake requests.Response. body is JSON; text is a raw (non-JSON) answer."""
    raw = json.dumps(body) if body is not None else (text or "")

    def parse():
        if body is None:
            raise requests.JSONDecodeError("Expecting value", raw, 0)
        return body

    return SimpleNamespace(status_code=status, json=parse, text=raw)


class FakeSession:
    def __init__(self, *answers):
        self.answers, self.sent = list(answers), []

    def post(self, url, json=None, headers=None, timeout=None):
        self.sent.append({"url": url, "body": json, "headers": headers})
        next_answer = self.answers.pop(0)
        if isinstance(next_answer, Exception):
            raise next_answer
        return next_answer


def client_with(*answers):
    client = MLCClient(username=USER, password=PASSWORD)
    client.session = FakeSession(*answers)
    return client


def no_secrets(text):
    return all(secret not in text for secret in (USER, PASSWORD, TOKEN, ID_TOKEN))


LOGIN_OK = answer(200, {"accessToken": TOKEN, "tokenType": "Bearer", "expiresIn": "3600"})


# ---- Login: the request and answer match the spec (public-api.themlc.com/api/doc) ----------

def test_login_sends_the_spec_fields_and_reads_access_token():
    client = client_with(LOGIN_OK, answer(200, [{"mlcsongCode": "AB1234"}]))
    assert client.search_recordings("USRC17607839") == [{"mlcsongCode": "AB1234"}]
    login, search = client.session.sent
    assert login["url"].endswith("/oauth/token")
    assert login["body"] == {"username": USER, "password": PASSWORD}  # spec: AuthRequest
    assert search["url"].endswith("/search/recordings") and search["body"] == {"isrc": "USRC17607839"}
    assert search["headers"] == {"Authorization": f"Bearer {TOKEN}"}


@pytest.mark.parametrize("status", [400, 401, 403])
def test_login_refused_is_a_login_failure_with_status_and_message(status):
    client = client_with(answer(status, {"error": "invalid_grant", "errorDescription": "Bad credentials"}))
    with pytest.raises(MLCAuthError) as caught:
        client.check_login()
    e = caught.value
    assert (e.endpoint, e.status, e.message) == ("/oauth/token", status, "Bad credentials")
    assert e.details() == f"POST /oauth/token -> HTTP {status}: Bad credentials"


def test_login_server_error_is_not_a_login_failure():
    client = client_with(answer(503, text="Service Unavailable"))
    with pytest.raises(MLCError) as caught:
        client.check_login()
    assert not isinstance(caught.value, MLCAuthError)  # "didn't answer", not "wrong password"
    assert caught.value.details() == "POST /oauth/token -> HTTP 503: Service Unavailable"


def test_login_error_inside_a_200_answer_is_a_login_failure():
    client = client_with(answer(200, {"error": "unauthorized", "errorDescription": "User is disabled"}))
    with pytest.raises(MLCAuthError, match="User is disabled"):
        client.check_login()


def test_login_without_access_token_names_the_fields_but_not_their_values():
    client = client_with(answer(200, {"access_token": TOKEN, "token_type": "Bearer"}))
    with pytest.raises(MLCAuthError) as caught:
        client.check_login()
    assert "access_token, token_type" in caught.value.message and TOKEN not in caught.value.details()


def test_login_created_201_counts_as_success():  # the spec lists 201 next to 200
    client = client_with(answer(201, {"accessToken": TOKEN}))
    client.check_login()
    assert client._token == TOKEN and client.last_status == 201


def test_no_answer_at_all_says_so():
    client = client_with(requests.ConnectionError("Failed to resolve host"))
    with pytest.raises(MLCError) as caught:
        client.check_login()
    assert caught.value.status is None
    assert caught.value.details().startswith("POST /oauth/token -> no HTTP answer: no answer (ConnectionError")


def test_secrets_echoed_by_the_mlc_are_hidden():
    client = client_with(answer(401, {"message": f"No user {USER} with password {PASSWORD}"}))
    with pytest.raises(MLCAuthError) as caught:
        client.check_login()
    assert no_secrets(caught.value.details()) and "***" in caught.value.details()


# ---- Searches ---------------------------------------------------------------------------------

def test_search_forbidden_keeps_status_and_message():
    client = client_with(LOGIN_OK, answer(403, {"message": "Access denied for this API"}))
    with pytest.raises(MLCError) as caught:
        client.search_recordings("USRC17607839")
    assert caught.value.details() == "POST /search/recordings -> HTTP 403: Access denied for this API"


def test_search_created_201_is_a_success():
    client = client_with(LOGIN_OK, answer(201, [{"mlcsongCode": "AB1234"}]))
    assert client.search_recordings("USRC17607839") == [{"mlcsongCode": "AB1234"}]


def test_search_html_page_instead_of_json_is_explained():
    client = client_with(LOGIN_OK, answer(200, text="<html>Maintenance</html>"))
    with pytest.raises(MLCError, match="wasn't JSON: <html>Maintenance"):
        client.search_recordings("USRC17607839")


def test_search_not_found_is_an_empty_list():
    client = client_with(LOGIN_OK, answer(404, text=""))
    assert client.search_recordings("USRC17607839") == []


# ---- Which token The MLC accepts -------------------------------------------------------------

LOGIN_BOTH = answer(200, {"accessToken": TOKEN, "idToken": ID_TOKEN, "tokenType": "Bearer"})
REFUSED = answer(401, {"message": "Unauthorized"})


def sent_auth(client):
    return [sent["headers"]["Authorization"] for sent in client.session.sent if sent["headers"]]


def test_the_id_token_is_sent_first_with_no_wasted_calls():
    # The MLC's search accepts the idToken (checked with mlc-check), so it goes first.
    found = [{"mlcsongCode": "AB1234"}]
    client = client_with(LOGIN_BOTH, answer(200, found))
    assert client.search_recordings("USRC17607839") == found
    assert len(client.session.sent) == 2  # one login, one search
    assert sent_auth(client) == [f"Bearer {ID_TOKEN}"] and client.token_kind == "idToken"


def test_expired_id_token_mid_check_logs_in_again_and_carries_on():
    found = [{"mlcsongCode": "AB1234"}]
    fresh_login = answer(200, {"accessToken": "tok-new", "idToken": "id-new"})
    client = client_with(LOGIN_BOTH, answer(200, found),   # first song: fine
                         REFUSED, fresh_login, answer(200, found),  # second: expired -> log in -> retry
                         answer(200, found))                # third: the new token straight away
    for _ in range(3):
        assert client.search_recordings("USRC17607839") == found
    assert sent_auth(client) == [f"Bearer {ID_TOKEN}", f"Bearer {ID_TOKEN}", "Bearer id-new", "Bearer id-new"]
    assert client.token_kind == "idToken"  # an expired token isn't a reason to switch tokens


def test_refused_id_token_falls_back_to_the_access_token_and_keeps_it():
    found = [{"mlcsongCode": "AB1234"}]
    client = client_with(LOGIN_BOTH, REFUSED, LOGIN_BOTH, REFUSED, answer(200, found),
                         answer(200, found))
    assert client.search_recordings("USRC17607839") == found
    assert client.token_kind == "accessToken"
    assert client.search_recordings("USRC17607839") == found  # next call: accessToken straight away
    assert sent_auth(client) == [f"Bearer {ID_TOKEN}", f"Bearer {ID_TOKEN}", f"Bearer {TOKEN}", f"Bearer {TOKEN}"]


def test_without_an_id_token_a_refused_token_stays_an_error():
    client = client_with(LOGIN_OK, REFUSED, LOGIN_OK, REFUSED)
    with pytest.raises(MLCError) as caught:
        client.search_recordings("USRC17607839")
    assert caught.value.status == 401 and client.token_kind == "accessToken"


# ---- python -m retrack mlc-check ISRC ---------------------------------------------------------

def run_check(*answers, argv=("usrc1-76-07839",)):
    lines = []
    code = mlc_check.main(list(argv), make_client=lambda: client_with(*answers), out=lines.append)
    return code, "\n".join(lines)


def test_mlc_check_success_shows_endpoints_and_statuses_never_secrets():
    code, output = run_check(LOGIN_OK, answer(200, [{"mlcsongCode": "AB1234"}]))
    assert code == 0
    assert "POST /oauth/token" in output and "OK (HTTP 200), got an access token" in output
    assert "Look up ISRC USRC17607839: POST /search/recordings" in output
    assert "1 recording(s) found, MLC song code(s): AB1234" in output
    assert no_secrets(output)


def test_mlc_check_login_refused_says_login_failed_with_the_mlcs_message():
    code, output = run_check(answer(401, {"error": "invalid_grant", "errorDescription": "Bad credentials"}))
    assert code == 1
    assert "POST /oauth/token -> HTTP 401: Bad credentials" in output
    assert "MLC login failed" in output and "/search/recordings" not in output
    assert no_secrets(output)


def test_mlc_check_search_failure_shows_status_and_message():
    code, output = run_check(LOGIN_OK, answer(500, {"message": "Internal error"}))
    assert code == 1 and "POST /search/recordings -> HTTP 500: Internal error" in output


def test_mlc_check_needs_one_isrc():
    assert run_check(argv=())[0] == 2


def test_mlc_check_without_credentials_explains(monkeypatch, capsys):
    monkeypatch.delenv("MLC_USERNAME", raising=False)
    monkeypatch.delenv("MLC_PASSWORD", raising=False)
    assert cli_main(["mlc-check", "USRC17607839"]) == 1
    assert "MLC_USERNAME" in capsys.readouterr().out


# ---- The web app logs the details of a failed MLC call -----------------------------------------

def test_web_log_line_has_status_endpoint_and_message():
    lines = []
    log_mlc_failure(MLCAuthError("Bad credentials", endpoint="/oauth/token", status=401), lines.append)
    log_mlc_failure(MLCError("no answer (ReadTimeout)", endpoint="/search/recordings"), lines.append)
    log_mlc_failure(ValueError("a bug, not The MLC"), lines.append)
    assert lines == ["MLC call failed: POST /oauth/token -> HTTP 401: Bad credentials",
                     "MLC call failed: POST /search/recordings -> no HTTP answer: no answer (ReadTimeout)"]


def test_mlc_check_after_a_401_tries_every_token_and_header_style():
    code, output = run_check(LOGIN_BOTH, REFUSED, LOGIN_BOTH, REFUSED, REFUSED,  # the normal call
                             REFUSED, REFUSED, answer(200, []), REFUSED)        # the four styles
    assert code == 1
    assert "Login answer fields (names only): accessToken, idToken, tokenType" in output
    assert "POST /search/recordings -> HTTP 401: Unauthorized" in output
    lines = [line.split("Authorization: ")[1].split() for line in output.splitlines()
             if "Authorization: " in line and "->" in line]
    assert lines == [["Bearer", "<accessToken>", "->", "HTTP", "401"], ["<accessToken>", "->", "HTTP", "401"],
                     ["Bearer", "<idToken>", "->", "HTTP", "200"], ["<idToken>", "->", "HTTP", "401"]]
    assert no_secrets(output)


@pytest.mark.parametrize("answers,used", [
    ((LOGIN_BOTH, answer(200, [{"mlcsongCode": "AB1234"}])), "idToken"),
    ((LOGIN_BOTH, REFUSED, LOGIN_BOTH, REFUSED, answer(200, [{"mlcsongCode": "AB1234"}])), "accessToken"),
])
def test_mlc_check_says_which_token_worked(answers, used):
    code, output = run_check(*answers)
    assert code == 0 and f"Sent: Authorization: Bearer <{used}>" in output and no_secrets(output)
