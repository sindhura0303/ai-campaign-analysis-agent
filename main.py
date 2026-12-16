from creative_analysis import analyze_comparisons
import re
from datetime import date
import csv
import json
import sys
from pathlib import Path
from urllib import request

# Make imports work when running from the repository root.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from evidence_engine import retrieve_case, DATA
from performance_analysis import (
    analyze_performance,
    analyze_secondary,
    analyze_net_value,
)

INPUT_FILE = DATA / "marketing_requests.csv"
OUTPUT_FILE = ROOT / "output.csv"

OUTPUT_COLUMNS = [
    "case_id",
    "allocations_json",
    "unallocated_budget_usd",
    "decision_metrics_json",
    "creative_recommendations_json",
    "comparisons_json",
    "evidence_refs_json",
    "rationale",
]


def number(value, default=0.0):
    try:
        return float(value) if value not in (None, "") else default
    except (ValueError, TypeError):
        return default


def json_cell(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def latest_limits(evidence):
    result = {}

    for row in evidence.get("limits", []):
        key = (row["scope_id"], row["ad_id"])
        date = (
            row.get("effective_on") or "",
            row.get("reported_on") or "",
        )

        old = result.get(key)
        old_date = (
            (old.get("effective_on") or ""),
            (old.get("reported_on") or ""),
        ) if old else None

        if old is None or date > old_date:
            result[key] = row

    return result


def secondary_lookup(evidence, request):
    metric = request.get("secondary_metric")

    if not metric:
        return {}

    rows = analyze_secondary(
        evidence,
        metric,
        request.get("secondary_operator"),
        number(request.get("secondary_limit_pct")),
        request["as_of"],
    )

    return {
        (row["scope_id"], row["ad_id"]): row
        for row in rows
    }


def secondary_pass(row):
    if row is None:
        return True

    return (
        row.get("status") == "confirmed"
        and row.get("meets_limit") is True
    )


def make_metric(ad_id, scope_id, request, primary_value,
                primary_status, secondary):
    primary_name = request["objective"]

    if primary_name == "cost_per_outcome":
        primary_name = "cost_per_outcome"
        primary_unit = "USD"
    elif primary_name == "max_confirmed_outcomes":
        primary_unit = "outcomes"
    else:
        primary_unit = "USD"

    secondary_name = request.get("secondary_metric")

    secondary_data = {
        "name": secondary_name,
        "value": secondary.get("value") if secondary else None,
        "unit": "percent",
        "status": secondary.get("status", "unavailable")
        if secondary else "unavailable",
        "operator": request.get("secondary_operator"),
        "limit": number(request.get("secondary_limit_pct")),
        "meets_limit": secondary.get("meets_limit")
        if secondary else None,
    }

    return {
        "ad_variant_id": ad_id,
        "scope": {"scope_id": scope_id},
        "primary": {
            "name": primary_name,
            "value": primary_value,
            "unit": primary_unit,
            "status": primary_status,
        },
        "secondary": secondary_data,
    }


def collect_evidence_refs(evidence, scope_id, ad_id, metric_name):
    refs = []

    for delivery in evidence.get("deliveries", []):
        if (
            delivery["scope_id"] == scope_id
            and delivery["ad_id"] == ad_id
        ):
            refs.append({
                "source_id": delivery["delivery_id"],
                "detail": "Historical delivery and spend evidence.",
            })

    delivery_ids = {
        row["delivery_id"]
        for row in evidence.get("deliveries", [])
        if row["scope_id"] == scope_id and row["ad_id"] == ad_id
    }

    for report in evidence.get("outcomes", []):
        if (
            report.get("delivery_id") in delivery_ids
            and report.get("stage") == "outcome"
        ):
            refs.append({
                "source_id": report.get("report_id", report["delivery_id"]),
                "detail": "Qualifying outcome report.",
            })

    for report in evidence.get("secondary", []):
        if (
            report.get("delivery_id") in delivery_ids
            and report.get("metric") == metric_name
        ):
            refs.append({
                "source_id": report.get("report_id", report["delivery_id"]),
                "detail": "Secondary metric evidence.",
            })

    for limit in evidence.get("limits", []):
        if limit["scope_id"] == scope_id and limit["ad_id"] == ad_id:
            refs.append({
                "source_id": limit.get("limit_id", "ad_limit"),
                "detail": "Ad-specific spending constraint.",
            })

    return refs

def get_shared_cap(request):
    question = request.get("question", "")
    as_of = request.get("as_of", "")

    # Find the ads covered by the shared cap.
    cap_match = re.search(
        r"shared cap covers (.*?) together",
        question,
        re.IGNORECASE,
    )

    if not cap_match:
        return None, set()

    covered_ads = set(
        re.findall(r"ad_\d+", cap_match.group(1), re.IGNORECASE)
    )

    # Find all dated shared-cap announcements.
    pattern = (
        r"shared cap published and effective on "
        r"(\d{4}-\d{2}-\d{2})\s+"
        r"(?:was|is)\s+\$([\d,]+(?:\.\d+)?)"
    )

    announcements = re.findall(pattern, question, re.IGNORECASE)

    valid_caps = [
        (date.fromisoformat(cap_date), float(amount.replace(",", "")))
        for cap_date, amount in announcements
            if date.fromisoformat(cap_date) <= date.fromisoformat(as_of)
    ]

    if not valid_caps:
        return None, covered_ads

    latest_cap = max(valid_caps, key=lambda item: item[0])[1]

    return latest_cap, covered_ads

def build_standard_plan(request, evidence):
    budget = number(request.get("budget_usd"))
    objective = request["objective"]

    performance = analyze_performance(
        evidence,
        request["success_event"],
        request["as_of"],
    )

    secondary = secondary_lookup(evidence, request)
    limits = latest_limits(evidence)

    scopes = {
        row["scope_id"]: row
        for row in evidence.get("scopes", [])
    }

    candidates = []
    decision_metrics = []

    for item in performance:
        scope_id = item["scope_id"]
        ad_id = item["ad_id"]
        key = (scope_id, ad_id)

        scope = scopes.get(scope_id)

        if not scope or not scope.get("eligible"):
            continue

        spend = number(item["spend_usd"])
        outcomes = int(item["outcomes"])
        sec = secondary.get(key)

        if spend <= 0 or outcomes <= 0:
            continue

        if not secondary_pass(sec):
            continue

        if objective == "cost_per_outcome":
            primary_value = round(spend / outcomes, 2)
            primary_status = "confirmed"
            efficiency = outcomes / spend
        else:
            primary_value = outcomes
            primary_status = "confirmed"
            efficiency = outcomes / spend

        metric = make_metric(
            ad_id, scope_id, request,
            primary_value, primary_status, sec,
        )
        decision_metrics.append(metric)

        scope_cap = number(scope.get("max_spend_usd"), budget)
        ceiling = min(budget, scope_cap)

        limit = limits.get(key)
        if limit:
            ceiling = min(
                ceiling,
                number(limit.get("max_spend_usd"), ceiling),
            )

        if ceiling <= 0:
            continue

        booking_reason = (limit or {}).get("reason", "")
        signed_quote = None

        if limit and limit.get("max_spend_usd") is not None:
            signed_quote = number(limit.get("max_spend_usd"))

        indivisible = (
            "signed indivisible booking" in booking_reason.lower()
        )

        candidates.append({
            "scope_id": scope_id,
            "ad_id": ad_id,
            "ceiling": ceiling,
            "efficiency": efficiency,
            "cost_per_outcome": spend / outcomes,
            "outcomes": outcomes,
            "spend": spend,
            "indivisible": indivisible,
            "signed_quote": signed_quote,
        })

    if objective == "cost_per_outcome":
        candidates.sort(
            key=lambda x: (
                x["cost_per_outcome"],
                -x["outcomes"],
            )
        )
    else:
        candidates.sort(
            key=lambda x: (
                -x["efficiency"],
                -x["outcomes"],
            )
        )

        allocations = []
    refs = []
    remaining = budget

    shared_cap, shared_ads = get_shared_cap(request)
    shared_remaining = shared_cap

    question = request.get("question", "").lower()

    special_booking = (
        objective == "max_confirmed_outcomes"
        and "no partial blocks" in question
        and any(c["indivisible"] for c in candidates)
    )

    allocations = []
    refs = []
    remaining = budget
    shared_cap, shared_ads = get_shared_cap(request)
    shared_remaining = shared_cap

    if special_booking:
        bookable = []

        for candidate in candidates:
            if not candidate["indivisible"]:
                continue

            quote = candidate["signed_quote"]

            if quote is None or quote <= 0:
                continue

            # The complete signed quote must fit.
            if quote > budget or quote > candidate["ceiling"]:
                continue

            # Respect any applicable shared cap.
            if (
                shared_cap is not None
                and candidate["ad_id"] in shared_ads
                and quote > shared_remaining
            ):
                continue

            projected = int(
                quote * candidate["outcomes"] / candidate["spend"]
            )

            exact_projected = (
                quote * candidate["outcomes"] / candidate["spend"]
            )

            bookable.append({
                "candidate": candidate,
                "quote": quote,
                "projected": projected,
                "exact_projected": exact_projected,
            })

        # Highest whole projected outcome count wins.
        # Ties: higher unrounded projection, then lower quote.
        bookable.sort(
            key=lambda x: (
                -x["projected"],
                -x["exact_projected"],
                x["quote"],
                x["candidate"]["ad_id"],
            )
        )

        if bookable:
            best = bookable[0]
            candidate = best["candidate"]
            quote = best["quote"]

            allocations.append({
                "ad_variant_id": candidate["ad_id"],
                "scope": {"scope_id": candidate["scope_id"]},
                "allocation_usd": quote,
            })

            refs.extend(
                collect_evidence_refs(
                    evidence,
                    candidate["scope_id"],
                    candidate["ad_id"],
                    request.get("secondary_metric"),
                )
            )

            remaining = round(budget - quote, 2)

            if (
                shared_cap is not None
                and candidate["ad_id"] in shared_ads
            ):
                shared_remaining = round(
                    shared_remaining - quote, 2
                )

    else:
        # Existing normal allocation logic.
        for candidate in candidates:
            if remaining <= 0:
                break

            amount = min(candidate["ceiling"], remaining)

            if (
                shared_cap is not None
                and candidate["ad_id"] in shared_ads
            ):
                amount = min(amount, shared_remaining)

            amount = round(amount, 2)

            if amount <= 0:
                continue

            allocations.append({
                "ad_variant_id": candidate["ad_id"],
                "scope": {"scope_id": candidate["scope_id"]},
                "allocation_usd": amount,
            })

            refs.extend(
                collect_evidence_refs(
                    evidence,
                    candidate["scope_id"],
                    candidate["ad_id"],
                    request.get("secondary_metric"),
                )
            )

            remaining = round(remaining - amount, 2)

            if (
                shared_cap is not None
                and candidate["ad_id"] in shared_ads
            ):
                shared_remaining = round(
                    shared_remaining - amount, 2
                )

            if remaining <= 0:
                break

    allocated = round(budget - remaining, 2)
    if allocations:
        rationale = (
            f"Selected eligible placements using confirmed historical "
            f"outcomes, the {objective} objective, secondary metric "
            f"constraints, and available spending limits. "
            f"Allocated ${allocated:.2f} of the ${budget:.2f} budget."
        )
    else:
        rationale = (
            "No placement had sufficient confirmed evidence and "
            "secondary-metric support for a defensible allocation. "
            "The budget remains unallocated."
        )

    
    return {
        "allocations": allocations,
        "unallocated": round(max(0, budget - allocated), 2),
        "metrics": decision_metrics,
        "refs": refs,
        "rationale": rationale,
    }
     


def build_net_value_plan(request, evidence):
    result = analyze_net_value(evidence, request)

    allocations = []

    for item in result["allocations"]:
        allocations.append({
            "ad_variant_id": item["ad_id"],
            "scope": {"scope_id": item["scope_id"]},
            "allocation_usd": round(
                item["reservation_price_usd"], 2
            ),
        })

    metrics = []
    refs = []

    for item in result["candidates"]:
        sec = item.get("secondary")

        metrics.append(
            make_metric(
                item["ad_id"],
                item["scope_id"],
                request,
                item["net_value_usd"],
                "projected",
                sec,
            )
        )

        refs.extend(
            collect_evidence_refs(
                evidence,
                item["scope_id"],
                item["ad_id"],
                request.get("secondary_metric"),
            )
        )

    budget = number(request.get("budget_usd"))
    allocated = number(result["allocated_budget_usd"])

    rationale = (
        "Evaluated eligible placements using confirmed historical "
        "outcomes, contribution terms, incentive costs, secondary "
        "metric limits, and available finance constraints. "
        f"Allocated ${allocated:.2f} of ${budget:.2f}."
    )

    if not allocations:
        rationale += " No positive-net-value booking was supported."

    return {
        "allocations": allocations,
        "unallocated": number(result["unallocated_budget_usd"]),
        "metrics": metrics,
        "refs": refs,
        "rationale": rationale,
    }


def process_request(request):
    case_id = request["case_id"]
    evidence = retrieve_case(case_id, request["as_of"])

    # Build the main allocation plan first.
    if request["objective"] == "net_value":
        plan = build_net_value_plan(request, evidence)

    elif request["objective"] in (
        "cost_per_outcome",
        "max_confirmed_outcomes",
    ):
        plan = build_standard_plan(request, evidence)

    else:
        raise ValueError(
            f"Unsupported objective: {request['objective']}"
        )

    # Analyze creative comparisons after the plan exists.
    comparisons, creative_recommendations, creative_refs = (
        analyze_comparisons(request, evidence)
    )

    plan["refs"].extend(creative_refs)

    # Remove duplicate evidence references.
    unique_refs = []
    seen_refs = set()

    for ref in plan["refs"]:
        key = (
            ref.get("source_id"),
            ref.get("detail"),
        )

        if key not in seen_refs:
            seen_refs.add(key)
            unique_refs.append(ref)

    return {
        "case_id": case_id,
        "allocations_json": json_cell(plan["allocations"]),
        "unallocated_budget_usd": round(plan["unallocated"], 2),
        "decision_metrics_json": json_cell(plan["metrics"]),
        "creative_recommendations_json": json_cell(
            creative_recommendations
        ),
        "comparisons_json": json_cell(comparisons),
        "evidence_refs_json": json_cell(unique_refs),
        "rationale": plan["rationale"],
    }


def main():
    with open(INPUT_FILE, "r", encoding="utf-8-sig", newline="") as file:
        requests = list(csv.DictReader(file))

    if len(requests) != 500:
        raise ValueError(
            f"Expected 500 requests, found {len(requests)}"
        )

    results = []

    for index, request in enumerate(requests, start=1):
        try:
            result = process_request(request)
            results.append(result)

            if index % 25 == 0:
                print(f"Processed {index}/500 requests")

        except Exception as error:
            raise RuntimeError(
                f"Failed processing {request['case_id']}: {error}"
            ) from error

    with open(
        OUTPUT_FILE,
        "w",
        encoding="utf-8",
        newline="",
    ) as file:
        writer = csv.DictWriter(
            file,
            fieldnames=OUTPUT_COLUMNS,
        )
        writer.writeheader()
        writer.writerows(results)

    print("\nProcessing completed.")
    print("Total requests:", len(results))
    print("Output file:", OUTPUT_FILE)


if __name__ == "__main__":
    main()
