from __future__ import annotations

from .base import OrderParser

LAYOUT = ("Order ID", "Purchase Date", "Seller", "Item Title", "Quantity", "Item Price",
          "Item Total", "Order Total", "Sales Tax", "Shipping Cost", "Currency")


class EbayParser(OrderParser):
    name = "ebay_orders"
    source = "ebay"
    layout = LAYOUT
