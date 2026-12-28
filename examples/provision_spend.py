"""Provision a local usage board. Run in a separate setup shell, outside the app."""
import os
import re
import sys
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


if __name__ == "__main__":
    origin = os.environ["REPORT_ORIGIN"]
    source, output = map(Path, sys.argv[1:])
    if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]+", origin) or not source.is_file() or output.exists():
        raise SystemExit("Expected a loopback origin, existing spend file and new private output path")
    with httpx.Client(base_url=origin, trust_env=False, timeout=10,
                      headers={"Authorization": "Bearer " + os.environ["ADMIN_TOKEN"]}) as api:
        board, issuer = provision(api, source)
    with os.fdopen(os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as config:
        config.write(f"REPORT_ORIGIN={origin}\nREPORT_BOARD={board}\nREPORT_ISSUER={issuer}\n")
