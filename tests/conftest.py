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

import json
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from memq_dqc.network import NetworkGraph, generate_network


@pytest.fixture()
def simple1_network_path() -> Path:
    return Path(__file__).parent / "fixtures" / "networks" / "simple1.json"


# TODO: must replace all fixtures with update JSON (also in samples)
@pytest.fixture()
def three_comp_one_comm_x2_network_path() -> Path:
    return (
        Path(__file__).parent / "fixtures" / "networks" / "3comp_1comm_x2.json"
    )


@pytest.fixture()
def chain_3qpu_2pairs_network_path() -> Path:
    # 0-1 and 1-2 each carry two disjoint pairs; 0 and 2 are not directly
    # linked, so a swap between them is only reachable by routing.
    return (
        Path(__file__).parent
        / "fixtures"
        / "networks"
        / "chain_3qpu_2pairs.json"
    )


@pytest.fixture()
def eight_comp_four_comm_network_path() -> Path:
    return (
        Path(__file__).parent
        / "fixtures"
        / "networks"
        / "simple_8comp_4comm.json"
    )


@pytest.fixture()
def bell_circuit_path() -> Path:
    return Path(__file__).parent / "fixtures" / "circuits" / "bell.qasm"


@pytest.fixture()
def simple1_circuit_path() -> Path:
    return Path(__file__).parent / "fixtures" / "circuits" / "simple1.qasm"


@pytest.fixture()
def two_reg_circuit_path() -> Path:
    return Path(__file__).parent / "fixtures" / "circuits" / "two_reg.qasm"


@pytest.fixture()
def make_swap_network(tmp_path: Path) -> Callable[..., NetworkGraph]:
    """Build generated networks whose QPUs can perform Bell measurements.

    ``generate_network`` never couples two communication qubits, so no
    generated QPU can Bell-measure across two of its links. With
    ``bell_measurement=True`` this adds, on every QPU, a local coupling
    between the k-th communication qubit facing one neighbour and the k-th
    facing each other neighbour. ``bell_measurement`` may also list the QPU
    ids to couple.
    """
    counter = 0

    def _make(
        num_qpus: int = 3,
        computation_qubits_per_qpu: int = 2,
        arrangement: str | Sequence[tuple[int, int]] = "chain",
        *,
        links_per_pair: int = 1,
        intra_qpu: str = "nearest_neighbor",
        bell_measurement: bool | Sequence[int] = True,
    ) -> NetworkGraph:
        nonlocal counter
        data = generate_network(
            num_qpus,
            computation_qubits_per_qpu,
            arrangement,
            intra_qpu=intra_qpu,
            links_per_pair=links_per_pair,
        )
        if bell_measurement is True:
            coupled_qpus = set(range(num_qpus))
        elif bell_measurement is False:
            coupled_qpus = set()
        else:
            coupled_qpus = set(bell_measurement)
        for qpu in sorted(coupled_qpus):
            comm_ids = data["processors"][str(qpu)]["qubits"]["communication"]
            neighbour_count = len(comm_ids) // links_per_pair
            for first in range(neighbour_count):
                for second in range(first + 1, neighbour_count):
                    for k in range(links_per_pair):
                        a = comm_ids[first * links_per_pair + k]
                        b = comm_ids[second * links_per_pair + k]
                        data["qubits"][a]["localConnections"].append(b)
                        data["qubits"][b]["localConnections"].append(a)
                        data["connections"].append(
                            {"qubit1": a, "qubit2": b, "type": "local"}
                        )
        counter += 1
        path = tmp_path / f"swap_network_{counter}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return NetworkGraph(str(path))

    return _make
