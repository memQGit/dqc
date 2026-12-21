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

"""Execute the emitted swap protocol physically, branch by branch (#117).

``verify_distributed_circuit`` replaces every remote gate with its local
equivalent and drops the entanglement scaffolding, so it would accept a
swapped route whose Bell measurement or corrections are wrong. These tests
do not make that substitution. They run the operations the compiler emitted
on a statevector that includes every communication qubit:

- Bell pairs are prepared only where the network has a physical link.
- Every measurement is followed down both outcomes, so each of the sixteen
  branches of a swapped gate is checked rather than a random sample.
- Each data qubit starts maximally entangled with a reference qubit. Matching
  the ideal gate on that input fixes the whole channel, including relative
  phases that computational-basis outcome counts cannot see.

The simulator shares no code with the compiler or the schedulers. In
particular it decides for itself whether a ``catent`` consumes a delivered
pair, from the pairs its own ``eswap`` execution produced.
"""

import cmath
import math
from dataclasses import dataclass

import numpy as np
import pytest

from memq_dqc import Compiler
from memq_dqc.partition import QPU, BasePartitioner

_H = np.array([[1, 1], [1, -1]], dtype=complex) / math.sqrt(2)
_X = np.array([[0, 1], [1, 0]], dtype=complex)
_Z = np.array([[1, 0], [0, -1]], dtype=complex)
_S = np.array([[1, 0], [0, 1j]], dtype=complex)
_SWAP = np.eye(4, dtype=complex)[[0, 2, 1, 3]]


def _ry(theta):
    c, s = math.cos(theta / 2), math.sin(theta / 2)
    return np.array([[c, -s], [s, c]], dtype=complex)


def _phase(theta):
    return np.array([[1, 0], [0, cmath.exp(1j * theta)]], dtype=complex)


_SINGLE_QUBIT = {
    "h": lambda: _H,
    "x": lambda: _X,
    "z": lambda: _Z,
    "s": lambda: _S,
    "ry": _ry,
}
# The single-qubit gate each two-qubit gate applies when its control is 1.
_CONTROLLED = {
    "cx": lambda: _X,
    "cz": lambda: _Z,
    "cp": _phase,
    "cry": _ry,
}


def _apply(state, matrix, *qubits):
    """Apply a gate to the given qubit axes of a state tensor."""
    count = len(qubits)
    tensor = matrix.reshape((2,) * (2 * count))
    moved = np.tensordot(tensor, state, axes=(range(count, 2 * count), qubits))
    return np.moveaxis(moved, range(count), qubits)


def _controlled(matrix):
    gate = np.eye(4, dtype=complex)
    gate[2:, 2:] = matrix
    return gate


def _controlled_gate(name, arguments):
    return _controlled(_CONTROLLED[name](*arguments))


@dataclass(frozen=True)
class _Gate:
    name: str
    qubits: tuple[int, ...]
    arguments: tuple[float, ...] = ()

    @property
    def qasm(self):
        arguments = (
            f"({', '.join(map(str, self.arguments))})"
            if self.arguments
            else ""
        )
        operands = ", ".join(f"q[{qubit}]" for qubit in self.qubits)
        return f"{self.name}{arguments} {operands};"


def _one_qubit_per_qpu(num_qpus):
    class _OneQubitPerQpu(BasePartitioner):
        def run(self):
            self.schedule = [{QPU(id=qpu): {qpu} for qpu in range(num_qpus)}]
            self.windows = [self.circuit.mono.ops]

    return _OneQubitPerQpu


def _compile(network, gates, num_qubits=3, **options):
    source = (
        'OPENQASM 3.0;\ninclude "stdgates.inc";\n'
        f"qubit[{num_qubits}] q;\n" + "\n".join(gate.qasm for gate in gates)
    )
    compiler = Compiler(source, network, algo=_one_qubit_per_qpu(num_qubits))
    compiler.compile(remote_routing="entanglement_swap", **options)
    return compiler


class _Protocol:
    """Physical execution of a distributed operation stream.

    The register holds every physical qubit of the network followed by one
    reference qubit per logical qubit. Logical qubit ``i`` starts on QPU
    ``i``, slot 0, maximally entangled with reference ``i``.
    """

    def __init__(self, network, num_logical, *, faults=frozenset()):
        self.network = network
        self.faults = faults
        # (register name, index) of an operand -> axis of the state tensor.
        self.index = {}
        # Axis -> the network's own qubit, for checking physical links.
        self._physical = {}
        for qubit in (
            *network.computation_qubits(),
            *network.communication_qubits(),
        ):
            prefix = "c" if qubit.is_communication else "q"
            axis = len(self.index)
            self.index[(f"{prefix}{qubit.qpu_id}", qubit.qubit_id)] = axis
            self._physical[axis] = qubit
        self.data = [self.index[(f"q{i}", 0)] for i in range(num_logical)]
        self.reference = [len(self.index) + i for i in range(num_logical)]
        self.num_qubits = len(self.index) + num_logical

        state = np.zeros((2,) * self.num_qubits, dtype=complex)
        state[(0,) * self.num_qubits] = 1.0
        for data, reference in zip(self.data, self.reference, strict=True):
            state = _apply(state, _H, data)
            state = _apply(state, _controlled(_X), data, reference)
        self.initial = state
        # (probability, state) for every measurement history so far.
        self.branches = [(1.0, state)]
        # Communication qubits currently holding half of a Bell pair.
        self.held = set()
        # Pairs delivered by a swap and not yet consumed.
        self.delivered = set()
        # Every elementary pair generated, in order.
        self.generated = []
        # Local swaps applied, so data positions can be compared afterwards.
        self.local_swaps = []

    # ----------------------------------------------------------- primitives

    def _gate(self, matrix, *qubits):
        self.branches = [
            (probability, _apply(state, matrix, *qubits))
            for probability, state in self.branches
        ]

    def _measure(self, qubit, on_one):
        """Measure and reset one qubit, applying ``on_one`` if it read 1.

        ``on_one`` is a list of ``(matrix, qubit)`` feed-forward gates.
        """
        branches = []
        for probability, state in self.branches:
            for outcome in (0, 1):
                projected = np.take(state, outcome, axis=qubit)
                weight = float(np.vdot(projected, projected).real)
                if weight < 1e-14:
                    continue
                collapsed = np.zeros_like(state)
                # Reset: the measured qubit is left in |0>.
                index = [slice(None)] * self.num_qubits
                index[qubit] = 0
                collapsed[tuple(index)] = projected / math.sqrt(weight)
                if outcome:
                    for matrix, target in on_one:
                        collapsed = _apply(collapsed, matrix, target)
                branches.append((probability * weight, collapsed))
        self.branches = branches
        self.held.discard(qubit)

    def _generate(self, first, second):
        """Generate one elementary Bell pair on a physical link."""
        physical = (self._physical[first], self._physical[second])
        graph = self.network.graph
        assert graph.has_edge(*physical), (
            f"No physical link joins {physical[0]} and {physical[1]}."
        )
        assert graph.edges[physical]["connection_type"] == "remote"
        assert not {first, second} & self.held, (
            "A communication qubit already holding a Bell pair was reused."
        )
        self._gate(_H, first)
        self._gate(_controlled(_X), first, second)
        self.held |= {first, second}
        self.generated.append(physical)

    # ----------------------------------------------------------- operations

    def run(self, ops):
        for op in ops:
            qubits = [
                self.index[(qubit.register_name, qubit.index)]
                for qubit in op.qubits
            ]
            arguments = tuple(argument.value for argument in op.node.arguments)
            getattr(self, f"_op_{op.name}", self._op_local)(
                op, qubits, arguments
            )
        assert not self.held, "A Bell pair was generated and never consumed."
        assert not self.delivered, "A swapped pair was never consumed."
        return self

    def _op_local(self, op, qubits, arguments):
        if len(qubits) == 1:
            self._gate(_SINGLE_QUBIT[op.name](*arguments), *qubits)
        else:
            self._gate(_controlled_gate(op.name, arguments), *qubits)

    def _op_swap(self, op, qubits, arguments):
        # A routing swap inside one QPU: the data moves, the gate does not
        # change it.
        assert len({qubit.register_name for qubit in op.qubits}) == 1
        self._gate(_SWAP, *qubits)
        self.local_swaps.append(tuple(qubits))

    def _op_eswap(self, op, qubits, arguments):
        _, _, comm_a, mid_a, mid_b, comm_b = qubits
        self._generate(comm_a, mid_a)
        self._generate(mid_b, comm_b)
        # Bell measurement at the intermediary.
        self._gate(_controlled(_X), mid_a, mid_b)
        self._gate(_H, mid_a)
        self._measure(
            mid_a, [] if "no_swap_z" in self.faults else [(_Z, comm_b)]
        )
        self._measure(
            mid_b, [] if "no_swap_x" in self.faults else [(_X, comm_b)]
        )
        self.delivered.add(frozenset((comm_a, comm_b)))

    def _op_catent(self, op, qubits, arguments):
        control, _, local, remote = qubits
        pair = frozenset((local, remote))
        if pair in self.delivered:
            # Consumed exactly once: a second catent would find it gone.
            self.delivered.remove(pair)
        else:
            self._generate(local, remote)
        self._gate(_controlled(_X), control, local)
        self._measure(local, [(_X, remote)])

    def _op_catdisent(self, op, qubits, arguments):
        control, _, _, remote = qubits
        self._gate(_H, remote)
        self._measure(remote, [(_Z, control)])

    def _remote_gate(self, op, qubits, arguments):
        # The remote half of the cat state stands in for the control.
        self._gate(
            _controlled_gate(op.name[1:], arguments), qubits[3], qubits[1]
        )

    _op_rcx = _op_rcz = _op_rcp = _op_rcry = _remote_gate

    # ------------------------------------------------------------- checking

    def ideal(self, gates):
        """Return the state the original circuit produces on this input."""
        state = self.initial
        for gate in gates:
            qubits = [self.data[qubit] for qubit in gate.qubits]
            if len(qubits) == 1:
                matrix = _SINGLE_QUBIT[gate.name](*gate.arguments)
            else:
                matrix = _controlled_gate(gate.name, gate.arguments)
            state = _apply(state, matrix, *qubits)
        return state

    def fidelities(self, gates):
        ideal = self.ideal(gates)
        fidelities = []
        for _, state in self.branches:
            # Relabel each logical qubit back to its starting position.
            for qubits in reversed(self.local_swaps):
                state = _apply(state, _SWAP, *qubits)
            fidelities.append(abs(np.vdot(ideal, state)) ** 2)
        return fidelities


def _run(network, gates, num_qubits=3, *, faults=frozenset(), **options):
    compiler = _compile(network, gates, num_qubits, **options)
    protocol = _Protocol(network, num_qubits, faults=faults)
    protocol.run(compiler.distributed_circuit.ops)
    return compiler, protocol


_SINGLE_GATES = [
    pytest.param(_Gate("cx", (0, 2)), id="cx"),
    pytest.param(_Gate("cx", (2, 0)), id="cx-reversed"),
    pytest.param(_Gate("cz", (0, 2)), id="cz"),
    pytest.param(_Gate("cz", (2, 0)), id="cz-reversed"),
    pytest.param(_Gate("cp", (0, 2), (0.73,)), id="cp"),
    pytest.param(_Gate("cp", (2, 0), (0.73,)), id="cp-reversed"),
    pytest.param(_Gate("cry", (0, 2), (1.1,)), id="cry"),
    pytest.param(_Gate("cry", (2, 0), (1.1,)), id="cry-reversed"),
]


def test_simulator_reproduces_a_plain_bell_pair(make_swap_network):
    # Guard the test harness itself before trusting it on the protocol.
    network = make_swap_network()
    protocol = _Protocol(network, 3)
    comm_a = protocol.index[("c0", network.communication_qubits()[0].qubit_id)]
    partner = next(q for q in network.communication_qubits() if q.qpu_id == 1)
    comm_b = protocol.index[("c1", partner.qubit_id)]

    protocol._generate(comm_a, comm_b)
    ((_, state),) = protocol.branches
    reduced = np.tensordot(
        state.conj(),
        state,
        axes=(
            [
                a
                for a in range(protocol.num_qubits)
                if a not in (comm_a, comm_b)
            ],
        )
        * 2,
    ).reshape(4, 4)

    bell = np.array([1, 0, 0, 1], dtype=complex) / math.sqrt(2)
    np.testing.assert_allclose(
        reduced, np.outer(bell.conj(), bell), atol=1e-12
    )


@pytest.mark.parametrize("gate", _SINGLE_GATES)
@pytest.mark.parametrize("links_per_pair", [1, 2])
def test_every_branch_of_a_swapped_gate_matches_the_ideal_gate(
    make_swap_network, gate, links_per_pair
):
    network = make_swap_network(links_per_pair=links_per_pair)

    compiler, protocol = _run(network, [gate])

    assert [op.name for op in compiler.distributed_circuit.ops][0] == "eswap"
    # Two Bell-measurement outcomes, one catent outcome, one catdisent
    # outcome: sixteen equally likely histories.
    assert len(protocol.branches) == 16
    np.testing.assert_allclose(
        [probability for probability, _ in protocol.branches],
        1 / 16,
        atol=1e-12,
    )
    # Fidelity 1 against the ideal gate on a maximally entangled input, in
    # every branch, with every communication qubit back in |0>. The
    # bystander on the intermediary is part of that input, so this also
    # shows its state is untouched.
    np.testing.assert_allclose(protocol.fidelities([gate]), 1.0, atol=1e-10)
    # Exactly two elementary pairs, both on physical links.
    assert len(protocol.generated) == 2
    assert compiler.cost == 2.0


@pytest.mark.parametrize(
    "fault", ["no_swap_x", "no_swap_z"], ids=["omit-x", "omit-z"]
)
@pytest.mark.parametrize("gate", _SINGLE_GATES)
def test_a_missing_swap_correction_is_detected(make_swap_network, gate, fault):
    """The check above must fail when the protocol is wrong."""
    network = make_swap_network()

    _, protocol = _run(network, [gate], faults=frozenset({fault}))

    correct = [
        fidelity > 1 - 1e-10 for fidelity in protocol.fidelities([gate])
    ]
    # The correction is needed in exactly the half of the branches where
    # the corresponding Bell-measurement outcome was 1.
    assert sum(correct) == 8


def test_omitted_z_correction_is_invisible_to_outcome_counts(
    make_swap_network,
):
    """Why outcome statistics alone cannot validate the protocol."""
    network = make_swap_network()
    gate = _Gate("cx", (0, 2))
    compiler = _compile(network, [gate])

    def data_outcome_distribution(faults):
        # Plain |0>|0> input measured in the computational basis.
        protocol = _Protocol(network, 3, faults=faults)
        state = np.zeros((2,) * protocol.num_qubits, dtype=complex)
        state[(0,) * protocol.num_qubits] = 1.0
        state = _apply(state, _H, protocol.data[0])
        protocol.branches = [(1.0, state)]
        protocol.run(compiler.distributed_circuit.ops)
        other = tuple(
            axis
            for axis in range(protocol.num_qubits)
            if axis not in protocol.data
        )
        return sum(
            probability * (np.abs(state) ** 2).sum(axis=other)
            for probability, state in protocol.branches
        )

    np.testing.assert_allclose(
        data_outcome_distribution(frozenset({"no_swap_z"})),
        data_outcome_distribution(frozenset()),
        atol=1e-12,
    )


_SEQUENCES = [
    pytest.param(
        [_Gate("cx", (0, 2)), _Gate("cz", (2, 0))],
        4,
        id="two-swapped-gates-reuse-the-links",
    ),
    pytest.param(
        [_Gate("cx", (0, 1)), _Gate("cx", (0, 2)), _Gate("cx", (1, 2))],
        4,
        id="direct-and-swapped-gates-share-communication-qubits",
    ),
    pytest.param(
        [
            _Gate("h", (0,)),
            _Gate("s", (0,)),
            _Gate("ry", (1,), (0.4,)),
            _Gate("cp", (2, 0), (0.9,)),
            _Gate("x", (2,)),
            _Gate("cry", (0, 2), (0.6,)),
        ],
        4,
        id="local-gates-between-swapped-gates",
    ),
]


@pytest.mark.parametrize("gates, expected_pairs", _SEQUENCES)
@pytest.mark.parametrize("group_gates", [True, False])
def test_sequences_of_gates_match_the_ideal_circuit(
    make_swap_network, gates, expected_pairs, group_gates
):
    network = make_swap_network()

    compiler, protocol = _run(network, gates, group_gates=group_gates)

    np.testing.assert_allclose(protocol.fidelities(gates), 1.0, atol=1e-10)
    np.testing.assert_allclose(
        sum(probability for probability, _ in protocol.branches), 1.0
    )
    # The pairs the physical execution generated are the pairs reported.
    assert len(protocol.generated) == expected_pairs == compiler.cost


def test_swapped_gate_through_either_side_of_a_four_qpu_line(
    make_swap_network,
):
    network = make_swap_network(num_qpus=4)
    gates = [_Gate("cx", (0, 2)), _Gate("cz", (3, 1))]

    compiler, protocol = _run(network, gates, num_qubits=4)

    names = [op.name for op in compiler.distributed_circuit.ops]
    assert names.count("eswap") == 2
    np.testing.assert_allclose(protocol.fidelities(gates), 1.0, atol=1e-10)
    assert len(protocol.generated) == 4 == compiler.cost


def test_simulator_rejects_a_pair_consumed_twice(make_swap_network):
    # A second catent on a delivered pair finds no pair and no physical
    # link to generate one on.
    network = make_swap_network()
    compiler = _compile(network, [_Gate("cx", (0, 2))])
    eswap, catent, rcx, catdisent = compiler.distributed_circuit.ops

    with pytest.raises(AssertionError, match="No physical link"):
        _Protocol(network, 3).run(
            [eswap, catent, rcx, catdisent, catent, rcx, catdisent]
        )
