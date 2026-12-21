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

"""Route plans for remote gates between QPUs that share no physical link.

A route plan records *how* the builder intends to execute one such gate,
separately from the operations that implement it. Deciding which plans exist
and which one to try first is route selection; turning the chosen plan into
operations is lowering. Keeping the two apart lets each be reasoned about and
tested on its own.

Gates between directly linked QPUs need no route and have no plan.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from memq_dqc.network.network_graph import (
    ENTANGLEMENT_SWAP_EBIT_COST,
    REMOTE_GATE_EBIT_COST,
    REMOTE_SWAP_EBIT_COST,
)

if TYPE_CHECKING:
    from memq_dqc.network import PhysicalQubit

__all__ = [
    "RoutePlan",
    "RouteStrategy",
    "order_route_plans",
]


class RouteStrategy(Enum):
    """How a remote gate between nonadjacent QPUs is executed."""

    MOVEMENT = "movement"
    ENTANGLEMENT_SWAP = "entanglement_swap"


_EBIT_COST_PER_INTERMEDIARY = {
    RouteStrategy.MOVEMENT: REMOTE_SWAP_EBIT_COST,
    RouteStrategy.ENTANGLEMENT_SWAP: ENTANGLEMENT_SWAP_EBIT_COST,
}


@dataclass(frozen=True, slots=True)
class RoutePlan:
    """One way to execute a remote gate between nonadjacent QPUs.

    Attributes:
        strategy: How the gate is executed.
        qpu_path: QPU ids from one operand's QPU to the other's, including
            every intermediary. Empty when no route exists.
        moving_operand_idx: For ``MOVEMENT``, which gate operand moves.
        links: For ``ENTANGLEMENT_SWAP``, the elementary links in path
            order, each as a pair of communication qubits.
        local_paths: For ``ENTANGLEMENT_SWAP``, the local path from each
            gate operand to its communication qubit.
        infeasible_reason: Why no route exists, or ``None`` for a plan that
            can be lowered. An infeasible plan has infinite cost; it is kept
            so the builder can report the reason if every plan fails.
    """

    strategy: RouteStrategy
    qpu_path: tuple[int, ...]
    moving_operand_idx: int | None = None
    links: tuple[tuple[PhysicalQubit, PhysicalQubit], ...] = ()
    local_paths: tuple[tuple[PhysicalQubit, ...], ...] = ()
    infeasible_reason: str | None = None

    @property
    def elementary_pair_cost(self) -> float:
        """Return the elementary Bell pairs this plan generates.

        The gate itself consumes one pair. Each intermediary QPU adds one
        remote swap when the operand moves, or one entanglement swap when the
        pair is swapped. These are the same constants the emitted operations
        are charged, so a plan's cost equals the cost of its lowering.
        """
        if self.infeasible_reason is not None:
            return math.inf
        intermediaries = len(self.qpu_path) - 2
        return REMOTE_GATE_EBIT_COST + (
            _EBIT_COST_PER_INTERMEDIARY[self.strategy] * intermediaries
        )


def order_route_plans(
    movement_plans: list[RoutePlan],
    swap_plan: RoutePlan | None,
) -> list[RoutePlan]:
    """Return candidate plans in the order the builder should try them.

    Movement plans keep their given order, which is the order the builder
    has always tried them in. The swap plan goes first only when it needs
    strictly fewer elementary pairs than every movement plan; otherwise it
    is the last resort, so equal-cost ties keep the existing behavior.

    Args:
        movement_plans: Data-movement plans in their existing order.
        swap_plan: The swapped-pair plan, or ``None`` when swapping is not
            allowed or not feasible.

    Returns:
        All candidate plans, most preferred first.
    """
    if swap_plan is None:
        return list(movement_plans)
    cheapest_movement = min(
        (plan.elementary_pair_cost for plan in movement_plans),
        default=math.inf,
    )
    if swap_plan.elementary_pair_cost < cheapest_movement:
        return [swap_plan, *movement_plans]
    return [*movement_plans, swap_plan]
