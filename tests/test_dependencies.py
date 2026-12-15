"""
Usage: python -m pytest tests/test_dependencies.py

Autor: SO, (c) abasoft GmbH 2026-12-14
Datei: test_dependencies.py
Beschreibung: Prüft, dass die installierten Bibliotheken zueinander passen.
              Anlass: Ein frisch angelegtes venv zog PyAV 19, das den
              Aufruf von faster-whisper (metadata_errors) nicht mehr kennt -
              jede Sprachnachricht scheiterte beim Dekodieren.
Letzte Änderung: 2026-12-14
"""

import io
import wave

import pytest


def test_pyav_accepts_the_faster_whisper_call():
    av = pytest.importorskip("av")
    pytest.importorskip("faster_whisper")
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\0\0" * 800)
    buffer.seek(0)
    # So öffnet faster_whisper.audio.decode_audio die Datei.
    with av.open(buffer, mode="r", metadata_errors="ignore") as container:
        assert container.streams.audio
