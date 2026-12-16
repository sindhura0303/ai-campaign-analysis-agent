
import sqlite3
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "dataset"


DATABASES = {
    "scopes": "case_scopes.sqlite",
    "ads": "ads.sqlite",
    "delivery": "delivery_report.sqlite",
    "outcomes": "outcome_reports.sqlite",
    "secondary": "secondary_reports.sqlite",
    "limits": "ad_limits.sqlite",
    "tests": "ab_tests.sqlite",
    "video": "video_segment_metrics.sqlite",
}


def get_records(database, query, params=()):
    db_path = DATA / DATABASES[database]

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(query, params).fetchall()

    return [dict(row) for row in rows]


def retrieve_case(case_id, as_of):

    result = {}

    # 1. Eligible campaign scopes
    scopes = get_records(
        "scopes",
        """
        SELECT *
        FROM case_scopes
        WHERE case_id = ?
        """,
        (case_id,)
    )

    result["scopes"] = scopes

    scope_ids = [
        row["scope_id"]
        for row in scopes
        if row["eligible"] == 1
    ]

    if not scope_ids:
        result["deliveries"] = []
        return result

    placeholders = ",".join("?" for _ in scope_ids)

    # 2. Delivery records
    deliveries = get_records(
        "delivery",
        f"""
        SELECT *
        FROM delivery_report
        WHERE scope_id IN ({placeholders})
        AND delivery_date <= ?
        """,
        (*scope_ids, as_of)
    )

    result["deliveries"] = deliveries

    delivery_ids = [
        row["delivery_id"]
        for row in deliveries
    ]

    if not delivery_ids:
        return result

    placeholders = ",".join("?" for _ in delivery_ids)

    # 3. Outcome reports available by cutoff
    result["outcomes"] = get_records(
        "outcomes",
        f"""
        SELECT *
        FROM outcome_reports
        WHERE delivery_id IN ({placeholders})
        AND reported_on <= ?
        """,
        (*delivery_ids, as_of)
    )

    # 4. Secondary metrics
    result["secondary"] = get_records(
        "secondary",
        f"""
        SELECT *
        FROM secondary_reports
        WHERE delivery_id IN ({placeholders})
        AND reported_on <= ?
        """,
        (*delivery_ids, as_of)
    )

    
    # 5. Ad limits
    scope_placeholders = ",".join(
        "?" for _ in scope_ids
    )

    result["limits"] = get_records(
        "limits",
        f"""
        SELECT *
        FROM ad_limits
        WHERE scope_id IN ({scope_placeholders})
        AND reported_on <= ?
        AND effective_on <= ?
        """,
        (*scope_ids, as_of, as_of)
    )

    
    # 6. Ad catalog and creative information
    ad_ids = list({
        row["ad_id"]
        for row in deliveries
    })

    if ad_ids:
        ad_placeholders = ",".join("?" for _ in ad_ids)

        result["ads"] = get_records(
            "ads",
            f"""
            SELECT *
            FROM ads
            WHERE ad_id IN ({ad_placeholders})
            """,
            tuple(ad_ids)
        )
    else:
        result["ads"] = []

    # 7. Completed A/B test information
    result["tests"] = get_records(
        "tests",
        f"""
        SELECT *
        FROM ab_tests
        WHERE delivery_id IN ({placeholders})
        AND reported_on <= ?
        """,
        (*delivery_ids, as_of)
    )

    # 8. Video segment engagement
    result["video"] = get_records(
        "video",
        f"""
        SELECT *
        FROM video_segment_metrics
        WHERE delivery_id IN ({placeholders})
        AND reported_on <= ?
        """,
        (*delivery_ids, as_of)
    )


    return result


if __name__ == "__main__":
    import csv

    request_file = DATA / "sample_marketing_requests.csv"

    with open(request_file, encoding="utf-8-sig") as f:
        first_case = next(csv.DictReader(f))

    evidence = retrieve_case(
        first_case["case_id"],
        first_case["as_of"]
    )

    for name, records in evidence.items():
        print(f"{name}: {len(records)} records")

    print("\nEvidence retrieval completed.")
