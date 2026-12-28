"""Curated catalog of ~60 tech, AI, remote-first & India-hiring companies whose official public
Greenhouse / Lever / Ashby / Workable job-board APIs can be probed automatically.

Only boards that return HTTP 200 with open jobs are saved to `data/discovered_boards.json`, and
`ats_connectors.fetch_all()` automatically merges them with `*_BOARDS` from `.env` on every hunt.
No scraping, no login, no API keys.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.config import PROJECT_ROOT, Settings, settings as default_settings

log = logging.getLogger(__name__)

BOARDS_FILE = PROJECT_ROOT / "data" / "discovered_boards.json"

# (company_name, domain, slug_candidates)
CURATED_COMPANIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    # Global remote-friendly dev / infra / AI
    ("GitLab", "gitlab.com", ("gitlab",)),
    ("Stripe", "stripe.com", ("stripe",)),
    ("Linear", "linear.app", ("linear",)),
    ("Notion", "notion.so", ("notion",)),
    ("Vercel", "vercel.com", ("vercel",)),
    ("Supabase", "supabase.com", ("supabase",)),
    ("Figma", "figma.com", ("figma",)),
    ("Anthropic", "anthropic.com", ("anthropic",)),
    ("OpenAI", "openai.com", ("openai",)),
    ("Databricks", "databricks.com", ("databricks",)),
    ("MongoDB", "mongodb.com", ("mongodb",)),
    ("Cloudflare", "cloudflare.com", ("cloudflare",)),
    ("Datadog", "datadoghq.com", ("datadog",)),
    ("Grafana Labs", "grafana.com", ("grafanalabs", "grafana")),
    ("Airtable", "airtable.com", ("airtable",)),
    ("Discord", "discord.com", ("discord",)),
    ("Reddit", "reddit.com", ("reddit",)),
    ("Coinbase", "coinbase.com", ("coinbase",)),
    ("Retool", "retool.com", ("retool",)),
    ("Plaid", "plaid.com", ("plaid",)),
    ("Ramp", "ramp.com", ("ramp",)),
    ("Brex", "brex.com", ("brex",)),
    ("Rippling", "rippling.com", ("rippling",)),
    ("Mercury", "mercury.com", ("mercury",)),
    ("Scale AI", "scale.com", ("scaleai", "scale")),
    ("Cohere", "cohere.com", ("cohere",)),
    ("Hugging Face", "huggingface.co", ("huggingface",)),
    ("Replit", "replit.com", ("replit",)),
    ("Render", "render.com", ("render",)),
    ("Neon", "neon.tech", ("neon", "neondatabase")),
    ("PlanetScale", "planetscale.com", ("planetscale",)),
    ("Temporal", "temporal.io", ("temporal", "temporalio")),
    ("dbt Labs", "getdbt.com", ("dbtlabs", "dbt-labs")),
    ("Prefect", "prefect.io", ("prefect",)),
    ("Modal", "modal.com", ("modal",)),
    ("LangChain", "langchain.com", ("langchain",)),
    ("Pinecone", "pinecone.io", ("pinecone",)),
    ("Weaviate", "weaviate.io", ("weaviate",)),
    ("Qdrant", "qdrant.tech", ("qdrant",)),
    ("Perplexity", "perplexity.ai", ("perplexity",)),
    ("Cursor / Anysphere", "cursor.com", ("anysphere", "cursor")),
    ("Sentry", "sentry.io", ("sentry",)),
    ("PostHog", "posthog.com", ("posthog",)),
    ("Raycast", "raycast.com", ("raycast",)),
    ("Tailscale", "tailscale.com", ("tailscale",)),
    ("Zapier", "zapier.com", ("zapier",)),
    ("Deel", "deel.com", ("deel",)),
    ("Remote.com", "remote.com", ("remotecom", "remote")),
    ("Automattic", "automattic.com", ("automattic",)),
    ("Twilio", "twilio.com", ("twilio",)),
    ("HashiCorp", "hashicorp.com", ("hashicorp",)),
    ("Elastic", "elastic.co", ("elastic",)),
    ("Sourcegraph", "sourcegraph.com", ("sourcegraph",)),
    ("Mixpanel", "mixpanel.com", ("mixpanel",)),
    ("Amplitude", "amplitude.com", ("amplitude",)),
    ("Dropbox", "dropbox.com", ("dropbox",)),
    ("Instacart", "instacart.com", ("instacart",)),
    # India / global engineering hubs
    ("Postman", "postman.com", ("postman",)),
    ("Razorpay", "razorpay.com", ("razorpay", "razorpaysoftware")),
    ("BrowserStack", "browserstack.com", ("browserstack",)),
    ("Hasura", "hasura.io", ("hasura",)),
    ("Chargebee", "chargebee.com", ("chargebee",)),
    ("Atlan", "atlan.com", ("atlan",)),
    ("Harness", "harness.io", ("harness",)),
    ("Druva", "druva.com", ("druva",)),
    ("Icertis", "icertis.com", ("icertis",)),
    ("MoEngage", "moengage.com", ("moengage",)),
    ("CleverTap", "clevertap.com", ("clevertap",)),
    ("Meesho", "meesho.com", ("meesho",)),
    ("Groww", "groww.in", ("groww",)),
    ("CRED", "cred.club", ("cred",)),
    ("Swiggy", "swiggy.com", ("swiggy",)),
    ("Hevo Data", "hevodata.com", ("hevodata",)),
    ("Appsmith", "appsmith.com", ("appsmith",)),
    ("SigNoz", "signoz.io", ("signoz",)),
    # Delhi / NCR / Gurgaon
    ("Zomato", "zomato.com", ("zomato",)),
    ("Paytm", "paytm.com", ("paytm",)),
    ("MakeMyTrip", "makemytrip.com", ("makemytrip",)),
    ("Policybazaar", "policybazaar.com", ("policybazaar",)),
    ("Info Edge", "infoedge.in", ("infoedge",)),
    ("Urban Company", "urbancompany.com", ("urbancompany", "urbanclap")),
    ("Delhivery", "delhivery.com", ("delhivery",)),
    ("Cars24", "cars24.com", ("cars24",)),
    ("Lenskart", "lenskart.com", ("lenskart",)),
    ("Sprinklr", "sprinklr.com", ("sprinklr",)),
    # Bengaluru
    ("PhonePe", "phonepe.com", ("phonepe",)),
    ("Flipkart", "flipkart.com", ("flipkart",)),
    ("Myntra", "myntra.com", ("myntra",)),
    ("ShareChat", "sharechat.com", ("sharechat",)),
    ("InMobi", "inmobi.com", ("inmobi",)),
    ("Ather Energy", "atherenergy.com", ("atherenergy", "ather")),
    ("Slice", "sliceit.com", ("slice",)),
    ("Jupiter", "jupiter.money", ("jupiter",)),
    # Mumbai & Pune
    ("Nykaa", "nykaa.com", ("nykaa",)),
    ("Dream11", "dream11.com", ("dream11", "dreamsports")),
    ("Upstox", "upstox.com", ("upstox",)),
    ("Zeta", "zeta.tech", ("zeta",)),
    ("PubMatic", "pubmatic.com", ("pubmatic",)),
    ("Mindtickle", "mindtickle.com", ("mindtickle",)),
    ("Certa", "certa.ai", ("certa",)),
    # Hyderabad & Andhra Pradesh
    ("Darwinbox", "darwinbox.com", ("darwinbox",)),
    ("HighRadius", "highradius.com", ("highradius",)),
    ("Keka", "keka.com", ("keka",)),
    ("Zemoso", "zemosolabs.com", ("zemoso", "zemosolabs")),
    ("ValueLabs", "valuelabs.com", ("valuelabs",)),
    ("Fluentgrid", "fluentgrid.com", ("fluentgrid",)),
    # Chennai
    ("Freshworks", "freshworks.com", ("freshworks",)),
    ("Zoho", "zoho.com", ("zoho",)),
    ("Kissflow", "kissflow.com", ("kissflow",)),
    ("Guvi", "guvi.in", ("guvi",)),
    ("Mad Street Den", "madstreetden.com", ("madstreetden", "vueai")),
)


def load_discovered_boards() -> dict[str, list[str]]:
    """Read verified boards saved by probe_catalog(); returns {greenhouse: [...], lever: [...], ...}."""
    empty: dict[str, list[str]] = {"greenhouse": [], "lever": [], "ashby": [], "workable": []}
    if not BOARDS_FILE.exists():
        return empty
    try:
        data = json.loads(BOARDS_FILE.read_text(encoding="utf-8"))
        boards = data.get("boards") or {}
        return {k: list(dict.fromkeys(boards.get(k) or [])) for k in empty}
    except Exception:
        log.warning("Could not read %s", BOARDS_FILE, exc_info=True)
        return empty


def catalog_summary() -> dict[str, Any]:
    if not BOARDS_FILE.exists():
        return {"updated_at": None, "total_boards": 0, "catalog_size": len(CURATED_COMPANIES), "boards": {"greenhouse": [], "lever": [], "ashby": [], "workable": []}}
    try:
        data = json.loads(BOARDS_FILE.read_text(encoding="utf-8"))
        boards = data.get("boards") or {}
        total = sum(len(boards.get(k) or []) for k in ("greenhouse", "lever", "ashby", "workable"))
        return {
            "updated_at": data.get("updated_at"),
            "total_boards": total,
            "catalog_size": len(CURATED_COMPANIES),
            "found_companies": data.get("found_companies") or [],
            "boards": boards,
        }
    except Exception:
        return {"updated_at": None, "total_boards": 0, "catalog_size": len(CURATED_COMPANIES), "boards": {"greenhouse": [], "lever": [], "ashby": [], "workable": []}}


async def probe_catalog(
    settings: Settings | None = None,
    *,
    companies: list[tuple[str, str, tuple[str, ...]]] | None = None,
    merge: bool = False,
    concurrency: int = 8,
) -> dict[str, Any]:
    """Probe companies against Greenhouse, Lever, Ashby & Workable public APIs.
    Saves only verified live boards (open_jobs > 0) to data/discovered_boards.json.
    When `merge=True`, existing saved boards are preserved."""
    from app.agents.adk_agents.hunter_agent import _PROBES, _count_jobs
    from app.services.ats_connectors import get_json, make_http_client

    target = list(companies) if companies is not None else list(CURATED_COMPANIES)
    sem = asyncio.Semaphore(concurrency)
    existing = load_discovered_boards() if merge else {"greenhouse": [], "lever": [], "ashby": [], "workable": []}
    boards: dict[str, list[str]] = {k: list(existing.get(k) or []) for k in ("greenhouse", "lever", "ashby", "workable")}
    prev_found: list[dict[str, Any]] = []
    if merge and BOARDS_FILE.exists():
        try:
            prev_found = list((json.loads(BOARDS_FILE.read_text(encoding="utf-8")).get("found_companies") or []))
        except Exception:
            prev_found = []
    found_by_key: dict[str, dict[str, Any]] = {f"{c['ats']}:{c['slug']}": c for c in prev_found if "ats" in c and "slug" in c}
    newly_found = 0

    async with make_http_client(settings or default_settings) as client:

        async def check_company(name: str, domain: str, slugs: tuple[str, ...]) -> None:
            nonlocal newly_found
            async with sem:
                best: dict[str, Any] | None = None
                for slug in slugs:
                    for ats, (url_t, _var) in _PROBES.items():
                        try:
                            data = await get_json(client, url_t.format(slug=slug))
                            count = _count_jobs(ats, data)
                        except Exception:
                            continue
                        if count > 0 and (best is None or count > best["open_jobs"]):
                            best = {
                                "company": name,
                                "ats": ats,
                                "slug": slug,
                                "domain": domain,
                                "entry": f"{slug}={domain}" if domain else slug,
                                "open_jobs": count,
                            }
                if best is not None:
                    boards[best["ats"]].append(best["entry"])
                    key = f"{best['ats']}:{best['slug']}"
                    if key not in found_by_key:
                        newly_found += 1
                    found_by_key[key] = best

        await asyncio.gather(*(check_company(n, d, s) for n, d, s in target))

    for k in boards:
        boards[k] = sorted(set(boards[k]))
    found_companies = sorted(found_by_key.values(), key=lambda x: -x["open_jobs"])
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "total_boards": sum(len(v) for v in boards.values()),
        "newly_found": newly_found,
        "catalog_size": len(CURATED_COMPANIES),
        "boards": boards,
        "found_companies": found_companies,
    }
    BOARDS_FILE.parent.mkdir(parents=True, exist_ok=True)
    BOARDS_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    log.info("Catalog probe finished: %d live boards saved (%d new) to %s", payload["total_boards"], newly_found, BOARDS_FILE)
    return payload


def slug_guesses_for(name: str, domain: str = "") -> tuple[str, ...]:
    """Generate clean lowercase board slug guesses for a user-supplied company name/domain."""
    import re

    out: list[str] = []
    compact = re.sub(r"[^a-z0-9]", "", name.lower())
    dashed = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    dom = domain.strip().lower().removeprefix("www.").split("/", 1)[0]
    first_label = dom.split(".", 1)[0] if dom else ""
    for candidate in (first_label, compact, dashed):
        if candidate and re.match(r"^[a-z0-9][a-z0-9-]{0,62}$", candidate) and candidate not in out:
            out.append(candidate)
    return tuple(out[:4])
