"""Admin endpoints for tenant-scoped operational settings, quick-reply/parking media, and blocked contacts."""

from __future__ import annotations

import mimetypes
from typing import Any, Optional

from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..deps import get_current_admin, get_current_tenant, get_db
from ...models.tenant import Tenant
from ...models.user import User
from ...services.sms.operational_settings_service import (
    delete_parking_image,
    delete_quick_reply_image,
    get_or_create_operational_settings,
    list_blocked_contacts,
    normalize_quick_replies,
    save_parking_image,
    save_quick_reply_image,
    serialize_operational_settings,
    unblock_contact,
    update_operational_settings,
)
from ...services.sms.operations_service import resolve_mms_media_path

router = APIRouter(
    prefix="/api/admin/operational-settings",
    tags=["operational-settings"],
)


class QuickReplySlotInput(BaseModel):
    slot: int = Field(..., ge=0, le=5)
    label: str = Field(..., min_length=1, max_length=20)
    message: str = Field(..., min_length=1, max_length=2000)


class OperationalSettingsUpdateRequest(BaseModel):
    arrival_window_before_minutes: Optional[int] = Field(None, ge=0, le=240)
    arrival_window_after_minutes: Optional[int] = Field(None, ge=0, le=240)
    client_manage_cutoff_minutes: Optional[int] = Field(None, ge=0, le=1440)
    voice_call_enabled: Optional[bool] = None
    arrival_chat_enabled: Optional[bool] = None
    allow_call_before_checkin: Optional[bool] = None
    require_checkin_for_chat_and_call: Optional[bool] = None
    arrival_address: Optional[str] = Field(None, max_length=500)
    arrival_parking_instructions: Optional[str] = Field(None, max_length=2000)
    arrival_google_maps_url: Optional[str] = Field(None, max_length=2000)
    arrival_welcome_message: Optional[str] = Field(None, max_length=1000)
    arrival_quick_replies: Optional[list[QuickReplySlotInput]] = None
    arrival_trigger_sms_numbers: Optional[list[str]] = None
    arrival_trigger_sms_keywords: Optional[list[str]] = None
    new_booking_chime_count: Optional[int] = Field(None, ge=1, le=10)
    webrtc_stun_urls: Optional[list[str]] = None
    webrtc_turn_urls: Optional[list[str]] = None
    webrtc_turn_username: Optional[str] = Field(None, max_length=255)
    webrtc_turn_password: Optional[str] = Field(None, max_length=255)
    clear_webrtc_turn_password: Optional[bool] = False
    webrtc_force_relay: Optional[bool] = None
    voice_trigger_enabled: Optional[bool] = None
    voice_trigger_phrase: Optional[str] = Field(None, max_length=100)
    voice_trigger_message_1: Optional[str] = Field(None, max_length=300)
    voice_trigger_message_2: Optional[str] = Field(None, max_length=300)
    browser_alarm_enabled: Optional[bool] = None
    browser_alarm_volume: Optional[int] = Field(None, ge=0, le=100)
    appointment_workflow_enabled: Optional[bool] = None
    appointment_grace_minutes: Optional[int] = Field(None, ge=1, le=60)
    appointment_followup_interval_minutes: Optional[int] = Field(None, ge=1, le=60)
    appointment_max_followups: Optional[int] = Field(None, ge=1, le=5)
    appointment_no_show_threshold_minutes: Optional[int] = Field(None, ge=5, le=120)
    appointment_ignore_buffer_on_late_reschedule: Optional[bool] = None
    appointment_auto_reschedule_enabled: Optional[bool] = None
    appointment_escalate_on_conflict: Optional[bool] = None
    global_ai_enabled: Optional[bool] = None
    training_mode_enabled: Optional[bool] = None


class AiTogglesUpdateRequest(BaseModel):
    global_ai_enabled: Optional[bool] = None
    training_mode_enabled: Optional[bool] = None


class UnblockContactRequest(BaseModel):
    phone_e164: Optional[str] = None
    conversation_id: Optional[int] = None
    opt_out_id: Optional[int] = None


@router.get("")
async def get_operational_settings(
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return tenant-scoped operational settings (redacting raw TURN credentials)."""
    row = get_or_create_operational_settings(db, tenant.id)
    db.commit()
    return serialize_operational_settings(row)


@router.put("")
async def put_operational_settings(
    payload: OperationalSettingsUpdateRequest,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Update tenant-scoped operational settings and broadcast config_updated SSE."""
    updates = payload.model_dump(exclude_unset=True)
    if "arrival_quick_replies" in updates and updates["arrival_quick_replies"] is not None:
        updates["arrival_quick_replies"] = [
            item.model_dump() if hasattr(item, "model_dump") else dict(item)
            for item in payload.arrival_quick_replies or []
        ]
    try:
        row = update_operational_settings(db, tenant.id, updates)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None
    db.commit()
    return serialize_operational_settings(row)


@router.patch("/ai-toggles")
async def patch_ai_toggles(
    payload: AiTogglesUpdateRequest,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Toggle tenant-scoped Global AI and Training Mode flags and broadcast config_updated SSE."""
    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        row = get_or_create_operational_settings(db, tenant.id)
        db.commit()
        return {
            "global_ai_enabled": bool(row.global_ai_enabled),
            "training_mode_enabled": bool(row.training_mode_enabled),
            "config_version": int(row.config_version),
        }
    row = update_operational_settings(db, tenant.id, updates)
    db.commit()
    return {
        "global_ai_enabled": bool(row.global_ai_enabled),
        "training_mode_enabled": bool(row.training_mode_enabled),
        "config_version": int(row.config_version),
    }


@router.post("/quick-replies/{slot}/image", status_code=status.HTTP_200_OK)
async def upload_quick_reply_image(
    slot: int,
    file: UploadFile = File(...),
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Upload and attach a validated JPEG/PNG/WebP image to a quick-reply slot (0..5)."""
    if slot < 0 or slot > 5:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Quick reply slot must be between 0 and 5.",
        )
    data = await file.read()
    try:
        result = save_quick_reply_image(db, tenant.id, slot, data)
    except OverflowError as exc:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=str(exc),
        ) from None
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None
    db.commit()
    return result


@router.delete("/quick-replies/{slot}/image", status_code=status.HTTP_200_OK)
async def remove_quick_reply_image(
    slot: int,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Remove an image attachment from a quick-reply slot (0..5)."""
    if slot < 0 or slot > 5:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Quick reply slot must be between 0 and 5.",
        )
    result = delete_quick_reply_image(db, tenant.id, slot)
    db.commit()
    return result


@router.get("/quick-replies/{slot}/image")
async def get_quick_reply_image(
    slot: int,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> FileResponse:
    """Serve the stored image for a quick-reply slot to authenticated admins."""
    if slot < 0 or slot > 5:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Quick reply slot must be between 0 and 5.",
        )
    row = get_or_create_operational_settings(db, tenant.id)
    replies = normalize_quick_replies(row.arrival_quick_replies_json)
    rel_path = replies[slot].get("image_rel_path")
    if not rel_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Quick reply image not found.",
        )
    try:
        path = resolve_mms_media_path(rel_path)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Quick reply image not found.",
        ) from None
    if not path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Quick reply image not found.",
        )
    media_type, _ = mimetypes.guess_type(str(path))
    return FileResponse(
        path,
        media_type=media_type or "application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/parking-image", status_code=status.HTTP_200_OK)
async def upload_parking_image(
    file: UploadFile = File(...),
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Upload and attach a validated parking map / entrance photo for the active tenant."""
    data = await file.read()
    try:
        result = save_parking_image(db, tenant.id, data)
    except OverflowError as exc:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=str(exc),
        ) from None
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None
    db.commit()
    return result


@router.delete("/parking-image", status_code=status.HTTP_200_OK)
async def remove_parking_image(
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Remove the stored parking image for the active tenant."""
    result = delete_parking_image(db, tenant.id)
    db.commit()
    return result


@router.get("/parking-image")
async def get_parking_image(
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> FileResponse:
    """Serve the stored parking image to authenticated admins."""
    row = get_or_create_operational_settings(db, tenant.id)
    rel_path = row.arrival_parking_image_rel_path
    if not rel_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Parking image not found.",
        )
    try:
        path = resolve_mms_media_path(rel_path)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Parking image not found.",
        ) from None
    if not path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Parking image not found.",
        )
    media_type, _ = mimetypes.guess_type(str(path))
    return FileResponse(
        path,
        media_type=media_type or "application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/blocked-contacts")
async def get_blocked_contacts(
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List merged blocked SMS conversations and active SMS opt-outs for the tenant."""
    items = list_blocked_contacts(db, tenant.id)
    return {"items": items, "total": len(items)}


@router.delete("/blocked-contacts")
async def delete_blocked_contact(
    phone_e164: Optional[str] = Query(None),
    conversation_id: Optional[int] = Query(None),
    opt_out_id: Optional[int] = Query(None),
    payload: Optional[UnblockContactRequest] = Body(default=None),
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Unblock a contact in the active tenant, preserving SMS opt-out audit history."""
    eff_phone = phone_e164 or (payload.phone_e164 if payload else None)
    eff_conv_id = (
        conversation_id
        if conversation_id is not None
        else (payload.conversation_id if payload else None)
    )
    eff_opt_id = (
        opt_out_id
        if opt_out_id is not None
        else (payload.opt_out_id if payload else None)
    )
    try:
        result = unblock_contact(
            db,
            tenant.id,
            phone_e164=eff_phone,
            conversation_id=eff_conv_id,
            opt_out_id=eff_opt_id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None
    db.commit()
    return result
