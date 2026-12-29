"""
Usage: pytest tests/test_mail_triage.py

Autor: SO, (c) abasoft GmbH 2026-11-30
Datei: test_mail_triage.py
Beschreibung: Prüft die Aufbereitung von Mail-Tickets: Prompt-Aufbau,
              Parser, die Filter (Starface, automatische Antworten,
              Systemabsender, ausgenommene Firma), den Überschreib-Schutz
              je Feld, das Urteil "automatisch" und das Verhalten bei
              Fehlern und im dry-run.
Letzte Änderung: 2026-12-28
"""

import json
import time

from tanss_triage.config import Config
from tanss_triage.llm import LlmError
from tanss_triage.mail_triage import (DETAIL_AUTOMATIC, DETAIL_SYSTEM,
                                      MAIL_SCHEMA, SYSTEM_SENDER_HINT,
                                      MailTriager, build_mail_system_prompt,
                                      build_mail_user_prompt, item_key,
                                      parse_mail_triage)
from tanss_triage.mime_text import extract_attachments, strip_mime
from tanss_triage.state import State
from tanss_triage.tanss_client import TanssApiError

FORM_TEXT = ("WARNUNG: EXTERNE NACHRICHT - Bitte seien Sie vorsichtig!\n\n"
             "Praxis: Kundenkürzel MUSTER\nKubez aus System: MUSTER\n"
             "Datum: 30.11.2026 09:58\nName: Erika Beispiel\n"
             "Telefon: 0711 000000\nNachricht:\n"
             "Seit der Neuinstallation von AP 347 bekommen wir keine "
             "Verbindung mehr zum Archiv. Bitte um Rückruf.")
MAIL = {"mail_id": 900, "sender": "kunde@tele-x.abasoft-gmbh.de",
        "subject": "Technik - Computer", "text": FORM_TEXT, "inbound": "Y",
        "headers": {}}
TICKET = {"id": 5010, "title": "Technik - Computer", "content": FORM_TEXT,
          "companyId": 369, "statusId": 1, "remitterId": 0}
ANSWER = json.dumps({
    "art": "mensch",
    "betreff": "AP 347 nach Neuinstallation keine Verbindung zum Archiv "
               "-> RR 0711 000000",
    "beschreibung": "Fr. Beispiel meldet, dass AP 347 seit der "
                    "Neuinstallation keine Verbindung zum Archiv bekommt."
                    "\n\nAbsenderin: Erika Beispiel\nRückruf unter: "
                    "0711 000000"})
AUTOMATIC = json.dumps({"art": "automatik", "betreff": "",
                        "beschreibung": ""})

# Systemmeldung, wie TANSS sie übernimmt: QP-Reste ohne Zeilenumbruch,
# Part-Header und ein base64-Anhang.
SYSTEM_TEXT = (
    "--part\n"
    "Content-Type: text/plain; charset=\"utf-8\"\n"
    "Content-Transfer-Encoding: quoted-printable\n\n"
    "WARNUNG: EXTERNE NACHRICHT - Bitte seien Sie vorsichtig beim "
    "=C3=96ffnen vo=n Links!\n\n"
    "Message: 00200 Tue Dec  1 21:17:47 2026 Battery voltage 'BATT 3.0V' "
    "low war=ning : 0.72 Volt\n Severity: Major\n\n"
    "  Server Name : RMManager\n  Server Type : PRIMERGY TX1320 M5\n\n"
    "--part\n"
    "Content-Type: application/octet-stream; name=\"SystemReport.xml\"\n"
    "Content-Transfer-Encoding: base64\n"
    "Content-Disposition: attachment; filename=\"SystemReport.xml\"\n\n"
    + "PD94bWwgdmVyc2lvbj0iMS4wIiBlbmNvZGluZz0iVVRGLTgiPz4NCjw/eG1sLXN0eWxl\n"
    * 3 + "ZXJh\n--part--\n")
SYSTEM_SUBJECT = ("SRV : RMManager ID : EWXX000001 EVT: 00200 TXT: Battery "
                  "voltage 'BATT 3.0V' low warning : 0.72 Volt")
SYSTEM_MAIL = {"mail_id": 901, "sender": "muster@tele-x.abasoft-gmbh.de",
               "subject": SYSTEM_SUBJECT, "text": SYSTEM_TEXT, "inbound": "Y",
               "headers": {}}
SYSTEM_TICKET = dict(TICKET, title=SYSTEM_SUBJECT, content=SYSTEM_TEXT)
SYSTEM_ANSWER = json.dumps({
    "art": "systemmeldung", "betreff": "RMManager: CMOS-Batterie schwach",
    "beschreibung": "Der Server RMManager meldet eine schwache "
                    "CMOS-Batterie (0,72 V).\n\nGerät: RMManager (PRIMERGY "
                    "TX1320 M5)\nSchweregrad: Major\nMeldung: Battery "
                    "voltage 'BATT 3.0V' low warning : 0.72 Volt"})


# Verarbeitungszeitpunkt der Tests (Ortszeit 02.12.2026 09:49:36)
STAMP_TIME = time.mktime((2026, 12, 2, 9, 49, 36, 0, 0, -1))
STAMPED = "SystemReport_2026-12-02_09-49-36.xml"


class FakeClient:
    def __init__(self, ticket=TICKET, error=None, documents=None,
                 upload_error=None, tags=None):
        self.ticket = ticket
        self.error = error
        self.tags = list(tags or [])
        self.added_tags = []
        self.updates = []
        self.documents = documents or []
        self.upload_error = upload_error
        self.uploads = []

    def get_ticket(self, ticket_id):
        if self.error:
            raise self.error
        return dict(self.ticket)

    def update_ticket(self, ticket_id, ticket):
        self.updates.append((ticket_id, ticket))

    def get_documents(self, ticket_id):
        return list(self.documents)

    def get_ticket_tags(self, ticket_id):
        return [{"id": tag_id} for tag_id in self.tags]

    def add_ticket_tag(self, ticket_id, tag_id):
        self.added_tags.append(tag_id)
        self.tags.append(tag_id)

    def upload_document(self, ticket_id, file_name, data, *, content_type,
                        description, internal):
        if self.upload_error:
            raise self.upload_error
        self.uploads.append((ticket_id, file_name, data, internal))


class FakeLlm:
    def __init__(self, *answers, error=None):
        self.answers = list(answers)
        self.error = error
        self.calls = []

    def complete(self, system, user, schema=None):
        self.calls.append((system, user, schema))
        if self.error:
            raise self.error
        return self.answers.pop(0)


def _triager(tmp_path, llm, mail=MAIL, client=None, dry_run=False,
             contacts=None):
    cfg = Config()
    cfg.state.db_path = str(tmp_path / "state.db")
    cfg.dry_run = dry_run
    state = State(cfg.state.db_path)
    client = client or FakeClient()
    contacts_lookup = None
    if contacts is not None:
        contacts_lookup = (lambda company_id: None) if contacts == "down" \
            else (lambda company_id: contacts.get(company_id, []))
    triager = MailTriager(cfg=cfg, client=client, llm=llm, state=state,
                          origin_lookup=lambda ticket_id: mail,
                          clock=lambda: STAMP_TIME,
                          contacts_lookup=contacts_lookup)
    return triager, client, state


CONTACTS = {369: [
    {"id": 501, "vorname": "Erika", "nachname": "Beispiel",
     "funktion": "MFA", "email": "e.beispiel@praxis.example"},
    {"id": 502, "vorname": "", "nachname": "Muster", "funktion": "Arzt",
     "email": "info@praxis.example"}]}
ANSWER_WITH_PERSON = json.dumps(dict(json.loads(ANSWER), melder_id=501))


# -- Prompt und Parser -------------------------------------------------------

def test_system_prompt_shares_subject_rules_and_names_people():
    prompt = build_mail_system_prompt(["Hybrid-DRG"])
    assert "Telegrammstil" in prompt and "Hybrid-DRG" in prompt
    assert "auch wenn die Mail sie ausschreibt" in prompt
    assert "Bezug: Ticket #257317" in prompt
    assert "[geschwärzt]" in prompt
    assert "%(" not in prompt


def test_system_prompt_asks_for_a_structured_description():
    """Vorgabe 17.12.2026: gegliedert statt Fließtext. Wer schreibt, steht
    im Kontaktblock - beim Namen genannt wird weiterhin jede Person."""
    prompt = build_mail_system_prompt()
    assert "1-3 Sätze" not in prompt
    for part in ("1. Kernsatz", 'beginnt mit "- "', "nummerierte\n   Liste",
                 '"Auswirkung:"', '"Bisher:"', '"Gewünscht: ..."',
                 "Kontaktblock", "kein Markdown", "Ein kurzes Anliegen "
                 "bleibt kurz"):
        assert part in prompt, part
    assert 'Nicht "Fr. Müller meldet, dass ..."; wer schreibt,' in prompt
    assert '"Absender: ..." oder\n  "Absenderin: ..."' in prompt
    assert 'nicht "der Absender"' in prompt
    assert "\nAbsenderin: Frau Meier (Anmeldung)\n" in prompt     # Beispiel
    # Systemmeldungen: dieselbe Form, Geräteblock statt Kontaktblock
    assert "dieselbe Form wie oben" in prompt
    assert 'die Zeile "Meldung:" und darunter' in prompt
    assert "hat höchstens 140 Zeichen" in prompt
    # #263009: aus "*ALERT*" im Text wurde "Schweregrad: ALERT"
    assert "nicht aus\n  einem Wort im Text ableiten" in prompt


def test_description_of_the_llm_is_tidied():
    reply = json.dumps({
        "art": "mensch", "betreff": "Drucker druckt nicht",
        "beschreibung": "**Drucker druckt nicht.**  \r\n\n\n\n"
                        "* Seit heute\n\u2022 Nur AP 12 \n\n\n"
                        "Absenderin: Frau Meier",
        "melder_id": None, "praxisausfall": False})
    assert parse_mail_triage(reply).beschreibung == (
        "Drucker druckt nicht.\n\n- Seit heute\n- Nur AP 12\n\n"
        "Absenderin: Frau Meier")
    # einzelne Sternchen gehören zur Meldung und bleiben
    reply = json.dumps({
        "art": "systemmeldung", "betreff": "",
        "beschreibung": "Gateway meldet Ausfall.\n\nMeldung:\n"
                        "*ALERT* Gateway 'Gateway' is Down",
        "melder_id": None, "praxisausfall": False})
    assert parse_mail_triage(reply).beschreibung.endswith(
        "Meldung:\n*ALERT* Gateway 'Gateway' is Down")


def test_user_prompt_drops_banner_and_form_header():
    prompt = build_mail_user_prompt(MAIL["sender"], MAIL["subject"],
                                    FORM_TEXT)
    assert "Betreff der Mail: Technik - Computer" in prompt
    assert "WARNUNG" not in prompt and "Kundenkürzel" not in prompt
    assert "Name: Erika Beispiel" in prompt and "AP 347" in prompt


def test_user_prompt_is_clipped():
    prompt = build_mail_user_prompt("a@b.example", "x", "Wort " * 5000,
                                    limit=200)
    assert "[gekürzt]" in prompt and len(prompt) < 400


def test_parser():
    result = parse_mail_triage(ANSWER)
    assert result.betreff.startswith("AP 347") and not result.automatisch
    assert parse_mail_triage(AUTOMATIC).automatisch is True
    assert parse_mail_triage('{"art": "mensch", "betreff": "x", '
                             '"beschreibung": ""}') is None
    assert parse_mail_triage('{"art": "vielleicht", "betreff": "x", '
                             '"beschreibung": "y"}') is None
    system = parse_mail_triage(SYSTEM_ANSWER)
    assert system.art == "systemmeldung" and system.betreff == ""
    assert system.automatisch
    # bekannter Systemabsender: "mensch" zählt als Systemmeldung
    assert parse_mail_triage(ANSWER, system_sender=True).art == "systemmeldung"
    assert parse_mail_triage("kein JSON") is None
    long_subject = json.dumps({"art": "mensch", "betreff": "Wort " * 40,
                               "beschreibung": "Text"})
    assert len(parse_mail_triage(long_subject).betreff) <= 100


# -- Ablauf ------------------------------------------------------------------

def test_form_mail_gets_subject_and_description(tmp_path):
    llm = FakeLlm(ANSWER)
    triager, client, state = _triager(tmp_path, llm)
    triager.process_ticket(5010)
    assert len(llm.calls) == 1 and llm.calls[0][2] is MAIL_SCHEMA
    (ticket_id, update), = client.updates
    assert ticket_id == 5010
    assert update["title"].startswith("AP 347 nach Neuinstallation")
    assert update["content"].startswith("Fr. Beispiel meldet")
    assert update["companyId"] == 369          # der Rest bleibt
    assert state.is_done(item_key(5010))
    # höchstens einmal
    triager.process_ticket(5010)
    assert len(llm.calls) == 1


# -- Person per LLM ----------------------------------------------------------

def test_system_prompt_explains_the_person_choice():
    prompt = build_mail_system_prompt()
    assert '"melder_id"' in prompt and "Mögliche Ansprechpartner" in prompt
    assert "info@" in prompt and "null" in prompt


def test_llm_picks_the_writer_from_the_contacts(tmp_path):
    llm = FakeLlm(ANSWER_WITH_PERSON)
    triager, client, _ = _triager(tmp_path, llm, contacts=CONTACTS)
    triager.process_ticket(5010)

    user = llm.calls[0][1]
    assert "Mögliche Ansprechpartner (id: Name, E-Mail):" in user
    assert "501: Erika Beispiel (MFA), e.beispiel@praxis.example" in user
    update = client.updates[0][1]
    assert (update["linkTypeId"], update["linkId"]) == (3, 501)
    assert update["remitterId"] == 501
    assert update["title"].startswith("AP 347")


def test_company_link_is_upgraded_to_the_person(tmp_path):
    ticket = dict(TICKET, linkTypeId=2, linkId=369)
    llm = FakeLlm(ANSWER_WITH_PERSON)
    triager, client, _ = _triager(tmp_path, llm, client=FakeClient(ticket),
                                  contacts=CONTACTS)
    triager.process_ticket(5010)
    assert client.updates[0][1]["linkId"] == 501


def test_existing_remitter_stays(tmp_path):
    ticket = dict(TICKET, remitterId=502)
    llm = FakeLlm(ANSWER_WITH_PERSON)
    triager, client, _ = _triager(tmp_path, llm, client=FakeClient(ticket),
                                  contacts=CONTACTS)
    triager.process_ticket(5010)
    update = client.updates[0][1]
    assert update["remitterId"] == 502 and update["linkId"] == 501


def test_melder_id_outside_the_list_is_dropped(tmp_path):
    answer = json.dumps(dict(json.loads(ANSWER), melder_id=999))
    llm = FakeLlm(answer)
    triager, client, _ = _triager(tmp_path, llm, contacts=CONTACTS)
    triager.process_ticket(5010)
    update = client.updates[0][1]
    assert update["remitterId"] == 0 and "linkTypeId" not in update


def test_no_list_when_a_person_is_already_assigned(tmp_path):
    ticket = dict(TICKET, linkTypeId=3, linkId=502)
    llm = FakeLlm(ANSWER_WITH_PERSON)
    triager, client, _ = _triager(tmp_path, llm, client=FakeClient(ticket),
                                  contacts=CONTACTS)
    triager.process_ticket(5010)
    assert "Mögliche Ansprechpartner" not in llm.calls[0][1]
    assert client.updates[0][1]["linkId"] == 502


def test_no_person_without_company(tmp_path):
    ticket = dict(TICKET, companyId=0)
    llm = FakeLlm(ANSWER_WITH_PERSON)
    triager, client, _ = _triager(tmp_path, llm, client=FakeClient(ticket),
                                  contacts=CONTACTS)
    triager.process_ticket(5010)
    assert "Mögliche Ansprechpartner" not in llm.calls[0][1]
    assert client.updates[0][1]["remitterId"] == 0


def test_system_mail_gets_no_person(tmp_path):
    answer = json.dumps(dict(json.loads(SYSTEM_ANSWER), melder_id=501))
    llm = FakeLlm(answer)
    triager, client, _ = _triager(tmp_path, llm, mail=SYSTEM_MAIL,
                                  client=FakeClient(SYSTEM_TICKET),
                                  contacts=CONTACTS)
    triager.process_ticket(5010)
    assert "Mögliche Ansprechpartner" not in llm.calls[0][1]
    assert client.updates[0][1]["remitterId"] == 0


def test_person_choice_can_be_switched_off(tmp_path):
    llm = FakeLlm(ANSWER_WITH_PERSON)
    triager, client, _ = _triager(tmp_path, llm, contacts=CONTACTS)
    triager.cfg.mail_triage.assign_person = False
    triager.process_ticket(5010)
    assert "Mögliche Ansprechpartner" not in llm.calls[0][1]
    assert client.updates[0][1]["remitterId"] == 0


def test_contacts_outage_does_not_block_the_triage(tmp_path):
    llm = FakeLlm(ANSWER_WITH_PERSON)
    triager, client, _ = _triager(tmp_path, llm, contacts="down")
    triager.process_ticket(5010)
    update = client.updates[0][1]
    assert update["title"].startswith("AP 347")
    assert update["remitterId"] == 0


def test_secrets_are_masked_before_the_llm_sees_them(tmp_path):
    llm = FakeLlm(ANSWER)
    mail = dict(MAIL, text=FORM_TEXT + "\nPasswort: Hund-Katze-Maus-77")
    client = FakeClient(ticket=dict(TICKET, content=mail["text"]))
    triager, _, _ = _triager(tmp_path, llm, mail=mail, client=client)
    triager.process_ticket(5010)
    assert "Hund-Katze-Maus-77" not in llm.calls[0][1]
    assert "[geschwärzt]" in llm.calls[0][1]


def test_only_untouched_fields_are_replaced(tmp_path):
    llm = FakeLlm(ANSWER, ANSWER)
    renamed = FakeClient(ticket=dict(TICKET, title="AP 347 Archiv -> RR"))
    triager, client, _ = _triager(tmp_path, llm, client=renamed)
    triager.process_ticket(5010)
    (_, update), = client.updates
    assert update["title"] == "AP 347 Archiv -> RR"
    assert update["content"].startswith("Fr. Beispiel meldet")

    rewritten = FakeClient(ticket=dict(TICKET, content="Rückruf erledigt."))
    second = tmp_path / "zweites"
    second.mkdir()
    triager, client, _ = _triager(second, llm, client=rewritten)
    triager.process_ticket(5010)
    (_, update), = client.updates
    assert update["title"].startswith("AP 347 nach Neuinstallation")
    assert update["content"] == "Rückruf erledigt."


def test_manually_edited_ticket_needs_no_llm(tmp_path):
    llm = FakeLlm()
    edited = FakeClient(ticket=dict(TICKET, title="Archiv AP 347",
                                    content="Hr. Test kümmert sich."))
    triager, client, state = _triager(tmp_path, llm, client=edited)
    triager.process_ticket(5010)
    assert llm.calls == [] and client.updates == []
    assert state.detail(item_key(5010)) == "manuell angepasst"


def test_automatic_mails_are_skipped_without_llm(tmp_path):
    cases = [
        dict(MAIL, sender="starface@tele-x.abasoft-gmbh.de"),
        dict(MAIL, headers={"auto-submitted": "auto-replied (vacation)"}),
        dict(MAIL, sender="MAILER-DAEMON@mail.example"),
        dict(MAIL, sender="support@abasoft.de"),
        dict(MAIL, inbound="N"),
        {},
    ]
    for index, mail in enumerate(cases):
        directory = tmp_path / str(index)
        directory.mkdir()
        llm = FakeLlm()
        triager, client, state = _triager(directory, llm, mail=mail)
        triager.process_ticket(5010)
        assert llm.calls == [] and client.updates == [], mail
        assert state.is_done(item_key(5010))


def test_excluded_company_and_closed_ticket(tmp_path):
    for index, ticket in enumerate([dict(TICKET, companyId=100000),
                                    dict(TICKET, statusId=1000)]):
        directory = tmp_path / str(index)
        directory.mkdir()
        llm = FakeLlm()
        triager, client, _ = _triager(directory, llm,
                                      client=FakeClient(ticket=ticket))
        triager.process_ticket(5010)
        assert llm.calls == [] and client.updates == []


def test_llm_verdict_automatic_changes_nothing(tmp_path):
    llm = FakeLlm(AUTOMATIC)
    mail = dict(MAIL, sender="alerts@geraet.example")
    triager, client, state = _triager(tmp_path, llm, mail=mail)
    assert not triager.judged_automatic(5010)
    triager.process_ticket(5010)
    assert client.updates == []
    assert state.detail(item_key(5010)) == DETAIL_AUTOMATIC
    assert triager.judged_automatic(5010)


def test_system_mail_gets_a_description_but_keeps_its_subject(tmp_path):
    llm = FakeLlm(SYSTEM_ANSWER)
    triager, client, state = _triager(tmp_path, llm, mail=SYSTEM_MAIL,
                                      client=FakeClient(ticket=SYSTEM_TICKET))
    triager.process_ticket(5010)
    user = llm.calls[0][1]
    assert SYSTEM_SENDER_HINT in user
    assert "=C3" not in user and "war=ning" not in user
    assert "low warning : 0.72 Volt" in user
    assert "PD94bWwg" not in user and "Content-Type" not in user
    (_, update), = client.updates
    assert update["title"] == SYSTEM_SUBJECT
    assert update["content"].startswith("Der Server RMManager meldet")
    assert state.detail(item_key(5010)) == DETAIL_SYSTEM
    assert triager.judged_automatic(5010)


def test_embedded_attachment_is_unpacked_and_attached_first(tmp_path):
    llm = FakeLlm(SYSTEM_ANSWER)
    triager, client, _ = _triager(tmp_path, llm, mail=SYSTEM_MAIL,
                                  client=FakeClient(ticket=SYSTEM_TICKET))
    triager.process_ticket(5010)
    (ticket_id, name, data, internal), = client.uploads
    assert (ticket_id, name, internal) == (5010, STAMPED, True)
    assert data.startswith(b'<?xml version="1.0" encoding="UTF-8"?>')
    assert len(client.updates) == 1
    # ein Wiederholungslauf lädt dieselbe Datei nicht noch einmal hoch
    client.updates.clear()
    llm.answers.append(SYSTEM_ANSWER)
    triager.process_ticket(5010, force=True)
    assert len(client.uploads) == 1 and len(client.updates) == 1


def test_files_in_the_same_second_are_numbered(tmp_path):
    llm = FakeLlm(SYSTEM_ANSWER)
    # schon am Ticket: ein gleichnamiger Bericht aus derselben Sekunde
    client = FakeClient(ticket=SYSTEM_TICKET,
                        documents=[{"id": 3, "fileName": STAMPED}])
    triager, client, _ = _triager(tmp_path, llm, mail=SYSTEM_MAIL,
                                  client=client)
    triager.process_ticket(5010)
    (_, name, _, _), = client.uploads
    assert name == "SystemReport_2026-12-02_09-49-36_2.xml"
    # die nächste Datei derselben Sekunde (anderes Ticket) bekommt _3
    assert triager._stamped_name("SystemReport.xml", set()) == (
        "SystemReport_2026-12-02_09-49-36_3.xml")


def test_failed_upload_keeps_the_description_and_retries(tmp_path):
    llm = FakeLlm(SYSTEM_ANSWER)
    error = TanssApiError("Upload abgelehnt: TOO_BIG", status=None)
    client = FakeClient(ticket=SYSTEM_TICKET, upload_error=error)
    triager, client, state = _triager(tmp_path, llm, mail=SYSTEM_MAIL,
                                      client=client)
    triager.process_ticket(5010)
    assert client.updates == []
    assert state.failed_tickets("mailtriage:") == [5010]


def test_header_marked_mail_counts_as_system_mail(tmp_path):
    llm = FakeLlm(ANSWER)        # das LLM hält sie für menschlich
    mail = dict(MAIL, sender="alarm@geraet.example",
                headers={"auto-submitted": "auto-generated"})
    triager, client, _ = _triager(tmp_path, llm, mail=mail)
    triager.process_ticket(5010)
    (_, update), = client.updates
    assert update["title"] == TICKET["title"]
    assert update["content"].startswith("Fr. Beispiel meldet")


def test_system_mail_with_edited_description_needs_no_llm(tmp_path):
    llm = FakeLlm()
    ticket = dict(SYSTEM_TICKET, content="Batterie bestellt.")
    triager, client, state = _triager(tmp_path, llm, mail=SYSTEM_MAIL,
                                      client=FakeClient(ticket=ticket))
    triager.process_ticket(5010)
    assert llm.calls == [] and client.updates == []
    assert state.detail(item_key(5010)) == "manuell angepasst"


def test_system_mails_can_be_left_alone(tmp_path):
    llm = FakeLlm()
    triager, client, state = _triager(tmp_path, llm, mail=SYSTEM_MAIL,
                                      client=FakeClient(ticket=SYSTEM_TICKET))
    triager.cfg.mail_triage.system_mails = False
    triager.process_ticket(5010)
    assert llm.calls == [] and client.updates == []
    assert state.detail(item_key(5010)) == "Systemmail"


def test_strip_mime_decodes_quoted_printable_and_drops_attachments():
    text = strip_mime(SYSTEM_TEXT)
    assert "beim Öffnen von Links" in text
    assert "low warning : 0.72 Volt" in text
    assert "Server Name : RMManager" in text
    assert "--part" not in text and "Content-" not in text
    assert "PD94bWwg" not in text and "ZXJh" not in text
    # gewöhnlicher Text bleibt, wie er ist - auch mit Gleichheitszeichen
    plain = "Bitte Ziffer 01=02 prüfen.\nhttps://x.example/?a=1\n-- \nGruß"
    assert strip_mime(plain) == plain


def test_extract_attachments_needs_base64_and_a_file_name():
    attachment, = extract_attachments(SYSTEM_TEXT)
    assert attachment.file_name == "SystemReport.xml"
    assert attachment.content_type == "application/octet-stream"
    assert attachment.data.startswith(b"<?xml")
    # der Text-Part (quoted-printable) ist kein Anhang
    assert extract_attachments(FORM_TEXT) == []
    nameless = SYSTEM_TEXT.replace('; name="SystemReport.xml"', "").replace(
        'attachment; filename="SystemReport.xml"', "attachment")
    assert extract_attachments(nameless) == []
    # abgeschnitten (keine schließende Grenze): lieber gar keine Datei
    assert extract_attachments(SYSTEM_TEXT.replace("--part--\n", "")) == []


def test_llm_error_is_retried_later(tmp_path):
    llm = FakeLlm(error=LlmError("Zeitüberschreitung"))
    triager, client, state = _triager(tmp_path, llm)
    triager.process_ticket(5010)
    assert client.updates == [] and not state.is_done(item_key(5010))
    assert state.failed_tickets("mailtriage:") == [5010]


def test_unusable_answer_counts_as_failure(tmp_path):
    triager, client, state = _triager(tmp_path, FakeLlm("Tut mir leid."))
    triager.process_ticket(5010)
    assert client.updates == []
    assert state.failed_tickets("mailtriage:") == [5010]


def test_unreadable_ticket_is_final(tmp_path):
    forbidden = TanssApiError("GET -> HTTP 403", status=403)
    llm = FakeLlm()
    triager, client, state = _triager(tmp_path, llm,
                                      client=FakeClient(error=forbidden))
    triager.process_ticket(5010)
    assert llm.calls == [] and state.is_done(item_key(5010))


def test_database_outage_is_retried(tmp_path):
    triager, client, state = _triager(tmp_path, FakeLlm(), mail=None)
    triager.process_ticket(5010)
    assert state.failed_tickets("mailtriage:") == [5010]


# -- Praxisausfall -------------------------------------------------------------

OUTAGE_ANSWER = json.dumps({
    "art": "mensch", "betreff": "Server nicht erreichbar, EVA startet nicht",
    "beschreibung": "Fr. Beispiel meldet, dass EVA an keinem Arbeitsplatz "
                    "startet.", "melder_id": None, "praxisausfall": True})


def test_mail_prompt_and_schema_ask_for_an_outage():
    prompt = build_mail_system_prompt()
    assert '"praxisausfall": true oder false' in prompt
    assert "Praxis steht still" in prompt
    assert "Nur ein Mensch meldet einen Praxisausfall" in prompt
    assert "praxisausfall" in MAIL_SCHEMA["required"]


def test_parser_reads_the_outage_only_for_people():
    assert parse_mail_triage(OUTAGE_ANSWER).praxisausfall is True
    assert parse_mail_triage(ANSWER).praxisausfall is False
    as_text = json.dumps(dict(json.loads(OUTAGE_ANSWER), praxisausfall="true"))
    assert parse_mail_triage(as_text).praxisausfall is False
    system = json.dumps(dict(json.loads(SYSTEM_ANSWER), praxisausfall=True))
    assert parse_mail_triage(system).praxisausfall is False
    # bekannter Systemabsender: auch ein "mensch" meldet keinen Ausfall
    assert parse_mail_triage(OUTAGE_ANSWER,
                             system_sender=True).praxisausfall is False


def test_outage_mail_gets_prefix_dates_and_tag(tmp_path):
    triager, client, state = _triager(tmp_path, FakeLlm(OUTAGE_ANSWER))
    triager.process_ticket(5010)
    (_, update), = client.updates
    assert update["title"] == ("PRAXISAUSFALL !! Server nicht erreichbar, "
                               "EVA startet nicht")
    assert update["dueDate"] == update["deadlineDate"] == int(STAMP_TIME)
    assert client.added_tags == [53]            # DRINGEND
    assert "Praxisausfall" in state.detail(item_key(5010))


def test_normal_mail_gets_no_dates_and_no_tag(tmp_path):
    triager, client, _ = _triager(tmp_path, FakeLlm(ANSWER))
    triager.process_ticket(5010)
    (_, update), = client.updates
    assert "dueDate" not in update and "deadlineDate" not in update
    assert client.added_tags == []


def test_outage_keeps_a_manually_changed_mail_title(tmp_path):
    renamed = FakeClient(ticket=dict(TICKET, title="Server weg -> RR"))
    triager, client, _ = _triager(tmp_path, FakeLlm(OUTAGE_ANSWER),
                                  client=renamed)
    triager.process_ticket(5010)
    (_, update), = client.updates
    assert update["title"] == "Server weg -> RR"
    assert update["dueDate"] == int(STAMP_TIME)
    assert client.added_tags == [53]


def test_outage_tag_is_not_added_twice_to_a_mail_ticket(tmp_path):
    tagged = FakeClient(tags=[53])
    triager, client, _ = _triager(tmp_path, FakeLlm(OUTAGE_ANSWER),
                                  client=tagged)
    triager.process_ticket(5010)
    assert client.added_tags == []


def test_outage_for_mail_tickets_can_be_switched_off(tmp_path):
    triager, client, _ = _triager(tmp_path, FakeLlm(OUTAGE_ANSWER))
    triager.cfg.outage.mail_tickets = False
    triager.process_ticket(5010)
    (_, update), = client.updates
    assert update["title"].startswith("Server nicht erreichbar")
    assert "dueDate" not in update and client.added_tags == []


def test_outage_dry_run_sets_no_tag(tmp_path):
    triager, client, _ = _triager(tmp_path, FakeLlm(OUTAGE_ANSWER),
                                  dry_run=True)
    triager.process_ticket(5010)
    assert client.updates == [] and client.added_tags == []


def test_dry_run_writes_nothing(tmp_path):
    llm = FakeLlm(ANSWER)
    triager, client, state = _triager(tmp_path, llm, dry_run=True)
    triager.process_ticket(5010)
    assert len(llm.calls) == 1 and client.updates == []
    assert not state.is_done(item_key(5010))


def test_inactive_without_llm(tmp_path):
    triager, client, state = _triager(tmp_path, None)
    assert not triager.active
    triager.process_ticket(5010)
    assert client.updates == [] and not state.is_done(item_key(5010))


def test_force_ignores_state(tmp_path):
    llm = FakeLlm(ANSWER, ANSWER)
    triager, client, _ = _triager(tmp_path, llm)
    triager.process_ticket(5010)
    triager.process_ticket(5010, force=True)
    assert len(llm.calls) == 2
