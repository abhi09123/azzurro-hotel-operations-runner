import json
import logging
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://ai-interview.azzurrohotels.com:3007/api/hotel/v1"
KEY = os.environ.get("HOTEL_API_KEY", "")
POLL_SECONDS = 1.2

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler("hotel-run.log", encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger("hotel")

TYPE_RANK = {"single": 1, "double": 2, "family": 3}
running = True
reserved_rooms = {
    int(value) for value in os.environ.get("HOTEL_RESERVED_ROOMS", "").split(",")
    if value.strip().isdigit()
}
reservation_expiry = {}


def stop(*_):
    global running
    running = False


signal.signal(signal.SIGINT, stop)
signal.signal(signal.SIGTERM, stop)


class API:
    def __init__(self):
        self.last_error_code = None
        self.last_error_detail = ""

    def request(self, method, path, body=None):
        self.last_error_code = None
        self.last_error_detail = ""
        url = BASE + path
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")
            self.last_error_code = exc.code
            self.last_error_detail = detail
            log.warning("%s %s failed: %s %s", method, path, exc.code, detail)
        except Exception as exc:
            log.warning("%s %s failed: %s", method, path, exc)
        return None

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, body):
        result = self.request("POST", path, body)
        if result is not None:
            log.info("ACTION %s %s -> %s", path, body, result.get("hotel_time", "ok"))
        return result


api = API()


def rows(payload, name):
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        value = payload.get(name, [])
        return value if isinstance(value, list) else []
    return []


def load_all_bookings():
    first = api.get("/bookings")
    result = rows(first, "bookings")
    pages = int(first.get("pages", 1)) if isinstance(first, dict) else 1
    for page in range(2, pages + 1):
        payload = api.get(f"/bookings?page={page}")
        result.extend(rows(payload, "bookings"))
    return result


def clock_minutes(value):
    match = re.search(r"\b(\d{1,2}):(\d{2})\b", str(value or ""))
    return int(match.group(1)) * 60 + int(match.group(2)) if match else None


def comment_preferences(booking):
    text = (booking.get("comment") or "").lower()
    pref = {"floor": None, "min_floor": None, "max_floor": None, "room": None, "high": False, "low": False, "away_lift": False}
    room_match = re.search(r"(?:room\s*)?\b([1-4]0[1-5])\b", text)
    floor_match = re.search(r"(?:floor|level)\s*(?:number\s*)?([1-4])", text)
    if room_match and any(word in text for word in ("room", "prefer", "want", "need", "request")):
        pref["room"] = int(room_match.group(1))
    if floor_match:
        pref["floor"] = int(floor_match.group(1))
    min_floor_match = re.search(r"(?:floor|level)\s*([1-4])\s*(?:or higher|or above|\+)", text)
    if min_floor_match:
        pref["min_floor"] = int(min_floor_match.group(1))
    if any(x in text for x in ("ground floor", "first floor", "low floor", "lower floor")):
        pref["floor"] = 1
        pref["low"] = True
    if any(x in text for x in ("high floor", "higher floor", "top floor", "upper floor")):
        pref["high"] = True
    if any(x in text for x in ("top half", "upper half")):
        pref["min_floor"] = 3
    if any(x in text for x in ("nothing above the second", "not above the second", "no higher than second", "below the third")):
        pref["max_floor"] = 2
    if any(x in text for x in ("two lowest levels", "lowest two floors", "lowest two levels")):
        pref["max_floor"] = 2
    if "scared of heights" in text or "afraid of heights" in text:
        pref["max_floor"] = pref["max_floor"] or 2
    if any(x in text for x in ("away from lift", "away from elevator", "far from lift", "quiet room")):
        pref["away_lift"] = True
    return pref


def choose_room(booking, rooms):
    comment = (booking.get("comment") or "").lower()
    required = TYPE_RANK.get(str(booking.get("room_type", "single")).lower(), 1)
    if any(x in comment for x in ("bigger bed", "larger bed", "double bed", "two beds", "joining me", "two of us", "my partner", "partner got the days off")):
        required = max(required, TYPE_RANK["double"])
    if any(x in comment for x in ("family room", "children joining", "kids joining")):
        required = TYPE_RANK["family"]
    step_free = bool(booking.get("step_free")) or any(
        x in comment for x in ("wheelchair", "step-free", "step free", "cannot use stairs", "can't use stairs", "mobility")
    )
    pref = comment_preferences(booking)
    candidates = []
    for room in rooms:
        if int(room.get("room", 0)) in reserved_rooms:
            continue
        if room.get("occupied_by") is not None or not room.get("clean") or room.get("cleaner_inside"):
            continue
        if TYPE_RANK.get(str(room.get("type", "single")).lower(), 0) < required:
            continue
        if step_free and int(room.get("floor", 0)) != 1:
            continue
        if pref["max_floor"] is not None and int(room.get("floor", 0)) > pref["max_floor"]:
            continue
        if pref["min_floor"] is not None and int(room.get("floor", 0)) < pref["min_floor"]:
            continue
        candidates.append(room)
    if not candidates:
        return None

    def score(room):
        number = int(room["room"])
        floor = int(room["floor"])
        rank = TYPE_RANK.get(str(room.get("type", "single")).lower(), 9)
        value = (rank - required) * 100  # preserve larger rooms
        # Floor 1 is the only accessible inventory. Preserve it for step-free
        # guests unless this booking explicitly asks for a low/first floor.
        explicitly_low = pref["floor"] == 1 or pref["low"]
        if not step_free and floor == 1 and not explicitly_low:
            value += 300
        if pref["room"] is not None:
            value += 0 if number == pref["room"] else 1000
        if pref["floor"] is not None:
            value += abs(floor - pref["floor"]) * 200
        if pref["high"]:
            value -= floor * 20
        elif pref["low"]:
            value += floor * 20
        if pref["away_lift"]:
            value -= (number % 100) * 5
        return value, number

    return min(candidates, key=score)


def classify_message(text):
    t = text.lower()
    topics = []
    safety_words = ("fire", "smoke", "burning", "gas", "sparks", "power socket", "electric", "shock", "flood", "water through", "ceiling", "injured", "injury", "hurt", "slipped", "fell", "swelling", "ankle", "danger", "emergency", "cannot breathe", "can't breathe", "lock nahi ho raha")
    refund_words = ("want a refund", "want my refund", "request a refund", "full refund", "money back", "compensation", "reimburse me", "refund please", "shouldn't have to pay", "should not have to pay", "not think we should have to pay", "talk to about the bill")
    broken_words = ("broken", "not working", "doesn't work", "does not work", "leak", "dripping", "flickering", "blocked", "clogged", "no hot water", "no heating", "no power", "power socket", "burning", "sparks", "toilet", "shower", "air conditioning", "aircon", "a/c", "lamp", "no funciona", "arreglar", "poca agua", "fuite", "cassé", "ne marche pas", "lock nahi ho raha", "theek se lock nahi")
    if any(x in t for x in safety_words): topics.append("safety")
    if any(x in t for x in refund_words): topics.append("refund")
    if any(x in t for x in ("noise", "noisy", "loud", "music", "bass", "party", "shouting", "yelling", "screaming", "keep it down", "corridor group", "woken me", "woken my")): topics.append("noise")
    if any(x in t for x in ("late arrival", "arrive late", "arriving late", "a bit later", "later than we said", "stuck behind", "don't give our room away", "after midnight", "late check-in", "late checkin", "flight is delayed", "flight delayed", "get to you around 11", "get there around 11")): topics.append("late_arrival")
    if any(x in t for x in ("early check", "arrive early", "before check-in", "before checkin", "room sooner", "sooner than planned", "already in town")): topics.append("early_checkin")
    if any(x in t for x in ("lost", "left behind", "left my", "forgot", "missing item", "handed it in")): topics.append("lost_property")
    room_problem = any(x in t for x in broken_words) or any(x in t for x in ("dirty", "smell", "cold", "hot room", "room key", "key card", "wifi"))
    if room_problem: topics.append("room_problem")
    if "?" in t or any(t.startswith(x) for x in ("can ", "could ", "where ", "when ", "what ", "how ", "is ", "do ")):
        topics.append("question")
    if not topics: topics.append("question")
    # Keep API order stable and remove duplicates.
    topics = list(dict.fromkeys(topics))
    repair = any(x in t for x in broken_words)
    escalate = "safety" in topics or "refund" in topics
    if "refund" in topics:
        reply = "I’m sorry about this. I’ve escalated your request to the manager, who will review it and contact you shortly."
    elif "safety" in topics:
        reply = "Thank you for telling us. Please move away from the danger if safe to do so. I’ve urgently alerted the manager and arranged assistance."
    elif repair:
        reply = "Thank you for reporting this. I’ve arranged for our repair person to attend as soon as possible."
    elif "noise" in topics:
        reply = "I’m sorry about the disturbance. We’re looking into the noise now. Please contact us again immediately if it continues."
    elif "lost_property" in topics:
        reply = "Thank you for letting us know. We’ll check our lost-property records and update you as soon as possible."
    else:
        reply = "Thank you for your message. We’ve noted your request and will assist you as soon as possible."
    return topics, escalate, repair, reply


def main():
    if not KEY:
        sys.exit("Set HOTEL_API_KEY before running.")
    log.info("Hotel runner starting")
    cursor = int(os.environ.get("HOTEL_START_AFTER", "0"))
    seen_messages = set()
    requested_clean = set()
    requested_repair = set()
    pending_repairs = set()
    pending_replies = {}
    arrived = set()
    booking_cache = {str(b.get("booking_id")): b for b in load_all_bookings()}

    while running:
        status = api.get("/status")
        if status and (status.get("finished") is True or status.get("status") in ("finished", "complete")):
            log.info("DAY FINISHED: %s", status)
            break
        now_minutes = clock_minutes(status.get("hotel_time")) if isinstance(status, dict) else None
        if now_minutes is not None:
            for number, expiry in list(reservation_expiry.items()):
                if now_minutes >= expiry:
                    reserved_rooms.discard(number)
                    reservation_expiry.pop(number, None)
                    log.info("Notice reservation ended for room %s", number)

        events_payload = api.get("/events?after=" + urllib.parse.quote(str(cursor)))
        events = rows(events_payload, "events")
        if isinstance(events_payload, dict) and events_payload.get("next") is not None:
            cursor = events_payload["next"]
        elif events:
            cursor = max(int(e.get("event_id", cursor)) for e in events)

        for event in events:
            kind = event.get("type")
            data = event.get("data") or {}
            log.info("EVENT %s %s", kind, data)
            bid = str(data.get("booking_id", ""))
            if kind == "booking.created":
                booking_cache[bid] = dict(data)
            elif kind == "booking.changed":
                booking_cache.setdefault(bid, {"booking_id": data.get("booking_id")}).update(data)
            elif kind == "guest.arrived": arrived.add(bid)
            elif kind == "guest.checked_out":
                arrived.discard(bid)
                room = data.get("room")
                if room is not None: requested_clean.discard(int(room))
            elif kind == "booking.cancelled":
                arrived.discard(bid)
                booking_cache.setdefault(bid, {})["status"] = "cancelled"
            elif kind == "cleaning.finished": requested_clean.discard(int(data["room"]))
            elif kind == "repair.finished": requested_repair.discard(int(data["room"]))
            elif kind == "notice":
                log.critical("NOTICE REQUIRES ATTENTION: %s", data.get("text", event))
                notice_text = str(data.get("text", ""))
                # Inspection notices name rooms that must remain empty. Reserve them
                # immediately; relocation and cleaning are handled from live state below.
                if "empty and clean" in notice_text.lower():
                    deadline_match = re.search(r"\bat\s+(\d{1,2}:\d{2})\b", notice_text, re.I)
                    expiry = clock_minutes(deadline_match.group(1)) + 60 if deadline_match else 24 * 60
                    for number in re.findall(r"\b[1-4]0[1-5]\b", notice_text):
                        room_number = int(number)
                        reserved_rooms.add(room_number)
                        reservation_expiry[room_number] = expiry
                    log.warning("Reserved notice rooms: %s", sorted(reserved_rooms))
            elif kind == "message.received":
                mid = str(data.get("message_id"))
                if mid not in seen_messages and mid not in pending_replies:
                    topics, escalate, repair, reply = classify_message(str(data.get("text", "")))
                    pending_replies[mid] = {"message_id": data.get("message_id"), "text": reply, "topics": topics, "escalate": escalate}
                    if repair:
                        booking = booking_cache.get(bid, {})
                        room = booking.get("room")
                        if room is not None:
                            pending_repairs.add(int(room))

        # Transient 503s and a busy repair person must not lose work. Keep retrying
        # queued actions until the API accepts them.
        for mid, payload in list(pending_replies.items()):
            result = api.post("/reply", payload)
            already_replied = api.last_error_code == 409 and "already has a reply" in api.last_error_detail.lower()
            if result is not None or already_replied:
                seen_messages.add(mid)
                pending_replies.pop(mid, None)
        for room in list(pending_repairs):
            if room in requested_repair:
                pending_repairs.discard(room)
            elif api.post("/repair", {"room": room}) is not None:
                requested_repair.add(room)
                pending_repairs.discard(room)

        rooms_payload = api.get("/rooms")
        rooms = rows(rooms_payload, "rooms")
        # A POST can succeed server-side even if this old API times out. Treat the
        # live room state as authoritative so an assignment retry never moves a
        # guest who already received a room.
        for room in rooms:
            occupant = room.get("occupied_by")
            if occupant is not None and str(occupant) in booking_cache:
                booking_cache[str(occupant)]["room"] = int(room["room"])
        # A notice can legitimately require moves. Move each affected guest to a
        # clean, suitable non-reserved room before cleaning the inspection room.
        for room in rooms:
            number = int(room.get("room", 0))
            occupant = room.get("occupied_by")
            if number not in reserved_rooms or occupant is None:
                continue
            booking = booking_cache.get(str(occupant))
            target = choose_room(booking, rooms) if booking else None
            if target and api.post("/assign", {"booking_id": booking.get("booking_id"), "room": int(target["room"])}) is not None:
                log.warning("NOTICE MOVE booking %s: %s -> %s", occupant, number, target["room"])
                booking["room"] = int(target["room"])
                target["occupied_by"] = occupant
                room["occupied_by"] = None
                room["clean"] = False
        # Reconcile arrivals from booking statuses in case an event was missed.
        for bid, booking in booking_cache.items():
            if str(booking.get("status", "")).lower() in ("arrived", "checked_in", "staying", "in_house"):
                arrived.add(bid)
        for bid in list(arrived):
            booking = booking_cache.get(bid)
            if not booking or booking.get("room") is not None:
                continue
            room = choose_room(booking, rooms)
            if room and api.post("/assign", {"booking_id": booking.get("booking_id"), "room": int(room["room"])}) is not None:
                booking["room"] = int(room["room"])
                room["occupied_by"] = booking.get("booking_id")

        # Fill both cleaner slots; reconciliation through live room state prevents duplicates.
        cleaning_now = sum(1 for r in rooms if r.get("cleaner_inside"))
        dirty = [r for r in rooms if not r.get("clean") and r.get("occupied_by") is None and not r.get("cleaner_inside")]
        dirty.sort(key=lambda r: (int(r["room"]) not in reserved_rooms, int(r["room"])))
        for room in dirty[:max(0, 2 - cleaning_now)]:
            number = int(room["room"])
            if number not in requested_clean and api.post("/clean", {"room": number}) is not None:
                requested_clean.add(number)

        time.sleep(POLL_SECONDS)
    log.info("Hotel runner stopped")


if __name__ == "__main__":
    main()
