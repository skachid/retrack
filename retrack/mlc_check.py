"""`python -m retrack mlc-check ISRC`: is our MLC API access working?

It does two things only, and says what happened at each:
  1. logs in       (POST /oauth/token)
  2. looks up ISRC (POST /search/recordings)

For each it prints the endpoint, the HTTP status and, on failure, The MLC's own
message. It never prints the username, password or token.
"""

import sys

from .mlc_client import MLCAuthError, MLCClient, MLCError

LOGIN = "/oauth/token"
SEARCH = "/search/recordings"


def main(argv, make_client=MLCClient, out=print):
    if len(argv) != 1 or argv[0].startswith("-"):
        out("Usage: python -m retrack mlc-check ISRC   (for example USRC17607839)")
        return 2
    isrc = argv[0].strip().upper().replace("-", "")

    try:
        client = make_client()
    except MLCError as e:  # no MLC_USERNAME / MLC_PASSWORD
        out(f"Error: {e}")
        return 1
    out("Using MLC_USERNAME and MLC_PASSWORD from the environment or .env (not shown).")

    out(f"1. Log in: POST {LOGIN}")
    try:
        client.check_login()
    except MLCError as e:
        out(f"   {e.details()}")
        if isinstance(e, MLCAuthError):
            out("   MLC login failed: The MLC turned down these login details. "
                "Check MLC_USERNAME and MLC_PASSWORD (see docs/SETUP.md).")
        else:
            out("   The MLC didn't answer the login properly; this isn't about your login details.")
        return 1
    out(f"   OK (HTTP {client.last_status}), got an access token (not shown).")
    out(f"   Login answer fields (names only): {', '.join(client.login_fields) or 'none'}")

    out(f"2. Look up ISRC {isrc}: POST {SEARCH}")
    try:
        recordings = client.search_recordings(isrc)
    except MLCError as e:
        out(f"   {e.details()}")
        if e.status == 401:
            out("   The login worked but the token was refused. Trying each token and header style:")
            for label, outcome in client.try_auth_styles(SEARCH, {"isrc": isrc}):
                out(f"     Authorization: {label:<22} -> {outcome}")
        return 1
    codes = sorted({r.get("mlcsongCode") for r in recordings if isinstance(r, dict)} - {None})
    out(f"   OK (HTTP {client.last_status}), {len(recordings)} recording(s) found"
        + (f", MLC song code(s): {', '.join(codes)}" if codes else "") + ".")
    out(f"   Sent: Authorization: Bearer <{client.token_kind}>")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
