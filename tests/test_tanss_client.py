"""
Usage: pytest tests/test_tanss_client.py

Autor: SO, (c) abasoft GmbH 2026-09-15
Datei: test_tanss_client.py
Beschreibung: Prüft den Login des REST-Clients: Erkennung des
              /backend-Präfixes, sofortiger Abbruch bei falschen
              Zugangsdaten und Re-Login bei abgelaufenem Token.
Letzte Änderung: 2026-11-30
"""

import pytest

from tanss_triage.tanss_client import (TanssApiError, TanssClient,
                                       apply_ticket_update)


class _FakeResponse:
    def __init__(self, status_code, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text or str(payload)
        self.content = b"x"

    def json(self):
        return self._payload


LOGIN_OK = _FakeResponse(200, {"content": {"apiKey": "Bearer abc",
                                           "employeeId": 1}})
LOGIN_BAD_REQUEST = _FakeResponse(400, text='{"message":"Bad request"}')
LOGIN_DENIED = _FakeResponse(
    403, {"meta": {"text": "Unsuccessful login attempt"}})


class _FakeSession:
    """Beantwortet Requests anhand einer URL->Antwort-Tabelle."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(("POST", url))
        return self.routes[url]

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        self.kwargs = kwargs
        return self.routes[url]


def _client(routes):
    client = TanssClient("https://tanss.example.de", "api", "pw")
    client._session = _FakeSession(routes)
    return client


def test_login_falls_back_to_backend_prefix():
    client = _client({
        "https://tanss.example.de/api/v1/login": LOGIN_BAD_REQUEST,
        "https://tanss.example.de/backend/api/v1/login": LOGIN_OK,
    })
    client._login()
    assert client.base_url == "https://tanss.example.de/backend"
    assert client._api_key == "Bearer abc"


def test_login_direct_path_wins():
    client = _client({"https://tanss.example.de/api/v1/login": LOGIN_OK})
    client._login()
    assert client.base_url == "https://tanss.example.de"


def test_wrong_credentials_stop_probing():
    session_routes = {
        "https://tanss.example.de/api/v1/login": LOGIN_DENIED,
        # /backend darf gar nicht mehr probiert werden
    }
    client = _client(session_routes)
    with pytest.raises(TanssApiError) as error:
        client._login()
    assert error.value.status == 403
    assert client._session.calls == [
        ("POST", "https://tanss.example.de/api/v1/login")]


def test_backend_url_is_not_doubled():
    client = TanssClient("https://tanss.example.de/backend", "api", "pw")
    client._session = _FakeSession({
        "https://tanss.example.de/backend/api/v1/login": LOGIN_BAD_REQUEST,
    })
    with pytest.raises(TanssApiError):
        client._login()
    assert client._session.calls == [
        ("POST", "https://tanss.example.de/backend/api/v1/login")]



# -- Zusammenführen, Leistungen, tolerantes Update ---------------------------

def _logged_in(routes):
    client = _client(routes)
    client._api_key = "Bearer abc"
    client.employee_id = 10468
    return client


def test_merge_uses_source_and_destination_in_the_path():
    url = "https://tanss.example.de/api/v1/tickets/5002/merge/5000"
    client = _logged_in({url: _FakeResponse(202, {"content": {"id": 5000}})})
    assert client.merge_tickets(5002, 5000) == {"id": 5000}
    assert client._session.calls == [("PUT", url)]


def test_create_support_posts_to_supports():
    url = "https://tanss.example.de/api/v1/supports"
    client = _logged_in({url: _FakeResponse(201, {"content": {"id": 9}})})
    assert client.create_support({"ticketId": 1}) == {"id": 9}
    assert client._session.calls == [("POST", url)]


def test_upload_sends_one_internal_file_as_multipart():
    url = "https://tanss.example.de/api/v1/tickets/5010/upload"
    client = _logged_in({url: _FakeResponse(200, {"content": {"files": [
        {"name": "SystemReport.xml", "status": "OK"}]}})})
    client.upload_document(5010, "SystemReport.xml", b"<Root/>",
                           content_type="application/octet-stream",
                           description="entpackt")
    kwargs = client._session.kwargs
    assert kwargs["files"] == [("files", ("SystemReport.xml", b"<Root/>",
                                          "application/octet-stream"))]
    assert kwargs["data"] == {"descriptions": "entpackt", "internal": "true"}
    assert kwargs["json"] is None


def test_upload_rejected_per_file_raises():
    url = "https://tanss.example.de/api/v1/tickets/5010/upload"
    client = _logged_in({url: _FakeResponse(200, {"content": {"files": [
        {"name": "a.xml", "status": "TOO_BIG"}]}})})
    with pytest.raises(TanssApiError, match="TOO_BIG"):
        client.upload_document(5010, "a.xml", b"x")


def test_employee_id_is_known_after_login():
    client = _client({"https://tanss.example.de/api/v1/login": LOGIN_OK})
    assert client.employee_id is None
    assert client.current_employee_id() == 1


class _UpdateClient:
    def __init__(self, fresh, error):
        self.fresh = fresh
        self.error = error

    def update_ticket(self, ticket_id, update):
        raise self.error

    def get_ticket(self, ticket_id):
        return self.fresh


def test_update_with_false_error_counts_as_done():
    error = TanssApiError("PUT -> HTTP 400", status=400)
    client = _UpdateClient({"title": "Neu", "statusId": 1000}, error)
    apply_ticket_update(client, 1, {"title": "Neu ", "statusId": 1000})


def test_update_that_did_not_arrive_raises():
    error = TanssApiError("PUT -> HTTP 400", status=400)
    client = _UpdateClient({"title": "Alt", "statusId": 1}, error)
    with pytest.raises(TanssApiError):
        apply_ticket_update(client, 1, {"title": "Neu"})
    with pytest.raises(TanssApiError):
        apply_ticket_update(client, 1, {"title": "Alt", "statusId": 1000})
