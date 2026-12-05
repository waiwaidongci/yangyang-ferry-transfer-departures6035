"""Reservation/ticket ledger shim; implementation in :mod:`service.domain.batch`."""
from .batch import (  # noqa: F401
    DDL,
    CapacityConflict,
    issue_tickets,
    ticket_dict,
    ticket_history,
    insert_ticket,
    active_ticket_for_passenger,
)

reserve = issue_tickets
list_reservations = ticket_history
