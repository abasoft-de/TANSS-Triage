"""
Usage: from tanss_triage.config import load_config

Autor: SO, (c) abasoft GmbH 2026-09-10
Datei: config.py
Beschreibung: Konfiguration von TANSS-Triage. Secrets kommen aus der .env
              (bzw. der Umgebung), das Verhalten aus config.toml. Beide Dateien
              werden relativ zum Projektstamm gesucht, damit ein systemd-Dienst
              und ein manueller Aufruf dieselben Werte sehen. check() liefert
              Klartextfehler statt Ausnahmen beim Laden.
Letzte Änderung: 2026-12-28
"""

import os
import re
from dataclasses import dataclass, field

try:
    import tomllib
except ModuleNotFoundError:                        # Python < 3.11
    import tomli as tomllib

from dotenv import load_dotenv

# Der Projektstamm kommt aus dem Paket selbst (TANSS_TRIAGE_HOME, Quellbaum
# oder Arbeitsverzeichnis) - NICHT relativ zu dieser Datei rechnen: nach
# "pip install ." liegt sie in site-packages und zeigt ins Leere.
from . import BASE_DIR


# Protokolle für SMTP_PROTOCOL und ihr üblicher Port
SMTP_PORTS = {"TLS": 587, "SSL": 465, "RAW": 25}
MAIL_ADDRESS = re.compile(r"[^\s@<>,;\"]+@[^\s@<>,;\"]+")


@dataclass
class PollingConfig:
    interval_seconds: int = 60
    # Rückblick beim allerersten Start (noch kein Cursor gespeichert).
    initial_lookback_minutes: int = 60


@dataclass
class AudioConfig:
    extensions: list = field(default_factory=lambda: [
        "wav", "mp3", "m4a", "ogg", "opus", "flac", "aac", "wma"])


@dataclass
class WhisperConfig:
    model: str = "large-v3"
    device: str = "auto"
    compute_type: str = "int8"
    language: str = "de"
    download_root: str = ""


@dataclass
class LlmConfig:
    provider: str = ""            # "" = Automatik (anthropic bei Key, sonst none)
    model: str = "claude-sonnet-5-5"
    base_url: str = ""
    # Obergrenze, keine Vorgabe: das Denken des Modells zählt mit hinein.
    max_tokens: int = 16000
    timeout: float = 120.0
    api_key: str = ""             # kommt aus der Umgebung, nicht aus dem TOML
    # Zusätzliche Hausabkürzungen für den Betreff; sie ergänzen die
    # eingebaute Liste (triage.DEFAULT_ABBREVIATIONS), ersetzen sie nicht.
    subject_abbreviations_extra: list = field(default_factory=list)
    # Ersatzmodell, wenn Claude ablehnt (nur anthropic): "default" = von
    # Anthropic nach Ablehnungsgrund gewählt, "" = aus.
    fallbacks: str = "default"

    def resolved_provider(self):
        """Automatik auflösen: expliziter Wert gewinnt, sonst nach Key."""
        if self.provider:
            return self.provider
        return "anthropic" if self.api_key else "none"


@dataclass
class StarfaceConfig:
    sender_patterns: list = field(default_factory=lambda: [
        "starface@tele-x.abasoft-gmbh.de"])
    generic_title_pattern: str = "^Sie haben eine Sprachnachricht"
    generic_content_patterns: list = field(default_factory=lambda: [
        "WARNUNG: EXTERNE NACHRICHT", "STARFACE"])


@dataclass
class AssignmentConfig:
    enabled: bool = True
    assign_remitter: bool = True


@dataclass
class DepartmentConfig:
    # Abteilung, bei der jedes Starface-Ticket landet (mitarbeiter_abteilung.ID,
    # 8 = HLE). Gesetzt wird nur, solange das Ticket noch keiner Abteilung
    # zugewiesen ist.
    enabled: bool = True
    id: int = 8
    name: str = "HLE"               # nur fürs Log


@dataclass
class OutageConfig:
    # Praxisausfall (Server weg, Praxis kann nicht arbeiten - erkennt das
    # LLM): Fälligkeit und Deadline sofort, Betreff mit Präfix, Tag
    # (tag.id, 53 = "DRINGEND"; 0 = kein Tag).
    enabled: bool = True
    # Auch Mail-Tickets prüfen (Mail-Triage); Systemmeldungen zählen nie.
    mail_tickets: bool = True
    title_prefix: str = "PRAXISAUSFALL !! "
    tag_id: int = 53
    tag_name: str = "DRINGEND"      # nur fürs Log
    # Empfänger der Ausfall-Mail (outage_mail.py); leer = keine Mail. Das
    # SMTP-Konto steht in der .env (SmtpConfig).
    mail_recipients: list = field(default_factory=list)


@dataclass
class SmtpConfig:
    # SMTP-Konto für die Ausfall-Mail - alles aus der .env (SMTP_HOST,
    # SMTP_PORT, SMTP_PROTOCOL, SMTP_USERNAME, SMTP_PASSWORD, SMTP_FROM),
    # nichts aus der config.toml.
    host: str = ""
    port: str = ""                  # leer = üblicher Port des Protokolls
    protocol: str = "TLS"           # TLS (STARTTLS), SSL oder RAW
    username: str = ""              # leer = ohne Anmeldung
    password: str = ""
    sender: str = ""                # leer = username
    timeout: float = 20.0

    def resolved_port(self):
        """Der Port als Zahl; 0, wenn er unbrauchbar ist."""
        if not self.port:
            return SMTP_PORTS.get(self.protocol, 0)
        port = int(self.port) if re.fullmatch(r"[0-9]{1,5}",
                                              self.port) else 0
        return port if port <= 65535 else 0

    def resolved_sender(self):
        return self.sender or self.username


@dataclass
class DuplicatesConfig:
    # Duplikat-Erkennung: ein Ticket wird geprüft, sobald es erstmals bei
    # einer Kundenfirma liegt - gegen die offenen Tickets desselben Kunden.
    # Bei Verdacht: Tag (tag.id, 181 = "Prüfen! pot. Duplikat"; 0 = kein
    # Tag) und ein Kommentar mit Verweis auf das andere Ticket. Braucht ein
    # LLM; ohne ist die Erkennung aus.
    enabled: bool = True
    tag_id: int = 181
    tag_name: str = "Prüfen! pot. Duplikat"     # nur fürs Log
    # Firmen, deren Tickets nicht geprüft werden (100000 = ABASTU, die
    # eigene Firma mit Newslettern, Lieferantenmails und Internem).
    exclude_company_ids: list = field(default_factory=lambda: [100000])
    # Obergrenze der offenen Tickets, die dem LLM zum Vergleich vorliegen.
    max_candidates: int = 80
    # So viele Duplikate nennt der Kommentar höchstens.
    max_matches: int = 3
    # So viele unklare Kandidaten werden mit Beschreibung und Leistungen
    # nachgeprüft.
    max_detail_candidates: int = 5
    # Leistungen je Ticket in der Nachprüfung: bis head + tail Stück alle,
    # sonst die ersten head und die letzten tail.
    services_head: int = 3
    services_tail: int = 3
    # Absender (Teilstring), deren Mails nicht als Nachricht der Praxis
    # zählen: die eigenen Adressen - Eingangsbestätigungen und interne
    # Weiterleitungen. Starface-Mails fallen über [starface] sender_patterns
    # ohnehin weg (ihr Inhalt steckt im Transkript).
    own_senders: list = field(default_factory=lambda: ["@abasoft.de"])


@dataclass
class MailTriageConfig:
    # Tickets, die aus einer eingegangenen Mail entstehen, bekommen Betreff
    # und Beschreibung im Hotline-Stil (mail_triage.py). Braucht ein LLM.
    enabled: bool = True
    # So viele Zeichen des bereinigten Mailtexts gehen ans LLM.
    content_limit: int = 6000
    # Absender (Teilstring), deren Mails nie umgeschrieben werden - neben
    # Starface, Mails mit Auto-Submitted-Header und den Systemabsendern
    # aus [system_mails].
    exclude_senders: list = field(default_factory=lambda: [
        "mailer-daemon@", "postmaster@"])
    # Systemmeldungen (Monitoring, Backup, Hardware): nur die Beschreibung
    # wird aufbereitet - der Betreff bleibt der der Mail, an ihm erkennen
    # die Kolleg*innen die Meldung, und die Bündelung braucht ihn.
    system_mails: bool = True
    # Firmen, deren Mail-Tickets unangetastet bleiben (100000 = ABASTU).
    exclude_company_ids: list = field(default_factory=lambda: [100000])
    # Das LLM wählt die schreibende Person aus den Ansprechpartnern der
    # Firma: Melder (falls leer) und Zuweisung (falls leer oder nur die
    # Firma). Bei Formular-Mails nur, wenn das Namensfeld keinen
    # Ansprechpartner eindeutig traf ([mail_assignment]).
    assign_person: bool = True


@dataclass
class MailAssignmentConfig:
    # Mail-Tickets aus dem EVA-Formular, ohne LLM (mail_assignment.py):
    # Firma per KUBEZ ("Kubez aus System: MUSTER" -> firmen.displayID,
    # solange das Ticket keiner Firma gehört) und Person per Namensfeld
    # ("Name: Dr. Testarzt" -> Ansprechpartner der Firma).
    enabled: bool = True
    # Feldnamen, in dieser Reihenfolge gesucht. Das KUBEZ-Feld kennzeichnet
    # zugleich die Formular-Mail.
    kubez_labels: list = field(default_factory=lambda: ["Kubez aus System"])
    name_labels: list = field(default_factory=lambda: ["Name"])


@dataclass
class EmptyVoicemailConfig:
    # Sprachnachrichten ohne Inhalt, die kürzer als max_seconds sind,
    # werden mit einer Leistung geschlossen (aufgelegt, nur Piepton).
    enabled: bool = True
    max_seconds: int = 10
    # leistungen_typ.ID (55 = "01 EVA Anwenderfragen") und Dauer in Minuten.
    support_type_id: int = 55
    duration_minutes: int = 0
    # abrechnungstyp.ID - TANSS verlangt ihn (1 = "Arbeitszeit (Mo-Fr
    # 8.00-20.00)", so buchen es die Kolleg*innen von Hand).
    accounting_type_id: int = 1
    # Leistung als intern kennzeichnen.
    internal: bool = True
    # Text der Leistung; %d wird durch die Audiodauer in Sekunden ersetzt.
    text: str = ("Sprachnachricht ohne Inhalt (%d s) - automatisch "
                 "geschlossen.")
    # bug_status.ID zum Schließen und die Status, aus denen heraus
    # geschlossen werden darf (1 = neu, 2 = gesichtet).
    done_status_id: int = 1000
    open_status_ids: list = field(default_factory=lambda: [1, 2])
    # Firma für Ticket und Leistung, wenn der Anrufer nicht zuzuordnen war
    # (100000 = ABASTU, so buchen es die Kolleg*innen von Hand).
    fallback_company_id: int = 100000
    # Das geschlossene Ticket dem Benutzer des Programms (dem API-Konto)
    # zuweisen, solange es niemandem zugewiesen ist - sonst taucht es bei
    # keinem Mitarbeiter auf.
    assign_to_self: bool = True


@dataclass
class AutoReplyConfig:
    # Automatische Antworten, die an Menschen gerichtet sind (Praxis-Info
    # für Patienten, Abwesenheitsnotiz) und ein eigenes Ticket erzeugt
    # haben, werden mit einer Leistung geschlossen und dem Programm
    # zugewiesen. Meldungen von Geräten und Programmen (Backup, Sensoren)
    # und Unzustellbarkeitsmeldungen bleiben offen.
    enabled: bool = True
    # Erst nach dieser Wartezeit - die Schleifen-Wache geht vor (sie
    # beobachtet 10 Minuten, [mail_loop] watch_minutes). Gehört das Ticket
    # dann zu einer Schleife oder wurde es zusammengeführt, bleibt es.
    delay_minutes: int = 15
    # Antwortet die Auto-Antwort auf eine Mail, die jemand aus einem
    # Ticket geschrieben hat (bis origin_minutes vor ihr), wird ihr Ticket
    # sofort in dieses Ticket zusammengeführt statt geschlossen: Die
    # Abwesenheitsnotiz steht dann dort, wo geschrieben wurde. Status und
    # Zuweisung des Zieltickets bleiben, auch ein erledigtes bleibt
    # erledigt. Gelingt das nicht, wird wie bisher geschlossen.
    merge_into_origin: bool = True
    origin_minutes: int = 15
    # leistungen_typ.ID (55 = "01 EVA Anwenderfragen"), Dauer in Minuten,
    # abrechnungstyp.ID (1 = Arbeitszeit) - wie bei leeren
    # Sprachnachrichten.
    support_type_id: int = 55
    duration_minutes: int = 0
    accounting_type_id: int = 1
    internal: bool = True
    text: str = "Automatische Rückantwort - automatisch geschlossen."
    done_status_id: int = 1000
    open_status_ids: list = field(default_factory=lambda: [1, 2])
    # Firma für Ticket und Leistung, wenn das Ticket keiner gehört.
    fallback_company_id: int = 100000
    assign_to_self: bool = True


@dataclass
class SystemMailsConfig:
    # Gleichartige Systemmails (Monitoring, Backup, Gerätemeldungen) werden
    # ins schon offene Ticket derselben Art zusammengeführt
    # (system_mails.py). Läuft ohne LLM.
    enabled: bool = True
    # Betreff und Text müssen - Zeitstempel und Zähler ausgeblendet - so
    # gleich sein.
    similarity_percent: int = 90
    # Ist der Betreff derselbe, genügt für den Text diese Schwelle
    # (Statusreports mit wechselnden Einzelheiten). 0 = keine Lockerung.
    same_subject_percent: int = 75
    # Nur offene Tickets, die höchstens so alt sind, zählen als Ziel.
    max_age_days: int = 30
    # Absender (Teilstring) von Systemmails; exclude_senders nimmt davon
    # wieder aus (Supportformular, Starface).
    senders: list = field(default_factory=lambda: [
        "@tele-x.abasoft-gmbh.de", "noreply", "no-reply",
        "quarantine@messaging.microsoft.com"])
    exclude_senders: list = field(default_factory=lambda: [
        "kunde@tele-x.abasoft-gmbh.de", "starface@tele-x.abasoft-gmbh.de"])


@dataclass
class GraphConfig:
    # Microsoft Graph für die Schleifen-Wache: Anmeldung als Anwendung -
    # mit Client-Secret (nur aus der .env: GRAPH_CLIENT_SECRET) oder, ohne
    # Secret, mit Zertifikat. Die PEM-Dateien liegen relativ zum
    # Projektstamm; der private Schlüssel gehört nur dem Dienstkonto.
    tenant_id: str = ""
    client_id: str = ""
    client_secret: str = ""
    private_key_file: str = "graph-key.pem"
    certificate_file: str = "graph-cert.pem"
    mailbox: str = "tanss@abasoft.de"
    timeout: float = 20.0


@dataclass
class MailLoopConfig:
    # Mailschleifen (TANSS-Bestätigung <-> Autoresponder des Kunden,
    # mail_loop.py): erkennen und die Schleifentickets ins Originalticket
    # zusammenführen - das geht allein über die TANSS-Datenbank.
    enabled: bool = True
    # Zusätzlich die nächste automatische Antwort vor TANSS aus dem
    # Postfach löschen (sie landet in "Gelöschte Elemente"), damit die
    # Schleife endet. Braucht [graph].
    intercept: bool = False
    # Vorbeugend löschen (nur mit intercept): Das Postfach wird ständig
    # abgefragt, nicht nur während einer Wache. Gelöscht wird jede
    # automatische Antwort auf eine Eingangsbestätigung (In-Reply-To oder
    # eigene Message-ID aus tanss_message_domain) ohne Ticketnummer im
    # Betreff: Sie würde nur ein neues Ticket samt Bestätigung erzeugen -
    # den Beginn einer Schleife. Antworten auf Mails der Kolleg*innen
    # bleiben, die tragen eine andere Domäne (@tanss-openjdk).
    prevent: bool = False
    # Domäne der Message-IDs von Eingangsbestätigungen; leer = Host der
    # [tanss] base_url. Daran erkennt die Wache auch, ob eine Auto-Antwort
    # eine Runde der Schleife ist.
    tanss_message_domain: str = ""
    # Ordner, den TANSS abholt (bekannter Name wie "inbox" oder Ordner-ID).
    folder: str = "inbox"
    # Takt der Erkennung in der TANSS-Datenbank und - nur solange eine
    # Wache läuft - des Postfach-Abrufs über Graph. Der muss höchstens halb
    # so lang sein wie der Abruf von TANSS (tanss_fetch_seconds; TANSS holt
    # minütlich ab, nachgemessen an den Anlagezeiten der Mail-Tickets),
    # sonst holt TANSS die Schleifenmail zuerst. Das Graph-Kontingent
    # (10.000 Aufrufe je 10 Minuten je App und Postfach, geteilt mit TANSS,
    # gleiche App-Registrierung) reicht dafür bei weitem: alle 15 s sind
    # es 40 Abrufe in 10 Minuten.
    detect_interval_seconds: int = 15
    poll_interval_seconds: int = 15
    # Postfach-Abruf, solange eine Wache läuft: Dann ist die nächste
    # Schleifenmail schon unterwegs, und mit 15 s käme ihr TANSS etwa jedes
    # vierte Mal zuvor. 5 s sind 120 Abrufe in 10 Minuten.
    watch_poll_seconds: int = 5
    tanss_fetch_seconds: int = 60
    # Dauer einer Wache; jeder Fang verlängert sie um diese Zeit.
    watch_minutes: int = 10
    # Mails ohne Auto-Antwort-Header werden nur abgefangen, wenn Betreff
    # und Text der Schleifenmail so gleichen (Zeitstempel ausgeblendet).
    similarity_percent: int = 90
    # Zeitfenster, in dem eine Message-ID in der Datenbank gesucht wird.
    lookup_hours: int = 48
    # Absender (Teilstring), für die nie eine Wache beginnt.
    ignore_senders: list = field(default_factory=lambda: [
        "mailer-daemon@", "postmaster@"])
    # Schleifentickets ins Originalticket zusammenführen.
    merge: bool = True
    # Sammelticket je Schleife (nur mit merge): Im Originalticket bleibt
    # eine automatische Antwort; das nächste Schleifenticket wird zum
    # "Mailschleifen-Sammelticket ... - akuter Handlungsbedarf" (Betreff,
    # Beschreibung, Tag), und alle weiteren wandern dort hinein - das
    # Ticket des Kunden wird nicht zugeschüttet (#262635 bekam am
    # 15.12.2026 58 Mails und 56 Kommentare). Angelegt wird nichts. Das
    # Sammelticket trägt den Tag collect_tag_id (54 = "Interne-IT"),
    # bekommt keine Leistung und bleibt offen, bis jemand die Schleife
    # abgestellt hat. Ist das Originalticket selbst nur eine automatische
    # Antwort, wird es zum Sammelticket.
    collect: bool = True
    collect_tag_id: int = 54
    collect_tag_name: str = "Interne-IT"        # nur fürs Log
    # Firma des Sammeltickets, wenn TANSS das Schleifenticket keiner
    # zugeordnet hat.
    collect_fallback_company_id: int = 100000
    # So lange nach dem Ende einer Wache gilt ihr Originalticket weiter:
    # Meldet sich derselbe Absender in dieser Zeit wieder mit einer
    # automatischen Antwort, die sich keinem anderen Ticket zuordnen lässt
    # (etwa eine Antwort, die sein Mailserver zurückgehalten hat), setzt
    # das die alte Schleife fort - zusammengeführt wird ins alte
    # Originalticket statt in ein neues Sammelticket. 0 = aus.
    resume_hours: int = 6


@dataclass
class MaskingConfig:
    # Passwörter und Zugangsdaten werden geschwärzt, bevor ein Text ans LLM
    # geht (masking.py). keep_words: Wörter, die nie geschwärzt werden -
    # technische Namen, die passwortartig aussehen (z. B. Servernamen aus
    # Monitoring-Mails).
    enabled: bool = True
    keep_words: list = field(default_factory=list)


@dataclass
class DbConfig:
    defaults_file: str = "~/.my.cnf"
    host: str = "localhost"
    database: str = "tanss"

    def resolved_defaults_file(self):
        return os.path.expanduser(self.defaults_file) if self.defaults_file else ""


@dataclass
class StorageConfig:
    # Ablage der Mail-Anhänge auf dem TANSS-Server; die Dateien heißen dort
    # <verzeichnis>/<filenameDB> (aus mails_attachments). Leer = nicht vom
    # Dateisystem lesen, nur über die API versuchen.
    mail_attachments_dir: str = "~/app/storage/dokumente/attachments"

    def resolved_dir(self):
        return (os.path.expanduser(self.mail_attachments_dir)
                if self.mail_attachments_dir else "")


@dataclass
class CommentConfig:
    internal: bool = True


@dataclass
class StateConfig:
    db_path: str = "state.db"


@dataclass
class LoggingConfig:
    level: str = "INFO"
    file: str = ""


@dataclass
class TanssConfig:
    base_url: str = "https://tanss.abasoft.de"
    username: str = ""
    password: str = ""
    timeout: float = 30.0


@dataclass
class Config:
    tanss: TanssConfig = field(default_factory=TanssConfig)
    polling: PollingConfig = field(default_factory=PollingConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    whisper: WhisperConfig = field(default_factory=WhisperConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)
    starface: StarfaceConfig = field(default_factory=StarfaceConfig)
    assignment: AssignmentConfig = field(default_factory=AssignmentConfig)
    departments: DepartmentConfig = field(default_factory=DepartmentConfig)
    outage: OutageConfig = field(default_factory=OutageConfig)
    smtp: SmtpConfig = field(default_factory=SmtpConfig)
    duplicates: DuplicatesConfig = field(default_factory=DuplicatesConfig)
    mail_triage: MailTriageConfig = field(default_factory=MailTriageConfig)
    mail_assignment: MailAssignmentConfig = field(
        default_factory=MailAssignmentConfig)
    empty_voicemail: EmptyVoicemailConfig = field(
        default_factory=EmptyVoicemailConfig)
    auto_reply: AutoReplyConfig = field(default_factory=AutoReplyConfig)
    system_mails: SystemMailsConfig = field(default_factory=SystemMailsConfig)
    graph: GraphConfig = field(default_factory=GraphConfig)
    mail_loop: MailLoopConfig = field(default_factory=MailLoopConfig)
    masking: MaskingConfig = field(default_factory=MaskingConfig)
    db: DbConfig = field(default_factory=DbConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    comment: CommentConfig = field(default_factory=CommentConfig)
    state: StateConfig = field(default_factory=StateConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    dry_run: bool = False

    def check(self):
        """Liefert eine Liste der Konfigurationsfehler, leer heißt in Ordnung."""
        problems = []
        if not self.tanss.base_url.startswith(("http://", "https://")):
            problems.append("TANSS_BASE_URL sieht nicht wie eine URL aus: %r"
                            % self.tanss.base_url)
        if not self.tanss.username or not self.tanss.password:
            problems.append("TANSS_USERNAME/TANSS_PASSWORD fehlen. Beide "
                            "gehören in die .env (Vorlage: .env.example).")
        provider = self.llm.resolved_provider()
        if provider not in ("anthropic", "openai_compatible", "none"):
            problems.append("[llm] provider muss anthropic, openai_compatible "
                            "oder none sein, nicht %r." % provider)
        if provider == "anthropic" and not self.llm.api_key:
            problems.append("[llm] provider = anthropic, aber ANTHROPIC_API_KEY "
                            "ist nicht gesetzt.")
        if provider == "openai_compatible" and not self.llm.base_url:
            problems.append("[llm] provider = openai_compatible braucht eine "
                            "base_url (z. B. http://localhost:11434/v1).")
        if self.polling.interval_seconds < 5:
            problems.append("[polling] interval_seconds muss mindestens 5 "
                            "sein, nicht %r." % self.polling.interval_seconds)
        if self.outage.enabled and self.outage.mail_recipients:
            problems.extend(self.smtp_problems())
        if (self.mail_loop.enabled and self.mail_loop.prevent
                and not self.mail_loop.intercept):
            problems.append("[mail_loop] prevent = true braucht intercept = "
                            "true (und [graph]).")
        if self.mail_loop.enabled and self.mail_loop.intercept:
            problems.extend(self.graph_problems())
            poll = self.mail_loop.poll_interval_seconds
            fetch = self.mail_loop.tanss_fetch_seconds
            if poll < 10:
                problems.append("[mail_loop] poll_interval_seconds muss "
                                "mindestens 10 sein, nicht %r - das "
                                "Graph-Kontingent teilt sich die Wache mit "
                                "TANSS." % poll)
            elif poll * 2 > fetch:
                problems.append("[mail_loop] poll_interval_seconds (%r) muss "
                                "höchstens die Hälfte des TANSS-Abrufs "
                                "(tanss_fetch_seconds = %r) sein, sonst holt "
                                "TANSS die Schleifenmail zuerst."
                                % (poll, fetch))
            if not 3 <= self.mail_loop.watch_poll_seconds <= max(poll, 3):
                problems.append("[mail_loop] watch_poll_seconds (%r) muss "
                                "zwischen 3 und poll_interval_seconds (%r) "
                                "liegen."
                                % (self.mail_loop.watch_poll_seconds, poll))
        return problems

    def smtp_problems(self):
        """Was für die Ausfall-Mail fehlt (leer = vollständig)."""
        problems = []
        recipients = self.outage.mail_recipients
        if not isinstance(recipients, list) or not recipients:
            problems.append("[outage] mail_recipients muss eine Liste sein, "
                            "z. B. [\"name@example.de\"].")
            recipients = []
        for address in recipients:
            if (not isinstance(address, str)
                    or not MAIL_ADDRESS.fullmatch(address)):
                problems.append("[outage] mail_recipients: %r ist keine "
                                "Mailadresse." % (address,))
            elif address.lower() == self.graph.mailbox.lower():
                problems.append("[outage] mail_recipients: %s holt TANSS ab "
                                "- jede Ausfall-Mail würde ein Ticket."
                                % address)
        smtp = self.smtp
        if not smtp.host:
            problems.append("SMTP_HOST fehlt in der .env - nötig für "
                            "[outage] mail_recipients.")
        if smtp.protocol not in SMTP_PORTS:
            problems.append("SMTP_PROTOCOL muss TLS, SSL oder RAW sein, "
                            "nicht %r." % smtp.protocol)
        elif not smtp.resolved_port():
            problems.append("SMTP_PORT muss zwischen 1 und 65535 liegen, "
                            "nicht %r." % smtp.port)
        if bool(smtp.username) != bool(smtp.password):
            problems.append("SMTP_USERNAME und SMTP_PASSWORD gehören "
                            "zusammen - nur eins davon ist gesetzt.")
        if not MAIL_ADDRESS.fullmatch(smtp.resolved_sender()):
            problems.append("SMTP_FROM fehlt oder ist keine Mailadresse "
                            "(nötig, wenn SMTP_USERNAME keine ist).")
        return problems

    def graph_problems(self):
        """Was für den Graph-Zugriff fehlt (leer = vollständig)."""
        problems = []
        for name in ("tenant_id", "client_id", "mailbox"):
            if not getattr(self.graph, name):
                problems.append("[graph] %s fehlt - nötig für die "
                                "Mailschleifen-Wache." % name)
        if self.graph.client_secret:
            return problems
        # Ohne Secret: Anmeldung mit Zertifikat.
        for name in ("private_key_file", "certificate_file"):
            path = getattr(self.graph, name)
            if not path or not os.path.isfile(path):
                problems.append("[graph] %s nicht gefunden: %r (oder "
                                "GRAPH_CLIENT_SECRET in der .env setzen)"
                                % (name, path))
        return problems



def _fill(instance, values):
    """Überträgt bekannte TOML-Schlüssel in eine Dataclass-Instanz.

    Unbekannte Schlüssel werden ignoriert statt zu knallen - eine neuere
    config.toml soll eine ältere Programmversion nicht am Start hindern.
    """
    for key, value in (values or {}).items():
        if hasattr(instance, key):
            setattr(instance, key, value)
    return instance


def load_config(config_path=None, env_path=None):
    """Lädt .env und config.toml und liefert die fertige Config.

    Suchreihenfolge für beide Dateien: expliziter Pfad, dann Projektstamm.
    Fehlende Dateien sind erlaubt (alles hat Defaults); ob die Pflichtwerte
    da sind, sagt hinterher Config.check().
    """
    load_dotenv(env_path or os.path.join(BASE_DIR, ".env"))

    raw = {}
    path = config_path or os.path.join(BASE_DIR, "config.toml")
    if os.path.isfile(path):
        with open(path, "rb") as handle:
            raw = tomllib.load(handle)

    cfg = Config()
    _fill(cfg.polling, raw.get("polling"))
    _fill(cfg.audio, raw.get("audio"))
    _fill(cfg.whisper, raw.get("whisper"))
    _fill(cfg.llm, raw.get("llm"))
    _fill(cfg.starface, raw.get("starface"))
    _fill(cfg.assignment, raw.get("assignment"))
    _fill(cfg.departments, raw.get("departments"))
    _fill(cfg.outage, raw.get("outage"))
    _fill(cfg.duplicates, raw.get("duplicates"))
    _fill(cfg.mail_triage, raw.get("mail_triage"))
    _fill(cfg.mail_assignment, raw.get("mail_assignment"))
    _fill(cfg.empty_voicemail, raw.get("empty_voicemail"))
    _fill(cfg.auto_reply, raw.get("auto_reply"))
    _fill(cfg.system_mails, raw.get("system_mails"))
    _fill(cfg.graph, raw.get("graph"))
    _fill(cfg.mail_loop, raw.get("mail_loop"))
    _fill(cfg.masking, raw.get("masking"))
    _fill(cfg.db, raw.get("db"))
    _fill(cfg.storage, raw.get("storage"))
    _fill(cfg.comment, raw.get("comment"))
    _fill(cfg.state, raw.get("state"))
    _fill(cfg.logging, raw.get("logging"))

    cfg.tanss.base_url = os.environ.get(
        "TANSS_BASE_URL", cfg.tanss.base_url).rstrip("/")
    cfg.tanss.username = os.environ.get("TANSS_USERNAME", "")
    cfg.tanss.password = os.environ.get("TANSS_PASSWORD", "")

    # Das SMTP-Konto nur aus der Umgebung - nie aus der config.toml.
    smtp = cfg.smtp
    smtp.host = os.environ.get("SMTP_HOST", "").strip()
    smtp.port = os.environ.get("SMTP_PORT", "").strip()
    smtp.protocol = (os.environ.get("SMTP_PROTOCOL", "").strip().upper()
                     or "TLS")
    smtp.username = os.environ.get("SMTP_USERNAME", "").strip()
    smtp.password = os.environ.get("SMTP_PASSWORD", "")
    smtp.sender = os.environ.get("SMTP_FROM", "").strip()

    # Der Key hängt am Provider: anthropic nimmt ANTHROPIC_API_KEY,
    # openai_compatible nimmt LLM_API_KEY (viele lokale Endpunkte brauchen
    # gar keinen - dann bleibt er leer).
    if cfg.llm.provider == "openai_compatible":
        cfg.llm.api_key = os.environ.get("LLM_API_KEY", "")
    else:
        cfg.llm.api_key = os.environ.get("ANTHROPIC_API_KEY", "")

    # Relative Pfade (state.db, Logdatei) beziehen sich auf den Projektstamm,
    # nicht auf das zufällige Arbeitsverzeichnis des Aufrufers.
    if cfg.state.db_path and not os.path.isabs(cfg.state.db_path):
        cfg.state.db_path = os.path.join(BASE_DIR, cfg.state.db_path)
    if cfg.logging.file and not os.path.isabs(cfg.logging.file):
        cfg.logging.file = os.path.join(BASE_DIR, cfg.logging.file)
    for name in ("private_key_file", "certificate_file"):
        path = os.path.expanduser(getattr(cfg.graph, name) or "")
        if path and not os.path.isabs(path):
            path = os.path.join(BASE_DIR, path)
        setattr(cfg.graph, name, path)
    # Tenant und Client dürfen auch in der .env stehen (Vorrang).
    cfg.graph.tenant_id = os.environ.get("GRAPH_TENANT_ID",
                                         cfg.graph.tenant_id)
    cfg.graph.client_id = os.environ.get("GRAPH_CLIENT_ID",
                                         cfg.graph.client_id)
    # Das Secret nur aus der Umgebung - nie aus der config.toml.
    cfg.graph.client_secret = os.environ.get("GRAPH_CLIENT_SECRET", "")

    return cfg
