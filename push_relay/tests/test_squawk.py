"""Offline code-observation, shared handoff and history regressions."""
import json
import unittest
from unittest.mock import AsyncMock, patch

from push_relay.comatalarm import FlightProvider
from push_relay.history_sync import HistorySync
from push_relay.squawk import SPECIAL_CODES, merge, merge_flight, observe, sanitize
from push_relay.tests import test_comatalarm as fixtures
from push_relay.tests import test_history_sync as history_fixtures
from push_relay.tests import test_shared_monitoring as shared_fixtures
from push_relay.tests.test_landing_alert import NOW, sample
from push_relay.tests.test_live_identity import LiveOnlyHTTP, official_row


def state(code='7700', at=NOW, identifier='abcdef', **extra):
    return dict(fr24_id=identifier, code=code, observed_at=at, **extra)


class SquawkStateTests(unittest.TestCase):
    def test_strict_codes_and_bounded_wire_projection(self):
        for value in SPECIAL_CODES | {'0734', '0000'}:
            result = sanitize(state(value, secret='never retained'), 'abcdef', NOW)
            self.assertEqual(result['code'], value)
            self.assertNotIn('secret', result)
            self.assertLessEqual(len(result), 5)
        for value in ('770', '77000', ' 7700', '7700 ', '7790', '7A00', '', None, 7700, True, []):
            self.assertIsNone(sanitize(state(value), 'abcdef', NOW), value)

    def test_historical_state_is_not_rejected_just_because_it_is_old(self):
        old = state(at=NOW-86400)
        self.assertEqual(sanitize(old, 'abcdef', NOW)['observed_at'], NOW-86400)
        for at in (None, True, '2026-11-18', float('nan'), float('inf'), 10**400, NOW+11):
            self.assertIsNone(sanitize(state(at=at), 'abcdef', NOW))
        self.assertIsNone(sanitize(old, 'ABCDEF', NOW))
        self.assertIsNone(sanitize(state(identifier='TEMP_one'), 'TEMP_one', NOW))
        for damaged_id in ('42a83e5a\nx', 'ab\x00x', 'ab\x85x', 'ab\u200bx', 'ab\u2066x'):
            self.assertIsNone(sanitize(state(identifier=damaged_id), damaged_id, NOW))

    def test_new_normal_code_clears_active_code_without_erasing_history(self):
        first = sanitize(state(), 'abcdef')
        normal = merge(first, state('0734', NOW+30), 'abcdef')
        self.assertEqual(normal, state('0734', NOW+30, last_emergency_code='7700', last_emergency_at=NOW))
        self.assertEqual(merge(normal, first, 'abcdef'), normal)
        self.assertEqual(merge(normal, None, 'abcdef'), normal)
        later = merge(normal, state('7601', NOW+60), 'abcdef')
        self.assertEqual(later['last_emergency_code'], '7601')
        self.assertEqual(later['last_emergency_at'], NOW+60)

    def test_bad_optional_history_cannot_invent_a_future_or_normal_special_code(self):
        for extra in ({'last_emergency_code': '1200', 'last_emergency_at': NOW-1},
                      {'last_emergency_code': '7500', 'last_emergency_at': NOW+1},
                      {'last_emergency_code': '7500', 'last_emergency_at': NOW},
                      {'last_emergency_code': ['7700'], 'last_emergency_at': NOW-1}):
            result = sanitize(state('1234', **extra), 'abcdef')
            self.assertEqual(result, state('1234'))
        self.assertEqual(sanitize(state('7600', last_emergency_code='7700', last_emergency_at=NOW+1), 'abcdef'),
                         state('7600', last_emergency_code='7600', last_emergency_at=NOW))

    def test_equal_timestamp_conflict_preserves_the_existing_state_entirely(self):
        old = state('1200', last_emergency_code='7600', last_emergency_at=NOW-30)
        self.assertEqual(merge(old, state('7700'), 'abcdef'), old)
        self.assertEqual(merge(old, state('1234', identifier='other'), 'abcdef'), old)
        self.assertEqual(merge_flight({'fr24ID': 'abcdef'}, {'fr24ID': 'other', 'squawk_state': state()}),
                         {'fr24ID': 'abcdef'})

    def test_live_observation_uses_real_source_time_and_preserves_leading_zeroes(self):
        flight, row = sample(), official_row()
        row['squawk'] = '0734'
        self.assertEqual(observe(flight, row, NOW), state('0734'))
        for value in SPECIAL_CODES:
            row['squawk'] = value
            self.assertEqual(observe(flight, row, NOW)['last_emergency_code'], value)
        for damaged_id in ('42a83e5a\nx', 'ab\x00x', 'ab\x85x', 'ab\u200bx', 'ab\u2066x'):
            self.assertIsNone(observe(dict(flight, fr24ID=damaged_id),
                                      dict(row, fr24_id=damaged_id), NOW))

    def test_missing_stale_estimated_or_conflicting_live_rows_are_no_update(self):
        flight = dict(sample(), squawk_state=sanitize(state(at=NOW-30), 'abcdef'))
        for changes in ({'squawk': None}, {'squawk': '7780'}, {'timestamp': None},
                        {'timestamp': NOW-121}, {'timestamp': NOW+11}, {'source': None},
                        {'source': ''}, {'source': 'ESTIMATED'}, {'source': 'estimation'},
                        {'fr24_id': 'ABCDEF'}, {'fr24_id': 'another-leg'}):
            with self.subTest(changes=changes):
                row = dict(official_row(), **changes)
                self.assertIsNone(observe(flight, row, NOW))
        for at in (NOW-30, NOW-31):
            self.assertIsNone(observe(flight, official_row(at=at), NOW))
        self.assertEqual(flight['squawk_state']['code'], '7700')


class CountingHTTP(LiveOnlyHTTP):
    def __init__(self):
        super().__init__()
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs.get('params')))
        return super().get(url, **kwargs)


class SquawkProviderTests(unittest.IsolatedAsyncioTestCase):
    async def lookup(self, code_value):
        provider, http = FlightProvider(), CountingHTTP()
        flight = dict(sample(), _central=True)
        http.live = official_row()
        if code_value is None:
            http.live.pop('squawk')
        else:
            http.live['squawk'] = code_value
        with patch('push_relay.comatalarm.ClientSession', return_value=http), \
             patch('push_relay.flight_schedule.schedule_lookup', AsyncMock(return_value={})), \
             patch('push_relay.flight_schedule.aware_lookup', AsyncMock(return_value={})):
            first = await provider.lookup(flight, 'offline-test-token', NOW)
            again = await provider.lookup(flight, 'offline-test-token', NOW+1)
        self.assertEqual(again, first)
        return first, http.calls

    async def test_real_provider_retains_the_existing_live_field_without_more_requests(self):
        special, calls = await self.lookup('7700')
        ordinary, ordinary_calls = await self.lookup('0734')
        absent, absent_calls = await self.lookup(None)
        self.assertEqual(calls, ordinary_calls)
        self.assertEqual(calls, absent_calls)
        self.assertEqual(sum('/live/flight-positions/full' in url for url, _ in calls), 1)
        self.assertEqual(special['_live']['squawk'], '7700')
        self.assertEqual(special['_live']['source'], 'ADSB')
        self.assertEqual(special['squawk_state']['code'], '7700')
        self.assertEqual(ordinary['squawk_state']['code'], '0734')
        self.assertNotIn('squawk_state', absent)


class SquawkPipelineTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = history_fixtures.HistorySyncTests.asyncSetUp
    asyncTearDown = fixtures.ComatAlarmTests.asyncTearDown
    register = fixtures.ComatAlarmTests.register
    watch = fixtures.ComatAlarmTests.watch
    add_peer = fixtures.ComatAlarmTests.add_peer
    own = shared_fixtures.SharedMonitoringTests.own
    colleague = shared_fixtures.SharedMonitoringTests.colleague
    row = shared_fixtures.SharedMonitoringTests.row
    watched = shared_fixtures.SharedMonitoringTests.watched
    read = history_fixtures.HistorySyncTests.read
    completed = history_fixtures.HistorySyncTests.completed
    save_watch = history_fixtures.HistorySyncTests.save_watch

    def evidence(self, code='7700', offset=0, **extra):
        return state(code, self.now+offset, self.flight['fr24ID'], **extra)

    async def test_closed_colleagues_receive_state_normal_clear_and_cached_replay_without_new_alerts(self):
        await self.own()
        await self.colleague()
        emergency = self.evidence(offset=1)
        self.comat.provider.lookup.return_value = {'squawk_state': emergency}
        await self.comat.tick(self.now+1)
        self.assertEqual(self.comat.provider.lookup.await_count, 1)
        for uid in ('reno', 'colleague'):
            self.assertEqual(self.watched(uid)[0]['squawk_state']['code'], '7700')
        normal = self.evidence('0734', 61)
        self.comat.provider.lookup.return_value = {'squawk_state': normal}
        self.clock_mock.return_value = self.now+62
        await self.comat.tick(self.now+62)
        expected = dict(normal, last_emergency_code='7700', last_emergency_at=self.now+1)
        for uid in ('reno', 'colleague'):
            self.assertEqual(self.watched(uid)[0]['squawk_state'], expected)
        self.comat.provider.lookup.return_value = {'squawk_state': emergency}
        self.clock_mock.return_value = self.now+123
        await self.comat.tick(self.now+123)
        for uid in ('reno', 'colleague'):
            self.assertEqual(self.watched(uid)[0]['squawk_state'], expected)
        self.assertEqual(self.comat.provider.lookup.await_count, 3)
        self.comat.sender.assert_not_awaited()

    async def test_phone_handoffs_use_code_time_and_ignore_missing_invalid_or_foreign_state(self):
        first = self.evidence('1200', -1, last_emergency_code='7600', last_emergency_at=self.now-40)
        await self.own(flights=[dict(self.flight, squawk_state=first)])
        for value in (None, {'code': '7700'}, self.evidence('7700', -50),
                      dict(self.evidence(), fr24_id='other'), self.evidence('7700', -1)):
            with self.subTest(value=value):
                await self.own(flights=[dict(self.flight, squawk_state=value)])
                self.assertEqual(self.watched('reno')[0]['squawk_state'], first)
        latest = self.evidence('7601')
        await self.own(flights=[dict(self.flight, squawk_state=latest)])
        self.assertEqual(self.watched('reno')[0]['squawk_state']['code'], '7601')
        self.comat.provider.lookup.assert_not_awaited()
        self.comat.sender.assert_not_awaited()

    async def test_foreground_snapshot_handoff_preserves_code_without_provider_request(self):
        first = self.evidence('7600')
        response = await self.watch(foreground=True, api_foreground=True,
                                    flights=[dict(self.flight, squawk_state=first)])
        self.assertEqual(response.status, 200)
        result = await self.comat.shared_lookup(self.flight, 'offline-token', self.now)
        self.assertEqual(result['squawk_state']['code'], '7600')
        unresolved = dict(self.flight, fr24ID='TEMP_local')
        result = await self.comat.shared_lookup(unresolved, 'offline-token', self.now)
        self.assertEqual(result['fr24ID'], self.flight['fr24ID'])
        self.assertEqual(result['squawk_state']['code'], '7600')
        result = await self.comat.shared_lookup(dict(self.flight, fr24ID=self.flight['fr24ID'].upper()),
                                                'offline-token', self.now)
        self.assertNotIn('squawk_state', result)
        self.comat.provider.lookup.assert_not_awaited()

    async def test_completed_history_and_monitor_archive_survive_without_raw_live(self):
        value = self.evidence('0734', -100, last_emergency_code='7700', last_emergency_at=self.now-200)
        flight = self.completed(squawk_state=value, _live={'squawk': '0734', 'source': 'ADSB'})
        await self.own(flights=[flight])
        self.comat.monitor.archive(self.now)
        archived = json.loads(self.comat.db.execute('SELECT payload FROM comat_monitor_history').fetchone()[0])
        self.assertNotIn('live', archived)
        self.assertEqual(archived['squawk_state'], value)
        await self.own(flights=[])
        self.comat.history_sync = HistorySync(self.comat)
        history = await self.read()
        self.assertEqual(history['flights'][0]['squawk_state'], value)
        self.comat.provider.lookup.assert_not_awaited()
        self.comat.sender.assert_not_awaited()

    async def test_monitor_chooses_code_by_its_time_and_preserves_archive_after_legacy_snapshot(self):
        old = self.evidence('7700', -30)
        latest = self.evidence('0734', -1, last_emergency_code='7700', last_emergency_at=self.now-30)
        await self.own(flights=[dict(self.flight, squawk_state=old)])
        await self.colleague()
        with self.comat.db:
            for uid, value, checked in (('reno', old, self.now), ('colleague', latest, self.now-60)):
                item = dict(self.flight, squawk_state=value, _checked_at=checked,
                            _live={'squawk': value['code'], 'source': 'ADSB'})
                self.comat.db.execute('UPDATE comat_devices SET watch=? WHERE id=?',
                                      (json.dumps([item]), self.row(uid)['id']))
        snapshot = self.comat.monitor.snapshot(self.now, with_history=False)['flights'][0]
        self.assertEqual(snapshot['squawk_state'], latest)
        self.assertIn(snapshot['live']['source'], ('ADSB',))
        self.comat.monitor.archive(self.now)
        with self.comat.db:
            self.comat.db.execute('UPDATE comat_devices SET watch=?', (json.dumps([self.flight]),))
        self.comat.monitor.archive(self.now+1)
        archived = json.loads(self.comat.db.execute('SELECT payload FROM comat_monitor_history').fetchone()[0])
        self.assertEqual(archived['squawk_state'], latest)

    async def test_history_merge_and_legacy_rows_remain_compatible(self):
        old = HistorySync.sanitize(self.completed(), self.now)
        self.assertNotIn('squawk_state', old)
        first = HistorySync.sanitize(self.completed(squawk_state=self.evidence('7700', -200)), self.now)
        normal = HistorySync.sanitize(self.completed(squawk_state=self.evidence('1200', -100)), self.now)
        merged = HistorySync.merge(first, normal)
        self.assertEqual(merged['squawk_state']['code'], '1200')
        self.assertEqual(merged['squawk_state']['last_emergency_at'], self.now-200)
        self.assertEqual(HistorySync.merge(merged, old)['squawk_state'], merged['squawk_state'])
        self.assertEqual(HistorySync.merge(merged, first)['squawk_state'], merged['squawk_state'])

    async def test_state_only_fanout_does_not_restart_the_provider_poll_timer(self):
        await self.own(flights=[self.flight])
        await self.colleague()
        with self.comat.db:
            for uid, value in (('reno', self.evidence('7700', -30)), ('colleague', self.evidence('1200', -1))):
                item = dict(self.flight, squawk_state=value)
                self.comat.db.execute('UPDATE comat_devices SET watch=?,last_poll=? WHERE id=?',
                                      (json.dumps([item]), self.now, self.row(uid)['id']))
        await self.comat.tick(self.now+5)
        for uid in ('reno', 'colleague'):
            self.assertEqual(self.row(uid)['last_poll'], self.now)
            self.assertEqual(self.watched(uid)[0]['squawk_state']['code'], '1200')
        self.comat.provider.lookup.assert_not_awaited()
        self.comat.sender.assert_not_awaited()
