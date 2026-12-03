"""同一计划的分配失配裁决。

续借通知入口的分派不能只看本次查询召回的那几条模板：稀有词可能只命中
同一计划（``campaign`` + 年龄段）下的部分模板，但失配判断必须覆盖生效目录
里该计划的全部曝光。本模块把线上曝光按回执去重后汇总，做两件抗波动处理：

1. 时效加权：曝光距今越久权重越低，近期持续偏流不会被历史样本稀释，也
   不会让一条很旧的偏流把冷启动期的辅助通道误停；
2. 小样本平滑：把加权计数向计划份额做 Dirichlet 收缩（先验强度取计划的
   ``min_events``），几条样本的随机波动不足以打开 SRM 断路器。

同一回执的重试上报（无论是否复用事件键）在折叠层与本层都只保留最早的
一条曝光时间，不新增样本、不刷新曝光时刻。确认偏流后，裁决统一回到
``standard`` 标准入口。
"""

from dataclasses import dataclass, field
import math

ARM_STANDARD = 'standard'
ARM_ASSIST = 'assist'
ARMS = (ARM_STANDARD, ARM_ASSIST)

GATE_ASSIGNED = 'RENEWAL_ASSIGNED'
GATE_BREAKER = 'SRM_BREAKER_OPEN'

STATE_NO_SAMPLES = 'no_samples'
STATE_WARMING = 'evidence_warming'
STATE_SMOOTHED = 'smoothed_within_tolerance'
STATE_CONFIRMED = 'confirmed_bias'


@dataclass(frozen=True)
class PlanSample:
    """一条去重后的计划曝光样本；``at`` 永远是该回执最早的上报时刻。"""

    receipt: str
    arm: str
    at: int
    age: int
    weight: float


@dataclass(frozen=True)
class PlanSpec:
    campaign: str
    segment: str
    planned: dict[str, float]
    basis_points: dict[str, int]
    horizon: int
    min_events: int
    threshold: float
    rows: tuple[dict, ...]
    split_valid: bool
    scope: str


@dataclass(frozen=True)
class PlanVerdict:
    samples: tuple[PlanSample, ...] = ()
    raw_counts: dict[str, int] = field(default_factory=dict)
    weighted_counts: dict[str, float] = field(default_factory=dict)
    smoothed_counts: dict[str, float] = field(default_factory=dict)
    raw_chi_square: float | None = None
    chi_square: float = 0.0
    effective_samples: float = 0.0
    required_events: int = 0
    confirmed: bool = False
    state: str = STATE_NO_SAMPLES
    oldest_at: int | None = None
    newest_at: int | None = None


def recency_weight(age, horizon):
    """指数时效权重：半衰期为观察窗口的一半，窗口外（含右端点）权重为 0。"""
    if horizon <= 0 or age < 0 or age >= horizon:
        return 0.0
    return math.exp(-math.log(2.0) * age / (horizon / 2.0))


def plan_scope_rows(catalog_rows, campaign, branch):
    """生效目录中属于同一计划、同一年龄段口径的全部在版记录。

    年龄段沿用业务裁决的口径：``all`` 对所有读者生效，否则要求与读者
    ``branch`` 一致。返回按 ``key`` 排序的元组，保证裁决确定。
    """
    scoped = []
    for row in catalog_rows:
        attributes = row.get('fields') or {}
        if attributes.get('campaign') != campaign:
            continue
        band = attributes.get('age_band')
        if band in ('all', branch):
            scoped.append(row)
    return tuple(sorted(scoped, key=lambda row: row['key']))


def canonical_row(rows, arm):
    """同一计划同一臂存在多条模板时，取修订号最高、键名最小的一条。"""
    candidates = [row for row in rows if (row.get('fields') or {}).get('arm') == arm]
    if not candidates:
        return None
    return sorted(candidates, key=lambda row: (-int(row.get('revision', 0)), row['key']))[0]


def resolve_spec(arms, notice, catalog):
    """从召回臂与生效目录构造计划口径；无法凑齐标准/辅助两臂时返回 None。

    ``catalog`` 为 None 时退化为仅使用本次召回的候选（直接调用裁决的
    单元路径），保持旧行为的数据范围。
    """
    if not arms:
        return None
    policy_hit = arms.get(ARM_ASSIST) or arms.get(ARM_STANDARD) or next(iter(arms.values()))
    policy_fields = policy_hit.row['fields']
    campaign = policy_fields['campaign']
    branch = notice.branch

    if catalog is None:
        scope_rows = tuple(hit.row for hit in arms.values())
        scope = 'recalled'
    else:
        scope_rows = plan_scope_rows(tuple(catalog.rows.values()), campaign, branch)
        scope = 'catalog'

    standard_row = canonical_row(scope_rows, ARM_STANDARD)
    assist_row = canonical_row(scope_rows, ARM_ASSIST)
    if standard_row is None or assist_row is None:
        return None

    basis_points = {
        ARM_STANDARD: int(standard_row['fields']['basis_points']),
        ARM_ASSIST: int(assist_row['fields']['basis_points']),
    }
    planned = {arm: basis_points[arm] / 10_000.0 for arm in ARMS}
    split_valid = (
        abs(sum(planned.values()) - 1.0) <= 1e-8
        and all(0.0 < share < 1.0 for share in planned.values())
    )
    return PlanSpec(
        campaign=campaign,
        segment=branch,
        planned=planned,
        basis_points=basis_points,
        horizon=int(policy_fields['horizon']),
        min_events=int(policy_fields['min_events']),
        threshold=float(policy_fields['srm_threshold']),
        rows=scope_rows,
        split_valid=split_valid,
        scope=scope,
    )


def collect_samples(rows, states, at, horizon):
    """汇总计划内全部模板的曝光，并按回执去重。

    同一回执可能因重试被写到多个事件行或挂在同计划的不同模板下；这里
    只保留最早的 ``at`` 对应样本，因此重试既不增加样本数，也不会把曝光
    时间刷新成重试时刻。
    """
    retained = {}
    for row in rows:
        signal = states.get(row['key']) if states is not None else None
        if signal is None:
            continue
        for item in getattr(signal, 'exposure', ()):  # folded Signal.exposure
            receipt = item['receipt']
            seen_at = int(item['at'])
            age = at - seen_at
            if age < 0 or age >= horizon:
                continue
            sample = PlanSample(
                receipt=receipt,
                arm=item['arm'],
                at=seen_at,
                age=age,
                weight=recency_weight(age, horizon),
            )
            previous = retained.get(receipt)
            if previous is None or sample.at < previous.at:
                retained[receipt] = sample
    return tuple(sorted(retained.values(), key=lambda sample: (sample.at, sample.receipt)))


def pearson_mismatch(counts, planned):
    """原始计数相对计划份额的 Pearson 卡方；无样本或份额非法时为 None。"""
    total = sum(counts.values())
    if total == 0 or any(share <= 0 for share in planned.values()):
        return None
    return sum((counts[arm] - total * share) ** 2 / (total * share)
               for arm, share in planned.items())


def assess_plan(spec, states, at):
    """计算时效加权 + 小样本平滑后的计划失配裁决。"""
    samples = collect_samples(spec.rows, states, at, spec.horizon)
    counts = {arm: 0 for arm in ARMS}
    weighted = {arm: 0.0 for arm in ARMS}
    for sample in samples:
        if sample.arm in counts:
            counts[sample.arm] += 1
            weighted[sample.arm] += sample.weight

    raw_chi = pearson_mismatch(counts, spec.planned)

    # Dirichlet 收缩：先验总强度取计划要求的最小样本数，先验分布即计划
    # 份额。样本极少时统计量被拉向“无失配”，避免几条波动触发降级。
    prior_strength = float(max(1, spec.min_events))
    smoothed = {
        arm: weighted[arm] + prior_strength * spec.planned[arm]
        for arm in ARMS
    }
    smoothed_total = sum(smoothed.values())
    chi = 0.0
    if smoothed_total > 0:
        for arm in ARMS:
            expected = smoothed_total * spec.planned[arm]
            if expected > 0:
                chi += (smoothed[arm] - expected) ** 2 / expected
    chi = round(chi, 9)

    required = spec.min_events
    enough = len(samples) >= required
    strong = chi >= spec.threshold
    if not samples:
        state = STATE_NO_SAMPLES
    elif not enough:
        state = STATE_WARMING
    elif not strong:
        state = STATE_SMOOTHED
    else:
        state = STATE_CONFIRMED

    return PlanVerdict(
        samples=samples,
        raw_counts=counts,
        weighted_counts={arm: round(value, 6) for arm, value in weighted.items()},
        smoothed_counts={arm: round(value, 6) for arm, value in smoothed.items()},
        raw_chi_square=None if raw_chi is None else round(raw_chi, 6),
        chi_square=chi,
        effective_samples=round(sum(weighted.values()), 6),
        required_events=required,
        confirmed=spec.split_valid and enough and strong,
        state=state,
        oldest_at=min((sample.at for sample in samples), default=None),
        newest_at=max((sample.at for sample in samples), default=None),
    )


def visible_standard_row(spec, actor, at, states):
    """在生效目录中找一条当前对读者可见的标准臂模板（断路器回退入口）。"""
    from ..notice_candidates.contracts import visible_listing

    for row in sorted(spec.rows, key=lambda item: (-int(item.get('revision', 0)), item['key'])):
        if (row.get('fields') or {}).get('arm') != ARM_STANDARD:
            continue
        signal = states.get(row['key']) if states is not None else None
        if visible_listing(row, actor, at, signal):
            return row
    return None


def verdict_details(spec, verdict, *, partial_recall, plan_resolved):
    """把裁决数值展平进 Decision.details，供回执与运营报告对账。"""
    return {
        'exposure_count': len(verdict.samples),
        'sample_ratio_chi_square': verdict.chi_square,
        'raw_sample_ratio_chi_square': verdict.raw_chi_square,
        'mismatch_state': verdict.state,
        'plan_campaign': spec.campaign,
        'plan_segment': spec.segment,
        'plan_scope': spec.scope,
        'plan_sample_receipts': len(verdict.samples),
        'evidence_required': verdict.required_events,
        'effective_exposures': verdict.effective_samples,
        'recency_weighted_counts': dict(verdict.weighted_counts),
        'smoothed_counts': dict(verdict.smoothed_counts),
        'recency_half_life_seconds': spec.horizon / 2.0,
        'sample_at_range': [verdict.oldest_at, verdict.newest_at],
        'partial_recall': partial_recall,
        'plan_resolved': plan_resolved,
    }
