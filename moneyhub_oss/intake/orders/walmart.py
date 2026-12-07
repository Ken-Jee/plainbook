from __future__ import annotations

from .base import OrderParser

LAYOUT = ("Order Number", "Order Date", "Seller", "Product Name", "Quantity", "Unit Price",
          "Line Total", "Order Total", "Tax", "Shipping", "Currency")


class WalmartParser(OrderParser):
    name = "walmart_orders"
    source = "walmart"
    layout = LAYOUT
