from dataclasses import dataclass, replace
from math import isfinite

from .contracts import Decision, ReaderRequest
from .strata_rules import evaluate, renewal_allocation, verify_need, renewal_disposition
from ..primitives import Problem


@dataclass(frozen=True)
class ServiceResult:
    edition: int
    signal_head: int
    allowed: tuple[Decision, ...]
    withheld: tuple[Decision, ...]
    review: dict


def decide(retrieval, live, frame, intent, catalog=None):
    if retrieval.edition != live.edition or intent.stamp != retrieval.stamp:
        raise Problem('POLICY_VERSION_CHANGED', status=409)
    requirements = ReaderRequest.read(intent.facts)
    verify_need(requirements)
    evaluated = evaluate(retrieval.hits, requirements, frame, live.states, intent, catalog)
    evaluated = tuple(evaluated)
    expected = [hit.row['key'] for hit in retrieval.hits]
    seen = [entry.hit.row['key'] for entry in evaluated]
    if len(seen) != len(set(seen)):
        raise RuntimeError('business decisions must account for each candidate exactly once')
    missing = set(expected) - set(seen)
    if missing:
        raise RuntimeError('one or more candidates lack a response record')
    for entry in evaluated:
        if entry.hit.row['key'] not in expected and not entry.details.get('plan_resolved'):
            raise RuntimeError('policy emitted a candidate outside retrieval and plan catalog')
    for entry in evaluated:
        if entry.hit.edition != retrieval.edition or not isfinite(entry.value):
            raise RuntimeError('decision issued with inconsistent search evidence')
    allowed = tuple(replace(entry,details={**entry.details,**renewal_allocation(entry.hit,requirements,frame)})
                    for entry in evaluated if entry.eligible)
    withheld = tuple(entry for entry in evaluated if not entry.eligible)
    return ServiceResult(retrieval.edition, live.sequence, allowed, withheld, renewal_disposition(requirements,allowed,withheld))
