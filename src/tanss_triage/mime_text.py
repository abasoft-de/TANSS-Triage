"""
Usage: from tanss_triage.mime_text import strip_mime, extract_attachments

Autor: SO, (c) abasoft GmbH 2026-12-02
Datei: mime_text.py
Beschreibung: Manche Systemmails (z. B. iRMC/RMManager) kommen so bei TANSS
              an, dass das ganze MIME-Gerüst im Mailtext landet: Part-
              Grenzen, Part-Header, quoted-printable-Kodierung und Anhänge
              als base64-Block - ein SystemReport.xml macht daraus schnell
              450 kB Zeichensalat. strip_mime() macht daraus wieder
              lesbaren Text, extract_attachments() holt die Anhänge als
              Dateien heraus.
              TANSS entfernt die Zeilenumbrüche der QP-Soft-Breaks, lässt
              aber das "=" stehen ("war=ning"). In QP ist ein "=" ohne zwei
              Hex-Ziffern dahinter immer ein solcher Rest.
Letzte Änderung: 2026-12-02
"""

import base64
import binascii
import os
import re
from dataclasses import dataclass

MIME_BOUNDARY = re.compile(r"^\s*--[\w.=+'()/:?-]{3,}\s*$")
MIME_HEADER = re.compile(r"^[ \t]*Content-[\w-]+:",
                         re.IGNORECASE | re.MULTILINE)
BASE64_LINE = re.compile(r"^[A-Za-z0-9+/]{40,}={0,2}$", re.MULTILINE)
QP_SOFT_BREAK = re.compile(r"=(?:\r?\n|(?![0-9A-Fa-f]{2}))")
QP_ESCAPES = re.compile(r"(?:=[0-9A-F]{2})+")
FILENAME = re.compile(r"""\b(?:file)?name\*?=\s*"?([^";\r\n]+)"?""",
                      re.IGNORECASE)

# Größer wird ein Anhang, den TANSS in den Text gekippt hat, kaum sein;
# alles darüber bleibt, wo es ist.
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024


@dataclass
class Attachment:
    file_name: str
    content_type: str
    data: bytes


def _decode_qp(match):
    raw = bytes.fromhex(match.group(0).replace("=", ""))
    return raw.decode("utf-8", errors="replace")


def has_mime_traces(text):
    """Trägt der Text MIME-Gerüst (Part-Header, base64-Blöcke)?"""
    text = text or ""
    return bool(MIME_HEADER.search(text) or BASE64_LINE.search(text))


def strip_mime(text):
    """Mailtext ohne MIME-Gerüst: Part-Grenzen und -Header fallen weg,
    base64-Parts (Anhänge) samt Inhalt, quoted-printable wird aufgelöst.
    Text ohne solche Spuren bleibt unverändert."""
    text = text or ""
    if not (has_mime_traces(text) or "quoted-printable" in text.lower()):
        return text
    kept = []
    preamble = []
    parts = _parts(text, preamble)
    for line in preamble:
        if not BASE64_LINE.match(line.strip()):
            kept.append(line)
    for part in parts:
        encoding = part["headers"].get("content-transfer-encoding",
                                       "").lower()
        if "base64" in encoding:
            continue
        body = "\n".join(part["lines"])
        if "quoted-printable" in encoding:
            body = QP_ESCAPES.sub(_decode_qp, QP_SOFT_BREAK.sub("", body))
        kept.extend(line for line in body.splitlines()
                    if not BASE64_LINE.match(line.strip()))
    if not parts and "quoted-printable" in text.lower():
        # QP ohne Part-Grenzen: nur die Kodierung auflösen
        kept = [line for line in QP_ESCAPES.sub(
                    _decode_qp, QP_SOFT_BREAK.sub("", text)).splitlines()
                if not (MIME_HEADER.match(line)
                        or BASE64_LINE.match(line.strip()))]
    return "\n".join(kept)


def _parts(text, preamble=None):
    """Zerlegt den Text an den Part-Grenzen in Parts (headers, lines,
    closed). closed heißt: eine weitere Grenze schließt den Part ab - ein
    Part, der am Textende abbricht, ist womöglich abgeschnitten. Zeilen
    vor der ersten Grenze landen in preamble."""
    parts = []
    current = None
    for line in (text or "").splitlines():
        if MIME_BOUNDARY.match(line):
            if current is not None:
                current["closed"] = True
            current = {"headers": {}, "lines": [], "in_headers": True,
                       "last": None, "closed": False}
            parts.append(current)
            continue
        if current is None:
            if preamble is not None:
                preamble.append(line)
            continue
        if current is None:
            continue
        if current["in_headers"]:
            if not line.strip():
                current["in_headers"] = False
            elif line[:1] in " \t" and current["last"]:
                # gefalteter Header (Fortsetzungszeile)
                key = current["last"]
                current["headers"][key] += " " + line.strip()
            elif ":" in line:
                key, value = line.split(":", 1)
                key = key.strip().lower()
                current["headers"][key] = value.strip()
                current["last"] = key
            else:
                current["in_headers"] = False
                current["lines"].append(line)
            continue
        current["lines"].append(line)
    return parts


def extract_attachments(text):
    """Die base64-kodierten Anhänge mit Dateinamen aus einem Mailtext.

    Nur Parts mit "Content-Transfer-Encoding: base64", einem Dateinamen
    und einer abschließenden Part-Grenze zählen; was sich nicht dekodieren
    lässt oder zu groß ist, fällt weg.
    """
    attachments = []
    for part in _parts(text):
        if not part["closed"]:
            # ohne abschließende Grenze womöglich abgeschnitten
            continue
        headers = part["headers"]
        if "base64" not in headers.get("content-transfer-encoding",
                                       "").lower():
            continue
        match = (FILENAME.search(headers.get("content-disposition", ""))
                 or FILENAME.search(headers.get("content-type", "")))
        if not match:
            continue
        name = os.path.basename(match.group(1).strip().replace("\\", "/"))
        if not name:
            continue
        payload = "".join(line.strip() for line in part["lines"])
        try:
            data = base64.b64decode(payload, validate=False)
        except (binascii.Error, ValueError):
            continue
        if not data or len(data) > MAX_ATTACHMENT_BYTES:
            continue
        content_type = (headers.get("content-type", "").split(";")[0].strip()
                        or "application/octet-stream")
        attachments.append(Attachment(name, content_type, data))
    return attachments
