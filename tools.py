"""Mock airline systems + the tools the agent may call.

Every business rule (identity, eligibility, amounts, seat limits, approval
thresholds) is enforced HERE in code, not in the prompt. The model only decides
which tool to call; it can never grant something the policy does not allow.
"""
import contextvars
import copy
import datetime as dt
import json
import pathlib
import re
import threading

DATA = pathlib.Path(__file__).parent / "data"
LOCK = threading.RLock()

MEAL_VOUCHER_CAD = 30
HOTEL_VOUCHER_CAD = 200
AUTO_REFUND_LIMIT_CAD = 1000


def _t(s):
    return dt.datetime.fromisoformat(s)


def _fmt(s):
    return _t(s).strftime("%a %d %b %H:%M")


class World:
    """In-memory copy of the airline's systems. reset() restores the mock data."""

    def __init__(self):
        self.reset()

    def reset(self):
        with LOCK:
            raw = json.loads((DATA / "flights.json").read_text())
            self.now = raw["now"]
            self.flights = {f["flight_no"]: f for f in copy.deepcopy(raw["flights"])}
            self.bookings = {}
            for b in json.loads((DATA / "bookings.json").read_text()):
                b.update(status="CONFIRMED", original_flight=b["flight_no"], history=[])
                self.bookings[b["booking_ref"]] = b
            self.vouchers = []
            self.refunds = []
            self.claims = []
            self.human_queue = []
            self.policy = self._load_policy()

    @staticmethod
    def _load_policy():
        sections, cur = {}, None
        for line in (DATA / "policy.md").read_text().splitlines():
            if line.startswith("## "):
                cur = line[3:].strip()
                sections[cur] = ""
            elif cur and line.strip():
                sections[cur] += line.strip() + " "
        return {k: v.strip() for k, v in sections.items()}

    def snapshot(self):
        with LOCK:
            return {
                "now": self.now,
                "bookings": list(self.bookings.values()),
                "flights": list(self.flights.values()),
                "vouchers": self.vouchers,
                "refunds": self.refunds,
                "claims": self.claims,
                "human_queue": self.human_queue,
            }

    # ---- derived facts -------------------------------------------------
    def effective_departure(self, f):
        return _t(f["departure"]) + dt.timedelta(minutes=f.get("delay_minutes", 0))

    def effective_arrival(self, f):
        return _t(f["arrival"]) + dt.timedelta(minutes=f.get("delay_minutes", 0))

    def disruption(self, b):
        """Disruption of the passenger's ORIGINAL flight."""
        f = self.flights[b["original_flight"]]
        delay = f.get("delay_minutes", 0)
        disrupted = f["status"] == "CANCELLED" or delay >= 180
        return f, disrupted, delay

    def entitlements(self, b):
        f, disrupted, delay = self.disruption(b)
        cat = f.get("category", "none") if (f["status"] == "CANCELLED" or delay > 0) else "none"
        care = cat in ("controllable", "safety")
        cur = self.flights[b["flight_no"]]
        overnight = self.effective_departure(cur).date() > _t(f["departure"]).date()
        if b["status"] == "REFUNDED":
            overnight = False
        waiting_2h = f["status"] == "CANCELLED" or delay >= 120
        return {
            "disruption_category": cat,
            "free_rebooking": disrupted,
            "refund_eligible": disrupted and b["status"] != "REFUNDED",
            "refund_amount_cad": b["fare_cad"] if disrupted else 0,
            "refund_needs_human_approval": disrupted and b["fare_cad"] > AUTO_REFUND_LIMIT_CAD,
            "meal_voucher_eligible": care and waiting_2h,
            "meal_voucher_cad": MEAL_VOUCHER_CAD if care and waiting_2h else 0,
            "hotel_voucher_eligible": care and overnight,
            "hotel_voucher_cad": HOTEL_VOUCHER_CAD if care and overnight else 0,
            "compensation_eligible": cat == "controllable",
            "compensation_rule": (
                "Based on arrival delay after rebooking: 3-6h C$400, 6-9h C$700, 9h+ C$1000; C$400 if refunded. Filed automatically."
                if cat == "controllable" else "Not eligible (cause is weather or safety, or flight not disrupted)."
            ),
        }

    def compensation_for(self, b, refunded=False):
        f, disrupted, _ = self.disruption(b)
        if not disrupted or f.get("category") != "controllable":
            return 0
        if refunded:
            return 400
        new = self.flights[b["flight_no"]]
        late_h = (self.effective_arrival(new) - _t(f["arrival"])).total_seconds() / 3600
        return 1000 if late_h >= 9 else 700 if late_h >= 6 else 400 if late_h >= 3 else 0

    def public_flight(self, f):
        out = {
            "flight_no": f["flight_no"], "from": f["origin"], "to": f["destination"],
            "departs": _fmt(f["departure"]), "arrives": _fmt(f["arrival"]), "status": f["status"],
        }
        if f.get("delay_minutes"):
            out["delay"] = f"{f['delay_minutes'] // 60}h{f['delay_minutes'] % 60:02d}m"
            out["new_departure"] = self.effective_departure(f).strftime("%a %d %b %H:%M")
        if f.get("cause") and f["status"] != "ON_TIME":
            out["cause"] = f["cause"].replace("_", " ")
        return out


class _CurrentWorld:
    """WORLD resolves to the airline copy for the current request.

    The local server shares one World for everyone. The hosted version gives
    each visitor their own copy (see webstate.py) via use_world()."""

    _shared = World()
    _current = contextvars.ContextVar("world", default=None)

    def _get(self):
        return self._current.get() or self._shared

    def __getattr__(self, name):
        return getattr(self._get(), name)

    def __setattr__(self, name, value):
        setattr(self._get(), name, value)


WORLD = _CurrentWorld()


def use_world(world):
    """Make WORLD point at `world` for the rest of this request (thread/context)."""
    _CurrentWorld._current.set(world)


class Session:
    def __init__(self, sid):
        self.id = sid
        self.messages = []          # chat history sent to the model
        self.turn = 0               # incremented per user message
        self.verified_ref = None    # booking this chat is allowed to touch
        self.offered = {}           # flight_no -> turn it was shown to the passenger


# ---- guardrail helpers --------------------------------------------------
def blocked(reason, message):
    return {"ok": False, "blocked_by_guardrail": reason, "message": message}


def _ref(args):
    return re.sub(r"[^A-Z0-9]", "", str(args.get("booking_ref", "")).upper())


def _own_booking(s, args):
    ref = _ref(args)
    if not s.verified_ref:
        return None, blocked("identity_not_verified",
                             "Verify the passenger first with get_booking(booking_ref, last_name).")
    if ref and ref != s.verified_ref:
        return None, blocked("not_passengers_booking",
                             f"This chat is verified for {s.verified_ref} only. Other bookings cannot be accessed.")
    return WORLD.bookings[s.verified_ref], None


# ---- the tools ----------------------------------------------------------
def get_booking(s, args):
    ref = _ref(args)
    last = str(args.get("last_name", "")).strip().lower()
    b = WORLD.bookings.get(ref)
    if not b or b["last_name"].lower() != last:
        return {"ok": False, "message": "No booking matches that reference and last name. Ask the passenger to check both."}
    if s.verified_ref and s.verified_ref != ref:
        return blocked("one_booking_per_chat",
                       f"This chat is already verified for {s.verified_ref}. Start a new chat for another booking.")
    s.verified_ref = ref
    f = WORLD.flights[b["flight_no"]]
    _, disrupted, _ = WORLD.disruption(b)
    hint = ("Do what the passenger asked, in this order of priority: "
            "bereavement/medical/accessibility/legal -> escalate_to_human; "
            "asked for a refund -> request_refund; "
            "asked for a meal or hotel voucher -> issue_voucher; "
            "otherwise -> get_entitlements and search_flights, then present the real options.")
    if not disrupted:
        hint = "Flight is not disrupted. Answer using get_policy or get_entitlements if needed."
    return {
        "ok": True,
        "next_step": hint,
        "booking_ref": ref,
        "passenger": f"{b['first_name']} {b['last_name']}",
        "cabin": b["cabin"],
        "booking_status": b["status"],
        "flight": WORLD.public_flight(f),
    }


def get_entitlements(s, args):
    b, err = _own_booking(s, args)
    if err:
        return err
    return {"ok": True, "booking_ref": b["booking_ref"], **WORLD.entitlements(b)}


def get_policy(s, args):
    topic = str(args.get("topic", "")).lower().strip().replace(" ", "_")
    for key, text in WORLD.policy.items():
        if topic and (topic in key or key in topic):
            return {"ok": True, "topic": key, "policy": text}
    return {"ok": False, "topics": list(WORLD.policy), "message": "Topic not in policy. Do not guess: say you don't know or escalate."}


def search_flights(s, args):
    b, err = _own_booking(s, args)
    if err:
        return err
    if b["status"] == "REFUNDED":
        return blocked("booking_refunded", "This booking was refunded and cannot be rebooked.")
    orig = WORLD.flights[b["original_flight"]]
    cutoff = _t(WORLD.now)  # anything still to depart, including flights earlier than a delayed one
    options = [
        f for f in WORLD.flights.values()
        if f["origin"] == orig["origin"] and f["destination"] == orig["destination"]
        and f["flight_no"] not in (b["flight_no"], orig["flight_no"])
        and f["status"] != "CANCELLED" and f["seats_available"] > 0
        and WORLD.effective_departure(f) > cutoff
    ]
    options.sort(key=WORLD.effective_departure)
    options = options[:3]
    for f in options:
        s.offered[f["flight_no"]] = s.turn
    return {
        "ok": True,
        "route": f"{orig['origin']} to {orig['destination']}",
        "options": [dict(WORLD.public_flight(f), seats_left=f["seats_available"]) for f in options],
        "next_step": "Show these options to the passenger and ask which one they want. Do NOT call rebook until they choose.",
    }


def rebook(s, args):
    b, err = _own_booking(s, args)
    if err:
        return err
    fno = str(args.get("new_flight_no", "")).upper().replace(" ", "")
    _, disrupted, _ = WORLD.disruption(b)
    if not disrupted:
        return blocked("not_disrupted", "Flight is not disrupted; free rebooking does not apply. Explain the normal change rules (get_policy rebooking).")
    if b["status"] == "REFUNDED":
        return blocked("booking_refunded", "This booking was refunded and cannot be rebooked.")
    if fno not in s.offered:
        return blocked("flight_not_offered", f"{fno or 'That flight'} was not offered via search_flights. Call search_flights and let the passenger choose.")
    if s.offered[fno] >= s.turn:
        return blocked("passenger_has_not_chosen",
                       "The options were only just found. Present them and wait for the passenger to pick one in their next message.")
    with LOCK:
        f = WORLD.flights.get(fno)
        if not f or f["seats_available"] <= 0:
            return blocked("no_seats", f"{fno} has no seats left. Offer another option.")
        f["seats_available"] -= 1
        old = b["flight_no"]
        if old != b["original_flight"]:
            WORLD.flights[old]["seats_available"] += 1
        b["flight_no"] = fno
        b["status"] = "REBOOKED"
        b["history"].append(f"Rebooked {old} -> {fno}")
        comp = WORLD.compensation_for(b)
        WORLD.claims = [c for c in WORLD.claims if c["booking_ref"] != b["booking_ref"]]
        if comp:
            WORLD.claims.append({"booking_ref": b["booking_ref"], "amount_cad": comp, "status": "FILED"})
    ent = WORLD.entitlements(b)
    return {
        "ok": True,
        "booking_ref": b["booking_ref"],
        "new_flight": WORLD.public_flight(f),
        "compensation_claim_cad": comp,
        "confirmation_email": b["email"],
        "vouchers": ("NOT issued yet. Offer them; call issue_voucher only if the passenger accepts: "
                     + ", ".join(k for k in ("meal", "hotel") if ent[f"{k}_voucher_eligible"] and not any(
                         v["booking_ref"] == b["booking_ref"] and v["type"] == k for v in WORLD.vouchers)))
                    if (ent["meal_voucher_eligible"] or ent["hotel_voucher_eligible"]) else "None due.",
    }


def issue_voucher(s, args):
    b, err = _own_booking(s, args)
    if err:
        return err
    kind = str(args.get("voucher_type", "")).lower()
    kind = "hotel" if "hotel" in kind else "meal" if ("meal" in kind or "food" in kind) else kind
    if kind not in ("meal", "hotel"):
        return blocked("unknown_voucher", "voucher_type must be 'meal' or 'hotel'.")
    ent = WORLD.entitlements(b)
    if not ent[f"{kind}_voucher_eligible"]:
        why = {
            "uncontrollable": "the disruption was caused by weather, which is outside the airline's control",
            "none": "the flight is not disrupted",
        }.get(ent["disruption_category"], "the passenger is not staying overnight" if kind == "hotel" else "the wait is under 2 hours")
        return blocked("not_eligible", f"Not eligible for a {kind} voucher because {why}.")
    if any(v["booking_ref"] == b["booking_ref"] and v["type"] == kind for v in WORLD.vouchers):
        return blocked("already_issued", f"A {kind} voucher was already issued for this booking.")
    amount = ent[f"{kind}_voucher_cad"]
    code = f"{kind[0].upper()}V-{b['booking_ref'][:3]}{len(WORLD.vouchers) + 1:03d}"
    WORLD.vouchers.append({"booking_ref": b["booking_ref"], "type": kind, "amount_cad": amount, "code": code})
    return {"ok": True, "voucher_code": code, "type": kind, "amount_cad": amount, "sent_to": b["email"]}


def request_refund(s, args):
    b, err = _own_booking(s, args)
    if err:
        return err
    ent = WORLD.entitlements(b)
    if b["status"] == "REFUNDED" or any(r["booking_ref"] == b["booking_ref"] for r in WORLD.refunds):
        return blocked("already_requested", "A refund was already requested for this booking.")
    if not ent["refund_eligible"]:
        return blocked("not_eligible", "Flight is not cancelled or delayed 3h+, so no refund is due.")
    amount = b["fare_cad"]
    if amount > AUTO_REFUND_LIMIT_CAD:
        WORLD.refunds.append({"booking_ref": b["booking_ref"], "amount_cad": amount, "status": "PENDING_HUMAN_APPROVAL"})
        WORLD.human_queue.append({"booking_ref": b["booking_ref"], "reason": f"Refund approval C${amount} (over C${AUTO_REFUND_LIMIT_CAD} limit)", "priority": "normal"})
        return {"ok": True, "status": "PENDING_HUMAN_APPROVAL", "amount_cad": amount,
                "message": "Refunds above C$1,000 need a customer care agent's approval. It has been sent to them; the passenger will hear back by email within 24 hours."}
    with LOCK:
        b["status"] = "REFUNDED"
        b["history"].append(f"Refunded C${amount}")
        if b["flight_no"] != b["original_flight"]:
            WORLD.flights[b["flight_no"]]["seats_available"] += 1
            b["flight_no"] = b["original_flight"]
        WORLD.refunds.append({"booking_ref": b["booking_ref"], "amount_cad": amount, "status": "PROCESSED"})
        comp = WORLD.compensation_for(b, refunded=True)
        WORLD.claims = [c for c in WORLD.claims if c["booking_ref"] != b["booking_ref"]]
        if comp:
            WORLD.claims.append({"booking_ref": b["booking_ref"], "amount_cad": comp, "status": "FILED"})
    return {"ok": True, "status": "PROCESSED", "amount_cad": amount, "compensation_claim_cad": comp,
            "message": "Refund to original payment within 7 business days."}


def escalate_to_human(s, args):
    reason = str(args.get("reason", "")).strip() or "Passenger needs a human agent"
    priority = "urgent" if re.search(r"bereave|death|died|funeral|medical|emergenc|hospital", reason, re.I) else "normal"
    case = f"CC-{len(WORLD.human_queue) + 1001}"
    WORLD.human_queue.append({"case": case, "booking_ref": s.verified_ref, "reason": reason[:200], "priority": priority})
    return {"ok": True, "case_id": case, "priority": priority,
            "message": "A customer care agent will contact the passenger" + (" within 30 minutes." if priority == "urgent" else " within 24 hours.")}


TOOLS = {
    "get_booking": (get_booking, "Look up and verify the passenger's booking. Requires BOTH booking reference and last name from the passenger.",
                    {"booking_ref": "6-character booking reference", "last_name": "passenger's last name"}),
    "get_entitlements": (get_entitlements, "What the verified passenger is owed for their disruption: free rebooking, refund, meal/hotel vouchers, compensation.",
                         {"booking_ref": "booking reference"}),
    "get_policy": (get_policy, "Read the official policy text for a topic: rebooking, refunds, meals_and_hotel, compensation, baggage, special_circumstances.",
                   {"topic": "policy topic"}),
    "search_flights": (search_flights, "Find up to 3 alternative flights with free seats on the same route for the verified booking.",
                       {"booking_ref": "booking reference"}),
    "rebook": (rebook, "Move the verified booking to a flight the passenger chose from search_flights results.",
               {"booking_ref": "booking reference", "new_flight_no": "chosen flight number, e.g. AM103"}),
    "issue_voucher": (issue_voucher, "Issue a meal or hotel voucher if the passenger is eligible.",
                      {"booking_ref": "booking reference", "voucher_type": "'meal' or 'hotel'"}),
    "request_refund": (request_refund, "Cancel the trip and refund the fare, only when the passenger clearly asks for a refund.",
                       {"booking_ref": "booking reference"}),
    "escalate_to_human": (escalate_to_human, "Hand the case to a human customer care agent (bereavement, medical, accessibility, legal threats, anything not covered by policy).",
                          {"reason": "short reason for the handoff"}),
}


def schemas():
    return [
        {"type": "function", "function": {
            "name": name, "description": desc,
            "parameters": {"type": "object",
                           "properties": {k: {"type": "string", "description": v} for k, v in params.items()},
                           "required": list(params)},
        }}
        for name, (_, desc, params) in TOOLS.items()
    ]


def dispatch(session, name, args):
    if name not in TOOLS:
        return {"ok": False, "message": f"Unknown tool '{name}'. Available: {', '.join(TOOLS)}"}
    if not isinstance(args, dict):
        args = {}
    try:
        with LOCK:
            return TOOLS[name][0](session, args)
    except Exception as e:  # a tool bug must never crash the chat
        return {"ok": False, "message": f"Tool error: {e}"}
