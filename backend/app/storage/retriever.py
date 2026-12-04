import logging
from typing import List, Optional

from app.services.supabase_client import get_supabase_client
from app.storage.embedder import get_embedding

logger = logging.getLogger(__name__)

# Map friendly agent-facing names to the department values stored in Supabase
_DOMAIN_MAP = {
    "rd": "R&D",
    "r&d": "R&D",
    "finance": "Finance",
    "legal": "Legal",
    "operations": "Operations",
}


def _enrich_missing_dates(supabase, rows: List[dict]) -> None:
    """Populate missing decision_date / observation_date when Supabase uses the legacy 4-arg RPC."""
    if not rows or not hasattr(supabase, "table"):
        return
    need_dec = [r.get("case_id") for r in rows if r.get("case_id") and not r.get("decision_date")]
    need_obs = [r.get("case_id") for r in rows if r.get("case_id") and not r.get("observation_date")]
    if not need_dec and not need_obs:
        return

    dec_map: dict[str, str] = {}
    obs_map: dict[str, str] = {}
    try:
        if need_dec:
            resp = supabase.table("decisions").select("case_id,decision_date").in_("case_id", list(dict.fromkeys(need_dec))).execute()
            dec_map = {item["case_id"]: item.get("decision_date") for item in (resp.data or []) if item.get("case_id")}
        if need_obs:
            resp = supabase.table("outcomes").select("case_id,observation_date").in_("case_id", list(dict.fromkeys(need_obs))).execute()
            obs_map = {item["case_id"]: item.get("observation_date") for item in (resp.data or []) if item.get("case_id")}
    except Exception:
        logger.warning("case_date_enrichment_failed", exc_info=True)
        return

    for row in rows:
        cid = row.get("case_id")
        if not row.get("decision_date") and cid in dec_map:
            row["decision_date"] = dec_map[cid]
        if not row.get("observation_date") and cid in obs_map:
            row["observation_date"] = obs_map[cid]


def retrieve_cases(
    query: str,
    k: int = 5,
    domain: Optional[str] = None,
    as_of_date: Optional[str] = None,
    exclude_case_id: Optional[str] = None,
) -> List[dict]:
    """
    Query Supabase (pgvector) for the k most similar historical decisions to
    `query`, via the `match_decisions` RPC (backend/sql/001_setup.sql).

    Embeds the query with all-MiniLM-L6-v2, optionally filters by
    department, optionally excludes decisions on/after `as_of_date`, and
    optionally excludes `exclude_case_id` to prevent self-retrieval.
    Each returned row includes its outcome (censored when observation_date > as_of_date).

    Returns a list of row dicts (case_id, decision_title, ..., similarity),
    ordered by similarity descending.
    """
    mapped_domain = _DOMAIN_MAP.get(domain.lower(), domain) if domain else None
    logger.info("embedding_requested domain=%s", mapped_domain)
    vector = get_embedding(query)

    supabase = get_supabase_client()
    logger.info(
        "case_retrieval_started domain=%s k=%d as_of_date=%s exclude_case_id=%s",
        mapped_domain, k, as_of_date, exclude_case_id,
    )
    fetch_k = max(k, 80) if (as_of_date or exclude_case_id) else k
    params = {
        "query_embedding": vector,
        "match_count": fetch_k,
        "filter_department": mapped_domain,
        "as_of_date": as_of_date,
    }
    try:
        try:
            response = supabase.rpc(
                "match_decisions",
                {**params, "exclude_case_id": exclude_case_id},
            ).execute()
        except Exception as rpc_exc:
            # Backward-compatible fallback if Supabase still has the 4-arg RPC.
            if "exclude_case_id" in str(rpc_exc) or "function" in str(rpc_exc).lower():
                response = supabase.rpc("match_decisions", params).execute()
            else:
                raise
    except Exception:
        logger.exception("case_retrieval_failed domain=%s", mapped_domain)
        raise

    rows = list(response.data or [])
    if exclude_case_id or as_of_date:
        if as_of_date:
            _enrich_missing_dates(supabase, rows)
        filtered = []
        for row in rows:
            if exclude_case_id and row.get("case_id") == exclude_case_id:
                continue
            dec_dt = row.get("decision_date")
            if as_of_date and dec_dt and str(dec_dt)[:10] >= str(as_of_date)[:10]:
                continue
            obs_dt = row.get("observation_date")
            if as_of_date and (not obs_dt or str(obs_dt)[:10] > str(as_of_date)[:10]):
                row = dict(row)
                row["outcome_label"] = "unresolved"
                row["outcome_summary"] = "Outcome not yet observed as of query date."
            filtered.append(row)
        rows = filtered[:k]

    logger.info("case_retrieval_finished domain=%s results=%d", mapped_domain, len(rows))
    return rows
