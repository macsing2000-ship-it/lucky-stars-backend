import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import main


def _signed_init_data(bot_token, auth_date):
    fields = {
        "auth_date": str(auth_date),
        "user": json.dumps({"id": 123456789, "first_name": "Test"}, separators=(",", ":")),
    }
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def test_init_data_accepts_valid_signed_payload(monkeypatch):
    token = "test-bot-token"
    monkeypatch.setattr(main, "BOT_TOKEN", token)
    monkeypatch.setattr(main, "INIT_DATA_MAX_AGE_SEC", 3600)
    payload = _signed_init_data(token, int(time.time()) - 30)
    assert main.verify_init_data(payload)["id"] == 123456789


def test_init_data_rejects_future_auth_date(monkeypatch):
    token = "test-bot-token"
    monkeypatch.setattr(main, "BOT_TOKEN", token)
    payload = _signed_init_data(token, int(time.time()) + 120)
    assert main.verify_init_data(payload) is None


def test_init_data_rejects_duplicate_parameters(monkeypatch):
    monkeypatch.setattr(main, "BOT_TOKEN", "test-bot-token")
    payload = f"auth_date={int(time.time())}&auth_date={int(time.time())}&user=%7B%22id%22%3A123%7D&hash={'0' * 64}"
    assert main.verify_init_data(payload) is None
