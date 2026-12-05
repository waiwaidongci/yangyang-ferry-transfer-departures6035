"""Boarding-record ingestion shim; implementation in :mod:`service.domain.batch`."""
from .batch import (  # noqa: F401
    DDL,
    apply_boarding,
    boarding_dict,
    record_boarding,
)

ingest_boarding_records = record_boarding
