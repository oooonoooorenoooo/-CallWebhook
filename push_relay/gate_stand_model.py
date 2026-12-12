"""Independent BER arrival-gate learner using real, leg-bound arrival evidence.

Old stand forecasts and client-supplied stands never enter this model. Every
confirmed destination is retained, including positions outside B01..B16.
"""
import copy
import hashlib
import json
import math
import re
import time
import unicodedata
from datetime import datetime
from zoneinfo import ZoneInfo
from aiohttp import web
from .squawk import identifier, seconds
from .stand_model import coordinate
from .flight_schedule import ber_schedule, flight_number, registration_key

BERLIN = ZoneInfo('Europe/Berlin')
WINDOW = 90 * 86400
SCHEMA = 'comatalarm.gate-stand-model.v1'
METHOD = 'ber_arrival_gate_v1'
POSITION_SOURCES = frozenset(('fr24_event', 'fr24_gate_reference', 'fr24_historic',
                              'fr24_track', 'flightaware_track', 'adsb_lol', 'opensky'))
ACTUAL_SOURCES = frozenset(('FR24', 'FlightAware', 'FlightStats'))
COORDINATE_EVIDENCE = '_aibt_coordinate_evidence'
FIELDS = ('ber_arrival_gate_evidence', '_gate_stand_estimate', '_gate_stand_evaluated_at', '_gate_stand_model_revision', COORDINATE_EVIDENCE)
PRIVATE_POSITION = '_gate_model_position'


def day(value):
    try:
        return datetime.fromtimestamp(value, BERLIN).date().isoformat()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def label(value, limit=64):
    if (not isinstance(value, str) or not 0 < len(value) <= limit
            or any(unicodedata.category(c) in ('Cc', 'Cf') for c in value)):
        return None
    value = value.strip().upper()
    return value if value and value not in ('-', '--', '—', 'NULL', 'NONE', 'N/A') else None


def gate_label(value):
    value = label(value, 32)
    return value if value and re.fullmatch(r'[A-Z][0-9]{1,3}[A-Z]?', value) else None


def reference_day(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        return None
    try:
        return value if datetime.fromisoformat(value).date().isoformat() == value else None
    except ValueError:
        return None


def evidence(value, flight, now=None):
    if not isinstance(value, dict) or not identifier(flight.get('fr24ID')):
        return None
    expected = dict(fr24_id=flight['fr24ID'], flight_number=flight_number(flight.get('number')),
                    reference_day=day(flight.get('reference')), origin=flight.get('origin'), destination='BER')
    if (flight.get('destination') != 'BER' or not expected['origin'] or expected['origin'] == 'BER'
            or not expected['flight_number'] or not expected['reference_day'] or value.get('source') != 'BER'
            or any(value.get(k) != v for k, v in expected.items())):
        return None
    observed, gate = seconds(value.get('observed_at')), gate_label(value.get('gate'))
    if observed is None or gate is None or (now is not None and observed > now+60):
        return None
    registration = registration_key(value.get('registration'))
    if registration and registration_key(flight.get('registration')) and registration != registration_key(flight['registration']):
        return None
    result = dict(expected, gate=gate, source='BER', observed_at=observed)
    if registration:
        result['registration'] = registration
    return result


def ber_evidence(rows, flight, observed_at):
    """Strictly select the same arrival from an already requested BER response."""
    if not isinstance(rows, list) or not identifier(flight.get('fr24ID')):
        return None
    matches, occurrences = {}, set()
    for row in rows:
        if not isinstance(row, dict) or row.get('is_departure') is True:
            continue
        aliases = [row.get('flight_number'), row.get('operating_flight_number')]
        aliases += row.get('code_shares') if isinstance(row.get('code_shares'), list) else []
        if flight_number(flight.get('number')) not in {flight_number(x) for x in aliases}:
            continue
        schedule = ber_schedule(row, False)
        if (schedule.get('origin') != flight.get('origin') or schedule.get('destination') != 'BER'
                or flight.get('destination') != 'BER' or flight.get('origin') in (None, '', 'BER')
                or day(schedule.get('sta')) != day(flight.get('reference'))):
            continue
        registration = registration_key(schedule.get('registration'))
        expected = registration_key(flight.get('registration'))
        if expected and registration and registration != expected:
            continue
        occurrences.add((schedule['sta'], registration or expected))
        candidate = evidence(dict(fr24_id=flight['fr24ID'], flight_number=flight_number(flight['number']),
            reference_day=day(flight['reference']), origin=flight['origin'], destination='BER',
            gate=schedule.get('arrival_gate'), source='BER', observed_at=observed_at,
            registration=registration), flight, observed_at)
        if candidate:
            matches[(schedule['sta'], registration, candidate['gate'])] = candidate
    return next(iter(matches.values())) if len(occurrences) == 1 and len(matches) == 1 else None


def qualified_gate(flight, now):
    value = evidence(flight.get('ber_arrival_gate_evidence'), flight, now)
    aibt, ata = seconds(flight.get('aibt')), seconds(flight.get('ata'))
    if (not value or not aibt or flight.get('aibt_source') not in ACTUAL_SOURCES
            or aibt > now or not aibt-1800 <= value['observed_at'] <= aibt+900
            or (ata and value['observed_at'] < ata)):
        return None
    return value


def coordinate_evidence(flight, value):
    """Presence survives sanitization, but belongs to exactly one actual event."""
    aibt = seconds(flight.get('aibt'))
    if (not isinstance(value, dict) or not identifier(flight.get('fr24ID')) or not aibt
            or value.get('fr24_id') != flight['fr24ID'] or seconds(value.get('aibt')) != aibt):
        return None
    return dict(fr24_id=flight['fr24ID'], aibt=aibt)


def merge_coordinate_evidence(target, *sources):
    marker = coordinate_evidence(target, target.get(COORDINATE_EVIDENCE))
    for source in sources or (target,):
        if not isinstance(source, dict):
            continue
        marker = coordinate_evidence(target, source.get(COORDINATE_EVIDENCE)) or marker
        if isinstance(source.get('aibt_position'), dict):
            # Sparse provider changes use the resolved event identity. Full old
            # records retain theirs and cannot rebind an old point to a new AIBT.
            raw = dict(fr24_id=source.get('fr24ID', target.get('fr24ID')),
                       aibt=source.get('aibt', target.get('aibt')))
            marker = coordinate_evidence(target, raw) or marker
    target.pop(COORDINATE_EVIDENCE, None)
    if marker:
        target[COORDINATE_EVIDENCE] = marker
    return target


def has_coordinate_evidence(flight):
    return (isinstance(flight.get('aibt_position'), dict)
            or coordinate_evidence(flight, flight.get(COORDINATE_EVIDENCE)) is not None)


def provider_position(flight, now):
    """Called only where the provider pipeline obtained a real event/position."""
    point, aibt, ata = flight.get('aibt_position'), seconds(flight.get('aibt')), seconds(flight.get('ata'))
    if (not identifier(flight.get('fr24ID')) or not aibt or flight.get('aibt_source') not in ACTUAL_SOURCES
            or aibt > now+60 or not coordinate(point)
            or not seconds(point.get('timestamp')) or abs(point['timestamp']-aibt) > 60
            or (ata and (aibt < ata or point['timestamp'] < ata))
            or point.get('source') not in POSITION_SOURCES):
        return None
    return dict(fr24_id=flight['fr24ID'], aibt=aibt,
                **{k: point[k] for k in ('latitude', 'longitude', 'timestamp', 'source')})


def mark_provider_position(values, flight, now):
    resolved = dict(flight, **values)
    if isinstance(values.get('aibt_position'), dict):
        merge_coordinate_evidence(resolved, values)
        if COORDINATE_EVIDENCE in resolved:
            values[COORDINATE_EVIDENCE] = resolved[COORDINATE_EVIDENCE]
    point = provider_position(resolved, now)
    if point and values.get('aibt_position'):
        values[PRIVATE_POSITION] = point
    return values


def sanitize_pair(value, now):
    if not isinstance(value, dict) or not identifier(value.get('fr24_id')):
        return None
    aibt, observed, gps = (seconds(value.get(k)) for k in ('aibt', 'gate_observed_at', 'position_timestamp'))
    gate, stand = gate_label(value.get('arrival_gate')), label(value.get('stand'))
    reference = reference_day(value.get('reference_day'))
    if (not aibt or not now-WINDOW <= aibt <= now or not observed or not aibt-1800 <= observed <= aibt+900
            or observed > now+60 or not gps or abs(gps-aibt) > 60 or not coordinate(value)
            or not gate or not stand or value.get('position_source') not in POSITION_SOURCES
            or not flight_number(value.get('flight_number')) or not reference):
        return None
    result = dict(fr24_id=value['fr24_id'], flight_number=flight_number(value['flight_number']),
                  reference_day=reference, arrival_gate=gate, stand=stand, aibt=aibt,
                  latitude=value['latitude'], longitude=value['longitude'], position_timestamp=gps,
                  position_source=value['position_source'], gate_observed_at=observed)
    if value.get('conflicted') is True:
        gates = value.get('conflict_gates')
        gates = gates if isinstance(gates, list) else []
        result.update(conflicted=True, conflict_gates=sorted({gate, *(g for g in (gate_label(v) for v in gates) if g)})[:16])
    return result


def merge_pair(old, incoming):
    if old is None:
        return dict(incoming)
    result = dict(old)
    same_actual = (old['reference_day'] == incoming['reference_day'] and old['stand'] == incoming['stand']
                   and abs(old['aibt']-incoming['aibt']) <= 60)
    if not same_actual or old.get('conflicted') or incoming.get('conflicted'):
        gates = {old['arrival_gate'], incoming['arrival_gate'],
                 *old.get('conflict_gates', []), *incoming.get('conflict_gates', [])}
        result.update(conflicted=True, conflict_gates=sorted(gates)[:16])
    elif incoming['gate_observed_at'] > old['gate_observed_at']:
        # A few metres of real GPS variation on the same confirmed stand are
        # normal. Keep the original measured point; only correct the gate.
        if old['aibt']-1800 <= incoming['gate_observed_at'] <= old['aibt']+900:
            result.update(arrival_gate=incoming['arrival_gate'], gate_observed_at=incoming['gate_observed_at'])
        else:
            result = dict(incoming)  # Keep a complete original event at the window boundary.
    elif incoming['gate_observed_at'] == old['gate_observed_at'] and incoming['arrival_gate'] != old['arrival_gate']:
        result.update(conflicted=True, conflict_gates=sorted({old['arrival_gate'], incoming['arrival_gate']}))
    return result


def merge_records(target, *sources, now=None, private=False):
    """Gate and estimate each use their own evidence/evaluation timestamps."""
    sources = sources or (target,)
    merge_coordinate_evidence(target, *sources)
    best_gate, best_eval, best_estimate, best_revision, proof = None, None, None, None, None
    for source in sources:
        if not isinstance(source, dict) or source.get('fr24ID', target.get('fr24ID')) != target.get('fr24ID'):
            continue
        gate = evidence(source.get('ber_arrival_gate_evidence'), target, now)
        if gate and (best_gate is None or gate['observed_at'] > best_gate['observed_at']):
            best_gate = gate
        evaluated = seconds(source.get('_gate_stand_evaluated_at'))
        revision = source.get('_gate_stand_model_revision')
        if (evaluated and isinstance(revision, str) and 0 < len(revision) <= 100
                and (now is None or evaluated <= now+60)
                and (best_eval is None or evaluated > best_eval
                     or (evaluated == best_eval and source.get('_gate_stand_estimate') is None))):
            best_eval, best_estimate = evaluated, None
            best_revision = revision
            value = source.get('_gate_stand_estimate')
            if (isinstance(value, dict) and value.get('method') == METHOD
                    and value.get('fr24_id') == target.get('fr24ID') and gate_label(value.get('arrival_gate'))
                    and isinstance(value.get('stand'), str) and re.fullmatch(r'B(?:0[1-9]|1[0-6])', value['stand'])
                    and type(value.get('sample_count')) is int and value['sample_count'] >= 5
                    and type(value.get('day_count')) is int and value['day_count'] >= 2
                    and seconds(value.get('calculated_at')) and value['calculated_at'] <= evaluated
                    and value.get('model_revision') == revision):
                best_estimate = {k: value[k] for k in ('method','fr24_id','arrival_gate','stand','sample_count',
                                                     'day_count','calculated_at','model_revision')}
        if private:
            candidate = source.get(PRIVATE_POSITION)
            actual = provider_position(target, now if now is not None else time.time())
            if actual and candidate == actual:
                proof = actual
    target.pop('ber_arrival_gate_evidence', None)
    if best_gate:
        target['ber_arrival_gate_evidence'] = best_gate
    for field in ('_gate_stand_estimate', '_gate_stand_evaluated_at', '_gate_stand_model_revision'):
        target.pop(field, None)
    if best_eval is not None:
        if (has_coordinate_evidence(target) or not qualified_gate(target, now if now is not None else time.time())
                or (best_estimate and best_gate['gate'] != best_estimate['arrival_gate'])):
            best_estimate = None
        target.update(_gate_stand_estimate=best_estimate, _gate_stand_evaluated_at=best_eval,
                      _gate_stand_model_revision=best_revision)
    if private:
        target.pop(PRIVATE_POSITION, None)
        if proof:
            target[PRIVATE_POSITION] = proof
    return target


class GateStandModel:
    def __init__(self, db, encrypt, decrypt):
        self.db, self.encrypt = db, encrypt
        db.execute('CREATE TABLE IF NOT EXISTS comat_gate_stand_models (airport TEXT PRIMARY KEY, payload TEXT NOT NULL)')
        stored = db.execute("SELECT payload FROM comat_gate_stand_models WHERE airport='BER'").fetchone()
        values = decrypt(stored[0]) if stored else {}
        self.pairs = values.get('pairs', []) if isinstance(values, dict) and isinstance(values.get('pairs'), list) else []

    def save(self):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO comat_gate_stand_models VALUES(?,?)',
                            ('BER', self.encrypt(dict(pairs=self.pairs))))

    def current(self, now):
        by_id = {}
        for value in self.pairs:
            pair = sanitize_pair(value, now)
            if pair:
                by_id[pair['fr24_id']] = merge_pair(by_id.get(pair['fr24_id']), pair)
        pairs = sorted(by_id.values(), key=lambda p: p['fr24_id'])
        if pairs != self.pairs:
            self.pairs = pairs
            self.save()
        return pairs

    def metadata(self, now=None):
        now = time.time() if now is None else now
        pairs = self.current(now)
        revision = 'v1:' + hashlib.sha256(json.dumps(pairs, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        return dict(schema=SCHEMA, revision=revision, count=len(pairs), window_days=90,
                    minimum_samples=5, minimum_days=2)

    def learn(self, flight, positions, match, now):
        gate = qualified_gate(flight, now)
        actual = provider_position(flight, now)
        if (not gate or not actual or flight.get(PRIVATE_POSITION) != actual
                or flight.get('cancelled') or flight.get('diverted')):
            return
        stand = match(actual, positions)
        if not stand:
            return
        candidate = sanitize_pair(dict(fr24_id=flight['fr24ID'], flight_number=gate['flight_number'],
            reference_day=gate['reference_day'], arrival_gate=gate['gate'], stand=stand, aibt=actual['aibt'],
            latitude=actual['latitude'], longitude=actual['longitude'], position_timestamp=actual['timestamp'],
            position_source=actual['source'], gate_observed_at=gate['observed_at']), now)
        if candidate is None:
            return
        pairs = {p['fr24_id']: p for p in self.current(now)}
        combined = merge_pair(pairs.get(candidate['fr24_id']), candidate)
        if pairs.get(candidate['fr24_id']) != combined:
            pairs[candidate['fr24_id']] = combined
            self.pairs = sorted(pairs.values(), key=lambda p: p['fr24_id'])
            self.save()

    def apply(self, flight, positions, now, match, *, learn=False):
        if learn:
            self.learn(flight, positions, match, now)
        gate, estimate = qualified_gate(flight, now), None
        if not seconds(flight.get('aibt')) and '_gate_stand_evaluated_at' not in flight:
            return flight
        meta = self.metadata(now)
        if (gate and not has_coordinate_evidence(flight)
                and not flight.get('cancelled') and not flight.get('diverted')):
            pairs = self.current(now)
            blocked = any(p.get('conflicted') and gate['gate'] in p.get('conflict_gates', [p['arrival_gate']]) for p in pairs)
            occurrences = {}
            for pair in pairs:
                occurrences.setdefault((pair['flight_number'], pair['reference_day']), []).append(pair)
            for rows in occurrences.values():
                conflicting = (len({p['stand'] for p in rows}) > 1
                               or max(p['aibt'] for p in rows)-min(p['aibt'] for p in rows) > 60)
                if conflicting and any(gate['gate'] == p['arrival_gate']
                        or gate['gate'] in p.get('conflict_gates', []) for p in rows):
                    blocked = True
            matching = [p for p in pairs if p['arrival_gate'] == gate['gate'] and not p.get('conflicted')]
            stands, movements = {p['stand'] for p in matching}, {}
            for pair in matching:  # Stable FRID order chooses one original day per movement.
                movements.setdefault((pair['flight_number'], pair['reference_day']), pair)
            days = {day(p['aibt']) for p in movements.values()}
            if not blocked and len(movements) >= 5 and len(days) >= 2 and len(stands) == 1:
                stand = next(iter(stands))
                if re.fullmatch(r'B(?:0[1-9]|1[0-6])', stand):
                    estimate = dict(method=METHOD, fr24_id=flight['fr24ID'], arrival_gate=gate['gate'], stand=stand,
                                    sample_count=len(movements), day_count=len(days), model_revision=meta['revision'])
        old = flight.get('_gate_stand_estimate')
        comparable = {k: v for k, v in old.items() if k != 'calculated_at'} if isinstance(old, dict) else None
        if (comparable != estimate or '_gate_stand_evaluated_at' not in flight
                or flight.get('_gate_stand_model_revision') != meta['revision']):
            if estimate:
                estimate['calculated_at'] = now
            flight.update(_gate_stand_estimate=estimate, _gate_stand_evaluated_at=now,
                          _gate_stand_model_revision=meta['revision'])
        return flight

    def read(self, body, now):
        offset, revision = body.get('offset', 0), body.get('revision', '')
        if type(offset) is not int or not 0 <= offset <= 100000 or not isinstance(revision, str) or len(revision) > 100:
            raise web.HTTPBadRequest(text='Invalid gate model page')
        meta = self.metadata(now)
        result = dict(meta, pairs=[], next_offset=None, unchanged=False)
        if offset and revision != meta['revision']:
            raise web.HTTPConflict(text='Gate model changed; restart download')
        if not offset and revision == meta['revision']:
            return dict(gate_stand_model=dict(result, unchanged=True))
        pairs = self.current(now)
        if offset > len(pairs):
            raise web.HTTPBadRequest(text='Invalid gate model offset')
        page, size = [], 0
        for pair in pairs[offset:offset+100]:
            length = len(json.dumps(pair).encode())
            if size+length > 48000:
                break
            page.append(copy.deepcopy(pair)); size += length
        end = offset+len(page)
        return dict(gate_stand_model=dict(result, pairs=page, next_offset=end if end < len(pairs) else None))
