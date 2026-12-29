"""
Usage: python -m tanss_triage                        # Dauerbetrieb (Polling)
       python -m tanss_triage --ticket 250312 --dry-run
       python -m tanss_triage --duplicate 260148 --dry-run
       python -m tanss_triage --mail-ticket 261174 --dry-run
       python -m tanss_triage --graph-check --dry-run
       python -m tanss_triage --smtp-check
       python -m tanss_triage --identify 0711000001
       python -m tanss_triage --mail 356324

Autor: SO, (c) abasoft GmbH 2026-09-10
Datei: cli.py
Beschreibung: Kommandozeile von TANSS-Triage. Ohne Optionen startet der
              Dauerbetrieb: ein Poller fragt die TANSS-Datenbank im
              konfigurierten Intervall nach neuen Sprachaufnahmen, nach
              Tickets aus neu eingegangenen Mails (Firma und Person,
              Betreff/Beschreibung, Bündelung von Systemmails) und nach
              Tickets, die erstmals bei einer Firma liegen
              (Duplikat-Erkennung); ein Worker arbeitet alles sequenziell
              ab. Daneben läuft die Mailschleifen-Wache in einem eigenen
              Thread (mit Graph auch mit Postfach-Zugriff). Sauberes Ende
              bei SIGTERM/SIGINT (systemd). Die übrigen Kommandos sind
              Einzelläufe für Test und Diagnose.
Letzte Änderung: 2026-12-28
"""

import argparse
import json
import logging
import signal
import smtplib
import sys
import threading
import time
from types import SimpleNamespace

from . import __version__
from . import db
from .assigner import multi_company_checker
from .auto_reply import AutoReplyCloser
from .config import load_config
from .db import (fetch_assignment_labels, fetch_mail_attachments,
                 fetch_origin_mail, fetch_ticket, open_company_tickets,
                 open_tickets_by_sender, phone_number_roles, ticket_messages,
                 ticket_services)
from .duplicates import DuplicateChecker
from .llm import build_llm
from .logging_setup import setup_logging
from .mail_assignment import MailAssigner
from .mail_loop import (MailLoopGuard, is_collection_ticket, message_domain,
                        prevent_reason)
from .mail_triage import MailTriager
from .masking import configure as configure_masking
from .outage_mail import (TEST_COMPANY_ID, TEST_TICKET_ID, OutageMailer,
                          build_message, connect, disconnect, sample_report,
                          send)
from .poller import Poller
from .processor import Processor, ticket_url
from .state import State
from .system_mails import SystemMailMerger, is_automatic
from .tanss_client import TanssClient
from .transcriber import Transcriber
from .worker import Worker, new_queue

LOG = logging.getLogger("tanss_triage.cli")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="tanss-triage",
        description="Transkribiert Sprachnachrichten aus TANSS-Tickets, "
                    "bereitet Starface- und Mail-Tickets auf und hält "
                    "Duplikate, Systemmail-Serien und Mailschleifen in "
                    "Schach.")
    parser.add_argument("--version", action="version",
                        version="tanss-triage %s" % __version__)
    parser.add_argument("--config", metavar="PFAD",
                        help="Pfad zur config.toml (Default: Projektstamm)")
    parser.add_argument("--dry-run", action="store_true",
                        help="nichts in TANSS oder im Postfach ändern, nur "
                             "loggen")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--ticket", type=int, metavar="ID",
                      help="nur dieses Ticket verarbeiten und beenden")
    mode.add_argument("--duplicate", type=int, metavar="ID",
                      help="nur dieses Ticket auf Duplikate prüfen und "
                           "beenden (auch wenn es schon geprüft wurde)")
    mode.add_argument("--mail-ticket", type=int, metavar="ID",
                      help="nur dieses Mail-Ticket aufbereiten (Firma und "
                           "Person, Betreff/Beschreibung, "
                           "Systemmail-Bündelung) und beenden")
    mode.add_argument("--graph-check", action="store_true",
                      help="Graph-Zugang prüfen: anmelden und das "
                           "Postfach lesen (ändert nichts)")
    mode.add_argument("--smtp-check", action="store_true",
                      help="Testmail an die Empfänger der Ausfall-Mail "
                           "schicken (mit --dry-run nur anmelden)")
    mode.add_argument("--identify", metavar="NUMMER",
                      help="Rufnummer auflösen und die rohe Antwort zeigen")
    mode.add_argument("--mail", type=int, metavar="ID",
                      help="Mail samt Anhängen zeigen (API und DB, zur "
                           "Diagnose)")
    return parser


def build_outage_mailer(cfg, client, state):
    return OutageMailer(
        cfg=cfg, state=state, client=client,
        labels_lookup=lambda ticket_id, company_id, employee_id:
            db.fetch_outage_labels(cfg.db, ticket_id, company_id,
                                   employee_id),
        url_for=lambda ticket_id, company_id: ticket_url(
            cfg.tanss.base_url, ticket_id, company_id))


def build_processor(cfg, client, state, llm, outage_mailer=None):
    return Processor(
        outage_mailer=outage_mailer,
        cfg=cfg,
        client=client,
        transcriber=Transcriber(cfg.whisper),
        llm=llm,
        state=state,
        is_multi_company=multi_company_checker(cfg.db),
        mail_attachments_lookup=lambda mail_id: fetch_mail_attachments(
            cfg.db, mail_id),
        labels_lookup=lambda company_id, employee_id: fetch_assignment_labels(
            cfg.db, company_id, employee_id),
        phone_roles_lookup=lambda number, company_id: phone_number_roles(
            cfg.db, number, company_id))


def build_duplicate_checker(cfg, client, state, llm, merger=None, guard=None):
    """Duplikatprüfung; mit merger lässt sie Systemmail-Tickets aus - die
    sind Sache der Bündelung -, mit guard die Tickets aus automatischen
    Antworten (Sache der Schleifen-Wache)."""
    reasons = [lookup for lookup in (
        merger.system_ticket_reason if merger else None,
        guard.loop_ticket_reason if guard else None) if lookup]

    def skip_reason(ticket_id):
        for lookup in reasons:
            reason = lookup(ticket_id)
            if reason:
                return reason
        return ""

    return DuplicateChecker(
        cfg=cfg,
        client=client,
        llm=llm,
        state=state,
        skip_lookup=skip_reason if reasons else None,
        ticket_lookup=lambda ticket_id: fetch_ticket(cfg.db, ticket_id),
        candidates_lookup=lambda company_id, exclude_id: open_company_tickets(
            cfg.db, company_id, exclude_id, cfg.duplicates.max_candidates),
        services_lookup=lambda ticket_ids: ticket_services(cfg.db,
                                                           ticket_ids),
        messages_lookup=lambda ticket_ids: ticket_messages(cfg.db,
                                                           ticket_ids))


def build_mail_triager(cfg, client, state, llm, closer=None,
                       outage_mailer=None):
    return MailTriager(
        cfg=cfg, client=client, llm=llm, state=state,
        origin_lookup=lambda ticket_id: fetch_origin_mail(cfg.db, ticket_id),
        contacts_lookup=lambda company_id: db.company_contacts(cfg.db,
                                                               company_id),
        schedule_auto_reply=closer.schedule if closer else None,
        outage_mailer=outage_mailer)


def build_auto_reply_closer(cfg, client, state, guard=None):
    """Auto-Antwort-Erledigung; mit guard wartet sie auf die
    Schleifen-Wache (die geht vor)."""
    return AutoReplyCloser(
        cfg=cfg, client=client, state=state,
        origin_lookup=lambda ticket_id: fetch_origin_mail(cfg.db, ticket_id),
        loop_claim=guard.claim if guard else None,
        reply_origin=lambda mail_id, sender, reference:
            db.reply_origin_ticket(
                cfg.db, mail_id, sender, reference,
                window_seconds=int(cfg.auto_reply.origin_minutes) * 60,
                known_seconds=int(cfg.mail_loop.lookup_hours) * 3600),
        on_merged=guard.note_merged if guard else None)


def build_mail_assigner(cfg, client, state):
    return MailAssigner(
        cfg=cfg, client=client, state=state,
        origin_lookup=lambda ticket_id: fetch_origin_mail(cfg.db, ticket_id),
        company_lookup=lambda kubez: db.companies_by_kubez(cfg.db, kubez),
        contacts_lookup=lambda company_id: db.company_contacts(cfg.db,
                                                               company_id))


def build_system_mail_merger(cfg, client, state, triager):
    return SystemMailMerger(
        cfg=cfg, client=client, state=state,
        ticket_lookup=lambda ticket_id: fetch_ticket(cfg.db, ticket_id),
        origin_lookup=lambda ticket_id: fetch_origin_mail(cfg.db, ticket_id),
        candidates_lookup=lambda company_id, sender, exclude_id, since:
            open_tickets_by_sender(cfg.db, company_id, sender, exclude_id,
                                   since),
        automatic_lookup=triager.judged_automatic)


def build_graph(cfg):
    """Graph-Client - oder None, wenn die Schleifen-Wache nichts abfängt."""
    if not (cfg.mail_loop.enabled and cfg.mail_loop.intercept):
        return None
    from .graph import GraphClient
    return GraphClient(cfg.graph)


def build_mail_loop_guard(cfg, client, state, enqueue):
    lookups = SimpleNamespace(
        max_mail_id=lambda: db.max_mail_id(cfg.db),
        origin_mails_between=lambda since, until: db.origin_mails_between(
            cfg.db, since, until),
        known_message_ids=lambda ids, since: db.known_message_ids(
            cfg.db, ids, since),
        ticket_by_message_id=lambda message_id, since:
            db.ticket_by_message_id(cfg.db, message_id, since),
        outbound_ticket=lambda recipient, before, since: db.outbound_ticket(
            cfg.db, recipient, before, since),
        inbound_mails_of_ticket=lambda ticket_id, sender:
            db.inbound_mails_of_ticket(cfg.db, ticket_id, sender),
        previous_ticket_of_sender=lambda sender, before_id, since:
            db.previous_ticket_of_sender(cfg.db, sender, before_id, since),
        fetch_origin_mail=lambda ticket_id: fetch_origin_mail(cfg.db,
                                                              ticket_id))
    return MailLoopGuard(cfg=cfg, state=state, graph=build_graph(cfg),
                         client=client, enqueue=enqueue, lookups=lookups)


def serve(cfg, client):
    """Dauerbetrieb: Poll-Schleife + Worker (+ Schleifen-Wache), Ende per
    Signal."""
    state = State(cfg.state.db_path)
    llm = build_llm(cfg.llm)
    # Eine Ausfall-Mail für beide Aufbereitungen und die Wiederholung.
    outage_mailer = build_outage_mailer(cfg, client, state)
    processor = build_processor(cfg, client, state, llm, outage_mailer)
    assigner = build_mail_assigner(cfg, client, state)
    # Die Wache reiht ihre Nacharbeit in die Worker-Queue ein; die gibt es
    # erst weiter unten, der Thread startet aber auch erst danach.
    guard = build_mail_loop_guard(
        cfg, client, state,
        enqueue=lambda handler, payload: work_queue.put((handler, payload)))
    closer = build_auto_reply_closer(cfg, client, state, guard)
    triager = build_mail_triager(cfg, client, state, llm, closer,
                                 outage_mailer)
    merger = build_system_mail_merger(cfg, client, state, triager)
    checker = build_duplicate_checker(cfg, client, state, llm, merger, guard)
    if cfg.duplicates.enabled and not checker.active:
        LOG.info("Duplikat-Erkennung ruht - sie braucht ein LLM.")
    if cfg.mail_triage.enabled and not triager.active:
        LOG.info("Mail-Triage ruht - sie braucht ein LLM.")

    def handle_audio(ticket_id):
        """Audio verarbeiten, danach dasselbe Ticket auf Duplikate prüfen.

        Die Prüfung direkt im Anschluss holt nach, was zurückgestellt
        wurde, solange das Ticket noch den generischen Starface-Betreff
        trug; für schon geprüfte oder firmenlose Tickets ist sie ein
        kurzer Blick in State bzw. Datenbank.
        """
        try:
            processor.process_ticket(ticket_id)
        except Exception:
            # process_ticket fängt Dokumentfehler selbst; hier landen nur
            # noch Ausfälle davor (Ticket nicht lesbar, API weg).
            LOG.exception("Ticket %s konnte nicht verarbeitet werden.",
                          ticket_id)
        checker.check_ticket(ticket_id)

    def handle_mail(ticket_id):
        """Formular-Mail zuordnen (Firma, Person), Mail-Ticket aufbereiten
        (samt Person per LLM), dann gleichartige Systemmails bündeln.

        Die Reihenfolge zählt: die Triage liest das Ticket danach frisch
        und sieht Firma und Person; die Bündelung nutzt das Urteil der
        Triage, ob die Mail maschinell erzeugt ist.
        """
        if guard.is_collection(ticket_id):
            # Sammelticket einer Mailschleife: Seine "Ursprungsmail" ist
            # eine Schleifenmail - Betreff, Tag und offener Status sollen
            # bleiben, wie die Wache sie gesetzt hat.
            return
        if closer.consider(ticket_id):
            # Auto-Antwort, ins Ursprungsticket zusammengeführt - das
            # Ticket gibt es nicht mehr.
            return
        assigner.process_ticket(ticket_id)
        triager.process_ticket(ticket_id)
        merger.process_ticket(ticket_id)

    def handle_duplicate(ticket_id):
        """Duplikatprüfung - bei Systemmails vorher die Bündelung, die auf
        die Firmenzuweisung gewartet hat."""
        if guard.is_collection(ticket_id):
            return
        if merger.process_ticket(ticket_id):
            return
        checker.check_ticket(ticket_id)

    work_queue = new_queue()
    worker = Worker(work_queue)
    worker.start()
    poller = Poller(
        cfg, state,
        enqueue=lambda ticket_id: work_queue.put((handle_audio, ticket_id)),
        enqueue_duplicate=(
            (lambda ticket_id: work_queue.put((handle_duplicate, ticket_id)))
            if checker.active else None),
        enqueue_mail=(
            (lambda ticket_id: work_queue.put((handle_mail, ticket_id)))
            if (assigner.active or triager.active or merger.active
                or closer.active)
            else None))

    stop_event = threading.Event()

    def handle_signal(signum, _frame):
        LOG.info("Signal %s - fahre herunter.", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    guard_thread = None
    if guard.active:
        guard_thread = threading.Thread(target=guard.run, args=(stop_event,),
                                        name="mail-loop", daemon=True)
        guard_thread.start()

    def switch(active):
        return "an" if active else "aus"

    loop_mode = switch(guard.active)
    if guard.active and not guard.intercepting:
        loop_mode = "an, ohne Postfach"

    LOG.info("tanss-triage %s bereit (Polling alle %ds, LLM: %s, "
             "Whisper: %s, Duplikat-Erkennung: %s, Formular-Zuordnung: %s, "
             "Mail-Triage: %s, Systemmail-Bündelung: %s, "
             "Schleifen-Wache: %s, Auto-Antworten schließen: %s, "
             "Ausfall-Mail: %s%s).",
             __version__, cfg.polling.interval_seconds,
             cfg.llm.resolved_provider(), cfg.whisper.model,
             switch(checker.active), switch(assigner.active),
             switch(triager.active),
             switch(merger.active), loop_mode, switch(closer.active),
             "an %s" % ", ".join(cfg.outage.mail_recipients)
             if outage_mailer.active else "aus",
             ", dry-run" if cfg.dry_run else "")
    while not stop_event.is_set():
        try:
            poller.tick()
            # Auto-Antworten, deren Wartezeit um ist: schließen (im Worker,
            # nur dort wird in TANSS geschrieben).
            for ticket_id in closer.due_tickets():
                work_queue.put((closer.process_ticket, ticket_id))
            # Ausfall-Mails, deren Versand scheiterte
            for ticket_id in outage_mailer.due_tickets():
                work_queue.put((outage_mailer.retry, ticket_id))
        except Exception:
            LOG.exception("Poll-Zyklus fehlgeschlagen - nächster Versuch "
                          "im Intervall.")
        stop_event.wait(cfg.polling.interval_seconds)

    if guard_thread is not None:
        guard_thread.join(timeout=10)
    worker.stop()
    return 0


def graph_check(cfg):
    """Prüft den Graph-Zugang und zeigt die jüngsten Mails des Postfachs."""
    from .graph import GraphClient, GraphError
    problems = cfg.graph_problems()
    if problems:
        for problem in problems:
            print("KONFIGURATION:", problem, file=sys.stderr)
        return 2
    graph = GraphClient(cfg.graph)
    settings = cfg.mail_loop
    try:
        messages = graph.list_messages(settings.folder,
                                       time.time() - 86400, top=15)
        print("Anmeldung in Ordnung. Postfach %s, Ordner %s - %d Mails "
              "der letzten 24 Stunden (höchstens 15):"
              % (cfg.graph.mailbox, settings.folder, len(messages)))
        domain = message_domain(cfg)
        for message in messages:
            if prevent_reason(message, domain):
                mark = "[weg]  "
            elif is_automatic(message["headers"]):
                mark = "[auto] "
            else:
                mark = ""
            print("  %s  %-34.34s  %s%.60s" % (
                time.strftime("%d.%m. %H:%M",
                              time.localtime(message["received"])),
                message["sender"], mark, message["subject"]))
        print("Anmeldung per %s. Schleifenmails werden gelöscht (\"Gelöschte "
              "Elemente\"); Postfach-Abruf bei laufender Wache alle %d s."
              % ("Client-Secret" if cfg.graph.client_secret
                 else "Zertifikat", settings.watch_poll_seconds))
        print("[weg] = Auto-Antwort auf eine Eingangsbestätigung von %s - "
              "vorbeugendes Löschen (prevent) ist %s."
              % (domain or "?", "an, Abruf ständig" if settings.prevent
                 else "aus"))
    except GraphError as error:
        print("GRAPH:", error, file=sys.stderr)
        return 1
    return 0


def smtp_check(cfg):
    """Schickt eine Testmail an die Empfänger der Ausfall-Mail; im dry-run
    bleibt es bei Verbindung und Anmeldung."""
    problems = cfg.smtp_problems()
    if problems:
        for problem in problems:
            print("KONFIGURATION:", problem, file=sys.stderr)
        return 2
    smtp = cfg.smtp
    recipients = cfg.outage.mail_recipients
    try:
        if cfg.dry_run:
            disconnect(connect(smtp))
            print("Verbindung zu %s:%d (%s)%s in Ordnung - keine Mail "
                  "verschickt." % (smtp.host, smtp.resolved_port(),
                                   smtp.protocol, " und Anmeldung"
                                   if smtp.username else ""))
            return 0
        report = sample_report(ticket_url(
            cfg.tanss.base_url, TEST_TICKET_ID, TEST_COMPANY_ID))
        refused = send(smtp, build_message(
            report, smtp.resolved_sender(), recipients))
    except (smtplib.SMTPException, OSError) as error:
        print("SMTP:", error, file=sys.stderr)
        return 1
    for address, reason in refused.items():
        print("SMTP: %s abgelehnt: %s" % (address, reason), file=sys.stderr)
    print("Testmail von %s verschickt an: %s" % (
        smtp.resolved_sender(), ", ".join(
            address for address in recipients if address not in refused)))
    if not cfg.outage.enabled:
        print("Achtung: [outage] enabled ist false - Ausfälle werden nicht "
              "gemeldet.")
    return 1 if refused else 0


def main(argv=None):
    arguments = build_parser().parse_args(argv)
    cfg = load_config(config_path=arguments.config)
    cfg.dry_run = bool(arguments.dry_run)
    setup_logging(cfg.logging)
    configure_masking(cfg.masking.enabled, cfg.masking.keep_words)

    if arguments.graph_check:
        return graph_check(cfg)

    if arguments.smtp_check:
        return smtp_check(cfg)

    problems = cfg.check()
    if problems:
        for problem in problems:
            print("KONFIGURATION:", problem, file=sys.stderr)
        return 2

    client = TanssClient(cfg.tanss.base_url, cfg.tanss.username,
                         cfg.tanss.password, timeout=cfg.tanss.timeout)

    if arguments.identify:
        result = client.identify_phone_number(arguments.identify)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0

    if arguments.mail:
        mail = client.get_mail(arguments.mail)
        for field in ("body", "bodyHtml", "bodyPlain", "originalText"):
            if isinstance(mail.get(field), str) and len(mail[field]) > 300:
                mail[field] = mail[field][:300] + " ...[gekürzt]"
        print("--- API (GET /api/v1/mails/%d) ---" % arguments.mail)
        print(json.dumps(mail, indent=2, ensure_ascii=False))
        print("\n--- DB (mails_attachments) ---")
        rows = fetch_mail_attachments(cfg.db, arguments.mail)
        print(json.dumps(rows, indent=2, ensure_ascii=False)
              if rows is not None else "(DB nicht verfügbar)")
        return 0

    if arguments.ticket:
        state = State(cfg.state.db_path)
        build_processor(
            cfg, client, state, build_llm(cfg.llm),
            build_outage_mailer(cfg, client, state)).process_ticket(
                arguments.ticket)
        return 0

    if arguments.duplicate:
        state = State(cfg.state.db_path)
        llm = build_llm(cfg.llm)
        merger = build_system_mail_merger(
            cfg, client, state, build_mail_triager(cfg, client, state, llm))
        # Die Wache dient hier nur als Auskunft, ob das Ticket eine
        # Auto-Antwort ist - sie läuft nicht.
        guard = build_mail_loop_guard(cfg, client, state,
                                      enqueue=lambda handler, payload: None)
        checker = build_duplicate_checker(cfg, client, state, llm, merger,
                                          guard)
        if not checker.active:
            print("Die Duplikat-Erkennung ist aus: [duplicates] enabled "
                  "ist false oder es ist kein LLM konfiguriert.",
                  file=sys.stderr)
            return 2
        # force: der Einzellauf prüft auch ein schon geprüftes Ticket.
        checker.check_ticket(arguments.duplicate, force=True)
        return 0

    if arguments.mail_ticket:
        state = State(cfg.state.db_path)
        assigner = build_mail_assigner(cfg, client, state)
        # Eine erkannte Auto-Antwort wird nur vorgemerkt - schließen tut
        # sie der Dienst nach der Wartezeit (gleiche state.db).
        closer = build_auto_reply_closer(cfg, client, state)
        triager = build_mail_triager(cfg, client, state, build_llm(cfg.llm),
                                     closer,
                                     build_outage_mailer(cfg, client, state))
        merger = build_system_mail_merger(cfg, client, state, triager)
        if not triager.active:
            LOG.info("Mail-Triage ruht ([mail_triage] enabled ist false "
                     "oder kein LLM) - nur Formular-Zuordnung und "
                     "Systemmail-Prüfung laufen.")
        if is_collection_ticket(state, arguments.mail_ticket):
            print("Ticket %d ist das Sammelticket einer Mailschleife - es "
                  "bleibt, wie es ist." % arguments.mail_ticket)
            return 0
        if closer.consider(arguments.mail_ticket):
            # Auto-Antwort, ins Ursprungsticket zusammengeführt.
            return 0
        assigner.process_ticket(arguments.mail_ticket, force=True)
        triager.process_ticket(arguments.mail_ticket, force=True)
        merger.process_ticket(arguments.mail_ticket, force=True)
        return 0

    return serve(cfg, client)


if __name__ == "__main__":
    sys.exit(main())
