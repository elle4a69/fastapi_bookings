"""Atomic, short-lived verification challenges, separate from SMS conversations.

Callers must bind verified identity to booking authorization and provide a
source limit from a trustworthy connection scope.
"""
import hashlib
import hmac
import secrets
import ipaddress

from fastapi import HTTPException
from app.core.config import settings
from app.core.redis import get_redis_client
from app.services.sms.transports.base import normalize_sms_destination
from app.services.sms.verified_phone_delivery import deliver_verification_sms

_TTL = 600
_CREATE = """
local dst = redis.call('INCR', KEYS[2])
if dst == 1 then redis.call('EXPIRE', KEYS[2], ARGV[1]) end
local src = redis.call('INCR', KEYS[3])
if src == 1 then redis.call('EXPIRE', KEYS[3], ARGV[1]) end
if dst > 3 or src > tonumber(ARGV[3]) then return 0 end
redis.call('HSET', KEYS[1], 'digest', ARGV[2], 'attempts', 0)
redis.call('EXPIRE', KEYS[1], ARGV[1])
return 1
"""
_CONSUME = """
local digest = redis.call('HGET', KEYS[1], 'digest')
if not digest then return 0 end
local attempts = redis.call('HINCRBY', KEYS[1], 'attempts', 1)
if attempts > 5 then redis.call('DEL', KEYS[1]); return 0 end
if digest == ARGV[1] then redis.call('DEL', KEYS[1]); return 1 end
if attempts >= 5 then redis.call('DEL', KEYS[1]) end
return 0
"""


def _digest(value: str) -> str:
    key = (settings.SECRET_KEY or "").encode()
    if not key:
        raise HTTPException(status_code=503, detail="Verification is unavailable")
    return hmac.new(key, value.encode(), hashlib.sha256).hexdigest()


def _phone(phone: str) -> str:
    value = normalize_sms_destination(phone)
    if not value or not value.isascii() or len(value) != 11 or not value.startswith("614"):
        raise HTTPException(status_code=400, detail="A valid Australian mobile number is required")
    return value


def _key(challenge_id: str) -> str:
    return "fb:verify:challenge:" + _digest(challenge_id)


def verification_source(request) -> str:
    """Trust forwarded client addresses only from configured proxy CIDRs."""
    peer = request.client.host if request.client else None
    if not peer:
        raise HTTPException(status_code=503, detail="Verification is unavailable")
    try:
        networks = [ipaddress.ip_network(entry.strip(), strict=False) for entry in
                    settings.PHONE_VERIFICATION_TRUSTED_PROXIES.split(',') if entry.strip()]
    except ValueError:
        raise HTTPException(status_code=503, detail="Verification is unavailable") from None
    if not networks:
        return peer
    try:
        peer_ip = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if not any(peer_ip in network for network in networks):
        return peer
    forwarded = request.headers.get('x-forwarded-for', '')
    if not forwarded:
        return peer
    try:
        parts = forwarded.split(',')
        if len(parts) > 16:
            raise ValueError('too many proxy hops')
        chain = [ipaddress.ip_address(part.strip()) for part in parts] + [peer_ip]
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid request source") from None
    for address in reversed(chain):
        if not any(address in network for network in networks):
            return str(address)
    return str(chain[0])


async def issue_verification(db, tenant_id: int, provider_id: int, phone: str, source: str, purpose: str = "booking") -> tuple[str, str]:
    """Store a challenge and dispatch it. Caller must supply trusted source scope."""
    destination = _phone(phone)
    if not source:
        raise HTTPException(status_code=503, detail="Verification is unavailable")
    challenge_id = secrets.token_urlsafe(32)
    code = f"{secrets.randbelow(1000000):06d}"
    challenge_key = _key(challenge_id)
    digest = _digest(f"{purpose}:{tenant_id}:{provider_id}:{destination}:{challenge_id}:{code}")
    try:
        redis = get_redis_client()
        created = redis.eval(_CREATE, 3, challenge_key,
            "fb:verify:destination:" + _digest(f"{tenant_id}:{destination}"),
            "fb:verify:source:" + _digest(f"{tenant_id}:{source}"), _TTL, digest,
            max(1, settings.PHONE_VERIFICATION_SOURCE_LIMIT))
    except Exception:
        raise HTTPException(status_code=503, detail="Verification is unavailable") from None
    if int(created) != 1:
        raise HTTPException(status_code=429, detail="Too many verification requests")
    try:
        outcome = await deliver_verification_sms(db, tenant_id, provider_id, destination, code, challenge_id)
    except Exception:
        try:
            redis.delete(challenge_key)
        except Exception:
            pass
        raise
    return challenge_id, outcome


def consume_verification(tenant_id: int, provider_id: int, phone: str, challenge_id: str, code: str, purpose: str = "booking") -> None:
    """Atomically verify and consume once, with a five-attempt limit."""
    destination = _phone(phone)
    if not challenge_id or not code or len(code) != 6 or not code.isascii() or not code.isdigit():
        raise HTTPException(status_code=400, detail="Invalid or expired verification code")
    digest = _digest(f"{purpose}:{tenant_id}:{provider_id}:{destination}:{challenge_id}:{code}")
    try:
        verified = get_redis_client().eval(_CONSUME, 1, _key(challenge_id), digest)
    except Exception:
        raise HTTPException(status_code=503, detail="Verification is unavailable") from None
    if int(verified) != 1:
        raise HTTPException(status_code=400, detail="Invalid or expired verification code")
