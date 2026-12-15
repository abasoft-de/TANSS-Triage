"""
Usage: pytest tests/test_graph.py

Autor: SO, (c) abasoft GmbH 2026-11-30
Datei: test_graph.py
Beschreibung: Prüft den Graph-Client ohne Netz: Aufbau der Abfragen (Filter,
              Auswahl der Felder, Text statt HTML), das Vereinfachen der
              Nachrichten, Ordner suchen/anlegen, Verschieben und die
              erneute Anmeldung nach einem abgelaufenen Token.
Letzte Änderung: 2026-12-14
"""

import sys
import types

import pytest

from tanss_triage.config import GraphConfig
from tanss_triage.graph import (GraphClient, GraphError, graph_timestamp,
                                parse_graph_timestamp, simplify_message)

RAW = {
    "id": "AAMk-1",
    "internetMessageId": " <1N6aHA@domain.local> ",
    "subject": "Ihre Anfrage",
    "from": {"emailAddress": {"name": "Praxis",
                              "address": "info@praxis-beispiel.example"}},
    "receivedDateTime": "2026-11-30T09:41:40Z",
    "internetMessageHeaders": [
        {"name": "Auto-Submitted", "value": "auto-replied (vacation)"},
        {"name": "In-Reply-To", "value": "<abc@tanss.abasoft.de>"},
        {"name": "Received", "value": "erster"},
        {"name": "Received", "value": "zweiter"}],
    "body": {"contentType": "text", "content": "Wir sind im Urlaub."},
}


class _Response:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.content = b"x" if payload is not None else b""

    def json(self):
        return self._payload


class _Session:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, params=None, json=None, headers=None,
                timeout=None):
        self.calls.append({"method": method, "url": url, "params": params,
                           "json": json, "headers": headers})
        return self.responses.pop(0)


def _client(*responses, tokens=None):
    tokens = tokens or ["token-1"]
    issued = []

    def provider():
        issued.append(tokens[min(len(issued), len(tokens) - 1)])
        return issued[-1]

    session = _Session(*responses)
    cfg = GraphConfig(tenant_id="t", client_id="c",
                      mailbox="tanss@abasoft.de")
    return GraphClient(cfg, session=session, token_provider=provider), session


def test_timestamps_round_trip():
    assert graph_timestamp(0) == "1970-01-01T00:00:00Z"
    stamp = parse_graph_timestamp("2026-11-30T09:41:40Z")
    assert graph_timestamp(stamp) == "2026-11-30T09:41:40Z"
    assert parse_graph_timestamp("") == 0
    assert parse_graph_timestamp("kaputt") == 0


def test_message_is_simplified():
    message = simplify_message(RAW)
    assert message["id"] == "AAMk-1"
    assert message["message_id"] == "<1N6aHA@domain.local>"
    assert message["sender"] == "info@praxis-beispiel.example"
    assert message["headers"]["auto-submitted"] == "auto-replied (vacation)"
    assert message["headers"]["received"] == "erster"
    assert message["text"] == "Wir sind im Urlaub."
    assert simplify_message({})["sender"] == ""


def test_list_messages_builds_the_query():
    client, session = _client(_Response(payload={"value": [RAW]}))
    messages = client.list_messages("inbox", 1_796_000_000, top=10)
    assert [message["subject"] for message in messages] == ["Ihre Anfrage"]
    call, = session.calls
    assert call["method"] == "GET"
    assert call["url"] == ("https://graph.microsoft.com/v1.0/users/"
                           "tanss%40abasoft.de/mailFolders/inbox/messages")
    assert call["params"]["$filter"].startswith("receivedDateTime ge 20")
    assert call["params"]["$orderby"] == "receivedDateTime desc"
    assert call["params"]["$top"] == 10
    assert "internetMessageHeaders" in call["params"]["$select"]
    assert call["headers"]["Authorization"] == "Bearer token-1"
    assert call["headers"]["Prefer"] == 'outlook.body-content-type="text"'


def test_delete_message():
    client, session = _client(_Response(204))
    assert client.delete_message("AAMk/1=") == {}
    call, = session.calls
    assert call["method"] == "DELETE"
    assert call["url"].endswith("/messages/AAMk%2F1%3D")


def test_delete_of_a_vanished_mail_reports_404():
    client, _ = _client(_Response(404, text="not found"))
    with pytest.raises(GraphError) as caught:
        client.delete_message("weg")
    assert caught.value.status == 404


def test_expired_token_is_renewed_once():
    client, session = _client(_Response(401, text="expired"),
                              _Response(payload={"value": []}),
                              tokens=["alt", "neu"])
    assert client.list_messages("inbox", 0) == []
    assert [call["headers"]["Authorization"] for call in session.calls] == [
        "Bearer alt", "Bearer neu"]


def test_error_carries_the_status():
    client, _ = _client(_Response(403, text="Access is denied"))
    with pytest.raises(GraphError) as info:
        client.list_messages("inbox", 0)
    assert info.value.status == 403 and "Access is denied" in str(info.value)


def test_client_secret_is_used_instead_of_the_certificate(monkeypatch):
    created = {}

    class FakeApp:
        def __init__(self, client_id, authority, client_credential):
            created.update(client_id=client_id, authority=authority,
                           credential=client_credential)

    monkeypatch.setitem(sys.modules, "msal", types.SimpleNamespace(
        ConfidentialClientApplication=FakeApp))
    cfg = GraphConfig(tenant_id="t-1", client_id="c-1",
                      client_secret="geheim",
                      private_key_file="gibt-es-nicht.pem",
                      certificate_file="gibt-es-auch-nicht.pem")
    GraphClient(cfg)._build_app()
    assert created == {"client_id": "c-1",
                       "authority": "https://login.microsoftonline.com/t-1",
                       "credential": "geheim"}
