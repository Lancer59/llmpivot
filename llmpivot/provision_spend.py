"""Provision a local usage board. Run in a separate setup shell, outside the app."""
import argparse
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx


def provision(client, path):
    def create(resource, payload):
        response = client.post("/api/" + resource, json=payload)
        response.raise_for_status()
        return response.json()

    connection = create("connections", {
        "name": "Prompt usage", "connectionString": "sqlite://" + path.resolve().as_uri().removeprefix("file://"),
    })
    dataset = create("datasets", {
        "connectionId": connection["id"], "name": "Usage", "schema": "main", "table": "usage_report",
        "columns": ["tenant", "day", "prompt", "version", "model", "input_tokens", "output_tokens",
                    "estimated_usd", "unpriced"],
    })

    def query(dimensions, *metrics):
        return {"datasetId": dataset["id"], "dimensions": dimensions,
                "metrics": [{"op": "count", "as": "requests"}] + [
                    {"op": "sum", "field": field, "as": alias} for field, alias in metrics
                ]}

    dashboard = create("dashboards", {
        "title": "Model usage · UTC",
        "charts": [
            {"id": "requests", "title": "Recorded requests", "type": "metric", "query": query([])},
            {"id": "daily", "title": "Requests by day", "type": "bar", "x": "day", "y": "requests",
             "query": query(["day"])},
            {"id": "usage", "title": "Provider tokens", "type": "table",
             "query": query(["model"], ("input_tokens", "inputs"), ("output_tokens", "outputs"))},
            {"id": "spend", "title": "Estimated spend · priced calls only (USD)", "type": "table",
             "query": query(["prompt", "version", "model"],
                            ("estimated_usd", "priced_usd"), ("unpriced", "unpriced_calls"))},
        ],
    })
    grant = create("service-credentials", {
        "name": "Usage session issuer", "scopes": ["embeds:write"],
        "connectionIds": [connection["id"]], "expiresIn": 3600,
    })
    return dashboard["id"], grant["token"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path, help="SQLite file created by SpendLedger")
    parser.add_argument("output", type=Path, help="new private environment file outside your project")
    args = parser.parse_args()
    origin = os.getenv("REPORT_ORIGIN", "")
    token = os.getenv("ADMIN_TOKEN")
    if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", origin) or not token:
        parser.error("Set REPORT_ORIGIN to the loopback service URL and supply ADMIN_TOKEN")
    if not args.ledger.is_file():
        parser.error("Initialize the reporting ledger first")
    # Validate the local file before registering any connection or issuing credentials.
    try:
        uri = args.ledger.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("SELECT tenant, day, prompt, version, model, input_tokens, output_tokens, "
                       "estimated_usd, unpriced FROM usage_report LIMIT 0")
    except sqlite3.Error:
        parser.error("Expected the separate SpendLedger file with its usage_report view")

    try:
        fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        parser.error("Provide a new writable output path outside the repository")
    try:
        with os.fdopen(fd, "w") as config:
            with httpx.Client(base_url=origin, trust_env=False, timeout=10,
                              headers={"Authorization": "Bearer " + token}) as api:
                board, issuer = provision(api, args.ledger)
            config.write(f"REPORT_ORIGIN={origin}\nREPORT_BOARD={board}\nREPORT_ISSUER={issuer}\n")
    except Exception:
        args.output.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    main()
