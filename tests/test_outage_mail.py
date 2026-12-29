"""
Usage: pytest tests/test_outage_mail.py

Autor: SO, (c) abasoft GmbH 2026-12-23
Datei: test_outage_mail.py
Beschreibung: Prüft die Ausfall-Mail: Betreff und Inhalt (HTML und reiner
              Text), den Versand über TLS, SSL und RAW gegen einen kleinen
              SMTP-Server auf localhost, die Wiederholung, die Anbindung an
              Sprachnachrichten und Mails, die Konfiguration und
              --smtp-check.
Letzte Änderung: 2026-12-28
"""

import base64
import datetime
import ipaddress
import json
import smtplib
import socket
import ssl
import threading
from email import message_from_bytes, policy

import pytest

from tanss_triage import cli, db, outage_mail
from tanss_triage.config import Config, load_config
from tanss_triage.outage_mail import (MAX_ATTEMPTS, MAX_LOGIN_ATTEMPTS,
                                      SOURCE_MAIL, SOURCE_VOICEMAIL,
                                      OutageMailer, OutageReport,
                                      build_html, build_message,
                                      build_subject, build_text, item_key,
                                      send)
from tanss_triage.state import State
from tanss_triage.system_mails import is_automatic

from test_departments import _answer, _Llm, _TagClient
from test_mail_triage import OUTAGE_ANSWER, FakeLlm, _triager
from test_processor import (AUDIO_DOCUMENTS, IDENTIFY_EMPLOYEE,
                            STARFACE_HISTORY, STARFACE_TICKET, _config,
                            _processor)

RECIPIENTS = ["a@praxis-beispiel.example", "b@praxis-beispiel.example"]
SENDER = "alarm@praxis-beispiel.example"
PASSWORD = "nur-ein-test"


def _report(**fields):
    values = dict(ticket_id=5010, title="Server startet nicht -> RR",
                  text="Der Server startet nicht.\n\n- EVA geht nirgends",
                  url="https://tanss.example/index.php?a=1&bugID=5010",
                  kubez="MUSTER", company="Praxis Dr. Müller & Söhne",
                  person="Frau Meier", phone="07141 141210",
                  source=SOURCE_VOICEMAIL, created=1_796_000_000)
    values.update(fields)
    return OutageReport(**values)


def _cfg(**smtp):
    cfg = Config()
    cfg.outage.mail_recipients = list(RECIPIENTS)
    cfg.smtp.host = "127.0.0.1"      # "localhost" versucht erst IPv6 (2 s)
    cfg.smtp.username, cfg.smtp.password = SENDER, PASSWORD
    for name, value in smtp.items():
        setattr(cfg.smtp, name, value)
    return cfg


class Outbox:
    """Ersatz für send(); wirft die vorgegebenen Fehler der Reihe nach."""

    def __init__(self, *errors, refused=None):
        self.errors = list(errors)
        self.refused = refused or {}
        self.messages = []

    def __call__(self, settings, message):
        if self.errors:
            raise self.errors.pop(0)
        self.messages.append(message)
        return self.refused


def _mailer(tmp_path, outbox, cfg=None, client=None, labels=None):
    return OutageMailer(
        cfg or _cfg(), State(str(tmp_path / "mail.db")), client=client,
        labels_lookup=lambda *ids: labels or {"kubez": "MUSTER"},
        url_for=lambda ticket_id, company_id: "https://t/%d" % ticket_id,
        sender=outbox)


# -- Inhalt ------------------------------------------------------------------

def test_subject_names_the_customer():
    assert build_subject(_report()) == "TANSS-Triage: Praxisausfall bei MUSTER"
    assert build_subject(_report(kubez="", company="")) == (
        "TANSS-Triage: Praxisausfall (Kunde nicht zugeordnet)")
    # Zeilenumbrüche dürfen keine Header werden
    message = build_message(_report(kubez="X\r\nBcc: boese@x.example"),
                            SENDER, RECIPIENTS)
    assert message["Bcc"] is None


def test_text_and_html_carry_the_same_facts():
    text, formatted = build_text(_report()), build_html(_report())
    for fact in ("MUSTER", "Frau Meier", "07141 141210", "#5010",
                 "per Sprachnachricht", "- EVA geht nirgends"):
        assert fact in text and fact in formatted
    assert "Praxis Dr. Müller & Söhne" in text
    assert "Praxis Dr. Müller &amp; Söhne" in formatted
    assert 'href="tel:07141141210"' in formatted
    assert "a=1&amp;bugID=5010" in formatted


def test_foreign_text_is_escaped_in_html():
    formatted = build_html(_report(title="<script>x</script>",
                                   text="<img src=x>\nzweite Zeile"))
    assert "<script>" not in formatted and "<img" not in formatted
    assert "&lt;img src=x&gt;<br>" in formatted


def test_empty_facts_are_left_out():
    text = build_text(_report(person="", phone="", kubez="", company=""))
    assert "Gemeldet von" not in text and "Anrufnummer" not in text
    assert "nicht zugeordnet" in text


def test_message_is_html_with_plain_text_fallback():
    message = build_message(_report(), SENDER, RECIPIENTS)
    assert message.get_content_type() == "multipart/alternative"
    # Programme zeigen die letzte Fassung, die sie können
    assert [part.get_content_type() for part in message.iter_parts()] == [
        "text/plain", "text/html"]
    assert message["To"] == ", ".join(RECIPIENTS)
    # Kommt sie doch in TANSS an, löst sie keinen weiteren Alarm aus.
    assert is_automatic({"auto-submitted": message["Auto-Submitted"]})


# -- Versand -----------------------------------------------------------------

class SmtpServer(threading.Thread):
    """Nimmt auf localhost eine Mail an - gerade genug SMTP für smtplib."""

    def __init__(self, protocol, context=None):
        super().__init__(daemon=True)
        self.protocol, self.context = protocol, context
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = str(self.listener.getsockname()[1])
        self.login, self.recipients, self.data = None, [], b""
        self.encrypted = False

    def run(self):
        try:
            self._serve()
        except OSError:
            pass                    # der Client hat abgebrochen

    def _serve(self):
        connection, _ = self.listener.accept()
        if self.protocol == "SSL":
            connection = self._encrypt(connection)
        stream = connection.makefile("rwb")

        def reply(line):
            stream.write(line.encode() + b"\r\n")
            stream.flush()

        reply("220 test")
        while True:
            line = stream.readline().decode().strip()
            command = line.upper()
            if command.startswith("EHLO"):
                if self.protocol == "TLS" and not self.encrypted:
                    reply("250-test\r\n250 STARTTLS")
                else:
                    reply("250-test\r\n250 AUTH PLAIN")
            elif command == "STARTTLS":
                reply("220 los")
                connection = self._encrypt(connection)
                stream = connection.makefile("rwb")
            elif command.startswith("AUTH PLAIN"):
                self.login = base64.b64decode(line.split()[2]).decode()
                reply("235 ok")
            elif command.startswith("RCPT"):
                self.recipients.append(line[8:].strip("<>"))
                reply("250 ok")
            elif command == "DATA":
                reply("354 los")
                while (chunk := stream.readline()) != b".\r\n":
                    self.data += chunk
                reply("250 ok")
            elif command == "QUIT" or not line:
                reply("221 bye")
                return
            else:
                reply("250 ok")

    def _encrypt(self, connection):
        self.encrypted = True
        return self.context.wrap_socket(connection, server_side=True)


@pytest.fixture(scope="module")
def certificate(tmp_path_factory):
    """Selbst signiertes Zertifikat für localhost: (Zertifikat, Schlüssel)."""
    x509 = pytest.importorskip("cryptography.x509")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME,
                                         "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    day = datetime.timedelta(days=1)
    signed = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
              .public_key(key.public_key())
              .serial_number(x509.random_serial_number())
              .not_valid_before(now - day).not_valid_after(now + day)
              .add_extension(x509.SubjectAlternativeName(
                  [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                  critical=False)
              .sign(key, hashes.SHA256()))
    folder = tmp_path_factory.mktemp("tls")
    (folder / "cert.pem").write_bytes(
        signed.public_bytes(serialization.Encoding.PEM))
    (folder / "key.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    return str(folder / "cert.pem"), str(folder / "key.pem")


def _server(protocol, certificate):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*certificate)
    server = SmtpServer(protocol, context)
    server.start()
    return server


@pytest.mark.parametrize("protocol", ["TLS", "SSL", "RAW"])
def test_mail_is_sent_over_each_protocol(monkeypatch, certificate, protocol):
    trusted = ssl.create_default_context(cafile=certificate[0])
    monkeypatch.setattr(outage_mail.ssl, "create_default_context",
                        lambda: trusted)
    server = _server(protocol, certificate)
    cfg = _cfg(protocol=protocol, port=server.port)
    assert send(cfg.smtp, build_message(_report(), SENDER, RECIPIENTS)) == {}
    server.join(5)
    assert server.encrypted is (protocol != "RAW")
    assert server.login == "\0%s\0%s" % (SENDER, PASSWORD)
    assert server.recipients == RECIPIENTS
    received = message_from_bytes(server.data, policy=policy.default)
    assert received["Subject"] == "TANSS-Triage: Praxisausfall bei MUSTER"
    assert "Müller & Söhne" in received.get_body(("plain",)).get_content()
    assert "Müller &amp; Söhne" in received.get_body(("html",)).get_content()


def test_untrusted_certificate_gets_no_password(certificate):
    server = _server("TLS", certificate)
    cfg = _cfg(port=server.port)
    with pytest.raises(ssl.SSLCertVerificationError):
        send(cfg.smtp, build_message(_report(), SENDER, RECIPIENTS))
    assert server.login is None


def test_server_without_starttls_gets_no_password(certificate):
    server = _server("RAW", certificate)
    cfg = _cfg(port=server.port, protocol="TLS")
    with pytest.raises(smtplib.SMTPNotSupportedError):
        send(cfg.smtp, build_message(_report(), SENDER, RECIPIENTS))
    assert server.login is None


# -- Einmal je Ticket, Wiederholung ------------------------------------------

def test_one_mail_per_ticket(tmp_path):
    outbox = Outbox()
    mailer = _mailer(tmp_path, outbox)
    mailer.notify(5010, "Server weg", "Text")
    mailer.notify(5010, "Server weg", "Text")
    mailer.notify(5011, "Server weg", "Text")
    assert len(outbox.messages) == 2


def test_no_recipients_or_switched_off_sends_nothing(tmp_path):
    for change in ({"mail_recipients": []}, {"enabled": False}):
        cfg = _cfg()
        for name, value in change.items():
            setattr(cfg.outage, name, value)
        outbox = Outbox()
        mailer = _mailer(tmp_path, outbox, cfg)
        mailer.notify(5010, "Server weg", "Text")
        assert outbox.messages == [] and mailer.due_tickets() == []


def test_passwords_are_masked(tmp_path):
    outbox = Outbox()
    _mailer(tmp_path, outbox).notify(5010, "Server weg",
                                     "Passwort: Geheim123!")
    assert "Geheim123" not in outbox.messages[0].as_string()


def test_failed_mail_is_retried_with_all_facts(tmp_path, monkeypatch):
    monkeypatch.setattr(outage_mail, "RETRY_SECONDS", 0)
    outbox = Outbox(ConnectionRefusedError("weg"))
    mailer = _mailer(tmp_path, outbox)
    mailer.notify(5010, "Server weg", "Text", phone="07141 1")
    assert outbox.messages == [] and mailer.due_tickets() == [5010]
    mailer.retry(5010)
    mailer.retry(5010)              # doppelt eingereiht
    (message,) = outbox.messages
    assert "07141 1" in message.get_body(("plain",)).get_content()
    assert mailer.due_tickets() == []


def test_retry_waits_a_moment(tmp_path):
    mailer = _mailer(tmp_path, Outbox(ConnectionRefusedError("weg")))
    mailer.notify(5010, "Server weg", "Text")
    assert mailer.due_tickets() == []


def test_retry_after_a_restart_reads_the_ticket(tmp_path, monkeypatch):
    monkeypatch.setattr(outage_mail, "RETRY_SECONDS", 0)
    _mailer(tmp_path, Outbox(OSError("weg"))).notify(5010, "x", "y")

    class Client:
        def get_ticket(self, ticket_id):
            return {"title": "PRAXISAUSFALL !! Server weg",
                    "content": "Nichts geht mehr.", "companyId": 7}

    outbox = Outbox()
    mailer = _mailer(tmp_path, outbox, client=Client())
    mailer.retry(5010)
    text = outbox.messages[0].get_body(("plain",)).get_content()
    assert "#5010 – Server weg" in text and "Nichts geht mehr." in text


@pytest.mark.parametrize("error, attempts", [
    (OSError("weg"), MAX_ATTEMPTS),
    (smtplib.SMTPAuthenticationError(535, b"falsch"), MAX_LOGIN_ATTEMPTS)])
def test_gives_up_eventually(tmp_path, monkeypatch, caplog, error, attempts):
    monkeypatch.setattr(outage_mail, "RETRY_SECONDS", 0)
    outbox = Outbox(*[error] * 50)
    mailer = _mailer(tmp_path, outbox)
    mailer.notify(5010, "Server weg", "Text")
    while mailer.due_tickets():
        mailer.retry(5010)
    assert 50 - len(outbox.errors) == attempts
    assert "endgültig nicht verschickt" in caplog.text


def test_partly_refused_recipients_are_logged(tmp_path, caplog):
    refused = {RECIPIENTS[1]: (550, b"unbekannt")}
    mailer = _mailer(tmp_path, Outbox(refused=refused))
    mailer.notify(5010, "Server weg", "Text")
    assert "abgelehnt: %s" % RECIPIENTS[1] in caplog.text
    assert mailer.state.is_done(item_key(5010))


def test_dry_run_sends_nothing(tmp_path):
    cfg, outbox = _cfg(), Outbox()
    cfg.dry_run = True
    mailer = _mailer(tmp_path, outbox, cfg)
    mailer.notify(5010, "Server weg", "Text")
    assert outbox.messages == [] and not mailer.state.is_done(item_key(5010))


# -- Anbindung ---------------------------------------------------------------

def _voicemail(tmp_path, answer, client=None):
    outbox = Outbox()
    client = client or _TagClient(AUDIO_DOCUMENTS, STARFACE_HISTORY,
                                  dict(STARFACE_TICKET),
                                  identify=IDENTIFY_EMPLOYEE)
    processor = _processor(_config(tmp_path), client, llm=_Llm(answer))
    processor.outage_mailer = _mailer(tmp_path, outbox)
    return processor, outbox


def test_voicemail_outage_sends_a_mail(tmp_path):
    processor, outbox = _voicemail(tmp_path, _answer(praxisausfall=True))
    processor.process_ticket(4711)
    text = outbox.messages[0].get_body(("plain",)).get_content()
    assert "#4711 – Server nicht erreichbar" in text
    assert "Nichts geht mehr." in text and "Anrufnummer:" in text
    assert SOURCE_VOICEMAIL in text


def test_normal_voicemail_sends_no_mail(tmp_path):
    processor, outbox = _voicemail(tmp_path, _answer(praxisausfall=False))
    processor.process_ticket(4711)
    assert outbox.messages == []


def test_mail_goes_out_even_if_tanss_fails(tmp_path):
    class Broken(_TagClient):
        def post_comment(self, *args, **kwargs):
            raise RuntimeError("TANSS weg")

    client = Broken(AUDIO_DOCUMENTS, STARFACE_HISTORY, dict(STARFACE_TICKET),
                    identify=IDENTIFY_EMPLOYEE)
    processor, outbox = _voicemail(tmp_path, _answer(praxisausfall=True),
                                   client)
    with pytest.raises(RuntimeError):
        processor.process_ticket(4711)
    assert len(outbox.messages) == 1


def test_failing_mail_does_not_stop_the_ticket(tmp_path):
    processor, outbox = _voicemail(tmp_path, _answer(praxisausfall=True))
    outbox.errors = [OSError("weg")]
    processor.process_ticket(4711)
    assert processor.client.updates and processor.client.added_tags == [53]


def test_mail_ticket_outage_sends_a_mail(tmp_path):
    triager, client, _ = _triager(tmp_path, FakeLlm(OUTAGE_ANSWER))
    outbox = Outbox()
    triager.outage_mailer = _mailer(tmp_path, outbox)
    triager.process_ticket(5010)
    text = outbox.messages[0].get_body(("plain",)).get_content()
    assert "Absender:" in text and SOURCE_MAIL in text
    assert client.updates


def test_mail_outage_switched_off_sends_no_mail(tmp_path):
    triager, _, _ = _triager(tmp_path, FakeLlm(OUTAGE_ANSWER))
    outbox = Outbox()
    triager.outage_mailer = _mailer(tmp_path, outbox)
    triager.cfg.outage.mail_tickets = False
    triager.process_ticket(5010)
    assert outbox.messages == []


def test_labels_use_the_first_line_of_the_company_name(monkeypatch):
    def query(db_cfg, sql, parameters=()):
        if "displayID" in sql:
            return [{"displayID": "MUSTER"}]
        if "FROM firmen" in sql:
            return [{"name": "Praxis  Dr. Muster\r\nFachärzte für Muster"}]
        return [{"erstelltDatum": 1_796_000_000}] if "FROM bug" in sql else []

    monkeypatch.setattr(db, "_query", query)
    assert db.fetch_outage_labels(None, 5010, 7) == {
        "kubez": "MUSTER", "company": "Praxis Dr. Muster", "person": None,
        "created": 1_796_000_000}
    # Datenbank weg: Die Mail geht trotzdem hinaus, nur ohne diese Angaben
    monkeypatch.setattr(db, "_query", lambda *args: None)
    assert not any(db.fetch_outage_labels(None, 5010, 7, 8).values())


# -- Konfiguration und --smtp-check ------------------------------------------

def test_smtp_account_comes_from_the_environment_only(tmp_path, monkeypatch):
    for name in ("HOST", "PORT", "PROTOCOL", "USERNAME", "PASSWORD", "FROM"):
        monkeypatch.setenv("SMTP_" + name, "")
    monkeypatch.setenv("SMTP_HOST", "mail.example")
    monkeypatch.setenv("SMTP_PROTOCOL", "ssl")
    monkeypatch.setenv("SMTP_USERNAME", SENDER)
    monkeypatch.setenv("SMTP_PASSWORD", "aus-der-env")
    path = tmp_path / "config.toml"
    path.write_text('[outage]\nmail_recipients = %s\n[smtp]\n'
                    'password = "aus-dem-toml"\n' % json.dumps(RECIPIENTS),
                    encoding="utf-8")
    cfg = load_config(str(path), str(tmp_path / "fehlt.env"))
    assert cfg.smtp.password == "aus-der-env"
    assert (cfg.smtp.protocol, cfg.smtp.resolved_port()) == ("SSL", 465)
    assert cfg.smtp.resolved_sender() == SENDER
    assert cfg.smtp_problems() == []


@pytest.mark.parametrize("smtp, expected", [
    ({"host": ""}, "SMTP_HOST"), ({"protocol": "HTTP"}, "SMTP_PROTOCOL"),
    ({"port": "abc"}, "SMTP_PORT"), ({"port": "70000"}, "SMTP_PORT"),
    ({"password": ""}, "gehören zusammen"),
    ({"username": "konto1"}, "SMTP_FROM")])
def test_incomplete_account_is_reported(smtp, expected):
    cfg = _cfg(**smtp)
    problems = "\n".join(cfg.smtp_problems()).replace("\n", " ")
    assert expected in problems and PASSWORD not in problems
    assert expected in " ".join(cfg.check())
    cfg.outage.mail_recipients = []         # Ausfall-Mail aus: egal
    assert expected not in " ".join(cfg.check())


@pytest.mark.parametrize("recipients, expected", [
    ("a@x.example", "Liste"), (["kein-at"], "keine Mailadresse"),
    (["TANSS@abasoft.de"], "würde ein Ticket")])
def test_bad_recipients_are_reported(recipients, expected):
    cfg = _cfg()
    cfg.outage.mail_recipients = recipients
    assert expected in " ".join(cfg.check())


def test_smtp_check_sends_a_marked_test_mail(monkeypatch, capsys):
    outbox = Outbox()
    monkeypatch.setattr(cli, "send", outbox)
    cfg = _cfg()
    cfg.tanss.base_url = "https://tanss.example/backend"
    assert cli.smtp_check(cfg) == 0
    (message,) = outbox.messages
    assert message["Subject"].startswith("[TEST] ")
    plain = message.get_body(("plain",)).get_content()
    assert "kein Ausfall" in plain and "#263334" in plain
    # der Link führt zum erledigten Testticket, nicht nur zur Startseite
    link = ("https://tanss.example/index.php?section=bug&sub=view"
            "&neueFirma=100000&bugID=263334")
    assert link in plain
    formatted = message.get_body(("html",)).get_content()
    assert link.replace("&", "&amp;") in formatted
    assert RECIPIENTS[0] in capsys.readouterr().out


def test_smtp_check_dry_run_only_logs_in(monkeypatch, certificate, capsys):
    server = _server("RAW", certificate)
    cfg = _cfg(protocol="RAW", port=server.port)
    cfg.dry_run = True
    assert cli.smtp_check(cfg) == 0
    server.join(5)
    assert server.login and server.data == b""
    assert "keine Mail" in capsys.readouterr().out


def test_smtp_check_reports_errors(monkeypatch, capsys):
    monkeypatch.setattr(cli, "send", Outbox(
        smtplib.SMTPAuthenticationError(535, b"falsch")))
    assert cli.smtp_check(_cfg()) == 1
    assert "535" in capsys.readouterr().err
