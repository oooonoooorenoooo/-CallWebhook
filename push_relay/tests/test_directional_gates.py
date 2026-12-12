"""Keep both passenger gates through the existing provider and Pi data paths."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from push_relay.arrival_sources import ArrivalSources
from push_relay.comatalarm import FlightProvider
from push_relay.flight_schedule import ScheduleCache, aware_lookup, flightstats, timestamp
from push_relay.history_sync import HistorySync
from push_relay.tests import test_comatalarm as fixtures
from push_relay.tests import test_fast_alert_polling as fast_fixtures
from push_relay.tests import test_fr24_batch as batch_fixtures
from push_relay.tests import test_history_sync as history_fixtures
from push_relay.tests import test_shared_monitoring as shared_fixtures


GATES = dict(departure_gate='Z21', departure_gate_source='FlightStats',
             arrival_gate='A02', arrival_gate_source='BER')


class Response:
    headers = {}

    def __init__(self, body, status=200):
        self.body, self.status = body, status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def json(self):
        return self.body


class DirectionalProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = timestamp('2026-11-03T21:24:00Z')
        self.reference = timestamp('2026-11-03T21:00:00Z')

    def flight(self, departing=False):
        return dict(number='LH206', reference=self.reference, _central=True,
                    origin='BER' if departing else 'FRA',
                    destination='FRA' if departing else 'BER')

    def test_flightstats_retains_both_gates_in_both_formats_and_directions(self):
        public = {'data': {'departureAirport': {'gate': ' z21 '}, 'arrivalAirport': {'gate': ' a02 '}}}
        official = {'flightStatuses': [{'airportResources': {'departureGate': ' z21 ', 'arrivalGate': ' a02 '}}]}
        for root, is_official in ((public, False), (official, True)):
            for departing in (False, True):
                with self.subTest(official=is_official, departing=departing):
                    result = flightstats(root, is_official, self.reference, departing=departing)
                    self.assertEqual(result['departure_gate'], 'Z21')
                    self.assertEqual(result['arrival_gate'], 'A02')
                    self.assertEqual(result['departure_gate_source'], 'FlightStats')
                    self.assertEqual(result['arrival_gate_source'], 'FlightStats')
                    self.assertEqual(result['gate'], 'Z21' if departing else 'A02')
                    self.assertEqual(result['gate_source'], 'FlightStats')
                    self.assertNotIn('stand', result)
                    self.assertNotIn('aibt', result)

    def test_invalid_flightstats_gate_does_not_copy_the_opposite_gate(self):
        for invalid in (None, '', ' - ', '—', 'NULL', 'N/A', {}, 42, 'x'*33, 'A\n1'):
            for departing in (False, True):
                for official in (False, True):
                    with self.subTest(invalid=invalid, departing=departing, official=official):
                        departure, arrival = (invalid, 'A02') if departing else ('Z21', invalid)
                        root = ({'flightStatuses': [{'airportResources': {
                            'departureGate': departure, 'arrivalGate': arrival}}]} if official else
                            {'departureAirport': {'gate': departure}, 'arrivalAirport': {'gate': arrival}})
                        result = flightstats(root, official, self.reference, departing=departing)
                        missing = 'departure_gate' if departing else 'arrival_gate'
                        retained = 'arrival_gate' if departing else 'departure_gate'
                        self.assertNotIn(missing, result)
                        self.assertNotIn(missing+'_source', result)
                        self.assertIn(retained, result)
                        self.assertNotIn('gate', result)

    async def test_flightaware_retains_both_gates_with_one_existing_request(self):
        for departing in (False, True):
            flight = self.flight(departing)
            row = dict(ident='LH206', scheduled_out='2026-11-03T21:00:00Z',
                       scheduled_in='2026-11-03T22:00:00Z',
                       origin={'code_iata': flight['origin']}, destination={'code_iata': flight['destination']},
                       gate_origin=' z21 ', gate_destination=' a02 ')
            session = SimpleNamespace(get=lambda *args, **kwargs: Response({'flights': [row]}))
            with patch.object(session, 'get', wraps=session.get) as get:
                result = await aware_lookup(session, flight, {'FLIGHTAWARE_API_KEY': 'fixture'}, {}, self.now)
            with self.subTest(departing=departing):
                self.assertEqual(result['departure_gate'], 'Z21')
                self.assertEqual(result['arrival_gate'], 'A02')
                self.assertEqual(result['departure_gate_source'], 'FlightAware')
                self.assertEqual(result['arrival_gate_source'], 'FlightAware')
                self.assertEqual(result['gate'], 'Z21' if departing else 'A02')
                self.assertEqual(get.call_count, 1)
                self.assertNotIn('stand', result)
                self.assertNotIn('aibt', result)

    async def test_provider_merges_each_side_independently_without_extra_requests(self):
        for departing in (False, True):
            for ber_status in (200, 403):
                for opposite_missing in (False, True):
                    with self.subTest(departing=departing, ber_status=ber_status, opposite_missing=opposite_missing):
                        flight, calls = self.flight(departing), []
                        stats_departure = '-' if opposite_missing and not departing else 'FS-D'
                        stats_arrival = '-' if opposite_missing and departing else 'FS-A'

                        def get(url, **kwargs):
                            calls.append(url)
                            if 'ber.berlin-airport' in url:
                                return Response({'data': {'items': [{'flight_number': 'LH 206', 'gate': 'B06'}]}}, ber_status)
                            if 'flightstats.com' in url:
                                return Response({'data': {'schedule': {'scheduledDepartureUTC': '2026-11-03T21:00:00Z'},
                                    'departureAirport': {'iata': flight['origin'], 'gate': stats_departure},
                                    'arrivalAirport': {'iata': flight['destination'], 'gate': stats_arrival}}})
                            if 'flightaware.com' in url:
                                return Response({'flights': [{'scheduled_out': '2026-11-03T21:00:00Z',
                                    'origin': {'code_iata': flight['origin']}, 'destination': {'code_iata': flight['destination']},
                                    'gate_origin': 'W-D', 'gate_destination': 'W-A'}]})
                            self.fail('Unexpected provider request: '+url)

                        session = AsyncMock()
                        session.get = get
                        provider = FlightProvider()
                        provider.credentials = {'FLIGHTAWARE_API_KEY': 'fixture'}
                        with patch('push_relay.comatalarm.ClientSession') as factory:
                            factory.return_value.__aenter__.return_value = session
                            result = await provider.lookup(flight, '', self.now)
                            cached = await provider.lookup(dict(flight, id='another-phone'), '', self.now+1)
                        expected = {
                            'departure_gate': 'B06' if departing and ber_status == 200 else
                                              'W-D' if opposite_missing and not departing else 'FS-D',
                            'arrival_gate': 'B06' if not departing and ber_status == 200 else
                                            'W-A' if opposite_missing and departing else 'FS-A',
                        }
                        for field, gate in expected.items():
                            source = 'BER' if gate == 'B06' else 'FlightAware' if gate.startswith('W-') else 'FlightStats'
                            self.assertEqual((result[field], result[field+'_source']), (gate, source))
                            self.assertEqual((result['_schedule'][field], result['_schedule'][field+'_source']), (gate, source))
                        legacy = 'departure_gate' if departing else 'arrival_gate'
                        self.assertEqual((result['gate'], result['gate_source']),
                                         (result[legacy], result[legacy+'_source']))
                        self.assertEqual(result, cached)
                        self.assertEqual(len(calls), 3, 'Both gates reuse BER, FlightStats and FlightAware responses')
                        self.assertNotIn('stand', result)
                        self.assertNotIn('aibt', result)

    async def test_ber_only_assigns_its_gate_to_the_correct_direction(self):
        for departing in (False, True):
            flight = dict(self.flight(departing), _central=False)
            session = AsyncMock()
            session.get = lambda *args, **kwargs: Response({'data': {'items': [{'flight_number': 'LH 206', 'gate': 'B06'}]}})
            with patch('push_relay.comatalarm.ClientSession') as factory:
                factory.return_value.__aenter__.return_value = session
                result = await FlightProvider().lookup(flight, '', self.now)
            assigned, absent = ('departure_gate', 'arrival_gate') if departing else ('arrival_gate', 'departure_gate')
            self.assertEqual((result[assigned], result[assigned+'_source']), ('B06', 'BER'))
            self.assertEqual((result['gate'], result['gate_source']), ('B06', 'BER'))
            self.assertNotIn(absent, result)

    def test_arrival_alternatives_fill_missing_gate_pairs_without_replacing_known_gates(self):
        result = dict(departure_gate='Z21', departure_gate_source='FlightStats')
        supplemental = dict(departure_gate='Z22', departure_gate_source='FlightAware',
                            arrival_gate='A02', arrival_gate_source='FlightAware',
                            gate='DO-NOT-USE', stand='DO-NOT-USE', eibt=self.now, ata=self.now)
        ArrivalSources._merge_actual(result, self.flight(), supplemental, self.now)
        self.assertEqual((result['departure_gate'], result['departure_gate_source']), ('Z21', 'FlightStats'))
        self.assertEqual((result['arrival_gate'], result['arrival_gate_source']), ('A02', 'FlightAware'))
        for field in ('gate', 'gate_source', 'stand', 'aibt', 'aibt_source'):
            self.assertNotIn(field, result)


class DirectionalCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_schedule_cache_retains_both_gate_source_pairs_and_route_isolation(self):
        now = timestamp('2026-11-03T21:24:00Z')
        flight = dict(number='LH206', reference=now, origin='FRA', destination='BER', _central=True)
        values = dict(GATES, gate='A02', gate_source='BER', _schedule=dict(GATES))
        provider = SimpleNamespace(credentials={}, lookup=AsyncMock(return_value=values))
        cache = ScheduleCache(provider)
        self.addAsyncCleanup(cache.close)
        self.assertEqual(cache.request(flight, 'fixture', now), {})
        await asyncio.gather(*list(cache.tasks.values()))
        result = cache.get(flight, 'fixture', now+1)
        for field, value in GATES.items():
            self.assertEqual(result[field], value)
            self.assertEqual(result['_schedule'][field], value)
        self.assertEqual(result['gate'], 'A02')
        self.assertEqual(cache.get(dict(flight, origin='BER', destination='FRA'), 'fixture', now+1), {})
        self.assertEqual(provider.lookup.await_count, 1)


class DirectionalHandoffTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = shared_fixtures.SharedMonitoringTests.asyncSetUp
    asyncTearDown = fixtures.ComatAlarmTests.asyncTearDown
    register = fixtures.ComatAlarmTests.register
    watch = fixtures.ComatAlarmTests.watch
    add_peer = fixtures.ComatAlarmTests.add_peer
    own = shared_fixtures.SharedMonitoringTests.own
    colleague = shared_fixtures.SharedMonitoringTests.colleague
    row = shared_fixtures.SharedMonitoringTests.row
    watched = shared_fixtures.SharedMonitoringTests.watched
    read = history_fixtures.HistorySyncTests.read

    async def test_watch_normalizes_both_gates_without_inventing_a_source(self):
        self.flight.update(departure_gate=' z21 ', arrival_gate=' a02 ')
        await self.own(flights=[self.flight])
        saved = self.watched('reno')[0]
        self.assertEqual(saved['departure_gate'], 'Z21')
        self.assertEqual(saved['arrival_gate'], 'A02')
        self.assertNotIn('departure_gate_source', saved)
        self.assertNotIn('arrival_gate_source', saved)
        self.assertNotIn('stand', saved)
        self.assertNotIn('aibt', saved)

    async def test_watch_rejects_malformed_directional_gates_and_omits_placeholders(self):
        for field in ('departure_gate', 'arrival_gate'):
            for invalid in ({}, 42, 'x'*33, 'A\n1'):
                with self.subTest(field=field, invalid=invalid):
                    response = await self.watch(flights=[dict(self.flight, **{field: invalid})],
                                                firebase_token='reno', server_polling=True)
                    self.assertEqual(response.status, 400)
            for blank in ('', ' - ', 'NULL', 'N/A'):
                await self.own(flights=[dict(self.flight, **{field: blank})])
                self.assertNotIn(field, self.watched('reno')[0])

    async def test_polling_and_stale_reposts_keep_both_provider_gate_pairs_for_all_devices(self):
        self.flight.update(departure_gate='OLD-D', departure_gate_source='FlightAware',
                           arrival_gate='OLD-A', arrival_gate_source='FlightAware')
        await self.own(flights=[self.flight])
        peer = await self.colleague()
        self.comat.provider.lookup.return_value = dict(GATES, gate='A02', gate_source='BER', _schedule=dict(GATES))
        await self.comat.tick(self.now+1)
        await self.own(flights=[self.flight])
        self.assertEqual(self.comat.provider.lookup.await_count, 1)
        for headers in (self.headers, peer):
            state = await (await self.client.get('/comatalarm/v1/state', headers=headers)).json()
            flight = state['flights'][0]
            for field, value in GATES.items():
                self.assertEqual(flight[field], value)
                self.assertEqual(flight['_schedule'][field], value)
        self.comat.provider.lookup.return_value = {'departure_gate': 'Z22', 'departure_gate_source': 'FlightAware'}
        await self.comat.tick(self.now+62)
        saved = self.watched('reno')[0]
        self.assertEqual((saved['departure_gate'], saved['departure_gate_source']), ('Z22', 'FlightAware'))
        self.assertEqual((saved['arrival_gate'], saved['arrival_gate_source']), ('A02', 'BER'))
        self.assertEqual(saved['gate'], 'A02', 'The non-BER gate cannot change the stand-prediction gate')

    async def test_shared_fanout_preserves_the_other_side_of_a_newer_partial_snapshot(self):
        await self.own(flights=[self.flight])
        await self.colleague()
        await self.add_peer(self.flight, flights=[], firebase_token='muted', server_polling=True)
        older = dict(self.flight, **GATES, _checked_at=self.now-10)
        newer = dict(self.flight, arrival_gate='A03', arrival_gate_source='FlightStats', _checked_at=self.now)
        with self.comat.db:
            for uid, flight in (('reno', older), ('colleague', newer)):
                self.comat.db.execute('UPDATE comat_devices SET watch=? WHERE firebase_uid=?', (json.dumps([flight]), uid))
        for order in (('reno', 'colleague', 'muted'), ('colleague', 'reno', 'muted')):
            with self.subTest(order=order):
                with self.comat.db:
                    self.comat.db.execute("UPDATE comat_devices SET watch='[]' WHERE firebase_uid='muted'")
                self.comat.shared_monitoring.fanout([self.row(uid) for uid in order], self.now)
                shared = self.watched('muted')[0]
                self.assertEqual((shared['departure_gate'], shared['departure_gate_source']), ('Z21', 'FlightStats'))
                self.assertEqual((shared['arrival_gate'], shared['arrival_gate_source']), ('A03', 'FlightStats'))
                self.assertNotIn('aibt', shared)
                self.assertNotIn('stand', shared)
        self.comat.provider.lookup.assert_not_awaited()

    async def test_history_keeps_top_level_and_schedule_gates_after_watch_disappears(self):
        await self.own()
        original = dict(self.flight, **GATES, gate='A02', gate_source='BER', _schedule=dict(GATES),
                        atd=self.now-3600, ata=self.now-100, aibt=self.now-90)
        self.comat.history_sync.capture([original], self.now)
        partial = dict(self.flight, departure_gate='Z22', departure_gate_source='FlightAware',
                       _schedule={'departure_gate': 'Z22', 'departure_gate_source': 'FlightAware'})
        self.comat.history_sync.capture([partial], self.now+1)
        history = await self.read()
        saved = history['flights'][0]
        for snapshot in (saved, saved['_schedule']):
            self.assertEqual((snapshot['departure_gate'], snapshot['departure_gate_source']), ('Z22', 'FlightAware'))
            self.assertEqual((snapshot['arrival_gate'], snapshot['arrival_gate_source']), ('A02', 'BER'))
        self.assertEqual(saved['gate'], 'A02')
        self.assertEqual(self.watched('reno'), [])
        self.comat.provider.lookup.assert_not_awaited()
        self.comat.sender.assert_not_awaited()

    def test_history_sanitizer_preserves_both_gates(self):
        saved = HistorySync.sanitize(dict(self.flight, **GATES, _schedule=dict(GATES)), self.now)
        for snapshot in (saved, saved['_schedule']):
            for field, value in GATES.items():
                self.assertEqual(snapshot[field], value)

    def test_history_merges_optional_provenance_with_its_gate_value(self):
        original = HistorySync.sanitize(dict(self.flight, **GATES, _schedule=dict(GATES)), self.now)
        for replacement, source in (({'departure_gate': 'Z21'}, 'FlightStats'),
                                    ({'departure_gate': 'Z21', 'departure_gate_source': 'FlightAware'}, 'FlightAware'),
                                    ({'departure_gate': 'Z22'}, None),
                                    ({'departure_gate_source': 'FlightAware'}, 'FlightStats')):
            with self.subTest(replacement=replacement):
                incoming = HistorySync.sanitize(dict(self.flight, **replacement, _schedule=replacement), self.now)
                merged = HistorySync.merge(original, incoming)
                for snapshot in (merged, merged['_schedule']):
                    self.assertEqual(snapshot['departure_gate'], replacement.get('departure_gate', 'Z21'))
                    self.assertEqual(snapshot.get('departure_gate_source'), source)
                    self.assertEqual((snapshot['arrival_gate'], snapshot['arrival_gate_source']), ('A02', 'BER'))


class DirectionalBackgroundTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = shared_fixtures.SharedMonitoringTests.asyncSetUp
    asyncTearDown = fixtures.ComatAlarmTests.asyncTearDown
    register = fixtures.ComatAlarmTests.register
    watch = fixtures.ComatAlarmTests.watch
    add_peer = fixtures.ComatAlarmTests.add_peer
    own = shared_fixtures.SharedMonitoringTests.own
    row = shared_fixtures.SharedMonitoringTests.row
    watched = shared_fixtures.SharedMonitoringTests.watched
    configure = fast_fixtures.FastAlertPollingTests.configure
    tick = fast_fixtures.FastAlertPollingTests.tick

    async def test_ready_schedule_keeps_priority_while_arrival_cache_fills_the_other_side(self):
        provider = self.comat.provider = FlightProvider()
        self.addAsyncCleanup(provider.schedules.close)
        self.addAsyncCleanup(provider.close_arrivals)
        await self.own(flights=[self.flight])
        await self.comat.refresh_shared_subscriptions(self.now)
        device = self.row('reno')
        flight = self.watched('reno')[0]
        token = self.comat.shared_tokens.get(device['id'], device['api_token'])
        query = self.comat.arrival_context(dict(flight, _central=True), token)
        gate = dict(arrival_gate='A02', arrival_gate_source='BER', gate='A02', gate_source='BER')
        provider.schedules.results[provider.schedules.key(query, token)] = (self.now, dict(gate, _schedule=dict(gate)))
        provider.arrival_results[provider.arrival_key(query)] = (self.now,
            dict(departure_gate='Z21', departure_gate_source='FlightAware',
                 arrival_gate='LOWER-PRIORITY', arrival_gate_source='FlightAware',
                 _arrival_sources_checked_at=self.now))
        await self.comat.apply_ready_schedules(device, self.now+1)
        saved = self.watched('reno')[0]
        self.assertEqual((saved['arrival_gate'], saved['arrival_gate_source']), ('A02', 'BER'))
        self.assertEqual((saved['departure_gate'], saved['departure_gate_source']), ('Z21', 'FlightAware'))
        self.assertEqual((saved['gate'], saved['gate_source']), ('A02', 'BER'))
        self.assertNotIn('aibt', saved)
        self.assertNotIn('stand', saved)
        self.assertFalse(provider.schedules.tasks)

    async def test_completed_background_schedule_reaches_the_regular_polling_watch(self):
        flight = batch_fixtures.flights(1, self.now)[0]
        self.configure([flight])
        provider = self.comat.provider
        self.addAsyncCleanup(provider.schedules.close)
        self.addAsyncCleanup(provider.close_arrivals)
        self.schedule.return_value = dict(GATES, gate='A02', gate_source='BER', std=self.now-100)
        await self.own(flights=[flight])
        await self.tick(0)
        await asyncio.gather(*list(provider.schedules.tasks.values()))
        await self.tick(15)
        saved = self.watched('reno')[0]
        for field, value in GATES.items():
            self.assertEqual(saved[field], value)
            self.assertEqual(saved['_schedule'][field], value)
        self.assertEqual(self.schedule.await_count, 1)


if __name__ == '__main__':
    unittest.main()
