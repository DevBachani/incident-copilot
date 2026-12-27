"""cart — in-memory cart state (a real Redis backs this in the Helm chart later)."""

from __future__ import annotations

from fastapi import Body

from shop.common.app import create_app

app = create_app("cart")

MAX_ITEMS = 20
_carts: dict[str, list[dict]] = {}


@app.get("/cart/{cart_id}")
def get_cart(cart_id: str) -> dict:
    return {"id": cart_id, "items": _carts.get(cart_id, [])}


@app.post("/cart/{cart_id}")
def add_item(cart_id: str, item: dict = Body(default={})) -> dict:
    # Keep only recent items: the load generator reuses one cart, which would otherwise grow
    # without limit and make every service slower the longer the shop runs.
    _carts[cart_id] = [*_carts.get(cart_id, []), item][-MAX_ITEMS:]
    return {"id": cart_id, "items": _carts[cart_id]}
