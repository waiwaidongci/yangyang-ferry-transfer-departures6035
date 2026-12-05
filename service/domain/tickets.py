"""Ticket lifecycle for the batch feature; implementation in :mod:`service.domain.batch`."""
from .batch import (  # noqa: F401
    DDL,
    CapacityConflict,
    apply_boarding,
    consent_change,
    issue_tickets,
    record_boarding,
    ticket_dict,
    ticket_history,
)

book_tickets = issue_tickets
create_tickets = issue_tickets
list_tickets = ticket_history
get_ticket = ticket_history
