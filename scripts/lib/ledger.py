"""Group candidate voting, budget tracking, and minimum-transfer AA bill splitting."""

from __future__ import annotations

from collections import defaultdict
from typing import Any


def tally_votes(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank candidate spots/restaurants by group votes while flagging vetoes.

    Each candidate: {"name": "...", "category": "food|spot|hotel",
                     "votes": {"Alice": 1, "Bob": 1, "Carol": -1}}
    Score values: +2 (must go), +1 (like), 0 (neutral), -1 (veto/pass).
    """
    ranked = []
    for c in candidates:
        votes = c.get("votes") or {}
        score = sum(int(v) for v in votes.values())
        approvals = sum(1 for v in votes.values() if int(v) > 0)
        vetoes = [person for person, v in votes.items() if int(v) < 0]
        ranked.append(
            {
                "name": c.get("name", ""),
                "category": c.get("category", "spot"),
                "score": score,
                "approvals": approvals,
                "vetoes": vetoes,
                "consensus": len(vetoes) == 0 and approvals > 0,
                "notes": c.get("notes", ""),
            }
        )
    ranked.sort(key=lambda x: (not x["consensus"], -x["score"], -x["approvals"], x["name"]))
    return ranked


def settle_expenses(
    expenses: list[dict[str, Any]],
    travelers: list[str] | None = None,
    budget_cny: float | None = None,
) -> dict[str, Any]:
    """Summarize spending by category/person and compute minimum-transfer AA settlement.

    Expense item:
      {
        "title": "火锅晚餐",
        "category": "food",
        "payer": "Alice",
        "amount": 320.0,
        "participants": ["Alice", "Bob", "Carol"],  # optional, defaults to all travelers
        "custom_shares": {"Alice": 100, "Bob": 110, "Carol": 110}  # optional
      }
    """
    members = list(travelers or [])
    for exp in expenses:
        payer = exp.get("payer")
        if payer and payer not in members:
            members.append(payer)
        for p in exp.get("participants") or []:
            if p not in members:
                members.append(p)
        for p in (exp.get("custom_shares") or {}).keys():
            if p not in members:
                members.append(p)

    paid: dict[str, float] = defaultdict(float)
    owed: dict[str, float] = defaultdict(float)
    by_category: dict[str, float] = defaultdict(float)
    total_spend = 0.0

    for exp in expenses:
        amount = float(exp.get("amount", 0.0))
        if amount <= 0:
            continue
        payer = exp.get("payer") or (members[0] if members else "我")
        category = exp.get("category") or "other"
        total_spend += amount
        paid[payer] += amount
        by_category[category] += amount

        custom = exp.get("custom_shares")
        if isinstance(custom, dict) and custom:
            for person, share in custom.items():
                owed[person] += float(share)
        else:
            participants = list(exp.get("participants") or members or [payer])
            share = amount / len(participants)
            for person in participants:
                owed[person] += share

    balances: dict[str, float] = {}
    for m in members:
        balances[m] = round(paid[m] - owed[m], 2)

    # Greedy minimum-transfer matching between debtors (<0) and creditors (>0)
    debtors = sorted([[m, -b] for m, b in balances.items() if b < -0.01], key=lambda x: -x[1])
    creditors = sorted([[m, b] for m, b in balances.items() if b > 0.01], key=lambda x: -x[1])

    transfers: list[dict[str, Any]] = []
    i = j = 0
    while i < len(debtors) and j < len(creditors):
        d_name, d_amt = debtors[i]
        c_name, c_amt = creditors[j]
        pay = round(min(d_amt, c_amt), 2)
        if pay > 0.01:
            transfers.append({"from": d_name, "to": c_name, "amount": pay})
        debtors[i][1] = round(d_amt - pay, 2)
        creditors[j][1] = round(c_amt - pay, 2)
        if debtors[i][1] <= 0.01:
            i += 1
        if creditors[j][1] <= 0.01:
            j += 1

    budget_remaining = round(budget_cny - total_spend, 2) if budget_cny is not None else None
    return {
        "total_spend": round(total_spend, 2),
        "budget_cny": budget_cny,
        "budget_remaining": budget_remaining,
        "by_category": {k: round(v, 2) for k, v in sorted(by_category.items())},
        "per_person": {
            m: {
                "paid": round(paid[m], 2),
                "share": round(owed[m], 2),
                "net_balance": balances[m],
            }
            for m in members
        },
        "transfers": transfers,
    }
