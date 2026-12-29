"""
Usage: pytest tests/test_mail_loop.py

Autor: SO, (c) abasoft GmbH 2026-11-30
Datei: test_mail_loop.py
Beschreibung: Prüft die Mailschleifen-Wache: Beginn einer Wache (Header
              bzw. Wiederholung), was aus dem Postfach abgefangen wird und
              was liegen bleibt, die Suche nach dem Originalticket und die
              Nacharbeit in TANSS (Zusammenführen, Hinweis-Kommentar).
              Die Abfolge entspricht einer echten Schleife (Autoresponder
              antwortet im Minutentakt auf jede Eingangsbestätigung), mit
              erfundenen Adressen und Texten. Dazu der Betrieb ohne
              Postfach (nur erkennen und zusammenführen) und eine Praxis,
              deren zwei Adressen einander antworten.
Letzte Änderung: 2026-12-23
"""

from types import SimpleNamespace

from tanss_triage.config import Config
from tanss_triage.graph import GraphError
from tanss_triage.mail_loop import (CURSOR, NOTICE_NOT_STOPPED, NOTICE_TITLE,
                                    PREVENT_REASON, prevent_reason,
                                    SKIP_REASON, TO_CONFIRMATION, TO_OTHER,
                                    MailLoopGuard, belongs_to_loop,
                                    build_collection, build_notice,
                                    reference_kind, repeat_candidate)
from tanss_triage.state import State
from tanss_triage.tanss_client import TanssApiError

NOW = 1_796_000_000
SENDER = "info@praxis-beispiel.example"
VACATION = {"auto-submitted": "auto-replied (vacation)"}
TEXT = ("Vielen Dank für Ihre Nachricht. Unsere Praxis ist vom 23.11. bis "
        "04.12.2026 geschlossen. In dringenden Fällen wenden Sie sich bitte "
        "an die Vertretung. Ihr Praxisteam")


def _row(ticket_id, mail_id, created=None, sender=SENDER, headers=VACATION,
         subject="Ihre Anfrage", text=TEXT, reply_to=""):
    """Eine Mail, die ein Ticket erzeugte - ohne Angabe eine Runde der
    Schleife (eine Minute) nach der vorigen Mail-ID."""
    if created is None:
        created = NOW + 60 * max(0, mail_id - 1001)
    headers = dict(headers or {})
    if reply_to:
        headers["in-reply-to"] = reply_to
    return {"ticket_id": ticket_id, "company_id": 369, "created": created,
            "mail_id": mail_id, "sender": sender, "subject": subject,
            "text": text, "inbound": "Y", "headers": headers}


def _message(graph_id, sender=SENDER, subject="Ihre Anfrage", text=TEXT,
             reply_to="<abc123@tanss.abasoft.de>", received=NOW + 5,
             message_id=None, automatic=True):
    headers = ({"auto-submitted": "auto-replied (vacation)"} if automatic
               else {})
    if reply_to:
        headers["in-reply-to"] = reply_to
    return {"id": graph_id, "message_id": message_id or "<%s@kunde>" % graph_id,
            "subject": subject, "sender": sender, "received": received,
            "headers": headers, "text": text}


class FakeGraph:
    def __init__(self, messages=None, error=None, delete_error=None):
        self.messages = list(messages or [])
        self.error = error
        self.delete_error = delete_error
        self.deleted = []
        self.listed = []

    def list_messages(self, folder, since, top=50):
        self.listed.append((folder, since))
        if self.error:
            raise self.error
        return list(self.messages)

    def delete_message(self, message_id):
        if self.delete_error:
            raise self.delete_error
        self.deleted.append(message_id)
        self.messages = [message for message in self.messages
                         if message["id"] != message_id]


class FakeClient:
    def __init__(self, merge_error=None, update_error=None):
        self.merge_error = merge_error
        self.update_error = update_error
        self.merges = []
        self.comments = []
        self.companies = {}             # Ticket -> Firma (sonst 369)
        self.statuses = {}              # Ticket -> Status (sonst 1)
        self.unreadable = set()         # Tickets, die sich nicht lesen lassen
        self.updates = []
        self.tags = []                  # (Ticket, Tag-ID)

    def get_ticket(self, ticket_id):
        if ticket_id in self.unreadable:
            raise TanssApiError("GET -> HTTP 500", status=500)
        return {"id": ticket_id, "title": "Ihre Anfrage", "content": TEXT,
                "statusId": self.statuses.get(ticket_id, 1),
                "assignedToEmployeeId": 0,
                "companyId": self.companies.get(ticket_id, 369)}

    def update_ticket(self, ticket_id, update):
        if self.update_error:
            raise self.update_error
        self.updates.append((ticket_id, dict(update)))

    def get_ticket_tags(self, ticket_id):
        return [{"tagId": tag_id} for ticket, tag_id in self.tags
                if ticket == ticket_id]

    def add_ticket_tag(self, ticket_id, tag_id):
        self.tags.append((ticket_id, tag_id))

    def merge_tickets(self, source_id, destination_id):
        if self.merge_error:
            raise self.merge_error
        self.merges.append((source_id, destination_id))

    def post_comment(self, ticket_id, title, content, internal=True):
        self.comments.append((ticket_id, title, content, internal))


class Harness:
    """Wache mit gefakter Datenbank, Graph, Client und Uhr."""

    def __init__(self, tmp_path, graph=None, client=None, dry_run=False,
                 intercept=True, collect=False):
        self.cfg = Config()
        self.cfg.state.db_path = str(tmp_path / "state.db")
        self.cfg.mail_loop.enabled = True
        self.cfg.mail_loop.intercept = intercept
        # Die älteren Tests prüfen das Zusammenführen ins Originalticket;
        # das Sammelticket hat eigene (collect=True).
        self.cfg.mail_loop.collect = collect
        self.cfg.tanss.base_url = "https://tanss.abasoft.de"
        self.cfg.dry_run = dry_run
        self.state = State(self.cfg.state.db_path)
        self.graph = (graph or FakeGraph()) if intercept else None
        self.client = client or FakeClient()
        self.now = NOW
        self.rows = []                  # was die Datenbank an Mails kennt
        self.known = set()              # Message-IDs, die TANSS schon hat
        self.by_message_id = {}         # Message-ID -> Ticket
        self.previous = {}              # Ticket -> Vorgänger des Absenders
        self.outbound = {}              # Empfänger -> Ticket der TANSS-Mail
        self.outbound_calls = []
        self.origins = {}               # Ticket -> Ursprungsmail
        self.ticket_mails = {}          # Ticket -> eingegangene Mails
        self.jobs = []

        def outbound_ticket(recipients, before, since):
            self.outbound_calls.append((list(recipients), before, since))
            return next((self.outbound[recipient] for recipient in recipients
                         if recipient in self.outbound), 0)

        lookups = SimpleNamespace(
            max_mail_id=lambda: max([row["mail_id"] for row in self.rows]
                                    + [1000]),
            origin_mails_between=lambda since, until: [
                row for row in self.rows if since < row["mail_id"] <= until],
            known_message_ids=lambda ids, since: {
                value for value in ids if value in self.known},
            ticket_by_message_id=lambda message_id, since:
                self.by_message_id.get(message_id, 0),
            outbound_ticket=outbound_ticket,
            inbound_mails_of_ticket=lambda ticket_id, sender:
                self.ticket_mails.get(ticket_id, []),
            previous_ticket_of_sender=lambda sender, before_id, since:
                self.previous.get(before_id, 0),
            fetch_origin_mail=lambda ticket_id: self.origins.get(ticket_id,
                                                                 {}))
        self.guard = MailLoopGuard(
            cfg=self.cfg, state=self.state, graph=self.graph,
            client=self.client,
            enqueue=lambda handler, payload: self.jobs.append(
                (handler, payload)),
            lookups=lookups, clock=lambda: self.now)
        self.guard.detect()             # erster Lauf setzt nur den Cursor

    def arrive(self, *rows):
        self.rows.extend(rows)
        self.guard.detect()

    def run_jobs(self):
        jobs, self.jobs = self.jobs, []
        for handler, payload in jobs:
            handler(payload)


# -- reine Funktionen --------------------------------------------------------

def test_only_auto_replies_belong_to_the_loop():
    watch = SimpleNamespace(references=[("Ihre Anfrage", TEXT)])
    # Metainformation: der Auto-Antwort-Header genügt
    other_text = _message("a", subject="Abwesend", text="Bin ab Montag da.")
    assert belongs_to_loop(other_text, watch, 90) == "Auto-Antwort-Header"
    # ohne Header entscheidet der Text - die Uhrzeit darf abweichen
    watch.references = [("Ihre Anfrage vom 30.11.2026 10:26",
                         TEXT + " (gesendet 10:26 Uhr)")]
    stamped = _message("b", automatic=False, reply_to="",
                       subject="Ihre Anfrage vom 30.11.2026 10:27",
                       text=TEXT + " (gesendet 10:27 Uhr)")
    assert belongs_to_loop(stamped, watch, 90) == "gleicht der Schleifenmail"
    # eine echte Antwort bleibt - auch wenn sie auf eine TANSS-Mail antwortet
    human = _message("c", automatic=False,
                     reply_to="<best-5001@tanss.abasoft.de>",
                     subject="AW: [abasoft-Ticket #5001] Ihr Ticket",
                     text="Guten Tag, unser Drucker am Empfang druckt nicht.")
    assert belongs_to_loop(human, watch, 90) == ""


def test_notice_lists_merged_tickets_and_caught_mails():
    title, body = build_notice(SENDER, [5002, 5003],
                               [{"received": NOW, "subject": "Ihre  Anfrage"}])
    assert title == NOTICE_TITLE
    assert "Absender: %s" % SENDER in body
    assert "Zusammengeführt: #5002, #5003" in body
    assert 'aus dem Postfach gelöscht' in body
    assert '"Gelöschte Elemente"' in body
    assert '"Ihre Anfrage"' in body


# -- Beginn einer Wache ------------------------------------------------------

def test_first_run_only_sets_the_cursor(tmp_path):
    harness = Harness(tmp_path)
    assert harness.state.get_cursor(CURSOR) == 1000
    assert harness.guard.watches == {}


def test_auto_reply_that_created_a_ticket_starts_a_watch(tmp_path):
    harness = Harness(tmp_path)
    harness.arrive(_row(5001, 1001))
    watch = harness.guard.watches[SENDER]
    assert watch.tickets == [5001] and not watch.confirmed
    assert harness.jobs == []           # eine Mail ist noch keine Schleife
    assert harness.state.get_cursor(CURSOR) == 1001


def test_ignored_senders_start_no_watch(tmp_path):
    harness = Harness(tmp_path)
    harness.arrive(
        _row(5001, 1001, sender="MAILER-DAEMON@mail.example"),
        _row(5002, 1002, sender="MUSTER@tele-x.abasoft-gmbh.de"),
        _row(5003, 1003, sender="kunde@tele-x.abasoft-gmbh.de"),
        _row(5004, 1004, sender="support@abasoft.de"),
        _row(5005, 1005, sender="starface@tele-x.abasoft-gmbh.de"))
    assert harness.guard.watches == {}


def test_generated_notifications_start_no_watch(tmp_path):
    """Zwei gleiche Benachrichtigungen (auto-generated) desselben Dienstes
    in einer Minute: keine Antwort auf TANSS, also keine Schleife."""
    generated = {"auto-submitted": "auto-generated"}
    notice = ("Neue Anmeldung bei Ihrem Konto am 03.12.2026 um 12:26 Uhr. "
              "Waren Sie das nicht, ändern Sie bitte Ihr Passwort.")
    harness = Harness(tmp_path, intercept=False)
    harness.arrive(_row(5001, 1001, sender="sicherheit@konto.example",
                        headers=generated, subject="Sicherheitswarnung",
                        text=notice))
    harness.now += 60
    harness.arrive(_row(5002, 1002, created=NOW + 60,
                        sender="sicherheit@konto.example", headers=generated,
                        subject="Sicherheitswarnung",
                        text=notice.replace("12:26", "12:27")))
    assert harness.guard.watches == {} and harness.jobs == []


def test_generated_mail_of_a_watched_sender_is_neither_merged_nor_caught(
        tmp_path):
    generated = {"auto-submitted": "auto-generated"}
    graph = FakeGraph([dict(_message("GEN"), headers=dict(generated))])
    harness = Harness(tmp_path, graph=graph)
    harness.arrive(_row(5001, 1001))
    harness.arrive(_row(5002, 1002, headers=generated))
    harness.guard.poll_mailbox()
    assert harness.guard.watches[SENDER].tickets == [5001]
    assert graph.deleted == []


def test_plain_customer_mail_starts_no_watch(tmp_path):
    harness = Harness(tmp_path)
    harness.arrive(_row(5001, 1001, headers={}, subject="Drucker",
                        text="Unser Drucker druckt nicht."))
    assert harness.guard.watches == {}


def test_repeated_similar_mail_without_header_starts_a_watch(tmp_path):
    harness = Harness(tmp_path)
    harness.arrive(_row(5001, 1001, headers={},
                        text=TEXT + " Gesendet um 10:26 Uhr."))
    assert harness.guard.watches == {}
    harness.now += 60
    harness.arrive(_row(5002, 1002, created=NOW + 60, headers={},
                        text=TEXT + " Gesendet um 10:27 Uhr."))
    watch = harness.guard.watches[SENDER]
    assert watch.tickets == [5001, 5002]
    # Zweimal dasselbe schickt auch ein Mensch - erst die dritte zählt.
    assert not watch.confirmed and harness.jobs == []
    harness.now += 60
    harness.arrive(_row(5003, 1003, headers={},
                        text=TEXT + " Gesendet um 10:28 Uhr."))
    assert watch.confirmed and len(harness.jobs) == 1


def test_customer_sending_a_mail_twice_is_no_loop(tmp_path):
    """Wie "Unterzeichneter Wartungsvertrag" am 16.07.2026: zweimal
    dieselbe Mail, beim zweiten Mal mit Anhang."""
    harness = Harness(tmp_path, collect=True)
    harness.arrive(_row(5001, 1001, headers={}, subject="Wartungsvertrag",
                        text="Anbei der unterzeichnete Vertrag."))
    harness.now += 180
    harness.arrive(_row(5002, 1004, headers={}, subject="Wartungsvertrag",
                        text="Anbei der unterzeichnete Vertrag."))
    harness.now += 11 * 60
    harness.guard.expire()
    harness.run_jobs()
    assert harness.client.merges == [] and harness.client.updates == []
    assert harness.client.comments == []


def test_similar_mails_of_one_fetch_start_no_watch(tmp_path):
    """Nach einem Mailstau holt TANSS alles auf einmal ab (18.09.2026) -
    eine Schleife braucht einen Abruf je Runde."""
    harness = Harness(tmp_path)
    harness.arrive(*(_row(5001 + step, 1001 + step, created=NOW + step,
                          headers={}) for step in range(4)))
    assert harness.guard.watches == {} and harness.jobs == []


def test_same_mail_delivered_twice_is_no_repetition(tmp_path):
    harness = Harness(tmp_path)
    same = {"message-id": "<einmal@praxis>"}
    harness.arrive(_row(5001, 1001, headers=same),
                   _row(5002, 1002, headers=same))
    assert harness.guard.watches == {}


def test_similar_mail_after_the_window_starts_no_watch(tmp_path):
    harness = Harness(tmp_path)
    harness.arrive(_row(5001, 1001, headers={}))
    harness.now += 3600
    harness.arrive(_row(5002, 1002, created=harness.now, headers={}))
    assert harness.guard.watches == {}


def test_rescan_does_not_count_a_mail_twice(tmp_path):
    harness = Harness(tmp_path)
    harness.arrive(_row(5001, 1001))
    harness.arrive(_row(5009, 1002, sender="andere@praxis.example",
                        headers={}))
    assert harness.guard.watches[SENDER].tickets == [5001]


# -- Postfach ----------------------------------------------------------------

def test_next_loop_mail_is_deleted(tmp_path):
    graph = FakeGraph([_message("AAA")])
    harness = Harness(tmp_path, graph=graph)
    harness.arrive(_row(5001, 1001))
    harness.guard.poll_mailbox()
    assert graph.deleted == ["AAA"]
    watch = harness.guard.watches[SENDER]
    assert watch.confirmed and len(watch.caught) == 1
    # das Postfach wird ab kurz vor der Ticketanlage gelesen
    assert graph.listed[0] == ("inbox", NOW - 120)

    harness.run_jobs()
    (ticket_id, title, body, internal), = harness.client.comments
    assert ticket_id == 5001 and title == NOTICE_TITLE and internal is True
    assert "Abgefangen" in body and harness.client.merges == []


def test_catch_extends_the_watch(tmp_path):
    graph = FakeGraph([_message("AAA")])
    harness = Harness(tmp_path, graph=graph)
    harness.arrive(_row(5001, 1001))
    harness.now += 500
    harness.guard.poll_mailbox()
    harness.now += 500                  # ohne Fang wäre sie jetzt abgelaufen
    harness.guard.expire()
    assert SENDER in harness.guard.watches
    harness.now += 200
    harness.guard.expire()
    assert harness.guard.watches == {}


def test_other_mails_of_the_sender_stay(tmp_path):
    real = _message("BBB", reply_to="", subject="Drucker defekt",
                    automatic=False,
                    text="Guten Tag, unser Drucker am Empfang druckt nicht.")
    # von Hand geschriebene Antwort auf eine Ticket-Mail von TANSS
    reply = _message("DDD", automatic=False,
                     subject="AW: [abasoft-Ticket #5000] Rückfrage",
                     text="Danke, bitte rufen Sie uns morgen ab 9 Uhr an.")
    foreign = _message("CCC", sender="andere@praxis.example")
    graph = FakeGraph([real, reply, foreign])
    harness = Harness(tmp_path, graph=graph)
    harness.arrive(_row(5001, 1001))
    harness.guard.poll_mailbox()
    harness.guard.poll_mailbox()        # nicht bei jedem Blick neu prüfen
    assert graph.deleted == [] and harness.jobs == []


def test_mail_tanss_already_fetched_stays(tmp_path):
    graph = FakeGraph([_message("AAA", message_id="<schon-da@kunde>")])
    harness = Harness(tmp_path, graph=graph)
    harness.known.add("<schon-da@kunde>")
    harness.arrive(_row(5001, 1001))
    harness.guard.poll_mailbox()
    assert graph.deleted == []


def test_mail_from_before_the_watch_stays(tmp_path):
    graph = FakeGraph([_message("AAA", received=NOW - 3600)])
    harness = Harness(tmp_path, graph=graph)
    harness.arrive(_row(5001, 1001))
    harness.guard.poll_mailbox()
    assert graph.deleted == []


def test_no_mailbox_access_without_a_watch(tmp_path):
    graph = FakeGraph([_message("AAA")])
    harness = Harness(tmp_path, graph=graph)
    harness.guard.poll_mailbox()
    assert graph.listed == []


def test_graph_outage_keeps_the_watch(tmp_path):
    graph = FakeGraph(error=GraphError("HTTP 503", status=503))
    harness = Harness(tmp_path, graph=graph)
    harness.arrive(_row(5001, 1001))
    harness.guard.poll_mailbox()
    harness.guard.poll_mailbox()
    assert SENDER in harness.guard.watches
    graph.error = None
    graph.messages = [_message("AAA")]
    harness.guard.poll_mailbox()
    assert graph.deleted == ["AAA"]


def test_failed_delete_is_retried(tmp_path):
    graph = FakeGraph([_message("AAA")],
                      delete_error=GraphError("HTTP 503", status=503))
    harness = Harness(tmp_path, graph=graph)
    harness.arrive(_row(5001, 1001))
    harness.guard.poll_mailbox()
    assert graph.deleted == [] and harness.guard.watches[SENDER].caught == []
    graph.delete_error = None
    harness.guard.poll_mailbox()
    assert graph.deleted == ["AAA"]


def test_mail_already_gone_is_not_retried(tmp_path):
    graph = FakeGraph([_message("AAA")],
                      delete_error=GraphError("HTTP 404", status=404))
    harness = Harness(tmp_path, graph=graph)
    harness.arrive(_row(5001, 1001))
    harness.guard.poll_mailbox()
    graph.delete_error = None
    harness.guard.poll_mailbox()
    assert graph.deleted == []
    assert harness.guard.watches[SENDER].caught == []


def test_dry_run_deletes_and_writes_nothing(tmp_path):
    graph = FakeGraph([_message("AAA")])
    harness = Harness(tmp_path, graph=graph, dry_run=True)
    harness.arrive(_row(5001, 1001), _row(5002, 1002))
    harness.guard.poll_mailbox()
    harness.run_jobs()
    assert graph.deleted == []
    assert harness.client.merges == [] and harness.client.comments == []


# -- Nacharbeit --------------------------------------------------------------

def test_loop_tickets_are_merged_into_the_original(tmp_path):
    """Die Formular-Mail der Praxis (Ticket 5000) löst die erste
    Abwesenheitsnotiz aus; TANSS holt noch eine zweite ab, die dritte
    fängt die Wache."""
    graph = FakeGraph()
    harness = Harness(tmp_path, graph=graph)
    harness.by_message_id["<form-1@PCAnmeldung>"] = 5000
    harness.origins[5000] = _row(5000, 990, headers={},
                                 sender="kunde@tele-x.abasoft-gmbh.de",
                                 subject="EVA-Fragen - DMP",
                                 text="Wie lege ich eine PAL an?")
    harness.arrive(_row(5001, 1001, reply_to="<form-1@PCAnmeldung>"))
    harness.now += 60
    harness.arrive(_row(5002, 1002, created=NOW + 60,
                        reply_to="<best-5001@tanss.abasoft.de>"))
    graph.messages = [_message("AAA", received=NOW + 63,
                               reply_to="<best-5002@tanss.abasoft.de>")]
    harness.guard.poll_mailbox()
    harness.run_jobs()

    assert harness.client.merges == [(5001, 5000), (5002, 5000)]
    assert graph.deleted == ["AAA"]
    # Der Worker kam erst danach dran: ein Kommentar für beides
    (ticket_id, _, body, _), = harness.client.comments
    assert ticket_id == 5000
    assert "Zusammengeführt: #5001, #5002" in body and "Abgefangen" in body


def test_original_is_the_previous_ticket_of_the_sender(tmp_path):
    """Die Bestätigungsmail steht nicht in der Datenbank: dann zählt das
    Ticket, das derselbe Absender kurz zuvor ausgelöst hat."""
    harness = Harness(tmp_path)
    harness.previous[5001] = 4990
    harness.origins[4990] = _row(4990, 950, headers={},
                                 subject="Rezeptbestellung",
                                 text="Bitte zwei Rezepte für Frau Test.")
    harness.arrive(_row(5001, 1001,
                        reply_to="<best-4990@tanss.abasoft.de>"),
                   _row(5002, 1002))
    harness.run_jobs()
    assert harness.client.merges == [(5001, 4990), (5002, 4990)]
    assert harness.client.comments[0][0] == 4990


def test_chain_goes_back_through_earlier_loop_tickets(tmp_path):
    """Die Wache kam erst beim dritten Schleifenticket dazu."""
    harness = Harness(tmp_path)
    harness.previous = {5003: 5002, 5002: 5001, 5001: 4990}
    harness.origins[5002] = _row(5002, 999)
    harness.origins[5001] = _row(5001, 998)
    harness.origins[4990] = _row(4990, 950, headers={}, subject="Frage",
                                 text="Können Sie uns bitte zurückrufen?")
    harness.arrive(_row(5003, 1001), _row(5004, 1002))
    harness.run_jobs()
    assert harness.client.merges == [(5002, 4990), (5001, 4990),
                                     (5003, 4990), (5004, 4990)]


def test_without_a_parent_the_first_loop_ticket_is_the_original(tmp_path):
    harness = Harness(tmp_path)
    harness.arrive(_row(5001, 1001), _row(5002, 1002))
    harness.run_jobs()
    assert harness.client.merges == [(5002, 5001)]
    assert harness.client.comments[0][0] == 5001


def _end_first_loop(harness):
    """Schleife 5001/5002 (ohne Postfach), danach läuft die Wache aus."""
    harness.arrive(_row(5001, 1001), _row(5002, 1002))
    harness.run_jobs()
    harness.now += 11 * 60
    harness.guard.expire()
    assert harness.guard.watches == {}
    harness.client.merges.clear()
    harness.client.comments.clear()


def _revive(harness, minutes=20):
    """Eine zurückgehaltene Antwort kommt an, die Schleife lebt wieder auf."""
    harness.now += minutes * 60
    created = harness.now
    harness.arrive(_row(5010, 1010, created=created,
                        reply_to="<best-5002@tanss.abasoft.de>"))
    harness.now += 60
    harness.arrive(_row(5011, 1011, created=created + 60,
                        reply_to="<best-5010@tanss.abasoft.de>"))
    harness.run_jobs()


RESUME_LOG = "setzt die Schleife mit Originalticket"


def test_revived_loop_is_merged_into_the_old_original(tmp_path, caplog):
    """Wie am 11.12.: Der Mailserver der Praxis hielt eine Antwort 19
    Minuten zurück, die Wache war schon ausgelaufen."""
    harness = Harness(tmp_path, intercept=False)
    _end_first_loop(harness)
    with caplog.at_level("INFO", logger="tanss_triage.mail_loop"):
        _revive(harness)
    assert harness.client.merges == [(5010, 5001), (5011, 5001)]
    # Gemeldet wird die Fortsetzung genau einmal, mit dem alten Ticket.
    resumed = [record.getMessage() for record in caplog.records
               if RESUME_LOG in record.getMessage()]
    assert len(resumed) == 1 and "5001 fort" in resumed[0]
    assert [comment[0] for comment in harness.client.comments] == [5001]
    body = harness.client.comments[0][2]
    assert "Fortsetzung der Schleife" in body
    assert "Zusammengeführt: #5010, #5011" in body


def test_revived_loop_survives_a_restart(tmp_path):
    harness = Harness(tmp_path, intercept=False)
    _end_first_loop(harness)
    restarted = Harness(tmp_path, intercept=False)
    restarted.now = harness.now
    _revive(restarted)
    assert restarted.client.merges == [(5010, 5001), (5011, 5001)]


def test_new_contact_starts_a_new_loop_instead(tmp_path, caplog):
    """Eine Kollegin schrieb der Praxis inzwischen aus Ticket 5050 - darauf
    antwortet der Autoresponder, das ist eine neue Schleife."""
    harness = Harness(tmp_path, intercept=False)
    _end_first_loop(harness)
    harness.outbound[SENDER] = 5050
    harness.origins[5050] = _row(5050, 1005, headers={},
                                 sender="support@abasoft.de",
                                 subject="Ihr Drucker",
                                 text="Wir haben den Treiber getauscht.")
    with caplog.at_level("INFO", logger="tanss_triage.mail_loop"):
        _revive(harness)
    assert harness.client.merges == [(5010, 5050), (5011, 5050)]
    assert "Fortsetzung" not in harness.client.comments[0][2]
    # Wie am 15.12. um 15:39 (#262914): Die Wache kündigte die Fortsetzung
    # in #262635 an und führte dann in ein anderes Ticket zusammen.
    assert RESUME_LOG not in caplog.text


def test_old_loop_is_not_resumed_after_resume_hours(tmp_path):
    harness = Harness(tmp_path, intercept=False)
    _end_first_loop(harness)
    _revive(harness, minutes=7 * 60)
    assert harness.client.merges == [(5011, 5010)]


def test_resuming_can_be_switched_off(tmp_path):
    harness = Harness(tmp_path, intercept=False)
    harness.cfg.mail_loop.resume_hours = 0
    _end_first_loop(harness)
    _revive(harness)
    assert harness.client.merges == [(5011, 5010)]


def test_later_loop_ticket_is_merged_too(tmp_path):
    harness = Harness(tmp_path)
    harness.arrive(_row(5001, 1001), _row(5002, 1002))
    harness.run_jobs()
    harness.now += 60
    harness.arrive(_row(5003, 1003))
    harness.run_jobs()
    assert harness.client.merges == [(5002, 5001), (5003, 5001)]
    # kein Kommentar je weiterem Ticket (#262635 bekam 56)
    assert len(harness.client.comments) == 1


def test_merge_can_be_switched_off(tmp_path):
    harness = Harness(tmp_path)
    harness.cfg.mail_loop.merge = False
    harness.arrive(_row(5001, 1001), _row(5002, 1002))
    harness.run_jobs()
    assert harness.client.merges == [] and harness.client.comments == []


def test_failed_merge_is_logged_not_raised(tmp_path):
    denied = TanssApiError("PUT -> HTTP 403", status=403)
    harness = Harness(tmp_path, client=FakeClient(merge_error=denied))
    harness.arrive(_row(5001, 1001), _row(5002, 1002))
    harness.run_jobs()
    assert harness.client.comments == []


def test_without_graph_the_guard_still_runs(tmp_path):
    harness = Harness(tmp_path)
    assert harness.guard.active and harness.guard.intercepting
    harness.guard.graph = None
    assert harness.guard.active and not harness.guard.intercepting
    harness.cfg.mail_loop.enabled = False
    assert not harness.guard.active


# -- mehrere Adressen, eine Schleife -----------------------------------------

def test_two_addresses_answering_the_same_mail_are_one_loop(tmp_path):
    """Wie 261508-261511 am 03.12.2026: Eine Kollegin schreibt der Praxis
    aus Ticket 4000 an info@; info@ und rezeption@ (Weiterleitung)
    antworten mit Abwesenheitsnotizen auf dieselbe Mail, danach jede auf
    die Eingangsbestätigung der anderen. Ohne Postfach-Zugriff: alles
    landet im Ticket 4000."""
    harness = Harness(tmp_path, intercept=False)
    harness.outbound[SENDER] = 4000
    harness.origins[4000] = _row(4000, 900, headers={},
                                 sender="support@abasoft.de",
                                 subject="[abasoft-Ticket #4000] Konnektor",
                                 text="Guten Tag, anbei die Anleitung.")
    rezeption = "rezeption@praxis-beispiel.example"
    prescriptions = ("Rezepte und Überweisungen bestellen Sie bitte über "
                     "unseren digitalen Telefonassistenten.")
    harness.arrive(
        _row(5001, 1001, sender=rezeption, subject="Rezepte Bestellung",
             text=prescriptions, reply_to="<1692@tanss-openjdk>"),
        _row(5002, 1002, reply_to="<1692@tanss-openjdk>"))
    harness.now += 10
    harness.arrive(
        _row(5003, 1003, created=NOW + 10,
             reply_to="<best-5001@tanss.abasoft.de>"),
        _row(5004, 1004, created=NOW + 10, sender=rezeption,
             subject="Rezepte Bestellung", text=prescriptions,
             reply_to="<best-5002@tanss.abasoft.de>"))
    watches = harness.guard.watches
    assert sorted(watches) == [SENDER, rezeption]
    assert watches[SENDER] is watches[rezeption]
    harness.run_jobs()

    assert harness.client.merges == [(5001, 4000), (5002, 4000),
                                     (5003, 4000), (5004, 4000)]
    # die ausgehende Mail wird an der ersten Schleifenmail gemessen, für
    # alle beteiligten Adressen
    assert harness.outbound_calls == [([rezeption, SENDER], NOW,
                                       NOW - 15 * 60)]
    (ticket_id, title, body, internal), = harness.client.comments
    assert ticket_id == 4000 and title == NOTICE_TITLE
    assert "Absender: %s, %s" % (rezeption, SENDER) in body
    assert NOTICE_NOT_STOPPED in body


def test_without_graph_later_tickets_are_merged_without_comment(tmp_path):
    harness = Harness(tmp_path, intercept=False)
    harness.arrive(_row(5001, 1001), _row(5002, 1002))
    harness.run_jobs()
    harness.now += 60
    harness.arrive(_row(5003, 1003, created=NOW + 60))
    harness.run_jobs()
    assert harness.client.merges == [(5002, 5001), (5003, 5001)]
    assert len(harness.client.comments) == 1


def test_in_reply_to_comes_before_the_outbound_mail(tmp_path):
    harness = Harness(tmp_path, intercept=False)
    harness.by_message_id["<form-1@PCAnmeldung>"] = 4500
    harness.outbound[SENDER] = 4000
    harness.arrive(_row(5001, 1001, reply_to="<form-1@PCAnmeldung>"),
                   _row(5002, 1002))
    harness.run_jobs()
    assert harness.client.merges == [(5001, 4500), (5002, 4500)]
    assert harness.outbound_calls == []


def test_same_domain_alone_makes_no_common_loop(tmp_path):
    """Zwei Abwesenheitsnotizen bei einem Freemail-Anbieter, auf
    verschiedene Mails: zwei Wachen, keine Schleife."""
    harness = Harness(tmp_path, intercept=False)
    harness.arrive(_row(5001, 1001, sender="anna@t-online.de",
                        reply_to="<an-anna@tanss-openjdk>"),
                   _row(5002, 1002, sender="bert@t-online.de",
                        reply_to="<an-bert@tanss-openjdk>"))
    watches = harness.guard.watches
    assert sorted(watches) == ["anna@t-online.de", "bert@t-online.de"]
    assert watches["anna@t-online.de"] is not watches["bert@t-online.de"]
    harness.run_jobs()
    assert harness.client.merges == []


def test_shared_watch_ends_once(tmp_path):
    harness = Harness(tmp_path, intercept=False)
    harness.arrive(_row(5001, 1001, reply_to="<x@tanss-openjdk>"),
                   _row(5002, 1002, sender="rezeption@praxis.example",
                        reply_to="<x@tanss-openjdk>"))
    harness.now += 11 * 60
    harness.guard.expire()
    assert harness.guard.watches == {}


def test_auto_replies_skip_the_duplicate_check(tmp_path):
    harness = Harness(tmp_path, intercept=False)
    harness.origins[5001] = _row(5001, 1001)
    harness.origins[5002] = _row(5002, 1002, headers={}, subject="Drucker",
                                 text="Unser Drucker druckt nicht.")
    harness.origins[5003] = _row(5003, 1003,
                                 sender="MAILER-DAEMON@mail.example")
    harness.origins[5004] = _row(5004, 1004, headers={
        "auto-submitted": "auto-generated"})
    assert harness.guard.loop_ticket_reason(5001) == SKIP_REASON
    assert harness.guard.loop_ticket_reason(5002) == ""
    assert harness.guard.loop_ticket_reason(5003) == ""   # Bounce
    assert harness.guard.loop_ticket_reason(5004) == ""   # Systemmail
    assert harness.guard.loop_ticket_reason(5099) == ""   # keine Mail
    harness.cfg.mail_loop.enabled = False
    assert harness.guard.loop_ticket_reason(5001) == ""


# -- Ausweichen, wenn das alte Originalticket nichts annimmt -----------------

class RefusingClient(FakeClient):
    """Lehnt jedes Zusammenführen in ein bestimmtes Ticket ab."""

    def __init__(self, refused):
        super().__init__()
        self.refused = refused

    def merge_tickets(self, source_id, destination_id):
        if destination_id == self.refused:
            raise TanssApiError("Ticket ist geschlossen", status=400)
        super().merge_tickets(source_id, destination_id)


def test_refused_resume_falls_back_to_a_new_original(tmp_path):
    harness = Harness(tmp_path, intercept=False,
                      client=RefusingClient(refused=5001))
    harness.client.refused = None       # die erste Schleife klappt
    _end_first_loop(harness)
    harness.client.refused = 5001       # danach wird 5001 geschlossen
    _revive(harness)
    assert harness.client.merges == [(5011, 5010)]
    assert [comment[0] for comment in harness.client.comments] == [5010]
    body = harness.client.comments[0][2]
    assert "#5001" in body and "geschlossen?" in body
    assert "Fortsetzung der Schleife, die" not in body
    # Gemerkt ist jetzt das neue Originalticket.
    assert harness.state.detail("mailloop:" + SENDER).split()[0] == "5010"


# -- Vorbeugend löschen ------------------------------------------------------

def _preventing(tmp_path, graph):
    harness = Harness(tmp_path, graph=graph)
    harness.cfg.mail_loop.prevent = True
    return harness


def test_prevent_reason_needs_auto_reply_to_a_tanss_mail():
    domain = "tanss.abasoft.de"
    assert prevent_reason(_message("a"), domain) == PREVENT_REASON
    # keine Auto-Antwort
    assert prevent_reason(_message("b", automatic=False), domain) == ""
    # Antwort auf eine andere Mail (etwa das Formular der Praxis)
    assert prevent_reason(_message("c", reply_to="<x@PCAnmeldung>"),
                          domain) == ""
    assert prevent_reason(_message("d", reply_to=""), domain) == ""
    # Ticketnummer im Betreff: TANSS hängt sie ans Ticket
    assert prevent_reason(_message(
        "e", subject="Abwesend: [abasoft-Ticket #262189] Ihre Anfrage"),
        domain) == ""
    # selbst erzeugte Meldung
    generated = _message("f")
    generated["headers"]["auto-submitted"] = "auto-generated"
    assert prevent_reason(generated, domain) == ""


def test_domain_comes_from_the_tanss_url(tmp_path):
    harness = Harness(tmp_path)
    assert harness.guard.message_domain == "tanss.abasoft.de"
    harness.cfg.mail_loop.tanss_message_domain = "Mail.Example"
    assert harness.guard.message_domain == "mail.example"


def test_auto_reply_to_a_confirmation_is_deleted_without_a_watch(tmp_path):
    graph = FakeGraph([_message("AAA"),
                       _message("BBB", automatic=False, subject="Frage",
                                text="Unser Drucker druckt nicht.")])
    harness = _preventing(tmp_path, graph)
    assert harness.guard.watches == {}
    harness.guard.poll_mailbox()
    assert graph.deleted == ["AAA"]
    assert harness.guard.watches == {} and harness.jobs == []
    # ein zweiter Blick löscht nichts doppelt
    harness.guard.poll_mailbox()
    assert graph.deleted == ["AAA"]


def test_without_prevent_nothing_is_read_outside_a_watch(tmp_path):
    graph = FakeGraph([_message("AAA")])
    harness = Harness(tmp_path, graph=graph)
    harness.guard.poll_mailbox()
    assert graph.listed == [] and graph.deleted == []


def test_auto_reply_to_a_colleague_stays(tmp_path):
    """Eine Kollegin schrieb der Praxis eben aus Ticket 5050 - die
    Abwesenheitsnotiz soll sie sehen."""
    graph = FakeGraph([_message("AAA", reply_to=COLLEAGUE_MAIL)])
    harness = _preventing(tmp_path, graph)
    harness.outbound[SENDER] = 5050
    harness.guard.poll_mailbox()
    assert graph.deleted == []
    # Die Antwort auf die Eingangsbestätigung danach ist trotzdem eine
    # Runde: Sie trägt eine andere Message-ID im In-Reply-To.
    graph.messages.append(_message("BBB"))
    harness.guard.poll_mailbox()
    assert graph.deleted == ["BBB"]


def test_reply_with_a_borrowed_message_id_is_deleted(tmp_path):
    """Der Autoresponder von Confixx setzt kein In-Reply-To, übernimmt aber
    die Message-ID der Bestätigung - auch zweimal dieselbe, dann kennt TANSS sie schon."""
    borrowed = "<80OtCmsFIBCnf0cBEwL9cL67a6Dzh086@tanss.abasoft.de>"
    message = dict(_message("AAA", reply_to="", message_id=borrowed),
                   headers={"precedence": "junk"})
    assert prevent_reason(message, "tanss.abasoft.de") == PREVENT_REASON
    graph = FakeGraph([message])
    harness = _preventing(tmp_path, graph)
    harness.known.add(borrowed)
    harness.guard.poll_mailbox()
    assert graph.deleted == ["AAA"]


def test_reference_kind_tells_confirmations_from_colleagues():
    domain = "tanss.abasoft.de"
    assert reference_kind({"in-reply-to": "<a@TANSS.abasoft.de>"},
                          domain) == TO_CONFIRMATION
    assert reference_kind({"in-reply-to": COLLEAGUE_MAIL},
                          domain) == TO_OTHER
    assert reference_kind({"message-id": "<a@tanss.abasoft.de>"},
                          domain) == TO_CONFIRMATION
    assert reference_kind({"message-id": "<a@gmx.net>"}, domain) == ""
    # ohne bekannte Domäne lässt sich nichts unterscheiden
    assert reference_kind({"in-reply-to": COLLEAGUE_MAIL}, "") == ""


def test_two_absent_people_answering_one_mail_are_no_loop(tmp_path):
    """#262408 am 22.12.2026: Eine Kollegin schreibt zwei Personen, beide
    sind im Urlaub. Das wurde ein "Mailschleifen-Sammelticket"."""
    harness = Harness(tmp_path, collect=True)
    harness.outbound[SENDER] = 5050
    harness.arrive(
        _row(5001, 1001, reply_to=COLLEAGUE_MAIL),
        _row(5002, 1002, created=NOW, sender="f.muster@praxis.example",
             subject="Abwesenheit", text="Bin ab 4.1. wieder da.",
             reply_to=COLLEAGUE_MAIL))
    watch = harness.guard.watches[SENDER]
    assert watch.tickets == [5001, 5002] and not watch.confirmed
    assert harness.jobs == []
    assert harness.guard.claim(5002) == "beobachtet"    # noch keine Schleife


def test_first_replies_go_to_the_real_ticket_without_collection(tmp_path):
    """#261188 am 22.12.2026: Zwei Adressen antworten auf die Mail einer
    Kollegin, die Antworten auf die Bestätigungen fängt die Wache ab - ein
    Hinweis im Ticket, kein Sammelticket."""
    graph = FakeGraph()
    harness = Harness(tmp_path, graph=graph, collect=True)
    harness.outbound[SENDER] = 5050
    harness.origins[5050] = _row(5050, 900, headers={},
                                 sender="kunde@praxis.example")
    second = "rezeption@praxis-beispiel.example"
    harness.arrive(
        _row(5001, 1001, reply_to=COLLEAGUE_MAIL),
        _row(5002, 1002, created=NOW, sender=second, subject="Rezepte",
             text="Rezepte bitte telefonisch.", reply_to=COLLEAGUE_MAIL))
    graph.messages = [_message("AAA"), _message("BBB", sender=second)]
    harness.guard.poll_mailbox()
    harness.run_jobs()
    assert sorted(graph.deleted) == ["AAA", "BBB"]
    assert harness.client.merges == [(5001, 5050), (5002, 5050)]
    assert harness.client.updates == [] and harness.client.tags == []
    (ticket_id, _, body, _), = harness.client.comments
    assert ticket_id == 5050 and body.count("\n- ") == 2


def test_reply_to_a_mail_from_another_ticket_is_no_round(tmp_path):
    """Zwei Kolleginnen schreiben derselben Praxis aus zwei Tickets: zwei
    Abwesenheitsnotizen, aber keine Schleife."""
    graph = FakeGraph()
    harness = Harness(tmp_path, graph=graph, collect=True)
    harness.arrive(_row(5001, 1001, reply_to=COLLEAGUE_MAIL))
    harness.arrive(_row(5002, 1002, reply_to="<7.8.9@tanss-openjdk>"))
    watch = harness.guard.watches[SENDER]
    assert watch.tickets == [5001] and harness.jobs == []
    assert harness.guard.claim(5002) == ""      # Sache der Erledigung
    # dieselbe Antwort im Postfach bleibt ebenfalls liegen
    graph.messages = [_message("AAA", reply_to="<9.9.9@tanss-openjdk>")]
    harness.guard.poll_mailbox()
    assert graph.deleted == []


def test_wrong_references_do_not_hide_a_loop(tmp_path):
    """Setzt ein Autoresponder ein unbrauchbares In-Reply-To, sähe jede
    Runde wie eine Antwort auf eine andere Mail aus."""
    harness = Harness(tmp_path)
    for step in range(6):
        harness.now = NOW + 60 * step
        harness.arrive(_row(5001 + step, 1001 + step,
                            reply_to="<%d@praxis-pc>" % step))
    assert harness.guard.watches[SENDER].confirmed


def test_old_replies_after_a_restart_are_no_running_loop(tmp_path):
    """#262994 am 17.12.2026: Nach einem Neustart begann für eine Antwort
    vom Vorabend eine Wache. Zwei davon wären eine Schleife gewesen."""
    harness = Harness(tmp_path)
    harness.now = NOW + 10 * 3600
    harness.arrive(_row(5001, 1001, created=NOW),
                   _row(5002, 1002, created=NOW + 2 * 3600))
    harness.guard.expire()
    assert harness.guard.watches == {} and harness.jobs == []


def test_slow_loop_is_recognised_at_the_third_round(tmp_path, caplog):
    """Der Mailserver des Kunden braucht 13 Minuten - länger als eine
    Wache."""
    graph = FakeGraph()
    harness = Harness(tmp_path, graph=graph)
    with caplog.at_level("INFO", logger="tanss_triage.mail_loop"):
        for step in range(3):
            harness.now = NOW + 780 * step
            harness.previous[5001 + step] = 5000 + step if step else 0
            harness.guard.expire()
            harness.arrive(_row(5001 + step, 1001 + step,
                                created=harness.now))
    watch = harness.guard.watches[SENDER]
    assert watch.confirmed and watch.expires - harness.now == 2 * 780
    assert "dritte automatische Antwort in Folge" in caplog.text
    harness.now += 780
    graph.messages = [_message("AAA", received=harness.now)]
    harness.guard.expire()
    harness.guard.poll_mailbox()
    assert graph.deleted == ["AAA"]


def test_replies_to_three_contacts_are_no_slow_loop(tmp_path):
    """Dreimal schrieb jemand dazwischen - das erklärt die Antworten."""
    harness = Harness(tmp_path)
    harness.outbound[SENDER] = 5050
    for step in range(3):
        harness.now = NOW + 3600 * step
        harness.guard.expire()
        harness.arrive(_row(5001 + step, 1001 + step, created=harness.now))
    assert not harness.guard.watches[SENDER].confirmed


def test_refused_delete_is_reported_once(tmp_path, caplog):
    """Am 15.12.2026 fehlte das Schreibrecht: 566 Warnungen im Journal,
    56 Kommentare an #262635."""
    graph = FakeGraph([_message("AAA")],
                      delete_error=GraphError("verweigert", status=403))
    harness = Harness(tmp_path, graph=graph)
    harness.arrive(_row(5001, 1001))
    with caplog.at_level("WARNING", logger="tanss_triage.mail_loop"):
        for step in range(1, 5):
            harness.guard.poll_mailbox()
            harness.now = NOW + 60 * step
            harness.arrive(_row(5001 + step, 1001 + step))
            harness.run_jobs()
    assert caplog.text.count("ließ sich nicht löschen") == 1
    (_, _, body, _), = harness.client.comments
    assert NOTICE_NOT_STOPPED in body


def test_prevent_skips_what_tanss_already_has_and_own_senders(tmp_path):
    graph = FakeGraph([_message("AAA", message_id="<schon-da@kunde>"),
                       _message("BBB", sender="kollege@abasoft.de")])
    harness = _preventing(tmp_path, graph)
    harness.known.add("<schon-da@kunde>")
    harness.guard.poll_mailbox()
    assert graph.deleted == []


def test_prevent_needs_intercept():
    cfg = Config()
    cfg.tanss.username = cfg.tanss.password = "x"
    cfg.llm.provider = "none"
    cfg.mail_loop.prevent = True
    assert any("prevent = true braucht intercept" in problem
               for problem in cfg.check())


def test_preventing_polls_at_the_poll_interval(tmp_path):
    harness = _preventing(tmp_path, FakeGraph())
    settings = harness.cfg.mail_loop
    assert harness.guard._pause() == settings.poll_interval_seconds
    # während einer Wache viel öfter, und nie im festen Takt
    harness.arrive(_row(5001, 1001))
    pauses = {harness.guard._pause() for _ in range(20)}
    assert len(pauses) > 1
    assert all(0 < pause <= settings.watch_poll_seconds for pause in pauses)


# -- Auto-Antwort auf die Mail aus einem Ticket ------------------------------

COLLEAGUE_MAIL = "<190526421.404.1797434272120@tanss-openjdk>"


def test_ticket_merged_by_the_closer_is_left_alone(tmp_path):
    """Die Auto-Antwort-Erledigung hat 5001 schon in das Ticket der
    Kollegin (5050) geführt. Wird doch eine Schleife daraus, gehören die
    weiteren Tickets dorthin - 5001 gibt es nicht mehr."""
    harness = Harness(tmp_path, intercept=False)
    harness.arrive(_row(5001, 1001, reply_to=COLLEAGUE_MAIL))
    harness.guard.note_merged(5001, 5050)
    harness.arrive(_row(5002, 1002, reply_to="<best-5001@tanss.abasoft.de>"))
    harness.run_jobs()
    assert harness.client.merges == [(5002, 5050)]
    assert harness.client.comments[0][0] == 5050


def test_note_merged_ignores_unwatched_tickets(tmp_path):
    harness = Harness(tmp_path, intercept=False)
    harness.guard.note_merged(5001, 5050)
    assert harness.guard.watches == {}


def test_repeat_candidate_is_an_auto_reply_to_a_mail_from_a_ticket():
    domain = "tanss.abasoft.de"
    assert repeat_candidate(_message("a", reply_to=COLLEAGUE_MAIL), domain)
    # Antwort auf eine Eingangsbestätigung: Sache von prevent
    assert not repeat_candidate(_message("b"), domain)
    # ohne Bezug, ohne Auto-Antwort-Header
    assert not repeat_candidate(_message("c", reply_to=""), domain)
    assert not repeat_candidate(
        _message("d", reply_to=COLLEAGUE_MAIL, automatic=False), domain)


def test_repeated_reply_already_at_the_ticket_is_deleted(tmp_path, caplog):
    """Wie am 15. und 16.12.2026: Die Kollegin schrieb ein
    zweites Mal aus #252857, die Praxis-Info kam noch einmal."""
    graph = FakeGraph([_message("AAA", reply_to=COLLEAGUE_MAIL,
                                subject="Info Emailbearbeitung")])
    harness = _preventing(tmp_path, graph)
    harness.outbound[SENDER] = 5050
    harness.ticket_mails[5050] = [{"subject": "Info Emailbearbeitung",
                                   "text": TEXT}]
    with caplog.at_level("INFO", logger="tanss_triage.mail_loop"):
        harness.guard.poll_mailbox()
    assert graph.deleted == ["AAA"]
    assert "dieselbe hängt schon an Ticket 5050" in caplog.text
    # eine Stunde zurück - Mailserver halten Auto-Antworten auf
    recipients, before, since = harness.outbound_calls[0]
    assert recipients == [SENDER] and before - since == 3600


def test_first_reply_and_different_replies_stay(tmp_path):
    first = _message("AAA", reply_to=COLLEAGUE_MAIL)
    other = _message("BBB", reply_to=COLLEAGUE_MAIL, subject="Abwesenheit",
                     text="Ich bin ab Montag wieder im Haus.")
    nobody = _message("CCC", reply_to=COLLEAGUE_MAIL,
                      sender="info@andere-praxis.example")
    graph = FakeGraph([first, other, nobody])
    harness = _preventing(tmp_path, graph)
    harness.outbound[SENDER] = 5050
    harness.guard.poll_mailbox()
    assert graph.deleted == []          # noch nichts am Ticket
    harness.ticket_mails[5050] = [{"subject": "Ihre Anfrage", "text": TEXT}]
    harness.guard._handled.clear()
    harness.guard.poll_mailbox()
    assert graph.deleted == ["AAA"]     # nur die gleichlautende


def test_repeats_are_only_deleted_with_prevent(tmp_path):
    graph = FakeGraph([_message("AAA", reply_to=COLLEAGUE_MAIL)])
    harness = Harness(tmp_path, graph=graph)
    harness.outbound[SENDER] = 5050
    harness.ticket_mails[5050] = [{"subject": "Ihre Anfrage", "text": TEXT}]
    harness.guard.poll_mailbox()
    assert graph.deleted == [] and graph.listed == []


def test_closer_faster_than_the_guard_still_starts_a_watch(tmp_path):
    """Die Erledigung führte 5001 zusammen, bevor die Wache es sah. Die
    Antwort auf die Eingangsbestätigung von 5001 wird trotzdem abgefangen
    - und der Hinweis steht im Ticket der Kollegin."""
    graph = FakeGraph([
        _message("AAA", reply_to="<best-5001@tanss.abasoft.de>")])
    harness = Harness(tmp_path, graph=graph)
    mail = _row(5001, 1001, reply_to=COLLEAGUE_MAIL)
    del mail["ticket_id"], mail["created"]
    harness.guard.note_merged(5001, 5050, mail)
    assert SENDER in harness.guard.watches
    harness.guard.poll_mailbox()
    harness.run_jobs()
    assert graph.deleted == ["AAA"]
    assert harness.client.merges == []
    assert [comment[0] for comment in harness.client.comments] == [5050]
    # ein zweiter Hinweis derselben Mail ändert nichts
    harness.guard.note_merged(5001, 5050, mail)
    assert harness.guard.watches[SENDER].tickets == [5001]


# -- Sammelticket ------------------------------------------------------------

def _colleague_loop(harness):
    """Eine Kollegin schrieb aus 5050; die Antworten der Praxis erzeugen
    5001, 5002 und 5003."""
    harness.outbound[SENDER] = 5050
    harness.origins[5050] = _row(5050, 1005, headers={},
                                 sender="support@abasoft.de",
                                 subject="Ihr Drucker",
                                 text="Wir haben den Treiber getauscht.")
    harness.arrive(_row(5001, 1001), _row(5002, 1002))
    harness.run_jobs()
    harness.arrive(_row(5003, 1003))
    harness.run_jobs()


def _labelled(client):
    """(Ticket, Betreff) der Tickets, die zum Sammelticket wurden."""
    return [(ticket_id, update["title"])
            for ticket_id, update in client.updates]


def test_collection_ticket_keeps_the_real_ticket_clean(tmp_path, caplog):
    """Wie #262635 am 15.12.: Das Ticket des Kunden bekam 58 Mails. Jetzt
    bleibt dort eine Auto-Antwort; das nächste Schleifenticket wird zum
    Sammelticket, der Rest geht dort hinein. Angelegt wird nichts."""
    harness = Harness(tmp_path, intercept=False, collect=True)
    with caplog.at_level("INFO", logger="tanss_triage.mail_loop"):
        _colleague_loop(harness)
    client = harness.client
    assert client.merges == [(5001, 5050), (5003, 5002)]
    assert not hasattr(client, "create_ticket")
    # klar benannt und getaggt - Status, Zuweisung und Firma bleiben
    assert _labelled(client) == [
        (5002, "Mailschleifen-Sammelticket %s - akuter Handlungsbedarf"
         % SENDER)]
    update = client.updates[0][1]
    assert update["content"].startswith("Von TANSS-Triage zum Sammelticket")
    assert "AKUTER HANDLUNGSBEDARF" in update["content"]
    assert "#5050" in update["content"]
    assert update["content"].endswith(
        "--- Text der automatischen Antwort ---\n" + TEXT)
    assert update["statusId"] == 1 and update["assignedToEmployeeId"] == 0
    assert update["companyId"] == 369
    assert client.tags == [(5002, 54)]
    # ein Hinweis im Ticket des Kunden, mit Verweis
    assert [comment[0] for comment in client.comments] == [5050]
    assert "Sammelticket der Schleife: #5002" in client.comments[0][2]
    assert ("Ticket 5002 ist jetzt das Sammelticket (Tag Interne-IT)"
            in caplog.text)
    # und die anderen Module lassen es in Ruhe - auch nach einem Neustart
    assert harness.guard.is_collection(5002)
    assert harness.guard.claim(5002) == "Schleife"
    restarted = Harness(tmp_path, intercept=False, collect=True)
    assert restarted.guard.is_collection(5002)
    assert restarted.guard.claim(5002) == "Schleife"
    assert restarted.guard.loop_ticket_reason(5002)
    assert not restarted.guard.is_collection(5050)


def test_reply_already_in_the_real_ticket_makes_the_next_the_collection(
        tmp_path):
    """Die Auto-Antwort-Erledigung hat 5001 schon ins Ticket der Kollegin
    geführt - 5002 wird Sammelticket, und das Ticket der Kollegin erfährt
    davon, obwohl nichts zusammenzuführen war."""
    harness = Harness(tmp_path, intercept=False, collect=True)
    harness.outbound[SENDER] = 5050
    harness.arrive(_row(5001, 1001, reply_to=COLLEAGUE_MAIL))
    harness.guard.note_merged(5001, 5050)
    harness.arrive(_row(5002, 1002))
    harness.run_jobs()
    assert harness.client.merges == []
    assert harness.guard.is_collection(5002)
    assert [comment[0] for comment in harness.client.comments] == [5050]
    assert "Sammelticket der Schleife: #5002" in harness.client.comments[0][2]
    harness.arrive(_row(5003, 1003))
    harness.run_jobs()
    assert harness.client.merges == [(5003, 5002)]
    # dasselbe, wenn die Wache es nur aus der Datenbank weiß
    (tmp_path / "db").mkdir()
    harness = Harness(tmp_path / "db", intercept=False, collect=True)
    harness.outbound[SENDER] = 5050
    harness.origins[5050] = _row(5050, 1005, headers={},
                                 sender="support@abasoft.de")
    harness.ticket_mails[5050] = [{"subject": "Ihre Anfrage", "text": TEXT}]
    harness.arrive(_row(5001, 1001), _row(5002, 1002))
    harness.run_jobs()
    assert harness.guard.is_collection(5001)
    assert harness.client.merges == [(5002, 5001)]


def test_auto_reply_original_becomes_the_collection(tmp_path, caplog):
    """Wie #262699: Niemand, den wir kennen, löste die
    Schleife aus - das erste Schleifenticket ist das Originalticket und
    wird selbst zum Sammelticket."""
    harness = Harness(tmp_path, intercept=False, collect=True)
    harness.origins[5001] = _row(5001, 1001)
    with caplog.at_level("INFO", logger="tanss_triage.mail_loop"):
        harness.arrive(_row(5001, 1001), _row(5002, 1002))
        harness.run_jobs()
        harness.arrive(_row(5003, 1003))
        harness.run_jobs()
    client = harness.client
    assert client.merges == [(5002, 5001), (5003, 5001)]
    assert _labelled(client) == [(5001, build_collection(SENDER)[0])]
    assert client.updates[0][1]["statusId"] == 1        # Status bleibt
    assert "#" not in client.updates[0][1]["content"]   # kein anderes Ticket
    assert client.tags == [(5001, 54)]
    assert harness.guard.is_collection(5001)
    assert "Ticket 5001 ist jetzt das Sammelticket" in caplog.text


def test_revived_loop_reuses_its_collection(tmp_path):
    harness = Harness(tmp_path, intercept=False, collect=True)
    _colleague_loop(harness)
    harness.now += 11 * 60
    harness.guard.expire()
    harness.client.merges.clear()
    harness.outbound.clear()            # die Kollegin schrieb nicht erneut
    harness.now += 20 * 60
    created = harness.now
    harness.arrive(_row(5010, 1010, created=created))
    harness.now += 60
    harness.arrive(_row(5011, 1011, created=created + 60))
    harness.run_jobs()
    assert harness.client.merges == [(5010, 5002), (5011, 5002)]
    assert _labelled(harness.client) == [
        (5002, build_collection(SENDER)[0])]            # nur das eine Mal


def test_unfit_loop_ticket_goes_to_the_original(tmp_path, caplog):
    """5002 lässt sich nicht lesen: Es geht wie früher ins Ticket der
    Kollegin, und 5003 wird Sammelticket."""
    harness = Harness(tmp_path, intercept=False, collect=True)
    harness.client.unreadable.add(5002)
    _colleague_loop(harness)
    assert harness.client.merges == [(5001, 5050), (5002, 5050)]
    assert harness.guard.is_collection(5003)
    assert not harness.guard.is_collection(5002)
    assert "Ticket 5002 nicht lesbar" in caplog.text


def test_collection_without_label_still_collects(tmp_path, caplog):
    """TANSS lehnt das Umbenennen ab: Gesammelt wird trotzdem dort."""
    error = TanssApiError("PUT -> HTTP 500", status=500)
    harness = Harness(tmp_path, intercept=False, collect=True,
                      client=FakeClient(update_error=error))
    _colleague_loop(harness)
    assert harness.client.merges == [(5001, 5050), (5003, 5002)]
    assert harness.guard.is_collection(5002)
    assert "ließ sich nicht als Sammelticket kennzeichnen" in caplog.text


def test_collection_gets_a_company_if_it_has_none(tmp_path):
    harness = Harness(tmp_path, intercept=False, collect=True)
    harness.client.companies[5002] = 0
    _colleague_loop(harness)
    assert harness.client.updates[0][1]["companyId"] == 100000


def test_collection_needs_merging_and_can_be_switched_off(tmp_path):
    harness = Harness(tmp_path, intercept=False, collect=True)
    harness.cfg.mail_loop.merge = False
    _colleague_loop(harness)
    assert harness.client.updates == [] and harness.client.merges == []
    (tmp_path / "off").mkdir()
    harness = Harness(tmp_path / "off", intercept=False)
    _colleague_loop(harness)
    assert harness.client.updates == [] and harness.client.tags == []
    assert harness.client.merges == [(5001, 5050), (5002, 5050),
                                     (5003, 5050)]


def test_dry_run_changes_no_ticket(tmp_path, caplog):
    harness = Harness(tmp_path, intercept=False, collect=True, dry_run=True)
    with caplog.at_level("INFO", logger="tanss_triage.mail_loop"):
        _colleague_loop(harness)
    client = harness.client
    assert client.updates == [] and client.tags == [] and client.merges == []
    assert not harness.guard.is_collection(5002)
    assert "Ticket 5001 würde in #5050 zusammengeführt" in caplog.text
    assert "Ticket 5002 würde zum Sammelticket" in caplog.text
    assert "Ticket 5003 würde in #5002 zusammengeführt" in caplog.text


def test_later_notices_go_to_the_collection(tmp_path):
    """Mit Postfach: Der erste Hinweis steht im Ticket des Kunden, jeder
    weitere im Sammelticket."""
    graph = FakeGraph()
    harness = Harness(tmp_path, graph=graph, collect=True)
    harness.outbound[SENDER] = 5050
    harness.origins[5050] = _row(5050, 1005, headers={},
                                 sender="support@abasoft.de")
    harness.arrive(_row(5001, 1001), _row(5002, 1002))
    harness.run_jobs()
    graph.messages.append(_message("AAA"))
    harness.guard.poll_mailbox()
    harness.run_jobs()
    assert graph.deleted == ["AAA"]
    assert [comment[0] for comment in harness.client.comments] == [5050, 5002]


def test_build_collection_names_the_real_ticket():
    title, content = build_collection("info@praxis.example", 5050)
    assert title.startswith("Mailschleifen-Sammelticket info@praxis.example")
    assert title.endswith("akuter Handlungsbedarf")
    assert "#5050" in content and "keine Leistung" in content
    assert "#" not in build_collection("info@praxis.example")[1]


def test_single_loop_ticket_needs_no_collection(tmp_path):
    """Die Wache fängt die zweite Antwort im Postfach ab: Nur 5001 ist
    zusammenzuführen, und das bleibt im Ticket der Kollegin."""
    graph = FakeGraph()
    harness = Harness(tmp_path, graph=graph, collect=True)
    harness.outbound[SENDER] = 5050
    harness.origins[5050] = _row(5050, 1005, headers={},
                                 sender="support@abasoft.de")
    harness.arrive(_row(5001, 1001))
    graph.messages.append(_message("AAA"))
    harness.guard.poll_mailbox()
    harness.run_jobs()
    assert graph.deleted == ["AAA"]
    assert harness.client.merges == [(5001, 5050)]
    assert harness.client.updates == [] and harness.client.tags == []
    assert "Sammelticket" not in harness.client.comments[0][2]
    # TANSS ist beim nächsten Mal schneller: jetzt wird 5002 Sammelticket,
    # und das Ticket der Kollegin erfährt davon - einmal.
    harness.arrive(_row(5002, 1002))
    harness.run_jobs()
    harness.arrive(_row(5003, 1003))
    harness.run_jobs()
    assert harness.client.merges == [(5001, 5050), (5003, 5002)]
    assert [comment[0] for comment in harness.client.comments] == [
        5050, 5050]
    assert "Sammelticket der Schleife: #5002" in harness.client.comments[1][2]


def test_closed_auto_reply_original_is_not_the_collection(tmp_path):
    """Das erste Schleifenticket ist schon erledigt (jemand hat es
    geschlossen): Umbenennen ließe TANSS nicht zu, und "offen" wäre es
    auch nicht - das nächste Schleifenticket wird Sammelticket."""
    harness = Harness(tmp_path, intercept=False, collect=True)
    harness.origins[5001] = _row(5001, 1001)
    harness.client.statuses[5001] = 1000
    harness.arrive(_row(5001, 1001), _row(5002, 1002))
    harness.run_jobs()
    assert harness.client.merges == []
    assert _labelled(harness.client) == [
        (5002, build_collection(SENDER)[0])]
    assert harness.guard.is_collection(5002)
    assert not harness.guard.is_collection(5001)
    harness.arrive(_row(5003, 1003))
    harness.run_jobs()
    assert harness.client.merges == [(5003, 5002)]


def test_mail_at_the_collection_starts_no_watch(tmp_path):
    """Nach einem Neustart sieht die Wache die letzten Mails noch einmal;
    die erste Mail des Sammeltickets ist eine Schleifenmail."""
    harness = Harness(tmp_path, intercept=False, collect=True)
    _colleague_loop(harness)
    restarted = Harness(tmp_path, intercept=False, collect=True)
    restarted.arrive(_row(5002, 1002))
    assert restarted.guard.watches == {}
    restarted.arrive(_row(5020, 1020))
    assert list(restarted.guard.watches) == [SENDER]


def test_remembered_collection_survives_a_quiet_revival(tmp_path):
    """Die Schleife lebt auf, die Wache fängt aber alles ab - das
    Sammelticket bleibt für das nächste Mal vermerkt."""
    harness = Harness(tmp_path, intercept=False, collect=True)
    _colleague_loop(harness)
    harness.now += 11 * 60
    harness.guard.expire()
    harness.outbound.clear()
    harness.now += 20 * 60
    harness.arrive(_row(5010, 1010, created=harness.now))
    harness.now += 11 * 60
    harness.guard.expire()              # blieb bei der einen Antwort
    assert harness.guard._remembered(SENDER, harness.now)[2] == 5002
