import httpx
import pytest

from radar.http import parse_retry_after, request_with_retry


def fake_client(answers):
    """A client whose server returns `answers` in order: a status code or an exception."""
    requests = []

    def handler(request):
        requests.append(request)
        answer = answers[len(requests) - 1]
        if isinstance(answer, Exception):
            raise answer
        status, headers = answer if isinstance(answer, tuple) else (answer, {})
        return httpx.Response(status, headers=headers)

    return httpx.Client(transport=httpx.MockTransport(handler)), requests


def test_retries_429_and_5xx_with_growing_waits():
    client, requests = fake_client([429, 500, 200])
    waits = []
    response = request_with_retry(client, "GET", "https://example.test/x", sleep=waits.append)
    assert response.status_code == 200
    assert len(requests) == 3
    assert waits == [1.0, 2.0]


def test_gives_up_after_max_retries_and_returns_last_response():
    client, requests = fake_client([503, 503, 503, 503])
    waits = []
    response = request_with_retry(
        client, "GET", "https://example.test/x", max_retries=3, sleep=waits.append
    )
    assert response.status_code == 503
    assert len(requests) == 4  # first try + 3 retries
    assert waits == [1.0, 2.0, 4.0]


def test_other_errors_are_not_retried():
    client, requests = fake_client([404])
    response = request_with_retry(client, "GET", "https://example.test/x", sleep=lambda s: None)
    assert response.status_code == 404
    assert len(requests) == 1


def test_retry_after_header_is_followed():
    client, _ = fake_client([(429, {"Retry-After": "3"}), 200])
    waits = []
    request_with_retry(client, "GET", "https://example.test/x", sleep=waits.append)
    assert waits == [4.0]  # 3 s asked + 1 s margin


def test_network_errors_are_retried_then_raised():
    error = httpx.ConnectError("connection refused")
    client, requests = fake_client([error, error, error])
    with pytest.raises(httpx.ConnectError):
        request_with_retry(
            client, "GET", "https://example.test/x", max_retries=2, sleep=lambda s: None
        )
    assert len(requests) == 3


def test_parse_retry_after():
    assert parse_retry_after("5") == 5.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("not a date") is None
