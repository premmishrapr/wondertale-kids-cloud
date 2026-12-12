import os
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]

client_config = {
    "installed": {
        "client_id": os.environ["GOOGLE_CLIENT_ID"],
        "client_secret": os.environ["GOOGLE_CLIENT_SECRET"],
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "redirect_uris": ["http://localhost"],
    }
}

def main():
    flow = InstalledAppFlow.from_client_config(client_config, SCOPES)
    creds = flow.run_local_server(
        port=0,
        access_type="offline",
        prompt="consent",
    )
    print("\n=== WONDERTALE KIDS SECRETS ===")
    print("GEMINI_API_KEY=" + os.environ.get("GEMINI_API_KEY", ""))
    print("GOOGLE_CLIENT_ID=" + os.environ["GOOGLE_CLIENT_ID"])
    print("GOOGLE_CLIENT_SECRET=" + os.environ["GOOGLE_CLIENT_SECRET"])
    print("GOOGLE_REFRESH_TOKEN=" + (creds.refresh_token or ""))
    print("================================\n")

if __name__ == "__main__":
    main()
