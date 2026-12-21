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

"""Partitioner interfaces.

Goal of partitioner is to create standardized
entry point for different partitioning algorithms, providing them with all
of the necessary data to perform partitioning.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, TypeVar, cast

from openqasm3 import ast

from memq_dqc._logging import StepTimer, workflow_logging
from memq_dqc.circuit import Circuit
from memq_dqc.circuit.op import Op
from memq_dqc.network import NetworkGraph
from memq_dqc.network.network_graph import (
    remote_routing_options,
    validate_remote_routing,
)
from memq_dqc.preprocessing.qasm.io import (
    dump_qasm_program,
    load_qasm_program,
    parse_qasm_source,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    import networkx as nx

    from memq_dqc.circuit import DistributedCircuit
    from memq_dqc.network.network_graph import RemoteRouting
    from memq_dqc.scheduler.schedule import SchedulerHardwareProfile


@dataclass(frozen=True, slots=True)
class QPU:
    """Represents a QPU identifier for partition assignments."""

    id: int


PartitionSchedule: TypeAlias = list[dict[QPU, set[int]]]
"""Per-window placement mapping each QPU to its assigned logical qubits."""

PartitionWindows: TypeAlias = list[list[Op]]
"""Per-window operation groupings produced alongside a placement."""
NetworkInput: TypeAlias = NetworkGraph | str | PathLike[str]
ProgramInput: TypeAlias = ast.Program | str | PathLike[str]

_Algorithm = TypeVar("_Algorithm", bound="BasePartitioner")


class BasePartitioner(ABC):
    """Base class for partitioning algorithm implementations."""

    def __init__(
        self,
        network: NetworkGraph,
        program: ast.Program,
        *,
        seed: int | None = None,
    ) -> None:
        """Initialize the partitioner with circuit and network inputs.

        Args:
            network: Network graph describing available resources.
            program: Parsed OpenQASM 3 program.
            seed: Optional seed for algorithms with random components.
                Deterministic algorithms record it but may ignore it.
        """
        self.network = network
        self.circuit = Circuit(program)
        self.seed = seed
        # Set by ``Partitioner.run`` so cost estimates price the same routes
        # the builder will emit.
        self.remote_routing: RemoteRouting = "movement"
        self._reported_cost: float | None = None
        self._exact_cost: float | None = None
        self.schedule: PartitionSchedule | None = None
        self.windows: PartitionWindows | None = None

    def _remote_gate_ebit_cost(self, qpu_a: int, qpu_b: int) -> int:
        """Return the e-bit cost of one remote gate under the routing policy."""
        return self.network.remote_gate_ebit_cost(
            qpu_a,
            qpu_b,
            **remote_routing_options(self.remote_routing),
        )

    @abstractmethod
    def run(self) -> None:
        """Run the partitioning algorithm.

        Updates:
            cost, schedule, and windows with the latest partitioning results.
        """
        raise NotImplementedError

    @property
    def cost(self) -> float | None:
        """Return the latest entanglement cost, if available.

        When a schedule and windowing are available, cost is derived from the
        total routed e-bit usage implied by remote gates and inter-window
        qubit movement.
        """
        if self._exact_cost is not None:
            return self._exact_cost

        schedule = self.schedule
        windows = self.windows
        if (
            schedule is None
            or windows is None
            or len(schedule) != len(windows)
        ):
            return self._reported_cost

        return _total_schedule_ebit_cost(
            schedule,
            windows,
            self.network,
            remote_routing=self.remote_routing,
        )

    @cost.setter
    def cost(self, value: float | None) -> None:
        """Store an algorithm-reported cost estimate."""
        self._reported_cost = value
        self._exact_cost = None

    def _set_exact_cost(self, value: float | None) -> None:
        """Store an exact entanglement cost override."""
        self._exact_cost = value


class Partitioner:
    """Orchestrate a partitioning algorithm implementation."""

    def __init__(
        self,
        network: NetworkInput | ProgramInput,
        program: ProgramInput | NetworkInput,
        *,
        algo: str | type[_Algorithm] | _Algorithm = "interaction",
        algo_kwargs: dict[str, Any] | None = None,
    ) -> None:
        """Initialize the partitioner and select the algorithm.

        Args:
            network: Network graph or parsed OpenQASM 3 program, or a path
                to either input type. When both positional inputs are file
                paths or in-memory objects, the constructor infers which one
                is the network and which one is the program.
            program: Parsed OpenQASM 3 program or network graph, or a path to
                either input type. When both positional inputs are file paths
                or in-memory objects, the constructor infers which one is the
                network and which one is the program.
            algo: Algorithm name, class, or preconfigured instance.
            algo_kwargs: Keyword arguments forwarded to the algorithm.
        """
        resolved_network, resolved_program = _resolve_partitioner_inputs(
            network, program
        )
        self._algorithm = self._resolve_algorithm(
            resolved_network, resolved_program, algo, algo_kwargs
        )
        self._distributed_ebit_assignment = True
        self._distributed_group_gates = True
        self._distributed_max_group_size: int | None = None
        self._distributed_group_size_profile: (
            SchedulerHardwareProfile | None
        ) = None
        self._distributed_remote_routing: RemoteRouting = "movement"

    def run(
        self,
        *,
        ebit_assignment: bool | None = None,
        group_gates: bool = True,
        max_group_size: int | None = None,
        group_size_profile: SchedulerHardwareProfile | None = None,
        remote_routing: RemoteRouting = "movement",
        verbosity: Literal["quiet", "info", "debug"] = "quiet",
    ) -> None:
        """Run the configured partitioning algorithm.

        Args:
            ebit_assignment: Whether to also extract the distributed circuit
                during this call, and if so whether the compiler assigns
                concrete e-bit pairs into the scheduler DAG. When omitted,
                this method only runs partitioning and lazy extraction
                defaults to explicit e-bit assignment.
            group_gates: Whether distributed extraction should keep compatible
                remote gate groups inside a shared cat-entanglement region.
            max_group_size: Optional maximum number of two-qubit gates per
                emitted gate group.
            group_size_profile: Scheduler hardware profile whose timing bounds
                each gate group's duration to the EPR lifetime. When omitted
                the EPR-lifetime cap is disabled.
            remote_routing: How to execute a remote gate between QPUs that
                share no physical link. ``"movement"`` (the default) moves
                one operand next to the other with remote swaps.
                ``"entanglement_swap"`` also considers a Bell pair swapped
                through one intermediary QPU, which keeps both operands in
                place, and uses it when it needs fewer elementary pairs;
                otherwise it falls back to movement. Requires e-bit
                assignment by the compiler.
            verbosity: Logging verbosity for this workflow call.

        Updates:
            cost, schedule, and windows with the latest partitioning results.

        Raises:
            ValueError: If ``max_group_size`` is not positive, if
                ``remote_routing`` is unknown, or if ``"entanglement_swap"``
                is combined with ``ebit_assignment=False``.
        """
        if max_group_size is not None and max_group_size < 1:
            raise ValueError("max_group_size must be positive when provided.")
        validate_remote_routing(remote_routing)
        if remote_routing == "entanglement_swap" and ebit_assignment is False:
            raise ValueError(
                "remote_routing='entanglement_swap' requires ebit_assignment="
                "True: a swapped Bell pair is bound to specific "
                "communication qubits when it is emitted, so its assignment "
                "cannot be deferred to the scheduler."
            )
        self.circuit.distributed = None
        self._distributed_ebit_assignment = (
            True if ebit_assignment is None else ebit_assignment
        )
        self._distributed_group_gates = group_gates
        self._distributed_max_group_size = max_group_size
        self._distributed_group_size_profile = group_size_profile
        self._distributed_remote_routing = remote_routing
        self._algorithm.remote_routing = remote_routing
        with workflow_logging(verbosity):
            timer = StepTimer()
            logger.info(
                "Starting partitioning with %s.",
                type(self._algorithm).__name__,
            )
            self._algorithm.run()
            schedule = self._algorithm.schedule
            if not schedule:
                logger.warning(
                    "Partitioning finished without a partition schedule "
                    "after %.3fs.",
                    timer.elapsed_seconds(),
                )
                return

            initial_mapping = _circuit_qubit_physical_map(schedule[0])
            final_mapping = _circuit_qubit_physical_map(schedule[-1])
            final_window_idx = len(schedule) - 1
            logger.info(
                "Partitioning completed in %.3fs: windows=%d cost=%s.",
                timer.elapsed_seconds(),
                len(schedule),
                self._algorithm.cost,
            )
            logger.debug(
                "Initial logical->physical mapping (window 0): %s",
                initial_mapping,
            )
            logger.debug(
                "Final logical->physical mapping (window %d): %s",
                final_window_idx,
                final_mapping,
            )
            if ebit_assignment is not None:
                self._ensure_distributed_circuit(verbosity=verbosity)

    @property
    def cost(self) -> float | None:
        """Return the exact entanglement cost, if available.

        The true e-bit usage is only known once the distributed circuit has
        been extracted, because that is where routing, link selection, and
        state-teleportation swaps are actually resolved. This property
        therefore extracts the distributed circuit on first access rather
        than reporting the cheaper partition-time approximation, so the
        reported cost does not depend on whether the caller happened to
        touch the distributed circuit first.

        If the distributed circuit cannot be extracted at all -- for example
        on a network whose computation qubits cannot reach any communication
        qubit -- there is no measured cost to report, so the partition-time
        approximation is returned and a warning is logged.
        """
        if self._algorithm.schedule is not None:
            try:
                self._ensure_distributed_circuit()
            except Exception as exc:
                logger.warning(
                    "Could not extract the distributed circuit (%s); "
                    "reporting the partition-time cost approximation "
                    "instead of measured e-bit usage.",
                    exc,
                )
        return self._algorithm.cost

    @property
    def schedule(self) -> PartitionSchedule | None:
        """Return the latest partition schedule, if available."""
        return self._algorithm.schedule

    @property
    def windows(self) -> PartitionWindows | None:
        """Return the latest operation windows, if available."""
        return self._algorithm.windows

    @property
    def circuit(self) -> Circuit:
        """Return the circuit for the configured program."""
        return self._algorithm.circuit

    @property
    def network(self) -> NetworkGraph:
        """Return the network graph used by the configured algorithm."""
        return self._algorithm.network

    @property
    def distributed_circuit(self) -> DistributedCircuit:
        """Return the distributed circuit, extracting it on first access.

        Raises:
            ValueError: If partitioning has not been run yet.
            RuntimeError: If extraction does not populate the circuit.
        """
        distributed = self.circuit.distributed
        if distributed is None:
            self._ensure_distributed_circuit()
            distributed = self.circuit.distributed
        if distributed is None:
            raise RuntimeError("Distributed circuit extraction failed.")
        return distributed

    @property
    def distributed_program(self) -> ast.Program:
        """Return the distributed OpenQASM program for this partitioner."""
        return self.distributed_circuit.program

    @property
    def distributed_qasm(self) -> str:
        """Return the distributed circuit as OpenQASM 3 source text.

        Extracts the distributed circuit on first access if needed.
        """
        return dump_qasm_program(self.distributed_program)

    def save_distributed_circuit(self, path: str | PathLike[str]) -> Path:
        """Write the distributed circuit to an OpenQASM 3 file.

        Args:
            path: Destination file path.

        Returns:
            The path the circuit was written to.
        """
        destination = Path(path)
        destination.write_text(self.distributed_qasm)
        return destination

    def annotated_dag(self) -> nx.DiGraph:
        """Build an annotated distributed-DAG graph for the circuit.

        Opt-in export; compilation never builds this automatically. A fresh
        graph is constructed on each call. Extracts the distributed circuit on
        first access if needed.

        Returns:
            An annotated `networkx.DiGraph` of the distributed circuit.
        """
        from memq_dqc.circuit.dag import build_annotated_dag

        return build_annotated_dag(self.distributed_circuit)

    def to_dag_json(
        self,
        path: str | PathLike[str] | None = None,
        *,
        indent: int | None = 2,
    ) -> str:
        """Serialize the annotated distributed DAG to a JSON document.

        Opt-in export; compilation never serializes automatically. See
        [memq_dqc.circuit.dag.annotated_dag_to_json][memq_dqc.circuit.dag.annotated.annotated_dag_to_json] for the document
        layout. Extracts the distributed circuit on first access if needed.

        Args:
            path: Optional destination file. When given, the JSON document is
                written there in addition to being returned.
            indent: Indentation forwarded to the underlying serializer. Pass
                ``None`` for the most compact single-line output.

        Returns:
            The JSON document as a string.
        """
        from memq_dqc.circuit.dag import (
            annotated_dag_to_json,
            build_annotated_dag,
        )

        graph = build_annotated_dag(self.distributed_circuit)
        return annotated_dag_to_json(graph, path, indent=indent)

    def verify(
        self,
        *,
        shots: int = 50000000,
        fidelity_threshold: float = 0.90,
        verbosity: Literal["quiet", "info", "debug"] = "quiet",
    ) -> bool:
        """Verify that the distributed circuit matches the original circuit.

        Treats the distributed circuit as a single monolithic circuit in which
        remote operations act perfectly, then compares its measurement
        distribution against the original (pre-partition) circuit via Hellinger
        fidelity. The original circuit is taken from this partitioner, so it
        does not need to be supplied again. Extracts the distributed circuit on
        first access if needed.

        Args:
            shots: Number of shots to execute each circuit for.
            fidelity_threshold: Minimum Hellinger fidelity required for the
                distributed circuit to be considered correct.
            verbosity: Logging verbosity for this workflow call.

        Returns:
            True if the distributed circuit reproduces the original circuit's
            output distribution within the fidelity threshold, False otherwise.
        """
        from memq_dqc.verify import verify_distributed_circuit

        return verify_distributed_circuit(
            self.circuit.mono.program,
            self.distributed_program,
            shots=shots,
            fidelity_threshold=fidelity_threshold,
            verbosity=verbosity,
        )

    def _resolve_algorithm(
        self,
        network: NetworkGraph,
        program: ast.Program,
        # TODO: clean this up... unnecessary
        # Allow developers to pass custom algorithm implementations
        algo: str | type[_Algorithm] | _Algorithm,
        algo_kwargs: dict[str, Any] | None,
    ) -> BasePartitioner:
        if isinstance(algo, BasePartitioner):
            if algo_kwargs:
                raise ValueError(
                    "algo_kwargs cannot be provided with an algorithm instance."
                )
            return algo

        algo_kwargs = algo_kwargs or {}
        if isinstance(algo, str):
            algo_class = _get_algorithm_class(algo)
        else:
            algo_class = algo

        return algo_class(network, program, **algo_kwargs)

    def _ensure_distributed_circuit(
        self,
        *,
        verbosity: Literal["quiet", "info", "debug"] = "quiet",
    ) -> None:
        """Populate the cached distributed circuit when it is missing."""
        from memq_dqc.builder import extract_distributed_circuit

        extract_distributed_circuit(
            self,
            ebit_assignment=self._distributed_ebit_assignment,
            group_gates=self._distributed_group_gates,
            max_group_size=self._distributed_max_group_size,
            group_size_profile=self._distributed_group_size_profile,
            remote_routing=self._distributed_remote_routing,
            verbosity=verbosity,
        )


def _resolve_network_input(network: NetworkInput) -> NetworkGraph:
    """Return a loaded network graph for a supported partitioner input."""
    if isinstance(network, NetworkGraph):
        return network
    return NetworkGraph(str(network))


def _resolve_program_input(program: ProgramInput) -> ast.Program:
    """Return a parsed OpenQASM program for a supported partitioner input.

    Accepts a parsed program, a path to a ``.qasm``/``.qasm3`` file, or inline
    OpenQASM 3 source text.
    """
    if isinstance(program, ast.Program):
        return program
    text = str(program)
    if _looks_like_qasm_source(text):
        return parse_qasm_source(text)
    return load_qasm_program(text)


def _looks_like_qasm_source(value: str) -> bool:
    """Return whether a string is inline OpenQASM source rather than a path."""
    return "openqasm" in value.lower()


def _resolve_partitioner_inputs(
    first: NetworkInput | ProgramInput,
    second: NetworkInput | ProgramInput,
) -> tuple[NetworkGraph, ast.Program]:
    """Return resolved network and program inputs from two constructor args."""
    first_kind = _classify_partitioner_input(first)
    second_kind = _classify_partitioner_input(second)

    if first_kind == "network" and second_kind == "program":
        return (
            _resolve_network_input(cast(NetworkInput, first)),
            _resolve_program_input(cast(ProgramInput, second)),
        )
    if first_kind == "program" and second_kind == "network":
        return (
            _resolve_network_input(cast(NetworkInput, second)),
            _resolve_program_input(cast(ProgramInput, first)),
        )

    raise ValueError(
        "Could not infer which partitioner input is the network and which "
        "is the program. Pass a NetworkGraph and an OpenQASM program, use "
        ".json and .qasm/.qasm3 paths, or pass inline OpenQASM source text."
    )


def _classify_partitioner_input(
    value: NetworkInput | ProgramInput,
) -> Literal["network", "program"] | None:
    """Return the inferred partitioner input kind when it is obvious."""
    if isinstance(value, NetworkGraph):
        return "network"
    if isinstance(value, ast.Program):
        return "program"
    if isinstance(value, (str, PathLike)):
        text = str(value)
        suffix = text.lower()
        if suffix.endswith(".json"):
            return "network"
        if suffix.endswith((".qasm", ".qasm3")):
            return "program"
        if _looks_like_qasm_source(text):
            return "program"
    return None


def _get_algorithm_class(name: str) -> type[BasePartitioner]:
    """Resolve an algorithm class from a registry name."""
    if name == "interaction":
        from memq_dqc.partition.interaction.interaction import (
            InteractionPartitioner,
        )

        return InteractionPartitioner
    if name in {"interaction-static", "interaction_static"}:
        from memq_dqc.partition.interaction_static import (
            InteractionStaticPartitioner,
        )

        return InteractionStaticPartitioner
    if name in {"benchmark_static", "BenchmarkStatic"}:
        from memq_dqc.partition.benchmark_static import (
            BenchmarkStaticPartitioner,
        )

        return BenchmarkStaticPartitioner
    if name in {"benchmark_random", "BenchmarkRandom"}:
        from memq_dqc.partition.benchmark_random import (
            BenchmarkRandomPartitioner,
        )

        return BenchmarkRandomPartitioner
    if name == "hypergraph":
        from memq_dqc.partition.hypergraph import HypergraphPartitioner

        return HypergraphPartitioner
    if name == "genetic":
        raise NotImplementedError("Genetic algorithm not yet implemented.")
    raise ValueError(f"Unknown partitioning algorithm: {name}")


def _circuit_qubit_physical_map(
    assignment: dict[QPU, set[int]],
) -> dict[int, tuple[int, int]]:
    """Return a deterministic logical-to-physical map for one window.

    The physical position is represented as ``(qpu_id, slot_idx)`` where
    ``slot_idx`` is determined by sorted logical-qubit order within each QPU.
    """
    # TODO: check & simplify this
    mapping: dict[int, tuple[int, int]] = {}
    for qpu, logical_qubits in sorted(
        assignment.items(), key=lambda kv: kv[0].id
    ):
        for slot_idx, logical_qubit in enumerate(sorted(logical_qubits)):
            mapping[logical_qubit] = (qpu.id, slot_idx)
    return dict(sorted(mapping.items(), key=lambda item: item[0]))


def _total_schedule_ebit_cost(
    schedule: PartitionSchedule,
    windows: PartitionWindows,
    network: NetworkGraph,
    *,
    remote_routing: RemoteRouting = "movement",
) -> float:
    """Return total routed e-bit usage implied by a schedule.

    Remote gates are priced under ``remote_routing``. Inter-window qubit
    movement and source-level swaps move states and are always priced as
    remote swaps.

    Raises:
        ValueError: If the schedule needs a remote operation the network
            cannot carry, including a swap across QPUs with no route whose
            every hop has two disjoint links.
    """
    total_cost = 0.0
    previous_assignment: dict[int, int] | None = None
    remote_gate_ebit_cost = network.remote_gate_ebit_cost
    remote_swap_ebit_cost = network.remote_swap_ebit_cost

    for assignment, ops in zip(schedule, windows, strict=True):
        current_assignment: dict[int, int] = {}
        for qpu, logical_qubits in assignment.items():
            qpu_id = qpu.id
            for logical_qubit in logical_qubits:
                current_assignment[logical_qubit] = qpu_id

        if previous_assignment is not None:
            for logical_qubit, current_qpu_id in current_assignment.items():
                previous_qpu_id = previous_assignment.get(logical_qubit)
                if (
                    previous_qpu_id is not None
                    and previous_qpu_id != current_qpu_id
                ):
                    total_cost += float(
                        remote_swap_ebit_cost(
                            previous_qpu_id,
                            current_qpu_id,
                        )
                    )

        for op in ops:
            if not op.is_two_qubit:
                continue
            left_qubit, right_qubit = op.qubit_indices
            left_qpu_id = current_assignment[left_qubit]
            right_qpu_id = current_assignment[right_qubit]
            if left_qpu_id == right_qpu_id:
                continue
            # A swap in the source circuit lowers to a remote swap, which
            # needs two disjoint links per hop rather than the single link a
            # remote gate uses. Directly linked QPUs use one remote swap;
            # others are built as a routed chain of adjacent remote swaps,
            # so price the routed cost and reject only when no such route
            # exists. Cost it as the swap it becomes so the price matches
            # what will actually be built.
            if op.name == "swap":
                try:
                    swap_cost = remote_swap_ebit_cost(
                        left_qpu_id, right_qpu_id
                    )
                except ValueError as missing_swap_route:
                    raise ValueError(
                        "Swap across QPUs "
                        f"{left_qpu_id} and {right_qpu_id} requires two "
                        "disjoint communication links on every hop; this "
                        "network provides no such route, so the swap "
                        "cannot be placed across these QPUs."
                    ) from missing_swap_route
                total_cost += float(swap_cost)
                continue
            total_cost += float(
                remote_gate_ebit_cost(
                    left_qpu_id,
                    right_qpu_id,
                    **remote_routing_options(remote_routing),
                )
            )

        previous_assignment = current_assignment

    return total_cost
