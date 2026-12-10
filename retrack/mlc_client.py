"""Talks to The MLC's Public Search API.

Spec: https://public-api.themlc.com/api/doc (v1.2.0)

How the lookup works (the API has no "give me the work for this ISRC" call):
  1. POST /search/recordings with the ISRC  -> recording(s), each with an mlcsongCode
  2. POST /works with those song codes      -> full works: writers, publishers, shares

And one more, used by --ai-search when the ISRC leads nowhere:
  3. POST /search/songcode with a title and writer names -> songs that match

Two clients live here:
  - MLCClient:  the real thing. Needs MLC_USERNAME / MLC_PASSWORD (you get these
                after The MLC approves your Public Search API access).
  - MockClient: reads canned JSON from fixtures/ so you can build and test
                without API access.
"""

import json
import os
from pathlib import Path

import requests

BASE_URL = "https://public-api.themlc.com"


# Statuses from POST /oauth/token that mean "your login details are wrong", not "try later".
LOGIN_REFUSED = (400, 401, 403)


class MLCError(Exception):
    """Anything that went wrong talking to The MLC.

    It carries what a person needs to find the cause: which endpoint, the HTTP status
    (None when no answer came back at all) and The MLC's own message. It never holds the
    username, password or token: MLCClient blanks them out before raising.
    """

    def __init__(self, message, endpoint=None, status=None):
        super().__init__(message)
        self.message = message
        self.endpoint = endpoint
        self.status = status

    def details(self):
        """One line for the terminal: 'POST /oauth/token -> HTTP 401: Bad credentials'."""
        if self.endpoint is None:
            return self.message
        status = f"HTTP {self.status}" if self.status is not None else "no HTTP answer"
        return f"POST {self.endpoint} -> {status}: {self.message}"


class MLCAuthError(MLCError):
    """The MLC refused our login (or there are no login details). Retrying won't help;
    the credentials in .env need fixing."""


def error_message(resp):
    """The MLC's own words from an error answer. The spec gives no error shape for
    non-200 answers, so try the usual JSON fields, then fall back to the raw text."""
    try:
        data = resp.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        for key in ("errorDescription", "error_description", "message", "error", "detail", "title"):
            if data.get(key):
                return str(data[key])[:300]
    text = (resp.text or "").strip()
    return text[:300] if text else "(empty answer)"


def split_name(full_name):
    """'Jide Okafor' -> ('Jide', 'Okafor'). The last word is the last name.

    One-word names ('Cher') become a last name with no first name.
    """
    parts = full_name.split()
    if not parts:
        return "", ""
    return " ".join(parts[:-1]), parts[-1]


def search_writers(names):
    """Plain names -> the spec's SearchWriter objects for POST /search/songcode."""
    writers = []
    for name in names:
        first, last = split_name(name)
        if last:
            writers.append({"writerFirstName": first, "writerLastName": last})
    return writers


class MLCClient:
    def __init__(self, username=None, password=None, base_url=BASE_URL, timeout=20):
        self.username = username or os.environ.get("MLC_USERNAME")
        self.password = password or os.environ.get("MLC_PASSWORD")
        if not self.username or not self.password:
            raise MLCAuthError(
                "Missing MLC credentials. Set MLC_USERNAME and MLC_PASSWORD "
                "(see .env.example), or run with --mock."
            )
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self._token = None       # the token we send: the accessToken, or the idToken (see _post)
        self._access_token = None
        self._id_token = None
        # Which token we send. The MLC's search accepts the idToken (checked with mlc-check,
        # Dec 2026; the login answer is AWS Cognito-shaped). The accessToken is the fallback.
        self.token_kind = "idToken"
        self.login_fields = []   # field names (never values) of the last login answer, for mlc-check
        self.last_status = None  # HTTP status of the last call, or None if nothing came back

    def _hide_secrets(self, text):
        """Blank out the username, password and token, in case an answer echoes them."""
        for secret in (self.username, self.password, self._token, self._access_token, self._id_token):
            if secret:
                text = text.replace(secret, "***")
        return text

    def _send(self, path, body, headers=None):
        """One POST. A network failure (timeout, no connection) becomes an MLCError too."""
        self.last_status = None
        try:
            resp = self.session.post(f"{self.base_url}{path}", json=body, headers=headers,
                                     timeout=self.timeout)
            self.last_status = resp.status_code  # for `mlc-check`, which shows it
            return resp
        except requests.RequestException as e:
            raise MLCError(self._hide_secrets(f"no answer ({type(e).__name__}: {e})"[:300]),
                           endpoint=path) from None

    def _fail(self, path, resp, error_class=MLCError):
        return error_class(self._hide_secrets(error_message(resp)), endpoint=path,
                           status=resp.status_code)

    def _json(self, path, resp):
        try:
            return resp.json()
        except ValueError:  # e.g. an HTML error page with status 200
            text = self._hide_secrets((resp.text or "").strip()[:200])
            raise MLCError(f"the answer wasn't JSON: {text or '(empty answer)'}", endpoint=path,
                           status=resp.status_code) from None

    def _login(self):
        path = "/oauth/token"
        # Spec (AuthRequest): {"username", "password", "refreshToken"}; we send the first two.
        resp = self._send(path, {"username": self.username, "password": self.password})
        if resp.status_code in LOGIN_REFUSED:
            raise self._fail(path, resp, MLCAuthError)
        if not 200 <= resp.status_code < 300:  # 5xx and the like: The MLC's side, try later
            raise self._fail(path, resp)
        # Spec (AuthRespoonse, sic): accessToken, error, errorDescription, expiresIn, ...
        data = self._json(path, resp)
        if not isinstance(data, dict):
            raise MLCError("the login answer wasn't a JSON object", endpoint=path, status=resp.status_code)
        if data.get("error"):
            message = data.get("errorDescription") or data["error"]
            raise MLCAuthError(self._hide_secrets(str(message)[:300]), endpoint=path, status=resp.status_code)
        if not data.get("accessToken"):
            # Name the fields we did get (never their values) so a renamed field shows up.
            raise MLCAuthError(f"no accessToken in the answer (fields: {', '.join(sorted(data)) or 'none'})",
                               endpoint=path, status=resp.status_code)
        self.login_fields = sorted(data)
        self._access_token = data["accessToken"]
        self._id_token = data.get("idToken")
        if not self._id_token:  # no idToken in the answer: the accessToken is all we have
            self.token_kind = "accessToken"
        self._token = self._id_token if self.token_kind == "idToken" else self._access_token

    def _post(self, path, body):
        if self._token is None:
            self._login()
        resp = self._send(path, body, {"Authorization": f"Bearer {self._token}"})
        if resp.status_code == 401:  # token expired -> log in again once
            self._login()
            resp = self._send(path, body, {"Authorization": f"Bearer {self._token}"})
        if resp.status_code == 401 and self.token_kind == "idToken":
            # A fresh idToken was refused too. The spec doesn't say which token to send, so
            # in case The MLC changes, try the accessToken, and keep using it if it works.
            self.token_kind, self._token = "accessToken", self._access_token
            resp = self._send(path, body, {"Authorization": f"Bearer {self._token}"})
        if resp.status_code == 404:
            return []
        # The spec lists 200 and 201 for every search; only 200 has a body schema, but
        # any 2xx is a success, not an error.
        if not 200 <= resp.status_code < 300:
            raise self._fail(path, resp)
        try:
            return resp.json() or []
        except ValueError:
            pass
        if not (resp.text or "").strip():
            return []  # an empty 2xx answer: nothing found
        return self._json(path, resp)  # not JSON: this raises an MLCError saying what came back

    def check_login(self):
        """Log in and nothing else (for `python -m retrack mlc-check`)."""
        self._login()

    def try_auth_styles(self, path, body):
        """For mlc-check, after a 401: which token and header style does The MLC accept?

        Sends the same request with each token, with and without "Bearer ". Returns
        [(label, outcome)], where label names the style ("Bearer <idToken>"), never the token.
        """
        results = []
        for kind, token in (("accessToken", self._access_token), ("idToken", self._id_token)):
            for prefix in ("Bearer ", ""):
                label = f"{prefix}<{kind}>"
                if not token:
                    results.append((label, "not in the login answer"))
                    continue
                try:
                    resp = self._send(path, body, {"Authorization": prefix + token})
                    results.append((label, f"HTTP {resp.status_code}"))
                except MLCError as e:
                    results.append((label, e.details()))
        return results

    def search_recordings(self, isrc):
        return self._post("/search/recordings", {"isrc": isrc})

    def get_works(self, song_codes):
        if not song_codes:
            return []
        # Note the spec's lowercase "s": mlcsongCode
        return self._post("/works", [{"mlcsongCode": code} for code in song_codes])

    def search_songcode(self, title, writers=()):
        """Find songs by title and writer names (no ISRC needed).

        Returns a list of {"mlcSongCode", "workTitle", "iswc", "writers": [...]}.
        Note the spelling differs from /works: here it's mlcSongCode (capital S)
        and workTitle, not primaryTitle.
        """
        return self._post("/search/songcode", {"title": title, "writers": search_writers(writers)})


class MockClient:
    """Fake MLC using fixtures/mlc_mock.json. Same methods as MLCClient."""

    def __init__(self, fixture_path=None):
        path = Path(fixture_path or Path(__file__).parent.parent / "fixtures" / "mlc_mock.json")
        data = json.loads(path.read_text())
        self.recordings = data["recordings"]  # isrc -> list of recordings
        self.works = data["works"]  # song code -> work
        self.songs = data.get("songcode_search", [])  # what /search/songcode can find

    def search_recordings(self, isrc):
        return self.recordings.get(isrc, [])

    def get_works(self, song_codes):
        return [self.works[c] for c in song_codes if c in self.works]

    def search_songcode(self, title, writers=()):
        """Pretend search: the title must match exactly (ignoring case and
        punctuation), and if writers are given, one last name must match too.

        That's stricter than a person would be, on purpose: it means "The Blue
        Hour" isn't found by searching "Blue Hour", so the mock shows why
        trying variants of the title helps.
        """
        from .checker import normalize_name  # local import avoids a circular import

        wanted_last = {normalize_name(split_name(w)[1]) for w in writers} - {""}
        found = []
        for song in self.songs:
            if normalize_name(song["workTitle"]) != normalize_name(title):
                continue
            their_last = {normalize_name(w.get("writerLastName") or "") for w in song.get("writers") or []}
            if wanted_last and not wanted_last & their_last:
                continue
            found.append(song)
        return found
