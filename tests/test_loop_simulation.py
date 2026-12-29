"""
Usage: pytest tests/test_loop_simulation.py

Autor: SO, (c) abasoft GmbH 2026-12-23
Datei: test_loop_simulation.py
Beschreibung: Spielt ganze Mailschleifen durch (loop_simulation.py): TANSS,
              Postfach und Autoresponder sind nachgebildet, Wache und
              Auto-Antwort-Erledigung echt. Jeder Ablauf läuft mit
              verschiedenen Abständen zwischen dem Abruf von TANSS und dem
              Takt der Wache - davon hängt ab, wer eine Mail zuerst holt.
              Geprüft wird, was am Ende zählt: wie viele automatische
              Antworten zu Tickets wurden, ob ein Sammelticket und
              Hinweise entstanden und ob die Schleife steht.
Letzte Änderung: 2026-12-23
"""

import random

import pytest

from loop_simulation import JUNK, Responder, World

PRACTICE = "info@praxis.example"
SECOND = "rezeption@praxis.example"
HALF_HOUR = 1800


@pytest.fixture(params=[(0, 0), (13, 4), (27, 8), (41, 12), (55, 3)],
                ids=lambda phases: "abruf%d-wache%d" % phases)
def world(request, tmp_path):
    random.seed(1)
    fetch, guard = request.param
    return World(tmp_path, fetch_phase=fetch, guard_phase=guard)


def confixx(**options):
    """Wie Confixx: kein In-Reply-To, geliehene Message-ID."""
    return Responder(PRACTICE, headers=dict(JUNK), replies_to=False,
                     copies_message_id=True, **options)


def assert_stopped(world):
    """Niemand bekommt mehr eine Bestätigung, nichts bleibt offen."""
    before = world.confirmations
    world.run(HALF_HOUR)
    assert world.confirmations == before
    assert world.open_auto_tickets() == []


# -- Schleifen enden ---------------------------------------------------------

@pytest.mark.parametrize("responder", [
    Responder(PRACTICE), confixx(), confixx(copies=2)],
    ids=["header", "confixx", "confixx-doppelt"])
def test_loop_is_stopped_before_the_first_ticket(world, responder):
    world.add(responder)
    world.customer_writes(PRACTICE)
    world.run(HALF_HOUR)
    assert world.leaked <= 1 and world.collections == []
    assert_stopped(world)


def test_loop_without_reference_costs_one_ticket(world):
    """GMX und web.de setzen den Header, aber kein In-Reply-To: Erst das
    Ticket der ersten Antwort startet die Wache."""
    world.add(Responder(PRACTICE, replies_to=False))
    world.customer_writes(PRACTICE)
    world.run(HALF_HOUR)
    assert world.leaked == 1 and world.collections == []
    assert_stopped(world)


def test_loop_without_header_costs_two_tickets(world):
    world.add(Responder(PRACTICE, headers={}, replies_to=False))
    world.customer_writes(PRACTICE)
    world.run(HALF_HOUR)
    assert world.leaked == 2
    assert_stopped(world)


@pytest.mark.parametrize("delay", [50, 55])
def test_reply_just_before_the_fetch_does_not_escape_forever(world, delay):
    """Die Antwort trifft Runde für Runde kurz vor dem Abruf von TANSS
    ein. Mit festem 15-s-Takt lief diese Schleife endlos."""
    world.add(Responder(PRACTICE, delay=delay, replies_to=False))
    world.customer_writes(PRACTICE)
    world.run(HALF_HOUR)
    assert world.leaked <= 3
    assert_stopped(world)


def test_slow_loop_is_stopped(world):
    world.add(Responder(PRACTICE, delay=733, replies_to=False))
    world.customer_writes(PRACTICE)
    world.run(2 * 3600)
    assert world.leaked == 3
    assert len(world.deleted) == 1


def test_loop_during_an_outage_leaves_few_comments(world):
    world.add(Responder(PRACTICE))
    world.customer_writes(PRACTICE)
    world.run(5)
    world.service_up = False
    world.run(HALF_HOUR)
    world.start_service()
    world.service_up = True
    world.run(HALF_HOUR)
    assert len(world.collections) == 1 and len(world.notices) <= 2
    assert_stopped(world)


def test_restart_in_the_middle(world):
    world.add(Responder(PRACTICE, replies_to=False))
    world.customer_writes(PRACTICE)
    world.run(100)
    world.start_service()
    world.run(HALF_HOUR)
    assert world.leaked <= 2
    assert_stopped(world)


def test_loop_that_cannot_be_stopped_is_collected_with_one_comment(world):
    """Ohne Schreibrecht im Postfach (wie am 15.12.2026)."""
    world.graph_error = 403
    world.add(Responder(PRACTICE))
    world.customer_writes(PRACTICE)
    world.run(HALF_HOUR)
    assert world.leaked > 20
    collection, = world.collections
    assert "akuter Handlungsbedarf" in world.tickets[collection]["title"]
    assert len(world.auto_mails(collection)) >= world.leaked - 2
    assert len(world.notices) == 1


# -- keine Schleife ----------------------------------------------------------

def test_two_absent_people_are_no_loop(world):
    """#262408 am 22.12.2026: zwei Abwesenheitsnotizen auf eine Mail."""
    world.add(Responder(PRACTICE, limit=1),
              Responder(SECOND, subject="Abwesend",
                        text="Ich bin ab dem 4.1. wieder da.", limit=1))
    ticket = world.new_ticket()
    world.colleague_writes(ticket, PRACTICE, SECOND)
    world.run(HALF_HOUR)
    assert world.collections == [] and world.notices == []
    # beide Notizen hängen im Ticket der Kollegin, sonst bleibt nichts
    assert len(world.auto_mails(ticket)) == 2
    assert list(world.tickets) == [ticket]


def test_two_addresses_in_a_real_loop_get_one_notice(world):
    """#261188 am 22.12.2026: wie oben, aber beide antworten auch auf die
    Eingangsbestätigung."""
    world.add(Responder(PRACTICE),
              Responder(SECOND, subject="Rezepte",
                        text="Rezepte bitte telefonisch bestellen."))
    ticket = world.new_ticket()
    world.colleague_writes(ticket, PRACTICE, SECOND)
    world.run(HALF_HOUR)
    assert len(world.auto_mails(ticket)) == 2 and world.leaked == 2
    assert world.collections == [] and len(world.notices) == 1
    assert_stopped(world)


def test_replies_to_two_colleagues_stay_apart(world):
    world.add(Responder(PRACTICE))
    first, second = world.new_ticket(), world.new_ticket()
    world.colleague_writes(first, PRACTICE)
    world.run(150)
    world.colleague_writes(second, PRACTICE)
    world.run(HALF_HOUR)
    assert len(world.auto_mails(first)) == 1
    assert len(world.auto_mails(second)) == 1
    assert world.collections == []
    assert_stopped(world)


def test_customer_writing_twice_keeps_both_tickets(world):
    world.customer_writes(PRACTICE)
    world.run(240)
    world.customer_writes(PRACTICE)
    world.run(HALF_HOUR)
    assert len(world.tickets) == 2 and world.deleted == []
    assert world.collections == [] and world.notices == []


def test_restart_hours_later_starts_nothing(world):
    world.add(Responder(PRACTICE, limit=1, replies_to=False))
    world.customer_writes(PRACTICE)
    world.run(3600)
    world.responders[PRACTICE].limit = 2
    world.customer_writes(PRACTICE, subject="Telefon",
                          text="Bitte um Rückruf wegen der Telefonanlage.")
    world.run(3600)
    comments, tickets = list(world.comments), set(world.tickets)
    world.start_service()
    world.customer_writes("andere@praxis.example")
    world.run(HALF_HOUR)
    assert world.comments == comments and world.collections == []
    assert tickets <= set(world.tickets)
