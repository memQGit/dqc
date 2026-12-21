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

"""Route selection, lowering, and ownership for swapped Bell pairs (#117).

These tests check that the compiler builds a legal route. Whether the route
implements the right quantum operation is checked separately, by physical
simulation, in ``tests/builder/test_entanglement_swap_protocol.py``.
"""

import json
import math

import pytest
from openqasm3 import ast

from memq_dqc import Compiler
from memq_dqc.circuit import Op
from memq_dqc.circuit.dag.route_plan import (
    RoutePlan,
    RouteStrategy,
    order_route_plans,
)
from memq_dqc.circuit.entanglement_swap import (
    swap_delivered_pair,
    swap_supplied_catents,
    validate_swap_operands,
)
from memq_dqc.network import NetworkGraph, PhysicalQubit, generate_network
from memq_dqc.network.network_graph import remote_routing_options
from memq_dqc.partition import QPU, BasePartitioner
from memq_dqc.preprocessing.qasm.types import CircuitQubit
from memq_dqc.verify import (
    manual_cost_verification,
    verify_distributed_circuit,
)

_HEADER = 'OPENQASM 3.0;\ninclude "stdgates.inc";\n'


def _one_qubit_per_qpu(num_qpus):
    class _OneQubitPerQpu(BasePartitioner):
        def run(self):
            self.schedule = [{QPU(id=qpu): {qpu} for qpu in range(num_qpus)}]
            self.windows = [self.circuit.mono.ops]

    return _OneQubitPerQpu


def _compile(network, body, *, num_qubits=3, **options):
    compiler = Compiler(
        f"{_HEADER}qubit[{num_qubits}] q;\n{body}",
        network,
        algo=_one_qubit_per_qpu(num_qubits),
    )
    compiler.compile(**options)
    return compiler


def _names(compiler):
    return [op.name for op in compiler.distributed_circuit.ops]


def _remote_edge(network, a, b):
    return (
        network.graph.has_edge(a, b)
        and network.graph.edges[a, b]["connection_type"] == "remote"
    )


def _local_edge(network, a, b):
    return (
        network.graph.has_edge(a, b)
        and network.graph.edges[a, b]["connection_type"] == "local"
    )


def _comp(qpu, index=0):
    return PhysicalQubit(qpu, index, "computation")


# --------------------------------------------------------------------------
# Route discovery: which swapped routes physically exist?
# --------------------------------------------------------------------------


def test_swap_options_use_real_links_and_a_coupled_distinct_pair(
    make_swap_network,
):
    network = make_swap_network(links_per_pair=2)

    options = network.get_entanglement_swap_options(_comp(0), _comp(2))

    assert options
    for _, (link_a, link_b), (path_a, path_b) in options:
        comm_a, mid_a = link_a
        mid_b, comm_b = link_b
        # Every elementary pair sits on a physical link.
        assert _remote_edge(network, comm_a, mid_a)
        assert _remote_edge(network, mid_b, comm_b)
        # The delivered pair is exactly the one no physical link provides.
        assert not network.graph.has_edge(comm_a, comm_b)
        # The Bell measurement needs two distinct, coupled qubits of QPU 1.
        assert mid_a != mid_b
        assert mid_a.qpu_id == mid_b.qpu_id == 1
        assert _local_edge(network, mid_a, mid_b)
        assert all(q.is_communication for q in (*link_a, *link_b))
        assert (comm_a.qpu_id, comm_b.qpu_id) == (0, 2)
        # Each operand reaches its own communication qubit.
        assert (path_a[0], path_a[-1]) == (_comp(0), comm_a)
        assert (path_b[0], path_b[-1]) == (_comp(2), comm_b)


def test_swap_options_are_deterministically_ordered(make_swap_network):
    network = make_swap_network(links_per_pair=2)

    first = network.get_entanglement_swap_options(_comp(0), _comp(2))
    second = network.get_entanglement_swap_options(_comp(0), _comp(2))

    assert first == second
    keys = [
        (cost, *(qubit.label for link in links for qubit in link))
        for cost, links, _ in first
    ]
    assert keys == sorted(keys)
    assert len(first) > 1  # The ordering is actually exercised.


def test_swap_options_follow_operand_order(make_swap_network):
    network = make_swap_network()

    ((_, forward, _),) = network.get_entanglement_swap_options(
        _comp(0), _comp(2)
    )
    ((_, reverse, _),) = network.get_entanglement_swap_options(
        _comp(2), _comp(0)
    )

    assert reverse == (forward[1][::-1], forward[0][::-1])


def test_no_swap_option_without_bell_measurement_coupling(make_swap_network):
    network = make_swap_network(bell_measurement=False)

    assert network.get_entanglement_swap_options(_comp(0), _comp(2)) == []
    assert not network.supports_entanglement_swap(0, 2)


def test_no_swap_option_when_one_qubit_terminates_both_links(tmp_path):
    # QPU 1 has a single communication qubit wired to both neighbours. It
    # can hold only one Bell pair, so there is nothing to Bell-measure.
    data = generate_network(3, 2, "chain", links_per_pair=1)
    shared, spare, far = "c_1_0", "c_1_1", "c_2_0"
    data["qubits"][spare]["remoteConnections"].remove(far)
    data["qubits"][far]["remoteConnections"].remove(spare)
    data["qubits"][shared]["remoteConnections"].append(far)
    data["qubits"][far]["remoteConnections"].append(shared)
    for connection in data["connections"]:
        if {connection["qubit1"], connection["qubit2"]} == {spare, far}:
            connection["qubit1"], connection["qubit2"] = shared, far
    # Even a coupling to the unused spare does not help: the spare has no
    # link of its own.
    data["qubits"][shared]["localConnections"].append(spare)
    data["qubits"][spare]["localConnections"].append(shared)
    data["connections"].append(
        {"qubit1": shared, "qubit2": spare, "type": "local"}
    )
    path = tmp_path / "shared_comm.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    network = NetworkGraph(str(path))

    assert network.get_entanglement_swap_options(_comp(0), _comp(2)) == []
    assert not network.supports_entanglement_swap(0, 2)


def test_swap_options_reject_invalid_operands(make_swap_network):
    network = make_swap_network()
    comm = network.communication_qubits()[0]

    with pytest.raises(ValueError, match="different QPUs"):
        network.get_entanglement_swap_options(_comp(0, 0), _comp(0, 1))
    with pytest.raises(ValueError, match="computation qubits"):
        network.get_entanglement_swap_options(comm, _comp(2))


def test_swap_is_two_hop_only(make_swap_network):
    network = make_swap_network(num_qpus=4)

    assert network.supports_entanglement_swap(0, 2)
    assert network.supports_entanglement_swap(1, 3)
    assert not network.supports_entanglement_swap(0, 3)
    assert not network.supports_entanglement_swap(0, 1)
    assert not network.supports_entanglement_swap(1, 1)


# --------------------------------------------------------------------------
# Cost model: an estimate must equal what the plan lowers to.
# --------------------------------------------------------------------------


def test_gate_cost_estimate_is_policy_aware(make_swap_network):
    network = make_swap_network(links_per_pair=2)

    assert network.remote_gate_ebit_cost(0, 2) == 3
    assert network.remote_gate_ebit_cost(0, 2, remote_routing="movement") == 3
    assert (
        network.remote_gate_ebit_cost(0, 2, remote_routing="entanglement_swap")
        == 2
    )
    # A direct link is never made more expensive by allowing swaps.
    assert (
        network.remote_gate_ebit_cost(0, 1, remote_routing="entanglement_swap")
        == 1
    )


def test_gate_cost_estimate_on_single_pair_links(make_swap_network):
    network = make_swap_network(links_per_pair=1)

    with pytest.raises(ValueError, match="No routed remote-gate path"):
        network.remote_gate_ebit_cost(0, 2)
    assert (
        network.remote_gate_ebit_cost(0, 2, remote_routing="entanglement_swap")
        == 2
    )


def test_gate_cost_estimate_without_any_route(make_swap_network):
    network = make_swap_network(links_per_pair=1, bell_measurement=False)

    with pytest.raises(ValueError, match="No routed remote-gate path"):
        network.remote_gate_ebit_cost(0, 2, remote_routing="entanglement_swap")


@pytest.mark.parametrize(
    "strategy, path, expected",
    [
        (RouteStrategy.MOVEMENT, (0, 1, 2), 3),
        (RouteStrategy.MOVEMENT, (0, 1, 2, 3), 5),
        (RouteStrategy.ENTANGLEMENT_SWAP, (0, 1, 2), 2),
    ],
)
def test_route_plan_cost(strategy, path, expected):
    assert RoutePlan(strategy, path).elementary_pair_cost == expected


def test_infeasible_route_plan_costs_infinity():
    plan = RoutePlan(RouteStrategy.MOVEMENT, (), infeasible_reason="no route")

    assert plan.elementary_pair_cost == math.inf


# --------------------------------------------------------------------------
# Route selection: which feasible plan is tried first?
# --------------------------------------------------------------------------


def _movement(path, idx=0, reason=None):
    return RoutePlan(
        RouteStrategy.MOVEMENT,
        path,
        moving_operand_idx=idx,
        infeasible_reason=reason,
    )


_SWAP = RoutePlan(RouteStrategy.ENTANGLEMENT_SWAP, (0, 1, 2))


def test_selection_keeps_movement_order_without_a_swap_plan():
    plans = [_movement((0, 1, 2, 3), 0), _movement((3, 2, 0), 1)]

    assert order_route_plans(plans, None) == plans


def test_selection_prefers_a_strictly_cheaper_swap():
    plans = [_movement((0, 1, 2), 0), _movement((2, 1, 0), 1)]

    assert order_route_plans(plans, _SWAP) == [_SWAP, *plans]


def test_selection_keeps_existing_route_on_a_cost_tie():
    # A movement route with no intermediary costs one pair, below the swap.
    cheaper = [_movement((0, 2), 0)]
    assert order_route_plans(cheaper, _SWAP) == [*cheaper, _SWAP]

    tie = RoutePlan(RouteStrategy.MOVEMENT, (0, 1, 2))
    swap_at_same_cost = RoutePlan(
        RouteStrategy.ENTANGLEMENT_SWAP, (0, 1, 2, 3)
    )
    assert tie.elementary_pair_cost == swap_at_same_cost.elementary_pair_cost
    assert order_route_plans([tie], swap_at_same_cost) == [
        tie,
        swap_at_same_cost,
    ]


def test_selection_uses_swap_when_no_movement_route_exists():
    plans = [
        _movement((), 0, reason="no route"),
        _movement((), 1, reason="no route"),
    ]

    assert order_route_plans(plans, _SWAP)[0] is _SWAP


# --------------------------------------------------------------------------
# Lowering: what operations implement the chosen plan?
# --------------------------------------------------------------------------


@pytest.mark.parametrize("links_per_pair", [1, 2])
def test_acceptance_swapped_gate_on_three_qpu_line(
    make_swap_network, links_per_pair
):
    """Issue #117 acceptance check on A-B-C."""
    network = make_swap_network(links_per_pair=links_per_pair)
    compiler = _compile(
        network, "cx q[0], q[2];\n", remote_routing="entanglement_swap"
    )
    ops = compiler.distributed_circuit.ops

    assert _names(compiler) == ["eswap", "catent", "rcx", "catdisent"]
    eswap, catent, rcx, catdisent = ops

    # The data operands stay on A and C; nothing at B's computation
    # register is touched, and no state is moved.
    data = (CircuitQubit("q0", 0), CircuitQubit("q2", 0))
    for op in ops:
        assert op.qubits[:2] == data
    assert not any(
        qubit.register_name == "q1" for op in ops for qubit in op.qubits
    )
    assert "rswap" not in _names(compiler)
    assert compiler.distributed_circuit.num_local_swaps_added == 0

    # The swap consumes two pairs on real links and measures two distinct
    # coupled qubits at B.
    physical = eswap.ebit_pairs
    assert physical is not None and len(physical) == 2
    for pair in physical:
        assert _remote_edge(network, *pair)
    mid_a, mid_b = physical[0][1], physical[1][0]
    assert mid_a != mid_b and mid_a.qpu_id == mid_b.qpu_id == 1
    assert _local_edge(network, mid_a, mid_b)
    assert tuple(eswap.qubits[3:5]) == (
        CircuitQubit("c1", mid_a.qubit_id),
        CircuitQubit("c1", mid_b.qubit_id),
    )

    # The gate runs on exactly the pair the swap delivers.
    delivered = swap_delivered_pair(eswap.qubits)
    assert tuple(catent.qubits[2:]) == delivered
    assert tuple(rcx.qubits[2:]) == delivered
    assert catdisent.qubits == catent.qubits
    assert swap_supplied_catents(ops) == {catent.op_id: eswap.op_id}
    # The catent states in the emitted program that it generates no pair.
    assert catent.uses_swapped_pair
    assert not any(op.uses_swapped_pair for op in (eswap, rcx, catdisent))
    assert "@memq.swapped_pair\ncatent " in compiler.distributed_qasm

    # Two elementary pairs instead of three, reported consistently.
    assert compiler.cost == 2.0
    assert manual_cost_verification(compiler.distributed_qasm) == 2
    assert compiler.distributed_circuit.num_remote_gates == 1


def test_swapped_route_preserves_placement_but_movement_does_not(
    make_swap_network,
):
    network = make_swap_network(links_per_pair=2)
    body = "cx q[0], q[2];\nh q[0];\nh q[1];\nh q[2];\n"

    swapped = _compile(network, body, remote_routing="entanglement_swap")
    moved = _compile(network, body, remote_routing="movement")

    def trailing_hadamards(compiler):
        return [
            op.qubits[0].register_name
            for op in compiler.distributed_circuit.ops
            if op.name == "h"
        ]

    # After the swapped gate each logical qubit is still on its own QPU.
    assert trailing_hadamards(swapped) == ["q0", "q1", "q2"]
    # The existing route exchanged logical qubit 0 with the bystander that
    # was sitting on the intermediary, displacing both.
    assert trailing_hadamards(moved) == ["q1", "q0", "q2"]
    assert (swapped.cost, moved.cost) == (2.0, 3.0)


def test_swapped_gate_does_not_need_a_free_slot_at_the_intermediary(
    make_swap_network,
):
    # One computation qubit per QPU, all occupied.
    network = make_swap_network(computation_qubits_per_qpu=1)

    compiler = _compile(
        network, "cx q[0], q[2];\n", remote_routing="entanglement_swap"
    )

    assert _names(compiler) == ["eswap", "catent", "rcx", "catdisent"]


@pytest.mark.parametrize(
    "gate, remote_name",
    [
        ("cx q[0], q[2];", "rcx"),
        ("cx q[2], q[0];", "rcx"),
        ("cz q[0], q[2];", "rcz"),
        ("cp(0.3) q[0], q[2];", "rcp"),
        ("cry(0.3) q[2], q[0];", "rcry"),
    ],
)
def test_supported_gates_and_directions(make_swap_network, gate, remote_name):
    compiler = _compile(
        make_swap_network(), f"{gate}\n", remote_routing="entanglement_swap"
    )
    eswap, catent, remote_gate, _ = compiler.distributed_circuit.ops

    assert remote_gate.name == remote_name
    control, target = remote_gate.qubits[:2]
    comm_control, comm_target = catent.qubits[2:]
    # Each end of the delivered pair sits with the operand it serves.
    assert comm_control.register_name == "c" + control.register_name[1:]
    assert comm_target.register_name == "c" + target.register_name[1:]
    assert swap_delivered_pair(eswap.qubits) == (comm_control, comm_target)


def test_local_swaps_bring_data_to_the_link_within_its_own_qpu(
    make_swap_network,
):
    # On a 2x2 grid the single communication qubit is not next to slot 3.
    network = make_swap_network(computation_qubits_per_qpu=4)

    class _FarCorner(BasePartitioner):
        def run(self):
            self.schedule = [
                {QPU(id=0): {0, 1, 2, 3}, QPU(id=1): set(), QPU(id=2): {4}}
            ]
            self.windows = [self.circuit.mono.ops]

    compiler = Compiler(
        f"{_HEADER}qubit[5] q;\ncx q[3], q[4];\n", network, algo=_FarCorner
    )
    compiler.compile(remote_routing="entanglement_swap")
    ops = compiler.distributed_circuit.ops

    assert [op.name for op in ops][-4:] == [
        "eswap",
        "catent",
        "rcx",
        "catdisent",
    ]
    local_swaps = [op for op in ops if op.name == "swap"]
    assert local_swaps
    assert compiler.distributed_circuit.num_local_swaps_added == len(
        local_swaps
    )
    # Local swaps stay inside the operand's own QPU; the intermediary's
    # computation qubits are never involved.
    assert {q.register_name for op in local_swaps for q in op.qubits} == {"q0"}
    assert compiler.cost == 2.0


# --------------------------------------------------------------------------
# Fallback: the existing route stays available.
# --------------------------------------------------------------------------


def test_default_policy_is_movement(make_swap_network):
    network = make_swap_network(links_per_pair=2)

    default = _compile(network, "cx q[0], q[2];\n")
    explicit = _compile(network, "cx q[0], q[2];\n", remote_routing="movement")

    assert "eswap" not in _names(default)
    assert "rswap" in _names(default)
    assert default.distributed_qasm == explicit.distributed_qasm
    assert default.cost == 3.0


def test_falls_back_to_movement_without_bell_measurement(make_swap_network):
    network = make_swap_network(links_per_pair=2, bell_measurement=False)

    swapped = _compile(
        network, "cx q[0], q[2];\n", remote_routing="entanglement_swap"
    )
    moved = _compile(network, "cx q[0], q[2];\n", remote_routing="movement")

    assert swapped.distributed_qasm == moved.distributed_qasm
    assert swapped.cost == 3.0


def test_direct_links_are_unaffected_by_the_policy(make_swap_network):
    network = make_swap_network(links_per_pair=2)

    swapped = _compile(
        network, "cx q[0], q[1];\n", remote_routing="entanglement_swap"
    )
    moved = _compile(network, "cx q[0], q[1];\n", remote_routing="movement")

    assert _names(swapped) == ["catent", "rcx", "catdisent"]
    assert swapped.distributed_qasm == moved.distributed_qasm


def test_three_hop_gate_falls_back_to_movement(make_swap_network):
    network = make_swap_network(num_qpus=4, links_per_pair=2)

    swapped = _compile(
        network,
        "cx q[0], q[3];\n",
        num_qubits=4,
        remote_routing="entanglement_swap",
    )

    assert "eswap" not in _names(swapped)
    assert _names(swapped).count("rswap") == 2
    assert swapped.cost == 5.0


def test_source_swap_gate_keeps_using_state_teleportation(make_swap_network):
    network = make_swap_network(links_per_pair=2)

    swapped = _compile(
        network, "swap q[0], q[2];\n", remote_routing="entanglement_swap"
    )
    moved = _compile(network, "swap q[0], q[2];\n", remote_routing="movement")

    assert "eswap" not in _names(swapped)
    assert swapped.distributed_qasm == moved.distributed_qasm


def test_no_route_at_all_fails_clearly(make_swap_network):
    network = make_swap_network(links_per_pair=1, bell_measurement=False)

    with pytest.raises(ValueError, match="No routed remote-gate path"):
        _compile(
            network, "cx q[0], q[2];\n", remote_routing="entanglement_swap"
        )


def test_single_pair_links_cannot_be_routed_by_movement(make_swap_network):
    """The case the existing route cannot handle and swapping can."""
    network = make_swap_network(links_per_pair=1)

    with pytest.raises(ValueError, match="No routed remote-gate path"):
        _compile(network, "cx q[0], q[2];\n", remote_routing="movement")

    assert (
        _compile(
            network, "cx q[0], q[2];\n", remote_routing="entanglement_swap"
        ).cost
        == 2.0
    )


def test_choice_between_two_intermediaries_is_deterministic(
    make_swap_network,
):
    # A diamond: 0 reaches 3 through either 1 or 2.
    network = make_swap_network(
        num_qpus=4, arrangement=[(0, 1), (0, 2), (1, 3), (2, 3)]
    )
    body = "cx q[0], q[3];\n"

    runs = [
        _compile(
            network, body, num_qubits=4, remote_routing="entanglement_swap"
        )
        for _ in range(3)
    ]

    assert len({run.distributed_qasm for run in runs}) == 1
    eswap = runs[0].distributed_circuit.ops[0]
    # Lowest-labelled feasible route: through QPU 1.
    assert {q.register_name for q in eswap.qubits[3:5]} == {"c1"}


def test_default_policy_keeps_two_argument_cost_overrides_working(
    make_swap_network,
):
    """Code written before routing policies existed must not break."""
    calls = []

    class _LegacyNetwork(NetworkGraph):
        # The accessor's signature before remote_routing was added.
        def remote_gate_ebit_cost(self, qpu_a, qpu_b):
            calls.append((qpu_a, qpu_b))
            return super().remote_gate_ebit_cost(qpu_a, qpu_b)

    network = make_swap_network(links_per_pair=2, intra_qpu="all_to_all")
    network.__class__ = _LegacyNetwork
    gates = "".join(
        f"cx q[{a}], q[{b}];\n" for a in range(6) for b in range(a + 1, 6)
    )
    compiler = Compiler(f"{_HEADER}qubit[6] q;\n{gates}", network)

    compiler.compile()

    assert calls, "The built-in partitioner should have priced remote gates."
    assert "eswap" not in _names(compiler)


def test_remote_routing_options_are_empty_only_for_the_default():
    assert remote_routing_options("movement") == {}
    assert remote_routing_options("entanglement_swap") == {
        "remote_routing": "entanglement_swap"
    }


def test_builtin_partitioner_compiles_on_single_pair_links(
    make_swap_network,
):
    network = make_swap_network(
        computation_qubits_per_qpu=2, intra_qpu="all_to_all"
    )
    gates = "".join(
        f"cx q[{a}], q[{b}];\n" for a in range(6) for b in range(a + 1, 6)
    )
    prepare = "".join(f"h q[{i}];\n" for i in range(6))
    measure = "".join(f"c[{i}] = measure q[{i}];\n" for i in range(6))
    body = f"bit[6] c;\n{prepare}{gates}{measure}"
    compiler = Compiler(f"{_HEADER}qubit[6] q;\n{body}", network)

    compiler.compile(remote_routing="entanglement_swap", group_gates=False)

    assert "eswap" in _names(compiler)
    assert "rswap" not in _names(compiler)
    artifacts = compiler.get_verification_artifacts()
    assert verify_distributed_circuit(
        artifacts.original_program,
        artifacts.distributed_program,
        method="statevector",
    )


# --------------------------------------------------------------------------
# Options and unsupported combinations fail explicitly.
# --------------------------------------------------------------------------


def test_unknown_policy_is_rejected(make_swap_network):
    with pytest.raises(ValueError, match="Unknown remote_routing 'teleport'"):
        _compile(
            make_swap_network(), "cx q[0], q[2];\n", remote_routing="teleport"
        )


def test_deferred_ebit_assignment_is_rejected(make_swap_network):
    with pytest.raises(ValueError, match="requires ebit_assignment=True"):
        _compile(
            make_swap_network(),
            "cx q[0], q[2];\n",
            remote_routing="entanglement_swap",
            ebit_assignment=False,
        )


def test_scheduling_instance_export_is_rejected(make_swap_network):
    compiler = _compile(
        make_swap_network(),
        "cx q[0], q[2];\n",
        remote_routing="entanglement_swap",
    )

    with pytest.raises(NotImplementedError, match="entanglement-swapped"):
        compiler.to_scheduling_instance()


def test_swapped_gate_closes_an_open_gate_group(make_swap_network):
    # Both gates share control q[0]; the first is direct, the second is not.
    network = make_swap_network(links_per_pair=2)

    compiler = _compile(
        network,
        "cx q[0], q[1];\ncx q[0], q[2];\n",
        remote_routing="entanglement_swap",
        group_gates=True,
    )

    assert _names(compiler) == [
        "catent",
        "rcx",
        "catdisent",
        "eswap",
        "catent",
        "rcx",
        "catdisent",
    ]
    assert compiler.cost == 3.0  # One direct pair plus two swapped links.


# --------------------------------------------------------------------------
# Ownership of the delivered pair.
# --------------------------------------------------------------------------

_SWAP_QUBITS = [
    ("q0", 0),
    ("q2", 0),
    ("c0", 0),
    ("c1", 0),
    ("c1", 1),
    ("c2", 0),
]
_PAIR_QUBITS = [("q0", 0), ("q2", 0), ("c0", 0), ("c2", 0)]


def _op(op_id, name, qubits, *, swapped_pair=False):
    annotations = [ast.Annotation("memq.swapped_pair")] if swapped_pair else []
    return _annotated(annotations, op_id, name, qubits)


def _annotated(annotations, op_id, name, qubits):
    node = ast.QuantumGate(
        modifiers=[], name=ast.Identifier(name), arguments=[], qubits=[]
    )
    node.annotations = annotations
    return Op(
        op_id=op_id,
        statement_id=op_id,
        name=name,
        is_remote=name in {"rcx", "rswap", "eswap"},
        qubits=tuple(CircuitQubit(reg, idx) for reg, idx in qubits),
        node=node,
    )


def _swapped_block(first_id=0):
    return [
        _op(first_id, "eswap", _SWAP_QUBITS),
        _op(first_id + 1, "catent", _PAIR_QUBITS, swapped_pair=True),
        _op(first_id + 2, "rcx", _PAIR_QUBITS),
        _op(first_id + 3, "catdisent", _PAIR_QUBITS),
    ]


def test_ownership_maps_each_supplied_catent_to_its_swap():
    ops = [*_swapped_block(0), *_swapped_block(4)]

    assert swap_supplied_catents(ops) == {1: 0, 5: 4}


def test_ownership_ignores_circuits_without_swaps():
    direct = [("q0", 0), ("q1", 0), ("c0", 0), ("c1", 0)]
    ops = [
        _op(0, "catent", direct),
        _op(1, "rcx", direct),
        _op(2, "catdisent", direct),
    ]

    assert swap_supplied_catents(ops) == {}


def test_ownership_rejects_a_pair_consumed_twice():
    ops = [
        *_swapped_block(0),
        _op(4, "catent", _PAIR_QUBITS),
        _op(5, "rcx", _PAIR_QUBITS),
        _op(6, "catdisent", _PAIR_QUBITS),
    ]

    with pytest.raises(ValueError, match="already consumed"):
        swap_supplied_catents(ops)


def test_ownership_rejects_a_catent_missing_the_annotation():
    # Without the marker the catent would generate its own pair, on two
    # qubits that no physical link joins.
    ops = [_op(0, "eswap", _SWAP_QUBITS), _op(1, "catent", _PAIR_QUBITS)]

    with pytest.raises(ValueError, match="not annotated @memq.swapped_pair"):
        swap_supplied_catents(ops)


def test_ownership_rejects_an_annotated_catent_without_a_swap():
    ops = [
        _op(0, "catent", _PAIR_QUBITS, swapped_pair=True),
        _op(1, "rcx", _PAIR_QUBITS),
        _op(2, "catdisent", _PAIR_QUBITS),
    ]

    with pytest.raises(ValueError, match="no pair was delivered"):
        swap_supplied_catents(ops)


def test_ownership_rejects_the_annotation_on_another_operation():
    ops = [*_swapped_block(0), _op(4, "x", [("q0", 0)], swapped_pair=True)]

    with pytest.raises(ValueError, match="only valid on a catent"):
        swap_supplied_catents(ops)


def test_swapped_pair_annotation_is_rejected_in_compiler_input(
    make_swap_network,
):
    source = f"{_HEADER}qubit[2] q;\n@memq.swapped_pair\ncx q[0], q[1];\n"

    with pytest.raises(ValueError, match="reserved for emitted"):
        Compiler(source, make_swap_network())


def test_ownership_rejects_an_unconsumed_pair():
    with pytest.raises(ValueError, match=r"\[0\] are never consumed"):
        swap_supplied_catents([_op(0, "eswap", _SWAP_QUBITS)])


@pytest.mark.parametrize(
    "intruder",
    [
        # Another operation grabs one end of the delivered pair first.
        ("x", [("c0", 0)]),
        # A catent on the pair, but for a different gate's data operands.
        ("catent", [("q0", 1), ("q2", 0), ("c0", 0), ("c2", 0)]),
        # A catent that pairs one delivered end with a different qubit.
        ("catent", [("q0", 0), ("q2", 0), ("c0", 0), ("c2", 1)]),
        # A second swap reuses an end before the first pair is consumed.
        (
            "eswap",
            [("q0", 0), ("q2", 0), ("c0", 0), ("c1", 2), ("c1", 3), ("c2", 1)],
        ),
    ],
    ids=["other-op", "wrong-data", "wrong-pair", "overlapping-swap"],
)
def test_ownership_rejects_use_before_consumption(intruder):
    name, qubits = intruder
    ops = [_op(0, "eswap", _SWAP_QUBITS), _op(1, name, qubits)]

    with pytest.raises(ValueError, match="before the catent"):
        swap_supplied_catents(ops)


def test_measured_qubits_are_free_again_after_the_swap():
    # A later direct gate may reuse the intermediary's communication qubit.
    reuse = [("q1", 0), ("q2", 0), ("c1", 1), ("c2", 0)]
    ops = [
        *_swapped_block(0),
        _op(4, "catent", reuse),
        _op(5, "rcx", reuse),
        _op(6, "catdisent", reuse),
    ]

    assert swap_supplied_catents(ops) == {1: 0}


@pytest.mark.parametrize(
    "qubits, message",
    [
        (_SWAP_QUBITS[:5], "two data operands followed by four"),
        (
            [("c0", 1), *_SWAP_QUBITS[1:]],
            "two data operands followed by four",
        ),
        (
            [*_SWAP_QUBITS[:5], ("q2", 1)],
            "two data operands followed by four",
        ),
        (
            [*_SWAP_QUBITS[:3], ("c1", 0), ("c1", 0), ("c2", 0)],
            "two distinct communication qubits",
        ),
        (
            [*_SWAP_QUBITS[:3], ("c1", 0), ("c3", 0), ("c2", 0)],
            "two distinct communication qubits",
        ),
        (
            [*_SWAP_QUBITS[:2], ("c0", 0), ("c1", 0), ("c1", 1), ("c0", 1)],
            "two different QPUs through a third",
        ),
        (
            [*_SWAP_QUBITS[:2], ("c1", 2), ("c1", 0), ("c1", 1), ("c2", 0)],
            "two different QPUs through a third",
        ),
    ],
    ids=[
        "too-few",
        "data-is-comm",
        "comm-is-data",
        "same-measured-qubit",
        "measured-on-two-qpus",
        "endpoints-on-one-qpu",
        "endpoint-on-intermediary",
    ],
)
def test_malformed_swap_operands_are_rejected(qubits, message):
    with pytest.raises(ValueError, match=message):
        validate_swap_operands([CircuitQubit(reg, idx) for reg, idx in qubits])
