"""
Usage: pytest tests/test_contacts.py

Autor: SO, (c) abasoft GmbH 2026-12-04
Datei: test_contacts.py
Beschreibung: Prüft den Namensabgleich gegen die Ansprechpartner einer
              Firma und die Regel, wann Melder und Zuweisung gesetzt
              werden dürfen.
Letzte Änderung: 2026-12-04
"""

from tanss_triage.contacts import (LINK_TYPE_COMPANY, LINK_TYPE_EMPLOYEE,
                                   assign_person, contact_label,
                                   may_assign_person, match_contact_by_name,
                                   name_words)

CONTACTS = [
    {"id": 2145, "vorname": "Lea", "nachname": "o'Connor", "funktion": "",
     "email": ""},
    {"id": 5166, "vorname": "Matthias", "nachname": "Rozak",
     "funktion": "Arzt", "email": "praxis@beispiel.example"},
    {"id": 7001, "vorname": "Nicole", "nachname": "Schiesser",
     "funktion": "Praxismanagerin", "email": ""},
    {"id": 7002, "vorname": "Laura", "nachname": "Schiesser",
     "funktion": "MFA", "email": ""},
    {"id": 7003, "vorname": "", "nachname": "Ruppel-Tröstrum",
     "funktion": "", "email": ""},
    {"id": 7004, "vorname": "", "nachname": "Meier", "funktion": "",
     "email": ""},
    {"id": 7005, "vorname": "", "nachname": "Meier", "funktion": "",
     "email": ""},
]


def test_name_words_drop_titles_and_salutation():
    assert name_words("Dr. Rozak") == {"rozak"}
    assert name_words("Fr. Dr. med. Ruppel-Tröstrum") == {"ruppel-tröstrum"}
    assert name_words("Praxis Dr.Oswald") == {"oswald"}


def test_surname_with_title_matches():
    assert match_contact_by_name("Dr. Rozak", CONTACTS) == 5166


def test_surname_with_apostrophe_matches():
    assert match_contact_by_name("Lea O'Connor", CONTACTS) == 2145


def test_first_name_decides_between_same_surnames():
    assert match_contact_by_name("Schiesser Nicole", CONTACTS) == 7001
    assert match_contact_by_name("Laura Schiesser", CONTACTS) == 7002


def test_same_surname_without_first_name_is_ambiguous():
    assert match_contact_by_name("Schiesser", CONTACTS) is None
    assert match_contact_by_name("Fr. Meier", CONTACTS) is None


def test_hyphenated_surname_matches():
    assert match_contact_by_name("Ruppel-Tröstrum", CONTACTS) == 7003


def test_unknown_or_empty_name_matches_nobody():
    assert match_contact_by_name("Frau Polizzotto", CONTACTS) is None
    assert match_contact_by_name("", CONTACTS) is None
    assert match_contact_by_name("Dr. Rozak", []) is None


def test_contact_label_for_the_prompt():
    assert contact_label(CONTACTS[1]) == ("Matthias Rozak (Arzt), "
                                          "praxis@beispiel.example")
    assert contact_label(CONTACTS[0]) == "Lea o'Connor"


def test_person_may_be_assigned_without_or_with_company_link():
    assert may_assign_person({"companyId": 180, "linkTypeId": 0})
    assert may_assign_person({"companyId": 180,
                              "linkTypeId": LINK_TYPE_COMPANY,
                              "linkId": 180})


def test_assigned_person_or_other_link_stays():
    assert not may_assign_person({"companyId": 180,
                                  "linkTypeId": LINK_TYPE_EMPLOYEE,
                                  "linkId": 2145})
    # Zuweisung auf eine andere Firma oder ein Gerät hat jemand gewählt.
    assert not may_assign_person({"companyId": 180,
                                  "linkTypeId": LINK_TYPE_COMPANY,
                                  "linkId": 181})
    assert not may_assign_person({"companyId": 180, "linkTypeId": 4,
                                  "linkId": 99})


def test_no_person_without_company():
    assert not may_assign_person({"companyId": 0, "linkTypeId": 0})


def test_assign_person_keeps_an_existing_remitter():
    update = {"remitterId": 0}
    assign_person(update, 5166)
    assert update == {"remitterId": 5166, "linkTypeId": LINK_TYPE_EMPLOYEE,
                      "linkId": 5166}
    update = {"remitterId": 4711}
    assign_person(update, 5166)
    assert update["remitterId"] == 4711 and update["linkId"] == 5166
