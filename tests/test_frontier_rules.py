"""新一轮业务边界回归：邻区回执借用、续约期分桶稳定、业务域分域熔断、跨域组织占用。

These tests lock the behaviour described by the frontier work order:
1. sparse districts may borrow neighbour receipt *counts* for the observation floor,
   while congestion (failure rate / elapsed pressure) stays local;
2. rotating the circuit epoch starts a new round but keeps an organisation's bucket
   inside its current renewal period;
3. a failing business domain opens its pilot circuit while a healthy domain keeps routing;
4. a concurrent activity occupying the same organisation in another domain blocks the
   pilot too, and the allocator bucket value is retained.
"""

import json
import tempfile
from pathlib import Path
from unittest import TestCase

from shoreadopt.desk import IntakeDesk
from shoreadopt.schema import FilingChannel, RenewalInquiry, RenewalReview
from shoreadopt.intake_allocator import service as alloc_service
from shoreadopt.intake_allocator import decisions as alloc_engine
from shoreadopt.campaign_occupancy import service as occupancy_service
from shoreadopt.review_saturation import service as saturation_service

DATA = json.loads((Path(__file__).resolve().parents[1] / 'sample_data' / 'riparian_intake_channels.json').read_text(encoding='utf-8'))
CLOCK = DATA['demand']['at']
BASE_FACTS = ('agreement', 'renew_at', 'campaigns')
ALLOC_ROWS = DATA['seed']['operations']['intake_allocator']
OCCUPANCY_ROWS = DATA['seed']['operations']['campaign_occupancy']
SATURATION_ROWS = DATA['seed']['operations']['review_saturation']


def incoming(scope='desk', location=None, at=CLOCK, **renewal_facts):
    facts = {name: value for name, value in DATA['demand']['facts'].items() if name in BASE_FACTS}
    facts.update(renewal_facts)
    request = DATA['demand'] | {'at': at, 'scope': scope, 'facts': facts}
    if location is not None:
        request['location'] = location
    return RenewalReview(RenewalInquiry.parse(request))


def pilot_trace(frame, bucket=5378, epoch='renewal-v3', period=None):
    frame.intake_options['option'] = FilingChannel(
        'option', 'pilot-form', 'north',
        {'arm': 'pilot', 'organization': 'river-patrol', 'available_forms': 4})
    trace = {'name': 'river-steward', 'arm': 'pilot', 'variant': 'pilot',
             'control': 'desk', 'epoch': epoch, 'bucket': bucket}
    if period is not None:
        trace['period'] = period
    frame.intake_trace['experiment'] = trace
    return frame


def saturation_frame(location='focus-a', scope='desk', bucket=5378):
    return pilot_trace(incoming(scope=scope, location=location), bucket=bucket)


class TestRenewalPeriodBucketStability(TestCase):
    def test_epoch_rotation_keeps_bucket_for_same_renewal_period(self):
        first = incoming()
        alloc_service.evaluate(first, ALLOC_ROWS)
        second = incoming()
        alloc_service.evaluate(second, [dict(ALLOC_ROWS[0], epoch='circuit-round-4')])
        self.assertEqual(first.intake_trace['experiment']['bucket'],
                         second.intake_trace['experiment']['bucket'])
        self.assertEqual(first.intake_trace['experiment']['arm'],
                         second.intake_trace['experiment']['arm'])
        self.assertEqual(second.intake_trace['experiment']['epoch'], 'circuit-round-4')

    def test_explicit_period_anchors_bucket_across_rounds(self):
        rows = [dict(ALLOC_ROWS[0], epoch='round-1', period='renewal-2026-cycle')]
        first = incoming()
        alloc_service.evaluate(first, rows)
        second = incoming()
        alloc_service.evaluate(second, [dict(rows[0], epoch='round-2')])
        self.assertEqual(first.intake_trace['experiment']['bucket'],
                         second.intake_trace['experiment']['bucket'])
        self.assertEqual(second.intake_trace['experiment']['period'], 'renewal-2026-cycle')

    def test_period_coordinate_is_independent_of_epoch(self):
        review = incoming()
        demand = review.demand
        values = {'period': 'cycle-x'}
        self.assertEqual(alloc_engine.renewal_period(demand, values), 'cycle-x')
        fallback = alloc_engine.renewal_period(demand, {})
        self.assertEqual(fallback, f'renew-at:{DATA["demand"]["facts"]["renew_at"]}')
        # The partition still respects the defined 0..9999 boundary.
        self.assertIn(alloc_engine.panel_partition(('salt', 'cycle-x', 'desk', 'org')), range(10000))


class TestCrossDomainOrganizationOccupancy(TestCase):
    def test_cross_domain_reserved_organization_blocks_and_keeps_bucket(self):
        frame = pilot_trace(incoming(), bucket=4242)
        lease = dict(OCCUPANCY_ROWS[0], lane='east-domain', reserved=['river-patrol'])
        occupancy_service.evaluate(frame, [lease])
        experiment = frame.intake_trace['experiment']
        self.assertEqual(experiment['arm'], 'desk')
        self.assertEqual(experiment['reason'], 'conflicting_campaign')
        self.assertEqual(experiment['bucket'], 4242)  # 原分桶值保留
        self.assertEqual(frame.renewal_blocks['conflicting_campaign'], 1)
        self.assertEqual(frame.renewal_blocks['cross_domain_occupancy'], 1)
        self.assertEqual(frame.intake_trace['blocked_namespaces'], [OCCUPANCY_ROWS[0]['namespace']])
        hit = frame.intake_trace['cross_domain_occupancy'][0]
        self.assertEqual(hit['lane'], 'east-domain')
        self.assertEqual(hit['namespace'], OCCUPANCY_ROWS[0]['namespace'])

    def test_cross_domain_campaign_tag_blocks_same_organization(self):
        frame = pilot_trace(incoming(campaigns=['east-campaign-ns']), bucket=909)
        lease = dict(OCCUPANCY_ROWS[0], lane='east-domain', namespace='east-campaign-ns',
                     flag='east-flag', reserved=[])
        occupancy_service.evaluate(frame, [lease])
        experiment = frame.intake_trace['experiment']
        self.assertEqual(experiment['arm'], 'desk')
        self.assertEqual(experiment['bucket'], 909)
        self.assertEqual(frame.renewal_blocks['conflicting_campaign'], 1)

    def test_unrelated_cross_domain_lease_coexists(self):
        frame = pilot_trace(incoming(), bucket=77)
        lease = dict(OCCUPANCY_ROWS[0], lane='east-domain', reserved=['other-organization'])
        occupancy_service.evaluate(frame, [lease])
        self.assertEqual(frame.intake_trace['experiment']['arm'], 'pilot')
        self.assertNotIn('cross_domain_occupancy', frame.intake_trace)
        self.assertEqual(frame.renewal_blocks.get('conflicting_campaign', 0), 0)

    def test_expired_cross_domain_lease_does_not_block(self):
        frame = pilot_trace(incoming(at=CLOCK), bucket=88)
        lease = dict(OCCUPANCY_ROWS[0], lane='east-domain', reserved=['river-patrol'], ends=CLOCK - 10)
        occupancy_service.evaluate(frame, [lease])
        self.assertEqual(frame.intake_trace['experiment']['arm'], 'pilot')
        self.assertEqual(frame.intake_trace['experiment']['bucket'], 88)


class TestNeighborReceiptBorrowing(TestCase):
    def cap(self, **overrides):
        return dict(SATURATION_ROWS[0], minimum=5, neighbors=['focus-b'], **overrides)

    def test_borrowed_counts_meet_floor_but_neighbor_congestion_is_excluded(self):
        frame = saturation_frame(location='focus-a')
        frame.feedback[('river-steward', 'pilot', 'renewal-v3', 'desk', 'focus-a')] = {
            'measured': 1, 'faults': 0, 'elapsed': 100}
        frame.feedback[('river-steward', 'pilot', 'renewal-v3', 'desk', 'focus-b')] = {
            'measured': 10, 'faults': 8, 'elapsed': 9000}
        saturation_service.evaluate(frame, [self.cap()])
        experiment = frame.intake_trace['experiment']
        self.assertEqual(experiment['arm'], 'pilot')
        self.assertEqual(experiment['health'], 'healthy')
        evidence = frame.intake_trace['review_evidence']
        self.assertEqual(evidence['local_measured'], 1)
        self.assertEqual(evidence['borrowed_measured'], 10)
        self.assertEqual(evidence['evidence_measured'], 11)
        # The neighbour's heavy failure record is visible as evidence but never fed
        # into the local degradation test.
        self.assertEqual(evidence['neighbors'][0]['faults'], 8)
        self.assertNotIn('review_circuit_open', frame.renewal_blocks)
        self.assertIn('option', frame.intake_options)

    def test_local_congestion_trips_even_with_healthy_borrowed_neighbors(self):
        frame = saturation_frame(location='focus-a')
        frame.feedback[('river-steward', 'pilot', 'renewal-v3', 'desk', 'focus-a')] = {
            'measured': 2, 'faults': 2, 'elapsed': 3000}
        frame.feedback[('river-steward', 'pilot', 'renewal-v3', 'desk', 'focus-b')] = {
            'measured': 10, 'faults': 0, 'elapsed': 100}
        saturation_service.evaluate(frame, [self.cap()])
        self.assertEqual(frame.intake_trace['experiment']['arm'], 'desk')
        self.assertEqual(frame.renewal_blocks['review_circuit_open'], 1)
        self.assertNotIn('option', frame.intake_options)

    def test_borrowed_counts_alone_without_local_window_do_not_trip(self):
        frame = saturation_frame(location='focus-a')
        frame.feedback[('river-steward', 'pilot', 'renewal-v3', 'desk', 'focus-b')] = {
            'measured': 10, 'faults': 10, 'elapsed': 9000}
        saturation_service.evaluate(frame, [self.cap()])
        self.assertEqual(frame.intake_trace['experiment']['arm'], 'pilot')
        self.assertEqual(frame.intake_trace['experiment']['health'], 'insufficient_evidence')
        self.assertNotIn('review_circuit_open', frame.renewal_blocks)

    def test_neighbor_alias_is_normalized_and_round_trips(self):
        stored, denied = saturation_service.apply_patch(
            [], [dict(SATURATION_ROWS[0], neighbor_locations=['focus-b'])], 1)
        self.assertEqual(denied, [])
        self.assertEqual(stored[0]['neighbors'], ['focus-b'])


class TestBusinessDomainCircuitIsolation(TestCase):
    def test_failing_domain_opens_but_healthy_domain_keeps_routing(self):
        bad = pilot_trace(incoming(scope='north-domain'))
        bad.feedback[('river-steward', 'pilot', 'renewal-v3', 'north-domain')] = {
            'measured': 4, 'faults': 4, 'elapsed': 3000}
        saturation_service.evaluate(bad, [dict(SATURATION_ROWS[0], lane='north-domain', minimum=1)])
        self.assertEqual(bad.intake_trace['experiment']['arm'], 'desk')
        self.assertEqual(bad.renewal_blocks['review_circuit_open'], 1)
        self.assertTrue(bad.intake_trace['domain_circuits']['north-domain']['open'])

        good = pilot_trace(incoming(scope='south-domain'))
        good.feedback[('river-steward', 'pilot', 'renewal-v3', 'south-domain')] = {
            'measured': 4, 'faults': 0, 'elapsed': 200}
        saturation_service.evaluate(good, [dict(SATURATION_ROWS[0], lane='south-domain', minimum=1)])
        self.assertEqual(good.intake_trace['experiment']['arm'], 'pilot')
        self.assertIn('option', good.intake_options)
        self.assertFalse(good.intake_trace['domain_circuits']['south-domain']['open'])


class TestFrontierJournalLifecycle(TestCase):
    def test_district_borrow_domain_isolation_round_bucket_and_cross_occupancy(self):
        with tempfile.TemporaryDirectory(prefix='shore-frontier-') as directory:
            desk = IntakeDesk(Path(directory) / 'frontier.sqlite')
            self.assertEqual(desk.publish(DATA['seed'])['revision'], 1)
            demand = dict(DATA['demand'])

            def lookup(location=None, scope='desk', at=CLOCK):
                request = dict(demand, at=at, scope=scope)
                if location:
                    request['location'] = location
                return desk.lookup(request)

            def receipt(exposure, ok, elapsed=1400, at=20002):
                return desk.feedback({'actor': 'operator', 'event': 'review-receipt', 'success': ok,
                                      'elapsed_ms': elapsed, 'at': at, 'exposure': exposure})

            # One healthy local receipt in the sparse district focus-a.
            local = lookup(location='focus-a')
            self.assertEqual(local['context']['experiment']['arm'], 'pilot')
            receipt(local['request'], True, elapsed=120)
            # Six congested receipts in the neighbouring district focus-b.
            for _ in range(6):
                neighbour = lookup(location='focus-b')
                receipt(neighbour['request'], False, elapsed=1400)

            frontier_release = {
                'command': 'frontier-rules', 'expected': 1,
                'reason': '邻区借样本/分域熔断/续约期分桶/跨域占用',
                'operations': {
                    'review_saturation': [
                        dict(SATURATION_ROWS[0], minimum=5, neighbors=['focus-b']),
                        {'ref': 'sat-north', 'lane': 'north-domain', 'starts': 19100,
                         'minimum': 1, 'error_cap': 0.45, 'max_elapsed': 900},
                        {'ref': 'sat-south', 'lane': 'south-domain', 'starts': 19100,
                         'minimum': 1, 'error_cap': 0.45, 'max_elapsed': 900},
                    ],
                    'intake_allocator': [
                        ALLOC_ROWS[0],
                        {'ref': 'alloc-north', 'lane': 'north-domain', 'starts': 19100,
                         'experiment': 'river-north', 'salt': 'salt-n', 'epoch': 'round-1',
                         'period': 'renewal-2026-cycle', 'traffic': 10000,
                         'variant': 'pilot', 'control': 'desk'},
                        {'ref': 'alloc-south', 'lane': 'south-domain', 'starts': 19100,
                         'experiment': 'river-south', 'salt': 'salt-s', 'epoch': 'round-1',
                         'traffic': 10000, 'variant': 'pilot', 'control': 'desk'},
                    ],
                },
            }
            published = desk.publish(frontier_release)
            self.assertEqual(published['revision'], 2)
            self.assertEqual(published['rejected'], {})

            # Rule 1 end-to-end: borrowed counts clear the floor, local congestion is clean.
            recheck_a = lookup(location='focus-a', at=20010)
            self.assertEqual(recheck_a['context']['experiment']['arm'], 'pilot')
            self.assertEqual(recheck_a['context']['review_evidence']['borrowed_measured'], 6)
            desk_bucket = recheck_a['context']['experiment']['bucket']

            # Rule 3 end-to-end: dedicated experiments per business domain.
            for _ in range(4):
                north = lookup(scope='north-domain')
                receipt(north['request'], False, elapsed=3000)
            for _ in range(3):
                south = lookup(scope='south-domain')
                receipt(south['request'], True, elapsed=200)
            north_open = lookup(scope='north-domain', at=20010)
            south_healthy = lookup(scope='south-domain', at=20010)
            self.assertEqual(north_open['context']['experiment']['arm'], 'desk')
            self.assertEqual(north_open['reasons']['review_circuit_open'], 1)
            self.assertEqual(south_healthy['context']['experiment']['arm'], 'pilot')

            # Rule 2 end-to-end: new circuit round (epoch bump) keeps the renewal bucket;
            # the fresh epoch also ignores the previous round's failures.
            bucket_round_one = north_open['context']['experiment']['bucket']
            new_round = dict(frontier_release, command='north-new-round', expected=2)
            new_round['operations'] = {
                'intake_allocator': [
                    ALLOC_ROWS[0],
                    {'ref': 'alloc-north', 'lane': 'north-domain', 'starts': 19100,
                     'experiment': 'river-north', 'salt': 'salt-n', 'epoch': 'round-2',
                     'period': 'renewal-2026-cycle', 'traffic': 10000,
                     'variant': 'pilot', 'control': 'desk'},
                    {'ref': 'alloc-south', 'lane': 'south-domain', 'starts': 19100,
                     'experiment': 'river-south', 'salt': 'salt-s', 'epoch': 'round-1',
                     'traffic': 10000, 'variant': 'pilot', 'control': 'desk'},
                ]}
            bumped = desk.publish(new_round)
            self.assertEqual(bumped['revision'], 3)
            north_new_round = lookup(scope='north-domain', at=20011)
            self.assertEqual(north_new_round['context']['experiment']['bucket'], bucket_round_one)
            self.assertEqual(north_new_round['context']['experiment']['epoch'], 'round-2')
            self.assertEqual(north_new_round['context']['experiment']['arm'], 'pilot')

            # Rule 4 end-to-end: an east-domain lease reserving the same organisation
            # blocks the desk-scope pilot and the allocator bucket survives.
            occupancy_release = {
                'command': 'cross-domain-lease', 'expected': 3,
                'reason': '跨域并发活动占用同一组织',
                'operations': {'campaign_occupancy': [
                    {'ref': 'east-lease', 'lane': 'east-domain', 'starts': 19100,
                     'namespace': 'east-campaign-ns', 'reserved': ['river-patrol'],
                     'flag': 'east-flag'}]},
            }
            occupied = desk.publish(occupancy_release)
            self.assertEqual(occupied['revision'], 4)
            blocked = lookup(location='focus-a', at=20012)
            experiment = blocked['context']['experiment']
            self.assertEqual(experiment['arm'], 'desk')
            self.assertEqual(experiment['reason'], 'conflicting_campaign')
            self.assertEqual(experiment['bucket'], desk_bucket)
            self.assertEqual(blocked['reasons']['cross_domain_occupancy'], 1)
            self.assertTrue(blocked['context']['cross_domain_occupancy'])
            # Only the manual (desk-arm) channel is delivered.
            self.assertTrue(all(item['arm'] == 'desk' for item in blocked['result']))
