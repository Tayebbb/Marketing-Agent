from .models import Allocation, CandidateMetrics, Request


def allocate(
    request: Request, metrics: list[CandidateMetrics], scope_rooms: dict[str, int],
    *, decisions: list[dict] | None = None,
) -> list[Allocation]:
    rooms = scope_rooms.copy()
    budget_left = request.budget_cents
    ranked = sorted(
        (metric for metric in metrics if metric.fundable),
        key=lambda metric: (-metric.score, metric.scope_id, metric.ad_id),
    )
    allocations = []
    for metric in ranked:
        room = rooms[metric.scope_id]
        amount = min(metric.cap_cents, room, budget_left)
        if decisions is not None:
            decisions.append({
                "scope_id": metric.scope_id, "ad_id": metric.ad_id, "score": metric.score,
                "pair_room_before_cents": metric.cap_cents, "scope_room_before_cents": room,
                "budget_before_cents": budget_left, "allocated_cents": amount,
                "pair_room_after_cents": metric.cap_cents - amount,
                "scope_room_after_cents": room - amount, "budget_after_cents": budget_left - amount,
            })
        if amount > 0:
            allocations.append(Allocation(metric.scope_id, metric.ad_id, amount))
            rooms[metric.scope_id] -= amount
            budget_left -= amount
    return allocations
