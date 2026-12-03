"""
Guided cleaner report (v2): damage → inventory → photos, auto-saved as it goes.

Lives beside the original report flow (served at /report) and shares its
Airtable base and Cloudinary account. A report is a Cleaning Reports row with
Status "Incomplete" until the cleaner sends it; every checklist photo is its
own Report Photos row, stamped with the time it was taken and checked by
Claude vision in the background.
"""
import json
import math
import os
import secrets
import threading
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

import cloudinary.uploader
import requests
from cloudinary.utils import cloudinary_url
from flask import Blueprint, abort, jsonify, request, send_from_directory
from pyairtable import Api

bp = Blueprint("report_v2", __name__)

BASEDIR = os.path.dirname(os.path.abspath(__file__))
_ET = ZoneInfo("America/New_York")
AI_MODEL = "claude-haiku-4-5-20251001"
# Farther than this from the property's address, the app asks the cleaner to confirm.
LOCATION_WARN_MILES = 0.5

_api = None
_cache = {}


def _table(name):
    global _api
    if _api is None:
        _api = Api(os.getenv("AIRTABLE_API_KEY"))
    return _api.table(os.getenv("AIRTABLE_BASE_ID"), name)


def _cached(key, seconds, load):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < seconds:
        return hit[1]
    value = load()
    _cache[key] = (time.time(), value)
    return value


def _today():
    return datetime.now(_ET).date()


def _now_iso():
    return datetime.now(_ET).isoformat(timespec="seconds")


def _q(value):
    """Quote a value for an Airtable formula string."""
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


# ---------------------------------------------------------------------------
# Who is asking
# ---------------------------------------------------------------------------

def _cleaner(pin):
    pin = str(pin or "").strip()
    if not pin or not pin.isdigit():
        abort(401)

    def load():
        rows = _table("Cleaners").all(formula=f"{{PIN}}={_q(pin)}")
        return rows[0] if rows else None

    rec = _cached(f"pin:{pin}", 600, load)
    if not rec:
        abort(401)
    return rec


def _properties():
    def load():
        out = {}
        for r in _table("Properties").all():
            f = r["fields"]
            if not f.get("Name") or str(f.get("Active ") or "").lower() == "inactive":
                continue
            out[r["id"]] = {
                "id": r["id"],
                "name": f["Name"].strip().rstrip(","),
                "address": (f.get("Address") or f["Name"]).strip(),
                "checkout": f.get("Default Checkout Time") or "",
                "checkin": f.get("Default Checkin Time") or "",
                "bedrooms": f.get("Bedrooms"),
                "bathrooms": f.get("Bathrooms"),
                "half_baths": f.get("Half Baths") or 0,
                "managers": f.get("Property Managers") or [],
            }
        return out
    return _cached("properties", 300, load)


def _geocode(address):
    """Best-effort lat/lng for an address (OpenStreetMap). None when unknown."""
    def load():
        try:
            r = requests.get(
                "https://nominatim.openstreetmap.org/search",
                params={"q": address, "format": "json", "limit": 1, "countrycodes": "us"},
                headers={"User-Agent": "ParadiseShineCleanerApp/1.0 (hello@paradiseshinecleaning.com)"},
                timeout=8,
            )
            hits = r.json()
            if hits:
                return [float(hits[0]["lat"]), float(hits[0]["lon"])]
        except Exception as e:
            print(f"[v2] geocode failed for {address!r}: {e}")
        return None
    return _cached(f"geo:{address}", 7 * 86400, load)


# ---------------------------------------------------------------------------
# Checklists
# ---------------------------------------------------------------------------

def _checklist_rows():
    return _cached("checklist", 120, lambda: _table("Checklist Items").all(formula="{Active}"))


def _photo_slots(prop):
    """Every photo the cleaner must take at this property, in order.
    'Each bedroom' / 'Each bathroom' items repeat once per room."""
    rows = [
        r for r in _checklist_rows()
        if r["fields"].get("Type") == "Photo"
        and (not r["fields"].get("Property") or prop["id"] in r["fields"]["Property"])
    ]
    rows.sort(key=lambda r: r["fields"].get("Order") or 0)
    # Consecutive items that repeat per room are done room by room:
    # Bedroom 1 (front, side, under), then Bedroom 2, and so on.
    groups = []
    for r in rows:
        repeat = r["fields"].get("Repeats") or "Once"
        if groups and repeat != "Once" and groups[-1][0] == repeat:
            groups[-1][1].append(r)
        else:
            groups.append((repeat, [r]))
    slots = []
    for repeat, group in groups:
        count, room_en, room_es = 1, "", ""
        # Properties without a bed/bath count yet get one room's worth of photos.
        if repeat == "Each bedroom":
            count, room_en, room_es = int(prop["bedrooms"] or 1), "Bedroom", "Cuarto"
        elif repeat == "Each bathroom":
            count, room_en, room_es = int(prop["bathrooms"] or 1), "Bathroom", "Baño"
        for n in range(1, count + 1):
            for r in group:
                slots.append(_slot(r, n, room_en, room_es))
        if repeat == "Each bathroom":  # half baths: toilet and sink, no shower
            for n in range(1, int(prop["half_baths"]) + 1):
                for r in group:
                    if "shower" not in (r["fields"].get("Item") or "").lower():
                        slots.append(_slot(r, n, "Half bath", "Medio baño"))
    return slots


def _slot(r, n, room_en, room_es):
    f = r["fields"]
    prefix_en = f"{room_en} {n} · " if room_en else ""
    prefix_es = f"{room_es} {n} · " if room_es else ""
    return {
        "slot": f"{r['id']}:{n}",
        "label": prefix_en + f.get("Item", ""),
        "label_es": prefix_es + (f.get("Spanish") or f.get("Item", "")),
        "section": f.get("Section") or "",
        "ai": f.get("AI Check") or f.get("Item", ""),
        "optional": bool(f.get("Optional")),
    }


def _inventory_items(prop):
    rows = [
        r for r in _checklist_rows()
        if r["fields"].get("Type") == "Inventory" and prop["id"] in (r["fields"].get("Property") or [])
    ]
    rows.sort(key=lambda r: r["fields"].get("Order") or 0)
    return [{
        "id": r["id"],
        "name": r["fields"].get("Item", ""),
        "name_es": r["fields"].get("Spanish") or r["fields"].get("Item", ""),
        "section": r["fields"].get("Section") or "",
        "par": r["fields"].get("Par") or "",
    } for r in rows]




# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

def _todays_reports(cleaner_name):
    day = _today().isoformat()
    return _table("Cleaning Reports").all(formula=(
        f"AND(DATETIME_FORMAT({{Report Date}},'YYYY-MM-DD')='{day}', {{Cleaner Name}}={_q(cleaner_name)})"
    ))


def _own_report(pin, report_id):
    cleaner = _cleaner(pin)
    rec = _table("Cleaning Reports").get(report_id)
    if rec["fields"].get("Cleaner Name") != cleaner["fields"].get("Name"):
        abort(403)
    return cleaner, rec


def _report_photos(report_id):
    return _table("Report Photos").all(formula=f"{{Report ID}}={_q(report_id)}")


def _state(rec):
    f = rec["fields"]
    prop = _properties().get((f.get("Property Link") or [None])[0])
    photos = _report_photos(rec["id"])
    by_slot, damage = {}, []
    for p in photos:
        pf = p["fields"]
        item = {"id": p["id"], "url": pf.get("Photo URL", ""), "ai": pf.get("AI Result", ""),
                "note": pf.get("AI Note", ""), "taken": pf.get("Taken At", "")}
        if pf.get("Kind") == "Damage":
            damage.append(item)
        elif pf.get("Slot"):
            by_slot[pf["Slot"]] = item
    damage_notes = f.get("Damage Notes", "")
    return {
        "report_id": rec["id"],
        "status": f.get("Status", "Incomplete"),
        "step": f.get("Step", "Damage"),
        "damage": "none" if damage_notes == "No damage" else ("rep" if damage_notes or damage else ""),
        "damage_note": "" if damage_notes == "No damage" else damage_notes,
        "damage_photos": damage,
        "inventory": json.loads(f.get("Inventory") or "{}"),
        "property": {"id": prop["id"], "name": prop["name"]} if prop else None,
        "items": _inventory_items(prop) if prop else [],
        "slots": [dict(s, photo=by_slot.get(s["slot"])) for s in (_photo_slots(prop) if prop else [])],
        "saved": f.get("Last Saved At", ""),
    }


# ---------------------------------------------------------------------------
# Photos and the AI check
# ---------------------------------------------------------------------------

def _stamped_url(public_id, taken, prop_name):
    stamp = f"{taken.strftime('%m/%d/%Y  %I:%M %p ET')}  |  {prop_name[:35].replace(',', '')}"
    url, _ = cloudinary_url(public_id, format="jpg", secure=True, transformation=[
        {"width": 1600, "crop": "limit"},
        {"overlay": {"font_family": "Arial", "font_size": 30, "font_weight": "bold", "text": stamp},
         "background": "rgb:000000bb", "color": "white", "gravity": "south", "width": 1.0,
         "crop": "fit", "y": 8},
    ])
    return url


def _ai_check(photo_id, image_url, label, criteria):
    """Ask Claude whether the photo shows the checklist item. Writes Pass/Retake."""
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        _table("Report Photos").update(photo_id, {"AI Result": "Not checked", "AI Note": "AI check is off"})
        return
    prompt = (
        "You check photos a house cleaner takes at an Airbnb after cleaning.\n"
        f"The photo is supposed to show: {label}.\n"
        f"What it must show: {criteria}.\n"
        "Fail it only if it clearly shows the wrong thing, is too dark or blurry to tell, "
        "or clearly shows the area dirty or not done (for example a closed oven door when the "
        "inside was asked for, or food left in the fridge). When in doubt, pass it.\n"
        'Reply with JSON only: {"pass": true or false, "note": "max 12 words, written for the cleaner"}'
    )
    result, note = "Not checked", ""
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": AI_MODEL, "max_tokens": 120, "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "url", "url": image_url}},
                {"type": "text", "text": prompt},
            ]}]},
            timeout=45,
        )
        r.raise_for_status()
        text = "".join(b.get("text", "") for b in r.json().get("content", []))
        verdict = json.loads(text[text.find("{"): text.rfind("}") + 1])
        result = "Pass" if verdict.get("pass") else "Retake"
        note = str(verdict.get("note", ""))[:120]
    except Exception as e:
        print(f"[v2] AI check failed for {photo_id}: {e}")
        note = "AI check unavailable"
    _table("Report Photos").update(photo_id, {"AI Result": result, "AI Note": note})


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@bp.route("/report")
def report_page():
    return send_from_directory(BASEDIR, "report.html")


@bp.route("/v2/api/login", methods=["POST"])
def login():
    data = request.get_json() or {}
    cleaner = _cleaner(data.get("pin"))
    name = cleaner["fields"].get("Name", "")
    mine = set(cleaner["fields"].get("Properties") or [])
    props = _properties()
    day = _today().isoformat()
    tasks = _table("Cleaning Tasks").all(formula=(
        f"AND(DATETIME_FORMAT({{Cleaning Date}},'YYYY-MM-DD')='{day}', {{Status}}='Scheduled')"
    ))
    reports = {(r["fields"].get("Property Link") or [None])[0]: r for r in _todays_reports(name)}
    jobs, seen = [], set()
    for t in tasks:
        pid = (t["fields"].get("Property") or [None])[0]
        if pid not in mine or pid not in props or pid in seen:
            continue
        seen.add(pid)
        jobs.append((pid, t["fields"]))
    for pid in reports:  # anything she already started today, even if not on the schedule
        if pid and pid in props and pid not in seen:
            seen.add(pid)
            jobs.append((pid, {}))
    out = []
    for pid, tf in jobs:
        p, rep = props[pid], reports.get(pid)
        out.append({
            "pid": pid, "name": p["name"], "address": p["address"],
            "checkout": tf.get("Cleaning Start Time") or p["checkout"],
            "same_day": bool(tf.get("Is Same Day Turnover?")),
            "next_checkin": tf.get("Next Check In Date") or "",
            "status": rep["fields"].get("Status", "Incomplete") if rep else "",
            "step": rep["fields"].get("Step", "") if rep else "",
        })
    out.sort(key=lambda j: j["checkout"] or "99")
    return jsonify({"name": name, "jobs": out})


@bp.route("/v2/api/search")
def search():
    _cleaner(request.args.get("pin"))
    q = (request.args.get("q") or "").strip().lower()
    hits = [p for p in _properties().values() if q and q in p["name"].lower()]
    return jsonify({"results": [{"pid": p["id"], "name": p["name"], "address": p["address"]} for p in hits[:10]]})


@bp.route("/v2/api/where")
def where():
    _cleaner(request.args.get("pin"))
    p = _properties().get(request.args.get("pid"))
    if not p:
        abort(404)
    return jsonify({"latlng": _geocode(p["address"]), "warn_miles": LOCATION_WARN_MILES})


@bp.route("/v2/api/open", methods=["POST"])
def open_report():
    data = request.get_json() or {}
    cleaner = _cleaner(data.get("pin"))
    name = cleaner["fields"].get("Name", "")
    prop = _properties().get(data.get("pid"))
    if not prop:
        abort(404)
    for r in _todays_reports(name):
        if prop["id"] in (r["fields"].get("Property Link") or []):
            return jsonify(_state(r))
    rec = _table("Cleaning Reports").create({
        "Property": prop["name"], "Property Link": [prop["id"]], "Cleaner Name": name,
        "Status": "Incomplete", "Step": "Damage", "Report Date": _today().isoformat(),
        "Last Saved At": _now_iso(), "Share Token": secrets.token_urlsafe(12),
    })
    return jsonify(_state(rec))


@bp.route("/v2/api/save", methods=["POST"])
def save():
    data = request.get_json() or {}
    _, rec = _own_report(data.get("pin"), data.get("report_id"))
    if rec["fields"].get("Status") == "Sent":
        return jsonify({"error": "This report was already sent"}), 409
    fields = {"Last Saved At": _now_iso()}
    if data.get("step") in ("Damage", "Inventory", "Photos", "Review"):
        fields["Step"] = data["step"]
    if "damage" in data:
        fields["Damage Notes"] = "No damage" if data["damage"] == "none" else (data.get("damage_note") or "")[:1000]
    if "inventory" in data:
        fields["Inventory"] = json.dumps({k: v for k, v in data["inventory"].items() if v in ("low", "out")})
    _table("Cleaning Reports").update(rec["id"], fields)
    return jsonify({"saved": fields["Last Saved At"]})


@bp.route("/v2/api/photo", methods=["POST"])
def upload_photo():
    form = request.form
    _, rec = _own_report(form.get("pin"), form.get("report_id"))
    if rec["fields"].get("Status") == "Sent":
        return jsonify({"error": "This report was already sent"}), 409
    file = request.files.get("photo")
    if not file:
        return jsonify({"error": "No photo"}), 400
    kind = "Damage" if form.get("kind") == "Damage" else "Checklist"
    slot, label = form.get("slot", ""), form.get("label", "")
    try:
        taken = datetime.fromisoformat(form["taken_at"].replace("Z", "+00:00")).astimezone(_ET)
    except Exception:
        taken = datetime.now(_ET)
    prop_name = rec["fields"].get("Property", "")
    folder = f"psc/{prop_name.replace(' ', '_').replace('/', '_').replace(',', '')}/{taken:%Y-%m-%d}"
    public_id = f"{folder}/{rec['id']}_{(slot or 'damage').replace(':', '_')}_{taken:%H%M%S}"
    up = cloudinary.uploader.upload(file, public_id=public_id, resource_type="image", format="jpg", overwrite=True)
    stamped = _stamped_url(up["public_id"], taken, prop_name)

    tbl = _table("Report Photos")
    if kind == "Checklist" and slot:  # a retake replaces the earlier photo for this slot
        for old in tbl.all(formula=f"AND({{Report ID}}={_q(rec['id'])}, {{Slot}}={_q(slot)})"):
            tbl.delete(old["id"])
    has_ai = kind == "Checklist" and bool(os.getenv("ANTHROPIC_API_KEY"))
    row = tbl.create({
        "Item": label or ("Damage" if kind == "Damage" else slot), "Report": [rec["id"]], "Report ID": rec["id"],
        "Property": rec["fields"].get("Property Link") or [], "Kind": kind, "Slot": slot,
        "Order": int(form.get("order") or 0), "Photo": [{"url": stamped}], "Photo URL": stamped,
        "Taken At": taken.isoformat(timespec="seconds"),
        "Cleaner": rec["fields"].get("Cleaner Name", ""),
        "AI Result": "Pending" if has_ai else "Not checked",
    })
    _table("Cleaning Reports").update(rec["id"], {"Last Saved At": _now_iso()})
    if kind == "Checklist":
        small, _ = cloudinary_url(up["public_id"], format="jpg", secure=True, width=1024, crop="limit")
        threading.Thread(target=_ai_check, args=(row["id"], small, label, form.get("ai") or label), daemon=True).start()
    return jsonify({"id": row["id"], "url": stamped, "ai": row["fields"].get("AI Result")})


@bp.route("/v2/api/skip", methods=["POST"])
def skip_slot():
    """An optional item the property doesn't have (no grill, no pool)."""
    data = request.get_json() or {}
    _, rec = _own_report(data.get("pin"), data.get("report_id"))
    tbl = _table("Report Photos")
    for old in tbl.all(formula=f"AND({{Report ID}}={_q(rec['id'])}, {{Slot}}={_q(data['slot'])})"):
        tbl.delete(old["id"])
    row = tbl.create({
        "Item": data.get("label", ""), "Report": [rec["id"]], "Report ID": rec["id"],
        "Property": rec["fields"].get("Property Link") or [], "Kind": "Checklist", "Slot": data["slot"],
        "Taken At": _now_iso(), "Cleaner": rec["fields"].get("Cleaner Name", ""),
        "AI Result": "Not checked", "AI Note": "Not at this property",
    })
    return jsonify({"id": row["id"]})


@bp.route("/v2/api/state")
def state():
    _, rec = _own_report(request.args.get("pin"), request.args.get("report_id"))
    return jsonify(_state(rec))


@bp.route("/v2/api/send", methods=["POST"])
def send():
    data = request.get_json() or {}
    _, rec = _own_report(data.get("pin"), data.get("report_id"))
    if rec["fields"].get("Status") == "Sent":
        return jsonify({"ok": True})
    st = _state(rec)
    missing = [s["label"] for s in st["slots"] if not s["photo"]]
    retake = [s["label"] for s in st["slots"] if s["photo"] and s["photo"]["ai"] == "Retake"]
    pending = [s["label"] for s in st["slots"] if s["photo"] and s["photo"]["ai"] == "Pending"]
    if not st["damage"] or missing or retake or pending:
        return jsonify({"error": "Report not finished", "missing": missing, "retake": retake, "pending": pending}), 409

    names = {i["id"]: i["name"] for i in st["items"]}
    flagged = {names.get(k, k): ("running_low" if v == "low" else "completely_out") for k, v in st["inventory"].items()}
    flagged_text = "\n".join(f"{n}: {'Running Low' if s == 'running_low' else 'Completely Out'}" for n, s in flagged.items())
    urls = [s["photo"]["url"] for s in st["slots"] if s["photo"] and s["photo"]["url"]]
    urls += [d["url"] for d in st["damage_photos"] if d["url"]]
    now = datetime.now(_ET)
    fields = {
        "Status": "Sent", "Step": "Review", "Sent At": now.isoformat(timespec="seconds"),
        "Submitted At": now.strftime("%Y-%m-%d %I:%M %p"), "Fully Stocked": not flagged,
        "Photo Count": len(urls), "Photos": [{"url": u} for u in urls],
    }
    if flagged_text:
        fields["Supplies Flagged"] = flagged_text
    _table("Cleaning Reports").update(rec["id"], fields)

    def notify():
        # Same text to the property manager as the original app, with one link to
        # this report's photo page instead of a link per photo.
        try:
            import sys
            server = sys.modules.get("server") or sys.modules.get("cleaner_report.server")
            if not server.GHL_WEBHOOK_URL:
                return
            prop_name = rec["fields"].get("Property", "")
            damage = "" if st["damage"] == "none" else st["damage_note"]
            page = f"{request_root}/r/{rec['fields'].get('Share Token', '')}"
            manager = server._get_property_manager(prop_name)
            server._forward_to_ghl(rec["fields"].get("Cleaner Name", ""), prop_name, not flagged, flagged,
                                   damage, "", "", manager, [page])
        except Exception as e:
            print(f"[v2] notify failed: {e}")

    request_root = request.host_url.rstrip("/")
    threading.Thread(target=notify, daemon=True).start()
    return jsonify({"ok": True})


@bp.route("/r/<token>")
def report_gallery(token):
    """Private page with one report's timestamped photos (linked from texts and the 6 PM email)."""
    if not token or len(token) < 10:
        abort(404)
    rows = _table("Cleaning Reports").all(formula=f"{{Share Token}}={_q(token)}")
    if not rows or rows[0]["fields"].get("Status") != "Sent":
        abort(404)
    f = rows[0]["fields"]
    photos = sorted(_report_photos(rows[0]["id"]), key=lambda p: (p["fields"].get("Kind") == "Damage", p["fields"].get("Order") or 0, p["fields"].get("Slot") or ""))
    from html import escape
    cards = "".join(
        f'<figure><a href="{escape(p["fields"]["Photo URL"])}"><img loading="lazy" src="{escape(p["fields"]["Photo URL"])}" alt="{escape(p["fields"].get("Item", ""))}"></a>'
        f'<figcaption>{escape(p["fields"].get("Item", ""))}</figcaption></figure>'
        for p in photos if p["fields"].get("Photo URL")
    )
    damage = f.get("Damage Notes") or "No damage"
    supplies = (f.get("Supplies Flagged") or "All stocked").replace("\n", " · ")
    day = f.get("Report Date", "")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(f.get('Property', ''))} · Turnover {escape(day)}</title>
<style>body{{margin:0;font:15px/1.5 -apple-system,system-ui,sans-serif;background:#f4f6f9;color:#0f1f33}}
main{{max-width:1100px;margin:0 auto;padding:24px 16px}}h1{{font-size:22px;margin:0 0 4px;color:#14305a}}
p{{margin:2px 0;color:#4a5a70}}.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:10px;margin-top:18px}}
figure{{margin:0;background:#fff;border-radius:10px;overflow:hidden;border:1px solid #dde3ea}}img{{width:100%;aspect-ratio:1;object-fit:cover;display:block}}
figcaption{{padding:6px 8px;font-size:13px}}</style></head><body><main>
<h1>{escape(f.get('Property', ''))}</h1><p>Turnover cleaning · {escape(day)} · by Paradise Shine Cleaning</p>
<p>Damage: {escape(damage)}</p><p>Supplies: {escape(supplies)}</p>
<div class="grid">{cards}</div><p style="margin-top:18px;font-size:13px">Each photo shows the date and time it was taken.</p></main></body></html>"""
