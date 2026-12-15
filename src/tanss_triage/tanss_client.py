"""
Usage: from tanss_triage.tanss_client import TanssClient

Autor: SO, (c) abasoft GmbH 2026-09-10
Datei: tanss_client.py
Beschreibung: Dünner Client für die TANSS-REST-API (https://api-doc.tanss.de).
              Besonderheiten der API: der Login liefert einen JWT, der als
              wörtlicher Header "apiToken: Bearer <jwt>" gesendet wird (nicht
              Authorization), er lebt 4 Stunden und verfällt zusätzlich nach
              ~2 Minuten Leerlauf. Der Client loggt sich darum bei 401/403
              einmal automatisch neu ein und wiederholt den Aufruf.
              apply_ticket_update fängt eine Eigenheit von TANSS ab: ein
              wirksames Update wird teils mit HTTP 400 quittiert.
Letzte Änderung: 2026-12-15
"""

import json
import logging
import threading

import requests

LOG = logging.getLogger("tanss_triage.tanss")

# Felder, die PUT /tickets/{id} laut API-Beispiel entgegennimmt. Der GET
# liefert daneben etliche berechnete/readonly-Felder - die werden vor dem
# Update herausgefiltert, statt sie dem Server zurückzuwerfen.
TICKET_WRITE_FIELDS = (
    "companyId", "remitterId", "title", "content", "extTicketId",
    "assignedToEmployeeId", "assignedToDepartmentId", "statusId", "typeId",
    "linkTypeId", "linkId", "deadlineDate", "project", "projectId", "repair",
    "dueDate", "attention", "orderById", "installationFee",
    "installationFeeDriveMode", "installationFeeAmount", "separateBilling",
    "billingToCompanyId", "deliveryAddressOnPdf", "serviceCapAmount",
    "relationshipLinkTypeId", "relationshipLinkId", "resubmissionDate",
    "estimatedMinutes", "localTicketAdminFlag", "localTicketAdminEmployeeId",
    "phaseId", "resubmissionText", "resubmissionMode", "orderNumber",
    "reminder", "reminderInterval", "reminderIntervalHours", "clearanceMode",
)


# linkTypeId eines Tickets bei polymorphen Zuweisungen (Tags: tag_zuw)
LINK_TYPE_TICKET = 11


class TanssApiError(RuntimeError):
    """Antwort der TANSS-API war kein Erfolg."""

    def __init__(self, message, status=None, payload=None):
        super().__init__(message)
        self.status = status
        self.payload = payload


class TanssClient:
    """Sitzung gegen eine TANSS-Instanz, thread-sicher genug für einen Worker.

    Ein Lock schützt den Login, damit Webhook- und Worker-Thread sich nicht
    gegenseitig frische Tokens wegwerfen.
    """

    def __init__(self, base_url, username, password, timeout=30.0):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.timeout = timeout
        self._session = requests.Session()
        self._api_key = ""
        # mitarbeiter.ID des API-Benutzers, steht nach dem ersten Login
        # fest - Leistungen brauchen einen Techniker.
        self.employee_id = None
        self._login_lock = threading.Lock()

    # -- Anmeldung

    def _login(self):
        """Holt ein frisches Token. Wirft TanssApiError bei Ablehnung.

        Je nach Installation liegt die REST-API nicht direkt unter
        /api/v1, sondern hinter dem Backend-Präfix /backend/api/v1 -
        der nackte Pfad landet dann im PHP-Frontend, das mit einem
        generischen 400 "Bad request" antwortet. Darum werden beide
        Varianten probiert und die funktionierende Basis-URL behalten.
        Ein 403 dagegen kommt von der echten API (falsche Zugangsdaten)
        und beendet die Suche sofort.
        """
        candidates = [self.base_url]
        if not self.base_url.endswith("/backend"):
            candidates.append(self.base_url + "/backend")
        last_error = None
        for base in candidates:
            response = self._session.post(
                base + "/api/v1/login",
                json={"username": self.username, "password": self.password},
                timeout=self.timeout)
            if response.status_code == 200:
                content = response.json().get("content") or {}
                api_key = content.get("apiKey", "")
                if not api_key:
                    raise TanssApiError("Login-Antwort ohne apiKey.")
                if base != self.base_url:
                    LOG.info("API-Endpunkt liegt unter %s - am besten "
                             "TANSS_BASE_URL in der .env darauf setzen.", base)
                    self.base_url = base
                self._api_key = api_key    # enthält bereits "Bearer "
                self.employee_id = content.get("employeeId")
                LOG.info("An TANSS angemeldet (employeeId %s).",
                         content.get("employeeId"))
                return
            last_error = TanssApiError(
                "Login an %s fehlgeschlagen (HTTP %d): %s"
                % (base, response.status_code, response.text[:300]),
                status=response.status_code)
            if response.status_code == 403:
                # Echte API-Antwort: Zugangsdaten falsch, kein Pfadproblem.
                break
        raise last_error

    def _request(self, method, path, *, json_body=None, params=None,
                 data=None, files=None, _retry=True):
        """Ein API-Aufruf inklusive automatischem Re-Login bei 401/403.

        403 kann auch ein echter Rechtefehler sein - der einmalige zweite
        Versuch nach frischem Login schadet dann nicht, und der Fehlertext
        des zweiten Versuchs sagt, woran es wirklich liegt.
        """
        if not self._api_key:
            with self._login_lock:
                if not self._api_key:
                    self._login()
        response = self._session.request(
            method, self.base_url + path,
            headers={"apiToken": self._api_key},
            json=json_body, params=params, data=data, files=files,
            timeout=self.timeout)
        if response.status_code in (401, 403) and _retry:
            with self._login_lock:
                self._login()
            return self._request(method, path, json_body=json_body,
                                 params=params, data=data, files=files,
                                 _retry=False)
        if response.status_code >= 400:
            raise TanssApiError(
                "%s %s -> HTTP %d: %s"
                % (method, path, response.status_code, response.text[:500]),
                status=response.status_code)
        if not response.content:
            return {}
        return response.json()

    @staticmethod
    def _content(payload):
        return (payload or {}).get("content")

    # -- Tickets

    def get_ticket(self, ticket_id):
        return self._content(
            self._request("GET", "/api/v1/tickets/%d" % ticket_id)) or {}

    def get_ticket_history(self, ticket_id):
        """Kommentare, Leistungen und Mails eines Tickets."""
        return self._content(
            self._request("GET", "/api/v1/tickets/history/%d" % ticket_id)) or {}

    def update_ticket(self, ticket_id, ticket):
        """PUT mit auf die beschreibbaren Felder gefiltertem Ticket-Objekt."""
        body = {key: ticket[key] for key in TICKET_WRITE_FIELDS
                if key in ticket}
        return self._content(self._request(
            "PUT", "/api/v1/tickets/%d" % ticket_id,
            json_body=body, params={"remitterCheck": "false"}))

    def merge_tickets(self, source_id, destination_id):
        """Führt source ins Ticket destination zusammen.

        Kommentare, Leistungen, Mails und Anhänge wandern mit; das
        Quellticket gibt es danach nicht mehr.
        """
        return self._content(self._request(
            "PUT", "/api/v1/tickets/%d/merge/%d"
            % (int(source_id), int(destination_id))))

    # -- Leistungen

    def current_employee_id(self):
        """mitarbeiter.ID des API-Benutzers; meldet sich dafür notfalls an."""
        if self.employee_id is None:
            with self._login_lock:
                if self.employee_id is None:
                    self._login()
        return self.employee_id

    def create_support(self, support):
        """Legt eine Leistung an (duration in Minuten, date als Unix-Zeit)."""
        return self._content(self._request(
            "POST", "/api/v1/supports", json_body=support))

    # -- Tags (linkTypeId 11 = Ticket, wie in tag_zuw)

    def get_ticket_tags(self, ticket_id):
        """Die Tags, die schon am Ticket hängen."""
        return self._content(self._request(
            "GET", "/api/v1/tags/assignment",
            params={"linkTypeId": LINK_TYPE_TICKET,
                    "linkId": ticket_id})) or []

    def add_ticket_tag(self, ticket_id, tag_id):
        """Hängt einen Tag ans Ticket; vorhandene Tags bleiben."""
        return self._content(self._request(
            "POST", "/api/v1/tags/assignment",
            json_body={"tagId": tag_id, "linkTypeId": LINK_TYPE_TICKET,
                       "linkId": ticket_id}))

    def post_comment(self, ticket_id, title, content, internal=True):
        return self._content(self._request(
            "POST", "/api/v1/tickets/%d/comments" % ticket_id,
            json_body={"title": title, "content": content,
                       "internal": bool(internal)}))

    # -- Dokumente

    def get_documents(self, ticket_id):
        return self._content(self._request(
            "GET", "/api/v1/tickets/%d/documents" % ticket_id)) or []

    def upload_document(self, ticket_id, file_name, data, *,
                        content_type="application/octet-stream",
                        description="", internal=True):
        """Lädt eine Datei als Ticket-Dokument hoch (multipart, Feld
        "files"). TANSS antwortet auch bei einem abgelehnten File mit 200 -
        der Status je Datei steht in content.files[].status."""
        payload = self._request(
            "POST", "/api/v1/tickets/%d/upload" % int(ticket_id),
            data={"descriptions": description,
                  "internal": "true" if internal else "false"},
            files=[("files", (file_name, data, content_type))])
        results = (self._content(payload) or {}).get("files") or []
        status = (results[0].get("status") if results else None) or "OK"
        if status != "OK":
            raise TanssApiError("Upload von %s an Ticket %d abgelehnt: %s"
                                % (file_name, int(ticket_id), status))
        return results

    def download_document(self, ticket_id, document_id, target_path):
        """Lädt ein Ticket-Dokument in eine Datei.

        Die API liefert erst einen einmaligen Download-Link (15 Minuten
        gültig, genau ein Abruf) - darum wird hier sofort heruntergeladen
        und nie eine URL nach außen gereicht.
        """
        pass_response = self._content(self._request(
            "GET", "/api/v1/tickets/%d/documents/%d"
            % (ticket_id, document_id))) or {}
        url = pass_response.get("url", "")
        if not url:
            raise TanssApiError("Kein Download-Link für Dokument %d."
                                % document_id)
        return self._download_to_file(url, target_path)

    def _download_to_file(self, url, target_path):
        """Lädt eine (ggf. relative) URL mit apiToken-Header in eine Datei."""
        if url.startswith("/"):
            url = self.base_url + url
        response = self._session.get(url, headers={"apiToken": self._api_key},
                                     timeout=max(self.timeout, 120),
                                     stream=True)
        if response.status_code >= 400:
            raise TanssApiError("Download %s -> HTTP %d"
                                % (url, response.status_code),
                                status=response.status_code)
        size = 0
        with open(target_path, "wb") as handle:
            for chunk in response.iter_content(chunk_size=65536):
                handle.write(chunk)
                size += len(chunk)
        return size

    # -- Mails

    def get_mail(self, mail_id):
        """Holt eine einzelne Mail samt Anhangsliste."""
        return self._content(self._request(
            "GET", "/api/v1/mails/%d" % mail_id)) or {}

    def download_mail_attachment(self, mail_id, attachment, target_path):
        """Lädt einen Mail-Anhang in eine Datei.

        Die API-Doku lässt die Struktur der Anhangsobjekte offen - darum
        werden die plausiblen Downloadwege der Reihe nach probiert: ein
        direktes URL-Feld, sonst ein File-Pass-Schlüssel für
        /api/v1/util/files/. Gibt es keinen, nennt der Fehler die komplette
        Struktur, damit der fehlende Weg im Log sichtbar wird.
        """
        url = ""
        for field in ("url", "downloadUrl", "downloadLink", "link", "href"):
            value = attachment.get(field)
            if isinstance(value, str) and value:
                url = value
                break
        if not url:
            for field in ("key", "filePass", "fileKey", "token"):
                value = attachment.get(field)
                if isinstance(value, str) and value:
                    url = "/api/v1/util/files/" + value
                    break
        if not url:
            raise TanssApiError(
                "Kein Downloadweg für Anhang von Mail %d erkennbar - "
                "Anhangsstruktur: %s"
                % (mail_id,
                   json.dumps(attachment, ensure_ascii=False)[:400]))
        return self._download_to_file(url, target_path)

    # -- Identifikation und Stammdaten

    def identify_phone_number(self, number):
        """Lässt TANSS eine Rufnummer auflösen (Firmen- und Mitarbeiternummern)."""
        return self._content(self._request(
            "POST", "/api/v1/phoneCalls/identify",
            json_body={"fromPhoneNumber": number})) or {}

    def get_company_employees(self, company_id):
        return self._content(self._request(
            "GET", "/api/v1/companies/%d/employees" % company_id)) or []


# Felder, an denen sich ablesen lässt, ob ein Update angekommen ist.
_TEXT_FIELDS = ("title", "content")
_VALUE_FIELDS = ("companyId", "remitterId", "linkTypeId", "linkId",
                 "assignedToDepartmentId", "dueDate", "deadlineDate",
                 "statusId")


def update_took_effect(client, ticket_id, update):
    """Stehen die geschriebenen Werte im Ticket? Nur die, die zählen."""
    try:
        fresh = client.get_ticket(ticket_id)
    except Exception as error:
        LOG.info("Ticket %d nach dem Fehler nicht erneut lesbar: %s",
                 ticket_id, error)
        return False

    def normalized(value):
        return " ".join(str(value or "").split())

    for key in _TEXT_FIELDS:
        if key in update and normalized(fresh.get(key)) != normalized(
                update[key]):
            return False
    for key in _VALUE_FIELDS:
        if key in update and fresh.get(key) != update[key]:
            return False
    return True


def is_closed_ticket_error(error):
    """Lehnt TANSS ab, weil das Ticket schon geschlossen ist? (HTTP 403
    CANT_CHANGE_CLOSED_TICKETS - Kommentare gehen weiterhin, Änderungen
    am Ticket nicht.)"""
    return (isinstance(error, TanssApiError) and error.status == 403
            and "CANT_CHANGE_CLOSED_TICKETS" in str(error))


def is_gone_ticket_error(error):
    """Kennt TANSS das Ticket nicht mehr (zusammengeführt oder gelöscht)?
    Beim Anlegen einer Leistung: HTTP 404 SUPPORT_VALIDATION_ERROR_WRONG_VALUE
    für das Feld ticketId; sonst TICKET_NOT_EXISTS."""
    if not isinstance(error, TanssApiError) or error.status != 404:
        return False
    text = str(error)
    return ("TICKET_NOT_EXISTS" in text
            or ('"field":"ticketId"' in text
                and "SUPPORT_VALIDATION_ERROR_WRONG_VALUE" in text))


def apply_ticket_update(client, ticket_id, update):
    """Schreibt ein Ticket-Update; nach einem Fehler wird nachgelesen.

    TANSS (Stand 2026-09) quittiert ein PUT, das den Betreff ändert, mit
    HTTP 400 RUNTIME_EXCEPTION - gespeichert wird die Änderung trotzdem,
    samt Historieneinträgen. Statt ein erledigtes Update als Fehler zu
    melden, wird das Ticket deshalb noch einmal gelesen: stehen die
    gewünschten Werte drin, gilt das Update als geglückt und die falsche
    Fehlermeldung bleibt draußen (sie steht nur auf DEBUG). Sonst fliegt
    der Fehler weiter.
    """
    try:
        client.update_ticket(ticket_id, update)
    except TanssApiError as error:
        if not update_took_effect(client, ticket_id, update):
            raise
        LOG.debug("Ticket %d: TANSS quittierte das wirksame Update mit "
                  "einem Fehler: %s", ticket_id, error)
