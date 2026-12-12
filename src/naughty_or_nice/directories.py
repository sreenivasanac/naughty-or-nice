"""Public security & deletion directory loaders and domain matching helpers."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

TFA_DIRECTORY_URL = "https://api.2fa.directory/v3/all.json"
PASSKEYS_DIRECTORY_URL = "https://passkeys-api.2fa.directory/v1/all.json"
JUST_DELETE_ME_URL = "https://raw.githubusercontent.com/jdm-contrib/jdm/master/_data/sites.json"

COMMON_MULTI_PART_TLDS = frozenset(
    {
        "co.uk",
        "org.uk",
        "me.uk",
        "ac.uk",
        "gov.uk",
        "com.au",
        "net.au",
        "org.au",
        "co.in",
        "net.in",
        "org.in",
        "co.jp",
        "ne.jp",
        "or.jp",
        "com.br",
        "com.mx",
        "co.nz",
        "co.za",
        "com.sg",
        "com.hk",
        "com.tw",
        "co.kr",
        "com.cn",
    }
)

# ponytail: covers "gov.in", "com.ar", "ac.id" and similar under any two-letter country code; use the
# Public Suffix List if unrelated sites still show up as duplicates of each other.
GENERIC_SECOND_LEVELS = frozenset({"ac", "co", "com", "edu", "gc", "go", "gob", "gouv", "gov", "net", "nic", "or", "org"})

AUTH_SUBDOMAIN_PREFIXES = (
    "www.",
    "m.",
    "mobile.",
    "login.",
    "signin.",
    "sign-in.",
    "accounts.",
    "account.",
    "auth.",
    "sso.",
    "id.",
    "my.",
    "portal.",
    "app.",
    "secure.",
)


def extract_host(raw: str) -> str:
    """Extract normalized lowercase hostname from a URL or bare domain."""
    text = (raw or "").strip().lower()
    if not text:
        return ""
    if "://" not in text:
        text = f"https://{text}"
    try:
        parsed = urlparse(text)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return ""
    for prefix in ("www.",):
        if host.startswith(prefix) and len(host) > len(prefix):
            host = host[len(prefix) :]
    return host


def registrable_domain(host: str) -> str:
    """Compute approximate registrable domain (eTLD+1) without external PSL dependency."""
    clean = extract_host(host)
    if not clean or "." not in clean:
        return clean
    parts = clean.split(".")
    if len(parts) <= 2 or parts[-1].isdigit():  # an IP address has no parent domain
        return clean
    tail_two = ".".join(parts[-2:])
    if tail_two in COMMON_MULTI_PART_TLDS or (len(parts[-1]) == 2 and parts[-2] in GENERIC_SECOND_LEVELS):
        return ".".join(parts[-3:])
    return tail_two


def host_candidates(raw: str) -> list[str]:
    """Return ordered lookup keys from most specific host down to registrable domain."""
    host = extract_host(raw)
    if not host:
        return []
    seen: list[str] = []

    def add(val: str) -> None:
        if val and val not in seen:
            seen.append(val)

    add(host)
    stripped = host
    for prefix in AUTH_SUBDOMAIN_PREFIXES:
        if stripped.startswith(prefix) and len(stripped) > len(prefix):
            stripped = stripped[len(prefix) :]
            add(stripped)
            break

    reg = registrable_domain(host)
    parts = host.split(".")
    # Walk intermediate parent domains (e.g. us-east-1.console.aws.amazon.com -> console.aws.amazon.com -> aws.amazon.com)
    for idx in range(1, len(parts) - 1):
        cand = ".".join(parts[idx:])
        add(cand)
        if cand == reg:
            break
    add(reg)
    return seen


@dataclass(frozen=True)
class DomainEnrichment:
    host: str
    registrable_domain: str
    tfa_supported: bool = False
    tfa_methods: tuple[str, ...] = ()
    tfa_docs: str | None = None
    keywords: tuple[str, ...] = ()
    passkey_supported: bool = False
    passkey_passwordless: str | None = None
    passkey_mfa: str | None = None
    passkey_docs: str | None = None
    jdm_name: str | None = None
    jdm_difficulty: str | None = None
    jdm_url: str | None = None
    jdm_notes: str | None = None


@dataclass
class DirectoryIndex:
    tfa_by_domain: dict[str, dict[str, Any]] = field(default_factory=dict)
    keywords_by_domain: dict[str, tuple[str, ...]] = field(default_factory=dict)
    passkey_by_domain: dict[str, dict[str, Any]] = field(default_factory=dict)
    jdm_by_domain: dict[str, dict[str, Any]] = field(default_factory=dict)

    def lookup(self, raw_url_or_host: str) -> DomainEnrichment:
        host = extract_host(raw_url_or_host)
        reg = registrable_domain(host)
        candidates = host_candidates(raw_url_or_host)

        tfa_entry: dict[str, Any] | None = None
        keywords: tuple[str, ...] = ()
        passkey_entry: dict[str, Any] | None = None
        jdm_entry: dict[str, Any] | None = None

        for key in candidates:
            if tfa_entry is None and key in self.tfa_by_domain:
                tfa_entry = self.tfa_by_domain[key]
            if not keywords and key in self.keywords_by_domain:
                keywords = self.keywords_by_domain[key]
            if passkey_entry is None and key in self.passkey_by_domain:
                passkey_entry = self.passkey_by_domain[key]
            if jdm_entry is None and key in self.jdm_by_domain:
                jdm_entry = self.jdm_by_domain[key]

        return DomainEnrichment(
            host=host,
            registrable_domain=reg,
            tfa_supported=tfa_entry is not None,
            tfa_methods=tuple(tfa_entry.get("tfa") or ()) if tfa_entry else (),
            tfa_docs=tfa_entry.get("documentation") if tfa_entry else None,
            keywords=keywords,
            passkey_supported=passkey_entry is not None,
            passkey_passwordless=passkey_entry.get("passwordless") if passkey_entry else None,
            passkey_mfa=passkey_entry.get("mfa") if passkey_entry else None,
            passkey_docs=passkey_entry.get("documentation") if passkey_entry else None,
            jdm_name=jdm_entry.get("name") if jdm_entry else None,
            jdm_difficulty=jdm_entry.get("difficulty") if jdm_entry else None,
            jdm_url=jdm_entry.get("url") if jdm_entry else None,
            jdm_notes=jdm_entry.get("notes") if jdm_entry else None,
        )


def _fetch_or_load_json(url: str, cache_path: Path, max_age_seconds: int = 86400, refresh: bool = False) -> Any:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    if not refresh and cache_path.exists():
        age = time.time() - cache_path.stat().st_mtime
        if age < max_age_seconds:
            try:
                return json.loads(cache_path.read_text(encoding="utf-8"))
            except ValueError:  # cut off by a crash mid-write: fetch it again
                pass

    try:
        with httpx.Client(timeout=20.0, follow_redirects=True, headers={"User-Agent": "naughty-or-nice/0.1"}) as client:
            resp = client.get(url)
            resp.raise_for_status()
            data = resp.json()
        cache_path.write_text(json.dumps(data), encoding="utf-8")
        return data
    except Exception:
        if cache_path.exists():
            return json.loads(cache_path.read_text(encoding="utf-8"))
        raise


def build_directory_index(tfa_raw: Any, passkeys_raw: Any, jdm_raw: Any) -> DirectoryIndex:
    """Build normalized in-memory index from raw 2FA, Passkeys, and JustDeleteMe payloads."""
    index = DirectoryIndex()

    # 1. api.2fa.directory/v3/all.json -> list[[name, info_dict]]
    for item in tfa_raw or []:
        if not isinstance(item, list) or len(item) < 2 or not isinstance(item[1], dict):
            continue
        name, info = str(item[0]), item[1]
        domains = [info.get("domain")] + list(info.get("additional-domains") or [])
        keywords = tuple(str(k).lower() for k in (info.get("keywords") or []) if k)
        tfa_methods = [str(m) for m in (info.get("tfa") or []) if m]
        for raw_dom in domains:
            dom = extract_host(str(raw_dom or ""))
            if not dom:
                continue
            if keywords and dom not in index.keywords_by_domain:
                index.keywords_by_domain[dom] = keywords
            if tfa_methods:
                index.tfa_by_domain[dom] = {
                    "name": name,
                    "tfa": tfa_methods,
                    "documentation": info.get("documentation") or info.get("url"),
                }

    # 2. passkeys-api.2fa.directory/v1/all.json -> dict[domain, info_dict]
    # Only entries with 'passwordless' or 'mfa' actually support passkeys (contact-only entries do not).
    if isinstance(passkeys_raw, dict):
        for raw_dom, info in passkeys_raw.items():
            if not isinstance(info, dict):
                continue
            if not (info.get("passwordless") or info.get("mfa")):
                continue
            dom = extract_host(str(raw_dom))
            if not dom:
                continue
            index.passkey_by_domain[dom] = {
                "passwordless": info.get("passwordless"),
                "mfa": info.get("mfa"),
                "documentation": info.get("documentation") or info.get("url"),
                "notes": info.get("notes"),
            }

    # 3. JustDeleteMe sites.json -> list[dict]
    for entry in jdm_raw or []:
        if not isinstance(entry, dict):
            continue
        for raw_dom in entry.get("domains") or []:
            dom = extract_host(str(raw_dom or ""))
            if not dom:
                continue
            # Prefer easiest/most direct entry if multiple share a domain
            existing = index.jdm_by_domain.get(dom)
            if existing is None or (existing.get("difficulty") != "easy" and entry.get("difficulty") == "easy"):
                index.jdm_by_domain[dom] = {
                    "name": entry.get("name"),
                    "difficulty": str(entry.get("difficulty") or "unknown").lower(),
                    "url": entry.get("url"),
                    "notes": entry.get("notes"),
                }

    return index


def load_directories(cache_dir: Path, refresh: bool = False) -> DirectoryIndex:
    """Fetch (with disk cache) and build the DirectoryIndex."""
    tfa_raw = _fetch_or_load_json(TFA_DIRECTORY_URL, cache_dir / "2fa_all.json", refresh=refresh)
    passkeys_raw = _fetch_or_load_json(PASSKEYS_DIRECTORY_URL, cache_dir / "passkeys_all.json", refresh=refresh)
    jdm_raw = _fetch_or_load_json(JUST_DELETE_ME_URL, cache_dir / "jdm_sites.json", refresh=refresh)
    return build_directory_index(tfa_raw, passkeys_raw, jdm_raw)
