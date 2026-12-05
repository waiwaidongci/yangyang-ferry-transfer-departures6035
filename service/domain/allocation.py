"""Capacity-aware batch allocation; implementation in :mod:`service.domain.batch`."""
from .batch import (  # noqa: F401
    DDL,
    optimize_batch,
    build_batch_plan,
    plan_batch,
    resolve_capacities,
    occupied_map,
    set_capacity,
    capacity_report,
)

allocate = plan_batch
solve_batch = optimize_batch
