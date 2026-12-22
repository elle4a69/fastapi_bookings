"""Phone verification for public bookings; never stores codes in conversations."""
from datetime import timedelta
import hashlib
import hmac

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import get_db, get_public_tenant
from app.core.config import settings
from app.core.security import create_access_token, decode_access_token
from app.models.client import Client
from app.models.provider import Provider
from app.models.service import Service
from app.models.tenant import Tenant
from app.services.sms.transports.base import normalize_sms_destination
from app.services.sms.verification_challenges import issue_verification, consume_verification, verification_source

router = APIRouter(prefix="/phone-verification", tags=["public-phone-verification"])


class ChallengeRequest(BaseModel):
    phone: str = Field(min_length=8, max_length=40)
    provider_id: int = Field(gt=0)
    service_id: int = Field(gt=0)


class ChallengeAnswer(ChallengeRequest):
    challenge_id: str = Field(min_length=16, max_length=128)
    code: str = Field(min_length=6, max_length=6)


def _normalise(phone: str) -> str:
    value = normalize_sms_destination(phone)
    if not value or not value.isascii() or len(value) != 11 or not value.startswith("614"):
        raise HTTPException(status_code=400, detail="A valid Australian mobile number is required")
    return value


def _phone_digest(phone: str) -> str:
    key = (settings.SECRET_KEY or "").encode()
    if not key:
        raise HTTPException(status_code=503, detail="Phone verification is unavailable")
    return hmac.new(key, phone.encode(), hashlib.sha256).hexdigest()


def _require_identity_constraint(db: Session) -> None:
    if db.get_bind().dialect.name != "postgresql":
        raise HTTPException(status_code=503, detail="Phone verification is unavailable")
    if not db.execute(text("SELECT to_regclass('uq_clients_active_au_mobile') IS NOT NULL")).scalar():
        raise HTTPException(status_code=503, detail="Phone verification is unavailable")


def _validate_provider(db: Session, tenant_id: int, provider_id: int, service_id: int) -> None:
    provider = db.query(Provider).filter(Provider.id == provider_id, Provider.tenant_id == tenant_id,
        Provider.active.is_(True), Provider.deleted_at.is_(None)).first()
    service = db.query(Service).filter(Service.id == service_id, Service.tenant_id == tenant_id,
        Service.active.is_(True), Service.deleted_at.is_(None)).first()
    if not provider or not service or (service.providers and provider_id not in {p.provider_id for p in service.providers}):
        raise HTTPException(status_code=400, detail="The chosen service and provider are unavailable")


@router.post("/challenge")
async def request_challenge(payload: ChallengeRequest, request: Request,
                            db: Session = Depends(get_db), tenant: Tenant = Depends(get_public_tenant)):
    _require_identity_constraint(db)
    _validate_provider(db, tenant.id, payload.provider_id, payload.service_id)
    phone = _normalise(payload.phone)
    source = verification_source(request)
    challenge, outcome = await issue_verification(db, tenant.id, payload.provider_id, phone, source)
    return {"ok": True, "data": {"challenge_id": challenge, "delivery_status": outcome}}


@router.post("/verify")
def verify_challenge(payload: ChallengeAnswer, db: Session = Depends(get_db),
                     tenant: Tenant = Depends(get_public_tenant)):
    _require_identity_constraint(db)
    _validate_provider(db, tenant.id, payload.provider_id, payload.service_id)
    phone = _normalise(payload.phone)
    consume_verification(tenant.id, payload.provider_id, phone, payload.challenge_id, payload.code)
    client = _resolve_verified_phone(db, tenant.id, phone)
    token = create_access_token({"sub": str(client.id), "tenant_id": tenant.id,
        "provider_id": payload.provider_id, "service_id": payload.service_id, "phone_digest": _phone_digest(phone),
        "purpose": "booking_phone_verification"}, expires_delta=timedelta(minutes=15))
    return {"ok": True, "data": {"client_id": client.id, "booking_token": token}}


def _resolve_verified_phone(db: Session, tenant_id: int, phone: str) -> Client:
    phone = _normalise(phone)
    # Also serialize our own callers while the unique index protects against
    # independent legacy writers. Do not merge legacy duplicate records.
    db.query(Tenant).filter(Tenant.id == tenant_id).with_for_update().one()
    rows = [row for row in db.query(Client).filter(Client.tenant_id == tenant_id,
        Client.deleted_at.is_(None), Client.phone.is_not(None)).yield_per(500)
        if normalize_sms_destination(row.phone) == phone]
    if len(rows) > 1:
        raise HTTPException(status_code=409, detail="Client identity requires staff review")
    if rows and not rows[0].active:
        raise HTTPException(status_code=403, detail="Client identity requires staff review")
    client = rows[0] if rows else Client(tenant_id=tenant_id, phone=phone, active=True)
    if not rows:
        db.add(client)
    try:
        db.commit()
        db.refresh(client)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Client identity changed; please retry verification") from None
    return client


def get_phone_verified_booking_client(
    x_booking_verification: str | None = Header(default=None, alias="X-Booking-Verification"),
    db: Session = Depends(get_db), tenant: Tenant = Depends(get_public_tenant),
) -> Client:
    payload = decode_access_token(x_booking_verification or "", expected_purpose="booking_phone_verification")
    if not payload or payload.get("tenant_id") != tenant.id:
        raise HTTPException(status_code=401, detail="Phone verification is required")
    try:
        client_id, provider_id, service_id = int(payload["sub"]), int(payload["provider_id"]), int(payload["service_id"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Phone verification is required") from None
    client = db.query(Client).filter(Client.id == client_id, Client.tenant_id == tenant.id,
        Client.active.is_(True), Client.deleted_at.is_(None)).with_for_update().populate_existing().first()
    phone = normalize_sms_destination(client.phone) if client else None
    if not phone or not hmac.compare_digest(str(payload.get("phone_digest", "")), _phone_digest(phone)):
        raise HTTPException(status_code=401, detail="Phone verification is required")
    # Transient request-scoped marker; do not persist a provider on the client.
    client._verified_booking_provider_id = provider_id
    client._verified_booking_service_id = service_id
    return client
