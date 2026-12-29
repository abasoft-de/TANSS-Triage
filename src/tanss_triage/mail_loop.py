"""
Usage: from tanss_triage.mail_loop import MailLoopGuard

Autor: SO, (c) abasoft GmbH 2026-11-30
Datei: mail_loop.py
Beschreibung: Stoppt Mailschleifen zwischen TANSS und dem Autoresponder
              eines Kunden. TANSS bestätigt jedes neue Mail-Ticket per Mail
              - ohne Auto-Response-Header, das lässt sich über Exchange
              Online nicht einstellen. Antwortet darauf ein Autoresponder,
              legt TANSS wieder ein Ticket an und bestätigt es: ein Ticket
              pro Minute, bis jemand eingreift.
              Die Wache läuft in einem eigenen Thread (der Worker kann
              minutenlang transkribieren). Sie erkennt die Schleife in der
              TANSS-Datenbank - schon die erste automatische Antwort, die
              ein Ticket erzeugt, oder die zweite gleichartige Mail
              desselben Absenders startet eine Wache - und führt die
              Schleifentickets ins Originalticket zusammen, dort steht ein
              Hinweis-Kommentar. Dafür genügt die Datenbank.
              Eine Schleife ist es erst, wenn eine Auto-Antwort der
              Eingangsbestätigung von TANSS gilt (reference_kind).
              Antworten auf die Mail eines Menschen sind keine Runde: Zwei
              Abwesenheitsnotizen auf dieselbe Mail einer Kollegin
              (#262408, 22.12.2026) sind keine Mailschleife.
              Mit intercept (und Microsoft Graph) pollt sie außerdem das
              Postfach, solange eine Wache läuft (watch_poll_seconds -
              viel kürzer als der minütliche Abruf von TANSS), und löscht
              die nächste Schleifenmail, bevor TANSS sie abholt - sie
              landet in "Gelöschte Elemente". Damit bleibt die nächste
              Bestätigung aus und die Schleife endet.
              Abgefangen werden nur automatische Antworten des bewachten
              Absenders: Mails mit Auto-Antwort-Header oder solche, die der
              Schleifenmail gleichen. Eine von Hand geschriebene Antwort
              bleibt liegen - auch wenn sie auf eine TANSS-Mail antwortet.
              Selbst erzeugte Meldungen (Auto-Submitted: auto-generated)
              sind keine Antworten und lösen nie eine Wache aus - die
              bündelt die Systemmail-Prüfung.
              Bewacht wird je Adresse. Antworten zwei Adressen auf
              dieselbe Mail (info@ und rezeption@ einer Praxis, eine leitet
              an die andere weiter), gehören sie zu einer Wache - erkennbar
              am gemeinsamen In-Reply-To.
              Das Originalticket einer beendeten Wache gilt resume_hours
              lang weiter: Hält der Mailserver des Kunden eine Antwort
              zurück und lebt die Schleife danach wieder auf, wird ins alte
              Originalticket zusammengeführt statt in ein neues.
              Die Auto-Antwort-Erledigung (auto_reply.py) fragt über
              claim(), bevor sie ein Ticket schließt: die Wache geht vor.
Letzte Änderung: 2026-12-23
"""

import logging
import random
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .db import STATUS_DONE
from .similarity import is_similar, sender_matches, subjects_match
from .system_mails import auto_submitted, is_auto_reply, is_system_sender
from .tanss_client import TanssApiError, apply_ticket_update

LOG = logging.getLogger("tanss_triage.mail_loop")

CURSOR = "mail_loop_max_mail_id"
# Die Erkennung liest die letzten paar Mail-IDs jedes Mal mit: TANSS legt
# erst die Mail und dann die Zuordnung zum Ticket an - eine Mail, die genau
# dazwischen gesehen wurde, fiele sonst durch.
RESCAN_MAILS = 20
# Mails, die kurz vor Beginn der Wache eingingen, zählen mit: die nächste
# automatische Antwort kommt Sekunden nach der Bestätigung, also meist
# bevor die Wache überhaupt steht.
MAILBOX_LOOKBACK_SECONDS = 120
# Ohne auflösbares In-Reply-To: das Ticket, auf dessen Bestätigung die
# erste automatische Antwort kam, hat derselbe Absender kurz zuvor
# ausgelöst.
PREVIOUS_TICKET_SECONDS = 15 * 60
# So lange vor einer Auto-Antwort im Postfach darf die Mail aus einem
# Ticket liegen, deren Wiederholung sie sein könnte. Großzügig, weil
# Mailserver Auto-Antworten zurückhalten (20 Minuten bei #262994) -
# gelöscht wird ohnehin nur, wenn dieselbe Antwort schon am Ticket hängt.
REPEAT_LOOKBACK_SECONDS = 60 * 60
# So weit geht die Suche nach dem Originalticket höchstens zurück.
MAX_CHAIN = 25
# Originalticket beendeter Wachen je Absender im Zustand (resume_hours);
# Vermerk "<Originalticket> <Zeitpunkt>".
REMEMBER_PREFIX = "mailloop:"
# Vorbeugendes Löschen: so weit zurück liest jeder Postfach-Abruf. Was
# länger liegt, hat TANSS längst abgeholt.
PREVENT_LOOKBACK_SECONDS = 5 * 60
# Ticketnummer im Betreff - dann hängt TANSS die Mail an das Ticket, statt
# ein neues anzulegen und zu bestätigen.
TICKET_NUMBER = re.compile(r"#\s*\d{5,}")
PREVENT_REASON = "Auto-Antwort auf eine TANSS-Mail"
# Worauf eine Mail antwortet (reference_kind)
TO_CONFIRMATION = "Eingangsbestätigung"
TO_OTHER = "andere Mail"
# TANSS holt minütlich ab, zwischen zwei Runden einer Schleife liegt also
# ein Abruf. Tickets, die enger beieinander entstehen, sind ein Schwung.
ROUND_SECONDS = 20
# So viele gleichartige Mails ohne Auto-Antwort-Header machen eine
# Schleife. Zwei schickt auch ein Mensch ("diesmal mit Anhang") - 17 Mal
# in den fünf Monaten bis zum 23.12.2026.
SILENT_ROUNDS = 3
# So viele Antworten eines Absenders auf verschiedene andere Mails nimmt
# die Wache als Zufall hin. Kommen mehr, stimmt wohl ihr In-Reply-To nicht
# - dann zählen sie doch als Runden.
MAX_CONTACTS = 3
# Älter als das ist ein Ticket beim Erkennen nur nach einem Neustart oder
# Ausfall - dann gilt seine Anlagezeit, nicht die Uhr.
STALE_SECONDS = 120
# Langsame Schleife: Der Mailserver des Kunden braucht länger als eine
# Wache dauert. Die dritte Auto-Antwort binnen SLOW_LOOP_SECONDS, der
# weder eine Mail aus TANSS noch ein anderes Ticket des Absenders
# vorausging, macht die Schleife; die Wache läuft dann zwei Rundenlängen,
# höchstens SLOW_WATCH_SECONDS.
SLOW_LOOP_SECONDS = 6 * 3600
SLOW_WATCH_SECONDS = 2 * 3600
REPEAT_REASON = "dieselbe Auto-Antwort hängt schon am Ticket"

NOTICE_TITLE = "Mailschleife erkannt"
NOTICE_NOT_STOPPED = (
    "Ohne Postfach-Zugriff fängt TANSS-Triage keine Mails ab - die "
    "Schleife läuft weiter, bis der Autoresponder schweigt. Weitere "
    "Schleifentickets werden hier zusammengeführt.")
NOTICE_NOT_STOPPED_COLLECT = (
    "Ohne Postfach-Zugriff fängt TANSS-Triage keine Mails ab - die "
    "Schleife läuft weiter, bis der Autoresponder schweigt. Weitere "
    "Schleifentickets gehen ins Sammelticket #%d.")
SKIP_REASON = "Auto-Antwort (Sache der Schleifen-Wache)"
# State-Schlüssel der Sammeltickets
COLLECT_PREFIX = "mailloop-collect:"
COLLECT_SKIP_REASON = "Sammelticket einer Mailschleife"
COLLECT_TITLE = "Mailschleifen-Sammelticket %s - akuter Handlungsbedarf"
COLLECT_REPLY_HEADING = "--- Text der automatischen Antwort ---"


@dataclass
class Watch:
    """Eine laufende Wache für eine Adresse - oder mehrere, die auf
    dieselbe Mail antworteten."""
    sender: str                     # die Adresse, mit der sie begann
    since: int                      # ab hier zählen Mails im Postfach
    expires: float
    first: dict                     # die erste Schleifenmail (DB-Zeile)
    senders: list = field(default_factory=list)       # beteiligte Adressen
    reply_ids: set = field(default_factory=set)       # deren In-Reply-To
    tickets: list = field(default_factory=list)
    references: list = field(default_factory=list)   # (Betreff, Text)
    caught: list = field(default_factory=list)       # abgefangene Mails
    original_id: int = 0
    reported_tickets: set = field(default_factory=set)
    reported_caught: int = 0
    noticed: bool = False           # Hinweis-Kommentar schon geschrieben
    # Setzt eine kurz zuvor beendete Wache desselben Absenders fort:
    # deren Originalticket und wann sie zuletzt tätig war.
    resume_id: int = 0
    resume_seen: float = 0
    refused_id: int = 0             # altes Originalticket, das nichts annahm
    # Tickets, die schon jemand anders zusammengeführt hat (die
    # Auto-Antwort-Erledigung ins Ursprungsticket): Sie zählen weiter als
    # Schleifenmail, sind aber nicht mehr zusammenzuführen.
    gone: set = field(default_factory=set)
    # Sammelticket der Schleife (0 = noch keins) und das der Schleife, die
    # diese Wache fortsetzt.
    collect_id: int = 0
    resume_collect: int = 0
    kept: bool = False              # eine Auto-Antwort hängt im Original
    pointed: bool = False           # Hinweis dort nennt das Sammelticket
    seconds: int = 0                # so lange läuft sie nach jeder Runde
    # Tickets aus Antworten auf die Mail eines Menschen: Auslöser der
    # Schleife, aber keine Runde.
    first_replies: set = field(default_factory=set)
    rounds: list = field(default_factory=list)  # Anlagezeiten der Runden
    # Eine Mail antwortete nachweislich auf eine Eingangsbestätigung.
    proven: bool = False
    silent: bool = True             # noch kein Auto-Antwort-Header gesehen
    contacts: set = field(default_factory=set)  # andere beantwortete Mails
    refused: bool = False           # Graph ließ das Löschen nicht zu
    job: dict = None                # eingereihte, noch nicht begonnene Arbeit

    @property
    def confirmed(self):
        """Ist es wirklich eine Schleife?

        Mindestens eine Mail muss eine Runde sein - Antworten auf die Mail
        eines Menschen sind keine, auch wenn zwei Postfächer darauf
        antworten. Dazu eine zweite Schleifenmail; ohne Header und ohne
        Nachweis braucht es SILENT_ROUNDS gleichartige.
        """
        rounds = len(self.rounds) + len(self.caught)
        if not rounds:
            return False
        if self.silent and not self.proven:
            return rounds >= SILENT_ROUNDS
        return rounds + len(self.first_replies) >= 2


def in_reply_to(headers):
    return ((headers or {}).get("in-reply-to") or "").strip()


def reference_kind(headers, domain, message_id=""):
    """Worauf antwortet diese Mail? TO_CONFIRMATION, TO_OTHER oder ""
    (nicht zu erkennen).

    domain ist die Domäne der Message-IDs von Eingangsbestätigungen
    (message_domain). Mails, die jemand aus einem Ticket schreibt, tragen
    eine andere (@tanss-openjdk). Der Autoresponder von Confixx setzt kein
    In-Reply-To, übernimmt aber die Message-ID der beantworteten Mail als
    eigene - auch das ist ein Nachweis.
    """
    if not domain:
        return ""
    own = message_id or (headers or {}).get("message-id") or ""
    reference = in_reply_to(headers)
    ending = "@%s>" % domain.lower()
    if ending in reference.lower() or ending in own.lower():
        return TO_CONFIRMATION
    return TO_OTHER if reference else ""


def matches_reference(subject, text, references, percent):
    """Gleicht die Mail einer schon bekannten Schleifenmail?

    Betreff und Text müssen beide die Schwelle erreichen; Zeitstempel
    blendet der Vergleich aus.
    """
    return any(subjects_match(subject, known_subject, percent)
               and is_similar(text, known_text, percent)
               for known_subject, known_text in references or [])


def is_generated(headers):
    """Selbst erzeugte Meldung (Auto-Submitted: auto-generated,
    auto-notified) - keine Antwort, also nie Teil einer Mailschleife; die
    gehört zur Systemmail-Bündelung."""
    return bool(auto_submitted(headers)) and not is_auto_reply(headers)


def belongs_to_loop(message, watch, percent, domain=""):
    """Warum eine Postfach-Mail zur Schleife gehört - oder "".

    Verschoben werden nur automatische Antworten. Die erkennt man an den
    Metainformationen (Auto-Submitted: auto-replied, X-Autoreply,
    X-Autorespond, Precedence: auto_reply) oder - bei Autorespondern, die
    keine setzen - daran, dass Betreff und Text einer Schleifenmail
    gleichen. Selbst erzeugte Meldungen (auto-generated) sind keine
    Antworten und bleiben. Dass eine Mail auf eine Bestätigung antwortet,
    genügt nicht: Das tut auch ein Mensch. Antwortet sie aber auf eine
    andere Mail (die einer Kollegin), ist sie keine Runde der Schleife.
    """
    if is_generated(message.get("headers")):
        return ""
    if (reference_kind(message.get("headers"), domain,
                       message.get("message_id")) == TO_OTHER
            and len(watch.contacts) < MAX_CONTACTS):
        return ""
    if is_auto_reply(message.get("headers")):
        return "Auto-Antwort-Header"
    if matches_reference(message.get("subject"), message.get("text"),
                         watch.references, percent):
        return "gleicht der Schleifenmail"
    return ""


def message_domain(cfg):
    """Domäne der Message-IDs, die TANSS vergibt: [mail_loop]
    tanss_message_domain oder der Host der [tanss] base_url."""
    domain = (cfg.mail_loop.tanss_message_domain or "").strip().lower()
    if domain:
        return domain
    return (urlsplit(cfg.tanss.base_url or "").hostname or "").lower()


def prevent_reason(message, domain):
    """Warum eine Postfach-Mail vorbeugend gelöscht wird - oder "".

    Nur automatische Antworten (Auto-Antwort-Header, nicht
    auto-generated) auf eine Eingangsbestätigung (reference_kind) ohne
    Ticketnummer im Betreff: TANSS legte daraus ein neues Ticket an und
    bestätigte es - der Beginn einer Schleife. Die Antwort auf die Mail
    einer Kollegin ist hier nie gemeint, die trägt eine andere Message-ID.
    """
    headers = message.get("headers")
    if is_generated(headers) or not is_auto_reply(headers):
        return ""
    if reference_kind(headers, domain,
                      message.get("message_id")) != TO_CONFIRMATION:
        return ""
    if TICKET_NUMBER.search(message.get("subject") or ""):
        return ""
    return PREVENT_REASON


def repeat_candidate(message, domain):
    """Könnte diese Postfach-Mail die Wiederholung einer Auto-Antwort
    sein, die schon an einem Ticket hängt?

    Eine automatische Antwort (Auto-Antwort-Header, nicht auto-generated)
    auf eine Mail (In-Reply-To), die keine Eingangsbestätigung von TANSS
    ist - also womöglich auf eine Mail, die jemand aus einem Ticket
    schrieb. Ob das stimmt und ob dort schon dieselbe Antwort hängt,
    prüft der Aufrufer.
    """
    headers = message.get("headers")
    if is_generated(headers) or not is_auto_reply(headers):
        return False
    if not in_reply_to(headers):
        return False
    return reference_kind(headers, domain,
                          message.get("message_id")) != TO_CONFIRMATION


def matches_reference_any(mails, references, percent):
    """Gleicht eine dieser Mails (Dicts mit subject, text) einer bekannten
    Schleifenmail?"""
    return any(matches_reference(mail.get("subject"), mail.get("text"),
                                 references, percent)
               for mail in mails or [])


def is_collection_ticket(state, ticket_id):
    """Ist das Ticket das Sammelticket einer Schleife? Der Vermerk steht im
    State und übersteht einen Neustart: Mail-Triage, Duplikatprüfung und
    Auto-Antwort-Erledigung lassen es in Ruhe."""
    return state.is_done("%s%d" % (COLLECT_PREFIX, int(ticket_id)))


def build_collection(sender, original=0):
    """Betreff und Beschreibung des Sammeltickets einer Schleife.

    original: das Ticket, in dem die erste automatische Antwort hängt (0,
    wenn das Sammelticket selbst das Originalticket ist).
    """
    lines = [
        "Von TANSS-Triage zum Sammelticket gemacht. AKUTER "
        "HANDLUNGSBEDARF.",
        "",
        "Zwischen dem Postfach %s und TANSS läuft eine Mailschleife: Die "
        "automatische Antwort des Postfachs erzeugt ein Ticket, dessen "
        "Eingangsbestätigung löst die nächste automatische Antwort aus."
        % sender,
        "",
        "Bitte die Schleife abstellen: die automatische Antwort beim "
        "Absender abschalten lassen oder ihn vom Mailabruf ausnehmen. "
        "Solange sie läuft, kommen hier weitere Tickets an.",
        "",
        "In diesem Ticket sammelt TANSS-Triage die Tickets der Schleife. Es "
        "bleibt offen und bekommt keine Leistung, bis die Ursache behoben "
        "ist."]
    if original:
        lines.append("Die erste automatische Antwort hängt im Ticket #%d; "
                     "dort steht auch der Hinweis auf dieses Ticket."
                     % original)
    return COLLECT_TITLE % sender, "\n".join(lines)


def build_notice(sender, merged, caught, not_stopped=False, resumed=0,
                 refused=0, collected=(), collect_id=0):
    """Titel und Text des Hinweis-Kommentars im Originalticket.

    collected: Tickets, die ins Sammelticket collect_id gingen (0 = es gibt
    kein eigenes Sammelticket).

    not_stopped: die Wache fängt nichts ab (kein Postfach-Zugriff) - der
    Kommentar sagt, dass die Schleife weiterläuft. resumed: Zeitpunkt, zu
    dem die fortgesetzte Schleife zuletzt tätig war (0 = neue Schleife).
    refused: Originalticket der vorigen Schleife, das kein Schleifenticket
    annahm (0 = keins).
    """
    lines = ["Absender: %s" % sender]
    if resumed:
        lines.append("Fortsetzung der Schleife, die zuletzt am %s Uhr "
                     "lief." % time.strftime("%d.%m.%Y %H:%M",
                                             time.localtime(resumed)))
    if refused:
        lines.append("Setzt die Schleife aus #%d fort; dorthin ließ sich "
                     "nichts zusammenführen (geschlossen?)." % refused)
    if merged:
        lines.append("Zusammengeführt: %s"
                     % ", ".join("#%d" % ticket_id for ticket_id in merged))
    if collect_id:
        lines.append("Sammelticket der Schleife: #%d - dorthin gehen alle "
                     "weiteren Schleifentickets und Hinweise." % collect_id)
        if collected:
            lines.append("Ins Sammelticket zusammengeführt: %s" % ", ".join(
                "#%d" % ticket_id for ticket_id in collected))
    if not_stopped:
        lines.append("")
        lines.append(NOTICE_NOT_STOPPED_COLLECT % collect_id if collect_id
                     else NOTICE_NOT_STOPPED)
    if caught:
        lines.append("")
        lines.append("Abgefangen und aus dem Postfach gelöscht (liegen dort "
                     "unter \"Gelöschte Elemente\"):")
        for entry in caught:
            when = time.strftime("%d.%m.%Y %H:%M",
                                 time.localtime(entry.get("received") or 0))
            lines.append("- %s \"%s\"" % (
                when, " ".join((entry.get("subject") or "").split())))
    return NOTICE_TITLE, "\n".join(lines)


class MailLoopGuard:
    """Erkennt Mailschleifen und fängt die nächste Schleifenmail ab."""

    def __init__(self, cfg, state, graph, client, enqueue, lookups,
                 clock=time.time):
        """lookups ist ein Objekt mit den lesenden DB-Zugriffen:
        max_mail_id(), origin_mails_between(since, until),
        known_message_ids(ids, since), ticket_by_message_id(id, since),
        outbound_ticket(recipient, before, since),
        previous_ticket_of_sender(sender, before_id, since),
        fetch_origin_mail(ticket_id). enqueue(handler, payload) reiht eine
        Arbeit in die Worker-Queue ein - geschrieben wird in TANSS nur
        von dort. graph ist None, wenn nicht abgefangen wird."""
        self.cfg = cfg
        self.state = state
        self.graph = graph
        self.client = client
        self.enqueue = enqueue
        self.lookups = lookups
        self.clock = clock
        self.watches = {}
        self._recent = {}                       # Absender -> [(Zeit, Zeile)]
        # Automatische Antworten der letzten Stunden je Absender, für
        # langsame Schleifen: Absender -> [(Zeit, Zeile)]
        self._history = {}
        self._next_detect = 0.0
        self._refused = set()       # Graph-IDs, deren Löschen scheiterte
        self._seen_mails = deque(maxlen=RESCAN_MAILS * 10)
        self._handled = set()                   # Graph-IDs, schon beurteilt
        self._graph_down = False
        # Tickets bestätigter Schleifen samt Originalticket - die schließt
        # das Programm nie als Auto-Antwort.
        self._loop_tickets = set()
        self._lock = threading.Lock()

    @property
    def active(self):
        """Erkennen und zusammenführen - braucht nur die Datenbank."""
        return bool(self.cfg.mail_loop.enabled)

    @property
    def intercepting(self):
        """Fängt die nächste Schleifenmail im Postfach ab (Graph)."""
        return bool(self.active and self.settings.intercept
                    and self.graph is not None)

    @property
    def preventing(self):
        """Löscht Auto-Antworten auf TANSS-Mails vorbeugend, auch ohne
        laufende Wache."""
        return bool(self.intercepting and self.settings.prevent)

    @property
    def message_domain(self):
        """Domäne der Message-IDs, die TANSS vergibt."""
        return message_domain(self.cfg)

    @property
    def settings(self):
        return self.cfg.mail_loop

    def _watch_seconds(self):
        return int(self.settings.watch_minutes) * 60

    # -- Thread

    def run(self, stop_event):
        """Schleife des Wach-Threads; endet mit dem Stop-Ereignis."""
        if self.intercepting:
            LOG.info("Mailschleifen-Wache gestartet (Postfach %s, Ordner "
                     "%s%s).", self.cfg.graph.mailbox, self.settings.folder,
                     ", löscht Auto-Antworten auf Mails von %s vorbeugend"
                     % self.message_domain if self.preventing else "")
        else:
            LOG.info("Mailschleifen-Wache gestartet (ohne Postfach: "
                     "erkennt und führt zusammen, fängt nichts ab).")
        while not stop_event.is_set():
            try:
                self.tick()
            except Exception:
                LOG.exception("Mailschleifen-Wache: Durchlauf "
                              "fehlgeschlagen - nächster Versuch folgt.")
            stop_event.wait(self._pause())
        LOG.info("Mailschleifen-Wache beendet.")

    def tick(self):
        """Ein Durchlauf: erkennen (im eigenen Takt), Postfach, Ablauf."""
        if self.clock() >= self._next_detect:
            self.detect()
            self._next_detect = (self.clock()
                                 + self.settings.detect_interval_seconds)
        if self.intercepting and (self.watches or self.preventing):
            self.poll_mailbox()
        self.expire()

    def _pause(self):
        """Wartezeit bis zum nächsten Durchlauf.

        Während einer Wache kurz und ungleichmäßig: Trifft die Auto-Antwort
        immer dieselben Sekunden vor dem Abruf von TANSS ein, verpasste sie
        ein fester 15-s-Takt Runde für Runde.
        """
        if not self.intercepting:
            return self.settings.detect_interval_seconds
        if self.watches:
            return self.settings.watch_poll_seconds * random.uniform(0.6, 1)
        if self.preventing:
            return self.settings.poll_interval_seconds
        return min(self.settings.detect_interval_seconds,
                   self.settings.poll_interval_seconds * 3)

    def loop_ticket_reason(self, ticket_id):
        """Warum die Duplikatprüfung dieses Ticket auslässt - oder "".

        Ein Ticket aus einer automatischen Antwort (Abwesenheitsnotiz,
        Telefonassistent) ist Sache der Wache: Gehört es zu einer
        Schleife, führt sie es zusammen, und ein Hinweis "pot. Duplikat"
        wanderte dabei mit ins Originalticket. Ein Duplikat von etwas
        anderem ist eine Auto-Antwort ohnehin nicht. Gilt nur, solange die
        Wache eingeschaltet ist. Wirft, wenn die Datenbank nicht verfügbar
        ist.
        """
        if not self.active:
            return ""
        if self.is_collection(ticket_id):
            return COLLECT_SKIP_REASON
        mail = self.lookups.fetch_origin_mail(ticket_id)
        if mail is None:
            raise RuntimeError("TANSS-Datenbank nicht verfügbar.")
        if not mail or mail.get("inbound") != "Y":
            return ""
        if self._ignored((mail.get("sender") or "").strip().lower()):
            return ""
        if is_auto_reply(mail.get("headers")):
            return SKIP_REASON
        return ""

    def claim(self, ticket_id):
        """Hat die Wache ein Ticket (noch) in der Hand?

        "beobachtet": es steckt in einer laufenden Wache - die Entscheidung
        steht noch aus. "Schleife": es gehört zu einer bestätigten
        Schleife oder ist deren Originalticket. "" = nein, auch wenn die
        Wache aus ist. Die Auto-Antwort-Erledigung fragt hier, bevor sie
        ein Ticket schließt: die Wache geht vor.
        """
        if not self.active:
            return ""
        if self.is_collection(ticket_id):
            return "Schleife"
        with self._lock:
            if ticket_id in self._loop_tickets:
                return "Schleife"
            if any(ticket_id in watch.tickets
                   for watch in self.watches.values()):
                return "beobachtet"
        return ""

    def note_merged(self, ticket_id, target_id, mail=None):
        """Die Auto-Antwort-Erledigung hat ein Ticket ins Ursprungsticket
        zusammengeführt. Für die Wache gilt dieses Ticket ab jetzt als
        Originalticket: Wird eine Schleife daraus, gehören die weiteren
        Tickets dorthin - und das zusammengeführte fasst sie nicht mehr an.

        War die Erledigung schneller als detect, kennt die Wache die
        Auto-Antwort noch nicht - und sähe sie auch nie (ihre Mail ist am
        Zielticket nicht mehr die erste). Mit mail (die Ursprungsmail des
        Tickets) beginnt die Wache darum hier: Die Antwort auf die
        Eingangsbestätigung ist schon unterwegs und soll im Postfach
        abgefangen werden.
        """
        if not self.active:
            return
        with self._lock:
            watched = any(ticket_id in watch.tickets
                          for watch in self.watches.values())
        if not watched and mail:
            mail_id = mail.get("mail_id")
            if mail_id not in self._seen_mails:
                self._seen_mails.append(mail_id)
                self.observe(dict(mail, ticket_id=ticket_id,
                                  created=int(self.clock())))
        with self._lock:
            for watch in self.watches.values():
                if ticket_id not in watch.tickets:
                    continue
                watch.gone.add(ticket_id)
                if not watch.original_id:
                    watch.original_id = target_id

    # -- Erkennung in der TANSS-Datenbank

    def detect(self):
        """Neue Mail-Tickets ansehen; startet oder verlängert Wachen."""
        max_id = self.lookups.max_mail_id()
        if max_id is None:
            return
        cursor = self.state.get_cursor(CURSOR)
        if cursor is None:
            # Erster Lauf: nur den Stand merken, nichts rückwirkend.
            self.state.set_cursor(CURSOR, max_id)
            return
        if max_id <= cursor and not self.watches:
            return
        rows = self.lookups.origin_mails_between(
            max(0, cursor - RESCAN_MAILS), max_id)
        if rows is None:
            return
        self.state.set_cursor(CURSOR, max_id)
        for row in rows:
            if row.get("mail_id") in self._seen_mails:
                continue
            self._seen_mails.append(row.get("mail_id"))
            self.observe(row)

    def _ignored(self, sender):
        return (sender_matches(sender, self.settings.ignore_senders)
                or sender_matches(sender, self.cfg.starface.sender_patterns)
                or sender_matches(sender, self.cfg.duplicates.own_senders)
                or is_system_sender(sender, self.cfg.system_mails)
                or sender_matches(sender,
                                  self.cfg.system_mails.exclude_senders))

    def observe(self, row):
        """Eine Mail, die gerade ein Ticket erzeugt hat."""
        sender = (row.get("sender") or "").strip().lower()
        if not sender or self._ignored(sender):
            return
        if is_generated(row.get("headers")):
            # Benachrichtigung, keine Antwort - Sache der Bündelung.
            return
        if row.get("ticket_id") and self.is_collection(row["ticket_id"]):
            # Nach dem Zusammenführen ist eine Schleifenmail die erste
            # Mail des Sammeltickets - kein neues Schleifenticket.
            return
        # Es zählt, wann das Ticket entstand: Nach einem Neustart liest
        # detect die letzten Mails noch einmal, nach einem Ausfall viele auf
        # einmal - Stunden alte Antworten sind keine laufende Schleife.
        now = self.clock()
        created = row.get("created") or now
        if now - created > STALE_SECONDS:
            now = created
        percent = self.settings.similarity_percent
        automatic = is_auto_reply(row.get("headers"))
        kind = reference_kind(row.get("headers"), self.message_domain)
        with self._lock:
            self._end_watches(now)
            watch = self.watches.get(sender)
            if watch is None and automatic:
                watch = self._sibling_watch(row)
                if watch is not None:
                    # Zweite Adresse, die auf dieselbe Mail antwortete
                    # (Weiterleitung): gehört zu dieser Schleife.
                    self.watches[sender] = watch
                    LOG.info("Mailschleife %s: %s antwortete auf dieselbe "
                             "Mail - gehört dazu.", watch.sender, sender)
            if watch is not None:
                # Unter Wache und trotzdem ein neues Ticket: ohne Postfach
                # der Normalfall, sonst war TANSS schneller. Gehört die
                # Mail zur Schleife, wird das Ticket zusammengeführt.
                if (automatic or matches_reference(
                        row.get("subject"), row.get("text"),
                        watch.references, percent)):
                    watch.expires = max(watch.expires, now + watch.seconds)
                    if self._separate_contact(watch, row, kind):
                        LOG.info("Mailschleifen-Wache für %s: Ticket %d "
                                 "antwortet auf eine andere Mail - keine "
                                 "weitere Runde.", watch.sender,
                                 row.get("ticket_id"))
                        return
                    self._add_ticket(watch, row)
                    LOG.info("Mailschleife %s: weiteres Ticket %d von %s.",
                             watch.sender, row.get("ticket_id"), sender)
                    self._report(watch)
                return

            recent = [entry for entry in self._recent.get(sender, [])
                      if now - entry[0] <= self._watch_seconds()]
            if automatic:
                watch = self._start_watch(sender, [row], now)
                if watch.expires > self.clock():
                    LOG.info("Mailschleifen-Wache für %s: automatische "
                             "Antwort hat Ticket %d erzeugt - beobachte %d "
                             "Minuten.", sender, row.get("ticket_id"),
                             watch.seconds // 60)
                if kind != TO_OTHER:
                    self._note_slow_round(watch, sender, row, now)
            else:
                # Autoresponder ohne Header: erst die Wiederholung verrät
                # ihn.
                # Dieselbe Mail ein zweites Mal (gleiche Message-ID, etwa
                # an zwei Adressen zugestellt) ist keine Wiederholung, und
                # was im selben Abruf kam, auch nicht.
                message_id = (row.get("headers") or {}).get("message-id")
                similar = [entry[1] for entry in recent
                           if now - entry[0] >= ROUND_SECONDS
                           and not (message_id and message_id == (
                               entry[1].get("headers") or {}).get(
                                   "message-id"))
                           and matches_reference(
                               row.get("subject"), row.get("text"),
                               [(entry[1].get("subject"),
                                 entry[1].get("text"))], percent)]
                if similar:
                    watch = self._start_watch(sender, similar + [row], now)
                    if watch.expires > self.clock():
                        LOG.info("Mailschleifen-Wache für %s: zweite "
                                 "gleichartige Mail hat Ticket %d erzeugt - "
                                 "beobachte %d Minuten.", sender,
                                 row.get("ticket_id"), watch.seconds // 60)
                    self._report(watch)
            recent.append((now, row))
            self._recent[sender] = recent[-5:]
            self._prune_recent(now)

    @staticmethod
    def _separate_contact(watch, row, kind):
        """Antwortet diese Mail auf eine andere Mail als die der Wache?

        Dann hat jemand dem Absender noch einmal geschrieben (womöglich
        aus einem anderen Ticket): keine Runde der Schleife, und in deren
        Originalticket gehört die Antwort auch nicht - um sie kümmert sich
        die Auto-Antwort-Erledigung. Aufrufer hält das Lock.
        """
        reference = in_reply_to(row.get("headers"))
        if kind != TO_OTHER or reference in watch.reply_ids:
            return False
        watch.contacts.add(reference)
        return len(watch.contacts) < MAX_CONTACTS

    def _note_slow_round(self, watch, sender, row, now):
        """Merkt eine automatische Antwort und erkennt an der dritten in
        Folge eine langsame Schleife. Aufrufer hält das Lock."""
        entries = [entry for entry in self._history.get(sender, [])
                   if now - entry[0] <= SLOW_LOOP_SECONDS]
        self._history[sender] = (entries + [(now, row)])[-3:]
        for other in [other for other, items in self._history.items()
                      if now - items[-1][0] > SLOW_LOOP_SECONDS]:
            del self._history[other]
        chain = self._history[sender]
        if len(chain) < 3:
            return
        for (_, before), (_, after) in zip(chain, chain[1:]):
            # Ein Ticket des Absenders oder eine Mail aus TANSS dazwischen
            # erklärt die Antwort - dann ist es keine Schleife.
            created = int(after.get("created") or now)
            previous = self.lookups.previous_ticket_of_sender(
                sender, after["ticket_id"], int(before.get("created") or 0))
            if previous is None or previous > before["ticket_id"]:
                return
            if self.lookups.outbound_ticket(
                    [sender], created,
                    created - PREVIOUS_TICKET_SECONDS) != 0:
                return
        gap = max(after[0] - before[0]
                  for before, after in zip(chain, chain[1:]))
        watch.rounds = [int(entry[0]) for entry in chain]
        watch.seconds = int(min(SLOW_WATCH_SECONDS,
                                max(watch.seconds, 2 * gap)))
        watch.expires = now + watch.seconds
        LOG.info("Mailschleife %s: dritte automatische Antwort in Folge, "
                 "eine Runde dauert bis zu %d Minuten - beobachte %d "
                 "Minuten.", sender, gap // 60, watch.seconds // 60)
        self._report(watch)

    def _prune_recent(self, now):
        for sender in [sender for sender, entries in self._recent.items()
                       if not entries
                       or now - entries[-1][0] > self._watch_seconds()]:
            del self._recent[sender]

    def _sibling_watch(self, row):
        """Die Wache, deren Schleifenmails auf dieselbe Mail antworteten
        wie diese - oder None. Aufrufer hält das Lock."""
        reference = in_reply_to(row.get("headers"))
        if not reference:
            return None
        for watch in self.watches.values():
            if reference in watch.reply_ids:
                return watch
        return None

    def _start_watch(self, sender, rows, now):
        first = rows[0]
        watch = Watch(
            sender=sender,
            since=int(min(row.get("created") or now for row in rows))
            - MAILBOX_LOOKBACK_SECONDS,
            expires=now + self._watch_seconds(), first=first,
            seconds=self._watch_seconds())
        for row in rows:
            self._add_ticket(watch, row)
        # Ob die Wache die frühere Schleife wirklich fortsetzt, zeigt erst
        # find_original - gemeldet wird es darum in write_up.
        (watch.resume_id, watch.resume_seen,
         watch.resume_collect) = self._remembered(sender, now)
        self.watches[sender] = watch
        return watch

    def _remembered(self, sender, now):
        """(Originalticket, Zeitpunkt, Sammelticket) der letzten Schleife
        dieses Absenders, wenn sie höchstens resume_hours zurückliegt;
        sonst (0, 0, 0). Vermerke von vor dem Sammelticket haben nur zwei
        Angaben."""
        hours = int(self.settings.resume_hours or 0)
        if hours <= 0:
            return 0, 0, 0
        try:
            ticket_id, seen, *rest = self.state.detail(
                REMEMBER_PREFIX + sender).split()
            ticket_id, seen = int(ticket_id), float(seen)
            collect = int(rest[0]) if rest else 0
        except ValueError:          # kein oder kaputter Vermerk
            return 0, 0, 0
        if not ticket_id or now - seen > hours * 3600:
            return 0, 0, 0
        return ticket_id, seen, collect

    def _abandon_resume(self, watch):
        """Gibt die Fortsetzung auf: Das alte Originalticket nahm kein
        Schleifenticket an. Auch der Vermerk fällt weg - die nächste Wache
        soll es nicht wieder versuchen."""
        LOG.info("Mailschleife %s: #%d nimmt nichts an - suche ein neues "
                 "Originalticket.", watch.sender, watch.resume_id)
        watch.refused_id = watch.resume_id
        watch.resume_id = 0
        watch.resume_seen = 0
        watch.resume_collect = 0
        watch.collect_id = 0
        watch.original_id = 0
        if not self.cfg.dry_run:
            for sender in watch.senders or [watch.sender]:
                self.state.forget(REMEMBER_PREFIX + sender)

    def _remember(self, watch):
        """Merkt das Originalticket der Wache für alle ihre Adressen."""
        if not watch.original_id or self.cfg.dry_run:
            return
        collect = watch.collect_id
        if not collect and watch.original_id == watch.resume_id:
            collect = watch.resume_collect     # noch nicht wieder gebraucht
        detail = "%d %d %d" % (watch.original_id, int(self.clock()), collect)
        for sender in watch.senders or [watch.sender]:
            self.state.mark_done(REMEMBER_PREFIX + sender, watch.original_id,
                                 detail)

    def _add_ticket(self, watch, row):
        ticket_id = row.get("ticket_id")
        kind = reference_kind(row.get("headers"), self.message_domain)
        if ticket_id and ticket_id not in watch.tickets:
            watch.tickets.append(ticket_id)
            if kind == TO_OTHER and len(watch.contacts) < MAX_CONTACTS:
                watch.first_replies.add(ticket_id)
            else:
                created = int(row.get("created") or self.clock())
                if all(abs(created - other) >= ROUND_SECONDS
                       for other in watch.rounds):
                    watch.rounds.append(created)
        if kind == TO_CONFIRMATION:
            watch.proven = True
        if is_auto_reply(row.get("headers")):
            watch.silent = False
        sender = (row.get("sender") or "").strip().lower()
        if sender and sender not in watch.senders:
            watch.senders.append(sender)
        reference = in_reply_to(row.get("headers"))
        if reference:
            watch.reply_ids.add(reference)
        reference = (row.get("subject") or "", row.get("text") or "")
        if reference not in watch.references:
            watch.references.append(reference)

    # -- Postfach

    def poll_mailbox(self):
        """Ein Blick ins Postfach; löscht Schleifenmails - und mit prevent
        Auto-Antworten auf TANSS-Mails."""
        from .graph import GraphError
        with self._lock:
            watches = dict(self.watches)
        preventing = self.preventing
        if not watches and not preventing:
            return
        now = self.clock()
        starts = [watch.since for watch in watches.values()]
        if preventing:
            starts.append(int(now) - PREVENT_LOOKBACK_SECONDS)
        since = min(starts)
        try:
            messages = self.graph.list_messages(self.settings.folder, since)
        except GraphError as error:
            if not self._graph_down:
                LOG.warning("Mailschleifen-Wache: Postfach nicht lesbar - "
                            "die Wachen laufen weiter: %s", error)
                self._graph_down = True
            return
        if self._graph_down:
            LOG.info("Mailschleifen-Wache: Postfach wieder lesbar.")
            self._graph_down = False
        if preventing:
            # Was aus dem Zeitfenster gefallen ist, kommt nicht wieder -
            # die Menge wächst sonst ohne Ende.
            self._handled.intersection_update(
                message.get("id") for message in messages)

        domain = self.message_domain if preventing else ""
        pending = [message for message in messages
                   if message.get("id") not in self._handled
                   and ((message.get("sender") or "").lower() in watches
                        or prevent_reason(message, domain)
                        or (preventing
                            and repeat_candidate(message, domain)))]
        if not pending:
            return
        # Was TANSS davon schon abgeholt hat, steht seit Beginn der Wache
        # in der Datenbank - eine Stunde Vorlauf genügt und hält die
        # Abfrage schnell.
        known = self.lookups.known_message_ids(
            [message.get("message_id") for message in pending],
            int(since) - 3600)
        if known is None:
            return                   # Datenbank weg - gleich noch einmal
        for message in pending:
            sender = (message.get("sender") or "").lower()
            # Eine von der Bestätigung übernommene Message-ID (Confixx) ist
            # keine eigene: Kommt die Antwort zweimal, kennt TANSS die ID
            # schon und holt die zweite trotzdem.
            borrowed = (self.message_domain and "@%s>" % self.message_domain
                        in (message.get("message_id") or "").lower())
            if message.get("message_id") in known and not borrowed:
                # Hat TANSS schon - daraus ist längst ein Ticket geworden.
                self._handled.add(message.get("id"))
                continue
            watch = watches.get(sender)
            if watch is not None and not (
                    message.get("received")
                    and message["received"] < watch.since):
                reason = belongs_to_loop(message, watch,
                                         self.settings.similarity_percent,
                                         self.message_domain)
                if reason:
                    self._catch(watch, message, reason, now)
                    continue
                LOG.info("Mailschleife %s: Mail \"%s\" gehört nicht zur "
                         "Schleife - bleibt im Postfach.", watch.sender,
                         message.get("subject"))
            if prevent_reason(message, domain):
                self._prevent(message, sender)
                continue
            if preventing and repeat_candidate(message, domain):
                self._drop_repeat(message, sender, now)
                continue
            self._handled.add(message.get("id"))

    def _drop_repeat(self, message, sender, now):
        """Löscht eine Auto-Antwort auf die Mail aus einem Ticket, wenn
        dieselbe Antwort dort schon hängt: Schreibt jemand der Praxis ein
        zweites Mal, kommt ihre Abwesenheitsnotiz noch einmal - eine am
        Ticket genügt. Die erste bleibt liegen; aus ihr macht TANSS ein
        Ticket, das die Auto-Antwort-Erledigung dorthin zusammenführt."""
        if self._ignored(sender):
            self._handled.add(message.get("id"))
            return
        received = int(message.get("received") or now)
        ticket_id = self.lookups.outbound_ticket(
            [sender], received, received - REPEAT_LOOKBACK_SECONDS)
        if ticket_id is None:
            return                   # Datenbank weg - gleich noch einmal
        known = (self.lookups.inbound_mails_of_ticket(ticket_id, sender)
                 if ticket_id else [])
        if known is None:
            return
        if not matches_reference(
                message.get("subject"), message.get("text"),
                [(row.get("subject"), row.get("text")) for row in known],
                self.settings.similarity_percent):
            self._handled.add(message.get("id"))
            return
        if self._delete(message, sender, REPEAT_REASON):
            LOG.info("Auto-Antwort von %s (\"%s\") gelöscht - dieselbe "
                     "hängt schon an Ticket %d.", sender,
                     message.get("subject"), ticket_id)

    def _prevent(self, message, sender):
        """Löscht eine Auto-Antwort auf eine Eingangsbestätigung, bevor
        daraus ein Ticket wird - außer der Absender ist ausgenommen. Die
        Abwesenheitsnotiz auf die Mail einer Kollegin bleibt: Die trägt
        eine andere Message-ID."""
        if self._ignored(sender):
            self._handled.add(message.get("id"))
            return
        if self._delete(message, sender, PREVENT_REASON):
            LOG.info("Auto-Antwort von %s (\"%s\") vorbeugend gelöscht - "
                     "sie galt einer Mail von TANSS.", sender,
                     message.get("subject"))

    def _delete(self, message, sender, reason):
        """Löscht eine Mail im Postfach. True, wenn sie gelöscht wurde;
        False im Probelauf oder wenn sie schon weg war; None, wenn Graph
        sich weigerte (dann versucht es der nächste Durchlauf wieder)."""
        from .graph import GraphError
        if self.cfg.dry_run:
            self._handled.add(message.get("id"))
            LOG.info("[dry-run] Mail \"%s\" von %s würde gelöscht (%s).",
                     message.get("subject"), sender, reason)
            return False
        try:
            self.graph.delete_message(message.get("id"))
        except GraphError as error:
            if error.status == 404:
                # Schon weg (von Hand gelöscht oder von TANSS abgeholt und
                # entfernt) - nichts mehr zu tun.
                self._handled.add(message.get("id"))
                return False
            # Nicht als erledigt merken - der nächste Durchlauf versucht
            # es wieder, solange TANSS die Mail nicht geholt hat.
            # Gewarnt wird je Mail einmal: Am 15.12.2026 standen 566
            # gleiche Zeilen im Journal.
            if message.get("id") not in self._refused:
                self._refused.add(message.get("id"))
                LOG.warning("Mail \"%s\" von %s ließ sich nicht löschen: %s",
                            message.get("subject"), sender, error)
            return None
        self._handled.add(message.get("id"))
        return True

    def _catch(self, watch, message, reason, now):
        deleted = self._delete(message, watch.sender, reason)
        if deleted is None:
            watch.refused = True
        if not deleted:
            return
        with self._lock:
            watch.caught.append({"received": message.get("received") or now,
                                 "subject": message.get("subject") or ""})
            watch.refused = False
            if is_auto_reply(message.get("headers")):
                watch.silent = False
            if reference_kind(message.get("headers"), self.message_domain,
                              message.get("message_id")) == TO_CONFIRMATION:
                watch.proven = True
            watch.expires = max(watch.expires, now + watch.seconds)
        LOG.info("Mailschleife %s: Mail \"%s\" abgefangen und gelöscht "
                 "(%s).", watch.sender, message.get("subject"), reason)
        with self._lock:
            self._report(watch)

    def expire(self):
        """Beendet abgelaufene Wachen."""
        with self._lock:
            self._end_watches(self.clock())
            if not self.watches and not self.preventing:
                self._handled.clear()
            if not self.watches:
                self._refused.clear()

    def _end_watches(self, now):
        """Beendet die Wachen, die bis now liefen; Aufrufer hält das
        Lock."""
        ended = []
        for sender in [sender for sender, watch in self.watches.items()
                       if watch.expires <= now]:
            watch = self.watches.pop(sender)
            if watch not in ended:      # mehrere Adressen, eine Wache
                ended.append(watch)
        for watch in ended:
            LOG.info("Mailschleifen-Wache für %s beendet (%d Mails "
                     "abgefangen, %d Tickets).",
                     ", ".join(watch.senders) or watch.sender,
                     len(watch.caught), len(watch.tickets))
            self._remember(watch)

    # -- Nacharbeit in TANSS (läuft im Worker)

    def _report(self, watch):
        """Reiht die Nacharbeit ein, sobald die Schleife bestätigt ist.

        Aufrufer hält das Lock. Übergeben wird nur, was seit der letzten
        Meldung dazukam. Wartet die letzte Meldung noch auf den Worker,
        kommt es dort hinzu - sonst stünden drei Kommentare statt einem im
        Ticket (#261188 am 22.12.2026).
        """
        if not watch.confirmed:
            return
        tickets = [ticket_id for ticket_id in watch.tickets
                   if ticket_id not in watch.reported_tickets]
        caught = watch.caught[watch.reported_caught:]
        if not tickets and not caught:
            return
        watch.reported_tickets.update(tickets)
        self._loop_tickets.update(tickets)
        watch.reported_caught = len(watch.caught)
        if watch.job is not None:
            watch.job["tickets"].extend(tickets)
            watch.job["caught"].extend(caught)
            return
        watch.job = {"watch": watch, "tickets": tickets,
                     "caught": list(caught)}
        self.enqueue(self.write_up, watch.job)

    def write_up(self, job):
        """Führt Schleifentickets zusammen und vermerkt die Schleife.

        Mit collect bleibt im Originalticket eine automatische Antwort,
        alle weiteren Schleifentickets wandern ins Sammelticket der
        Schleife.
        """
        watch = job["watch"]
        with self._lock:
            if watch.job is job:
                watch.job = None        # ab jetzt beginnt eine neue Meldung
        decided = bool(watch.original_id)
        original, earlier = self.find_original(watch)
        watch.original_id = original
        if not decided and watch.resume_id and original == watch.resume_id:
            LOG.info("Mailschleife %s: setzt die Schleife mit Originalticket "
                     "%d fort (zuletzt %s).", watch.sender, original,
                     time.strftime("%d.%m. %H:%M",
                                   time.localtime(watch.resume_seen)))
        self._remember(watch)
        with self._lock:
            self._loop_tickets.update([original, *earlier])
        pending = []
        for ticket_id in list(earlier) + list(job.get("tickets") or []):
            if ticket_id != original and ticket_id not in pending \
                    and ticket_id not in watch.gone:
                pending.append(ticket_id)
        if not self.settings.merge:
            pending = []
        collect = watch.collect_id
        promoted = False            # in diesem Lauf entstand das Sammelticket
        merged, collected = [], []
        for ticket_id in pending:
            if ticket_id == collect:
                continue
            target = original
            if (self.settings.collect
                    and ticket_id not in watch.first_replies
                    and self._keeps_reply(watch, original)):
                # Erst jetzt entsteht das Sammelticket: Geht nur ein
                # Ticket ins Originalticket, braucht es keins.
                if not collect:
                    collect = self._collection(watch, original, ticket_id)
                    promoted = bool(collect)
                    if collect == ticket_id:
                        continue    # es ist jetzt selbst das Sammelticket
                if collect:
                    target = collect
            if self.cfg.dry_run:
                LOG.info("[dry-run] Mailschleife %s: Ticket %d würde in #%d "
                         "zusammengeführt.", watch.sender, ticket_id, target)
                if target == original:
                    watch.kept = True
                continue
            try:
                self.client.merge_tickets(ticket_id, target)
            except TanssApiError as error:
                LOG.warning("Mailschleife %s: Ticket %d ließ sich nicht in "
                            "#%d zusammenführen: %s", watch.sender,
                            ticket_id, target, error)
                if watch.resume_id and original == watch.resume_id \
                        and not merged and not collected:
                    # Das alte Original- oder Sammelticket nimmt nichts an
                    # (etwa weil es gelöscht ist): neu suchen, als gäbe es
                    # keine frühere Schleife.
                    self._abandon_resume(watch)
                    return self.write_up(job)
                continue
            if target == original:
                merged.append(ticket_id)
                watch.kept = True
            else:
                collected.append(ticket_id)
        if collected:
            self._remember(watch)
        caught = job.get("caught") or []
        if not merged and not collected and not caught and not promoted:
            return
        separate = collect if collect and collect != original else 0
        if separate:
            LOG.info("Mailschleife %s: Originalticket %d, Sammelticket %d - "
                     "%d Tickets zusammengeführt (%d davon ins "
                     "Sammelticket), %d Mails abgefangen.", watch.sender,
                     original, separate, len(merged) + len(collected),
                     len(collected), len(caught))
        else:
            LOG.info("Mailschleife %s: Originalticket %d - %d Tickets "
                     "zusammengeführt, %d Mails abgefangen.", watch.sender,
                     original, len(merged), len(caught))
        not_stopped = not self.intercepting or watch.refused
        if watch.noticed and not caught and (not separate or watch.pointed):
            # Läuft die Schleife weiter, wäre ein Kommentar je weiterem
            # Ticket nur Lärm - das Journal genügt. Nur der Verweis aufs
            # Sammelticket kommt noch ins Originalticket.
            return
        resumed = (watch.resume_seen
                   if watch.resume_id and original == watch.resume_id else 0)
        title, body = build_notice(", ".join(watch.senders) or watch.sender,
                                   merged, caught, not_stopped=not_stopped,
                                   resumed=resumed, refused=watch.refused_id,
                                   collected=collected, collect_id=separate)
        # Im Originalticket steht der Hinweis, bis er das Sammelticket
        # nennt; jeder weitere steht im Sammelticket - sonst füllte er das
        # Ticket des Kunden doch wieder.
        target = separate if separate and watch.pointed else original
        if self.cfg.dry_run:
            LOG.info("[dry-run] Kommentar an Ticket %d:\n%s\n%s", target,
                     title, body)
            return
        self.client.post_comment(target, title, body, internal=True)
        watch.noticed = True
        if separate:
            watch.pointed = True

    # -- Sammelticket

    def is_collection(self, ticket_id):
        """Ist das Ticket das Sammelticket einer Schleife?"""
        return is_collection_ticket(self.state, ticket_id)

    def _keeps_reply(self, watch, original):
        """Hängt im Originalticket schon eine automatische Antwort der
        Schleife? Dann gehören die weiteren ins Sammelticket."""
        if watch.kept or watch.gone or original in watch.tickets:
            return True
        if watch.resume_collect and original == watch.resume_id:
            # Fortsetzung: Die erste Antwort blieb beim letzten Mal dort.
            return True
        for sender in watch.senders or [watch.sender]:
            known = self.lookups.inbound_mails_of_ticket(original, sender)
            if matches_reference_any(known, watch.references,
                                     self.settings.similarity_percent):
                watch.kept = True
                return True
        return False

    def _collection(self, watch, original, candidate):
        """Das Sammelticket der Schleife; beim ersten Bedarf entsteht es.

        Angelegt wird nichts: Ein Ticket, das die Schleife ohnehin erzeugt
        hat, wird zum Sammelticket - das Originalticket, wenn es selbst
        nur eine automatische Antwort ist (niemand hat sie ausgelöst, den
        wir kennen), sonst candidate, das Schleifenticket, das gerade
        zusammenzuführen wäre. 0, wenn sich keins dazu machen lässt - dann
        geht candidate ins Originalticket.
        """
        if watch.collect_id:
            return watch.collect_id
        sender = ", ".join(watch.senders) or watch.sender
        if watch.resume_collect and original == watch.resume_id:
            collect = watch.resume_collect
        elif (self._is_loop_mail(
                watch, self.lookups.fetch_origin_mail(original) or {})
              and self._promote(sender, original, 0)):
            collect = original
        elif self._promote(sender, candidate, original):
            collect = candidate
        else:
            return 0
        watch.collect_id = collect
        if not self.cfg.dry_run:
            self.state.mark_done("%s%d" % (COLLECT_PREFIX, collect), collect,
                                 sender)
        with self._lock:
            self._loop_tickets.add(collect)
        return collect

    def _collect_tag_label(self):
        return (self.settings.collect_tag_name
                or "#%d" % int(self.settings.collect_tag_id or 0))

    def _promote(self, sender, ticket_id, original):
        """Macht ein Schleifenticket zum Sammelticket: Betreff, Beschreibung
        und Tag - Status und Zuweisung bleiben, eine Leistung gibt es nicht.

        False, wenn es nicht taugt: nicht lesbar oder schon erledigt (ein
        erledigtes lässt TANSS nicht ändern - CANT_CHANGE_CLOSED_TICKETS -,
        und offen wäre es auch nicht). Scheitert erst das Kennzeichnen,
        bleibt es trotzdem das Sammelticket.
        """
        try:
            ticket = self.client.get_ticket(ticket_id)
        except TanssApiError as error:
            LOG.warning("Mailschleife %s: Ticket %d nicht lesbar - wird "
                        "nicht zum Sammelticket: %s", sender, ticket_id,
                        error)
            return False
        if ticket.get("statusId") == STATUS_DONE:
            return False
        if self.cfg.dry_run:
            LOG.info("[dry-run] Mailschleife %s: Ticket %d würde zum "
                     "Sammelticket (Betreff, Beschreibung, Tag %s).", sender,
                     ticket_id, self._collect_tag_label())
            return True
        title, content = build_collection(sender, original)
        reply = (ticket.get("content") or "").strip()
        if reply:
            content += "\n\n%s\n%s" % (COLLECT_REPLY_HEADING, reply)
        # Wie die Mail-Triage: das ganze Ticket zurückschreiben.
        update = dict(ticket)
        update["title"] = title
        update["content"] = content
        if not update.get("companyId"):
            update["companyId"] = int(
                self.settings.collect_fallback_company_id)
        try:
            apply_ticket_update(self.client, ticket_id, update)
            tag_id = int(self.settings.collect_tag_id or 0)
            if tag_id and tag_id not in {
                    entry.get("tagId") or entry.get("id") for entry in
                    self.client.get_ticket_tags(ticket_id) or []}:
                self.client.add_ticket_tag(ticket_id, tag_id)
        except TanssApiError as error:
            LOG.warning("Mailschleife %s: Ticket %d ließ sich nicht als "
                        "Sammelticket kennzeichnen: %s", sender, ticket_id,
                        error)
            return True
        LOG.info("Mailschleife %s: Ticket %d ist jetzt das Sammelticket "
                 "(Tag %s) - akuter Handlungsbedarf.", sender, ticket_id,
                 self._collect_tag_label())
        return True

    def find_original(self, watch):
        """Das Ticket, mit dem die Schleife begann.

        Von der ersten Schleifenmail aus rückwärts: ihr In-Reply-To führt
        - wenn die Mail in der Datenbank steht - zum Ticket, auf das sie
        antwortete; sonst das Ticket, aus dem TANSS kurz zuvor an eine der
        Adressen geschrieben hat (Antwort einer Kollegin, auf die der
        Autoresponder ansprang); sonst das Ticket, das derselbe Absender
        kurz zuvor ausgelöst hat. Ist auch das aus einer Schleifenmail
        entstanden (die Wache kam erst später dazu), geht es von dort
        weiter zurück. Liefert (Originalticket, weitere Schleifentickets
        davor). Nicht auflösbar: das Originalticket der Schleife, die diese
        Wache fortsetzt (resume_hours) - sonst das älteste bekannte
        Schleifenticket. Ein auflösbares Ticket geht der Fortsetzung vor:
        hat jemand dem Absender inzwischen geschrieben, ist es eine neue
        Schleife.
        """
        if watch.original_id:
            return watch.original_id, []
        current = watch.first
        current_id = current.get("ticket_id")
        earlier = []                # Schleifentickets vor Beginn der Wache
        visited = set(watch.tickets)
        for step in range(MAX_CHAIN):
            parent_id = self._parent_ticket(watch, current, current_id, step)
            if not parent_id or parent_id in visited:
                break
            visited.add(parent_id)
            mail = self.lookups.fetch_origin_mail(parent_id)
            if not mail or not self._is_loop_mail(watch, mail):
                return parent_id, earlier
            # Auch das Elternticket ist ein Schleifenticket.
            earlier.append(parent_id)
            current, current_id = mail, parent_id
        if watch.resume_id:
            return watch.resume_id, earlier
        if earlier:
            return earlier[-1], earlier[:-1]
        return watch.first.get("ticket_id"), []

    def _parent_ticket(self, watch, mail, ticket_id, step=0):
        """Ticket, auf dessen Mail diese Schleifenmail antwortete; 0 = keins."""
        created = int(watch.first.get("created") or self.clock())
        reference = in_reply_to(mail.get("headers"))
        if reference:
            parent = self.lookups.ticket_by_message_id(
                reference,
                created - int(self.settings.lookup_hours) * 3600)
            if parent and parent != ticket_id:
                return parent
        if step == 0:
            # Die Versandzeit ist nur für die erste Schleifenmail bekannt
            # (Anlage ihres Tickets); weiter zurück trägt die Kette über
            # In-Reply-To und die Tickets des Absenders.
            parent = self.lookups.outbound_ticket(
                list(watch.senders) or [watch.sender], created,
                created - PREVIOUS_TICKET_SECONDS)
            if parent and parent != ticket_id:
                return parent
        # Je Schritt zurück ein Zeitfenster weiter.
        parent = self.lookups.previous_ticket_of_sender(
            watch.sender, ticket_id,
            created - PREVIOUS_TICKET_SECONDS * (step + 1))
        return parent or 0

    def _is_loop_mail(self, watch, mail):
        if ((mail.get("sender") or "").strip().lower()
                not in (watch.senders or [watch.sender])):
            return False
        if is_generated(mail.get("headers")):
            return False
        return (is_auto_reply(mail.get("headers"))
                or matches_reference(mail.get("subject"), mail.get("text"),
                                     watch.references,
                                     self.settings.similarity_percent))
