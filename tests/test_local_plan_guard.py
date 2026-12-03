"""计划级失配保护的新增边界。

对应需求：冷启动少量偏曝光不得误停辅助通道；失配判断考虑曝光年龄并平滑
小样本波动；近期持续偏流要能及时确认；同一回执重试不新增样本、不刷新
曝光时间；稀有词只召回部分模板时仍按生效目录中同一计划的曝光分派，
确认偏流后给出标准入口。
"""

from types import SimpleNamespace

from renewalerts.exposure_monitor.fold import fold
from renewalerts.reader_strata.allocation import (
    assess_plan,
    collect_samples,
    recency_weight,
    resolve_spec,
)
from renewalerts.reminder_launches.service import head
from tests import Workspace


class TestPlanAllocation(Workspace):
    def exposure(self, event, target, receipt, arm, at, revision=1):
        return self.desk.update({
            'event': event, 'target': target, 'revision': revision,
            'kind': 'exposure', 'at': at,
            'data': {'arm': arm, 'propensity': 0.1, 'receipt': receipt},
        })

    def query(self, query, request, at=None, facts=None):
        message = {
            'at': self.at if at is None else at,
            'request': request, 'query': query,
            'facts': facts or self.case['normal']['facts'], 'limit': 6,
        }
        return self.desk.lookup(message, self.reader)

    def test_cold_start_three_skewed_samples_keeps_auxiliary_channel(self):
        self.install_catalog()
        self.install_observations()
        result = self.query(self.case['normal']['query'], 'alloc-cold-start')
        self.assertEqual(result['rows'][0]['key'], 'desk-a')
        self.assertEqual(result['rows'][0]['reason'], 'RENEWAL_ASSIGNED')
        business = result['business_result']
        self.assertEqual(business['assignment'], 'assist')
        self.assertEqual(business['gate'], 'RENEWAL_ASSIGNED')
        self.assertEqual(business['guard_state'], 'evidence_warming')
        self.assertEqual(business['sample_receipts'], 3)
        self.assertEqual(result['filters'].get('ALTERNATE_NOTICE_SUPPRESSED'), 1)

    def test_four_extreme_recent_samples_confirm_bias_to_standard(self):
        self.install_catalog()
        self.install_observations()
        self.desk.update(self.case['after'][0])
        result = self.query(self.case['normal']['query'], 'alloc-confirmed', at=self.at + 90)
        served = result['rows'][0]
        self.assertEqual(served['key'], 'desk-b')
        self.assertEqual(served['reason'], 'SRM_BREAKER_OPEN')
        self.assertEqual(result['business_result']['assignment'], 'standard')
        self.assertEqual(served['details']['mismatch_state'], 'confirmed_bias')
        self.assertEqual(served['details']['exposure_count'], 4)
        # 原始卡方保留为对账数值，裁决使用平滑+时效后的统计量。
        self.assertEqual(served['details']['raw_sample_ratio_chi_square'], 36.0)
        self.assertGreaterEqual(served['details']['sample_ratio_chi_square'],
                                self.case['feed']['rows'][0]['fields']['srm_threshold'])

    def test_small_sample_fluctuation_is_smoothed_instead_of_degrading(self):
        self.install_catalog()
        # 计划份额是标准 10% / 辅助 90%；4 条样本里 2:2 的抖动在原始
        # 卡方下会越阈，但平滑收缩后不应确认偏流。
        self.exposure('wob-s1', 'desk-b', 'wob-receipt-s1', 'standard', self.at + 100)
        self.exposure('wob-s2', 'desk-b', 'wob-receipt-s2', 'standard', self.at + 110)
        self.exposure('wob-a1', 'desk-a', 'wob-receipt-a1', 'assist', self.at + 120)
        self.exposure('wob-a2', 'desk-a', 'wob-receipt-a2', 'assist', self.at + 130)
        result = self.query(self.case['normal']['query'], 'alloc-wobble', at=self.at + 200)
        served = result['rows'][0]
        self.assertEqual(served['key'], 'desk-a')
        self.assertEqual(served['reason'], 'RENEWAL_ASSIGNED')
        self.assertEqual(served['details']['mismatch_state'], 'smoothed_within_tolerance')
        self.assertLess(served['details']['sample_ratio_chi_square'], 3.84)

    def test_old_skew_is_decayed_so_auxiliary_channel_is_not_stopped(self):
        self.install_catalog()
        for index, moment in enumerate((-80000, -79999, -79998, -79997)):
            self.exposure(f'stale-{index}', 'desk-b', f'stale-receipt-{index}',
                          'standard', self.at + moment)
        result = self.query(self.case['normal']['query'], 'alloc-stale')
        served = result['rows'][0]
        self.assertEqual(served['key'], 'desk-a')
        self.assertEqual(served['reason'], 'RENEWAL_ASSIGNED')
        self.assertEqual(served['details']['mismatch_state'], 'smoothed_within_tolerance')
        self.assertLess(served['details']['sample_ratio_chi_square'], 3.84)
        self.assertLess(served['details']['effective_exposures'], 2.0)

    def test_recent_sustained_bias_is_confirmed_without_waiting_for_large_sample(self):
        self.install_catalog()
        for index in range(6):
            self.exposure(f'sustain-{index}', 'desk-b', f'sustain-receipt-{index}',
                          'standard', self.at - 60 + index * 10)
        result = self.query(self.case['normal']['query'], 'alloc-sustained')
        served = result['rows'][0]
        self.assertEqual(served['key'], 'desk-b')
        self.assertEqual(served['reason'], 'SRM_BREAKER_OPEN')
        self.assertEqual(served['details']['mismatch_state'], 'confirmed_bias')
        self.assertEqual(served['details']['exposure_count'], 6)

    def test_retry_same_receipt_adds_no_sample_and_keeps_original_time(self):
        self.install_catalog()
        event = {
            'event': 'receipt-retry-1', 'target': 'desk-b', 'revision': 1,
            'kind': 'exposure', 'at': self.at - 100,
            'data': {'arm': 'standard', 'propensity': 0.1, 'receipt': 'same-receipt'},
        }
        self.assertFalse(self.desk.update(event)['replayed'])
        self.assertTrue(self.desk.update(event)['replayed'])
        # 换事件键、晚 1000 秒的同一回执重试：允许落事件行，但样本口径去重。
        copied = {**event, 'event': 'receipt-retry-copy', 'at': self.at + 900}
        self.assertFalse(self.desk.update(copied)['replayed'])

        with self.desk.store.transaction() as tx:
            edition = head(tx)
            view = fold(tx, edition, self.at + 1000, self.at + 1000)
            folded = view.states['desk-b'].exposure
            self.assertEqual(len(folded), 1)
            self.assertEqual(folded[0]['receipt'], 'same-receipt')
            self.assertEqual(folded[0]['at'], self.at - 100)
            event_rows = tx.execute(
                "SELECT COUNT(*) AS n FROM service_events WHERE target='desk-b' "
                "AND event_type='exposure'").fetchone()['n']
            self.assertEqual(event_rows, 2)

        result = self.query(self.case['normal']['query'], 'alloc-retry', at=self.at + 1000)
        details = result['rows'][0]['details']
        self.assertEqual(details['exposure_count'], 1)
        self.assertEqual(details['sample_at_range'], [self.at - 100, self.at - 100])

    def test_rare_word_partial_recall_still_dispatches_by_plan_exposures(self):
        self.install_catalog()
        self.install_observations()
        self.desk.update(self.case['after'][0])

        # 稀有词「额度」只命中 assist 模板 desk-a；计划曝光却全部偏在
        # standard，确认偏流后必须从生效目录补出标准入口 desk-b。
        assist_only = self.query('额度', 'rare-assist-confirmed', at=self.at + 90)
        self.assertEqual(assist_only['metrics']['considered'], 2)
        served = assist_only['rows'][0]
        self.assertEqual(served['key'], 'desk-b')
        self.assertEqual(served['reason'], 'SRM_BREAKER_OPEN')
        self.assertTrue(served['details']['plan_resolved'])
        self.assertEqual(served['sources'], ['plan-catalog'])
        self.assertEqual(assist_only['filters'].get('ALTERNATE_NOTICE_SUPPRESSED'), 1)
        self.assertEqual(assist_only['business_result']['assignment'], 'standard')

        # 稀有词「延长天数」只命中 standard 模板 desk-b：直接给出标准入口。
        standard_only = self.query('延长天数', 'rare-standard-confirmed', at=self.at + 90)
        self.assertEqual(standard_only['metrics']['considered'], 1)
        served = standard_only['rows'][0]
        self.assertEqual(served['key'], 'desk-b')
        self.assertEqual(served['reason'], 'SRM_BREAKER_OPEN')
        self.assertFalse(served['details']['plan_resolved'])
        self.assertIn('lexical', served['sources'])

    def test_rare_word_partial_recall_without_confirmed_bias_serves_recalled_entry(self):
        self.install_catalog()
        self.install_observations()  # 仅 3 条，冷启动证据不足
        assist_only = self.query('额度', 'rare-assist-cold', at=self.at)
        self.assertEqual(assist_only['rows'][0]['key'], 'desk-a')
        self.assertEqual(assist_only['rows'][0]['reason'], 'RENEWAL_ASSIGNED')
        self.assertTrue(assist_only['rows'][0]['details']['partial_recall'])

        standard_only = self.query('延长天数', 'rare-standard-cold', at=self.at)
        self.assertEqual(standard_only['rows'][0]['key'], 'desk-b')
        self.assertEqual(standard_only['rows'][0]['reason'], 'RENEWAL_ASSIGNED')
        self.assertTrue(standard_only['rows'][0]['details']['partial_recall'])

    def test_plan_aggregation_uses_every_same_plan_catalog_template(self):
        # 样本挂在未被本次召回的同计划模板（work-notice，standard 臂）上，
        # 计划口径汇总仍必须把它计入；时效权重边界也保持半开口径。
        self.install_catalog()
        self.exposure('plan-sibling-1', 'work-notice', 'plan-receipt-1',
                      'standard', self.at - 10)
        with self.desk.store.transaction() as tx:
            edition = head(tx)
            view = fold(tx, edition, self.at, self.at)
        arms = {
            'standard': SimpleNamespace(row=edition.rows['desk-b']),
            'assist': SimpleNamespace(row=edition.rows['desk-a']),
        }
        notice = SimpleNamespace(branch='junior')
        spec = resolve_spec(arms, notice, edition)
        self.assertEqual(spec.scope, 'catalog')
        self.assertIn('work-notice', {row['key'] for row in spec.rows})
        samples = collect_samples(spec.rows, view.states, self.at, spec.horizon)
        receipts = {sample.receipt: sample.arm for sample in samples}
        self.assertEqual(receipts['plan-receipt-1'], 'standard')
        verdict = assess_plan(spec, view.states, self.at)
        self.assertEqual(verdict.raw_counts['standard'], 1)
        self.assertAlmostEqual(recency_weight(0, spec.horizon), 1.0)
        self.assertEqual(recency_weight(spec.horizon, spec.horizon), 0.0)
        self.assertEqual(recency_weight(-1, spec.horizon), 0.0)
