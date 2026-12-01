"""ActivityKit transport/lifecycle tests without providers or real APNs calls."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from aiohttp.test_utils import TestClient, TestServer
from aioapns import PushType

from push_relay.server import Relay, application
from push_relay.live_activities import LiveActivities, notification, project


class LiveActivityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, COMATALARM_SETUP_KEY='s' * 64)
        self.env.start()
        self.relay = Relay(str(Path(self.temp.name) / 'relay.db'), 'TEAM.app', b'', AsyncMock())
        self.comat = self.relay.comatalarm
        self.comat.provider = AsyncMock()
        self.comat.sender = AsyncMock(return_value=True)
        self.comat.stand_access = AsyncMock(return_value={'uid': 'approved-phone', 'administrator': False})
        self.live = self.comat.live_activities
        self.live.sender = AsyncMock(return_value={'accepted': True})
        app = application(self.relay)
        app.cleanup_ctx.clear()
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.now = time.time()
        self.device = str(uuid4())
        response = await self.client.post('/comatalarm/v1/register', headers={'X-ComatAlarm-Setup-Key': 's' * 64},
            json={'device_id': self.device, 'token': 'a' * 64, 'environment': 'production'})
        self.assertEqual(response.status, 200)
        self.headers = {'Authorization': 'Bearer ' + (await response.json())['credential']}
        self.db = self.comat.db
        self.db.execute('UPDATE comat_devices SET firebase_uid=? WHERE id=?', ('approved-phone', self.device))
        self.db.commit()
        self.flight = dict(id='phone-flight', number='LH194', reference=self.now, created_at=self.now - 7200,
            fr24ID='live-leg', origin='FRA', destination='BER', registration='D-AIDA', atd=self.now - 3600,
            _live={'timestamp': self.now - 20}, _schedule={'eta': self.now + 600, 'sta': self.now + 600},
            _schedule_checked_at=self.now - 10, _schedule_observed_at=self.now - 10)
        self.positions = [dict(name='B13', latitude=52.36507, longitude=13.5053)]
        response = await self.client.post('/comatalarm/v1/watch', headers=self.headers,
            json=dict(flights=[], preferences={}, foreground=False, server_polling=True,
                      fr24_token='synthetic-provider-key', stand_positions=self.positions))
        self.assertEqual(response.status, 200)
        self.set_flights([self.flight])

    async def asyncTearDown(self):
        await self.client.close()
        self.db.close()
        self.env.stop()
        self.temp.cleanup()

    def set_flights(self, flights):
        self.db.execute('UPDATE comat_devices SET watch=? WHERE id=?', (json.dumps(flights), self.device))
        self.db.commit()

    def stored(self):
        row = self.live._row(self.device)
        return json.loads(row['payload']) if row else None

    async def sync(self, config=None, **body):
        payload = dict(live_activity_sync=True, live_activity=config or {'enabled': True},
                       foreground=False, activity_pending=False)
        payload.update(body)
        return await self.client.post('/comatalarm/v1/watch', headers=self.headers, json=payload)

    async def start_remote(self):
        response = await self.sync({'enabled': True, 'push_to_start_token': '1' * 64})
        self.assertEqual(response.status, 200)
        await self.live.tick(self.now)
        return self.stored()['session_id']

    async def register_activity(self, session=None, token='2' * 64, **body):
        session = session or str(uuid4())
        response = await self.sync(dict(enabled=True, activity=dict(id='activity-id', session_id=session,
                                   push_token=token, started_at=self.now)), **body)
        self.assertEqual(response.status, 200, await response.text())
        return session

    async def test_authenticated_side_channel_never_changes_watch_or_alarm_owner(self):
        before = dict(self.db.execute('SELECT * FROM comat_devices WHERE id=?', (self.device,)).fetchone())
        response = await self.sync({'enabled': True, 'push_to_start_token': '1' * 64})
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertTrue(payload['live_activity_supported'])
        self.assertTrue(payload['live_activity']['remote_start_ready'])
        self.assertFalse(payload['live_activity']['registered'])
        self.assertEqual(dict(self.db.execute('SELECT * FROM comat_devices WHERE id=?', (self.device,)).fetchone()), before)
        self.assertNotIn('1' * 64, json.dumps(payload))
        self.comat.provider.lookup.assert_not_awaited()
        self.comat.sender.assert_not_awaited()
        response = await self.client.post('/comatalarm/v1/watch', json={'live_activity_sync': True, 'live_activity': {'enabled': True}})
        self.assertEqual(response.status, 401)
        self.comat.stand_access.return_value = None
        self.assertEqual((await self.sync()).status, 403)

    async def test_invalid_input_is_rejected_without_writing(self):
        for value in ({'enabled': 'yes'}, {'enabled': True, 'push_to_start_token': 'private\ntoken'},
                      {'enabled': True, 'dismissed': 1}, {'enabled': True, 'activity': []},
                      {'enabled': True, 'activity': {'id': 'id', 'session_id': 'invalid', 'push_token': '2' * 64, 'started_at': self.now}}):
            self.assertEqual((await self.sync(value)).status, 400)
        self.assertIsNone(self.stored())
        self.assertEqual((await self.sync(foreground='yes')).status, 400)
        self.assertEqual((await self.sync(history_sync=True)).status, 400)

    async def test_remote_start_uses_distinct_token_and_exact_contract(self):
        session = await self.start_remote()
        token, environment, delivery = self.live.sender.call_args.args
        self.assertEqual(token, '1' * 64)
        self.assertEqual(environment, 'production')
        aps = delivery['message']['aps']
        self.assertEqual(aps['event'], 'start')
        self.assertEqual(aps['attributes-type'], 'FlightLiveActivityAttributes')
        self.assertEqual(aps['attributes'], {'sessionID': session})
        self.assertEqual(aps['input-push-token'], 1)
        self.assertNotIn('sound', aps)
        self.assertEqual(aps['content-state']['schema'], 1)
        self.assertEqual(aps['content-state']['activeCount'], 1)
        self.assertEqual(aps['content-state']['flights'][0]['number'], 'LH194')
        self.assertEqual(aps['content-state']['updatedAt'], self.now - 20)
        self.assertEqual(aps['stale-date'], int(self.now - 20 + 180))
        note = notification(token, delivery)
        self.assertEqual(note.push_type, PushType.LIVEACTIVITY)
        self.assertEqual(note.priority, 10)
        self.assertLessEqual(len(json.dumps(note.message, ensure_ascii=False).encode()), 4096)
        await self.live.tick(self.now + 90)
        self.assertEqual(self.live.sender.await_count, 1, 'accepted start is not repeated while the update token arrives')
        self.comat.provider.lookup.assert_not_awaited()
        self.comat.sender.assert_not_awaited()

    async def test_registration_replaces_start_handoff_with_silent_updates(self):
        session = await self.start_remote()
        await self.register_activity(session)
        await self.live.tick(self.now + 1)
        token, _, delivery = self.live.sender.call_args.args
        self.assertEqual(token, '2' * 64)
        self.assertEqual(delivery['message']['aps']['event'], 'update')
        self.assertNotIn('alert', delivery['message']['aps'])
        self.assertNotIn('sound', delivery['message']['aps'])
        await self.live.tick(self.now + 120)
        self.assertEqual(self.live.sender.await_count, 2, 'unchanged stale content cannot heartbeat itself fresh')

    async def test_updates_throttle_eta_but_send_milestones_immediately(self):
        await self.register_activity()
        await self.live.tick(self.now)
        flight = dict(self.flight, _schedule=dict(self.flight['_schedule'], eta=self.now + 700))
        self.set_flights([flight])
        await self.live.tick(self.now + 10)
        self.assertEqual(self.live.sender.await_count, 1)
        await self.live.tick(self.now + 31)
        self.assertEqual(self.live.sender.await_count, 2)
        self.assertEqual(self.live.sender.call_args.args[2]['priority'], 5)
        flight['ata'] = self.now + 32
        flight['_live'] = dict(timestamp=self.now + 32)
        self.set_flights([flight])
        await self.live.tick(self.now + 32)
        self.assertEqual(self.live.sender.await_count, 3)
        self.assertEqual(self.live.sender.call_args.args[2]['priority'], 10)

    async def test_heartbeat_needs_advancing_source_confirmation(self):
        await self.register_activity()
        await self.live.tick(self.now)
        flight = dict(self.flight, _live=dict(timestamp=self.now + 10), _checked_at=self.now + 10)
        self.set_flights([flight])
        await self.live.tick(self.now + 30)
        self.assertEqual(self.live.sender.await_count, 1)
        await self.live.tick(self.now + 61)
        self.assertEqual(self.live.sender.await_count, 2)
        self.assertEqual(self.live.sender.call_args.args[2]['priority'], 5)
        self.set_flights([dict(flight, _checked_at=self.now + 200)])
        await self.live.tick(self.now + 200)
        self.assertEqual(self.live.sender.await_count, 2)

    async def test_pending_local_start_suppresses_remote_start_only_for_thirty_seconds(self):
        await self.sync({'enabled': True, 'push_to_start_token': '1' * 64}, foreground=True, activity_pending=True)
        await self.live.tick(self.now + 20)
        self.live.sender.assert_not_awaited()
        await self.live.tick(self.now + 31)
        self.live.sender.assert_awaited_once()

    async def test_pending_null_does_not_remove_remote_session(self):
        session = await self.start_remote()
        await self.sync({'enabled': True, 'activity': None}, activity_pending=True)
        self.assertEqual(self.stored()['session_id'], session)
        self.assertEqual(self.stored()['status'], 'awaiting_token')
        await self.register_activity(session)
        self.assertEqual(self.stored()['push_token'], '2' * 64)

    async def test_missing_optional_tokens_preserves_existing_registration(self):
        session = await self.start_remote()
        await self.register_activity(session)
        await self.sync({'enabled': True})
        self.assertEqual(self.stored()['push_token'], '2' * 64)
        self.assertEqual(self.stored()['push_to_start_token'], '1' * 64)

    async def test_token_rotation_during_delivery_cannot_acknowledge_new_destination(self):
        session = await self.register_activity()
        async def rotate(*args):
            await self.register_activity(session, token='3' * 64)
            return {'accepted': True}
        self.live.sender.side_effect = rotate
        await self.live.tick(self.now)
        self.assertEqual(self.stored()['push_token'], '3' * 64)
        self.assertEqual(self.stored()['last_sent'], 0)
        self.live.sender.side_effect = None
        await self.live.tick(self.now + 1)
        self.assertEqual(self.live.sender.call_args.args[0], '3' * 64)

    async def test_410_retires_activity_without_new_start_spam(self):
        session = await self.register_activity()
        self.live.sender.return_value = {'accepted': False, 'invalid_token': True}
        await self.live.tick(self.now)
        self.assertNotIn('push_token', self.stored())
        self.assertIn(session, self.stored()['retired'])
        await self.live.tick(self.now + 61)
        self.live.sender.assert_awaited_once()

    async def test_start_retries_are_bounded_and_survive_restart(self):
        await self.sync({'enabled': True, 'push_to_start_token': '1' * 64})
        self.live.sender.return_value = {'accepted': False, 'retryable': True}
        await self.live.tick(self.now)
        session = self.stored()['session_id']
        reopened = LiveActivities(self.comat)
        reopened.sender = self.live.sender
        await reopened.tick(self.now + 29)
        self.assertEqual(self.live.sender.await_count, 1)
        await reopened.tick(self.now + 30)
        await reopened.tick(self.now + 90)
        await reopened.tick(self.now + 500)
        self.assertEqual(self.live.sender.await_count, 3)
        self.assertEqual(self.stored()['session_id'], session)
        self.assertEqual(self.stored()['status'], 'start_failed')

    async def test_uncertain_start_is_never_blindly_repeated(self):
        await self.sync({'enabled': True, 'push_to_start_token': '1' * 64})
        self.live.sender.side_effect = asyncio.TimeoutError()
        await self.live.tick(self.now)
        reopened = LiveActivities(self.comat)
        reopened.sender = self.live.sender
        await reopened.tick(self.now + 600)
        self.assertEqual(self.live.sender.await_count, 1)
        self.assertEqual(self.stored()['status'], 'awaiting_token')

    async def test_disable_ends_with_no_sensitive_content(self):
        await self.register_activity()
        await self.live.tick(self.now)
        await self.sync({'enabled': False, 'activity': None})
        await self.live.tick(self.now + 1)
        aps = self.live.sender.call_args.args[2]['message']['aps']
        self.assertEqual(aps['event'], 'end')
        self.assertEqual(aps['content-state']['flights'], [])
        self.assertEqual(aps['dismissal-date'], int(self.now + 1))
        self.assertNotIn('push_token', self.stored())

    async def test_dismissal_prevents_remote_restart_until_monitoring_period_ends(self):
        session = await self.start_remote()
        await self.register_activity(session)
        await self.sync({'enabled': True, 'dismissed': True})
        await self.live.tick(self.now + 1)
        sent = self.live.sender.await_count
        await self.live.tick(self.now + 300)
        self.assertEqual(self.live.sender.await_count, sent)
        self.set_flights([])
        await self.live.tick(self.now + 301)
        self.set_flights([dict(self.flight, id='new-flight', number='LH196', fr24ID='new-leg')])
        await self.live.tick(self.now + 302)
        self.assertEqual(self.live.sender.call_args.args[2]['message']['aps']['event'], 'start')
        self.assertNotEqual(self.stored()['session_id'], session)

    async def test_deletion_ends_and_does_not_add_provider_watch(self):
        await self.register_activity()
        await self.live.tick(self.now)
        self.set_flights([])
        await self.live.tick(self.now + 1)
        aps = self.live.sender.call_args.args[2]['message']['aps']
        self.assertEqual(aps['event'], 'end')
        self.assertEqual(aps['content-state']['flights'], [])
        self.assertEqual(aps['dismissal-date'], int(self.now + 1))
        self.assertEqual(self.db.execute('SELECT watch FROM comat_devices WHERE id=?', (self.device,)).fetchone()[0], '[]')
        self.comat.provider.lookup.assert_not_awaited()
        self.comat.sender.assert_not_awaited()

    async def test_revocation_replaces_an_already_queued_final_end(self):
        await self.register_activity()
        await self.live.tick(self.now)
        flight = dict(self.flight, ata=self.now - 180, aibt=self.now - 10,
            aibt_position=dict(latitude=52.36507, longitude=13.5053, timestamp=self.now - 10))
        self.set_flights([flight])
        self.live.sender.return_value = {'accepted': False, 'retryable': True}
        await self.live.tick(self.now + 1)
        self.assertEqual(self.stored()['pending']['event'], 'end')
        self.comat.stand_access.return_value = None
        self.live.sender.return_value = {'accepted': True}
        await self.live.tick(self.now + 2)
        aps = self.live.sender.call_args.args[2]['message']['aps']
        self.assertEqual(aps['event'], 'end')
        self.assertEqual(aps['content-state']['flights'], [])
        self.assertEqual(aps['dismissal-date'], int(self.now + 2))
        self.assertEqual(self.live.sender.await_count, 3)

    async def test_full_unicode_start_payload_is_bounded_after_all_apns_envelope_fields(self):
        flights = [dict(self.flight, id='🚁' * 159 + str(i), number='✈' * 15 + str(i),
                        registration='🚁' * 16, origin='🚁' * 8, destination='🚁' * 8,
                        fr24ID=f'leg-{i}', _live={'timestamp': self.now - 30 + i},
                        _schedule={key: self.now + 100 for key in ('std', 'etd', 'sta', 'eta', 'eibt')})
                   for i in range(3)]
        self.set_flights(flights)
        await self.start_remote()
        aps = self.live.sender.call_args.args[2]['message']['aps']
        self.assertLessEqual(len(json.dumps({'aps': aps}, ensure_ascii=False).encode()), 4096)
        self.assertEqual(aps['content-state']['activeCount'], 3)
        self.assertGreater(len(aps['content-state']['flights']), 0)
        self.assertEqual(aps['stale-date'], int(min(row['updatedAt'] for row in aps['content-state']['flights']) + 180))

    async def test_oldest_visible_source_controls_activity_staleness(self):
        self.set_flights([self.flight, dict(self.flight, id='peer-flight', number='LH196', fr24ID='another-leg',
                                          _live={'timestamp': self.now - 600})])
        await self.start_remote()
        aps = self.live.sender.call_args.args[2]['message']['aps']
        self.assertEqual(aps['content-state']['updatedAt'], self.now - 20)
        self.assertEqual(aps['stale-date'], int(self.now - 600 + 180))

    async def test_revocation_or_removed_registration_cannot_publish_new_flight_data(self):
        await self.register_activity()
        await self.live.tick(self.now)
        self.comat.stand_access.return_value = None
        await self.live.tick(self.now + 1)
        aps = self.live.sender.call_args.args[2]['message']['aps']
        self.assertEqual(aps['event'], 'end')
        self.assertEqual(aps['content-state']['flights'], [])
        await self.live.tick(self.now + 100)
        self.assertEqual(self.live.sender.await_count, 2)
        self.db.execute('DELETE FROM comat_devices WHERE id=?', (self.device,)); self.db.commit()
        await self.live.tick(self.now + 101)
        self.assertIsNone(self.stored())

    async def test_approval_race_rechecks_credentials_before_sending(self):
        await self.register_activity()
        async def revoke(uid):
            self.db.execute('DELETE FROM comat_devices WHERE id=?', (self.device,)); self.db.commit()
            return {'uid': uid, 'administrator': False}
        self.comat.stand_access.side_effect = revoke
        await self.live.tick(self.now)
        self.assertEqual(self.live.sender.call_args.args[2]['message']['aps']['content-state']['flights'], [])

    async def test_aibt_without_stand_waits_for_real_coordinate_then_ends(self):
        await self.register_activity()
        flight = dict(self.flight, ata=self.now - 180, aibt=self.now - 10, aibt_source='FR24', gate='B13', stand='B13')
        self.set_flights([flight])
        await self.live.tick(self.now)
        aps = self.live.sender.call_args.args[2]['message']['aps']
        self.assertEqual(aps['event'], 'update')
        self.assertEqual(aps['content-state']['activeCount'], 1)
        self.assertIsNone(aps['content-state']['flights'][0]['stand'], 'gate or bare stand strings are not evidence')
        flight['aibt_position'] = dict(latitude=52.36507, longitude=13.5053, timestamp=flight['aibt'])
        self.set_flights([flight])
        await self.live.tick(self.now + 1)
        aps = self.live.sender.call_args.args[2]['message']['aps']
        self.assertEqual(aps['event'], 'end')
        self.assertTrue(aps['content-state']['ended'])
        self.assertEqual(aps['content-state']['activeCount'], 0)
        self.assertEqual(aps['content-state']['flights'][0]['stand'], 'B13')
        self.assertEqual(aps['dismissal-date'], int(self.now + 1 + 900))
        self.assertNotIn('stale-date', aps)

    async def test_aibt_without_coordinate_ends_after_fifteen_minutes(self):
        await self.register_activity()
        self.set_flights([dict(self.flight, ata=self.now - 1000, aibt=self.now - 899, aibt_source='FR24')])
        await self.live.tick(self.now)
        self.assertEqual(self.live.sender.call_args.args[2]['message']['aps']['event'], 'update')
        await self.live.tick(self.now + 2)
        self.assertEqual(self.live.sender.call_args.args[2]['message']['aps']['event'], 'end')

    async def test_live_delivery_does_not_take_normal_alarm_lock(self):
        await self.register_activity()
        async with self.comat.delivery_lock:
            await asyncio.wait_for(self.live.tick(self.now), 1)
        self.live.sender.assert_awaited_once()

    async def test_slow_device_cannot_block_a_colleagues_activity(self):
        await self.register_activity()
        peer = dict(self.db.execute('SELECT * FROM comat_devices WHERE id=?', (self.device,)).fetchone())
        peer.update(id=str(uuid4()), credential='c' * 64, token='b' * 64, firebase_uid='approved-peer')
        self.db.execute('INSERT INTO comat_devices (' + ','.join(peer) + ') VALUES (' + ','.join('?' for _ in peer) + ')', tuple(peer.values()))
        self.db.commit()
        self.live.synchronize(peer, dict(live_activity={'enabled': True, 'activity': dict(id='peer-activity',
            session_id=str(uuid4()), push_token='3' * 64, started_at=self.now)}),
            {'uid': 'approved-peer'}, self.now)
        self.comat.stand_access.side_effect = lambda uid: {'uid': uid}
        release, delivered = asyncio.Event(), asyncio.Event()
        async def send(token, environment, payload):
            if token == '2' * 64:
                await release.wait()
            else:
                delivered.set()
            return {'accepted': True}
        self.live.sender.side_effect = send
        task = asyncio.create_task(self.live.tick(self.now))
        try:
            await asyncio.wait_for(delivered.wait(), 1)
            self.assertFalse(task.done())
        finally:
            release.set()
            await task

    async def test_foreign_token_cannot_replace_another_device_identity(self):
        await self.sync({'enabled': True, 'push_to_start_token': '1' * 64})
        self.db.execute('UPDATE comat_live_activities SET firebase_uid=? WHERE device=?', ('another-identity', self.device))
        self.db.commit()
        self.assertEqual((await self.sync({'enabled': True, 'push_to_start_token': '1' * 64})).status, 403)


class LiveProjectionTests(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.flight = dict(id='id', number='LH194', reference=self.now, origin='FRA', destination='BER',
                           atd=self.now - 100, fr24ID='leg', _live={'timestamp': self.now - 20})

    def test_limit_order_count_and_completed_rows(self):
        flights = [dict(self.flight, id=f'id-{i}', number=f'LH{194+i}', fr24ID=f'leg-{i}') for i in range(6)]
        flights[-1]['ata'] = self.now - 10
        rows = project(flights, [], self.now)
        self.assertEqual(rows['activeCount'], 6)
        self.assertEqual(len(rows['flights']), 3)
        self.assertEqual(rows['flights'][0]['phase'], 'taxi')
        terminal = dict(self.flight, id='done', number='LH200', fr24ID='done', cancelled=True, _checked_at=self.now)
        rows = project(flights + [terminal], [], self.now)
        self.assertNotIn('cancelled', [row['phase'] for row in rows['flights']])

    def test_far_future_and_unknown_waiting_flights_do_not_remote_start(self):
        waiting = dict(id='future', number='LH194', reference=self.now + 8 * 3600,
                       _schedule={'std': self.now + 7 * 3600, 'sta': self.now + 8 * 3600})
        self.assertEqual(project([waiting], [], self.now)['activeCount'], 0)
        waiting['_schedule'] = {'std': self.now + 7100}
        self.assertEqual(project([waiting], [], self.now)['activeCount'], 1)
        waiting['_schedule'] = {'sta': self.now + 10700}
        self.assertEqual(project([waiting], [], self.now)['activeCount'], 1)
        waiting['_schedule'] = {}
        self.assertEqual(project([waiting], [], self.now)['activeCount'], 0)

    def test_actual_gps_time_wins_over_fresh_fetch_or_schedule_and_milestones(self):
        flight = dict(self.flight, _live={'timestamp': self.now - 600}, _checked_at=self.now,
                      _schedule_checked_at=self.now, _schedule_observed_at=self.now, _schedule={'eta': self.now + 180}, ata=self.now - 1)
        self.assertEqual(project([flight], [], self.now)['updatedAt'], self.now - 600)
        flight.pop('_live')
        self.assertEqual(project([flight], [], self.now)['updatedAt'], self.now)
        flight.pop('_schedule_observed_at')
        self.assertEqual(project([flight], [], self.now)['updatedAt'], 0)

    def test_newer_timetable_eta_wins_over_old_live_position_eta(self):
        flight = dict(self.flight, _live={'timestamp': self.now - 600, 'eta': self.now + 300},
                      _schedule_observed_at=self.now, _schedule={'eta': self.now + 100})
        self.assertEqual(project([flight], [], self.now)['flights'][0]['eta'], self.now + 100)

    def test_id_aliases_do_not_duplicate_one_occurrence(self):
        other = dict(self.flight, id='other-phone-id')
        state = project([self.flight, other], [], self.now)
        self.assertEqual(state['activeCount'], 1)

    def test_payload_row_contract_has_nullable_unix_values(self):
        row = project([self.flight], [], self.now)['flights'][0]
        self.assertEqual(set(row), set('id number registration origin destination phase eta eibt ata aibt etd atd sta std stand updatedAt departure'.split()))
        self.assertIsNone(row['aibt'])
        self.assertIsInstance(row['atd'], float)
        self.assertIs(row['departure'], False)

    def test_shared_ios_contract_fixture_matches_projection(self):
        fixture = json.loads((Path(__file__).parent / 'fixtures/live_activity_contract.json').read_text())
        for case in fixture['cases']:
            with self.subTest(case=case['name']):
                self.assertEqual(project(case['flights'], case['positions'], case['now']), case['contentState'])


if __name__ == '__main__':
    unittest.main()
