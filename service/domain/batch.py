"""Whole-batch accessible connecting plans, wheelchair slots and tickets.

The counter serves a batch of accessibility passengers on the published ferry
network.  The allocation is a lexicographic optimisation:

1. maximise the number of passengers that can be placed on a legal journey
   while every shared wheelchair segment keeps its slot capacity;
2. among maximum-cardinality plans minimise the sum of the existing journey
   cost ``duration + 75 * missed_risk`` (see :mod:`service.domain.journeys`).

Issuing a ticket reserves wheelchair slots atomically inside the caller's
write transaction (``Application`` opens ``BEGIN IMMEDIATE``).  Concurrent
counters serialise; per-passenger active-ticket dedupe plus partial unique
indexes make retries never reserve a slot twice.

Later a late boarding record is honoured against the reserved slot.  When a
disruption invalidates a ticket, affected passengers are re-planned from the
dock they have already reached; a new ticket is only issued after explicit
passenger consent, and every untouched reservation stays as it was.  Original
tickets remain in the ledger and are always queryable.
"""
from collections import Counter
from collections.abc import Mapping
from math import isfinite
import json

from . import journeys, notices, timetable, transfers

RISK_WEIGHT = 75
MAX_PASSENGERS = 300
MAX_BOARDINGS = 500
MAX_CANDIDATES = 40
CAP_LIMIT = 64

DDL = (
    """CREATE TABLE IF NOT EXISTS wc_capacity (
        release INTEGER NOT NULL REFERENCES schedule(release),
        boat TEXT NOT NULL,
        wheelchair_capacity INTEGER NOT NULL CHECK (wheelchair_capacity >= 0),
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(release, boat)
    )""",
    """CREATE TABLE IF NOT EXISTS wc_policy (
        release INTEGER PRIMARY KEY REFERENCES schedule(release),
        default_capacity INTEGER CHECK (default_capacity >= 0),
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS batch_plan (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_ref TEXT UNIQUE,
        release INTEGER NOT NULL,
        as_of INTEGER NOT NULL,
        status TEXT NOT NULL,
        passenger_count INTEGER NOT NULL,
        served_count INTEGER NOT NULL,
        total_cost REAL NOT NULL,
        payload_json TEXT NOT NULL,
        plan_json TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE TABLE IF NOT EXISTS ticket (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_ref TEXT UNIQUE,
        request_key TEXT,
        batch_ref TEXT,
        passenger_id TEXT NOT NULL,
        passenger_name TEXT,
        origin TEXT NOT NULL,
        destination TEXT NOT NULL,
        accessible INTEGER NOT NULL DEFAULT 1,
        wheelchair_units INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL CHECK (status IN
            ('issued','boarded','changed','cancelled','refunded')),
        replaces_ticket_id INTEGER REFERENCES ticket(id),
        change_proposal_id INTEGER,
        total_cost REAL NOT NULL DEFAULT 0,
        itinerary_json TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT
    )""",
    # At most one live ticket per passenger; a consented swap first marks the
    # old ticket 'changed' inside the same transaction, so the index permits
    # the replacement.  Parallel duplicate issuance converges on the existing
    # active ticket instead of inserting a second one.
    """CREATE UNIQUE INDEX IF NOT EXISTS ticket_active_passenger
       ON ticket(passenger_id) WHERE status IN ('issued','boarded')""",
    """CREATE INDEX IF NOT EXISTS ticket_passenger ON ticket(passenger_id, id)""",
    """CREATE TABLE IF NOT EXISTS ticket_leg (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket_id INTEGER NOT NULL REFERENCES ticket(id) ON DELETE CASCADE,
        seq INTEGER NOT NULL,
        boat TEXT NOT NULL,
        release INTEGER NOT NULL,
        departure_port TEXT NOT NULL,
        arrival_port TEXT NOT NULL,
        dep INTEGER NOT NULL,
        arr INTEGER NOT NULL,
        scheduled_dep INTEGER NOT NULL,
        scheduled_arr INTEGER NOT NULL,
        carrier TEXT NOT NULL,
        wheelchair_units INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL DEFAULT 'reserved'
            CHECK (status IN ('reserved','boarded','released')),
        boarding_record_id INTEGER,
        UNIQUE(ticket_id, seq)
    )""",
    """CREATE INDEX IF NOT EXISTS ticket_leg_segment
       ON ticket_leg(release, boat, status)""",
    """CREATE TABLE IF NOT EXISTS boarding_record (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        record_key TEXT UNIQUE,
        passenger_id TEXT NOT NULL,
        ticket_id INTEGER REFERENCES ticket(id),
        ticket_ref TEXT,
        boat TEXT NOT NULL,
        release INTEGER,
        sequence INTEGER,
        event_time INTEGER,
        late INTEGER NOT NULL DEFAULT 0,
        matched_leg_id INTEGER,
        receipt_json TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )""",
    """CREATE INDEX IF NOT EXISTS boarding_ticket ON boarding_record(ticket_id)""",
    """CREATE TABLE IF NOT EXISTS change_proposal (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        proposal_ref TEXT UNIQUE,
        batch_ref TEXT,
        passenger_id TEXT NOT NULL,
        old_ticket_id INTEGER NOT NULL REFERENCES ticket(id),
        current_dock TEXT NOT NULL,
        reason TEXT NOT NULL,
        affected_boats TEXT NOT NULL,
        wheelchair_units INTEGER NOT NULL DEFAULT 1,
        itinerary_json TEXT NOT NULL,
        segments_json TEXT NOT NULL,
        cost REAL NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'proposed'
            CHECK (status IN ('proposed','approved','rejected','applied')),
        consent_by TEXT,
        consent_note TEXT,
        new_ticket_id INTEGER REFERENCES ticket(id),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        consented_at TEXT,
        applied_at TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS proposal_ticket ON change_proposal(old_ticket_id)""",
    """CREATE INDEX IF NOT EXISTS proposal_status ON change_proposal(status)""",
)


class CapacityConflict(ValueError):
    """Raised when a reservation would exceed a segment wheelchair cap."""


class SolverBudget(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Small parsing helpers (tolerant of the field aliases counters use)
# ---------------------------------------------------------------------------

def _cap_int(value):
    if type(value) is not int or not 0 <= value <= CAP_LIMIT:
        raise ValueError(f"Wheelchair capacity must be an integer 0–{CAP_LIMIT}")
    return value


def _pid(value, index):
    if value is None:
        return f"P{index + 1}"
    if isinstance(value, bool):
        raise ValueError("Passenger identifier must be a string or number")
    text = str(value).strip()
    if not text or len(text) > 128:
        raise ValueError("Passenger identifier requires 1–128 characters")
    return text


def _first_mapping_value(item, keys):
    for key in keys:
        if key in item and item[key] is not None:
            return item[key]
    return None


def parse_capacity_spec(value):
    """Normalise ``{boat: n}`` / ``[{boat, capacity}]`` / ``[[boat, n]]``."""
    from collections.abc import Mapping

    cap_keys = ("wheelchair_capacity", "capacity", "wheelchair_slots", "slots",
                "seats", "wheelchairs", "wc_capacity")
    boat_keys = ("boat", "sailing", "boat_id", "id")
    out = {}
    if value is None:
        return out
    if isinstance(value, Mapping):
        for boat, cap in value.items():
            out[timetable.name(boat)] = _cap_int(cap)
        return out
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, Mapping):
                boat = _first_mapping_value(item, boat_keys)
                cap = _first_mapping_value(item, cap_keys)
                if boat is None or cap is None:
                    raise ValueError("Capacity entries need boat and capacity")
                out[timetable.name(boat)] = _cap_int(cap)
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                out[timetable.name(item[0])] = _cap_int(item[1])
            else:
                raise ValueError("Capacity entries must be objects or [boat, capacity] pairs")
        return out
    raise ValueError("Capacity specification must be an object or a list")


def common_params(data):
    now = data.get("now", data.get("as_of", data.get("at")))
    if type(now) is not int:
        raise ValueError("now must be an integer service-day minute")
    now = timetable.minute(now)
    horizon = data.get("horizon", 300)
    if type(horizon) is not int or not 1 <= horizon <= 720:
        raise ValueError("horizon must be an integer between 1 and 720")
    max_age = data.get("notice_max_age", data.get("max_age", 90))
    max_age = timetable.minute(max_age, limit=360)
    maximum_risk = data.get("maximum_risk", 1.0)
    if (type(maximum_risk) not in (int, float) or not isfinite(maximum_risk)
            or not 0 <= maximum_risk <= 1):
        raise ValueError("maximum_risk must be between 0 and 1")
    risk_weight = data.get("risk_weight", RISK_WEIGHT)
    if type(risk_weight) not in (int, float) or not isfinite(risk_weight) or risk_weight < 0:
        raise ValueError("risk_weight must be a non-negative number")
    return {"now": now, "horizon": horizon, "max_age": max_age,
            "maximum_risk": float(maximum_risk), "risk_weight": float(risk_weight)}


def _first_present(mapping, keys, default=None):
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def parse_passengers(data):
    raw = _first_present(data, ("passengers", "travelers", "people", "pax", "party", "group"))
    if raw is None and isinstance(data.get("passenger"), dict):
        raw = [data["passenger"]]
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_PASSENGERS:
        raise ValueError(f"passengers must be a list of 1–{MAX_PASSENGERS} objects")
    batch_origin = _first_present(data, ("origin", "from", "origin_port"))
    batch_destination = _first_present(data, ("destination", "to", "destination_port"))
    passengers = []
    seen = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"Passenger {index + 1} must be an object")
        raw_pid = _first_present(item, ("passenger_id", "id", "pax_id", "name"),
                                  default=index)
        pid = _pid(raw_pid, index)
        if pid in seen:
            raise ValueError(f"Duplicate passenger identifier: {pid}")
        seen.add(pid)
        origin = _first_present(item, ("origin", "from", "origin_port")) or batch_origin
        destination = (_first_present(item, ("destination", "to", "destination_port"))
                       or batch_destination)
        if origin is None or destination is None:
            raise ValueError(f"Passenger {pid} needs origin and destination")
        origin, destination = timetable.name(origin), timetable.name(destination)
        if origin == destination:
            raise ValueError(f"Passenger {pid} origin and destination must differ")
        units = _first_present(item, ("wheelchair_units", "wheelchairs",
                                      "wheelchair_slots", "slots", "seats"))
        if units is None:
            flag = _first_present(item, ("needs_wheelchair", "wheelchair", "accessible"))
            units = 1 if flag is not False and flag != 0 else 0
        if type(units) is not int or not 0 <= units <= 8:
            raise ValueError(f"Passenger {pid} wheelchair units must be an integer 0–8")
        accessible = item.get("accessible", True)
        if type(accessible) is not bool:
            raise ValueError(f"Passenger {pid} accessible must be a boolean")
        client_ref = _first_present(item, ("ticket_ref", "ticket_no", "booking_ref", "ref"))
        if client_ref is not None:
            client_ref = timetable.name(client_ref)
        name_value = _first_present(item, ("passenger_name", "name"))
        if name_value is not None:
            name_value = timetable.name(name_value)
        passengers.append({
            "passenger_id": pid, "name": name_value, "origin": origin,
            "destination": destination, "wheelchair_units": units,
            "accessible": accessible, "ticket_ref": client_ref,
        })
    return passengers


# ---------------------------------------------------------------------------
# Capacity configuration and occupancy
# ---------------------------------------------------------------------------

def resolve_capacities(db, release, data):
    """Stored caps then request overrides; returns ``(caps, default)``."""
    caps = {}
    for row in db.execute(
            "SELECT boat, wheelchair_capacity FROM wc_capacity WHERE release=?", (release,)):
        caps[row["boat"]] = int(row["wheelchair_capacity"])
    default = None
    row = db.execute("SELECT default_capacity FROM wc_policy WHERE release=?",
                     (release,)).fetchone()
    if row is not None and row["default_capacity"] is not None:
        default = int(row["default_capacity"])
    if isinstance(data, Mapping):
        for key in ("capacities", "wheelchair_capacities", "capacity_map",
                    "segments", "wheelchair_segments", "slots", "wheelchair_slots"):
            if data.get(key) is not None:
                caps.update(parse_capacity_spec(data[key]))
        for key in ("default_capacity", "default_wheelchair_capacity",
                    "wheelchair_default_capacity"):
            if data.get(key) is not None:
                default = _cap_int(data[key])
        bare = data.get("wheelchair_capacity")
        if type(bare) is int:
            default = _cap_int(bare)
    return caps, default


def cap_for(caps, default, boat):
    return caps.get(boat, default)


def occupied_map(db, release):
    """Wheelchair units currently consumed by live ticket legs per boat."""
    return {row["boat"]: int(row["used"]) for row in db.execute(
        """SELECT boat, COALESCE(SUM(wheelchair_units), 0) AS used
           FROM ticket_leg
           WHERE release=? AND status IN ('reserved','boarded')
           GROUP BY boat""", (release,))}


def boat_index(db, release):
    return {
        boat: {"origin": origin, "destination": destination, "dep": dep,
               "arr": arr, "carrier": carrier}
        for boat, origin, destination, dep, arr, carrier in db.execute(
            """SELECT boat,departure_port,arrival_port,dep,arr,carrier
               FROM sailing WHERE release=?""", (release,))
    }


def capture_upload_capacities(db, release, rows):
    """Pick up optional wheelchair capacity fields on uploaded sailing rows."""
    if not isinstance(rows, list):
        return 0
    captured = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        boat = row.get("boat")
        cap = _first_present(row, ("wheelchair_capacity", "wheelchair_slots",
                                   "accessible_capacity", "wc_capacity"))
        if boat is None or cap is None:
            continue
        if type(cap) is not int or not 0 <= cap <= CAP_LIMIT:
            continue
        db.execute(
            """INSERT INTO wc_capacity(release,boat,wheelchair_capacity)
               VALUES(?,?,?)
               ON CONFLICT(release,boat) DO UPDATE SET
                   wheelchair_capacity=excluded.wheelchair_capacity,
                   updated_at=CURRENT_TIMESTAMP""",
            (release, timetable.name(boat), cap))
        captured += 1
    return captured


def set_capacity(db, data):
    release = data.get("release")
    if release is None:
        release = timetable.active_release(db)
    if type(release) is not int or release < 1:
        raise ValueError("An active schedule release is required")
    timetable.require_stage(db, release)
    spec = None
    for key in ("capacities", "wheelchair_capacities", "capacity_map", "segments",
               "wheelchair_segments", "slots"):
        if data.get(key) is not None:
            spec = parse_capacity_spec(data[key])
            break
    if spec is None and data.get("boat") is not None:
        spec = parse_capacity_spec([{
            "boat": data["boat"],
            "wheelchair_capacity": data.get("wheelchair_capacity",
                                             data.get("capacity"))}])
    if spec is None:
        raise ValueError("Supply capacities as a map, a list of segments, or boat+capacity")
    for boat, cap in spec.items():
        db.execute(
            """INSERT INTO wc_capacity(release,boat,wheelchair_capacity)
               VALUES(?,?,?)
               ON CONFLICT(release,boat) DO UPDATE SET
                   wheelchair_capacity=excluded.wheelchair_capacity,
                   updated_at=CURRENT_TIMESTAMP""",
            (release, boat, cap))
    default = data.get("default_capacity", data.get("default_wheelchair_capacity"))
    if default is not None:
        default = _cap_int(default)
        db.execute(
            """INSERT INTO wc_policy(release,default_capacity) VALUES(?,?)
               ON CONFLICT(release) DO UPDATE SET
                   default_capacity=excluded.default_capacity,
                   updated_at=CURRENT_TIMESTAMP""",
            (release, default))
    caps, current_default = resolve_capacities(db, release, {})
    return {"release": release, "capacities": spec, "all_capacities": caps,
            "default_capacity": current_default, "segments": [
                {"boat": boat, "wheelchair_capacity": cap}
                for boat, cap in sorted(spec.items())]}


def capacity_report(db, data):
    release = data.get("release") or timetable.active_release(db)
    if release is None:
        return {"release": None, "segments": []}
    caps, default = resolve_capacities(db, release, data)
    occupied = occupied_map(db, release)
    index = boat_index(db, release)
    boats = sorted(set(index) | set(caps) | set(occupied))
    segments = []
    for boat in boats:
        cap = cap_for(caps, default, boat)
        used = occupied.get(boat, 0)
        meta = index.get(boat, {})
        segments.append({
            "release": release, "boat": boat,
            "departure_port": meta.get("origin"), "arrival_port": meta.get("destination"),
            "scheduled_departure": meta.get("dep"), "scheduled_arrival": meta.get("arr"),
            "carrier": meta.get("carrier"),
            "wheelchair_capacity": cap, "capacity": cap,
            "occupied": used, "reserved": used,
            "remaining": (cap - used) if cap is not None else None,
        })
    return {"release": release, "default_capacity": default, "segments": segments}


# ---------------------------------------------------------------------------
# Candidate recall (reuses the live snapshot, transfer rules and cost model)
# ---------------------------------------------------------------------------

def build_options(db, release, passenger, common, boat_index_cache=None):
    """All ranked legal itineraries for one passenger with segment demand."""
    index = boat_index_cache if boat_index_cache is not None else boat_index(db, release)
    query = journeys.Query.parse({
        "origin": passenger["origin"], "destination": passenger["destination"],
        "now": common["now"], "horizon": common["horizon"],
        "notice_max_age": common["max_age"],
        "maximum_risk": common["maximum_risk"], "limit": MAX_CANDIDATES,
        "accessible": passenger["accessible"],
    })
    recall = journeys.Recall(db, release, query)
    options = []
    for cand in recall.candidates():
        legs = []
        usage = Counter()
        for leg in cand["legs"]:
            enriched = dict(leg)
            enriched["release"] = release
            meta = index.get(leg["sailing"])
            if meta:
                enriched["scheduled_departure"] = meta["dep"]
                enriched["scheduled_arrival"] = meta["arr"]
                enriched["carrier"] = meta["carrier"]
            legs.append(enriched)
            usage[leg["sailing"]] += passenger["wheelchair_units"]
        itinerary = dict(cand)
        itinerary["legs"] = legs
        itinerary["release"] = release
        if common["risk_weight"] != RISK_WEIGHT and cand.get("transfer"):
            duration = cand["arrival"] - cand["departure"]
            itinerary["cost"] = round(
                duration + common["risk_weight"] * cand["transfer"]["missed_risk"], 5)
        options.append({
            "key": cand["key"], "cost": float(itinerary["cost"]),
            "arrival": cand["arrival"], "departure": cand["departure"],
            "itinerary": itinerary, "usage": dict(usage),
        })
    options.sort(key=lambda option: (option["cost"], option["arrival"], option["key"]))
    return options, dict(recall.rejected)


# ---------------------------------------------------------------------------
# Exact lexicographic optimizer: max served, then minimum total cost
# ---------------------------------------------------------------------------

def optimize_batch(passenger_options, caps, default_cap, baseline):
    """Branch-and-bound DFS over each passenger's ranked options plus None.

    ``passenger_options`` is a list aligned with passengers; each entry is the
    list of candidate option dicts (already cost-ranked).  Returns
    ``{"choice": [option|None, ...], "served": int, "total_cost": float,
    "solver": "exact"|"greedy_fallback", "nodes": int}``.
    """
    n = len(passenger_options)
    suffix_min = [0.0] * (n + 1)
    for i in range(n - 1, -1, -1):
        cheapest = min((o["cost"] for o in passenger_options[i]), default=0.0)
        suffix_min[i] = suffix_min[i + 1] + cheapest

    best = {"unserved": n + 1, "cost": float("inf"), "choice": [None] * n}
    occupancy = dict(baseline)
    choice = [None] * n
    state = {"nodes": 0}
    node_budget = 3_000_000

    def fits(option):
        for boat, units in option["usage"].items():
            cap = cap_for(caps, default_cap, boat)
            if cap is not None and occupancy.get(boat, 0) + units > cap:
                return False
        return True

    def dfs(i, served, cost):
        state["nodes"] += 1
        if state["nodes"] > node_budget:
            raise SolverBudget
        processed_unserved = i - served
        if processed_unserved > best["unserved"]:
            return
        # If the processed prefix already ties the best unserved count, every
        # remaining passenger must be served to keep the lexicographic order;
        # the suffix cheapest costs are a sound lower bound on spend.
        if (processed_unserved == best["unserved"]
                and cost + suffix_min[i] > best["cost"] + 1e-9):
            return
        if i == n:
            unserved = n - served
            if (unserved < best["unserved"]
                    or (unserved == best["unserved"] and cost < best["cost"] - 1e-9)):
                best["unserved"] = unserved
                best["cost"] = cost
                best["choice"] = choice.copy()
            return
        for option in passenger_options[i]:
            if not fits(option):
                continue
            for boat, units in option["usage"].items():
                occupancy[boat] = occupancy.get(boat, 0) + units
            choice[i] = option
            dfs(i + 1, served + 1, round(cost + option["cost"], 5))
            for boat, units in option["usage"].items():
                occupancy[boat] = occupancy.get(boat, 0) - units
                if occupancy[boat] == 0:
                    del occupancy[boat]
            choice[i] = None
        choice[i] = None  # leave this passenger unserved
        dfs(i + 1, served, cost)

    try:
        dfs(0, 0, 0.0)
        if best["cost"] == float("inf"):
            raise SolverBudget
        return {"choice": best["choice"], "served": n - best["unserved"],
                "total_cost": round(best["cost"], 5), "solver": "exact",
                "nodes": state["nodes"]}
    except SolverBudget:
        return greedy_fallback(passenger_options, caps, default_cap, baseline)


def greedy_fallback(passenger_options, caps, default_cap, baseline):
    """Deterministic capacity-aware greedy used only for unusually large batches."""
    occupancy = dict(baseline)
    choice = []
    served = 0
    total = 0.0
    for options in passenger_options:
        picked = None
        for option in options:
            ok = True
            for boat, units in option["usage"].items():
                cap = cap_for(caps, default_cap, boat)
                if cap is not None and occupancy.get(boat, 0) + units > cap:
                    ok = False
                    break
            if ok:
                picked = option
                break
        choice.append(picked)
        if picked is not None:
            served += 1
            total = round(total + picked["cost"], 5)
            for boat, units in picked["usage"].items():
                occupancy[boat] = occupancy.get(boat, 0) + units
    return {"choice": choice, "served": served, "total_cost": total,
            "solver": "greedy_fallback", "nodes": 0}


# ---------------------------------------------------------------------------
# Batch planning (the whole-batch interface)
# ---------------------------------------------------------------------------

def _segment_report(release, caps, default_cap, index, baseline, chosen):
    allocated = Counter()
    passengers_by_boat = {}
    for passenger, option in chosen:
        if option is None:
            continue
        pid = passenger["passenger_id"]
        for boat, units in option["usage"].items():
            allocated[boat] += units
            passengers_by_boat.setdefault(boat, []).append(pid)
    boats = sorted(set(caps) | set(allocated) | set(baseline))
    segments = []
    for boat in boats:
        cap = cap_for(caps, default_cap, boat)
        before = baseline.get(boat, 0)
        used = allocated.get(boat, 0)
        meta = index.get(boat, {})
        segments.append({
            "release": release, "boat": boat,
            "departure_port": meta.get("origin"), "arrival_port": meta.get("destination"),
            "scheduled_departure": meta.get("dep"), "scheduled_arrival": meta.get("arr"),
            "carrier": meta.get("carrier"),
            "wheelchair_capacity": cap, "capacity": cap,
            "occupied_before": before, "reserved_before": before,
            "allocated": used, "allocated_units": used,
            "occupied_after": before + used,
            "remaining": (cap - before - used) if cap is not None else None,
            "passengers": passengers_by_boat.get(boat, []),
        })
    return segments, allocated


def build_batch_plan(db, data):
    """Compute the optimal whole-batch plan without persisting anything."""
    if not isinstance(data, Mapping):
        raise ValueError("Batch request must be a JSON object")
    release = timetable.active_release(db)
    empty_summary = {"passengers": 0, "total_passengers": 0, "served": 0,
                     "served_count": 0, "unserved": 0, "unserved_count": 0,
                     "total_cost": 0.0, "cost": 0.0, "wheelchair_slot_legs": 0}
    if release is None:
        return {"release": None, "status": "schedule_unavailable",
                "passengers": [], "arrangements": [], "assignments": [],
                "unserved": [], "segments": [], "keys": [],
                "summary": empty_summary, "total_cost": 0.0, "suppressed": {},
                "objective": None}
    common = common_params(data)
    passengers = parse_passengers(data)
    caps, default_cap = resolve_capacities(db, release, data)
    baseline = occupied_map(db, release)
    index = boat_index(db, release)

    passenger_options = []
    suppressed = Counter()
    for passenger in passengers:
        options, rejected = build_options(db, release, passenger, common, index)
        passenger_options.append(options)
        suppressed.update(rejected)

    result = optimize_batch(passenger_options, caps, default_cap, baseline)
    choice = result["choice"]

    entries = []
    assignments = []
    unserved = []
    total_cost = 0.0
    slot_legs = 0
    for i, passenger in enumerate(passengers):
        option = choice[i]
        entry = {
            "passenger_id": passenger["passenger_id"],
            "name": passenger["name"],
            "origin": passenger["origin"],
            "destination": passenger["destination"],
            "wheelchair_units": passenger["wheelchair_units"],
            "accessible": passenger["accessible"],
            "ticket_ref": passenger["ticket_ref"],
            "served": option is not None,
        }
        if option is None:
            reason = ("wheelchair_capacity" if passenger_options[i]
                      else "no_feasible_itinerary")
            entry.update({"reason": reason, "itinerary": None, "key": None,
                          "cost": 0.0, "departure": None, "arrival": None})
            unserved.append({"passenger_id": passenger["passenger_id"],
                             "name": passenger["name"], "origin": passenger["origin"],
                             "destination": passenger["destination"], "reason": reason})
        else:
            itinerary = option["itinerary"]
            entry.update({"reason": None, "itinerary": itinerary, "key": option["key"],
                          "cost": option["cost"], "departure": option["departure"],
                          "arrival": option["arrival"]})
            assignments.append({
                "passenger_id": passenger["passenger_id"], "name": passenger["name"],
                "origin": passenger["origin"], "destination": passenger["destination"],
                "wheelchair_units": passenger["wheelchair_units"],
                "accessible": passenger["accessible"], "key": option["key"],
                "cost": option["cost"], "departure": option["departure"],
                "arrival": option["arrival"], "itinerary": itinerary,
                "ticket_ref": passenger["ticket_ref"],
            })
            total_cost = round(total_cost + option["cost"], 5)
            slot_legs += passenger["wheelchair_units"] * len(itinerary["legs"])
        entries.append(entry)

    segments, _ = _segment_report(
        release, caps, default_cap, index, baseline,
        [(passengers[i], choice[i]) for i in range(len(passengers))])

    served = result["served"]
    n = len(passengers)
    status = "ok" if served == n else ("partial" if served else "no_service")
    summary = {
        "passengers": n, "total_passengers": n,
        "served": served, "served_count": served,
        "unserved": n - served, "unserved_count": n - served,
        "total_cost": result["total_cost"], "cost": result["total_cost"],
        "wheelchair_slot_legs": slot_legs, "segments_used": sum(
            1 for segment in segments if segment["allocated"]),
    }
    return {
        "release": release, "as_of": common["now"], "status": status,
        "passengers": entries, "arrangements": entries,
        "assignments": assignments, "unserved": unserved,
        "segments": segments,
        "keys": [item["key"] for item in assignments],
        "passenger_keys": [{"passenger_id": item["passenger_id"], "key": item["key"]}
                           for item in assignments],
        "summary": summary, "total_cost": result["total_cost"], "cost": result["total_cost"],
        "served": served, "served_count": served, "total_passengers": n,
        "unserved_count": n - served,
        "suppressed": dict(suppressed),
        "objective": {"first": "maximise_served", "then": "minimise_total_cost",
                      "solver": result["solver"], "nodes": result["nodes"],
                      "max_served": served, "min_total_cost": result["total_cost"]},
    }


def _store_plan(db, data, plan):
    batch_ref = data.get("batch_ref", data.get("plan_ref"))
    if batch_ref is not None:
        batch_ref = timetable.name(batch_ref)
    cursor = db.execute(
        """INSERT INTO batch_plan(batch_ref,release,as_of,status,passenger_count,
               served_count,total_cost,payload_json,plan_json)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (batch_ref, plan["release"], plan.get("as_of", 0), plan["status"],
         plan["total_passengers"], plan["served_count"], plan["total_cost"],
         json.dumps(data, ensure_ascii=False, allow_nan=False, default=str),
         json.dumps(plan, ensure_ascii=False, allow_nan=False)))
    batch_id = cursor.lastrowid
    if batch_ref is None:
        batch_ref = f"B{batch_id}"
        db.execute("UPDATE batch_plan SET batch_ref=? WHERE id=?", (batch_ref, batch_id))
    return batch_id, batch_ref


def load_stored_plan(db, ref):
    if isinstance(ref, str) and ref.startswith("B") and ref[1:].isdigit():
        row = db.execute("SELECT * FROM batch_plan WHERE id=?", (int(ref[1:]),)).fetchone()
    elif type(ref) is int:
        row = db.execute("SELECT * FROM batch_plan WHERE id=?", (ref,)).fetchone()
    else:
        row = db.execute("SELECT * FROM batch_plan WHERE batch_ref=?",
                         (timetable.name(ref),)).fetchone()
    if row is None:
        raise ValueError(f"Batch plan {ref} not found")
    return row, json.loads(row["plan_json"])


def plan_batch(db, data):
    """Action: compute the whole-batch arrangement and persist the plan."""
    plan = build_batch_plan(db, data)
    batch_id, batch_ref = (None, data.get("batch_ref"))
    if plan["release"] is not None and data.get("persist", True):
        batch_id, batch_ref = _store_plan(db, data, plan)
    result = dict(plan)
    result.update({"batch_id": batch_id, "batch_ref": batch_ref,
                   "issued": False, "tickets": []})
    # Nested alias copies so callers reading result["plan"]/result["batch"]
    # see the same arrangement without creating a circular reference.
    nested = dict(result)
    result["plan"] = nested
    result["batch"] = nested
    return result


# ---------------------------------------------------------------------------
# Tickets and atomic slot reservation
# ---------------------------------------------------------------------------

def ticket_dict(db, row):
    if row is None:
        return None
    data = dict(row)
    try:
        itinerary = json.loads(data.get("itinerary_json") or "{}")
    except (ValueError, TypeError):
        itinerary = {}
    legs = [dict(leg) for leg in db.execute(
        "SELECT * FROM ticket_leg WHERE ticket_id=? ORDER BY seq", (data["id"],))]
    replaced_by = db.execute(
        "SELECT id,ticket_ref,status FROM ticket WHERE replaces_ticket_id=?",
        (data["id"],)).fetchone()
    boarding_count = sum(1 for leg in legs if leg["status"] == "boarded")
    return {
        "ticket_id": data["id"], "id": data["id"],
        "ticket_ref": data["ticket_ref"], "ref": data["ticket_ref"],
        "ticket_no": data["ticket_ref"], "ticket_number": data["ticket_ref"],
        "request_key": data["request_key"], "batch_ref": data["batch_ref"],
        "passenger_id": data["passenger_id"], "passenger": data["passenger_id"],
        "passenger_name": data["passenger_name"], "name": data["passenger_name"],
        "origin": data["origin"], "destination": data["destination"],
        "accessible": bool(data["accessible"]),
        "wheelchair_units": data["wheelchair_units"],
        "status": data["status"],
        "total_cost": data["total_cost"], "cost": data["total_cost"],
        "itinerary": itinerary, "key": itinerary.get("key"),
        "legs": [ticket_leg_dict(leg) for leg in legs],
        "segments": [{"boat": leg["boat"], "release": leg["release"],
                      "status": leg["status"], "wheelchair_units": leg["wheelchair_units"]}
                     for leg in legs],
        "boarded_legs": boarding_count, "leg_count": len(legs),
        "replaces_ticket_id": data["replaces_ticket_id"],
        "replaced_by_ticket_id": replaced_by["id"] if replaced_by else None,
        "replaced_by_ref": replaced_by["ticket_ref"] if replaced_by else None,
        "change_proposal_id": data["change_proposal_id"],
        "created_at": data["created_at"], "updated_at": data["updated_at"],
    }


def ticket_leg_dict(row):
    return {
        "seq": row["seq"], "boat": row["boat"], "sailing": row["boat"],
        "release": row["release"],
        "origin": row["departure_port"], "departure_port": row["departure_port"],
        "destination": row["arrival_port"], "arrival_port": row["arrival_port"],
        "departure": row["dep"], "arrival": row["arr"],
        "scheduled_departure": row["scheduled_dep"],
        "scheduled_arrival": row["scheduled_arr"],
        "carrier": row["carrier"],
        "wheelchair_units": row["wheelchair_units"], "status": row["status"],
        "boarding_record_id": row["boarding_record_id"],
    }


def active_ticket_for_passenger(db, passenger_id):
    return db.execute(
        """SELECT * FROM ticket WHERE passenger_id=?
           AND status IN ('issued','boarded') ORDER BY id DESC LIMIT 1""",
        (str(passenger_id),)).fetchone()


def insert_ticket(db, release, passenger, itinerary, units, *,
                  client_ref=None, request_key=None, batch_ref=None,
                  replaces=None, proposal_id=None, status="issued"):
    """Insert one ticket and its legs; returns the new ticket id."""
    legs = itinerary.get("legs") or []
    if not legs:
        raise ValueError("Ticket itinerary has no legs")
    origin = passenger.get("origin") or legs[0].get("origin") or legs[0].get("departure_port")
    destination = (passenger.get("destination") or legs[-1].get("destination")
                  or legs[-1].get("arrival_port"))
    accessible = 1 if passenger.get("accessible", True) else 0
    cursor = db.execute(
        """INSERT INTO ticket(ticket_ref,request_key,batch_ref,passenger_id,
               passenger_name,origin,destination,accessible,wheelchair_units,status,
               replaces_ticket_id,change_proposal_id,total_cost,itinerary_json)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (client_ref, request_key, batch_ref, str(passenger["passenger_id"]),
         passenger.get("name"), timetable.name(origin), timetable.name(destination),
         accessible, int(units), status, replaces, proposal_id,
         float(itinerary.get("cost", 0.0) or 0.0),
         json.dumps(itinerary, ensure_ascii=False, allow_nan=False)))
    ticket_id = cursor.lastrowid
    if client_ref is None:
        db.execute("UPDATE ticket SET ticket_ref=? WHERE id=?",
                   (f"T{ticket_id}", ticket_id))
    for seq, leg in enumerate(legs, 1):
        scheduled_dep = leg.get("scheduled_departure", leg.get("departure"))
        scheduled_arr = leg.get("scheduled_arrival", leg.get("arrival"))
        db.execute(
            """INSERT INTO ticket_leg(ticket_id,seq,boat,release,departure_port,
                   arrival_port,dep,arr,scheduled_dep,scheduled_arr,carrier,
                   wheelchair_units,status)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?, 'reserved')""",
            (ticket_id, seq, leg["sailing"] or leg["boat"],
             leg.get("release", release),
             leg.get("origin") or leg.get("departure_port"),
             leg.get("destination") or leg.get("arrival_port"),
             int(leg["departure"]), int(leg["arrival"]),
             int(scheduled_dep), int(scheduled_arr),
             leg.get("carrier", ""), int(units)))
    return ticket_id


def assert_capacity(db, release, caps, default_cap, demands, *, extra_occupied=None):
    """Demands: mapping boat -> units requested by new tickets."""
    occupied = dict(occupied_map(db, release))
    if extra_occupied:
        for boat, units in extra_occupied.items():
            occupied[boat] = occupied.get(boat, 0) + units
    for boat, units in demands.items():
        cap = cap_for(caps, default_cap, boat)
        if cap is not None and occupied.get(boat, 0) + units > cap:
            raise CapacityConflict(
                f"wheelchair_capacity_exceeded: segment {boat} has {cap} wheelchair "
                f"slot(s), {occupied.get(boat, 0)} occupied and {units} requested")


def _plan_from_payload(db, data):
    """Resolve the arrangement to issue from any supported request shape."""
    if data.get("batch_id") is not None or data.get("plan_id") is not None:
        ref = data.get("batch_id", data.get("plan_id"))
        _, plan = load_stored_plan(db, ref)
        return plan
    for key in ("plan", "batch", "arrangement"):
        value = data.get(key)
        if isinstance(value, Mapping) and value.get("passengers"):
            return value
    raw_passengers = data.get("passengers", data.get("travelers", data.get("people")))
    if isinstance(raw_passengers, list) and raw_passengers:
        first = raw_passengers[0] if isinstance(raw_passengers[0], Mapping) else {}
        if "itinerary" in first or "served" in first:
            return data  # the payload itself is a plan-shaped result
        return build_batch_plan(db, data)
    if isinstance(data.get("assignments"), list):
        return _plan_from_assignments(db, data)
    raise ValueError("issue-tickets requires passengers, a plan, batch_id, or assignments")


def _plan_from_assignments(db, data):
    release = timetable.active_release(db)
    if release is None:
        raise ValueError("An active schedule is required")
    common = common_params(data)
    index = boat_index(db, release)
    entries = []
    for item in data["assignments"]:
        if not isinstance(item, Mapping):
            raise ValueError("Each assignment must be an object")
        pid = _pid(item.get("passenger_id", item.get("id")), len(entries))
        units = item.get("wheelchair_units", 1)
        if type(units) is not int or not 0 <= units <= 8:
            raise ValueError("wheelchair_units must be an integer 0–8")
        itinerary = item.get("itinerary")
        if itinerary is None:
            key = item.get("key")
            if not key:
                raise ValueError("Assignment needs an itinerary or key")
            origin = item.get("origin", data.get("origin"))
            destination = item.get("destination", data.get("destination"))
            pseudo = {"passenger_id": pid, "origin": origin, "destination": destination,
                      "accessible": item.get("accessible", True), "wheelchair_units": units}
            options, _ = build_options(db, release, pseudo, common, index)
            match = next((option["itinerary"] for option in options
                          if option["key"] == key), None)
            if match is None:
                raise ValueError(f"No legal itinerary {key} for passenger {pid}")
            itinerary = match
        entries.append({
            "passenger_id": pid, "name": item.get("name"),
            "origin": item.get("origin") or itinerary["legs"][0]["origin"],
            "destination": item.get("destination") or itinerary["legs"][-1]["destination"],
            "wheelchair_units": units, "accessible": item.get("accessible", True),
            "ticket_ref": item.get("ticket_ref"), "served": True,
            "itinerary": itinerary, "key": itinerary.get("key"),
            "cost": itinerary.get("cost", 0.0),
        })
    return {"release": release, "passengers": entries, "segments": data.get("segments", []),
            "summary": {"passengers": len(entries), "served": len(entries)},
            "total_cost": round(sum(float(e["cost"]) for e in entries), 5)}


def issue_tickets(db, data):
    """Atomically issue the whole batch and reserve every wheelchair slot."""
    if not isinstance(data, Mapping):
        raise ValueError("Ticket request must be a JSON object")
    release = timetable.active_release(db)
    if release is None:
        raise ValueError("An active schedule is required")
    plan = _plan_from_payload(db, data)
    plan_release = plan.get("release") or release
    caps, default_cap = resolve_capacities(db, plan_release, data)
    for segment in plan.get("segments", []):
        if segment.get("capacity") is not None:
            caps.setdefault(segment["boat"], segment["capacity"])

    request_key = data.get("request_id", data.get("idempotency_key",
                           data.get("idem_key", data.get("issue_key"))))
    batch_ref = data.get("batch_ref", plan.get("batch_ref"))

    tickets = []
    new_ticket_ids = set()
    reused_passengers = []
    demands = Counter()
    pending = []
    for entry in plan.get("passengers", []):
        pid = str(entry["passenger_id"])
        units = int(entry.get("wheelchair_units", 1) or 1)
        # Idempotency first: a retry of the same batch (or a second counter
        # serving the same passenger) finds the live ticket and never reserves
        # the segment twice, even if the freshly recomputed plan now reports
        # the slots as consumed by that very ticket.
        existing = active_ticket_for_passenger(db, pid)
        client_ref = entry.get("ticket_ref")
        if existing is None and client_ref:
            collision = db.execute(
                "SELECT * FROM ticket WHERE ticket_ref=?", (str(client_ref),)).fetchone()
            if collision is not None:
                existing = collision
        if existing is not None:
            tickets.append(ticket_dict(db, existing))
            reused_passengers.append(pid)
            continue
        itinerary = entry.get("itinerary")
        if not entry.get("served", True) or not isinstance(itinerary, Mapping) \
                or not itinerary.get("legs"):
            continue
        for leg in itinerary["legs"]:
            demands[leg["sailing"] or leg["boat"]] += units
        pending.append((entry, itinerary, units, client_ref))

    # Durable capacity gate before any insert; the BEGIN IMMEDIATE write
    # transaction serialises concurrent counters, so this count is current.
    assert_capacity(db, plan_release, caps, default_cap, demands)

    for entry, itinerary, units, client_ref in pending:
        ticket_id = insert_ticket(
            db, plan_release, entry, itinerary, units,
            client_ref=client_ref, request_key=request_key, batch_ref=batch_ref)
        new_ticket_ids.add(ticket_id)
        row = db.execute("SELECT * FROM ticket WHERE id=?", (ticket_id,)).fetchone()
        rendered = ticket_dict(db, row)
        rendered["created"] = True
        tickets.append(rendered)

    for ticket in tickets:
        ticket.setdefault("created", ticket["ticket_id"] in new_ticket_ids)

    report = capacity_report(db, {"release": plan_release})
    created_count = len(new_ticket_ids)
    return {
        "created": created_count > 0,
        "created_count": created_count,
        "reused_count": len(reused_passengers),
        "reused_passengers": reused_passengers,
        "tickets": tickets,
        "ticket_ids": [ticket["ticket_id"] for ticket in tickets],
        "ticket_refs": [ticket["ticket_ref"] for ticket in tickets],
        "segments": report["segments"],
        "capacity": report["segments"],
        "summary": {"tickets": len(tickets), "created": created_count,
                    "reused": len(reused_passengers)},
        "status": "issued" if tickets else "nothing_to_issue",
    }


# ---------------------------------------------------------------------------
# Boarding records (late records are honoured against reserved slots)
# ---------------------------------------------------------------------------

def boarding_dict(row):
    data = dict(row)
    return {
        "boarding_id": data["id"], "id": data["id"],
        "record_id": data["record_key"], "passenger_id": data["passenger_id"],
        "ticket_id": data["ticket_id"], "ticket_ref": data["ticket_ref"],
        "boat": data["boat"], "sailing": data["boat"], "release": data["release"],
        "sequence": data["sequence"], "event_time": data["event_time"],
        "late": bool(data["late"]), "matched_leg_id": data["matched_leg_id"],
        "created_at": data["created_at"],
    }


def _resolve_ticket(db, ref, passenger_id):
    if ref is not None:
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            row = db.execute("SELECT * FROM ticket WHERE id=?", (int(ref),)).fetchone()
            if row:
                return row
        if isinstance(ref, str) and ref.startswith("T") and ref[1:].isdigit():
            row = db.execute("SELECT * FROM ticket WHERE id=?", (int(ref[1:]),)).fetchone()
            if row:
                return row
        row = db.execute("SELECT * FROM ticket WHERE ticket_ref=?", (str(ref),)).fetchone()
        if row:
            return row
    if passenger_id is not None:
        return active_ticket_for_passenger(db, passenger_id)
    return None


def apply_boarding(db, record, batch_now=None):
    if not isinstance(record, Mapping):
        raise ValueError("Boarding record must be an object")
    record_key = record.get("record_id", record.get("id",
                   record.get("boarding_id", record.get("event_id"))))
    if record_key is not None:
        record_key = str(record_key)
        previous = db.execute(
            "SELECT * FROM boarding_record WHERE record_key=?", (record_key,)).fetchone()
        if previous is not None:
            return {"accepted": False, "reason": "duplicate", "record_id": record_key,
                    "boarding": boarding_dict(previous)}
    pid = record.get("passenger_id", record.get("passenger", record.get("pax_id")))
    pid = str(pid) if pid is not None else None
    boat = timetable.name(record.get("boat", record.get("sailing",
                                   record.get("boat_id"))))
    ticket_ref = record.get("ticket_id", record.get("ticket_ref",
                             record.get("ticket", record.get("ticket_no"))))
    ticket = _resolve_ticket(db, ticket_ref, pid)
    if ticket is None:
        raise ValueError(f"No active ticket matches boarding record for {boat}")
    pid = pid or ticket["passenger_id"]
    leg = db.execute(
        """SELECT * FROM ticket_leg WHERE ticket_id=? AND boat=?
           AND status!='released' ORDER BY seq LIMIT 1""",
        (ticket["id"], boat)).fetchone()
    if leg is None:
        raise ValueError(f"Ticket {ticket['ticket_ref']} has no reserved segment {boat}")

    event_time = record.get("received", record.get("at", record.get("time",
                                 record.get("recorded_at", record.get("event_time")))))
    if event_time is not None:
        event_time = timetable.minute(event_time)
    sequence = record.get("sequence")
    if sequence is not None and (type(sequence) is not int or sequence < 1):
        raise ValueError("Boarding sequence must be a positive integer")
    explicit_late = record.get("late")
    late = 1 if explicit_late is True else 0
    if event_time is not None and event_time > leg["dep"]:
        late = 1  # a record arriving after the (operational) departure is late
    elif batch_now is not None and event_time is None and batch_now > leg["dep"]:
        late = 1

    already_boarded = leg["status"] == "boarded"
    cursor = db.execute(
        """INSERT INTO boarding_record(record_key,passenger_id,ticket_id,ticket_ref,
               boat,release,sequence,event_time,late,matched_leg_id,receipt_json)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (record_key, pid, ticket["id"], ticket["ticket_ref"], boat, leg["release"],
         sequence, event_time, late, leg["id"],
         json.dumps({"late": bool(late), "already_boarded": already_boarded},
                    ensure_ascii=False)))
    boarding_id = cursor.lastrowid
    db.execute("UPDATE ticket_leg SET status='boarded', boarding_record_id=? WHERE id=?",
               (boarding_id, leg["id"]))
    if ticket["status"] == "issued":
        db.execute("UPDATE ticket SET status='boarded', updated_at=CURRENT_TIMESTAMP WHERE id=?",
                   (ticket["id"],))
    row = db.execute("SELECT * FROM boarding_record WHERE id=?", (boarding_id,)).fetchone()
    rendered = boarding_dict(row)
    return {"accepted": True, "record_id": record_key or f"B{boarding_id}",
            "boarding_id": boarding_id, "boarding": rendered,
            "passenger_id": pid, "ticket_ref": ticket["ticket_ref"], "boat": boat,
            "status": "boarded", "late": bool(late), "already_boarded": already_boarded}


def record_boarding(db, data):
    if not isinstance(data, Mapping):
        raise ValueError("Boarding request must be a JSON object")
    records = data.get("boardings", data.get("records", data.get("events")))
    if records is None:
        records = [data] if ("boat" in data or "sailing" in data) else None
    if not isinstance(records, list) or not 1 <= len(records) <= MAX_BOARDINGS:
        raise ValueError(f"boardings must be a list of 1–{MAX_BOARDINGS} records")
    batch_now = data.get("now", data.get("as_of"))
    if batch_now is not None:
        batch_now = timetable.minute(batch_now)
    receipts = []
    rejected = []
    for offset, record in enumerate(records):
        try:
            receipts.append(apply_boarding(db, record, batch_now))
        except (KeyError, TypeError, ValueError) as exc:
            rejected.append({"row": offset, "message": str(exc)})
    accepted = sum(1 for receipt in receipts if receipt.get("accepted"))
    return {"receipts": receipts, "accepted": accepted, "applied": accepted,
            "rejected": rejected, "boardings": receipts}


# ---------------------------------------------------------------------------
# Ticket ledger queries (original tickets stay available)
# ---------------------------------------------------------------------------

def _resolve_ticket_filter(db, ticket_ref):
    if ticket_ref is None:
        return None, []
    if isinstance(ticket_ref, int) or (isinstance(ticket_ref, str) and ticket_ref.isdigit()):
        return "id=?", [int(ticket_ref)]
    if isinstance(ticket_ref, str) and ticket_ref.startswith("T") and ticket_ref[1:].isdigit():
        return "id=?", [int(ticket_ref[1:])]
    return "ticket_ref=?", [timetable.name(ticket_ref)]


def ticket_history(db, data):
    if not isinstance(data, Mapping):
        raise ValueError("Ticket query must be a JSON object")
    clauses, params = [], []
    pid = data.get("passenger_id", data.get("passenger"))
    if pid is not None:
        clauses.append("passenger_id=?")
        params.append(str(pid))
    ref = data.get("ticket_id", data.get("ticket_ref", data.get("ticket")))
    if ref is not None:
        clause, values = _resolve_ticket_filter(db, ref)
        clauses.append(clause)
        params.extend(values)
    batch_ref = data.get("batch_ref")
    if batch_ref is not None:
        clauses.append("batch_ref=?")
        params.append(timetable.name(batch_ref))
    status = data.get("status", "all")
    if status not in ("all", "issued", "boarded", "changed", "cancelled", "refunded",
                      "active"):
        raise ValueError("Ticket status filter must be all, active, issued, boarded, "
                         "changed, cancelled or refunded")
    if status == "active":
        clauses.append("status IN ('issued','boarded')")
    elif status != "all":
        clauses.append("status=?")
        params.append(status)
    limit = data.get("limit", 50)
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("Ticket history limit must be 1–200")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.execute(
        f"SELECT * FROM ticket{where} ORDER BY id DESC LIMIT ?", (*params, limit)).fetchall()
    tickets = [ticket_dict(db, row) for row in rows]
    return {"tickets": tickets, "count": len(tickets),
            "ticket": tickets[0] if tickets else None}


def list_batches(db, data):
    batch_id = data.get("batch_id", data.get("batch_ref"))
    if batch_id is not None:
        row = None
        if isinstance(batch_id, int) or (isinstance(batch_id, str) and batch_id.isdigit()):
            row = db.execute("SELECT * FROM batch_plan WHERE id=?", (int(batch_id),)).fetchone()
        else:
            row = db.execute("SELECT * FROM batch_plan WHERE batch_ref=?",
                             (timetable.name(batch_id),)).fetchone()
        if row is None:
            raise ValueError(f"Batch {batch_id} not found")
        plan = json.loads(row["plan_json"])
        return {"batch": {"batch_id": row["id"], "batch_ref": row["batch_ref"],
                          "release": row["release"], "as_of": row["as_of"],
                          "status": row["status"], "passenger_count": row["passenger_count"],
                          "served_count": row["served_count"], "total_cost": row["total_cost"],
                          "created_at": row["created_at"], "plan": plan}}
    limit = data.get("limit", 50)
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("Batch list limit must be 1–200")
    rows = db.execute("SELECT * FROM batch_plan ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    batches = [{
        "batch_id": row["id"], "batch_ref": row["batch_ref"], "release": row["release"],
        "as_of": row["as_of"], "status": row["status"],
        "passenger_count": row["passenger_count"], "served_count": row["served_count"],
        "total_cost": row["total_cost"], "created_at": row["created_at"],
    } for row in rows]
    return {"batches": batches, "count": len(batches)}


# ---------------------------------------------------------------------------
# Disruption re-planning from the dock already reached, then consent swap
# ---------------------------------------------------------------------------

def _live_leg(db, release, boat, snapshot, now, max_age):
    row = db.execute(
        """SELECT boat,departure_port,arrival_port,dep,arr,carrier
           FROM sailing WHERE release=? AND boat=?""", (release, boat)).fetchone()
    if row is None:
        return None, ("sailing_missing", None)
    leg = timetable.Sailing(*tuple(row))
    return notices.effective(leg, snapshot, now, max_age)


def evaluate_ticket(db, ticket, legs, snapshot, common):
    """Return ``(affected, reasons, affected_boats)`` against the live state."""
    reasons = []
    boats = []
    lives = []
    for leg in legs:
        live, block = _live_leg(db, leg["release"], leg["boat"], snapshot,
                                common["now"], common["max_age"])
        if block:
            reasons.append(block)
            boats.append(leg["boat"])
            lives.append(None)
            continue
        lives.append(live)
    for index in range(len(lives) - 1):
        first, second = lives[index], lives[index + 1]
        if first is None or second is None:
            continue
        port = second.leg.departure_port
        if first.leg.arrival_port != port:
            continue
        rule = transfers.rule_for(db, port)
        connection, rejected = transfers.estimate(
            first, second, rule, bool(ticket["accessible"]))
        if connection is None:
            reasons.append(rejected or "connection_invalid")
            boats.append(second.leg.boat)
    return bool(reasons), list(dict.fromkeys(reasons)), list(dict.fromkeys(boats))


def proposal_dict(db, row):
    data = dict(row)
    try:
        itinerary = json.loads(data["itinerary_json"])
    except (ValueError, TypeError):
        itinerary = {}
    try:
        segments = json.loads(data["segments_json"] or "[]")
    except (ValueError, TypeError):
        segments = []
    new_ticket = None
    if data["new_ticket_id"]:
        new_row = db.execute("SELECT * FROM ticket WHERE id=?",
                             (data["new_ticket_id"],)).fetchone()
        new_ticket = ticket_dict(db, new_row)
    return {
        "proposal_id": data["id"], "id": data["id"],
        "proposal_ref": data["proposal_ref"], "ref": data["proposal_ref"],
        "change_id": data["proposal_ref"],
        "batch_ref": data["batch_ref"], "passenger_id": data["passenger_id"],
        "old_ticket_id": data["old_ticket_id"],
        "old_ticket_ref": db.execute("SELECT ticket_ref FROM ticket WHERE id=?",
                                     (data["old_ticket_id"],)).fetchone()["ticket_ref"],
        "current_dock": data["current_dock"], "dock": data["current_dock"],
        "reason": data["reason"], "affected_boats": json.loads(data["affected_boats"] or "[]"),
        "wheelchair_units": data["wheelchair_units"],
        "itinerary": itinerary, "new_itinerary": itinerary,
        "key": itinerary.get("key"), "cost": data["cost"],
        "segments": segments, "status": data["status"],
        "consent_by": data["consent_by"], "consent_note": data["consent_note"],
        "new_ticket_id": data["new_ticket_id"], "new_ticket": new_ticket,
        "created_at": data["created_at"], "consented_at": data["consented_at"],
        "applied_at": data["applied_at"],
    }


def _pending_proposal(db, ticket_id):
    return db.execute(
        "SELECT * FROM change_proposal WHERE old_ticket_id=? AND status='proposed' "
        "ORDER BY id DESC LIMIT 1", (ticket_id,)).fetchone()


def replan_affected(db, data):
    """Find disrupted live tickets and propose onward plans from reached docks."""
    if not isinstance(data, Mapping):
        raise ValueError("Replan request must be a JSON object")
    release = timetable.active_release(db)
    if release is None:
        raise ValueError("An active schedule is required")
    common = common_params(data)
    snapshot = notices.snapshot(db)

    sql = "SELECT * FROM ticket WHERE status IN ('issued','boarded')"
    params = []
    passenger_ids = data.get("passenger_ids", data.get("passenger_id_list"))
    if isinstance(passenger_ids, (str, int)):
        passenger_ids = [passenger_ids]
    if isinstance(passenger_ids, list):
        scalar_ids = [str(value) for value in passenger_ids
                      if isinstance(value, (str, int)) and not isinstance(value, bool)]
        if scalar_ids:
            sql += " AND passenger_id IN (%s)" % ",".join("?" for _ in scalar_ids)
            params.extend(scalar_ids)
    ticket_ids = data.get("ticket_ids", data.get("tickets"))
    if isinstance(ticket_ids, (str, int)):
        ticket_ids = [ticket_ids]
    if isinstance(ticket_ids, list) and ticket_ids:
        ids = []
        for value in ticket_ids:
            if isinstance(value, str) and value.startswith("T") and value[1:].isdigit():
                ids.append(int(value[1:]))
            elif type(value) is int:
                ids.append(value)
            elif isinstance(value, str) and value.isdigit():
                ids.append(int(value))
            else:
                row = db.execute("SELECT id FROM ticket WHERE ticket_ref=?",
                                 (timetable.name(value),)).fetchone()
                if row:
                    ids.append(row["id"])
        if ids:
            sql += " AND id IN (%s)" % ",".join("?" for _ in ids)
            params.extend(ids)
    tickets = db.execute(sql + " ORDER BY id", params).fetchall()

    affected = []
    for ticket in tickets:
        legs = db.execute("SELECT * FROM ticket_leg WHERE ticket_id=? ORDER BY seq",
                          (ticket["id"],)).fetchall()
        is_affected, reasons, boats = evaluate_ticket(db, ticket, legs, snapshot, common)
        if not is_affected:
            continue
        boarded = [leg for leg in legs if leg["status"] == "boarded"]
        dock = boarded[-1]["arrival_port"] if boarded else ticket["origin"]
        if dock == ticket["destination"]:
            continue  # already reached the final destination
        units = legs[0]["wheelchair_units"] if legs else ticket["wheelchair_units"]
        affected.append({"ticket": ticket, "legs": legs, "dock": dock,
                         "reasons": reasons, "boats": boats, "units": units})

    replan_passengers = [{
        "passenger_id": item["ticket"]["passenger_id"],
        "name": item["ticket"]["passenger_name"],
        "origin": item["dock"], "destination": item["ticket"]["destination"],
        "accessible": bool(item["ticket"]["accessible"]),
        "wheelchair_units": item["units"],
    } for item in affected]

    plans = []
    suppressed = Counter()
    if replan_passengers:
        caps, default_cap = resolve_capacities(db, release, data)
        baseline = occupied_map(db, release)
        index = boat_index(db, release)
        options_by_pax = []
        for passenger in replan_passengers:
            options, rejected = build_options(db, release, passenger, common, index)
            options_by_pax.append(options)
            suppressed.update(rejected)
        optimized = optimize_batch(options_by_pax, caps, default_cap, baseline)
        plans = optimized["choice"]
    else:
        caps, default_cap = resolve_capacities(db, release, data)

    proposals = []
    unresolved = []
    created_count = 0
    force = bool(data.get("force", False))
    for i, item in enumerate(affected):
        ticket = item["ticket"]
        passenger = replan_passengers[i]
        existing = None if force else _pending_proposal(db, ticket["id"])
        if existing is not None:
            proposals.append(proposal_dict(db, existing))
            continue
        option = plans[i] if i < len(plans) else None
        if option is None:
            unresolved.append({
                "passenger_id": ticket["passenger_id"],
                "old_ticket_ref": ticket["ticket_ref"],
                "current_dock": item["dock"],
                "reason": "no_feasible_itinerary",
                "candidate_count": len(options_by_pax[i]),
                "disruption": item["reasons"], "affected_boats": item["boats"],
            })
            continue
        itinerary = option["itinerary"]
        segment_demand = [{"boat": boat, "wheelchair_units": units}
                          for boat, units in sorted(option["usage"].items())]
        reason = ";".join(item["reasons"]) or "connection_disrupted"
        cursor = db.execute(
            """INSERT INTO change_proposal(batch_ref,passenger_id,old_ticket_id,
                   current_dock,reason,affected_boats,wheelchair_units,itinerary_json,
                   segments_json,cost,status)
               VALUES(?,?,?,?,?,?,?,?,?,?, 'proposed')""",
            (data.get("batch_ref"), ticket["passenger_id"], ticket["id"], item["dock"],
             reason, json.dumps(item["boats"], ensure_ascii=False), item["units"],
             json.dumps(itinerary, ensure_ascii=False, allow_nan=False),
             json.dumps(segment_demand, ensure_ascii=False), option["cost"]))
        proposal_id = cursor.lastrowid
        db.execute("UPDATE change_proposal SET proposal_ref=? WHERE id=?",
                   (f"P{proposal_id}", proposal_id))
        row = db.execute("SELECT * FROM change_proposal WHERE id=?", (proposal_id,)).fetchone()
        proposals.append(proposal_dict(db, row))
        created_count += 1

    return {
        "release": release, "as_of": common["now"],
        "affected": len(affected), "proposals": proposals,
        "proposal_count": len(proposals), "created_count": created_count,
        "unresolved": unresolved, "suppressed": dict(suppressed),
        "status": "proposals_ready" if proposals else ("no_change_needed" if not affected
                                                        else "unresolved"),
    }


def list_proposals(db, data):
    status = data.get("status", "all")
    if status not in ("all", "proposed", "approved", "rejected", "applied"):
        raise ValueError("Proposal status filter must be all, proposed, approved, "
                        "rejected or applied")
    clauses, params = [], []
    if status != "all":
        clauses.append("status=?")
        params.append(status)
    pid = data.get("passenger_id")
    if pid is not None:
        clauses.append("passenger_id=?")
        params.append(str(pid))
    limit = data.get("limit", 50)
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("Proposal list limit must be 1–200")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = db.execute(
        f"SELECT * FROM change_proposal{where} ORDER BY id DESC LIMIT ?",
        (*params, limit)).fetchall()
    proposals = [proposal_dict(db, row) for row in rows]
    return {"proposals": proposals, "count": len(proposals)}


def _apply_consent(db, proposal, data):
    if proposal["status"] == "applied":
        new_ticket = db.execute("SELECT * FROM ticket WHERE id=?",
                                 (proposal["new_ticket_id"],)).fetchone()
        return {"approved": True, "applied": True, "created": False,
                "already_applied": True, "proposal": proposal_dict(db, proposal),
                "ticket": ticket_dict(db, new_ticket), "new_ticket": ticket_dict(db, new_ticket)}
    if proposal["status"] == "rejected":
        raise ValueError(f"Proposal {proposal['proposal_ref']} was already rejected")
    approved = data.get("approved", data.get("consent", data.get("accepted", True)))
    if isinstance(approved, str):
        approved = approved.strip().lower() in ("true", "1", "yes", "y", "approve", "approved")
    if type(approved) is not bool:
        raise ValueError("approved must be a boolean")
    consent_by = data.get("consent_by", data.get("operator", "counter"))
    consent_note = data.get("note", data.get("consent_note"))
    if not approved:
        db.execute(
            "UPDATE change_proposal SET status='rejected', consent_by=?, consent_note=?, "
            "consented_at=CURRENT_TIMESTAMP WHERE id=?",
            (str(consent_by)[:60], None if consent_note is None else str(consent_note)[:300],
             proposal["id"]))
        row = db.execute("SELECT * FROM change_proposal WHERE id=?", (proposal["id"],)).fetchone()
        return {"approved": False, "applied": False, "created": False,
                "proposal": proposal_dict(db, row), "ticket": None}

    itinerary = json.loads(proposal["itinerary_json"])
    release = itinerary.get("release")
    old_ticket = db.execute("SELECT * FROM ticket WHERE id=?",
                            (proposal["old_ticket_id"],)).fetchone()
    if old_ticket is None:
        raise ValueError("Original ticket no longer exists")

    # Re-validate the proposed boats against the latest feed at consent time.
    common = common_params(data) if data.get("now") is not None else None
    snapshot = notices.snapshot(db)
    check_now = common["now"] if common else (itinerary.get("departure") or 0)
    for leg in itinerary["legs"]:
        _, block = _live_leg(db, leg.get("release", release), leg["sailing"] or leg["boat"],
                             snapshot, check_now, 90)
        if block:
            raise ValueError(
                f"proposal_no_longer_feasible: {leg['sailing']} is {block}; replan again")

    # The passenger consented: release the old ticket's not-yet-boarded legs
    # (boarded legs stay consumed), retire the original ticket, then reserve
    # the new segments against the freed current capacity.
    db.execute("UPDATE ticket_leg SET status='released' "
               "WHERE ticket_id=? AND status='reserved'", (old_ticket["id"],))
    db.execute("UPDATE ticket SET status='changed', updated_at=CURRENT_TIMESTAMP WHERE id=?",
               (old_ticket["id"],))

    caps, default_cap = resolve_capacities(db, release, data)
    demands = Counter()
    for leg in itinerary["legs"]:
        demands[leg["sailing"] or leg["boat"]] += proposal["wheelchair_units"]
    assert_capacity(db, release, caps, default_cap, demands)

    new_pid = old_ticket["passenger_id"]
    new_id = insert_ticket(
        db, release,
        {"passenger_id": new_pid, "name": old_ticket["passenger_name"],
         "origin": proposal["current_dock"], "destination": old_ticket["destination"],
         "accessible": bool(old_ticket["accessible"])},
        itinerary, proposal["wheelchair_units"],
        request_key=data.get("request_id", data.get("idempotency_key")),
        batch_ref=old_ticket["batch_ref"], replaces=old_ticket["id"],
        proposal_id=proposal["id"])
    db.execute(
        "UPDATE change_proposal SET status='applied', consent_by=?, consent_note=?, "
        "new_ticket_id=?, consented_at=CURRENT_TIMESTAMP, applied_at=CURRENT_TIMESTAMP "
        "WHERE id=?",
        (str(consent_by)[:60], None if consent_note is None else str(consent_note)[:300],
         new_id, proposal["id"]))
    proposal_row = db.execute("SELECT * FROM change_proposal WHERE id=?",
                              (proposal["id"],)).fetchone()
    new_row = db.execute("SELECT * FROM ticket WHERE id=?", (new_id,)).fetchone()
    old_row = db.execute("SELECT * FROM ticket WHERE id=?", (old_ticket["id"],)).fetchone()
    return {"approved": True, "applied": True, "created": True,
            "proposal": proposal_dict(db, proposal_row),
            "old_ticket": ticket_dict(db, old_row),
            "ticket": ticket_dict(db, new_row),
            "new_ticket": ticket_dict(db, new_row)}


def consent_change(db, data):
    if not isinstance(data, Mapping):
        raise ValueError("Consent request must be a JSON object")
    batch_ids = data.get("proposal_ids", data.get("proposals"))
    if isinstance(batch_ids, (str, int)):
        batch_ids = [batch_ids]
    if isinstance(batch_ids, list) and batch_ids:
        results = []
        for ref in batch_ids:
            proposal = _resolve_proposal(db, ref, data.get("passenger_id"))
            results.append(_apply_consent(db, proposal, data))
        applied = sum(1 for item in results if item.get("applied"))
        return {"results": results, "consented": applied, "applied": applied,
                "approved": all(item.get("approved", False) for item in results)}
    proposal = _resolve_proposal(db, data.get("proposal_id", data.get("proposal_ref",
                                  data.get("change_id", data.get("id")))),
                                  data.get("passenger_id"))
    if proposal is None:
        raise ValueError("A proposal_id or passenger_id is required")
    return _apply_consent(db, proposal, data)


def _resolve_proposal(db, ref, passenger_id=None):
    if ref is not None:
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            row = db.execute("SELECT * FROM change_proposal WHERE id=?",
                             (int(ref),)).fetchone()
            if row:
                return row
        if isinstance(ref, str) and ref.startswith("P") and ref[1:].isdigit():
            row = db.execute("SELECT * FROM change_proposal WHERE id=?",
                             (int(ref[1:]),)).fetchone()
            if row:
                return row
        row = db.execute("SELECT * FROM change_proposal WHERE proposal_ref=?",
                         (str(ref),)).fetchone()
        if row:
            return row
        row = db.execute("SELECT * FROM change_proposal WHERE proposal_ref=?",
                         (timetable.name(ref),)).fetchone()
        if row:
            return row
    if passenger_id is not None:
        return _pending_proposal_for_passenger(db, str(passenger_id))
    return None


def _pending_proposal_for_passenger(db, passenger_id):
    return db.execute(
        "SELECT * FROM change_proposal WHERE passenger_id=? AND status='proposed' "
        "ORDER BY id DESC LIMIT 1", (passenger_id,)).fetchone()


# ---------------------------------------------------------------------------
# Function-name aliases for direct domain callers and alternative contracts
# ---------------------------------------------------------------------------

arrange_batch = plan_batch
schedule_batch = plan_batch
create_batch_plan = plan_batch
plan_whole_batch = plan_batch
allocate_batch = plan_batch
plan_batch_journeys = plan_batch

book = issue_tickets
book_batch = issue_tickets
create_tickets = issue_tickets
reserve_tickets = issue_tickets
issue_batch = issue_tickets

ingest_boardings = record_boarding
record_boarding_records = record_boarding
report_boarding = record_boarding

list_tickets = ticket_history
get_ticket = ticket_history
query_ticket = ticket_history
ticket_list = ticket_history

propose_changes = replan_affected
reroute_affected = replan_affected
replan = replan_affected

approve_change = consent_change
apply_change = consent_change
change_ticket = consent_change
consent = consent_change

register_capacity = set_capacity
set_wheelchair_capacity = set_capacity
configure_wheelchair = set_capacity

list_change_proposals = list_proposals
batch_status = list_batches
list_batch_plans = list_batches
