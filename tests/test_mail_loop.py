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
Letzte Änderung: 2026-12-14
"""

from types import SimpleNamespace

from tanss_triage.config import Config
from tanss_triage.graph import GraphError
from tanss_triage.mail_loop import (CURSOR, NOTICE_NOT_STOPPED, NOTICE_TITLE,
                                    PREVENT_REASON, prevent_reason,
                                    SKIP_REASON, MailLoopGuard,
                                    belongs_to_loop, build_notice)
from tanss_triage.state import State
from tanss_triage.tanss_client import TanssApiError

NOW = 1_796_000_000
SENDER = "info@praxis-beispiel.example"
VACATION = {"auto-submitted": "auto-replied (vacation)"}
TEXT = ("Vielen Dank für Ihre Nachricht. Unsere Praxis ist vom 23.11. bis "
        "04.12.2026 geschlossen. In dringenden Fällen wenden Sie sich bitte "
        "an die Vertretung. Ihr Praxisteam")


def _row(ticket_id, mail_id, created=NOW, sender=SENDER, headers=VACATION,
         subject="Ihre Anfrage", text=TEXT, reply_to=""):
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
    def __init__(self, merge_error=None):
        self.merge_error = merge_error
        self.merges = []
        self.comments = []

    def merge_tickets(self, source_id, destination_id):
        if self.merge_error:
            raise self.merge_error
        self.merges.append((source_id, destination_id))

    def post_comment(self, ticket_id, title, content, internal=True):
        self.comments.append((ticket_id, title, content, internal))


class Harness:
    """Wache mit gefakter Datenbank, Graph, Client und Uhr."""

    def __init__(self, tmp_path, graph=None, client=None, dry_run=False,
                 intercept=True):
        self.cfg = Config()
        self.cfg.state.db_path = str(tmp_path / "state.db")
        self.cfg.mail_loop.enabled = True
        self.cfg.mail_loop.intercept = intercept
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
    assert watch.tickets == [5001, 5002] and watch.confirmed
    assert len(harness.jobs) == 1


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
    harness.arrive(_row(5002, 1002, headers={}))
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
    assert [comment[0] for comment in harness.client.comments] == [5000, 5000]
    first, second = (comment[2] for comment in harness.client.comments)
    assert "Zusammengeführt: #5001, #5002" in first
    assert "Abgefangen" in second and "Zusammengeführt" not in second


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
    assert len(harness.client.comments) == 2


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
    graph = FakeGraph([_message("AAA")])
    harness = _preventing(tmp_path, graph)
    harness.outbound[SENDER] = 5050
    harness.guard.poll_mailbox()
    assert graph.deleted == []
    assert harness.outbound_calls[0][0] == [SENDER]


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
    assert harness.guard._pause() == harness.cfg.mail_loop.poll_interval_seconds
