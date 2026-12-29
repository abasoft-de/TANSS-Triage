"""
Usage: from tanss_triage.db import fetch_mail_attachments

Autor: SO, (c) abasoft GmbH 2026-09-15
Datei: db.py
Beschreibung: Read-only-Blicke in die TANSS-MariaDB (Zugangsdaten aus
              ~/.my.cnf, derselben Datei wie beim MCP-Server) für das, was
              die REST-API nicht hergibt. Hier: die Anhänge einer Mail aus
              mails_attachments, denn Starface hängt die Voicemail an die
              Mail, nicht ans Ticket - und die Dateien liegen als
              <verzeichnis>/<filenameDB> im Storage des TANSS-Servers,
              auf dem dieses Programm läuft. Dazu die Abfragen der
              Duplikat-Erkennung: neue Tickets und Firmenzuweisungen
              (Änderungsprotokoll entity_changes) als Trigger, die offenen
              Tickets eines Kunden und ihre Leistungen als Vergleichsdaten.
              Für Mail-Tickets: die Ursprungsmail eines Tickets samt
              Headern (mails_headers), neue Mail-Tickets als Trigger, die
              offenen Tickets eines Systemabsenders und die Suche nach
              Message-IDs (zeitlich eingegrenzt über mails_receivers.sent)
              bzw. nach der letzten Mail an einen Kunden.
Letzte Änderung: 2026-12-23
"""

import email.utils
import logging
import os
import re

LOG = logging.getLogger("tanss_triage.db")

# bug_status.ID von "erledigt" - alle anderen Status sind offene Zustände.
STATUS_DONE = 1000
# link_type_id eines Tickets im Änderungsprotokoll (entity_changes).
LINK_TYPE_TICKET = 11
# posting.typID eines Ticket-Kommentars (1 News, 2 Knowledge Base,
# 3 Kommentar) und der Titel unserer Transkript-Kommentare.
POSTING_COMMENT = 3
TRANSCRIPT_TITLE_PATTERN = "Transkript:%"


def _query(db_cfg, sql, params):
    """Eine lesende Abfrage; None, wenn die Datenbank nicht verfügbar ist."""
    defaults_file = db_cfg.resolved_defaults_file()
    if not defaults_file or not os.path.isfile(defaults_file):
        return None
    try:
        import pymysql
        import pymysql.cursors
        connection = pymysql.connect(
            read_default_file=defaults_file,
            host=db_cfg.host, database=db_cfg.database,
            connect_timeout=5,
            cursorclass=pymysql.cursors.DictCursor)
        try:
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                return list(cursor.fetchall())
        finally:
            connection.close()
    except Exception as error:
        LOG.warning("DB-Abfrage nicht möglich (%s): %.120s", error, sql)
        return None


def fetch_mail_attachments(db_cfg, mail_id):
    """Liest die Anhänge einer Mail aus mails_attachments.

    Liefert eine Liste von Dicts (filename, filenameDB, verzeichnis,
    extension) - oder None, wenn die Datenbank nicht verfügbar ist; der
    Aufrufer weicht dann auf die API aus.
    """
    return _query(db_cfg,
                  "SELECT filename, filenameDB, verzeichnis, extension "
                  "FROM mails_attachments WHERE mailID = %s", (mail_id,))


def format_person(row):
    """Baut die Personenzeile: Anrede Titel Vorname Nachname (Rolle).

    Jeder Bestandteil kann in TANSS fehlen und wird dann weggelassen;
    Vor- und/oder Nachname sind laut Datenpflege immer da.
    """
    parts = [row.get(field) for field in
             ("anrede", "titel", "vorname", "nachname")]
    label = " ".join(part.strip() for part in parts
                     if isinstance(part, str) and part.strip())
    funktion = (row.get("funktion") or "").strip()
    if funktion:
        label = "%s (%s)" % (label, funktion) if label else funktion
    return label or None


def max_mail_attachment_id(db_cfg):
    """Höchste mailID in mails_attachments; None, wenn DB nicht verfügbar."""
    rows = _query(db_cfg, "SELECT COALESCE(MAX(mailID), 0) AS m "
                          "FROM mails_attachments", ())
    return rows[0]["m"] if rows is not None else None


def audio_mail_tickets(db_cfg, since_id, until_id, extensions):
    """Tickets, an deren Mails im mailID-Fenster Audio-Anhänge hängen."""
    if not extensions:
        return []
    placeholders = ", ".join(["%s"] * len(extensions))
    return _query(db_cfg, """
        SELECT DISTINCT bm.bugID AS ticket_id
        FROM mails_attachments ma
        JOIN bug_mails bm ON bm.mailID = ma.mailID
        WHERE ma.mailID > %%s AND ma.mailID <= %%s
          AND LOWER(ma.extension) IN (%s)
        """ % placeholders,
        (since_id, until_id, *[e.lower() for e in extensions]))


def max_bug_file_id(db_cfg):
    """Höchste ID in bug_files; None, wenn DB nicht verfügbar."""
    rows = _query(db_cfg, "SELECT COALESCE(MAX(ID), 0) AS m FROM bug_files",
                  ())
    return rows[0]["m"] if rows is not None else None


def bug_files_between(db_cfg, since_id, until_id):
    """Neue Ticket-Dokumente im ID-Fenster (Audio-Filter macht der Aufrufer)."""
    return _query(db_cfg, """
        SELECT ID AS id, bugID AS ticket_id,
               dateinameOrginal AS file_name, mimeType AS mime_type
        FROM bug_files WHERE ID > %s AND ID <= %s
        """, (since_id, until_id))


def backlog_audio_tickets(db_cfg, lookback_minutes, extensions):
    """Tickets mit Audio-Mail-Anhang aus den letzten n Minuten.

    Nur für den allerersten Start (noch kein Cursor gespeichert), damit
    kurz zuvor eingegangene Voicemails nicht durchrutschen.
    """
    if not extensions:
        return []
    placeholders = ", ".join(["%s"] * len(extensions))
    return _query(db_cfg, """
        SELECT DISTINCT bm.bugID AS ticket_id
        FROM mails_attachments ma
        JOIN bug_mails bm ON bm.mailID = ma.mailID
        JOIN bug b ON b.ID = bm.bugID
        WHERE LOWER(ma.extension) IN (%s)
          AND b.erstelltDatum >= UNIX_TIMESTAMP() - %%s
          AND COALESCE(b.geloescht, 0) = 0
        """ % placeholders,
        (*[e.lower() for e in extensions], int(lookback_minutes) * 60))


# -- Duplikat-Erkennung: Trigger und Vergleichsdaten

def max_bug_id(db_cfg):
    """Höchste Ticket-ID; None, wenn DB nicht verfügbar."""
    rows = _query(db_cfg, "SELECT COALESCE(MAX(ID), 0) AS m FROM bug", ())
    return rows[0]["m"] if rows is not None else None


def company_tickets_between(db_cfg, since_id, until_id):
    """Neue Tickets im ID-Fenster, die schon bei einer Firma liegen.

    Das sind die von Kolleg*innen direkt beim Kunden angelegten Tickets -
    für sie schreibt TANSS keinen Änderungseintrag. Mail-Tickets entstehen
    mit firmenID 0 und kommen später über company_changes_between.
    """
    return _query(db_cfg, """
        SELECT ID AS ticket_id FROM bug
        WHERE ID > %s AND ID <= %s AND firmenID <> 0
          AND COALESCE(geloescht, 0) = 0
        """, (since_id, until_id))


def max_entity_change_id(db_cfg):
    """Höchste ID im Änderungsprotokoll; None, wenn DB nicht verfügbar."""
    rows = _query(db_cfg, "SELECT COALESCE(MAX(id), 0) AS m "
                          "FROM entity_changes", ())
    return rows[0]["m"] if rows is not None else None


def company_changes_between(db_cfg, since_id, until_id):
    """Tickets, deren Firma sich im ID-Fenster des Protokolls geändert hat.

    entity_changes hält je Änderung ein JSON wie
    {"changes":[{"field":"companyId","o":"0","n":"387"}, ...]}. Ob es die
    erste Zuweisung war, entscheidet nicht diese Abfrage, sondern die
    Duplikatprüfung über ihren State - darum genügt der Feldname. Das
    Muster reist als Parameter, damit seine Prozentzeichen nicht mit den
    Platzhaltern des Treibers kollidieren.
    """
    return _query(db_cfg, """
        SELECT DISTINCT link_id AS ticket_id FROM entity_changes
        WHERE id > %s AND id <= %s AND link_type_id = %s
          AND changes LIKE %s
        """, (since_id, until_id, LINK_TYPE_TICKET,
              '%"field":"companyId"%'))


def fetch_ticket(db_cfg, ticket_id, content_limit=4000):
    """Die Vergleichsdaten eines Tickets.

    Liefert ein Dict (id, company_id, title, content, created, status_id,
    deleted),
    ein leeres Dict, wenn es das Ticket nicht (mehr) gibt - zusammengeführte
    Tickets verschwinden ganz aus der Tabelle -, oder None, wenn die
    Datenbank nicht verfügbar ist. Die Beschreibung wird schon hier
    gekappt: einzelne Mail-Tickets tragen mehrere hundert Kilobyte.
    """
    rows = _query(db_cfg, """
        SELECT ID AS id, firmenID AS company_id, ueberschrift AS title,
               LEFT(inhalt, %s) AS content, erstelltDatum AS created,
               statusID AS status_id, COALESCE(geloescht, 0) AS deleted
        FROM bug WHERE ID = %s
        """, (int(content_limit), ticket_id))
    if rows is None:
        return None
    return rows[0] if rows else {}


def open_company_tickets(db_cfg, company_id, exclude_id, limit=80,
                         content_limit=2200):
    """Die offenen Tickets einer Firma, neueste zuerst - ohne exclude_id.

    Offen heißt: nicht auf "erledigt" (bug.erledigtDatum ist in dieser
    Installation nicht gepflegt, es zählt allein der Status). Die
    Beschreibung kommt gekappt mit; wie viel davon ins Prompt geht,
    entscheidet die Duplikatprüfung je Stufe.
    """
    return _query(db_cfg, """
        SELECT b.ID AS id, b.firmenID AS company_id, b.ueberschrift AS title,
               LEFT(b.inhalt, %s) AS content, b.erstelltDatum AS created,
               s.name AS status
        FROM bug b
        LEFT JOIN bug_status s ON s.ID = b.statusID
        WHERE b.firmenID = %s AND b.statusID <> %s AND b.ID <> %s
          AND COALESCE(b.geloescht, 0) = 0
        ORDER BY b.ID DESC LIMIT %s
        """, (int(content_limit), company_id, STATUS_DONE, exclude_id,
              int(limit)))


def ticket_services(db_cfg, ticket_ids, text_limit=600):
    """Die Leistungen mehrerer Tickets in zeitlicher Reihenfolge.

    Liefert Zeilen (ticket_id, date, text); welche davon ins Prompt
    kommen (die ersten und letzten paar), entscheidet der Aufrufer.
    """
    ticket_ids = [int(ticket_id) for ticket_id in ticket_ids or []]
    if not ticket_ids:
        return []
    placeholders = ", ".join(["%s"] * len(ticket_ids))
    return _query(db_cfg, """
        SELECT bugID AS ticket_id, datum AS date,
               LEFT(text, %%s) AS text
        FROM leistungen
        WHERE bugID IN (%s) AND COALESCE(geloescht, 0) = 0
        ORDER BY bugID, datum, ID
        """ % placeholders, (int(text_limit), *ticket_ids))


def ticket_messages(db_cfg, ticket_ids, text_limit=1500):
    """Die Nachrichten der Praxis zu mehreren Tickets.

    Zwei Quellen in einer Abfrage:
    - eingehende Mails am Ticket (bug_mails -> mails, inbound = 'Y'). Die
      Tabelle mails hat kein Datum; es kommt aus dem Date-Header
      (mails_headers, Primärschlüssel mailID + headerName). Die
      Reihenfolge ergibt die Mail-ID - der Header ist die Uhr des
      Absenders. Ohne Klartextteil kommt das HTML (der Aufrufer macht Text
      daraus).
    - unsere Transkript-Kommentare: Kommentare stehen in posting mit
      typID 3, kommentarVonID ist das Ticket; beim Zusammenführen wandern
      sie ins Zielticket mit. Erkannt am Titel "Transkript: ...".

    Liefert Zeilen (ticket_id, kind "mail"|"voicemail", id, date, sender,
    subject, text) - oder None, wenn die Datenbank nicht verfügbar ist. Welche
    davon zählen (eigene Absender, Starface, Ursprungsmail), entscheidet
    der Aufrufer.
    """
    ticket_ids = [int(ticket_id) for ticket_id in ticket_ids or []]
    if not ticket_ids:
        return []
    placeholders = ", ".join(["%s"] * len(ticket_ids))
    rows = _query(db_cfg, """
        SELECT bm.bugID AS ticket_id, 'mail' AS kind, m.ID AS id,
               0 AS date, m.senderEMail AS sender, m.subject AS subject,
               LEFT(IF(m.bodyPlain <> '', m.bodyPlain, m.body), %%s) AS text,
               (SELECT h.headerValue FROM mails_headers h
                WHERE h.mailID = m.ID AND h.headerName = 'Date')
                   AS date_header
        FROM bug_mails bm
        JOIN mails m ON m.ID = bm.mailID
        WHERE bm.bugID IN (%s) AND m.inbound = 'Y'
        UNION ALL
        SELECT p.kommentarVonID, 'voicemail', p.ID, p.datum, '', '',
               LEFT(p.inhalt, %%s), NULL
        FROM posting p
        WHERE p.typID = %%s AND p.kommentarVonID IN (%s)
          AND p.ueberschrift LIKE %%s
        """ % (placeholders, placeholders),
        (int(text_limit), *ticket_ids, int(text_limit), POSTING_COMMENT,
         *ticket_ids, TRANSCRIPT_TITLE_PATTERN))
    for row in rows or []:
        header = row.pop("date_header", None)
        if row.get("kind") == "mail":
            row["date"] = mail_header_timestamp(header)
    return rows


def mail_header_timestamp(header):
    """Unix-Zeit aus einem Date-Header ("Wed, 25 Nov 2026 09:25:29 +0100");
    0, wenn er fehlt oder kaputt ist."""
    if not header:
        return 0
    try:
        return int(email.utils.parsedate_to_datetime(header).timestamp())
    except (TypeError, ValueError, IndexError, OverflowError):
        return 0


def phone_number_roles(db_cfg, number, company_id):
    """Prüft, wie eine (nationale) Rufnummer in TANSS hinterlegt ist.

    Die identify-Antwort sagt nur, WEN TANSS gefunden hat - nicht, ob die
    Nummer die Firmenzentrale ist oder ein eindeutiger persönlicher
    Anschluss. Das klärt dieser Blick in die Datenbank: verglichen werden
    reine Ziffernfolgen, damit 0711/000000 und 0711000000 gleich sind.

    Liefert (ist_firmennummer, [IDs aktiver Mitarbeiter mit genau dieser
    Nummer]) - oder None, wenn die Datenbank nicht verfügbar ist.
    """
    digits = re.sub(r"\D", "", number or "")
    if not digits:
        return (False, [])
    rows = _query(db_cfg, """
        SELECT COUNT(*) AS n FROM firmen
        WHERE ID = %s AND %s IN (
            REGEXP_REPLACE(CONCAT(COALESCE(vorwahl, ''), telefon),
                           '[^0-9]', ''),
            REGEXP_REPLACE(telnr, '[^0-9]', ''),
            REGEXP_REPLACE(telefax, '[^0-9]', ''),
            REGEXP_REPLACE(faxnr, '[^0-9]', ''))
        """, (company_id, digits))
    if rows is None:
        return None
    is_company_number = rows[0]["n"] > 0
    rows = _query(db_cfg, """
        SELECT ID FROM mitarbeiter
        WHERE aktiv = 'Y' AND %s IN (
            REGEXP_REPLACE(tel, '[^0-9]', ''),
            REGEXP_REPLACE(tel2, '[^0-9]', ''),
            REGEXP_REPLACE(mobil, '[^0-9]', ''),
            REGEXP_REPLACE(mobil2, '[^0-9]', ''),
            REGEXP_REPLACE(`private`, '[^0-9]', ''),
            REGEXP_REPLACE(persFaxNr, '[^0-9]', ''))
        """, (digits,))
    if rows is None:
        return None
    return is_company_number, [row["ID"] for row in rows]


def companies_by_kubez(db_cfg, kubez):
    """Firmen mit genau diesem KUBEZ (firmen.displayID; der Vergleich
    ignoriert Groß-/Kleinschreibung): Liste von Dicts (ID, sperre), leer
    ohne Treffer, None ohne DB."""
    kubez = (kubez or "").strip()
    if not kubez:
        return []
    return _query(db_cfg,
                  "SELECT ID, sperre FROM firmen WHERE displayID = %s",
                  (kubez,))


def company_contacts(db_cfg, company_id):
    """Die aktiven Ansprechpartner einer Firma: Liste von Dicts (id,
    vorname, nachname, funktion, email), leer ohne Firma, None ohne DB."""
    if not company_id:
        return []
    return _query(db_cfg, """
        SELECT m.ID AS id, m.vorname, m.nachname, m.funktion, m.email
        FROM mitarbeiter_firmen mf
        JOIN mitarbeiter m ON m.ID = mf.mitarbeiterID
        WHERE mf.firmenID = %s AND m.aktiv = 'Y'
        ORDER BY m.nachname, m.vorname""", (int(company_id),))


def fetch_assignment_labels(db_cfg, company_id=None, employee_id=None):
    """Anzeige-Beschriftungen für die Zuordnungszeile des Kommentars.

    Liefert (kubez, person): die Kurzbezeichnung der Firma
    (firmen.displayID) und die formatierte Person. Beides best-effort -
    None, wenn nicht ermittelbar; der Aufrufer hat Fallbacks.
    """
    kubez = None
    person = None
    if company_id:
        rows = _query(db_cfg,
                      "SELECT displayID FROM firmen WHERE ID = %s",
                      (company_id,))
        if rows:
            kubez = (rows[0].get("displayID") or "").strip() or None
    if employee_id:
        rows = _query(db_cfg, """
            SELECT a.kurz AS anrede, t.name AS titel,
                   m.vorname, m.nachname, m.funktion
            FROM mitarbeiter m
            LEFT JOIN anrede a ON a.ID = m.anredeID
            LEFT JOIN mitarbeiter_titel t ON t.ID = m.titelID
            WHERE m.ID = %s""", (employee_id,))
        if rows:
            person = format_person(rows[0])
    return kubez, person


def fetch_outage_labels(db_cfg, ticket_id, company_id=None,
                        employee_id=None):
    """Angaben für die Ausfall-Mail: kubez, company (voller Name), person
    und created (Anlagezeit des Tickets) - best-effort, None wenn nicht
    ermittelbar."""
    kubez, person = fetch_assignment_labels(db_cfg, company_id, employee_id)
    labels = {"kubez": kubez, "person": person, "company": None,
              "created": None}
    if company_id:
        rows = _query(db_cfg, "SELECT name FROM firmen WHERE ID = %s",
                      (company_id,))
        if rows:
            # firmen.name ist mehrzeilig: erst der Name, darunter Zusätze
            # ("Fachärzte für Allgemeinmedizin", "z. Hd. ...")
            lines = (rows[0].get("name") or "").strip().splitlines()
            labels["company"] = " ".join(lines[0].split()) if lines else None
    rows = _query(db_cfg, "SELECT erstelltDatum FROM bug WHERE ID = %s",
                  (ticket_id,))
    if rows:
        labels["created"] = rows[0].get("erstelltDatum")
    return labels


# -- Mail-Tickets: Ursprungsmail, Systemmails, Mailschleifen

# Header, an denen automatische Antworten und der Bezug einer Mail hängen.
# Der Vergleich in mails_headers ist nicht groß-/kleinschreibungsgenau
# (utf8mb4_unicode_ci), "Message-Id" passt also auch.
MAIL_HEADERS = ("Auto-Submitted", "In-Reply-To", "Message-ID", "Date",
                "X-Autoreply", "X-Autorespond", "Precedence")

_ORIGIN_MAIL_COLUMNS = """
        m.ID AS mail_id, m.senderEMail AS sender, m.subject AS subject,
        m.inbound AS inbound,
        LEFT(IF(m.bodyPlain <> '', m.bodyPlain, m.body), %s) AS text"""

# Eine Mail ist die Ursprungsmail ihres Tickets, wenn sie dort die
# kleinste Mail-ID trägt - aus ihr hat TANSS das Ticket angelegt.
_IS_FIRST_MAIL = ("m.ID = (SELECT MIN(first.mailID) FROM bug_mails first "
                  "WHERE first.bugID = bm.bugID)")


def _attach_headers(db_cfg, rows):
    """Hängt jeder Zeile ihr headers-Dict (Name klein geschrieben) an."""
    mail_ids = sorted({row["mail_id"] for row in rows or []})
    if not mail_ids:
        return rows
    marks = ", ".join(["%s"] * len(mail_ids))
    names = ", ".join(["%s"] * len(MAIL_HEADERS))
    headers = _query(db_cfg, """
        SELECT mailID AS mail_id, headerName AS name,
               LEFT(headerValue, 500) AS value
        FROM mails_headers
        WHERE mailID IN (%s) AND headerName IN (%s)
        """ % (marks, names), (*mail_ids, *MAIL_HEADERS))
    if headers is None:
        return None
    by_mail = {}
    for header in headers:
        by_mail.setdefault(header["mail_id"], {})[
            (header["name"] or "").lower()] = (header["value"] or "").strip()
    for row in rows:
        row["headers"] = by_mail.get(row["mail_id"], {})
    return rows


def max_mail_id(db_cfg):
    """Höchste Mail-ID; None, wenn DB nicht verfügbar."""
    rows = _query(db_cfg, "SELECT COALESCE(MAX(ID), 0) AS m FROM mails", ())
    return rows[0]["m"] if rows is not None else None


def mail_tickets_between(db_cfg, since_id, until_id):
    """Tickets, die eine eingehende Mail im ID-Fenster erzeugt hat."""
    return _query(db_cfg, """
        SELECT DISTINCT bm.bugID AS ticket_id
        FROM mails m
        JOIN bug_mails bm ON bm.mailID = m.ID
        WHERE m.ID > %%s AND m.ID <= %%s AND m.inbound = 'Y' AND %s
        """ % _IS_FIRST_MAIL, (since_id, until_id))


def origin_mails_between(db_cfg, since_id, until_id, text_limit=6000):
    """Wie mail_tickets_between, aber mit Mail und Ticket (Schleifen-Wache).

    Liefert Zeilen (ticket_id, company_id, created, mail_id, sender,
    subject, text, headers) in der Reihenfolge der Mail-IDs.
    """
    rows = _query(db_cfg, """
        SELECT bm.bugID AS ticket_id, b.firmenID AS company_id,
               b.erstelltDatum AS created, %s
        FROM mails m
        JOIN bug_mails bm ON bm.mailID = m.ID
        JOIN bug b ON b.ID = bm.bugID
        WHERE m.ID > %%s AND m.ID <= %%s AND m.inbound = 'Y' AND %s
        ORDER BY m.ID
        """ % (_ORIGIN_MAIL_COLUMNS, _IS_FIRST_MAIL),
        (int(text_limit), since_id, until_id))
    if rows is None:
        return None
    return _attach_headers(db_cfg, rows)


def fetch_origin_mail(db_cfg, ticket_id, text_limit=20000):
    """Die Mail, aus der ein Ticket entstand (die erste am Ticket).

    Liefert ein Dict (mail_id, sender, subject, inbound, text, headers),
    ein leeres Dict, wenn am Ticket keine Mail hängt, oder None, wenn die
    Datenbank nicht verfügbar ist. Ob das Ticket wirklich aus ihr entstand
    (und nicht von Hand angelegt wurde), zeigt erst der Vergleich mit
    Betreff und Beschreibung.
    """
    rows = _query(db_cfg, """
        SELECT %s
        FROM bug_mails bm
        JOIN mails m ON m.ID = bm.mailID
        WHERE bm.bugID = %%s
        ORDER BY m.ID LIMIT 1
        """ % _ORIGIN_MAIL_COLUMNS, (int(text_limit), ticket_id))
    if rows is None:
        return None
    if not rows:
        return {}
    rows = _attach_headers(db_cfg, rows)
    return rows[0] if rows is not None else None


def open_tickets_by_sender(db_cfg, company_id, sender, exclude_id, since,
                           text_limit=20000):
    """Offene Tickets einer Firma, die eine Mail dieses Absenders erzeugte.

    Für die Systemmail-Bündelung: Zeilen (id, created, subject, text) mit
    Betreff und Text der jeweiligen Ursprungsmail, älteste zuerst.
    """
    return _query(db_cfg, """
        SELECT b.ID AS id, b.erstelltDatum AS created, m.subject AS subject,
               LEFT(IF(m.bodyPlain <> '', m.bodyPlain, m.body), %s) AS text
        FROM bug b
        JOIN mails m ON m.ID = (SELECT MIN(first.mailID) FROM bug_mails first
                                WHERE first.bugID = b.ID)
        WHERE b.firmenID = %s AND b.statusID <> %s AND b.ID <> %s
          AND COALESCE(b.geloescht, 0) = 0 AND b.erstelltDatum >= %s
          AND m.inbound = 'Y' AND m.senderEMail = %s
        ORDER BY b.ID
        """, (int(text_limit), company_id, STATUS_DONE, exclude_id,
              int(since), sender))


def ticket_by_message_id(db_cfg, message_id, since):
    """Ticket der Mail mit dieser Message-ID; 0, wenn es keine gibt.

    mails_headers hat keinen Index auf dem Wert - eingegrenzt wird über
    die Zeit: mails_receivers.sent ist der Mail-Zeitpunkt und indiziert.
    None, wenn die Datenbank nicht verfügbar ist.
    """
    if not message_id:
        return 0
    rows = _query(db_cfg, """
        SELECT bm.bugID AS ticket_id
        FROM mails_receivers r
        JOIN mails_headers h ON h.mailID = r.mailID
                            AND h.headerName = 'Message-ID'
        JOIN bug_mails bm ON bm.mailID = h.mailID
        WHERE r.sent >= %s AND TRIM(h.headerValue) = %s
        ORDER BY bm.bugID LIMIT 1
        """, (int(since), message_id.strip()))
    if rows is None:
        return None
    return rows[0]["ticket_id"] if rows else 0


def known_message_ids(db_cfg, message_ids, since):
    """Welche dieser Message-IDs hat TANSS schon abgeholt? (Menge)"""
    message_ids = [value.strip() for value in message_ids or [] if value]
    if not message_ids:
        return set()
    marks = ", ".join(["%s"] * len(message_ids))
    rows = _query(db_cfg, """
        SELECT DISTINCT TRIM(h.headerValue) AS message_id
        FROM mails_receivers r
        JOIN mails_headers h ON h.mailID = r.mailID
                            AND h.headerName = 'Message-ID'
        WHERE r.sent >= %%s AND TRIM(h.headerValue) IN (%s)
        """ % marks, (int(since), *message_ids))
    if rows is None:
        return None
    return {row["message_id"] for row in rows}


def previous_ticket_of_sender(db_cfg, sender, before_id, since):
    """Das jüngste ältere Ticket desselben Mail-Absenders; 0 ohne Treffer.

    Für die Mailschleife: ist die erste automatische Antwort nicht über
    ihr In-Reply-To auflösbar (die Bestätigungsmails an Kunden stehen
    nicht in der Datenbank), dann antwortete sie auf die Bestätigung des
    Tickets, das derselbe Absender kurz zuvor ausgelöst hat.
    """
    rows = _query(db_cfg, """
        SELECT ID AS ticket_id FROM bug
        WHERE ID < %s AND erstelltDatum >= %s AND auftraggeberEmail = %s
          AND COALESCE(geloescht, 0) = 0
        ORDER BY ID DESC LIMIT 1
        """, (int(before_id), int(since), sender))
    if rows is None:
        return None
    return rows[0]["ticket_id"] if rows else 0


def reply_origin_ticket(db_cfg, mail_id, sender, reference, window_seconds,
                        known_seconds, slack_seconds=120):
    """Ticket, aus dem TANSS dem Absender kurz vor dessen Mail mail_id
    geschrieben hat - das Ticket, in das seine automatische Antwort
    gehört; 0 ohne Treffer, None ohne Datenbank.

    Gemessen wird an der Sendezeit der Antwort (Date-Header, steht in
    mails_receivers.sent), nicht an der Anlage ihres Tickets: Mailserver
    halten Auto-Antworten mitunter 20 Minuten zurück (#262994).
    reference ist ihr In-Reply-To. Steht die Mail, auf die sie antwortet,
    in der Datenbank (bis known_seconds zurück), war es keine Mail aus
    einem Ticket - deren Message-IDs legt TANSS nicht ab -, sondern eine
    eingegangene (etwa die Nachricht der Praxis über tele-x): kein
    Treffer.
    """
    rows = _query(db_cfg, """
        SELECT MIN(sent) AS sent FROM mails_receivers WHERE mailID = %s
        """, (int(mail_id),))
    if rows is None:
        return None
    sent = int((rows[0].get("sent") if rows else 0) or 0)
    if not sent:
        return 0
    if reference:
        known = ticket_by_message_id(db_cfg, reference,
                                     sent - int(known_seconds))
        if known is None:
            return None
        if known:
            return 0
    return outbound_ticket(db_cfg, [sender], sent + int(slack_seconds),
                           sent - int(window_seconds))


def inbound_mails_of_ticket(db_cfg, ticket_id, sender, limit=10,
                            text_limit=6000):
    """Die letzten eingegangenen Mails eines Absenders an einem Ticket:
    Liste von Dicts (subject, text), None ohne Datenbank.

    Für die Schleifen-Wache: Hängt dieselbe automatische Antwort schon am
    Ticket, braucht es sie kein zweites Mal.
    """
    return _query(db_cfg, """
        SELECT m.subject AS subject,
               LEFT(IF(m.bodyPlain <> '', m.bodyPlain, m.body), %s) AS text
        FROM bug_mails bm
        JOIN mails m ON m.ID = bm.mailID AND m.inbound = 'Y'
        WHERE bm.bugID = %s AND LOWER(m.senderEMail) = %s
        ORDER BY m.ID DESC LIMIT %s
        """, (int(text_limit), int(ticket_id),
              (sender or "").strip().lower(), int(limit)))


def outbound_ticket(db_cfg, recipients, before, since):
    """Ticket der letzten Mail, die TANSS zwischen since und before an
    einen dieser Empfänger geschickt hat; 0 ohne Treffer.

    Für die Mailschleife: Schreibt eine Kollegin dem Kunden aus einem
    Ticket, antwortet sein Autoresponder darauf - ohne Ticketnummer im
    Betreff, also als neues Ticket. Die Message-ID der ausgehenden Mail
    steht nicht in der Datenbank (das In-Reply-To führt ins Leere), wohl
    aber Empfänger und Versandzeit. Mehrere Empfänger, weil die Antwort
    auch von einer weitergeleiteten Adresse kommen kann. Eingangs-
    bestätigungen legt TANSS nicht ab; was hier gefunden wird, hat ein
    Mensch geschrieben.
    """
    recipients = sorted({(value or "").strip().lower()
                         for value in recipients or [] if value})
    if not recipients:
        return 0
    marks = ", ".join(["%s"] * len(recipients))
    rows = _query(db_cfg, """
        SELECT bm.bugID AS ticket_id
        FROM mails_receivers r
        JOIN mails m ON m.ID = r.mailID AND m.inbound = 'N'
        JOIN bug_mails bm ON bm.mailID = r.mailID
        WHERE r.sent >= %%s AND r.sent <= %%s AND LOWER(r.email) IN (%s)
        ORDER BY r.sent DESC, r.mailID DESC LIMIT 1
        """ % marks, (int(since), int(before), *recipients))
    if rows is None:
        return None
    return rows[0]["ticket_id"] if rows else 0
