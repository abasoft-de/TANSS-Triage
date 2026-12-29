"""
Usage: from tanss_triage.mail_assignment import MailAssigner

Autor: SO, (c) abasoft GmbH 2026-12-04
Datei: mail_assignment.py
Beschreibung: Ordnet Mail-Tickets aus dem EVA-Supportformular ohne LLM
              zu. EVA schreibt den Kundenkürzel der Praxis und den Namen
              der meldenden Person in jede Formular-Mail ("Kubez aus
              System: MUSTER", "Name: Dr. Testarzt"); TANSS legt das Ticket
              trotzdem ohne Firma an.
              - Firma: der KUBEZ wird gegen firmen.displayID aufgelöst -
                genau eine aktive Firma, sonst nichts -, solange das
                Ticket noch keiner Firma gehört.
              - Person: der Name wird gegen die aktiven Ansprechpartner
                der Firma abgeglichen (contacts.py); passt genau einer,
                wird er Melder (falls leer) und Zuweisung (falls leer oder
                nur die Firma). Sonst entscheidet danach das LLM der
                Mail-Triage, wie bei freien Mails.
Letzte Änderung: 2026-12-23
"""

import logging
import re

from .contacts import (LINK_TYPE_COMPANY, assign_person, contact_name,
                       may_assign_person, match_contact_by_name)
from .processor import ticket_url
from .tanss_client import TanssApiError, apply_ticket_update

LOG = logging.getLogger("tanss_triage.mail_assignment")

KEY_PREFIX = "mailassign:"
STATUS_DONE = 1000
# Ein KUBEZ ist kurz: Buchstaben und Ziffern, Zweigstellen mit "-" oder "_"
# (MUSTER-NORD, MUSTER_2).
KUBEZ_PATTERN = r"([A-Za-z0-9][A-Za-z0-9_-]{1,19})(?![\w-])"


def item_key(ticket_id):
    """State-Schlüssel der Zuordnung eines Tickets."""
    return "%s%d" % (KEY_PREFIX, int(ticket_id))


def _field_pattern(label):
    # Feld am Zeilenanfang; der Wert muss auf derselben Zeile stehen - ein
    # leeres Feld greift nicht auf die nächste ("Kubez aus System:" /
    # "EIO aus System: 0").
    return r"(?m)^[ \t]*%s[ \t]*:[ \t]*" % re.escape(label)


def is_form_mail(text, kubez_labels):
    """Stammt die Mail aus dem EVA-Formular (trägt sie das KUBEZ-Feld,
    auch leer)?"""
    return any(re.search(_field_pattern(label), text or "", re.IGNORECASE)
               for label in kubez_labels or [])


def extract_kubez(text, labels):
    """Der Kürzel hinter dem ersten Feld aus labels ("Kubez aus System:
    MUSTER" -> "MUSTER") oder "", wenn keins da oder das Feld leer ist."""
    for label in labels or []:
        match = re.search(_field_pattern(label) + KUBEZ_PATTERN,
                          text or "", re.IGNORECASE)
        if match:
            return match.group(1).upper()
    return ""


def extract_form_name(text, labels):
    """Der Eintrag im Namensfeld ("Name: Dr. Testarzt" -> "Dr. Testarzt") oder
    ""."""
    for label in labels or []:
        match = re.search(_field_pattern(label) + r"([^\r\n]*)",
                          text or "", re.IGNORECASE)
        if match and match.group(1).strip():
            return match.group(1).strip()
    return ""


class MailAssigner:
    """Firma und Person eines Formular-Tickets aus KUBEZ und Namensfeld."""

    def __init__(self, cfg, client, state, origin_lookup, company_lookup,
                 contacts_lookup):
        self.cfg = cfg
        self.client = client
        self.state = state
        # ticket_id -> Dict aus db.fetch_origin_mail ({} = keine Mail,
        # None = DB nicht da)
        self.origin_lookup = origin_lookup
        # kubez -> Liste von Dicts (ID, sperre) aus db.companies_by_kubez,
        # None = DB nicht da
        self.company_lookup = company_lookup
        # company_id -> Liste von Dicts aus db.company_contacts, None = DB
        # nicht da
        self.contacts_lookup = contacts_lookup

    @property
    def active(self):
        return bool(self.cfg.mail_assignment.enabled)

    def process_ticket(self, ticket_id, force=False):
        """Bearbeitet ein Ticket, höchstens einmal; wirft nie.

        force übergeht den State (Einzellauf). Ein Fehler (Datenbank, API)
        wird gezählt - der Poller reiht das Ticket später erneut ein.
        """
        if not self.active:
            return
        key = item_key(ticket_id)
        if not force and self.state.is_done(key):
            return
        try:
            detail = self._process(ticket_id)
        except Exception as error:
            if self.cfg.dry_run:
                LOG.exception("[dry-run] Zuordnung von Ticket %d "
                              "fehlgeschlagen.", ticket_id)
                return
            retry = self.state.mark_failed(key, ticket_id, str(error))
            LOG.warning("Zuordnung von Ticket %d fehlgeschlagen%s: %s",
                        ticket_id,
                        "" if retry else " (endgültig aufgegeben)", error)
            return
        if not self.cfg.dry_run:
            self.state.mark_done(key, ticket_id, detail)

    def _company_id(self, ticket_id, kubez):
        """Die eine aktive Firma zum Kürzel - oder 0 (mit Logzeile)."""
        rows = self.company_lookup(kubez)
        if rows is None:
            raise RuntimeError("TANSS-Datenbank nicht verfügbar.")
        active = [row["ID"] for row in rows if row.get("sperre") != "Y"]
        if len(active) == 1:
            return active[0]
        if not rows:
            LOG.info("Ticket %d: KUBEZ %s gibt es in TANSS nicht.",
                     ticket_id, kubez)
        elif not active:
            LOG.info("Ticket %d: KUBEZ %s gehört nur gesperrten Firmen.",
                     ticket_id, kubez)
        else:
            LOG.info("Ticket %d: KUBEZ %s ist nicht eindeutig (Firmen %s).",
                     ticket_id, kubez,
                     ", ".join(str(company) for company in active))
        return 0

    def _process(self, ticket_id):
        """Die eigentliche Arbeit; liefert den Vermerk für den State."""
        settings = self.cfg.mail_assignment
        mail = self.origin_lookup(ticket_id)
        if mail is None:
            raise RuntimeError("TANSS-Datenbank nicht verfügbar.")
        if not mail or mail.get("inbound") != "Y":
            return "keine Ursprungsmail"
        text = mail.get("text")
        if not is_form_mail(text, settings.kubez_labels):
            return "keine Formular-Mail"
        kubez = extract_kubez(text, settings.kubez_labels)
        company_id = self._company_id(ticket_id, kubez) if kubez else 0
        name = extract_form_name(text, settings.name_labels)

        try:
            ticket = self.client.get_ticket(ticket_id)
        except TanssApiError as error:
            if error.status not in (403, 404):
                raise
            LOG.info("Ticket %d: keine Zuordnung - über die API nicht "
                     "lesbar (%s).", ticket_id, error.status)
            return "nicht lesbar (%s)" % error.status
        if not ticket:
            return "Ticket gibt es nicht (mehr)"
        if ticket.get("statusId") == STATUS_DONE:
            return "schon erledigt"

        update = dict(ticket)
        notes = []
        if company_id and not ticket.get("companyId"):
            update["companyId"] = company_id
            notes.append("Firma %s" % kubez)
            if not ticket.get("linkTypeId"):
                # Wie bei Starface: ohne Zuweisung stünde das Ticket zwar
                # bei der Firma, wäre aber keinem Objekt zugewiesen.
                update["linkTypeId"] = LINK_TYPE_COMPANY
                update["linkId"] = company_id
        elif ticket.get("companyId") and company_id \
                and ticket.get("companyId") != company_id:
            LOG.debug("Ticket %d: gehört schon Firma %s (KUBEZ %s) - bleibt.",
                      ticket_id, ticket.get("companyId"), kubez)

        if name and may_assign_person(update):
            contacts = self.contacts_lookup(update["companyId"])
            if contacts is None:
                raise RuntimeError("TANSS-Datenbank nicht verfügbar.")
            contact_id = match_contact_by_name(name, contacts)
            if contact_id:
                assign_person(update, contact_id)
                notes.append("Person %s" % contact_name(contacts, contact_id))
            else:
                LOG.info("Ticket %d: Name \"%s\" passt zu keinem oder "
                         "mehreren Ansprechpartnern - die Mail-Triage "
                         "entscheidet.", ticket_id, name)

        if not notes:
            return "nichts zuzuordnen"
        url = ticket_url(self.cfg.tanss.base_url, ticket_id,
                         update.get("companyId"))
        if self.cfg.dry_run:
            LOG.info("[dry-run] Ticket %d: %s - %s", ticket_id,
                     ", ".join(notes), url)
            return "dry-run"
        apply_ticket_update(self.client, ticket_id, update)
        LOG.info("Ticket %d zugeordnet aus dem Formular (%s): %s", ticket_id,
                 ", ".join(notes), url)
        return ", ".join(notes)
