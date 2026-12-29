"""
Usage: from tanss_triage.mail_triage import MailTriager

Autor: SO, (c) abasoft GmbH 2026-11-30
Datei: mail_triage.py
Beschreibung: Gibt Tickets, die aus einer eingegangenen E-Mail entstanden
              sind, einen Betreff im Stil der Hotline und eine strukturierte
              Beschreibung - wie triage.py es für Sprachnachrichten tut.
              TANSS übernimmt Mail-Betreff und Mailtext unverändert; bei
              Formular-Mails ist der Betreff nur eine Rubrik ("EVA-Fragen -
              DMP") und die Beschreibung trägt Formularkopf, Warnbanner und
              Signatur. Angefasst wird nur, was noch im Originalzustand
              ist: der Betreff nur, solange er dem der Mail entspricht, die
              Beschreibung nur, solange sie der Mailtext ist.
              Systemmeldungen (Hardware-Alarm, Monitoring, Backup) behalten
              ihren Betreff und bekommen nur eine lesbare Beschreibung;
              Anhänge, die als base64 im Mailtext stecken, werden vorher
              entpackt und ans Ticket geladen. Unangetastet bleiben
              Starface (läuft über das Transkript), automatische Antworten
              und sonstige Automatik (Newsletter, fremde
              Eingangsbestätigungen). Die Originalmail bleibt am Ticket.
              Gehört das Ticket einer Firma und ist noch keine Person
              zugewiesen, wählt das LLM die schreibende Person aus den
              Ansprechpartnern der Firma (Melder und Zuweisung).
              Meldet ein Mensch einen Praxisausfall, bekommt das Ticket
              wie bei Sprachnachrichten das Präfix "PRAXISAUSFALL !!",
              Fälligkeit und Deadline sofort und den Tag DRINGEND.
              Erkennt das LLM eine automatische Antwort an Menschen
              (Praxis-Info für Patienten, Abwesenheit) ohne
              Auto-Antwort-Header, merkt es das Ticket zum Schließen vor
              (auto_reply.py).
Letzte Änderung: 2026-12-28
"""

import logging
import os
import time
from dataclasses import dataclass

from .auto_reply import REASON_LLM
from .contacts import (assign_person, contact_label, contact_name,
                       may_assign_person)
from .duplicates import clean_mail_text, clip_text, compact_form
from .masking import mask_secrets
from .mime_text import extract_attachments
from .outage_mail import SOURCE_MAIL
from .processor import outage_title, tag_urgent, ticket_url
from .similarity import is_similar, sender_matches
from .system_mails import (is_auto_reply, is_automatic, is_system_mail,
                           title_is_mail_subject)
from .tanss_client import TanssApiError, apply_ticket_update
from .triage import (OUTAGE_RULES, SUBJECT_RULES, abbreviation_list,
                     description_rules, extract_json_object, shorten_subject,
                     tidy_description)

LOG = logging.getLogger("tanss_triage.mail_triage")

KEY_PREFIX = "mailtriage:"
# Vermerke im State, an denen die Systemmail-Bündelung das LLM-Urteil
# erkennt.
DETAIL_AUTOMATIC = "automatisch (LLM)"
DETAIL_SYSTEM = "Systemmeldung, Beschreibung gesetzt"
DETAIL_SYSTEM_KEPT = "Systemmeldung, unverändert"
DETAIL_AUTO_REPLY = "Auto-Antwort (LLM)"
# Ab dieser Übereinstimmung gilt die Beschreibung noch als der Mailtext.
CONTENT_MATCH_PERCENT = 90
STATUS_DONE = 1000

# Aufbau der Beschreibung bei Mails (triage.DESCRIPTION_RULES).
MAIL_DESCRIPTION = {
    "tut": "schreibt", "quelle": "die Mail",
    "person": "Absender", "personin": "Absenderin",
    "stehen": "im Text stehen",
    "kontakt": """"Absender: ..." (Name, Funktion),
   "Rückruf unter: ...", "Telefon: ...", "Arbeitsplatz: ...",
   "Standort: ...", "Dringlichkeit: ...".""",
    "bezug": """\
7. Nennt die Mail Ticketnummern - im Betreff oder Text, etwa
   "[abasoft-Ticket #257317]" -, steht am Ende die Zeile
   "Bezug: Ticket #257317" (mehrere durch Komma getrennt).
""",
    "inhalt": """\
- Nur Informationen aus der Mail, nichts erfinden. Grußformeln,
  Signaturen, Haftungshinweise, Warnbanner und zitierter Mailverlauf
  fallen weg; was aus dem Verlauf zum Verständnis nötig ist, steht als
  Stichpunkt unter "Bisher:".
- Fehlermeldungen, Programm-, Geräte- und Personennamen übernimmst du
  wörtlich."""}

MAIL_SYSTEM_PROMPT_TEMPLATE = """\
Du bereitest E-Mail-Tickets in einem IT-Ticketsystem (TANSS) auf. Die
Absender sind Kunden eines IT-Systemhauses für Arztpraxen (Software EVA).
Du bekommst Absender, Betreff und Text einer E-Mail, aus der gerade ein
Ticket entstanden ist. Viele Mails kommen aus dem Supportformular der
Praxissoftware: dann ist der Betreff nur eine Rubrik ("EVA-Fragen - DMP",
"Technik - Computer") und das Anliegen steht im Text, oft mit Name,
Telefon und Arbeitsplatz.

Antworte AUSSCHLIESSLICH mit einem JSON-Objekt, ohne Erklärtext davor oder
danach, mit genau diesen Feldern:

{
  "art": "mensch", "systemmeldung", "autoantwort" oder "automatik"
         (Regel unten),
  "betreff": "Ticketbetreff nach den Betreff-Regeln unten",
  "beschreibung": "Beschreibung nach den Regeln unten",
  "melder_id": id der schreibenden Person aus der Ansprechpartnerliste
               oder null (Regel unten),
  "praxisausfall": true oder false (Regel unten)
}

Betreff-Regeln - so benennt die Hotline ihre Tickets:

%(regeln)s
- Bittet der Absender um Rückruf, endet der Betreff mit "RR" - samt der
  Nummer und dem Zeitfenster, die er nennt:
  "... -> RR 07141 141210 ab 14 Uhr".
- Den Nachnamen des Absenders nur im Rückrufteil nennen
  ("... -> RR Frau Meier 07141 141210"), nie am Betreffanfang.
- Dringlichkeit nur übernehmen, wenn der Absender sie ausspricht.
- Hängt das Anliegen an einem Arbeitsplatz oder Gerät, gehört dessen
  Nummer in den Betreff ("AP 347 ...").
- Ist der Betreff der Mail schon treffend, übernimm ihn im Stil der Regeln -
  ohne "AW:", "WG:", "Fwd:" und ohne Ticketnummern.

%(beschreibung)s

Ansprechpartner ("melder_id"):
- Steht vor dem Text eine Liste "Mögliche Ansprechpartner", setze
  "melder_id" auf die id der Person, die die Mail geschrieben oder das
  Formular abgeschickt hat - erkennbar am Namen (Formularfeld "Name:",
  Grußformel, Signatur) oder an ihrer eigenen E-Mail-Adresse.
- Eine gemeinsame Adresse der Praxis (info@, praxis@, kontakt@) zeigt
  nicht, wer schreibt, auch wenn sie bei einer Person eingetragen ist -
  dann zählt der Name.
- Passen mehrere oder keiner sicher, ist "melder_id" null. Eine falsche
  Zuordnung ist schlimmer als keine. Ohne Liste, bei Systemmeldungen und
  Automatik immer null.

%(ausfall)s
- Nur ein Mensch meldet einen Praxisausfall: bei Systemmeldungen
  ("Server offline", "Dienst gestoppt") und Automatik ist
  "praxisausfall" immer false.

Art der Mail:
- "mensch": ein Mensch hat die Mail geschrieben oder über ein Formular
  abgeschickt - auch wenn sie kurz oder formlos ist. Im Zweifel "mensch".
- "systemmeldung": ein Gerät oder Programm meldet einen Zustand -
  Hardware-Alarme (iLO, iRMC/RMManager, USV), Monitoring, Backup-
  Ergebnisse (Veeam, Synology, Active Backup), Speicherplatz, Updates,
  Zertifikate, Quarantäne-Berichte, Statusreports.
- "autoantwort": die automatische Antwort eines Postfachs, geschrieben
  für Menschen, die der Praxis oder Firma schreiben - allgemeine
  Informationen für Patienten (Rezepte, Überweisungen, Sprechzeiten,
  Terminvergabe), "Ihre Mail ist eingegangen", Abwesenheitsnotizen und
  Urlaubsvertretungen. Sie nimmt kein Anliegen an abasoft auf und ist auf
  keine bestimmte Mail zugeschnitten. Dann bleiben "betreff" und
  "beschreibung" leer ("").
- "automatik": sonstige maschinelle Mails - Newsletter und Rundschreiben,
  Eingangsbestätigungen fremder Ticketsysteme (mit deren Ticketnummer),
  Unzustellbarkeitsmeldungen. Dann bleiben "betreff" und "beschreibung"
  leer ("").
- Meldet ein Gerät oder Programm etwas, ist es nie "autoantwort", sondern
  "systemmeldung". Schreibt ein Mensch persönlich, auch nur kurz
  ("Danke, wir melden uns"), ist es "mensch".
- Steht vor dem Text "Hinweis: Absender ist ein bekannter Systemabsender",
  ist die Art "systemmeldung" oder "automatik", nie "mensch" oder
  "autoantwort".

Systemmeldungen - hier gelten statt der Regeln oben diese:
- "betreff" bleibt leer (""): der Ticketbetreff ist der der Meldung und
  wird nicht geändert.
- "beschreibung": dieselbe Form wie oben, mit anderem Inhalt.
  Kernsatz: was welches Gerät meldet, Messwerte mit Einheit.
  Stichpunkte, falls die Meldung es sagt: was zu tun ist, bis wann.
  Statt des Kontaktblocks, nach einer Leerzeile, soweit die Mail sie
  nennt, die Zeilen "Gerät: ..." (Name, Typ/Modell),
  "Seriennummer: ...", "Schweregrad: ...", "Zeitpunkt: ...",
  "Verwaltung: ..." (IP oder URL der Verwaltungsoberfläche), "Job: ..."
  (bei Backups). "Schweregrad: ..." nur, wenn die Meldung ihn als solchen
  nennt (Feld wie "Severity", "Priorität", "Schweregrad") - nicht aus
  einem Wort im Text ableiten.
  Zuletzt, nach einer Leerzeile, die Zeile "Meldung:" und darunter der
  Kern der Meldung wörtlich in der Originalsprache - mehrere Meldungen je
  eine Zeile.
- Platzhalter wie "- unknown -", "http://www.server.com" oder leere Felder
  lässt du weg, ebenso Anhänge, Kodierungsreste und Werbung.

Wörter, die wie Passwörter oder Zugangsdaten aussehen, sind im Text durch
[geschwärzt] ersetzt - übernimm sie weder in Betreff noch Beschreibung.\
"""

ART_HUMAN = "mensch"
ART_SYSTEM = "systemmeldung"
ART_AUTOMATIC = "automatik"
# Automatische Antwort an Menschen (Praxis-Info, Abwesenheit) - wird nach
# einer Wartezeit geschlossen (auto_reply.py).
ART_AUTO_REPLY = "autoantwort"
ARTS = (ART_HUMAN, ART_SYSTEM, ART_AUTO_REPLY, ART_AUTOMATIC)

MAIL_SCHEMA = {
    "type": "object",
    "properties": {
        "art": {"type": "string", "enum": list(ARTS)},
        "betreff": {"type": "string"},
        "beschreibung": {"type": "string"},
        "melder_id": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        "praxisausfall": {"type": "boolean"},
    },
    "required": ["art", "betreff", "beschreibung", "melder_id",
                 "praxisausfall"],
    "additionalProperties": False,
}

SYSTEM_SENDER_HINT = "Hinweis: Absender ist ein bekannter Systemabsender."
# Beschreibung der Dateien, die aus dem Mailtext entpackt werden.
ATTACHMENT_DESCRIPTION = "aus dem Mailtext entpackt (TANSS-Triage)"


@dataclass
class MailTriageResult:
    art: str
    betreff: str
    beschreibung: str
    melder_id: int | None = None
    praxisausfall: bool = False

    @property
    def automatisch(self):
        return self.art != ART_HUMAN


def item_key(ticket_id):
    """State-Schlüssel der Mail-Triage eines Tickets."""
    return "%s%d" % (KEY_PREFIX, int(ticket_id))


def build_mail_system_prompt(extra_abbreviations=None):
    """Systemprompt für Mail-Tickets, mit den gemeinsamen Betreff-Regeln."""
    rules = SUBJECT_RULES % {
        "quelle": "die Mail", "ausgeschrieben": "ausschreibt",
        "fallen": "in der Mail stehen",
        "kuerzel": abbreviation_list(extra_abbreviations)}
    return MAIL_SYSTEM_PROMPT_TEMPLATE % {"regeln": rules,
                                          "beschreibung": description_rules(
                                              MAIL_DESCRIPTION),
                                          "ausfall": OUTAGE_RULES}


def mail_text_for_prompt(text, limit):
    """Mailtext ohne MIME-Reste, Zitatverlauf, Formularkopf und
    Warnbanner, gekürzt."""
    # clean_mail_text entfernt auch die MIME-Reste (mime_text.strip_mime)
    return clip_text(compact_form(clean_mail_text(text)), limit)


def build_mail_user_prompt(sender, subject, text, limit=6000,
                           system_sender=False, contacts=None):
    """Baut die Nutzer-Nachricht für das LLM zusammen; contacts sind die
    Ansprechpartner der Firma, unter denen das LLM die Person sucht."""
    lines = ["Absender: %s" % (sender or "(unbekannt)"),
             "Betreff der Mail: %s" % " ".join((subject or "").split())]
    if system_sender:
        lines.append(SYSTEM_SENDER_HINT)
    if contacts:
        lines += ["", "Mögliche Ansprechpartner (id: Name, E-Mail):"]
        lines += ["  %s: %s" % (contact.get("id"), contact_label(contact))
                  for contact in contacts]
    lines += ["", "Text der Mail:",
              mail_text_for_prompt(text, limit) or "(leer)"]
    return "\n".join(lines)


def parse_mail_triage(text, system_sender=False, contact_ids=None):
    """Prüft die LLM-Antwort; None, wenn nichts Brauchbares dabei ist.

    Bei einem bekannten Systemabsender gilt "mensch" als Systemmeldung -
    der Betreff wird dort nie umgeschrieben. Eine melder_id zählt nur bei
    "mensch" und nur, wenn sie in contact_ids steht.
    """
    data = extract_json_object(text)
    if data is None:
        return None
    art = str(data.get("art") or "").strip().lower()
    if art not in ARTS:
        return None
    if system_sender and art == ART_HUMAN:
        art = ART_SYSTEM
    if system_sender and art == ART_AUTO_REPLY:
        # Ein Systemabsender antwortet nicht Menschen - geschlossen wird
        # da nichts.
        art = ART_AUTOMATIC
    if art in (ART_AUTOMATIC, ART_AUTO_REPLY):
        return MailTriageResult(art=art, betreff="", beschreibung="")
    beschreibung = tidy_description(str(data.get("beschreibung") or ""))
    if not beschreibung:
        return None
    if art == ART_SYSTEM:
        return MailTriageResult(art=art, betreff="", beschreibung=beschreibung)
    betreff = str(data.get("betreff") or "").strip()
    if not betreff:
        return None
    melder_id = data.get("melder_id")
    if (isinstance(melder_id, bool) or not isinstance(melder_id, int)
            or melder_id not in (contact_ids or ())):
        if melder_id is not None:
            LOG.info("LLM schlug melder_id %r vor, die nicht in der "
                     "Kandidatenliste steht - verworfen.", melder_id)
        melder_id = None
    # Nur ein echtes true zählt - ein Fehlalarm macht ein Ticket unnötig
    # dringend. Systemmeldungen und Automatik sind oben schon raus.
    praxisausfall = data.get("praxisausfall") is True
    return MailTriageResult(art=art, betreff=shorten_subject(betreff),
                            beschreibung=beschreibung, melder_id=melder_id,
                            praxisausfall=praxisausfall)


class MailTriager:
    """Betreff und Beschreibung für je ein Mail-Ticket."""

    def __init__(self, cfg, client, llm, state, origin_lookup,
                 clock=time.time, contacts_lookup=None,
                 schedule_auto_reply=None, outage_mailer=None):
        self.cfg = cfg
        # OutageMailer oder None (keine Ausfall-Mail)
        self.outage_mailer = outage_mailer
        # (ticket_id, Grund) -> merkt eine Auto-Antwort zum Schließen vor
        # (AutoReplyCloser.schedule); ohne bleibt sie einfach liegen.
        self.schedule_auto_reply = schedule_auto_reply
        self.client = client
        self.llm = llm
        self.state = state
        # ticket_id -> Dict aus db.fetch_origin_mail ({} = keine Mail,
        # None = DB nicht da)
        self.origin_lookup = origin_lookup
        # company_id -> Ansprechpartner aus db.company_contacts (None = DB
        # nicht da); ohne Lookup wählt das LLM keine Person.
        self.contacts_lookup = contacts_lookup
        self.clock = clock
        # LLM-Urteile dieses Laufs - im dry-run steht nichts im State.
        self._automatic = set()
        # Zeitstempel für entpackte Dateien: Sekunde und laufende Nummer
        self._stamp = ""
        self._stamp_count = 0

    @property
    def active(self):
        """Eingeschaltet und ein LLM da - sonst ruht die Mail-Triage."""
        return bool(self.cfg.mail_triage.enabled and self.llm is not None)

    def process_ticket(self, ticket_id, force=False):
        """Bearbeitet ein Ticket, höchstens einmal; wirft nie.

        force übergeht den State (Einzellauf zur Diagnose). Ein Fehler
        (LLM, Datenbank, API) wird gezählt - der Poller reiht das Ticket
        später erneut ein.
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
                LOG.exception("[dry-run] Mail-Triage von Ticket %d "
                              "fehlgeschlagen.", ticket_id)
                return
            retry = self.state.mark_failed(key, ticket_id, str(error))
            LOG.warning("Mail-Triage von Ticket %d fehlgeschlagen%s: %s",
                        ticket_id,
                        "" if retry else " (endgültig aufgegeben)", error)
            return
        if not self.cfg.dry_run:
            self.state.mark_done(key, ticket_id, detail)

    def judged_automatic(self, ticket_id):
        """Hat das LLM die Ursprungsmail als maschinell erzeugt eingestuft
        (Systemmeldung oder sonstige Automatik)?"""
        return (ticket_id in self._automatic
                or self.state.detail(item_key(ticket_id)) in (
                    DETAIL_AUTOMATIC, DETAIL_SYSTEM, DETAIL_SYSTEM_KEPT))

    def _skip_reason(self, mail):
        """Warum die Mail nicht umgeschrieben wird - oder "" für: doch."""
        settings = self.cfg.mail_triage
        sender = mail.get("sender")
        headers = mail.get("headers")
        if sender_matches(sender, self.cfg.starface.sender_patterns):
            return "Starface (läuft über das Transkript)"
        if is_auto_reply(headers):
            return "automatische Antwort"
        if self._is_system_sender(mail) and not settings.system_mails:
            return "Systemmail"
        if sender_matches(sender, settings.exclude_senders):
            return "Absender ausgenommen"
        if sender_matches(sender, self.cfg.duplicates.own_senders):
            # Eingangsbestätigungen und Tickets, die Kolleg*innen sich
            # selbst per Mail anlegen - die benennen sie auch selbst.
            return "eigener Absender"
        return ""

    def _is_system_sender(self, mail):
        """Systemmail schon nach Regel (Absender oder Header) - ohne LLM."""
        return bool(is_automatic(mail.get("headers"))
                    or is_system_mail(mail, self.cfg.system_mails))

    def _process(self, ticket_id):
        """Die eigentliche Arbeit; liefert den Vermerk für den State."""
        settings = self.cfg.mail_triage
        mail = self.origin_lookup(ticket_id)
        if mail is None:
            raise RuntimeError("TANSS-Datenbank nicht verfügbar.")
        if not mail or mail.get("inbound") != "Y":
            return "keine Ursprungsmail"
        reason = self._skip_reason(mail)
        if reason:
            LOG.debug("Ticket %d: keine Mail-Triage - %s.", ticket_id, reason)
            return reason

        try:
            ticket = self.client.get_ticket(ticket_id)
        except TanssApiError as error:
            if error.status not in (403, 404):
                raise
            LOG.info("Ticket %d: keine Mail-Triage - über die API nicht "
                     "lesbar (%s).", ticket_id, error.status)
            return "nicht lesbar (%s)" % error.status
        if not ticket:
            return "Ticket gibt es nicht (mehr)"
        if ticket.get("companyId") in (settings.exclude_company_ids or []):
            return "Firma ausgenommen"
        if ticket.get("statusId") == STATUS_DONE:
            return "schon erledigt"

        # Überschreib-Schutz je Feld: nur was noch von der Mail stammt.
        title_free = title_is_mail_subject(ticket.get("title"),
                                           mail.get("subject"))
        content_free = is_similar(ticket.get("content"), mail.get("text"),
                                  CONTENT_MATCH_PERCENT)
        if not title_free and not content_free:
            LOG.info("Ticket %d: Betreff und Beschreibung stammen nicht "
                     "(mehr) aus der Mail - bleibt.", ticket_id)
            return "manuell angepasst"

        system_sender = self._is_system_sender(mail)
        if system_sender and not content_free:
            LOG.info("Ticket %d: Beschreibung der Systemmail stammt nicht "
                     "(mehr) aus der Mail - bleibt.", ticket_id)
            return "manuell angepasst"

        contacts = [] if system_sender else self._person_candidates(ticket)
        result = self._ask_llm(mail, system_sender, contacts)
        if result.art == ART_AUTOMATIC:
            self._automatic.add(ticket_id)
            LOG.info("Ticket %d: Mail von %s ist laut LLM maschinell "
                     "erzeugt - bleibt unverändert.", ticket_id,
                     mail.get("sender"))
            return DETAIL_AUTOMATIC
        if result.art == ART_AUTO_REPLY:
            # Nicht in _automatic: die Systemmail-Bündelung soll sie nicht
            # zusammenführen - das entscheidet die Schleifen-Wache.
            LOG.info("Ticket %d: Mail von %s ist laut LLM eine "
                     "automatische Antwort an Menschen.", ticket_id,
                     mail.get("sender"))
            if self.schedule_auto_reply is not None:
                self.schedule_auto_reply(ticket_id, REASON_LLM)
            return DETAIL_AUTO_REPLY
        if result.art == ART_SYSTEM:
            self._automatic.add(ticket_id)
            if not settings.system_mails or not content_free:
                return DETAIL_SYSTEM_KEPT

        update = dict(ticket)
        notes = []
        if result.art == ART_SYSTEM:
            # Systemmeldung: der Betreff bleibt der der Meldung.
            title_free = False
        if title_free:
            update["title"] = result.betreff
            notes.append("Betreff gesetzt")
        if content_free:
            update["content"] = result.beschreibung
            notes.append("Beschreibung gesetzt")
        if result.melder_id:
            assign_person(update, result.melder_id)
            notes.append("Person %s" % contact_name(contacts,
                                                     result.melder_id))
        outage = self._is_outage(result)
        if outage:
            # Wie bei Sprachnachrichten: Präfix vor den neuen Betreff (ein
            # von Hand geänderter bleibt), Fälligkeit und Deadline "jetzt".
            if title_free:
                update["title"] = outage_title(self.cfg, result.betreff)
            now = int(self.clock())
            update["dueDate"] = now
            update["deadlineDate"] = now
            notes.append("Praxisausfall")
            if self.outage_mailer is not None:
                # Vor dem Update: Der Alarm soll nicht an TANSS scheitern.
                self.outage_mailer.notify(
                    ticket_id, result.betreff, result.beschreibung,
                    company_id=update.get("companyId"),
                    employee_id=update.get("remitterId"),
                    sender=mail.get("sender"), source=SOURCE_MAIL)
        url = ticket_url(self.cfg.tanss.base_url, ticket_id,
                         ticket.get("companyId"))
        if content_free:
            # Vor dem Ersetzen: im Text steckende Anhänge (base64) als
            # Datei ans Ticket - scheitert das, bleibt die Beschreibung
            # stehen und der Lauf wird wiederholt.
            uploaded = self._attach_embedded_files(ticket_id, mail)
            if uploaded:
                notes.append("%s angehängt" % ", ".join(uploaded))
        if self.cfg.dry_run:
            LOG.info("[dry-run] Mail-Ticket %d (%s, %s):\n  alt: %s\n  neu: "
                     "%s\n%s", ticket_id, result.art, ", ".join(notes),
                     ticket.get("title"), update.get("title"),
                     result.beschreibung)
            if outage:
                tag_urgent(self.cfg, self.client, ticket_id)
            return "dry-run"
        apply_ticket_update(self.client, ticket_id, update)
        if outage:
            tag_urgent(self.cfg, self.client, ticket_id)
        LOG.info("Mail-Ticket %d aktualisiert (%s): %s - %s", ticket_id,
                 ", ".join(notes), update.get("title"), url)
        if result.art == ART_SYSTEM:
            return DETAIL_SYSTEM
        return "umgeschrieben (%s)" % ", ".join(notes)

    def _is_outage(self, result):
        """Praxisausfall laut LLM - und für Mails eingeschaltet."""
        settings = self.cfg.outage
        return bool(result.praxisausfall and result.art == ART_HUMAN
                    and settings.enabled and settings.mail_tickets)

    def _stamped_name(self, file_name, present):
        """Dateiname mit Verarbeitungszeitpunkt:
        SystemReport.xml -> SystemReport_2026-12-02_09-49-36.xml, in
        derselben Sekunde weiter mit _2, _3 ... - und nie ein Name, der
        am Ticket schon vorkommt."""
        stamp = time.strftime("%Y-%m-%d_%H-%M-%S",
                              time.localtime(self.clock()))
        if stamp != self._stamp:
            self._stamp, self._stamp_count = stamp, 0
        stem, extension = os.path.splitext(file_name)
        while True:
            self._stamp_count += 1
            suffix = ("" if self._stamp_count == 1
                      else "_%d" % self._stamp_count)
            name = "%s_%s%s%s" % (stem, stamp, suffix, extension)
            if name.lower() not in present:
                return name

    def _attach_embedded_files(self, ticket_id, mail):
        """Lädt die base64-Anhänge aus dem Mailtext als interne Dokumente
        ans Ticket, mit dem Verarbeitungszeitpunkt im Namen. Was schon
        hochgeladen ist (State je Mail und Anhang), geht bei einem
        Wiederholungslauf nicht noch einmal hoch. Liefert die Namen der
        (im dry-run: der zu ladenden) Dateien."""
        attachments = extract_attachments(mail.get("text"))
        if not attachments:
            return []
        present = {(document.get("fileName") or "").lower()
                   for document in self.client.get_documents(ticket_id)}
        names = []
        for index, attachment in enumerate(attachments, start=1):
            key = "mailfile:%d:%s:%d" % (ticket_id, mail.get("mail_id") or 0,
                                         index)
            if self.state.is_done(key):
                continue
            name = self._stamped_name(attachment.file_name, present)
            if self.cfg.dry_run:
                LOG.info("[dry-run] Ticket %d: %s (%d Bytes) würde aus dem "
                         "Mailtext entpackt und als %s angehängt.", ticket_id,
                         attachment.file_name, len(attachment.data), name)
            else:
                self.client.upload_document(
                    ticket_id, name, attachment.data,
                    content_type=attachment.content_type,
                    description=ATTACHMENT_DESCRIPTION, internal=True)
                self.state.mark_done(key, ticket_id, name)
                LOG.info("Ticket %d: %s (%d Bytes) aus dem Mailtext "
                         "entpackt und angehängt.", ticket_id, name,
                         len(attachment.data))
            present.add(name.lower())
            names.append(name)
        return names

    def _person_candidates(self, ticket):
        """Die Ansprechpartner, unter denen das LLM die Person sucht - leer,
        wenn keine Person (mehr) zuzuweisen ist."""
        if (not self.cfg.mail_triage.assign_person
                or self.contacts_lookup is None
                or not may_assign_person(ticket)):
            return []
        contacts = self.contacts_lookup(ticket.get("companyId"))
        if contacts is None:
            # Die Aufbereitung soll an der Personensuche nicht scheitern.
            LOG.info("Ticket %d: Ansprechpartner nicht ladbar - keine "
                     "Person.", ticket.get("id") or 0)
            return []
        return contacts

    def _ask_llm(self, mail, system_sender=False, contacts=None):
        """LLM-Aufruf; wirft bei Ausfall oder unbrauchbarer Antwort."""
        # Zugangsdaten gehören nicht in den API-Aufruf (masking.py)
        user = mask_secrets(build_mail_user_prompt(
            mail.get("sender"), mail.get("subject"), mail.get("text"),
            self.cfg.mail_triage.content_limit, system_sender, contacts))
        answer = self.llm.complete(
            build_mail_system_prompt(
                self.cfg.llm.subject_abbreviations_extra),
            user, schema=MAIL_SCHEMA)
        result = parse_mail_triage(
            answer, system_sender,
            {contact.get("id") for contact in contacts or []})
        if result is None:
            raise RuntimeError("LLM-Antwort nicht verwertbar: %.200s"
                               % answer)
        return result
