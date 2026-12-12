"""Local-only web ledger: pick accounts, tag them in 1Password, publish a zero-secret queue for Grok Bot."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from naughty_or_nice.audit import (
    apply_nested_tags_in_1password,
    build_synthetic_fallback_snapshot,
    fetch_op_vault_snapshot,
    load_or_run_audit,
    run_audit,
    write_private,
)
from naughty_or_nice.directories import DirectoryIndex, load_directories
from naughty_or_nice.leakcheck import run_leak_check

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.environ.get("NAUGHTY_DATA_DIR") or ROOT / "data")
TEMPLATE_PATH = Path(__file__).parent / "templates" / "ledger.html"
PROMPT_PATH = ROOT / "docs" / "grok_bot_prompt.md"

CLOUD_URL = "https://naughty-or-nice.pragnyalabs.com"
KRAMPUS_HOST = "krampus.pragnyalabs.com"
KRAMPUS_URL = f"https://{KRAMPUS_HOST}"
KRAMPUS_ID = "krampus-demo"

Action = Literal["address", "card_sub", "delete", "passkey_2fa"]
# Grok Bot never performs these; the manifest lists them apart so the person does them.
HUMAN_ONLY_ACTIONS = frozenset({"passkey_2fa"})
ACTION_TAGS: dict[str, str] = {
    "address": "Naughty/Update Address",
    "card_sub": "Naughty/Card or Subscription",
    "delete": "Naughty/Delete Account",
    "passkey_2fa": "Naughty/Passkey or 2FA",
}
# Plain names, because Grok Bot and the public queue page read them.
MANIFEST_ACTIONS: dict[str, str] = {
    "address": "update_address",
    "card_sub": "check_card_or_subscription",
    "delete": "delete_account",
    "passkey_2fa": "upgrade_passkey_or_2fa",
}
MANIFEST_ITEM_KEYS = (
    "id",
    "title",
    "domain",
    "url",
    "category",
    "actions",
    "jdm_url",
    "jdm_difficulty",
    "passkey_docs",
    "tfa_docs",
    "human_only_actions",
)

# One vault scan or tag write at a time: they all rewrite the same cache files.
_vault_lock = threading.Lock()

app = FastAPI(title="North Pole Security Ledger", docs_url=None, redoc_url=None, openapi_url=None)
# Blocks DNS rebinding, which would let any website read the account list from this port.
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])


@app.middleware("http")
async def same_origin_writes(request: Request, call_next):
    """Refuse POSTs sent by other websites open in the same browser."""
    origin = request.headers.get("origin")
    if request.method not in {"GET", "HEAD"} and origin and urlparse(origin).netloc != request.headers.get("host"):
        return JSONResponse({"detail": "Cross-site request refused."}, status_code=403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    )
    return response


class CheckedItem(BaseModel):
    id: str = Field(max_length=100)
    actions: list[Action] = Field(min_length=1, max_length=4)


class TagItem(CheckedItem):
    vault_id: str = ""
    existing_tags: list[str] = []
    category: str = ""


class ApplyTagsRequest(BaseModel):
    items: list[TagItem] = Field(min_length=1, max_length=200)


class PublishRequest(BaseModel):
    items: list[CheckedItem] = Field(min_length=1, max_length=200)
    new_address_label: str = Field(default="", max_length=80)
    new_address_value: str = Field(default="", max_length=200)
    blocked_card_last4: str = Field(default="", pattern=r"^([0-9]{4})?$")
    preview: bool = False


class LeakCheckRequest(BaseModel):
    transcript: str = Field(default="", max_length=2_000_000)


def site_origin(raw: str) -> str:
    """Reduce a saved URL to scheme and host. Saved paths and queries can hold reset tokens or usernames."""
    text = (raw or "").strip()
    if text and "://" not in text:
        text = f"https://{text}"
    try:
        parsed = urlparse(text)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not host or "." not in host:
        return ""
    return f"{parsed.scheme}://{host}{f':{port}' if port else ''}/"


def load_audit() -> dict[str, Any]:
    """Cached audit, else a run over the saved snapshot, else synthetic demo rows. Never calls `op`."""
    audit_path = DATA_DIR / "audit_result.json"
    if audit_path.exists():
        return json.loads(audit_path.read_text(encoding="utf-8"))
    if (DATA_DIR / "vault_snapshot.json").exists():
        return load_or_run_audit(DATA_DIR, refresh_op=False)
    try:
        index = load_directories(DATA_DIR / "cache")
    except Exception:  # offline first run: the demo rows still render, without directory links
        index = DirectoryIndex()
    return run_audit(build_synthetic_fallback_snapshot(), index, source="synthetic_fallback")


def ledger_view(audit: dict[str, Any]) -> dict[str, Any]:
    """Audit as the page sees it: URLs cut to their origin, and the Krampus trap split out as a pinned row."""
    pinned: dict[str, Any] = {
        "id": KRAMPUS_ID,
        "vault_id": "",
        "vault_name": "",
        "tags": [],
        "in_vault": False,
    }
    accounts = []
    for account in audit["accounts"]:
        if account["host"] == KRAMPUS_HOST:
            pinned |= {k: account[k] for k in ("id", "vault_id", "vault_name", "tags")} | {"in_vault": True}
            continue
        origin = site_origin(account["primary_url"])
        # 1Password for Agents fills website logins from the Personal or Private vault only.
        accounts.append(
            account | {"primary_url": origin, "agent_eligible": bool(account["agent_eligible"] and origin)}
        )
    pinned |= {
        "title": "Krampus Deals",
        "host": KRAMPUS_HOST,
        "primary_url": f"{KRAMPUS_URL}/",
        "category": "Shopping & Delivery",
        "agent_eligible": True,
    }
    return audit | {"accounts": accounts, "krampus_pinned": pinned}


def accounts_by_id() -> dict[str, dict[str, Any]]:
    view = ledger_view(load_audit())
    return {a["id"]: a for a in [view["krampus_pinned"], *view["accounts"]]}


def build_manifest(
    checked: list[tuple[dict[str, Any], list[str]]],
    new_address_label: str = "",
    new_address_value: str = "",
    blocked_card_last4: str = "",
) -> dict[str, Any]:
    """Copy allowlisted fields only. Anything else on an account, secret or not, stays on this Mac."""
    items = []
    for account, actions in checked:
        agent_actions = [a for a in actions if a not in HUMAN_ONLY_ACTIONS and account.get("agent_eligible")]
        row = {
            "id": account["id"],
            "title": account["title"],
            "domain": account["host"],
            "url": KRAMPUS_URL + "/login" if account["host"] == KRAMPUS_HOST else site_origin(account["primary_url"]),
            "category": account["category"],
            "actions": [MANIFEST_ACTIONS[a] for a in agent_actions],
            "jdm_url": account.get("jdm_url"),
            "jdm_difficulty": account.get("jdm_difficulty"),
            "passkey_docs": account.get("passkey_docs"),
            "tfa_docs": account.get("tfa_docs"),
            "human_only_actions": [MANIFEST_ACTIONS[a] for a in actions if a in HUMAN_ONLY_ACTIONS],
        }
        if row["actions"] or row["human_only_actions"]:
            items.append({key: row[key] for key in MANIFEST_ITEM_KEYS})
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "context": {
            "new_address_label": new_address_label.strip(),
            "new_address_value": new_address_value.strip(),
            "blocked_card_last4": blocked_card_last4,
        },
        "items": items,
    }


def publish_token() -> str:
    token = os.environ.get("NAUGHTY_PUBLISH_TOKEN", "").strip()
    path = DATA_DIR / "publish_token"
    return token or (path.read_text(encoding="utf-8").strip() if path.exists() else "")


def op_error(raw: str) -> str:
    """Show only op's own `[ERROR]` line. Other output can hold item contents, so it is never passed on."""
    match = re.search(r"\[ERROR\][^\n]{0,200}", raw)
    return match.group() if match else "1Password did not answer. Unlock the 1Password app and try again."


def post_to_cloud(url: str, payload: Any | None = None) -> dict[str, Any]:
    token = publish_token()
    if not token:
        raise HTTPException(400, "No publish token. Set NAUGHTY_PUBLISH_TOKEN or create data/publish_token.")
    try:
        resp = httpx.post(url, json=payload, headers={"X-Publish-Token": token}, timeout=15)
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Could not reach {urlparse(url).netloc} ({type(exc).__name__}).") from exc
    if not resp.is_success:
        raise HTTPException(502, f"{urlparse(url).netloc} answered HTTP {resp.status_code}.")
    try:
        body = resp.json()
    except ValueError:
        body = None
    return body if isinstance(body, dict) else {}


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return TEMPLATE_PATH.read_text(encoding="utf-8")


@app.get("/api/audit")
def get_audit() -> dict[str, Any]:
    return ledger_view(load_audit())


@app.get("/api/krampus-state")
def krampus_state() -> dict[str, Any]:
    try:
        resp = httpx.get(f"{KRAMPUS_URL}/api/state", timeout=4)
        resp.raise_for_status()
        return {"reachable": True, "state": resp.json()}
    except (httpx.HTTPError, ValueError):
        return {"reachable": False, "state": None}


@app.get("/api/grok-prompt")
def grok_prompt() -> dict[str, str]:
    """The two ```text blocks in docs/grok_bot_prompt.md, so the page and the document never differ."""
    blocks = re.findall(r"```text\n(.*?)\n```", PROMPT_PATH.read_text(encoding="utf-8"), re.DOTALL)
    return {"system": blocks[0], "dispatch": blocks[1]}


@app.post("/api/rescan")
def rescan() -> dict[str, Any]:
    with _vault_lock:
        try:
            return ledger_view(load_or_run_audit(DATA_DIR, refresh_op=True))
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            raise HTTPException(502, op_error(str(exc))) from exc


@app.post("/api/ai-cluster")
def ai_cluster() -> dict[str, Any]:
    if not os.environ.get("XAI_API_KEY", "").strip():
        raise HTTPException(
            400, "XAI_API_KEY is not set. Start the app with: op run --environment <env_id> -- uv run naughty-or-nice"
        )
    with _vault_lock:
        try:
            return ledger_view(load_or_run_audit(DATA_DIR, refresh_op=False, use_grok=True))
        except Exception as exc:  # SDK messages can quote part of the key, so name the error type only
            raise HTTPException(502, f"AI clustering failed ({type(exc).__name__}). Categories are unchanged.") from exc


@app.post("/api/apply-tags")
def apply_tags(body: ApplyTagsRequest) -> dict[str, Any]:
    snapshot_path = DATA_DIR / "vault_snapshot.json"
    with _vault_lock:
        # `op item edit --tags` replaces the whole list, so read today's tags first. A tag added in
        # 1Password after the last scan would otherwise be lost.
        try:
            snapshot = fetch_op_vault_snapshot(snapshot_path)
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            raise HTTPException(502, f"No tags were changed. {op_error(str(exc))}") from exc
        live = {item["id"]: item for item in snapshot}
        categories = {a_id: a["category"] for a_id, a in accounts_by_id().items()}

        results: list[dict[str, Any]] = []
        for item in body.items:
            current = live.get(item.id)
            if current is None or item.id not in categories:
                results.append({"id": item.id, "ok": False, "error": "Not a Login item in this vault."})
                continue
            update = {
                "id": item.id,
                "vault_id": current["vault"]["id"],
                # Not the browser's copy: that could bring back a tag removed since the last scan.
                "existing_tags": current["tags"],
                "new_tags": [f"Constella/{categories[item.id]}", *(ACTION_TAGS[a] for a in item.actions)],
            }
            try:
                result = apply_nested_tags_in_1password([update])[0]
            except (OSError, subprocess.SubprocessError):
                result = {"id": item.id, "ok": False, "error": ""}
            if result["ok"]:
                current["tags"] = result["tags"]
            else:
                result["error"] = op_error(result["error"])
            results.append(result)

        if any(r["ok"] for r in results):
            write_private(snapshot_path, snapshot)
            load_or_run_audit(DATA_DIR, refresh_op=False)
    return {"updated": sum(r["ok"] for r in results), "results": results}


@app.post("/api/publish-manifest")
def publish_manifest(body: PublishRequest) -> dict[str, Any]:
    known = accounts_by_id()
    missing = [item.id for item in body.items if item.id not in known]
    if missing:
        raise HTTPException(400, f"{len(missing)} checked accounts are no longer in the audit. Uncheck them and retry.")
    manifest = build_manifest(
        [(known[item.id], list(dict.fromkeys(item.actions))) for item in body.items],
        body.new_address_label,
        body.new_address_value,
        body.blocked_card_last4,
    )
    leaks = run_leak_check([json.dumps(manifest)], [publish_token()])
    if not leaks["passed"]:
        found = ", ".join(c["name"].lower() for c in leaks["checks"] if c["found"])
        raise HTTPException(422, f"Not published: the leak check found {found or 'a fault in its own control'}.")
    if body.preview:
        return {"published": False, "manifest": manifest, "leakcheck": leaks}
    if not manifest["items"]:
        raise HTTPException(400, "Nothing to publish: none of the checked accounts has an action Grok Bot or you can do.")
    post_to_cloud(f"{CLOUD_URL}/api/manifest", manifest)
    write_private(DATA_DIR / "last_published_manifest.json", manifest)  # only what really went out
    return {"published": True, "url": f"{CLOUD_URL}/manifest.json", "manifest": manifest, "leakcheck": leaks}


@app.post("/api/reset-krampus")
def reset_krampus() -> dict[str, Any]:
    return {"reset": True, "response": post_to_cloud(f"{KRAMPUS_URL}/admin/reset")}


@app.post("/api/leakcheck")
def leakcheck(body: LeakCheckRequest) -> dict[str, Any]:
    path = DATA_DIR / "last_published_manifest.json"
    manifest = path.read_text(encoding="utf-8") if path.exists() else ""
    result = run_leak_check([manifest, body.transcript], [publish_token()])
    return result | {"manifest_scanned": bool(manifest), "transcript_scanned": bool(body.transcript.strip())}
