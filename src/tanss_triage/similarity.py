"""
Usage: from tanss_triage.similarity import similarity_percent

Autor: SO, (c) abasoft GmbH 2026-11-30
Datei: similarity.py
Beschreibung: Vergleicht zwei Mailtexte darauf, ob sie "dieselbe Mail noch
              einmal" sind: Abwesenheitsnotizen einer Mailschleife und
              wiederkehrende Systemmeldungen (Monitoring, Backup) gleichen
              sich bis auf Zeitstempel, Zähler und Messwerte. Darum
              fallen vor dem Vergleich kurze Zahlen weg - samt den Trennern
              von Datum und Uhrzeit -, ebenso Warnbanner, zitierter Verlauf
              und Leerraum. Kennungen bleiben stehen (Seriennummern, lange
              Ziffernfolgen, Gerätenamen aus Buchstaben und Ziffern): zwei
              Geräte desselben Absenders sind nicht "dieselbe Mail".
              Verglichen wird wortweise; das ist bei Texten
              von einigen tausend Zeichen schnell genug und unempfindlich
              gegen Umbrüche.
Letzte Änderung: 2026-12-15
"""

import difflib
import re

from .duplicates import clean_mail_text, clip_text

# So viel vom bereinigten Text geht in den Vergleich. Monitoring-Mails
# hängen bis zu 500 kB Systemauszug an; das Gleichartige steht vorn.
COMPARE_LIMIT = 4000
# Rohtext wird vor dem Bereinigen grob gekappt, damit ein 500-kB-Körper
# nicht erst zeilenweise durch die Bereinigung läuft.
RAW_LIMIT = 40000

# Kurze Zahlen samt Datums-/Uhrzeit-Trennern und angehängter Einheit:
# "30.11.2026", "17:25:03", "2026-11-30", "23,5", "24C", "002". Nicht
# erfasst: Ziffernfolgen ab fünf Stellen (Seriennummern) und Ziffern in
# einem Wort ("EWCR003854", "X21015TCVQDD915") - das sind Kennungen.
NUMBERS = re.compile(
    r"(?<![A-Za-z0-9])\d{1,4}(?:[.:/,\-]\d{1,4})*[A-Za-z°%]{0,2}"
    r"(?![A-Za-z0-9])")
# Ab dieser Länge zählt ein Betreff als Anfang eines längeren.
MIN_PREFIX_CHARS = 20
# Nicht-ASCII-Zeichen und "?": TANSS speichert Mails ohne
# Zeichensatz-Angabe mit "?" statt Umlaut ("?ffnen"), Graph liefert
# dieselbe Mail richtig ("Öffnen"). Beides wird zu einem "?", sonst
# gliche die Mail im Postfach ihrer Kopie in TANSS nicht mehr.
NON_ASCII = re.compile(r"(?:[^\x00-\x7f]|\?)+")


def normalize_for_compare(text, limit=COMPARE_LIMIT):
    """Text für den Vergleich: ohne Banner, Zitat, Zahlen und Leerraum;
    Umlaute und andere Nicht-ASCII-Zeichen als "?"."""
    text = clean_mail_text((text or "")[:RAW_LIMIT])
    text = clip_text(text, 10 ** 7)
    text = NUMBERS.sub("#", text)
    text = NON_ASCII.sub("?", text)
    return " ".join(text.split()).casefold()[:limit]


def similarity_percent(first, second):
    """Wie gleich sind zwei Texte, 0 bis 100 (wortweise, Zahlen egal)?

    Zwei leere Texte gelten als gleich, ein leerer und ein voller nicht.
    """
    first = normalize_for_compare(first).split()
    second = normalize_for_compare(second).split()
    if first == second:
        return 100.0
    if not first or not second:
        return 0.0
    matcher = difflib.SequenceMatcher(None, first, second, autojunk=False)
    return matcher.ratio() * 100.0


def is_similar(first, second, percent):
    """Erreichen zwei Texte die Schwelle?

    Erst die billigen Obergrenzen des Vergleichers: sind die schon zu
    niedrig, braucht es den teuren Abgleich nicht.
    """
    first = normalize_for_compare(first).split()
    second = normalize_for_compare(second).split()
    if first == second:
        return True
    if not first or not second:
        return False
    threshold = float(percent) / 100.0
    matcher = difflib.SequenceMatcher(None, first, second, autojunk=False)
    if matcher.real_quick_ratio() < threshold:
        return False
    if matcher.quick_ratio() < threshold:
        return False
    return matcher.ratio() >= threshold


def subjects_match(first, second, percent):
    """Gleichen sich zwei Betreffs?

    Wie is_similar - zusätzlich zählt, wenn der eine der Anfang des
    anderen ist: manche Geräte hängen dem Betreff Einzelheiten an
    ("... Threshold Exceeded (Temperature Sensor 3, ...)"), und TANSS
    schneidet lange Betreffs ab.
    """
    if is_similar(first, second, percent):
        return True
    first = normalize_for_compare(first)
    second = normalize_for_compare(second)
    shorter, longer = sorted((first, second), key=len)
    return len(shorter) >= MIN_PREFIX_CHARS and longer.startswith(shorter)


def sender_matches(sender, patterns):
    """Passt die Absenderadresse auf eines der Muster (Teilstring, egal
    wie geschrieben)?"""
    sender = (sender or "").lower()
    return any(pattern.lower() in sender
               for pattern in patterns or () if pattern)
