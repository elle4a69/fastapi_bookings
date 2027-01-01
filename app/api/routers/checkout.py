"""Commercial checkout routes.

Provides a local checkout shell for quotes, invoices, promotion codes,
taxes, tips and payment processor configuration.  This is not an
external payment gateway integration — it provides the database and API
contract for the front end and later gateway integrations such as
Stripe, Square or manual payment.
"""

from __future__ import annotations

from decimal import Decimal
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from ...core.config import settings

from ..deps import get_current_admin, get_current_owner, get_db, get_current_tenant, get_public_tenant, DatabaseId
from ...models import (
    AddOn,
    Booking,
    Client,
    Invoice,
    InvoiceLine,
    Location,
    PaymentProcessorConfig,
    Product,
    PromotionCode,
    Provider,
    ServicePackage,
    TaxRate,
    Tip,
)
from ...models.tenant import Tenant
from ...schemas.checkout import (
    InvoiceCreate,
    InvoiceListResponse,
    InvoiceOut,
    InvoiceResponse,
    InvoiceStatusUpdate,
    PaymentProcessorConfigCreate,
    PaymentProcessorConfigOut,
    PaymentProcessorConfigUpdate,
    PromotionCodeCreate,
    PromotionCodeOut,
    PromotionCodeUpdate,
    PromotionValidationResponse,
    QuoteRequest,
    QuoteResponse,
    TaxRateCreate,
    TaxRateOut,
    TaxRateUpdate,
    TipCreate,
    TipOut,
    CheckoutCommitRequest,
    CheckoutCommitResponse,
)
from ...models.service import Service

router = APIRouter(tags=["checkout"])


def now_utc() -> datetime:
    return datetime.utcnow()


def validate_promotion(db: Session, code: Optional[str], subtotal: float, tenant_id: int) -> dict:
    if not code:
        return {"valid": False, "discount": 0.0, "reason": "No promotion code supplied"}
    promo = db.query(PromotionCode).filter(PromotionCode.code == code, PromotionCode.tenant_id == tenant_id).first()
    if not promo:
        return {"valid": False, "discount": 0.0, "reason": "Promotion code not found"}
    if not promo.active:
        return {"valid": False, "discount": 0.0, "reason": "Promotion code is inactive"}
    now = now_utc()
    if promo.starts_at and promo.starts_at > now:
        return {"valid": False, "discount": 0.0, "reason": "Promotion code is not active yet"}
    if promo.expires_at and promo.expires_at < now:
        return {"valid": False, "discount": 0.0, "reason": "Promotion code has expired"}
    if promo.max_redemptions is not None and promo.times_redeemed >= promo.max_redemptions:
        return {"valid": False, "discount": 0.0, "reason": "Promotion code has reached its redemption limit"}
    discount = (subtotal * promo.discount_value / 100.0) if promo.discount_type == "percent" else promo.discount_value
    discount = max(0.0, min(float(discount), float(subtotal)))
    return {"valid": True, "discount": round(discount, 2), "reason": None, "promotion": PromotionCodeOut.model_validate(promo)}


def build_quote(db: Session, payload: QuoteRequest, tenant_id: int) -> dict:
    lines: list[dict] = []
    subtotal = 0.0

    service = None
    if payload.booking_id:
        booking = db.query(Booking).filter(Booking.id == payload.booking_id, Booking.tenant_id == tenant_id).first()
        if not booking:
            raise HTTPException(status_code=404, detail="Booking not found")
        service = booking.service
        if payload.client_id is None:
            payload.client_id = booking.client_id
    elif payload.service_id:
        service = db.query(Service).filter(Service.id == payload.service_id, Service.tenant_id == tenant_id).first()
        if not service:
            raise HTTPException(status_code=404, detail="Service not found")

    if service:
        amount = float(service.price or 0.0)
        lines.append({"line_type": "service", "item_id": service.id, "description": service.name, "quantity": 1, "unit_price": amount, "amount": amount})
        subtotal += amount

    for add_on_id in payload.add_on_ids:
        add_on = db.query(AddOn).filter(
            AddOn.id == add_on_id,
            AddOn.active.is_(True),
            AddOn.tenant_id == tenant_id,
        ).first()
        if not add_on:
            raise HTTPException(status_code=404, detail=f"Add-on {add_on_id} not found")
        amount = float(add_on.price or 0.0)
        lines.append({"line_type": "add_on", "item_id": add_on.id, "description": add_on.name, "quantity": 1, "unit_price": amount, "amount": amount})
        subtotal += amount

    for product_id in payload.product_ids:
        product = db.query(Product).filter(
            Product.id == product_id,
            Product.active.is_(True),
            Product.tenant_id == tenant_id,
        ).first()
        if not product:
            raise HTTPException(status_code=404, detail=f"Product {product_id} not found")
        amount = float(product.price or 0.0)
        lines.append({"line_type": "product", "item_id": product.id, "description": product.name, "quantity": 1, "unit_price": amount, "amount": amount})
        subtotal += amount

    if payload.package_id:
        package = db.query(ServicePackage).filter(
            ServicePackage.id == payload.package_id,
            ServicePackage.active.is_(True),
            ServicePackage.tenant_id == tenant_id,
        ).first()
        if not package:
            raise HTTPException(status_code=404, detail="Package not found")
        amount = float(package.price) if package.price is not None else sum(float(step.price or 0.0) for step in package.steps if step.active)
        lines.append({"line_type": "package", "item_id": package.id, "description": package.name, "quantity": 1, "unit_price": amount, "amount": amount})
        subtotal += amount

    promo_result = validate_promotion(db, payload.promotion_code, subtotal, tenant_id)
    discount = float(promo_result.get("discount") or 0.0)
    if promo_result.get("valid") and discount:
        lines.append({"line_type": "discount", "item_id": None, "description": f"Promotion {payload.promotion_code}", "quantity": 1, "unit_price": -discount, "amount": -discount})

    taxable = max(0.0, subtotal - discount)
    tax_total = 0.0
    for tax in db.query(TaxRate).filter(TaxRate.active.is_(True), TaxRate.tenant_id == tenant_id).all():
        tax_amount = round(taxable * float(tax.rate_percent or 0.0) / 100.0, 2)
        if tax_amount:
            lines.append({"line_type": "tax", "item_id": tax.id, "description": tax.name, "quantity": 1, "unit_price": tax_amount, "amount": tax_amount})
            tax_total += tax_amount

    tip_total = round(max(0.0, float(payload.tip_amount or 0.0)), 2)
    if tip_total:
        lines.append({"line_type": "tip", "item_id": None, "description": "Tip", "quantity": 1, "unit_price": tip_total, "amount": tip_total})

    return {
        "currency": payload.currency,
        "booking_id": payload.booking_id,
        "client_id": payload.client_id,
        "lines": lines,
        "subtotal": round(subtotal, 2),
        "discount_total": round(discount, 2),
        "tax_total": round(tax_total, 2),
        "tip_total": tip_total,
        "total": round(max(0.0, taxable + tax_total + tip_total), 2),
        "promotion": promo_result,
    }


@router.post("/api/public/quote", response_model=QuoteResponse)
def create_quote(
    payload: QuoteRequest,
    tenant: Tenant = Depends(get_public_tenant),
    db: Session = Depends(get_db)
) -> dict:
    """Calculate a quote before creating an invoice."""
    return {"ok": True, "data": build_quote(db, payload, tenant.id)}


@router.get("/api/public/payment-processor/config")
def public_payment_processor_config(
    tenant: Tenant = Depends(get_public_tenant),
    db: Session = Depends(get_db)
) -> dict:
    configs = db.query(PaymentProcessorConfig).filter(
        PaymentProcessorConfig.enabled.is_(True),
        PaymentProcessorConfig.tenant_id == tenant.id
    ).all()
    return {"ok": True, "data": [{"provider": c.provider, "display_name": c.display_name, "public_key": c.public_key} for c in configs]}


@router.get("/api/public/payment-methods")
def public_payment_methods(
    tenant: Tenant = Depends(get_public_tenant),
    db: Session = Depends(get_db)
) -> dict:
    configs = db.query(PaymentProcessorConfig).filter(
        PaymentProcessorConfig.enabled.is_(True),
        PaymentProcessorConfig.tenant_id == tenant.id
    ).all()
    return {"ok": True, "data": [{"provider": c.provider, "display_name": c.display_name or c.provider} for c in configs]}


@router.get("/api/public/promotions/{code}/validate", response_model=PromotionValidationResponse)
def public_validate_promotion(
    code: str,
    subtotal: float = 0.0,
    tenant: Tenant = Depends(get_public_tenant),
    db: Session = Depends(get_db)
) -> dict:
    return {"ok": True, "data": validate_promotion(db, code, subtotal, tenant.id)}


@router.post("/api/public/invoices", response_model=InvoiceResponse)
def create_public_invoice(
    payload: InvoiceCreate,
    tenant: Tenant = Depends(get_public_tenant),
    db: Session = Depends(get_db)
) -> dict:
    client_id = payload.client_id or payload.quote.client_id
    if client_id:
        client_obj = db.query(Client).filter(
            Client.id == client_id,
            Client.tenant_id == tenant.id,
            Client.deleted_at.is_(None)
        ).first()
        if client_obj and client_obj.management_approval_required:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Client requires management approval before completing checkout.",
            )
    quote = build_quote(db, payload.quote, tenant.id)
    invoice = Invoice(
        tenant_id=tenant.id,
        booking_id=payload.booking_id or quote.get("booking_id"),
        client_id=payload.client_id or quote.get("client_id"),
        currency=quote["currency"],
        subtotal=quote["subtotal"],
        discount_total=quote["discount_total"],
        tax_total=quote["tax_total"],
        tip_total=quote["tip_total"],
        total=quote["total"],
        amount_paid=0.0,
        status=payload.status,
        promotion_code=payload.quote.promotion_code,
        notes=payload.notes,
    )
    db.add(invoice)
    db.commit()
    db.refresh(invoice)
    for line in quote["lines"]:
        db.add(InvoiceLine(tenant_id=tenant.id, invoice_id=invoice.id, line_type=line["line_type"], item_id=line.get("item_id"), description=line["description"], quantity=line["quantity"], unit_price=line["unit_price"], amount=line["amount"]))
    if payload.quote.promotion_code and quote["promotion"].get("valid"):
        promo = db.query(PromotionCode).filter(
            PromotionCode.code == payload.quote.promotion_code,
            PromotionCode.tenant_id == tenant.id
        ).first()
        if promo:
            promo.times_redeemed += 1
    db.commit()
    db.refresh(invoice)
    return {"ok": True, "data": invoice}


@router.get("/api/public/invoices/{invoice_id}", response_model=InvoiceResponse)
def get_public_invoice(
    invoice_id: DatabaseId,
    tenant: Tenant = Depends(get_public_tenant),
    db: Session = Depends(get_db)
) -> dict:
    invoice = db.query(Invoice).filter(
        Invoice.id == invoice_id,
        Invoice.tenant_id == tenant.id
    ).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    return {"ok": True, "data": invoice}


@router.post("/api/public/invoices/{invoice_id}/tips", response_model=TipOut)
def add_public_tip(
    invoice_id: DatabaseId,
    payload: TipCreate,
    tenant: Tenant = Depends(get_public_tenant),
    db: Session = Depends(get_db)
) -> Tip:
    invoice = db.query(Invoice).filter(
        Invoice.id == invoice_id,
        Invoice.tenant_id == tenant.id
    ).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    tip = Tip(tenant_id=tenant.id, invoice_id=invoice.id, amount=payload.amount, note=payload.note)
    tip_amount = Decimal(str(payload.amount))
    invoice.tip_total = (invoice.tip_total or Decimal("0")) + tip_amount
    invoice.total = (invoice.total or Decimal("0")) + tip_amount
    invoice.updated_at = now_utc()
    db.add(tip)
    db.commit()
    db.refresh(tip)
    return tip


@router.get("/api/admin/invoices", response_model=InvoiceListResponse)
def list_admin_invoices(
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin)
) -> dict:
    invoices = db.query(Invoice).filter(Invoice.tenant_id == tenant.id).all()
    return {"ok": True, "data": invoices, "meta": {"count": len(invoices)}}


@router.get("/api/admin/invoices/{invoice_id}", response_model=InvoiceResponse)
def get_admin_invoice(
    invoice_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin)
) -> dict:
    invoice = db.query(Invoice).filter(
        Invoice.id == invoice_id,
        Invoice.tenant_id == tenant.id
    ).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    return {"ok": True, "data": invoice}


@router.put("/api/admin/invoices/{invoice_id}/status", response_model=InvoiceResponse)
def update_invoice_status(
    invoice_id: DatabaseId,
    payload: InvoiceStatusUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin)
) -> dict:
    invoice = db.query(Invoice).filter(
        Invoice.id == invoice_id,
        Invoice.tenant_id == tenant.id
    ).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    invoice.status = payload.status
    if payload.amount_paid is not None:
        invoice.amount_paid = payload.amount_paid
    invoice.updated_at = now_utc()
    db.commit()
    db.refresh(invoice)
    return {"ok": True, "data": invoice}


@router.get("/api/admin/promotions", response_model=list[PromotionCodeOut])
def list_promotions(
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin)
) -> list:
    return db.query(PromotionCode).filter(PromotionCode.tenant_id == tenant.id).all()


@router.post("/api/admin/promotions", response_model=PromotionCodeOut, status_code=status.HTTP_201_CREATED)
def create_promotion(
    payload: PromotionCodeCreate,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin)
) -> PromotionCode:
    if db.query(PromotionCode).filter(
        PromotionCode.code == payload.code,
        PromotionCode.tenant_id == tenant.id
    ).first():
        raise HTTPException(status_code=409, detail="Promotion code already exists")
    promo_dict = payload.model_dump()
    promo_dict["tenant_id"] = tenant.id
    promo = PromotionCode(**promo_dict)
    db.add(promo)
    db.commit()
    db.refresh(promo)
    return promo


@router.put("/api/admin/promotions/{promotion_id}", response_model=PromotionCodeOut)
def update_promotion(
    promotion_id: DatabaseId,
    payload: PromotionCodeUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin)
) -> PromotionCode:
    promo = db.query(PromotionCode).filter(
        PromotionCode.id == promotion_id,
        PromotionCode.tenant_id == tenant.id
    ).first()
    if not promo:
        raise HTTPException(status_code=404, detail="Promotion not found")
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(promo, field, value)
    db.commit()
    db.refresh(promo)
    return promo


@router.delete("/api/admin/promotions/{promotion_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
def delete_promotion(
    promotion_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin)
) -> None:
    promo = db.query(PromotionCode).filter(
        PromotionCode.id == promotion_id,
        PromotionCode.tenant_id == tenant.id
    ).first()
    if not promo:
        raise HTTPException(status_code=404, detail="Promotion not found")
    db.delete(promo)
    db.commit()


@router.get("/api/admin/tax-rates", response_model=list[TaxRateOut])
def list_tax_rates(
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin)
) -> list:
    return db.query(TaxRate).filter(TaxRate.tenant_id == tenant.id).all()


@router.post("/api/admin/tax-rates", response_model=TaxRateOut, status_code=status.HTTP_201_CREATED)
def create_tax_rate(
    payload: TaxRateCreate,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin)
) -> TaxRate:
    tax_dict = payload.model_dump()
    tax_dict["tenant_id"] = tenant.id
    tax = TaxRate(**tax_dict)
    db.add(tax)
    db.commit()
    db.refresh(tax)
    return tax


@router.put("/api/admin/tax-rates/{tax_rate_id}", response_model=TaxRateOut)
def update_tax_rate(
    tax_rate_id: DatabaseId,
    payload: TaxRateUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin)
) -> TaxRate:
    tax = db.query(TaxRate).filter(
        TaxRate.id == tax_rate_id,
        TaxRate.tenant_id == tenant.id
    ).first()
    if not tax:
        raise HTTPException(status_code=404, detail="Tax rate not found")
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(tax, field, value)
    db.commit()
    db.refresh(tax)
    return tax


@router.delete("/api/admin/tax-rates/{tax_rate_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
def delete_tax_rate(
    tax_rate_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin)
) -> None:
    tax = db.query(TaxRate).filter(
        TaxRate.id == tax_rate_id,
        TaxRate.tenant_id == tenant.id
    ).first()
    if not tax:
        raise HTTPException(status_code=404, detail="Tax rate not found")
    db.delete(tax)
    db.commit()


@router.get("/api/admin/payment-processor/configs", response_model=list[PaymentProcessorConfigOut])
def list_payment_processor_configs(
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin)
) -> list:
    return db.query(PaymentProcessorConfig).filter(PaymentProcessorConfig.tenant_id == tenant.id).all()


@router.post("/api/admin/payment-processor/configs", response_model=PaymentProcessorConfigOut, status_code=status.HTTP_201_CREATED)
def create_payment_processor_config(
    payload: PaymentProcessorConfigCreate,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_owner)
) -> PaymentProcessorConfig:
    config_dict = payload.model_dump()
    config_dict["tenant_id"] = tenant.id
    config = PaymentProcessorConfig(**config_dict)
    db.add(config)
    db.commit()
    db.refresh(config)
    return config


@router.put("/api/admin/payment-processor/configs/{config_id}", response_model=PaymentProcessorConfigOut)
def update_payment_processor_config(
    config_id: DatabaseId,
    payload: PaymentProcessorConfigUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_owner)
) -> PaymentProcessorConfig:
    config = db.query(PaymentProcessorConfig).filter(
        PaymentProcessorConfig.id == config_id,
        PaymentProcessorConfig.tenant_id == tenant.id
    ).first()
    if not config:
        raise HTTPException(status_code=404, detail="Payment processor config not found")
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(config, field, value)
    config.updated_at = now_utc()
    db.commit()
    db.refresh(config)
    return config


@router.post("/api/public/checkout/commit", response_model=CheckoutCommitResponse)
def checkout_commit(
    payload: CheckoutCommitRequest,
    tenant: Tenant = Depends(get_public_tenant),
    db: Session = Depends(get_db)
) -> dict:
    from ...models.booking import Booking as BookingModel
    from ...services import scheduling_service
    from ...core.state_machine import BookingStatus

    # 1. Check idempotency: does a booking already exist with this idempotency key?
    existing_booking = db.query(BookingModel).filter(
        BookingModel.idempotency_key == payload.idempotency_key,
        BookingModel.tenant_id == tenant.id
    ).first()
    if existing_booking:
        existing_invoice = db.query(Invoice).filter(
            Invoice.idempotency_key == payload.idempotency_key,
            Invoice.tenant_id == tenant.id
        ).first()
        return {
            "ok": True,
            "data": {
                "booking_id": existing_booking.id,
                "status": "confirmed",
                "invoice_id": existing_invoice.id if existing_invoice else None,
                "message": "Transaction already processed successfully (idempotent)."
            }
        }

    # 2. Revalidate Stripe session payment status
    try:
        import stripe
        stripe.api_key = settings.STRIPE_SECRET_KEY
        session = stripe.checkout.Session.retrieve(payload.stripe_session_id)
        if session.payment_status != "paid":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Stripe session is not paid yet."
            )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Failed to retrieve or verify Stripe checkout session: {str(e)}"
        )

    # 3. Check client restriction
    client_obj = db.query(Client).filter(
        Client.id == payload.client_id,
        Client.tenant_id == tenant.id,
        Client.deleted_at.is_(None)
    ).first()
    if not client_obj:
        raise HTTPException(status_code=404, detail="Client not found")
    if client_obj.management_approval_required:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Client requires management approval."
        )

    # 4. Check slot availability (revalidation)
    service_obj = db.query(Service).filter(
        Service.id == payload.service_id,
        Service.tenant_id == tenant.id,
        Service.deleted_at.is_(None)
    ).first()
    if not service_obj:
        raise HTTPException(status_code=404, detail="Service not found")

    provider_obj = db.query(Provider).filter(
        Provider.id == payload.provider_id,
        Provider.tenant_id == tenant.id,
        Provider.deleted_at.is_(None)
    ).first()
    if not provider_obj:
        raise HTTPException(status_code=404, detail="Provider not found")

    location_obj = None
    if payload.location_id:
        location_obj = db.query(Location).filter(
            Location.id == payload.location_id,
            Location.tenant_id == tenant.id
        ).first()
        if not location_obj:
            raise HTTPException(status_code=404, detail="Location not found")

    # Use compute_availability to verify slot is still open
    available_slots = scheduling_service.compute_availability(
        db,
        service=service_obj,
        provider=provider_obj,
        location=location_obj,
        start_time=payload.start_time,
        end_time=payload.end_time,
        desired_duration=service_obj.duration,
        enforce_min_notice=True,
    )
    req_start_iso = payload.start_time.isoformat()
    slot_is_available = any(slot["start_time"] == req_start_iso for slot in available_slots)
    
    if not slot_is_available:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Slot is no longer available. Please contact management to reschedule or get a refund."
        )

    # 5. Create Booking (with slot/resource allocations, outbox, itinerary) and Invoice atomically
    from ...services.booking.booking_command_service import (
        BookingCommandError,
        BookingCommandService,
    )

    try:
        booking = BookingCommandService.create_booking(
            db,
            tenant_id=tenant.id,
            client_id=payload.client_id,
            provider_id=payload.provider_id,
            service_id=payload.service_id,
            start_time=payload.start_time,
            end_time=payload.end_time,
            location_id=payload.location_id,
            notes=payload.notes,
            idempotency_key=payload.idempotency_key,
            status=BookingStatus.CONFIRMED,
            source="checkout_commit",
        )
    except BookingCommandError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    amount_paid = float(service_obj.deposit_amount or service_obj.price or 0.0)
    invoice = Invoice(
        tenant_id=tenant.id,
        booking_id=booking.id,
        client_id=payload.client_id,
        currency="AUD",
        subtotal=amount_paid,
        discount_total=0.0,
        tax_total=0.0,
        tip_total=0.0,
        total=amount_paid,
        amount_paid=amount_paid,
        status="paid",
        idempotency_key=payload.idempotency_key
    )
    db.add(invoice)
    db.flush()

    db.add(InvoiceLine(
        tenant_id=tenant.id,
        invoice_id=invoice.id,
        line_type="service",
        item_id=service_obj.id,
        description=f"Deposit for {service_obj.name}",
        quantity=1,
        unit_price=amount_paid,
        amount=amount_paid
    ))

    db.commit()
    db.refresh(booking)
    db.refresh(invoice)

    return {
        "ok": True,
        "data": {
            "booking_id": booking.id,
            "status": "confirmed",
            "invoice_id": invoice.id,
            "message": "Booking and payment committed successfully."
        }
    }
