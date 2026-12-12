"""Select optional comparison and creative tools after the rollout is allocated."""

import re
from dataclasses import replace
from datetime import date

from .comparisons import analyzed_comparison, build_proposal, find_comparisons
from .creative import pick_creative
from .models import Plan, Request
from .proposal_terms import ANALYSIS, PROPOSAL, ZERO_FOLLOWUP, deciding_pending


def proposal_default(request: Request) -> dict:
    focus = [
        (r"\bsize cue\b", "size cue timing", "show the size cue earlier"),
        (r"\bmodel-check opening\b", "model-check opening", "show the model check first"),
        (r"\bposter instructions earlier\b", "order of the poster instructions", "show poster instructions earlier"),
        (r"\bplatform engineering leads\b", "opening line", "address platform engineering leads first"),
        (r"\bcost-ownership example\b", "cost-ownership example", "lead with a concrete example"),
        (r"\bworkspace prompt\b", "workspace prompt", "make the two-channel action explicit"),
        (r"\bproduct crop\b", "product crop", "use the larger product crop"),
        (r"\bcompatibility\b", "compatibility wording", "lead with compatible phone models"),
        (r"\bbooking cue\b", "booking cue", "clarify the featured trim in the booking cue"),
    ]
    varied, treatment = next(
        ((field, description) for pattern, field, description in focus if re.search(pattern, request.question, re.I)),
        ("leading message", "test a more explicit qualifying-action instruction"),
    )
    return {
        "arms": ["current approach", treatment], "varied": [varied],
        "held_fixed": ["audience", "placement", "offer", "CTA", "media budget per arm"],
    }


def switching_rule(request: Request) -> str:
    event = request.success_event.replace("_", " ")
    primary = {
        "cost_per_outcome": f"lowers cost per {event}",
        "max_confirmed_outcomes": f"delivers more confirmed {event} at equal spend",
        "net_value": f"raises positive net value from {event} at equal spend",
    }[request.objective]
    comparison = "at or below" if request.secondary_operator == "<=" else "at or above"
    return (
        f"Randomize eligible participants. Switch after both arms settle if the change {primary} "
        f"and {request.secondary_metric.replace('_', ' ')} stays {comparison} "
        f"{request.secondary_limit_pct:g}%."
    )


def add_m3(request, plan, snapshot, store, directives, limit_decisions, source_dates, rooms):
    creative, creative_refs, design, flags = pick_creative(request, plan, snapshot, store)
    pending = deciding_pending(plan, rooms)
    comparisons = []
    refs = {}
    selected = {
        item["effective"].limit_id: item["effective"].reason
        for item in limit_decisions if item["effective"].limit_id is not None
    }
    if ANALYSIS.search(request.question) or pending:
        scopes = {candidate.scope_id for candidate in snapshot.candidates}
        ads = {candidate.ad_id for candidate in snapshot.candidates}
        groups = find_comparisons(request.campaign_id, ads, scopes, request.as_of, store=store)
        for group in groups:
            # Ad reuse alone can surface a different case's experiment. The deterministic
            # floor uses only groups linked to this request's delivery scopes.
            if not scopes & group.scope_ids:
                continue
            analyzed, sources = analyzed_comparison(request, group, store, directives)
            comparisons.append(analyzed)
            refs.update({key: (value, f"Evidence used to reconstruct {group.comparison_id}.")
                         for key, value in sources.items()})
    conditional_original = ZERO_FOLLOWUP.search(request.question)
    if (PROPOSAL.search(request.question) and (not conditional_original or creative)) or pending:
        proposal, missing = build_proposal(
            request, {**(design or proposal_default(request)), "decision_rule": switching_rule(request)},
            plan.unallocated_cents, sorted(selected.items()),
        )
        flags.extend(missing)
        comparisons.append(proposal)

    for key, value in creative_refs.items():
        refs[key] = (value, "Source for the proposed creative change.")
    extra = []
    for key, (published, detail) in refs.items():
        if key not in source_dates:
            source_dates[key] = published
            extra.append({"source_id": key, "detail": detail})
    return replace(
        plan, comparisons=comparisons, creative_recs=creative,
        evidence_refs=[*plan.evidence_refs, *extra], flags=[*plan.flags, *sorted(set(flags))],
    )
