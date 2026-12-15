"""
Usage: from tanss_triage.closing import support_for, closing_update

Autor: SO, (c) abasoft GmbH 2026-12-10
Datei: closing.py
Beschreibung: Gemeinsame Bausteine zum Schließen eines Tickets mit einer
              Leistung - für leere Sprachnachrichten (processor.py) und
              automatische Antworten (auto_reply.py). TANSS schließt
              Tickets nur mit Leistung: erst die Leistung anlegen, dann
              den Status setzen. Die Einstellungen kommen aus
              [empty_voicemail] bzw. [auto_reply] und tragen dieselben
              Felder (support_type_id, duration_minutes,
              accounting_type_id, internal, done_status_id,
              assign_to_self).
Letzte Änderung: 2026-12-10
"""

import time

# bug.linkTypID 2 = Firma (linkID ist die firmenID)
LINK_TYPE_COMPANY = 2


def support_for(settings, ticket_id, company_id, text, employee_id):
    """Die Leistung, mit der das Ticket geschlossen wird."""
    return {
        "ticketId": ticket_id,
        "date": int(time.time()),
        "duration": int(settings.duration_minutes),
        "typeId": int(settings.support_type_id),
        "accountingTypeId": int(settings.accounting_type_id),
        "internal": bool(settings.internal),
        "text": text,
        "location": "OFFICE",
        "companyId": company_id,
        "linkTypeId": LINK_TYPE_COMPANY,
        "linkId": company_id,
        "employeeId": employee_id,
    }


def closing_update(settings, ticket, company_id, employee_id):
    """Das Ticket als erledigt - mit Firma, falls es keine hatte, und dem
    Programm (API-Benutzer) als Bearbeiter, solange keiner eingetragen
    ist."""
    closing = dict(ticket)
    closing["statusId"] = int(settings.done_status_id)
    if not closing.get("companyId"):
        closing["companyId"] = company_id
    if (settings.assign_to_self and employee_id
            and not closing.get("assignedToEmployeeId")):
        closing["assignedToEmployeeId"] = int(employee_id)
    return closing
