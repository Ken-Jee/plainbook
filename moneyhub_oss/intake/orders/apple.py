from __future__ import annotations

from .base import OrderParser

LAYOUT = ("Order Number", "Purchase Date", "Vendor", "Item", "Qty", "Unit Price",
          "Line Total", "Order Total", "Tax", "Shipping Fee", "Currency")


class AppleParser(OrderParser):
    name = "apple_orders"
    source = "apple"
    layout = LAYOUT
