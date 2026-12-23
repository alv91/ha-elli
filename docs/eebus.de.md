# EEBUS (Elli Charger 2 und erste Generation)

[English](eebus.md) | **Deutsch**

## Einrichtung

1. **Wallbox hinzufügen:** Home Assistant findet sie im Netz (mDNS) und bietet sie unter *Einstellungen → Geräte & Dienste* → **Entdeckt** an.

   Manuell: *Integration hinzufügen →* **Elli Charger** → **EEBUS**, mit IP-Adresse, Port und der SKI der Wallbox (in ihrer Weboberfläche bei den EEBUS-Einstellungen). Port: `4711` bei der Elli Charger 2, `4712` bei der ersten Generation (ID. Charger, Škoda iV Charger).
2. **Koppeln:** Home Assistant zeigt seine eigene SKI. In der Weboberfläche der Wallbox **Verbindungen → HEMS-Verbindung** (*EEBUS-Energiemanager*) öffnen, unter **Gefundene EEBUS-Geräte** „home-assistant“ auswählen und koppeln.
3. In Home Assistant auf **Absenden** klicken. Die Wallbox verbindet sich innerhalb weniger Sekunden.
4. **Failsafe** (nur Elli Charger 2): Im Gerät *Failsafe-Leistung* und *Failsafe-Dauer* setzen. Das tut die Wallbox, wenn Home Assistant weg ist (Standard 22 kW = kein Limit).

Die Wallbox arbeitet mit einem EEBUS-Energiemanager zur Zeit. Andere unter **HEMS-Verbindung** entfernen.

Home Assistant legt sein EEBUS-Zertifikat unter `.storage/elli/` ab. Behalten: Ein neues Zertifikat heißt neu koppeln.

## Was die Wallbox über EEBUS anbietet

| | Elli Charger 2 | Erste Generation |
|---|---|---|
| Use Cases | Leistungslimit (LPC), Leistungsmessung (MPC), Zustand (EVSECC); solange ein Auto angesteckt ist auch Stromlimits am Fahrzeug (OPEV), Fahrzeug-Messwerte (EVCEM), Fahrzeugzustand (EVCC) | Stromlimits am Fahrzeug (OPEV), Fahrzeug-Messwerte (EVCEM), Zustand von Fahrzeug und Wallbox (EVCC, EVSECC) |
| Messwerte | Gesamtleistung; solange ein Auto angesteckt ist auch Strom und Leistung je Phase und die geladene Energie | Strom je Phase, keine Leistung, keine Energie |
| Fahrzeug | wird gemeldet, solange angesteckt | wird gemeldet, solange angesteckt |
| Failsafe | Leistung und Dauer | keiner |

## Was das Auto meldet (Elli Charger 2)

Solange ein Auto angesteckt ist, erscheinen diese Entitäten, sobald das Auto ihren Wert meldet:

- **Kommunikation mit dem Fahrzeug:** `iec61851` (nur PWM) oder `iso15118-2ed1`/`iso15118-2ed2`. Nur ein Auto mit ISO 15118 meldet Energiebedarf oder Ladeplan.
- **Mindestladeleistung:** Mindeststrom je Phase des Autos × Phasen × Spannung (6 A je Phase mit IEC 61851, mit ISO 15118 oft weniger). Ein Limit über 0 darunter ergibt 0 A für das Auto, deshalb setzt die Integration so eines nicht und sagt warum; 0 W pausiert weiterhin. Die Mindestleistung der Wallbox selbst (800 W) sagt darüber nichts. *Limit unter dem Minimum des Autos* geht an, wenn ein aktives Limit darunter liegt, z. B. nachdem das Auto auf IEC 61851 zurückgefallen ist.
- **Energiebedarf (Minimum / optimal / bis voll)**, **Ladestrategie**, **Beginn des Ladeplans** (alle Abschnitte als Attribute) und **Ladeplan angefordert**: was ein Auto mit ISO 15118 über koordiniertes Laden meldet. Die Integration liest diese Werte nur, sie schickt keinen Plan.
- **Geschätzter Ladezustand:** 100 % × (1 − Bedarf bis voll ÷ nutzbare Kapazität). Die nutzbare Kapazität unter *Konfigurieren* eintragen. Zwischen den Meldungen des Autos wird die seitdem geladene Energie (× Ladewirkungsgrad, Standard 90 %) abgezogen. Die Attribute zeigen, dass er geschätzt ist und woraus.
- **PV-Modus:** eine Einstellung der Elli-App (z. B. `GridSurplusOnly`), nur lesbar.

*Konfigurieren* bietet außerdem **Limits nach dem Einstecken zurückhalten** (standardmäßig aus): beim Einstecken eines Autos wird ein aktives Limit aufgehoben, bis das Auto meldet, wie es kommuniziert, höchstens für die angegebenen Sekunden, und dann wieder gesetzt. Bis dahin kann das Auto mit voller Leistung laden. Damit lässt sich prüfen, ob ein niedriges Limit beim Einstecken ein Auto von ISO 15118 abhält. *Limit nach dem Einstecken zurückgehalten* zeigt, wann zurückgehalten wird.

**Pause testen (experimentell).** Manche Autos nehmen ein Limit von 0 W nicht als Pause, sondern als fehlende Stromversorgung, verlassen ISO 15118 und müssen neu eingesteckt werden. Die Aktion *Elli Charger: Pause testen* probiert einen anderen Weg aus, das ladende Auto anzuhalten, nimmt die Änderung zurück und meldet, ob das Auto pausiert hat, bei ISO 15118 geblieben ist und wieder geladen hat: das eigene Stromlimit des Autos (OPEV), die Limits für PV-Überschuss in A oder W (OSCEV) oder den Ladeplan (CEVC). Sie schreibt zum Auto, deshalb muss *Konfigurieren → Experimentelle Schreibzugriffe erlauben* eingeschaltet sein (standardmäßig aus). Währenddessen sollte keine andere Steuerung, z. B. über Modbus, Limits schreiben. Das letzte Ergebnis steht in der Diagnose.

Für einen Fehlerbericht enthält die Diagnose die rohen TimeSeries- und IncentiveTable-Daten. Die vollständigen SPINE-Nachrichten dieser Funktionen werden auf Debug-Ebene protokolliert (*Debug-Protokollierung aktivieren*, Logger `custom_components.elli._vendor.pyeebus.spine.device.payload`).

## Erste Generation

- **Leistung:** aus den Strömen × 230 V berechnet, weil die Wallbox keine meldet. Daraus berechnet Home Assistant auch *Energie (berechnet)* in kWh.
- **Limit:** wird als Strom je Phase am Fahrzeug gesetzt. Die Wallbox setzt es bei jedem Anstecken zurück und startet dann mit 6 A. Die Integration schreibt das Limit jedes Mal neu (das Maximum, solange *Leistungslimit* aus ist).
- **Ladezustand** steht schon auf `active`, während das Auto auf die Freigabe wartet. Ob Strom fließt, zeigt *Lädt*.
- **Fahrzeug:** wird nur für ein Auto gemeldet, das bei bestehender EEBUS-Verbindung angesteckt wurde.

## Firmware-Fehler, die die Integration abfängt

- Die Elli Charger 2 ignoriert Limits mit Dauer.
- Sie hebt ein Limit nur auf, wenn es als inaktiv mit 0 W geschrieben wird.
- Sie pausiert nur, wenn der Energiemanager auch die EV-Ladedienste anbietet.
- Erste Generation: Direkt nach dem Anstecken meldet sie leere erlaubte Werte; die gelten als unbekannt, nicht als 0 A.

Details: [elli-eebus](https://github.com/frane/elli-eebus/blob/main/README.de.md#firmware-fehler-der-elli-und-wie-elli-eebus-damit-umgeht).

## Fehlersuche

| Problem | Lösung |
|---|---|
| Wallbox nicht gefunden, oder „home-assistant“ taucht in der Wallbox nicht auf | Gleiches Netz, kein VLAN dazwischen? mDNS muss durchkommen |
| Limit wird nicht übernommen, im Log steht „Adding binding failed“ | Die Wallbox hält noch die Bindung eines entfernten Energiemanagers: Wallbox neu starten |
| Erste Generation: Port bleibt nach einem Neustart von Home Assistant zu | Firmware-Fehler: Wallbox am Sicherungsautomaten aus- und einschalten |
| Erste Generation: kein Fahrzeug, obwohl es lädt | Ab- und wieder anstecken |
| Alles andere | Die Diagnosedaten ans Issue hängen: *Geräte & Dienste → Elli Charger → ⋮ → Diagnosedaten herunterladen*. Sie enthalten, was die Wallbox über EEBUS meldet, ohne Seriennummern und SKIs |
