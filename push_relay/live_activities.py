"""Device-scoped ActivityKit delivery from committed flight snapshots only.

This worker never calls a flight provider and never takes the normal alarm
delivery lock. Tokens and transport receipts stay in its private SQLite row.
"""
import asyncio
import hashlib
import json
import math
import re
import time
from uuid import UUID, uuid4

from aiohttp import web
from aioapns import NotificationRequest, PushType


MAX_AGE = 8 * 3600
FINAL_AGE = 15 * 60
STALE_AFTER = 180
TOKEN = re.compile(r'[0-9a-f]{32,512}')
ATTRIBUTES_TYPE = 'FlightLiveActivityAttributes'


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def wire_size(message):
    # aioapns 4.0 retains json.dumps' default spaces on the HTTP/2 wire.
    return len(json.dumps(message, ensure_ascii=False, allow_nan=False).encode())


def bounded(value, limit):
    return ''.join(c for c in str(value or '') if c.isprintable())[:limit]


def date(value):
    from .comatalarm import stamp
    return stamp(value)


def signature(state, phases=False):
    fields = ('id', 'phase', 'stand', 'atd', 'ata', 'aibt') if phases else None
    rows = [{k: v for k, v in row.items() if k != 'updatedAt' and (fields is None or k in fields)}
            for row in state['flights']]
    return hashlib.sha256(encoded([state['activeCount'], state['ended'], rows]).encode()).hexdigest()


def flight_row(flight, positions, now):
    from .comatalarm import departure_from_ber, match_stand, previous_parking_ready
    from .aibt_recovery import position
    from .landing_alert import prelanding_refresh_candidate
    if (not isinstance(flight, dict) or not flight.get('id') or not flight.get('number')
            or flight.get('_arrival_recovery_only')):
        return None
    reference = date(flight.get('reference'))
    if reference is None or abs(now - reference) > 48 * 3600:
        return None
    schedule = flight.get('_schedule') if isinstance(flight.get('_schedule'), dict) else {}
    live = flight.get('_live') if isinstance(flight.get('_live'), dict) else {}
    times = {key: date(flight.get(key)) or date(schedule.get(key)) for key in ('std', 'etd', 'sta', 'eta', 'eibt', 'atd', 'ata', 'aibt')}
    # A cached position must not overwrite a newer successful timetable reply.
    if date(live.get('eta')) and (not times['eta'] or
            (date(live.get('timestamp')) or 0) >= (date(flight.get('_schedule_observed_at')) or 0)):
        times['eta'] = date(live['eta'])
    departure = departure_from_ber(flight)
    point = position(flight)
    stand = match_stand(point, positions) if point and not departure else None
    if departure and not times['atd'] and previous_parking_ready(flight):
        stand = match_stand(flight['_inbound']['aibt_position'], positions)
    # Attempt times and the worker's wall clock are not source confirmation.
    gps = [date(live.get('timestamp')), date(point.get('timestamp')) if point else None]
    observed = max([v for v in gps if v is not None and v <= now + 60] or [0])
    if not observed and schedule:
        confirmed = date(flight.get('_schedule_observed_at'))
        observed = confirmed if confirmed and confirmed <= now + 60 else 0
    terminal_at = None
    if flight.get('cancelled') or flight.get('diverted'):
        phase = 'cancelled' if flight.get('cancelled') else 'diverted'
        terminal_at = observed or date(flight.get('_checked_at')) or reference
        ongoing = False
    elif departure and times['atd']:
        phase, terminal_at, ongoing = 'departed', times['atd'], False
    elif times['aibt']:
        ongoing = not stand and now - times['aibt'] < FINAL_AGE
        phase = 'parked' if stand or ongoing else 'completed'
        terminal_at = times['aibt'] if stand else times['aibt'] + FINAL_AGE
    elif times['ata']:
        phase, ongoing = 'taxi', True
    elif times['atd']:
        marker = flight.get('_prelanding') or {}
        approach = (date(marker.get('observed_at')) or 0) >= now - STALE_AFTER
        phase = 'approach' if approach or prelanding_refresh_candidate(flight, now) else 'enroute'
        ongoing = True
    else:
        departing = times['etd'] or times['std']
        arriving = times['eta'] or times['sta']
        if not ((departing is not None and now - 3600 <= departing <= now + 2 * 3600)
                or (arriving is not None and now - 3600 <= arriving <= now + 3 * 3600)):
            return None
        phase, ongoing = 'waiting', True
    if not ongoing and (terminal_at is None or not -60 <= now - terminal_at < FINAL_AGE):
        return None
    row = dict(id=bounded(flight['id'], 160), number=bounded(flight['number'], 16),
               registration=bounded(flight.get('registration') or schedule.get('registration'), 16),
               origin=bounded(flight.get('origin') or schedule.get('origin'), 8),
               destination=bounded(flight.get('destination') or schedule.get('destination'), 8),
               phase=phase, stand=bounded(stand, 16) if stand else None,
               updatedAt=observed, departure=departure, **times)
    urgency = {'taxi': 0, 'parked': 0, 'approach': 1, 'enroute': 2, 'waiting': 3}.get(phase, 4)
    order = (0, urgency, times['eta'] or times['sta'] or reference, row['id']) if ongoing else (1, -(terminal_at or 0), 0, row['id'])
    return row, ongoing, order


def project(flights, positions, now):
    from .comatalarm import same_occurrence
    unique = []
    for flight in flights:
        if not isinstance(flight, dict):
            continue
        try:
            if any(same_occurrence(flight, old) for old in unique):
                continue
            unique.append(flight)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
    values = [value for flight in unique if (value := flight_row(flight, positions, now)) is not None]
    values.sort(key=lambda item: item[2])
    active = sum(value[1] for value in values)
    visible = [value for value in values if value[1]] if active else values
    rows = [value[0] for value in visible[:3]]
    return dict(schema=1, flights=rows, activeCount=active,
                updatedAt=max([row['updatedAt'] for row in rows] or [0]), ended=active == 0)


def notification(token, delivery):
    """The ActivityKit transport never adds ordinary alerts or sounds to updates."""
    return NotificationRequest(device_token=token, push_type=PushType.LIVEACTIVITY,
        priority=delivery['priority'], time_to_live=delivery['ttl'],
        collapse_key=delivery['collapse'], message=delivery['message'])


class LiveActivities:
    def __init__(self, comat):
        self.comat, self.db = comat, comat.db
        self.sender = None
        self.lock = asyncio.Lock()
        self.wakeup = asyncio.Event()
        self.db.execute('''CREATE TABLE IF NOT EXISTS comat_live_activities (
            device TEXT PRIMARY KEY, firebase_uid TEXT NOT NULL, environment TEXT NOT NULL,
            payload TEXT NOT NULL, modified REAL NOT NULL)''')
        self.db.commit()

    def _row(self, device_id):
        return self.db.execute('SELECT * FROM comat_live_activities WHERE device=?', (device_id,)).fetchone()

    def _save(self, device_id, state, now, prior=None, uid=None, environment=None):
        payload = encoded(state)
        with self.db:
            if prior is None:
                return bool(self.db.execute('INSERT OR IGNORE INTO comat_live_activities VALUES(?,?,?,?,?)',
                    (device_id, uid, environment, payload, now)).rowcount)
            return bool(self.db.execute('UPDATE comat_live_activities SET payload=?,modified=?,firebase_uid=?,environment=? WHERE device=? AND payload=?',
                (payload, now, uid or prior['firebase_uid'], environment or prior['environment'], device_id, prior['payload'])).rowcount)

    @staticmethod
    def metadata(state):
        status = state.get('status', 'idle')
        if not state.get('enabled'):
            status = 'disabled'
        elif state.get('dismissed'):
            status = 'dismissed'
        return dict(enabled=bool(state.get('enabled')), session_id=state.get('session_id') or None,
                    status=status, registered=bool(state.get('push_token') and state.get('activity_id')),
                    remote_start_ready=bool(state.get('push_to_start_token')))

    def synchronize(self, device, body, access, now):
        if not access or access['uid'] != device['firebase_uid']:
            raise web.HTTPForbidden(text='Firebase device approval required for live activities')
        incoming = body.get('live_activity')
        if not isinstance(incoming, dict) or type(incoming.get('enabled')) is not bool:
            raise ValueError('Invalid live activity configuration')
        for key in ('foreground', 'activity_pending'):
            if key in body and type(body[key]) is not bool:
                raise ValueError('Invalid live activity lifecycle')
        if 'dismissed' in incoming and type(incoming['dismissed']) is not bool:
            raise ValueError('Invalid live activity dismissal')
        start = incoming.get('push_to_start_token')
        if start is not None and (not isinstance(start, str) or not TOKEN.fullmatch(start)):
            raise ValueError('Invalid live activity start token')
        activity = incoming.get('activity')
        if activity is not None:
            if not isinstance(activity, dict):
                raise ValueError('Invalid live activity')
            identifier, token, begun = activity.get('id'), activity.get('push_token'), activity.get('started_at')
            if (not isinstance(identifier, str) or not 1 <= len(identifier) <= 160
                    or any(not c.isprintable() for c in identifier)
                    or not isinstance(token, str) or not TOKEN.fullmatch(token)
                    or not isinstance(begun, (float, int)) or isinstance(begun, bool)
                    or not math.isfinite(begun) or not now - MAX_AGE <= begun <= now + 60):
                raise ValueError('Invalid live activity registration')
            try:
                session = str(UUID(activity['session_id']))
            except (KeyError, TypeError, ValueError, AttributeError):
                raise ValueError('Invalid live activity session') from None
            activity = dict(id=identifier, push_token=token, started_at=begun, session_id=session)
        prior = self._row(device['id'])
        state = json.loads(prior['payload']) if prior else dict(enabled=False, status='idle', retired=[])
        if prior and prior['firebase_uid'] != access['uid']:
            raise web.HTTPForbidden(text='Live activity belongs to another device identity')
        for other in self.db.execute('SELECT device,firebase_uid,payload FROM comat_live_activities WHERE device<>?', (device['id'],)):
            saved = json.loads(other['payload'])
            if ((start and start == saved.get('push_to_start_token')) or
                    (activity and activity['push_token'] == saved.get('push_token'))):
                if other['firebase_uid'] != access['uid']:
                    raise web.HTTPConflict(text='Live activity token belongs to another device identity')
        if activity and activity['session_id'] in state.get('retired', []):
            raise web.HTTPConflict(text='Live activity session already ended')
        was_enabled = state.get('enabled', False)
        state['enabled'] = incoming['enabled']
        if start is not None:
            state['push_to_start_token'] = start
        state['foreground_until'] = now + 30 if body.get('foreground') else 0
        state['activity_pending'] = bool(body.get('activity_pending'))
        if state['enabled'] and not was_enabled:
            state.update(dismissed=False, had_ongoing=False, status='idle')
        if incoming.get('dismissed'):
            state['dismissed'] = True
        if activity:
            previous = state.get('session_id')
            changed = previous != activity['session_id'] or state.get('push_token') != activity['push_token']
            if previous and previous != activity['session_id']:
                state['retired'] = (state.get('retired', []) + [previous])[-4:]
            started = min(state.get('started_at') or activity['started_at'], activity['started_at']) if previous == activity['session_id'] else activity['started_at']
            state.update(session_id=activity['session_id'], activity_id=activity['id'],
                         push_token=activity['push_token'], started_at=started, status='active')
            if changed:
                state.pop('pending', None)
                state['last_signature'] = ''
                state['last_sent'] = 0
        elif ('activity' in incoming and not body.get('activity_pending')
                and state['enabled'] and not state.get('dismissed')):
            state.pop('push_token', None)
            state.pop('activity_id', None)
            state.pop('pending', None)
            state['status'] = 'dismissed' if state.get('dismissed') else 'ended'
        if not state['enabled']:
            state.pop('push_to_start_token', None)
            if state.get('pending', {}).get('event') == 'start':
                state.pop('pending', None)
        self._save(device['id'], state, now, prior, access['uid'], device['environment'])
        self.wakeup.set()
        return dict(live_activity_supported=True, live_activity=self.metadata(state))

    def _positions(self, device):
        from .comatalarm import unprotect_index
        return self.comat.stand_model.positions() if self.comat.stand_model.ready else unprotect_index(device['stand_index'])

    def _project(self, device, now):
        flights = json.loads(device['watch'])
        return project([f for f in flights if isinstance(f, dict)
                        and not self.comat.shared_monitoring.removed(f)
                        and not self.comat.monitor.operator.removed(f)], self._positions(device), now)

    @staticmethod
    def _retire(state):
        session = state.get('session_id')
        if session and session not in state.get('retired', []):
            state['retired'] = (state.get('retired', []) + [session])[-4:]
        state.pop('push_token', None)
        state.pop('activity_id', None)
        state.pop('pending', None)
        state['status'] = 'ended'

    def _queue(self, device_id, state, content, event, now, priority=5, private_end=False):
        timestamp = max(int(now), int(state.get('last_timestamp', 0)) + 1)
        state['last_timestamp'] = timestamp
        if event == 'end':
            content = dict(content, ended=True, activeCount=0)
        aps = dict(timestamp=timestamp, event=event, **{'content-state': content})
        if event != 'end':
            aps['stale-date'] = int(min([row['updatedAt'] for row in content['flights']] or [0]) + STALE_AFTER)
        if event == 'start':
            aps.update({'attributes-type': ATTRIBUTES_TYPE, 'attributes': {'sessionID': state['session_id']},
                        'input-push-token': 1,
                        'alert': {'title': 'ComatAlarm', 'body': 'Die Flugüberwachung ist live verfügbar.'}})
        elif event == 'end':
            aps['dismissal-date'] = int(now if private_end or not content['flights'] else now + FINAL_AGE)
        message = {'aps': aps}
        while wire_size(message) > 4096 and len(content['flights']) > 1:
            rows = content['flights'][:-1]
            content = dict(content, flights=rows, updatedAt=max(row['updatedAt'] for row in rows))
            aps['content-state'] = content
            if event != 'end':
                aps['stale-date'] = int(min(row['updatedAt'] for row in rows) + STALE_AFTER)
        if wire_size(message) > 4096:
            raise ValueError('Live activity payload exceeds APNs limit')
        old = state.get('pending') or {}
        state['pending'] = dict(id=str(uuid4()), event=event, token=state.get('push_to_start_token') if event == 'start' else state.get('push_token'),
            message=message, priority=priority, ttl=60 if event == 'start' else 300 if event == 'end' else 60,
            collapse=hashlib.sha256((device_id + ':' + state['session_id']).encode()).hexdigest(),
            attempts=0, next_at=now if priority == 10 else max(now, old.get('next_at', 0)),
            signature=signature(content), phases=signature(content, True))
        state['status'] = 'start_pending' if event == 'start' else 'ending' if event == 'end' else 'active'

    async def tick(self, now=None):
        now = time.time() if now is None else now
        async with self.lock:
            slots = asyncio.Semaphore(4)
            async def deliver(record):
                async with slots:
                    try:
                        await self._device(record['device'], now)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        # Neither raw tokens nor request/error bodies are diagnostics.
                        self.comat.monitor.record('error', 'Live-Anzeige wird beim nächsten Zyklus erneut geprüft', now=now)
            # A slow APNs destination cannot hold the other colleagues' updates.
            await asyncio.gather(*(deliver(record) for record in
                self.db.execute('SELECT device FROM comat_live_activities').fetchall()))

    async def _device(self, device_id, now):
        prior = self._row(device_id)
        if prior is None:
            return
        state = json.loads(prior['payload'])
        device = self.db.execute('SELECT * FROM comat_devices WHERE id=?', (device_id,)).fetchone()
        identity = (device['credential'], device['firebase_uid']) if device else None
        access = await self.comat.stand_access(device['firebase_uid']) if device and device['firebase_uid'] else None
        current = self.db.execute('SELECT * FROM comat_devices WHERE id=?', (device_id,)).fetchone()
        latest = self._row(device_id)
        if latest is None or latest['payload'] != prior['payload']:
            return
        if current and (current['credential'], current['firebase_uid']) != identity:
            return
        approved = bool(current and access and access['uid'] == current['firebase_uid'] == prior['firebase_uid'])
        content = self._project(current, now) if approved else dict(schema=1, flights=[], activeCount=0, updatedAt=0, ended=True)
        ongoing = content['activeCount'] > 0
        private_end = not approved or not state.get('enabled') or state.get('dismissed')
        if not ongoing:
            state['had_ongoing'] = False
            if approved and state.get('dismissed'):
                state['dismissed'] = False  # The user dismissal covers this monitoring period only.
        if state.get('push_token'):
            ending = private_end or not ongoing or now - state.get('started_at', now) >= MAX_AGE - 30
            if ending:
                # Deletion clears the old display immediately. Confirmed terminal
                # rows are retained by project() for the final fifteen minutes.
                final = content
                if private_end:
                    final = dict(schema=1, flights=[], activeCount=0, updatedAt=0, ended=True)
                pending = state.get('pending') or {}
                expected = dict(final, ended=True, activeCount=0)
                if (pending.get('event') != 'end' or pending.get('signature') != signature(expected)):
                    self._queue(device_id, state, final, 'end', now, 10, private_end)
            else:
                state['had_ongoing'] = True
                semantic = signature(content)
                milestone = signature(content, True) != state.get('last_phases')
                elapsed = now - state.get('last_sent', 0)
                fresh = content['updatedAt'] > (state.get('last_state') or {}).get('updatedAt', 0)
                changed = semantic != state.get('last_signature')
                if (changed and (milestone or elapsed >= 30)) or (fresh and elapsed >= 60):
                    pending = state.get('pending') or {}
                    if pending.get('signature') != semantic or (fresh and not pending):
                        self._queue(device_id, state, content, 'update', now, 10 if milestone else 5)
        else:
            if private_end or not ongoing:
                awaiting = state.get('status') in ('awaiting_token', 'ending')
                state.pop('pending', None)
                if awaiting and now - state.get('started_at', now) < MAX_AGE:
                    state['status'] = 'ending'
                elif state.get('session_id'):
                    self._retire(state)
            elif state.get('foreground_until', 0) > now:
                pass  # The app has a bounded opportunity to start locally.
            elif state.get('status') in ('awaiting_token', 'ending'):
                if now - state.get('started_at', now) >= MAX_AGE:
                    self._retire(state)
                state['had_ongoing'] = True
            elif not state.get('had_ongoing'):
                previous = state.get('session_id')
                if previous:
                    state['retired'] = (state.get('retired', []) + [previous])[-4:]
                state.update(session_id=str(uuid4()), started_at=now, had_ongoing=True, last_signature='', last_sent=0)
                if state.get('push_to_start_token'):
                    self._queue(device_id, state, content, 'start', now, 10)
                else:
                    state['status'] = 'waiting_for_activity'
            elif state.get('status') == 'waiting_for_activity' and state.get('push_to_start_token'):
                self._queue(device_id, state, content, 'start', now, 10)
        if not self._save(device_id, state, now, prior):
            return
        if not current and not state.get('push_token'):
            with self.db:
                self.db.execute('DELETE FROM comat_live_activities WHERE device=?', (device_id,))
            return
        pending = state.get('pending')
        if not pending or pending['next_at'] > now or not pending.get('token') or self.sender is None:
            return
        if pending['event'] == 'start' and (not approved or not state.get('enabled') or state.get('dismissed')
                or state.get('foreground_until', 0) > now or state.get('status') == 'awaiting_token'):
            return
        pending['attempts'] += 1
        # Persist an uncertain start before network I/O. Restarting after a crash
        # must not blindly send another push-to-start notification.
        pending['next_at'] = now + 30 * min(pending['attempts'], 4)
        if pending['event'] == 'start':
            state['status'] = 'awaiting_token'
            pending['next_at'] = now + MAX_AGE
        record = self._row(device_id)
        if not self._save(device_id, state, now, record):
            return
        try:
            result = await self.sender(pending['token'], prior['environment'], pending)
            result = dict(accepted=result, retryable=not result) if isinstance(result, bool) else result
            if not isinstance(result, dict):
                result = {}
        except asyncio.CancelledError:
            raise
        except Exception:
            result = {}  # Unknown transport outcome: never blindly restart.
        record = self._row(device_id)
        if record is None:
            return
        latest = json.loads(record['payload'])
        if (latest.get('pending') or {}).get('id') != pending['id']:
            return  # Token rotation, dismissal or a newer session won the race.
        if result.get('accepted'):
            latest.update(last_sent=now, last_state=pending['message']['aps']['content-state'],
                          last_signature=pending['signature'], last_phases=pending['phases'])
            latest.pop('pending', None)
            latest['status'] = 'awaiting_token' if pending['event'] == 'start' else 'active'
            if pending['event'] == 'end':
                self._retire(latest)
        elif result.get('invalid_token'):
            if pending['event'] == 'start':
                latest.pop('push_to_start_token', None)
                latest.pop('pending', None)
                latest['status'] = 'start_failed'
            else:
                self._retire(latest)
        elif pending['event'] == 'start':
            if result.get('retryable') and pending['attempts'] < 3:
                latest['pending']['next_at'] = now + 30 * pending['attempts']
                latest['status'] = 'start_pending'
            elif result.get('retryable') or result.get('permanent'):
                latest.pop('pending', None)
                latest['status'] = 'start_failed'
        elif result.get('permanent') or pending['attempts'] >= 5:
            if pending['event'] == 'end' or result.get('permanent'):
                self._retire(latest)
            else:
                latest['pending'].update(attempts=0, next_at=now + 300)
        self._save(device_id, latest, now, record)

    async def run(self):
        while True:
            self.wakeup.clear()
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.comat.monitor.record('error', 'Live-Anzeige wird beim nächsten Zyklus erneut geprüft')
            try:
                await asyncio.wait_for(self.wakeup.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass
