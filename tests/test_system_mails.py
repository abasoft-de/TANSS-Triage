"""
Usage: pytest tests/test_system_mails.py

Autor: SO, (c) abasoft GmbH 2026-11-30
Datei: test_system_mails.py
Beschreibung: Prüft die Bündelung gleichartiger Systemmails: Einordnung
              über Absender und Header, Auswahl des ältesten gleichartigen
              offenen Tickets, die Fälle ohne Zusammenführung (anderer
              Ereignistyp, automatische Antwort, umbenanntes Ticket, noch
              keine Firma) und dry-run.
Letzte Änderung: 2026-12-15
"""

from tanss_triage.config import Config
from tanss_triage.state import State
from tanss_triage.system_mails import (SystemMailMerger, find_similar,
                                       is_auto_reply, is_automatic,
                                       is_system_mail, item_key,
                                       title_is_mail_subject)
from tanss_triage.tanss_client import TanssApiError

NOW = 1_796_000_000
SENDER = "MUSTER@tele-x.abasoft-gmbh.de"
SUBJECT = ("HPE iLO AlertMail-007: (CRITICAL) Critical Temperature "
           "Threshold Exceeded")
TEXT = ("EVENT (30 Nov 17:40): Critical Temperature Threshold Exceeded "
        "(Temperature Sensor 3, Location Ambient, Temperature 24C)\n"
        "iLO Name: ILOXX12345678")

TICKET = {"id": 5010, "company_id": 504, "title": SUBJECT, "deleted": 0,
          "status_id": 1, "created": NOW}
MAIL = {"mail_id": 900, "sender": SENDER, "subject": SUBJECT, "text": TEXT,
        "inbound": "Y", "headers": {}}
OLDER = {"id": 5001, "created": NOW - 900,
         "subject": SUBJECT.replace("007", "002"),
         "text": TEXT.replace("17:40", "17:25").replace("24C", "23C")}
OTHER_EVENT = {"id": 5003, "created": NOW - 600,
               "subject": "HPE iLO AlertMail-003: (INFO) Server is "
                          "operational again after thermal shutdown",
               "text": "EVENT (30 Nov 17:30): Server is operational again "
                       "after thermal shutdown.\niLO Name: ILOXX12345678"}


class FakeClient:
    def __init__(self, error=None):
        self.error = error
        self.merges = []

    def merge_tickets(self, source_id, destination_id):
        if self.error:
            raise self.error
        self.merges.append((source_id, destination_id))


def _merger(tmp_path, ticket=TICKET, mail=MAIL, candidates=(OLDER,),
            client=None, dry_run=False, automatic=False):
    cfg = Config()
    cfg.state.db_path = str(tmp_path / "state.db")
    cfg.dry_run = dry_run
    state = State(cfg.state.db_path)
    client = client or FakeClient()
    asked = []

    def candidates_lookup(company_id, sender, exclude_id, since):
        asked.append((company_id, sender, exclude_id, since))
        return list(candidates)

    merger = SystemMailMerger(
        cfg=cfg, client=client, state=state,
        ticket_lookup=lambda ticket_id: ticket,
        origin_lookup=lambda ticket_id: mail,
        candidates_lookup=candidates_lookup,
        automatic_lookup=lambda ticket_id: automatic,
        clock=lambda: NOW)
    return merger, client, state, asked


# -- Einordnung --------------------------------------------------------------

def test_header_classification():
    vacation = {"auto-submitted": "auto-replied (vacation)"}
    generated = {"auto-submitted": "auto-generated"}
    assert is_auto_reply(vacation) and is_automatic(vacation)
    assert not is_auto_reply(generated) and is_automatic(generated)
    assert is_auto_reply({"x-autoreply": "yes"})
    assert is_auto_reply({"precedence": "auto_reply"})
    # Autoresponder einer Praxis (lohr-urologe, 15.12.2026)
    assert is_auto_reply({"precedence": "junk"})
    # Newsletter und fremde Ticketsysteme bleiben draußen
    assert not is_auto_reply({"precedence": "bulk"})
    assert not is_auto_reply({"precedence": "list"})
    assert not is_automatic({"auto-submitted": "no"})
    assert not is_automatic({}) and not is_automatic(None)


def test_system_mail_by_sender_and_header():
    settings = Config().system_mails
    assert is_system_mail({"sender": SENDER, "headers": {}}, settings)
    # Supportformular und Starface kommen aus derselben Domain, sind aber
    # keine Systemmails
    assert not is_system_mail({"sender": "kunde@tele-x.abasoft-gmbh.de",
                               "headers": {}}, settings)
    assert not is_system_mail({"sender": "starface@tele-x.abasoft-gmbh.de",
                               "headers": {}}, settings)
    assert is_system_mail({"sender": "root@server.example",
                           "headers": {"auto-submitted": "auto-generated"}},
                          settings)
    # Abwesenheitsnotizen gehören der Schleifen-Wache
    assert not is_system_mail(
        {"sender": SENDER,
         "headers": {"auto-submitted": "auto-replied (vacation)"}}, settings)
    assert not is_system_mail({"sender": "praxis@example.org",
                               "headers": {}}, settings)


def test_title_still_is_mail_subject():
    assert title_is_mail_subject("Technik -  Computer", "technik - computer")
    long_subject = "SRV : RMManager ID : EWXX000001 EVT: 23203 TXT: " + "x" * 80
    assert title_is_mail_subject(long_subject[:100], long_subject)
    assert not title_is_mail_subject("Drucker defekt", "Technik - Computer")
    assert not title_is_mail_subject("", "")


def test_find_similar_prefers_oldest():
    newer = dict(OLDER, id=5005)
    target, percent = find_similar(MAIL, [newer, OTHER_EVENT, OLDER], 90)
    assert target["id"] == 5001 and percent == 100.0
    assert find_similar(MAIL, [OTHER_EVENT], 90) == (None, 0.0)


def test_serial_numbers_keep_devices_apart():
    first = dict(MAIL, subject="Notification. Serial No: 4612047016 (Error)",
                 text="Battery alarm on unit with Serial No: 4612047016")
    second = {"id": 5001, "subject": "Notification. Serial No: 4612047014 "
              "(Error)", "text": "Battery alarm on unit with Serial No: "
              "4612047014"}
    assert find_similar(first, [second], 90) == (None, 0.0)


def test_subject_with_appended_details_still_matches():
    longer = dict(OLDER, subject=SUBJECT + " (Temperature Sensor 3, "
                  "Location Ambient, Temperature 23C)")
    target, _ = find_similar(MAIL, [longer], 90)
    assert target is longer


def test_same_subject_lowers_the_text_threshold():
    report = dict(MAIL, subject="QOS-Check FAILED with \"standort-a\"!",
                  text="Check 1 failed. " * 10 + "Leitung A gestört. " * 3)
    earlier = {"id": 5001, "subject": report["subject"],
               "text": "Check 1 failed. " * 10 + "Router B antwortet nicht."}
    assert find_similar(report, [earlier], 90) == (None, 0.0)
    target, _ = find_similar(report, [earlier], 90, 75)
    assert target is earlier
    # ohne gleichen Betreff bleibt es bei der strengen Schwelle
    other = dict(earlier, subject="QOS-Check FAILED with \"standort-b\"!")
    assert find_similar(report, [other], 90, 75) == (None, 0.0)


# -- Ablauf ------------------------------------------------------------------

def test_similar_system_mail_is_merged_into_open_ticket(tmp_path):
    merger, client, state, asked = _merger(
        tmp_path, candidates=(OTHER_EVENT, OLDER))
    assert merger.process_ticket(5010) is True
    assert client.merges == [(5010, 5001)]
    assert asked == [(504, SENDER, 5010, NOW - 30 * 86400)]
    assert state.is_done(item_key(5010))
    # ein zweiter Anstoß tut nichts mehr
    assert merger.process_ticket(5010) is False
    assert client.merges == [(5010, 5001)]


def test_other_event_type_is_not_merged(tmp_path):
    merger, client, state, _ = _merger(tmp_path, candidates=(OTHER_EVENT,))
    assert merger.process_ticket(5010) is False
    assert client.merges == []
    assert state.is_done(item_key(5010))


def test_only_older_tickets_are_targets(tmp_path):
    younger = dict(OLDER, id=5020)
    merger, client, _, _ = _merger(tmp_path, candidates=(younger,))
    assert merger.process_ticket(5010) is False
    assert client.merges == []


def test_customer_mail_is_left_alone(tmp_path):
    mail = dict(MAIL, sender="praxis@example.org")
    merger, client, state, asked = _merger(tmp_path, mail=mail)
    assert merger.process_ticket(5010) is False
    assert client.merges == [] and asked == []
    assert state.detail(item_key(5010)) == "keine Systemmail"


def test_llm_verdict_makes_it_a_system_mail(tmp_path):
    mail = dict(MAIL, sender="alerts@geraet.example")
    merger, client, _, _ = _merger(tmp_path, mail=mail, automatic=True)
    assert merger.process_ticket(5010) is True
    assert client.merges == [(5010, 5001)]


def test_system_tickets_are_kept_from_the_duplicate_check(tmp_path):
    merger, _, _, _ = _merger(tmp_path)
    assert merger.system_ticket_reason(5010).startswith("Systemmail")
    cases = [
        # Kundenmail, automatische Antwort, keine Mail am Ticket
        (dict(MAIL, sender="praxis@example.org"), False),
        (dict(MAIL, headers={"auto-submitted": "auto-replied (vacation)"}),
         False),
        ({}, False),
        # unbekannter Absender, aber laut LLM maschinell
        (dict(MAIL, sender="alerts@geraet.example"), True),
    ]
    for index, (mail, automatic) in enumerate(cases):
        directory = tmp_path / str(index)
        directory.mkdir()
        merger, _, _, _ = _merger(directory, mail=mail, automatic=automatic)
        assert bool(merger.system_ticket_reason(5010)) is automatic, mail
    # ohne Bündelung prüft die Duplikat-Erkennung wieder alles
    merger, _, _, _ = _merger(tmp_path / "0")
    merger.cfg.system_mails.enabled = False
    assert merger.system_ticket_reason(5010) == ""


def test_auto_reply_is_not_merged(tmp_path):
    mail = dict(MAIL, headers={"auto-submitted": "auto-replied (vacation)"})
    merger, client, _, asked = _merger(tmp_path, mail=mail)
    assert merger.process_ticket(5010) is False
    assert client.merges == [] and asked == []


def test_renamed_ticket_is_left_alone(tmp_path):
    ticket = dict(TICKET, title="Server zu warm - Lüfter prüfen")
    merger, client, _, asked = _merger(tmp_path, ticket=ticket)
    assert merger.process_ticket(5010) is False
    assert client.merges == [] and asked == []


def test_ticket_without_company_waits(tmp_path):
    ticket = dict(TICKET, company_id=0)
    merger, client, state, asked = _merger(tmp_path, ticket=ticket)
    assert merger.process_ticket(5010) is False
    assert asked == [] and not state.is_done(item_key(5010))


def test_closed_or_deleted_ticket_is_done(tmp_path):
    merger, client, state, _ = _merger(tmp_path,
                                       ticket=dict(TICKET, status_id=1000))
    merger.process_ticket(5010)
    assert client.merges == [] and state.is_done(item_key(5010))
    merger, client, state, _ = _merger(tmp_path, ticket={})
    merger.process_ticket(5011)
    assert state.detail(item_key(5011)) == "Ticket gelöscht"


def test_dry_run_merges_nothing(tmp_path):
    merger, client, state, _ = _merger(tmp_path, dry_run=True)
    assert merger.process_ticket(5010) is False
    assert client.merges == [] and not state.is_done(item_key(5010))


def test_missing_permission_is_final(tmp_path):
    forbidden = TanssApiError("PUT -> HTTP 403", status=403)
    merger, client, state, _ = _merger(tmp_path,
                                       client=FakeClient(error=forbidden))
    assert merger.process_ticket(5010) is False
    assert state.detail(item_key(5010)) == "kein Zugriff (403)"


def test_api_outage_is_retried(tmp_path):
    outage = TanssApiError("PUT -> HTTP 500", status=500)
    merger, client, state, _ = _merger(tmp_path,
                                       client=FakeClient(error=outage))
    assert merger.process_ticket(5010) is False
    assert not state.is_done(item_key(5010))
    assert state.failed_tickets("sysmail:") == [5010]


def test_database_outage_is_retried(tmp_path):
    merger, client, state, _ = _merger(tmp_path, ticket=None)
    merger.process_ticket(5010)
    assert state.failed_tickets("sysmail:") == [5010]


def test_disabled_does_nothing(tmp_path):
    merger, client, state, asked = _merger(tmp_path)
    merger.cfg.system_mails.enabled = False
    assert merger.process_ticket(5010) is False
    assert client.merges == [] and asked == []
