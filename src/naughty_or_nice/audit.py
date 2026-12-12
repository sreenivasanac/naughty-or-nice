"""Zero-knowledge metadata-only 1Password vault auditor and taxonomy scorer."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from naughty_or_nice.directories import DirectoryIndex, extract_host, load_directories, registrable_domain

TAXONOMY_CATEGORIES: tuple[str, ...] = (
    "Shopping & Delivery",
    "Banking & Finance",
    "Subscriptions & Media",
    "Government & Healthcare",
    "Travel & Loyalty",
    "Utilities & Telecom",
    "Dev & SaaS",
    "Social & Forums",
    "Other",
)

LEGACY_IMPORT_TAGS = frozenset(
    {
        "google chrome",
        "chrome",
        "lastpass",
        "apple passwords",
        "safari",
        "bitwarden",
        "firefox",
        "imported",
    }
)

TFA_KEYWORD_TO_CATEGORY: dict[str, str] = {
    "retail": "Shopping & Delivery",
    "food": "Shopping & Delivery",
    "postal": "Shopping & Delivery",
    "tickets": "Travel & Loyalty",
    "banking": "Banking & Finance",
    "finance": "Banking & Finance",
    "investing": "Banking & Finance",
    "payments": "Banking & Finance",
    "cryptocurrencies": "Banking & Finance",
    "insurance": "Banking & Finance",
    "crowdfunding": "Banking & Finance",
    "entertainment": "Subscriptions & Media",
    "gaming": "Subscriptions & Media",
    "betting": "Subscriptions & Media",
    "government": "Government & Healthcare",
    "health": "Government & Healthcare",
    "legal": "Government & Healthcare",
    "travel": "Travel & Loyalty",
    "transport": "Travel & Loyalty",
    "utilities": "Utilities & Telecom",
    "developer": "Dev & SaaS",
    "hosting": "Dev & SaaS",
    "domains": "Dev & SaaS",
    "cloud": "Dev & SaaS",
    "security": "Dev & SaaS",
    "backup": "Dev & SaaS",
    "marketing": "Dev & SaaS",
    "email": "Dev & SaaS",
    "remote": "Dev & SaaS",
    "task": "Dev & SaaS",
    "creativity": "Dev & SaaS",
    "identity": "Dev & SaaS",
    "education": "Dev & SaaS",
    "universities": "Dev & SaaS",
    "iot": "Utilities & Telecom",
    "vpn": "Dev & SaaS",
    "social": "Social & Forums",
    "communication": "Social & Forums",
}

DOMAIN_HEURISTICS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Shopping & Delivery",
        (
            "amazon",
            "ebay",
            "walmart",
            "target",
            "bestbuy",
            "costco",
            "etsy",
            "shopify",
            "shop.",
            "ebay",
            "macys",
            "nordstrom",
            "ikea",
            "homedepot",
            "lowes",
            "chewy",
            "instacart",
            "doordash",
            "ubereats",
            "grubhub",
            "usps",
            "ups.com",
            "fedex",
            "dhl",
            "flipkart",
            "myntra",
            "nykaa",
            "uniqlo",
            "nike",
            "adidas",
            "sephora",
            "gap.com",
            "wayfair",
            "newegg",
            "bhphotovideo",
            "aliexpress",
            "temu",
            "shein",
            "store",
            "shop",
            "krampus",
        ),
    ),
    (
        "Banking & Finance",
        (
            "chase",
            "bankofamerica",
            "wellsfargo",
            "citi",
            "capitalone",
            "americanexpress",
            "amex",
            "discover",
            "fidelity",
            "schwab",
            "vanguard",
            "robinhood",
            "wealthfront",
            "betterment",
            "coinbase",
            "kraken",
            "paypal",
            "venmo",
            "wise.com",
            "remitly",
            "xoom",
            "stripe",
            "intuit",
            "turbotax",
            "creditkarma",
            "experian",
            "equifax",
            "transunion",
            "sofi",
            "ally.com",
            "marcus",
            "hdfc",
            "icici",
            "sbi",
            "bank",
            "mortgage",
            "invest",
            "tax",
            "credit",
            "loan",
        ),
    ),
    (
        "Government & Healthcare",
        (
            ".gov",
            "gov.",
            "irs.gov",
            "uscis",
            "ssa.gov",
            "dmv",
            "state.gov",
            "mychart",
            "kaiser",
            "aetna",
            "cigna",
            "unitedhealth",
            "anthem",
            "bluecross",
            "bcbs",
            "cvs",
            "walgreens",
            "onemedical",
            "zocdoc",
            "teladoc",
            "questdiagnostics",
            "labcorp",
            "health",
            "clinic",
            "hospital",
            "medical",
            "dental",
            "passport",
            "visa",
            "immigration",
        ),
    ),
    (
        "Travel & Loyalty",
        (
            "united.com",
            "delta.com",
            "aa.com",
            "southwest",
            "alaskaair",
            "jetblue",
            "britishairways",
            "lufthansa",
            "airindia",
            "emirates",
            "qatar",
            "marriott",
            "hilton",
            "hyatt",
            "ihg",
            "airbnb",
            "vrbo",
            "expedia",
            "booking.com",
            "kayak",
            "hotels.com",
            "hertz",
            "avis",
            "enterprise.com",
            "turo",
            "uber",
            "lyft",
            "amtrak",
            "clippercard",
            "prioritypass",
            "globalentry",
            "tsa",
            "airline",
            "hotel",
            "flight",
            "travel",
        ),
    ),
    (
        "Utilities & Telecom",
        (
            "pge.com",
            "edison",
            "xfinity",
            "comcast",
            "verizon",
            "att.com",
            "t-mobile",
            "mintmobile",
            "visible.com",
            "spectrum",
            "sonic.com",
            "fiber",
            "water",
            "electric",
            "power",
            "gas",
            "trash",
            "recology",
            "geico",
            "progressive",
            "statefarm",
            "allstate",
            "lemonade",
            "apartment",
            "rent",
            "resident",
            "lease",
        ),
    ),
    (
        "Subscriptions & Media",
        (
            "netflix",
            "spotify",
            "hulu",
            "disneyplus",
            "max.com",
            "hbomax",
            "peacock",
            "paramount",
            "apple.com",
            "audible",
            "kindle",
            "nytimes",
            "wsj.com",
            "economist",
            "medium",
            "substack",
            "patreon",
            "youtube",
            "twitch",
            "crunchyroll",
            "steam",
            "playstation",
            "xbox",
            "nintendo",
            "peloton",
            "strava",
            "alltrails",
            "duolingo",
            "coursera",
            "udemy",
            "masterclass",
        ),
    ),
    (
        "Dev & SaaS",
        (
            "github",
            "gitlab",
            "bitbucket",
            "cloudflare",
            "aws.amazon",
            "console.aws",
            "cloud.google",
            "azure",
            "heroku",
            "vercel",
            "netlify",
            "render.com",
            "railway",
            "fly.io",
            "hetzner",
            "digitalocean",
            "linode",
            "namecheap",
            "porkbun",
            "godaddy",
            "openai",
            "anthropic",
            "x.ai",
            "grok",
            "huggingface",
            "kaggle",
            "notion",
            "figma",
            "linear",
            "slack",
            "zoom",
            "dropbox",
            "1password",
            "bitwarden",
            "lastpass",
            "pypi",
            "npmjs",
            "docker",
            "sentry",
            "datadog",
            "postman",
            "cursor",
            "replit",
        ),
    ),
    (
        "Social & Forums",
        (
            "x.com",
            "twitter",
            "reddit",
            "linkedin",
            "instagram",
            "facebook",
            "threads",
            "bluesky",
            "bsky",
            "mastodon",
            "discord",
            "ycombinator",
            "news.ycombinator",
            "quora",
            "stackoverflow",
            "pinterest",
            "tiktok",
            "snapchat",
            "meetup",
            "eventbrite",
            "luma.com",
            "lu.ma",
            "goodreads",
        ),
    ),
)

ADDRESS_LIKELY_CATEGORIES = frozenset(
    {
        "Shopping & Delivery",
        "Banking & Finance",
        "Government & Healthcare",
        "Travel & Loyalty",
        "Utilities & Telecom",
    }
)

CARD_LIKELY_CATEGORIES = frozenset(
    {
        "Shopping & Delivery",
        "Subscriptions & Media",
        "Utilities & Telecom",
        "Travel & Loyalty",
        "Dev & SaaS",
    }
)

DOMAIN_IN_TITLE_RE = re.compile(r"\b([a-z0-9-]+(?:\.[a-z0-9-]+)+)\b", re.IGNORECASE)


@dataclass
class AuditedAccount:
    id: str
    title: str
    vault_id: str
    vault_name: str
    agent_eligible: bool
    primary_url: str
    host: str
    registrable_domain: str
    tags: list[str]
    created_at: str
    updated_at: str
    category: str
    naughty_score: int
    status: str  # "naughty" | "nice"
    reasons: list[str]
    duplicate_count: int
    dormant: bool
    insecure_http: bool
    legacy_import_only: bool
    passkey_available: bool
    passkey_docs: str | None
    tfa_available: bool
    tfa_methods: list[str]
    tfa_docs: str | None
    jdm_difficulty: str | None
    jdm_url: str | None
    jdm_notes: str | None
    likely_has_address: bool
    likely_has_card: bool
    recommended_actions: list[str]


def _extract_primary_url(raw_item: dict[str, Any]) -> str:
    urls = raw_item.get("urls") or []
    for entry in urls:
        if isinstance(entry, dict) and entry.get("primary") and entry.get("href"):
            return str(entry["href"]).strip()
    for entry in urls:
        if isinstance(entry, dict) and entry.get("href"):
            return str(entry["href"]).strip()
    title = str(raw_item.get("title") or "")
    m = DOMAIN_IN_TITLE_RE.search(title)
    if m and "." in m.group(1):
        cand = m.group(1).lower()
        if not cand.endswith((".exe", ".txt", ".json", ".pdf")):
            return f"https://{cand}"
    return ""


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        clean = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def classify_account_deterministic(
    host: str,
    reg_domain: str,
    title: str,
    directory_keywords: tuple[str, ...],
    grok_overrides: dict[str, str] | None = None,
) -> str:
    """Classify an account into one of TAXONOMY_CATEGORIES using deterministic signals + cached Grok labels."""
    if grok_overrides:
        if reg_domain in grok_overrides and grok_overrides[reg_domain] in TAXONOMY_CATEGORIES:
            return grok_overrides[reg_domain]
        if host in grok_overrides and grok_overrides[host] in TAXONOMY_CATEGORIES:
            return grok_overrides[host]

    for kw in directory_keywords:
        mapped = TFA_KEYWORD_TO_CATEGORY.get(kw.lower())
        if mapped:
            return mapped

    haystack = f"{host} {reg_domain} {title}".lower()
    # Disambiguate cloud consoles hosted under retail parent domains (e.g. console.aws.amazon.com)
    if any(tok in haystack for tok in ("aws.amazon", "console.aws", "signin.aws", "amazonaws.com")):
        return "Dev & SaaS"
    for category, tokens in DOMAIN_HEURISTICS:
        if any(tok in haystack for tok in tokens):
            return category
    return "Other"


def write_private(path: Path, payload: Any) -> None:
    """Write JSON that only this user can read, from the first byte, and swap it in whole."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name)  # created with mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def fetch_op_vault_snapshot(snapshot_path: Path) -> list[dict[str, Any]]:
    """Run ONE metadata-only `op item list --format=json` call and store locally (mode 0600)."""
    proc = subprocess.run(
        ["op", "item", "list", "--format=json"],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"op item list failed (code {proc.returncode}): {err}")
    raw_items = json.loads(proc.stdout)
    # Strip strictly to safe metadata fields only (defensive allowlist)
    safe_items: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        vault = item.get("vault") if isinstance(item.get("vault"), dict) else {}
        safe_items.append(
            {
                "id": item.get("id"),
                "title": item.get("title") or "",
                "category": item.get("category") or "",
                "vault": {
                    "id": vault.get("id") or "",
                    "name": vault.get("name") or "",
                },
                "urls": item.get("urls") or [],
                "tags": [str(t) for t in (item.get("tags") or []) if t],
                "created_at": item.get("created_at") or "",
                "updated_at": item.get("updated_at") or "",
                "favorite": bool(item.get("favorite", False)),
            }
        )
    write_private(snapshot_path, safe_items)
    return safe_items


# Reserved or customary private names. They describe a home or work network, so they never leave this Mac.
INTERNAL_TLDS = frozenset(
    {"arpa", "corp", "example", "home", "internal", "intranet", "invalid", "lan", "local", "localhost", "private", "test"}
)


def is_internal_domain(domain: str) -> bool:
    """True for single-label names, IP addresses and private-network names."""
    _, dot, tld = domain.lower().rpartition(".")
    return not dot or tld.isdigit() or tld in INTERNAL_TLDS


def classify_domains_with_grok(
    domains: list[str],
    api_key: str,
    cache_path: Path | None = None,
    batch_size: int = 80,
) -> dict[str, str]:
    """Classify ONLY deduplicated public domain names using grok-4.7 (zero usernames/titles/secrets)."""
    from openai import OpenAI

    cached: dict[str, str] = {}
    if cache_path and cache_path.exists():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            cached = {}

    pending = [d for d in dict.fromkeys(domains) if d not in cached and not is_internal_domain(d)]
    if not pending:
        return cached

    client = OpenAI(api_key=api_key, base_url="https://api.x.ai/v1")
    allowed = ", ".join(TAXONOMY_CATEGORIES)

    for idx in range(0, len(pending), batch_size):
        chunk = pending[idx : idx + batch_size]
        prompt = (
            "Classify each domain into exactly ONE category from this list:\n"
            f"{allowed}\n\n"
            "Return ONLY a valid JSON object mapping domain -> category.\n"
            f"Domains: {json.dumps(chunk)}"
        )
        resp = client.chat.completions.create(
            model="grok-4.7",
            messages=[
                {
                    "role": "system",
                    "content": "You categorize public website domain names into standard consumer account categories. Output strict JSON only.",
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0,
        )
        content = (resp.choices[0].message.content or "").strip()
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.DOTALL).strip()
        try:
            parsed = json.loads(content)
            if isinstance(parsed, dict):
                for dom, cat in parsed.items():
                    if cat in TAXONOMY_CATEGORIES:
                        cached[str(dom).lower()] = str(cat)
        except json.JSONDecodeError:
            continue

    if cache_path:
        write_private(cache_path, cached)
    return cached


def run_audit(
    raw_items: list[dict[str, Any]],
    directory_index: DirectoryIndex,
    grok_overrides: dict[str, str] | None = None,
    now: datetime | None = None,
    source: str = "1password_op_cli",
) -> dict[str, Any]:
    """Compute zero-knowledge audit scores and aggregates across all 1Password items."""
    ref_now = now or datetime.now(timezone.utc)
    dormant_cutoff = ref_now - timedelta(days=730)

    non_login_counts: Counter[str] = Counter()
    vault_counts: Counter[str] = Counter()
    login_items: list[dict[str, Any]] = []

    for item in raw_items:
        cat = str(item.get("category") or "UNKNOWN")
        vault = item.get("vault") if isinstance(item.get("vault"), dict) else {}
        v_name = str(vault.get("name") or "Unknown")
        vault_counts[v_name] += 1
        if cat == "LOGIN":
            login_items.append(item)
        else:
            non_login_counts[cat] += 1

    # Pass 1: extract hosts & count duplicates per registrable domain
    domain_counts: Counter[str] = Counter()
    extracted: list[tuple[dict[str, Any], str, str, str]] = []
    for item in login_items:
        url = _extract_primary_url(item)
        host = extract_host(url)
        reg = registrable_domain(host)
        if reg:
            domain_counts[reg] += 1
        extracted.append((item, url, host, reg))

    accounts: list[AuditedAccount] = []
    category_counts: Counter[str] = Counter()
    reason_counts: Counter[str] = Counter()

    for item, url, host, reg in extracted:
        vault = item.get("vault") if isinstance(item.get("vault"), dict) else {}
        v_id = str(vault.get("id") or "")
        v_name = str(vault.get("name") or "")
        agent_eligible = v_name.strip().lower() in {"private", "personal"}

        tags = [str(t) for t in (item.get("tags") or []) if t]
        lower_tags = {t.lower() for t in tags}
        legacy_import_only = (not tags) or bool(lower_tags and lower_tags.issubset(LEGACY_IMPORT_TAGS))

        enr = directory_index.lookup(host or reg)
        category = classify_account_deterministic(
            host=host,
            reg_domain=reg,
            title=str(item.get("title") or ""),
            directory_keywords=enr.keywords,
            grok_overrides=grok_overrides,
        )
        category_counts[category] += 1

        dup_count = domain_counts.get(reg, 1) if reg else 1
        is_duplicate = dup_count > 1

        upd_dt = _parse_iso(item.get("updated_at"))
        is_dormant = bool(upd_dt and upd_dt < dormant_cutoff)
        is_insecure_http = url.lower().startswith("http://")

        score = 0
        reasons: list[str] = []
        if is_duplicate:
            score += 25
            reasons.append(f"Duplicate login ({dup_count}× on {reg})")
            reason_counts["duplicate_domain"] += 1
        if is_dormant:
            score += 25
            reasons.append("Dormant (>2 yrs unchanged)")
            reason_counts["dormant"] += 1
        if is_insecure_http:
            score += 25
            reasons.append("Insecure http:// URL")
            reason_counts["insecure_http"] += 1
        if legacy_import_only:
            score += 10
            reasons.append("Unorganized import / untagged")
            reason_counts["untagged"] += 1
        if enr.passkey_supported:
            score += 15
            reasons.append("Passkey upgrade available")
            reason_counts["passkey_upgrade"] += 1
        elif enr.tfa_supported:
            score += 10
            reasons.append("2FA upgrade check")
            reason_counts["tfa_check"] += 1
        if not agent_eligible:
            reasons.append(f"In shared vault ({v_name}) — move to Private to use 1Password for Agents")

        score = min(100, score)
        is_naughty = score >= 35 or is_duplicate or is_dormant or is_insecure_http
        status = "naughty" if is_naughty else "nice"

        likely_addr = category in ADDRESS_LIKELY_CATEGORIES
        likely_card = category in CARD_LIKELY_CATEGORIES

        rec_actions: list[str] = []
        if likely_addr:
            rec_actions.append("address")
        if likely_card:
            rec_actions.append("card_sub")
        if is_dormant or is_duplicate:
            rec_actions.append("delete")
        if enr.passkey_supported or enr.tfa_supported:
            rec_actions.append("passkey_2fa")

        accounts.append(
            AuditedAccount(
                id=str(item.get("id") or ""),
                title=str(item.get("title") or reg or "Untitled"),
                vault_id=v_id,
                vault_name=v_name,
                agent_eligible=agent_eligible,
                primary_url=url,
                host=host,
                registrable_domain=reg,
                tags=tags,
                created_at=str(item.get("created_at") or ""),
                updated_at=str(item.get("updated_at") or ""),
                category=category,
                naughty_score=score,
                status=status,
                reasons=reasons,
                duplicate_count=dup_count,
                dormant=is_dormant,
                insecure_http=is_insecure_http,
                legacy_import_only=legacy_import_only,
                passkey_available=enr.passkey_supported,
                passkey_docs=enr.passkey_docs,
                tfa_available=enr.tfa_supported,
                tfa_methods=list(enr.tfa_methods),
                tfa_docs=enr.tfa_docs,
                jdm_difficulty=enr.jdm_difficulty,
                jdm_url=enr.jdm_url,
                jdm_notes=enr.jdm_notes,
                likely_has_address=likely_addr,
                likely_has_card=likely_card,
                recommended_actions=rec_actions,
            )
        )

    # Sort Naughty-first, highest score first, then stable title
    accounts.sort(key=lambda a: (-a.naughty_score, -a.duplicate_count, a.title.lower()))

    naughty_count = sum(1 for a in accounts if a.status == "naughty")
    nice_count = len(accounts) - naughty_count
    passkey_ready_count = sum(1 for a in accounts if a.passkey_available)
    tfa_ready_count = sum(1 for a in accounts if a.tfa_available)
    jdm_easy_count = sum(1 for a in accounts if a.jdm_difficulty == "easy")

    return {
        "generated_at": ref_now.isoformat(),
        "source": source,
        "passwords_read": 0,
        "summary": {
            "total_items": len(raw_items),
            "total_logins": len(accounts),
            "naughty_count": naughty_count,
            "nice_count": nice_count,
            "nice_pct": round((nice_count / len(accounts) * 100) if accounts else 100.0, 1),
            "duplicate_logins": sum(1 for a in accounts if a.duplicate_count > 1),
            "duplicate_domains": sum(1 for _, c in domain_counts.items() if c > 1),
            "dormant_count": sum(1 for a in accounts if a.dormant),
            "insecure_http_count": sum(1 for a in accounts if a.insecure_http),
            "passkey_ready_count": passkey_ready_count,
            "tfa_ready_count": tfa_ready_count,
            "jdm_easy_count": jdm_easy_count,
            "non_login_counts": dict(non_login_counts),
            "vault_counts": dict(vault_counts),
            "category_counts": dict(category_counts),
            "reason_counts": dict(reason_counts),
        },
        "accounts": [asdict(a) for a in accounts],
    }


def merge_1password_tags(existing_tags: list[str], new_tags: list[str]) -> list[str]:
    """Return ordered union of existing and new tags so existing 1Password tags are never overwritten."""
    merged: list[str] = []
    seen: set[str] = set()
    for raw in list(existing_tags) + list(new_tags):
        # Comma is op CLI delimiter, sanitize defensively
        clean = str(raw).replace(",", "/").strip()
        if not clean:
            continue
        key = clean.lower()
        if key not in seen:
            seen.add(key)
            merged.append(clean)
    return merged


def apply_nested_tags_in_1password(
    updates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Apply nested Constella/Naughty tags to selected items while preserving existing tags."""
    results: list[dict[str, Any]] = []
    for req in updates:
        item_id = str(req.get("id") or "").strip()
        vault_id = str(req.get("vault_id") or "").strip()
        existing = [str(t) for t in (req.get("existing_tags") or [])]
        new_tags = [str(t) for t in (req.get("new_tags") or [])]
        if not item_id or not new_tags:
            continue
        merged = merge_1password_tags(existing, new_tags)
        cmd = ["op", "item", "edit", item_id, "--tags", ",".join(merged)]
        if vault_id:
            cmd.extend(["--vault", vault_id])
        # `op item edit` prints the whole item, so its stdout is dropped and never enters this process.
        proc = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=20, check=False
        )
        if proc.returncode == 0:
            results.append({"id": item_id, "ok": True, "tags": merged})
        else:
            results.append(
                {
                    "id": item_id,
                    "ok": False,
                    "error": (proc.stderr or "op item edit failed").strip(),
                }
            )
    return results


def build_synthetic_fallback_snapshot() -> list[dict[str, Any]]:
    """Safe offline fallback snapshot if op CLI hasn't been authorized yet."""
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=1100)).isoformat()
    recent = (now - timedelta(days=40)).isoformat()
    return [
        {
            "id": "demo-northpole-outfitters",
            "title": "NorthPole Outfitters (Demo Fallback)",
            "category": "LOGIN",
            "vault": {"id": "private", "name": "Private"},
            "urls": [{"href": "https://example-shop.invalid/login", "primary": True}],
            "tags": ["Google Chrome"],
            "created_at": old,
            "updated_at": old,
        },
        {
            "id": "demo-github",
            "title": "GitHub (Synthetic Fallback)",
            "category": "LOGIN",
            "vault": {"id": "private", "name": "Private"},
            "urls": [{"href": "https://github.com/login", "primary": True}],
            "tags": ["Lastpass"],
            "created_at": old,
            "updated_at": recent,
        },
        {
            "id": "demo-identity",
            "title": "Demo Identity",
            "category": "IDENTITY",
            "vault": {"id": "private", "name": "Private"},
            "urls": [],
            "tags": [],
            "created_at": old,
            "updated_at": recent,
        },
        {
            "id": "demo-card",
            "title": "Demo Credit Card",
            "category": "CREDIT_CARD",
            "vault": {"id": "private", "name": "Private"},
            "urls": [],
            "tags": [],
            "created_at": old,
            "updated_at": recent,
        },
    ]


def shortlist_candidates(audit_result: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Select safest, easiest distinct Private-vault real demo candidates across our 4 demo categories."""
    accounts = audit_result.get("accounts") or []
    blocked_categories = {"Banking & Finance", "Government & Healthcare"}
    blocked_domains = {
        "google.com",
        "accounts.google.com",
        "apple.com",
        "icloud.com",
        "1password.com",
        "amazonaws.com",
        "localhost",
    }

    def is_public_domain(dom: str, url: str) -> bool:
        if not dom or "." not in dom:
            return False
        if re.match(r"^\d+\.\d+\.\d+\.\d+$", dom):
            return False
        if dom in blocked_domains:
            return False
        if "aws.amazon.com" in url or "console." in url:
            return False
        return url.startswith("https://")

    def eligible(acc: dict[str, Any]) -> bool:
        return (
            acc.get("agent_eligible")
            and acc.get("category") not in blocked_categories
            and is_public_domain(acc.get("registrable_domain", ""), acc.get("primary_url", ""))
        )

    def slim(acc: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": acc["id"],
            "title": acc["title"],
            "domain": acc["registrable_domain"],
            "url": acc["primary_url"],
            "category": acc["category"],
            "naughty_score": acc["naughty_score"],
            "dormant": acc["dormant"],
            "duplicate_count": acc["duplicate_count"],
            "passkey_available": acc["passkey_available"],
            "jdm_difficulty": acc["jdm_difficulty"],
            "jdm_url": acc["jdm_url"],
            "updated_at": acc["updated_at"][:10],
        }

    def pick_unique_domains(predicate, limit: int = 8) -> list[dict[str, Any]]:
        picked: list[dict[str, Any]] = []
        seen_domains: set[str] = set()
        for acc in accounts:
            if not predicate(acc):
                continue
            dom = acc.get("registrable_domain") or ""
            if dom in seen_domains:
                continue
            seen_domains.add(dom)
            picked.append(slim(acc))
            if len(picked) >= limit:
                break
        return picked

    return {
        "dormant_delete_easy": pick_unique_domains(
            lambda a: eligible(a)
            and a.get("jdm_difficulty") == "easy"
            and (a.get("dormant") or a.get("duplicate_count", 1) > 1)
        ),
        "address_update": pick_unique_domains(
            lambda a: eligible(a) and a.get("category") in {"Shopping & Delivery", "Travel & Loyalty"}
        ),
        "card_or_subscription": pick_unique_domains(
            lambda a: eligible(a) and a.get("category") in {"Subscriptions & Media", "Shopping & Delivery", "Dev & SaaS"}
        ),
        "passkey_upgrade_ready": pick_unique_domains(
            lambda a: eligible(a) and a.get("passkey_available")
        ),
    }


def load_or_run_audit(data_dir: Path, refresh_op: bool = False, use_grok: bool = False) -> dict[str, Any]:
    """Load cached vault audit or perform metadata-only `op item list` scan + directory enrichment."""
    snapshot_path = data_dir / "vault_snapshot.json"
    audit_path = data_dir / "audit_result.json"
    cache_dir = data_dir / "cache"
    grok_cache_path = data_dir / "grok_taxonomy_cache.json"

    directory_index = load_directories(cache_dir)

    source = "1password_op_cli"
    if refresh_op or not snapshot_path.exists():
        raw_items = fetch_op_vault_snapshot(snapshot_path)
    else:
        raw_items = json.loads(snapshot_path.read_text(encoding="utf-8"))

    grok_overrides: dict[str, str] = {}
    if grok_cache_path.exists():
        try:
            grok_overrides = json.loads(grok_cache_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            grok_overrides = {}

    if use_grok:
        api_key = os.environ.get("XAI_API_KEY", "").strip()
        if not api_key:
            raise RuntimeError("XAI_API_KEY is not set; run via `op run --environment <env_id> -- ...`")
        # Run preliminary deterministic pass to find only domains still categorized as Other
        prelim = run_audit(raw_items, directory_index, grok_overrides=grok_overrides, source=source)
        other_domains = [
            acc["registrable_domain"]
            for acc in prelim["accounts"]
            if acc["category"] == "Other" and acc["registrable_domain"]
        ]
        if other_domains:
            grok_overrides = classify_domains_with_grok(other_domains, api_key, cache_path=grok_cache_path)

    result = run_audit(raw_items, directory_index, grok_overrides=grok_overrides, source=source)
    write_private(audit_path, result)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Metadata-only 1Password Naughty-or-Nice auditor")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--refresh-op", action="store_true", help="Re-run `op item list --format=json`")
    parser.add_argument("--grok-classify", action="store_true", help="Classify remaining Other domains via grok-4.7")
    parser.add_argument("--shortlist", action="store_true", help="Print aggregate stats and top Private-vault demo candidates")
    args = parser.parse_args()

    result = load_or_run_audit(args.data_dir, refresh_op=args.refresh_op, use_grok=args.grok_classify)
    print(json.dumps({"passwords_read": result["passwords_read"], "summary": result["summary"]}, indent=2))
    if args.shortlist:
        print("\n=== DEMO CANDIDATE SHORTLIST (Private Vault, HTTPS, Non-Banking/Gov) ===")
        print(json.dumps(shortlist_candidates(result), indent=2))


if __name__ == "__main__":
    main()
