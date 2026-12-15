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
              desselben Absenders - und führt die Schleifentickets ins
              Originalticket zusammen, dort steht ein Hinweis-Kommentar.
              Dafür genügt die Datenbank.
              Mit intercept (und Microsoft Graph) pollt sie außerdem das
              Postfach, solange eine Wache läuft (poll_interval_seconds,
              höchstens halb so lang wie der minütliche Abruf von TANSS),
              und löscht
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
Letzte Änderung: 2026-12-14
"""

import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .similarity import is_similar, sender_matches, subjects_match
from .system_mails import auto_submitted, is_auto_reply, is_system_sender
from .tanss_client import TanssApiError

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

NOTICE_TITLE = "Mailschleife erkannt"
NOTICE_NOT_STOPPED = (
    "Ohne Postfach-Zugriff fängt TANSS-Triage keine Mails ab - die "
    "Schleife läuft weiter, bis der Autoresponder schweigt. Weitere "
    "Schleifentickets werden hier zusammengeführt.")
SKIP_REASON = "Auto-Antwort (Sache der Schleifen-Wache)"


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

    @property
    def confirmed(self):
        """Mehr als eine Schleifenmail gesehen - es ist wirklich eine."""
        return bool(self.caught) or len(self.tickets) >= 2


def in_reply_to(headers):
    return ((headers or {}).get("in-reply-to") or "").strip()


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


def belongs_to_loop(message, watch, percent):
    """Warum eine Postfach-Mail zur Schleife gehört - oder "".

    Verschoben werden nur automatische Antworten. Die erkennt man an den
    Metainformationen (Auto-Submitted: auto-replied, X-Autoreply,
    X-Autorespond, Precedence: auto_reply) oder - bei Autorespondern, die
    keine setzen - daran, dass Betreff und Text einer Schleifenmail
    gleichen. Selbst erzeugte Meldungen (auto-generated) sind keine
    Antworten und bleiben. Worauf die Mail antwortet (In-Reply-To),
    entscheidet nichts: auch ein Mensch antwortet auf eine Ticket-Mail.
    """
    if is_generated(message.get("headers")):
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
    auto-generated) auf eine Mail von TANSS (In-Reply-To aus domain) ohne
    Ticketnummer im Betreff: TANSS legte daraus ein neues Ticket an und
    bestätigte es - der Beginn einer Schleife. Ob jemand aus TANSS dem
    Absender vorher geschrieben hat, prüft der Aufrufer.
    """
    headers = message.get("headers")
    if not domain or is_generated(headers) or not is_auto_reply(headers):
        return ""
    if ("@%s>" % domain.lower()) not in in_reply_to(headers).lower():
        return ""
    if TICKET_NUMBER.search(message.get("subject") or ""):
        return ""
    return PREVENT_REASON


def build_notice(sender, merged, caught, not_stopped=False, resumed=0,
                 refused=0):
    """Titel und Text des Hinweis-Kommentars im Originalticket.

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
    if not_stopped:
        lines.append("")
        lines.append(NOTICE_NOT_STOPPED)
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
        next_detect = 0.0
        while not stop_event.is_set():
            try:
                if self.clock() >= next_detect:
                    self.detect()
                    next_detect = (self.clock()
                                   + self.settings.detect_interval_seconds)
                if self.intercepting and (self.watches or self.preventing):
                    self.poll_mailbox()
                self.expire()
            except Exception:
                LOG.exception("Mailschleifen-Wache: Durchlauf "
                              "fehlgeschlagen - nächster Versuch folgt.")
            stop_event.wait(self._pause())
        LOG.info("Mailschleifen-Wache beendet.")

    def _pause(self):
        """Wartezeit bis zum nächsten Durchlauf."""
        if not self.intercepting:
            return self.settings.detect_interval_seconds
        if self.watches or self.preventing:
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
        with self._lock:
            if ticket_id in self._loop_tickets:
                return "Schleife"
            if any(ticket_id in watch.tickets
                   for watch in self.watches.values()):
                return "beobachtet"
        return ""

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
        now = self.clock()
        percent = self.settings.similarity_percent
        with self._lock:
            watch = self.watches.get(sender)
            if watch is None and is_auto_reply(row.get("headers")):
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
                if (is_auto_reply(row.get("headers"))
                        or matches_reference(row.get("subject"),
                                             row.get("text"),
                                             watch.references, percent)):
                    self._add_ticket(watch, row)
                    watch.expires = now + self._watch_seconds()
                    LOG.info("Mailschleife %s: weiteres Ticket %d von %s.",
                             watch.sender, row.get("ticket_id"), sender)
                    self._report(watch)
                return

            recent = [entry for entry in self._recent.get(sender, [])
                      if now - entry[0] <= self._watch_seconds()]
            if is_auto_reply(row.get("headers")):
                watch = self._start_watch(sender, [row], now)
                LOG.info("Mailschleifen-Wache für %s: automatische Antwort "
                         "hat Ticket %d erzeugt - beobachte %d Minuten.",
                         sender, row.get("ticket_id"),
                         self.settings.watch_minutes)
            else:
                # Autoresponder ohne Header: erst die Wiederholung verrät
                # ihn.
                # Dieselbe Mail ein zweites Mal (gleiche Message-ID, etwa
                # an zwei Adressen zugestellt) ist keine Wiederholung.
                message_id = (row.get("headers") or {}).get("message-id")
                similar = [entry[1] for entry in recent
                           if not (message_id and message_id == (
                               entry[1].get("headers") or {}).get(
                                   "message-id"))
                           and matches_reference(
                               row.get("subject"), row.get("text"),
                               [(entry[1].get("subject"),
                                 entry[1].get("text"))], percent)]
                if similar:
                    watch = self._start_watch(sender, similar + [row], now)
                    LOG.info("Mailschleifen-Wache für %s: zweite "
                             "gleichartige Mail hat Ticket %d erzeugt - "
                             "beobachte %d Minuten.", sender,
                             row.get("ticket_id"),
                             self.settings.watch_minutes)
                    self._report(watch)
            recent.append((now, row))
            self._recent[sender] = recent[-5:]
            self._prune_recent(now)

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
            expires=now + self._watch_seconds(), first=first)
        for row in rows:
            self._add_ticket(watch, row)
        # Ob die Wache die frühere Schleife wirklich fortsetzt, zeigt erst
        # find_original - gemeldet wird es darum in write_up.
        watch.resume_id, watch.resume_seen = self._remembered(sender, now)
        self.watches[sender] = watch
        return watch

    def _remembered(self, sender, now):
        """(Originalticket, Zeitpunkt) der letzten Schleife dieses
        Absenders, wenn sie höchstens resume_hours zurückliegt; sonst
        (0, 0)."""
        hours = int(self.settings.resume_hours or 0)
        if hours <= 0:
            return 0, 0
        try:
            ticket_id, seen = self.state.detail(
                REMEMBER_PREFIX + sender).split()
            ticket_id, seen = int(ticket_id), float(seen)
        except ValueError:          # kein oder kaputter Vermerk
            return 0, 0
        if not ticket_id or now - seen > hours * 3600:
            return 0, 0
        return ticket_id, seen

    def _abandon_resume(self, watch):
        """Gibt die Fortsetzung auf: Das alte Originalticket nahm kein
        Schleifenticket an. Auch der Vermerk fällt weg - die nächste Wache
        soll es nicht wieder versuchen."""
        LOG.info("Mailschleife %s: #%d nimmt nichts an - suche ein neues "
                 "Originalticket.", watch.sender, watch.resume_id)
        watch.refused_id = watch.resume_id
        watch.resume_id = 0
        watch.resume_seen = 0
        watch.original_id = 0
        if not self.cfg.dry_run:
            for sender in watch.senders or [watch.sender]:
                self.state.forget(REMEMBER_PREFIX + sender)

    def _remember(self, watch):
        """Merkt das Originalticket der Wache für alle ihre Adressen."""
        if not watch.original_id or self.cfg.dry_run:
            return
        detail = "%d %d" % (watch.original_id, int(self.clock()))
        for sender in watch.senders or [watch.sender]:
            self.state.mark_done(REMEMBER_PREFIX + sender, watch.original_id,
                                 detail)

    @staticmethod
    def _add_ticket(watch, row):
        ticket_id = row.get("ticket_id")
        if ticket_id and ticket_id not in watch.tickets:
            watch.tickets.append(ticket_id)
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
                        or prevent_reason(message, domain))]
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
            if message.get("message_id") in known:
                # Hat TANSS schon - daraus ist längst ein Ticket geworden.
                self._handled.add(message.get("id"))
                continue
            watch = watches.get(sender)
            if watch is not None and not (
                    message.get("received")
                    and message["received"] < watch.since):
                reason = belongs_to_loop(message, watch,
                                         self.settings.similarity_percent)
                if reason:
                    self._catch(watch, message, reason, now)
                    continue
                LOG.info("Mailschleife %s: Mail \"%s\" gehört nicht zur "
                         "Schleife - bleibt im Postfach.", watch.sender,
                         message.get("subject"))
            if prevent_reason(message, domain):
                self._prevent(message, sender, now)
                continue
            self._handled.add(message.get("id"))

    def _prevent(self, message, sender, now):
        """Löscht eine Auto-Antwort auf eine TANSS-Mail, bevor daraus ein
        Ticket wird - außer der Absender ist ausgenommen oder jemand aus
        TANSS hat ihm kurz vorher geschrieben: Die Abwesenheitsnotiz soll
        die Kollegin sehen (wird daraus eine Schleife, greift die Wache)."""
        if self._ignored(sender):
            self._handled.add(message.get("id"))
            return
        received = int(message.get("received") or now)
        ticket_id = self.lookups.outbound_ticket(
            [sender], received, received - PREVIOUS_TICKET_SECONDS)
        if ticket_id is None:
            return                   # Datenbank weg - gleich noch einmal
        if ticket_id:
            self._handled.add(message.get("id"))
            LOG.info("Auto-Antwort von %s (\"%s\") bleibt: aus Ticket %d "
                     "wurde ihm kurz vorher geschrieben.", sender,
                     message.get("subject"), ticket_id)
            return
        if self._delete(message, sender, PREVENT_REASON):
            LOG.info("Auto-Antwort von %s (\"%s\") vorbeugend gelöscht - "
                     "sie galt einer Mail von TANSS.", sender,
                     message.get("subject"))

    def _delete(self, message, sender, reason):
        """Löscht eine Mail im Postfach. True, wenn sie gelöscht wurde;
        False im Probelauf, wenn sie schon weg war oder Graph sich
        weigerte (dann versucht es der nächste Durchlauf wieder)."""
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
            LOG.warning("Mail \"%s\" von %s ließ sich nicht löschen: %s",
                        message.get("subject"), sender, error)
            return False
        self._handled.add(message.get("id"))
        return True

    def _catch(self, watch, message, reason, now):
        if not self._delete(message, watch.sender, reason):
            return
        with self._lock:
            watch.caught.append({"received": message.get("received") or now,
                                 "subject": message.get("subject") or ""})
            watch.expires = now + self._watch_seconds()
        LOG.info("Mailschleife %s: Mail \"%s\" abgefangen und gelöscht "
                 "(%s).", watch.sender, message.get("subject"), reason)
        with self._lock:
            self._report(watch)

    def expire(self):
        """Beendet abgelaufene Wachen."""
        now = self.clock()
        with self._lock:
            ended = []
            for sender in [sender for sender, watch in self.watches.items()
                           if watch.expires <= now]:
                watch = self.watches.pop(sender)
                if watch not in ended:  # mehrere Adressen, eine Wache
                    ended.append(watch)
            for watch in ended:
                LOG.info("Mailschleifen-Wache für %s beendet (%d Mails "
                         "abgefangen, %d Tickets).",
                         ", ".join(watch.senders) or watch.sender,
                         len(watch.caught), len(watch.tickets))
                self._remember(watch)
            if not self.watches and not self.preventing:
                self._handled.clear()

    # -- Nacharbeit in TANSS (läuft im Worker)

    def _report(self, watch):
        """Reiht die Nacharbeit ein, sobald die Schleife bestätigt ist.

        Aufrufer hält das Lock. Übergeben wird nur, was seit der letzten
        Meldung dazukam.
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
        self.enqueue(self.write_up, {"watch": watch, "tickets": tickets,
                                     "caught": caught})

    def write_up(self, job):
        """Führt Schleifentickets zusammen und vermerkt die Schleife."""
        watch = job["watch"]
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
        merged = []
        for ticket_id in list(earlier) + list(job.get("tickets") or []):
            if ticket_id == original or ticket_id in merged:
                continue
            if not self.settings.merge:
                continue
            if self.cfg.dry_run:
                LOG.info("[dry-run] Mailschleife %s: Ticket %d würde in "
                         "#%d zusammengeführt.", watch.sender, ticket_id,
                         original)
                continue
            try:
                self.client.merge_tickets(ticket_id, original)
            except TanssApiError as error:
                LOG.warning("Mailschleife %s: Ticket %d ließ sich nicht in "
                            "#%d zusammenführen: %s", watch.sender,
                            ticket_id, original, error)
                if watch.resume_id and original == watch.resume_id \
                        and not merged:
                    # Das alte Originalticket nimmt nichts an (etwa weil
                    # es geschlossen ist): neu suchen, als gäbe es keine
                    # frühere Schleife.
                    self._abandon_resume(watch)
                    return self.write_up(job)
                continue
            merged.append(ticket_id)
        caught = job.get("caught") or []
        if not merged and not caught:
            return
        LOG.info("Mailschleife %s: Originalticket %d - %d Tickets "
                 "zusammengeführt, %d Mails abgefangen.", watch.sender,
                 original, len(merged), len(caught))
        not_stopped = not self.intercepting
        if not_stopped and watch.noticed:
            # Ohne Postfach läuft die Schleife weiter; ein Kommentar je
            # weiterem Ticket wäre nur Lärm - das Journal genügt.
            return
        resumed = (watch.resume_seen
                   if watch.resume_id and original == watch.resume_id else 0)
        title, body = build_notice(", ".join(watch.senders) or watch.sender,
                                   merged, caught, not_stopped=not_stopped,
                                   resumed=resumed, refused=watch.refused_id)
        if self.cfg.dry_run:
            LOG.info("[dry-run] Kommentar an Ticket %d:\n%s\n%s", original,
                     title, body)
            return
        self.client.post_comment(original, title, body, internal=True)
        watch.noticed = True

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
