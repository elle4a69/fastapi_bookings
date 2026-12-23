"""Lifecycle Simulation Harness service package.

Provides tenant-scoped sandbox cloning, FK-safe sandbox reset, and the
continuous LLM-driven synthetic customer lifecycle runner.
"""

from .sandbox_cloner import clone_tenant_to_sandbox, compute_next_business_day_0900_utc
from .sandbox_reset import reset_sandbox_tenant, SandboxResetConflictError
from .lifecycle_runner import (
    run_single_simulation_tick,
    step_simulation,
    start_simulation_runner_loop,
    acquire_simulation_lease,
    release_simulation_lease,
    is_tick_lease_active,
    SimulationLeaseConflictError,
)

__all__ = [
    "clone_tenant_to_sandbox",
    "compute_next_business_day_0900_utc",
    "reset_sandbox_tenant",
    "SandboxResetConflictError",
    "run_single_simulation_tick",
    "step_simulation",
    "start_simulation_runner_loop",
    "acquire_simulation_lease",
    "release_simulation_lease",
    "is_tick_lease_active",
    "SimulationLeaseConflictError",
]
