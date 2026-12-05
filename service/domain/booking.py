"""Batch booking entry point; implementation in :mod:`service.domain.batch`."""
from .batch import (  # noqa: F401
    DDL,
    build_batch_plan,
    issue_tickets,
    plan_batch,
    record_boarding,
    ticket_history,
    replan_affected,
    consent_change,
    set_capacity,
)

arrange_batch = plan_batch
book_batch = issue_tickets
