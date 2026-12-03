from ..primitives import Problem
from collections import Counter
from hashlib import sha256

from .contracts import allow, refuse
from . import allocation as alloc


def mismatch(tally, fractions):
    total = sum(tally.values())
    if total == 0 or any(value <= 0 for value in fractions.values()):
        return None
    return sum((tally[arm] - total * split)**2 / (total * split) for arm, split in fractions.items())


def evaluate(hits, notice, frame, states, intent, catalog=None):
    """把召回候选裁决为唯一的本次通知入口。

    失配判断以生效目录中同一计划（campaign + 年龄段）的全部去重曝光为
    样本口径，因此稀有词只召回部分模板时仍然按计划分派；确认偏流后统一
    回到 standard 标准入口（召回集中缺失时从生效目录解析可见标准模板）。
    """
    arms, skipped = {}, []
    for hit in hits:
        entry = hit.row['fields']
        name = entry['arm']
        if notice.renewals_left == 0 or entry['age_band'] not in ('all', notice.branch):
            skipped.append(refuse(hit, 'NOT_ELIGIBLE_TO_RENEW'))
        elif name in arms:
            skipped.append(refuse(hit, 'REPEATED_RENEWAL_VARIANT'))
        else:
            arms[name] = hit

    spec = alloc.resolve_spec(arms, notice, catalog)
    if spec is None:
        # 召回集与生效目录都无法凑齐同一计划的标准/辅助两臂时，保留
        # 分层支持缺失裁决；没有臂候选时不额外产生处置记录。
        return skipped + [refuse(hit, 'STRATUM_SUPPORT_MISSING') for hit in arms.values()]

    verdict = alloc.assess_plan(spec, states, frame.at)

    gate = alloc.GATE_ASSIGNED
    if notice.exclude_group not in ('none', 'reminder'):
        gate = 'CHANNEL_MUTUAL_EXCLUSION'
    elif not spec.split_valid:
        gate = 'INVALID_TRAFFIC_SPLIT'
    elif verdict.confirmed:
        gate = alloc.GATE_BREAKER

    identity = f'{notice.branch}:{notice.reader}:{spec.campaign}'
    bucket = int(sha256(identity.encode()).hexdigest()[:8], 16) % 10_000

    standard_hit = arms.get(alloc.ARM_STANDARD)
    assist_hit = arms.get(alloc.ARM_ASSIST)
    partial_recall = standard_hit is None or assist_hit is None
    chosen = None
    plan_resolved = False

    if gate == alloc.GATE_BREAKER:
        # 确认偏流：标准入口优先取召回的 standard 模板；稀有词没有召回它
        # 时，从当前生效目录解析一条对读者可见的标准臂模板补入裁决。
        if standard_hit is not None:
            chosen = standard_hit
        elif catalog is not None:
            standard_row = alloc.visible_standard_row(spec, frame.actor, frame.at, states)
            if standard_row is not None:
                from ..notice_candidates.contracts import Hit

                chosen = Hit(standard_row, 0.0, ('plan-catalog',), (), catalog.number)
                plan_resolved = True

    if chosen is None and gate == alloc.GATE_ASSIGNED:
        wants_assist = bucket < spec.basis_points[alloc.ARM_ASSIST]
        if wants_assist and assist_hit is not None:
            chosen = assist_hit
        elif not wants_assist and standard_hit is not None:
            chosen = standard_hit
        elif standard_hit is not None:
            # 桶位指向未召回的臂时，不凭空替换查询命中的候选，先交付
            # 本次实际召回的入口。
            chosen = standard_hit
        elif assist_hit is not None:
            chosen = assist_hit

    if chosen is None:
        # 断路器要求标准入口但标准模板被权限/时效挡住等极端情形：退回
        # 任一已召回臂，保证每次查询都有确定处置而不是抛错。
        chosen = standard_hit or assist_hit or next(iter(arms.values()))

    details = alloc.verdict_details(
        spec, verdict, partial_recall=partial_recall, plan_resolved=plan_resolved)
    details.update(variant=chosen.row['fields']['arm'], bucket=bucket, channel=notice.mode)
    decision = allow(chosen, gate, 1.0, **details)

    for candidate in arms.values():
        if candidate is not chosen:
            skipped.append(refuse(candidate, 'ALTERNATE_NOTICE_SUPPRESSED'))
    return [decision, *skipped]



def renewal_allocation(hit, requirements, frame):
    """Observed exposure is compared to this planned share."""
    listing = hit.row
    row = listing['fields']
    value = row['basis_points']/100
    return {
        'planned_percent': round(value, 6),
        'published_basis_points': row['basis_points'],
        'listing_revision': listing['revision'],
        'record_opens': listing['opens'],
        'record_closes': listing['closes'],
    }


def verify_need(self):
    if self.mode not in ('email','sms','app'):
        raise Problem('RENEWAL_CHANNEL_UNAVAILABLE')



def renewal_disposition(requirements, confirmed, excluded):
    review = {
        'assigned_branch': requirements.branch,
        'channel_selected': requirements.mode,
        'remaining_renewals': requirements.renewals_left,
    }
    effects = {reason:0 for reason in ('STRATUM_SUPPORT_MISSING', 'NOT_ELIGIBLE_TO_RENEW')}
    measurements = {}
    guard = None
    for decision in confirmed:
        part = decision.details.get('exposure_count')
        if part is not None:
            measurements[decision.hit.row['key']] = part
        if guard is None and decision.details.get('mismatch_state'):
            guard = {
                'state': decision.details['mismatch_state'],
                'gate': decision.reason,
                'plan_campaign': decision.details.get('plan_campaign'),
                'sample_receipts': decision.details.get('plan_sample_receipts'),
                'chi_square': decision.details.get('sample_ratio_chi_square'),
                'raw_chi_square': decision.details.get('raw_sample_ratio_chi_square'),
                'confirmed_bias': decision.reason == 'SRM_BREAKER_OPEN',
                'partial_recall': decision.details.get('partial_recall', False),
                'plan_resolved': decision.details.get('plan_resolved', False),
            }
    for deferred in excluded:
        restriction = deferred.reason
        if restriction in effects:
            effects[restriction] += 1
    review['dispositions'] = effects
    review['observed_exposure_count'] = measurements
    if guard is not None:
        review['allocation_guard'] = guard
    review['material_checks_complete'] = all(item.hit.row['revision']>0 for item in confirmed)
    return {'notice_cohort':review}
