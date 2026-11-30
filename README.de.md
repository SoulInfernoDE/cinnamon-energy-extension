<h1 align="center">Cinnamon Energy Extension</h1>

<p align="center">
  <img src="docs/logo.svg" width="128" alt="Logo der Cinnamon Energy Extension">
</p>

<p align="center">
  <a href="README.md">English</a> · <b>Deutsch</b>
</p>

Inoffiziell, kein Projekt von Linux Mint.

Ergänzt unter **Systemeinstellungen → Energieverwaltung** in Linux Mint Cinnamon den Reiter **Helligkeit**:

- **Bildschirmhelligkeit** für alle Bildschirme gemeinsam oder für jeden Bildschirm einzeln (Schieberegler).
- **Bei Inaktivität abdunkeln**: Nach einer wählbaren Zeit ohne *echte* Eingabe werden die Bildschirme
  abgedunkelt (Stärke einstellbar) und bei der nächsten echten Mausbewegung, dem nächsten Klick oder –
  optional – dem nächsten Tastendruck wiederhergestellt. Simulierte Eingaben (xdotool, Fernwartungsprogramme,
  „Mouse Jiggler“ – alles, was über die XTEST-Geräte des X-Servers läuft) werden ignoriert.
- Einzelne Bildschirme lassen sich vom Abdunkeln ausnehmen.
- Anwendungen, die den Leerlauf verhindern (z. B. Videoplayer), verhindern auch das Abdunkeln (abschaltbar).

Die Seite verwendet dieselben Bedienelemente wie die übrigen Cinnamon-Systemeinstellungen und folgt der Systemsprache.

![Reiter Helligkeit in der Energieverwaltung](docs/screenshot.de.png)

## Energie sparen

Externe Bildschirme werden über **DDC/CI** gesteuert. Dabei ändert sich die Hintergrundbeleuchtung des
Monitors, sein Stromverbrauch sinkt also tatsächlich. Monitore ohne DDC/CI-Unterstützung werden ersatzweise
per **Software** (Gamma-Kurve) abgedunkelt: Das Bild wird dunkler, die Hintergrundbeleuchtung läuft aber mit
voller Leistung weiter.

Die Seite kennzeichnet jeden Bildschirm farbig danach, wie er **gerade** angesprochen wird:

| Kennzeichnung | Farbe | Bedeutung |
|---|---|---|
| Hardware (DDC/CI) | grün | Der Bildschirm bestätigt die Helligkeit. Das ändert normalerweise seine Hintergrundbeleuchtung und spart Energie. |
| Software (Gamma) | orange | Macht nur das Bild dunkler und spart keine Energie. |
| Hardware antwortet nicht | rot | Der Bildschirm antwortet im Moment nicht. Der Dienst versucht es weiter und stellt die Helligkeit innerhalb von etwa 30 Sekunden nach seiner Rückkehr wieder her. |
| Hardware hat Änderung ignoriert | rot | Der Bildschirm antwortet, hat die letzte Helligkeitsänderung aber nicht ausgeführt. Manche Bildmodi (sRGB, HDR, dynamischer Kontrast, Eco) sperren sie. |
| Nicht einstellbar | grau | Die Helligkeit lässt sich mit der gewählten Steuerungsart nicht ändern. |
| Zustand unbekannt | grau | Der Bildschirm hat zuletzt nicht geantwortet oder eine frühere Änderung ignoriert, oder der Dienst antwortet nicht oder ist noch eine ältere Version. |

Grün erscheint nur, wenn der Bildschirm in den letzten 15 Sekunden geantwortet hat: Jede Änderung wird zurückgelesen
und verglichen, und die geöffnete Seite fragt die Bildschirme alle 10 Sekunden ab. Wird ein Bildschirm nicht über seine Hardware gesteuert, steht der
Grund unter seinem Namen.

Grün heißt, dass der Bildschirm die Helligkeit **bestätigt**, nicht dass sich das Bild wirklich ändert. Manche Monitore
bestätigen jede Änderung, obwohl HDR oder ihr Bildmodus die Hintergrundbeleuchtung sperrt, und die Erweiterung kann das
nicht erkennen. Wird das Bild trotz grüner Kennzeichnung nicht dunkler, im Bildschirmmenü des Monitors HDR ausschalten
oder einen anderen Bildmodus wählen. Welche Modi die Helligkeit sperren, ist von Monitor zu Monitor verschieden und am
Namen nicht zu erkennen: Bei einem XEC MFG24F4 blieb sie nach dem Wechsel auf *Standard/Benutzer* ohne Wirkung und
wirkte in *Energy Star* wieder.

Zeigt ein Bildschirm „Software (Gamma)“, obwohl er DDC/CI unterstützt, im Bildschirmmenü des Monitors *DDC/CI*
einschalten und *Bildschirme neu erkennen* drücken.

Eingebaute Laptop-Bildschirme bleiben der Helligkeitssteuerung von Cinnamon überlassen.

## Voraussetzungen

- Linux Mint 21/22 mit Cinnamon 6.x, **X11-Sitzung** (Wayland wird nicht unterstützt)
- `python3-xlib`, `python3-xapp`, `python3-gi` (werden als Paketabhängigkeiten automatisch installiert)

## Installation

Die `.deb` aus dem [neuesten Release](https://github.com/SoulInfernoDE/cinnamon-energy-extension/releases/latest) herunterladen und installieren:

```bash
wget https://github.com/SoulInfernoDE/cinnamon-energy-extension/releases/download/v1.1.1/cinnamon-energy-extension_1.1.1_all.deb
sudo apt install ./cinnamon-energy-extension_1.1.1_all.deb
```

Oder selbst bauen mit `make deb` (das Paket landet in `build/`).

Danach ab- und wieder anmelden (startet den Helligkeitsdienst und übernimmt die i2c-Berechtigungen).

Das Paket

- installiert den Dienst nach `/usr/lib/cinnamon-energy-extension/` und startet ihn mit der Sitzung (`/etc/xdg/autostart`),
- lenkt Cinnamons `cs_power.py` per `dpkg-divert` um und installiert einen kleinen Wrapper, der das Originalmodul
  unverändert lädt und nur die neue Seite ergänzt – Cinnamon-Updates funktionieren weiter und überschreiben den Wrapper nicht,
- installiert eine udev-Regel, die dem angemeldeten Benutzer Zugriff auf die i2c-Busse der Grafikkarten gibt (DDC/CI),
  und lädt das Kernelmodul `i2c-dev`.

## Deinstallation

```bash
sudo apt remove cinnamon-energy-extension
```

Die originale `cs_power.py` wird dabei automatisch wiederhergestellt.

## Einstellungen

Alle Einstellungen liegen in GSettings unter `io.github.soulinfernode.cinnamon-energy`:

```bash
gsettings list-recursively io.github.soulinfernode.cinnamon-energy
```

## Fehlersuche

Den Dienst im Vordergrund mit Debug-Ausgabe starten:

```bash
pkill -f cinnamon-energy-daemon; /usr/lib/cinnamon-energy-extension/cinnamon-energy-daemon --debug
```

Prüfen, ob die i2c-Busse zugänglich sind (es muss eine ACL für den eigenen Benutzer erscheinen):

```bash
getfacl /dev/i2c-* 2>/dev/null | grep -B3 "user:$USER"
```

## Entwicklung

```bash
make            # Übersetzungen kompilieren
make pot        # po/cinnamon-energy-extension.pot aktualisieren und in die .po-Dateien übernehmen
make deb        # Paket bauen
```

Die Übersetzungen liegen in `po/`; Englisch ist Ausgangs- und Rückfallsprache.

## Lizenz

GPL-3.0-or-later, siehe [LICENSE](LICENSE).
