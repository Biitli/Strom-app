"""Strom-App: Erfassung der Ladungen an der Aussensteckdose (separater Zähler).

Mieter erfassen pro Ladung Anfangs- und Endstand (mit optionalem Foto).
Am Monatsende geht eine Übersicht per E-Mail an alle. Die Abrechnung
selbst passiert ausserhalb der App.
"""
import base64
import csv
import io
import logging
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Optional

from flask import (Flask, Response, abort, flash, g, jsonify, redirect,
                   render_template, request, send_file, session, url_for)

import services
from services import TZ, fmt_num, local, month_key, month_range, utcnow, iso

ROOT = Path(__file__).resolve().parent
log = logging.getLogger("strom")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL DEFAULT '',
  token TEXT NOT NULL UNIQUE, is_admin INTEGER NOT NULL DEFAULT 0,
  active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS prices(
  id INTEGER PRIMARY KEY, valid_from TEXT NOT NULL UNIQUE,
  chf_per_kwh REAL NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  start_at TEXT NOT NULL, start_reading REAL NOT NULL, start_photo TEXT,
  end_at TEXT, end_reading REAL, end_photo TEXT,
  reminder_sent INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'app');
CREATE TABLE IF NOT EXISTS gaps(
  id INTEGER PRIMARY KEY, detected_at TEXT NOT NULL,
  from_reading REAL NOT NULL, to_reading REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'offen', session_id INTEGER,
  note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS photos(
  name TEXT PRIMARY KEY, created_at TEXT NOT NULL,
  backed_up INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

TOLERANCE = 0.05          # kWh, Ablese-Ungenauigkeit
PLAUSIBLE_MAX_KWH = 80    # grössere Ladungen müssen bestätigt werden
REMINDER_AFTER = timedelta(hours=18)
PHOTO_NAME = re.compile(r"^[a-z0-9-]+\.(jpg|png|heic)$")


def create_app(test_config: Optional[dict] = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
        DATA_DIR=os.environ.get("DATA_DIR", str(ROOT / "data")),
        SETUP_KEY=os.environ.get("SETUP_KEY", ""),
        CRON_KEY=os.environ.get("CRON_KEY", ""),
        APP_URL=os.environ.get("APP_URL", "").rstrip("/"),
        GMAIL_USER=os.environ.get("GMAIL_USER", ""),
        GMAIL_APP_PASSWORD=os.environ.get("GMAIL_APP_PASSWORD", ""),
        MAIL_FROM_NAME=os.environ.get("MAIL_FROM_NAME", "Strom-App"),
        DROPBOX_APP_KEY=os.environ.get("DROPBOX_APP_KEY", ""),
        DROPBOX_APP_SECRET=os.environ.get("DROPBOX_APP_SECRET", ""),
        DROPBOX_REFRESH_TOKEN=os.environ.get("DROPBOX_REFRESH_TOKEN", ""),
        DROPBOX_FOLDER=os.environ.get("DROPBOX_FOLDER", "/Strom-App-Sicherungen"),
        MAX_CONTENT_LENGTH=20 * 1024 * 1024,
        PERMANENT_SESSION_LIFETIME=timedelta(days=400),
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "1") == "1",
        NOW=utcnow,
    )
    if test_config:
        app.config.update(test_config)
    # Ein «-» in Render bedeutet «nicht gesetzt».
    for k, v in list(app.config.items()):
        if isinstance(v, str) and v.strip() == "-":
            app.config[k] = ""

    data = Path(app.config["DATA_DIR"])
    (data / "photos").mkdir(parents=True, exist_ok=True)
    with app.app_context():
        db = connect(app)
        db.executescript(SCHEMA)
        db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('start_month',?)",
                   (month_key(local(iso(app.config["NOW"]()))),))
        db.commit()
        db.close()

    register(app)
    return app


# ---------------------------------------------------------------- Datenbank

def connect(app) -> sqlite3.Connection:
    db = sqlite3.connect(Path(app.config["DATA_DIR"]) / "strom.sqlite3")
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def register(app: Flask) -> None:  # noqa: C901 – Routen bewusst an einem Ort

    def db() -> sqlite3.Connection:
        if "db" not in g:
            g.db = connect(app)
        return g.db

    def now() -> datetime:
        return app.config["NOW"]()

    @app.teardown_appcontext
    def close_db(_exc):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    def ctx() -> services.Ctx:
        return services.Ctx(db(), app.config, now())

    # ------------------------------------------------------------ Vorlagen

    app.jinja_env.filters["num"] = fmt_num
    app.jinja_env.filters["kwh"] = lambda v: fmt_num(v, 1)
    app.jinja_env.filters["chf"] = lambda v: "–" if v is None else fmt_num(v, 2)
    app.jinja_env.filters["dt"] = lambda s: local(s).strftime("%d.%m.%Y %H:%M") if s else ""
    app.jinja_env.filters["d"] = lambda s: local(s).strftime("%d.%m.") if s else ""
    app.jinja_env.filters["hm"] = lambda s: local(s).strftime("%H:%M") if s else ""
    app.jinja_env.filters["dtinput"] = lambda s: local(s).strftime("%Y-%m-%dT%H:%M") if s else ""

    @app.context_processor
    def inject():
        return {"me": g.get("user"), "csrf_token": csrf_token}

    def csrf_token() -> str:
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        return session["csrf"]

    # ------------------------------------------------------------ Anmeldung

    @app.before_request
    def load_user():
        g.user = None
        uid = session.get("uid")
        if uid:
            row = db().execute("SELECT * FROM users WHERE id=? AND active=1", (uid,)).fetchone()
            if row:
                g.user = row
            else:
                session.pop("uid", None)
        if request.method == "POST" and request.endpoint != "tick":
            sent = request.form.get("csrf", "")
            if not session.get("csrf") or not secrets.compare_digest(sent, session["csrf"]):
                abort(400, "Formular abgelaufen. Bitte Seite neu laden.")

    def login_required(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            if g.user is None:
                return render_template("nologin.html"), 403
            return fn(*a, **kw)
        return wrapper

    def admin_required(fn):
        @wraps(fn)
        @login_required
        def wrapper(*a, **kw):
            if not g.user["is_admin"]:
                abort(403)
            return fn(*a, **kw)
        return wrapper

    @app.get("/u/<token>")
    def personal_link(token):
        row = db().execute("SELECT * FROM users WHERE token=? AND active=1", (token,)).fetchone()
        if not row:
            return render_template("nologin.html", bad_link=True), 404
        session.clear()
        session.permanent = True
        session["uid"] = row["id"]
        return redirect(url_for("index"))

    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        if db().execute("SELECT 1 FROM users LIMIT 1").fetchone():
            return redirect(url_for("index"))
        error = None
        if request.method == "POST":
            key = request.form.get("key", "")
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip()
            if not app.config["SETUP_KEY"] or not secrets.compare_digest(key, app.config["SETUP_KEY"]):
                error = "Einrichtungs-Schlüssel stimmt nicht."
            elif not name:
                error = "Bitte einen Namen angeben."
            else:
                cur = db().execute(
                    "INSERT INTO users(name,email,token,is_admin,created_at) VALUES(?,?,?,1,?)",
                    (name, email, secrets.token_urlsafe(18), iso(now())))
                db().commit()
                session.permanent = True
                session["uid"] = cur.lastrowid
                flash("Willkommen! Erfasse jetzt den Strompreis und die Mieter.")
                return redirect(url_for("admin"))
        return render_template("setup.html", error=error)

    @app.get("/manifest.webmanifest")
    def manifest():
        start = url_for("personal_link", token=g.user["token"]) if g.user else url_for("index")
        return jsonify({
            "name": "Strom-App", "short_name": "Strom",
            "start_url": start, "scope": "/", "display": "standalone",
            "background_color": "#f5f6f2", "theme_color": "#1f5f4a", "lang": "de-CH",
            "icons": [
                {"src": url_for("static", filename="icon-192.png") + "?v=2", "sizes": "192x192", "type": "image/png"},
                {"src": url_for("static", filename="icon-512.png") + "?v=2", "sizes": "512x512", "type": "image/png"},
            ],
        }), 200, {"Content-Type": "application/manifest+json", "Cache-Control": "no-store"}

    # ------------------------------------------------------------ Mieter

    @app.get("/")
    def index():
        if not db().execute("SELECT 1 FROM users LIMIT 1").fetchone():
            return redirect(url_for("setup"))
        if g.user is None:
            return render_template("nologin.html"), 403
        c = ctx()
        open_s = c.open_session()
        mine = db().execute(
            "SELECT * FROM sessions WHERE user_id=? ORDER BY start_at DESC LIMIT 8",
            (g.user["id"],)).fetchall()
        return render_template(
            "index.html", open_s=open_s, last=c.last_reading(),
            price=c.price_for(local(iso(now())).date()), mine=[c.enrich(s) for s in mine],
            plausible_max=PLAUSIBLE_MAX_KWH)

    @app.post("/laden/start")
    @login_required
    def start_session():
        c = ctx()
        try:
            reading = services.parse_reading(request.form.get("reading", ""))
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("index"))
        if c.open_session():
            flash("Es läuft bereits eine Ladung. Sie muss zuerst beendet werden.", "error")
            return redirect(url_for("index"))
        last = c.last_reading()
        if last is not None and reading < last - TOLERANCE:
            flash(f"Der Zählerstand {fmt_num(reading)} ist kleiner als der letzte bekannte Stand "
                  f"{fmt_num(last)}. Bitte nochmals ablesen.", "error")
            return redirect(url_for("index"))
        try:
            photo = save_photo("start")
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("index"))
        ts = iso(now())
        cur = db().execute(
            "INSERT INTO sessions(user_id,start_at,start_reading,start_photo) VALUES(?,?,?,?)",
            (g.user["id"], ts, reading, photo))
        if last is not None and reading - last > TOLERANCE:
            db().execute(
                "INSERT INTO gaps(detected_at,from_reading,to_reading,note) VALUES(?,?,?,?)",
                (ts, last, reading, f"Festgestellt beim Start der Ladung von {g.user['name']}"))
            db().commit()
            c.notify_gap(last, reading, g.user["name"])
        db().commit()
        log.info("Ladung %s gestartet von %s bei %s", cur.lastrowid, g.user["name"], reading)
        flash("Ladung gestartet. Bitte morgen den Endstand erfassen.")
        return redirect(url_for("index"))

    @app.post("/laden/<int:sid>/ende")
    @login_required
    def end_session(sid):
        c = ctx()
        s = db().execute("SELECT * FROM sessions WHERE id=? AND end_at IS NULL", (sid,)).fetchone()
        if not s:
            flash("Diese Ladung ist schon beendet.", "error")
            return redirect(url_for("index"))
        if s["user_id"] != g.user["id"] and not g.user["is_admin"]:
            abort(403)
        try:
            reading = services.parse_reading(request.form.get("reading", ""))
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("index"))
        if reading < s["start_reading"] - TOLERANCE:
            flash(f"Der Endstand {fmt_num(reading)} ist kleiner als der Anfangsstand "
                  f"{fmt_num(s['start_reading'])}. Bitte nochmals ablesen.", "error")
            return redirect(url_for("index"))
        reading = max(reading, s["start_reading"])
        if reading - s["start_reading"] > PLAUSIBLE_MAX_KWH and not request.form.get("confirm"):
            flash(f"{fmt_num(reading - s['start_reading'], 1)} kWh sind ungewöhnlich viel. "
                  "Bitte Stand prüfen und das Häkchen «Stand stimmt» setzen.", "error")
            return redirect(url_for("index"))
        try:
            photo = save_photo("ende")
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("index"))
        db().execute("UPDATE sessions SET end_at=?, end_reading=?, end_photo=? WHERE id=?",
                     (iso(now()), reading, photo, sid))
        db().commit()
        done = c.enrich(db().execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())
        msg = f"Ladung beendet: {fmt_num(done['kwh'], 1)} kWh"
        if done["chf"] is not None:
            msg += f" (CHF {fmt_num(done['chf'], 2)})"
        flash(msg + ".")
        return redirect(url_for("index"))

    def save_photo(kind: str) -> Optional[str]:
        raw = None
        data_url = request.form.get("photo_data", "")
        if data_url.startswith("data:image/jpeg;base64,"):
            try:
                raw = base64.b64decode(data_url.split(",", 1)[1], validate=True)
            except ValueError:
                raise ValueError("Das Foto konnte nicht gelesen werden.")
        else:
            f = request.files.get("photo")
            if f and f.filename:
                raw = f.read()
        if not raw:
            return None
        if raw[:3] == b"\xff\xd8\xff":
            ext = "jpg"
        elif raw[:8] == b"\x89PNG\r\n\x1a\n":
            ext = "png"
        elif raw[4:8] == b"ftyp":
            ext = "heic"
        else:
            raise ValueError("Das Foto-Format wird nicht unterstützt.")
        name = f"{local(iso(now())).strftime('%Y-%m-%d')}-{kind}-{secrets.token_hex(6)}.{ext}"
        (Path(app.config["DATA_DIR"]) / "photos" / name).write_bytes(raw)
        db().execute("INSERT INTO photos(name,created_at) VALUES(?,?)", (name, iso(now())))
        return name

    @app.get("/foto/<name>")
    @login_required
    def photo(name):
        if not PHOTO_NAME.match(name):
            abort(404)
        path = Path(app.config["DATA_DIR"]) / "photos" / name
        if not path.exists():
            abort(404)
        return send_file(path, max_age=86400)

    @app.get("/uebersicht")
    @login_required
    def overview():
        y, m = services.parse_month(request.args.get("monat"), local(iso(now())))
        report = ctx().build_report(y, m)
        prev_m = (y, m - 1) if m > 1 else (y - 1, 12)
        next_m = (y, m + 1) if m < 12 else (y + 1, 1)
        return render_template("overview.html", r=report,
                               prev=f"{prev_m[0]}-{prev_m[1]:02d}",
                               next=f"{next_m[0]}-{next_m[1]:02d}")

    @app.get("/export.csv")
    @login_required
    def export_csv():
        y, m = services.parse_month(request.args.get("monat"), local(iso(now())))
        r = ctx().build_report(y, m)
        out = io.StringIO()
        w = csv.writer(out, delimiter=";")
        w.writerow(["Mieter", "Start", "Ende", "Anfangsstand", "Endstand", "kWh", "CHF/kWh", "CHF"])
        for s in r["sessions"]:
            w.writerow([s["user_name"], local(s["start_at"]).strftime("%d.%m.%Y %H:%M"),
                        local(s["end_at"]).strftime("%d.%m.%Y %H:%M") if s["end_at"] else "offen",
                        s["start_reading"], s["end_reading"] if s["end_reading"] is not None else "",
                        "" if s["kwh"] is None else round(s["kwh"], 2),
                        "" if s["price"] is None else s["price"],
                        "" if s["chf"] is None else s["chf"]])
        for gp in r["gaps"]:
            w.writerow(["Nicht zugeordnet", local(gp["detected_at"]).strftime("%d.%m.%Y %H:%M"), "",
                        gp["from_reading"], gp["to_reading"], round(gp["kwh"], 2), "", ""])
        body = "﻿" + out.getvalue()  # BOM, damit Excel Umlaute richtig liest
        return Response(body, mimetype="text/csv", headers={
            "Content-Disposition": f"attachment; filename=strom-{r['key']}.csv"})

    # ------------------------------------------------------------ Admin

    @app.get("/admin")
    @admin_required
    def admin():
        c = ctx()
        users = db().execute("SELECT * FROM users ORDER BY active DESC, name").fetchall()
        prices = db().execute("SELECT * FROM prices ORDER BY valid_from DESC").fetchall()
        gaps = db().execute("SELECT * FROM gaps WHERE status='offen' ORDER BY detected_at").fetchall()
        recent = db().execute(
            "SELECT s.*, u.name AS user_name FROM sessions s JOIN users u ON u.id=s.user_id "
            "ORDER BY start_at DESC LIMIT 15").fetchall()
        initial = db().execute("SELECT value FROM meta WHERE key='initial_reading'").fetchone()
        nl = local(iso(now()))
        return render_template(
            "admin.html", users=users, prices=prices, gaps=[c.enrich_gap(x) for x in gaps],
            recent=[c.enrich(s) for s in recent], initial=initial["value"] if initial else "",
            status=c.status(), this_month=f"{nl.year}-{nl.month:02d}",
            base_url=app.config["APP_URL"] or request.host_url.rstrip("/"))

    @app.post("/admin/benutzer")
    @admin_required
    def add_user():
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip()
        if not name:
            flash("Bitte einen Namen angeben.", "error")
        else:
            db().execute("INSERT INTO users(name,email,token,is_admin,created_at) VALUES(?,?,?,?,?)",
                         (name, email, secrets.token_urlsafe(18),
                          1 if request.form.get("is_admin") else 0, iso(now())))
            db().commit()
            flash(f"{name} erfasst. Jetzt den persönlichen Link schicken.")
        return redirect(url_for("admin") + "#benutzer")

    @app.route("/admin/benutzer/<int:uid>", methods=["GET", "POST"])
    @admin_required
    def edit_user(uid):
        u = db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if not u:
            abort(404)
        if request.method == "POST":
            action = request.form.get("action", "save")
            if action == "save":
                name = request.form.get("name", "").strip() or u["name"]
                active = 1 if request.form.get("active") else 0
                is_admin = 1 if request.form.get("is_admin") else 0
                if uid == g.user["id"]:
                    active, is_admin = 1, 1  # sich selbst nicht aussperren
                db().execute("UPDATE users SET name=?, email=?, active=?, is_admin=? WHERE id=?",
                             (name, request.form.get("email", "").strip(), active, is_admin, uid))
                db().commit()
                flash("Gespeichert.")
            elif action == "newlink":
                db().execute("UPDATE users SET token=? WHERE id=?", (secrets.token_urlsafe(18), uid))
                db().commit()
                flash("Neuer Link erstellt. Der alte Link funktioniert nicht mehr.")
            elif action == "sendlink":
                if ctx().send_link(db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone(),
                                   app.config["APP_URL"] or request.host_url.rstrip("/")):
                    flash("Link per E-Mail verschickt.")
                else:
                    flash("E-Mail konnte nicht verschickt werden (keine Adresse oder Versand nicht eingerichtet).", "error")
            return redirect(url_for("edit_user", uid=uid))
        return render_template("user_edit.html", u=u,
                               base_url=app.config["APP_URL"] or request.host_url.rstrip("/"))

    @app.post("/admin/preis")
    @admin_required
    def add_price():
        try:
            valid_from = datetime.strptime(request.form.get("valid_from", ""), "%Y-%m-%d").date()
            price = float(request.form.get("price", "").replace(",", "."))
            if not 0 < price < 5:
                raise ValueError
        except ValueError:
            flash("Bitte ein Datum und einen Preis in CHF pro kWh angeben, z. B. 0.27.", "error")
            return redirect(url_for("admin") + "#preise")
        db().execute("INSERT INTO prices(valid_from,chf_per_kwh,created_at) VALUES(?,?,?) "
                     "ON CONFLICT(valid_from) DO UPDATE SET chf_per_kwh=excluded.chf_per_kwh",
                     (valid_from.isoformat(), round(price, 4), iso(now())))
        db().commit()
        flash(f"Preis CHF {price:.4f}".rstrip("0").rstrip(".") + f"/kWh gilt ab {valid_from:%d.%m.%Y}.")
        return redirect(url_for("admin") + "#preise")

    @app.post("/admin/preis/<int:pid>/loeschen")
    @admin_required
    def delete_price(pid):
        db().execute("DELETE FROM prices WHERE id=?", (pid,))
        db().commit()
        flash("Preis gelöscht.")
        return redirect(url_for("admin") + "#preise")

    @app.post("/admin/anfangsstand")
    @admin_required
    def set_initial():
        try:
            reading = services.parse_reading(request.form.get("reading", ""))
        except ValueError as e:
            flash(str(e), "error")
            return redirect(url_for("admin"))
        db().execute("INSERT INTO meta(key,value) VALUES('initial_reading',?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(reading),))
        db().commit()
        flash(f"Anfangsstand des Zählers: {fmt_num(reading)} kWh.")
        return redirect(url_for("admin"))

    @app.post("/admin/luecke/<int:gid>")
    @admin_required
    def handle_gap(gid):
        gp = db().execute("SELECT * FROM gaps WHERE id=?", (gid,)).fetchone()
        if not gp:
            abort(404)
        action = request.form.get("action")
        if action == "zuordnen":
            uid = int(request.form.get("user_id", "0") or 0)
            u = db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
            if not u:
                flash("Bitte einen Mieter wählen.", "error")
                return redirect(url_for("admin") + "#luecken")
            cur = db().execute(
                "INSERT INTO sessions(user_id,start_at,start_reading,end_at,end_reading,source) "
                "VALUES(?,?,?,?,?,'luecke')",
                (uid, gp["detected_at"], gp["from_reading"], gp["detected_at"], gp["to_reading"]))
            db().execute("UPDATE gaps SET status='zugeordnet', session_id=? WHERE id=?", (cur.lastrowid, gid))
            flash(f"Verbrauch {u['name']} zugeordnet.")
        elif action == "ignorieren":
            db().execute("UPDATE gaps SET status='ignoriert', note=? WHERE id=?",
                         (request.form.get("note", "").strip() or gp["note"], gid))
            flash("Als «nicht zugeordnet» abgelegt.")
        db().commit()
        return redirect(url_for("admin") + "#luecken")

    @app.route("/admin/ladung/<int:sid>", methods=["GET", "POST"])
    @admin_required
    def edit_session(sid):
        s = db().execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        if not s:
            abort(404)
        if request.method == "POST":
            if request.form.get("action") == "delete":
                db().execute("UPDATE gaps SET status='offen', session_id=NULL WHERE session_id=?", (sid,))
                db().execute("DELETE FROM sessions WHERE id=?", (sid,))
                db().commit()
                flash("Ladung gelöscht.")
                return redirect(url_for("admin"))
            try:
                start_r = services.parse_reading(request.form.get("start_reading", ""))
                end_raw = request.form.get("end_reading", "").strip()
                end_r = services.parse_reading(end_raw) if end_raw else None
                start_at = services.parse_local_input(request.form.get("start_at", ""))
                end_in = request.form.get("end_at", "").strip()
                end_at = services.parse_local_input(end_in) if end_in else None
                if end_r is not None and end_r < start_r:
                    raise ValueError("Der Endstand ist kleiner als der Anfangsstand.")
                if (end_r is None) != (end_at is None):
                    raise ValueError("Für eine beendete Ladung braucht es Endstand und Endzeit.")
                uid = int(request.form.get("user_id"))
            except (ValueError, TypeError) as e:
                flash(str(e) or "Eingabe ungültig.", "error")
                return redirect(url_for("edit_session", sid=sid))
            if end_at is None:
                other = db().execute("SELECT 1 FROM sessions WHERE end_at IS NULL AND id<>?", (sid,)).fetchone()
                if other:
                    flash("Es läuft bereits eine andere Ladung.", "error")
                    return redirect(url_for("edit_session", sid=sid))
            db().execute(
                "UPDATE sessions SET user_id=?, start_reading=?, end_reading=?, start_at=?, end_at=? WHERE id=?",
                (uid, start_r, end_r, iso(start_at), iso(end_at) if end_at else None, sid))
            db().commit()
            flash("Ladung gespeichert.")
            return redirect(url_for("admin"))
        users = db().execute("SELECT * FROM users ORDER BY name").fetchall()
        return render_template("session_edit.html", s=ctx().enrich(s), users=users)

    @app.post("/admin/bericht")
    @admin_required
    def send_report_now():
        y, m = services.parse_month(request.form.get("monat"), local(iso(now())))
        n = ctx().send_report(y, m, app.config["APP_URL"] or request.host_url.rstrip("/"))
        flash(f"Monatsbericht an {n} Empfänger verschickt." if n else
              "Bericht nicht verschickt (keine E-Mail-Adressen oder Versand nicht eingerichtet).",
              None if n else "error")
        return redirect(url_for("admin"))

    @app.post("/admin/testmail")
    @admin_required
    def test_mail():
        c = ctx()
        ok = c.mail([g.user["email"]], "Strom-App: Testmail",
                    "Der E-Mail-Versand der Strom-App funktioniert.")
        flash(f"Testmail an {g.user['email']} verschickt." if ok else
              f"Testmail fehlgeschlagen: {c.last_error}", None if ok else "error")
        return redirect(url_for("admin"))

    # ------------------------------------------------------------ Automatik

    @app.route("/cron/tick", methods=["POST", "GET"])
    def tick():
        key = request.headers.get("X-Cron-Key", "")
        if not app.config["CRON_KEY"] or not secrets.compare_digest(key, app.config["CRON_KEY"]):
            abort(403)
        c = ctx()
        base = app.config["APP_URL"] or request.host_url.rstrip("/")
        result = {
            "reminders": c.send_reminders(REMINDER_AFTER, base),
            "report": c.maybe_send_monthly_report(base),
            "backup": c.maybe_backup(),
        }
        log.info("Tick: %s", result)
        return jsonify(result)

    @app.get("/health")
    def health():
        return "ok"

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    def http_error(e):
        return render_template("error.html", e=e), e.code


app = create_app() if os.environ.get("STROM_NO_AUTOAPP") != "1" else None

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    from waitress import serve
    serve(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
