"""Real arrival pairs, conservative estimates and cache-only gate model sync."""
import copy
import json
import os
import sqlite3
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo
from aiohttp import web

from push_relay.comatalarm import FlightProvider, match_stand, protect_index, unprotect_index
from push_relay.gate_stand_model import (GateStandModel, PRIVATE_POSITION, WINDOW, ber_evidence,
    COORDINATE_EVIDENCE, day, evidence, mark_provider_position, merge_records, qualified_gate, sanitize_pair)
from push_relay.tests import test_comatalarm as fixtures
from push_relay.tests import test_history_sync as history_fixtures
from push_relay.tests import test_shared_monitoring as shared_fixtures
from push_relay.tests.test_fr24_batch import Response

NOW = datetime(2026, 11, 18, 12, tzinfo=ZoneInfo('Europe/Berlin')).timestamp()
POSITIONS = [dict(name='B13', latitude=52.36581, longitude=13.50483, kind='stand'),
             dict(name='B14', latitude=52.36581, longitude=13.50983, kind='stand'),
             dict(name='B17', latitude=52.36581, longitude=13.51483, kind='stand'),
             dict(name='R55', latitude=52.36081, longitude=13.50483, kind='stand')]


def flight(index=0, *, now=NOW, ago=None, gate='B06', stand='B13', number='LH194'):
    aibt = now - ((index+1)*86400 if ago is None else ago)
    point = next(p for p in POSITIONS if p['name'] == stand)
    f = dict(id='test-'+str(index), fr24ID='leg-'+str(index), number=number, reference=aibt-1800,
             created_at=aibt-3600, origin='FRA', destination='BER', registration='D-AIDL',
             atd=aibt-3600, ata=aibt-180, aibt=aibt, aibt_source='FR24',
             aibt_position=dict(latitude=point['latitude'], longitude=point['longitude'],
                                timestamp=aibt, source='fr24_gate_reference'))
    f['ber_arrival_gate_evidence'] = dict(fr24_id=f['fr24ID'], flight_number=number,
        reference_day=day(f['reference']), origin='FRA', destination='BER', gate=gate,
        source='BER', observed_at=aibt-60, registration='DAIDL')
    mark_provider_position(f, {}, now)
    return f


def pending(*, now=NOW, gate='B06'):
    result = flight('current', now=now, ago=60, gate=gate, number='LH999')
    result.pop('aibt_position'); result.pop(PRIVATE_POSITION)
    result.pop(COORDINATE_EVIDENCE, None)  # This fixture never received a coordinate.
    return result


def seed(model, now=NOW, gate='B06', prefix='', count=5):
    for i in range(count):
        value = flight(prefix+str(i), now=now, ago=(i+1)*86400, gate=gate)
        model.learn(value, POSITIONS, match_stand, now)


def ber_row(f, gate='B06', **changes):
    result = dict(flight_number=f['number'], is_departure=False, dep_airport_iata=f['origin'],
                  arr_airport_iata='BER', aircraft_reg=f['registration'], gate=gate,
                  arr_scheduled_time=datetime.fromtimestamp(f['reference'], ZoneInfo('Europe/Berlin')).isoformat())
    result.update(changes)
    return result


class GateEvidenceTests(unittest.TestCase):
    def test_existing_ber_reply_requires_one_matching_arrival_leg(self):
        f = flight(0)
        value = ber_evidence([ber_row(f)], f, NOW)
        self.assertEqual(value['fr24_id'], f['fr24ID'])
        self.assertEqual(value['source'], 'BER')
        self.assertEqual(value['gate'], 'B06')
        self.assertEqual(ber_evidence([ber_row(f), ber_row(f)], f, NOW), value)
        self.assertIsNone(ber_evidence([ber_row(f), ber_row(f, gate='B09')], f, NOW))
        later = datetime.fromtimestamp(f['reference']+3600, ZoneInfo('Europe/Berlin')).isoformat()
        self.assertIsNone(ber_evidence([ber_row(f), ber_row(f, gate=None, arr_scheduled_time=later)], f, NOW))
        for changes in ({'is_departure': True}, {'dep_airport_iata': 'HAM'}, {'arr_airport_iata': 'MUC'},
                        {'aircraft_reg': 'D-OTHER'}, {'flight_number': 'LH999'}, {'gate': 'B06/B07'},
                        {'arr_scheduled_time': '2026-01-01T10:00:00+01:00'}):
            self.assertIsNone(ber_evidence([ber_row(f, **changes)], f, NOW), changes)
        self.assertIsNone(ber_evidence([ber_row(f)], dict(f, fr24ID='TEMP_local'), NOW))

    def test_gate_provenance_direction_exact_id_and_actual_time_window(self):
        f = flight(0)
        self.assertIsNotNone(qualified_gate(f, NOW))
        for changes in ({'source': 'FlightStats'}, {'direction': 'departure', 'destination': 'FRA'},
                        {'fr24_id': 'other'}, {'observed_at': f['ata']-1},
                        {'observed_at': f['aibt']+901}):
            test = dict(f, ber_arrival_gate_evidence=dict(f['ber_arrival_gate_evidence'], **changes))
            self.assertIsNone(qualified_gate(test, NOW), changes)
        for source in (None, '', 'estimated', 'manual'):
            self.assertIsNone(qualified_gate(dict(f, aibt_source=source), NOW))


class GateModelTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, COMATALARM_SETUP_KEY='s'*64)
        self.env.start(); self.addCleanup(self.env.stop)
        self.db = sqlite3.connect(':memory:'); self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.model = GateStandModel(self.db, protect_index, unprotect_index)

    def estimate(self, f=None, now=NOW):
        f = pending(now=now) if f is None else f
        return self.model.apply(f, POSITIONS, now, match_stand).get('_gate_stand_estimate')

    def test_fresh_independent_model_minimum_five_distinct_days_and_restart_encryption(self):
        self.db.execute('CREATE TABLE comat_stand_models (airport TEXT, payload TEXT)')
        self.db.execute('INSERT INTO comat_stand_models VALUES(?,?)', ('BER', protect_index({'observations': [{'stand': 'B13'}]*100})))
        self.assertEqual(self.model.metadata(NOW)['count'], 0)
        seed(self.model, count=4)
        self.assertIsNone(self.estimate())
        self.model.learn(flight(4), POSITIONS, match_stand, NOW)
        value = self.estimate()
        self.assertEqual((value['stand'], value['sample_count'], value['day_count']), ('B13', 5, 5))
        self.assertEqual(value['model_revision'], self.model.metadata(NOW)['revision'])
        encrypted = self.db.execute('SELECT payload FROM comat_gate_stand_models').fetchone()[0]
        self.assertNotIn('B13', encrypted)
        restarted = GateStandModel(self.db, protect_index, unprotect_index)
        self.assertEqual(restarted.metadata(NOW), self.model.metadata(NOW))

    def test_two_days_required_and_many_gates_can_learn_one_stand(self):
        for i in range(5):
            self.model.learn(flight(i, ago=86400+i*60, number='LH'+str(194+i)), POSITIONS, match_stand, NOW)
        self.assertIsNone(self.estimate())
        self.model.learn(flight('next', ago=2*86400, number='LH210'), POSITIONS, match_stand, NOW)
        self.assertEqual(self.estimate()['stand'], 'B13')
        seed(self.model, gate='B09', prefix='second-')
        self.assertEqual(self.estimate(pending(gate='B09'))['stand'], 'B13')
        self.assertEqual(self.estimate()['stand'], 'B13')

    def test_same_leg_and_same_daily_occurrence_never_inflate_minimum(self):
        for i in range(4):
            f = flight(i)
            self.model.learn(f, POSITIONS, match_stand, NOW)
            self.model.learn(dict(f, id='another-phone'), POSITIONS, match_stand, NOW)
        duplicate = flight(0)
        duplicate['fr24ID'] = 'another-provider-id'
        duplicate['ber_arrival_gate_evidence']['fr24_id'] = duplicate['fr24ID']
        mark_provider_position(duplicate, {}, NOW)
        self.model.learn(duplicate, POSITIONS, match_stand, NOW)
        self.assertEqual(self.model.metadata(NOW)['count'], 5)
        self.assertIsNone(self.estimate())
        self.model.learn(flight(4), POSITIONS, match_stand, NOW)
        self.assertEqual(self.estimate()['sample_count'], 5)

    def test_out_of_range_confirmations_are_kept_and_block_the_gate(self):
        seed(self.model)
        self.assertIsNotNone(self.estimate())
        self.model.learn(flight('negative', ago=3600, stand='R55', number='LH250'), POSITIONS, match_stand, NOW)
        self.assertIn('R55', {p['stand'] for p in self.model.pairs})
        self.assertIsNone(self.estimate())
        self.assertIn('R55', {p['stand'] for p in self.model.read({}, NOW)['gate_stand_model']['pairs']})

    def test_no_training_from_forecast_manual_gate_or_coordinate_without_provider_marker(self):
        for changes in ({'aibt_position': None}, {PRIVATE_POSITION: None},
                        {'ber_arrival_gate_evidence': None}, {'aibt_source': 'manual'},
                        {'stand': 'B13', '_gate_stand_estimate': {'stand': 'B13'}, PRIVATE_POSITION: None}):
            self.model.learn(dict(flight(0), **changes), POSITIONS, match_stand, NOW)
        self.assertEqual(self.model.pairs, [])

    def test_present_coordinates_and_nonactual_aibt_never_get_an_estimate(self):
        seed(self.model)
        for changes in ({'aibt_source': 'manual'}, {'aibt_source': None}, {'aibt_position': {}},
                        {'aibt_position': {'latitude': 0, 'longitude': 0}}, {'aibt': None}):
            self.assertIsNone(self.estimate(dict(pending(), **changes)), changes)
        f = pending()
        self.assertIsNotNone(self.estimate(f))
        f['aibt_position'] = flight('current', ago=60)['aibt_position']
        self.model.apply(f, POSITIONS, NOW+1, match_stand)
        self.assertIsNone(f['_gate_stand_estimate'])
        self.assertEqual(f['_gate_stand_evaluated_at'], NOW+1)

    def test_discarded_coordinate_presence_survives_cache_history_and_restart(self):
        seed(self.model)
        f = pending()
        point = dict(latitude=0, longitude=0, timestamp=f['aibt'], source='fr24_gate_reference')
        provider = FlightProvider()
        provider.arrival_results[provider.arrival_key(f)] = (NOW, dict(aibt=f['aibt'],
            aibt_source='FR24', aibt_position=point))
        changes = provider.arrival_changes(f, NOW)
        self.assertNotIn('aibt_position', changes)
        marker = dict(fr24_id=f['fr24ID'], aibt=f['aibt'])
        self.assertEqual(changes[COORDINATE_EVIDENCE], marker)
        saved = merge_records(dict(f, **changes), f, changes, now=NOW)
        self.assertIsNone(self.estimate(saved))

        # Direct archive sanitization also sees the original malformed object.
        archived = history_fixtures.HistorySync.sanitize(dict(f, aibt_position=point), NOW)
        self.assertNotIn('aibt_position', archived)
        self.assertEqual(archived[COORDINATE_EVIDENCE], marker)
        restored = json.loads(json.dumps(archived))
        restarted = GateStandModel(self.db, protect_index, unprotect_index)
        restarted.apply(restored, POSITIONS, NOW+1, match_stand, learn=True)
        self.assertIsNone(restored['_gate_stand_estimate'])
        self.assertEqual(restarted.metadata(NOW+1)['count'], 5, 'Presence alone cannot become training data')

    def test_coordinate_presence_is_bound_to_exact_leg_and_exact_aibt(self):
        seed(self.model)
        original = pending()
        marker = dict(fr24_id=original['fr24ID'], aibt=original['aibt'])
        saved = dict(original, **{COORDINATE_EVIDENCE: marker})
        self.assertIsNone(self.estimate(saved))
        for field, value in (('fr24ID', original['fr24ID'].upper()), ('aibt', original['aibt']+1)):
            corrected = copy.deepcopy(saved)
            corrected[field] = value
            corrected['ber_arrival_gate_evidence']['fr24_id'] = corrected['fr24ID']
            merge_records(corrected, corrected, now=NOW)
            self.assertNotIn(COORDINATE_EVIDENCE, corrected)
            self.assertEqual(self.estimate(corrected)['stand'], 'B13')

        # An old complete raw record cannot attach its coordinate to a corrected AIBT.
        old = dict(original, aibt_position={})
        corrected = dict(original, aibt=original['aibt']+1)
        merge_records(corrected, old, now=NOW)
        self.assertNotIn(COORDINATE_EVIDENCE, corrected)
        self.assertEqual(self.estimate(corrected)['stand'], 'B13')

    def test_same_stand_gps_jitter_retains_original_point_and_accepts_real_gate_correction(self):
        f = flight(0)
        self.model.learn(f, POSITIONS, match_stand, NOW)
        original = dict(self.model.pairs[0])
        update = copy.deepcopy(f)
        update['aibt'] += 30
        update['aibt_position']['timestamp'] += 30
        update['aibt_position']['latitude'] += 0.00001
        update['ber_arrival_gate_evidence'].update(gate='B09', observed_at=f['aibt']+45)
        mark_provider_position(update, {}, NOW)
        self.model.learn(update, POSITIONS, match_stand, NOW)
        value = self.model.pairs[0]
        self.assertEqual(value['arrival_gate'], 'B09')
        self.assertEqual(value['latitude'], original['latitude'])
        self.assertEqual(value['aibt'], original['aibt'])
        self.assertNotIn('conflicted', value)

    def test_contradictory_real_stand_same_leg_or_daily_occurrence_blocks_all_affected_gates(self):
        seed(self.model)
        bad = flight(0, stand='B14', gate='B09')
        self.model.learn(bad, POSITIONS, match_stand, NOW)
        pair = next(p for p in self.model.pairs if p['fr24_id'] == bad['fr24ID'])
        self.assertTrue(pair['conflicted'])
        self.assertEqual(pair['conflict_gates'], ['B06', 'B09'])
        self.assertIsNone(self.estimate())
        self.model.pairs = []; self.model.save(); seed(self.model)
        bad['fr24ID'] = 'different-id'
        bad['ber_arrival_gate_evidence']['fr24_id'] = bad['fr24ID']
        mark_provider_position(bad, {}, NOW)
        self.model.learn(bad, POSITIONS, match_stand, NOW)
        self.assertIsNone(self.estimate())

    def test_90_days_date_validation_and_null_revision_survive_stale_merge(self):
        seed(self.model)
        old = pending(); self.model.apply(old, POSITIONS, NOW, match_stand)
        revision = old['_gate_stand_model_revision']
        self.model.learn(flight('negative', ago=3600, stand='B17', number='LH250'), POSITIONS, match_stand, NOW)
        cleared = copy.deepcopy(old); self.model.apply(cleared, POSITIONS, NOW+1, match_stand)
        self.assertIsNone(cleared['_gate_stand_estimate'])
        self.assertNotEqual(cleared['_gate_stand_model_revision'], revision)
        combined = merge_records(dict(cleared), cleared, old, now=NOW+1)
        self.assertIsNone(combined['_gate_stand_estimate'])
        self.assertEqual(combined['_gate_stand_model_revision'], self.model.metadata(NOW+1)['revision'])
        self.assertIsNone(sanitize_pair(dict(self.model.pairs[0], reference_day='2026-99-99'), NOW))
        self.assertEqual(self.model.metadata(NOW+WINDOW+1)['count'], 0)


class GateHTTP:
    def __init__(self, f):
        self.flight, self.calls = f, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def get(self, url, **kwargs):
        self.calls.append(url)
        if 'api.flights.json' in url:
            return Response({'data': {'items': [ber_row(self.flight)]}})
        if url.endswith('historic/flight-events/light'):
            return Response({'data': [{'fr24_id': self.flight['fr24ID'], 'events': [
                {'type': 'gate_arrival', 'timestamp': self.flight['aibt'], 'details': {
                    'gate_lat': self.flight['aibt_position']['latitude'],
                    'gate_lon': self.flight['aibt_position']['longitude']}}]}]})
        return Response({'data': []})


class GateProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_provider_keeps_leg_bound_ber_gate_and_actual_position_without_cache_time_refresh(self):
        actual = flight(0, ago=60)
        query = dict(actual, _central=True)
        for key in ('aibt', 'aibt_source', 'aibt_position', PRIVATE_POSITION, 'ber_arrival_gate_evidence'):
            query.pop(key, None)
        http, provider = GateHTTP(actual), FlightProvider()
        with patch('push_relay.comatalarm.ClientSession', return_value=http), \
             patch('push_relay.flight_schedule.schedule_lookup', AsyncMock(return_value={})), \
             patch('push_relay.flight_schedule.aware_lookup', AsyncMock(return_value={})):
            first = await provider.lookup(query, 'offline-test-token', NOW)
            again = await provider.lookup(query, 'offline-test-token', NOW+1)
        self.assertEqual(first, again)
        self.assertEqual(first['ber_arrival_gate_evidence']['observed_at'], NOW)
        self.assertEqual(first[PRIVATE_POSITION]['fr24_id'], actual['fr24ID'])
        self.assertEqual(first['aibt_position']['source'], 'fr24_gate_reference')
        self.assertEqual(sum('api.flights.json' in url for url in http.calls), 1)
        self.assertEqual(sum('historic/flight-events/light' in url for url in http.calls), 1)


class GateSyncTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = history_fixtures.HistorySyncTests.asyncSetUp
    asyncTearDown = fixtures.ComatAlarmTests.asyncTearDown
    register = fixtures.ComatAlarmTests.register
    watch = fixtures.ComatAlarmTests.watch
    add_peer = fixtures.ComatAlarmTests.add_peer
    own = shared_fixtures.SharedMonitoringTests.own
    colleague = shared_fixtures.SharedMonitoringTests.colleague
    row = shared_fixtures.SharedMonitoringTests.row
    watched = shared_fixtures.SharedMonitoringTests.watched
    save_watch = history_fixtures.HistorySyncTests.save_watch

    async def model_read(self, **fields):
        response = await self.client.post('/comatalarm/v1/watch', headers=self.headers,
            json=dict(gate_model_sync=True, **fields))
        return response, await response.json() if response.status == 200 else None

    async def test_download_is_authorized_bounded_revision_consistent_and_has_no_provider_or_push_io(self):
        response, _ = await self.model_read()
        self.assertEqual(response.status, 403)
        await self.own()
        for i in range(105):
            self.comat.gate_stand_model.learn(flight(i, ago=86400, number='LH'+str(1000+i)), POSITIONS, match_stand, self.now)
        before = dict(self.row('reno'))
        response, body = await self.model_read()
        self.assertEqual(response.status, 200)
        first = body['gate_stand_model']
        self.assertEqual(len(first['pairs']), 100)
        self.assertEqual(first['count'], 105)
        self.assertEqual(dict(self.row('reno')), before)
        response, body = await self.model_read(offset=100, revision=first['revision'])
        self.assertEqual(len(body['gate_stand_model']['pairs']), 5)
        self.assertIsNone(body['gate_stand_model']['next_offset'])
        response, body = await self.model_read(revision=first['revision'])
        self.assertTrue(body['gate_stand_model']['unchanged'])
        self.comat.gate_stand_model.learn(flight('negative', ago=3600, stand='R55', number='LH250'), POSITIONS, match_stand, self.now)
        response, _ = await self.model_read(offset=100, revision=first['revision'])
        self.assertEqual(response.status, 409)
        self.comat.provider.lookup.assert_not_awaited(); self.comat.sender.assert_not_awaited()

    async def test_manual_handoff_cannot_create_gate_provenance_or_training_pairs(self):
        await self.own(flights=[flight(0, ago=60)])
        saved = self.watched('reno')[0]
        self.assertNotIn('ber_arrival_gate_evidence', saved)
        self.assertNotIn(PRIVATE_POSITION, saved)
        self.assertEqual(self.comat.gate_stand_model.metadata(self.now)['count'], 0)

    async def test_model_pages_and_watch_handoffs_have_independent_rate_limits(self):
        await self.own()
        for _ in range(120):
            response, _ = await self.model_read()
            self.assertEqual(response.status, 200)
        response, _ = await self.model_read()
        self.assertEqual(response.status, 429)
        await self.own()  # A full model bucket does not block a live handoff.

        self.clock_mock.return_value = self.now+61
        for _ in range(24):
            await self.own()
        response = await self.watch(flights=[])
        self.assertEqual(response.status, 429)
        response, _ = await self.model_read()
        self.assertEqual(response.status, 200)  # Nor does a full watch bucket block the snapshot.
        self.comat.provider.lookup.assert_not_awaited()
        self.comat.sender.assert_not_awaited()

    async def test_history_null_widerruf_is_persistent_and_newer_than_old_snapshot(self):
        await self.own()
        seed(self.comat.gate_stand_model, self.now)
        value = pending(now=self.now)
        self.comat.gate_stand_model.apply(value, POSITIONS, self.now, match_stand)
        self.comat.history_sync.capture([value], self.now)
        initial = self.comat.history_sync.read({}, self.now)['history']['flights'][0]
        self.assertEqual(initial['_gate_stand_estimate']['stand'], 'B13')
        self.comat.gate_stand_model.learn(flight('negative', ago=3600, stand='R55', number='LH250'), POSITIONS, match_stand, self.now)
        cleared = self.comat.history_sync.read({}, self.now+1)['history']['flights'][0]
        self.assertIsNone(cleared['_gate_stand_estimate'])
        self.assertEqual(cleared['_gate_stand_evaluated_at'], self.now+1)
        self.assertEqual(cleared['_gate_stand_model_revision'], self.comat.gate_stand_model.metadata(self.now+1)['revision'])
        self.comat.history_sync.capture([value], self.now+2)
        reread = self.comat.history_sync.read({}, self.now+2)['history']['flights'][0]
        self.assertIsNone(reread['_gate_stand_estimate'])
        self.assertEqual(reread['_gate_stand_evaluated_at'], self.now+1)
        self.comat.provider.lookup.assert_not_awaited(); self.comat.sender.assert_not_awaited()

    async def test_poll_rejects_bad_coordinate_without_reopening_gate_estimate(self):
        await self.own()
        self.comat.stand_model.install_package(POSITIONS, 'offline-fixture')
        seed(self.comat.gate_stand_model, self.now)
        value = pending(now=self.now)
        self.comat.gate_stand_model.apply(value, POSITIONS, self.now, match_stand)
        self.assertEqual(value['_gate_stand_estimate']['stand'], 'B13')
        self.save_watch([value])
        self.comat.provider.lookup.return_value = dict(aibt_position=dict(latitude=0, longitude=0,
            timestamp=value['aibt'], source='fr24_gate_reference'))
        await self.comat.tick(self.now+1)
        saved = self.watched('reno')[0]
        self.assertIsNone(saved.get('aibt_position'))
        self.assertEqual(saved[COORDINATE_EVIDENCE], dict(fr24_id=value['fr24ID'], aibt=value['aibt']))
        self.assertIsNone(saved['_gate_stand_estimate'])
        self.comat.history_sync.capture([saved], self.now+1)
        archived = self.comat.history_sync.read({}, self.now+2)['history']['flights'][0]
        self.assertEqual(archived[COORDINATE_EVIDENCE], saved[COORDINATE_EVIDENCE])
        self.assertIsNone(archived['_gate_stand_estimate'])
        # A sparse app handoff preserves the Pi's bound absence blocker.
        response = await self.own(flights=[{k: v for k, v in value.items()
            if not k.startswith('_') and k != 'ber_arrival_gate_evidence'}])
        self.assertEqual(response.status, 200)
        self.assertEqual(self.watched('reno')[0][COORDINATE_EVIDENCE], saved[COORDINATE_EVIDENCE])
        self.comat.sender.assert_not_awaited()

    async def test_completed_ground_schedule_consumes_only_existing_gate_cache_and_learns(self):
        await self.own()
        self.comat.stand_model.install_package(POSITIONS, 'offline-fixture')
        value = flight(0, ago=60)
        gate = value.pop('ber_arrival_gate_evidence')
        self.save_watch([value])
        self.comat.shared_authorized.add(self.id)
        provider = FlightProvider()
        provider.schedules.request = unittest.mock.Mock()
        query = dict(value, _central=True)
        key = provider.schedules.key(query, self.row('reno')['api_token'])
        provider.schedules.results[key] = (self.now, {'ber_arrival_gate_evidence': gate})
        self.comat.provider = provider
        await self.comat.apply_ready_schedules(self.row('reno'), self.now)
        provider.schedules.request.assert_not_called()
        self.assertEqual(self.comat.gate_stand_model.metadata(self.now)['count'], 1)
        self.assertEqual(self.watched('reno')[0]['ber_arrival_gate_evidence'], gate)
        self.comat.sender.assert_not_awaited()
