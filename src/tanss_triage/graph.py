"""
Usage: from tanss_triage.graph import GraphClient

Autor: SO, (c) abasoft GmbH 2026-11-30
Datei: graph.py
Beschreibung: Schlanker Client für Microsoft Graph - nur das, was die
              Schleifen-Wache braucht: die neuesten Mails eines Ordners
              lesen, einen Ordner finden bzw. anlegen und eine Mail
              verschieben. Angemeldet wird als Anwendung
              (Client-Credentials) mit Zertifikat statt Client-Secret: der
              private Schlüssel liegt als PEM-Datei auf dem Server, das
              Zertifikat (öffentlicher Teil) ist in der App-Registrierung
              hinterlegt. Die Anwendung braucht das Recht Mail.ReadWrite
              und sollte in Exchange Online auf das eine Postfach
              beschränkt sein (siehe README).
Letzte Änderung: 2026-11-30
"""

import logging
import time
from urllib.parse import quote

import requests

LOG = logging.getLogger("tanss_triage.graph")

GRAPH_URL = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = ["https://graph.microsoft.com/.default"]
AUTHORITY = "https://login.microsoftonline.com/%s"

MESSAGE_FIELDS = ("id,internetMessageId,subject,from,receivedDateTime,"
                  "internetMessageHeaders,body")


class GraphError(RuntimeError):
    """Anmeldung oder Aufruf bei Microsoft Graph ist gescheitert."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def certificate_thumbprint(certificate_pem):
    """SHA-1-Fingerabdruck eines PEM-Zertifikats als Hex-Text.

    Unter diesem Fingerabdruck führt die App-Registrierung das
    hochgeladene Zertifikat; er gehört in den Kopf der Anmelde-Zusicherung.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    certificate = x509.load_pem_x509_certificate(certificate_pem)
    return certificate.fingerprint(hashes.SHA1()).hex().upper()


def graph_timestamp(timestamp):
    """Unix-Zeit als UTC-Zeitpunkt, wie ihn ein $filter erwartet."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(timestamp)))


def parse_graph_timestamp(text):
    """UTC-Zeitpunkt aus Graph ("2026-11-30T09:41:40Z") als Unix-Zeit."""
    import calendar
    try:
        return calendar.timegm(time.strptime((text or "")[:19],
                                             "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0


def simplify_message(raw):
    """Bringt eine Graph-Nachricht auf das, was die Wache braucht."""
    headers = {}
    for header in raw.get("internetMessageHeaders") or []:
        name = (header.get("name") or "").lower()
        if name and name not in headers:
            headers[name] = (header.get("value") or "").strip()
    sender = ((raw.get("from") or {}).get("emailAddress") or {}).get(
        "address") or ""
    return {
        "id": raw.get("id") or "",
        "message_id": (raw.get("internetMessageId") or "").strip(),
        "subject": raw.get("subject") or "",
        "sender": sender,
        "received": parse_graph_timestamp(raw.get("receivedDateTime")),
        "headers": headers,
        "text": (raw.get("body") or {}).get("content") or "",
    }


class GraphClient:
    """Zugriff auf genau ein Postfach."""

    def __init__(self, graph_cfg, session=None, token_provider=None):
        self.cfg = graph_cfg
        self._session = session or requests.Session()
        # Im Test austauschbar; sonst holt msal das Token (und hält es bis
        # kurz vor Ablauf vor).
        self._token_provider = token_provider
        self._app = None

    # -- Anmeldung

    def _build_app(self):
        try:
            import msal
        except ImportError as error:
            raise GraphError("Das Paket msal fehlt - \"pip install .\" im "
                             "Projektverzeichnis holt es nach.") from error
        try:
            with open(self.cfg.private_key_file, "rb") as handle:
                private_key = handle.read().decode("ascii")
            with open(self.cfg.certificate_file, "rb") as handle:
                thumbprint = certificate_thumbprint(handle.read())
        except (OSError, ValueError) as error:
            raise GraphError("Schlüssel oder Zertifikat für Graph nicht "
                             "lesbar: %s" % error) from error
        return msal.ConfidentialClientApplication(
            self.cfg.client_id,
            authority=AUTHORITY % self.cfg.tenant_id,
            client_credential={"private_key": private_key,
                               "thumbprint": thumbprint})

    def _token(self, force=False):
        if self._token_provider is not None:
            return self._token_provider()
        if self._app is None or force:
            self._app = self._build_app()
        result = self._app.acquire_token_for_client(scopes=GRAPH_SCOPE)
        token = (result or {}).get("access_token")
        if not token:
            raise GraphError("Anmeldung bei Microsoft Graph abgelehnt: %s"
                             % ((result or {}).get("error_description")
                                or (result or {}).get("error") or result))
        return token

    def _request(self, method, path, params=None, json_body=None,
                 headers=None, _retry=True):
        url = "%s/users/%s%s" % (GRAPH_URL, quote(self.cfg.mailbox), path)
        request_headers = {"Authorization": "Bearer %s" % self._token()}
        request_headers.update(headers or {})
        try:
            response = self._session.request(
                method, url, params=params, json=json_body,
                headers=request_headers, timeout=self.cfg.timeout)
        except requests.RequestException as error:
            raise GraphError("Graph nicht erreichbar: %s" % error) from error
        if response.status_code == 401 and _retry:
            # Token abgelaufen oder widerrufen: einmal frisch anmelden.
            if self._token_provider is None:
                self._token(force=True)
            return self._request(method, path, params=params,
                                 json_body=json_body, headers=headers,
                                 _retry=False)
        if response.status_code >= 400:
            raise GraphError("%s %s -> HTTP %d: %s"
                             % (method, path, response.status_code,
                                response.text[:300]),
                             status=response.status_code)
        return response.json() if response.content else {}

    # -- Mails

    def list_messages(self, folder, since, top=50):
        """Die Mails eines Ordners, die seit since eingegangen sind.

        folder ist ein bekannter Name ("inbox") oder eine Ordner-ID. Der
        Text kommt als reiner Text (Prefer-Header), die Internet-Header
        kommen nur mit, weil sie ausdrücklich angefordert sind.
        """
        payload = self._request(
            "GET", "/mailFolders/%s/messages" % quote(folder, safe=""),
            params={"$filter": "receivedDateTime ge %s"
                               % graph_timestamp(since),
                    "$orderby": "receivedDateTime desc",
                    "$top": int(top),
                    "$select": MESSAGE_FIELDS},
            headers={"Prefer": 'outlook.body-content-type="text"'})
        return [simplify_message(raw) for raw in payload.get("value") or []]

    def find_folder(self, name):
        """ID des Ordners mit diesem Anzeigenamen (oberste Ebene); "" wenn
        es ihn nicht gibt."""
        payload = self._request(
            "GET", "/mailFolders",
            params={"$filter": "displayName eq '%s'"
                               % name.replace("'", "''"),
                    "$top": 1, "$select": "id,displayName"})
        folders = payload.get("value") or []
        return folders[0].get("id") or "" if folders else ""

    def ensure_folder(self, name):
        """ID des Ordners; legt ihn an, wenn er fehlt."""
        folder_id = self.find_folder(name)
        if folder_id:
            return folder_id
        created = self._request("POST", "/mailFolders",
                                json_body={"displayName": name})
        LOG.info("Postfach-Ordner \"%s\" angelegt.", name)
        return created.get("id") or ""

    def move_message(self, message_id, folder_id):
        """Verschiebt eine Mail in einen anderen Ordner."""
        return self._request(
            "POST", "/messages/%s/move" % quote(message_id, safe=""),
            json_body={"destinationId": folder_id})
