from __future__ import annotations

import time
from typing import Optional

from app.config import settings
from app.exceptions import RateLimitError
from app.logging_config import get_logger
from app.redis_client import get_redis_client

logger = get_logger(__name__)


def check_rate_limit(actor_key: str, category: str, limit_per_minute: Optional[int] = None) -> None:
    """
    Fixed-window Redis-backed rate limiter (Bonus feature).
    Fails open on Redis errors so temporary Redis blips do not take down API traffic.
    """
    if not settings.enable_rate_limiting:
        return

    limits = {
        "default": settings.rate_limit_default_per_minute,
        "location": settings.rate_limit_location_per_minute,
        "orders": settings.rate_limit_orders_per_minute,
        "support": settings.rate_limit_support_per_minute,
    }
    limit = limit_per_minute if limit_per_minute is not None else limits.get(category, settings.rate_limit_default_per_minute)
    if limit <= 0:
        return

    now_sec = int(time.time())
    window = now_sec // 60
    retry_after = max(1, 60 - (now_sec % 60))
    redis_key = f"ratelimit:{category}:{actor_key}:{window}"

    try:
        r = get_redis_client()
        pipe = r.pipeline()
        pipe.incr(redis_key, 1)
        pipe.expire(redis_key, 70)
        count, _ = pipe.execute()
        if int(count) > limit:
            raise RateLimitError(
                retry_after=retry_after,
                message=f"Rate limit exceeded for {category} ({limit}/min)",
            )
    except RateLimitError:
        raise
    except Exception as exc:
        logger.warning("Rate limiter unavailable, failing open", extra={"error": str(exc), "category": category})
