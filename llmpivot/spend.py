"""Opt-in SQLite spend ledger. The reporting database never needs prompts or passwords."""
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Mapping, Optional, Tuple
from urllib.parse import urlsplit

import aiosqlite
import httpx


def _rate(usd_per_million: str) -> int:
    # One dollar per million tokens is 1,000 nanodollars per token.
    # Multiplying Decimals uses the host application's current precision.
    message = "Use a USD price from 0 to 1,000,000 with at most three decimal places"
    try:
        value = Decimal(usd_per_million)
    except InvalidOperation as exc:
        raise ValueError(message) from exc
    if not value.is_finite() or not 0 <= value <= 10**6 or (value and value < Decimal("0.001")):
        raise ValueError(message)
    numerator, denominator = value.as_integer_ratio()
    rate, remainder = divmod(numerator * 1000, denominator)
    if remainder:
        raise ValueError(message)
    return rate


class SpendLedger:
    def __init__(self, path: str, prices: Mapping[str, Tuple[str, str]], *,
                 origin: str = "", dashboard: str = "", issuer: str = ""):
        self.path = str(Path(path).resolve())
        self.prices = {k: (_rate(i), _rate(o)) for k, (i, o) in prices.items()}
        if origin or dashboard or issuer:
            if not (re.fullmatch(r"https://[a-zA-Z0-9.-]+(:[0-9]+)?|http://127\.0\.0\.1:[0-9]+", origin)
                    and re.fullmatch(r"[\w-]+", dashboard) and issuer):
                raise ValueError("Provide a trusted reporting origin, dashboard ID and issuer together")
        self.origin, self.dashboard, self._issuer = origin, dashboard, issuer
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS llm_usage (
                    tenant TEXT NOT NULL, event TEXT NOT NULL, day TEXT NOT NULL,
                    prompt TEXT NOT NULL, version INTEGER NOT NULL, model TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
                    estimated_nusd INTEGER, PRIMARY KEY (tenant, event)
                );
                CREATE VIEW IF NOT EXISTS usage_report AS
                    SELECT tenant, day, prompt, version, model, input_tokens, output_tokens,
                           estimated_nusd, estimated_nusd / 1e9 AS estimated_usd,
                           (estimated_nusd IS NULL) AS unpriced
                    FROM llm_usage;
            """)

    async def record(self, manager, *, event_id: str, version_id: int, model: str,
                     input_tokens: int, output_tokens: int) -> bool:
        """Record provider counts once per attempt, independently of sampled text logging."""
        if not all(isinstance(v, str) and 0 < len(v.strip()) <= 256 for v in (event_id, model)):
            raise ValueError("Expected a short event ID and model")
        if any(type(n) is not int or not 0 <= n <= 10**9 for n in (input_tokens, output_tokens)):
            raise ValueError("Expected nonnegative integer token counts")
        tenant = manager.tenant_id
        async with aiosqlite.connect(manager.db_path) as source:
            rows = await source.execute_fetchall("""
                SELECT p.name, v.version_number FROM prompt_versions v JOIN prompts p ON p.id=v.prompt_id
                WHERE v.id=? AND v.tenant_id=? AND p.tenant_id=?
            """, (version_id, tenant, tenant))
        if not rows:
            raise ValueError("Unknown prompt version")
        price = self.prices.get(model)
        cost = None if price is None else input_tokens * price[0] + output_tokens * price[1]
        values = (*rows[0], model, input_tokens, output_tokens)
        async with aiosqlite.connect(self.path) as db:
            result = await db.execute("""
                INSERT INTO llm_usage VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(tenant,event) DO NOTHING
            """, (tenant, event_id, datetime.now(timezone.utc).date().isoformat(), *values, cost))
            if not result.rowcount:
                previous = await db.execute_fetchall("""
                    SELECT prompt,version,model,input_tokens,output_tokens FROM llm_usage
                    WHERE tenant=? AND event=?
                """, (tenant, event_id))
                if previous[0] != values:
                    raise ValueError("Conflicting usage for the same event ID")
                return False
            await db.commit()
            return True

    async def summary(self, tenant: str):
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            rows = await db.execute_fetchall("""
                SELECT day, prompt, version, model, count(*) AS requests, sum(input_tokens) AS inputs,
                       sum(output_tokens) AS outputs, sum(estimated_nusd) AS priced_nusd,
                       sum(unpriced) AS unpriced_requests
                FROM usage_report WHERE tenant=? GROUP BY day,prompt,version,model
                ORDER BY day DESC,prompt,version,model
            """, (tenant,))
            return [dict(row) for row in rows]

    async def frame_url(self, tenant: str) -> Optional[str]:
        """The parent app supplies the tenant. The browser never selects a policy."""
        async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
            try:
                response = await client.post(
                    f"{self.origin}/api/dashboards/{self.dashboard}/embed",
                    headers={"Authorization": f"Bearer {self._issuer}"},
                    json={"expiresIn": 60, "allowedOrigins": [self.origin], "permissions": {},
                          "rowFilters": [{"field": "tenant", "op": "eq", "value": tenant}]},
                )
                response.raise_for_status()
                token = urlsplit(response.json()["url"]).fragment
                if re.fullmatch(r"token=[A-Za-z0-9_.-]+", token):
                    return f"{self.origin}/embed/{self.dashboard}#{token}"
            except (httpx.HTTPError, KeyError, ValueError, TypeError):
                pass
        return None
