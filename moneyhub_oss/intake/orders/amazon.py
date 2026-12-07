from __future__ import annotations

from .base import OrderParser

LAYOUT = ("Order ID", "Order Date", "Merchant", "Item Title", "Quantity", "Unit Price",
          "Item Total", "Order Total", "Tax", "Shipping", "Currency")


class AmazonParser(OrderParser):
    name = "amazon_orders"
    source = "amazon"
    layout = LAYOUT
