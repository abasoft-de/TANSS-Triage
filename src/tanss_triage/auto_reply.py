"""
Usage: from tanss_triage.auto_reply import AutoReplyCloser

Autor: SO, (c) abasoft GmbH 2026-12-10
Datei: auto_reply.py
Beschreibung: Schließt Tickets, die nur aus der automatischen Antwort eines
              Postfachs bestehen - die Praxis-Info für Patienten ("Rezepte
              liegen innerhalb eines Tages bereit"), die Abwesenheitsnotiz,
              "Ihre Mail ist eingegangen". Bisher schlossen die
              Kolleg*innen sie von Hand ("Automatische Rückantwort").
              Erkannt wird eine solche Antwort am Header (Auto-Submitted:
              auto-replied, X-Autoreply ...) oder - wenn sie keinen setzt
              - vom LLM der Mail-Triage (Art "autoantwort"). Gemeint sind
              nur Antworten, die an Menschen gerichtet sind: Meldungen von
              Geräten und Programmen (Backup, Sensorwerte, Monitoring)
              und Unzustellbarkeitsmeldungen bleiben offen.
              Die Schleifen-Wache geht vor: ein erkanntes Ticket wird nur
              vorgemerkt (im State) und erst nach delay_minutes geschlossen
              - wenn die Wache es dann weder beobachtet noch einer
              Schleife zugeordnet hat, es nicht zusammengeführt wurde und
              noch offen und niemandem (außer dem Programm) zugewiesen ist.
              Geschlossen wird wie bei leeren Sprachnachrichten: Leistung,
              Status erledigt, Zuweisung an das Programm.
              Antwortet die Auto-Antwort auf eine Mail, die jemand kurz
              zuvor aus einem Ticket geschrieben hat, wird ihr Ticket
              stattdessen sofort in dieses Ticket zusammengeführt
              (merge_into_origin): Die Abwesenheitsnotiz gehört dorthin,
              wo geschrieben wurde. Darauf muss die Wache nicht warten -
              wird eine Schleife daraus, führt sie in dasselbe Ticket.
Letzte Änderung: 2026-12-16
"""

import logging
import re

from .closing import closing_update, support_for
from .mail_loop import in_reply_to, message_domain
from .similarity import sender_matches
from .system_mails import is_auto_reply, is_system_sender
from .tanss_client import (TanssApiError, apply_ticket_update,
                           is_gone_ticket_error)

LOG = logging.getLogger("tanss_triage.auto_reply")

KEY_PREFIX = "autoreply:"
REASON_HEADER = "Auto-Antwort-Header"
REASON_LLM = "Auto-Antwort laut LLM"

# Unzustellbarkeitsmeldungen tragen oft auch "auto-replied" - sie sagen
# aber, dass eine Mail nicht ankam, und bleiben offen.
BOUNCE_SENDERS = ["mailer-daemon@", "postmaster@"]
BOUNCE_SUBJECT = re.compile(
    r"undeliver|unzustellbar|nicht zugestellt|delivery status|"
    r"delivery (has )?failed|returned mail|mail delivery|"
    r"zustellung fehlgeschlagen|übermittlungsfehler", re.IGNORECASE)


def item_key(ticket_id):
    """State-Schlüssel der Auto-Antwort-Erledigung eines Tickets."""
    return "%s%d" % (KEY_PREFIX, int(ticket_id))


def is_bounce(mail):
    """Unzustellbarkeitsmeldung (nach Absender oder Betreff)?"""
    mail = mail or {}
    return bool(sender_matches(mail.get("sender"), BOUNCE_SENDERS)
                or BOUNCE_SUBJECT.search(mail.get("subject") or ""))


class AutoReplyCloser:
    """Merkt Auto-Antwort-Tickets vor und schließt sie nach der Wartezeit."""

    def __init__(self, cfg, client, state, origin_lookup, loop_claim=None,
                 reply_origin=None, on_merged=None):
        self.cfg = cfg
        self.client = client
        self.state = state
        # ticket_id -> Dict aus db.fetch_origin_mail ({} = keine Mail,
        # None = DB nicht da)
        self.origin_lookup = origin_lookup
        # ticket_id -> "" | "beobachtet" | "Schleife" (MailLoopGuard.claim)
        self.loop_claim = loop_claim
        # (mail_id, sender, in_reply_to) -> Ticket, aus dem dem Absender
        # kurz vor seiner Antwort geschrieben wurde (db.reply_origin_ticket;
        # 0 = keins, None = DB nicht da). Ohne wird nur geschlossen.
        self.reply_origin = reply_origin
        # (ticket_id, target_id, mail): MailLoopGuard.note_merged
        self.on_merged = on_merged

    @property
    def active(self):
        return bool(self.cfg.auto_reply.enabled)

    @property
    def delay_seconds(self):
        return max(0, int(self.cfg.auto_reply.delay_minutes)) * 60

    # -- Erkennen und Vormerken

    def header_reason(self, mail):
        """Auto-Antwort nach Header, die geschlossen werden darf - oder ""."""
        mail = mail or {}
        if mail.get("inbound") != "Y" or not is_auto_reply(mail.get("headers")):
            return ""
        sender = mail.get("sender")
        if (sender_matches(sender, self.cfg.starface.sender_patterns)
                or sender_matches(sender, self.cfg.duplicates.own_senders)
                or sender_matches(sender,
                                  self.cfg.mail_triage.exclude_senders)
                or is_system_sender(sender, self.cfg.system_mails)
                or is_bounce(mail)):
            return ""
        return REASON_HEADER

    def consider(self, ticket_id):
        """Prüft die Ursprungsmail auf einen Auto-Antwort-Header. Gehört
        die Antwort in ein Ticket, aus dem kurz zuvor geschrieben wurde,
        wird sie dorthin zusammengeführt; sonst wird das Ticket zum
        Schließen vorgemerkt. Wirft nie.

        Liefert True, wenn es das Ticket nicht mehr gibt (zusammengeführt)
        - dann ist nichts mehr aufzubereiten.
        """
        if not self.active:
            return False
        try:
            mail = self.origin_lookup(ticket_id)
        except Exception as error:
            LOG.warning("Ticket %d: Ursprungsmail nicht lesbar (%s) - keine "
                        "Auto-Antwort-Prüfung.", ticket_id, error)
            return False
        reason = self.header_reason(mail)
        if not reason:
            return False
        if self.merge_into_origin(ticket_id, mail):
            return True
        self.schedule(ticket_id, reason)
        return False

    # -- Ins Ursprungsticket zusammenführen

    def origin_ticket(self, ticket_id, mail):
        """Das Ticket, aus dem die Mail geschrieben wurde, auf die diese
        Auto-Antwort antwortet - oder 0.

        Die Antwort muss sich auf eine Mail beziehen (In-Reply-To), und
        zwar nicht auf eine Eingangsbestätigung von TANSS: Die schreibt
        kein Mensch, und ihr Ticket ist die Auto-Antwort selbst oder eine
        Schleife - Sache der Wache.
        """
        reference = in_reply_to(mail.get("headers"))
        if not reference:
            return 0
        domain = message_domain(self.cfg)
        if domain and ("@%s>" % domain) in reference.lower():
            return 0
        sender = (mail.get("sender") or "").strip().lower()
        target = self.reply_origin(mail.get("mail_id"), sender, reference)
        if not target or target == ticket_id:
            return 0
        return target

    def merge_into_origin(self, ticket_id, mail):
        """Führt das Ticket einer Auto-Antwort in das Ticket zusammen, aus
        dem dem Absender kurz zuvor geschrieben wurde. True, wenn das
        geschehen ist; wirft nie."""
        if not self.cfg.auto_reply.merge_into_origin \
                or self.reply_origin is None:
            return False
        key = item_key(ticket_id)
        if self.state.is_done(key) or self.state.is_pending(key):
            return False
        if self.loop_claim and self.loop_claim(ticket_id) == "Schleife":
            return False                # die Wache führt es schon zusammen
        sender = (mail.get("sender") or "").strip().lower()
        try:
            target = self.origin_ticket(ticket_id, mail)
        except Exception as error:
            LOG.warning("Ticket %d: Ursprungsticket der Auto-Antwort nicht "
                        "ermittelbar (%s) - wird stattdessen geschlossen.",
                        ticket_id, error)
            return False
        if not target:
            return False
        if self.cfg.dry_run:
            LOG.info("[dry-run] Ticket %d: Auto-Antwort von %s würde in "
                     "#%d zusammengeführt.", ticket_id, sender, target)
            return False
        try:
            self.client.merge_tickets(ticket_id, target)
        except Exception as error:
            LOG.warning("Ticket %d: Auto-Antwort ließ sich nicht in #%d "
                        "zusammenführen (%s) - wird stattdessen "
                        "geschlossen.", ticket_id, target, error)
            return False
        self.state.mark_done(key, ticket_id,
                             "in Ursprungsticket #%d zusammengeführt" % target)
        LOG.info("Ticket %d: Auto-Antwort von %s in #%d zusammengeführt - "
                 "von dort wurde dem Absender kurz vorher geschrieben.",
                 ticket_id, sender, target)
        if self.on_merged:
            try:
                self.on_merged(ticket_id, target, mail)
            except Exception:
                LOG.exception("Ticket %d: Schleifen-Wache nicht "
                              "benachrichtigt.", ticket_id)
        return True

    def schedule(self, ticket_id, reason):
        """Merkt ein Ticket zum Schließen vor - höchstens einmal."""
        if not self.active:
            return
        key = item_key(ticket_id)
        if self.state.is_done(key) or self.state.is_pending(key):
            return
        minutes = self.delay_seconds // 60
        if self.cfg.dry_run:
            LOG.info("[dry-run] Ticket %d: %s - würde in %d Minuten "
                     "geschlossen.", ticket_id, reason, minutes)
            return
        self.state.mark_pending(key, ticket_id, reason)
        LOG.info("Ticket %d: %s - Schließen in %d Minuten vorgemerkt.",
                 ticket_id, reason, minutes)

    def due_tickets(self):
        """Vorgemerkte Tickets, deren Wartezeit um ist, und gescheiterte,
        die noch einen Versuch haben."""
        if not self.active:
            return []
        delay = self.delay_seconds
        tickets = self.state.pending_tickets(KEY_PREFIX, delay)
        for ticket_id in self.state.failed_tickets(KEY_PREFIX, delay):
            if ticket_id not in tickets:
                tickets.append(ticket_id)
        return tickets

    # -- Schließen

    def process_ticket(self, ticket_id):
        """Schließt ein fälliges Ticket, wenn nichts dagegen spricht; wirft
        nie."""
        key = item_key(ticket_id)
        if self.state.is_done(key):
            return
        try:
            detail = self._process(ticket_id)
        except Exception as error:
            retry = self.state.mark_failed(key, ticket_id, str(error))
            LOG.warning("Ticket %d: Auto-Antwort nicht geschlossen%s: %s",
                        ticket_id, "" if retry else " (endgültig aufgegeben)",
                        error)
            return
        if detail:
            self.state.mark_done(key, ticket_id, detail)

    def _process(self, ticket_id):
        """Liefert den Vermerk für den State - "" heißt: später noch mal."""
        settings = self.cfg.auto_reply
        claim = self.loop_claim(ticket_id) if self.loop_claim else ""
        if claim == "beobachtet":
            LOG.debug("Ticket %d: die Schleifen-Wache beobachtet es noch - "
                      "Schließen wartet.", ticket_id)
            return ""
        if claim:
            LOG.info("Ticket %d: gehört zu einer Mailschleife - bleibt, "
                     "die Wache führt es zusammen.", ticket_id)
            return "Sache der Schleifen-Wache"
        # Die API liefert auch zusammengeführte Tickets noch aus (und
        # lehnt dann die Leistung ab); die Datenbank weiß es besser: Ihre
        # Mail hängt danach am Zielticket. Die Wache vergisst ihre
        # Schleifentickets beim Neustart, die Vormerkung hier nicht.
        mail = self.origin_lookup(ticket_id)
        if mail is None:
            raise RuntimeError("TANSS-Datenbank nicht verfügbar.")
        if not mail:
            LOG.info("Ticket %d: keine Mail mehr daran - zusammengeführt "
                     "oder gelöscht, nichts zu schließen.", ticket_id)
            return "keine Mail mehr am Ticket, wohl zusammengeführt"
        try:
            ticket = self.client.get_ticket(ticket_id)
        except TanssApiError as error:
            if error.status not in (403, 404):
                raise
            return "nicht (mehr) lesbar (%s), wohl zusammengeführt" % (
                error.status)
        if not ticket:
            return "Ticket gibt es nicht (mehr)"
        if ticket.get("statusId") not in (settings.open_status_ids or []):
            return "schon bearbeitet (Status %s)" % ticket.get("statusId")
        employee_id = self.client.current_employee_id()
        assigned = ticket.get("assignedToEmployeeId")
        if assigned and assigned != employee_id:
            return "schon zugewiesen (#%s)" % assigned
        company_id = (ticket.get("companyId")
                      or settings.fallback_company_id)
        if self.cfg.dry_run:
            LOG.info("[dry-run] Ticket %d: Auto-Antwort würde mit Leistung "
                     "\"%s\" geschlossen.", ticket_id, settings.text)
            return ""
        # Erst die Leistung (TANSS schließt nur mit Leistung); scheitert
        # sie, zählt der Fehlversuch und es geht später weiter.
        try:
            self.client.create_support(support_for(
                settings, ticket_id, company_id, settings.text, employee_id))
        except TanssApiError as error:
            if not is_gone_ticket_error(error):
                raise
            LOG.info("Ticket %d: TANSS kennt es für Leistungen nicht mehr "
                     "- zusammengeführt, nichts zu schließen.", ticket_id)
            return "Leistung abgelehnt, wohl zusammengeführt"
        try:
            apply_ticket_update(self.client, ticket_id, closing_update(
                settings, ticket, company_id, employee_id))
        except Exception as error:
            # Kein neuer Versuch: die Leistung steht schon.
            LOG.warning("Ticket %d: Leistung angelegt, aber das Schließen "
                        "scheiterte - Ticket bleibt offen: %s", ticket_id,
                        error)
            return "Leistung angelegt, Schließen gescheitert"
        LOG.info("Ticket %d: Auto-Antwort mit Leistung geschlossen.",
                 ticket_id)
        return "geschlossen"
