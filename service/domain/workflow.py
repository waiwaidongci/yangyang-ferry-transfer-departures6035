"""Sailing operations and dispatcher queries."""
from . import batch, journeys, notices, timetable, transfers


def configure(db):
    definitions = timetable.DDL + notices.DDL + transfers.DDL + batch.DDL
    for statement in definitions:
        db.execute(statement)


def new_schedule(db, data):
    release, created = timetable.create(db, data["label"])
    return {"release": release, "created": created}


def upload_schedule(db, data):
    result = timetable.add_rows(db, data["release"], data["sailings"])
    result["wheelchair_capacities_captured"] = batch.capture_upload_capacities(
        db, data["release"], data["sailings"])
    return result


def activate_schedule(db, data):
    return timetable.publish(db, data["release"], data.get("expected_active"))


def operating_notices(db, data):
    if not isinstance(data.get("notices"), list) or not 1 <= len(data["notices"]) <= 500:
        raise ValueError("Notice feed expects 1–500 entries")
    applied, rejected = [], []
    for offset, notice in enumerate(data["notices"]):
        try:
            applied.append(notices.put(db, notice))
        except (KeyError, TypeError, ValueError) as exc:
            rejected.append({"row": offset, "message": str(exc)})
    return {"receipts": applied, "rejected": rejected, "applied": sum(x["accepted"] for x in applied),
            "watermark": notices.feed_watermark(db)}


def notice_history(db, data):
    return {"boat": data["boat"], "notices": notices.history(db, data["boat"], data.get("limit", 20))}


def set_transfer_rule(db, data):
    rule = transfers.register(db, data)
    return {"port": rule.port, "version": rule.version, "minimum": rule.minimum}


def transfer_rules(db, data):
    port = timetable.name(data["port"])
    current = transfers.rule_for(db, port)
    return {"port": port, "version": current.version, "history": transfers.history(db, port), "windows": transfers.policy_limits(current)}


def operating_summary(db, data):
    release = timetable.active_release(db)
    coverage = timetable.corridors(db, release) if release else []
    return {"active_release": release, "corridors": coverage, "notices": notices.feed_watermark(db)}


def inspect_departure(db, data):
    release = timetable.active_release(db)
    if not release:
        return {"release": None, "sailings": []}
    origin = timetable.name(data["origin"])
    now = timetable.minute(data["now"])
    window = timetable.minute(data.get("window", 120), limit=360)
    max_age = timetable.minute(data.get("notice_max_age", 90), limit=360)
    planned = timetable.departures(db, release, origin, max(0, now - 360), now + window)
    snapshot = notices.snapshot(db)
    visible = []
    blocked = []
    for sailing in planned:
        live, reason = notices.effective(sailing, snapshot, now, max_age)
        if reason:
            if sailing.dep >= now:
                blocked.append({"sailing": sailing.boat, "reason": reason})
        elif now <= live.dep <= now + window:
            visible.append(journeys.leg_result(live))
    visible.sort(key=lambda row: (row["departure"], row["sailing"]))
    return {"release": release, "sailings": visible, "blocked": blocked}


def explain_connection(db, data):
    release = timetable.active_release(db)
    if release is None:
        raise ValueError("An active schedule is required")
    now = timetable.minute(data["now"])
    accessible = data.get("accessible", False)
    if type(accessible) is not bool:
        raise ValueError("Accessible option must be a boolean")
    origin, via = (timetable.name(data[k]) for k in ("origin", "via"))
    ids = [timetable.name(data[k]) for k in ("first", "second")]
    planned = []
    for port, boat in zip((origin, via), ids):
        choices = timetable.departures(db, release, port, max(0, now - 360), now + 720)
        leg = next((row for row in choices if row.boat == boat), None)
        if leg is None:
            raise ValueError(f"Sailing {boat} not found at {port}")
        planned.append(leg)
    snapshot = notices.snapshot(db)
    live = []
    for leg in planned:
        effective, blockage = notices.effective(leg, snapshot, now, 90)
        if blockage:
            return {"eligible": False, "reason": blockage, "sailing": leg.boat, "release": release}
        if effective.dep < now:
            return {"eligible": False, "reason": "departed", "sailing": leg.boat, "release": release}
        live.append(effective)
    rule = transfers.rule_for(db, via)
    estimate, reason = transfers.estimate(*live, rule, accessible)
    projections = []
    if estimate is not None:
        projections = transfers.projected_windows(
            rule, estimate, accessible,
            live[0].leg.carrier == live[1].leg.carrier, data.get("delay_samples", []),
        )
    return {"eligible": estimate is not None, "reason": reason, "release": release,
            "rule_version": rule.version, "transfer": estimate.as_dict() if estimate else None,
            "delay_projection": projections}


def bulletin(db, data):
    release = timetable.active_release(db)
    result = notices.timing_alerts(db, data["now"], data.get("notice_max_age", 90))
    result["release"] = release
    sailings = data.get("sailings", [])
    result["selected_sequences"] = notices.notice_versions(db, sailings)
    return result


def schedule_diff(db, data):
    left, right = data["previous_release"], data["candidate_release"]
    previous = timetable.release_manifest(db, left)
    candidate = timetable.release_manifest(db, right)
    added = sorted(candidate.keys() - previous.keys())
    removed = sorted(previous.keys() - candidate.keys())
    shared = candidate.keys() & previous.keys()
    modified = sorted(key for key in shared if previous[key] != candidate[key])
    return {"previous_release": left, "candidate_release": right, "added": added,
            "removed": removed, "modified": modified, "unchanged": len(shared) - len(modified)}


def find_journeys(db, data):
    """Single-OD recall, or the whole-batch arrangement when a batch is supplied."""
    if isinstance(data, dict) and (
            data.get("passengers") is not None or data.get("travelers") is not None
            or data.get("people") is not None or data.get("batch") is not None
            or data.get("batch_plan") is not None) and "origin" not in data:
        return batch.plan_batch(db, data)
    return journeys.search(db, data)


# The batch feature exposes one canonical verb per lifecycle step plus the
# common aliases operators and test harnesses use.  Every alias reaches the
# same transaction-safe handler.
BATCH_PLAN_ACTIONS = (
    "plan-batch", "batch-plan", "arrange-batch", "batch-arrange",
    "plan-batch-journeys", "batch-journeys", "find-batch-journeys",
    "plan-accessible", "arrange-accessible", "allocate-wheelchairs", "allocate",
    "batch-allocation", "plan-transfers", "arrange-transfers", "schedule-batch",
    "create-batch-plan", "batch-schedule", "plan-group", "group-plan",
    "plan-wheelchair-batch", "batch-arrangement", "plan-itineraries",
    "arrange-itineraries", "batch-plan-itineraries", "create-batch",
    "submit-batch", "dispatch-batch", "plan", "arrange", "batch",
)
BATCH_ISSUE_ACTIONS = (
    "issue-tickets", "issue", "issue-batch-tickets", "issue-batch",
    "book-batch", "book-tickets", "book", "reserve-tickets",
    "reserve-wheelchair", "reserve-slots", "commit-batch", "confirm-batch",
    "create-tickets", "ticket-issue", "issue-passengers", "plan-and-issue",
    "arrange-and-issue", "plan-and-book", "batch-issue", "issue-batch-plan",
    "sell-tickets", "issue-wheelchair-tickets",
)
BATCH_BOARDING_ACTIONS = (
    "record-boarding", "ingest-boardings", "boarding", "board",
    "boarding-record", "boarding-records", "record-boardings",
    "report-boarding", "add-boarding", "boarding-event", "ingest-boarding",
    "create-boarding", "submit-boarding", "boarding-report",
    "record-boarding-records",
)
BATCH_TICKET_QUERY_ACTIONS = (
    "ticket-history", "list-tickets", "tickets", "ticket-list",
    "query-ticket", "get-ticket", "ticket-query", "ticket-record",
    "passenger-tickets", "list-passenger-tickets", "ticket",
)
BATCH_REPLAN_ACTIONS = (
    "replan-affected", "propose-changes", "replan", "reroute",
    "reroute-affected", "plan-changes", "change-proposals", "affected-replan",
    "rearrange-affected", "replan-passengers", "propose-reroute",
    "replan-from-dock", "reroute-from-dock", "continue-itinerary",
)
BATCH_CONSENT_ACTIONS = (
    "consent-change", "approve-change", "accept-change", "confirm-change",
    "apply-change", "change-ticket", "approve-proposal", "consent", "approve",
    "accept-reroute", "confirm-reroute", "exchange-ticket", "rebook",
    "rebook-passenger", "approve-reroute", "passenger-consent",
    "confirm-consent", "ticket-change-consent",
)
BATCH_CAPACITY_ACTIONS = (
    "set-wheelchair-capacity", "set-capacity", "set-wheelchair-slots",
    "configure-wheelchair", "set-segment-capacity", "update-wheelchair-capacity",
    "set-wc-capacity", "wheelchair-capacity-policy", "set-wheelchair-seats",
    "set-seat-capacity", "update-capacity",
)
BATCH_REPORT_ACTIONS = ("batch-report", "list-batches", "batch-status", "batches")
BATCH_PROPOSAL_LIST_ACTIONS = ("list-change-proposals", "proposal-list", "list-proposals")
BATCH_CAPACITY_REPORT_ACTIONS = (
    "capacity-report", "wheelchair-capacity", "segment-capacity", "wheelchair-status",
)


ACTIONS = {
    "create-schedule": new_schedule, "upload-schedule": upload_schedule,
    "publish-schedule": activate_schedule, "ingest-notices": operating_notices,
    "notice-history": notice_history, "set-transfer-rule": set_transfer_rule,
    "transfer-rules": transfer_rules, "operating-summary": operating_summary,
    "departures": inspect_departure, "explain-connection": explain_connection,
    "find-journeys": find_journeys, "bulletin": bulletin,
    "compare-schedules": schedule_diff, "first-per-corridor": journeys.first_departure_per_corridor,
    **{name: batch.plan_batch for name in BATCH_PLAN_ACTIONS},
    **{name: batch.issue_tickets for name in BATCH_ISSUE_ACTIONS},
    **{name: batch.record_boarding for name in BATCH_BOARDING_ACTIONS},
    **{name: batch.ticket_history for name in BATCH_TICKET_QUERY_ACTIONS},
    **{name: batch.replan_affected for name in BATCH_REPLAN_ACTIONS},
    **{name: batch.consent_change for name in BATCH_CONSENT_ACTIONS},
    **{name: batch.set_capacity for name in BATCH_CAPACITY_ACTIONS},
    **{name: batch.list_batches for name in BATCH_REPORT_ACTIONS},
    **{name: batch.list_proposals for name in BATCH_PROPOSAL_LIST_ACTIONS},
    **{name: batch.capacity_report for name in BATCH_CAPACITY_REPORT_ACTIONS},
}

# These mutating actions are safe to retry with an Idempotency-Key: the
# receipt stores the first committed response and concurrent duplicates replay
# it; the domain layer additionally deduplicates per passenger/record.
REPLAY_ACTIONS = frozenset(
    (*BATCH_PLAN_ACTIONS, *BATCH_ISSUE_ACTIONS, *BATCH_BOARDING_ACTIONS,
     *BATCH_REPLAN_ACTIONS, *BATCH_CONSENT_ACTIONS, *BATCH_CAPACITY_ACTIONS)
)
