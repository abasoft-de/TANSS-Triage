"""
Usage: from tanss_triage.outage_mail import OutageMailer

Autor: SO, (c) abasoft GmbH 2026-12-23
Datei: outage_mail.py
Beschreibung: Verschickt bei einem erkannten Praxisausfall (Sprachnachricht
              oder Mail) eine E-Mail an die Empfänger aus [outage]
              mail_recipients. Der Versand läuft über ein SMTP-Konto, dessen
              Zugangsdaten nur in der .env stehen (SMTP_*). Die Mail ist
              formatiert (HTML) und trägt denselben Inhalt als reinen Text
              für Programme ohne HTML.
              Je Ticket geht eine Mail hinaus (State "outagemail:<ID>"),
              gleich nach der Erkennung und vor dem Ticket-Update - ist
              TANSS gestört, soll der Alarm trotzdem ankommen. Scheitert der
              Versand, wiederholt ihn der Dienst rund eine Stunde lang; die
              Verarbeitung des Tickets hält das nie auf.
              Transkript und Originalmail stehen nicht in der Mail, sie
              können Patientendaten enthalten.
Letzte Änderung: 2026-12-28
"""

import html
import logging
import re
import smtplib
import ssl
import time
from dataclasses import dataclass
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from .masking import mask_secrets

LOG = logging.getLogger("tanss_triage.outage_mail")

KEY_PREFIX = "outagemail:"
SOURCE_VOICEMAIL = "per Sprachnachricht"
SOURCE_MAIL = "per E-Mail"
# Neuer Versuch frühestens nach RETRY_SECONDS, höchstens MAX_ATTEMPTS -
# mit dem Poll-Takt von 60 s ist das rund eine Stunde.
RETRY_SECONDS = 120
MAX_ATTEMPTS = 24
# Lehnt der Server die Anmeldung ab, hilft Wiederholen nicht, und viele
# Anbieter sperren das Konto nach einigen Fehlversuchen.
MAX_LOGIN_ATTEMPTS = 3
SENDER_NAME = "TANSS-Triage"
# Darauf zeigt der Link der Testmail: ein erledigtes Testticket bei der
# eigenen Firma (ABASTU), eigens dafür angelegt.
TEST_TICKET_ID = 263334
TEST_COMPANY_ID = 100000
FOOTER = ("Automatisch erkannt und verschickt von TANSS-Triage.",
          "Bitte nicht auf diese Mail antworten.")


def item_key(ticket_id):
    return "%s%d" % (KEY_PREFIX, int(ticket_id))


@dataclass
class OutageReport:
    """Was in der Mail steht; leere Angaben entfallen."""
    ticket_id: int
    title: str = ""             # Ticketbetreff ohne Präfix
    text: str = ""              # aufbereitete Beschreibung
    url: str = ""
    kubez: str = ""
    company: str = ""
    person: str = ""
    phone: str = ""             # übermittelte Anrufnummer
    sender: str = ""            # Absender der Mail
    source: str = ""
    created: int = 0
    test: bool = False          # Testmail (--smtp-check)


# -- Inhalt

def _single_line(text):
    return " ".join((text or "").split())


def build_subject(report):
    customer = _single_line(report.kubez or report.company)
    if customer:
        subject = "TANSS-Triage: Praxisausfall bei %s" % customer
    else:
        subject = "TANSS-Triage: Praxisausfall (Kunde nicht zugeordnet)"
    return "[TEST] " + subject if report.test else subject


def _heading(report):
    return ("Testmail - es liegt kein Ausfall vor" if report.test
            else "Praxisausfall gemeldet")


def _when(report):
    stamp = time.strftime("%d.%m.%Y, %H:%M Uhr",
                          time.localtime(report.created or time.time()))
    return ", ".join(part for part in (stamp, report.source) if part)


def _rows(report):
    """Die Zeilen des Kopfs: [(Beschriftung, Wert)]."""
    customer = " – ".join(part for part in (
        _single_line(report.kubez), _single_line(report.company)) if part)
    ticket = "#%d" % report.ticket_id
    if report.title:
        ticket += " – " + _single_line(report.title)
    rows = [("Kunde", customer or "nicht zugeordnet"),
            ("Gemeldet von", _single_line(report.person)),
            ("Anrufnummer", _single_line(report.phone)),
            ("Absender", _single_line(report.sender)),
            ("Ticket", ticket)]
    return [(label, value) for label, value in rows if value]


def build_text(report):
    """Die Mail als reiner Text."""
    rows = _rows(report)
    width = max(len(label) for label, _ in rows) + 2
    lines = [_heading(report), _when(report), ""]
    lines += ["%s%s" % ((label + ":").ljust(width), value)
              for label, value in rows]
    if report.url:
        lines.append(report.url)
    if (report.text or "").strip():
        lines += ["", report.text.strip()]
    lines += ["", "-- ", *FOOTER]
    return "\n".join(lines) + "\n"


def build_html(report):
    """Die Mail formatiert.

    Tabellen und Stile an jedem Element statt CSS-Klassen: Outlook und
    viele Webmailer werfen <style> weg und kennen kein Flexbox.
    """
    escape = html.escape
    grey = "color:#5f6368"
    cells = []
    for label, value in _rows(report):
        shown = escape(value)
        if label == "Anrufnummer":
            shown = ('<a href="tel:%s" style="color:#0b57d0;'
                     'font-weight:bold">%s</a>'
                     % (re.sub(r"[^\d+]", "", value), shown))
        elif label == "Kunde":
            shown = "<b>%s</b>" % shown
        cells.append(
            '<tr><td valign="top" style="padding:3px 20px 3px 0;%s;'
            'white-space:nowrap">%s</td><td valign="top" '
            'style="padding:3px 0">%s</td></tr>' % (grey, label, shown))
    body = escape((report.text or "").strip()).replace("\n", "<br>\n")
    parts = [
        '<p style="margin:0;font-size:20px;font-weight:bold;color:#b3261e">'
        '%s</p>' % escape(_heading(report)),
        '<p style="margin:2px 0 16px;%s">%s</p>'
        % (grey, escape(_when(report))),
        '<table role="presentation" cellpadding="0" cellspacing="0" '
        'style="font-size:15px;line-height:1.4">%s</table>' % "".join(cells)]
    if body:
        parts.append('<div style="margin-top:16px;padding-top:16px;'
                     'border-top:1px solid #dadce0">%s</div>' % body)
    if report.url:
        parts.append(
            '<table role="presentation" cellpadding="0" cellspacing="0" '
            'style="margin-top:20px"><tr><td bgcolor="#b3261e" '
            'style="padding:10px 18px;border-radius:6px"><a href="%s" '
            'style="color:#ffffff;font-weight:bold;text-decoration:none">'
            'Ticket in TANSS öffnen</a></td></tr></table>'
            % escape(report.url, quote=True))
    parts.append('<p style="margin:20px 0 0;font-size:12px;%s">%s</p>'
                 % (grey, " ".join(FOOTER)))
    return ('<!DOCTYPE html>\n<html lang="de"><head><meta charset="utf-8">'
            '</head><body style="margin:0;padding:16px;background:#ffffff">\n'
            '<table role="presentation" cellpadding="0" cellspacing="0" '
            'width="100%%" style="max-width:640px"><tr><td '
            'style="border:1px solid #dadce0;border-top:4px solid #b3261e;'
            'padding:20px;font-family:Arial,Helvetica,sans-serif;'
            'font-size:15px;line-height:1.5;color:#202124">\n%s\n'
            '</td></tr></table></body></html>\n' % "\n".join(parts))


def build_message(report, sender, recipients):
    """Die fertige Mail: reiner Text und HTML als Alternativen."""
    message = EmailMessage()
    message["Subject"] = build_subject(report)
    message["From"] = Address(SENDER_NAME, addr_spec=sender)
    message["To"] = ", ".join(recipients)
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2])
    # Damit antwortet kein Autoresponder. Landet die Mail doch in TANSS,
    # gilt sie als maschinell erzeugt - und löst keinen weiteren Alarm aus.
    message["Auto-Submitted"] = "auto-generated"
    message["X-Auto-Response-Suppress"] = "All"
    if not report.test:
        message["Importance"] = "high"
        message["X-Priority"] = "1"
    # Kodiert statt 8bit: So kommen Umlaute auch über alte Mailserver an.
    message.set_content(build_text(report), cte="quoted-printable")
    message.add_alternative(build_html(report), subtype="html",
                            cte="quoted-printable")
    return message


# -- Versand

def connect(settings):
    """Verbindet und meldet an; der Aufrufer beendet die Verbindung.

    TLS = STARTTLS auf der offenen Verbindung, SSL = von Anfang an
    verschlüsselt, RAW = unverschlüsselt. Kann der Server kein STARTTLS,
    bricht smtplib ab, statt offen weiterzusenden.
    """
    port = settings.resolved_port()
    if settings.protocol == "SSL":
        server = smtplib.SMTP_SSL(settings.host, port,
                                  timeout=settings.timeout,
                                  context=ssl.create_default_context())
    else:
        server = smtplib.SMTP(settings.host, port, timeout=settings.timeout)
    try:
        if settings.protocol == "TLS":
            server.starttls(context=ssl.create_default_context())
        if settings.username:
            server.login(settings.username, settings.password)
    except Exception:
        server.close()
        raise
    return server


def disconnect(server):
    """Ein Fehler beim Abmelden zählt nicht: Die Mail ist dann schon
    angenommen, ein neuer Versuch schickte sie doppelt."""
    try:
        server.quit()
    except (smtplib.SMTPException, OSError):
        server.close()


def send(settings, message):
    """Verschickt die Mail; liefert die abgelehnten Empfänger. Wirft, wenn
    der Server keinen einzigen annimmt."""
    server = connect(settings)
    try:
        return server.send_message(message)
    finally:
        disconnect(server)


class OutageMailer:
    """Eine Ausfall-Mail je Ticket, mit Wiederholung."""

    def __init__(self, cfg, state, client=None, labels_lookup=None,
                 url_for=None, sender=send):
        self.cfg = cfg
        self.state = state
        self.client = client
        # (ticket_id, company_id, employee_id) -> Dict mit kubez, company,
        # person, created aus db.fetch_outage_labels
        self.labels_lookup = labels_lookup or (lambda *ids: {})
        # (ticket_id, company_id) -> Link zum Ticket
        self.url_for = url_for or (lambda ticket_id, company_id: "")
        self.sender = sender
        # Gescheiterte Mails für die Wiederholung; nach einem Neustart
        # entsteht die Mail aus dem Ticket neu.
        self._waiting = {}

    @property
    def active(self):
        return bool(self.cfg.outage.enabled
                    and self.cfg.outage.mail_recipients)

    def notify(self, ticket_id, title, text, company_id=None,
               employee_id=None, phone="", sender="", source=""):
        """Meldet einen Praxisausfall, höchstens einmal je Ticket; wirft
        nie."""
        if not self.active or self.state.is_done(item_key(ticket_id)):
            return
        try:
            report = self._report(ticket_id, title, text, company_id,
                                  employee_id, phone, sender, source)
        except Exception as error:
            self._failed(ticket_id, error)
            return
        self._deliver(report)

    def due_tickets(self):
        """Tickets, deren Mail noch einmal zu versuchen ist."""
        if not self.active or self.cfg.dry_run:
            return []
        return self.state.failed_tickets(KEY_PREFIX, RETRY_SECONDS,
                                         MAX_ATTEMPTS)

    def retry(self, ticket_id):
        """Neuer Versuch; ein zweiter Eintrag in der Queue tut nichts."""
        if ticket_id not in self.due_tickets():
            return
        report = self._waiting.get(ticket_id)
        if report is None:
            try:
                ticket = self.client.get_ticket(ticket_id)
                report = self._report(
                    ticket_id, ticket.get("title"), ticket.get("content"),
                    ticket.get("companyId"), ticket.get("remitterId"))
            except Exception as error:
                self._failed(ticket_id, error)
                return
        self._deliver(report)

    def _report(self, ticket_id, title, text, company_id, employee_id,
                phone="", sender="", source=""):
        labels = self.labels_lookup(ticket_id, company_id, employee_id) or {}
        title = title or ""
        prefix = self.cfg.outage.title_prefix
        if prefix and title.startswith(prefix):
            title = title[len(prefix):]
        return OutageReport(
            ticket_id=int(ticket_id), title=mask_secrets(title),
            text=mask_secrets(text or ""),
            url=self.url_for(ticket_id, company_id),
            kubez=labels.get("kubez") or "",
            company=labels.get("company") or "",
            person=labels.get("person") or "", phone=phone or "",
            sender=sender or "", source=source,
            created=int(labels.get("created") or time.time()))

    def _deliver(self, report):
        ticket_id = report.ticket_id
        recipients = list(self.cfg.outage.mail_recipients)
        try:
            message = build_message(report, self.cfg.smtp.resolved_sender(),
                                    recipients)
            if self.cfg.dry_run:
                LOG.info("[dry-run] Ticket %d: Ausfall-Mail \"%s\" an %s "
                         "würde verschickt.", ticket_id, message["Subject"],
                         ", ".join(recipients))
                return
            refused = self.sender(self.cfg.smtp, message) or {}
        except Exception as error:
            self._waiting[ticket_id] = report
            self._failed(ticket_id, error)
            return
        self._waiting.pop(ticket_id, None)
        self.state.mark_done(item_key(ticket_id), ticket_id, "verschickt")
        if refused:
            LOG.warning("Ticket %d: Der Mailserver hat Empfänger der "
                        "Ausfall-Mail abgelehnt: %s", ticket_id,
                        ", ".join(sorted(refused)))
        LOG.info("Ticket %d: Ausfall-Mail \"%s\" verschickt an %s.",
                 ticket_id, message["Subject"],
                 ", ".join(address for address in recipients
                           if address not in refused))

    def _failed(self, ticket_id, error):
        """Zählt den Fehlversuch und gibt irgendwann auf."""
        if self.cfg.dry_run:
            LOG.warning("[dry-run] Ticket %d: Ausfall-Mail nicht möglich: "
                        "%s", ticket_id, error)
            return
        key = item_key(ticket_id)
        self.state.mark_failed(key, ticket_id, str(error))
        limit = (MAX_LOGIN_ATTEMPTS
                 if isinstance(error, smtplib.SMTPAuthenticationError)
                 else MAX_ATTEMPTS)
        if self.state.attempts(key) < limit:
            LOG.warning("Ticket %d: Ausfall-Mail ließ sich nicht "
                        "verschicken, neuer Versuch folgt: %s", ticket_id,
                        error)
            return
        self._waiting.pop(ticket_id, None)
        self.state.mark_done(key, ticket_id, "aufgegeben: %s" % error)
        LOG.error("Ticket %d: Ausfall-Mail endgültig nicht verschickt: %s",
                  ticket_id, error)


def sample_report(url):
    """Beispiel für die Testmail; url ist der Link zum Testticket."""
    return OutageReport(
        ticket_id=TEST_TICKET_ID, title="Server startet nicht -> RR Frau Meier",
        text="Der Server startet nicht, die Praxis kann nicht arbeiten.\n\n"
             "- EVA startet an keinem Arbeitsplatz\n"
             "- Server wurde bereits aus- und eingeschaltet",
        url=url, kubez="MUSTER", company="Praxis Dr. Muster",
        person="Frau Sabine Meier", phone="07141 000000",
        source=SOURCE_VOICEMAIL, test=True)
