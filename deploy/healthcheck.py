"""Docker health check: the web UI answers. The bot needs none: the container ends with it."""
import os
import sys
import urllib.request

if os.getenv("WEBUI", "1") != "1":
    sys.exit(0)
try:
    urllib.request.urlopen("http://127.0.0.1:5000/api/auth/status", timeout=8).close()
except Exception as err:
    print(f"The web UI does not answer: {err}")
    sys.exit(1)
