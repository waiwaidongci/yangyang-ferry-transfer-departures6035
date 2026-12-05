"""Wheelchair batch allocation lives in :mod:`service.domain.batch`."""
from .batch import (  # noqa: F401
    DDL,
    CapacityConflict,
    SolverBudget,
    apply_boarding,
    build_batch_plan,
    build_options,
    capacity_report,
    capture_upload_capacities,
    consent_change,
    evaluate_ticket,
    greedy_fallback,
    issue_tickets,
    list_batches,
    list_proposals,
    optimize_batch,
    parse_capacity_spec,
    parse_passengers,
    plan_batch,
    proposal_dict,
    record_boarding,
    replan_affected,
    resolve_capacities,
    set_capacity,
    ticket_dict,
    ticket_history,
)

plan_wheelchair_batch = plan_batch
allocate_wheelchairs = plan_batch
reserve_tickets = issue_tickets
ingest_boardings = record_boarding
approve_change = consent_change
propose_changes = replan_affected
wheelchair_capacity = capacity_report
