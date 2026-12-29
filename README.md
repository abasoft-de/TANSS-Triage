# TANSS-Triage

Transkribiert Sprachnachrichten aus TANSS-Tickets mit lokalem Whisper und
bereitet Starface-Voicemail-Tickets automatisch auf: Transkript als
Kommentar, Betreff und Beschreibung per LLM, Firma und Melder per
Rufnummernvergleich. Außerdem markiert es **potenzielle Ticket-Duplikate**
beim selben Kunden, ordnet Mail-Tickets **Firma und Person** zu (EVA-Formular
per KUBEZ und Namensfeld, sonst per LLM), bereitet **Mail-Tickets** genauso
auf, schließt **leere
Sprachnachrichten**, bündelt **gleichartige Systemmails** und räumt
**Mailschleifen** mit Autorespondern auf (mit Graph-Zugang stoppt es sie
auch).

Version: siehe [VERSION](VERSION) - Änderungen: [CHANGELOG.md](CHANGELOG.md)

## Was passiert

Das Starface-Telefoniesystem legt für Sprachnachrichten per E-Mail
TANSS-Tickets an ("Sie haben eine Sprachnachricht von ... erhalten") mit der
Aufnahme als WAV-Anhang. TANSS-Triage läuft dauerhaft auf dem TANSS-Server
und **pollt die TANSS-Datenbank** im konfigurierbaren Intervall (Default
jede Minute) nach neuen Sprachaufnahmen: neue Mail-Anhänge
(`mails_attachments`, erfasst auch Voicemails an bestehende Tickets) und
neue Ticket-Dokumente (`bug_files`), jeweils über einen persistierten
ID-Cursor - ein Neustart holt verpasste Zeit dadurch automatisch nach.
(Die TANSS-Webhook-Regeln waren für diesen Anwendungsfall zu
eingeschränkt und wurden in 0.5.0 durch das Polling ersetzt.)

Für jedes gefundene Ticket:

1. **Alle Tickets mit Audio-Anhang** (wav, mp3, m4a, ogg, opus, flac, aac,
   wma): Anhang holen, mit faster-whisper (Default `large-v3`, CPU/int8)
   vollständig transkribieren, Transkript als internen Kommentar ins Ticket
   schreiben. Audio wird an zwei Stellen gesucht: bei den Ticket-Dokumenten
   und - der Starface-Normalfall - bei den **Anhängen der Mails** des
   Tickets. Mail-Anhänge liegen im Storage des TANSS-Servers
   (`[storage] mail_attachments_dir`) und werden direkt vom Dateisystem
   gelesen; ohne DB-Zugriff dient die API als Ausweichweg.
2. **Nur Starface-Tickets** (erkannt am Mail-Absender
   `starface@tele-x.abasoft-gmbh.de` in der Ticket-Historie) zusätzlich:
   - **Rufnummern-Zuordnung** über `POST /api/v1/phoneCalls/identify`:
     eindeutige Firma wird zugewiesen; ist die Nummer die eindeutige
     Durchwahl genau eines Ansprechpartners (und nicht die Firmenzentrale),
     wird er als Melder eingetragen. Arbeitet der Ansprechpartner in
     mehreren Firmen, passiert **nichts** (Prüfung über die Tabelle
     `mitarbeiter_firmen`, read-only via `~/.my.cnf`). Kann die Firma nicht
     ermittelt werden, passiert ebenfalls nichts.
   - **LLM-Aufbereitung** (nur wenn konfiguriert): Betreff und strukturierte
     Beschreibung aus dem Transkript; kennt das LLM die Ansprechpartnerliste
     der Firma, darf es den Melder vorschlagen. Der Betreff folgt dem Stil
     der Hotline-Tickets (Telegrammstil ohne Floskeln, Hausabkürzungen wie
     KIM, ePA, KT, HZV, Rückrufhinweis "RR" samt genannter Nummer, maximal
     100 Zeichen - die Feldlänge von `bug.ueberschrift`); weitere Kürzel
     kommen über `[llm] subject_abbreviations_extra` dazu. Eine
     Sprachnachricht ohne Inhalt bekommt den Betreff "Sprachnachricht ohne
     Inhalt" ohne LLM-Aufruf. Modell ist Claude Sonnet 5.5; die Antwort
     erzwingt die API per JSON-Schema (Structured Outputs), lehnt Claude ab,
     rechnet serverseitig ein Ersatzmodell weiter (`[llm] fallbacks`).
   - **Abteilung**: jedes Starface-Ticket landet bei der HLE, solange es
     noch keiner Abteilung zugewiesen ist (`[departments]`).
   - **Praxisausfall** (erkennt das LLM: Server weg, Praxis kann nicht
     arbeiten): Betreff "PRAXISAUSFALL !! ...", Fälligkeit und Deadline
     sofort, Tag DRINGEND (`[outage]`) - ebenso bei Mail-Tickets
     ([Mail-Tickets aufbereiten](#mail-tickets-aufbereiten)). Auf Wunsch
     geht dazu eine Mail hinaus ([Ausfall-Mail](#ausfall-mail)).
   - **Überschreib-Schutz**: Betreff wird nur ersetzt, solange er noch mit
     "Sie haben eine Sprachnachricht" beginnt; die Beschreibung nur, solange
     die Starface-Boilerplate ("WARNUNG: EXTERNE NACHRICHT" / "STARFACE")
     noch darin steht. Von Kolleg*innen angepasste Tickets bleiben unberührt.

Nicht-Starface-Tickets mit Audio-Anhang bekommen nur den
Transkript-Kommentar; Betreff, Beschreibung und Zuordnung bleiben unberührt.

Doppelte Verarbeitung verhindert die SQLite-State-Datei (`state.db`), die
sich jede verarbeitete Audio-Quelle merkt - sie darf deshalb nicht
gelöscht werden, sonst würden bereits kommentierte Tickets bei einem
erneuten Anstoß noch einmal kommentiert. (Kommentar-Marker aus Versionen
bis 0.3.1 werden in der Ticket-Historie weiterhin erkannt.)

## Duplikat-Erkennung

Kunden melden denselben Vorfall oft mehrfach - als Sprachnachricht, als
Mail und als Anruf. TANSS-Triage prüft deshalb **jedes Ticket, sobald es
erstmals bei einer Kundenfirma liegt**, gegen die **offenen Tickets
desselben Kunden** (`[duplicates]`, braucht ein LLM - ohne ruht die
Erkennung).

Der Poller erkennt den Moment im selben Takt über zwei weitere Cursor:
neue Tickets, die schon bei einer Firma liegen (von Kolleg*innen direkt
beim Kunden angelegt, Tabelle `bug`), und Firmenzuweisungen aus dem
TANSS-Änderungsprotokoll (`entity_changes`, Feld `companyId` - so kommen
Mail-Tickets, die mit Firma 0 entstehen, und die von TANSS-Triage selbst
zugeordneten Starface-Tickets). **Tickets aus Systemmails** (Monitoring,
Backup, Hardware-Alarme - nach Absender, Header oder LLM-Urteil der
Mail-Triage) prüft sie nicht: die sind Sache der
[Bündelung](#gleichartige-systemmails-bündeln), solange die eingeschaltet
ist. Geprüft wird in drei Stufen:

0. **Ohne LLM-Aufruf**, beides gilt direkt als Duplikat:
   - Das neue Ticket **nennt die Nummer** eines offenen Tickets desselben
     Kunden, im Betreff oder im (zitierten) Text - typisch für Antworten
     und Nachfragen ("[abasoft-Ticket #257317]", "Ticketnummer 251579").
     Es zählt nur eine für sich stehende Zahl ab fünf Stellen, kein Teil
     einer längeren Ruf- oder Seriennummer.
   - **Exakt gleicher Betreff** (Leerraum und Groß-/Kleinschreibung egal) -
     typisch bei mehreren Anrufen, für die das LLM denselben Betreff
     vergibt, und bei Monitoring-Meldungen. Genannt wird nur das
     **älteste** offene Ticket mit diesem Betreff - bei einer Serie das,
     in das zusammengeführt wird -, die Begründung nennt die Größe der
     Serie ("Es ist das 5. offene Ticket mit diesem Betreff seit ...").

   Genannte Tickets stehen im Kommentar vor dem mit gleichem Betreff.
1. **Sichtung**: Das LLM bekommt das neue Ticket und die Liste der offenen
   Tickets (Betreff, Anlagedatum, Status, Beschreibungsanfang, dazu der
   Anfang der jüngsten weiteren Nachricht der Praxis) und nennt sichere
   Duplikate und unklare Kandidaten, jeweils mit Begründung.
2. **Nachprüfung** nur der unklaren: Beschreibung, Nachrichten der Praxis
   und Leistungen entscheiden - bei vielen jeweils die ersten und die
   letzten paar -, wieder mit Begründung. Vorab eingetragene Termine
   (Leistungen mit Datum in der Zukunft) kommen gesondert als "geplant"
   dazu, höchstens zwei, damit sie die letzten echten Notizen nicht
   verdrängen. Nicht mitgeschickt werden Leistungen ohne eigene Aussage:
   die automatischen Protokolle verschickter Mails ("[Automatische
   Protokollierung des Ticket-E-Mail-Versandes]" - die Mail liegt ohnehin
   am Ticket), Systemeinträge ("[System] ...") und reine Vermerke
   "Automatische Rückantwort".

**Nachrichten der Praxis** sind weitere Mails und Anrufe zum Ticket -
ungeduldige Nachfragen und wiederholte Anrufe sind typische Duplikate:

- **Eingehende Mails** am Ticket, auch Kontaktformulare. Nicht dabei: die
  eigenen Adressen (`own_senders`, Default `@abasoft.de` -
  Eingangsbestätigungen, interne Weiterleitungen), Starface-Mails (ihr
  Inhalt steckt im Transkript), unsere ausgehenden Mails und die Mail, aus
  der das Ticket entstand (sie steht als Beschreibung da). Zitierte
  Verläufe unter einer Antwort werden abgeschnitten. Das Datum kommt aus
  dem Date-Header (`mails_headers`), die Reihenfolge aus der Mail-ID.
- **Sprachnachrichten**: unsere Transkript-Kommentare (`posting`, Titel
  "Transkript: ..."), mit Datum. Andere Kommentare bleiben draußen - vor
  allem unsere eigenen Duplikat-Hinweise. Beim Zusammenführen wandern die
  Kommentare ins Zielticket mit; ruft eine Praxis mehrfach an, trägt das
  Zielticket alle Transkripte.

**Passwörter werden geschwärzt**, bevor irgendein Text an das LLM geht -
hier wie bei der Starface-Aufbereitung (`[masking]`, `masking.py`).
Tickettexte enthalten mitunter Zugangsdaten im Klartext (Postfach- und
KIM-Passwörter in Mails, PINs in Notizen). Geschwärzt wird:

- das Wort nach einem Schlüsselwort ("Passwort:", "Kennwort =", "PW:",
  "PIN", "PUK", "Zugangsdaten") - mit Doppelpunkt immer, sonst nur, wenn
  es eine Ziffer oder ein Sonderzeichen enthält ("PIN 1234" ja, "PIN
  gesperrt" nein); das Schlüsselwort darf am Ende der Zeile davor stehen;
- passwortartige Wörter: 8 bis 40 Zeichen, ein Teil zwischen den Trennern
  (`- _ . / : , @ \ ( ) [ ]`) mit Kleinbuchstaben, Ziffern und
  Großbuchstaben oder Sonderzeichen und mindestens vier Wechseln der
  Zeichenart ("Sommer2024!", "kT9mP2qX");
- Base64-Zeilen (Rauschen aus Mails).

Nie geschwärzt werden URLs, E-Mail-Adressen, IP-Adressen, Zahlen, Datum
und Telefonnummern, Pfade, Markup, Produktnamen aus einem Buchstaben- und
einem Ziffernblock ("Eternus02", "Orga930M", "Befund2PACS"), fremde
Ticketnummern ("Ticket#259570") und Mengen ("2xLenovo"); weitere Wörter
über `keep_words`. Nicht erkannt werden Wort plus Ziffern ohne
Schlüsselwort ("Sommer2024"), Passphrasen aus Kleinbuchstaben und
gesprochene Passwörter. In TANSS selbst wird nichts geändert.

Bei inhaltsarmen neuen Tickets (nur Rückrufbitte, ein Stichwort wie
"Drucker", leere Beschreibung) verlangen beide LLM-Stufen einen konkreten
Bezug - dieselbe Person oder Rückrufnummer, dasselbe Gerät, einen Verweis
auf das frühere Anliegen. Dasselbe Thema allein reicht dort nicht.

Bei Verdacht bekommt das **neue** Ticket den Tag "Prüfen! pot. Duplikat"
und einen internen Kommentar. Der Kommentartitel nennt das erste
Duplikat, der Text dessen Betreff und darunter die Begründung;
weitere Treffer (insgesamt höchstens drei) folgen nach einer Trennlinie:

```
Titel: Potenzielles Duplikat von Ticket #1234
Text:  "Titel des anderen Tickets"

       Begründung (ein bis drei Sätze vom LLM)

       ----------------------------------------------------------------------------------------------------
       Potenzielles Duplikat von Ticket #2345
       "Titel des anderen möglichen Duplikat-Tickets"

       Begründung
```

Treffer ohne LLM tragen eine feste Begründung ("Das neue Ticket nennt die
Ticketnummer #1234." bzw. "Beide Tickets tragen denselben Betreff."). Im
Log steht je Treffer eine Zeile mit der Begründung.

Was man wissen sollte:

- Jedes Ticket wird **einmal** geprüft (State-Schlüssel `dup:<Ticket>`);
  ein späterer Firmenwechsel löst keine zweite Prüfung aus.
- Tickets der eigenen Firma (`exclude_company_ids`, Default ABASTU) werden
  nicht geprüft. Wandert ein solches Ticket später zu einem Kunden, wird
  es dann geprüft.
- Trägt ein Ticket noch den generischen Starface-Betreff, **wartet die
  Prüfung auf die Transkription** und läuft direkt im Anschluss.
  "Sprachnachricht ohne Inhalt" wird nicht geprüft und nur dann als
  Vergleich herangezogen, wenn ein späterer Anruf am selben Ticket Inhalt
  hatte.
- Hat der Kunde kein weiteres offenes Ticket, gibt es keinen LLM-Aufruf.
- Scheitert eine Prüfung (LLM oder Datenbank nicht erreichbar), wird sie
  nach zehn Minuten wiederholt, insgesamt höchstens dreimal.
- **Der API-Benutzer braucht das Recht "Ticket-System: Tickets anzeigen
  (alle Abteilungen)"** - anders als bei den Voicemail-Tickets liegen die
  geprüften Tickets fast immer schon bei einer Abteilung. Ohne das Recht
  verweigert TANSS das Ticket mit HTTP 403
  (`FORBIDDEN_NO_ENTITY_ACCESS`); die Prüfung endet dann vor dem ersten
  LLM-Aufruf mit einer Warnung im Log und wird nicht wiederholt. Nach dem
  Setzen des Rechts lässt sich ein solches Ticket mit `--duplicate <ID>`
  nachprüfen.
- Beim ersten Start mit dieser Funktion werden nur die Cursor gesetzt -
  Alttickets bleiben unberührt.
- Grenzen: Wiederkehrende Automatik-Mails mit identischem Betreff gelten
  als Duplikat, solange das Vorgänger-Ticket offen ist; Zweigstellen
  eines Kunden werden nicht übergreifend verglichen.

## Firma und Person von Mail-Tickets

Jedes neue Mail-Ticket soll bei der richtigen Firma liegen und der Person
zugewiesen sein, die geschrieben hat. Mails aus dem EVA-Supportformular
melden beides selbst:

```
Praxis: Kundenkürzel MUSTER
Kubez aus System: MUSTER
EIO aus System: 100
Name: Dr. Testarzt
```

TANSS legt das Ticket trotzdem ohne Firma an. TANSS-Triage ordnet zu, in
dieser Reihenfolge:

1. **Formular-Mail, ohne LLM** (`[mail_assignment]`, erkannt am Feld
   "Kubez aus System"):
   - **Firma**: der KUBEZ (`firmen.displayID`), wenn er genau einer nicht
     gesperrten Firma gehört und das Ticket noch keiner Firma gehört.
     Unbekannte, mehrdeutige oder leere Kürzel stehen nur im Journal.
   - **Person**: der Eintrag im Feld "Name" gegen die aktiven
     Ansprechpartner der Firma - der Nachname muss passen, bei mehreren
     mit gleichem Nachnamen entscheidet der Vorname; Titel und Anrede
     ("Dr.", "Fr.", "Praxis") zählen nicht.
2. **Sonst entscheidet das LLM** der [Mail-Triage](#mail-tickets-aufbereiten)
   (`[mail_triage] assign_person`): bei freien Mails und bei
   Formular-Mails, deren Name keinen oder mehrere Ansprechpartner trifft.
   Es bekommt die Ansprechpartner der Firma (Name, Funktion, E-Mail) und
   wählt die Person, die geschrieben hat - am Namen in Formular, Gruß
   oder Signatur oder an ihrer eigenen Adresse; gemeinsame Adressen wie
   `info@` zählen nicht. Im Zweifel wählt es niemanden. Systemmeldungen
   bekommen keine Person.

Die Person wird **Zuweisung** und - falls noch leer - **Melder**. Bei
freien Mails setzt TANSS den Melder oft schon selbst nach der
Absenderadresse; der bleibt. Zugewiesen wird nur, wenn die Zuweisung leer
ist oder bloß auf die Firma des Tickets zeigt - eine Person, die schon
zugewiesen ist, bleibt. Ohne Firma gibt es keine Person: freie Mails von
unbekannten Absendern ordnen weiter die Kolleg*innen zu.

Die Zuordnung läuft vor der Mail-Aufbereitung; die Firmenzuordnung landet
im Änderungsprotokoll, im nächsten Poll-Takt folgt darüber die
Duplikatprüfung - mit Firma, Person und schon aufbereitetem Betreff.

Nachgemessen an den Formular-Tickets Oktober bis Dezember 2026:

- Firma: 765 von 809 ordneten die Kolleg*innen genau dem gemeldeten KUBEZ
  zu. Teilen sich Praxen ein EVA-System (Gesundheitszentrum) oder hat ein
  Kunde Zweigstellen, meldet EVA den KUBEZ des Systems (etwa jedes
  sechzigste Ticket); die Firma korrigieren dann die Kolleg*innen.
- Person: Der Name traf in 72 % genau einen Ansprechpartner, und zu 90 %
  den, den auch die Kolleg*innen zugewiesen haben. Der Rest sind oft feste
  Gewohnheiten (bei einer Praxis geht jedes Ticket an dieselbe MFA) oder
  doppelt angelegte Ansprechpartner. Telefon und E-Mail taugen dafür
  nicht: Praxisnummer und `info@` hängen meist an irgendeinem
  Ansprechpartner.

## Mail-Tickets aufbereiten

Tickets, die TANSS aus einer eingegangenen E-Mail anlegt, tragen den
Mail-Betreff und den rohen Mailtext - bei Mails aus dem Supportformular
also eine Rubrik ("EVA-Fragen - DMP") und einen Text mit Warnbanner,
Formularkopf und Signatur. TANSS-Triage gibt ihnen Betreff und
Beschreibung im Stil der Hotline, so wie den Starface-Tickets
(`[mail_triage]`, braucht ein LLM):

- **Auslöser:** eine neue eingehende Mail, die die erste Mail ihres Tickets
  ist (`mails`/`bug_mails`). Beim ersten Start wird nur der Cursor gesetzt.
- **Was unangetastet bleibt:** Starface-Mails (laufen über das Transkript),
  automatische Antworten (Abwesenheit, Bounces), die Absender aus
  `exclude_senders`, eigene Absender, Tickets ausgenommener Firmen (ABASTU)
  und erledigte Tickets. Stuft das LLM eine Mail als sonstige Automatik ein
  (Newsletter, fremde Eingangsbestätigung), ändert sich ebenfalls nichts.
- **Systemmeldungen** (Systemabsender aus `[system_mails] senders`,
  `Auto-Submitted: auto-generated` oder laut LLM: Hardware-Alarm,
  Monitoring, Backup, Updates): Der Betreff bleibt der der Meldung - an ihm
  erkennen die Kolleg*innen den Alarm, und die Bündelung braucht ihn. Die
  Beschreibung wird zu einem Kernsatz, bei Bedarf Stichpunkten (was zu
  tun ist), Zeilen wie "Gerät: ...", "Seriennummer: ...", "Schweregrad:
  ...", "Verwaltung: ..." und zuletzt "Meldung:" mit dem Kern der Meldung
  im Original, eine Meldung je Zeile. Der Schweregrad steht nur da, wenn
  die Meldung ihn als solchen nennt. Ausschalten mit
  `system_mails = false`.
- **MIME im Mailtext:** Manche Geräte (iRMC/RMManager) kommen so bei TANSS
  an, dass das ganze MIME-Gerüst im Text steht - mit quoted-printable und
  dem `SystemReport.xml` als base64 (über 400 kB). Das wird überall
  bereinigt, wo Mailtext verarbeitet wird (`mime_text.py`) - vor jedem
  LLM-Aufruf, in der Duplikatprüfung und im Textvergleich der Bündelung;
  der Anhang wird entpackt und als internes
  Dokument ans Ticket geladen, bevor die Beschreibung ersetzt wird, mit
  dem Verarbeitungszeitpunkt im Namen
  (`SystemReport_2026-12-02_09-49-36.xml`, in derselben Sekunde weiter mit
  `_2`, `_3` ...). Ein Part ohne abschließende MIME-Grenze gilt als
  abgeschnitten und wird nicht entpackt.
- **Überschreib-Schutz je Feld:** Der Betreff wird nur ersetzt, solange er
  dem der Mail entspricht, die Beschreibung nur, solange sie der Mailtext
  ist. Was Kolleg*innen schon angepasst haben, bleibt.
- **Ergebnis:** Betreff nach denselben Regeln wie bei Sprachnachrichten
  (Telegrammstil, Hausabkürzungen, "-> RR ..."), Beschreibung gegliedert
  (siehe unten) mit Zeilen wie "Absenderin: ...", "Rückruf unter: ...",
  "Arbeitsplatz: ...". Genannte Ticketnummern bleiben als "Bezug: Ticket
  #..." erhalten.
  Die Originalmail hängt weiter am Ticket.
- **Person:** Gehört das Ticket einer Firma und ist noch keine Person
  zugewiesen, wählt das LLM im selben Aufruf die schreibende Person aus
  den Ansprechpartnern der Firma
  ([Firma und Person](#firma-und-person-von-mail-tickets)).
- **Praxisausfall:** Schreibt ein Mensch, dass die Praxis nicht arbeiten
  kann (Server weg, EVA startet nirgends), gilt dasselbe wie bei
  Sprachnachrichten: Betreff "PRAXISAUSFALL !! ..." (ein von Hand
  geänderter Betreff bleibt), Fälligkeit und Deadline sofort, Tag
  DRINGEND. Systemmeldungen wie "Server offline" zählen nie - sie kommen
  oft und erledigen sich häufig von selbst. Ausschalten mit `[outage]
  mail_tickets = false`. Siehe auch [Ausfall-Mail](#ausfall-mail).
- Zugangsdaten werden vor dem LLM-Aufruf geschwärzt (`[masking]`).

In beiden Aufbereitungen (Sprachnachricht und Mail) ist die Beschreibung
gegliedert statt Fließtext - TANSS zeigt sie als reinen Text, also mit
Zeilen und Leerzeilen, ohne Markdown:

```
eRezepte lassen sich am Standort Nord nicht direkt signiert senden.

- Bei Vertretungsärztin Fr. Dr. Müller wird die LANR von Hrn. Schmidt verlangt
- Die LANR wurde bereits geändert

Gewünscht: Rückruf Di 15.12. vormittags ab 9 Uhr

Absenderin: Frau Erika Beispiel
Rückruf unter: 0711 000000
Standort: Nord
```

- **Kernsatz:** eine Zeile mit der Sache selbst.
- **Stichpunkte** ("- "), eine Tatsache je Zeile; mehrere Anliegen
  nummeriert. Ein Punkt hat höchstens 140 Zeichen. Zwischenzeilen nur
  "Auswirkung:" und "Bisher:", und nur, wo sie etwas ordnen.
- **"Gewünscht: ..."**, wenn etwas Bestimmtes erbeten wird.
- **Kontaktblock:** "Anrufer:"/"Anruferin:" bzw.
  "Absender:"/"Absenderin:", Rückruf, Arbeitsplatz, Standort. Wer sich
  meldet, steht hier und nicht mehr im ersten Satz ("Fr. Müller meldet
  ..."); ohne Namen entfällt die Zeile. Alle übrigen Personen nennt die
  Beschreibung beim Namen.
- Ein kurzes Anliegen bleibt kurz: Kernsatz und Kontaktblock.

Die Regeln stehen einmal im Code (`triage.DESCRIPTION_RULES`) und gelten
für beide Prompts. Nach dem LLM glättet `tidy_description` die Form:
Leerraum am Zeilenende, mehrfache Leerzeilen, Markdown-Fettdruck und
fremde Aufzählungszeichen.

## Ausfall-Mail

Erkennt das LLM in einer Sprachnachricht oder in der Mail eines Menschen
einen Praxisausfall, geht eine E-Mail "TANSS-Triage: Praxisausfall bei
<KUBEZ>" an die Adressen aus `[outage] mail_recipients`. Darin stehen
Zeitpunkt, Kunde, Melder, Anrufnummer bzw. Absender, das Ticket samt Link
und die aufbereitete Beschreibung - nicht das Transkript oder die
Originalmail, die können Patientendaten enthalten. Die Mail ist
formatiert; Programme ohne HTML zeigen denselben Inhalt als reinen Text.

- **Eine Mail je Ticket**, gleich nach der Erkennung und vor dem
  Ticket-Update. Meldet sich eine Praxis mehrfach und entstehen mehrere
  Tickets, kommen mehrere Mails.
- **Scheitert der Versand,** versucht es der Dienst rund eine Stunde lang
  weiter. Lehnt der Server die Anmeldung ab, gibt er nach drei Versuchen
  auf (viele Anbieter sperren sonst das Konto). Beides steht im Journal.
- **SMTP-Konto** in der `.env`: `SMTP_HOST`, `SMTP_PORT`, `SMTP_PROTOCOL`
  (`TLS` = STARTTLS, `SSL`, `RAW` = unverschlüsselt), `SMTP_USERNAME`,
  `SMTP_PASSWORD` und, falls der Benutzername keine Mailadresse ist,
  `SMTP_FROM`. Ohne Port gilt 587, 465 bzw. 25. Bei TLS und SSL muss das
  Zertifikat des Servers gültig sein.
- **Empfänger** in der `config.toml`; eine leere Liste schaltet die Mail
  ab. Adressen, deren Mails TANSS abholt (tanss@, support@), gehören nicht
  hinein: Jede Ausfall-Mail würde ein Ticket. Das abgeholte Postfach selbst
  (`[graph] mailbox`) lehnt das Programm beim Start ab.
- **Testen:** `--smtp-check` schickt eine als Test gekennzeichnete Mail an
  alle Empfänger, mit `--dry-run` prüft es nur Verbindung und Anmeldung.
  Der Link darin führt zum erledigten Testticket #263334 bei ABASTU
  (`outage_mail.TEST_TICKET_ID`).

## Leere Sprachnachrichten schließen

Aufgelegt oder nur Piepton: Ist die Aufnahme leer ("Sprachnachricht ohne
Inhalt") und kürzer als `max_seconds` (Default 10), legt TANSS-Triage eine
Leistung an und setzt das Ticket auf erledigt (`[empty_voicemail]`).

- Leistung: Typ "01 EVA Anwenderfragen" (55), 0 Minuten, Abrechnungstyp 1
  ("Arbeitszeit (Mo-Fr 8.00-20.00)"), intern, Techniker ist der
  API-Benutzer, Text z. B. "Sprachnachricht ohne Inhalt (4 s) - automatisch
  geschlossen." War der Anrufer keiner Firma zuzuordnen, gehen Ticket und
  Leistung an `fallback_company_id` (ABASTU).
- Zuweisung: Das Ticket wird beim Schließen dem API-Benutzer zugewiesen,
  also dem Triage-Programm selbst - eine schon vergebene Zuweisung bleibt
  (`assign_to_self`).
- Geschlossen wird nur, wenn **jede** Aufnahme des Tickets leer war, der
  Betreff noch der generische von Starface war und der Status noch "neu"
  oder "gesichtet" ist.
- Scheitert die Leistung oder das Schließen, bleibt das Ticket offen und
  das Log sagt warum.

## Automatische Antworten schließen

Schreibt jemand an eine Praxis, antwortet deren Postfach oft automatisch -
mit Informationen für Patienten ("Rezepte werden innerhalb eines Tages auf
der Versichertenkarte gespeichert"), einer Abwesenheitsnotiz oder "Ihre
Mail ist eingegangen". Landet die Antwort bei support@, wird sie ein
eigenes Ticket, das bisher von Hand geschlossen wurde ("Automatische
Rückantwort"). TANSS-Triage erledigt das selbst (`[auto_reply]`):

- **Erkennen:** am Header (`Auto-Submitted: auto-replied`, `X-Autoreply`,
  `Precedence: auto_reply` oder `junk`) - oder, wenn die Antwort keinen setzt (so
  #262095), am Urteil der Mail-Triage: Art "autoantwort".
- **Nur Antworten an Menschen:** Meldungen von Geräten und Programmen
  (Backup, Sensorwerte, Monitoring, `auto-generated`), Systemabsender,
  Unzustellbarkeitsmeldungen (MAILER-DAEMON, "Undelivered", "Unzustellbar")
  und Mails eigener Absender bleiben offen.
- **Antwort auf die Mail aus einem Ticket** (`merge_into_origin`,
  Voreinstellung an): Hat jemand dem Absender in den `origin_minutes` (15)
  vor seiner Antwort aus einem Ticket geschrieben, wird das Ticket der
  Auto-Antwort sofort in dieses Ticket zusammengeführt statt geschlossen -
  die Abwesenheitsnotiz steht dann dort, wo geschrieben wurde, und das
  Ticket der Auto-Antwort verschwindet nach wenigen Sekunden aus der
  Liste (wie #262908, #262982, #262994). Gemessen wird an der Sendezeit
  der Antwort, nicht an der Anlage ihres Tickets: Mailserver halten
  Auto-Antworten bis zu 20 Minuten zurück. Voraussetzungen: Die Antwort
  nennt im `In-Reply-To` eine Mail, die keine Eingangsbestätigung von
  TANSS ist und nicht als eingegangene Mail in der Datenbank steht (sonst
  galt sie etwa einer Nachricht über tele-x). Am Zielticket ändert TANSS
  dabei weder Status noch Zuweisung, auch ein erledigtes bleibt erledigt;
  es bekommt die Markierung "Beachten" und einen internen Kommentar
  "Tickets wurden zusammengeführt" (geprüft am 16.12.2026 an #262996).
  Lehnt TANSS ab oder findet sich kein Ticket, wird wie unten geschlossen.
  Darauf muss die Wache nicht warten: Wird eine Schleife daraus, führt sie
  die weiteren Tickets in dasselbe Ticket.
- **Die Schleifen-Wache geht vor:** Das Ticket wird nur vorgemerkt (im
  State, übersteht einen Neustart) und erst nach `delay_minutes` (15)
  geschlossen. Beobachtet die Wache es dann noch, wartet das Schließen;
  gehört es zu einer Schleife (oder ist deren Originalticket), wurde es
  zusammengeführt, schon bearbeitet oder jemand anderem zugewiesen,
  bleibt es.
- **Schließen** wie bei leeren Sprachnachrichten: Leistung Typ 55,
  0 Minuten, intern, Text "Automatische Rückantwort - automatisch
  geschlossen.", Status erledigt, Zuweisung an den API-Benutzer; ohne
  Firma gehen Ticket und Leistung an ABASTU.
- Scheitert die Leistung, gibt es bis zu zwei weitere Versuche; scheitert
  nur das Schließen, bleibt es dabei (die Leistung steht schon).

## Gleichartige Systemmails bündeln

Monitoring-, Backup- und Gerätemeldungen erzeugen je Mail ein Ticket.
Kommt dieselbe Meldung noch einmal, führt TANSS-Triage das neue Ticket in
das schon offene derselben Art zusammen (`[system_mails]`, ohne LLM):

- **Systemmail** ist, was von einem Absender aus `senders` kommt (und nicht
  in `exclude_senders` steht), den Header `Auto-Submitted: auto-generated`
  trägt oder von der Mail-Triage als maschinell erzeugt eingestuft wurde.
  Automatische Antworten (Abwesenheit, Bounces) zählen nicht.
- **Gleichartig** heißt: derselbe Absender bei derselben Firma, Betreff und
  Text zu mindestens `similarity_percent` (90) gleich. Verglichen wird
  wortweise; Zeitstempel, Zähler und Messwerte sind ausgeblendet,
  Kennungen (Seriennummern, Gerätenamen) nicht - zwei Geräte bleiben zwei
  Tickets. Ist der Betreff derselbe, genügt für den Text
  `same_subject_percent` (75): Statusreports mit wechselnden Einzelheiten.
- **Ziel** ist das älteste passende offene Ticket, höchstens `max_age_days`
  alt. Ein anderer Ereignistyp desselben Geräts ("Temperature exceeded" /
  "operational again") bleibt ein eigenes Ticket.
- Es gibt keinen Kommentar - die Mail erscheint im Verlauf des Zieltickets.
  Das Journal nennt Quelle, Ziel und Ähnlichkeit.
- Grenze: Ein wiederholter Alarm erscheint dann nicht mehr als neues
  Ticket. Liegt das offene Ticket unbeachtet, fällt die Wiederholung
  weniger auf.

## Mailschleifen

TANSS bestätigt jedes neue Mail-Ticket per Mail ("Ihr Ticket wurde
automatisch erfasst"). Der Versand läuft über Exchange Online; dort lässt
sich für TANSS-Mails kein Auto-Response-Header setzen. Antwortet ein
Autoresponder des Kunden auf die Bestätigung, legt TANSS daraus wieder ein
Ticket an und bestätigt es - ein Ticket pro Minute.

Die Schleifen-Wache (`[mail_loop]`, eigener Thread) räumt auf und - mit
Graph-Zugang - unterbricht die Schleife:

1. **Erkennung** in der TANSS-Datenbank, alle `detect_interval_seconds`:
   Eine Wache beginnt, sobald eine Mail mit Auto-Antwort-Header ein Ticket
   erzeugt hat - oder, für Autoresponder ohne Header, sobald derselbe
   Absender innerhalb von `watch_minutes` zum zweiten Mal mit einer
   gleichartigen Mail ein Ticket erzeugt. Bewacht wird die Absenderadresse.
   Antwortet eine zweite Adresse auf **dieselbe** Mail (gleiches
   `In-Reply-To` - etwa `info@` und das per Weiterleitung beteiligte
   `rezeption@` einer Praxis), gehört sie zur selben Wache.
   Eine Wache heißt noch nicht Schleife. Die ist es erst, wenn eine
   automatische Antwort der **Eingangsbestätigung** gilt: Deren
   Message-IDs enden auf `tanss_message_domain`, die von Mails der
   Kolleg*innen auf `@tanss-openjdk`. Zusammengeführt und gemeldet wird
   erst dann:
   - Antworten auf die Mail eines Menschen sind keine Runde - auch nicht,
     wenn zwei Abwesende auf dieselbe Mail antworten (#262408 am
     22.12.2026) oder zwei Kolleginnen derselben Praxis aus zwei Tickets
     schreiben. Um diese Tickets kümmert sich die
     Auto-Antwort-Erledigung.
   - Ist nicht zu erkennen, worauf die Antwort sich bezieht (GMX und
     web.de setzen kein `In-Reply-To`), zählen zwei Runden. Der
     Autoresponder von Confixx übernimmt die Message-ID der beantworteten
     Mail als eigene - auch das gilt als Nachweis.
   - Ohne Auto-Antwort-Header braucht es drei gleichartige Mails aus
     verschiedenen Abrufen: Zweimal dasselbe schickt auch ein Mensch
     ("diesmal mit Anhang"), 17 Mal in fünf Monaten.
   - Langsame Schleifen, deren Runde länger dauert als eine Wache, erkennt
     das Programm an der dritten Auto-Antwort in Folge binnen 6 Stunden,
     wenn dazwischen weder ein anderes Ticket des Absenders noch eine Mail
     aus TANSS lag. Ohne Auto-Antwort-Header bleiben sie unerkannt.
   - Nach einem Neustart zählt die Anlagezeit der Tickets: Stunden alte
     Antworten gelten nicht als laufende Schleife.

   Eine Schleife entsteht nur aus *Antworten*: Selbst erzeugte Meldungen
   (`Auto-Submitted: auto-generated`, etwa Sicherheitswarnungen oder
   Portal-Benachrichtigungen) lösen nie eine Wache aus, werden nicht
   zusammengeführt und nicht abgefangen - die bündelt die
   Systemmail-Prüfung.
2. **Abfangen** (nur mit `intercept = true` und `[graph]`): Solange eine
   Wache läuft, liest das Programm das Postfach
   mindestens alle `watch_poll_seconds` (5) über Microsoft Graph, in
   leicht wechselndem Abstand: Trifft die Antwort immer kurz vor dem
   minütlichen Abruf von TANSS ein, verpasste ein fester 15-s-Takt sie
   Runde für Runde.
   Ohne laufende Wache fragt es Graph nur mit `prevent` (alle
   `poll_interval_seconds`). Eine Mail des bewachten
   Absenders wird gelöscht - sie landet in "Gelöschte Elemente" und lässt
   sich von dort zurückholen -, wenn sie eine automatische Antwort ist: Sie trägt einen Auto-Antwort-Header (`Auto-Submitted:
   auto-replied`, `X-Autoreply`, `X-Autorespond`, `Precedence:
   auto_reply` oder `junk`) - oder, bei
   Autorespondern ohne Header, Betreff und Text gleichen der Schleifenmail
   zu `similarity_percent`. Zeitstempel in Betreff und Text stören den
   Vergleich nicht. Alles andere von diesem Absender bleibt liegen, auch
   eine von Hand geschriebene Antwort auf eine Ticket-Mail oder die
   Auto-Antwort auf die Mail einer Kollegin. Jeder Fang
   verlängert die Wache. Lässt Graph das Löschen nicht zu, steht das je
   Mail einmal im Journal.
3. **Aufräumen** in TANSS: Die schon entstandenen Schleifentickets werden
   ins Originalticket zusammengeführt; dort steht ein interner Kommentar
   "Mailschleife erkannt" mit Absender, zusammengeführten Tickets und den
   abgefangenen Mails (Zeit, Betreff). Der Inhalt der abgefangenen Mails
   liegt unter "Gelöschte Elemente" des Postfachs. Originalticket ist das Ticket, auf dessen
   Mail die erste Schleifenmail antwortete:
   - über ihr `In-Reply-To`, wenn die Mail in der Datenbank steht;
   - sonst das Ticket, aus dem TANSS bis 15 Minuten vorher an eine der
     bewachten Adressen geschrieben hat - meist der Auslöser: Eine Kollegin antwortet der
     Praxis, deren Autoresponder antwortet ohne Ticketnummer im Betreff.
     Die Message-ID ausgehender Mails speichert TANSS nicht, Empfänger und
     Versandzeit schon (`mails_receivers`);
   - sonst das Ticket, das derselbe Absender kurz vorher ausgelöst hat;
   - sonst das Originalticket der letzten Schleife desselben Absenders,
     wenn sie höchstens `resume_hours` (6) zurückliegt - die Schleife
     lebt wieder auf. So am 11.12.2026: Der Mailserver einer Praxis hielt
     eine Auto-Antwort 19 Minuten zurück, die Wache war ausgelaufen, und
     ohne diese Regel entstand ein zweites Sammelticket. Das Programm
     merkt sich das Originalticket im Zustand, auch über einen Neustart.
     Der Hinweis-Kommentar nennt die Fortsetzung. Nimmt das alte Ticket
     nichts an (TANSS lehnt das Zusammenführen ab, etwa weil es
     geschlossen ist), gibt die Wache die Fortsetzung auf, sucht nach den
     übrigen Regeln neu und vergisst den Vermerk; der Kommentar nennt das
     alte Ticket;
   - sonst das erste Schleifenticket.
4. **Sammelticket** (`collect = true`, nur mit `merge`): Damit das Ticket
   des Kunden nicht zugeschüttet wird (#262635 bekam am 15.12.2026
   58 Mails und 56 Kommentare), bleibt im Originalticket genau eine
   automatische Antwort. Das nächste Schleifenticket wird zum
   **"Mailschleifen-Sammelticket <Absender> - akuter Handlungsbedarf"**,
   alle weiteren gehen dort hinein:
   - Angelegt wird nichts - das Programm nimmt ein Ticket, das die
     Schleife ohnehin erzeugt hat, und setzt Betreff, Beschreibung und
     den Tag `collect_tag_id` (54 = "Interne-IT"). Die Beschreibung sagt,
     was zu tun ist; der Text der automatischen Antwort steht darunter.
   - Status und Zuweisung bleiben, wie TANSS sie beim Mail-Ticket gesetzt
     hat (neu, niemandem zugewiesen), die Firma auch (ohne Firma:
     `collect_fallback_company_id`). Es bekommt **keine Leistung und
     bleibt offen**, bis jemand die Schleife abgestellt hat.
   - Es entsteht erst, wenn eine zweite Runde der Schleife ein Ticket
     erzeugt hat - fängt die Wache alles im Postfach ab, gibt es keins.
     Die Antworten auf die auslösende Mail selbst gehen ins
     Originalticket, je Adresse eine.
   - Der erste Hinweis "Mailschleife erkannt" steht im Originalticket und
     nennt das Sammelticket; jeder weitere Hinweis steht im Sammelticket.
     Weitere gibt es nur, wenn eine Mail abgefangen wurde, nicht je
     Ticket.
   - Ist das Originalticket selbst nur eine automatische Antwort (niemand
     aus dem Haus hat sie ausgelöst, wie bei #262699) und noch offen, wird
     es zum Sammelticket.
   - Lebt die Schleife binnen `resume_hours` wieder auf, geht alles ins
     selbe Sammelticket.
   - Mail-Triage, Duplikatprüfung und Auto-Antwort-Erledigung lassen ein
     Sammelticket in Ruhe (Vermerk im Zustand, auch nach einem Neustart).
   - Taugt ein Schleifenticket nicht (nicht lesbar, schon erledigt), geht
     es wie bisher ins Originalticket, und das nächste wird Sammelticket.

**Vorbeugend löschen** (`prevent = true`, nur mit `intercept`): Dann
fragt die Wache das Postfach ständig ab, nicht nur während einer Wache,
und löscht jede automatische Antwort auf eine Eingangsbestätigung, bevor
TANSS sie abholt. Erkannt wird sie am Auto-Antwort-Header und am
`In-Reply-To` (oder der übernommenen Message-ID, siehe oben) mit der
Domäne `tanss_message_domain`, sonst dem Host der `base_url`. Liegen
bleiben Antworten mit Ticketnummer im Betreff (TANSS hängt sie ans Ticket,
eine Schleife entsteht nicht), Antworten auf Mails der Kolleg*innen (die
Abwesenheitsnotiz sollen sie sehen), selbst erzeugte Meldungen und die
ausgenommenen Absender. In den 60 Tagen bis zum
14.12.2026 hätte das 406 Mails getroffen, aus denen 42 Tickets bei 11
Absendern entstanden - jede galt nur einer Eingangsbestätigung. Eine
Schleife endet damit nach der ersten Runde: Die erste Auto-Antwort auf
die Mail des Kunden erzeugt noch ein Ticket, die Antwort auf dessen
Bestätigung nicht mehr. Etwa jede achte Mail holt TANSS schneller ab
(Abruf minütlich, die Wache alle 15 s); die übernehmen Wache und
Auto-Antwort-Erledigung. `--graph-check` markiert die Kandidaten der
letzten 24 Stunden mit `[weg]`.

Mit `prevent` löscht die Wache außerdem **wiederholte Auto-Antworten auf
Mails aus einem Ticket**: Schreibt jemand der Praxis ein zweites Mal,
kommt ihre Abwesenheitsnotiz noch einmal. Hängt dieselbe Antwort
(Betreff und Text gleichen sich zu `similarity_percent`) schon an dem
Ticket, aus dem dem Absender in der Stunde davor geschrieben wurde, wird
die neue im Postfach gelöscht - eine am Ticket genügt. Die erste bleibt
liegen: Aus ihr macht TANSS ein Ticket, das die Auto-Antwort-Erledigung
ins Ursprungsticket führt (`merge_into_origin`). War TANSS bei einer
Wiederholung schneller, wird auch sie zusammengeführt; dann hängen zwei
am Ticket.

**Ohne Graph** (`intercept = false`, Voreinstellung) erkennt die Wache die
Schleife und führt jedes Schleifenticket zusammen, sobald es da ist; sie
fängt aber nichts ab - die Schleife läuft weiter, bis der Autoresponder
schweigt oder jemand eingreift. Der Hinweis-Kommentar sagt das und kommt
nur einmal je Schleife; weitere Zusammenführungen stehen im Journal.

Tickets aus Auto-Antworten (`Auto-Submitted: auto-replied`, `X-Autoreply`
...) lässt die Duplikatprüfung aus, solange die Wache läuft: Ein Hinweis
"pot. Duplikat" wanderte sonst beim Zusammenführen mit ins Originalticket.

Graph-Kontingent: Microsoft drosselt ab 10.000 Aufrufen in 10 Minuten je
App und Postfach (und bei mehr als vier gleichzeitigen) mit HTTP 429 und
`Retry-After` - eine vorübergehende Bremse, keine Sperre. Die Wache teilt
sich das Kontingent mit TANSS (gleiche App-Registrierung). Mit `prevent`
sind es 40 Abrufe in 10 Minuten, während einer Wache 120 bis 200.

Wettlauf: TANSS holt das Postfach minütlich ab, die Auto-Antwort kommt
Sekunden nach der Bestätigung. Liegt die Erkennung ungünstig zum Abholtakt,
holt TANSS eine Antwort mehr ab; das zusätzliche Ticket wird dann
zusammengeführt. Antwortet ein Autoresponder nur einmal je Absender, läuft
die Wache nach `watch_minutes` leer aus.

### Graph-Zugang einrichten

Die Wache meldet sich als Anwendung an - mit Client-Secret oder mit
Zertifikat.

**Mit Client-Secret** (die App-Registrierung, die auch TANSS nutzt):

1. In die `.env` auf dem Server eintragen - die Werte gibt die
   App-Registrierung im Entra Admin Center her:

   ```bash
   GRAPH_TENANT_ID=...      # "Verzeichnis-ID (Mandant)" bzw. Tenant
   GRAPH_CLIENT_ID=...      # "Anwendungs-ID (Client)"
   GRAPH_CLIENT_SECRET=...  # der WERT des Geheimnisses, nicht die Geheimnis-ID
   ```

   Das Secret gehört nur in die `.env` (`chmod 600`), nie in die
   `config.toml`. Es läuft ab (Ablaufdatum in der App-Registrierung) und
   muss dann in TANSS und hier erneuert werden.
2. Die Anwendung braucht die Anwendungsberechtigung `Mail.ReadWrite`
   (lesen und löschen; ein Recht "Mail.Write" gibt es in Graph nicht) mit
   Administratoreinwilligung, am besten auf das eine Postfach beschränkt
   (siehe Schritt 4 unten).
3. Weiter mit Schritt 5 unten.

**Mit Zertifikat** (ohne `GRAPH_CLIENT_SECRET`):

1. Schlüsselpaar auf dem TANSS-Server erzeugen, im Projektverzeichnis:

   ```bash
   openssl req -x509 -newkey rsa:2048 -nodes -days 730 \
       -subj "/CN=tanss-triage" -keyout graph-key.pem -out graph-cert.pem
   chmod 600 graph-key.pem
   ```

2. Im Entra Admin Center eine App-Registrierung anlegen (ein Mandant, keine
   Umleitungs-URI). Unter "Zertifikate & Geheimnisse" `graph-cert.pem`
   hochladen - nur das Zertifikat, der Schlüssel verlässt den Server nicht.
3. Unter "API-Berechtigungen" Microsoft Graph, Anwendungsberechtigung
   `Mail.ReadWrite` hinzufügen und die Administratoreinwilligung erteilen.
4. Den Zugriff in Exchange Online auf das eine Postfach beschränken - ohne
   Beschränkung gilt `Mail.ReadWrite` für alle Postfächer des Mandanten.
   Das geht mit einer Application Access Policy
   (`New-ApplicationAccessPolicy -AccessRight RestrictAccess ...`) oder mit
   RBAC for Applications.
5. In der `config.toml` `[graph]` ausfüllen (Mandanten-ID, Anwendungs-ID,
   Postfach - oder Mandant und Anwendung über die `.env`) und prüfen:

   ```bash
   python -m tanss_triage --graph-check   # anmelden, Postfach lesen; ändert nichts
   ```

6. `[mail_loop] intercept = true` setzen und den Dienst neu starten.
   `folder` muss der Ordner sein, den TANSS abholt (in TANSS am Postfach
   eingestellt).

## Einrichtung

### 1. Abhängigkeiten

Python >= 3.10. Kein systemweites ffmpeg nötig (faster-whisper dekodiert
über PyAV). Die Abhängigkeiten stehen in der `pyproject.toml`;
`pip install .` installiert sie zusammen mit dem Programm:

```bash
python3 -m venv .venv
.venv/bin/pip install .
```

Unter Windows (Entwicklung): `py -3.14 -m venv .venv` und
`.venv\Scripts\pip install -e .[dev]`.

### 2. Konfiguration

```bash
cp .env.example .env            # Zugangsdaten eintragen, chmod 600
cp config.example.toml config.toml   # Verhalten anpassen (optional)
```

- `.env`: `TANSS_BASE_URL`, `TANSS_USERNAME`, `TANSS_PASSWORD`; optional
  `ANTHROPIC_API_KEY` (Claude) bzw. `LLM_API_KEY` (lokaler Endpunkt) und
  `SMTP_*` ([Ausfall-Mail](#ausfall-mail)).
- **Wichtig:** Das Programm sucht `.env`, `config.toml` und `state.db` im
  Projektstamm - das ist das Arbeitsverzeichnis beim Start (systemd setzt
  es über `WorkingDirectory`; beim manuellen Start vorher `cd` in den
  Projektordner) oder, wenn gesetzt, `TANSS_TRIAGE_HOME`.
- `config.toml`: alle Werte haben Defaults, die Vorlage dokumentiert sie.
  LLM-Provider: `anthropic` (Default, sobald `ANTHROPIC_API_KEY` gesetzt
  ist), `openai_compatible` (lokales Modell, `base_url` z. B.
  `http://localhost:11434/v1` für Ollama) oder `none` (kein Rewrite,
  Transkript und Zuordnung laufen trotzdem).
- Der TANSS-API-Benutzer braucht Rechte auf Tickets (lesen/ändern),
  Historie, Dokumente, Kommentare und Rufnummern-Identifikation, dazu
  "Ticket-System: Abteilung zuweisen", "Ticket-System: Fälligkeit
  bearbeiten" und "Ticket-System: Deadline bearbeiten" (Praxisausfall) sowie
  "Ticket-System: Tickets anzeigen (alle Abteilungen)" - sonst bleiben ihm
  Tickets verborgen, die schon einer Abteilung zugewiesen sind.
- Für 0.11.0 kommen dazu: Tickets zusammenführen (Systemmails,
  Mailschleifen), Leistungen anlegen und Tickets schließen (leere
  Sprachnachrichten).
- Für den Mehrfach-Firmen-Check liest das Programm `~/.my.cnf` (dieselbe
  Datei wie der MCP-Server, User `tanssuser`, read-only). Fehlt sie, werden
  Ansprechpartner-Treffer sicherheitshalber nicht zugeordnet. Denselben
  Zugang nutzt die Duplikat-Erkennung (Tabellen `bug`, `bug_status`,
  `entity_changes`, `leistungen`); für Tag und Kommentar reichen die
  Rechte, die der API-Benutzer für die Transkript-Kommentare und den
  Tag DRINGEND schon hat.

Beim ersten Lauf lädt faster-whisper das Modell (`large-v3` ~= 3 GB) in den
Hugging-Face-Cache (`download_root` in der config.toml verlegt ihn).

### 3. Dienst (Linux, systemd)

```bash
sudo cp deploy/tanss-triage.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tanss-triage
journalctl -u tanss-triage -f
```

Ausrollen von der Windows-Entwicklung aus: `.\deploy.ps1 -Server <host>`
(kopiert Quellen nach `/home/tanss/listings/TANSS-Triage`, lässt `.env`,
`config.toml`, `state.db` und die Graph-Schlüssel `*.pem` auf dem Server
unangetastet).

Anmeldung: Geht sie per Schlüssel (`-Key` oder ssh-agent), fragt das
Skript nichts. Sonst fragt es das Passwort **einmal** ab und reicht es
über `SSH_ASKPASS` an alle ssh- und scp-Aufrufe weiter - wie `sshpass`,
das es für Windows nicht gibt. Das Passwort steht dabei in keiner Datei
und auf keiner Befehlszeile, nur in einer Umgebungsvariable des
Skriptlaufs, die am Ende wieder gelöscht wird. Für einen Lauf ohne
Rückfrage kann es vorab in `$env:TANSS_DEPLOY_PASSWORD` stehen.

## Bedienung

```bash
python -m tanss_triage                     # Dauerbetrieb: Polling + Worker
python -m tanss_triage --ticket 250312 --dry-run   # ein Ticket testweise (schreibt nichts)
python -m tanss_triage --ticket 250312    # ein Ticket scharf nachziehen
python -m tanss_triage --duplicate 260148 --dry-run   # Duplikatprüfung testweise (schreibt nichts)
python -m tanss_triage --duplicate 260148  # Duplikatprüfung scharf, auch wenn schon geprüft
python -m tanss_triage --mail-ticket 261174 --dry-run # Mail-Ticket testweise aufbereiten (schreibt nichts)
python -m tanss_triage --mail-ticket 261174  # Mail-Ticket scharf, auch wenn schon bearbeitet
python -m tanss_triage --graph-check --dry-run  # Graph-Zugang prüfen (legt nichts an)
python -m tanss_triage --smtp-check        # Testmail an die Empfänger der Ausfall-Mail
python -m tanss_triage --identify 0711000001       # Rufnummernauflösung ansehen
python -m tanss_triage --mail 356324       # Mail samt Anhängen zeigen (Diagnose)
```

**Empfohlener Ersttest** auf dem Server: ein bekanntes Voicemail-Ticket mit
`--ticket <id> --dry-run` durchspielen und das geplante Ergebnis im Log
ansehen, dann ohne `--dry-run` scharf schalten. Für die Duplikat-Erkennung
genauso: `--duplicate <id> --dry-run` mit einem Ticket, zu dem beim selben
Kunden ein offenes Geschwisterticket existiert - das Log zeigt die
Entscheidung und den Kommentartext (Details der Sichtung mit
`[logging] level = "DEBUG"`).

Downtime holt der Dienst selbst nach: die Poll-Cursor stehen in der
State-DB, nach einem Neustart wird ab dem letzten Stand weitergemacht.
Nur beim allerersten Start (ohne State-DB) greift stattdessen der
konfigurierte Rückblick (`initial_lookback_minutes`); die Cursor der
Duplikat-Erkennung werden beim ersten Lauf nur gesetzt.

## Entwicklung

```bash
.venv/bin/python -m pytest        # Tests, ohne Netz und ohne Modelle
```

Struktur: `poller.py` fragt die Datenbank nach neuen Sprachaufnahmen und
nach Tickets, die erstmals bei einer Firma liegen, und füllt eine Queue
mit Paaren (Handler, Ticket-ID); `worker.py` arbeitet sie sequenziell ab
(Whisper lastet die CPU allein aus, und die Duplikatprüfung soll den
fertigen Betreff sehen),
`processor.py` orchestriert die Audio-Verarbeitung pro Ticket,
`duplicates.py` die Duplikatprüfung, `tanss_client.py` kapselt die
REST-API (Login-Eigenheiten: Header `apiToken`, 2-Minuten-Idle-Timeout,
automatischer Re-Login), `db.py` die lesenden Datenbankabfragen,
`assigner.py` enthält die Zuordnungsregeln, `triage.py`/`llm.py` den
LLM-Schritt. Weitere Trigger docken am Poller an, weitere Aktionen als
Handler in `cli.serve`.

Versionierung: SemVer in [VERSION](VERSION), Änderungen in
[CHANGELOG.md](CHANGELOG.md) nachführen.
