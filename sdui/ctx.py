"""Dependencies injected from main.py, so this package never imports main."""
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional


def _default_scope(caller: Dict[str, Any]) -> Optional[int]:
    return caller.get("location_id", caller.get("shop_id"))


@dataclass(frozen=True)
class Ctx:
    get_conn: Callable                 # context manager yielding a psycopg2 connection
    cart_dep: Callable                 # FastAPI dependency -> dict with user_id, username, (location_id | shop_id)
    admin_dep: Callable                # FastAPI dependency -> dict with username (admin only)
    scope_of: Callable = _default_scope  # caller -> int used for audience {"location_ids": [...]}
    push: Optional[Callable] = None    # (actor: str, audience: dict) -> None ; nudge carts after publish
