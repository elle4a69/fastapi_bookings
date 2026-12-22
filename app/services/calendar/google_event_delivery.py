"""Google event operations with ownership, generation and revision checks."""
from __future__ import annotations
from datetime import datetime, timezone
import re
from urllib.parse import quote

import httpx

_EVENT_ID = re.compile(r"^[a-v0-9]{5,1024}$")


class EventDeliveryError(RuntimeError):
    """A safe-to-report failure; retry policy belongs to the durable queue."""


def _same_instant(left, right):
    try:
        a = datetime.fromisoformat(left.replace('Z', '+00:00'))
        b = datetime.fromisoformat(right.replace('Z', '+00:00'))
        return a.utcoffset() is not None and b.utcoffset() is not None and a.astimezone(timezone.utc) == b.astimezone(timezone.utc)
    except (AttributeError, TypeError, ValueError):
        return False


def _same_event(payload, fields):
    if payload.get('summary') != fields.get('summary'):
        return False
    return all(_same_instant((payload.get(k) or {}).get('dateTime'), (fields.get(k) or {}).get('dateTime'))
               for k in ('start', 'end'))


def create_reserved_event(client: httpx.Client, *, api_base: str, calendar_id: str,
                          access_token: str, reserved_id: str, booking_id: int,
                          tenant_id: int, fields: dict, generation: int = 0) -> dict:
    """Create a pre-reserved event, or recover a prior successful attempt.

    The caller MUST have committed the reservation before calling. IDs must be
    random and unique per calendar, persisted across retries and deletion. A
    response loss is deliberately raised so the durable worker retries later.
    """
    if not _EVENT_ID.fullmatch(reserved_id):
        raise EventDeliveryError('invalid event reservation')
    if not isinstance(generation, int) or isinstance(generation, bool) or generation < 0:
        raise EventDeliveryError('invalid sync generation')
    ownership = {'fb_booking_id': str(booking_id), 'fb_tenant_id': str(tenant_id)}
    marker = {**ownership, 'fb_generation': str(generation)}
    body = dict(fields)
    body['id'] = reserved_id
    body['extendedProperties'] = {'private': marker}
    endpoint = f"{api_base}/calendars/{quote(calendar_id, safe='')}/events"
    headers = {'Authorization': f'Bearer {access_token}'}
    resp = client.post(endpoint, headers=headers, json=body)
    if resp.status_code in (200, 201):
        payload = resp.json()
        if payload.get('id') != reserved_id:
            raise EventDeliveryError('provider returned unexpected event id')
        return payload
    if resp.status_code != 409:
        raise EventDeliveryError(f'provider create failed (HTTP {resp.status_code})')
    event_endpoint = f"{endpoint}/{quote(reserved_id, safe='')}"
    found = client.get(event_endpoint, headers=headers)
    if found.status_code != 200:
        raise EventDeliveryError(f'provider conflict lookup failed (HTTP {found.status_code})')
    payload = found.json()
    private = (payload.get('extendedProperties') or {}).get('private') or {}
    if payload.get('id') != reserved_id or any(private.get(k) != v for k, v in ownership.items()):
        raise EventDeliveryError('provider event ownership mismatch')
    try:
        remote_generation = int(private.get('fb_generation', '0'))
    except (TypeError, ValueError):
        raise EventDeliveryError('invalid provider generation') from None
    if remote_generation < 0 or remote_generation > generation:
        raise EventDeliveryError('newer provider generation exists')
    if payload.get('status') == 'cancelled':
        raise EventDeliveryError('provider event is cancelled')
    if remote_generation == generation and _same_event(payload, fields):
        return payload
    etag = payload.get('etag')
    if not isinstance(etag, str) or not etag:
        raise EventDeliveryError('provider event has no revision')
    # The original request may have used a now-stale booking. Apply the current
    # fields only after confirming this is our own event.
    body.pop('id')
    updated = client.patch(event_endpoint, headers={**headers, 'If-Match': etag}, json=body)
    if updated.status_code not in (200, 201):
        raise EventDeliveryError(f'provider update failed (HTTP {updated.status_code})')
    payload = updated.json()
    if payload.get('id') != reserved_id:
        raise EventDeliveryError('provider updated unexpected event id')
    return payload


def delete_owned_event(client: httpx.Client, *, api_base: str, calendar_id: str,
                       access_token: str, event_id: str, booking_id: int,
                       tenant_id: int, generation: int = 0) -> None:
    """Delete only a verified owned event; callers retain tombstones on error."""
    if not isinstance(generation, int) or isinstance(generation, bool) or generation < 0:
        raise EventDeliveryError('invalid sync generation')
    endpoint = (f"{api_base}/calendars/{quote(calendar_id, safe='')}/events/"
                f"{quote(event_id, safe='')}")
    headers = {'Authorization': f'Bearer {access_token}'}
    current = client.get(endpoint, headers=headers)
    if current.status_code in (404, 410):
        return
    if current.status_code != 200:
        raise EventDeliveryError(f'provider lookup failed (HTTP {current.status_code})')
    payload = current.json()
    # Google can retain a cancelled tombstone containing only id/status; it
    # is already inactive. The anti-entropy sweep must keep checking retained
    # reservations in case a delayed write later resurrects this event.
    if payload.get('id') == event_id and payload.get('status') == 'cancelled':
        return
    private = (payload.get('extendedProperties') or {}).get('private') or {}
    expected = {'fb_booking_id': str(booking_id), 'fb_tenant_id': str(tenant_id)}
    if payload.get('id') != event_id or any(private.get(k) != v for k, v in expected.items()):
        raise EventDeliveryError('provider event ownership mismatch')
    try:
        remote_generation = int(private.get('fb_generation', '0'))
    except (TypeError, ValueError):
        raise EventDeliveryError('invalid provider generation') from None
    if remote_generation < 0 or remote_generation > generation:
        raise EventDeliveryError('newer provider generation exists')
    etag = payload.get('etag')
    if not isinstance(etag, str) or not etag:
        raise EventDeliveryError('provider event has no revision')
    deleted = client.delete(endpoint, headers={**headers, 'If-Match': etag})
    if deleted.status_code not in (200, 204, 404, 410):
        raise EventDeliveryError(f'provider delete failed (HTTP {deleted.status_code})')
