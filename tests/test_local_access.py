import logging

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import app_control
from app.services.private_logging import PrivateLogFormatter


LOCAL = "http://127.0.0.1:8765"
CLIENT = TestClient(app, base_url=LOCAL, client=("127.0.0.1", 51000))


@pytest.mark.parametrize("origin", [None, LOCAL, "chrome-extension://" + "a" * 32])
def test_local_clients_can_check_health_without_caching_control_data(origin):
    headers = {"Origin": origin} if origin else {}
    response = CLIENT.get("/api/health", headers=headers)
    assert response.status_code == 200
    assert response.headers["X-StreamDock-App"] == "1"
    assert response.headers["Cache-Control"].startswith("no-store")
    assert app_control.CONTROL_TOKEN_RESPONSE_HEADER in response.headers


@pytest.mark.parametrize("headers", [
    {"Host": "site.example:8765"}, {"Host": "localhost:9999"}, {"Origin": "https://site.example"},
    {"Origin": "http://localhost:9000"}, {"Origin": "null"},
    {"Origin": "chrome-extension://invalid"}, {"Sec-Fetch-Site": "cross-site"},
])
def test_foreign_page_cannot_submit_local_operations(headers, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Запрос не должен попасть в диспетчер задач")

    monkeypatch.setattr("app.api.tasks.task_manager.cancel", forbidden)
    response = CLIENT.post("/api/tasks/unused-id/cancel", headers=headers)
    assert response.status_code == 403
    assert app_control.CONTROL_TOKEN_RESPONSE_HEADER not in response.headers


def test_service_header_is_not_sent_to_an_unrelated_origin():
    response = CLIENT.get("/api/health", headers={"Origin": "https://site.example"})
    assert response.status_code == 403 and app_control.CONTROL_TOKEN_RESPONSE_HEADER not in response.headers


@pytest.mark.parametrize(("path", "body"), [
    ("/api/extension/download", {
        "stream_url": "invalid-private-url", "request_headers": {"private-key": ["private-value"]},
    }),
    ("/api/tasks/video", {"url": "https://youtu.be/abcdefghijk?token=private-value",
                          "height": 720, "start_seconds": 1}),
])
def test_validation_error_does_not_repeat_input_or_access_data(path, body):
    response = CLIENT.post(path, json=body, headers={"X-StreamDock-Extension": "1"})
    assert response.status_code == 422
    assert "private-" not in response.text
    assert all(set(error) == {"type", "loc", "msg"} for error in response.json()["detail"])


def test_log_masks_headers_and_urls_in_messages_and_exceptions():
    try:
        raise ValueError("https://media.example/path?sig=private-url\nCookie: sid=private-cookie")
    except ValueError as exc:
        record = logging.LogRecord(
            "streamdock", logging.ERROR, __file__, 1,
            "Сетевая ошибка %s\nAuthorization: Bearer private-token\nX-StreamDock-Token: private-control",
            ("signature=private-signature",), (type(exc), exc, exc.__traceback__),
        )
    text = PrivateLogFormatter().format(record)
    assert "private-" not in text and "media.example" not in text
    assert "Сетевая ошибка" in text and "ValueError" in text
