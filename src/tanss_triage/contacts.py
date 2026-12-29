"""
Usage: from tanss_triage.contacts import match_contact_by_name

Autor: SO, (c) abasoft GmbH 2026-12-04
Datei: contacts.py
Beschreibung: Ansprechpartner eines Mail-Tickets: Namensabgleich gegen die
              Ansprechpartner der Firma (Formularfeld "Name:"), die Zeilen
              der Kandidatenliste für das LLM und die Regel, wann Melder
              und Zuweisung gesetzt werden dürfen. Gesetzt wird nur, was
              leer ist - die Zuweisung auch, wenn sie bloß auf die Firma
              des Tickets zeigt (die setzt TANSS-Triage selbst als
              Vorstufe). Eine Person, die schon zugewiesen ist, bleibt.
Letzte Änderung: 2026-12-23
"""

import re

LINK_TYPE_COMPANY = 2
LINK_TYPE_EMPLOYEE = 3

# Wörter, die im Namensfeld stehen, aber keinen Namen tragen.
NAME_NOISE = {"dr", "dres", "med", "prof", "fr", "frau", "hr", "herr",
              "praxis", "mfa", "team", "von", "und", "der", "die", "das"}


def name_words(text):
    """Die Wörter eines Namensfelds, klein, ohne Titel und Anrede
    ("Dr. Testarzt" -> {"testarzt"}, "Beispiel Erika" -> {"beispiel",
    "erika"}). Bindestrich und Apostroph bleiben Teil des Namens."""
    words = set()
    for word in re.split(r"[^\w'-]+", (text or "").lower()):
        word = word.strip("'-")
        if len(word) >= 3 and word not in NAME_NOISE:
            words.add(word)
    return words


def match_contact_by_name(name, contacts):
    """Die id des einen Ansprechpartners, dessen Nachname im Namensfeld
    steht - bei mehreren mit gleichem Nachnamen entscheidet der Vorname.
    None, wenn keiner oder mehrere passen.

    Gemessen an 814 Formular-Tickets (Okt.-Dez. 2026): eindeutig in 72 %,
    davon zu 90 % die Person, die auch die Kolleg*innen zugewiesen haben.
    """
    words = name_words(name)
    if not words:
        return None
    hits = [contact for contact in contacts or []
            if (contact.get("nachname") or "").strip().lower() in words]
    if len(hits) > 1:
        hits = [contact for contact in hits
                if (contact.get("vorname") or "").strip().lower() in words]
    return hits[0]["id"] if len(hits) == 1 else None


def contact_label(contact):
    """Eine Zeile der Kandidatenliste: "Vorname Nachname (Funktion),
    adresse@praxis.example"."""
    name = " ".join(part.strip() for part in (contact.get("vorname"),
                                              contact.get("nachname"))
                    if isinstance(part, str) and part.strip())
    funktion = (contact.get("funktion") or "").strip()
    if funktion:
        name = "%s (%s)" % (name, funktion) if name else funktion
    email = (contact.get("email") or "").strip()
    return "%s, %s" % (name, email) if email else name


def contact_name(contacts, contact_id):
    """Vor- und Nachname zur id - fürs Log."""
    for contact in contacts or []:
        if contact.get("id") == contact_id:
            return " ".join(part.strip() for part in (contact.get("vorname"),
                                                      contact.get("nachname"))
                            if isinstance(part, str) and part.strip())
    return str(contact_id)


def may_assign_person(ticket):
    """Darf an diesem Ticket noch eine Person zugewiesen werden? Ja, wenn
    es einer Firma gehört und die Zuweisung leer ist oder auf diese Firma
    zeigt."""
    company_id = ticket.get("companyId")
    if not company_id:
        return False
    link_type = ticket.get("linkTypeId") or 0
    if not link_type:
        return True
    return (link_type == LINK_TYPE_COMPANY
            and ticket.get("linkId") == company_id)


def assign_person(update, contact_id):
    """Trägt die Person in das Update ein: als Zuweisung und - wenn noch
    keiner da ist - als Melder."""
    update["linkTypeId"] = LINK_TYPE_EMPLOYEE
    update["linkId"] = contact_id
    if not update.get("remitterId"):
        update["remitterId"] = contact_id
