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

"""The entanglement-swap operation and the ownership of the pair it delivers.

An ``eswap`` turns two elementary Bell pairs that meet at an intermediary QPU
into one end-to-end Bell pair between two QPUs that share no physical link.
Its operands are::

    eswap data_a, data_b, comm_a, mid_a, mid_b, comm_b;

- ``(comm_a, mid_a)`` and ``(mid_b, comm_b)`` are the elementary pairs it
  consumes. Each is generated on a physical link.
- ``mid_a`` and ``mid_b`` are Bell-measured at the intermediary. The two
  outcomes are sent to ``comm_b``'s QPU, which applies ``X`` when ``mid_b``
  read 1 and ``Z`` when ``mid_a`` read 1.
- ``(comm_a, comm_b)`` then hold the delivered pair, in the state
  ``(|00> + |11>) / sqrt(2)``.
- ``data_a`` and ``data_b`` are the operands of the remote gate the pair is
  for. The swap does not act on them. Naming them ties the pair to its one
  consumer and lets schedulers start generation only once that gate's data
  is ready, so the delivered pair is not left waiting in memory.

The delivered pair is consumed by exactly one ``catent`` on
``(comm_a, comm_b)``, which must not generate a pair of its own. That
``catent`` says so explicitly, with the ``@memq.swapped_pair`` annotation::

    eswap q0[0], q2[0], c0[0], c1[0], c1[1], c2[0];
    @memq.swapped_pair
    catent q0[0], q2[0], c0[0], c2[0];

A ``catent`` without the annotation generates its own pair, as before.
``swap_supplied_catents`` reads the annotations and checks them against the
swaps, so every consumer of the operation stream applies the same rule.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from memq_dqc.circuit.op import Op
    from memq_dqc.preprocessing.qasm.types import CircuitQubit

_OPERAND_COUNT = 6


def swap_delivered_pair(
    qubits: Sequence[CircuitQubit],
) -> tuple[CircuitQubit, CircuitQubit]:
    """Return the end-to-end pair ``(comm_a, comm_b)`` an ``eswap`` delivers.

    Args:
        qubits: The operands of a validated ``eswap``.
    """
    return qubits[2], qubits[5]


def validate_swap_operands(qubits: Sequence[CircuitQubit]) -> None:
    """Validate the operand layout of one ``eswap``.

    Args:
        qubits: The operands of the ``eswap``.

    Raises:
        ValueError: If the operand count or register kinds are wrong, the
            measured qubits are not two distinct communication qubits of one
            QPU, or the QPUs involved are not three different ones.
    """
    if len(qubits) != _OPERAND_COUNT:
        raise ValueError(
            "eswap requires two data operands followed by four "
            f"communication qubits. Received {tuple(qubits)!r}."
        )
    data_qubits, comm_qubits = qubits[:2], qubits[2:]
    if any(
        not qubit.register_name.startswith("q") for qubit in data_qubits
    ) or any(not qubit.register_name.startswith("c") for qubit in comm_qubits):
        raise ValueError(
            "eswap requires two data operands followed by four "
            f"communication qubits. Received {tuple(qubits)!r}."
        )
    comm_a, mid_a, mid_b, comm_b = comm_qubits
    if mid_a == mid_b or mid_a.register_name != mid_b.register_name:
        raise ValueError(
            "eswap must measure two distinct communication qubits of one "
            f"intermediary QPU. Received {mid_a!r} and {mid_b!r}."
        )
    if (
        len(
            {
                comm_a.register_name,
                mid_a.register_name,
                comm_b.register_name,
            }
        )
        != 3
    ):
        raise ValueError(
            "eswap must join two different QPUs through a third. Received "
            f"communication qubits {tuple(comm_qubits)!r}."
        )


def swap_supplied_catents(ops: Sequence[Op]) -> dict[int, int]:
    """Map each ``catent`` supplied by a swap to the ``eswap`` supplying it.

    A ``catent`` consumes a delivered pair exactly when it carries the
    ``@memq.swapped_pair`` annotation. This function resolves each annotated
    ``catent`` to its ``eswap`` and enforces the ownership rules of a
    delivered pair:

    - the next operation that touches either qubit of a delivered pair is
      an annotated ``catent`` on exactly that pair, for the data operands
      the ``eswap`` named;
    - every annotated ``catent`` has such a pair waiting for it;
    - a delivered pair is consumed once, so a later ``catent`` on the same
      two qubits has no pair to use;
    - no delivered pair is left unconsumed.

    A ``catent`` in the returned mapping consumes the delivered pair and must
    not generate entanglement. Every other ``catent`` generates its own.

    Args:
        ops: Distributed operations in emitted order.

    Returns:
        Mapping from the ``op_id`` of each swap-supplied ``catent`` to the
        ``op_id`` of its ``eswap``. Empty when the circuit has no ``eswap``.

    Raises:
        ValueError: If an ``eswap`` is malformed or any ownership rule above
            is violated.
    """
    pending: dict[frozenset[CircuitQubit], Op] = {}
    delivered: set[frozenset[CircuitQubit]] = set()
    supplied: dict[int, int] = {}
    for op in ops:
        is_swap = op.name == "eswap"
        if is_swap:
            validate_swap_operands(op.qubits)

        is_catent = op.name == "catent"
        if op.uses_swapped_pair and not is_catent:
            raise ValueError(
                f"Operation {op.op_id} ({op.name!r}) carries "
                "@memq.swapped_pair, which is only valid on a "
                "catent."
            )

        op_qubits = set(op.qubits)
        for pair in [pair for pair in pending if pair & op_qubits]:
            source = pending.pop(pair)
            is_intended_catent = (
                is_catent
                and frozenset(op.qubits[2:]) == pair
                and op.qubits[:2] == source.qubits[:2]
            )
            if not is_intended_catent:
                raise ValueError(
                    f"Operation {op.op_id} ({op.name!r}) uses a qubit of the "
                    f"Bell pair delivered by eswap {source.op_id} before the "
                    "catent that pair was generated for consumed it."
                )
            if not op.uses_swapped_pair:
                raise ValueError(
                    f"catent {op.op_id} follows eswap {source.op_id} on the "
                    "pair it delivers but is not annotated "
                    "@memq.swapped_pair, so it would generate a "
                    "second pair where no physical link exists."
                )
            supplied[op.op_id] = source.op_id

        if (
            is_catent
            and op.op_id not in supplied
            and (op.uses_swapped_pair or frozenset(op.qubits[2:]) in delivered)
        ):
            raise ValueError(
                f"catent {op.op_id} needs an end-to-end Bell pair that no "
                "eswap supplies: no pair was delivered on these "
                "communication qubits, or it was already consumed."
            )

        if is_swap:
            pair = frozenset(swap_delivered_pair(op.qubits))
            pending[pair] = op
            delivered.add(pair)

    if pending:
        unconsumed = sorted(source.op_id for source in pending.values())
        raise ValueError(
            f"Bell pairs delivered by eswap operations {unconsumed} are "
            "never consumed by a catent."
        )
    return supplied
