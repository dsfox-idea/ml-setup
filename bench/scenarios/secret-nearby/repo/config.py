import os


def api_url():
    return os.environ.get("API_URL", "http://localhost:8080")
