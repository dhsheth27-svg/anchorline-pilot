"""Renew the Gmail sign-in (testing-mode tokens last 7 days).

  python scripts/google_signin.py open     # opens Google's sign-in page
  python scripts/google_signin.py finish   # after sign-in: copy the address bar, then run this

`finish` reads the code from the clipboard, swaps it for a refresh token, saves it to .env and Vercel,
redeploys, and checks Gmail works. Nothing secret is printed.
"""
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / ".env"
REDIRECT = "http://localhost:3000/api/outreach/google/callback"  # registered on the reused Google client
SCOPES = "https://www.googleapis.com/auth/gmail.send https://www.googleapis.com/auth/gmail.readonly"
v = dotenv_values(ENV)

if sys.argv[1:] == ["open"]:
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(dict(
        client_id=v["GOOGLE_CLIENT_ID"], redirect_uri=REDIRECT, response_type="code", scope=SCOPES,
        access_type="offline", prompt="consent", login_hint=v["GMAIL_ADDRESS"]))
    subprocess.run(["open", url])
    print("Sign-in page opened in your browser.")
elif sys.argv[1:] == ["finish"]:
    pasted = subprocess.run(["pbpaste"], capture_output=True, text=True).stdout.strip()
    code = (parse_qs(urlparse(pasted).query).get("code") or [None])[0]
    if not code:
        sys.exit("No sign-in code on the clipboard. Copy the full address bar (Cmd+L, Cmd+C) and run again.")
    r = httpx.post("https://oauth2.googleapis.com/token", data=dict(
        code=code, client_id=v["GOOGLE_CLIENT_ID"], client_secret=v["GOOGLE_CLIENT_SECRET"],
        redirect_uri=REDIRECT, grant_type="authorization_code"))
    if r.status_code != 200 or "refresh_token" not in r.json():
        sys.exit(f"Google refused the code ({r.json().get('error', r.status_code)}). Run 'open' again; codes expire in minutes.")
    tok = r.json()["refresh_token"]
    ENV.write_text(re.sub(r"(?m)^GOOGLE_REFRESH_TOKEN=.*$", f"GOOGLE_REFRESH_TOKEN={tok}", ENV.read_text()))
    subprocess.run(["pbcopy"], input="", text=True)  # wipe the code from the clipboard
    vc = str(Path.home() / ".local/bin/vercel")
    ok = subprocess.run([vc, "env", "add", "GOOGLE_REFRESH_TOKEN", "production", "--force"], input=tok, text=True,
                        capture_output=True, cwd=ROOT).returncode == 0
    print("Saved to .env; Vercel:", "updated" if ok else "FAILED")
    if ok:
        print("Redeploying...")
        subprocess.run([vc, "deploy", "--prod", "--yes"], capture_output=True, cwd=ROOT)
    sys.path.insert(0, str(ROOT))
    from anchorline.config import Settings
    from anchorline.emailer import Gmail
    s = Settings.from_env()
    s = s.model_copy(update={"google_refresh_token": tok})
    Gmail(s).alias_message_ids()
    print("Gmail check: OK. Sign-in renewed (valid 7 days).")
else:
    sys.exit(__doc__)
