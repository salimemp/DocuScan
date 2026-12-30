"""Atomic daily reservations; batch scans charge one unit per document."""
from datetime import datetime, timezone, timedelta
from fastapi import HTTPException
from db import db
from pymongo import ReturnDocument


async def reserve_daily(owner_id, maximum, units=1):
    if maximum == -1:
        return None
    if not isinstance(units, int) or units < 1 or units > 10 or units > maximum:
        raise HTTPException(429, "Daily scan limit reached")
    day = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    identity = f'{owner_id}:{day}'
    await db.daily_usage.update_one({'_id': identity}, {'$setOnInsert': {'count': 0, 'user_id': owner_id, 'expires_at': datetime.now(timezone.utc) + timedelta(days=2)}}, upsert=True)
    reserved = await db.daily_usage.find_one_and_update({'_id': identity, 'count': {'$lte': maximum - units}}, {'$inc': {'count': units}}, return_document=ReturnDocument.AFTER)
    if not reserved:
        raise HTTPException(429, "Daily scan limit reached")
    return identity, units


async def refund_daily(reservation):
    if reservation:
        identity, units = reservation
        await db.daily_usage.update_one({'_id': identity, 'count': {'$gte': units}}, {'$inc': {'count': -units}})
