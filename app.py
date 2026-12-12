"""EventPass - Full Event Management System (Flask + SQLite)
Run:  pip install flask qrcode   then   python app.py
"""
import base64, csv, io, os, secrets, smtplib, sqlite3
from email.message import EmailMessage
from werkzeug.security import check_password_hash, generate_password_hash
from datetime import datetime, timedelta

import qrcode
import qrcode.image.svg
from flask import Flask, Response, abort, flash, g, redirect, render_template, request, session, url_for
from jinja2 import DictLoader

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-secret")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")
# Vercel only allows writing inside /tmp
DB = "/tmp/events.db" if os.environ.get("VERCEL") else "events.db"


# Accessibility options and eco points for each travel choice
ACCESS = ["Wheelchair access", "Sign language interpreter", "Reserved front seats", "Large print", "Quiet area"]
POINTS = {"Walk": 30, "Cycle": 30, "Bus": 20, "Carpool": 15, "Car": 0}
app.jinja_env.globals.update(ACCESS=ACCESS, POINTS=POINTS)


# ---------------- DATABASE ----------------
URL = os.environ.get("DATABASE_URL")


class Row(dict):
    """Lets a Postgres row work like row["name"] and row[0]."""
    def __getitem__(self, key):
        return list(self.values())[key] if isinstance(key, int) else super().__getitem__(key)


def row_maker(cursor):
    names = [c.name for c in cursor.description or []]
    return lambda values: Row(zip(names, values))


class Postgres:
    def __init__(self):
        import psycopg
        self.con = psycopg.connect(URL, autocommit=True, row_factory=row_maker, prepare_threshold=None)

    def execute(self, sql, args=()):
        sql = sql.replace("?", "%s").replace("INTEGER PRIMARY KEY", "SERIAL PRIMARY KEY").replace(" LIKE ", " ILIKE ")
        return self.con.execute(sql, args or None)

    def executescript(self, script):
        for part in script.split(";"):
            if part.strip():
                self.execute(part)

    def commit(self):
        pass  # autocommit is on

    def close(self):
        self.con.close()


def connect():
    if URL:
        return Postgres()
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(error):
    if "db" in g:
        g.db.close()


def init_db():
    con = connect()
    con.executescript("""
    CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, title TEXT, category TEXT,
        venue TEXT, start TEXT, end TEXT, seats INTEGER, description TEXT);
    CREATE TABLE IF NOT EXISTS regs(id INTEGER PRIMARY KEY, event_id INTEGER, name TEXT,
        email TEXT, phone TEXT, code TEXT UNIQUE, status TEXT, checked INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS organisers(name TEXT PRIMARY KEY, password TEXT);
    CREATE TABLE IF NOT EXISTS news(id INTEGER PRIMARY KEY, event_id INTEGER, message TEXT, posted TEXT);
    """)
    for table, column in [("events", "access"), ("regs", "travel"), ("regs", "needs"), ("events", "owner")]:
        try:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT DEFAULT ''")
        except Exception:
            pass  # column already exists
    if con.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0:
        day = datetime.now().replace(hour=10, minute=0) + timedelta(days=7)
        samples = [("AI Workshop", "Tech", "Lab 1", 0, 40), ("Coding Contest", "Tech", "Lab 2", 1, 2),
                   ("Cultural Night", "Cultural", "Auditorium", 24, 200)]
        for title, category, venue, later, seats in samples:
            start = day + timedelta(hours=later)
            con.execute("INSERT INTO events(title,category,venue,start,end,seats,description) VALUES(?,?,?,?,?,?,?)",
                        (title, category, venue, start.strftime("%Y-%m-%dT%H:%M"),
                         (start + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M"), seats,
                         "Join us for " + title + ". Open to all students."))
        con.execute("UPDATE events SET access='Wheelchair access,Quiet area'")
    con.commit()
    con.close()


def get_event(event_id):
    event = db().execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
    if not event:
        abort(404)
    return event


def count(event_id, status):
    return db().execute("SELECT COUNT(*) FROM regs WHERE event_id=? AND status=?",
                        (event_id, status)).fetchone()[0]


def promote(event_id):
    """Move people from the waitlist into free seats, oldest first."""
    free = get_event(event_id)["seats"] - count(event_id, "confirmed")
    if free > 0:
        db().execute("""UPDATE regs SET status='confirmed' WHERE id IN
            (SELECT id FROM regs WHERE event_id=? AND status='waitlist' ORDER BY id LIMIT ?)""",
                     (event_id, free))
        db().commit()


# ---------------- SECURITY ----------------
@app.before_request
def check_form_token():
    session.setdefault("token", secrets.token_hex(16))
    if request.method == "POST" and request.form.get("token") != session["token"]:
        abort(400)


def owns(event_id):
    org = session.get("org")  # empty means main admin
    return not org or get_event(event_id)["owner"] == org


@app.before_request
def protect_events():
    event_id = (request.view_args or {}).get("event_id")
    if request.path.startswith("/admin/") and session.get("admin") and event_id and not owns(event_id):
        abort(403)


def require_admin():
    if not session.get("admin"):
        abort(redirect(url_for("login")))


@app.template_filter("nice")
def nice(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M").strftime("%d %b %Y, %I:%M %p")


@app.template_filter("countdown")
def countdown(value):
    days = (datetime.strptime(value, "%Y-%m-%dT%H:%M").date() - datetime.now().date()).days
    return "today" if days == 0 else f"in {days} days" if days > 0 else "finished"


# ---------------- PARTICIPANT SIDE ----------------
@app.route("/")
def home():
    q = request.args.get("q", "").strip()
    events = db().execute("""SELECT * FROM events WHERE title LIKE ? OR category LIKE ?
                             ORDER BY start""", (f"%{q}%", f"%{q}%")).fetchall()
    left = {e["id"]: max(e["seats"] - count(e["id"], "confirmed"), 0) for e in events}
    saved = db().execute("SELECT COUNT(*) FROM regs WHERE status='confirmed'").fetchone()[0]
    return render_template("home.html", events=events, left=left, q=q, saved=saved)


@app.route("/event/<int:event_id>", methods=["GET", "POST"])
def event_page(event_id):
    event = get_event(event_id)
    if request.method == "POST":
        name = request.form["name"].strip()
        email = request.form["email"].strip().lower()
        phone = request.form["phone"].strip()
        mine = db().execute("""SELECT events.* FROM regs JOIN events ON events.id=regs.event_id
                               WHERE regs.email=?""", (email,)).fetchall()
        clash = [e for e in mine if e["id"] != event_id
                 and e["start"] < event["end"] and event["start"] < e["end"]]
        if not name or not email:
            flash("Enter your name and email.")
        elif any(e["id"] == event_id for e in mine):
            flash("This email is already registered for this event.")
        elif clash:
            flash(f"Time clash: you are already registered for {clash[0]['title']} at this time.")
        else:
            status = "confirmed" if count(event_id, "confirmed") < event["seats"] else "waitlist"
            code = secrets.token_hex(4).upper()
            db().execute("INSERT INTO regs(event_id,name,email,phone,code,status) VALUES(?,?,?,?,?,?)",
                         (event_id, name, email, phone, code, status))
            db().execute("UPDATE regs SET travel=?, needs=? WHERE code=?",
                         (request.form.get("travel", ""), ",".join(request.form.getlist("needs")), code))
            db().commit()
            session["codes"] = session.get("codes", []) + [code]
            return redirect(url_for("ticket", code=code))
    updates = db().execute("SELECT * FROM news WHERE event_id=? ORDER BY id DESC", (event_id,)).fetchall()
    left = max(event["seats"] - count(event_id, "confirmed"), 0)
    return render_template("event.html", e=event, left=left, updates=updates)


def find_reg(code):
    return db().execute("""SELECT regs.*, events.title, events.venue, events.start FROM regs
        JOIN events ON events.id=regs.event_id WHERE code=?""", (code.strip().upper(),)).fetchone()


@app.route("/ticket/<code>")
def ticket(code):
    reg = find_reg(code)
    if not reg:
        abort(404)
    image = qrcode.make(url_for("checkin", code=reg["code"], _external=True),
                        image_factory=qrcode.image.svg.SvgPathImage)
    buffer = io.BytesIO()
    image.save(buffer)
    qr = base64.b64encode(buffer.getvalue()).decode()
    updates = db().execute("SELECT * FROM news WHERE event_id=? ORDER BY id DESC",
                           (reg["event_id"],)).fetchall()
    return render_template("ticket.html", r=reg, qr=qr, updates=updates)


@app.route("/calendar/<code>")
def calendar(code):
    reg = find_reg(code)
    if not reg:
        abort(404)
    start = datetime.strptime(reg["start"], "%Y-%m-%dT%H:%M").strftime("%Y%m%dT%H%M00")
    clean = lambda text: " ".join(text.split()).replace(",", " ").replace(";", " ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//EventPass//EN", "BEGIN:VEVENT",
             "UID:" + reg["code"] + "@eventpass", "DTSTAMP:" + start, "DTSTART:" + start,
             "SUMMARY:" + clean(reg["title"]), "LOCATION:" + clean(reg["venue"]),
             "END:VEVENT", "END:VCALENDAR"]
    return Response("\r\n".join(lines), mimetype="text/calendar",
                    headers={"Content-Disposition": "attachment; filename=event.ics"})


@app.route("/certificate/<code>")
def certificate(code):
    reg = find_reg(code)
    if not reg or not reg["checked"]:
        abort(404)
    return render_template("certificate.html", r=reg)


@app.route("/my", methods=["GET", "POST"])
def my_tickets():
    if request.method == "POST":
        reg = find_reg(request.form["code"])
        if reg:
            return redirect(url_for("ticket", code=reg["code"]))
        flash("No ticket found with that code.")
    tickets = [r for r in map(find_reg, session.get("codes", [])) if r]
    points = sum(POINTS.get(t["travel"], 0) for t in tickets if t["checked"])
    level = "Tree" if points >= 60 else "Sapling" if points >= 20 else "Seed"
    return render_template("my.html", tickets=tickets, points=points, level=level)


@app.post("/cancel/<code>")
def cancel(code):
    reg = find_reg(code)
    if reg:
        db().execute("DELETE FROM regs WHERE id=?", (reg["id"],))
        db().commit()
        promote(reg["event_id"])
        flash("Registration cancelled.")
    return redirect(url_for("my_tickets"))


# ---------------- ORGANISER SIDE ----------------
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        name = request.form["username"].strip().lower()
        password = request.form["password"]
        user = db().execute("SELECT * FROM organisers WHERE name=?", (name,)).fetchone()
        ok = not name and password == ADMIN_PASSWORD
        if request.form.get("action") == "signup":
            if name and len(password) >= 6 and not user:
                db().execute("INSERT INTO organisers VALUES(?,?)", (name, generate_password_hash(password)))
                db().commit()
                ok = True
        elif user:
            ok = check_password_hash(user["password"], password)
        if ok:
            session["admin"], session["org"] = True, name
            return redirect(url_for("admin"))
        flash("Login failed. New accounts need an unused name and 6+ character password.")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.pop("admin", None)
    return redirect(url_for("home"))


@app.route("/admin")
def admin():
    require_admin()
    events = db().execute("SELECT * FROM events ORDER BY start").fetchall()
    events = [e for e in events if owns(e["id"])]
    stats = {}
    for e in events:
        present = db().execute("SELECT COUNT(*) FROM regs WHERE event_id=? AND checked=1", (e["id"],)).fetchone()[0]
        confirmed = count(e["id"], "confirmed")
        stats[e["id"]] = (confirmed, count(e["id"], "waitlist"), present,
                          min(100, confirmed * 100 // e["seats"]))
    needs = {}
    for e in events:
        rows = db().execute("SELECT needs FROM regs WHERE event_id=?", (e["id"],)).fetchall()
        picked = [n for r in rows for n in (r["needs"] or "").split(",") if n]
        needs[e["id"]] = {n: picked.count(n) for n in set(picked)}
    return render_template("admin.html", events=events, stats=stats, needs=needs)


@app.route("/admin/new", methods=["GET", "POST"])
@app.route("/admin/edit/<int:event_id>", methods=["GET", "POST"])
def edit_event(event_id=None):
    require_admin()
    event = get_event(event_id) if event_id else {}
    chosen = (request.form.getlist("access") if request.method == "POST"
              else (event["access"] or "").split(",") if event_id else [])
    if request.method == "POST":
        fields = ["title", "category", "venue", "start", "end", "seats", "description"]
        values = [request.form[f].strip() for f in fields]
        if not all(values) or not values[5].isdigit() or int(values[5]) < 1 or values[4] <= values[3]:
            flash("Fill every field. Seats must be 1 or more and the end must be after the start.")
            return render_template("form.html", e=request.form, chosen=chosen)
        if event_id:
            sets = ",".join(f + "=?" for f in fields)
            db().execute(f"UPDATE events SET {sets} WHERE id=?", values + [event_id])
            db().commit()
            promote(event_id)
        else:
            event_id = db().execute(f"INSERT INTO events({','.join(fields)}) VALUES(?,?,?,?,?,?,?) RETURNING id", values).fetchone()[0]
            db().execute("UPDATE events SET owner=? WHERE id=?", (session.get("org", ""), event_id))
        db().execute("UPDATE events SET access=? WHERE id=?", (",".join(chosen), event_id))
        db().commit()
        flash("Event saved and published.")
        return redirect(url_for("admin"))
    return render_template("form.html", e=event, chosen=chosen)


@app.post("/admin/delete/<int:event_id>")
def delete_event(event_id):
    require_admin()
    for table, column in [("regs", "event_id"), ("news", "event_id"), ("events", "id")]:
        db().execute(f"DELETE FROM {table} WHERE {column}=?", (event_id,))
    db().commit()
    return redirect(url_for("admin"))


@app.route("/admin/people/<int:event_id>", methods=["GET", "POST"])
def people(event_id):
    require_admin()
    event = get_event(event_id)
    if request.method == "POST":
        message = request.form["message"].strip()
        if message:
            db().execute("INSERT INTO news(event_id,message,posted) VALUES(?,?,?)",
                         (event_id, message, datetime.now().strftime("%d %b")))
            db().commit()
            flash("Update posted.")
    regs = db().execute("SELECT * FROM regs WHERE event_id=? ORDER BY id", (event_id,)).fetchall()
    return render_template("people.html", e=event, regs=regs)


@app.post("/admin/remove/<code>")
def remove(code):
    require_admin()
    reg = find_reg(code)
    if not reg:
        abort(404)
    if not owns(reg["event_id"]):
        abort(403)
    db().execute("DELETE FROM regs WHERE id=?", (reg["id"],))
    db().commit()
    promote(reg["event_id"])
    return redirect(url_for("people", event_id=reg["event_id"]))


@app.post("/admin/draw/<int:event_id>")
def lucky_draw(event_id):
    require_admin()
    winner = db().execute("SELECT name FROM regs WHERE event_id=? AND checked=1 ORDER BY RANDOM() LIMIT 1",
                          (event_id,)).fetchone()
    flash(f"\U0001F389 Lucky winner: {winner['name']}" if winner else "Check in at least one person first.")
    return redirect(url_for("admin"))


@app.post("/admin/remind/<int:event_id>")
def remind(event_id):
    require_admin()
    sender, key = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    if not sender or not key:
        flash("Email is not set up. Add SMTP_USER and SMTP_PASSWORD.")
        return redirect(url_for("admin"))
    event = get_event(event_id)
    people = db().execute("SELECT name, email FROM regs WHERE event_id=? AND status='confirmed'", (event_id,)).fetchall()
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=8) as server:
            server.login(sender, key)
            for person in people:
                mail = EmailMessage()
                mail["From"], mail["To"] = sender, person["email"]
                mail["Subject"] = "Reminder: " + " ".join(event["title"].split())
                mail.set_content(f"Hello {person['name']},\n{event['title']} is on {nice(event['start'])} at {event['venue']}.")
                server.send_message(mail)
        flash(f"Reminder sent to {len(people)} people.")
    except Exception:
        flash("Could not send email. Check the Gmail app password.")
    return redirect(url_for("admin"))


@app.route("/admin/csv/<int:event_id>")
def export_csv(event_id):
    require_admin()
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Name", "Email", "Phone", "Code", "Status", "Present"])
    for r in db().execute("SELECT * FROM regs WHERE event_id=?", (event_id,)):
        row = [r["name"], r["email"], r["phone"], r["code"], r["status"], "Yes" if r["checked"] else "No"]
        # stop Excel from running typed text as a formula
        writer.writerow(["'" + v if v.startswith(("=", "+", "-", "@")) else v for v in row])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=participants.csv"})


@app.route("/checkin", methods=["GET", "POST"])
@app.route("/checkin/<code>", methods=["GET", "POST"])
def checkin(code=""):
    require_admin()
    if request.method == "POST":
        reg = find_reg(request.form["code"])
        if not reg:
            flash("Invalid ticket.")
        elif not owns(reg["event_id"]):
            flash("This ticket belongs to another organiser.")
        elif reg["status"] != "confirmed":
            flash(f"{reg['name']} is on the waitlist. Entry not allowed.")
        elif reg["checked"]:
            flash(f"{reg['name']} has already checked in.")
        else:
            db().execute("UPDATE regs SET checked=1 WHERE id=?", (reg["id"],))
            db().commit()
            flash(f"Welcome {reg['name']}! Checked in for {reg['title']}.")
        return redirect(url_for("checkin"))
    return render_template("checkin.html", code=code)


HINDI = {"Events": "कार्यक्रम", "My tickets": "मेरे टिकट", "Organiser login": "आयोजक लॉगिन",
         "Find your next event": "अपना अगला कार्यक्रम खोजें", "View and register": "देखें और पंजीकरण करें",
         "Go paperless. Every ticket is digital.": "कागज़ छोड़ें। हर टिकट डिजिटल है।",
         "Register": "पंजीकरण करें", "Cancel registration": "पंजीकरण रद्द करें"}
app.jinja_env.globals["t"] = lambda text: HINDI.get(text, text) if session.get("hindi") else text


@app.route("/language")
def language():
    session["hindi"] = not session.get("hindi")
    return redirect(url_for("home"))


# ---------------- PAGES (HTML) ----------------
TOKEN = '<input type="hidden" name="token" value="{{ session.token }}">'
PAGES = {
"base.html": """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>EventPass</title>
<style>
:root{--bg:#07170f;--card:#0f2a1d;--ink:#eafff0;--main:#14784a;--leaf:#a6ff4d;--soft:#17402b}
body.contrast{--bg:#000;--card:#000;--ink:#fff;--main:#005a2b;--leaf:#ffe600;--soft:#222}
*{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--ink);font:1rem/1.6 system-ui,sans-serif}
html.big{font-size:125%}
nav{background:var(--main);padding:14px 5%;display:flex;gap:18px;flex-wrap:wrap;align-items:center}
nav a{color:#fff;text-decoration:none} nav a:first-child{font-weight:800;font-size:1.3rem;margin-right:auto}
nav button{border:1px solid #fff;margin:0;padding:4px 10px}
main{max-width:880px;margin:auto;padding:20px}
.hero{background:var(--main);color:#fff;border-radius:40px 8px;padding:32px;margin-bottom:20px}
.hero h1{margin:0;font-size:2.2rem;line-height:1.2} .hero b{color:var(--leaf);font-size:1.6rem}
.card{background:var(--card);border:1px solid var(--leaf);border-left:8px solid var(--leaf);border-radius:28px 8px;padding:20px;margin:16px 0;overflow-x:auto}
input,textarea,select{width:100%;padding:11px;margin:5px 0;border:1px solid #6b8f76;border-radius:10px;font:inherit;background:var(--card);color:var(--ink)}
button,.btn{background:var(--main);color:#fff;border:0;border-radius:20px;padding:9px 18px;font:inherit;cursor:pointer;text-decoration:none;display:inline-block;margin:4px 0}
:focus-visible{outline:3px solid #ff9800;outline-offset:2px}
a{color:inherit} img{max-width:100%;background:#fff;border-radius:8px}
table{width:100%;border-collapse:collapse} td,th{padding:8px;border-bottom:1px solid var(--soft);text-align:left}
.flash{background:var(--soft);border-radius:12px;padding:12px} form.inline{display:inline}
.bar{background:var(--soft);border-radius:9px} .bar div{background:var(--leaf);height:12px;border-radius:9px}
.hero{background:linear-gradient(120deg,#0b6b45,#0a5566,#3b2a78);box-shadow:0 0 40px #a6ff4d33}
.card{box-shadow:0 8px 30px #0006;transition:transform .2s} .card:hover{transform:translateY(-3px)}
.btn:hover,button:hover{box-shadow:0 0 14px var(--leaf)}
@media(prefers-reduced-motion:reduce){.card{transition:none}.card:hover{transform:none}}
@media print{body{--bg:#fff;--card:#fff;--ink:#000} .card{box-shadow:none}}
</style></head><body>
<nav><a href="/">🌿 EventPass</a>{% if session.admin %}<a href="/admin">Dashboard</a><a href="/admin/new">Create event</a>
<a href="/checkin">Check-in</a><a href="/">View site</a>
{% else %}<a href="/">{{ t('Events') }}</a><a href="/my">{{ t('My tickets') }}</a><a href="/login">{{ t('Organiser login') }}</a>{% endif %}
<a href="/language">हिन्दी / English</a>
<button type="button" onclick="document.documentElement.classList.toggle('big')">Text size</button>
<button type="button" onclick="document.body.classList.toggle('contrast')">Contrast</button></nav>
<main>{% for m in get_flashed_messages() %}<p class="flash">{{ m }}</p>{% endfor %}
{% block body %}{% endblock %}</main></body></html>""",

"home.html": """{% extends "base.html" %}{% block body %}<div class="hero"><h1>{{ t('Go paperless. Every ticket is digital.') }}</h1>
<p><b>{{ saved }}</b> paper tickets saved so far</p>
<a class="btn" href="#events">I am a participant</a> <a class="btn" href="/admin">I am an organiser</a></div><h2 id="events">{{ t('Find your next event') }}</h2>
<form><input name="q" value="{{ q }}" placeholder="Search by name or category, then press Enter"></form>
{% for e in events %}<div class="card"><h2>{{ e.title }}</h2>
<p>{{ e.category }} at {{ e.venue }}<br>{{ e.start|nice }} ({{ e.start|countdown }})<br>
<b>{{ left[e.id] ~ ' seats left' if left[e.id] else 'Full, waitlist open' }}</b></p>
<a class="btn" href="/event/{{ e.id }}">{{ t('View and register') }}</a></div>
{% else %}<p>No events found.</p>{% endfor %}{% endblock %}""",

"event.html": """{% extends "base.html" %}{% block body %}<h1>{{ e.title }}</h1>
<p>{{ e.venue }}<br>{{ e.start|nice }} to {{ e.end|nice }}</p><p>{{ e.description }}</p>
<a class="btn" href="https://wa.me/?text={{ (e.title ~ ' ' ~ request.url)|urlencode }}">Share on WhatsApp</a>
{% for u in updates %}<p class="flash">{{ u.posted }}: {{ u.message }}</p>{% endfor %}
<div class="card"><h3>Access Match</h3>{% for a in ACCESS %}<div>{{ a }}: <b>{{ 'Available' if a in (e.access or '') else 'Not available' }}</b></div>{% endfor %}</div>
<div class="card"><h3>{{ 'Register (' ~ left ~ ' seats left)' if left else 'Join the waitlist' }}</h3>
<form method="post">""" + TOKEN + """<input name="name" placeholder="Full name" required>
<input name="email" type="email" placeholder="Email" required><input name="phone" placeholder="Phone">
<p><label>How will you travel?<br><select name="travel">{% for t, p in POINTS.items() %}<option value="{{ t }}">{{ t }} (+{{ p }} eco points)</option>{% endfor %}</select></label></p>
<p><b>Do you need any of these? (optional)</b><br>{% for a in ACCESS %}<label><input type="checkbox" name="needs" value="{{ a }}" style="width:auto"> {{ a }}</label><br>{% endfor %}</p>
<button>{{ t('Register') }}</button></form></div>{% endblock %}""",

"ticket.html": """{% extends "base.html" %}{% block body %}<div class="card">
<h1>{{ r.title }}</h1><p>{{ r.name }}<br>{{ r.venue }}, {{ r.start|nice }}</p>
<h3>Status: {{ r.status|title }}{% if r.checked %}, checked in{% endif %}</h3>
{% if r.status == 'confirmed' %}<img width="200" alt="Ticket QR code" src="data:image/svg+xml;base64,{{ qr }}">{% endif %}
<p>Ticket code: <b>{{ r.code }}</b> (save this)</p>
<p>Travel: {{ r.travel or 'Not given' }}. Eco points: <b>{{ POINTS.get(r.travel, 0) }}</b></p>
<a class="btn" href="/calendar/{{ r.code }}">Add to calendar</a>
{% if r.checked %}<a class="btn" href="/certificate/{{ r.code }}">Get certificate</a>{% endif %}
<form method="post" action="/cancel/{{ r.code }}">""" + TOKEN + """<button>{{ t('Cancel registration') }}</button></form></div>
{% for u in updates %}<p class="flash">{{ u.posted }}: {{ u.message }}</p>{% endfor %}{% endblock %}""",

"my.html": """{% extends "base.html" %}{% block body %}<h1>My tickets</h1>
<div class="hero"><h2>Eco passport: {{ {'Seed':'🌰','Sapling':'🌱','Tree':'🌳'}[level] }} {{ level }}</h2>
<p>{{ points }} eco points from events you attended. Sapling at 20, Tree at 60.</p></div>
{% for t in tickets %}<div class="card"><a href="/ticket/{{ t.code }}">{{ t.title }}</a>: {{ t.status }}</div>
{% else %}<p>No tickets in this browser yet.</p>{% endfor %}
<form method="post">""" + TOKEN + """<input name="code" placeholder="Enter ticket code" required>
<button>Find ticket</button></form>{% endblock %}""",

"login.html": """{% extends "base.html" %}{% block body %}<h1>Organiser login</h1>
<form method="post">""" + TOKEN + """<input name="username" placeholder="Organiser name (leave empty for main admin)">
<input type="password" name="password" placeholder="Password" required>
<button>Log in</button> <button name="action" value="signup">Create account</button></form>{% endblock %}""",

"admin.html": """{% extends "base.html" %}{% block body %}<h1>Organiser dashboard</h1>
<div class="card"><b>{{ events|length }}</b> events. <b>{{ stats.values()|sum(attribute='0') }}</b> confirmed.
<b>{{ stats.values()|sum(attribute='1') }}</b> waiting. <b>{{ stats.values()|sum(attribute='2') }}</b> attended.</div>
<a class="btn" href="/admin/new">Create event</a>
<form class="inline" method="post" action="/logout">""" + TOKEN + """<button>Log out</button></form>
{% for e in events %}{% set s = stats[e.id] %}<div class="card"><h3>{{ e.title }}</h3>
<p>Confirmed {{ s[0] }} of {{ e.seats }}. Waitlist {{ s[1] }}. Present {{ s[2] }}.</p>
<div class="bar"><div style="width:{{ s[3] }}%"></div></div>
{% for n, total in needs[e.id].items() %}<p>{{ n }}: {{ total }} requested{% if n not in (e.access or '') %} <b>(not arranged yet)</b>{% endif %}</p>{% endfor %}
<a class="btn" href="/admin/people/{{ e.id }}">Participants and updates</a>
<a class="btn" href="/admin/edit/{{ e.id }}">Edit</a>
<form class="inline" method="post" action="/admin/draw/{{ e.id }}">""" + TOKEN + """<button>Lucky draw</button></form>
<form class="inline" method="post" action="/admin/remind/{{ e.id }}">""" + TOKEN + """<button>Email reminder</button></form>
<form class="inline" method="post" action="/admin/delete/{{ e.id }}">""" + TOKEN + """<label>
<input type="checkbox" required style="width:auto"> confirm</label> <button>Delete</button></form></div>{% endfor %}{% endblock %}""",

"form.html": """{% extends "base.html" %}{% block body %}<h1>Event details</h1><form method="post">""" + TOKEN + """
<input name="title" placeholder="Title" value="{{ e.title }}" required>
<input name="category" placeholder="Category" value="{{ e.category }}" required>
<input name="venue" placeholder="Venue" value="{{ e.venue }}" required>
<label>Starts<input type="datetime-local" name="start" value="{{ e.start }}" required></label>
<label>Ends<input type="datetime-local" name="end" value="{{ e.end }}" required></label>
<input type="number" min="1" name="seats" placeholder="Total seats" value="{{ e.seats }}" required>
<textarea name="description" placeholder="Description" required>{{ e.description }}</textarea>
<p><b>Accessibility offered</b><br>{% for a in ACCESS %}<label><input type="checkbox" name="access" value="{{ a }}" style="width:auto" {% if a in chosen %}checked{% endif %}> {{ a }}</label><br>{% endfor %}</p>
<button>Publish event</button></form>{% endblock %}""",

"people.html": """{% extends "base.html" %}{% block body %}<h1>{{ e.title }}</h1>
<form method="post">""" + TOKEN + """<input name="message" placeholder="Write an update for participants" required>
<button>Post update</button></form><a class="btn" href="/admin/csv/{{ e.id }}">Download CSV</a>
<div class="card"><table><tr><th>Name</th><th>Email</th><th>Code</th><th>Status</th><th></th></tr>
{% for r in regs %}<tr><td>{{ r.name }}<br>{{ r.phone }}</td><td>{{ r.email }}</td><td>{{ r.code }}</td>
<td>{{ 'present' if r.checked else r.status }}</td><td><form method="post" action="/admin/remove/{{ r.code }}">""" + TOKEN + """
<button>Remove</button></form></td></tr>{% endfor %}</table></div>{% endblock %}""",

"certificate.html": """{% extends "base.html" %}{% block body %}
<style>@media print{nav,button{display:none}}</style>
<div class="card" style="text-align:center;padding:50px"><h1>Certificate of participation</h1>
<p>This is to certify that</p><h2>{{ r.name }}</h2><p>attended <b>{{ r.title }}</b><br>
on {{ r.start|nice }} at {{ r.venue }}</p><p>Certificate ID: {{ r.code }}</p></div>
<button onclick="window.print()">Print or save as PDF</button>{% endblock %}""",

"checkin.html": """{% extends "base.html" %}{% block body %}<h1>Gate check-in</h1>
<form method="post" action="/checkin">""" + TOKEN + """<input name="code" value="{{ code }}" placeholder="Ticket code" required autofocus>
<button>Check in</button></form>{% endblock %}""",
}
app.jinja_loader = DictLoader(PAGES)

init_db()

if __name__ == "__main__":
    app.run(debug=True)