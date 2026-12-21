"""What this shop sells, and what Zero-Bot charges your wallet for it."""

import math
import time
from datetime import datetime

import zb

# What Zero-Bot charges your wallet depends on where the server runs: a
# location can price a plan above its list price, a node can add a monthly
# surcharge, and a server renews at its own recorded price. So your price
# is a markup on the most Zero-Bot can charge, never on the list price,
# and that most is sent as expectedTotal: if Zero-Bot would charge more
# (a price changed), it refuses (409) instead, and nothing is taken.
MARKUP = 1.3  # 30% on top. Change it.

CYCLE_DAYS = {"weekly": 7, "15days": 15, "monthly": 30, "quarterly": 90, "semiannual": 180, "yearly": 365}
CYCLE_ALIASES = {"3months": "quarterly", "3month": "quarterly", "6months": "semiannual", "6month": "semiannual",
                 "semi-annual": "semiannual", "semiannually": "semiannual", "biannual": "semiannual",
                 "annual": "yearly", "annually": "yearly", "1year": "yearly", "15day": "15days",
                 "fortnightly": "15days"}


def catalog():
    """What this shop sells: the server plans of the tiers it may sell, the
    server types to run on them and the locations that can sell them. App
    plans (planType other than server) are not servers this shop sells; a
    node that cannot sell (sellable False, or in maintenance) and one of a
    tier this shop may not sell are left out."""
    me = zb.get("/me")
    allowed = {t.strip() for t in (me["tenant"].get("allowedTiers") or "").split(",") if t.strip()}
    allowed_lower = {t.lower() for t in allowed}
    plans = [p for p in zb.get("/plans").get("data", [])
             if (p.get("planType") or "server") == "server" and (not allowed or p.get("tier") in allowed)]
    nodes = []
    for n in zb.get("/nodes").get("data", []):
        if n.get("sellable") is False or n.get("maintenance") is True:
            continue
        tier = str(n.get("tier") or "").strip().lower()
        if allowed and tier and tier not in allowed_lower:
            continue
        nodes.append(n)
    return plans, zb.get("/eggs").get("data", []), nodes


def compatible_problem(plan: dict, egg: dict | None, node: dict | None) -> str:
    """Why Zero-Bot would refuse this plan, server type and location, in the
    API's own words; "" when they go together. A field either side does not
    have (an older API, a fake) is treated as compatible."""
    if egg is not None and plan.get("panelId") is not None and egg.get("panelId") is not None \
            and plan["panelId"] != egg["panelId"]:
        return "That server type is not available for this plan."
    if node is not None:
        if plan.get("panelId") is not None and node.get("panelId") is not None \
                and plan["panelId"] != node["panelId"]:
            return "The selected location does not match the plan's cluster type."
        if node.get("sellable") is False:
            return "This location is not available for new servers right now."
        plan_tier = str(plan.get("tier") or "").strip().lower()
        node_tier = str(node.get("tier") or "").strip().lower()
        if plan_tier and node_tier and plan_tier != node_tier:
            return "The selected location does not offer this plan's tier."
    return ""


def cycle_days(cycle: str) -> int:
    c = (cycle or "").lower()
    return CYCLE_DAYS.get(CYCLE_ALIASES.get(c, c), 30)  # Zero-Bot reads an unknown cycle as monthly


def up_to_cent(x: float) -> float:
    return math.ceil(round(x * 100, 6)) / 100


def surcharge(monthly: float, cycle: str) -> float:
    """A monthly surcharge for one cycle, as Zero-Bot prorates it."""
    return float(monthly or 0) * cycle_days(cycle) / 30


def buy_cost(plan: dict, node: dict | None) -> float:
    """The most one cycle of plan on node costs your wallet: the dearest
    location's price (priceTo, or preorderTo for a pre-order) plus the
    node's surcharge."""
    base = max(float(plan.get("priceTo") or plan.get("price") or 0), float(plan.get("preorderTo") or 0))
    return up_to_cent(base + surcharge((node or {}).get("addedCost"), plan.get("billingCycle")))


def renew_cost(server: dict) -> float:
    """What one renewal of server costs your wallet: renewalCost, as Zero-Bot
    works it out and charges it. Without it (an older API), its own renewal
    price, else the plan's, plus the node's surcharge and the server's extra;
    the plan's list price can be short of where the server runs, and then
    the renewal is refused (409) rather than charged more."""
    if server.get("renewalCost"):
        return up_to_cent(float(server["renewalCost"]))
    plan = server.get("plan") or {}
    base = float(server.get("renewalPrice") or 0) or float(plan.get("price") or 0)
    extra = float((server.get("node") or {}).get("addedCost") or 0) + float(server.get("extraRenewalPrice") or 0)
    return up_to_cent(base + surcharge(extra, plan.get("billingCycle")))


def your_price(cost: float) -> float:
    return round(cost * MARKUP, 2)


def retire_option_ids(raw) -> set[int]:
    """The retiring plan's retireOptions parsed as Zero-Bot does: a
    comma-separated list of positive ids, anything else skipped."""
    ids = set()
    for part in str(raw or "").split(","):
        try:
            pid = int(part.strip())
        except ValueError:
            continue
        if pid > 0:
            ids.add(pid)
    return ids


def plan_change_options(server: dict, plans: list[dict]) -> list[dict]:
    """The plans this server may move to, by the reseller API's rule: same
    tier (lowercased), the same panel when both name one, the same plan
    type, and not its current plan. A retiring plan is off sale, and a
    server on a retiring plan may move only to the plans offered for it."""
    cur = server.get("plan") or {}
    tier = (cur.get("tier") or "").lower()
    ptype = cur.get("planType") or "server"
    retiring = bool(cur.get("retireAt"))
    allowed = retire_option_ids(cur.get("retireOptions")) if retiring else None
    out = []
    for p in plans:
        if p.get("retireAt"):
            continue
        if p.get("id") == cur.get("id"):
            continue
        if retiring and p.get("id") not in allowed:
            continue
        if (p.get("tier") or "").lower() != tier:
            continue
        if cur.get("panelId") is not None and p.get("panelId") is not None and p["panelId"] != cur["panelId"]:
            continue
        if (p.get("planType") or "server") != ptype:
            continue
        out.append(p)
    return out


def plan_change_estimate(server: dict, new_plan: dict) -> float | None:
    """The most Zero-Bot charges your wallet now to move server to
    new_plan: the difference in daily rate between the two plans over the
    days left. A downgrade costs nothing and refunds nothing (0.0). None
    when the server has no term or its term has ended (renew it first)."""
    raw = server.get("expiresAt")
    if not raw:
        return None
    try:
        expires = datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()  # noqa: FURB162 - 3.10
    except ValueError:
        return None
    remaining = (expires - time.time()) / 86400
    if remaining <= 0:
        return None
    cur_plan = server.get("plan") or {}
    cur_base = float(server.get("renewalPrice") or 0) or max(float(cur_plan.get("price") or 0),
                                                             float(cur_plan.get("priceTo") or 0))
    new_base = max(float(new_plan.get("priceTo") or 0), float(new_plan.get("price") or 0))
    cur_days = cycle_days(cur_plan.get("billingCycle"))
    new_days = cycle_days(new_plan.get("billingCycle"))
    return up_to_cent(max(0.0, (new_base / new_days - cur_base / cur_days) * remaining))
