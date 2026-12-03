"""Berechnungen, E-Mail-Versand und Dropbox-Sicherung."""
import json
import logging
import smtplib
import sqlite3
import ssl
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo

from flask import render_template

TZ = ZoneInfo("Europe/Zurich")
MONTHS = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August",
          "September", "Oktober", "November", "Dezember"]
log = logging.getLogger("strom")


# ---------------------------------------------------------------- Hilfen

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def local(s: str) -> datetime:
    return datetime.fromisoformat(s).astimezone(TZ)


def month_key(dt: datetime) -> str:
    return f"{dt.year}-{dt.month:02d}"


def month_name(y: int, m: int) -> str:
    return f"{MONTHS[m - 1]} {y}"


def month_range(y: int, m: int) -> Tuple[str, str]:
    start = datetime(y, m, 1, tzinfo=TZ)
    end = datetime(y + (m == 12), 1 if m == 12 else m + 1, 1, tzinfo=TZ)
    return iso(start), iso(end)


def parse_month(value: Optional[str], fallback: datetime) -> Tuple[int, int]:
    try:
        y, m = (int(x) for x in (value or "").split("-"))
        if 2000 <= y <= 2100 and 1 <= m <= 12:
            return y, m
    except ValueError:
        pass
    return fallback.year, fallback.month


def parse_reading(value: str) -> float:
    v = (value or "").strip().replace("'", "").replace("’", "").replace(" ", "").replace(",", ".")
    if not v:
        raise ValueError("Bitte den Zählerstand eintragen.")
    try:
        n = float(v)
    except ValueError:
        raise ValueError(f"«{value}» ist kein gültiger Zählerstand.")
    if not 0 <= n < 10_000_000:
        raise ValueError("Der Zählerstand ist ungültig.")
    return round(n, 2)


def parse_local_input(value: str) -> datetime:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M").replace(tzinfo=TZ)
    except ValueError:
        raise ValueError("Datum/Zeit ungültig.")


def fmt_num(v, decimals: Optional[int] = None) -> str:
    if v is None:
        return "–"
    if decimals is None:
        decimals = 0 if float(v).is_integer() else 2
        s = f"{v:,.{decimals}f}"
        if "." in s:
            s = s.rstrip("0").rstrip(".")
    else:
        s = f"{v:,.{decimals}f}"
    return s.replace(",", "'")


# ---------------------------------------------------------------- Kontext

@dataclass
class Ctx:
    db: sqlite3.Connection
    cfg: dict
    now: datetime
    last_error: str = ""

    # -------------------------------------------------------- Daten

    def open_session(self):
        return self.db.execute(
            "SELECT s.*, u.name AS user_name FROM sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.end_at IS NULL ORDER BY s.start_at LIMIT 1").fetchone()

    def last_reading(self) -> Optional[float]:
        row = self.db.execute(
            "SELECT MAX(v) FROM (SELECT MAX(start_reading) v FROM sessions "
            "UNION ALL SELECT MAX(end_reading) FROM sessions "
            "UNION ALL SELECT MAX(to_reading) FROM gaps "
            "UNION ALL SELECT CAST(value AS REAL) FROM meta WHERE key='initial_reading')").fetchone()
        return row[0]

    def price_for(self, d: date) -> Optional[float]:
        row = self.db.execute(
            "SELECT chf_per_kwh FROM prices WHERE valid_from<=? ORDER BY valid_from DESC LIMIT 1",
            (d.isoformat(),)).fetchone()
        return row[0] if row else None

    def enrich(self, s) -> dict:
        d = dict(s)
        if "user_name" not in d:
            u = self.db.execute("SELECT name FROM users WHERE id=?", (d["user_id"],)).fetchone()
            d["user_name"] = u["name"] if u else "?"
        d["price"] = self.price_for(local(d["start_at"]).date())
        if d["end_reading"] is not None:
            d["kwh"] = round(d["end_reading"] - d["start_reading"], 2)
            d["chf"] = round(d["kwh"] * d["price"], 2) if d["price"] is not None else None
            d["hours"] = (datetime.fromisoformat(d["end_at"]) - datetime.fromisoformat(d["start_at"])).total_seconds() / 3600
        else:
            d["kwh"] = d["chf"] = d["hours"] = None
        return d

    def enrich_gap(self, gp) -> dict:
        d = dict(gp)
        d["kwh"] = round(d["to_reading"] - d["from_reading"], 2)
        return d

    def build_report(self, y: int, m: int) -> dict:
        a, b = month_range(y, m)
        sessions = [self.enrich(s) for s in self.db.execute(
            "SELECT s.*, u.name AS user_name FROM sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.start_at>=? AND s.start_at<? ORDER BY s.start_at", (a, b))]
        gaps = [self.enrich_gap(x) for x in self.db.execute(
            "SELECT * FROM gaps WHERE status<>'zugeordnet' AND detected_at>=? AND detected_at<? "
            "ORDER BY detected_at", (a, b))]
        per_user = {}
        for u in self.db.execute("SELECT id, name FROM users WHERE active=1 ORDER BY name"):
            per_user[u["id"]] = {"name": u["name"], "count": 0, "kwh": 0.0, "chf": 0.0, "chf_missing": False}
        for s in sessions:
            row = per_user.setdefault(s["user_id"], {"name": s["user_name"], "count": 0, "kwh": 0.0,
                                                    "chf": 0.0, "chf_missing": False})
            if s["kwh"] is None:
                continue
            row["count"] += 1
            row["kwh"] += s["kwh"]
            if s["chf"] is None:
                row["chf_missing"] = True
            else:
                row["chf"] += s["chf"]
        users = sorted(per_user.values(), key=lambda r: r["name"].lower())
        for r in users:
            r["kwh"] = round(r["kwh"], 2)
            r["chf"] = None if r["chf_missing"] else round(r["chf"], 2)
        total_kwh = round(sum(r["kwh"] for r in users), 2)
        gap_kwh = round(sum(x["kwh"] for x in gaps), 2)
        chf_values = [r["chf"] for r in users if r["count"]]
        return {
            "year": y, "month": m, "key": f"{y}-{m:02d}", "title": month_name(y, m),
            "sessions": sessions, "gaps": gaps, "users": users,
            "total_kwh": total_kwh, "gap_kwh": gap_kwh, "meter_kwh": round(total_kwh + gap_kwh, 2),
            "total_chf": None if any(v is None for v in chf_values) else round(sum(chf_values), 2),
            "open_sessions": [s for s in sessions if s["end_at"] is None],
            "prices": self.db.execute(
                "SELECT * FROM prices WHERE valid_from<? ORDER BY valid_from",
                (local(b).date().isoformat(),)).fetchall()[-3:],
        }

    def status(self) -> dict:
        last_backup = self.db.execute("SELECT value FROM meta WHERE key='last_backup'").fetchone()
        last_tick = self.db.execute("SELECT value FROM meta WHERE key='last_tick'").fetchone()
        return {
            "mail": bool(self.cfg["GMAIL_USER"] and self.cfg["GMAIL_APP_PASSWORD"]),
            "dropbox": self.dropbox_configured(),
            "cron": bool(self.cfg["CRON_KEY"]),
            "app_url": self.cfg["APP_URL"],
            "last_backup": last_backup["value"] if last_backup else None,
            "last_tick": last_tick["value"] if last_tick else None,
            "price_today": self.price_for(self.now.astimezone(TZ).date()),
        }

    # -------------------------------------------------------- E-Mail

    def mail(self, to: List[str], subject: str, text: str, html: Optional[str] = None) -> bool:
        to = sorted({t.strip() for t in to if t and "@" in t})
        if not to:
            self.last_error = "Keine gültige E-Mail-Adresse beim Empfänger hinterlegt."
            return False
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = formataddr((self.cfg["MAIL_FROM_NAME"], self.cfg["GMAIL_USER"] or "strom-app@localhost"))
        msg["To"] = ", ".join(to)
        msg.set_content(text)
        if html:
            msg.add_alternative(html, subtype="html")
        if not (self.cfg["GMAIL_USER"] and self.cfg["GMAIL_APP_PASSWORD"]):
            # Kein Versand eingerichtet (lokal): Mail als Datei ablegen.
            outbox = Path(self.cfg["DATA_DIR"]) / "outbox"
            outbox.mkdir(exist_ok=True)
            name = f"{self.now.strftime('%Y%m%d-%H%M%S')}-{abs(hash(subject + text)) % 10**8}.eml"
            (outbox / name).write_bytes(bytes(msg))
            log.warning("E-Mail-Versand nicht eingerichtet, abgelegt in outbox/%s", name)
            missing = [k for k in ("GMAIL_USER", "GMAIL_APP_PASSWORD") if not self.cfg[k]]
            self.last_error = "Bei Render fehlt: " + ", ".join(missing) + "."
            return bool(self.cfg.get("TESTING"))
        user = self.cfg["GMAIL_USER"].strip()
        password = self.cfg["GMAIL_APP_PASSWORD"].replace(" ", "").strip()
        errors = []
        # Zuerst Port 465 (SSL), sonst 587 (STARTTLS).
        for port in (465, 587):
            step = "Verbinden"
            try:
                tls = ssl.create_default_context()
                if port == 465:
                    smtp = smtplib.SMTP_SSL("smtp.gmail.com", port, timeout=30, context=tls)
                else:
                    smtp = smtplib.SMTP("smtp.gmail.com", port, timeout=30)
                with smtp:
                    if port == 587:
                        step = "Verschlüsseln"
                        smtp.starttls(context=tls)
                    step = "Anmelden"
                    smtp.login(user, password)
                    step = "Senden"
                    smtp.send_message(msg)
                log.info("E-Mail «%s» an %d Empfänger verschickt (Port %d)", subject, len(to), port)
                return True
            except smtplib.SMTPAuthenticationError:
                log.exception("Gmail-Anmeldung abgelehnt (Port %d)", port)
                self.last_error = ("Gmail hat die Anmeldung abgelehnt. GMAIL_USER und App-Passwort prüfen "
                                   "(App-Passwort, nicht das normale Gmail-Passwort).")
                return False
            except Exception as e:  # noqa: BLE001 – Versandfehler dürfen die App nicht stoppen
                log.exception("E-Mail-Versand fehlgeschlagen (Port %d, %s)", port, step)
                errors.append(f"Port {port} beim {step}: {e.__class__.__name__}: {e}")
        self.last_error = "Verbindung zu Gmail fehlgeschlagen. " + " | ".join(errors)
        return False

    def admin_emails(self) -> List[str]:
        return [r["email"] for r in self.db.execute(
            "SELECT email FROM users WHERE is_admin=1 AND active=1 AND email<>''")]

    def notify_gap(self, from_r: float, to_r: float, who: str) -> None:
        kwh = to_r - from_r
        self.mail(self.admin_emails(), f"Strom-App: {fmt_num(kwh, 1)} kWh nicht erfasst",
                  f"Beim Start der Ladung von {who} stand der Zähler auf {fmt_num(to_r)} kWh.\n"
                  f"Der letzte erfasste Stand war {fmt_num(from_r)} kWh.\n\n"
                  f"Dazwischen wurden {fmt_num(kwh, 2)} kWh verbraucht, die keiner Ladung zugeordnet sind.\n"
                  f"Du kannst den Verbrauch in der App unter «Verwaltung» einem Mieter zuordnen.\n")

    def send_link(self, u, base_url: str) -> bool:
        link = f"{base_url}/u/{u['token']}"
        return self.mail([u["email"]], "Dein Zugang zur Strom-App",
                         f"Hallo {u['name']}\n\n"
                         f"Mit diesem persönlichen Link erfasst du deine Ladungen an der Aussensteckdose:\n\n"
                         f"{link}\n\n"
                         "Tipp: Öffne den Link auf dem Handy und wähle «Zum Home-Bildschirm». "
                         "Dann hast du die App als Icon.\n\n"
                         "So geht's:\n"
                         "1. Vor dem Einstecken: «Ladung starten» und den Zählerstand eintragen (Foto optional).\n"
                         "2. Nach dem Laden: «Ladung beenden» und den Endstand eintragen.\n\n"
                         "Bitte gib den Link nicht weiter.\n")

    def send_report(self, y: int, m: int, base_url: str) -> int:
        r = self.build_report(y, m)
        to = [x["email"] for x in self.db.execute("SELECT email FROM users WHERE active=1 AND email<>''")]
        to = sorted(set(to))
        if not to:
            return 0
        lines = [f"Stromverbrauch Aussensteckdose – {r['title']}", ""]
        for u in r["users"]:
            chf = "" if u["chf"] is None else f", CHF {fmt_num(u['chf'], 2)}"
            lines.append(f"{u['name']}: {fmt_num(u['kwh'], 1)} kWh in {u['count']} Ladungen{chf}")
        if r["gap_kwh"]:
            lines.append(f"Nicht zugeordnet: {fmt_num(r['gap_kwh'], 1)} kWh")
        lines += ["", f"Total Zähler: {fmt_num(r['meter_kwh'], 1)} kWh", "", "Alle Ladungen:"]
        for s in r["sessions"]:
            if s["kwh"] is None:
                lines.append(f"  {local(s['start_at']):%d.%m. %H:%M}  {s['user_name']}: noch nicht beendet")
            else:
                lines.append(f"  {local(s['start_at']):%d.%m. %H:%M}  {s['user_name']}: "
                             f"{fmt_num(s['start_reading'])} → {fmt_num(s['end_reading'])} = {fmt_num(s['kwh'], 2)} kWh")
        lines += ["", f"Details: {base_url}/uebersicht?monat={r['key']}"]
        html = render_template("email_report.html", r=r, base_url=base_url)
        ok = self.mail(to, f"Strom-App: Verbrauch {r['title']}", "\n".join(lines), html)
        return len(to) if ok else 0

    # -------------------------------------------------------- Automatik

    def _meta(self, key: str) -> Optional[str]:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def _set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        self.db.commit()

    def send_reminders(self, after: timedelta, base_url: str) -> int:
        self._set_meta("last_tick", iso(self.now))
        limit = iso(self.now - after)
        n = 0
        for s in self.db.execute(
                "SELECT s.*, u.name, u.email, u.token FROM sessions s JOIN users u ON u.id=s.user_id "
                "WHERE s.end_at IS NULL AND s.reminder_sent=0 AND s.start_at<?", (limit,)).fetchall():
            ok = self.mail([s["email"]], "Strom-App: Ladung noch nicht beendet",
                           f"Hallo {s['name']}\n\nDeine Ladung vom {local(s['start_at']):%d.%m. um %H:%M} "
                           "ist noch offen. Bitte den Endstand erfassen:\n\n"
                           f"{base_url}/u/{s['token']}\n\n"
                           "Solange die Ladung offen ist, kann niemand sonst eine Ladung starten.\n")
            if ok:
                self.db.execute("UPDATE sessions SET reminder_sent=1 WHERE id=?", (s["id"],))
                self.db.commit()
                n += 1
        return n

    def maybe_send_monthly_report(self, base_url: str) -> Optional[str]:
        nl = self.now.astimezone(TZ)
        if nl.day == 1 and nl.hour < 8:
            return None  # Ladungen der letzten Nacht noch abschliessen lassen
        prev = (nl.replace(day=1) - timedelta(days=1))
        key = month_key(prev)
        start = self._meta("start_month") or key
        if key < start or self._meta(f"report:{key}"):
            return None
        if self.send_report(prev.year, prev.month, base_url):
            self._set_meta(f"report:{key}", iso(self.now))
            return key
        return None

    # -------------------------------------------------------- Dropbox

    def dropbox_configured(self) -> bool:
        return all(self.cfg[k] for k in ("DROPBOX_APP_KEY", "DROPBOX_APP_SECRET", "DROPBOX_REFRESH_TOKEN"))

    def _dropbox_token(self) -> str:
        data = urllib.parse.urlencode({
            "grant_type": "refresh_token", "refresh_token": self.cfg["DROPBOX_REFRESH_TOKEN"],
            "client_id": self.cfg["DROPBOX_APP_KEY"], "client_secret": self.cfg["DROPBOX_APP_SECRET"],
        }).encode()
        with urllib.request.urlopen("https://api.dropbox.com/oauth2/token", data, timeout=30) as r:
            return json.load(r)["access_token"]

    @staticmethod
    def _dropbox_upload(token: str, path: str, content: bytes) -> None:
        req = urllib.request.Request(
            "https://content.dropboxapi.com/2/files/upload", data=content, method="POST",
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/octet-stream",
                     "Dropbox-API-Arg": json.dumps({"path": path, "mode": "overwrite", "mute": True})})
        with urllib.request.urlopen(req, timeout=120):
            pass

    def maybe_backup(self) -> Optional[str]:
        if not self.dropbox_configured():
            return None
        today = self.now.astimezone(TZ).date().isoformat()
        if self._meta("last_backup_date") == today:
            return None
        folder = self.cfg["DROPBOX_FOLDER"].rstrip("/")
        try:
            token = self._dropbox_token()
            with tempfile.TemporaryDirectory() as tmp:
                copy = Path(tmp) / "strom.sqlite3"
                dst = sqlite3.connect(copy)
                self.db.backup(dst)
                dst.close()
                self._dropbox_upload(token, f"{folder}/datenbank/strom-{today}.sqlite3", copy.read_bytes())
            photos_dir = Path(self.cfg["DATA_DIR"]) / "photos"
            n = 0
            for row in self.db.execute("SELECT name FROM photos WHERE backed_up=0").fetchall():
                p = photos_dir / row["name"]
                if p.exists():
                    self._dropbox_upload(token, f"{folder}/fotos/{row['name']}", p.read_bytes())
                self.db.execute("UPDATE photos SET backed_up=1 WHERE name=?", (row["name"],))
                self.db.commit()
                n += 1
        except (urllib.error.URLError, OSError, KeyError, ValueError):
            log.exception("Dropbox-Sicherung fehlgeschlagen")
            return "fehler"
        self._set_meta("last_backup_date", today)
        self._set_meta("last_backup", iso(self.now))
        return f"ok ({n} neue Fotos)"
