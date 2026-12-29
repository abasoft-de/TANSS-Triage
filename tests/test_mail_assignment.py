"""
Usage: pytest tests/test_mail_assignment.py

Autor: SO, (c) abasoft GmbH 2026-12-04
Datei: test_mail_assignment.py
Beschreibung: Prüft die Zuordnung von Mail-Tickets aus dem EVA-Formular:
              Felder auslesen, Firma per KUBEZ (eindeutig, nicht gesperrt),
              Person per Namensfeld, den Schutz schon zugeordneter Tickets,
              Fehler und dry-run.
Letzte Änderung: 2026-12-23
"""

from tanss_triage.config import Config
from tanss_triage.contacts import LINK_TYPE_COMPANY, LINK_TYPE_EMPLOYEE
from tanss_triage.mail_assignment import (MailAssigner, extract_form_name,
                                          extract_kubez, is_form_mail,
                                          item_key)
from tanss_triage.state import State
from tanss_triage.tanss_client import TanssApiError

LABELS = ["Kubez aus System"]
NAME_LABELS = ["Name"]
# So kommt eine Mail aus dem EVA-Supportformular bei TANSS an.
FORM_TEXT = ("WARNUNG: EXTERNE NACHRICHT - Bitte seien Sie vorsichtig!\n"
             "Praxis: Kundenkürzel MUSTER\nKubez aus System: MUSTER\n"
             "EIO aus System: 100\nName: Dr. Testarzt\n"
             "Telefon: 0711 000000\nE-Mail: praxis@beispiel.example\n"
             "Nachricht:\nFrau Muster bitte als Nebenbetriebsstätte "
             "deaktivieren.\n")
EMPTY_FORM_TEXT = ("Praxis: Gemeinschaftspraxis Beispielstadt\n"
                   "Kubez aus System:\nEIO aus System: 0\n"
                   "Name: Erika Beispiel\nNachricht:\nFrage zum DMP.\n")
FREE_TEXT = ("Hallo zusammen,\nder Drucker am Empfang druckt nicht.\n"
             "Viele Grüße\nDr. Testarzt\n")
MAIL = {"mail_id": 900, "sender": "kunde@tele-x.abasoft-gmbh.de",
        "subject": "Abschaltung Frau Muster", "text": FORM_TEXT,
        "inbound": "Y", "headers": {}}
TICKET = {"id": 5010, "title": "Abschaltung Frau Muster",
          "content": FORM_TEXT, "companyId": 0, "statusId": 1,
          "remitterId": 0, "linkTypeId": 0, "linkId": 0}
CONTACTS = {2457: [
    {"id": 5166, "vorname": "Max", "nachname": "Testarzt",
     "funktion": "Arzt", "email": ""},
    {"id": 2145, "vorname": "Lea", "nachname": "o'Muster", "funktion": "",
     "email": ""}]}


class FakeClient:
    def __init__(self, ticket=TICKET, error=None):
        self.ticket = ticket
        self.error = error
        self.updates = []

    def get_ticket(self, ticket_id):
        if self.error:
            raise self.error
        return dict(self.ticket)

    def update_ticket(self, ticket_id, ticket):
        self.updates.append((ticket_id, ticket))


def make_assigner(tmp_path, client=None, mail=MAIL, companies=None,
                  contacts=None, dry_run=False, enabled=True):
    cfg = Config()
    cfg.dry_run = dry_run
    cfg.mail_assignment.enabled = enabled
    if companies is None:
        companies = {"MUSTER": [{"ID": 2457, "sperre": "N"}]}
    if contacts is None:
        contacts = CONTACTS
    lookups = []

    def company_lookup(kubez):
        lookups.append(kubez)
        if companies == "down":
            return None
        return companies.get(kubez, [])

    def contacts_lookup(company_id):
        if contacts == "down":
            return None
        return contacts.get(company_id, [])

    assigner = MailAssigner(
        cfg=cfg, client=client or FakeClient(),
        state=State(str(tmp_path / "state.db")),
        origin_lookup=lambda ticket_id: mail,
        company_lookup=company_lookup, contacts_lookup=contacts_lookup)
    assigner.lookups = lookups
    return assigner


# -- Felder auslesen

def test_extract_kubez_reads_the_form_field():
    assert extract_kubez(FORM_TEXT, LABELS) == "MUSTER"


def test_extract_kubez_keeps_branch_suffix_and_uppercases():
    assert extract_kubez("Kubez aus System: muster-nord\n", LABELS) \
        == "MUSTER-NORD"


def test_empty_field_does_not_reach_into_the_next_line():
    assert extract_kubez(EMPTY_FORM_TEXT, LABELS) == ""


def test_extract_kubez_handles_crlf():
    assert extract_kubez("Kubez aus System: MUSTER\r\nEIO aus System: 3",
                         LABELS) == "MUSTER"


def test_text_without_field_has_no_kubez():
    assert extract_kubez("Bitte rufen Sie uns an, MUSTER.", LABELS) == ""


def test_form_mail_is_recognized_by_the_kubez_field():
    assert is_form_mail(FORM_TEXT, LABELS)
    assert is_form_mail(EMPTY_FORM_TEXT, LABELS)
    assert not is_form_mail(FREE_TEXT, LABELS)


def test_extract_form_name():
    assert extract_form_name(FORM_TEXT, NAME_LABELS) == "Dr. Testarzt"
    assert extract_form_name("Name:\nTelefon: 1", NAME_LABELS) == ""
    # "Praxis-Name:" ist nicht das Namensfeld
    assert extract_form_name("Praxis-Name: Hausarztzentrum", NAME_LABELS) \
        == ""


# -- Firma und Person

def test_form_ticket_gets_company_and_person(tmp_path):
    client = FakeClient()
    assigner = make_assigner(tmp_path, client)
    assigner.process_ticket(5010)

    assert len(client.updates) == 1
    ticket_id, update = client.updates[0]
    assert ticket_id == 5010
    assert update["companyId"] == 2457
    assert (update["linkTypeId"], update["linkId"]) == (LINK_TYPE_EMPLOYEE,
                                                        5166)
    assert update["remitterId"] == 5166
    # Betreff und Beschreibung bleiben, wie sie sind.
    assert update["title"] == TICKET["title"]
    assert update["content"] == FORM_TEXT
    assert assigner.state.detail(item_key(5010)) \
        == "Firma MUSTER, Person Max Testarzt"


def test_unknown_name_leaves_the_company_link(tmp_path):
    client = FakeClient()
    text = FORM_TEXT.replace("Dr. Testarzt", "Fr. Unbekannt")
    make_assigner(tmp_path, client,
                  mail=dict(MAIL, text=text)).process_ticket(5010)

    update = client.updates[0][1]
    assert update["companyId"] == 2457
    assert (update["linkTypeId"], update["linkId"]) == (LINK_TYPE_COMPANY,
                                                        2457)
    assert update["remitterId"] == 0


def test_company_already_set_still_gets_the_person(tmp_path):
    ticket = dict(TICKET, companyId=2457, linkTypeId=LINK_TYPE_COMPANY,
                  linkId=2457)
    client = FakeClient(ticket)
    make_assigner(tmp_path, client).process_ticket(5010)

    update = client.updates[0][1]
    assert update["companyId"] == 2457
    assert update["linkId"] == 5166 and update["remitterId"] == 5166


def test_other_company_is_kept_and_its_contacts_are_used(tmp_path):
    # Kolleg*innen haben die Zweigstelle gewählt - die bleibt.
    ticket = dict(TICKET, companyId=273)
    contacts = {273: [{"id": 9001, "vorname": "", "nachname": "Testarzt",
                       "funktion": "", "email": ""}]}
    client = FakeClient(ticket)
    make_assigner(tmp_path, client, contacts=contacts).process_ticket(5010)

    update = client.updates[0][1]
    assert update["companyId"] == 273
    assert update["linkId"] == 9001


def test_assigned_person_stays(tmp_path):
    ticket = dict(TICKET, companyId=2457, linkTypeId=LINK_TYPE_EMPLOYEE,
                  linkId=2145, remitterId=2145)
    client = FakeClient(ticket)
    assigner = make_assigner(tmp_path, client)
    assigner.process_ticket(5010)

    assert client.updates == []
    assert assigner.state.detail(item_key(5010)) == "nichts zuzuordnen"


def test_existing_remitter_stays_but_link_gets_the_person(tmp_path):
    client = FakeClient(dict(TICKET, remitterId=4711))
    make_assigner(tmp_path, client).process_ticket(5010)

    update = client.updates[0][1]
    assert update["remitterId"] == 4711
    assert update["linkId"] == 5166


def test_free_mail_is_left_to_the_mail_triage(tmp_path):
    client = FakeClient()
    assigner = make_assigner(tmp_path, client,
                             mail=dict(MAIL, text=FREE_TEXT,
                                       sender="praxis@beispiel.example"))
    assigner.process_ticket(5010)

    assert client.updates == []
    assert assigner.lookups == []
    assert assigner.state.detail(item_key(5010)) == "keine Formular-Mail"


def test_unknown_kubez_changes_nothing(tmp_path):
    client = FakeClient()
    make_assigner(tmp_path, client, companies={}).process_ticket(5010)
    assert client.updates == []


def test_ambiguous_kubez_changes_nothing(tmp_path):
    client = FakeClient()
    companies = {"MUSTER": [{"ID": 2457, "sperre": "N"},
                            {"ID": 2458, "sperre": "N"}]}
    make_assigner(tmp_path, client, companies=companies).process_ticket(5010)
    assert client.updates == []


def test_blocked_duplicate_does_not_count(tmp_path):
    client = FakeClient()
    companies = {"MUSTER": [{"ID": 17, "sperre": "Y"},
                            {"ID": 2457, "sperre": "N"}]}
    make_assigner(tmp_path, client, companies=companies).process_ticket(5010)
    assert client.updates[0][1]["companyId"] == 2457


def test_only_blocked_company_changes_nothing(tmp_path):
    client = FakeClient()
    companies = {"MUSTER": [{"ID": 2457, "sperre": "Y"}]}
    make_assigner(tmp_path, client, companies=companies).process_ticket(5010)
    assert client.updates == []


def test_empty_kubez_field_changes_nothing(tmp_path):
    client = FakeClient()
    assigner = make_assigner(tmp_path, client,
                             mail=dict(MAIL, text=EMPTY_FORM_TEXT))
    assigner.process_ticket(5010)

    assert client.updates == []
    assert assigner.lookups == []


def test_outbound_origin_mail_is_ignored(tmp_path):
    client = FakeClient()
    make_assigner(tmp_path, client,
                  mail=dict(MAIL, inbound="N")).process_ticket(5010)
    assert client.updates == []


def test_done_ticket_stays(tmp_path):
    client = FakeClient(dict(TICKET, statusId=1000))
    make_assigner(tmp_path, client).process_ticket(5010)
    assert client.updates == []


def test_each_ticket_once(tmp_path):
    client = FakeClient()
    assigner = make_assigner(tmp_path, client)
    assigner.process_ticket(5010)
    assigner.process_ticket(5010)
    assert len(client.updates) == 1


def test_disabled_does_nothing(tmp_path):
    client = FakeClient()
    make_assigner(tmp_path, client, enabled=False).process_ticket(5010)
    assert client.updates == []


def test_dry_run_writes_nothing(tmp_path):
    client = FakeClient()
    assigner = make_assigner(tmp_path, client, dry_run=True)
    assigner.process_ticket(5010)

    assert client.updates == []
    assert not assigner.state.is_done(item_key(5010))


# -- Fehler

def test_database_down_is_retried(tmp_path):
    client = FakeClient()
    assigner = make_assigner(tmp_path, client, companies="down")
    assigner.process_ticket(5010)

    assert client.updates == []
    assert not assigner.state.is_done(item_key(5010))
    assert assigner.state.attempts(item_key(5010)) == 1


def test_contacts_down_is_retried(tmp_path):
    client = FakeClient()
    assigner = make_assigner(tmp_path, client, contacts="down")
    assigner.process_ticket(5010)

    assert client.updates == []
    assert assigner.state.attempts(item_key(5010)) == 1


def test_unreadable_ticket_is_not_retried(tmp_path):
    client = FakeClient(error=TanssApiError("verboten", status=403))
    assigner = make_assigner(tmp_path, client)
    assigner.process_ticket(5010)

    assert client.updates == []
    assert assigner.state.is_done(item_key(5010))
