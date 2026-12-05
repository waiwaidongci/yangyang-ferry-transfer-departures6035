"""Batch planning shim; implementation in :mod:`service.domain.batch`."""
from .batch import (  # noqa: F401
    DDL,
    build_batch_plan,
    optimize_batch,
    plan_batch,
    parse_passengers,
    parse_capacity_spec,
    resolve_capacities,
)

plan_whole_batch = plan_batch
arrange_whole_batch = plan_batch
