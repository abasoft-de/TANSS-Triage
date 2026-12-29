"""
Usage: pytest tests/test_auto_reply.py

Autor: SO, (c) abasoft GmbH 2026-12-10
Datei: test_auto_reply.py
Beschreibung: Prüft die Erledigung automatischer Antworten: Erkennen am
              Header (ohne Unzustellbarkeit, Systemabsender, eigene
              Absender), Vormerken und Wartezeit, Vorrang der
              Schleifen-Wache, Schließen mit Leistung und Zuweisung, die
              Fälle, in denen das Ticket bleibt, das Urteil
              "autoantwort" der Mail-Triage und das Zusammenführen ins
              Ticket, aus dem dem Absender kurz zuvor geschrieben wurde.
Letzte Änderung: 2026-12-23
"""

import json

from tanss_triage.auto_reply import (REASON_HEADER, REASON_LLM,
                                     AutoReplyCloser, is_bounce, item_key)
from tanss_triage.config import Config
from tanss_triage.mail_loop import MailLoopGuard, Watch
from tanss_triage.mail_triage import (DETAIL_AUTO_REPLY, MAIL_SCHEMA,
                                      MailTriager, build_mail_system_prompt,
                                      parse_mail_triage)
from tanss_triage.state import State
from tanss_triage.tanss_client import TanssApiError

API_USER = 10468
PATIENT_INFO = ("WARNUNG: EXTERNE NACHRICHT - Bitte seien Sie vorsichtig!\n"
                "Guten Tag,\nAllgemeine Informationen für unsere Patienten,\n"
                "Rezepte werden innerhalb eines Tages auf Ihrer "
                "Versichertenkarte gespeichert. Überweisungen liegen nach "
                "zwei Werktagen zur Abholung bereit.\nMit freundlichen "
                "Grüßen\nIhr Praxisteam")
AUTO_REPLY_MAIL = {"mail_id": 950, "sender": "kontakt@praxis-beispiel.example",
                   "subject": "Ihre Mail an die Praxis Beispiel",
                   "text": PATIENT_INFO, "inbound": "Y",
                   "headers": {"auto-submitted": "auto-replied"}}
UNMARKED_MAIL = dict(AUTO_REPLY_MAIL, subject="", headers={})
TICKET = {"id": 6020, "title": "Email-Antwort", "content": PATIENT_INFO,
          "companyId": 134, "statusId": 2, "assignedToEmployeeId": 0}


class FakeClient:
    def __init__(self, ticket=TICKET, error=None, support_error=None,
                 update_error=None, merge_error=None):
        self.ticket = ticket
        self.error = error
        self.support_error = support_error
        self.update_error = update_error
        self.merge_error = merge_error
        self.supports = []
        self.updates = []
        self.merges = []

    def merge_tickets(self, source_id, destination_id):
        if self.merge_error:
            raise self.merge_error
        self.merges.append((source_id, destination_id))

    def get_ticket(self, ticket_id):
        if self.error:
            raise self.error
        return dict(self.ticket) if self.ticket else self.ticket

    def current_employee_id(self):
        return API_USER

    def create_support(self, support):
        if self.support_error:
            raise self.support_error
        self.supports.append(support)

    def update_ticket(self, ticket_id, ticket):
        if self.update_error:
            raise self.update_error
        self.updates.append((ticket_id, ticket))


def _closer(tmp_path, client=None, mail=AUTO_REPLY_MAIL, claim="",
            delay=0, dry_run=False, reply_origin=None, on_merged=None):
    cfg = Config()
    cfg.state.db_path = str(tmp_path / "state.db")
    cfg.tanss.base_url = "https://tanss.abasoft.de"
    cfg.auto_reply.delay_minutes = delay
    cfg.dry_run = dry_run
    state = State(cfg.state.db_path)
    client = client or FakeClient()
    closer = AutoReplyCloser(cfg=cfg, client=client, state=state,
                             origin_lookup=lambda ticket_id: mail,
                             loop_claim=lambda ticket_id: claim,
                             reply_origin=reply_origin, on_merged=on_merged)
    return closer, client, state


# -- Erkennen ----------------------------------------------------------------

def test_header_marked_patient_info_is_recognised(tmp_path):
    closer, _, _ = _closer(tmp_path)
    assert closer.header_reason(AUTO_REPLY_MAIL) == REASON_HEADER
    vacation = dict(AUTO_REPLY_MAIL, subject="Abwesenheitsnotiz",
                    headers={"auto-submitted": "auto-replied (vacation)"})
    assert closer.header_reason(vacation) == REASON_HEADER
    precedence = dict(AUTO_REPLY_MAIL, headers={"precedence": "auto_reply"})
    assert closer.header_reason(precedence) == REASON_HEADER


def test_notifications_bounces_and_own_senders_are_left_alone(tmp_path):
    closer, _, _ = _closer(tmp_path)
    generated = dict(AUTO_REPLY_MAIL,
                     headers={"auto-submitted": "auto-generated"})
    bounce = dict(AUTO_REPLY_MAIL,
                  sender="MAILER-DAEMON@tele-x-1.abasoft-gmbh.de",
                  subject="Undelivered Mail Returned to Sender")
    bounce_subject = dict(AUTO_REPLY_MAIL,
                          subject="Unzustellbar: Ihre Anfrage")
    colleague = dict(AUTO_REPLY_MAIL, sender="ae@abasoft.de",
                     subject="Automatische Antwort: Termin")
    outbound = dict(AUTO_REPLY_MAIL, inbound="N")
    for mail in (generated, bounce, bounce_subject, colleague, outbound,
                 UNMARKED_MAIL, {}, None):
        assert closer.header_reason(mail) == ""
    closer.cfg.system_mails.senders = ["praxis-beispiel.example"]
    assert closer.header_reason(AUTO_REPLY_MAIL) == ""


def test_bounce_rule():
    assert is_bounce({"sender": "postmaster@example.de", "subject": "x"})
    assert is_bounce({"sender": "a@b.de",
                      "subject": "Delivery Status Notification (Failure)"})
    assert not is_bounce({"sender": "info@praxis.example",
                          "subject": "Rückmeldung zu Ihrer E-Mail"})


# -- Vormerken und Wartezeit -------------------------------------------------

def test_header_auto_reply_is_only_scheduled(tmp_path):
    closer, client, state = _closer(tmp_path, delay=15)
    closer.consider(6020)
    assert state.is_pending(item_key(6020))
    assert client.supports == [] and client.updates == []
    # Wartezeit läuft noch
    assert closer.due_tickets() == []


def test_due_after_the_delay(tmp_path):
    closer, _, _ = _closer(tmp_path, delay=0)
    closer.consider(6020)
    assert closer.due_tickets() == [6020]


def test_scheduled_once_and_never_again_after_closing(tmp_path):
    closer, client, state = _closer(tmp_path)
    closer.consider(6020)
    closer.process_ticket(6020)
    assert state.is_done(item_key(6020))
    closer.consider(6020)
    closer.schedule(6020, REASON_LLM)
    assert not state.is_pending(item_key(6020))
    assert closer.due_tickets() == [] and len(client.supports) == 1


def test_unmarked_mail_is_not_scheduled_by_header_check(tmp_path):
    closer, _, state = _closer(tmp_path, mail=UNMARKED_MAIL)
    closer.consider(6020)
    assert not state.is_pending(item_key(6020))


def test_database_outage_schedules_nothing(tmp_path):
    closer, _, state = _closer(tmp_path, mail=None)
    closer.consider(6020)
    assert not state.is_pending(item_key(6020))


def test_dry_run_schedules_and_closes_nothing(tmp_path):
    closer, client, state = _closer(tmp_path, dry_run=True)
    closer.consider(6020)
    assert not state.is_pending(item_key(6020))
    closer.process_ticket(6020)
    assert client.supports == [] and client.updates == []
    assert not state.is_done(item_key(6020))


def test_switched_off(tmp_path):
    closer, _, state = _closer(tmp_path)
    closer.cfg.auto_reply.enabled = False
    closer.consider(6020)
    assert not state.is_pending(item_key(6020))
    assert closer.due_tickets() == []


# -- Schließen ---------------------------------------------------------------

def test_closes_with_support_and_assigns_itself(tmp_path):
    closer, client, state = _closer(tmp_path)
    closer.consider(6020)
    closer.process_ticket(6020)
    support, = client.supports
    assert support["ticketId"] == 6020 and support["typeId"] == 55
    assert support["duration"] == 0 and support["internal"] is True
    assert support["companyId"] == 134 and support["employeeId"] == API_USER
    assert support["text"].startswith("Automatische Rückantwort")
    (ticket_id, update), = client.updates
    assert ticket_id == 6020 and update["statusId"] == 1000
    assert update["assignedToEmployeeId"] == API_USER
    assert update["companyId"] == 134
    assert state.detail(item_key(6020)) == "geschlossen"


def test_ticket_without_company_gets_the_fallback(tmp_path):
    client = FakeClient(ticket=dict(TICKET, companyId=0))
    closer, client, _ = _closer(tmp_path, client=client)
    closer.process_ticket(6020)
    assert client.supports[0]["companyId"] == 100000
    assert client.updates[0][1]["companyId"] == 100000


def test_loop_guard_watching_postpones_closing(tmp_path):
    closer, client, state = _closer(tmp_path, claim="beobachtet")
    closer.consider(6020)
    closer.process_ticket(6020)
    assert client.supports == [] and client.updates == []
    assert state.is_pending(item_key(6020))
    assert closer.due_tickets() == [6020]       # nächster Zyklus


def test_loop_ticket_is_left_to_the_guard(tmp_path):
    closer, client, state = _closer(tmp_path, claim="Schleife")
    closer.consider(6020)
    closer.process_ticket(6020)
    assert client.supports == [] and client.updates == []
    assert state.detail(item_key(6020)) == "Sache der Schleifen-Wache"


def test_merged_or_handled_tickets_stay(tmp_path):
    cases = [
        FakeClient(error=TanssApiError("GET -> HTTP 404", status=404)),
        FakeClient(ticket=dict(TICKET, statusId=1000)),
        FakeClient(ticket=dict(TICKET, statusId=4)),
        FakeClient(ticket=dict(TICKET, assignedToEmployeeId=3071)),
    ]
    for number, client in enumerate(cases):
        folder = tmp_path / str(number)
        folder.mkdir()
        closer, client, state = _closer(folder, client=client)
        closer.consider(6020)
        closer.process_ticket(6020)
        assert client.supports == [] and client.updates == []
        assert state.is_done(item_key(6020))


def test_ticket_already_assigned_to_the_program_is_closed(tmp_path):
    client = FakeClient(ticket=dict(TICKET, assignedToEmployeeId=API_USER))
    closer, client, _ = _closer(tmp_path, client=client)
    closer.process_ticket(6020)
    assert len(client.supports) == 1 and len(client.updates) == 1


def test_failed_support_keeps_the_ticket_open_and_retries(tmp_path):
    client = FakeClient(support_error=TanssApiError("POST -> HTTP 500",
                                                    status=500))
    closer, client, state = _closer(tmp_path, client=client)
    closer.consider(6020)
    closer.process_ticket(6020)
    assert client.updates == [] and not state.is_done(item_key(6020))
    assert state.attempts(item_key(6020)) == 1
    assert closer.due_tickets() == [6020]


def test_api_outage_is_retried(tmp_path):
    client = FakeClient(error=TanssApiError("GET -> HTTP 502", status=502))
    closer, _, state = _closer(tmp_path, client=client)
    closer.consider(6020)
    closer.process_ticket(6020)
    assert state.attempts(item_key(6020)) == 1
    assert closer.due_tickets() == [6020]


def test_failed_status_change_is_not_repeated(tmp_path):
    client = FakeClient(update_error=TanssApiError("PUT -> HTTP 500",
                                                   status=500))
    client.get_ticket = lambda ticket_id: dict(TICKET)
    closer, client, state = _closer(tmp_path, client=client)
    closer.process_ticket(6020)
    assert len(client.supports) == 1
    assert state.detail(item_key(6020)) == (
        "Leistung angelegt, Schließen gescheitert")


# -- Schleifen-Wache ---------------------------------------------------------

def _guard(tmp_path, enabled=True):
    cfg = Config()
    cfg.mail_loop.enabled = enabled
    jobs = []
    guard = MailLoopGuard(cfg=cfg, state=State(str(tmp_path / "s.db")),
                          graph=None, client=None,
                          enqueue=lambda handler, payload: jobs.append(
                              payload), lookups=None)
    return guard, jobs


def test_guard_claims_watched_and_loop_tickets(tmp_path):
    guard, jobs = _guard(tmp_path)
    watch = Watch(sender="kontakt@praxis-beispiel.example", since=0,
                  expires=10 ** 12, first={"ticket_id": 6020})
    watch.silent = False
    watch.tickets.append(6020)
    watch.rounds.append(0)
    guard.watches[watch.sender] = watch
    assert guard.claim(6020) == "beobachtet"
    assert guard.claim(6021) == ""
    # zweites Ticket: Schleife bestätigt, beide gehören ihr
    watch.tickets.append(6021)
    watch.rounds.append(60)
    with guard._lock:
        guard._report(watch)
    assert jobs
    guard.watches.clear()
    assert guard.claim(6020) == "Schleife"
    assert guard.claim(6021) == "Schleife"


def test_switched_off_guard_claims_nothing(tmp_path):
    guard, _ = _guard(tmp_path, enabled=False)
    guard._loop_tickets.add(6020)
    assert guard.claim(6020) == ""


# -- Urteil der Mail-Triage --------------------------------------------------

AUTO_REPLY_ANSWER = json.dumps({"art": "autoantwort", "betreff": "",
                                "beschreibung": "", "melder_id": None,
                                "praxisausfall": False})


class FakeLlm:
    def __init__(self, answer):
        self.answer = answer
        self.calls = 0

    def complete(self, system, user, schema=None):
        self.calls += 1
        return self.answer


def test_mail_prompt_and_schema_know_the_auto_reply():
    prompt = build_mail_system_prompt()
    assert '"autoantwort"' in prompt
    assert "allgemeine\n  Informationen für Patienten" in prompt
    assert "autoantwort" in MAIL_SCHEMA["properties"]["art"]["enum"]


def test_parser_reads_the_auto_reply():
    result = parse_mail_triage(AUTO_REPLY_ANSWER)
    assert result.art == "autoantwort" and result.automatisch
    assert result.betreff == "" and result.beschreibung == ""
    # ein Systemabsender antwortet keinem Menschen
    assert parse_mail_triage(AUTO_REPLY_ANSWER,
                             system_sender=True).art == "automatik"


def _triager(tmp_path, answer, mail=UNMARKED_MAIL):
    cfg = Config()
    cfg.state.db_path = str(tmp_path / "state.db")
    state = State(cfg.state.db_path)
    client = FakeClient()
    scheduled = []
    triager = MailTriager(cfg=cfg, client=client, llm=FakeLlm(answer),
                          state=state, origin_lookup=lambda ticket_id: mail,
                          schedule_auto_reply=lambda ticket_id, reason:
                          scheduled.append((ticket_id, reason)))
    return triager, client, state, scheduled


def test_mail_triage_schedules_an_unmarked_auto_reply(tmp_path):
    triager, client, state, scheduled = _triager(tmp_path, AUTO_REPLY_ANSWER)
    triager.process_ticket(6020)
    assert scheduled == [(6020, REASON_LLM)]
    assert client.updates == []                 # Betreff bleibt
    assert state.detail("mailtriage:6020") == DETAIL_AUTO_REPLY
    # keine Systemmeldung - die Bündelung lässt es in Ruhe
    assert not triager.judged_automatic(6020)


def test_mail_triage_leaves_header_marked_auto_replies_to_the_closer(
        tmp_path):
    triager, _, _, scheduled = _triager(tmp_path, AUTO_REPLY_ANSWER,
                                        mail=AUTO_REPLY_MAIL)
    triager.process_ticket(6020)
    assert triager.llm.calls == 0 and scheduled == []


def test_whole_way_from_triage_to_closed_ticket(tmp_path):
    closer, client, state = _closer(tmp_path, mail=UNMARKED_MAIL)
    triager = MailTriager(cfg=closer.cfg, client=client,
                          llm=FakeLlm(AUTO_REPLY_ANSWER), state=state,
                          origin_lookup=lambda ticket_id: UNMARKED_MAIL,
                          schedule_auto_reply=closer.schedule)
    closer.consider(6020)                       # kein Header: nichts
    triager.process_ticket(6020)
    assert closer.due_tickets() == [6020]
    closer.process_ticket(6020)
    assert client.updates[-1][1]["statusId"] == 1000
    assert client.updates[-1][1]["assignedToEmployeeId"] == API_USER


def test_merged_ticket_without_mail_is_not_closed(tmp_path):
    """Wie #262685: Die Wache führte das Schleifenticket zusammen und
    startete danach neu - ihre Merkliste war leer, die Vormerkung nicht.
    Die Mail hängt jetzt am Zielticket."""
    closer, client, state = _closer(tmp_path, mail={})
    closer.process_ticket(5001)
    assert client.supports == [] and client.updates == []
    assert "zusammengeführt" in state.detail("autoreply:5001")


def test_support_refused_for_a_merged_ticket_counts_as_done(tmp_path):
    error = TanssApiError(
        'POST /api/v1/supports -> HTTP 404: {"error":{"field":"ticketId",'
        '"value":5001,"text":"SUPPORT_VALIDATION_ERROR_WRONG_VALUE"}}',
        status=404)
    closer, client, state = _closer(tmp_path,
                                    client=FakeClient(support_error=error))
    closer.process_ticket(5001)
    assert client.updates == []
    assert "zusammengeführt" in state.detail("autoreply:5001")


def test_database_outage_postpones_closing(tmp_path):
    closer, client, state = _closer(tmp_path, mail=None)
    closer.process_ticket(5001)
    assert client.supports == []
    assert not state.is_done("autoreply:5001")


# -- ins Ursprungsticket zusammenführen -------------------------------------

# Wie #262994 (16.12.2026): Eine Kollegin schrieb der Praxis aus Ticket
# 5050, deren Postfach antwortete automatisch - als neues Ticket 6020.
REPLY_TO_COLLEAGUE = dict(
    AUTO_REPLY_MAIL, subject="Info Emailbearbeitung",
    headers={"auto-submitted": "auto-replied",
             "in-reply-to": "<190526421.404.1797434272120@tanss-openjdk>"})


def _origin(target=5050, calls=None):
    def reply_origin(mail_id, sender, reference):
        if calls is not None:
            calls.append((mail_id, sender, reference))
        return target
    return reply_origin


def test_reply_to_a_colleague_is_merged_into_her_ticket_at_once(tmp_path):
    calls, noted = [], []
    closer, client, state = _closer(
        tmp_path, mail=REPLY_TO_COLLEAGUE, delay=15, claim="beobachtet",
        reply_origin=_origin(calls=calls),
        on_merged=lambda ticket_id, target, mail: noted.append(
            (ticket_id, target, mail["mail_id"])))
    assert closer.consider(6020) is True
    assert client.merges == [(6020, 5050)]
    assert calls == [(950, "kontakt@praxis-beispiel.example",
                      "<190526421.404.1797434272120@tanss-openjdk>")]
    # erledigt, nicht vorgemerkt - und die Wache weiß Bescheid
    assert state.is_done(item_key(6020))
    assert "#5050" in state.detail(item_key(6020))
    assert not state.is_pending(item_key(6020))
    assert noted == [(6020, 5050, 950)]
    assert client.supports == [] and client.updates == []
    # ein zweiter Blick fasst nichts mehr an
    assert closer.consider(6020) is False
    assert client.merges == [(6020, 5050)]


def test_reply_to_a_tanss_confirmation_is_not_merged(tmp_path):
    """Die Eingangsbestätigung schrieb kein Mensch - schließen wie bisher."""
    calls = []
    confirmation = dict(REPLY_TO_COLLEAGUE, headers={
        "auto-submitted": "auto-replied",
        "in-reply-to": "<y0EfzI1QpD8sDmoj@TANSS.abasoft.de>"})
    no_reference = dict(REPLY_TO_COLLEAGUE,
                        headers={"auto-submitted": "auto-replied"})
    for number, mail in enumerate((confirmation, no_reference)):
        (tmp_path / str(number)).mkdir()
        closer, client, state = _closer(tmp_path / str(number), mail=mail,
                                        reply_origin=_origin(calls=calls))
        assert closer.consider(6020) is False
        assert client.merges == [] and calls == []
        assert state.is_pending(item_key(6020))


def test_without_an_origin_ticket_the_reply_is_closed_as_before(tmp_path):
    for number, target in enumerate((0, None, 6020)):
        # kein Treffer, Datenbank weg, das Ticket selbst
        (tmp_path / str(number)).mkdir()
        closer, client, state = _closer(tmp_path / str(number),
                                        mail=REPLY_TO_COLLEAGUE,
                                        reply_origin=_origin(target))
        assert closer.consider(6020) is False
        assert client.merges == []
        assert state.is_pending(item_key(6020))
        closer.process_ticket(6020)
        assert len(client.supports) == 1


def test_refused_merge_falls_back_to_closing(tmp_path):
    refused = TanssApiError("PUT /api/v1/tickets/6020/merge/5050 -> HTTP "
                            "403: CANT_CHANGE_CLOSED_TICKETS", status=403)
    closer, client, state = _closer(tmp_path, mail=REPLY_TO_COLLEAGUE,
                                    client=FakeClient(merge_error=refused),
                                    reply_origin=_origin())
    assert closer.consider(6020) is False
    assert state.is_pending(item_key(6020))


def test_failing_lookup_falls_back_to_closing(tmp_path):
    def broken(mail_id, sender, reference):
        raise RuntimeError("Datenbank")
    closer, client, state = _closer(tmp_path, mail=REPLY_TO_COLLEAGUE,
                                    reply_origin=broken)
    assert closer.consider(6020) is False
    assert client.merges == [] and state.is_pending(item_key(6020))


def test_merging_can_be_switched_off_and_needs_the_lookup(tmp_path):
    (tmp_path / "off").mkdir()
    closer, client, state = _closer(tmp_path / "off",
                                    mail=REPLY_TO_COLLEAGUE,
                                    reply_origin=_origin())
    closer.cfg.auto_reply.merge_into_origin = False
    assert closer.consider(6020) is False
    assert client.merges == [] and state.is_pending(item_key(6020))
    # ohne Nachschlagen (Einzellauf ohne Datenbank-Anbindung)
    (tmp_path / "bare").mkdir()
    closer, client, state = _closer(tmp_path / "bare",
                                    mail=REPLY_TO_COLLEAGUE)
    assert closer.consider(6020) is False
    assert client.merges == []


def test_loop_ticket_is_not_merged_by_the_closer(tmp_path):
    closer, client, _ = _closer(tmp_path, mail=REPLY_TO_COLLEAGUE,
                                claim="Schleife", reply_origin=_origin())
    assert closer.consider(6020) is False
    assert client.merges == []


def test_dry_run_merges_nothing(tmp_path):
    closer, client, state = _closer(tmp_path, mail=REPLY_TO_COLLEAGUE,
                                    dry_run=True, reply_origin=_origin())
    assert closer.consider(6020) is False
    assert client.merges == []
    assert not state.is_done(item_key(6020))


def test_plain_mail_is_never_looked_up(tmp_path):
    calls = []
    plain = dict(REPLY_TO_COLLEAGUE,
                 headers={"in-reply-to": "<1.2@tanss-openjdk>"})
    closer, client, _ = _closer(tmp_path, mail=plain,
                                reply_origin=_origin(calls=calls))
    assert closer.consider(6020) is False
    assert calls == [] and client.merges == []
