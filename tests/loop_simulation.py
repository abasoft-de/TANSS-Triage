"""
Usage: from loop_simulation import Responder, World

Autor: SO, (c) abasoft GmbH 2026-12-23
Datei: loop_simulation.py
Beschreibung: Spielt Mailschleifen sekundengenau durch. Nachgebildet sind
              TANSS (holt das Postfach minütlich ab, macht aus jeder Mail
              ohne Ticketnummer ein Ticket und bestätigt es), das Postfach
              und die Autoresponder der Kunden (statische Antworten). Echt
              sind die Schleifen-Wache (mail_loop.py) und die
              Auto-Antwort-Erledigung (auto_reply.py) samt State und ihrem
              Takt.
              Die Einzelheiten stammen aus echten Mails: Message-IDs von
              Eingangsbestätigungen enden auf @tanss.abasoft.de, die von
              Mails der Kolleg*innen auf @tanss-openjdk; manche
              Autoresponder setzen kein In-Reply-To, der von Confixx
              übernimmt stattdessen die Message-ID der beantworteten Mail.
              Adressen und Texte sind erfunden.
Letzte Änderung: 2026-12-23
"""

import itertools
import re
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest import mock

from tanss_triage.auto_reply import REASON_LLM, AutoReplyCloser
from tanss_triage.config import Config
from tanss_triage.graph import GraphError
from tanss_triage.mail_loop import (COLLECT_PREFIX, NOTICE_TITLE,
                                    MailLoopGuard)
from tanss_triage.state import State
from tanss_triage.tanss_client import TanssApiError

START = 1_796_000_000
SUPPORT = "support@abasoft.de"
CONFIRMATION_DOMAIN = "tanss.abasoft.de"
STAFF_DOMAIN = "tanss-openjdk"
FETCH_SECONDS = 60              # TANSS holt minütlich ab
POLL_SECONDS = 15               # Takt von Poller und Wache
DONE = 1000
VACATION = {"auto-submitted": "auto-replied (vacation)"}
JUNK = {"precedence": "junk"}


@dataclass
class Responder:
    """Ein Autoresponder: antwortet auf jede Mail von TANSS."""
    address: str
    subject: str = "Ihre Anfrage"
    text: str = ("Vielen Dank für Ihre Nachricht. Wir melden uns so bald "
                 "wie möglich. Rezepte bestellen Sie bitte telefonisch.")
    headers: dict = field(default_factory=lambda: dict(VACATION))
    delay: int = 4                  # Sekunden bis zur Antwort
    replies_to: bool = True         # setzt In-Reply-To
    copies_message_id: bool = False     # wie der Autoresponder von Confixx
    copies: int = 1                 # so oft kommt jede Antwort an
    limit: int = 0                  # höchstens so viele Antworten (0 = egal)
    sent: int = 0


class World:
    """TANSS, Postfach, Autoresponder und der Dienst auf einer Uhr."""

    def __init__(self, tmp_path, fetch_phase=30, guard_phase=0,
                 intercept=True, prevent=True, graph_error=None):
        self.now = START
        self.fetch_phase = fetch_phase
        self.guard_phase = guard_phase
        self.graph_error = graph_error      # Löschen scheitert damit
        self.responders = {}
        self.mails = []
        self.tickets = {}
        self.inbox = []
        self.queue = []                     # (Zeit, laufende Nr., Mail)
        self.numbers = itertools.count(1)
        self.ticket_ids = itertools.count(5001)
        self.confirmations = 0
        self.comments = []
        self.supports = []
        self.deleted = []
        self.service_up = True
        self.polled = 0                     # höchste gesehene Mail-ID
        cfg = self.cfg = Config()
        cfg.state.db_path = str(tmp_path / "state.db")
        cfg.tanss.base_url = "https://" + CONFIRMATION_DOMAIN
        cfg.mail_loop.enabled = True
        cfg.mail_loop.intercept = intercept
        cfg.mail_loop.prevent = prevent
        cfg.auto_reply.enabled = True
        self.start_service()

    # -- Dienst

    def start_service(self):
        """Startet den Dienst (neu): Der State bleibt, der Speicher nicht."""
        self.state = State(self.cfg.state.db_path)
        self.state._connection.execute("PRAGMA synchronous = OFF")  # Tempo
        self.jobs = []
        lookups = SimpleNamespace(
            max_mail_id=lambda: max((mail["id"] for mail in self.mails),
                                    default=0),
            origin_mails_between=self._origin_mails_between,
            known_message_ids=lambda ids, since: {
                mail["message_id"] for mail in self.mails
                if mail["inbound"] == "Y" and mail["message_id"] in ids
                and mail["sent"] >= since},
            ticket_by_message_id=self._ticket_by_message_id,
            outbound_ticket=self._outbound_ticket,
            inbound_mails_of_ticket=self._inbound_mails_of_ticket,
            previous_ticket_of_sender=self._previous_ticket_of_sender,
            fetch_origin_mail=self._fetch_origin_mail)
        self.guard = MailLoopGuard(
            cfg=self.cfg, state=self.state,
            graph=self if self.cfg.mail_loop.intercept else None,
            client=self, lookups=lookups, clock=lambda: self.now,
            enqueue=lambda handler, payload: self.jobs.append(
                (handler, payload)))
        self.closer = AutoReplyCloser(
            cfg=self.cfg, client=self, state=self.state,
            origin_lookup=self._fetch_origin_mail,
            loop_claim=self.guard.claim, reply_origin=self._reply_origin,
            on_merged=self.guard.note_merged)
        self.guard.detect()
        self.next_guard = (self.now - self.now % POLL_SECONDS
                           + self.guard_phase)

    def _handle_mail_ticket(self, ticket_id):
        """Wie cli.handle_mail - an Stelle des LLM erkennt die Simulation
        eine Auto-Antwort ohne Header am Absender."""
        if ticket_id not in self.tickets \
                or self.guard.is_collection(ticket_id):
            return
        if self.closer.consider(ticket_id):
            return
        mail = self._fetch_origin_mail(ticket_id)
        responder = self.responders.get(mail.get("sender"))
        if responder and mail.get("subject") == responder.subject:
            self.closer.schedule(ticket_id, REASON_LLM)

    def _service_tick(self):
        since, self.polled = self.polled, max(
            [mail["id"] for mail in self.mails] + [self.polled])
        for row in self._origin_mails_between(since, self.polled):
            self.jobs.append((self._handle_mail_ticket, row["ticket_id"]))
        for ticket_id in self.closer.due_tickets():
            self.jobs.append((self.closer.process_ticket, ticket_id))

    def run(self, seconds):
        """Lässt die Welt so viele Sekunden weiterlaufen."""
        # Der State stempelt mit time.time() - hier gilt die Uhr der Welt.
        clock = SimpleNamespace(time=lambda: self.now)
        with mock.patch("tanss_triage.state.time", clock):
            self._run(seconds)

    def _run(self, seconds):
        for _ in range(int(seconds)):
            self.now += 1
            due = [entry for entry in self.queue if entry[0] <= self.now]
            self.queue = [entry for entry in self.queue
                          if entry[0] > self.now]
            self.inbox.extend(entry[2] for entry in sorted(
                due, key=lambda entry: entry[:2]))
            if self.now % FETCH_SECONDS == self.fetch_phase:
                self._fetch()
            if not self.service_up:
                continue
            if self.now >= self.next_guard:
                self.guard.tick()
                self.next_guard = self.now + self.guard._pause()
            if self.now % POLL_SECONDS == (self.guard_phase + 7) \
                    % POLL_SECONDS:
                self._service_tick()
            # Der Worker arbeitet nach und nach ab.
            if self.jobs:
                handler, payload = self.jobs.pop(0)
                handler(payload)

    # -- Mailverkehr

    def _deliver(self, sender, subject, text, headers, message_id, delay=0):
        number = next(self.numbers)
        self.queue.append((self.now + delay, number, {
            "id": "graph-%d" % number, "message_id": message_id,
            "subject": subject, "sender": sender,
            "received": self.now + delay, "headers": dict(headers),
            "text": text}))

    def customer_writes(self, sender, subject="Drucker druckt nicht",
                        text="Unser Drucker am Empfang druckt nicht mehr.",
                        headers=None):
        """Ein Mensch schreibt an den Support."""
        message_id = "<mail-%d@kunde.example>" % next(self.numbers)
        self._deliver(sender, subject, text, headers or {}, message_id)

    def _send(self, recipients, message_id):
        """TANSS verschickt eine Mail; die Autoresponder antworten."""
        for address in recipients:
            responder = self.responders.get(address)
            if responder is None or (responder.limit and
                                     responder.sent >= responder.limit):
                continue
            responder.sent += 1
            headers = dict(responder.headers)
            if responder.replies_to:
                headers["in-reply-to"] = message_id
            own_id = (message_id if responder.copies_message_id
                      else "<auto-%d@kunde.example>" % next(self.numbers))
            for copy in range(responder.copies):
                self._deliver(address, responder.subject, responder.text,
                              headers, own_id, responder.delay + 25 * copy)

    def colleague_writes(self, ticket_id, *recipients):
        """Eine Kollegin schreibt aus einem Ticket."""
        message_id = "<%d.%d@%s>" % (next(self.numbers), self.now,
                                     STAFF_DOMAIN)
        self._store("N", SUPPORT, "[abasoft-Ticket #%d] Rückfrage"
                    % ticket_id, "Guten Tag, eine Rückfrage.", {},
                    message_id, ticket_id, recipients)
        self._send(recipients, message_id)

    def _store(self, inbound, sender, subject, text, headers, message_id,
               ticket_id, receivers=(SUPPORT,), sent=None):
        self.mails.append({
            "id": 1000 + len(self.mails), "inbound": inbound,
            "sender": sender, "subject": subject, "text": text,
            "headers": dict(headers), "message_id": message_id,
            "ticket_id": ticket_id, "receivers": list(receivers),
            "sent": sent or self.now})

    def new_ticket(self, sender="", title="Bestehendes Ticket", status=1):
        ticket_id = next(self.ticket_ids)
        self.tickets[ticket_id] = {
            "id": ticket_id, "title": title, "content": title,
            "statusId": status, "assignedToEmployeeId": 0, "companyId": 369,
            "sender": sender, "created": self.now, "tags": []}
        return ticket_id

    def _fetch(self):
        """TANSS holt das Postfach ab (und räumt es dabei leer)."""
        messages, self.inbox = self.inbox, []
        for message in messages:
            number = re.search(r"#\s*(\d{4,})", message["subject"])
            ticket_id = int(number.group(1)) if number else 0
            fresh = ticket_id not in self.tickets
            if fresh:
                ticket_id = self.new_ticket(message["sender"],
                                            message["subject"])
            self._store("Y", message["sender"], message["subject"],
                        message["text"],
                        message["headers"], message["message_id"], ticket_id,
                        sent=message["received"])
            if fresh:
                self.confirmations += 1
                self._send([message["sender"]], "<best%d@%s>" % (
                    next(self.numbers), CONFIRMATION_DOMAIN))

    # -- Postfach (Graph)

    def list_messages(self, folder, since, top=50):
        return [dict(message) for message in self.inbox
                if message["received"] >= since][:top]

    def delete_message(self, message_id):
        if self.graph_error:
            raise GraphError("verweigert", status=self.graph_error)
        if not any(message["id"] == message_id for message in self.inbox):
            raise GraphError("weg", status=404)
        self.deleted.append(message_id)
        self.inbox = [message for message in self.inbox
                      if message["id"] != message_id]

    # -- Datenbank

    def _row(self, mail):
        headers = {name: value for name, value in mail["headers"].items()}
        headers["message-id"] = mail["message_id"]
        ticket = self.tickets.get(mail["ticket_id"]) or {}
        return {"ticket_id": mail["ticket_id"], "company_id": 369,
                "created": ticket.get("created"), "mail_id": mail["id"],
                "sender": mail["sender"], "subject": mail["subject"],
                "text": mail["text"], "inbound": mail["inbound"],
                "headers": headers}

    def _origin(self, ticket_id):
        return next((mail for mail in self.mails
                     if mail["ticket_id"] == ticket_id), None)

    def _origin_mails_between(self, since, until):
        return [self._row(mail) for mail in self.mails
                if since < mail["id"] <= until and mail["inbound"] == "Y"
                and self._origin(mail["ticket_id"]) is mail]

    def _fetch_origin_mail(self, ticket_id):
        mail = self._origin(ticket_id)
        return self._row(mail) if mail else {}

    def _ticket_by_message_id(self, message_id, since):
        return min((mail["ticket_id"] for mail in self.mails
                    if mail["message_id"] == message_id
                    and mail["inbound"] == "Y" and mail["sent"] >= since),
                   default=0)

    def _outbound_ticket(self, recipients, before, since):
        found = [mail for mail in self.mails if mail["inbound"] == "N"
                 and since <= mail["sent"] <= before
                 and set(mail["receivers"]) & set(recipients)]
        return found[-1]["ticket_id"] if found else 0

    def _inbound_mails_of_ticket(self, ticket_id, sender):
        return [{"subject": mail["subject"], "text": mail["text"]}
                for mail in self.mails if mail["ticket_id"] == ticket_id
                and mail["inbound"] == "Y" and mail["sender"] == sender]

    def _previous_ticket_of_sender(self, sender, before_id, since):
        return max((ticket_id for ticket_id, ticket in self.tickets.items()
                    if ticket_id < before_id and ticket["created"] >= since
                    and ticket["sender"] == sender), default=0)

    def _reply_origin(self, mail_id, sender, reference):
        mail = next(mail for mail in self.mails if mail["id"] == mail_id)
        if self._ticket_by_message_id(reference, 0):
            return 0
        return self._outbound_ticket(
            [sender], mail["sent"] + 120,
            mail["sent"] - int(self.cfg.auto_reply.origin_minutes) * 60)

    # -- TANSS-API

    def _ticket(self, ticket_id):
        if ticket_id not in self.tickets:
            raise TanssApiError("Ticket %s -> HTTP 404" % ticket_id,
                                status=404)
        return self.tickets[ticket_id]

    def get_ticket(self, ticket_id):
        return dict(self._ticket(ticket_id))

    def update_ticket(self, ticket_id, update):
        self._ticket(ticket_id).update(
            {name: update[name] for name in (
                "title", "content", "statusId", "companyId",
                "assignedToEmployeeId") if name in update})

    def get_ticket_tags(self, ticket_id):
        return [{"tagId": tag} for tag in self._ticket(ticket_id)["tags"]]

    def add_ticket_tag(self, ticket_id, tag_id):
        self._ticket(ticket_id)["tags"].append(tag_id)

    def merge_tickets(self, source_id, destination_id):
        self._ticket(source_id)
        self._ticket(destination_id)
        for mail in self.mails:
            if mail["ticket_id"] == source_id:
                mail["ticket_id"] = destination_id
        del self.tickets[source_id]

    def post_comment(self, ticket_id, title, content, internal=True):
        self._ticket(ticket_id)
        self.comments.append((ticket_id, title, content))

    def create_support(self, support):
        self.supports.append(support)

    def current_employee_id(self):
        return 10468

    # -- Auswertung

    @property
    def collections(self):
        """Die Sammeltickets."""
        return [ticket_id for ticket_id in self.tickets
                if self.state.is_done("%s%d" % (COLLECT_PREFIX, ticket_id))]

    @property
    def notices(self):
        """Tickets mit dem Hinweis "Mailschleife erkannt"."""
        return [ticket_id for ticket_id, title, _ in self.comments
                if title == NOTICE_TITLE]

    def auto_mails(self, ticket_id):
        """Automatische Antworten an einem Ticket."""
        return [mail for mail in self.mails if mail["ticket_id"] == ticket_id
                and mail["sender"] in self.responders
                and mail["subject"]
                == self.responders[mail["sender"]].subject]

    @property
    def leaked(self):
        """Automatische Antworten, die TANSS abgeholt hat."""
        return sum(len(self.auto_mails(ticket_id))
                   for ticket_id in self.tickets)

    def open_auto_tickets(self):
        """Offene Tickets, die nur aus Auto-Antworten bestehen und kein
        Sammelticket sind."""
        return [ticket_id for ticket_id, ticket in self.tickets.items()
                if ticket["statusId"] != DONE
                and ticket_id not in self.collections
                and self._origin(ticket_id) in self.auto_mails(ticket_id)]

    def add(self, *responders):
        for responder in responders:
            self.responders[responder.address] = responder
        return self
