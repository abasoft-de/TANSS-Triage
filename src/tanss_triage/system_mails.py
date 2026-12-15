"""
Usage: from tanss_triage.system_mails import SystemMailMerger

Autor: SO, (c) abasoft GmbH 2026-11-30
Datei: system_mails.py
Beschreibung: Bündelt gleichartige Systemmails. Monitoring-, Backup- und
              Gerätemeldungen (iLO, RMManager, Veeam, Eternus ...) erzeugen
              je Mail ein Ticket; kommt dieselbe Meldung noch einmal, wird
              das neue Ticket in das schon offene derselben Art
              zusammengeführt - so, wie es die Kolleg*innen bisher von Hand
              tun. "Gleichartig" heißt: derselbe Absender bei derselben
              Firma, Betreff und Text nach Ausblenden von Zeitstempeln
              und Zählern zu mindestens similarity_percent gleich (bei
              identischem Betreff genügt same_subject_percent). Ein anderer Ereignistyp desselben Geräts bleibt ein
              eigenes Ticket. Ohne LLM-Aufruf.
              Hier liegt außerdem die Einordnung einer Mail anhand ihrer
              Header (automatische Antwort, automatisch erzeugt), die auch
              Mail-Triage und Schleifen-Wache nutzen.
Letzte Änderung: 2026-12-15
"""

import logging
import time

from .db import STATUS_DONE
from .duplicates import normalize_title
from .processor import ticket_url
from .similarity import (is_similar, normalize_for_compare, sender_matches,
                         similarity_percent, subjects_match)
from .tanss_client import TanssApiError

LOG = logging.getLogger("tanss_triage.system_mails")

KEY_PREFIX = "sysmail:"
# Betrefffeld von TANSS (bug.ueberschrift): längere Mail-Betreffs sind
# dort abgeschnitten.
TITLE_LENGTH = 100


def item_key(ticket_id):
    """State-Schlüssel der Systemmail-Prüfung eines Tickets."""
    return "%s%d" % (KEY_PREFIX, int(ticket_id))


# -- Einordnung über die Mail-Header

def _header(headers, name):
    return ((headers or {}).get(name) or "").strip().lower()


def auto_submitted(headers):
    """Wert von Auto-Submitted, klein geschrieben; "" bei fehlend oder "no"."""
    value = _header(headers, "auto-submitted")
    return "" if value.startswith("no") else value


def is_auto_reply(headers):
    """Automatische Antwort eines Postfachs (Abwesenheit, Autoresponder,
    Unzustellbarkeit) - im Unterschied zur eigenständig erzeugten Meldung."""
    if auto_submitted(headers).startswith("auto-replied"):
        return True
    for name in ("x-autoreply", "x-autorespond"):
        value = _header(headers, name)
        if value and value != "no":
            return True
    # "junk" setzen klassische Autoresponder (RFC 3834 zählt es zu den
    # Mails, auf die niemand antworten soll). In den 30 Tagen bis zum
    # 15.12.2026 trugen es 16 eingehende Mails - alle Auto-Antworten von
    # Praxen. "bulk" und "list" bleiben draußen: Newsletter, Ticketsysteme.
    return _header(headers, "precedence") in ("auto_reply", "junk")


def is_automatic(headers):
    """Trägt die Mail irgendein Kennzeichen für Automatik?"""
    return bool(auto_submitted(headers)) or is_auto_reply(headers)


def is_system_sender(sender, settings):
    """Absender einer Systemmail laut [system_mails] senders/exclude_senders."""
    if sender_matches(sender, settings.exclude_senders):
        return False
    return sender_matches(sender, settings.senders)


def is_system_mail(mail, settings):
    """Maschinell erzeugte Meldung - nach Absender oder Header.

    Automatische Antworten zählen nicht: die gehören zur Schleifen-Wache.
    """
    headers = (mail or {}).get("headers")
    if is_auto_reply(headers):
        return False
    if auto_submitted(headers).startswith("auto-generated"):
        return True
    return is_system_sender((mail or {}).get("sender"), settings)


def title_is_mail_subject(title, subject):
    """Trägt das Ticket noch den Betreff der Mail (ggf. abgeschnitten)?"""
    title = normalize_title(title)
    subject = normalize_title(subject)
    if not title:
        return False
    if title == subject:
        return True
    return len(title) >= TITLE_LENGTH - 5 and subject.startswith(title)


def find_similar(mail, candidates, percent, same_subject_percent=None):
    """Das älteste Kandidatenticket, dessen Ursprungsmail gleichartig ist.

    Betreff und Text müssen beide die Schwelle erreichen. Ist der Betreff
    - Zahlen ausgeblendet - derselbe, genügt für den Text die niedrigere
    Schwelle same_subject_percent: Statusreports desselben Absenders
    tragen denselben Betreff, aber wechselnde Einzelheiten. Liefert
    (Kandidat, Textähnlichkeit in Prozent) oder (None, 0).
    """
    subject = normalize_for_compare(mail.get("subject"))
    for candidate in sorted(candidates or [],
                            key=lambda item: item.get("id") or 0):
        if not subjects_match(mail.get("subject"), candidate.get("subject"),
                              percent):
            continue
        needed = percent
        if (same_subject_percent and subject
                and subject == normalize_for_compare(
                    candidate.get("subject"))):
            needed = min(percent, same_subject_percent)
        if is_similar(mail.get("text"), candidate.get("text"), needed):
            return candidate, similarity_percent(mail.get("text"),
                                                 candidate.get("text"))
    return None, 0.0


class SystemMailMerger:
    """Führt je ein Systemmail-Ticket ins offene gleichartige zusammen."""

    def __init__(self, cfg, client, state, ticket_lookup, origin_lookup,
                 candidates_lookup, automatic_lookup=None, clock=time.time):
        self.cfg = cfg
        self.client = client
        self.state = state
        # ticket_id -> Dict aus db.fetch_ticket ({} = gibt es nicht)
        self.ticket_lookup = ticket_lookup
        # ticket_id -> Dict aus db.fetch_origin_mail
        self.origin_lookup = origin_lookup
        # (company_id, sender, exclude_id, since) -> Zeilen aus
        # db.open_tickets_by_sender
        self.candidates_lookup = candidates_lookup
        # ticket_id -> True, wenn die Mail-Triage die Mail als automatisch
        # erzeugt eingestuft hat (LLM-Urteil)
        self.automatic_lookup = automatic_lookup or (lambda ticket_id: False)
        self.clock = clock

    @property
    def active(self):
        return bool(self.cfg.system_mails.enabled)

    def system_ticket_reason(self, ticket_id):
        """Warum die Duplikatprüfung dieses Ticket auslässt - oder "".

        Tickets aus Systemmails sind Sache der Bündelung: Gleichartiges
        führt sie zusammen, und ein Hinweis "pot. Duplikat" daneben wäre
        nur Rauschen. Gilt nur, solange die Bündelung eingeschaltet ist.
        Wirft, wenn die Datenbank nicht verfügbar ist.
        """
        if not self.active:
            return ""
        mail = self.origin_lookup(ticket_id)
        if mail is None:
            raise RuntimeError("TANSS-Datenbank nicht verfügbar.")
        if not mail or mail.get("inbound") != "Y":
            return ""
        if is_auto_reply(mail.get("headers")):
            return ""
        if (is_system_mail(mail, self.cfg.system_mails)
                or self.automatic_lookup(ticket_id)):
            return "Systemmail (Sache der Bündelung)"
        return ""

    def process_ticket(self, ticket_id, force=False):
        """Prüft ein Ticket, höchstens einmal; wirft nie.

        Liefert True, wenn das Ticket zusammengeführt wurde (es existiert
        dann nicht mehr).
        """
        if not self.active:
            return False
        key = item_key(ticket_id)
        if not force and self.state.is_done(key):
            return False
        try:
            detail, merged = self._process(ticket_id)
        except Exception as error:
            if self.cfg.dry_run:
                LOG.exception("[dry-run] Systemmail-Prüfung von Ticket %d "
                              "fehlgeschlagen.", ticket_id)
                return False
            retry = self.state.mark_failed(key, ticket_id, str(error))
            LOG.warning("Systemmail-Prüfung von Ticket %d fehlgeschlagen%s: "
                        "%s", ticket_id,
                        "" if retry else " (endgültig aufgegeben)", error)
            return False
        if self.cfg.dry_run:
            return False
        if detail is not None:
            self.state.mark_done(key, ticket_id, detail)
        elif self.state.attempts(key):
            self.state.forget(key)
        return merged

    def _process(self, ticket_id):
        """Liefert (Vermerk für den State, zusammengeführt?).

        Vermerk None heißt: noch nicht entscheidbar (keine Firma am
        Ticket) - ein späterer Anstoß holt die Prüfung nach.
        """
        settings = self.cfg.system_mails
        ticket = self.ticket_lookup(ticket_id)
        if ticket is None:
            raise RuntimeError("TANSS-Datenbank nicht verfügbar.")
        if not ticket or ticket.get("deleted"):
            return "Ticket gelöscht", False
        if ticket.get("status_id") == STATUS_DONE:
            return "schon erledigt", False

        mail = self.origin_lookup(ticket_id)
        if mail is None:
            raise RuntimeError("TANSS-Datenbank nicht verfügbar.")
        if not mail or mail.get("inbound") != "Y":
            return "keine Ursprungsmail", False
        if not title_is_mail_subject(ticket.get("title"),
                                     mail.get("subject")):
            # Von Hand angelegt oder schon umbenannt - da hat sich jemand
            # gekümmert.
            return "Betreff nicht (mehr) der der Mail", False
        if is_auto_reply(mail.get("headers")):
            return "automatische Antwort", False
        if not (is_system_mail(mail, settings)
                or self.automatic_lookup(ticket_id)):
            return "keine Systemmail", False

        company_id = ticket.get("company_id") or 0
        if not company_id:
            LOG.debug("Ticket %d liegt noch bei keiner Firma - "
                      "Systemmail-Prüfung wartet.", ticket_id)
            return None, False

        since = int(self.clock()) - int(settings.max_age_days) * 86400
        candidates = self.candidates_lookup(company_id, mail.get("sender"),
                                            ticket_id, since)
        if candidates is None:
            raise RuntimeError("TANSS-Datenbank nicht verfügbar.")
        # Nur ältere Tickets: zusammengeführt wird ins bestehende, nie in
        # ein jüngeres, das gleichzeitig hereinkam.
        candidates = [candidate for candidate in candidates
                      if (candidate.get("id") or 0) < ticket_id]
        target, percent = find_similar(mail, candidates,
                                       settings.similarity_percent,
                                       settings.same_subject_percent)
        if target is None:
            LOG.info("Ticket %d: Systemmail ohne gleichartiges offenes "
                     "Ticket (%d geprüft).", ticket_id, len(candidates))
            return "kein gleichartiges offenes Ticket", False

        target_id = target.get("id")
        url = ticket_url(self.cfg.tanss.base_url, target_id, company_id)
        if self.cfg.dry_run:
            LOG.info("[dry-run] Ticket %d: Systemmail würde in #%d "
                     "zusammengeführt (Text zu %.0f %% gleich) - %s",
                     ticket_id, target_id, percent, url)
            return "würde zusammengeführt in #%d" % target_id, False
        try:
            self.client.merge_tickets(ticket_id, target_id)
        except TanssApiError as error:
            if error.status != 403:
                raise
            LOG.warning("Ticket %d: Zusammenführen in #%d abgelehnt (%s) - "
                        "dem API-Benutzer fehlt vermutlich das Recht dazu.",
                        ticket_id, target_id, error)
            return "kein Zugriff (403)", False
        LOG.info("Ticket %d: Systemmail in #%d zusammengeführt (Text zu "
                 "%.0f %% gleich) - %s", ticket_id, target_id, percent, url)
        return "zusammengeführt in #%d" % target_id, True
