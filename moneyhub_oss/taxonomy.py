from __future__ import annotations

import re
from collections import defaultdict

ROLES = ("income", "fixed", "essential", "debt", "subscription", "discretionary", "fees", "unsorted", "transfer")
OUTFLOW_ROLES = ("fixed", "essential", "debt", "subscription", "discretionary", "fees", "unsorted")
ROLE_LABEL = {"income": "Income", "fixed": "Fixed bills", "essential": "Essentials", "debt": "Debt payments",
              "subscription": "Subscriptions", "discretionary": "Discretionary", "fees": "Fees & interest",
              "unsorted": "Unsorted", "transfer": "Transfers"}

DEFAULT_NODES = [
    ("income", None, "Income", "income"),
    ("income.pay", "income", "Paycheck", None),
    ("income.other", "income", "Other income", None),
    ("bills", None, "Fixed bills", "fixed"),
    ("rent", "bills", "Rent", None),
    ("utilities", "bills", "Utilities", None),
    ("utilities.electric", "utilities", "Electric", None),
    ("utilities.water", "utilities", "Water", None),
    ("utilities.internet", "utilities", "Internet", None),
    ("utilities.phone", "utilities", "Phone", None),
    ("insurance", "bills", "Insurance", None),
    ("insurance.car", "insurance", "Car insurance", None),
    ("essentials", None, "Essentials", "essential"),
    ("groceries", "essentials", "Groceries", None),
    ("transport", "essentials", "Transport", None),
    ("transport.gas", "transport", "Gas", None),
    ("transport.rideshare", "transport", "Rideshare", None),
    ("transport.car", "transport", "Car care, parking, tolls", None),
    ("health", "essentials", "Health", None),
    ("health.pharmacy", "health", "Pharmacy", None),
    ("health.care", "health", "Doctor & dental", None),
    ("household", "essentials", "Household", None),
    ("debt", None, "Debt payments", "debt"),
    ("debt.loan", "debt", "Loans", None),
    ("debt.collections", "debt", "Collections & settlements", None),
    ("subscriptions", None, "Subscriptions", "subscription"),
    ("subscriptions.tech", "subscriptions", "Tech & AI", None),
    ("subscriptions.tech.ai", "subscriptions.tech", "AI", None),
    ("subscriptions.tech.software", "subscriptions.tech", "Software & SaaS", None),
    ("subscriptions.tech.cloud", "subscriptions.tech", "Hosting & cloud", None),
    ("subscriptions.media", "subscriptions", "Media", None),
    ("subscriptions.media.streaming", "subscriptions.media", "Streaming", None),
    ("subscriptions.media.music", "subscriptions.media", "Music & audio", None),
    ("subscriptions.other", "subscriptions", "Other subscriptions", None),
    ("discretionary", None, "Discretionary", "discretionary"),
    ("dining", "discretionary", "Food out", None),
    ("dining.restaurants", "dining", "Restaurants", None),
    ("dining.fast_food", "dining", "Fast food", None),
    ("dining.delivery", "dining", "Delivery", None),
    ("dining.coffee", "dining", "Coffee", None),
    ("shopping", "discretionary", "Shopping", None),
    ("shopping.online", "shopping", "Online", None),
    ("shopping.clothing", "shopping", "Clothing", None),
    ("shopping.home", "shopping", "Home & furniture", None),
    ("tech", "discretionary", "Tech", None),
    ("tech.hardware", "tech", "Hardware & parts", None),
    ("tech.gadgets", "tech", "Gadgets & accessories", None),
    ("fun", "discretionary", "Fun", None),
    ("fun.games", "fun", "Games", None),
    ("fun.events", "fun", "Events & outings", None),
    ("personal", "discretionary", "Personal", None),
    ("personal.hair", "personal", "Hair & grooming", None),
    ("personal.gifts", "personal", "Gifts & giving", None),
    ("travel", "discretionary", "Travel", None),
    ("fees", None, "Fees & interest", "fees"),
    ("fees.interest", "fees", "Interest charges", None),
    ("fees.bank", "fees", "Bank & ATM fees", None),
    ("fees.foreign", "fees", "Foreign transaction fees", None),
    ("other", None, "Unsorted", "unsorted"),
    ("transfer", None, "Transfers", "transfer"),
    ("transfer.own", "transfer", "Between my accounts", None),
    ("transfer.card_payment", "transfer", "Card payments", None),
    ("transfer.advance", "transfer", "Pay advance in and out", None),
    ("transfer.p2p", "transfer", "Zelle, Venmo and the like", None),
    ("transfer.ignored", "transfer", "Ignored (not spending)", None),
]

PLAID_MAP = [
    ("RENT_AND_UTILITIES_RENT", "rent"),
    ("RENT_AND_UTILITIES_GAS_AND_ELECTRICITY", "utilities.electric"),
    ("RENT_AND_UTILITIES_WATER", "utilities.water"),
    ("RENT_AND_UTILITIES_INTERNET_AND_CABLE", "utilities.internet"),
    ("RENT_AND_UTILITIES_TELEPHONE", "utilities.phone"),
    ("RENT_AND_UTILITIES", "utilities"),
    ("GENERAL_SERVICES_INSURANCE", "insurance"),
    ("FOOD_AND_DRINK_GROCERIES", "groceries"),
    ("FOOD_AND_DRINK_FAST_FOOD", "dining.fast_food"),
    ("FOOD_AND_DRINK_COFFEE", "dining.coffee"),
    ("FOOD_AND_DRINK_RESTAURANT", "dining.restaurants"),
    ("FOOD_AND_DRINK", "dining"),
    ("TRANSPORTATION_GAS", "transport.gas"),
    ("TRANSPORTATION_TAXIS_AND_RIDE_SHARES", "transport.rideshare"),
    ("TRANSPORTATION_PARKING", "transport.car"),
    ("TRANSPORTATION_TOLLS", "transport.car"),
    ("TRANSPORTATION", "transport"),
    ("GENERAL_MERCHANDISE_ONLINE_MARKETPLACES", "shopping.online"),
    ("GENERAL_MERCHANDISE_CLOTHING_AND_ACCESSORIES", "shopping.clothing"),
    ("GENERAL_MERCHANDISE_ELECTRONICS", "tech.gadgets"),
    ("GENERAL_MERCHANDISE", "shopping"),
    ("HOME_IMPROVEMENT", "shopping.home"),
    ("ENTERTAINMENT_TV_AND_MOVIES", "subscriptions.media.streaming"),
    ("ENTERTAINMENT_MUSIC_AND_AUDIO", "subscriptions.media.music"),
    ("ENTERTAINMENT_VIDEO_GAMES", "fun.games"),
    ("ENTERTAINMENT_SPORTING_EVENTS", "fun.events"),
    ("ENTERTAINMENT", "fun"),
    ("MEDICAL_PHARMACIES_AND_SUPPLEMENTS", "health.pharmacy"),
    ("MEDICAL", "health.care"),
    ("PERSONAL_CARE_HAIR_AND_BEAUTY", "personal.hair"),
    ("PERSONAL_CARE_GYMS_AND_FITNESS_CENTERS", "subscriptions.other"),
    ("PERSONAL_CARE", "personal"),
    ("BANK_FEES_INTEREST_CHARGE", "fees.interest"),
    ("BANK_FEES_FOREIGN_TRANSACTION_FEES", "fees.foreign"),
    ("BANK_FEES", "fees.bank"),
    ("INCOME_WAGES", "income.pay"),
    ("INCOME", "income.other"),
    ("TRANSFER_IN_ACCOUNT_TRANSFER", "transfer.own"),
    ("TRANSFER_OUT_ACCOUNT_TRANSFER", "transfer.own"),
    ("TRANSFER_IN", "transfer"),
    ("TRANSFER_OUT", "transfer"),
    ("LOAN_PAYMENTS_CREDIT_CARD_PAYMENT", "transfer.card_payment"),
    ("LOAN_PAYMENTS_EWA", "transfer.advance"),
    ("LOAN_DISBURSEMENTS_EWA", "transfer.advance"),
    ("LOAN_PAYMENTS", "debt.loan"),
    ("LOAN_DISBURSEMENTS", "income.other"),
    ("GENERAL_SERVICES", "personal"),
    ("TRAVEL", "travel"),
    ("GOVERNMENT_AND_NON_PROFIT", "other"),
]

_SLUG = re.compile(r"[^a-z0-9]+")


def slug(label: str, parent: str | None = None) -> str:
    s = _SLUG.sub("_", label.lower()).strip("_")[:32] or "node"
    return f"{parent}.{s}" if parent else s


class Taxonomy:
    def __init__(self, nodes: list[dict]):
        self.nodes: dict[str, dict] = {}
        self.children: dict[str | None, list[str]] = defaultdict(list)
        for n in sorted(nodes, key=lambda n: (n.get("sort") or 0, n["label"])):
            self.nodes[n["id"]] = dict(n)
        for nid, n in self.nodes.items():
            parent = n.get("parent_id")
            if parent not in self.nodes:
                parent = None
                n["parent_id"] = None
            self.children[parent].append(nid)
        self._role: dict[str, str] = {}
        for nid in self.nodes:
            self._role[nid] = self._resolve_role(nid)

    @classmethod
    def default(cls) -> "Taxonomy":
        return cls([{"id": i, "parent_id": p, "label": l, "role": r, "sort": k} for k, (i, p, l, r) in enumerate(DEFAULT_NODES)])

    def _resolve_role(self, nid: str) -> str:
        seen = set()
        cur = nid
        while cur and cur not in seen:
            seen.add(cur)
            n = self.nodes.get(cur)
            if not n:
                break
            if n.get("role"):
                return n["role"]
            cur = n.get("parent_id")
        return "unsorted"

    def __contains__(self, nid: str) -> bool:
        return nid in self.nodes

    def role(self, nid: str) -> str:
        return self._role.get(nid, "unsorted")

    def label(self, nid: str) -> str:
        n = self.nodes.get(nid)
        return n["label"] if n else nid

    def active(self, nid: str) -> bool:
        n = self.nodes.get(nid)
        return bool(n) and not n.get("archived")

    def bucket(self, nid: str) -> str:
        cur = nid
        seen = set()
        while cur in self.nodes and self.nodes[cur].get("parent_id") and cur not in seen:
            seen.add(cur)
            cur = self.nodes[cur]["parent_id"]
        return cur if cur in self.nodes else "other"

    def ancestors(self, nid: str) -> list[str]:
        out = []
        cur = nid
        seen = set()
        while cur in self.nodes and cur not in seen:
            seen.add(cur)
            out.append(cur)
            cur = self.nodes[cur].get("parent_id")
        out.reverse()
        return out

    def path(self, nid: str) -> str:
        return " › ".join(self.label(a) for a in self.ancestors(nid)) if nid in self.nodes else nid

    def depth(self, nid: str) -> int:
        return len(self.ancestors(nid)) - 1

    def descendants(self, nid: str) -> list[str]:
        out = [nid]
        stack = [nid]
        while stack:
            cur = stack.pop()
            for c in self.children.get(cur, []):
                out.append(c)
                stack.append(c)
        return out

    def kids(self, nid: str | None) -> list[str]:
        return [c for c in self.children.get(nid, []) if not self.nodes[c].get("archived")]

    def buckets(self) -> list[str]:
        return self.kids(None)

    def leaf_for_plaid(self, primary: str | None, detailed: str | None) -> str:
        d, p = detailed or "", primary or ""
        for prefix, node in PLAID_MAP:
            if d.startswith(prefix) or p == prefix:
                return node if node in self.nodes else "other"
        return "other"

    def normalise(self, nid: str | None) -> str:
        seen = set()
        cur = nid
        while cur in self.nodes and cur not in seen:
            n = self.nodes[cur]
            if not n.get("archived"):
                return cur
            seen.add(cur)
            cur = n.get("merged_into") or n.get("parent_id")
        return cur if cur in self.nodes and not self.nodes[cur].get("archived") else "other"

    def plan_role(self, nid: str) -> str:
        r = self.role(nid)
        if r in ("essential", "discretionary", "unsorted"):
            return "flex"
        if r in ("fixed", "subscription", "debt"):
            return "fixed"
        if r == "income":
            return "income"
        if r == "transfer":
            return "excluded"
        return "other"

    def as_list(self) -> list[dict]:
        out = []
        for nid, n in self.nodes.items():
            out.append({"id": nid, "parent_id": n.get("parent_id"), "label": n["label"], "role": self.role(nid),
                        "own_role": n.get("role"), "depth": self.depth(nid), "path": self.path(nid),
                        "archived": bool(n.get("archived")), "sort": n.get("sort") or 0, "bucket": self.bucket(nid)})
        order = {nid: i for i, nid in enumerate(self.walk())}
        out.sort(key=lambda x: order.get(x["id"], 10**6))
        return out

    def walk(self, start: str | None = None) -> list[str]:
        out = []
        for c in self.children.get(start, []):
            out.append(c)
            out.extend(self.walk(c))
        return out

    def check(self) -> list[str]:
        problems = []
        for nid, n in self.nodes.items():
            p = n.get("parent_id")
            if p is not None and p not in self.nodes:
                problems.append(f"{nid}: parent missing")
            if n.get("role") and n["role"] not in ROLES:
                problems.append(f"{nid}: unknown role")
            seen, cur = set(), nid
            while cur is not None:
                if cur in seen:
                    problems.append(f"{nid}: cycle")
                    break
                seen.add(cur)
                cur = self.nodes.get(cur, {}).get("parent_id")
        return problems
