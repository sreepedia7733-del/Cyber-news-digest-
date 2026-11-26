"""Run ONCE on your own computer to obtain a refresh token for your existing YouTube channel.

  pip install google-auth-oauthlib
  python -m src.youtube.auth_local client_secret.json

Sign in with the Google account that owns the channel (choose the right channel/brand account if asked).
Copy the printed values into GitHub Secrets: YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN.
"""
import json
import sys

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.force-ssl"]

if __name__ == "__main__":
    secrets = sys.argv[1] if len(sys.argv) > 1 else "client_secret.json"
    flow = InstalledAppFlow.from_client_secrets_file(secrets, SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    info = json.load(open(secrets))
    inst = info.get("installed") or info.get("web")
    print("\nYT_CLIENT_ID     =", inst["client_id"])
    print("YT_CLIENT_SECRET =", inst["client_secret"])
    print("YT_REFRESH_TOKEN =", creds.refresh_token)
