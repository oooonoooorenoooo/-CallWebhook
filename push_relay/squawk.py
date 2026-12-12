"""Bounded FR24 code observations; a code is not a confirmed incident.

No requests, alerts or lifecycle decisions belong here. The wire state keeps
one last observation and, independently, the last special code for history.
"""
import math
import re
import unicodedata
from datetime import datetime, timezone


SPECIAL_CODES = frozenset(('7500', '7600', '7601', '7700'))


def identifier(value):
    # FR24 leg IDs are opaque and case-sensitive. Local placeholders are not IDs.
    return value if (isinstance(value, str) and 0 < len(value) <= 160
                     and value.strip() and not value.upper().startswith(('TEMP_', 'NS_', 'LANDED_'))
                     and not any(unicodedata.category(char) in ('Cc', 'Cf') for char in value)) else None


def code(value):
    return value if isinstance(value, str) and re.fullmatch(r'[0-7]{4}', value) else None


def seconds(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    try:
        return float(value) if math.isfinite(value) and value > 1_000_000_000 else None
    except OverflowError:
        return None


def sanitize(value, fr24_id, now=None):
    """Validate archived/wire state without making an old observation current."""
    if not isinstance(value, dict) or not identifier(fr24_id) or value.get('fr24_id') != fr24_id:
        return None
    observed, current = seconds(value.get('observed_at')), code(value.get('code'))
    if observed is None or current is None or (now is not None and observed > now+10):
        return None
    result = dict(fr24_id=fr24_id, code=current, observed_at=observed)
    if current in SPECIAL_CODES:
        result.update(last_emergency_code=current, last_emergency_at=observed)
    else:
        last, last_at = value.get('last_emergency_code'), seconds(value.get('last_emergency_at'))
        if isinstance(last, str) and last in SPECIAL_CODES and last_at is not None and last_at < observed:
            result.update(last_emergency_code=last, last_emergency_at=last_at)
    return result


def merge(old, incoming, fr24_id, now=None):
    """Order by the code's own provider timestamp, never generic fetch time."""
    old, incoming = sanitize(old, fr24_id, now), sanitize(incoming, fr24_id, now)
    if old is None:
        return incoming
    if incoming is None:
        return old
    if old['observed_at'] == incoming['observed_at'] and old['code'] != incoming['code']:
        return old  # A conflicting replay cannot clear or relabel an observation.
    latest = incoming if incoming['observed_at'] > old['observed_at'] else old
    result = dict(latest)
    previous = max((state for state in (old, incoming) if state.get('last_emergency_at')),
                   key=lambda state: state['last_emergency_at'], default=None)
    if previous and latest['code'] not in SPECIAL_CODES:
        # A newer normal code ends the active badge, not the historical evidence.
        result.update(last_emergency_code=previous['last_emergency_code'],
                      last_emergency_at=previous['last_emergency_at'])
    return result


def merge_flight(target, *snapshots, now=None):
    """Project only validated, exact-leg state through existing flight merges."""
    expected, state = target.get('fr24ID'), None
    for snapshot in snapshots or (target,):
        if isinstance(snapshot, dict) and snapshot.get('fr24ID', expected) == expected:
            state = merge(state, snapshot.get('squawk_state'), expected, now)
    if state is None:
        target.pop('squawk_state', None)
    else:
        target['squawk_state'] = state
    return target


def observe(flight, row, now):
    """Consume an already selected live row, preserving gaps and cache replays."""
    expected = identifier(flight.get('fr24ID'))
    if not isinstance(row, dict) or not expected or row.get('fr24_id') != expected:
        return None
    source = row.get('source')
    if not isinstance(source, str) or not source.strip() or source.strip().upper().startswith('ESTIMAT'):
        return None
    observed = seconds(row.get('timestamp'))
    if observed is None and isinstance(row.get('timestamp'), str):
        try:
            parsed = datetime.fromisoformat(row['timestamp'].replace('Z', '+00:00'))
            observed = seconds(parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp())
        except (ValueError, OverflowError, OSError):
            pass
    if observed is None or not now-120 <= observed <= now+10 or code(row.get('squawk')) is None:
        return None
    previous = sanitize(flight.get('squawk_state'), expected, now)
    if previous is not None and observed <= previous['observed_at']:
        return None
    return merge(previous, dict(fr24_id=expected, code=row['squawk'], observed_at=observed), expected, now)
