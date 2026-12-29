"""
Usage: pytest tests/test_config.py

Autor: SO, (c) abasoft GmbH 2026-09-10
Datei: test_config.py
Beschreibung: Prüft Laden, Defaults und Validierung der Konfiguration.
Letzte Änderung: 2026-12-23
"""

import os

from tanss_triage import _find_base_dir
from tanss_triage.config import Config, load_config


def test_base_dir_prefers_explicit_home(tmp_path):
    # 1. TANSS_TRIAGE_HOME gewinnt immer
    assert _find_base_dir({"TANSS_TRIAGE_HOME": str(tmp_path)}) \
        == str(tmp_path)
    # 2. Ohne Override läuft dieser Test im editierbaren Quellbaum -
    #    dort liegt die VERSION-Datei
    import os
    assert os.path.isfile(os.path.join(_find_base_dir({}), "VERSION"))


def _clean_env(monkeypatch):
    for name in ("TANSS_BASE_URL", "TANSS_USERNAME", "TANSS_PASSWORD",
                 "ANTHROPIC_API_KEY", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def test_defaults_without_files(tmp_path, monkeypatch):
    _clean_env(monkeypatch)
    cfg = load_config(config_path=str(tmp_path / "gibtsnicht.toml"),
                      env_path=str(tmp_path / "gibtsnicht.env"))
    assert cfg.polling.interval_seconds == 60
    assert cfg.whisper.model == "large-v3"
    assert "wav" in cfg.audio.extensions
    assert cfg.llm.resolved_provider() == "none"      # kein Key gesetzt
    # Pflichtwerte fehlen -> check() meldet das
    assert any("TANSS_USERNAME" in problem for problem in cfg.check())


def test_reads_toml_and_env(tmp_path, monkeypatch):
    _clean_env(monkeypatch)
    toml = tmp_path / "config.toml"
    toml.write_text("""
[polling]
interval_seconds = 120
initial_lookback_minutes = 15

[whisper]
model = "small"

[llm]
provider = "openai_compatible"
base_url = "http://localhost:11434/v1"
""", encoding="utf-8")
    env = tmp_path / ".env"
    env.write_text("TANSS_USERNAME=api\nTANSS_PASSWORD=pw\n"
                   "LLM_API_KEY=lokal\n", encoding="utf-8")

    cfg = load_config(config_path=str(toml), env_path=str(env))
    assert cfg.polling.interval_seconds == 120
    assert cfg.polling.initial_lookback_minutes == 15
    assert cfg.whisper.model == "small"
    assert cfg.llm.resolved_provider() == "openai_compatible"
    assert cfg.llm.api_key == "lokal"
    assert cfg.check() == []


def test_anthropic_auto_selection(tmp_path, monkeypatch):
    _clean_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv("TANSS_USERNAME", "api")
    monkeypatch.setenv("TANSS_PASSWORD", "pw")
    cfg = load_config(config_path=str(tmp_path / "x.toml"),
                      env_path=str(tmp_path / "x.env"))
    assert cfg.llm.resolved_provider() == "anthropic"
    assert cfg.check() == []


def test_duplicates_defaults_and_overrides(tmp_path, monkeypatch):
    _clean_env(monkeypatch)
    cfg = load_config(config_path=str(tmp_path / "x.toml"),
                      env_path=str(tmp_path / "x.env"))
    assert cfg.duplicates.enabled is True
    assert cfg.duplicates.tag_id == 181
    assert cfg.duplicates.exclude_company_ids == [100000]
    assert cfg.duplicates.max_matches == 3

    toml = tmp_path / "config.toml"
    toml.write_text("[duplicates]\nenabled = false\ntag_id = 0\n"
                    "exclude_company_ids = [100000, 2261]\n"
                    "services_head = 2\n", encoding="utf-8")
    cfg = load_config(config_path=str(toml),
                      env_path=str(tmp_path / "x.env"))
    assert cfg.duplicates.enabled is False
    assert cfg.duplicates.tag_id == 0
    assert cfg.duplicates.exclude_company_ids == [100000, 2261]
    assert cfg.duplicates.services_head == 2
    assert cfg.duplicates.services_tail == 3          # Default bleibt


def test_unknown_toml_keys_are_ignored(tmp_path, monkeypatch):
    _clean_env(monkeypatch)
    toml = tmp_path / "config.toml"
    toml.write_text("[polling]\ninterval_seconds = 30\n"
                    "neuer_schalter = true\n", encoding="utf-8")
    cfg = load_config(config_path=str(toml),
                      env_path=str(tmp_path / "x.env"))
    assert cfg.polling.interval_seconds == 30



def test_new_sections_have_defaults(tmp_path):
    cfg = load_config(config_path=str(tmp_path / "fehlt.toml"),
                      env_path=str(tmp_path / "fehlt.env"))
    assert cfg.mail_triage.enabled and cfg.mail_triage.content_limit == 6000
    assert cfg.empty_voicemail.support_type_id == 55
    assert cfg.empty_voicemail.duration_minutes == 0
    assert cfg.empty_voicemail.accounting_type_id == 1
    assert cfg.empty_voicemail.internal is True
    assert cfg.empty_voicemail.max_seconds == 10
    assert cfg.system_mails.similarity_percent == 90
    assert "kunde@tele-x.abasoft-gmbh.de" in cfg.system_mails.exclude_senders
    # erkennen und zusammenführen ja, abfangen erst mit Graph
    assert cfg.mail_loop.enabled is True
    assert cfg.mail_loop.intercept is False
    assert cfg.mail_loop.watch_minutes == 10
    assert cfg.graph.mailbox == "tanss@abasoft.de"
    assert cfg.mail_assignment.enabled is True
    assert cfg.mail_triage.assign_person is True
    assert cfg.mail_assignment.kubez_labels == ["Kubez aus System"]
    assert cfg.mail_assignment.name_labels == ["Name"]


def test_new_sections_are_read_from_toml(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        '[mail_triage]\nenabled = false\n'
        '[empty_voicemail]\nmax_seconds = 6\nduration_minutes = 5\n'
        '[system_mails]\nsimilarity_percent = 85\nsenders = ["@x.example"]\n'
        '[graph]\ntenant_id = "t-1"\nclient_id = "c-1"\n'
        'private_key_file = "schluessel.pem"\n'
        '[mail_loop]\nwatch_minutes = 5\npoll_interval_seconds = 20\n'
        # altes Schlüsselwort aus der Quarantäne-Zeit: stört nicht
        'quarantine_folder = "Q"\n'
        '[mail_assignment]\nenabled = false\n'
        'name_labels = ["Ansprechpartner"]\n',
        encoding="utf-8")
    cfg = load_config(config_path=str(path),
                      env_path=str(tmp_path / "fehlt.env"))
    assert cfg.mail_triage.enabled is False
    assert cfg.empty_voicemail.max_seconds == 6
    assert cfg.empty_voicemail.duration_minutes == 5
    assert cfg.system_mails.similarity_percent == 85
    assert cfg.system_mails.senders == ["@x.example"]
    assert cfg.graph.tenant_id == "t-1" and cfg.graph.client_id == "c-1"
    # relative Schlüsselpfade hängen am Projektstamm
    assert os.path.isabs(cfg.graph.private_key_file)
    assert cfg.graph.private_key_file.endswith("schluessel.pem")
    assert cfg.mail_loop.watch_minutes == 5
    assert cfg.mail_loop.poll_interval_seconds == 20
    assert not hasattr(cfg.mail_loop, "quarantine_folder")
    assert cfg.mail_assignment.enabled is False
    assert cfg.mail_assignment.name_labels == ["Ansprechpartner"]


def test_mail_loop_needs_graph_settings_only_to_intercept(tmp_path):
    cfg = Config()
    cfg.tanss.username = cfg.tanss.password = "x"
    cfg.llm.provider = "none"
    cfg.graph.private_key_file = str(tmp_path / "fehlt.pem")
    cfg.graph.certificate_file = str(tmp_path / "fehlt-auch.pem")
    assert cfg.mail_loop.enabled and cfg.check() == []
    cfg.mail_loop.intercept = True
    cfg.graph.private_key_file = str(tmp_path / "fehlt.pem")
    cfg.graph.certificate_file = str(tmp_path / "fehlt-auch.pem")
    problems = "\n".join(cfg.check())
    assert "[graph] tenant_id fehlt" in problems
    assert "[graph] client_id fehlt" in problems
    assert "private_key_file nicht gefunden" in problems
    assert "certificate_file nicht gefunden" in problems


def _intercepting_config(tmp_path):
    cfg = Config()
    cfg.tanss.username = cfg.tanss.password = "x"
    cfg.llm.provider = "none"
    cfg.mail_loop.intercept = True
    cfg.graph.tenant_id = "t-1"
    cfg.graph.client_id = "c-1"
    cfg.graph.private_key_file = str(tmp_path / "fehlt.pem")
    cfg.graph.certificate_file = str(tmp_path / "fehlt-auch.pem")
    return cfg


def test_client_secret_replaces_the_certificate(tmp_path):
    cfg = _intercepting_config(tmp_path)
    cfg.graph.client_secret = "geheim"
    assert cfg.check() == []


def test_client_secret_comes_only_from_the_environment(tmp_path,
                                                       monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('[graph]\nclient_secret = "aus-der-toml"\n',
                    encoding="utf-8")
    monkeypatch.delenv("GRAPH_CLIENT_SECRET", raising=False)
    cfg = load_config(config_path=str(path),
                      env_path=str(tmp_path / "fehlt.env"))
    assert cfg.graph.client_secret == ""
    monkeypatch.setenv("GRAPH_CLIENT_SECRET", "aus-der-env")
    cfg = load_config(config_path=str(path),
                      env_path=str(tmp_path / "fehlt.env"))
    assert cfg.graph.client_secret == "aus-der-env"


def test_mailbox_poll_must_beat_the_tanss_fetch(tmp_path):
    cfg = _intercepting_config(tmp_path)
    cfg.graph.client_secret = "geheim"
    assert cfg.mail_loop.poll_interval_seconds == 15
    assert cfg.mail_loop.tanss_fetch_seconds == 60
    cfg.mail_loop.poll_interval_seconds = 5
    assert "mindestens 10" in "\n".join(cfg.check())
    cfg.mail_loop.poll_interval_seconds = 45
    assert "höchstens die Hälfte" in "\n".join(cfg.check())
    cfg.mail_loop.tanss_fetch_seconds = 360
    assert cfg.check() == []
    # Während einer Wache darf es öfter sein, aber nicht beliebig oft
    assert cfg.mail_loop.watch_poll_seconds == 5
    for seconds in (1, 60):
        cfg.mail_loop.watch_poll_seconds = seconds
        assert "watch_poll_seconds" in "\n".join(cfg.check())


def test_version_file_matches_pyproject():
    """Die Startzeile liest VERSION, pip die pyproject.toml - beide müssen
    gleich lauten (0.13.0 und 0.13.1 meldeten sich noch als 0.12.0)."""
    import re
    base = _find_base_dir({})
    with open(os.path.join(base, "VERSION"), encoding="utf-8") as handle:
        version = handle.read().strip()
    with open(os.path.join(base, "pyproject.toml"), encoding="utf-8") as handle:
        declared = re.search(r'(?m)^version = "([^"]+)"', handle.read()).group(1)
    assert version == declared
