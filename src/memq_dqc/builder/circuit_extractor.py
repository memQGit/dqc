# Copyright 2026 memQ Inc.

# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at

#     http://www.apache.org/licenses/LICENSE-2.0

# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Circuit extractor module to create distributed circuit from partitioning.

This module takes a partitioning assignment and an original circuit, and
reconstructs a distributed circuit using remote operations (gate & state
teleportation)
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Literal

from openqasm3 import ast

from memq_dqc._logging import StepTimer, workflow_logging
from memq_dqc.builder.extract_utils import (
    GroupDurationLimit,
    identify_gate_groups,
    identify_remote_gates,
    synthesize_state_teleportation_swaps,
)
from memq_dqc.circuit.op import Op
from memq_dqc.network.network_graph import (
    ENTANGLEMENT_SWAP_EBIT_COST,
    REMOTE_GATE_EBIT_COST,
    REMOTE_SWAP_EBIT_COST,
)
from memq_dqc.partition import Partitioner
from memq_dqc.preprocessing.qasm.types import (
    CleanedQuantumGate,
    CleanedQubitDeclaration,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from memq_dqc.circuit import Circuit, DistributedCircuit
    from memq_dqc.network.network_graph import RemoteRouting
    from memq_dqc.partition.partitioner import (
        PartitionSchedule,
        PartitionWindows,
    )
    from memq_dqc.scheduler.schedule import SchedulerHardwareProfile


def _resolve_group_duration_limit(
    profile: SchedulerHardwareProfile | None,
) -> GroupDurationLimit | None:
    """Return the EPR-lifetime gate-duration cap for one hardware profile.

    A gate group's scheduled block must fit within the EPR lifetime. The
    fixed per-block overhead is the entanglement generation time plus the
    ``catent`` and ``catdisent`` durations; whatever lifetime remains is the
    budget for the gates inside the group.

    Args:
        profile: Scheduler hardware profile whose timing drives the cap.
            ``None`` disables the cap, so gate groups are bounded only by
            their gate compatibility (and any explicit ``max_group_size``).

    Returns:
        The resolved gate-duration cap for group building, or ``None`` when
        no profile is supplied and the cap is disabled.
    """
    from memq_dqc.scheduler.schedule import _load_scheduler_timing_model

    if profile is None:
        return None
    timing = _load_scheduler_timing_model(profile)
    gate_duration_budget = (
        timing.epr_lifetime
        - timing.entanglement_time
        - timing.catent_time
        - timing.catdisent_time
    )
    return GroupDurationLimit(
        gate_duration_budget=gate_duration_budget,
        one_qubit_gate_time=timing.local_one_qubit_gate_time,
        two_qubit_gate_time=timing.local_two_qubit_gate_time,
    )


def extract_distributed_circuit(
    partitioner: Partitioner,
    *,
    ebit_assignment: bool = True,
    group_gates: bool = True,
    max_group_size: int | None = None,
    group_size_profile: SchedulerHardwareProfile | None = None,
    remote_routing: RemoteRouting = "movement",
    verbosity: Literal["quiet", "info", "debug"] = "quiet",
) -> ast.Program:
    """Extract distributed circuit from partitioning assignment.

    Args:
        partitioner: Partitioner with partitioning results.
        ebit_assignment: Whether the compiler assigns concrete e-bit pairs
            into the scheduler DAG. If false, schedulers choose from viable
            e-bit pair candidates.
        group_gates: Whether compatible remote gate groups should share one
            cat-entanglement region in the emitted program.
        max_group_size: Optional maximum number of two-qubit gates per emitted
            gate group.
        group_size_profile: Scheduler hardware profile whose timing bounds the
            duration of each gate group so its scheduled block stays within
            the EPR lifetime. When omitted the EPR-lifetime cap is disabled
            and groups are bounded only by gate compatibility and any explicit
            ``max_group_size``.
        remote_routing: How to execute a remote gate between QPUs that share
            no physical link: ``"movement"`` (the default) or
            ``"entanglement_swap"``, which also considers a Bell pair swapped
            through one intermediary QPU and requires ``ebit_assignment``.
        verbosity: Logging verbosity for this workflow call.

    Returns:
        Distributed OpenQASM 3 program with remote gate names applied.
    """
    with workflow_logging(verbosity):
        overall_timer = StepTimer()
        logger.info("Starting distributed circuit extraction.")

        # TODO: MUST DEAL WITH CASE OF ORIGINAL REGISTERS NAMED C
        circuit, schedule, windows = _validated_partitioner_outputs(
            partitioner
        )
        logger.debug(
            "Validated partitioner outputs: schedule_steps=%d windows=%d.",
            len(schedule),
            len(windows),
        )

        remote_analysis_timer = StepTimer()
        remote_gates = identify_remote_gates(circuit, partitioner)
        swap_schedule = synthesize_state_teleportation_swaps(schedule)
        num_swaps = sum(
            len(timestep_swaps) for timestep_swaps in swap_schedule
        )
        logger.debug(
            "Identified %d remote gates and %d synthesized swaps in %.3fs.",
            len(remote_gates),
            num_swaps,
            remote_analysis_timer.elapsed_seconds(),
        )

        if max_group_size is not None and max_group_size < 1:
            raise ValueError("max_group_size must be positive when provided.")

        duration_limit = _resolve_group_duration_limit(group_size_profile)
        if duration_limit is None:
            logger.debug(
                "Gate-group EPR-lifetime cap disabled (no group_size_profile)."
            )
        else:
            logger.debug(
                "Gate-group duration budget: %.3f time units.",
                duration_limit.gate_duration_budget,
            )
        reordered_ops, group_indices, _ = identify_gate_groups(
            circuit,
            partitioner,
            verbose=True,
            max_size=max_group_size,
            duration_limit=duration_limit,
        )
        gate_group_op_ids = (
            _gate_group_op_ids(reordered_ops, group_indices)
            if group_gates
            else ()
        )
        total_grouped_gates = sum(end - start for start, end in group_indices)
        average_group_size = (
            total_grouped_gates / len(group_indices) if group_indices else 0
        )
        remote_statement_ids = {op.statement_id for op, _ in remote_gates}
        comp_qubits_per_qpu = partitioner.network.comp_qubits_per_qpu()
        comm_qubits_per_qpu = partitioner.network.comm_qubits_per_qpu()
        num_comm_registers = (
            sum(1 for count in comm_qubits_per_qpu if count > 0)
            if ebit_assignment
            else 0
        )

        build_timer = StepTimer()
        distributed = circuit.build_distributed(
            remote_statement_ids=remote_statement_ids,
            swaps_schedule=swap_schedule,
            windows=windows,
            schedule=schedule,
            comp_qubits_per_qpu=comp_qubits_per_qpu,
            comm_qubits_per_qpu=comm_qubits_per_qpu,
            network=partitioner.network,
            ebit_assignment=ebit_assignment,
            gate_group_op_ids=gate_group_op_ids,
            remote_routing=remote_routing,
        )
        logger.debug(
            "Built distributed circuit in %.3fs.",
            build_timer.elapsed_seconds(),
        )

        num_qpus = len(schedule[0])
        # Every original qubit-register declaration is dropped and replaced
        # with per-QPU registers, so subtract the real count rather than a
        # hardcoded 1 to keep the expected lower bound valid for circuits
        # with more than one qubit register.
        num_qubit_registers = sum(
            1
            for statement in circuit.mono.statements
            if isinstance(statement, CleanedQubitDeclaration)
        )
        local_swaps_added = distributed.num_local_swaps_added
        include_dist_gates = len(remote_gates) > 0 or num_swaps > 0
        expected_statement_count = (
            len(circuit.mono.statements)
            + int(include_dist_gates)
            + num_swaps
            + num_qpus
            + num_comm_registers
            - num_qubit_registers
            + local_swaps_added
        )
        actual_statement_count = len(distributed.statements)
        logger.debug(
            "Distributed statement count: expected_min=%d actual=%d "
            "include_dist_gates=%s local_swaps_added=%d num_qpus=%d "
            "num_comm_registers=%d remote_statement_ids=%d.",
            expected_statement_count,
            actual_statement_count,
            include_dist_gates,
            local_swaps_added,
            num_qpus,
            num_comm_registers,
            len(remote_statement_ids),
        )

        # Routed remote gates may add extra ``rswap`` statements beyond the
        # schedule-synthesized swaps, so ``expected_statement_count`` is a
        # lower bound, not an exact count. Gate grouping rewrites the
        # statement stream (merging gates into shared cat-entanglement
        # blocks), so the bound is only checked when grouping is disabled.
        # A plain ``assert`` is avoided so the invariant still holds under
        # ``python -O``.
        if (
            not group_gates
            and actual_statement_count < expected_statement_count
        ):
            raise RuntimeError(
                "Distributed circuit extraction produced fewer statements "
                f"than expected (actual={actual_statement_count}, "
                f"expected>={expected_statement_count}). This indicates a "
                "statement-accounting error while assembling the "
                "distributed program."
            )
        exact_cost = _exact_entanglement_cost(distributed)
        partitioner._algorithm._set_exact_cost(exact_cost)
        logger.info(
            "Distributed circuit extraction completed in %.3fs: "
            "remote_gates=%d swaps=%d statements=%d exact_cost=%.3f "
            "avg_group_size=%.3f.",
            overall_timer.elapsed_seconds(),
            len(remote_gates),
            num_swaps,
            actual_statement_count,
            exact_cost,
            average_group_size,
        )
        return distributed.program


def _gate_group_op_ids(
    reordered_ops: Sequence[Op],
    group_indices: set[tuple[int, int]],
) -> tuple[tuple[int, ...], ...]:
    """Return grouped operation IDs from reordered gate-group ranges."""
    groups: list[tuple[int, ...]] = []
    for start, end in sorted(group_indices):
        op_ids = tuple(op.op_id for op in reordered_ops[start:end])
        if len(op_ids) > 1:
            groups.append(op_ids)
    return tuple(groups)


def _validated_partitioner_outputs(
    partitioner: Partitioner,
) -> tuple[Circuit, PartitionSchedule, PartitionWindows]:
    """Validate that partitioning outputs needed for extraction are present."""
    circuit = partitioner.circuit
    schedule = partitioner.schedule
    if schedule is None:
        raise ValueError("partitioner.run() must be called before extraction.")
    if not schedule:
        raise ValueError(
            "partitioner.schedule must contain at least one step."
        )

    windows = partitioner.windows
    if windows is None:
        raise ValueError(
            "partitioner.windows is missing; run partitioner first."
        )

    return circuit, schedule, windows


def _exact_entanglement_cost(distributed: DistributedCircuit) -> float:
    """Return exact e-bit cost from emitted remote operations.

    A matched ``catent``/``catdisent`` pair is the source of truth for
    cat-entangled remote gates. When concrete communication operands are
    present, the number of e-bits is the number of communication-qubit pairs
    in ``catent``; when e-bit assignment is deferred and communication
    operands have been stripped, one pair is required per gate.

    A remote swap carries no cat-entanglement: it teleports both states and
    always costs `REMOTE_SWAP_EBIT_COST` pairs, counted directly from
    each emitted ``rswap``.

    An entanglement swap generates two elementary pairs and hands one
    end-to-end pair to the ``catent`` that follows it, which generates none
    of its own. That ``catent`` is still charged its one pair above, so each
    ``eswap`` adds only the remaining `ENTANGLEMENT_SWAP_EBIT_COST`. The
    total is the number of elementary pairs generated.

    Raises:
        ValueError: If a cat-entanglement pair is malformed or unmatched.
    """
    exact_cost = 0.0
    pending_catent: tuple[int, CleanedQuantumGate, float] | None = None
    for index, statement in enumerate(distributed.statements):
        if not isinstance(statement, CleanedQuantumGate):
            continue
        if statement.name == "rswap":
            exact_cost += float(REMOTE_SWAP_EBIT_COST)
        elif statement.name == "eswap":
            exact_cost += float(ENTANGLEMENT_SWAP_EBIT_COST)
        elif statement.name == "catent":
            if pending_catent is not None:
                pending_index, _, _ = pending_catent
                raise ValueError(
                    "Encountered nested catent before matching catdisent "
                    f"for catent at statement {pending_index}."
                )
            pending_catent = (
                index,
                statement,
                _catent_ebit_count(statement),
            )
        elif statement.name == "catdisent":
            if pending_catent is None:
                raise ValueError(
                    "Encountered catdisent without preceding catent at "
                    f"statement {index}."
                )
            _, catent_statement, catent_cost = pending_catent
            if statement.qubits != catent_statement.qubits:
                raise ValueError(
                    "catdisent qubits do not match preceding catent qubits "
                    f"at statement {index}."
                )
            exact_cost += catent_cost
            pending_catent = None

    if pending_catent is not None:
        pending_index, _, _ = pending_catent
        raise ValueError(
            f"catent at statement {pending_index} has no matching catdisent."
        )
    return exact_cost


def _catent_ebit_count(catent: CleanedQuantumGate) -> float:
    """Return e-bit count represented by one ``catent`` statement."""
    if len(catent.qubits) < 2:
        raise ValueError(
            "catent must contain at least two data operands. "
            f"Received {catent.qubits!r}."
        )

    comm_operand_count = len(catent.qubits) - 2
    if comm_operand_count > 0:
        if comm_operand_count % 2 != 0:
            raise ValueError(
                "catent communication operands must be paired. "
                f"Received {catent.qubits!r}."
            )
        if any(
            not qubit.register_name.startswith("c")
            for qubit in catent.qubits[2:]
        ):
            raise ValueError(
                "catent communication operands must use communication "
                f"registers. Received {catent.qubits!r}."
            )
        return float(comm_operand_count // 2)

    # Operands were stripped for deferred assignment. Only remote gates are
    # cat-entangled, and each consumes a single pair.
    return float(REMOTE_GATE_EBIT_COST)
