"""Tests for memory qubits and one-way state teleportation."""

import json

from memq_dqc.network import NetworkGraph, generate_network


def _network_path(tmp_path, qpus, comp, arrangement, memory):
    path = tmp_path / f"net_{memory}.json"
    path.write_text(
        json.dumps(
            generate_network(
                qpus, comp, arrangement, memory_qubits_per_qpu=memory
            )
        )
    )
    return str(path)


def test_state_teleport_costs_one_ebit_per_hop(tmp_path):
    network = NetworkGraph(_network_path(tmp_path, 3, 2, "chain", 1))
    a, b, c = network.qpu_ids()
    assert network.state_teleport_ebit_cost(a, a) == 0
    assert network.state_teleport_ebit_cost(a, b) == 1
    assert network.state_teleport_ebit_cost(a, c) == 2
