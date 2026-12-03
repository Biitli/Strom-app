import base64
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

os.environ["STROM_NO_AUTOAPP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as strom  # noqa: E402

TINY_JPEG = base64.b64encode(b"\xff\xd8\xff\xe0" + b"0" * 200).decode()


class Clock:
    def __init__(self, dt):
        self.dt = dt

    def __call__(self):
        return self.dt

    def set_local(self, y, m, d, h=12, mi=0):
        self.dt = datetime(y, m, d, h, mi, tzinfo=strom.TZ).astimezone(timezone.utc)


@pytest.fixture
def clock():
    c = Clock(None)
    c.set_local(2026, 12, 3, 20, 0)
    return c


@pytest.fixture
def app(tmp_path, clock):
    return strom.create_app({
        "TESTING": True, "DATA_DIR": str(tmp_path), "SECRET_KEY": "test",
        "SETUP_KEY": "setup-k", "CRON_KEY": "cron-k", "APP_URL": "https://strom.example",
        "SESSION_COOKIE_SECURE": False, "NOW": clock,
    })


def client_for(app):
    c = app.test_client()
    with c.session_transaction() as s:
        s["csrf"] = "t"
    return c


def post(c, url, **data):
    data.setdefault("csrf", "t")
    return c.post(url, data=data, follow_redirects=True)


def outbox(app):
    p = Path(app.config["DATA_DIR"]) / "outbox"
    return sorted(p.glob("*.eml")) if p.exists() else []


@pytest.fixture
def admin(app):
    c = client_for(app)
    r = post(c, "/setup", key="setup-k", name="Beat", email="beat@example.com")
    assert "Verwaltung" in r.get_data(as_text=True)
    return c


def add_user(app, admin, name, email):
    post(admin, "/admin/benutzer", name=name, email=email)
    with app.app_context():
        db = strom.connect(app)
        return db.execute("SELECT token FROM users WHERE name=?", (name,)).fetchone()[0]


def login(app, token):
    c = client_for(app)
    c.get(f"/u/{token}")
    with c.session_transaction() as s:
        s["csrf"] = "t"
    return c


def test_setup_needs_key(app):
    c = client_for(app)
    r = post(c, "/setup", key="falsch", name="X", email="x@example.com")
    assert "stimmt nicht" in r.get_data(as_text=True)


def test_without_link_no_access(app, admin):
    c = app.test_client()
    assert c.get("/").status_code == 403
    assert c.get("/u/gibtsnicht").status_code == 404


def test_full_charging_flow(app, admin, clock):
    post(admin, "/admin/preis", valid_from="2026-10-01", price="0.25")
    token = add_user(app, admin, "Anna", "anna@example.com")
    anna = login(app, token)
    r = post(anna, "/laden/start", reading="1000,5", photo_data="data:image/jpeg;base64," + TINY_JPEG)
    assert "Ladung gestartet" in r.get_data(as_text=True)
    clock.dt += timedelta(hours=10)
    with app.app_context():
        sid = strom.connect(app).execute("SELECT id FROM sessions").fetchone()[0]
    r = post(anna, f"/laden/{sid}/ende", reading="1020.5")
    text = r.get_data(as_text=True)
    assert "20.0 kWh" in text and "CHF 5.00" in text
    r = anna.get("/uebersicht?monat=2026-12")
    assert "Anna" in r.get_data(as_text=True)
    with app.app_context():
        photo = strom.connect(app).execute("SELECT start_photo FROM sessions").fetchone()[0]
    assert photo.endswith(".jpg")
    assert anna.get(f"/foto/{photo}").status_code == 200
    csv = anna.get("/export.csv?monat=2026-12").get_data(as_text=True)
    assert "Anna" in csv and "20.0" in csv


def test_only_one_session_and_monotonic(app, admin):
    a = login(app, add_user(app, admin, "Anna", "anna@example.com"))
    b = login(app, add_user(app, admin, "Bruno", "bruno@example.com"))
    post(a, "/laden/start", reading="500")
    r = post(b, "/laden/start", reading="500")
    assert "Anna lädt" in r.get_data(as_text=True)
    with app.app_context():
        sid = strom.connect(app).execute("SELECT id FROM sessions").fetchone()[0]
    r = post(a, f"/laden/{sid}/ende", reading="499")
    assert "kleiner als der Anfangsstand" in r.get_data(as_text=True)
    # Bruno darf Annas Ladung nicht beenden
    assert b.post(f"/laden/{sid}/ende", data={"csrf": "t", "reading": "510"}).status_code == 403
    post(a, f"/laden/{sid}/ende", reading="510")
    r = post(b, "/laden/start", reading="505")
    assert "kleiner als der letzte bekannte Stand" in r.get_data(as_text=True)


def test_implausible_amount_needs_confirm(app, admin):
    a = login(app, add_user(app, admin, "Anna", "anna@example.com"))
    post(a, "/laden/start", reading="100")
    with app.app_context():
        sid = strom.connect(app).execute("SELECT id FROM sessions").fetchone()[0]
    r = post(a, f"/laden/{sid}/ende", reading="300")
    assert "ungewöhnlich viel" in r.get_data(as_text=True)
    r = post(a, f"/laden/{sid}/ende", reading="300", confirm="1")
    assert "200.0 kWh" in r.get_data(as_text=True)


def test_gap_detected_mailed_and_assigned(app, admin):
    post(admin, "/admin/anfangsstand", reading="100")
    a = login(app, add_user(app, admin, "Anna", "anna@example.com"))
    post(a, "/laden/start", reading="112.5")
    mails = [m.read_text() for m in outbox(app)]
    assert any("12.5 kWh nicht erfasst" in m or "12,5" in m or "12.5" in m for m in mails)
    r = admin.get("/admin")
    assert "Nicht erfasster Verbrauch" in r.get_data(as_text=True)
    with app.app_context():
        db = strom.connect(app)
        gid = db.execute("SELECT id FROM gaps").fetchone()[0]
        uid = db.execute("SELECT id FROM users WHERE name='Anna'").fetchone()[0]
    post(admin, f"/admin/luecke/{gid}", action="zuordnen", user_id=str(uid))
    with app.app_context():
        db = strom.connect(app)
        assert db.execute("SELECT status FROM gaps").fetchone()[0] == "zugeordnet"
        assert db.execute("SELECT COUNT(*) FROM sessions WHERE source='luecke'").fetchone()[0] == 1


def test_price_by_start_date(app, admin, clock):
    post(admin, "/admin/preis", valid_from="2026-04-01", price="0.20")
    post(admin, "/admin/preis", valid_from="2026-10-01", price="0.30")
    a = login(app, add_user(app, admin, "Anna", "anna@example.com"))
    clock.set_local(2026, 9, 30, 21)
    post(a, "/laden/start", reading="0")
    clock.set_local(2026, 10, 1, 7)
    with app.app_context():
        sid = strom.connect(app).execute("SELECT id FROM sessions").fetchone()[0]
    r = post(a, f"/laden/{sid}/ende", reading="10")
    assert "CHF 2.00" in r.get_data(as_text=True)  # Preis vom Starttag


def test_tick_requires_key(app):
    c = app.test_client()
    assert c.post("/cron/tick").status_code == 403
    assert c.post("/cron/tick", headers={"X-Cron-Key": "falsch"}).status_code == 403


def test_tick_reminder_and_monthly_report_once(app, admin, clock):
    post(admin, "/admin/preis", valid_from="2026-01-01", price="0.25")
    a = login(app, add_user(app, admin, "Anna", "anna@example.com"))
    clock.set_local(2026, 12, 30, 20)
    post(a, "/laden/start", reading="10")
    cron = app.test_client()
    hdr = {"X-Cron-Key": "cron-k"}

    clock.set_local(2026, 12, 31, 16)
    assert cron.post("/cron/tick", headers=hdr).get_json()["reminders"] == 1
    assert cron.post("/cron/tick", headers=hdr).get_json()["reminders"] == 0

    with app.app_context():
        sid = strom.connect(app).execute("SELECT id FROM sessions").fetchone()[0]
    post(a, f"/laden/{sid}/ende", reading="30")

    clock.set_local(2027, 1, 1, 6)
    assert cron.post("/cron/tick", headers=hdr).get_json()["report"] is None  # vor 8 Uhr
    clock.set_local(2027, 1, 1, 9)
    before = len(outbox(app))
    assert cron.post("/cron/tick", headers=hdr).get_json()["report"] == "2026-12"
    mail = outbox(app)[-1].read_text()
    assert len(outbox(app)) == before + 1
    assert "Dezember 2026" in mail and "anna@example.com" in mail and "beat@example.com" in mail
    assert cron.post("/cron/tick", headers=hdr).get_json()["report"] is None  # nur einmal


def test_no_report_for_months_before_start(app, admin, clock):
    clock.set_local(2026, 12, 15, 10)  # App gestartet im Dezember
    r = app.test_client().post("/cron/tick", headers={"X-Cron-Key": "cron-k"}).get_json()
    assert r["report"] is None  # kein Bericht für November
    assert r["backup"] is None  # Dropbox nicht eingerichtet


def test_non_admin_cannot_admin(app, admin):
    a = login(app, add_user(app, admin, "Anna", "anna@example.com"))
    assert a.get("/admin").status_code == 403


def test_csrf_required(app, admin):
    assert admin.post("/admin/preis", data={"valid_from": "2026-01-01", "price": "0.2"}).status_code == 400


def test_manifest_points_to_personal_link(app, admin):
    with app.app_context():
        token = strom.connect(app).execute("SELECT token FROM users").fetchone()[0]
    assert f"/u/{token}" in admin.get("/manifest.webmanifest").get_json()["start_url"]


def test_dash_means_not_configured(tmp_path, clock):
    a = strom.create_app({"TESTING": True, "DATA_DIR": str(tmp_path), "CRON_KEY": "c",
                          "DROPBOX_APP_KEY": "-", "DROPBOX_APP_SECRET": "-",
                          "DROPBOX_REFRESH_TOKEN": "-", "NOW": clock})
    assert a.config["DROPBOX_APP_KEY"] == ""
    assert a.test_client().post("/cron/tick", headers={"X-Cron-Key": "c"}).get_json()["backup"] is None


def test_parse_reading():
    assert strom.services.parse_reading("12'345,6") == 12345.6
    with pytest.raises(ValueError):
        strom.services.parse_reading("abc")
