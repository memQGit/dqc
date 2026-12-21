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

"""Swapped Bell pairs through every scheduler, against movement (#117).

A route can be legal and physically correct and still be scheduled wrongly,
for example if the gate that should consume a swapped pair quietly generates
a third one. These tests run compiled circuits through all four schedulers
and inspect the resulting schedules with a validator that knows nothing
about how the schedulers work.
"""

import random
import re
from importlib.resources import files

import matplotlib
import pytest
from qiskit import qasm3

from memq_dqc import Compiler, Scheduler
from memq_dqc.network import PhysicalQubit
from memq_dqc.partition import QPU, BasePartitioner
from memq_dqc.scheduler import (
    DESLinkFIFOScheduler,
    EntanglementGeneration,
    ScheduledOperation,
    SchedulerHardwareProfile,
    plot_schedule_gantt,
    schedule_to_json,
)
from memq_dqc.verify import (
    manual_cost_verification,
    verify_distributed_circuit,
)
from memq_dqc.visualization import (
    animate_circuit_execution,
    plot_distributed_circuit,
    plot_distributed_dag,
)

matplotlib.use("Agg")

_SCHEDULERS = [
    "fifo",
    "des_link_fifo",
    "des_link_shortest_duration",
    "des_link_critical_path",
]
_EPSILON = 1e-6
_LABEL = re.compile(r"([qc])(\d+)\[(\d+)\]")


def _one_qubit_per_qpu(num_qpus):
    class _OneQubitPerQpu(BasePartitioner):
        def run(self):
            self.schedule = [{QPU(id=qpu): {qpu} for qpu in range(num_qpus)}]
            self.windows = [self.circuit.mono.ops]

    return _OneQubitPerQpu


def _compile(network, gates, num_qubits, **options):
    measurements = "".join(
        f"c[{i}] = measure q[{i}];\n" for i in range(num_qubits)
    )
    preparation = "".join(f"h q[{i}];\n" for i in range(num_qubits))
    source = (
        'OPENQASM 3.0;\ninclude "stdgates.inc";\n'
        f"qubit[{num_qubits}] q;\nbit[{num_qubits}] c;\n"
        f"{preparation}{gates}{measurements}"
    )
    compiler = Compiler(source, network, algo=_one_qubit_per_qpu(num_qubits))
    compiler.compile(**options)
    return compiler


def _schedule(compiler, algo, seed=0, profile=None):
    scheduler = Scheduler(
        compiler,
        algo=algo,
        profile=profile,
        algo_kwargs={} if algo == "fifo" else {"seed": seed},
    )
    scheduler.run()
    assert scheduler.schedule is not None
    return scheduler.schedule


def _logically_equivalent(compiler):
    artifacts = compiler.get_verification_artifacts()
    return verify_distributed_circuit(
        artifacts.original_program,
        artifacts.distributed_program,
        method="statevector",
    )


def _physical(label):
    kind, qpu, index = _LABEL.fullmatch(label).groups()
    return PhysicalQubit(
        int(qpu),
        int(index),
        "communication" if kind == "c" else "computation",
    )


def _blocks(ops):
    """Group operations into entanglement-holding blocks, by op id.

    A block is everything that holds one gate's communication qubits: the
    swap supplying it (if any) and the cat-entangled region from ``catent``
    to ``catdisent``. A remote swap is a block of its own. Derived from the
    emitted operation order only.
    """
    block_of = {}
    waiting_swaps = {}
    current = None
    for op in ops:
        comm = tuple(q for q in op.qubits if q.register_name.startswith("c"))
        if op.name == "eswap":
            waiting_swaps[frozenset((comm[0], comm[3]))] = op.op_id
        elif op.name == "catent":
            current = op.op_id
            block_of[op.op_id] = current
            supplier = waiting_swaps.pop(frozenset(comm), None)
            if supplier is not None:
                block_of[supplier] = current
        elif op.name == "catdisent":
            block_of[op.op_id] = current
            current = None
        elif op.name == "rswap":
            block_of[op.op_id] = op.op_id
        elif current is not None:
            block_of[op.op_id] = current
    assert not waiting_swaps
    return block_of


def assert_schedule_is_resource_safe(compiler, schedule):
    """Check a schedule against the network, independently of any scheduler.

    Returns the Bell pairs that were generated and used.
    """
    network = compiler.network
    ops = compiler.distributed_circuit.ops
    op_by_id = {op.op_id: op for op in ops}
    scheduled = {
        event.op_id: event
        for event in schedule.operations
        if isinstance(event, ScheduledOperation)
    }
    generations = [
        event
        for event in schedule.operations
        if isinstance(event, EntanglementGeneration)
    ]
    assert set(scheduled) == set(op_by_id), "Not every operation ran."

    # 1. Every generated pair, used or expired, sits on a physical link.
    for generation in generations:
        first, second = map(_physical, generation.qubits)
        assert network.graph.has_edge(first, second), (
            f"Pair generated on {generation.qubits}, which is not a link."
        )
        assert network.graph.edges[first, second]["connection_type"] == (
            "remote"
        )

    # 2. Each used pair is consumed by exactly one operation that needs it,
    #    and each such operation gets exactly the pairs it needs. A catent
    #    supplied by a swap needs none.
    needed = {}
    supplied_pairs = set()
    for op in ops:
        comm = [
            f"{q.register_name}[{q.index}]"
            for q in op.qubits
            if q.register_name.startswith("c")
        ]
        if op.name == "eswap":
            needed[op.op_id] = [
                frozenset(comm[0:2]),
                frozenset(comm[2:4]),
            ]
            supplied_pairs.add(frozenset((comm[0], comm[3])))
        elif op.name == "rswap":
            needed[op.op_id] = [frozenset(comm[0:2]), frozenset(comm[2:4])]
        elif op.name == "catent":
            pair = frozenset(comm)
            if pair in supplied_pairs:
                supplied_pairs.remove(pair)
            else:
                needed[op.op_id] = [pair]
    assert not supplied_pairs, "A swapped pair was never consumed."

    used = [generation for generation in generations if generation.was_used]
    unclaimed = list(used)
    consumer_of = {}
    for op_id, pairs in needed.items():
        consumer = scheduled[op_id]
        for pair in pairs:
            matches = [
                generation
                for generation in unclaimed
                if frozenset(generation.qubits) == pair
                and abs(generation.end_time - consumer.start_time) < _EPSILON
            ]
            assert len(matches) == 1, (
                f"{op_by_id[op_id].name} {op_id} needs exactly one pair on "
                f"{sorted(pair)} at its start; found {len(matches)}."
            )
            unclaimed.remove(matches[0])
            consumer_of[id(matches[0])] = op_id
    assert not unclaimed, "A pair was generated that no operation consumed."

    # 3. No qubit does two things at once.
    block_of = _blocks(ops)
    events_by_qubit = {}
    for event in schedule.operations:
        if isinstance(event, ScheduledOperation):
            owner = block_of.get(event.op_id, ("op", event.op_id))
        elif id(event) in consumer_of:
            consumer = consumer_of[id(event)]
            owner = block_of.get(consumer, ("op", consumer))
        else:
            owner = ("expired", id(event))
        for qubit in event.qubits:
            events_by_qubit.setdefault(qubit, []).append((event, owner))

    for qubit, entries in events_by_qubit.items():
        entries.sort(key=lambda entry: entry[0].start_time)
        for (earlier, _), (later, _) in zip(
            entries, entries[1:], strict=False
        ):
            assert later.start_time >= earlier.end_time - _EPSILON, (
                f"{qubit} is double-booked by {earlier.name} and {later.name}."
            )
        # 4. A communication qubit is reserved for its block from the first
        #    generation through the last operation, including the time a
        #    pair sits waiting. Nothing else may use it in between.
        if not qubit.startswith("c"):
            continue
        windows = {}
        for event, owner in entries:
            start, end = windows.get(owner, (event.start_time, event.end_time))
            windows[owner] = (
                min(start, event.start_time),
                max(end, event.end_time),
            )
        ordered = sorted(windows.values())
        for (_, earlier_end), (later_start, _) in zip(
            ordered, ordered[1:], strict=False
        ):
            assert later_start >= earlier_end - _EPSILON, (
                f"{qubit} is used by another block while it holds a pair."
            )

    # 5. Dependencies: a swap finishes, corrections included, before the
    #    gate that uses its pair starts.
    for op in ops:
        if op.name != "eswap":
            continue
        consumer = scheduled[block_of[op.op_id]]
        assert consumer.start_time >= scheduled[op.op_id].end_time - _EPSILON

    return used


# name -> (network kwargs, number of qubits, gates, pairs for swap routing)
_WORKLOADS = {
    "line-single-gate": (
        {"num_qpus": 3},
        3,
        "cx q[0], q[2];\n",
        2,
    ),
    "line-repeated-gate": (
        {"num_qpus": 3},
        3,
        "cx q[0], q[2];\ncz q[2], q[0];\ncp(0.4) q[0], q[2];\n",
        6,
    ),
    "line-direct-and-swapped": (
        {"num_qpus": 3},
        3,
        "cx q[0], q[1];\ncx q[0], q[2];\ncry(0.3) q[2], q[1];\n",
        4,
    ),
    "line-of-four": (
        {"num_qpus": 4},
        4,
        "cx q[0], q[2];\ncz q[3], q[1];\ncx q[1], q[2];\n",
        5,
    ),
    # Every pair of leaves must go through the hub: contention on the hub's
    # communication qubits.
    "star-contended-hub": (
        {"num_qpus": 4, "arrangement": "hub"},
        4,
        "cx q[1], q[2];\ncx q[2], q[3];\ncz q[1], q[3];\n",
        6,
    ),
    # A 2x2 mesh: each diagonal has two possible intermediaries, and the
    # two diagonals compete for the same communication qubits.
    "mesh-crossing-diagonals": (
        {"num_qpus": 4, "arrangement": "ring"},
        4,
        "cx q[0], q[2];\ncx q[1], q[3];\ncz q[2], q[0];\n",
        6,
    ),
}


def _workload(make_swap_network, name, *, links_per_pair=1, **options):
    network_kwargs, num_qubits, gates, _ = _WORKLOADS[name]
    network = make_swap_network(
        links_per_pair=links_per_pair, **network_kwargs
    )
    return _compile(
        network,
        gates,
        num_qubits,
        remote_routing="entanglement_swap",
        **options,
    )


@pytest.mark.parametrize("name", _WORKLOADS)
def test_workloads_are_logically_equivalent(make_swap_network, name):
    compiler = _workload(make_swap_network, name)

    assert "eswap" in [op.name for op in compiler.distributed_circuit.ops]
    assert _logically_equivalent(compiler)


@pytest.mark.parametrize("seed", [0, 1, 2])
@pytest.mark.parametrize("algo", _SCHEDULERS)
@pytest.mark.parametrize("name", _WORKLOADS)
def test_schedules_are_resource_safe_and_match_reported_cost(
    make_swap_network, name, algo, seed
):
    if algo == "fifo" and seed:
        pytest.skip("FIFO is deterministic.")
    compiler = _workload(make_swap_network, name)
    expected_pairs = _WORKLOADS[name][3]

    schedule = _schedule(compiler, algo, seed)
    used = assert_schedule_is_resource_safe(compiler, schedule)

    # Cost reporting matches the lowered operations and what was scheduled.
    assert len(used) == expected_pairs
    assert compiler.cost == expected_pairs
    assert manual_cost_verification(compiler.distributed_qasm) == (
        expected_pairs
    )
    assert schedule.makespan > 0


@pytest.mark.parametrize("algo", _SCHEDULERS)
def test_intermediary_computation_qubits_are_never_scheduled(
    make_swap_network, algo
):
    network = make_swap_network()
    compiler = _compile(
        network,
        "cx q[0], q[2];\n",
        3,
        remote_routing="entanglement_swap",
    )

    schedule = _schedule(compiler, algo)

    for event in schedule.operations:
        if event.name in {"h", "measure"}:
            continue
        assert not any(qubit.startswith("q1[") for qubit in event.qubits), (
            f"{event.name} touched a computation qubit of the intermediary."
        )


@pytest.mark.parametrize("algo", _SCHEDULERS)
def test_supplied_catent_generates_no_third_pair(make_swap_network, algo):
    """Regression guard for the failure mode fixed for catent in #132."""
    compiler = _workload(make_swap_network, "line-single-gate")

    schedule = _schedule(compiler, algo)

    generations = [e for e in schedule.operations if e.name == "epr"]
    eswap, catent = (
        next(e for e in schedule.operations if e.name == name)
        for name in ("eswap", "catent")
    )
    assert len(generations) == 2
    generated = {frozenset(g.qubits) for g in generations}
    assert frozenset(catent.qubits[2:]) not in generated
    # The pair is consumed the moment the swap delivers it.
    assert catent.start_time == pytest.approx(eswap.end_time)
    assert all(
        g.end_time == pytest.approx(eswap.start_time) for g in generations
    )


def test_validator_detects_a_phantom_pair(make_swap_network):
    """The safety check above must fail on the bug it guards against."""
    compiler = _workload(make_swap_network, "line-single-gate")
    schedule = _schedule(compiler, "fifo")
    catent = next(e for e in schedule.operations if e.name == "catent")
    phantom = EntanglementGeneration(
        qubits=(catent.qubits[2], catent.qubits[3]),
        start_time=catent.start_time - 1.0,
        duration=1.0,
    )
    tampered = type(schedule)(
        operations=(*schedule.operations, phantom),
        timelines=schedule.timelines,
        makespan=schedule.makespan,
    )

    with pytest.raises(AssertionError, match="which is not a link"):
        assert_schedule_is_resource_safe(compiler, tampered)


def test_validator_detects_a_double_booked_qubit(make_swap_network):
    compiler = _workload(make_swap_network, "line-single-gate")
    schedule = _schedule(compiler, "fifo")
    eswap = next(e for e in schedule.operations if e.name == "eswap")
    # A second pair generated on a link while the swap is measuring it.
    intruder = EntanglementGeneration(
        qubits=(eswap.qubits[2], eswap.qubits[3]),
        start_time=eswap.start_time,
        duration=eswap.duration / 2,
        was_used=False,
    )
    tampered = type(schedule)(
        operations=(*schedule.operations, intruder),
        timelines=schedule.timelines,
        makespan=schedule.makespan,
    )

    with pytest.raises(AssertionError, match="double-booked"):
        assert_schedule_is_resource_safe(compiler, tampered)


# --------------------------------------------------------------------------
# Differential: the same circuit and placement under both policies.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, movement_pairs",
    [
        # rswap (2) + rcx (1).
        ("line-single-gate", 3),
        # Moving the operand displaces the bystander, so the last gate
        # needs a second move: 1 + (2 + 1) + (2 + 1).
        ("line-direct-and-swapped", 7),
        # Three leaf-to-leaf gates, each moved through the hub.
        ("star-contended-hub", 9),
    ],
)
@pytest.mark.parametrize("algo", _SCHEDULERS)
def test_both_policies_agree_logically_and_swap_uses_fewer_pairs(
    make_swap_network, name, movement_pairs, algo
):
    network_kwargs, num_qubits, gates, swap_pairs = _WORKLOADS[name]
    # Two pairs per link, so the movement route is available too.
    network = make_swap_network(links_per_pair=2, **network_kwargs)

    results = {}
    for policy in ("movement", "entanglement_swap"):
        compiler = _compile(network, gates, num_qubits, remote_routing=policy)
        schedule = _schedule(compiler, algo)
        used = assert_schedule_is_resource_safe(compiler, schedule)
        assert _logically_equivalent(compiler)
        assert len(used) == compiler.cost
        results[policy] = compiler

    assert results["movement"].cost == movement_pairs
    assert results["entanglement_swap"].cost == swap_pairs
    assert swap_pairs <= movement_pairs
    names = [
        op.name for op in results["entanglement_swap"].distributed_circuit.ops
    ]
    assert "rswap" not in names


def test_per_gate_policy_can_cost_more_than_moving_once(make_swap_network):
    """A known limit: the policy is chosen per gate, not per circuit.

    Moving the operand costs three pairs once and makes every later gate
    between the same qubits a one-pair direct gate. Swapping costs two pairs
    every time. From the third repeated gate on, swapping is the more
    expensive choice.
    """
    network_kwargs, num_qubits, gates, swap_pairs = _WORKLOADS[
        "line-repeated-gate"
    ]
    network = make_swap_network(links_per_pair=2, **network_kwargs)

    moved = _compile(network, gates, num_qubits, remote_routing="movement")
    swapped = _compile(
        network, gates, num_qubits, remote_routing="entanglement_swap"
    )

    assert _logically_equivalent(moved) and _logically_equivalent(swapped)
    assert moved.cost == 3 + 1 + 1
    assert swapped.cost == swap_pairs == 2 + 2 + 2


# --------------------------------------------------------------------------
# Randomized circuits and networks.
# --------------------------------------------------------------------------


def _random_case(seed):
    """Return network options and gates for one seeded random case.

    Cases cover chains, hubs and rings, one or two links per QPU pair, QPUs
    with and without a Bell-measurement coupling, and mixes of every
    supported two-qubit gate, so swapped, moved, direct and unroutable gates
    all occur across the seeds.
    """
    rng = random.Random(seed)
    arrangement = rng.choice(["chain", "chain", "hub", "ring"])
    num_qpus = rng.randint(3 if arrangement == "chain" else 4, 5)
    if rng.random() < 0.7:
        bell_measurement = True
    else:
        bell_measurement = sorted(
            rng.sample(range(num_qpus), rng.randint(0, num_qpus - 1))
        )
    lines = []
    for _ in range(rng.randint(2, 6)):
        if rng.random() < 0.5:
            qubit = rng.randrange(num_qpus)
            angle = round(rng.uniform(0.1, 3.0), 3)
            lines.append(
                rng.choice(
                    [
                        f"h q[{qubit}];",
                        f"x q[{qubit}];",
                        f"rz({angle}) q[{qubit}];",
                    ]
                )
            )
        first, second = rng.sample(range(num_qpus), 2)
        angle = round(rng.uniform(0.1, 3.0), 3)
        gate = rng.choice(
            ["cx", "cx", "cz", f"cp({angle})", f"cry({angle})", "swap"]
        )
        lines.append(f"{gate} q[{first}], q[{second}];")
    network_kwargs = {
        "num_qpus": num_qpus,
        "arrangement": arrangement,
        "links_per_pair": rng.choice([1, 2]),
        "bell_measurement": bell_measurement,
    }
    return network_kwargs, "\n".join(lines) + "\n"


@pytest.mark.parametrize("seed", range(60))
def test_random_circuits_stay_correct_under_swap_routing(
    make_swap_network, seed
):
    """Properties that must hold for any circuit on any network."""
    network_kwargs, gates = _random_case(seed)
    num_qubits = network_kwargs["num_qpus"]
    group_gates = seed % 2 == 0

    def compile_with(remote_routing):
        try:
            return _compile(
                make_swap_network(**network_kwargs),
                gates,
                num_qubits,
                remote_routing=remote_routing,
                group_gates=group_gates,
            )
        except ValueError as unroutable:
            return unroutable

    moved = compile_with("movement")
    swapped = compile_with("entanglement_swap")

    # The swap policy only adds routes: it compiles whatever movement can.
    if isinstance(swapped, ValueError):
        assert isinstance(moved, ValueError)
        return
    names = [op.name for op in swapped.distributed_circuit.ops]
    repeated = compile_with("entanglement_swap")
    assert swapped.distributed_qasm == repeated.distributed_qasm
    # Without a swapped gate the output is exactly the movement output.
    if "eswap" not in names and not isinstance(moved, ValueError):
        assert swapped.distributed_qasm == moved.distributed_qasm

    assert _logically_equivalent(swapped)

    lowered_pairs = manual_cost_verification(swapped.distributed_qasm)
    for algo in ("fifo", "des_link_fifo", "des_link_critical_path"):
        schedule = _schedule(swapped, algo, seed)
        used = assert_schedule_is_resource_safe(swapped, schedule)
        assert len(used) == swapped.cost
        # Grouped gates share a pair, which the per-gate count cannot see.
        if group_gates:
            assert len(used) <= lowered_pairs
        else:
            assert len(used) == lowered_pairs


# --------------------------------------------------------------------------
# Lifetime of a swapped pair.
# --------------------------------------------------------------------------


class _RecordingScheduler(DESLinkFIFOScheduler):
    """Record when each link's pair became ready for each operation."""

    def _reset_run_state(self):
        super()._reset_run_state()
        self.ready_times = {}

    def _handle_epr_ready(self, event):
        super()._handle_epr_ready(event)
        self.ready_times.setdefault(event.op_id, {})[event.link_key] = (
            event.time
        )


def _run_with_lifetime(compiler, lifetime, seed):
    scheduler = _RecordingScheduler(
        compiler.distributed_circuit,
        profile=SchedulerHardwareProfile(epr_lifetime=lifetime),
        seed=seed,
    )
    scheduler.run()
    return scheduler


@pytest.mark.parametrize("seed", [0, 1, 2, 3])
def test_swap_is_held_back_when_its_older_pair_would_expire_during_it(
    make_swap_network, seed
):
    compiler = _workload(make_swap_network, "line-single-gate")
    eswap_id = next(
        op.op_id
        for op in compiler.distributed_circuit.ops
        if op.name == "eswap"
    )
    baseline = _run_with_lifetime(compiler, 1e9, seed)
    older, newer = sorted(baseline.ready_times[eswap_id].values())
    swap_time = baseline.timing_model.entanglement_swap_time
    gap = newer - older
    assert gap > 0

    # Long enough for both pairs to coexist when the second arrives, but
    # the older one would expire during the swap. A delivered pair is as
    # old as its older elementary pair, so the swap must not start then:
    # the stale pair is discarded and regenerated first.
    lifetime = gap + swap_time / 2
    scheduler = _run_with_lifetime(compiler, lifetime, seed)
    schedule = scheduler.schedule

    used = assert_schedule_is_resource_safe(compiler, schedule)
    assert len(used) == 2 == compiler.cost
    discarded = [
        event
        for event in schedule.operations
        if event.name == "epr" and not event.was_used
    ]
    assert discarded, "The stale pair should have been regenerated."
    eswap, catent = (
        next(e for e in schedule.operations if e.name == name)
        for name in ("eswap", "catent")
    )
    # The swap ran later than it would have with long-lived pairs, and the
    # pair it delivered was still alive when the gate consumed it.
    assert eswap.start_time > newer
    oldest_used_ready = min(scheduler.ready_times[eswap_id].values())
    assert catent.start_time <= oldest_used_ready + lifetime + _EPSILON
    assert all(event.end_time <= eswap.start_time for event in discarded)

    # With room for the swap to finish, nothing is discarded.
    relaxed = _run_with_lifetime(compiler, gap + 2 * swap_time, seed)
    assert all(
        event.was_used
        for event in relaxed.schedule.operations
        if event.name == "epr"
    )


def test_lifetime_shorter_than_one_swap_is_rejected_up_front(
    make_swap_network,
):
    compiler = _workload(make_swap_network, "line-single-gate")
    swap_time = _run_with_lifetime(
        compiler, 1e9, 0
    ).timing_model.entanglement_swap_time

    with pytest.raises(ValueError, match="remote_routing='movement'"):
        _run_with_lifetime(compiler, swap_time / 2, 0)


@pytest.mark.parametrize("algo", _SCHEDULERS[1:])
@pytest.mark.parametrize(
    "name", ["star-contended-hub", "mesh-crossing-diagonals"]
)
@pytest.mark.parametrize("seed", [0, 1, 2])
def test_contended_swaps_stay_safe_under_a_short_lifetime(
    make_swap_network, name, algo, seed
):
    compiler = _workload(make_swap_network, name)
    # A tenth of the mean generation time: pairs regularly expire waiting
    # for a partner or are too old to swap.
    profile = SchedulerHardwareProfile(epr_lifetime=3e4)

    schedule = _schedule(compiler, algo, seed, profile=profile)

    used = assert_schedule_is_resource_safe(compiler, schedule)
    assert len(used) == _WORKLOADS[name][3] == compiler.cost
    assert any(
        event.name == "epr" and not event.was_used
        for event in schedule.operations
    )


def test_expired_elementary_pairs_are_regenerated_before_the_swap(
    make_swap_network,
):
    compiler = _workload(make_swap_network, "line-single-gate")
    eswap_id = next(
        op.op_id
        for op in compiler.distributed_circuit.ops
        if op.name == "eswap"
    )
    seed = 0
    baseline = _run_with_lifetime(compiler, 1e9, seed)
    older, newer = sorted(baseline.ready_times[eswap_id].values())

    # The older pair dies before its partner is ready and must be redone.
    scheduler = _run_with_lifetime(compiler, (newer - older) / 2, seed)
    schedule = scheduler.schedule

    expired = [
        event
        for event in schedule.operations
        if event.name == "epr" and not event.was_used
    ]
    assert expired, "This seed should force at least one regeneration."
    used = assert_schedule_is_resource_safe(compiler, schedule)
    # Retries are visible but do not change the pairs the route consumes.
    assert len(used) == 2 == compiler.cost
    eswap = next(e for e in schedule.operations if e.name == "eswap")
    assert all(event.end_time <= eswap.start_time for event in expired)


# --------------------------------------------------------------------------
# Export, import, and rendering.
# --------------------------------------------------------------------------


def _distgates():
    return (files("memq_dqc") / "builder" / "distgates.inc").read_text()


def test_distributed_qasm_with_a_swap_parses_and_imports(
    make_swap_network, tmp_path
):
    compiler = _workload(make_swap_network, "line-direct-and-swapped")

    path = compiler.save_distributed_circuit(tmp_path / "swapped.qasm")
    source = path.read_text()
    assert source == compiler.distributed_qasm

    imported = qasm3.loads(
        source.replace('include "builder/distgates.inc";', _distgates())
    )
    swaps = [i for i in imported.data if i.operation.name == "eswap"]
    assert len(swaps) == 1
    assert swaps[0].operation.num_qubits == 6
    # The emitted text alone carries the cost: no hidden state is needed.
    assert manual_cost_verification(source) == compiler.cost


@pytest.mark.parametrize("algo", ["fifo", "des_link_fifo"])
def test_schedule_and_dag_exports_include_the_swap(make_swap_network, algo):
    network = make_swap_network()
    compiler = _compile(
        network, "cx q[0], q[2];\n", 3, remote_routing="entanglement_swap"
    )
    schedule = _schedule(compiler, algo)

    assert '"eswap"' in schedule_to_json(schedule)
    graph = compiler.annotated_dag()
    types = {
        data["name"]: data["op_type"] for _, data in graph.nodes(data=True)
    }
    assert types["eswap"] == "entanglement_swap"
    assert types["catent"] == "epr_generation"
    eswap_node = next(
        data for _, data in graph.nodes(data=True) if data["name"] == "eswap"
    )
    assert eswap_node["group_id"] is None
    assert len(eswap_node["ebit_pairs"]) == 2
    assert '"entanglement_swap"' in compiler.to_dag_json()

    # Rendering must not choke on the new operation.
    plot_schedule_gantt(schedule)
    plot_schedule_gantt(schedule, explicit_ops=True)
    plot_distributed_dag(compiler.circuit)
    plot_distributed_circuit(
        compiler.circuit,
        schedule=compiler.partitioner.schedule,
        windows=compiler.partitioner.windows,
    )
    animate_circuit_execution(network, schedule)
    matplotlib.pyplot.close("all")
