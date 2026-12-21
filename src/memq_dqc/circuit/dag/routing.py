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

"""Remote-gate routing helpers for distributed DAG construction."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from openqasm3 import ast

from memq_dqc.circuit.dag.entanglement import (
    _build_entanglement_statements,
    _build_entanglement_swap_statement,
)
from memq_dqc.circuit.dag.remap import (
    _circuit_qubit_to_physical_qubit,
    _order_comm_pair,
    _physical_to_circuit_qubit,
    _qpu_id_from_register_name,
    _to_ast_qubit_ref,
)
from memq_dqc.circuit.dag.route_plan import (
    RoutePlan,
    RouteStrategy,
    order_route_plans,
)
from memq_dqc.circuit.dag.swap_builders import (
    PlacementSwap,
    _build_local_swap_gate,
    _build_rswap_statement_from_positions,
    _candidate_comp_slots_for_qpu,
    _validate_local_swap_pair,
)
from memq_dqc.circuit.op import SWAPPED_PAIR_ANNOTATION
from memq_dqc.preprocessing.qasm.ast_utils import rename_quantum_gate
from memq_dqc.preprocessing.qasm.types import (
    CircuitQubit,
    CleanedQuantumGate,
    CleanedStatement,
)

if TYPE_CHECKING:
    from memq_dqc.circuit.dag.link_selector import LinkSelector
    from memq_dqc.network import NetworkGraph, PhysicalQubit
    from memq_dqc.network.network_graph import RemoteRouting


_REMOTE_TWO_QUBIT_GATE_NAME_MAP = {
    "cx": "rcx",
    "cp": "rcp",
    "cry": "rcry",
    "cz": "rcz",
    "swap": "rswap",
}
# A swapped Bell pair feeds a cat-entangled gate. A source-level swap lowers
# to state teleportation instead, which needs two pairs on one direct link.
_SWAPPED_PAIR_GATE_NAMES = frozenset(_REMOTE_TWO_QUBIT_GATE_NAME_MAP) - {
    "swap"
}


def _circuit_qubit_position(qubit: CircuitQubit) -> tuple[int, int]:
    """Return the ``(qpu_id, slot)`` schedule-space position of a qubit."""
    return (
        _qpu_id_from_register_name(qubit.register_name),
        qubit.index,
    )


def _build_remote_gate_statements(
    statement: CleanedQuantumGate,
    mapped_node: ast.Statement,
    network_qubit_a: PhysicalQubit,
    network_qubit_b: PhysicalQubit,
    gate_qubits: list[CircuitQubit],
    network: NetworkGraph,
    link_selector: LinkSelector,
) -> tuple[list[CleanedStatement], int, list[PlacementSwap]]:
    """Build statements for one remote two-qubit gate execution."""
    raw_comm_pair, local_paths = _select_direct_remote_gate_option(
        network_qubit_a,
        network_qubit_b,
        network,
        link_selector,
    )
    return _build_remote_gate_statements_on_pair(
        statement=statement,
        mapped_node=mapped_node,
        network_qubit_a=network_qubit_a,
        network_qubit_b=network_qubit_b,
        gate_qubits=gate_qubits,
        network=network,
        raw_comm_pair=raw_comm_pair,
        local_paths=local_paths,
    )


def _build_remote_gate_statements_on_pair(
    statement: CleanedQuantumGate,
    mapped_node: ast.Statement,
    network_qubit_a: PhysicalQubit,
    network_qubit_b: PhysicalQubit,
    gate_qubits: list[CircuitQubit],
    network: NetworkGraph,
    raw_comm_pair: tuple[PhysicalQubit, PhysicalQubit],
    local_paths: tuple[list[PhysicalQubit], list[PhysicalQubit]],
    swap_links: tuple[tuple[PhysicalQubit, PhysicalQubit], ...] | None = None,
) -> tuple[list[CleanedStatement], int, list[PlacementSwap]]:
    """Build one remote gate on an already chosen communication pair.

    Args:
        statement: The source two-qubit gate.
        mapped_node: Its AST node with operands mapped to physical qubits.
        network_qubit_a: Physical qubit holding the first operand.
        network_qubit_b: Physical qubit holding the second operand.
        gate_qubits: The gate operands in schedule space.
        network: Network graph used to resolve communication pairs.
        raw_comm_pair: The communication qubits the gate's Bell pair sits on.
        local_paths: Local path from each operand to its communication
            qubit.
        swap_links: When the Bell pair is delivered by entanglement
            swapping, the elementary links that supply it. ``None`` when
            ``raw_comm_pair`` is itself a physical link.

    Returns:
        The emitted statements, the number of local swaps among them, and
        the physical position swaps they perform.
    """
    # The remote gate acts on the last computation qubit before each
    # communication qubit, after any local swaps have been applied.
    updated_gate_qubit_a = (
        local_paths[0][-2] if len(local_paths[0]) > 1 else network_qubit_a
    )
    updated_gate_qubit_b = (
        local_paths[1][-2] if len(local_paths[1]) > 1 else network_qubit_b
    )
    remote_gate_qubits = [
        _physical_to_circuit_qubit(updated_gate_qubit_a),
        _physical_to_circuit_qubit(updated_gate_qubit_b),
    ]

    gate_statements: list[CleanedStatement] = []
    placement_swaps: list[PlacementSwap] = []
    local_swaps_added = 0
    for local_path in local_paths:
        # Already adjacent to the communication qubit; no local swap needed.
        if len(local_path) <= 2:
            continue

        # Move the data qubit toward the communication qubit one local hop
        # at a time.
        for comp_qubit_pos in range(len(local_path) - 2):
            q0 = _physical_to_circuit_qubit(local_path[comp_qubit_pos])
            q1 = _physical_to_circuit_qubit(local_path[comp_qubit_pos + 1])
            _validate_local_swap_pair(q0, q1)
            swap_node, swap_qubits = _build_local_swap_gate(q0, q1)
            swap_gate_statement = CleanedQuantumGate(
                statement_type=ast.QuantumGate,
                node=swap_node,
                is_op=True,
                name="swap",
                qubits=swap_qubits,
            )
            gate_statements.append(swap_gate_statement)
            placement_swaps.append(
                (
                    (_qpu_id_from_register_name(q0.register_name), q0.index),
                    (_qpu_id_from_register_name(q1.register_name), q1.index),
                )
            )
            local_swaps_added += 1

    remote_gate_name = _REMOTE_TWO_QUBIT_GATE_NAME_MAP.get(statement.name)
    if remote_gate_name is None:
        raise ValueError(
            "Unsupported remote two-qubit gate "
            f"{statement.name!r}. Supported gates are: "
            f"{sorted(_REMOTE_TWO_QUBIT_GATE_NAME_MAP)}."
        )

    # A source-level swap across QPUs is a remote swap: two state
    # teleportations over two disjoint e-bit pairs, emitted standalone
    # rather than wrapped in cat-entanglement. Build it through the same
    # helper every other rswap origin uses so the operand payload matches.
    if remote_gate_name == "rswap":
        gate_statements.append(
            _build_rswap_statement_from_positions(
                pos0=_circuit_qubit_position(remote_gate_qubits[0]),
                pos1=_circuit_qubit_position(remote_gate_qubits[1]),
                network=network,
            )
        )
        return gate_statements, local_swaps_added, placement_swaps

    comm_pair = _order_comm_pair(gate_qubits, raw_comm_pair)
    remote_gate_qubits.extend(
        [
            _physical_to_circuit_qubit(comm_pair[0]),
            _physical_to_circuit_qubit(comm_pair[1]),
        ]
    )
    updated_node = rename_quantum_gate(
        cast(ast.QuantumGate, mapped_node),
        remote_gate_name,
    )
    updated_node.qubits = [
        _to_ast_qubit_ref(qubit) for qubit in remote_gate_qubits
    ]
    remote_gate_statement = CleanedQuantumGate(
        statement_type=statement.statement_type,
        node=updated_node,
        is_op=statement.is_op,
        name=remote_gate_name,
        qubits=remote_gate_qubits,
    )

    cat_ent_gate, cat_disent_gate = _build_entanglement_statements(
        remote_gate_qubits[:2],
        (comm_pair,),
    )

    if swap_links is not None:
        # The catent consumes the pair this swap delivers instead of
        # generating one. It is marked as such, and the swap comes
        # immediately before it.
        cast(ast.QuantumGate, cat_ent_gate.node).annotations.append(
            ast.Annotation(SWAPPED_PAIR_ANNOTATION)
        )
        gate_statements.append(
            _build_entanglement_swap_statement(
                remote_gate_qubits[:2],
                swap_links,
            )
        )
    gate_statements.append(cat_ent_gate)
    gate_statements.append(remote_gate_statement)
    gate_statements.append(cat_disent_gate)

    return gate_statements, local_swaps_added, placement_swaps


def _select_direct_remote_gate_option(
    network_qubit_a: PhysicalQubit,
    network_qubit_b: PhysicalQubit,
    network: NetworkGraph,
    link_selector: LinkSelector,
) -> tuple[
    tuple[PhysicalQubit, PhysicalQubit],
    tuple[list[PhysicalQubit], list[PhysicalQubit]],
]:
    """Return a direct remote-gate option, balancing equal-cost links."""
    valid_options = [
        option
        for option in network.get_comm_pair_options(
            network_qubit_a,
            network_qubit_b,
        )
        if _remote_local_paths_are_valid(option[2])
    ]
    if not valid_options:
        raise ValueError(
            "No valid direct remote-gate path keeps data operands on "
            "computation qubits."
        )
    return link_selector.select(valid_options)


def _remote_local_paths_are_valid(
    local_paths: tuple[list[PhysicalQubit], list[PhysicalQubit]],
) -> bool:
    """Return whether both local paths keep data qubits on computation nodes."""
    return all(_remote_local_path_is_valid(path) for path in local_paths)


def _remote_local_path_is_valid(local_path: list[PhysicalQubit]) -> bool:
    """Return whether one local path is valid for remote gate execution."""
    # The path must start on a computation qubit and end on a communication
    # qubit, with only computation qubits in between.
    if len(local_path) < 2:
        return False
    if not local_path[0].is_computation:
        return False
    if not local_path[-1].is_communication:
        return False
    if not local_path[-2].is_computation:
        return False
    return all(qubit.is_computation for qubit in local_path[:-1])


def _is_non_routable_direct_remote_gate_error(error: ValueError) -> bool:
    """Return whether a direct remote-gate error should not trigger routing."""
    return (
        "No valid direct remote-gate path keeps data operands on "
        "computation qubits."
        in str(error)
        or "Unsupported remote two-qubit gate " in str(error)
        # A remote swap needs two disjoint e-bit pairs. Routing the gate
        # through an intermediary QPU cannot supply them, so surface the
        # teleportation error rather than a misleading routing failure.
        or "State teleportation not supported" in str(error)
    )


def _route_plans(
    statement: CleanedQuantumGate,
    gate_qubits: list[CircuitQubit],
    network: NetworkGraph,
    remote_routing: RemoteRouting,
) -> list[RoutePlan]:
    """Return route plans for a nonadjacent remote gate, most preferred first.

    Under ``"movement"``, and whenever no swapped pair is feasible, these are
    the two data-movement plans in operand order, exactly as the builder has
    always tried them.
    """
    network_qubits = (
        _circuit_qubit_to_physical_qubit(gate_qubits[0]),
        _circuit_qubit_to_physical_qubit(gate_qubits[1]),
    )
    movement_plans = [
        _plan_movement(network_qubits, network, moving_operand_idx)
        for moving_operand_idx in (0, 1)
    ]
    swap_plan = (
        _plan_entanglement_swap(statement, network_qubits, network)
        if remote_routing == "entanglement_swap"
        else None
    )
    return order_route_plans(movement_plans, swap_plan)


def _plan_movement(
    network_qubits: tuple[PhysicalQubit, PhysicalQubit],
    network: NetworkGraph,
    moving_operand_idx: int,
) -> RoutePlan:
    """Plan moving one operand next to the other with remote swaps."""
    try:
        qpu_path = network.get_qpu_route(
            network_qubits[moving_operand_idx].qpu_id,
            network_qubits[1 - moving_operand_idx].qpu_id,
        )
    except ValueError as no_route_error:
        return RoutePlan(
            strategy=RouteStrategy.MOVEMENT,
            qpu_path=(),
            moving_operand_idx=moving_operand_idx,
            infeasible_reason=str(no_route_error),
        )
    return RoutePlan(
        strategy=RouteStrategy.MOVEMENT,
        qpu_path=tuple(qpu_path),
        moving_operand_idx=moving_operand_idx,
    )


def _plan_entanglement_swap(
    statement: CleanedQuantumGate,
    network_qubits: tuple[PhysicalQubit, PhysicalQubit],
    network: NetworkGraph,
) -> RoutePlan | None:
    """Plan a swapped Bell pair through one intermediary QPU, if feasible.

    Returns ``None`` when the gate cannot run on a swapped pair or when no
    intermediary has the links and the Bell-measurement coupling required.
    Among feasible options the one needing the fewest local swaps wins,
    with deterministic label tie-breaking.
    """
    if statement.name not in _SWAPPED_PAIR_GATE_NAMES:
        return None
    options = [
        option
        for option in network.get_entanglement_swap_options(*network_qubits)
        if _remote_local_paths_are_valid(option[2])
    ]
    if not options:
        return None
    _, links, local_paths = options[0]
    return RoutePlan(
        strategy=RouteStrategy.ENTANGLEMENT_SWAP,
        qpu_path=(
            network_qubits[0].qpu_id,
            links[0][1].qpu_id,
            network_qubits[1].qpu_id,
        ),
        links=links,
        local_paths=(tuple(local_paths[0]), tuple(local_paths[1])),
    )


def _lower_route_plan(
    plan: RoutePlan,
    statement: CleanedQuantumGate,
    mapped_node: ast.Statement,
    gate_qubits: list[CircuitQubit],
    circuit_qubit_to_physical_window: dict[int, tuple[int, int]],
    comp_capacity_by_schedule_qpu: dict[int, int] | None,
    network: NetworkGraph,
    link_selector: LinkSelector,
) -> tuple[list[CleanedStatement], int, list[PlacementSwap]]:
    """Lower one route plan into distributed statements.

    Raises:
        ValueError: If the plan has no route or cannot be built.
    """
    if plan.infeasible_reason is not None:
        raise ValueError(plan.infeasible_reason)
    if plan.strategy is RouteStrategy.ENTANGLEMENT_SWAP:
        # The data operands stay where they are, so the swapped pair joins
        # them directly: no rswap is emitted and no computation slot on the
        # intermediary is used.
        return _build_remote_gate_statements_on_pair(
            statement=statement,
            mapped_node=mapped_node,
            network_qubit_a=_circuit_qubit_to_physical_qubit(gate_qubits[0]),
            network_qubit_b=_circuit_qubit_to_physical_qubit(gate_qubits[1]),
            gate_qubits=gate_qubits,
            network=network,
            raw_comm_pair=(plan.links[0][0], plan.links[-1][1]),
            local_paths=(list(plan.local_paths[0]), list(plan.local_paths[1])),
            swap_links=plan.links,
        )
    if plan.moving_operand_idx is None:
        raise RuntimeError("A movement route plan must name its operand.")
    return _build_routed_remote_gate_statements(
        statement=statement,
        mapped_node=mapped_node,
        gate_qubits=gate_qubits,
        circuit_qubit_to_physical_window=circuit_qubit_to_physical_window,
        comp_capacity_by_schedule_qpu=comp_capacity_by_schedule_qpu,
        network=network,
        moving_operand_idx=plan.moving_operand_idx,
        route_qpu_ids=list(plan.qpu_path),
        link_selector=link_selector,
    )


def _build_routed_remote_gate_statements(
    statement: CleanedQuantumGate,
    mapped_node: ast.Statement,
    gate_qubits: list[CircuitQubit],
    circuit_qubit_to_physical_window: dict[int, tuple[int, int]],
    comp_capacity_by_schedule_qpu: dict[int, int] | None,
    network: NetworkGraph,
    moving_operand_idx: int,
    route_qpu_ids: list[int],
    link_selector: LinkSelector,
) -> tuple[list[CleanedStatement], int, list[PlacementSwap]]:
    """Build statements for a routed remote gate via intermediary QPUs."""
    moving_gate_qubit = gate_qubits[moving_operand_idx]
    static_gate_qubit = gate_qubits[1 - moving_operand_idx]
    static_network_qubit = _circuit_qubit_to_physical_qubit(static_gate_qubit)
    if len(route_qpu_ids) <= 2:
        raise ValueError(
            "Routed remote-gate execution requires at least one intermediary "
            f"QPU for directional movement {route_qpu_ids!r}."
        )

    # Track the moving operand as it is routed toward the target.
    moved_pos = (
        _qpu_id_from_register_name(moving_gate_qubit.register_name),
        moving_gate_qubit.index,
    )
    static_pos = (
        _qpu_id_from_register_name(static_gate_qubit.register_name),
        static_gate_qubit.index,
    )
    routed_statements: list[CleanedStatement] = []
    placement_swaps: list[PlacementSwap] = []

    # Stop one QPU before the target. The final interaction is still a
    # remote gate, not another routed hop onto the target QPU.
    for next_qpu_id in route_qpu_ids[1:-1]:
        rswap_statement, next_pos, placement_swap = (
            _build_routed_remote_gate_hop(
                moved_pos=moved_pos,
                static_pos=static_pos,
                next_qpu_id=next_qpu_id,
                circuit_qubit_to_physical_window=(
                    circuit_qubit_to_physical_window
                ),
                comp_capacity_by_schedule_qpu=comp_capacity_by_schedule_qpu,
                network=network,
            )
        )
        routed_statements.append(rswap_statement)
        placement_swaps.append(placement_swap)
        moved_pos = next_pos

    moved_gate_qubit = CircuitQubit(
        register_name=f"q{moved_pos[0]}",
        index=moved_pos[1],
    )
    moved_network_qubit = _circuit_qubit_to_physical_qubit(moved_gate_qubit)

    # Preserve the original gate operand order after routing one operand.
    if moving_operand_idx == 0:
        ordered_gate_qubits = [moved_gate_qubit, static_gate_qubit]
        network_gate_qubits = (moved_network_qubit, static_network_qubit)
    else:
        ordered_gate_qubits = [static_gate_qubit, moved_gate_qubit]
        network_gate_qubits = (static_network_qubit, moved_network_qubit)

    (
        routed_gate_statements,
        added_local_swaps,
        routed_gate_placement_swaps,
    ) = _build_remote_gate_statements(
        statement=statement,
        mapped_node=mapped_node,
        network_qubit_a=network_gate_qubits[0],
        network_qubit_b=network_gate_qubits[1],
        gate_qubits=ordered_gate_qubits,
        network=network,
        link_selector=link_selector,
    )
    routed_statements.extend(routed_gate_statements)
    placement_swaps.extend(routed_gate_placement_swaps)

    return routed_statements, added_local_swaps, placement_swaps


def _build_routed_remote_gate_hop(
    moved_pos: tuple[int, int],
    static_pos: tuple[int, int],
    next_qpu_id: int,
    circuit_qubit_to_physical_window: dict[int, tuple[int, int]],
    comp_capacity_by_schedule_qpu: dict[int, int] | None,
    network: NetworkGraph,
) -> tuple[CleanedQuantumGate, tuple[int, int], PlacementSwap]:
    """Build one routed ``rswap`` hop for a moving remote-gate operand."""
    candidate_slots = _candidate_comp_slots_for_qpu(
        qpu_id=next_qpu_id,
        circuit_qubit_to_physical_window=circuit_qubit_to_physical_window,
        comp_capacity_by_schedule_qpu=comp_capacity_by_schedule_qpu,
    )
    if not candidate_slots:
        raise ValueError(
            "No computation slot available on intermediary QPU "
            f"{next_qpu_id} while routing remote gate."
        )

    # Try intermediary slots in preference order until one produces a valid
    # routed swap and does not collide with the static operand.
    for candidate_slot in candidate_slots:
        next_pos = (next_qpu_id, candidate_slot)
        if next_pos == static_pos:
            continue
        try:
            rswap_statement = _build_rswap_statement_from_positions(
                pos0=moved_pos,
                pos1=next_pos,
                network=network,
            )
        except ValueError:
            continue
        return rswap_statement, next_pos, (moved_pos, next_pos)

    raise ValueError(
        "Unable to build routed remote gate hop from "
        f"position {moved_pos} to QPU {next_qpu_id}."
    )
