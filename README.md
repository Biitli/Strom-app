# Strom-App

Erfassung der Ladungen an der Aussensteckdose der Ferienwohnung (separater Zähler).
Die Mieter erfassen pro Ladung Anfangs- und Endstand. Am 1. des Monats bekommen alle
eine Übersicht per E-Mail. Die Abrechnung passiert ausserhalb der App.

## Funktionen

- **Mieter:** Ladung starten und beenden, mit Zählerstand und optionalem Foto. Übersicht pro Monat, CSV-Export.
- **Verwaltung:** Mieter erfassen und deren persönlichen Link verschicken, Strompreis mit «gültig ab» erfassen, Ladungen korrigieren, nicht erfassten Verbrauch zuordnen.
- **Automatisch:** Monatsbericht an alle, Warnung an die Verwaltung bei nicht erfasstem Verbrauch, Erinnerung bei offener Ladung nach 18 Stunden, tägliche Sicherung auf Dropbox.

## Einrichtung

### 1. Gmail vorbereiten
1. Im Gmail-Konto die Bestätigung in zwei Schritten einschalten (Google-Konto → Sicherheit).
2. Unter <https://myaccount.google.com/apppasswords> ein **App-Passwort** «Strom-App» erstellen.
3. Das App-Passwort nur bei Render eintragen (Schritt 3), nirgends sonst.

### 2. Code auf GitHub
Ein privates Repository `strom-app` anlegen und diesen Ordner hochladen.

### 3. Render
1. In Render **New → Blueprint** wählen, das Repository `strom-app` auswählen. Render liest `render.yaml`
   und legt den Web Service mit einer 1-GB-Disk an.
2. Diese Werte eintragen:
   - `APP_URL`: die Adresse der App, z. B. `https://strom-app.onrender.com`
   - `GMAIL_USER`: die Gmail-Adresse
   - `GMAIL_APP_PASSWORD`: das App-Passwort aus Schritt 1
   - `DROPBOX_APP_KEY`, `DROPBOX_APP_SECRET`, `DROPBOX_REFRESH_TOKEN`: gleiche Dropbox-App wie bei der Ablage-App
     oder eine neue (optional, ohne diese Werte gibt es keine Sicherung)
3. `SETUP_KEY` und `CRON_KEY` erzeugt Render selbst. Sie stehen danach unter **Environment**.

### 4. Erster Start
1. `APP_URL/setup` öffnen, den `SETUP_KEY` eingeben und sich als Verwalter erfassen.
2. In der **Verwaltung** den Strompreis, den aktuellen Zählerstand und die Mieter erfassen.
3. Bei jedem Mieter «Link per E-Mail schicken».
4. Unter **Einrichtung** «Testmail an mich» drücken.

### 5. Zeitsteuerung (GitHub Actions)
Im GitHub-Repository unter **Settings → Secrets and variables → Actions** zwei Secrets anlegen:
- `APP_URL`: wie oben
- `CRON_KEY`: der Wert aus Render

Der Workflow `.github/workflows/tick.yml` ruft die App alle 2 Stunden auf. Testen: **Actions → Zeitsteuerung → Run workflow**.
In der Verwaltung zeigt «Letzte Zeitsteuerung» danach die Uhrzeit.

## Lokal entwickeln

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest -q
COOKIE_SECURE=0 SETUP_KEY=lokal PORT=8765 .venv/bin/python app.py
```

Ohne Gmail-Daten werden E-Mails nicht verschickt, sondern unter `data/outbox/` abgelegt.
