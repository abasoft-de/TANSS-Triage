# Changelog

Alle nennenswerten Änderungen an TANSS-Triage stehen in dieser Datei.

Das Format folgt [Keep a Changelog](https://keepachangelog.com/de/1.1.0/),
die Versionierung folgt [SemVer](https://semver.org/lang/de/) (x.y.z).

## [0.15.0] - 2026-12-29

### Geändert

- **Gegliederte Ticketbeschreibung** (Sprachnachricht und Mail): statt
  eines Fließtext-Absatzes ein Kernsatz, darunter Stichpunkte (mehrere
  Anliegen nummeriert, je Punkt höchstens 140 Zeichen), bei Bedarf die
  Zwischenzeilen "Auswirkung:" und "Bisher:", die Zeile "Gewünscht: ..."
  und der Kontaktblock. Wer sich meldet, steht im Kontaktblock statt im
  ersten Satz ("Fr. Müller meldet ..."). Systemmeldungen bekommen dieselbe Form mit Geräteblock und
  "Meldung:" am Ende; "Schweregrad:" nur, wenn die Meldung ihn als
  solchen nennt. Die Regeln stehen einmal im Code
  (`triage.DESCRIPTION_RULES`); `tidy_description` entfernt mehrfache
  Leerzeilen, Markdown-Fettdruck und fremde Aufzählungszeichen. Bestehende
  Tickets bleiben, wie sie sind.
- **Postfach-Abruf während einer Wache alle 5 s** (`[mail_loop]
  watch_poll_seconds`) statt 15 s und in leicht wechselndem Abstand. Traf
  die Auto-Antwort regelmäßig kurz vor dem Abruf von TANSS ein, lief die
  Schleife trotz Postfach-Zugriff weiter - in der Simulation 59 Tickets je
  Stunde.
- **Ein Hinweis-Kommentar statt vieler:** Was sich ansammelt, bis der
  Worker an der Reihe ist, steht in einem Kommentar (#261188 bekam drei);
  weitere gibt es nur für abgefangene Mails, nicht je Ticket. Scheitert
  das Löschen im Postfach, steht das je Mail einmal im Journal (566 Zeilen
  am 15.12.2026), und der Hinweis sagt, dass die Schleife weiterläuft.
- **"PRAXISAUSFALL !! ..." statt "SERVERAUSFALL !! ..."** im Betreff der
  Tickets: Erkannt wird, dass die Praxis nicht arbeiten kann, nicht der
  Ausfall des Servers. Beim Update `[outage] title_prefix` in der
  `config.toml` anpassen, sonst gilt dort weiter das alte Präfix.
- **Keine Kundendaten mehr im Projekt:** Beispiele in Doku, Kommentaren,
  Prompts und Tests nennen nur noch erfundene Praxen, Personen,
  Rufnummern, Adressen und Seriennummern.

### Hinzugefügt

- **Ausfall-Mail:** Erkennt das Programm einen Praxisausfall, schickt es
  eine Mail "TANSS-Triage: Praxisausfall bei <KUBEZ>" an `[outage]
  mail_recipients` (leer = aus) - formatiert, mit reinem Text als Ersatz,
  eine je Ticket. Das SMTP-Konto steht in der `.env`
  (`SMTP_*`; TLS, SSL oder RAW). `--smtp-check` verschickt eine Testmail
  mit Link zu einem Testticket.
- **Simulation von Mailschleifen** (`tests/loop_simulation.py`): TANSS,
  Postfach und Autoresponder nachgebildet, Wache und
  Auto-Antwort-Erledigung echt, mit verschiedenen Taktlagen.
- **Langsame Mailschleifen:** Dauert eine Runde länger als `watch_minutes`,
  sah jede Wache nur ein Ticket und erkannte nichts. Jetzt macht die
  dritte Auto-Antwort in Folge (binnen 6 Stunden, ohne anderes Ticket und
  ohne Mail aus TANSS dazwischen) die Schleife.
- **Vorbeugend löschen auch bei Confixx:** Dessen Autoresponder setzt
  kein `In-Reply-To`, übernimmt aber die Message-ID der
  Eingangsbestätigung als eigene. Daran erkennt ihn die Wache jetzt vor
  dem ersten Ticket.

### Behoben

- **Falsche Mailschleifen:** Die Wache zählte Mails, statt zu prüfen,
  worauf sie antworten. Am 22.12.2026 wurden so zwei Abwesenheitsnotizen
  auf dieselbe Mail einer Kollegin (#262408) zum
  "Mailschleifen-Sammelticket" #263253. Eine Runde ist jetzt nur, was auf
  eine Eingangsbestätigung antwortet. Ohne Auto-Antwort-Header braucht es
  drei gleichartige Mails statt zwei: In 9.856 echten Mails seit Juli hielt
  die Wache 17 doppelt geschickte Mails ("Unterzeichneter
  Wartungsvertrag", "IK-Zeichen") für Schleifen, jetzt keine mehr.
- **Sammelticket trotz gestoppter Schleife** (#263268): Die Antwort einer
  zweiten Adresse auf die auslösende Mail geht ins Originalticket.
- **Alte Antworten nach einem Neustart:** Die Wache las die letzten Mails
  noch einmal und begann für Stunden alte Antworten eine Wache (#262994);
  zwei davon hätten eine Schleife ergeben.
- **Auto-Antwort auf die Bestätigung blieb liegen,** wenn kurz vorher
  jemand dem Absender geschrieben hatte. An der Message-ID ist zu
  erkennen, dass sie nicht der Kollegin gilt.

## [0.14.0] - 2026-12-16

### Hinzugefügt

- **Mailschleifen-Sammelticket** (`[mail_loop] collect`, `collect_tag_id`,
  `collect_fallback_company_id`): Im Originalticket bleibt eine
  automatische Antwort; das nächste Schleifenticket wird zum
  "Mailschleifen-Sammelticket <Absender> - akuter Handlungsbedarf", alle
  weiteren gehen dort hinein. #262635, ein echtes Kundenticket, bekam am
  15.12.2026 58 Mails und 56 Kommentare. Angelegt wird nichts: Ein Ticket
  der Schleife bekommt Betreff, Beschreibung und den Tag "Interne-IT". Es
  bleibt offen und bekommt keine Leistung. Ist das Originalticket selbst
  nur eine automatische Antwort, wird es zum Sammelticket. Eine wieder
  auflebende Schleife nutzt dasselbe Sammelticket. Mail-Triage,
  Duplikatprüfung und Auto-Antwort-Erledigung lassen es in Ruhe.
- **Auto-Antwort ins Ursprungsticket** (`[auto_reply] merge_into_origin`,
  `origin_minutes`): Antwortet ein Postfach automatisch auf eine Mail, die
  jemand aus einem Ticket geschrieben hat, wird das Ticket der Antwort
  sofort in dieses Ticket zusammengeführt statt nach 15 Minuten
  geschlossen. In 60 Tagen erzeugten 37 solche Antworten von 18 Absendern
  ein eigenes Ticket; die Kolleg*innen schlossen sie meist von Hand, bevor
  der Dienst an der Reihe war. Die Mail-Triage (LLM) entfällt für diese
  Tickets. Am Zielticket bleiben Status und Zuweisung, auch ein erledigtes
  bleibt erledigt (geprüft an #262996). Gesucht wird ab der Sendezeit der
  Antwort - #262994 kam 20 Minuten verspätet an. Fällt zurück auf das
  Schließen, wenn sich kein Ticket findet oder TANSS ablehnt.
- **Wiederholte Auto-Antworten löschen** (mit `[mail_loop] prevent`): Hängt
  dieselbe Auto-Antwort schon am Ticket, aus dem dem Absender geschrieben
  wurde, löscht die Wache die Wiederholung im Postfach (eine Praxis
  antwortete am 15. und 16.12. auf zwei Mails aus #252857).

### Behoben

- **Verfrühte Meldung zur Fortsetzung einer Schleife:** Das Journal
  meldete "setzt die Schleife mit Originalticket … fort" schon beim Start
  der Wache - auch wenn die Antwort dann nachweislich zu einem anderen
  Ticket gehörte und dorthin zusammengeführt wurde (15.12.2026, 15:39:
  angekündigt #262635, zusammengeführt in #262914). Die Meldung kommt
  jetzt erst, wenn das Originalticket feststeht, und nur, wenn es das der
  früheren Schleife ist.

## [0.13.1] - 2026-12-15

### Hinzugefügt

- **Automatische Antworten schließen** (`auto_reply.py`,
  `[auto_reply]`): Tickets, die nur aus der automatischen Antwort eines
  Postfachs an Menschen bestehen - Praxis-Info für Patienten,
  Abwesenheitsnotiz, "Ihre Mail ist eingegangen" -, bekommen eine Leistung
  ("Automatische Rückantwort - automatisch geschlossen.", Typ 55, 0 Min.),
  werden dem API-Benutzer zugewiesen und geschlossen. Erkannt am
  Auto-Antwort-Header oder, ohne Header, an der neuen Art "autoantwort"
  der Mail-Triage. Meldungen von Geräten und Programmen (Backup,
  Sensorwerte), Systemabsender und Unzustellbarkeitsmeldungen bleiben
  offen. Anlass: #262095. Mit "Automatische Rückantwort" o. ä. von Hand
  geschlossen wurden seit #250000 rund 270 Tickets - darunter auch
  Unzustellbarkeits- und Rechnungsmails, die weiter offen bleiben.
- **Vorrang der Schleifen-Wache:** Geschlossen wird erst nach
  `delay_minutes` (15) und nur, wenn die Wache das Ticket nicht mehr
  beobachtet und es keiner Schleife gehört (`MailLoopGuard.claim`). Die
  Vormerkung steht im State (Status "pending") und übersteht einen
  Neustart.
- **Graph-Anmeldung mit Client-Secret:** `GRAPH_CLIENT_SECRET` in der
  `.env` (nur dort) ersetzt das Zertifikat - für die App-Registrierung, die
  auch TANSS nutzt. Ohne Secret bleibt es beim Zertifikat.
- **Wieder aufgelebte Mailschleifen** (`[mail_loop] resume_hours`, 6):
  Das Originalticket einer beendeten Wache gilt je Absender weiter.
  Startet für denselben Absender eine neue Wache und lässt sich ihre
  erste Schleifenmail keinem anderen Ticket zuordnen, wird ins alte
  Originalticket zusammengeführt; der Hinweis-Kommentar nennt die
  Fortsetzung. Hat jemand dem Absender inzwischen geschrieben, bleibt es
  eine neue Schleife. Der Vermerk steht im State und übersteht einen
  Neustart. Anlass: #262189 - der Mailserver einer Praxis hielt eine
  Auto-Antwort 19 Minuten zurück, die Wache war ausgelaufen, die
  fortgesetzte Schleife landete mit 132 Tickets in einem zweiten
  Sammelticket neben #262152. Lehnt TANSS das Zusammenführen ins alte
  Ticket ab (etwa weil es geschlossen ist), sucht die Wache ein neues
  Originalticket, vergisst den Vermerk und nennt das alte Ticket im
  Kommentar.
- **Vorbeugend löschen** (`[mail_loop] prevent`, aus; nur mit
  `intercept`): Die Wache fragt das Postfach ständig ab und löscht jede
  automatische Antwort auf eine Mail von TANSS (`In-Reply-To` aus
  `tanss_message_domain`, sonst Host der `base_url`) ohne Ticketnummer im
  Betreff, bevor TANSS daraus ein Ticket samt Bestätigung macht. Liegen
  bleibt sie, wenn aus TANSS in den 15 Minuten davor jemand an den
  Absender schrieb. In 60 Tagen hätte das 406 Mails (42 Tickets, 11
  Absender) getroffen. `--graph-check` markiert die Kandidaten mit
  `[weg]`.

### Behoben

- **Schleifenmail im Postfach nicht wiedererkannt**
  (15.12.2026): TANSS speichert Mails ohne Zeichensatz-Angabe mit "?" statt
  Umlaut, Graph liefert sie richtig - der Textvergleich kam auf 87,8 %
  statt der nötigen 90 %, die Wache ließ jede Schleifenmail liegen. Der
  Vergleich setzt jetzt Umlaute, andere Nicht-ASCII-Zeichen und "?"
  gleich (100 %).
- **`Precedence: junk` gilt als Auto-Antwort:** So kennzeichnen klassische
  Autoresponder ihre Antworten; in 30 Tagen waren es 16 Mails, alle
  Auto-Antworten von Praxen. Die Wache beginnt damit schon beim ersten
  Ticket und erkennt die Mail im Postfach am Header. `bulk` und `list`
  (Newsletter, fremde Ticketsysteme) bleiben außen vor.
- **Zusammengeführte Auto-Antworten nicht schließen:** Führte die Wache
  ein Schleifenticket zusammen und startete der Dienst danach neu, wusste
  die Wache nichts mehr davon - die Auto-Antwort-Erledigung wollte das
  Ticket schließen, TANSS lehnte die Leistung ab
  (`SUPPORT_VALIDATION_ERROR_WRONG_VALUE` für `ticketId`). Jetzt prüft sie
  vorher in der Datenbank, ob die Mail noch am Ticket hängt, und nimmt
  auch die Ablehnung als "zusammengeführt". Anlass: #262685.
- **Versionsangabe:** Die Datei `VERSION` (Startzeile, `--version`) stand
  seit 0.13.0 noch auf 0.12.0. Ein Test hält sie jetzt gleich mit der
  `pyproject.toml`.
- **Graph-Fehler vollständiger im Log** (1000 statt 300 Zeichen): Bei
  einem 403 stand der Teil, der das fehlende Recht nennt, nicht mehr drin.
- **PyAV begrenzt** (`av>=11,<19`): Ein frisch angelegtes venv zog PyAV
  19, das das `metadata_errors` von faster-whisper 1.2.1 nicht mehr kennt
  - jede Sprachnachricht scheiterte mit `TypeError: open() got an
  unexpected keyword argument 'metadata_errors'`. Ein Test prüft den
  Aufruf.
- **Geschlossene Tickets:** Wird eine Sprachnachricht erst verarbeitet,
  nachdem jemand das Ticket geschlossen hat, steht das Transkript als
  Kommentar drin, das Ticket-Update (Betreff, Firma) entfällt mit einer
  Logzeile - statt mit `CANT_CHANGE_CLOSED_TICKETS` abzubrechen. Anlass:
  #262569.

### Geändert

- **Schleifenmails werden gelöscht statt verschoben:** Die Wache löscht
  die abgefangene Mail über Graph; sie landet in "Gelöschte Elemente" und
  lässt sich dort zurückholen. Der Quarantäne-Ordner
  (`quarantine_folder`) entfällt, `--graph-check` ändert nichts mehr im
  Postfach. Eine Mail, die beim Löschen schon weg ist (404), gilt als
  erledigt.
- **Postfach-Abruf seltener:** `poll_interval_seconds` 15 statt 5 - nur
  solange eine Wache läuft. Neu `tanss_fetch_seconds` (60): TANSS holt
  minütlich ab, nachgemessen an den Anlagezeiten der Mail-Tickets. Der
  Start prüft, dass der Abruf zwischen 10 s und der Hälfte des
  TANSS-Abrufs liegt. Das Graph-Kontingent (10.000 Aufrufe je 10 Minuten
  je App und Postfach) teilt sich die Wache mit TANSS; 15 s sind 40
  Abrufe in 10 Minuten.
- Leistung und Schließ-Update für leere Sprachnachrichten kommen aus dem
  neuen `closing.py`, das auch die Auto-Antworten nutzen.

## [0.13.0] - 2026-12-07

### Hinzugefügt

- **Praxisausfall auch bei Mail-Tickets**: Die Mail-Triage fragt das LLM
  im selben Aufruf, ob die Praxis insgesamt nicht arbeiten kann - mit
  derselben Regel wie bei Sprachnachrichten (`OUTAGE_RULES`, gemeinsam
  genutzt). Dann bekommt das Ticket den Betreff "SERVERAUSFALL !! ..."
  (ein von Hand geänderter bleibt), Fälligkeit und Deadline sofort und den
  Tag DRINGEND. Das gilt nur für Mails von Menschen; Systemmeldungen
  ("Server offline") zählen nie, weil sie oft kommen und sich häufig von
  selbst erledigen. Ausschalten mit `[outage] mail_tickets = false`.

## [0.12.0] - 2026-12-04

### Hinzugefügt

- **Formular-Mails zuordnen** (`mail_assignment.py`,
  `[mail_assignment]`, ohne LLM): Mails aus dem EVA-Supportformular melden
  den Kundenkürzel der Praxis und den Namen der Person ("Kubez aus System:
  MUSTER", "Name: Dr. Testarzt"); TANSS legt das Ticket trotzdem ohne Firma
  an.
  - **Firma**: Das Ticket bekommt sofort die Firma mit genau diesem KUBEZ -
    nur, wenn der Kürzel eindeutig einer nicht gesperrten Firma gehört und
    das Ticket noch keiner Firma gehört. Die Duplikatprüfung folgt dadurch
    gleich danach statt erst nach der Zuordnung von Hand. Nachgemessen an
    809 Formular-Tickets seit 01.10.: 765 ordneten die Kolleg*innen genau
    dem gemeldeten KUBEZ zu, 13 einer anderen Firma - meist der
    Zweigstelle (MUSTER -> MUSTER1) -, 30 hatten ein leeres Feld.
    Anlass: #261605.
  - **Person**: Der Name wird gegen die aktiven Ansprechpartner der Firma
    abgeglichen (Nachname, bei Gleichstand der Vorname; Titel und Anrede
    zählen nicht). Passt genau einer, wird er Zuweisung und - falls leer -
    Melder. Nachgemessen an 814 Formular-Tickets: eindeutig in 72 %,
    davon zu 90 % die Person, die auch die Kolleg*innen zugewiesen haben.
    Telefon und E-Mail taugen dafür nicht (Praxisnummer und info@ hängen
    an irgendeinem Ansprechpartner).
- **Person per LLM** (`[mail_triage] assign_person`): Bei freien Mails
  und Formular-Mails, deren Name keinen Ansprechpartner eindeutig trifft,
  wählt das LLM der Mail-Triage die schreibende Person aus den
  Ansprechpartnern der Firma (Name, Funktion, E-Mail) - im Zweifel keine.
  Die id wird gegen die Liste geprüft. Nur bei Mails von Menschen, nicht
  bei Systemmeldungen.
- Für beide gilt: Zugewiesen wird nur, wenn die Zuweisung leer ist oder
  bloß auf die Firma des Tickets zeigt; der Melder nur, wenn er leer ist
  (bei freien Mails setzt ihn TANSS oft schon selbst nach der
  Absenderadresse). Ohne Firma gibt es keine Person.

### Geändert

- **Ausrollen mit einer Passwortabfrage** (`deploy.ps1`): Klappt die
  Anmeldung nicht per Schlüssel, fragt das Skript das Passwort einmal ab
  und reicht es über `SSH_ASKPASS` an alle ssh- und scp-Aufrufe weiter
  (Ersatz für `sshpass`). Bisher fragte jeder der fünf Aufrufe einzeln.
  Ohne Rückfrage: `$env:TANSS_DEPLOY_PASSWORD`.
- **Leere Sprachnachrichten zugewiesen** (`[empty_voicemail]
  assign_to_self`, voreingestellt an): Beim automatischen Schließen wird
  das Ticket dem API-Benutzer zugewiesen, also dem Triage-Programm selbst,
  solange es niemandem zugewiesen ist. Bisher blieb die Zuweisung leer und
  wurde von Hand nachgetragen. Anlass: #261635.
- **Schleifen-Wache ohne Graph** (`[mail_loop]`): `enabled` heißt jetzt
  "erkennen und zusammenführen" und ist voreingestellt an - dafür genügt
  die TANSS-Datenbank. Das Abfangen im Postfach ist ein eigener Schalter,
  `intercept` (aus, braucht `[graph]`). Ohne Abfangen läuft die Schleife
  weiter; jedes neue Schleifenticket wird zusammengeführt, der
  Hinweis-Kommentar sagt das und kommt nur einmal je Schleife. Anlass:
  261508-261511 (03.12.2026), vier Auto-Antworten in einer Minute, die
  von Hand zusammengeführt werden mussten.
- Antworten zwei Adressen auf **dieselbe** Mail (gleiches `In-Reply-To`,
  etwa `info@` und das per Weiterleitung beteiligte `rezeption@` einer
  Praxis), gehören sie zu einer Wache und landen im selben Originalticket.
  Bewacht wird weiter je Absenderadresse.
- Nur **Antworten** zählen: Eine Wache beginnt nur noch bei
  `Auto-Submitted: auto-replied`, `X-Autoreply`, `X-Autorespond` oder
  `Precedence: auto_reply` (bzw. der Wiederholung einer fast gleichen Mail
  ohne Header). Selbst erzeugte Meldungen (`auto-generated`) waren bisher
  mitgezählt - zwei Benachrichtigungen desselben Dienstes in zehn Minuten
  hätten als Mailschleife gegolten. Sie bleiben jetzt der
  Systemmail-Bündelung.
- **Originalticket** auch über die letzte ausgehende Mail: Schreibt eine
  Kollegin der Praxis und deren Autoresponder antwortet ohne Ticketnummer,
  ist das Ticket dieser Mail das Original. TANSS speichert die Message-ID
  ausgehender Mails nicht, Empfänger und Versandzeit schon
  (`mails_receivers`). Im Fall oben wäre das #260736 gewesen.
- Die **Duplikatprüfung** lässt Tickets aus Auto-Antworten aus, solange
  die Wache läuft - ihr Hinweis wanderte sonst beim Zusammenführen ins
  Originalticket.

### Hinweis zum Update

- Steht in der `config.toml` auf dem Server `[mail_loop] enabled = false`,
  bleibt die Wache aus - für den Betrieb ohne Graph auf `true` setzen.

## [0.11.0] - 2026-11-30

### Hinzugefügt

- **Mail-Tickets aufbereiten** (`mail_triage.py`, `[mail_triage]`): Ein
  Ticket, das TANSS aus einer eingegangenen Mail anlegt, bekommt Betreff
  und Beschreibung im Hotline-Stil - wie Starface-Tickets über das
  Transkript. Die Betreff-Regeln sind dieselben (jetzt ein gemeinsamer
  Baustein, `triage.SUBJECT_RULES`).
  - Überschreib-Schutz je Feld: der Betreff nur, solange er dem der Mail
    entspricht, die Beschreibung nur, solange sie der Mailtext ist.
  - Unangetastet bleiben Starface-Mails, automatische Antworten, eigene
    Absender (`[duplicates] own_senders`), die Absender aus
    `exclude_senders`, Tickets ausgenommener Firmen (ABASTU), erledigte
    Tickets und was das LLM als sonstige Automatik einstuft (Antwortfeld
    `art`: `mensch`, `systemmeldung`, `automatik`).
  - Systemmeldungen (Systemabsender, `Auto-Submitted: auto-generated` oder
    laut LLM) behalten ihren Betreff; nur die Beschreibung wird zu einer
    kurzen Zusammenfassung mit Gerät, Seriennummer, Schweregrad und der
    Meldung im Original (`system_mails = true`).
  - MIME-Gerüst im Mailtext (`mime_text.py`): quoted-printable wird
    aufgelöst, base64-Anhänge (z. B. `SystemReport.xml` der iRMC) werden
    entpackt und als interne Dokumente ans Ticket geladen, mit dem
    Verarbeitungszeitpunkt im Namen. Bei 47 von 286 Systemmails seit
    November steckte das Gerüst im Text; aus 455 000 Zeichen wurden 531.
    Die Bereinigung gilt überall, wo Mailtext verarbeitet wird
    (`clean_mail_text`, `compact_form`): auch in den Prompts der
    Duplikatprüfung und im Textvergleich der Bündelung, der sonst bei
    iRMC-Meldungen zu drei Vierteln base64 verglich. Im Abgleich mit den
    Handzusammenführungen seit November: 99 statt 97 von 141 getroffen,
    keine zusätzlichen Fehlgriffe.
  - Genannte Ticketnummern bleiben in der Beschreibung ("Bezug: Ticket
    #..."); Zugangsdaten werden vor dem Aufruf geschwärzt.
  - Neuer Poll-Cursor `mail_ticket_max_mail_id` (erster Lauf setzt ihn nur),
    Einzellauf `--mail-ticket ID`.
  - Nachgemessen an 72 echten Mail-Tickets (Antworten von Claude Sonnet):
    alle Antworten verwertbar, Betreff im Mittel 58 Zeichen (höchstens 95).
    Von 45 Tickets, die die Kolleg*innen von Hand umbenannt hatten, blieb
    der LLM-Betreff bei dreien so nichtssagend wie der der Mail - dort gab
    der Mailtext nichts her.
- **Leere Sprachnachrichten schließen** (`[empty_voicemail]`): Ist jede
  Aufnahme eines Starface-Tickets leer und zusammen kürzer als
  `max_seconds` (10), legt das Programm eine Leistung an (Typ 55 "01 EVA
  Anwenderfragen", 0 Minuten, Abrechnungstyp 1, intern, Techniker =
  API-Benutzer) und setzt das
  Ticket auf erledigt. Nur aus den Status "neu"/"gesichtet" und nur,
  solange der Betreff noch der generische von Starface war. Ohne
  zugeordnete Firma gehen Ticket und Leistung an `fallback_company_id`.
  Scheitert die Leistung, holt der Poller das Schließen nach zehn Minuten
  nach (höchstens drei Versuche, State-Schlüssel `emptyclose:`); ein
  Einzellauf `--ticket ID` tut es sofort - solange das Ticket noch offen
  ist und den Betreff "Sprachnachricht ohne Inhalt" trägt. Steht die
  Leistung schon, wird keine zweite angelegt.
- **Gleichartige Systemmails bündeln** (`system_mails.py`,
  `[system_mails]`): Kommt eine Monitoring-, Backup- oder Gerätemeldung
  noch einmal, wird das neue Ticket ins älteste offene derselben Art
  zusammengeführt - derselbe Absender bei derselben Firma, Betreff und Text
  zu mindestens `similarity_percent` (90) gleich, bei identischem Betreff
  genügt für den Text `same_subject_percent` (75). Ohne LLM.
  - Der Vergleich (`similarity.py`) blendet Zeitstempel, Zähler und
    Messwerte aus, lässt aber Kennungen stehen (Seriennummern, Gerätenamen
    aus Buchstaben und Ziffern): zwei Geräte bleiben zwei Tickets. Ein
    Betreff, dem ein Gerät Einzelheiten anhängt, gilt als derselbe.
  - Nachgemessen an den 286 Systemmails seit Anfang November: 97 der 141
    Zusammenführungen, die die Kolleg*innen von Hand gemacht haben, hätte
    die Regel auch gemacht (69 %). Der Rest sind andere Ereignistypen
    desselben Vorfalls (Netzteil und Lüfter, "Temperature exceeded" und
    "operational again") oder ein zweites Gerät - die bleiben mit Absicht
    getrennt. Falsche Zusammenführungen fanden sich im Abgleich keine.
- **Mailschleifen stoppen** (`mail_loop.py`, `graph.py`, `[mail_loop]`,
  `[graph]`): TANSS bestätigt neue Mail-Tickets ohne Auto-Response-Header;
  ein Autoresponder des Kunden antwortet, TANSS legt wieder ein Ticket an.
  Die Schleifen-Wache (eigener Thread) erkennt das in der Datenbank - schon
  die erste automatische Antwort, die ein Ticket erzeugt, oder die zweite
  gleichartige Mail desselben Absenders -, liest dann das Postfach über
  Microsoft Graph im Sekundentakt und verschiebt die nächste Schleifenmail
  in einen Quarantäne-Ordner (wird angelegt), bevor TANSS sie abholt.
  - Abgefangen werden nur automatische Antworten des bewachten
    Absenders: Mails mit Auto-Antwort-Header oder - ohne Header - solche,
    deren Betreff und Text der Schleifenmail zu `similarity_percent`
    gleichen (Zeitstempel ausgeblendet). Von Hand geschriebene Antworten,
    Mails, die TANSS schon hat, und alles andere bleiben liegen.
  - Die Schleifentickets werden ins Originalticket zusammengeführt
    (`In-Reply-To` der ersten Schleifenmail, zeitlich eingegrenzt über
    `mails_receivers.sent`; sonst das Ticket, das derselbe Absender kurz
    zuvor ausgelöst hat); dort steht ein interner Kommentar "Mailschleife
    erkannt".
  - Anmeldung an Graph als Anwendung mit Zertifikat (`msal`, kein
    Client-Secret), Recht `Mail.ReadWrite`. Einzellauf `--graph-check`.
    Die Wache ist zunächst aus (`enabled = false`).
  - Durchgespielt mit 72 Mails aus echten Schleifen vom 09. bis 26.11.:
    jede Schleife löst bei der ersten automatischen Antwort eine Wache aus,
    die jeweils nächste Schleifenmail wäre abgefangen worden.
- **Namen in der Beschreibung**: Beide Aufbereitungen (Sprachnachricht und
  Mail) nennen die Person beim Namen ("Fr. Müller meldet ..."); nur ohne
  Namen steht "Anrufer"/"Anruferin" bzw. "Absender"/"Absenderin", passend
  gebeugt - auch in der Zeile nach dem Anliegen.
- `TanssClient`: `merge_tickets`, `create_support`, `current_employee_id`;
  das tolerante Ticket-Update (`apply_ticket_update`) ist aus dem Processor
  in den Client gewandert und kennt jetzt auch `statusId`.

### Geändert

- **Duplikat-Erkennung** kommt mit umgeschriebenen Mail-Tickets zurecht:
  Die Ursprungsmail wird auch daran erkannt, dass sie die erste Mail am
  Ticket ist und zur Anlagezeit kam (nicht mehr nur am Text der
  Beschreibung), und die Suche nach genannten Ticketnummern liest Betreff
  und Text der Ursprungsmail mit.
- **Duplikat-Erkennung lässt Systemmails aus**, solange die Bündelung
  eingeschaltet ist (Absender, Header oder LLM-Urteil der Mail-Triage):
  zwei sich gegenseitig meldende Hardware-Alarme (Warnung und Kritisch
  derselben Batterie) waren nur Rauschen neben der Bündelung.
- Reihenfolge je Poll-Zyklus: Audio, dann Mail-Tickets (Aufbereitung,
  Systemmail-Bündelung), dann Duplikatprüfung.
- Neue Abhängigkeit `msal`.

### Hinweise zum Ausrollen

- Der API-Benutzer braucht zusätzlich die Rechte, Tickets
  zusammenzuführen, Leistungen anzulegen, Tickets zu schließen und
  Dokumente an Tickets hochzuladen.
- `pip install .` muss in der Umgebung laufen, aus der der Dienst startet
  (wegen `msal`).
- Ob TANSS eine Leistung mit 0 Minuten annimmt, zeigt der erste Lauf an
  einem Test-Ticket; sonst `[empty_voicemail] duration_minutes` anheben.

## [0.10.0] - 2026-11-26

### Hinzugefügt

- **Nachrichten der Praxis** in der Duplikatprüfung: weitere eingehende
  Mails am Ticket (auch Kontaktformulare) und unsere Transkripte weiterer
  Sprachnachrichten. Ungeduldige Nachfragen ("warten immer noch auf ...")
  und wiederholte Anrufe stehen oft nur dort.
  - Sichtung: je Ticket der Anfang der jüngsten weiteren Mail bzw.
    Sprachnachricht. Nachprüfung: die ersten und letzten Nachrichten wie
    bei den Leistungen.
  - Nicht dabei: eigene Absender (neu: `[duplicates] own_senders`,
    Default `@abasoft.de` - Eingangsbestätigungen), Starface-Mails,
    ausgehende Mails und die Mail, aus der das Ticket entstand. Zitierte
    Verläufe unter Antworten werden abgeschnitten. Das Mail-Datum kommt
    aus dem Date-Header (`mails_headers`), die Tabelle `mails` hat keins.
  - Transkripte kommen aus den Ticket-Kommentaren (`posting`, Typ 3,
    Titel "Transkript: ..."); andere Kommentare, vor allem die eigenen
    Duplikat-Hinweise, bleiben draußen.
  - Ein Ticket "Sprachnachricht ohne Inhalt" zählt als Vergleich, wenn ein
    späterer Anruf am selben Ticket Inhalt hatte.
- **Passwörter werden geschwärzt**, bevor ein Text ans LLM geht
  (`masking.py`, `[masking]`): Duplikat-Prompts und Transkripte für die
  Starface-Aufbereitung. Drei Regeln - das Wort nach "Passwort:", "PIN
  1234" usw.; passwortartige Wörter (Klein- und Großbuchstaben bzw.
  Sonderzeichen und Ziffern, mindestens vier Wechsel der Zeichenart, z. B.
  "Sommer2024!"); Base64-Zeilen. URLs, E-Mail-Adressen, IP-Adressen,
  Zahlen, Pfade, Markup, Produktnamen wie "Eternus02" oder "Orga930M",
  fremde Ticketnummern und Mengen wie "2xLenovo" bleiben stehen;
  `keep_words` nimmt weitere aus. Erprobt an gut 12.000 echten
  Tickettexten: geschwärzt wird in knapp 2 % der Texte, im Messlauf in 7
  von 186 Prompts - alle zu Recht.
- **Geplante Termine**: Leistungen mit Datum in der Zukunft gehen
  gesondert als "geplant" in die Nachprüfung (höchstens zwei, die nächsten
  zuerst). Die ersten und letzten Leistungen wählt sie nur noch aus den
  vergangenen - vorab eingetragene Termine verdrängen den aktuellen Stand
  nicht mehr.

### Geändert

- **Serien mit gleichem Betreff** (Monitoring, wiederholte Mails): Der
  Hinweis nennt nur noch das älteste offene Ticket mit diesem Betreff -
  das, in das zusammengeführt wird - und die Größe der Serie, statt der
  drei jüngsten.
- **Strenger bei inhaltsarmen neuen Tickets** (nur Rückrufbitte, ein
  Stichwort wie "Drucker", leere Beschreibung): Beide LLM-Stufen melden
  ein Duplikat nur noch mit konkretem Bezug - dieselbe Person oder
  Rückrufnummer, dasselbe Gerät, ein Verweis auf das frühere Anliegen.
- **Duplikat-Hinweise mit Begründung**: Jeder Treffer trägt im Kommentar
  unter dem Betreff eine Begründung; weitere Treffer folgen nach einer
  Trennlinie (Vorlage: Ticket 260976). Bisher begründete nur die
  Nachprüfung, und auch das nur im Log.
- Hinter dem Betreff steht die Ticketnummer nicht mehr - sie steht schon
  in der Überschrift darüber.
- Die Nachprüfung schickt keine Leistungen ohne eigene Aussage mehr ans
  LLM: Protokolle verschickter Mails ("[Automatische Protokollierung des
  Ticket-E-Mail-Versandes]", die Mail liegt ohnehin am Ticket),
  Systemeinträge ("[System] ...") und reine Vermerke "Automatische
  Rückantwort". Sie werden vor der Auswahl der ersten und letzten
  Leistungen aussortiert und belegen keinen Platz mehr.
  - Die Sichtung (Stufe 1) liefert dafür ein neues Pflichtfeld
    `begruendung` je genanntem Ticket; die Nachprüfung schreibt ein bis
    drei Sätze statt einem.
  - Treffer ohne LLM bekommen eine feste Begründung (genannte
    Ticketnummer bzw. gleicher Betreff).
  - Im Log steht je Treffer eine Zeile `Duplikat von #… - <Begründung>`,
    gleich in welcher Stufe er entstand.

## [0.9.0] - 2026-11-16

### Hinzugefügt

- **Erkennung potenzieller Ticket-Duplikate** (`duplicates.py`,
  `[duplicates]`): Ein Ticket wird geprüft, sobald es erstmals bei einer
  Kundenfirma liegt - gegen die offenen Tickets desselben Kunden. Bei
  Verdacht bekommt das neue Ticket den Tag "Prüfen! pot. Duplikat"
  (`tag_id`, Default 181) und einen internen Kommentar mit dem Titel
  `Potenzielles Duplikat von Ticket #1234` und dem Text
  `"Titel des anderen Tickets" #1234`; weitere Treffer folgen im Text
  jeweils nach einer Leerzeile mit derselben Überschrift (höchstens
  `max_matches` Treffer, Default 3).
  - Drei Stufen: ohne LLM-Aufruf, wenn das neue Ticket die Nummer eines
    offenen Tickets desselben Kunden nennt (Betreff oder Text, für sich
    stehende Zahl ab fünf Stellen) oder exakt denselben Betreff trägt;
    Sichtung von Betreffs und Beschreibungsanfängen per LLM; Nachprüfung nur der
    unklaren Kandidaten mit Beschreibung und Leistungen (bis
    `services_head` + `services_tail` alle, sonst die ersten und die
    letzten). Antworten per JSON-Schema, nur vorgelegte Ticketnummern
    zählen.
  - Trigger im bestehenden Poll-Takt über zwei neue Cursor: neue Tickets
    mit Firma (`bug`) und Firmenzuweisungen aus dem Änderungsprotokoll
    (`entity_changes`, Feld `companyId`). Der erste Lauf setzt nur die
    Cursor - ein Deployment markiert keine Alttickets.
  - Jedes Ticket wird einmal geprüft (State `dup:<Ticket>`). Tickets der
    eigenen Firma (`exclude_company_ids`, Default ABASTU) und Tickets ohne
    Firma bleiben offen und werden geprüft, sobald sie bei einem Kunden
    liegen. Bei noch generischem Starface-Betreff wartet die Prüfung auf
    die Transkription und läuft direkt danach.
  - Fehlgeschlagene Prüfungen (LLM, Datenbank) werden nach zehn Minuten
    wiederholt, höchstens dreimal.
  - Verweigert TANSS dem API-Benutzer das Ticket (HTTP 403, etwa weil ihm
    das Recht "Tickets anzeigen (alle Abteilungen)" fehlt und das Ticket
    bei einer Abteilung liegt), endet die Prüfung vor dem ersten LLM-Aufruf
    mit einer Warnung und wird nicht wiederholt.
  - Ohne LLM ruht die Erkennung.
- Einzellauf `--duplicate <ID>` (mit `--dry-run` kombinierbar) für Test
  und Diagnose; prüft auch ein schon geprüftes Ticket.

### Geändert

- Die Worker-Queue trägt Paare (Handler, Ticket-ID); Audio-Verarbeitung und
  Duplikatprüfung teilen sich die Queue und laufen in ihrer Reihenfolge.
- Poller: Scheitert eine einzelne Abfrage, werden die Funde der übrigen
  trotzdem eingereiht. Bisher gingen sie verloren, obwohl deren Cursor
  schon weitergerückt waren.
- Die Startzeile im Log nennt den Zustand der Duplikat-Erkennung.

## [0.8.0] - 2026-09-29

### Geändert

- **Modell Claude Sonnet 5.5** (`claude-sonnet-5-5`) statt Sonnet 5 - gleicher
  Preis, gleicher Prompt.
- **Structured Outputs**: Die Claude-API bekommt das Antwortformat als
  JSON-Schema (`output_config.format`, `triage.TRIAGE_SCHEMA`) und kann nur
  noch gültiges JSON mit genau den Feldern betreff, beschreibung, melder_id
  und praxisausfall liefern - kein Code-Zaun, kein Erklärtext, kein
  fehlendes Feld. Der tolerante Parser bleibt für lokale Modelle
  (`openai_compatible`), denen kein Schema mitgegeben wird.
- `[llm] max_tokens` von 1500 auf 16000: Das Denken des Modells zählt mit
  hinein, eine abgeschnittene Antwort wäre kein gültiges JSON. Es ist nur
  eine Obergrenze, abgerechnet wird der tatsächliche Verbrauch. **Steht in
  der config.toml auf dem Server noch `max_tokens = 1500`, den Eintrag
  anheben oder löschen.**
- Abhängigkeit `anthropic>=1.4,<2` (vorher `>=0.40`), damit `deploy.ps1`
  das SDK auf dem Server auf einen Stand mit Structured Outputs und
  Fallbacks hebt.

### Hinzugefügt

- **Ersatzmodell bei Ablehnung**: `[llm] fallbacks = "default"` - lehnt
  Claude eine Anfrage ab, rechnet serverseitig das von Anthropic nach
  Ablehnungsgrund gewählte Modell weiter (Beta
  `server-side-fallback-2026-07-01`). `""` schaltet es ab.
- Eine Ablehnung (`stop_reason` refusal, samt Kategorie) oder eine bei
  `max_tokens` abgeschnittene Antwort landet als eigene Warnung im Log; das
  Ticket bleibt dann unverändert.

## [0.7.0] - 2026-09-23

### Hinzugefügt

- **Feste Abteilung HLE**: Jedes Starface-Ticket wird der HLE zugewiesen
  (`assignedToDepartmentId`, `[departments] id`, Default 8), solange es
  noch keiner Abteilung zugewiesen ist - auch ohne LLM. Die HLE ist gut
  besetzt und verteilt selbst weiter. (Eine LLM-gestützte Zuordnung auf
  HLE/HLT/Vertrieb war entworfen und getestet, ist aber auf Vorgabe
  wieder entfallen.)
- **Praxisausfall**: Kann die Praxis insgesamt nicht arbeiten (Server weg,
  EVA startet nirgends, "Praxis steht still"), setzt das LLM das neue
  Feld `praxisausfall`. Das Programm stellt dem Betreff "SERVERAUSFALL !! "
  voran (innerhalb der 100 Zeichen), setzt Fälligkeit und Deadline auf
  jetzt und hängt den Tag DRINGEND an (`POST /api/v1/tags/assignment`,
  vorhandene Tags bleiben). Ein manuell geänderter Betreff bleibt auch hier
  stehen; die Abteilung bleibt HLE. Nur ein echtes JSON-`true` zählt, der
  Prompt verlangt im Zweifel `false`; ein indirekt ausgesprochener
  Stillstand ("brauchen Hilfe, damit wir arbeiten können") zählt. Probelauf
  mit Sonnet 5 gegen alle 71 Voicemails seit 15.09. und danach gegen die 22
  Grenzfälle darunter: die drei echten Totalausfälle erkannt, kein
  Fehlalarm - auch nicht bei einzelnem Arbeitsplatz, Homeoffice,
  Kartenleser oder Internet allein. Abschaltbar über `[outage] enabled`,
  der Tag über
  `[outage] tag_id = 0`. Der API-Benutzer braucht zusätzlich das Recht
  "Ticket-System: Deadline bearbeiten".

### Geändert

- Betreff-Regel ergänzt: Nennt der Anrufer nur Namen, Praxis oder
  Rückrufnummer, ist das eine Rückrufbitte ("Rückruf erbeten -> RR ..."),
  keine leere Nachricht.

## [0.6.2] - 2026-09-22

### Hinzugefügt

- Als letzte Zeile zu jedem verarbeiteten Ticket steht der aufrufbare
  TANSS-Link im Log
  (`.../index.php?section=bug&sub=view&neueFirma=<firmenID>&bugID=<id>`,
  Format aus der Wissensbasis - `neueFirma` wechselt zugleich den
  angezeigten Kunden). Liegt die API hinter `/backend`, fällt das Präfix
  für den Oberflächen-Link weg.

### Behoben

- **Zuweisung wurde nicht gesetzt**: Der Dienst trug Firma und Auftraggeber
  ein, ließ die Ticket-Zuweisung (`bug.linkTypID`/`linkID`, in der API
  `linkTypeId`/`linkId`) aber auf 0 stehen - Kolleg*innen mussten sie von
  Hand nachziehen. Sie zeigt jetzt auf den Ansprechpartner (Typ 3), wenn
  ein Melder ermittelt wurde, sonst auf die Firma (Typ 2). Eine bereits
  gesetzte Zuweisung bleibt unangetastet. (Belegt an den Bestandsdaten:
  bei Typ 2 ist `linkID` ausnahmslos die firmenID, bei Typ 3 ausnahmslos
  ein Ansprechpartner der Ticketfirma.)

## [0.6.1] - 2026-09-21

### Behoben

- **Betreffänderung galt als Fehler, obwohl sie ankam**: Ändert das PUT
  auf `/api/v1/tickets/{id}` den Betreff, antwortet TANSS mit
  `HTTP 400 RUNTIME_EXCEPTION` - die Änderung wird aber gespeichert
  (Betreff, Text, Firma, Melder stehen im Ticket, die Historie
  protokolliert sie). Seit 0.6.0 setzt der Dienst den Betreff, damit lief
  jedes Voicemail-Ticket in einen ERROR samt Traceback, obwohl die Arbeit
  getan war (Tickets 254701 und 254708 am 21.09.2026). Nach einem
  fehlgeschlagenen Update wird das Ticket jetzt erneut gelesen: stimmen
  Betreff, Text, Firma und Melder, bleibt im Log nur die gewohnte
  Erfolgsmeldung "Ticket <id> aktualisiert (...)" - die irreführende
  Fehlermeldung wird zurückgehalten (sie steht auf DEBUG, falls sie doch
  einmal gebraucht wird). Fehlt etwas, bleibt es ein Fehler mit Traceback.
  Die Ursache liegt in TANSS - dort mit der traceId aus der Antwort zu
  klären.

## [0.6.0] - 2026-09-21

### Geändert

- **Betreff im Stil der Hotline**: Die LLM-Anweisung für den Ticketbetreff
  ist aus den bestehenden HLE-/HLT-Betreffen abgeleitet (Stichprobe: 8.890
  Betreffe aus 2026, darunter 1.227 Voicemail-Tickets, deren Starface-
  Betreff eine Kollegin ersetzt hat). Verlangt werden jetzt Telegrammstil
  ohne Floskeln und Satzpunkt (Ziel 30-90 Zeichen), die Hausabkürzungen
  (EVA, KIM, ePA, eRP, KT, HZV, PAL, RR ... - 36 % dieser Betreffe enden
  auf einen RR-Hinweis, nur 0,9 % schreiben "Rückruf" aus), höchstens drei
  Anliegen mit " + " verbunden, Zusätze mit " -> " angehängt sowie ein
  Rückrufhinweis mit der im Gespräch genannten Nummer und Uhrzeit.
- Der Nachname des Anrufers darf im Rückrufteil stehen ("... -> RR Frau
  Meier 07141 141210"), nicht am Betreffanfang - 17 % der von Hand
  vergebenen Betreffe nennen die Person, weil bei einer Sammelnummer sonst
  unklar ist, wen man zurückruft. Praxis- und Firmennamen bleiben draußen
  (die Firma hängt am Ticket), und die übermittelte Anrufernummer gehört
  ausdrücklich nicht in den Betreff - nur eine, die der Anrufer nennt.
- Sprachnachrichten ohne Inhalt (Piepton gehört, aufgelegt) bekommen ohne
  LLM-Aufruf den Betreff "Sprachnachricht ohne Inhalt" - so heißen solche
  Tickets auch von Hand.

- **Klartext statt IDs im Log**: Die Meldung nach einem Ticket-Update nennt
  jetzt die KUBEZ der Firma und den Namen des Melders ("Firma MUSTER,
  Melder Hr. Dr. med. Max Muster") statt der Datensatz-IDs; ohne
  Datenbank bleibt es bei "Firma #2249". Das gilt auch für die
  Dry-run-Ausgabe (die zusätzlich den geplanten Betreff zeigt), die Warnung
  über eine nicht ladbare Ansprechpartnerliste und die Begründung
  "<Name> arbeitet in mehreren Firmen", die im Kommentar landet.

### Hinzugefügt

- `[llm] subject_abbreviations_extra` in der config.toml: ergänzt die
  eingebaute Abkürzungsliste (ersetzt sie nicht), damit neue Kürzel ohne
  Deployment dazukommen.

### Behoben

- Ein zu langer LLM-Betreff wurde bei 200 Zeichen gekappt und ungeprüft
  geschrieben, obwohl `bug.ueberschrift` ein `varchar(100)` ist. Gekürzt
  wird jetzt auf 100 Zeichen an der Wortgrenze (mit Auslassungszeichen);
  Zeilenumbrüche im Betreff fallen weg.

## [0.5.0] - 2026-09-16

### Geändert

- **Webhook durch Polling ersetzt**: Die TANSS-Event-Regeln sind für
  diesen Anwendungsfall zu eingeschränkt (Trigger per API nicht setzbar,
  Regel feuerte nicht). Der Dienst pollt jetzt die TANSS-Datenbank im
  konfigurierbaren Intervall (`[polling] interval_seconds`, Default 60)
  nach neuen Sprachaufnahmen: neue Mail-Anhänge (`mails_attachments`) und
  neue Ticket-Dokumente (`bug_files`), jeweils über einen in der State-DB
  persistierten ID-Cursor. Ein Neustart holt verpasste Zeit dadurch
  automatisch nach; beim allerersten Start greift
  `initial_lookback_minutes` (Default 60).

### Entfernt

- Webhook-Server, `[webhook]`-Konfiguration sowie die CLI-Kommandos
  `--register-webhook` und `--list-webhooks`.

## [0.4.1] - 2026-09-15

### Geändert

- Ohne LLM (oder wenn der LLM-Lauf scheitert) wird die Ticketbeschreibung
  eines Starface-Tickets durch das reine Transkript ersetzt, solange noch
  die Starface-Boilerplate darin steht. Der Betreff bleibt ohne LLM
  unangetastet; manuell ersetzte Beschreibungen ebenfalls.

## [0.4.0] - 2026-09-15

### Behoben

- **Rufnummern-Zuordnung funktioniert jetzt real**: `POST
  /api/v1/phoneCalls/identify` antwortet - anders als dokumentiert - nicht
  mit `fromPhoneNrInfos`/`foundType`/`items`, sondern flach mit
  `fromCompanyId`/`fromEmployeeId`/`numberIdentifyState`. Die Auswertung
  versteht jetzt beide Formen. Da die flache Antwort weder
  Zentrale-vs-Durchwahl noch Eindeutigkeit hergibt, klärt das eine
  Read-only-DB-Prüfung (Ziffernvergleich gegen die Nummernfelder von
  `firmen` und `mitarbeiter`): Melder wird nur gesetzt, wenn die Nummer
  nicht die Firmenzentrale ist und genau einem aktiven Mitarbeiter
  gehört; ohne DB wird nur die Firma zugewiesen.

## [0.3.4] - 2026-09-15

### Geändert

- Rufnummern-Zuordnung fragt zuerst die nationale Schreibweise an (der
  Normalfall) und nur bei Fehlschlag die gelieferte 0049-Form - spart
  pro Voicemail einen API-Aufruf.

## [0.3.3] - 2026-09-15

### Behoben

- Rufnummern-Zuordnung fand national gepflegte Nummern nicht: Starface
  liefert international (0049711000000), TANSS speichert national
  (0711/000000), und der identify-Endpunkt gleicht das 0049-Präfix nicht
  selbst an. Findet die gelieferte Nummer nichts, wird jetzt zusätzlich
  die auf 0... normalisierte Schreibweise probiert (0049/+49 -> 0;
  ausländische Nummern bleiben unverändert).

## [0.3.2] - 2026-09-15

### Geändert

- Kommentar-Titel ist wieder "Transkript: <Dateiname>".
- Der Idempotenz-Marker steht nicht mehr im Kommentar (Vorgabe). Gegen
  Doppelverarbeitung schützt damit allein die State-DB; Marker aus
  älteren Versionen werden in der Historie weiterhin erkannt.

## [0.3.1] - 2026-09-15

### Geändert

- Die Zeile "Datei: ... | Audio: ... | Anrufer: ..." entfällt im Kommentar;
  er besteht jetzt aus Zuordnungszeile, Transkript und Marker.

## [0.3.0] - 2026-09-15

### Geändert

- **Neues Kommentarformat** (Vorgabe): Titel "Automatisch erzeugtes
  Transkript"; erste Zeile `Zuordnung: <KUBEZ> | <Anrede> <Titel> <Vorname>
  <Nachname> (<Rolle>)` (Bestandteile entfallen, wenn in TANSS nicht
  gepflegt; ohne Personenzuordnung nur die KUBEZ, ohne Firmenzuordnung der
  Klartext-Grund), dann das Transkript, dann die Zeile
  `Datei: ... | Audio: ... | Anrufer: ...`, zuletzt der Idempotenz-Marker.
  KUBEZ und Personenbeschriftung kommen aus der Datenbank
  (firmen.displayID, mitarbeiter + anrede + mitarbeiter_titel + funktion);
  ohne DB greifen die Namen aus der identify-Antwort.
  Der Block "Automatische Triage" mit Ticket-Änderungen entfällt.

### Behoben

- Mehrfach-Firmen-Check fragte die falsche Spalte ab (`maID` statt
  `mitarbeiterID` in `mitarbeiter_firmen`) und lief dadurch immer in den
  Fail-safe - Ansprechpartner wurden nie als Melder gesetzt.

## [0.2.2] - 2026-09-15

### Geändert

- Die harmlose Hugging-Face-Warnung "set a HF_TOKEN" (anonymer
  Modell-Download, nur Rate-Limit-Hinweis) wird nicht mehr geloggt.

## [0.2.1] - 2026-09-15

### Behoben

- Anrufernummer-Extraktion: Starface nennt die Nummer im Betreff teils
  doppelt ("von 0157... 0157... in ..."); die beiden Nummern verschmolzen
  zu einer Doppelnummer, an der auch die Rufnummern-Zuordnung scheiterte.
  Jetzt zählt die letzte zusammenhängende Ziffernfolge.

## [0.2.0] - 2026-09-15

### Hinzugefügt

- **Mail-Anhänge werden verarbeitet**: Starface hängt die Voicemail an die
  eingehende Mail, nicht ans Ticket - `GET /tickets/{id}/documents` sah sie
  daher nie (in der Datenbank liegt sie in `mails_attachments`, nicht in
  `bug_files`). Audio wird jetzt aus zwei Quellen gesammelt: Ticket-Dokumente
  und die Anhänge aller Mails der Ticket-Historie. Mail-Anhänge werden
  bevorzugt direkt aus dem Storage des TANSS-Servers gelesen
  (`[storage] mail_attachments_dir`, Default
  `~/app/storage/dokumente/attachments`, Ablage
  `<verzeichnis>/<filenameDB>`); ist die DB nicht verfügbar, wird die API
  befragt (`GET /api/v1/mails/{id}`).
- Diagnose-Kommando `--mail <id>`: zeigt eine Mail samt Anhängen aus API
  und Datenbank.

### Geändert

- State-Schlüssel sind jetzt Texte (`doc:<id>` bzw. `mail:<id>:<datei>`),
  weil Mail-Anhänge keine eigene numerische ID haben; eine vorhandene
  State-DB wird beim Start automatisch migriert. Die Kommentar-Marker
  tragen dieselben Schlüssel.
- "Ticket hat keine Audio-Anhänge" wird jetzt auf INFO geloggt, damit ein
  Lauf mit `--ticket` nicht mehr wortlos endet.

### Behoben

- Webhook-Server liest den Request-Body jetzt auch bei abgelehnten
  Anfragen ein, statt Clients mit einem Verbindungsabbruch stehenzulassen.

## [0.1.3] - 2026-09-15

### Behoben

- Login scheiterte mit HTTP 400 "Bad request", wenn die REST-API der
  Installation hinter dem Präfix `/backend` liegt (der nackte Pfad
  `/api/v1/login` landet dann im PHP-Frontend). Der Client probiert jetzt
  beide Varianten, merkt sich die funktionierende Basis-URL und empfiehlt
  im Log, `TANSS_BASE_URL` entsprechend zu setzen. Ein 403 (falsche
  Zugangsdaten) bricht die Suche sofort ab.

## [0.1.2] - 2026-09-15

### Behoben

- `.env`, `config.toml` und `VERSION` wurden nach einer nicht-editierbaren
  Installation (`pip install .`, wie sie deploy.ps1 auf dem Server macht)
  nicht gefunden: der Projektstamm wurde relativ zur Moduldatei berechnet
  und zeigte damit in die site-packages des venv. Der Stamm wird jetzt über
  `TANSS_TRIAGE_HOME`, den Quellbaum (editierbare Installation) oder das
  Arbeitsverzeichnis bestimmt - systemd setzt `WorkingDirectory` passend,
  ein manueller Start braucht vorher `cd` in den Projektordner.
- Selbsttest in deploy.ps1 läuft jetzt im Zielverzeichnis (zeigte sonst
  Version 0.0.0).

## [0.1.1] - 2026-09-10

### Geändert

- LLM-Prompt: der Betreff beschreibt nur noch das Anliegen - keine
  Anrufer- oder Praxisnamen mehr im Betreff.
- Durchgängig echte deutsche Umlaute in Kommentaren, Prompts, Meldungen
  und Dokumentation (statt ae/oe/ue), damit auch das LLM Umlaute
  zurückliefert.
- Testfunktionen einheitlich englisch benannt.

## [0.1.0] - 2026-09-10

### Hinzugefügt

- Webhook-Server für TANSS-Event-Regeln (`TICKET_CREATED` / `TICKET_EMAIL_RECEIVED`);
  kein Polling, Verarbeitung ausschließlich ereignisgesteuert.
- Vollständige Transkription von Audio-Anhängen (wav, mp3, m4a, ogg, opus,
  flac, aac, wma) mit lokalem Whisper (faster-whisper, Default `large-v3`).
- Transkript wird als (interner) Kommentar in das Ticket geschrieben - bei
  allen Tickets mit Audio-Anhang.
- Starface-Erkennung über den Mail-Absender der Ticket-Historie; nur bei
  Starface-Tickets werden Betreff und Beschreibung neu gesetzt, und nur,
  solange dort noch der generische Starface-Text steht (Überschreib-Schutz
  für manuell angepasste Tickets).
- LLM-Aufbereitung (Betreff, strukturierte Beschreibung, Melder-Vorschlag)
  über die Claude-API bei hinterlegtem `ANTHROPIC_API_KEY`; alternativ
  lokal gehostetes Modell über einen OpenAI-kompatiblen Endpunkt
  (Ollama, vLLM, LM Studio). Ohne LLM-Konfiguration entfällt dieser Schritt.
- Automatische Zuordnung von Starface-Tickets per Rufnummernvergleich
  (`POST /api/v1/phoneCalls/identify`): Firma zuweisen; bei eindeutiger
  Durchwahl zusätzlich den Ansprechpartner als Melder. Mitarbeiter, die in
  mehreren Firmen arbeiten, werden nicht zugeordnet (Read-only-Prüfung auf
  `mitarbeiter_firmen` über `~/.my.cnf`).
- Idempotenz über SQLite-State und Marker-Kommentar (übersteht State-Verlust).
- CLI: `serve` (Default), `--ticket <id>`, `--identify <nummer>`,
  `--register-webhook <url>`, `--list-webhooks`, `--dry-run`, `--config`.
- Deployment: `deploy.ps1` (scp/ssh nach `/home/tanss/listings/TANSS-Triage`),
  systemd-Unit `deploy/tanss-triage.service`.
