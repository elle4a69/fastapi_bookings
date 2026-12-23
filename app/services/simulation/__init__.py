"""Lifecycle Simulation Harness service package.

Provides tenant-scoped sandbox cloning, FK-safe sandbox reset, point-in-time
checkpoints with transactional rewind and deterministic turn replay, and the
continuous LLM-driven synthetic customer lifecycle runner.
"""

from .sandbox_cloner import clone_tenant_to_sandbox, compute_next_business_day_0900_utc
from .sandbox_reset import (
    clear_mutable_sandbox_tables,
    reset_sandbox_tenant,
    SandboxResetConflictError,
)
from .checkpoint_service import (
    CheckpointConflictError,
    CheckpointCorruptError,
    CheckpointNotFoundError,
    CheckpointSizeExceededError,
    MAX_SNAPSHOT_COMPRESSED_BYTES,
    RESTORE_ORDER,
    create_checkpoint,
    delete_checkpoint,
    list_checkpoints,
    maybe_create_auto_checkpoint,
    rewind_to_checkpoint,
)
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
    "clear_mutable_sandbox_tables",
    "reset_sandbox_tenant",
    "SandboxResetConflictError",
    "CheckpointConflictError",
    "CheckpointCorruptError",
    "CheckpointNotFoundError",
    "CheckpointSizeExceededError",
    "MAX_SNAPSHOT_COMPRESSED_BYTES",
    "RESTORE_ORDER",
    "create_checkpoint",
    "delete_checkpoint",
    "list_checkpoints",
    "maybe_create_auto_checkpoint",
    "rewind_to_checkpoint",
    "run_single_simulation_tick",
    "step_simulation",
    "start_simulation_runner_loop",
    "acquire_simulation_lease",
    "release_simulation_lease",
    "is_tick_lease_active",
    "SimulationLeaseConflictError",
]
