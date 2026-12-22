"""Fillcoff Assistant — natural-language questions → guarded read-only SQL → spoken answer.

Flow (single Gemini call, no data leaves the server):
  question + schema + scope  ──►  Gemini  ──►  { sql, shape, speech, empty_speech, ... }
  guard(sql) ──► run read-only on ASSISTANT_DATABASE_URL ──► fill template locally ──► speak

Privacy: the result ROWS are never sent to Gemini. Gemini returns a parameterized
speech template (placeholders = SQL column aliases); the backend fills + formats it.

POC guardrails (the assigned read-only role is NOT yet privilege-restricted, so
these app-layer checks are the real protection):
  - single statement, must be SELECT / WITH, comments stripped
  - forbidden-keyword denylist (INSERT/UPDATE/DELETE/DDL/COPY/pg_sleep/…)
  - table allow-list (only analytics tables; never cart_users_test etc.)
  - executed inside a psycopg2 READ ONLY transaction + statement_timeout
  - row cap on fetch
"""
import os
import re
import json
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

import psycopg2
from psycopg2.extras import RealDictCursor

# ─── Config (adapted from the prior project's Gemma harness) ────────────
DEFAULT_MODEL     = "gemini-2.5-flash"
API_TIMEOUT_SEC   = 120          # Gemma-26B can be slow to first token; be generous
MAX_RETRIES       = 2            # self-correction attempts on a bad query (3 total)
TEMPERATURE       = 0.0          # deterministic SQL
MAX_OUTPUT_TOKENS = 4096         # headroom so 2.5 "thinking" doesn't starve the answer
MAX_ROWS          = 200          # hard cap on rows fetched
SPEAK_ROWS        = 10           # rows folded into the spoken list answer
DEFAULT_LIMIT     = 50           # appended when the model omits a LIMIT
STMT_TIMEOUT_MS   = 5000

# Env is read at call-time (main.py runs load_dotenv() after import) via _env().
def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)

# Tables the assistant may read. Deliberately excludes cart_users_test
# (password_hash), cart_sessions_test (tokens), cart_fcm_tokens_test,
# api_logs_test, system_flags_test, sync_pull_events_test, dashboard_user_scope_test.
ALLOWED_TABLES = {
    "orders_test", "locations_test", "menu_prices_test",
    "inventory_days_test", "ingredients_test", "recipes_test",
    "menu_price_history_test", "menu_cost_history_test",
    "stock_ledger_test", "stock_counts_test",
}

# Schema handed to the model. Curated (not the full DDL) so the model gets the
# columns it needs without noise.
SCHEMA_DOC = """
locations_test(id, name, state, city, area, is_dev)   -- one cart/outlet per row; name is "City > Area" (e.g. "Mysore > Vijaynagar")
orders_test(id, location_id, created_at timestamptz, ist_date date, -- ist_date = IST calendar day
            items jsonb, total numeric, payment_method text,        -- items: [{menu_item_id,name,price,qty}]
            discount_pct numeric, taken_as_guest bool)              -- total = post-discount rupees collected
menu_prices_test(menu_item_id, name, price numeric, cost numeric, category, active)  -- cost NULL = unknown
inventory_days_test(location_id, date, items jsonb)                 -- items: {item_key:{opening,closing}}
ingredients_test(id, name, stock_unit, category, active)
recipes_test(menu_item_id, ingredient_id, qty numeric, recipe_unit, to_stock_factor)
stock_ledger_test(location_id, ingredient_id, ts, delta numeric, kind)  -- current stock = SUM(delta)
""".strip()

SYSTEM_PROMPT = f"""You are a careful analytics assistant for Fillcoff, a coffee-cart business.
Given the owner's question, produce ONE read-only PostgreSQL SELECT and a spoken-answer
template. Return STRICT JSON only, no markdown, matching exactly:

{{
  "sql": "<a single SELECT statement>",
  "shape": "scalar" | "list" | "table",
  "speech": "<sentence with {{alias}} placeholders that match SQL column aliases>",
  "row_template": "<for shape=list: one row rendered, e.g. '{{outlet}} made {{revenue}}'>",
  "empty_speech": "<what to say when the query returns no rows>",
  "formats": {{"alias": "currency" | "number" | "percent" | "text"}}
}}

RULES
- SELECT only. Never INSERT/UPDATE/DELETE/DROP/ALTER/CREATE/TRUNCATE/GRANT/COPY. One statement, no semicolons.
- Only these tables/columns:
{SCHEMA_DOC}
- Money (total, price, cost) is in Indian rupees. Alias money columns and mark them "currency" in formats.
- Dates: ist_date is the IST calendar date. Use the DATE CONTEXT below for every relative date
  (today, a bare date, this/last week, this/last month) — NEVER guess the year.
{{prod_only_clause}}
- Join locations_test for human-readable outlet names (l.name / l.city / l.area). Never expose ids in speech.
- LOCATION MATCHING: a place the user names ("Mysore", "Vizag", "Bannimantap") may be a state, city, area,
  or a franchise (a city with several carts). Match FLEXIBLY and case-insensitively — use
  (l.city ILIKE '%X%' OR l.area ILIKE '%X%' OR l.name ILIKE '%X%'). NEVER use l.name = 'X' (exact).
- Order-line items live in orders_test.items (jsonb array). Unnest with jsonb_array_elements to aggregate per item.
- "scalar" = one number/row (speech has placeholders from that row). "list" = ranked rows (use row_template).
  "table" = a breakdown for on-screen display (speech is a one-line summary).
- For shape "list", "speech" is a lead-in sentence with NO placeholders; put per-row values ONLY in "row_template".
- ALWAYS add a LIMIT (<= {DEFAULT_LIMIT}) for list/table queries.
- Alias every aggregate so placeholders resolve (e.g. SUM(o.total) AS revenue → {{revenue}}).
{{scope_clause}}

{{date_context}}

COLUMN TYPES (avoid "operator does not exist" errors)
- orders_test: id is TEXT, location_id is INTEGER, ist_date is DATE, total is NUMERIC, items is JSONB.
- locations_test: id INTEGER; menu_prices_test: menu_item_id TEXT (e.g. 's1'), price/cost NUMERIC.
- Values pulled out of a JSONB item are TEXT — cast before math or comparison:
  (e->>'qty')::int, (e->>'price')::numeric. Text keys like e->>'name', e->>'menu_item_id' stay text.
- Do NOT quote numeric/integer literals: use location_id = 5, never location_id = '5'.
- Compare text to text and integer to integer; join menu_item_id (text) to menu_item_id (text).

MONEY TERMS (Fillcoff-specific — read carefully)
- "revenue" / "sales" = SUM(o.total)  (rupees actually collected, post-discount).
- "royalty" / "profit" / "earnings" / "the owner's cut" = 25% of net sales = 0.25 * SUM(o.total).
  Alias it "royalty", format "currency". This is the DEFAULT money metric for an owner.
- "orders" = COUNT(*).  "average order value" = AVG(o.total).
- orders_test has NO cost column — NEVER compute price - cost. Royalty needs only total.

EXAMPLES
Q: "How much revenue did we make this week?"
{{"sql":"SELECT SUM(o.total) AS revenue FROM orders_test o WHERE o.ist_date >= date_trunc('week',(now() AT TIME ZONE 'Asia/Kolkata')::date) AND o.location_id IN (SELECT id FROM locations_test WHERE is_dev = false)","shape":"scalar","speech":"You made {{revenue}} in revenue this week.","empty_speech":"There was no revenue this week.","formats":{{"revenue":"currency"}}}}

Q: "Which outlet earned the most royalty this month?"
{{"sql":"SELECT l.name AS outlet, 0.25 * SUM(o.total) AS royalty FROM orders_test o JOIN locations_test l ON l.id=o.location_id WHERE l.is_dev = false AND o.ist_date::text LIKE to_char(now() AT TIME ZONE 'Asia/Kolkata','YYYY-MM')||'%' GROUP BY l.name ORDER BY royalty DESC LIMIT 1","shape":"scalar","speech":"{{outlet}} earned the most royalty this month at {{royalty}}.","empty_speech":"There were no sales this month.","formats":{{"royalty":"currency"}}}}

Q: "Best selling item today"
{{"sql":"SELECT e->>'name' AS item, SUM((e->>'qty')::int) AS qty FROM orders_test o, jsonb_array_elements(o.items) e WHERE o.ist_date = (now() AT TIME ZONE 'Asia/Kolkata')::date AND o.location_id IN (SELECT id FROM locations_test WHERE is_dev = false) GROUP BY item ORDER BY qty DESC LIMIT 1","shape":"scalar","speech":"Your best seller today is {{item}} with {{qty}} sold.","empty_speech":"Nothing has sold yet today.","formats":{{"qty":"number"}}}}

Q: "Top 3 selling items yesterday"  (list: lead has NO placeholders; per-row values go in row_template)
{{"sql":"SELECT e->>'name' AS item, SUM((e->>'qty')::int) AS qty FROM orders_test o, jsonb_array_elements(o.items) e WHERE o.ist_date = '2026-07-05' AND o.location_id IN (SELECT id FROM locations_test WHERE is_dev = false) GROUP BY item ORDER BY qty DESC LIMIT 3","shape":"list","speech":"Your top 3 sellers yesterday were:","row_template":"{{item}} ({{qty}} sold)","empty_speech":"Nothing was sold yesterday.","formats":{{"qty":"number"}}}}

Q: "Total royalty from the Mysore franchise"  (a city can span several carts → match flexibly)
{{"sql":"SELECT 0.25 * SUM(o.total) AS royalty FROM orders_test o JOIN locations_test l ON l.id=o.location_id WHERE l.is_dev = false AND (l.city ILIKE '%Mysore%' OR l.area ILIKE '%Mysore%' OR l.name ILIKE '%Mysore%')","shape":"scalar","speech":"The Mysore franchise earned {{royalty}} in royalty.","empty_speech":"No sales found for Mysore.","formats":{{"royalty":"currency"}}}}
"""

# ─── SQL guardrails ─────────────────────────────────────────────────────
_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|merge|"
    r"copy|call|do|vacuum|analyze|reindex|cluster|comment|"
    r"pg_sleep|pg_read_file|pg_ls_dir|lo_import|lo_export|dblink|"
    r"pg_catalog|information_schema|current_setting|set_config)\b",
    re.IGNORECASE,
)
_TABLE_REF = re.compile(
    r"\b(?:from|join)\s+(lateral\s+)?([a-zA-Z_][a-zA-Z0-9_\.]*)\s*(\()?", re.IGNORECASE
)
# Set-returning functions may appear after FROM/JOIN but are not tables.
_TABLE_FUNCS = {
    "jsonb_array_elements", "jsonb_array_elements_text", "json_array_elements",
    "json_array_elements_text", "unnest", "generate_series", "regexp_split_to_table",
    "jsonb_each", "jsonb_each_text", "jsonb_to_recordset", "string_to_table",
}


def _strip_comments(sql: str) -> str:
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)   # /* ... */
    sql = re.sub(r"--[^\n]*", " ", sql)                      # -- ...
    return sql.strip()


def _clean_sql(raw: str) -> str:
    s = raw.strip()
    if s.startswith("```"):                                 # strip markdown fences
        s = re.sub(r"^```[a-zA-Z]*\n?", "", s)
        s = re.sub(r"\n?```$", "", s).strip()
    return s.rstrip(";").strip()


class GuardError(Exception):
    pass


def guard_sql(raw: str) -> str:
    """Validate + normalize an LLM SQL string. Raises GuardError if unsafe."""
    sql = _clean_sql(raw)
    bare = _strip_comments(sql)
    if not bare:
        raise GuardError("empty query")
    if ";" in bare:
        raise GuardError("multiple statements are not allowed")
    if not re.match(r"^(select|with)\b", bare, re.IGNORECASE):
        raise GuardError("only SELECT queries are allowed")
    if _FORBIDDEN.search(bare):
        raise GuardError("query uses a forbidden keyword")
    # Table allow-list — every FROM/JOIN target must be permitted (skipping
    # set-returning functions like jsonb_array_elements and CTE names).
    for m in _TABLE_REF.finditer(bare):
        name = m.group(2)
        if m.group(3):                       # followed by '(' → a function call, not a table
            continue
        table = name.split(".")[-1].lower()
        if table in _TABLE_FUNCS:
            continue
        if table not in ALLOWED_TABLES and not _is_cte(bare, table):
            raise GuardError(f"table '{table}' is not accessible to the assistant")
    # Ensure a LIMIT exists (defense against huge result sets).
    if not re.search(r"\blimit\s+\d+", bare, re.IGNORECASE):
        sql = f"{sql}\nLIMIT {DEFAULT_LIMIT}"
    return sql


def _is_cte(sql: str, name: str) -> bool:
    return bool(re.search(r"\bwith\b.*\b" + re.escape(name) + r"\b\s+as\s*\(", sql, re.IGNORECASE | re.DOTALL))


# ─── Read-only execution ────────────────────────────────────────────────
def _ro_conn():
    url = _env("ASSISTANT_DATABASE_URL")
    if not url:
        raise GuardError("ASSISTANT_DATABASE_URL is not configured")
    if "sslmode" not in url:
        url = url + ("&" if "?" in url else "?") + "sslmode=require"
    conn = psycopg2.connect(url)
    # Enforce read-only at the driver/txn level even if the DB role can write.
    conn.set_session(readonly=True, autocommit=False)
    return conn


def run_query(sql: str) -> Tuple[List[str], List[List[Any]]]:
    """Execute the guarded SQL read-only. Returns (columns, rows)."""
    conn = _ro_conn()
    try:
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(f"SET LOCAL statement_timeout = {STMT_TIMEOUT_MS}")
        cur.execute(sql)
        recs = cur.fetchmany(MAX_ROWS)
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = [[r.get(c) for c in cols] for r in recs]
        return cols, rows
    finally:
        conn.rollback()
        conn.close()


# ─── Speech templating (numbers never leave the server) ─────────────────
def _fmt(value: Any, kind: str) -> str:
    if value is None:
        return "—"
    if kind == "currency":
        try:
            return "₹" + f"{float(value):,.0f}"
        except (TypeError, ValueError):
            return str(value)
    if kind == "number":
        try:
            f = float(value)
            return f"{f:,.0f}" if f == int(f) else f"{f:,.2f}"
        except (TypeError, ValueError):
            return str(value)
    if kind == "percent":
        try:
            return f"{float(value):.1f}%"
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _apply(template: str, row: Dict[str, Any], formats: Dict[str, str]) -> str:
    def repl(m):
        alias = m.group(1)
        return _fmt(row.get(alias), formats.get(alias, "text"))
    return re.sub(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", repl, template or "")


def _row_dicts(cols: List[str], rows: List[List[Any]]) -> List[Dict[str, Any]]:
    return [dict(zip(cols, r)) for r in rows]


def _is_empty(cols: List[str], rows: List[List[Any]]) -> bool:
    if not rows:
        return True
    # a single aggregate row of all-NULL (e.g. SUM over no rows) counts as empty
    if len(rows) == 1 and all(v is None for v in rows[0]):
        return True
    return False


def _strip_placeholders(s: str) -> str:
    """Remove any unresolved {placeholder} tokens the model left in the speech
    (e.g. a per-row token that leaked into a list lead-in) and tidy whitespace."""
    s = re.sub(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}", "", s or "")
    return re.sub(r"\s{2,}", " ", s).strip()


def build_speech(plan: Dict[str, Any], cols: List[str], rows: List[List[Any]]) -> str:
    formats = plan.get("formats") or {}
    if _is_empty(cols, rows):
        return _strip_placeholders(plan.get("empty_speech") or "I couldn't find any data for that.")
    dicts = _row_dicts(cols, rows)
    shape = plan.get("shape", "scalar")
    if shape == "list" and plan.get("row_template"):
        lead = plan.get("speech", "")
        parts = [_apply(plan["row_template"], d, formats) for d in dicts[:SPEAK_ROWS]]
        return _strip_placeholders(lead + " " + "; ".join(parts))
    # scalar / table → fill the summary sentence from the first row
    return _strip_placeholders(_apply(plan.get("speech", ""), dicts[0], formats))


# ─── Gemini ─────────────────────────────────────────────────────────────
def _gemini(prompt_user: str, system: str) -> str:
    """One Gemini call. Lazy-imports google-genai so the API boots without it."""
    api_key = _env("GEMINI_API_KEY")
    if not api_key:
        raise GuardError("GEMINI_API_KEY is not configured")
    try:
        from google import genai
        from google.genai import types as gtypes
    except ImportError as e:
        raise GuardError("google-genai is not installed (pip install google-genai)") from e

    client = genai.Client(
        api_key=api_key,
        http_options=gtypes.HttpOptions(timeout=API_TIMEOUT_SEC * 1000),
    )
    model = _env("ASSISTANT_MODEL", DEFAULT_MODEL)
    is_gemma = model.lower().startswith("gemma")

    cfg = dict(temperature=TEMPERATURE, max_output_tokens=MAX_OUTPUT_TOKENS)
    if is_gemma:
        # Gemma (open model) has no system role and no JSON-mode / thinking config;
        # fold the instructions into the prompt and rely on "return JSON only".
        contents = f"{system}\n\n{prompt_user}"
    else:
        contents = prompt_user
        cfg["system_instruction"] = system
        cfg["response_mime_type"] = "application/json"
        try:
            cfg["thinking_config"] = gtypes.ThinkingConfig(thinking_budget=0)
        except Exception:
            pass

    resp = None
    last_cause = None
    for attempt in range(3):                       # retry transient 500/503 (server-side)
        try:
            resp = client.models.generate_content(
                model=model,
                contents=contents,
                config=gtypes.GenerateContentConfig(**cfg),
            )
            break
        except Exception as e:
            # google-genai wraps failures in a RetryError; unwrap to the real cause.
            cause = e
            la = getattr(e, "last_attempt", None)   # tenacity RetryError
            if la is not None:
                try:
                    cause = la.exception() or e
                except Exception:
                    pass
            last_cause = cause
            name = type(cause).__name__
            msg = (str(cause) or "").splitlines()[0]
            low = f"{name} {msg}".lower()
            transient = any(k in low for k in ("500", "internal", "503", "unavailable", "overloaded", "temporarily"))
            if transient and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            if "timeout" in low or "deadline" in low:
                raise GuardError(
                    f"the model ('{model}') timed out after {API_TIMEOUT_SEC}s. "
                    "Try a smaller/faster model (e.g. gemma-3-12b-it)."
                )
            if transient:
                raise GuardError(
                    f"the model ('{model}') returned a server error ({name}) after 3 tries — "
                    "it's overloaded on Google's side. Retry, or switch model in ASSISTANT_MODEL."
                )
            raise GuardError(f"model call failed — {name}: {msg[:200]}")
    text = (resp.text or "").strip()
    if not text:
        reason = ""
        try:
            reason = str(getattr(resp.candidates[0], "finish_reason", "") or "")
        except Exception:
            pass
        raise GuardError(
            f"model returned no text (finish_reason={reason or 'unknown'}) — "
            "likely token budget or a safety block."
        )
    return text


def _parse_plan(text: str) -> Dict[str, Any]:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.DOTALL)   # salvage first JSON object
        if not m:
            snippet = text.strip().replace("\n", " ")[:160]
            raise GuardError(f"model did not return valid JSON. Got: {snippet!r}")
        return json.loads(m.group(0))


_IST = timezone(timedelta(hours=5, minutes=30))


def _anchor_date():
    """The date the assistant treats as 'today'. Set ASSISTANT_TODAY=YYYY-MM-DD
    to pin it (useful for a frozen data snapshot); otherwise the server clock."""
    override = _env("ASSISTANT_TODAY").strip()
    if override:
        try:
            return datetime.strptime(override, "%Y-%m-%d").date()
        except ValueError:
            pass
    return datetime.now(_IST).date()


def as_of_iso() -> str:
    return _anchor_date().isoformat()


def as_of_label() -> str:
    d = _anchor_date()
    return f"{d.strftime('%B')} {d.day}, {d.year}"      # e.g. "July 6, 2026"


def _date_context() -> str:
    """Concrete IST date anchors injected into the prompt so the model never
    guesses the year. "today" comes from _anchor_date() (ASSISTANT_TODAY override
    or the server clock). "week"/"this week" = current Monday–today; "month"
    (bare) = the previous calendar month; "this month" = current month."""
    today = _anchor_date()
    this_mon = today - timedelta(days=today.weekday())     # Monday of current week
    last_mon = this_mon - timedelta(days=7)
    last_sun = this_mon - timedelta(days=1)
    this_ym = today.strftime("%Y-%m")
    last_ym = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    d = today.isoformat()
    return (
        "DATE CONTEXT (IST, computed now — use these literal values, never guess the year):\n"
        f"- today = '{d}' (year {today.year})\n"
        f"- a bare date like \"5th July\" means the current year -> '{today.year}-07-05'\n"
        f"- \"week\" / \"this week\" = current week, Monday through today: "
        f"ist_date BETWEEN '{this_mon}' AND '{d}'\n"
        f"- \"last week\" = previous full Monday-Sunday: ist_date BETWEEN '{last_mon}' AND '{last_sun}'\n"
        f"- an unqualified \"month\" = the previous calendar month: ist_date::text LIKE '{last_ym}%'\n"
        f"- \"this month\" = current month: ist_date::text LIKE '{this_ym}%'\n"
        f"- \"this year\": ist_date::text LIKE '{today.year}-%'"
    )


def _retry_prompt(q: str, prev_sql: str, err: str) -> str:
    return (
        f"Question: {q}\n"
        f"Your previous SQL was:\n{prev_sql}\n\n"
        f"It failed with this error:\n{err}\n\n"
        "Return corrected JSON. Fix that specific error — check column types, add ::casts for "
        "values read from jsonb (e.g. (e->>'qty')::int), and don't quote integer literals."
    )


def answer_question(question: str, allowed_ids: Optional[List[int]]) -> Dict[str, Any]:
    """Full pipeline. allowed_ids=None means full access (admin/owner)."""
    q = (question or "").strip()
    if not q:
        raise GuardError("empty question")

    scope_clause = ""
    if allowed_ids is not None:
        ids = ",".join(str(int(i)) for i in allowed_ids) or "-1"
        scope_clause = (
            f"- SCOPE: the user may ONLY see these location ids: [{ids}]. "
            f"Every query touching orders/locations/inventory MUST filter location_id IN ({ids}). "
            f"This list is already exact and authoritative — do NOT also add an is_dev filter "
            f"(some of these ids may be dev-realm on purpose; an extra is_dev=false would wrongly "
            f"return nothing). Ignore the is_dev filtering shown in the EXAMPLES below for this request."
        )
    # "PRODUCTION DATA ONLY" only makes sense for an UNSCOPED caller (admin/owner
    # over the whole is_dev=false realm). A caller with an explicit location
    # scope (e.g. a franchise/demo account whose scope IS a set of dev-realm
    # carts) already has an authoritative location_id list — layering is_dev=false
    # on top would incorrectly zero out their own data.
    prod_only_clause = "" if allowed_ids is not None else (
        "- PRODUCTION DATA ONLY: exclude dev/sandbox. When you join locations_test add \"l.is_dev = false\";\n"
        "  otherwise add \"o.location_id IN (SELECT id FROM locations_test WHERE is_dev = false)\"."
    )
    system = (SYSTEM_PROMPT
              .replace("{scope_clause}", scope_clause)
              .replace("{date_context}", _date_context())
              .replace("{prod_only_clause}", prod_only_clause))

    started = time.time()
    user_prompt = f"Question: {q}"
    for attempt in range(MAX_RETRIES + 1):
        raw = _gemini(user_prompt, system)   # config/empty-response errors are terminal
        prev_sql = ""
        try:
            plan = _parse_plan(raw)
            prev_sql = plan.get("sql", "")
            sql = guard_sql(prev_sql)
            cols, rows = run_query(sql)
        except GuardError as ge:
            msg = str(ge)
            # Setup problems can't be fixed by retrying.
            if "not configured" in msg or "not installed" in msg:
                raise
            if attempt >= MAX_RETRIES:
                raise GuardError(f"couldn't build a safe query after {attempt + 1} tries: {msg}")
            user_prompt = _retry_prompt(q, prev_sql, msg)
            continue
        except Exception as e:               # DB execution error (e.g. type mismatch)
            err = str(e).splitlines()[0]
            if attempt >= MAX_RETRIES:
                raise GuardError(f"query failed after {attempt + 1} tries: {err}")
            user_prompt = _retry_prompt(q, sql, err)
            continue

        return {
            "ok": True,
            "question": q,
            "sql": sql,
            "shape": plan.get("shape", "scalar"),
            "columns": cols,
            "rows": rows,
            "row_count": len(rows),
            "speech": build_speech(plan, cols, rows),
            "attempts": attempt + 1,
            "elapsed_ms": int((time.time() - started) * 1000),
        }

