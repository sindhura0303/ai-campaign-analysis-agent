
from collections import defaultdict


def analyze_performance(evidence, success_event, as_of=None):
    performance = defaultdict(lambda: {
        "spend": 0.0,
        "impressions": 0,
        "clicks": 0,
        "outcomes": 0
    })

    deliveries = {
        row["delivery_id"]: row
        for row in evidence.get("deliveries", [])
    }

    # Aggregate delivery metrics
    for delivery in deliveries.values():
        key = (delivery["scope_id"], delivery["ad_id"])

        performance[key]["spend"] += float(
            delivery["spend_usd"] or 0
        )
        performance[key]["impressions"] += int(
            delivery["impressions"] or 0
        )
        performance[key]["clicks"] += int(
            delivery["clicks"] or 0
        )

    # Keep only the latest outcome report per delivery
    latest_reports = {}

    for report in evidence.get("outcomes", []):
        if report["event"] != success_event:
            continue

        if report["stage"] != "outcome":
            continue

        delivery_id = report["delivery_id"]

        if delivery_id not in deliveries:
            continue

        reported_on = report["reported_on"]

        if as_of and reported_on > as_of:
            continue

        settles_on = report.get("settles_on")

        if as_of and settles_on and settles_on > as_of:
            continue

        if (
            delivery_id not in latest_reports
            or reported_on > latest_reports[delivery_id]["reported_on"]
        ):
            latest_reports[delivery_id] = report

    # Count the latest report only
    for delivery_id, report in latest_reports.items():
        delivery = deliveries[delivery_id]
        key = (delivery["scope_id"], delivery["ad_id"])

        performance[key]["outcomes"] += int(
            report["count"] or 0
        )

    results = []

    for (scope_id, ad_id), metrics in performance.items():
        spend = metrics["spend"]
        impressions = metrics["impressions"]
        clicks = metrics["clicks"]
        outcomes = metrics["outcomes"]

        results.append({
            "scope_id": scope_id,
            "ad_id": ad_id,
            "spend_usd": round(spend, 2),
            "impressions": impressions,
            "clicks": clicks,
            "outcomes": outcomes,
            "ctr_pct": round(
                clicks / impressions * 100, 2
            ) if impressions else 0,
            "cost_per_outcome": round(
                spend / outcomes, 2
            ) if outcomes else None
        })

    return sorted(
        results,
        key=lambda item: (
            item["scope_id"],
            item["cost_per_outcome"]
            if item["cost_per_outcome"] is not None
            else float("inf")
        )
    )


def analyze_secondary(
    evidence,
    metric_name,
    operator,
    limit_pct,
    as_of
):
    performance = {}

    deliveries = {
        row["delivery_id"]: row
        for row in evidence.get("deliveries", [])
    }

    # Group delivery IDs by scope and ad
    for delivery_id, delivery in deliveries.items():
        key = (delivery["scope_id"], delivery["ad_id"])

        if key not in performance:
            performance[key] = {
                "delivery_ids": set(),
                "numerator": 0,
                "denominator": 0,
                "reported_ids": set(),
                "pending": False
            }

        performance[key]["delivery_ids"].add(delivery_id)

    # Keep the latest report for each delivery and metric
    latest_reports = {}

    for report in evidence.get("secondary", []):

        if report["metric"] != metric_name:
            continue

        delivery_id = report["delivery_id"]

        if delivery_id not in deliveries:
            continue

        key = (delivery_id, metric_name)

        if (
            key not in latest_reports
            or report["reported_on"] > latest_reports[key]["reported_on"]
        ):
            latest_reports[key] = report

    # Aggregate secondary reports
    for (delivery_id, _), report in latest_reports.items():

        delivery = deliveries[delivery_id]
        key = (delivery["scope_id"], delivery["ad_id"])

        item = performance[key]
        item["reported_ids"].add(delivery_id)

        numerator = report["numerator"]
        denominator = report["denominator"]
        settles_on = report["settles_on"]

        if (
            numerator is None
            or denominator is None
            or denominator == 0
            or (settles_on and settles_on > as_of)
        ):
            item["pending"] = True
            continue

        item["numerator"] += float(numerator)
        item["denominator"] += float(denominator)

    results = []

    for (scope_id, ad_id), item in performance.items():

        total_deliveries = len(item["delivery_ids"])
        reported_deliveries = len(item["reported_ids"])

        value = None
        meets_limit = None

        if reported_deliveries == 0:
            status = "unavailable"

        elif (
            item["pending"]
            or reported_deliveries < total_deliveries
        ):
            status = "pending" if item["pending"] else "partial_window"

            if item["denominator"] > 0:
                value = round(
                    item["numerator"] / item["denominator"] * 100,
                    2
                )

        else:
            status = "confirmed"

            if item["denominator"] > 0:
                value = round(
                    item["numerator"] / item["denominator"] * 100,
                    2
                )

                if operator == "<=":
                    meets_limit = value <= limit_pct
                elif operator == "<":
                    meets_limit = value < limit_pct
                elif operator == ">=":
                    meets_limit = value >= limit_pct
                elif operator == ">":
                    meets_limit = value > limit_pct
                elif operator == "==":
                    meets_limit = value == limit_pct

        results.append({
            "scope_id": scope_id,
            "ad_id": ad_id,
            "secondary_metric": metric_name,
            "value": value,
            "status": status,
            "operator": operator,
            "limit": limit_pct,
            "meets_limit": meets_limit
        })

    return results

import math
import re



def analyze_net_value(evidence, request):
    """
    Evaluate net-value candidates.

    Supports:
    - Signed contribution terms in the request question.
    - Contribution terms in finance-limit reasons.
    - outcome_value_usd.
    - Latest qualifying outcome reports.
    - Confirmed secondary-metric limits.
    - Minimum confirmed-outcome requirements.
    - Single-winner and multiple-approved-placement bookings.
    """

    budget = float(request.get("budget_usd") or 0)
    incentive = float(request.get("incentive_cost_usd") or 0)
    success_event = request["success_event"]
    as_of = request["as_of"]

    metric_name = request.get("secondary_metric")
    operator = request.get("secondary_operator")
    limit_pct = float(request.get("secondary_limit_pct") or 0)

    outcome_value = request.get("outcome_value_usd")
    outcome_value = (
        float(outcome_value)
        if outcome_value not in (None, "")
        else None
    )

    deliveries = evidence.get("deliveries", [])
    outcome_reports = evidence.get("outcomes", [])
    finance_limits = evidence.get("limits", [])

    # --------------------------------------------------
    # 1. Group historical delivery spend by scope and ad
    # --------------------------------------------------

    groups = {}
    delivery_lookup = {}

    for delivery in deliveries:
        delivery_id = delivery["delivery_id"]
        key = (delivery["scope_id"], delivery["ad_id"])

        groups.setdefault(key, {
            "spend": 0.0,
            "delivery_ids": set(),
            "outcomes": 0
        })

        groups[key]["spend"] += float(
            delivery.get("spend_usd") or 0
        )

        groups[key]["delivery_ids"].add(delivery_id)
        delivery_lookup[delivery_id] = delivery

    # --------------------------------------------------
    # 2. Latest qualifying outcome report per delivery
    # --------------------------------------------------

    latest_reports = {}

    for report in outcome_reports:
        if report.get("event") != success_event:
            continue

        if report.get("stage") != "outcome":
            continue

        delivery_id = report.get("delivery_id")

        if delivery_id not in delivery_lookup:
            continue

        reported_on = report.get("reported_on") or ""

        if as_of and reported_on > as_of:
            continue

        settles_on = report.get("settles_on")

        if as_of and settles_on and settles_on > as_of:
            continue

        previous = latest_reports.get(delivery_id)

        if (
            previous is None
            or reported_on > (previous.get("reported_on") or "")
        ):
            latest_reports[delivery_id] = report

    for delivery_id, report in latest_reports.items():
        delivery = delivery_lookup[delivery_id]

        key = (delivery["scope_id"], delivery["ad_id"])

        groups[key]["outcomes"] += int(
            report.get("count") or 0
        )

    # --------------------------------------------------
    # 3. Secondary-metric eligibility
    # --------------------------------------------------

    secondary_results = analyze_secondary(
        evidence,
        metric_name,
        operator,
        limit_pct,
        as_of
    )

    secondary_lookup = {
        (row["scope_id"], row["ad_id"]): row
        for row in secondary_results
    }

    # --------------------------------------------------
    # 4. Read contribution terms from the question
    # --------------------------------------------------

    question = request.get("question") or ""

    contribution_terms = {
        ad_id: float(amount)
        for amount, ad_id in re.findall(
            r"\$([0-9]+(?:\.[0-9]+)?)(?:(?!\$).)*?\b(ad_\d+)\b",
            question,
            re.IGNORECASE
        )
    }

    # --------------------------------------------------
    # 5. Index eligible scopes and finance limits
    # --------------------------------------------------

    scope_lookup = {
        scope["scope_id"]: scope
        for scope in evidence.get("scopes", [])
    }

    # Keep the latest finance-limit record for each scope/ad.
    finance_lookup = {}

    for limit in finance_limits:
        key = (limit["scope_id"], limit["ad_id"])

        date_key = (
            limit.get("effective_on") or "",
            limit.get("reported_on") or ""
        )

        previous = finance_lookup.get(key)

        if previous is None:
            finance_lookup[key] = limit
        else:
            previous_date = (
                previous.get("effective_on") or "",
                previous.get("reported_on") or ""
            )

            if date_key > previous_date:
                finance_lookup[key] = limit

    # If finance approvals exist, an unapproved scope/ad
    # combination must not receive funding.
    approvals_required = bool(finance_lookup)

    # Minimum confirmed historical outcomes from the question.
    minimum_match = re.search(
        r"at least\s+(\d+)\s+confirmed outcomes",
        question,
        re.IGNORECASE
    )

    minimum_outcomes = (
        int(minimum_match.group(1))
        if minimum_match
        else 0
    )

    # Multiple placements are allowed only when the request
    # explicitly asks to use available room in each approved market.
    multi_placement = bool(
        re.search(
            r"each approved market",
            question,
            re.IGNORECASE
        )
    )

    # --------------------------------------------------
    # 6. Build eligible candidates
    # --------------------------------------------------

    candidates = []

    for key, group in groups.items():

        scope_id, ad_id = key
        scope = scope_lookup.get(scope_id)

        if not scope or not scope.get("eligible"):
            continue

        limit = finance_lookup.get(key)

        if approvals_required and limit is None:
            continue

        historical_spend = group["spend"]
        historical_outcomes = group["outcomes"]

        if historical_spend <= 0:
            continue

        if historical_outcomes < minimum_outcomes:
            continue

        # Secondary metric must be confirmed and within limit.
        secondary = secondary_lookup.get(key)

        if not secondary:
            continue

        if secondary.get("status") != "confirmed":
            continue

        if secondary.get("meets_limit") is not True:
            continue

        # Determine contribution per qualifying outcome.
        contribution = outcome_value

        if contribution is None:
            contribution = contribution_terms.get(ad_id)

        if contribution is None and limit:
            reason = limit.get("reason") or ""

            match = re.search(
                r"Contribution is \$([0-9]+(?:\.[0-9]+)?)",
                reason,
                re.IGNORECASE
            )

            if match:
                contribution = float(match.group(1))

        if contribution is None:
            continue

        # Determine the maximum permitted booking amount.
        scope_ceiling = float(
            scope.get("max_spend_usd") or 0
        )

        reservation_price = min(
            budget,
            scope_ceiling
        )

        if limit:
            finance_ceiling = float(
                limit.get("max_spend_usd") or 0
            )

            reservation_price = min(
                reservation_price,
                finance_ceiling
            )

        if reservation_price <= 0:
            continue

        # Project outcomes and net value at this booking amount.
        projected_outcomes = math.floor(
            reservation_price
            * historical_outcomes
            / historical_spend
        )

        net_value = (
            projected_outcomes
            * (contribution - incentive)
            - reservation_price
        )

        candidates.append({
            "scope_id": scope_id,
            "ad_id": ad_id,
            "reservation_price_usd": round(
                reservation_price, 2
            ),
            "historical_spend_usd": round(
                historical_spend, 2
            ),
            "historical_outcomes": historical_outcomes,
            "projected_outcomes": projected_outcomes,
            "contribution_per_order_usd": contribution,
            "incentive_per_order_usd": incentive,
            "net_value_usd": round(net_value, 2),
            "secondary": secondary
        })

    # --------------------------------------------------
    # 7. Select winner or allocate across approved markets
    # --------------------------------------------------

    positive_candidates = [
        item for item in candidates
        if item["net_value_usd"] > 0
    ]

    positive_candidates.sort(
        key=lambda item: item["net_value_usd"],
        reverse=True
    )

    allocations = []
    winner = None
    allocated = 0.0

    if multi_placement:
        # Fund multiple approved placements, without exceeding budget.
        remaining_budget = budget

        for candidate in positive_candidates:
            if remaining_budget <= 0:
                break

            amount = min(
                candidate["reservation_price_usd"],
                remaining_budget
            )

            if amount <= 0:
                continue

            projected = math.floor(
                amount
                * candidate["historical_outcomes"]
                / candidate["historical_spend_usd"]
            )

            net_value = (
                projected
                * (
                    candidate["contribution_per_order_usd"]
                    - incentive
                )
                - amount
            )

            if net_value <= 0:
                continue

            allocation = dict(candidate)
            allocation["reservation_price_usd"] = round(amount, 2)
            allocation["projected_outcomes"] = projected
            allocation["net_value_usd"] = round(net_value, 2)

            allocations.append(allocation)

            allocated += amount
            remaining_budget -= amount

        if allocations:
            winner = max(
                allocations,
                key=lambda item: item["net_value_usd"]
            )

    else:
        # Ordinary product choice and full-budget alternatives:
        # choose at most one positive candidate.
        if positive_candidates:
            winner = positive_candidates[0]

            allocations = [winner]

            allocated = winner["reservation_price_usd"]

    return {
        "candidates": candidates,
        "winner": winner,
        "allocations": allocations,
        "allocated_budget_usd": round(allocated, 2),
        "unallocated_budget_usd": round(
            max(0, budget - allocated), 2
        )
    }
