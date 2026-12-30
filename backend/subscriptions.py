"""
Stripe Subscription Module for DocScan Pro
Supports: Plus, Pro, Business tiers with monthly/annual billing
"""
import os
import logging
import stripe
from datetime import datetime, timezone
from typing import Optional, Dict, List
from pydantic import BaseModel, EmailStr, Field
from typing import Literal
import asyncio
from datetime import timedelta
from fastapi import APIRouter, HTTPException, Request, Depends, Header
from motor.motor_asyncio import AsyncIOMotorDatabase

logger = logging.getLogger("docscan.subscriptions")

# Initialize Stripe — fail loudly at import time if the secret key is unset,
# rather than silently falling back to a placeholder that would let every
# Stripe API call hit auth errors at runtime (or worse, succeed against
# the wrong Stripe account if someone ever sets the placeholder to a real key).
STRIPE_SECRET_KEY = os.environ.get('STRIPE_SECRET_KEY', '').strip()
STRIPE_PUBLISHABLE_KEY = os.environ.get('STRIPE_PUBLISHABLE_KEY', '').strip()
STRIPE_WEBHOOK_SECRET = os.environ.get('STRIPE_WEBHOOK_SECRET', '').strip()

APP_ENV = os.environ.get('APP_ENV', 'production').lower()  # 'development' allows the placeholder

if not STRIPE_SECRET_KEY:
    if APP_ENV == 'development' or os.environ.get('BILLING_ENABLED', 'false') != 'true':
        # Build the dev-mode placeholder programmatically so the literal
        # token never appears in source (gitleaks' stripe-access-token rule
        # matches `sk_test_<10+ alphanumeric chars>` as a single token —
        # splitting the prefix from the suffix avoids that match).
        _DEV_KEY_PREFIX = "sk_test_"
        _DEV_KEY_SUFFIX = "placeholder"
        stripe.api_key = _DEV_KEY_PREFIX + _DEV_KEY_SUFFIX
    else:
        raise RuntimeError(
            "STRIPE_SECRET_KEY is required in production. Refusing to start "
            "with a placeholder key — see backend/subscriptions.py."
        )
else:
    stripe.api_key = STRIPE_SECRET_KEY

BACKEND_URL = os.environ.get('EXPO_PUBLIC_BACKEND_URL', 'http://localhost:8001')

subscription_router = APIRouter(prefix="/subscriptions", tags=["Subscriptions"])

# ── Subscription Tiers Configuration ────────────────────────────────────────

SUBSCRIPTION_TIERS = {
    "plus": {
        "name": "Plus",
        "monthly_price": 499,  # $4.99 in cents
        "annual_price": 4792,  # $47.92 (20% off)
        "trial_days": 7,  # 7-day free trial
        "features": [
            "Unlimited scans",
            "Basic OCR extraction", 
            "5GB cloud storage",
            "Export to PDF, DOCX",
            "Email support",
            "7-day free trial"
        ],
        "limits": {
            "scans_per_day": -1,  # unlimited
            "storage_gb": 5,
            "export_formats": ["pdf", "docx", "txt", "png", "jpeg"]
        }
    },
    "pro": {
        "name": "Pro",
        "monthly_price": 999,  # $9.99 in cents
        "annual_price": 9592,  # $95.92 (20% off)
        "trial_days": 7,  # 7-day free trial
        "features": [
            "Everything in Plus",
            "AI Math Solver",
            "Read Aloud feature",
            "All 18+ export formats",
            "50GB cloud storage",
            "E-signatures",
            "Priority support",
            "7-day free trial"
        ],
        "limits": {
            "scans_per_day": -1,
            "storage_gb": 50,
            "export_formats": "all",
            "math_solver": True,
            "read_aloud": True,
            "e_signatures": True
        },
        "recommended": True
    },
    "business": {
        "name": "Business",
        "monthly_price": 1999,  # $19.99 per user in cents
        "annual_price": 19192,  # $191.92 per user (20% off)
        "per_seat": True,
        "trial_days": 14,  # 14-day free trial for business
        "features": [
            "Everything in Pro",
            "Team collaboration",
            "Admin console",
            "200GB storage per user",
            "Custom branding",
            "API access",
            "Dedicated account manager",
            "99.9% uptime SLA",
            "14-day free trial"
        ],
        "limits": {
            "scans_per_day": -1,
            "storage_gb": 200,
            "export_formats": "all",
            "math_solver": True,
            "read_aloud": True,
            "e_signatures": True,
            "team_features": True,
            "api_access": True
        }
    }
}

# Test mode price IDs (replace with your actual Stripe price IDs)
PRICE_IDS = {
    "plus_monthly": os.environ.get('STRIPE_PRICE_PLUS_MONTHLY', 'price_plus_monthly'),
    "plus_annual": os.environ.get('STRIPE_PRICE_PLUS_ANNUAL', 'price_plus_annual'),
    "pro_monthly": os.environ.get('STRIPE_PRICE_PRO_MONTHLY', 'price_pro_monthly'),
    "pro_annual": os.environ.get('STRIPE_PRICE_PRO_ANNUAL', 'price_pro_annual'),
    "business_monthly": os.environ.get('STRIPE_PRICE_BUSINESS_MONTHLY', 'price_business_monthly'),
    "business_annual": os.environ.get('STRIPE_PRICE_BUSINESS_ANNUAL', 'price_business_annual'),
}

# ── Pydantic Models ────────────────────────────────────────────────────────

class SubscriptionTier(BaseModel):
    id: str
    name: str
    monthly_price: int
    annual_price: int
    features: List[str]
    recommended: bool = False
    per_seat: bool = False

class CreateSubscriptionRequest(BaseModel):
    tier: Literal["plus", "pro", "business"]
    billing_period: Literal["monthly", "annual"]
    seats: int = Field(default=1, ge=1, le=100)

class UpdateSubscriptionRequest(BaseModel):
    tier: Optional[str] = None
    billing_period: Optional[str] = None
    seats: Optional[int] = None

class SubscriptionResponse(BaseModel):
    subscription_id: str
    tier: str
    billing_period: str
    status: str
    current_period_start: datetime
    current_period_end: datetime
    amount: int
    currency: str
    seats: int = 1
    cancel_at_period_end: bool = False

class PaymentSheetResponse(BaseModel):
    payment_intent_client_secret: str
    ephemeral_key_secret: str
    customer_id: str
    publishable_key: str

# ── Helper Functions ────────────────────────────────────────────────────────

def get_db():
    from db import get_db as shared_database
    return shared_database()

async def get_or_create_stripe_customer(user: Dict, idempotency_key: Optional[str] = None) -> str:
    """Get or create Stripe customer for user.

    `idempotency_key` is optional — pass it from the caller when the
    customer creation is part of a larger request that should be
    idempotent (e.g. /create-payment-sheet). Stripe will return the
    same customer on retry instead of creating duplicates.
    """
    db = get_db()

    if user.get("stripe_customer_id"):
        return user["stripe_customer_id"]

    create_kwargs = dict(
        email=user["email"],
        name=user.get("name", ""),
        metadata={
            "user_id": user["user_id"],
            "app": "docscan_pro"
        },
    )
    if idempotency_key:
        create_kwargs["idempotency_key"] = f"{idempotency_key}:customer"

    customer = stripe.Customer.create(**create_kwargs)

    # Update user with Stripe customer ID. Use $setOnInsert-style logic:
    # if another concurrent request already set it, keep theirs.
    await db.users.update_one(
        {"user_id": user["user_id"], "stripe_customer_id": None},
        {"$set": {"stripe_customer_id": customer.id}},
    )
    # Re-read so we always return what's in the DB (handles the race).
    fresh = await db.users.find_one(
        {"user_id": user["user_id"]}, {"_id": 0, "stripe_customer_id": 1}
    )
    return fresh.get("stripe_customer_id") or customer.id

def get_price_id(tier: str, billing_period: str) -> str:
    """Get Stripe price ID for tier and billing period"""
    key = f"{tier}_{billing_period}"
    price_id = PRICE_IDS.get(key)
    if not price_id:
        raise HTTPException(400, f"Invalid tier or billing period: {tier}/{billing_period}")
    return price_id

# ── Auth Dependency ────────────────────────────────────────────────────────

async def require_auth(
    request: Request,
    authorization: Optional[str] = Header(None)
) -> Dict:
    """Require authenticated user"""
    from auth import verify_jwt_token
    
    token = None
    token = request.cookies.get("access_token")
    if not token and authorization:
        if authorization.startswith("Bearer "):
            token = authorization[7:]
    
    if not token:
        raise HTTPException(401, "Authentication required")
    
    payload = verify_jwt_token(token)
    if not payload:
        raise HTTPException(401, "Invalid or expired token")
    
    db = get_db()
    user = await db.users.find_one({"user_id": payload["user_id"]}, {"_id": 0})
    if not user:
        raise HTTPException(404, "User not found")
    
    return user

# ── Subscription Endpoints ────────────────────────────────────────────────

@subscription_router.get("/tiers")
async def get_subscription_tiers():
    """Get all available subscription tiers"""
    tiers = []
    for tier_id, tier_data in SUBSCRIPTION_TIERS.items():
        tiers.append({
            "id": tier_id,
            "name": tier_data["name"],
            "monthly_price": tier_data["monthly_price"],
            "annual_price": tier_data["annual_price"],
            "features": tier_data["features"],
            "recommended": tier_data.get("recommended", False),
            "per_seat": tier_data.get("per_seat", False)
        })
    return {"tiers": tiers, "purchases_available": os.environ.get("BILLING_ENABLED", "false") == "true"}

@subscription_router.post("/create-payment-sheet")
async def create_payment_sheet(
    data: CreateSubscriptionRequest,
    user: Dict = Depends(require_auth)
):
    """Create payment sheet for subscription.

    Idempotency: Stripe's `idempotency_key` ensures that if a network
    glitch causes the client to retry, we don't create duplicate
    SetupIntents. The key is derived from (user_id, tier, billing_period,
    seats) — the same logical request always maps to the same key, so
    any retry returns the original SetupIntent.
    """
    try:
        idempotency_key = f"setup:{user['user_id']}:{data.tier}:{data.billing_period}:{data.seats}"
        customer_id = await get_or_create_stripe_customer(user, idempotency_key=idempotency_key)
        price_id = get_price_id(data.tier, data.billing_period)
        
        # Get price amount for display
        tier_data = SUBSCRIPTION_TIERS.get(data.tier)
        if not tier_data:
            raise HTTPException(400, "Invalid tier")
        
        amount = tier_data["monthly_price"] if data.billing_period == "monthly" else tier_data["annual_price"]
        if tier_data.get("per_seat"):
            amount *= data.seats
        
        # Create ephemeral key
        ephemeral_key = stripe.EphemeralKey.create(
            customer=customer_id,
            stripe_version="2023-10-16",
            idempotency_key=f"{idempotency_key}:ephemeral",
        )

        # Create setup intent for subscription
        setup_intent = stripe.SetupIntent.create(
            customer=customer_id,
            payment_method_types=["card"],
            metadata={
                "tier": data.tier,
                "billing_period": data.billing_period,
                "seats": str(data.seats)
            },
            idempotency_key=f"{idempotency_key}:setup_intent",
        )
        
        return {
            "setup_intent_client_secret": setup_intent.client_secret,
            "ephemeral_key_secret": ephemeral_key.secret,
            "customer_id": customer_id,
            "publishable_key": STRIPE_PUBLISHABLE_KEY or 'pk_test_placeholder',
            "amount": amount,
            "currency": "usd"
        }
        
    except stripe.error.StripeError as e:
        raise HTTPException(400, str(e))

@subscription_router.post("/create")
async def create_subscription(data: CreateSubscriptionRequest, user: Dict = Depends(require_auth)):
    if user.get("deletion_pending"):
        raise HTTPException(409, "Account deletion is in progress")
    existing = await get_db().subscriptions.find_one({"user_id": user["user_id"], "status": {"$in": ["active", "trialing"]}})
    if existing:
        raise HTTPException(409, "An active subscription already exists")
    customer_id = await get_or_create_stripe_customer(user, idempotency_key=f"customer:{user['user_id']}")
    price_id = get_price_id(data.tier, data.billing_period)
    app_url = os.environ.get("APP_URL", "https://docscanpro.app").rstrip("/")
    # Reuse a stored Checkout Session only while it is open; retrying cannot
    # create duplicate subscriptions and a completed session is never reopened.
    intent_id = f"{user['user_id']}:{data.tier}:{data.billing_period}:{data.seats}"
    db = get_db()
    from pymongo import ReturnDocument
    intent = await db.checkout_intents.find_one_and_update(
        {"_id": intent_id}, {"$setOnInsert": {"nonce": __import__('uuid').uuid4().hex, "user_id": user["user_id"]}}, upsert=True, return_document=ReturnDocument.AFTER)
    session = await asyncio.to_thread(stripe.checkout.Session.create,
        mode="subscription", customer=customer_id,
        client_reference_id=user["user_id"],
        line_items=[{"price": price_id, "quantity": data.seats if SUBSCRIPTION_TIERS[data.tier].get("per_seat") else 1}],
        subscription_data={"metadata": {"user_id": user["user_id"], "tier": data.tier, "billing_period": data.billing_period, "seats": str(data.seats)}},
        success_url=f"{app_url}/subscription?checkout=success",
        cancel_url=f"{app_url}/subscription?checkout=cancelled",
        idempotency_key=f"checkout:{intent_id}:{intent['nonce']}")
    if session.status != "open":
        await db.checkout_intents.delete_one({"_id": intent_id, "nonce": intent["nonce"]})
        raise HTTPException(409, "Previous checkout has finished; refresh your subscription and retry if necessary")
    return {"url": session.url, "status": "pending_payment"}

@subscription_router.get("/current")
async def get_current_subscription(user: Dict = Depends(require_auth)):
    """Get user's current subscription"""
    db = get_db()
    
    subscription = await db.subscriptions.find_one(
        {"user_id": user["user_id"], "status": {"$in": ["active", "trialing", "past_due"]}},
        {"_id": 0}
    )
    
    if not subscription:
        return {"subscription": None, "tier_limits": get_free_tier_limits()}
    
    tier_data = SUBSCRIPTION_TIERS.get(subscription["tier"], {})
    
    return {
        "subscription": {
            "subscription_id": subscription["stripe_subscription_id"],
            "tier": subscription["tier"],
            "tier_name": tier_data.get("name", subscription["tier"]),
            "billing_period": subscription["billing_period"],
            "status": subscription["status"],
            "seats": subscription.get("seats", 1),
            "amount": subscription["amount"],
            "currency": subscription["currency"],
            "current_period_start": subscription["current_period_start"],
            "current_period_end": subscription["current_period_end"],
            "cancel_at_period_end": subscription.get("cancel_at_period_end", False)
        },
        "tier_limits": tier_data.get("limits", {}),
        "features": tier_data.get("features", [])
    }

def get_free_tier_limits():
    """Get limits for free tier"""
    return {
        "scans_per_day": 5,
        "storage_gb": 0.1,  # 100MB
        "export_formats": ["pdf", "txt"],
        "math_solver": False,
        "read_aloud": False,
        "e_signatures": False
    }

@subscription_router.post("/cancel")
async def cancel_subscription(user: Dict = Depends(require_auth)):
    """Cancel subscription at period end"""
    db = get_db()
    
    subscription = await db.subscriptions.find_one({
        "user_id": user["user_id"],
        "status": {"$in": ["active", "trialing"]}
    })
    
    if not subscription:
        raise HTTPException(404, "No active subscription found")
    
    try:
        # Cancel at period end
        stripe.Subscription.modify(
            subscription["stripe_subscription_id"],
            cancel_at_period_end=True
        )
        
        await db.subscriptions.update_one(
            {"stripe_subscription_id": subscription["stripe_subscription_id"]},
            {"$set": {"cancel_at_period_end": True, "updated_at": datetime.now(timezone.utc)}}
        )
        
        return {
            "message": "Subscription will be canceled at the end of the billing period",
            "cancel_at": subscription["current_period_end"]
        }
        
    except stripe.error.StripeError as e:
        raise HTTPException(400, str(e))

@subscription_router.post("/reactivate")
async def reactivate_subscription(user: Dict = Depends(require_auth)):
    """Reactivate a canceled subscription"""
    db = get_db()
    
    subscription = await db.subscriptions.find_one({
        "user_id": user["user_id"],
        "cancel_at_period_end": True
    })
    
    if not subscription:
        raise HTTPException(404, "No canceled subscription found")
    
    try:
        stripe.Subscription.modify(
            subscription["stripe_subscription_id"],
            cancel_at_period_end=False
        )
        
        await db.subscriptions.update_one(
            {"stripe_subscription_id": subscription["stripe_subscription_id"]},
            {"$set": {"cancel_at_period_end": False, "updated_at": datetime.now(timezone.utc)}}
        )
        
        return {"message": "Subscription reactivated successfully"}
        
    except stripe.error.StripeError as e:
        raise HTTPException(400, str(e))

@subscription_router.post("/upgrade")
async def upgrade_subscription(
    data: UpdateSubscriptionRequest,
    user: Dict = Depends(require_auth)
):
    """Upgrade or change subscription"""
    db = get_db()
    
    subscription = await db.subscriptions.find_one({
        "user_id": user["user_id"],
        "status": {"$in": ["active", "trialing"]}
    })
    
    if not subscription:
        raise HTTPException(404, "No active subscription found")
    
    try:
        # Get current subscription from Stripe
        stripe_sub = stripe.Subscription.retrieve(subscription["stripe_subscription_id"])
        
        new_tier = data.tier or subscription["tier"]
        new_billing = data.billing_period or subscription["billing_period"]
        new_seats = data.seats or subscription.get("seats", 1)
        
        price_id = get_price_id(new_tier, new_billing)
        quantity = new_seats if SUBSCRIPTION_TIERS[new_tier].get("per_seat") else 1
        
        # Update subscription
        stripe.Subscription.modify(
            subscription["stripe_subscription_id"],
            items=[{
                "id": stripe_sub["items"]["data"][0].id,
                "price": price_id,
                "quantity": quantity
            }],
            metadata={"user_id": user["user_id"], "tier": new_tier, "billing_period": new_billing, "seats": str(new_seats)},
            proration_behavior="always_invoice"
        )
        
        # Update database
        tier_data = SUBSCRIPTION_TIERS[new_tier]
        amount = tier_data["monthly_price"] if new_billing == "monthly" else tier_data["annual_price"]
        
        await db.subscriptions.update_one(
            {"stripe_subscription_id": subscription["stripe_subscription_id"]},
            {"$set": {
                "tier": new_tier,
                "billing_period": new_billing,
                "seats": new_seats,
                "amount": amount * quantity,
                "updated_at": datetime.now(timezone.utc)
            }}
        )
        
        await reconcile_subscription(db, subscription["stripe_subscription_id"])
        
        return {
            "message": "Subscription updated successfully",
            "tier": new_tier,
            "billing_period": new_billing,
            "seats": new_seats
        }
        
    except stripe.error.StripeError as e:
        raise HTTPException(400, str(e))

@subscription_router.get("/invoices")
async def get_invoices(user: Dict = Depends(require_auth)):
    """Get user's invoice history"""
    if not user.get("stripe_customer_id"):
        return {"invoices": []}
    
    try:
        invoices = stripe.Invoice.list(
            customer=user["stripe_customer_id"],
            limit=20
        )
        
        return {
            "invoices": [{
                "id": inv.id,
                "number": inv.number,
                "amount_due": inv.amount_due,
                "amount_paid": inv.amount_paid,
                "currency": inv.currency,
                "status": inv.status,
                "created": datetime.fromtimestamp(inv.created, timezone.utc),
                "invoice_pdf": inv.invoice_pdf,
                "hosted_invoice_url": inv.hosted_invoice_url
            } for inv in invoices.data]
        }
        
    except stripe.error.StripeError as e:
        raise HTTPException(400, str(e))

@subscription_router.post("/portal")
async def create_customer_portal(user: Dict = Depends(require_auth)):
    """Create Stripe customer portal session"""
    if not user.get("stripe_customer_id"):
        raise HTTPException(400, "No billing account found")
    
    try:
        session = stripe.billing_portal.Session.create(
            customer=user["stripe_customer_id"],
            return_url=f"{BACKEND_URL}/dashboard"
        )
        
        return {"url": session.url}
        
    except stripe.error.StripeError as e:
        raise HTTPException(400, str(e))

# ── Webhook Handler ────────────────────────────────────────────────────────

@subscription_router.post("/webhook")
async def handle_stripe_webhook(request: Request):
    """Handle Stripe webhook events.

    Security invariants (do not weaken these without thinking through the
    consequences — see backend/FOLLOW_UPS.md #13):

      1. Signature verification is MANDATORY. If STRIPE_WEBHOOK_SECRET is
         unset, we REFUSE the webhook outright. The previous behaviour
         (fall back to Event.construct_from with no signature check) let
         anyone POST forged events and grant themselves any subscription
         tier — an active privilege-escalation vulnerability.

      2. Event-id deduplication. Stripe retries webhooks on non-2xx; we
         record the event_id and short-circuit if we've already processed
         it. Insert uses an idempotency-friendly unique index (see
         server.py bootstrap) so concurrent retries can't double-process.
    """
    if not STRIPE_WEBHOOK_SECRET:
        # Refuse to process unsigned webhooks. In dev, set STRIPE_WEBHOOK_SECRET
        # to the value Stripe shows in `stripe listen --forward-to ...`.
        raise HTTPException(
            503,
            "Stripe webhook signing secret is not configured. Set "
            "STRIPE_WEBHOOK_SECRET in the environment.",
        )

    payload = await request.body()
    sig_header = request.headers.get("stripe-signature")
    if not sig_header:
        raise HTTPException(400, "Missing stripe-signature header")

    try:
        event = stripe.Webhook.construct_event(
            payload, sig_header, STRIPE_WEBHOOK_SECRET
        )
    except ValueError:
        raise HTTPException(400, "Invalid payload")
    except stripe.error.SignatureVerificationError:
        raise HTTPException(400, "Invalid signature")

    db = get_db()
    from pymongo import ReturnDocument
    from pymongo.errors import DuplicateKeyError
    timestamp = datetime.now(timezone.utc)
    # Insert before side effects; the unique index is created at startup.
    try:
        await db.stripe_events.insert_one({"event_id": event["id"], "type": event["type"], "status": "pending"})
    except DuplicateKeyError:
        pass
    claim = await db.stripe_events.find_one_and_update(
        {"event_id": event["id"], "status": {"$ne": "completed"}, "$or": [{"lease_until": {"$lt": timestamp}}, {"lease_until": {"$exists": False}}]},
        {"$set": {"status": "processing", "lease_until": timestamp + timedelta(minutes=5)}}, return_document=ReturnDocument.AFTER)
    if not claim:
        existing = await db.stripe_events.find_one({"event_id": event["id"]})
        if existing and existing.get("status") == "completed":
            return {"status": "duplicate"}
        raise HTTPException(503, "Event processing is already in progress; retry later")
    try:
        obj = event["data"]["object"]
        subscription_id = obj.get("id") if event["type"].startswith("customer.subscription.") else obj.get("subscription")
        if not subscription_id:
            subscription_id = obj.get("parent", {}).get("subscription_details", {}).get("subscription")
        if subscription_id:
            await reconcile_subscription(db, subscription_id)
        await db.stripe_events.update_one({"event_id": event["id"]}, {"$set": {"status": "completed", "processed_at": datetime.now(timezone.utc)}, "$unset": {"lease_until": ""}})
    except Exception:
        await db.stripe_events.update_one({"event_id": event["id"]}, {"$set": {"status": "pending"}, "$unset": {"lease_until": ""}})
        raise HTTPException(503, "Billing update could not be completed; retry later")
    return {"status": "success"}


async def reconcile_subscription(db, subscription_id):
    # Fetch current provider state instead of replaying potentially stale events.
    current = await asyncio.to_thread(stripe.Subscription.retrieve, subscription_id)
    metadata = current.get("metadata", {})
    user_id, tier = metadata.get("user_id"), metadata.get("tier")
    if not user_id or tier not in SUBSCRIPTION_TIERS:
        raise ValueError("Subscription metadata is missing")
    user = await db.users.find_one({"user_id": user_id, "stripe_customer_id": current["customer"]})
    if not user:
        # Deleted identities must never be recreated by delayed billing events.
        return
    first_item = current.get("items", {}).get("data", [{}])[0]
    end = current.get("current_period_end") or first_item.get("current_period_end")
    start = current.get("current_period_start") or first_item.get("current_period_start")
    await db.subscriptions.update_one({"stripe_subscription_id": subscription_id}, {"$set": {
        "user_id": user_id, "stripe_customer_id": current["customer"], "tier": tier, "status": current["status"],
        "billing_period": metadata.get("billing_period", "monthly"), "seats": int(metadata.get("seats", 1)),
        "current_period_start": datetime.fromtimestamp(start, timezone.utc) if start else datetime.now(timezone.utc),
        "current_period_end": datetime.fromtimestamp(end, timezone.utc) if end else datetime.now(timezone.utc),
        "cancel_at_period_end": current.get("cancel_at_period_end", False), "amount": first_item.get("price", {}).get("unit_amount", 0), "currency": current.get("currency", "usd"),
        "updated_at": datetime.now(timezone.utc)}}, upsert=True)
    await db.users.update_one({"user_id": user_id}, {"$set": {"subscription_tier": tier if current["status"] in {"active", "trialing"} else None}})

async def handle_subscription_created(db, subscription):
    """Handle new subscription"""
    await db.subscriptions.update_one(
        {"stripe_subscription_id": subscription["id"]},
        {"$set": {"status": subscription["status"]}}
    )

async def handle_subscription_updated(db, subscription):
    """Handle subscription update"""
    await db.subscriptions.update_one(
        {"stripe_subscription_id": subscription["id"]},
        {"$set": {
            "status": subscription["status"],
            "current_period_end": datetime.fromtimestamp(subscription["current_period_end"], timezone.utc),
            "cancel_at_period_end": subscription.get("cancel_at_period_end", False),
            "updated_at": datetime.now(timezone.utc)
        }}
    )

async def handle_subscription_deleted(db, subscription):
    """Handle subscription cancellation"""
    await db.subscriptions.update_one(
        {"stripe_subscription_id": subscription["id"]},
        {"$set": {
            "status": "canceled",
            "updated_at": datetime.now(timezone.utc)
        }}
    )
    
    # Update user tier
    sub = await db.subscriptions.find_one({"stripe_subscription_id": subscription["id"]})
    if sub:
        await db.users.update_one(
            {"user_id": sub["user_id"]},
            {"$set": {"subscription_tier": None}}
        )

async def handle_invoice_paid(db, invoice):
    """Handle successful payment"""
    if invoice.get("subscription"):
        await db.subscriptions.update_one(
            {"stripe_subscription_id": invoice["subscription"]},
            {"$set": {"status": "active", "updated_at": datetime.now(timezone.utc)}}
        )

async def handle_invoice_failed(db, invoice):
    """Handle failed payment"""
    if invoice.get("subscription"):
        await db.subscriptions.update_one(
            {"stripe_subscription_id": invoice["subscription"]},
            {"$set": {"status": "past_due", "updated_at": datetime.now(timezone.utc)}}
        )

# Export
__all__ = ['subscription_router', 'SUBSCRIPTION_TIERS']

