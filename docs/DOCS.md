# Einrichtung und Betrieb

## EOS-Verbindung

Die Basisadresse enthält nur Schema, Host und Port, zum Beispiel
`http://homeassistant.local:8503`. Kein `/v1/config` anhängen.
Die Verbindung wird bei der Einrichtung mit `GET /v1/config` geprüft.
Ein Optimierungsplan darf beim Start noch fehlen; Live-Werte bleiben dann nutzbar.
Ressourcen heißen standardmäßig `battery1` und `ev1` und müssen unterschiedlich sein.

## Quellsensoren

PV und Netz sollten lokal und zeitnah aktualisiert werden. Bei einer Neuinstallation
sind keine Sensoren vorbelegt; die Entitäten unten sind Beispiele:

| Größe | Entität | Erwartung |
|---|---|---|
| PV | `sensor.pv_power` | W oder kW, positiv |
| Netz | `sensor.grid_power` | W oder kW, Bezug positiv, Einspeisung negativ; ein Zähler mit umgekehrtem Vorzeichen wird mit der Option „Vorzeichen der Netzleistung“ umgedreht |
| Haus gesamt | `sensor.house_power` | einschließlich Auto und Wärmepumpe |
| Wärmepumpe | `sensor.heat_pump_power` | W oder kW |
| Auto-SoC | `sensor.ev_soc` | Faktor 0–1; alternativ Prozent im Dialog wählen |

Preis: EUR/kWh oder ct/kWh. Die Anzeige erfolgt in ct/kWh.
Für den dargestellten Hausverbrauch werden Auto und Wärmepumpe vom Gesamtverbrauch
abgezogen. Fehlende Messwerte werden nicht als Null ausgegeben.

## Hardware

Die Fronius-Modbus- und NRGkick-Integrationen müssen bereits eingerichtet sein.
Die Energiezentrale nutzt deren native Dienste und prüft Gerätebestätigungen.
Die Defaults im jeweiligen Treiber lassen sich mit JSON-Objekten überschreiben,
zum Beispiel `{"mode":"select.mein_speicher_modus"}` oder
`{"current":"number.mein_ladestrom"}`. Zulässig sind ausschließlich die im Treiber
definierten Schlüssel und Entitätsdomänen. Kein frei ausführbarer Plugin-Code im UI.

Neue Treiber implementieren `BatteryDriver` oder `WallboxDriver` in
`custom_components/eos_energiezentrale/energy/control/drivers.py` und werden in der
entsprechenden Registry sowie der Typauswahl registriert. Fachliche Tests ergänzen.

## Speicher über SolarAssistant

Das Plugin `solarassistant` (Deye, Sunsynk, Sol-Ark) setzt die Einstellungen, die SolarAssistant
in Home Assistant anlegt: Lade-, Entlade- und Netzladestrom, das Ziel der sechs Zeitfenster
(Spannung oder Ladestand) und optional Arbeitsmodus und PV-Einspeisung. Die Einrichtung steht in
[PLUGINS.md](PLUGINS.md#solarassistant-deye-sunsynk-sol-ark-über-home-assistant); die Erkennung
füllt alle Entitäten vor und nennt fehlende oder in Home Assistant ausgeschaltete.

Wie die Regelung mit dem Plugin arbeitet:

- SolarAssistant schreibt nacheinander (etwa 5 s je Wert) und meldet einen Wert erst nach 3 bis
  55 s zurück. Das Plugin wartet nie: Es vergleicht in jedem Zyklus Wunsch und Zustand und
  schreibt nur Abweichendes. Ein noch unterwegs befindlicher anderer Wert wird überschrieben.
- Ohne Rückmeldung wird nach `readback_timeout_s` (Vorgabe 120 s) erneut geschrieben, höchstens
  dreimal. Derselbe Wert wird danach erst nach sechs Stunden wieder geschrieben, ein geänderter
  Wert sofort; die Diagnose zeigt „Einstellung nicht bestätigt“ ohne Entität und Wert.
- Der Wechselrichter speichert jeden geschriebenen Wert im Flash-Speicher, der sich abnutzt. Das
  Plugin spart deshalb Schreibvorgänge: Ein Strom wird nur geschrieben, wenn er um mindestens
  `current_step_a` (Vorgabe 2 A) oder `current_step_percent` (Vorgabe 5 %) des Sollwerts vom
  gemeldeten abweicht, je nachdem, was größer ist; eine schwankende Batteriespannung schreibt ihn
  nicht in jedem Zyklus neu. 0 A, das Maximum (auch bei der Rückgabe) und der Strom, den eine
  Stützentladung braucht, werden immer sofort und genau geschrieben. Die Befehle zählt die Seite
  [Schreibbefehle](#schreibbefehle-zählen). Die Spannung für die Umrechnung gilt `voltage_max_age_s`
  (Vorgabe 30 min) als aktuell; danach, bei `unavailable` oder `unknown` rechnet das Plugin mit der
  zuletzt gemessenen weiter (bis zu sieben Tage), die Nennspannung nur bis zur ersten Messung.
  Details in [PLUGINS.md](PLUGINS.md#schreibvorgänge-sparen).
- Ist eine nötige Entität nicht verfügbar, wird nichts geschrieben; der Zyklus wiederholt sich.
- Die Rückgabe (Automatik: kein Netzladen, Ziele auf den Ruhewert, Ströme auf das Maximum,
  Arbeitsmodus normal) wird aus dem Lesezyklus zurückgelesen und bei Bedarf wiederholt, weil die
  Regelung das Plugin nach der Rückgabe nicht mehr aufruft.
- Im Probebetrieb (`writes_via_home_assistant`) wird nichts geschrieben und nicht gewartet.

Bei einer Einspeisesperre (siehe [Einspeisesperre bei negativem Preis](#einspeisesperre-bei-negativem-preis))
schaltet das Plugin die PV-Einspeisung bei vollem Akku aus und wählt einen Zero-Export-Arbeitsmodus;
Einzelheiten in [PLUGINS.md](PLUGINS.md#einspeisesperre).

Nicht abgedeckt: ein Preis- oder Einspeisemodell (nur die eingestellten Arbeitsmodi), eine Regel
„nur mit frischem Ladestand über dem Minimum entladen“ (ohne Plan oder bei veraltetem Ladestand
gibt der Kern den Speicher an die Automatik zurück) und eine Korrektur der Uhr des Wechselrichters
(nur der Abstand `window_margin_min` an der Fenstergrenze).

## Regelung

Die Integration prüft alle fünf Sekunden, einschließlich jeder vollen Minute.
EOS-Pläne werden höchstens alle 15 Sekunden, Prognosen alle 60 Sekunden abgerufen.
Vor jedem Planabruf wird zusätzlich der EOS-Health-Status gelesen. Eine laufende
Berechnung beziehungsweise das Warten auf einen aktuellen Plan wird oben im Panel
mit Laufzeit angezeigt. Bei erreichbarem EOS erhalten temporäre Abrufprobleme
bis zu fünf Minuten ohne Fehlermeldung; erneute Versuche verlängern das Fenster
nicht. Ein nicht mehr frischer Status unterdrückt keine Warnung. Alte EOS-Versionen
ohne Phasenstatus werden anhand ihrer Start- und Abschlusszeitpunkte ausgewertet;
bei mehrdeutigen gerundeten Zeitpunkten wird nur das Warten auf den Plan angezeigt.
Plangültigkeit, Stopps und Gerätefehler gelten weiterhin unverändert.
Bereits gelesene zukünftige Anweisungen werden anhand ihrer Ausführungszeit aktiviert.
Das Strom-Regelintervall begrenzt die Schreibfrequenz; eine neue Netzmessung nach dem
letzten Schreibvorgang ist ebenfalls erforderlich.
Ein unveränderter PV-Wert von 0 bis einschließlich 2 W bleibt nachts bis zu
12 Stunden gültig, auch bei Sensoren mit kW-Einheit nach Umrechnung. Für
PV-Leistung über 2 W gilt weiterhin die kurze Aktualitätsprüfung von 45 Sekunden.
Bei zeitweilig fehlendem Wert wird die PV-Quellenwarnung fünf Minuten
zurückgestellt. Nach zuletzt 0–2 W gilt stattdessen die längere Frist bis
12 Stunden nach dem ursprünglichen Messzeitpunkt. Der letzte kleine Wert bleibt
mit Altersangabe sichtbar; fehlende aktuelle Werte bleiben dennoch für die
Regelung ungültig. Diese Frist wird auch bei wiederholt fehlenden Modbus-Werten
nicht verlängert. Gerätefehler und ungültige Einheiten werden dadurch nicht verdeckt.

Das PV-Regelbudget berücksichtigt Netzleistung und Speicherentladung. Während
laufender PV-Autoladung darf die optionale Speicherunterstützung die EOS-Sperre
aufheben, soweit Speichergrenzen und Messwerte das zulassen. Für Fronius gilt
standardmäßig 4760 W als Lade- und Entladebasis. Netzlimit: 17250 W.

Phasenwechsel benötigen stabilen Überschuss beziehungsweise Mangel über die
eingestellte Wartezeit (standardmäßig 60 s). Reicht der Überschuss nicht für die aktuellen
Phasen, sinkt der Strom sofort auf den kleinsten Wert (6 A); nur Stopp und Phasenwechsel warten,
und erst am Ende der Wartezeit entscheidet sich, welcher von beiden folgt. Lässt die
Netzbezugsgrenze auch den kleinsten Strom nicht zu, stoppt die Wallbox sofort. Vor dem Umschalten werden frische
Nullleistungsmessungen nach Abschalten verlangt. Stromauflösung und maximaler
Strom werden aus der Wallbox-Entität berücksichtigt; 0,1 A sind bei passender
Geräte-Schrittweite möglich.

`NON_EXPORT` sperrt hier die Speicherentladung; es setzt keine anlagenweite
dynamische Null-Einspeisung um. Fehler bei Gerätebefehlen deaktivieren die Regelung. Eine unbestätigte
Rückgabe bleibt als Störung sichtbar und kann mit Ausschalten erneut versucht werden.

### Ladestand halten und Ausfallschutz des Speichers

Ein Ladestandssensor, der nur bei Änderung meldet (Home Assistant erneuert den Meldezeitpunkt
eines unveränderten MQTT-Werts nicht), gilt weiter, auch wenn er länger als die übliche Frist
schweigt: standardmäßig 12 Stunden, einstellbar mit **Letzten Batterie-Ladestand halten für
(Stunden)** unter **Regelung (Experte)** (`battery_soc_hold_h`, 0–48, `0` schaltet das Halten aus).
Das gilt nur für Speicher, die ihren Ladestand über Home-Assistant-Entitäten lesen (Generischer
HA-Speicher, Fronius über HA, Victron über HA); Plugins mit eigener Verbindung bleiben unverändert.
Ist die Entität kurz nicht verfügbar, gilt der letzte Wert noch 30 Sekunden. Ein gehaltener Wert
löst keine Quellenwarnung aus; die Messung heißt im Plugin-Ergebnis `soc_source = 'held'`.

Ohne gültigen Plan oder bei unbekanntem Ladestand gibt die Regelung den Speicher nicht mehr an
den Wechselrichter zurück, sondern arbeitet im **Ausfallschutz**: Eigenverbrauch zwischen
Mindest- und Höchstladestand mit den eingestellten Leistungen, kein Netzladen, keine Einspeisung
aus dem Speicher. Bei unbekanntem Ladestand zählt dieser als Mindestladestand: der Speicher
entlädt nicht, das Laden aus PV und ein geplantes Netzladen bleiben möglich. Das Panel nennt den
Grund (EOS nicht erreichbar, kein gültiger Plan, Ladestand unbekannt), das Protokoll einmal je
Änderung. Der Ausfallschutz wechselt nur mit seiner Ursache; solange sie besteht, bleibt der
Befehl gleich. Ausschalten der Speicherregelung gibt den Speicher weiterhin ganz zurück.

## Netzbezugsgrenze

`grid_limit_w` begrenzt den gesamten Netzbezug. Fahrzeuge und das Netzladen des Speichers
teilen sich die Grenze. EOS kennt sie nicht und plant das Netzladen weiter mit voller
Leistung; die Energiezentrale kürzt den Befehl auf das, was die übrigen Lasten übrig lassen.
Ohne frischen Netzmesswert wird der Speicher nicht aus dem Netz geladen.

Geräte und Netzzähler melden zu verschiedenen Zeiten. Kurz nach einem Befehl kann das Gerät
schon die neue Leistung zeigen und der Zähler noch die alte, oder umgekehrt. Damit dieselbe
Leistung nicht zweimal vergeben wird, gilt (`energy/control/storage_power.py`,
`GRID_FEEDBACK_S` = 10 s):

| Zeit | Ereignis | Was die Regelung annimmt |
|---|---|---|
| 0 s | Befehl „Speicher 3000 W aus dem Netz laden“ | 3000 W gelten sofort als belegt, schon vor der Bestätigung: Auch ein unbeantworteter Befehl kann ausgeführt werden. |
| 2 s | Speicher meldet 3000 W | Der Zähler kann sie noch nicht enthalten; die 3000 W bleiben reserviert. |
| 5 s | Netzzähler meldet einen Wert | Zu kurz nach dem Befehl: Er gilt als Wert ohne die neue Leistung, außer er ist seit dem Befehl um die neue Leistung gestiegen (schnelle Zähler). |
| 12 s | Netzzähler meldet einen Wert | Mindestens 10 s nach dem Befehl: Er enthält die gemessene Leistung. Bis zum Ende der Einschwingzeit (`command_settle_s`, 60 s) bleibt nur reserviert, was der Speicher noch nicht erreicht hat. |
| 60 s | Befehl „auf 1000 W verringern“ | Die 2000 W werden erst frei, wenn der Speicher eine Leistung von mindestens 10 s nach der Verringerung meldet. Eine ältere Meldung mit 3000 W gibt nichts frei. |
| 360 s | Befehl „wieder auf 2500 W erhöhen“ (frühestens 300 s nach der letzten Änderung, siehe Hysterese unten) | Bis eine Speichermeldung von nach der Verringerung kommt, gilt höchstens die verringerte Leistung (1000 W) als gemessen, auch nach der Erhöhung. |

Ist eine Gerätemeldung neuer als die Netzmessung, zählt nur die Leistung, die das Gerät bis zum
Zeitpunkt der Netzmessung gemeldet hatte: Ein Fahrzeug kann auch erst 15 s nach der Freigabe
anlaufen. Eine Freigabe des Speichers gilt wie eine Verringerung auf 0 W.

Für Fahrzeuge gilt dasselbe mit dem freigegebenen Ladestrom; ein Befehl, der wegen eines
Lesefehlers nicht gesendet wurde (`DeviceReadError`), reserviert nichts; startet ein Plugin ein Fahrzeug
neu (`WallboxDriver.restarts`, siehe [PLUGINS.md](PLUGINS.md)), zählt das wie eine neue Freigabe.

Haushaltsgeräte mit automatischem Start (siehe [README.md](../README.md), auch mit Programmauswahl wie bei
Home Connect, die zusätzlich auf Fernstart und Bereitschaft des Geräts wartet und es auf Wunsch einmal je Start
einschaltet) starten nur, wenn ihre
mittlere Leistung noch in die Grenze passt. Wartet ein Start oder ist ein gestartetes Gerät noch
nicht am Zähler sichtbar (bis 60 s), lassen Speicher und Fahrzeuge dessen Leistung frei
(`bridge/appliances.py`, `Controller.appliance_reserve_w`). Ein Gerät über der ganzen Grenze wartet
auf PV-Überschuss, ohne Leistung zu reservieren.

Nahe der Grenze schwankt die Hauslast von Zyklus zu Zyklus. Jede neue Netzladeleistung ist
ein Gerätebefehl, Start und Stopp der Zwangsladung sind bei manchen Speichern (z. B. Huawei)
mehrere Schreibzugriffe. Deshalb gilt eine Hysterese (`energy/model/domain.py`):

- Eine Kürzung wirkt sofort und in 100-W-Schritten, die Grenze hält also immer.
- Eine Erhöhung, auch der Start, folgt frühestens 300 s nach der letzten Änderung der
  Netzladeleistung (`GRID_CHARGE_HOLD_S`), auch nach einem Stopp. Eine Kürzung landet knapp
  unter der Grenze; ohne Haltezeit würde die nächste kleinere Hauslast sofort wieder erhöhen
  und die nächste Lastspitze erneut kürzen.
- Außerdem muss die Erhöhung mindestens 500 W betragen, oder danach müssen noch mindestens
  500 W bis zur Grenze frei bleiben (`GRID_CHARGE_STEP_W`).

Bei 20 s Regelintervall, 5 kW geplantem Netzladen knapp über der freien Leistung und einer
gleichverteilt um ±300 W (±800 W) schwankenden Hauslast ändert sich die Ladeleistung so etwa
23-mal (26-mal) pro Stunde statt etwa 45-mal (110-mal) ohne Haltezeit. Dafür bleibt nach
einer Kürzung bis zu 5 Minuten Ladeleistung ungenutzt.

Für Fahrzeuge beim Schnell- und Planladen gilt dieselbe Haltezeit (`vehicle_within_import_limit`):
Kürzen, Stoppen und der Wechsel auf eine Phase wirken sofort. Hat die Grenze die Ladeleistung
verändert, folgen Erhöhung und Neustart frühestens 300 s später und bleiben 300 W unter der Grenze
(`VEHICLE_IMPORT_MARGIN_W`). Hat sie auf eine Phase gekürzt, kommen drei Phasen beim Schnell- und
Planladen frühestens nach 15 Minuten zurück (`THREE_PHASES_HOLD_S`), weil jeder Wechsel das Laden
unterbricht. Bei im Mittel 4,5 kW freier Leistung, 4,14 kW dreiphasiger Mindestleistung und einer um
±800 W schwankenden Hauslast startet die Wallbox so in der Simulation etwa 12- bis 16-mal statt rund
100-mal oder öfter pro Stunde. Dafür lädt das Auto nach einer einzelnen kurzen Lastspitze bis zu
15 Minuten einphasig. Wurde das Fahrzeug nicht von der Grenze eingeschränkt, folgt es dem Plan ohne
Haltezeit.

Die Haltezeiten beginnen mit der Kürzung, beim Wechsel auf eine Phase also schon vor dem Umschalten.
Maßgeblich ist die zuletzt befohlene Leistung, auch wenn die Wallbox ihre Freigabe erst später
meldet. Ist auch ihr Leistungswert noch älter als der letzte Befehl, kürzt die Regelung das eigene
Laden bis zu 90 s lang (`VEHICLE_READING_WAIT_S`) nicht, nur weil der Netzzähler es schon enthält;
liegt der Netzbezug über der Grenze, kürzt sie sofort. Bei einer Wallbox, die nur ein- und
ausschalten kann, zählt ihre volle Leistung, sobald der Plan sie einschaltet.

## Einspeisesperre bei negativem Preis

Solange der Einspeisepreis negativ ist, soll die Anlage nichts ins Netz einspeisen. Die
Energiezentrale liest dafür den Einspeisetarif aus EOS (feste Vergütung oder die Preisreihe
`feed_in_tariff_wh`, nicht den Strombezugspreis) alle 5 Minuten, solange der Speicher geregelt
wird (auch im Probebetrieb). Ist der Preis im aktuellen Zeitabschnitt negativ, oder beginnt in
den nächsten 120 Sekunden ein negativer Abschnitt (der Speicher-Baustein braucht Zeit zum
Umschalten), trägt der Speicherbefehl `export_allowed=False`; ein geplantes Entladen ins Netz
wird zu `limits`. Die Sperre endet am ersten Abschnitt, der nicht negativ ist. Bei einer festen,
nicht negativen Vergütung sperrt sie nie.

- Ein Speicher-Baustein, der die Einspeisung sperren kann (derzeit `solarassistant`), setzt dafür
  seine Einstellungen. Alle anderen Bausteine bekommen den Befehl nie; das Panel zeigt dann den
  Hinweis, dass die Sperre nicht möglich ist.
- Option **Einspeisung bei unbekanntem Einspeisepreis** (Konfigurieren → Netzgrenzen): `allow`
  (Vorgabe) speist weiter ein, `block` sperrt, solange EOS für den Zeitpunkt keinen Preis hat.
  Eine fehlgeschlagene Abfrage behält die zuletzt gelesene Reihe, solange sie den Zeitpunkt abdeckt.
- Die Diagnose zeigt den Zustand als `export_block` (`off`, `negative_price`, `price_unknown`,
  `unsupported`); das Panel zeigt dazu einen Hinweis, das Log eine INFO-Zeile je Wechsel.
- Im Probebetrieb zeigt der aufgezeichnete Befehl `export_allowed=False`; geschrieben wird nichts.

## Speichergrenzen

Mindest- und Maximal-SoC werden unter Panel → Einstellungen → Hausspeicher oder
über die zugehörigen Zahlenentitäten eingestellt. Mindest-SoC muss kleiner als
Maximal-SoC sein; gültiger Gesamtbereich ist 0–100 %. Lokale Regelung und EOS
verwenden dieselben gewünschten Grenzen.

Beim Speichern beziehungsweise Ändern der Zahlenentitäten werden die Werte auch
im Lesemodus an `devices.batteries.<battery_resource>` in EOS übergeben und
zurückgelesen. Ein eigener Status im Panel und ein Binärsensor zeigen die
Bestätigung. Die Geräteansteuerung wird dadurch nicht aktiviert. Bestehende
EOS-Grenzen werden ohne diese ausdrückliche Übergabe nicht automatisch übernommen.

Gespeicherte Vorgaben werden nach Neustarts weiter synchronisiert. Bei Fehlern
erfolgt nach 30 Sekunden ein weiterer Versuch; bestätigte Werte werden alle
60 Sekunden überprüft und bei externen Abweichungen wiederhergestellt. Andere
Batterieparameter und Geräte bleiben erhalten. Die nächste EOS-Optimierung
erstellt den Plan unter Berücksichtigung der geänderten Konfiguration.

## Alltagsplanung

Unter **Auto → Ladeplanung** stehen PV-Überschussladen mit eigenem PV-Ziel,
Schnellladen mit Standard-/Schnellladeziel und automatische Phasenwahl. Schnellladen
wird nach Neustart nicht automatisch wieder eingeschaltet. Die Liste mit bis zu
32 Ladezielen je Fahrzeug enthält einmalige oder wiederkehrende Abfahrten,
jeweils mit eigenem Ziel-SoC und Aktivschalter. Beim Löschen wird eine Bestätigung
abgefragt; Änderungen gelten nach dem Speichern. Das Backend wählt das nächste
aktive Ziel, bei gleichzeitigem Termin den höheren Ziel-SoC, und synchronisiert
es mit EOS. Ein abgelaufener Einzeltermin wird nicht automatisch gelöscht.

Einmalige Termine verwenden im API einen ISO-Zeitstempel mit Zeitzone. Im Panel
interpretiert das Backend die lokale Datumsauswahl in der Anlagenzeitzone.
Wiederkehrende Termine verwenden ebenfalls diese Zeitzone und Wochentage,
optional ergänzt durch gesetzliche Feiertage. Auch reine Feiertagspläne sind
möglich. Unter **Einstellungen** werden Bundesland und örtliche Feiertagsregeln
für Deutschland festgelegt; die Berechnung erfolgt lokal über `holidays`.
Allgemeine Speichergrenzen und E-Auto-Regelparameter gelten für alle Fahrzeuge.
Bestehende Einzelpläne werden beim ersten Speichern in die neue Liste übernommen;
danach erfolgt die Bearbeitung im Fahrzeugpanel anstelle der bisherigen nativen
Zeitplan- und Abfahrtsentitäten.

## Verlauf und Speicherung

Lokale Mess- und Modusdaten werden minütlich für zwei Tage in SQLite gespeichert.
InfluxDB 1.x ergänzt die letzten 24 Stunden; diese Verbindung ist optional.
Konfiguriere einen reinen Lesebenutzer. Zugangsdaten bleiben in der HA-Konfiguration
und werden weder an den Browser geschickt noch in Diagnosen ausgegeben.
Aktiviere die normale Home-Assistant-InfluxDB-Integration für die gewünschten
nativen Energiezentrale-Entitäten, wenn sie langfristig aufgezeichnet werden sollen.

Eigene Daten liegen unter `.storage/eos_energiezentrale/<config-entry-id>/`.
Sie werden bei Updates nicht aus dem HACS-Codeverzeichnis überschrieben und sind
Teil einer vollständigen HA-Konfigurationssicherung. Beim Entfernen der Integration
bleiben sie zur Wiederherstellung erhalten.

## Schreibbefehle zählen

Die Seite **Schreibbefehle** (`#writes`) zeigt, wie oft die Integration Einstellungen an Geräte
schickt. Der Zähler beobachtet nur: Er ändert weder, was geschrieben wird, noch wann. Ein Fehler
beim Zählen oder Speichern wird protokolliert (`write_monitor …`) und erreicht keinen Befehl.

Was zählt: ein Befehl, den das Gerät bestätigt hat oder erreicht haben kann (auch bei ausbleibender
Antwort). Abgelehnte oder nie gesendete Befehle und alles im Probebetrieb zählen nicht. Erfasst sind
die Wege über Home-Assistant-Entitäten, Modbus TCP (Deye, Huawei, Victron, Fronius), go-e und
NRGkick über ihre lokale API, OCPP (Ladeprofil, Ladestart, Messwert-Einstellungen; nie die
RFID-Kennung) und die Befehle an Haushaltsgeräte.

Nicht erfasst: Änderungen durch andere Programme, die App des Herstellers, Automationen oder
SolarAssistant selbst, das Schreiben nach EOS (kein Gerät) sowie Plugins mit eigenem Transport, die
`written` nicht aufrufen. Ruft Home Assistant einen Dienst für eine nicht verfügbare Entität auf,
ohne einen Fehler zu melden, wird der Befehl mitgezählt.

Wird eine Einstellung eines Speichers oder Wechselrichters an einem Tag (Ortszeit) öfter als 48 Mal
befohlen, steht einmal je Einstellung und Tag eine Warnung im Log (`write_monitor frequent_writes`).
Ein stündlicher Planwechsel erzeugt höchstens 24, mehr deutet auf flatternde Werte oder einen Wert,
der nicht ankommt. Keine Warnung gibt es für Wallboxen, Haushaltsgeräte und Einstellungen, die das
Gerät nur im Arbeitsspeicher hält. Dieser Zähler steht nur im Arbeitsspeicher und beginnt nach einem
Neustart neu.

Gespeichert werden Stundensummen (Stunde in UTC, Gerät, Einstellung, Anzahl, davon mit geändertem
Wert) für 400 Tage und die letzten 100 Befehle mit Wert, in `writes.sqlite3` im Datenverzeichnis der
Integration. Geschrieben wird höchstens einmal pro Minute und beim Entladen. Ist die Datei gesperrt,
wird später erneut gespeichert; ist sie beschädigt, ruht nur der Zähler, bis die Integration neu
geladen wird (Datei dann von Hand entfernen oder wiederherstellen). Nach einem Neustart gilt der erste
Befehl je Einstellung als geändert.

Die Hochrechnung pro Jahr verwendet die vollen Tage der letzten 30 Tage; der angebrochene erste Tag
und heute zählen nicht. Eine Haltbarkeit erscheint nur, wo ein Hersteller eine Zahl nennt: Deye nennt
für über Modbus geschriebene Einstellungen 1.000.000 Zyklen je Einstellung
([Auskunft des Deye-Supports](https://akkudoktor.net/t/43283)), nur ein geänderter Wert kostet einen.
Bei `solarassistant` ist das als Angabe von Deye gekennzeichnet, weil dort auch andere Wechselrichter
angeschlossen sein können. Die Diagnosedatei enthält die Summen je nummeriertem Gerät ohne Namen und
Werte.

## Sprache

`auto` übernimmt die Frontend-Sprache von Home Assistant; nicht unterstützte
Sprachen fallen auf Englisch zurück. Inbetriebnahme-Option: `auto`, `en`, `de`, `es`.
Panel-Sprachdateien liegen in `energy/i18n`, native Dialog- und Entitätstexte in
`translations`. Weitere Sprachen ergänzen beide Bereiche, die Sprachauswahl
(`LANGUAGES` in `const.py`), die Startmeldungen in `frontend/src/utils/startupMessages.ts`
und Tests. Deutsch, Englisch und Spanisch (`es`) werden vollständig gepflegt; die Tests
verlangen für alle drei dieselben Schlüssel. Englisch bleibt der Rückfall.


## EOS wird von außen geplant

Die Option `eos_planning` (`own`, Vorgabe, oder `external`) legt fest, wer EOS versorgt.
Bei `external` (`energy/sdk/planning.py`) schreibt die Energiezentrale nichts nach EOS und
startet keine Planung: `EOS.writable()` in `energy/adapters/eos_api.py` lehnt jeden Schreibzugriff
mit dem festen Grund `eos_external_planning` ab, die Aufrufer überspringen ihn vorher
(`Controller.external_eos()`, `bridge/eos_sync.py`, `bridge/appliances.py`,
`energy/eos/measurements.py`); die Einrichtung (`EOSSetup.preview`/`apply`) und `guided.run`
lehnen ab. Der Profil-Editor (`energy/adapters/eos_profiles.py`) bleibt unverändert. Fahrzeug
und Haushaltsgeräte folgen allein dem Plan (`vehicle_plan_ready`, `Appliances._follow_plan`);
siehe [README](../README.md#eos-wird-von-außen-geplant).

## Probebetrieb

Je Bereich (`battery`, `vehicle`) lässt sich neben Aus und Ein ein Probebetrieb wählen:
die Regelung rechnet vollständig und schreibt nichts, die gewünschten Befehle landen
in einem Ringpuffer (100 je Bereich, nur im Arbeitsspeicher) und im Diagnosesensor
`shadow_battery` bzw. `shadow_vehicle`. Der Probebetrieb steht getrennt in
`control_shadow.json`; `control_scope.json` zeigt den Bereich als aus, eine fehlende
oder defekte Datei bedeutet aus. Beschreibung, Vergleich und Umstieg stehen in der
[README](../README.md#probebetrieb-mitrechnen-ohne-zu-schreiben).

Technisch hält der Adapter je Bereich Schreibzugriffe zurück
(`energy/control/shadow.py`); Treiber, Bestätigungen und Wiederholungen bleiben
unverändert und warten im Probebetrieb nicht. Plugins mit eigener Verbindung
(`writes_via_home_assistant` nicht gesetzt, siehe [PLUGINS.md](PLUGINS.md)) bieten
ihn nicht an. Ausnahme: ein Plugin mit `shadow_capable = True` fragt vor jedem eigenen
Schreibzugriff `self.ha.hold(schlüssel, wert)` und sendet nichts, solange es `True` liefert
(go-e). Haushaltsgeräte haben ein eigenes Feld `shadow` (`energy/control/appliances.py`):
bei `auto` aus wird der Start nur festgehalten (`ShadowState`, Bereich `appliances`).

## Persistente Steuerfreigabe

Ein- und Ausschalten der Energiesteuerung speichert die Freigabe separat in
`control.json` im Datenverzeichnis der Integration. Ein normaler HA-Stopp oder
Integrations-Reload gibt Geräte zurück, behält aber die gewünschte Freigabe.
Beim nächsten Start wartet eine gespeicherte Freigabe auf gültige Messwerte und
einen aktuellen EOS-Speicherplan, bevor Gerätebefehle wieder ausgeführt werden.
Der Wartezustand wird im Panel angezeigt. Regelfehler setzen die Freigabe dauerhaft
auf aus; ein Fehler beim Speichern wird sichtbar gemeldet.

Nach dem ersten Update auf diese Funktion die Steuerung einmal aktivieren, damit
die Freigabe gespeichert wird. Für eine Erstinstallation ohne gespeicherte
Freigabe bleibt der Lesemodus der Standard. Schnellladung wird weiterhin nicht
automatisch nach einem Neustart aktiviert.
