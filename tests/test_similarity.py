"""
Usage: pytest tests/test_similarity.py

Autor: SO, (c) abasoft GmbH 2026-11-30
Datei: test_similarity.py
Beschreibung: Prüft den Textvergleich für Schleifen- und Systemmails:
              Zeitstempel und Zähler dürfen nichts ändern, ein anderer
              Ereignistyp muss unter der Schwelle bleiben, Banner und
              zitierter Verlauf zählen nicht mit, ebenso wenig MIME-Reste
              und base64-Anhänge im Mailtext.
Letzte Änderung: 2026-12-15
"""

import base64

from tanss_triage.similarity import (COMPARE_LIMIT, is_similar,
                                     normalize_for_compare, sender_matches,
                                     similarity_percent)

ALERT_ONE = ("HPE iLO AlertMail-002: (CRITICAL) Critical Temperature "
             "Threshold Exceeded\nEVENT (30 Nov 17:25): Critical Temperature "
             "Threshold Exceeded (Temperature Sensor 3, Location Ambient, "
             "Temperature 23C)\niLO Name: ILOXX12345678\nIP: 10.0.0.17")
ALERT_TWO = ("HPE iLO AlertMail-007: (CRITICAL) Critical Temperature "
             "Threshold Exceeded\nEVENT (30 Nov 17:40): Critical Temperature "
             "Threshold Exceeded (Temperature Sensor 3, Location Ambient, "
             "Temperature 24C)\niLO Name: ILOXX12345678\nIP: 10.0.0.17")
RECOVERY = ("HPE iLO AlertMail-008: (INFO) Server is operational again "
            "after thermal shutdown\nEVENT (30 Nov 17:41): Server is "
            "operational again after thermal shutdown.\niLO Name: "
            "ILOXX12345678\nIP: 10.0.0.17")


def test_timestamps_and_counters_do_not_matter():
    assert similarity_percent(ALERT_ONE, ALERT_TWO) == 100.0
    assert is_similar(ALERT_ONE, ALERT_TWO, 90)


def test_other_event_type_stays_below_threshold():
    assert similarity_percent(ALERT_ONE, RECOVERY) < 90
    assert not is_similar(ALERT_ONE, RECOVERY, 90)


def test_small_text_difference_is_tolerated():
    first = "Wir sind vom 01.12. bis 05.12.2026 im Urlaub. " * 8
    second = first + "Ihre Praxis Muster"
    assert 90 < similarity_percent(first, second) < 100
    assert is_similar(first, second, 90)


def test_banner_and_quoted_history_are_ignored():
    plain = "Vielen Dank für Ihre Nachricht, wir melden uns."
    wrapped = ("WARNUNG: EXTERNE NACHRICHT - Bitte seien Sie vorsichtig!\n"
               + plain + " Wir bearbeiten Ihr Anliegen so bald wie möglich."
               "\n\nAm 30.11.2026 um 10:35 schrieb abasoft Support:\n"
               "> Sehr geehrte Damen und Herren")
    assert "warnung" not in normalize_for_compare(wrapped)
    assert "schrieb" not in normalize_for_compare(wrapped)


def _irmc_mail(message, report):
    """iRMC-Meldung, wie TANSS sie speichert: MIME-Gerüst im Text, der
    Systembericht als base64-Anhang."""
    encoded = base64.encodebytes(report.encode()).decode()
    return ("--part\nContent-Type: text/plain; charset=\"utf-8\"\n"
            "Content-Transfer-Encoding: quoted-printable\n\n"
            "Message: " + message + "\n Severity: Major\n\n"
            "  Server Name : RMManager\n  SerialNumber: EWBT011040\n\n"
            "--part\nContent-Type: application/octet-stream; "
            "name=\"SystemReport.xml\"\nContent-Transfer-Encoding: base64\n\n"
            + encoded + "--part--\n")


def test_attached_reports_do_not_decide_similarity():
    low = "00200 Battery voltage 'BATT 3.0V' low warning : 0.72 Volt"
    fan = "23003 'FAN PSU2': Redundant fan failed"
    report_a = "<Root>" + " ".join("<Item n='%d'/>" % i for i in range(400))
    report_b = "<Root>" + " ".join("<Fan id='%d'/>" % i for i in range(400))
    # gleiche Meldung, ganz anderer Bericht: gleich
    assert similarity_percent(_irmc_mail(low, report_a),
                              _irmc_mail(low, report_b)) == 100.0
    # andere Meldung, gleicher Bericht: der Bericht hebt sie nicht an
    assert not is_similar(_irmc_mail(low, report_a),
                          _irmc_mail(fan, report_a), 90)
    assert "Content-Type" not in normalize_for_compare(
        _irmc_mail(low, report_a))


def test_empty_texts():
    assert similarity_percent("", "") == 100.0
    assert similarity_percent("", "etwas") == 0.0
    assert not is_similar("", "etwas", 90)
    assert is_similar(None, "", 90)


def test_long_texts_are_clipped():
    text = "Zeile mit Inhalt\n" * 5000
    assert len(normalize_for_compare(text)) <= COMPARE_LIMIT


def test_sender_patterns():
    assert sender_matches("KUBEZ@Tele-X.abasoft-gmbh.de", ["@tele-x."])
    assert not sender_matches("praxis@example.org", ["@tele-x.", ""])
    assert not sender_matches(None, ["x"])


# Auto-Antwort einer Praxis (15.12.2026): TANSS speicherte sie ohne
# Zeichensatz mit "?" statt Umlaut, Graph liefert sie richtig.
PRAXIS_REPLY = (
    "WARNUNG: EXTERNE NACHRICHT - Bitte seien Sie vorsichtig beim Öffnen "
    "von Links oder Anhängen, da die Inhalte ein Sicherheitsrisiko "
    "darstellen können!\n\nSehr geehrte Damen und Herren,\n\nVielen Dank "
    "für Ihre Nachricht,\nWir haben Ihr Anliegen erhalten und kümmern uns "
    "so schnell wie möglich darum. Aufgrund des täglichen "
    "Patientenaufkommens kann die Bearbeitung in Einzelfällen etwas Zeit "
    "in Anspruch nehmen.\n\nBitte sehen Sie in der Zwischenzeit von "
    "mehrfachen Anfragen zum selben Thema ab - wir melden und zuverlässig "
    "bei Ihnen zurück.\n\nIn dringenden medizinischen Fällen wenden Sie "
    "sich bitte telefonisch an uns oder - außerhalb unserer Sprechzeiten - "
    "an den ärztlichen Bereitschaftsdienst unter 116 117 bzw. im Notfall "
    "an die 112.\n\nVielen Dank für Ihr Verständnis.\nIhre Urologische "
    "Praxis Dr. Mseddi\n")


def test_umlauts_lost_in_tanss_still_match_the_mailbox_copy():
    stored = "".join("?" if ord(char) > 127 else char
                     for char in PRAXIS_REPLY)
    assert "?ffnen" in stored
    assert is_similar(PRAXIS_REPLY, stored, 90)
    assert is_similar("Grüße aus Köln", "Gr??e aus K?ln", 100)
