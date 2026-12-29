"""
Usage: pytest tests/test_processor.py

Autor: SO, (c) abasoft GmbH 2026-09-10
Datei: test_processor.py
Beschreibung: Prüft die Hilfsfunktionen des Prozessors (Audio-Filter,
              Starface-Erkennung, Anrufer-Extraktion, Überschreib-Schutz)
              und den Gesamtablauf mit gemocktem TANSS-Client, Whisper
              und LLM.
Letzte Änderung: 2026-12-23
"""

import logging

import pytest

from tanss_triage.assigner import Assignment
from tanss_triage.config import Config
from tanss_triage.processor import (
    LINK_TYPE_COMPANY, LINK_TYPE_EMPLOYEE, MARKER_PREFIX, Processor,
    extract_caller_info, find_audio_documents, find_starface_mail,
    history_has_marker, should_replace_content, should_replace_title,
    comment_marker, ticket_url)
from tanss_triage.state import State
from tanss_triage.tanss_client import TanssApiError
from tanss_triage.transcriber import Transcript

STARFACE_SUBJECT = ("Sie haben eine Sprachnachricht von  0049711000001 "
                    "in Zentrale Überlauf erhalten")
STARFACE_SUBJECT_WITH_NAME = (
    "Sie haben eine Sprachnachricht von MUSTER (Praxis Muster) "
    "0049711000002 in Zentrale Überlauf erhalten")
STARFACE_BODY = ("WARNUNG: EXTERNE NACHRICHT ...\nSie haben am 10.09.26 um "
                 "10:15 Uhr eine Sprachmitteilung von 0049711000001 "
                 "auf Ihre Voicemail-Box Zentrale Überlauf der "
                 "STARFACE-Telefonanlage erhalten.")


# -- Hilfsfunktionen ---------------------------------------------------------

def test_audio_filter_accepts_extension_and_mime():
    documents = [
        {"id": 1, "fileName": "voicemail-2026-07-22_15-32.wav"},
        {"id": 2, "fileName": "SF_M_IMG_0", "mimeType": "image/png"},
        {"id": 3, "fileName": "anruf.MP3"},
        {"id": 4, "fileName": "aufnahme.bin", "mimeType": "audio/ogg"},
        {"id": 5, "fileName": "rechnung.pdf", "mimeType": "application/pdf"},
    ]
    hits = find_audio_documents(documents, ["wav", "mp3"])
    assert [document["id"] for document in hits] == [1, 3, 4]


def test_starface_mail_detection():
    history = {"mails": [
        {"inbound": False, "senderEMail": "starface@tele-x.abasoft-gmbh.de"},
        {"inbound": True, "senderEMail": "kunde@praxis.example"},
        {"inbound": True,
         "senderEMail": "STARFACE@tele-x.abasoft-gmbh.de",
         "subject": STARFACE_SUBJECT},
    ]}
    mail = find_starface_mail(history,
                              ["starface@tele-x.abasoft-gmbh.de"])
    assert mail is not None
    assert mail["subject"] == STARFACE_SUBJECT
    assert find_starface_mail(history, ["anderes@muster.example"]) is None
    assert find_starface_mail({}, ["x"]) is None


def test_caller_from_subject():
    number, box = extract_caller_info({"subject": STARFACE_SUBJECT})
    assert number == "0049711000001"
    assert box == "Zentrale Überlauf"


def test_caller_from_subject_with_name():
    number, box = extract_caller_info(
        {"subject": STARFACE_SUBJECT_WITH_NAME})
    assert number == "0049711000002"


def test_caller_with_duplicated_number():
    # Starface nennt die Nummer teils doppelt (Name = Nummer) - das darf
    # nicht zu einer verschmolzenen Doppelnummer werden.
    number, box = extract_caller_info({"subject": (
        "Sie haben eine Sprachnachricht von Anwendung 004915700000000 "
        "004915700000000 in Zentrale Nacht erhalten")})
    assert number == "004915700000000"
    assert box == "Zentrale Nacht"


def test_caller_number_with_separators():
    from tanss_triage.processor import extract_phone_number
    assert extract_phone_number("Zentrale 0711/00000-0") == "0711000000"
    assert extract_phone_number("+49 30 1234567") == "1234567"
    assert extract_phone_number("kein Anschluss") == ""


def test_normalize_phone_number():
    from tanss_triage.processor import normalize_phone_number
    assert normalize_phone_number("0049711000000") == "0711000000"
    assert normalize_phone_number("+49711000000") == "0711000000"
    assert normalize_phone_number("0711000000") == "0711000000"   # schon national
    assert normalize_phone_number("0043123456") == "0043123456"   # Ausland bleibt
    assert normalize_phone_number("") == ""


def test_assignment_retries_with_national_number(tmp_path):
    # identify kennt nur die nationale Schreibweise (wie TANSS sie pflegt)
    subject = ("Sie haben eine Sprachnachricht von  0049711000000 "
               "in Zentrale Überlauf erhalten")
    history = {"mails": [dict(STARFACE_HISTORY["mails"][0],
                              subject=subject)], "comments": []}
    identify_map = {"0711000000": {"fromPhoneNrInfos": {
        "foundType": "COMPANY",
        "items": [{"type": "COMPANY", "id": 2249, "name": "Praxis Muster",
                   "charsLeftOut": 0}]}}}
    client = FakeClient(AUDIO_DOCUMENTS, history, STARFACE_TICKET,
                        identify_map=identify_map)
    processor = _processor(_config(tmp_path), client, llm=None)
    processor.process_ticket(4711)

    # Normalfall: die nationale Schreibweise wird zuerst (und hier als
    # einzige) angefragt
    assert client.identified_numbers == ["0711000000"]
    _, update = client.updates[0]
    assert update["companyId"] == 2249


def test_assignment_falls_back_to_delivered_number(tmp_path):
    # Exot: TANSS kennt die Nummer nur in der gelieferten 0049-Form
    subject = ("Sie haben eine Sprachnachricht von  0049711000000 "
               "in Zentrale Überlauf erhalten")
    history = {"mails": [dict(STARFACE_HISTORY["mails"][0],
                              subject=subject)], "comments": []}
    identify_map = {"0049711000000": {"fromPhoneNrInfos": {
        "foundType": "COMPANY",
        "items": [{"type": "COMPANY", "id": 2249, "charsLeftOut": 0}]}}}
    client = FakeClient(AUDIO_DOCUMENTS, history, STARFACE_TICKET,
                        identify_map=identify_map)
    processor = _processor(_config(tmp_path), client, llm=None)
    processor.process_ticket(4711)

    assert client.identified_numbers == ["0711000000", "0049711000000"]
    assert client.updates[0][1]["companyId"] == 2249


def test_caller_from_body_when_subject_empty():
    number, box = extract_caller_info({"subject": "",
                                       "bodyPlain": STARFACE_BODY})
    assert number == "0049711000001"
    assert box == "Zentrale Überlauf"


def test_overwrite_protection():
    pattern = "^Sie haben eine Sprachnachricht"
    assert should_replace_title(STARFACE_SUBJECT, pattern)
    assert not should_replace_title("Fax defekt bei Dr. Muster", pattern)
    boiler = ["WARNUNG: EXTERNE NACHRICHT", "STARFACE"]
    assert should_replace_content(STARFACE_BODY, boiler)
    assert should_replace_content("... ihre Starface-Anlage ...", boiler)
    assert not should_replace_content("Kunde meldet Druckerproblem.", boiler)


def test_marker_detection():
    history = {"comments": [
        {"title": "x",
         "content": comment_marker("doc:77") + "\nTranskript ..."}]}
    assert history_has_marker(history, "doc:77")
    assert not history_has_marker(history, "doc:78")
    assert not history_has_marker(history, "mail:77:x.wav")


# -- Gesamtablauf mit Mocks --------------------------------------------------

NOT_FOUND = {"fromPhoneNrInfos": {"foundType": "NONE", "items": []}}


class FakeClient:
    def __init__(self, documents, history, ticket, identify=None,
                 identify_map=None):
        self.documents = documents
        self.history = history
        self.ticket = ticket
        self.identify = identify or NOT_FOUND
        self.identify_map = identify_map    # Nummer -> Antwort (optional)
        self.identified_numbers = []
        self.comments = []
        self.updates = []

    def get_documents(self, ticket_id):
        return self.documents

    def get_ticket_history(self, ticket_id):
        return self.history

    def get_ticket(self, ticket_id):
        return dict(self.ticket)

    def download_document(self, ticket_id, document_id, path):
        with open(path, "wb") as handle:
            handle.write(b"RIFF")
        return 4

    def post_comment(self, ticket_id, title, content, internal=True):
        self.comments.append((ticket_id, title, content, internal))

    def update_ticket(self, ticket_id, ticket):
        self.updates.append((ticket_id, ticket))

    def identify_phone_number(self, number):
        self.identified_numbers.append(number)
        if self.identify_map is not None:
            return self.identify_map.get(number, NOT_FOUND)
        return self.identify

    def get_company_employees(self, company_id):
        return [{"id": 7, "name": "Beispiel, Petra"}]

    def get_mail(self, mail_id):
        return self.mail_details.get(mail_id, {})

    def download_mail_attachment(self, mail_id, attachment, path):
        with open(path, "wb") as handle:
            handle.write(b"RIFF")
        return 4

    mail_details = {}


class FakeTranscriber:
    def transcribe(self, path):
        return Transcript(text="Hallo, hier Frau Beispiel, das Fax geht nicht.",
                          duration=25.0, language="de")


class FakeLlm:
    def complete(self, system, user, schema=None):
        return ('{"betreff": "Faxversand gestört", '
                '"beschreibung": "Fax geht nicht.\\nAnrufer: Frau Beispiel", '
                '"melder_id": 7}')


def _config(tmp_path):
    cfg = Config()
    cfg.state.db_path = str(tmp_path / "state.db")
    return cfg


def _processor(cfg, client, llm=None, mail_lookup=None, labels=None):
    return Processor(cfg=cfg, client=client,
                     transcriber=FakeTranscriber(), llm=llm,
                     state=State(cfg.state.db_path),
                     is_multi_company=lambda _id: False,
                     mail_attachments_lookup=mail_lookup,
                     labels_lookup=(lambda c, e: labels) if labels else None)


STARFACE_HISTORY = {"mails": [{
    "inbound": True,
    "senderEMail": "starface@tele-x.abasoft-gmbh.de",
    "subject": STARFACE_SUBJECT,
    "bodyPlain": STARFACE_BODY,
}], "comments": []}

STARFACE_TICKET = {"id": 4711, "title": STARFACE_SUBJECT,
                   "content": STARFACE_BODY, "companyId": 100000,
                   "remitterId": 0, "statusId": 1000}

AUDIO_DOCUMENTS = [{"id": 55, "fileName": "voicemail-2026-09-10_10-15.wav",
                    "mimeType": "audio/x-wav"}]

IDENTIFY_EMPLOYEE = {"fromPhoneNrInfos": {
    "foundType": "EMPLOYEE",
    "items": [{"type": "EMPLOYEE", "id": 7, "name": "Beispiel, Petra",
               "companyId": 94, "charsLeftOut": 0}]}}


def test_starface_ticket_full_flow(tmp_path):
    client = FakeClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, STARFACE_TICKET,
                        identify=IDENTIFY_EMPLOYEE)
    cfg = _config(tmp_path)
    processor = _processor(cfg, client, llm=FakeLlm())
    processor.process_ticket(4711)

    assert len(client.comments) == 1
    _, title, body, internal = client.comments[0]
    assert title == "Transkript: voicemail-2026-09-10_10-15.wav"
    assert "Frau Beispiel, das Fax geht nicht" in body
    assert MARKER_PREFIX not in body       # kein Marker mehr (Vorgabe)
    assert "Datei:" not in body
    # Ohne DB-Labels greifen die Fallbacks aus der identify-Antwort
    assert "Zuordnung: Firma #94 | Beispiel, Petra" in body
    assert internal is True

    assert len(client.updates) == 1
    _, update = client.updates[0]
    assert update["title"] == "Faxversand gestört"
    assert update["content"].startswith("Fax geht nicht.")
    assert update["companyId"] == 94
    assert update["remitterId"] == 7

    # zweiter Lauf: Idempotenz über den State
    processor.process_ticket(4711)
    assert len(client.comments) == 1


def test_manually_edited_title_is_kept(tmp_path):
    ticket = dict(STARFACE_TICKET, title="Fax defekt (manuell angepasst)")
    client = FakeClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, ticket,
                        identify=IDENTIFY_EMPLOYEE)
    processor = _processor(_config(tmp_path), client, llm=FakeLlm())
    processor.process_ticket(4711)

    _, update = client.updates[0]
    assert update["title"] == "Fax defekt (manuell angepasst)"
    assert update["content"].startswith("Fax geht nicht.")   # Boilerplate weg


def test_non_starface_only_gets_comment(tmp_path):
    history = {"mails": [{"inbound": True, "senderEMail": "kunde@praxis.example",
                          "subject": "Mail mit Diktat"}], "comments": []}
    ticket = {"id": 4712, "title": "Diktat", "content": "siehe Anhang",
              "companyId": 94}
    client = FakeClient(AUDIO_DOCUMENTS, history, ticket)
    processor = _processor(_config(tmp_path), client, llm=FakeLlm())
    processor.process_ticket(4712)

    assert len(client.comments) == 1       # Transkript ja ...
    assert client.updates == []            # ... Ticket bleibt unangetastet
    assert "Zuordnung:" not in client.comments[0][2]


def test_comment_format_with_db_labels(tmp_path):
    client = FakeClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, STARFACE_TICKET,
                        identify=IDENTIFY_EMPLOYEE)
    processor = _processor(_config(tmp_path), client, llm=None,
                           labels=("ABASTU",
                                   "Herr Dr. med. Max Muster (Arzt)"))
    processor.process_ticket(4711)

    _, title, body, _ = client.comments[0]
    assert title == "Transkript: voicemail-2026-09-10_10-15.wav"
    lines = body.split("\n")
    assert lines[0] == ("Zuordnung: ABASTU | "
                        "Herr Dr. med. Max Muster (Arzt)")
    assert lines[1] == ""
    assert lines[2].startswith("Hallo, hier Frau Beispiel")
    assert len(lines) == 3                 # kein Marker, keine Datei-Zeile


def test_comment_company_only_shows_kubez(tmp_path):
    identify = {"fromPhoneNrInfos": {
        "foundType": "COMPANY",
        "items": [{"type": "COMPANY", "id": 94, "name": "abasoft",
                   "charsLeftOut": 3}]}}
    client = FakeClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, STARFACE_TICKET,
                        identify=identify)
    processor = _processor(_config(tmp_path), client, llm=None,
                           labels=("ABASTU", None))
    processor.process_ticket(4711)

    body = client.comments[0][2]
    assert body.split("\n")[0] == "Zuordnung: ABASTU"


def test_comment_unknown_number_shows_reason(tmp_path):
    client = FakeClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, STARFACE_TICKET)
    processor = _processor(_config(tmp_path), client, llm=None)
    processor.process_ticket(4711)

    body = client.comments[0][2]
    assert body.split("\n")[0] == ("Zuordnung: Rufnummer in TANSS nicht "
                                   "bekannt - keine automatische Zuordnung.")


def test_without_llm_assignment_still_happens(tmp_path):
    client = FakeClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, STARFACE_TICKET,
                        identify=IDENTIFY_EMPLOYEE)
    processor = _processor(_config(tmp_path), client, llm=None)
    processor.process_ticket(4711)

    assert len(client.comments) == 1
    _, update = client.updates[0]
    assert update["title"] == STARFACE_SUBJECT       # kein LLM, kein Rewrite
    # ... aber die Boilerplate-Beschreibung wird durch das Transkript ersetzt
    assert update["content"] == "Hallo, hier Frau Beispiel, das Fax geht nicht."
    assert update["companyId"] == 94
    assert update["remitterId"] == 7


def test_without_llm_edited_content_is_kept(tmp_path):
    # Beschreibung wurde schon manuell ersetzt -> Transkript nicht drueber
    ticket = dict(STARFACE_TICKET, content="Kunde meldet Faxproblem.")
    client = FakeClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, ticket,
                        identify=IDENTIFY_EMPLOYEE)
    processor = _processor(_config(tmp_path), client, llm=None)
    processor.process_ticket(4711)

    _, update = client.updates[0]
    assert update["content"] == "Kunde meldet Faxproblem."
    assert update["companyId"] == 94                 # Zuordnung läuft trotzdem


def test_dry_run_writes_nothing(tmp_path):
    client = FakeClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, STARFACE_TICKET,
                        identify=IDENTIFY_EMPLOYEE)
    cfg = _config(tmp_path)
    cfg.dry_run = True
    processor = _processor(cfg, client, llm=FakeLlm())
    processor.process_ticket(4711)

    assert client.comments == []
    assert client.updates == []
    # dry-run merkt sich nichts - der scharfe Lauf soll später verarbeiten
    assert not processor.state.is_done("doc:55")


def test_marker_in_ticket_prevents_duplicates(tmp_path):
    history = {"mails": STARFACE_HISTORY["mails"],
               "comments": [{"title": "Transkript",
                             "content": comment_marker("doc:55")}]}
    client = FakeClient(AUDIO_DOCUMENTS, history, STARFACE_TICKET)
    processor = _processor(_config(tmp_path), client, llm=None)
    processor.process_ticket(4711)

    assert client.comments == []
    assert processor.state.is_done("doc:55")     # State nachgetragen


MAIL_HISTORY = {"mails": [dict(STARFACE_HISTORY["mails"][0], id=356324)],
                "comments": []}

MAIL_ATTACHMENT_ROWS = [
    {"filename": "SF_M_IMG_0", "filenameDB": "att_356324_SF_M_IMG_0",
     "verzeichnis": "350000", "extension": ""},
    {"filename": "voicemail-2026-09-15_08-00.wav",
     "filenameDB": "att_356324_voicemail-2026-09-15_08-00.wav",
     "verzeichnis": "350000", "extension": "wav"},
]


def test_mail_attachment_from_storage(tmp_path):
    # Kein Ticket-Dokument - die WAV hängt an der Mail und liegt im Storage
    storage = tmp_path / "storage" / "350000"
    storage.mkdir(parents=True)
    (storage / "att_356324_voicemail-2026-09-15_08-00.wav").write_bytes(
        b"RIFF")

    cfg = _config(tmp_path)
    cfg.storage.mail_attachments_dir = str(tmp_path / "storage")
    client = FakeClient([], MAIL_HISTORY, STARFACE_TICKET)
    processor = _processor(cfg, client, llm=None,
                           mail_lookup=lambda mid: MAIL_ATTACHMENT_ROWS)
    processor.process_ticket(4711)

    assert len(client.comments) == 1
    _, title, body, _ = client.comments[0]
    assert title == "Transkript: voicemail-2026-09-15_08-00.wav"
    assert "Frau Beispiel, das Fax geht nicht" in body
    assert processor.state.is_done(
        "mail:356324:voicemail-2026-09-15_08-00.wav")


def test_mail_attachment_api_fallback(tmp_path):
    # DB nicht verfügbar (Lookup liefert None) -> Anhang über die API laden
    client = FakeClient([], MAIL_HISTORY, STARFACE_TICKET)
    client.mail_details = {356324: {"attachments": [
        {"filename": "voicemail-2026-09-15_08-00.wav",
         "url": "/api/v1/util/files/abc"}]}}
    processor = _processor(_config(tmp_path), client, llm=None,
                           mail_lookup=lambda mid: None)
    processor.process_ticket(4711)

    assert len(client.comments) == 1
    _, title, body, _ = client.comments[0]
    assert title == "Transkript: voicemail-2026-09-15_08-00.wav"
    assert "Frau Beispiel, das Fax geht nicht" in body
    assert processor.state.is_done(
        "mail:356324:voicemail-2026-09-15_08-00.wav")


def test_missing_storage_file_is_recorded_as_failure(tmp_path):
    cfg = _config(tmp_path)
    cfg.storage.mail_attachments_dir = str(tmp_path / "storage")  # leer
    client = FakeClient([], MAIL_HISTORY, STARFACE_TICKET)
    processor = _processor(cfg, client, llm=None,
                           mail_lookup=lambda mid: MAIL_ATTACHMENT_ROWS)
    processor.process_ticket(4711)

    assert client.comments == []
    assert processor.state.attempts(
        "mail:356324:voicemail-2026-09-15_08-00.wav") == 1


def test_without_audio_nothing_happens(tmp_path):
    client = FakeClient([{"id": 9, "fileName": "brief.pdf"}],
                        STARFACE_HISTORY, STARFACE_TICKET)
    processor = _processor(_config(tmp_path), client, llm=FakeLlm())
    processor.process_ticket(4711)
    assert client.comments == []
    assert client.updates == []


def test_update_notes_name_company_and_person(tmp_path):
    """Im Log stehen KUBEZ und Name, nicht die IDs."""
    client = FakeClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, STARFACE_TICKET)
    processor = _processor(
        _config(tmp_path), client, llm=None,
        labels=("ABASTU", "Herr Dr. med. Max Muster (Arzt)"))
    assignment = Assignment(company_id=94, remitter_id=7)

    _, notes = processor._build_update(STARFACE_TICKET, True, assignment,
                                       None, transcript_text="Text")
    assert "Firma ABASTU" in notes
    assert "Melder Herr Dr. med. Max Muster (Arzt)" in notes


def test_update_notes_fall_back_to_ids_without_db(tmp_path):
    client = FakeClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, STARFACE_TICKET)
    processor = _processor(_config(tmp_path), client, llm=None)
    assignment = Assignment(company_id=94, remitter_id=7)

    _, notes = processor._build_update(STARFACE_TICKET, True, assignment,
                                       None, transcript_text="Text")
    assert "Firma #94" in notes
    assert "Melder #7" in notes


class _FailingUpdateClient(FakeClient):
    """PUT quittiert mit Fehler, schreibt aber - wie TANSS es tut."""

    def __init__(self, *args, apply_write=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.apply_write = apply_write

    def update_ticket(self, ticket_id, ticket):
        self.updates.append((ticket_id, ticket))
        if self.apply_write:
            self.ticket = dict(self.ticket, **{
                key: ticket[key] for key in
                ("title", "content", "companyId", "remitterId",
                 "linkTypeId", "linkId", "assignedToDepartmentId",
                 "dueDate", "deadlineDate")
                if key in ticket})
        raise TanssApiError("PUT /api/v1/tickets/%d -> HTTP 400: "
                            "RUNTIME_EXCEPTION" % ticket_id)


def test_saved_update_survives_tanss_runtime_exception(tmp_path, caplog):
    """Betreffänderung: TANSS antwortet 400, speichert aber - kein Abbruch."""
    client = _FailingUpdateClient(AUDIO_DOCUMENTS, STARFACE_HISTORY,
                                  dict(STARFACE_TICKET),
                                  identify=IDENTIFY_EMPLOYEE)
    processor = _processor(_config(tmp_path), client, llm=FakeLlm())
    with caplog.at_level(logging.INFO, logger="tanss_triage.processor"):
        processor.process_ticket(4711)              # darf nicht fliegen

    assert len(client.updates) == 1
    assert client.ticket["title"] == "Faxversand gestört"
    assert len(client.comments) == 1
    # Im Log steht nur der Erfolg, keine irreführende Fehlermeldung
    assert any("Ticket 4711 aktualisiert" in record.message
               for record in caplog.records)
    assert all(record.levelno < logging.WARNING for record in caplog.records)


def test_lost_update_still_raises(tmp_path):
    """Wenn nichts ankam, bleibt der Fehler ein Fehler."""
    client = _FailingUpdateClient(AUDIO_DOCUMENTS, STARFACE_HISTORY,
                                  dict(STARFACE_TICKET),
                                  identify=IDENTIFY_EMPLOYEE,
                                  apply_write=False)
    processor = _processor(_config(tmp_path), client, llm=FakeLlm())
    with pytest.raises(TanssApiError):
        processor.process_ticket(4711)


class _ClosedTicketClient(FakeClient):
    """Das Ticket wurde geschlossen, bevor die Sprachnachricht dran war."""

    def update_ticket(self, ticket_id, ticket):
        self.updates.append((ticket_id, ticket))
        raise TanssApiError(
            'PUT /api/v1/tickets/%d -> HTTP 403: {"error":{"text":'
            '"CANT_CHANGE_CLOSED_TICKETS"}}' % ticket_id, status=403)


def test_closed_ticket_keeps_the_transcript_and_skips_the_update(
        tmp_path, caplog):
    """Wie #262569: PyAV-Fehler, beim Nachholen war das Ticket zu."""
    client = _ClosedTicketClient(AUDIO_DOCUMENTS, STARFACE_HISTORY,
                                 dict(STARFACE_TICKET),
                                 identify=IDENTIFY_EMPLOYEE)
    processor = _processor(_config(tmp_path), client, llm=FakeLlm())
    with caplog.at_level(logging.INFO, logger="tanss_triage.processor"):
        processor.process_ticket(4711)              # darf nicht fliegen
    assert len(client.comments) == 1
    assert any("schon geschlossen" in record.message
               for record in caplog.records)


def test_ticket_url_carries_company():
    assert ticket_url("https://tanss.abasoft.de/", 253913, 75) == (
        "https://tanss.abasoft.de/index.php?section=bug&sub=view"
        "&neueFirma=75&bugID=253913")
    # Die API kann hinter /backend liegen, die Oberfläche nicht
    assert ticket_url("https://tanss.abasoft.de/backend", 4711, 0) == (
        "https://tanss.abasoft.de/index.php?section=bug&sub=view"
        "&neueFirma=0&bugID=4711")


def test_link_to_ticket_is_last_log_line(tmp_path, caplog):
    client = FakeClient(AUDIO_DOCUMENTS, STARFACE_HISTORY,
                        dict(STARFACE_TICKET), identify=IDENTIFY_EMPLOYEE)
    processor = _processor(_config(tmp_path), client, llm=None)
    with caplog.at_level(logging.INFO, logger="tanss_triage.processor"):
        processor.process_ticket(4711)

    assert caplog.records[-1].getMessage().endswith(
        "index.php?section=bug&sub=view&neueFirma=94&bugID=4711")


def test_assignment_points_to_contact(tmp_path):
    client = FakeClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, STARFACE_TICKET)
    processor = _processor(_config(tmp_path), client, llm=None)
    assignment = Assignment(company_id=94, remitter_id=7)

    update, notes = processor._build_update(STARFACE_TICKET, True, assignment,
                                            None, transcript_text="Text")
    assert update["linkTypeId"] == LINK_TYPE_EMPLOYEE
    assert update["linkId"] == 7
    assert "Zuweisung Ansprechpartner" in notes


def test_assignment_points_to_company_without_contact(tmp_path):
    client = FakeClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, STARFACE_TICKET)
    processor = _processor(_config(tmp_path), client, llm=None)
    assignment = Assignment(company_id=94)

    update, notes = processor._build_update(STARFACE_TICKET, True, assignment,
                                            None, transcript_text="Text")
    assert update["linkTypeId"] == LINK_TYPE_COMPANY
    assert update["linkId"] == 94
    assert "Zuweisung Firma" in notes


def test_existing_assignment_is_kept(tmp_path):
    """Von Hand gewählte Zuweisung bleibt stehen."""
    client = FakeClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, STARFACE_TICKET)
    processor = _processor(_config(tmp_path), client, llm=None)
    ticket = dict(STARFACE_TICKET, linkTypeId=LINK_TYPE_COMPANY, linkId=94)
    assignment = Assignment(company_id=94, remitter_id=7)

    update, notes = processor._build_update(ticket, True, assignment, None,
                                            transcript_text="Text")
    assert update["linkTypeId"] == LINK_TYPE_COMPANY
    assert update["linkId"] == 94
    assert not any(note.startswith("Zuweisung") for note in notes)


# -- Leere Sprachnachrichten schließen ---------------------------------------

OPEN_TICKET = dict(STARFACE_TICKET, statusId=1, companyId=404)


class _SupportClient(FakeClient):
    """FakeClient, der Leistungen annimmt und einen Techniker hat."""

    def __init__(self, *args, support_error=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.support_error = support_error
        self.supports = []

    def current_employee_id(self):
        return 10468

    def create_support(self, support):
        if self.support_error:
            raise self.support_error
        self.supports.append(support)


class _SilentTranscriber:
    def __init__(self, duration=4.0, text=""):
        self.duration = duration
        self.text = text

    def transcribe(self, path):
        return Transcript(text=self.text, duration=self.duration,
                          language="de")


def _silent_processor(tmp_path, client, duration=4.0, text="", llm=None,
                      dry_run=False):
    cfg = _config(tmp_path)
    cfg.dry_run = dry_run
    processor = _processor(cfg, client, llm=llm)
    processor.transcriber = _SilentTranscriber(duration, text)
    return processor


def test_short_empty_voicemail_is_closed_with_a_support(tmp_path):
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, OPEN_TICKET)
    _silent_processor(tmp_path, client, llm=FakeLlm()).process_ticket(4711)

    support, = client.supports
    assert support["ticketId"] == 4711
    assert support["typeId"] == 55 and support["duration"] == 0
    assert support["accountingTypeId"] == 1 and support["internal"] is True
    assert support["employeeId"] == 10468
    assert support["companyId"] == 404 and support["linkId"] == 404
    assert support["linkTypeId"] == LINK_TYPE_COMPANY
    assert support["location"] == "OFFICE"
    assert support["text"] == ("Sprachnachricht ohne Inhalt (4 s) - "
                               "automatisch geschlossen.")
    # erst Betreff/Beschreibung, dann der Status
    assert [update["statusId"] for _, update in client.updates] == [1, 1000]
    assert client.updates[-1][1]["title"] == "Sprachnachricht ohne Inhalt"
    # dem Programm selbst zugewiesen (#261635)
    assert client.updates[-1][1]["assignedToEmployeeId"] == 10468
    assert "assignedToEmployeeId" not in client.updates[0][1]


def test_closed_empty_voicemail_keeps_an_existing_assignment(tmp_path):
    ticket = dict(OPEN_TICKET, assignedToEmployeeId=3071)
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, ticket)
    _silent_processor(tmp_path, client, llm=FakeLlm()).process_ticket(4711)
    assert client.updates[-1][1]["statusId"] == 1000
    assert client.updates[-1][1]["assignedToEmployeeId"] == 3071


def test_assign_to_self_can_be_switched_off(tmp_path):
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, OPEN_TICKET)
    processor = _silent_processor(tmp_path, client, llm=FakeLlm())
    processor.cfg.empty_voicemail.assign_to_self = False
    processor.process_ticket(4711)
    assert client.updates[-1][1]["statusId"] == 1000
    assert not client.updates[-1][1].get("assignedToEmployeeId")


def test_empty_voicemail_without_llm_is_closed_too(tmp_path):
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, OPEN_TICKET)
    _silent_processor(tmp_path, client).process_ticket(4711)
    assert len(client.supports) == 1
    assert client.updates[-1][1]["statusId"] == 1000


def test_long_empty_voicemail_stays_open(tmp_path):
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, OPEN_TICKET)
    _silent_processor(tmp_path, client, duration=10.0,
                      llm=FakeLlm()).process_ticket(4711)
    assert client.supports == []
    assert all(update["statusId"] == 1 for _, update in client.updates)


def test_voicemail_with_content_stays_open(tmp_path):
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, OPEN_TICKET)
    _silent_processor(tmp_path, client, duration=4.0, text="Hallo?",
                      llm=FakeLlm()).process_ticket(4711)
    assert client.supports == []


def test_second_recording_with_content_keeps_the_ticket_open(tmp_path):
    documents = AUDIO_DOCUMENTS + [{"id": 56, "fileName": "zweite.wav",
                                    "mimeType": "audio/x-wav"}]
    client = _SupportClient(documents, STARFACE_HISTORY, OPEN_TICKET)
    processor = _silent_processor(tmp_path, client)
    # die erste Aufnahme wurde schon früher verarbeitet
    processor.state.mark_done("doc:55", 4711, "transkribiert")
    processor.process_ticket(4711)
    assert client.supports == []


def test_manually_renamed_ticket_is_not_closed(tmp_path):
    ticket = dict(OPEN_TICKET, title="Rückruf Praxis Muster")
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, ticket)
    _silent_processor(tmp_path, client, llm=FakeLlm()).process_ticket(4711)
    assert client.supports == []


def test_ticket_in_progress_is_not_closed(tmp_path):
    ticket = dict(OPEN_TICKET, statusId=3)
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, ticket)
    _silent_processor(tmp_path, client, llm=FakeLlm()).process_ticket(4711)
    assert client.supports == []


def test_unassigned_empty_voicemail_goes_to_the_fallback_company(tmp_path):
    ticket = dict(OPEN_TICKET, companyId=0)
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, ticket)
    _silent_processor(tmp_path, client, llm=FakeLlm()).process_ticket(4711)
    support, = client.supports
    assert support["companyId"] == 100000
    assert client.updates[-1][1]["companyId"] == 100000


def test_failed_support_leaves_the_ticket_open(tmp_path):
    error = TanssApiError("POST -> HTTP 400", status=400)
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, OPEN_TICKET,
                            support_error=error)
    _silent_processor(tmp_path, client, llm=FakeLlm()).process_ticket(4711)
    assert all(update["statusId"] == 1 for _, update in client.updates)


def test_failed_close_is_made_up_on_the_next_run(tmp_path):
    error = TanssApiError("POST -> HTTP 400", status=400)
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, OPEN_TICKET,
                            support_error=error)
    processor = _silent_processor(tmp_path, client, llm=FakeLlm())
    processor.process_ticket(4711)
    assert processor.state.failed_tickets("emptyclose:") == [4711]
    # Der Betreff steht jetzt auf dem eigenen, die Aufnahme ist erledigt.
    client.ticket = dict(OPEN_TICKET, title="Sprachnachricht ohne Inhalt")
    client.support_error = None
    processor.process_ticket(4711)

    support, = client.supports
    assert support["text"].startswith("Sprachnachricht ohne Inhalt (4 s)")
    assert client.updates[-1][1]["statusId"] == 1000
    assert len(client.comments) == 1         # kein zweites Transkript
    assert processor.state.is_done("emptyclose:4711")


def test_zero_second_voicemail_is_closed_now_and_on_make_up(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, OPEN_TICKET)
    _silent_processor(tmp_path / "a", client, duration=0.0,
                      llm=FakeLlm()).process_ticket(4711)
    support, = client.supports
    assert support["text"].startswith("Sprachnachricht ohne Inhalt (0 s)")
    assert client.updates[-1][1]["statusId"] == 1000

    ticket = dict(OPEN_TICKET, title="Sprachnachricht ohne Inhalt")
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, ticket)
    processor = _silent_processor(tmp_path / "b", client, duration=None)
    processor.state.mark_done("doc:55", 4711, "transkribiert")
    processor.process_ticket(4711)
    assert len(client.supports) == 1
    assert client.updates[-1][1]["statusId"] == 1000


def test_make_up_skips_a_renamed_ticket(tmp_path):
    ticket = dict(OPEN_TICKET, title="Rückruf Praxis Muster")
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, ticket)
    processor = _silent_processor(tmp_path, client)
    processor.state.mark_done("doc:55", 4711, "transkribiert")
    processor.process_ticket(4711)
    assert client.supports == [] and client.updates == []


def test_make_up_never_books_a_second_support(tmp_path):
    ticket = dict(OPEN_TICKET, title="Sprachnachricht ohne Inhalt")
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, ticket)
    processor = _silent_processor(tmp_path, client)
    processor.state.mark_done("doc:55", 4711, "transkribiert")
    processor.state.mark_done("emptyclose:4711", 4711,
                              "Leistung angelegt, Schließen gescheitert")
    processor.process_ticket(4711)
    assert client.supports == []


def test_closing_can_be_switched_off(tmp_path):
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, OPEN_TICKET)
    processor = _silent_processor(tmp_path, client, llm=FakeLlm())
    processor.cfg.empty_voicemail.enabled = False
    processor.process_ticket(4711)
    assert client.supports == []


def test_dry_run_closes_nothing(tmp_path):
    client = _SupportClient(AUDIO_DOCUMENTS, STARFACE_HISTORY, OPEN_TICKET)
    _silent_processor(tmp_path, client, llm=FakeLlm(),
                      dry_run=True).process_ticket(4711)
    assert client.supports == [] and client.updates == []
