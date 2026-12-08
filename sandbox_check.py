"""Read-only connectivity check. Run explicitly on the Render test service."""
import os
import sys
import requests

def main():
    if os.getenv("INFAKT_HOST") != "api.sandbox-infakt.pl":
        print("SANDBOX CHECK FAILED: INFAKT_HOST must be api.sandbox-infakt.pl")
        return 1
    key = os.getenv("INFAKT_API_KEY")
    if not key:
        print("SANDBOX CHECK FAILED: missing INFAKT_API_KEY")
        return 1
    try:
        response = requests.get(
            "https://api.sandbox-infakt.pl/api/v3/invoices.json",
            headers={"X-inFakt-ApiKey": key, "Accept": "application/json"},
            params={"limit": 1}, timeout=15, allow_redirects=False)
        if response.status_code != 200:
            print("SANDBOX CHECK FAILED: HTTP", response.status_code)
            return 1
        data = response.json()
        if not isinstance(data, (dict, list)):
            print("SANDBOX CHECK FAILED: unexpected response format")
            return 1
        print("SANDBOX API OK: HTTP 200; read-only request, no documents created")
        return 0
    except (requests.RequestException, ValueError):
        print("SANDBOX CHECK FAILED: network or JSON error")
        return 1

if __name__ == "__main__":
    sys.exit(main())
