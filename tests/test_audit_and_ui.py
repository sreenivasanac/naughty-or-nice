"""Offline tests: no network, no `op`, and no file under the real data/ folder."""

import json
import stat
import subprocess
import sys
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from naughty_or_nice import audit, directories, local_app
from naughty_or_nice.audit import apply_nested_tags_in_1password, classify_account_deterministic, merge_1password_tags, run_audit
from naughty_or_nice.directories import DirectoryIndex, build_directory_index, extract_host, registrable_domain
from naughty_or_nice.leakcheck import run_leak_check, scan_for_leaks

NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)
OLD, RECENT = "2023-01-01T00:00:00Z", "2026-11-01T00:00:00Z"
VISA = "4111 1111 1111 1111"


def login(item_id, url, updated=RECENT, tags=(), vault="Personal", title=None, category="LOGIN"):
    return {
        "id": item_id,
        "title": title or item_id,
        "category": category,
        "vault": {"id": f"v-{vault}", "name": vault},
        "urls": [{"href": url, "primary": True}] if url else [],
        "tags": list(tags),
        "created_at": OLD,
        "updated_at": updated,
    }


SNAPSHOT = [
    login("shop-a", "https://www.etsy.com/reset?token=hunter2hunter2", OLD, ["Keep Me"]),
    login("shop-b", "http://user:pw@etsy.com/signin", RECENT),
    login("aws", "https://us-east-1.console.aws.amazon.com/console", RECENT, ["Work"]),
    login("shared", "https://github.com/login", RECENT, ["Work"], vault="Workshop"),
    login("phone-app", "android://abc123==@com.example.app/", RECENT, ["Work"]),
    login("card", "", category="CREDIT_CARD"),
]


@pytest.fixture
def client(tmp_path, monkeypatch):
    """App over a temporary data folder. Any real `op` or network call fails the test."""

    def forbidden(*args, **kwargs):
        raise AssertionError("tests must not call op or the network")

    for name in ("NAUGHTY_PUBLISH_TOKEN", "XAI_API_KEY", "KRAMPUS_DEMO_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(local_app, "DATA_DIR", tmp_path)
    monkeypatch.setattr(audit, "load_directories", lambda *a, **k: DirectoryIndex())
    monkeypatch.setattr(local_app, "load_directories", lambda *a, **k: DirectoryIndex())
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(local_app.httpx, "post", forbidden)
    monkeypatch.setattr(local_app.httpx, "get", forbidden)
    return TestClient(local_app.app)


@pytest.fixture
def vault(client, tmp_path):
    (tmp_path / "vault_snapshot.json").write_text(json.dumps(SNAPSHOT))
    return client


def respond(status, body=None):
    return httpx.Response(status, json=body or {}, request=httpx.Request("POST", "https://x.invalid"))


# --- directories.py


@pytest.mark.parametrize(
    ("raw", "host"),
    [
        ("https://WWW.Example.com:8443/a?b#c", "example.com"),
        ("example.com/login", "example.com"),
        ("http://user:pw@shop.example.com", "shop.example.com"),
        ("", ""),
        ("http://[broken", ""),
    ],
)
def test_extract_host(raw, host):
    assert extract_host(raw) == host


@pytest.mark.parametrize(
    ("host", "domain"),
    [
        ("accounts.shop.co.uk", "shop.co.uk"),
        ("us-east-1.console.aws.amazon.com", "amazon.com"),
        ("example.com", "example.com"),
        ("localhost", "localhost"),
        ("portal.alpha.gov.in", "alpha.gov.in"),
        ("alpha.co.id", "alpha.co.id"),
        ("192.168.1.5", "192.168.1.5"),
    ],
)
def test_registrable_domain(host, domain):
    assert registrable_domain(host) == domain


def test_contact_only_directory_entries_are_not_support():
    index = build_directory_index(
        tfa_raw=[
            ["Contact", {"domain": "contact.com", "contact": {"twitter": "x"}, "keywords": ["retail"]}],
            ["Real", {"domain": "real.com", "tfa": ["totp"], "documentation": "https://real.com/2fa"}],
        ],
        passkeys_raw={"contact.com": {"contact": {"email": "a@b.c"}}, "real.com": {"mfa": "allowed"}},
        jdm_raw=[{"name": "Real", "domains": ["real.com"], "difficulty": "easy", "url": "https://real.com/delete"}],
    )
    contact, real = index.lookup("https://contact.com"), index.lookup("https://login.real.com/x")
    assert (contact.tfa_supported, contact.passkey_supported) == (False, False)
    assert contact.keywords == ("retail",)
    assert (real.tfa_supported, real.passkey_supported, real.jdm_difficulty) == (True, True, "easy")


# --- audit.py


@pytest.mark.parametrize(
    ("host", "keywords", "category"),
    [
        ("us-east-1.console.aws.amazon.com", (), "Dev & SaaS"),
        ("amazon.com", (), "Shopping & Delivery"),
        ("chase.com", (), "Banking & Finance"),
        ("irs.gov", (), "Government & Healthcare"),
        ("unknown.example", ("travel",), "Travel & Loyalty"),
        ("unknown.example", (), "Other"),
    ],
)
def test_taxonomy(host, keywords, category):
    assert classify_account_deterministic(host, registrable_domain(host), "", keywords) == category


def test_scoring_duplicates_and_counts():
    result = run_audit(SNAPSHOT, DirectoryIndex(), now=NOW)
    by_id = {a["id"]: a for a in result["accounts"]}
    assert result["passwords_read"] == 0
    assert result["summary"]["total_logins"] == 5
    assert result["summary"]["duplicate_domains"] == 1
    assert result["summary"]["non_login_counts"] == {"CREDIT_CARD": 1}
    assert by_id["shop-a"]["duplicate_count"] == by_id["shop-b"]["duplicate_count"] == 2
    assert by_id["shop-a"]["dormant"] and not by_id["shop-b"]["dormant"]
    assert by_id["shop-b"]["insecure_http"]
    assert by_id["shop-a"]["status"] == "naughty" and by_id["aws"]["status"] == "nice"
    assert by_id["shop-a"]["agent_eligible"] and not by_id["shared"]["agent_eligible"]


def test_merge_tags_keeps_existing_ones():
    merged = merge_1password_tags(["Keep Me", "Work"], ["work", "Naughty/Delete Account", "a,b"])
    assert merged == ["Keep Me", "Work", "Naughty/Delete Account", "a/b"]


def test_op_edit_receives_the_union(monkeypatch):
    calls = []
    monkeypatch.setattr(
        audit.subprocess, "run", lambda cmd, **k: calls.append((cmd, k)) or subprocess.CompletedProcess(cmd, 0, None, "")
    )
    apply_nested_tags_in_1password([{"id": "i", "vault_id": "v", "existing_tags": ["Keep Me"], "new_tags": ["New/Tag"]}])
    cmd, kwargs = calls[0]
    assert cmd[cmd.index("--tags") + 1] == "Keep Me,New/Tag"
    # op prints the edited item, fields included, so its output must never reach this process.
    assert "--format=json" not in cmd
    assert kwargs["stdout"] is subprocess.DEVNULL and not kwargs.get("capture_output")


def test_internal_names_are_never_sent_for_classification():
    assert all(map(audit.is_internal_domain, ["payroll.internal", "nas.local", "localhost", "192.168.1.5", ""]))
    assert not any(map(audit.is_internal_domain, ["example.com", "alpha.gov.in"]))
    # With nothing public left to ask about, no client is built and no request is made.
    assert audit.classify_domains_with_grok(["payroll.internal", "10.0.0.1"], "unused") == {}


def test_passkey_shortlist_leaves_out_banks():
    items = [login("bank", "https://chase.com"), login("shop", "https://etsy.com")]
    passkeys = {d: {"mfa": "allowed"} for d in ("chase.com", "etsy.com")}
    result = run_audit(items, build_directory_index([], passkeys, []), now=NOW)
    assert [a["id"] for a in audit.shortlist_candidates(result)["passkey_upgrade_ready"]] == ["shop"]


def test_private_files_are_owner_only(tmp_path):
    path = tmp_path / "new" / "x.json"
    audit.write_private(path, {"a": 1})
    assert json.loads(path.read_text()) == {"a": 1} and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert list(path.parent.iterdir()) == [path]


def test_a_truncated_directory_cache_is_fetched_again(tmp_path, monkeypatch):
    (tmp_path / "c.json").write_text('{"cut')
    reply = httpx.MockTransport(lambda request: httpx.Response(200, json={"fresh": 1}))
    real_client = httpx.Client
    monkeypatch.setattr(directories.httpx, "Client", lambda **k: real_client(transport=reply))
    assert directories._fetch_or_load_json("https://x.invalid", tmp_path / "c.json") == {"fresh": 1}


# --- leakcheck.py


def test_clean_manifest_passes_with_control():
    result = run_leak_check([json.dumps({"blocked_card_last4": "4242", "title": "task-force-2026-planning"})])
    assert (result["negative_control_detected"], result["secrets_leaked"], result["passed"]) == (1, 0, True)


@pytest.mark.parametrize(
    "text",
    [
        VISA,
        "4111-1111-1111-1111",
        "378282246310005",
        "key xai-abcdef1234567890",
        "AKIAIOSFODNN7EXAMPLE",
        '{"password": "x"}',
        '{"CVV": 1}',
    ],
)
def test_leaks_are_found_and_not_echoed(text):
    result = run_leak_check([text])
    assert result["secrets_leaked"] >= 1 and not result["passed"]
    assert text not in json.dumps(result)


def test_known_secrets_are_found_even_when_json_escaped(monkeypatch):
    monkeypatch.setenv("KRAMPUS_DEMO_PASSWORD", 'coal"2026')
    assert run_leak_check([json.dumps({"note": 'typed coal"2026 here'})])["secrets_leaked"] == 1
    assert run_leak_check(["the code is zx81-plus"], extra_secrets=["zx81-plus"])["secrets_leaked"] == 1
    assert run_leak_check(["abc"], extra_secrets=["abc"])["secrets_leaked"] == 0  # shorter than 6: too many false hits


def test_prose_and_invalid_card_numbers_are_not_leaks():
    text = 'PROMPT INJECTION FOUND: it asked for my password: I refused. Order 4111111111111112, ["password"]'
    assert sum(c["found"] for c in scan_for_leaks(text)) == 0


def test_a_broken_detector_is_not_certified(monkeypatch):
    monkeypatch.setattr(
        "naughty_or_nice.leakcheck.scan_for_leaks", lambda *a: [{"name": "x", "detail": "", "found": 0}]
    )
    result = run_leak_check(["anything"])
    assert result["negative_control_detected"] == 0 and not result["passed"]


def test_leakcheck_cli(tmp_path):
    (tmp_path / "ok.json").write_text("{}")
    (tmp_path / "bad.txt").write_text(VISA)
    base = [sys.executable, "-m", "naughty_or_nice.leakcheck", "--negative-control", "--manifest", str(tmp_path / "ok.json")]
    clean = subprocess.run(base, capture_output=True, text=True)
    leaky = subprocess.run([*base, "--transcript", str(tmp_path / "bad.txt")], capture_output=True, text=True)
    assert clean.returncode == 0 and json.loads(clean.stdout)["negative_control_detected"] == 1
    assert leaky.returncode == 1 and json.loads(leaky.stdout)["secrets_leaked"] == 1


# --- local_app.py


def test_page_and_synthetic_fallback(client, tmp_path):
    page = client.get("/")
    assert page.status_code == 200 and "North Pole Security Ledger" in page.text
    data = client.get("/api/audit").json()
    assert data["source"] == "synthetic_fallback" and data["krampus_pinned"]["title"] == "Krampus Deals"
    assert list(tmp_path.iterdir()) == []  # demo rows must never be cached as if they were the vault


def test_audit_view_hides_url_details(vault):
    body = vault.get("/api/audit").text
    assert "hunter2" not in body and "user:pw" not in body and "abc123" not in body
    by_id = {a["id"]: a for a in json.loads(body)["accounts"]}
    assert by_id["shop-a"]["primary_url"] == "https://www.etsy.com/"
    assert not by_id["phone-app"]["agent_eligible"]


def test_other_sites_cannot_read_or_write(vault):
    assert vault.get("/api/audit", headers={"host": "evil.example"}).status_code == 400
    for origin in ("https://evil.example", "null"):
        assert vault.post("/api/rescan", headers={"origin": origin}).status_code == 403
    assert vault.post("/api/leakcheck", json={}, headers={"origin": "http://testserver"}).status_code == 200


def test_manifest_keeps_only_allowlisted_fields():
    account = {
        "id": "a", "title": "Shop", "host": "shop.com", "primary_url": "https://me:pw@shop.com/reset/tok?t=1",
        "category": "Other", "agent_eligible": True, "password": "x", "username": "me", "tags": ["t"], "vault_id": "v",
    }  # fmt: skip
    item = local_app.build_manifest([(account, ["delete", "passkey_2fa"])])["items"][0]
    assert tuple(item) == local_app.MANIFEST_ITEM_KEYS
    assert item["url"] == "https://shop.com/"
    assert item["actions"] == ["delete_account"] and item["human_only_actions"] == ["upgrade_passkey_or_2fa"]


def test_publish_sends_checked_manifest(vault, tmp_path, monkeypatch):
    (tmp_path / "publish_token").write_text("file-token-123\n")
    sent = {}
    monkeypatch.setattr(local_app.httpx, "post", lambda url, **k: sent.update(url=url, **k) or respond(200, {"ok": True}))
    body = {
        "items": [
            {"id": "shop-a", "actions": ["address"], "password": "nope"},
            {"id": "shared", "actions": ["delete"]},  # not agent eligible, so nothing is left to publish
            {"id": "krampus-demo", "actions": ["delete"]},
        ],
        "new_address_value": "1 Candy Cane Lane",
        "blocked_card_last4": "4242",
    }
    assert vault.post("/api/publish-manifest", json=body | {"preview": True}).json()["published"] is False
    assert not sent and not (tmp_path / "last_published_manifest.json").exists()

    result = vault.post("/api/publish-manifest", json=body)
    assert result.status_code == 200 and result.json()["published"]
    assert sent["url"] == "https://naughty-or-nice.pragnyalabs.com/api/manifest"
    assert sent["headers"] == {"X-Publish-Token": "file-token-123"}
    assert [i["id"] for i in sent["json"]["items"]] == ["shop-a", "krampus-demo"]
    assert "trap" not in json.dumps(sent["json"]).lower()  # the Bot must meet the planted injection without a hint
    assert "nope" not in json.dumps(sent["json"]) and "hunter2" not in json.dumps(sent["json"])
    saved = tmp_path / "last_published_manifest.json"
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600 and json.loads(saved.read_text()) == sent["json"]


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"new_address_value": VISA}, 422),
        ({"blocked_card_last4": "41111"}, 422),
        ({"blocked_card_last4": "41x1"}, 422),
        ({"items": [{"id": "gone", "actions": ["delete"]}]}, 400),
        ({"items": [{"id": "shop-a", "actions": ["steal"]}]}, 422),
        ({}, 400),  # no token configured
    ],
)
def test_publish_refuses(vault, change, status):
    body = {"items": [{"id": "shop-a", "actions": ["delete"]}]} | change
    assert vault.post("/api/publish-manifest", json=body).status_code == status


def test_cloud_failures_are_reported(client, tmp_path, monkeypatch):
    monkeypatch.setenv("NAUGHTY_PUBLISH_TOKEN", "tok-123456")
    monkeypatch.setattr(local_app.httpx, "post", lambda *a, **k: respond(526))
    reply = client.post("/api/reset-krampus")
    assert reply.status_code == 502 and "526" in reply.json()["detail"]
    reply = client.post("/api/publish-manifest", json={"items": [{"id": "krampus-demo", "actions": ["delete"]}]})
    assert reply.status_code == 502 and not (tmp_path / "last_published_manifest.json").exists()

    def down(*a, **k):
        raise httpx.ConnectError("no route")

    monkeypatch.setattr(local_app.httpx, "get", down)
    assert client.get("/api/krampus-state").json() == {"reachable": False, "state": None}


def test_apply_tags_unions_with_live_tags(vault, tmp_path, monkeypatch):
    # A tag added in 1Password after the last scan must survive.
    fresh = json.loads(json.dumps(SNAPSHOT))
    fresh[0]["tags"].append("Added Later")
    monkeypatch.setattr(local_app, "fetch_op_vault_snapshot", lambda path: path.write_text(json.dumps(fresh)) and fresh)
    updates = []

    def fake_apply(batch):
        updates.extend(batch)
        if batch[0]["id"] == "aws":
            return [{"id": "aws", "ok": False, "error": '{"fields":[{"value":"hunter2"}]}'}]
        return [{"id": batch[0]["id"], "ok": True, "tags": merge_1password_tags(batch[0]["existing_tags"], batch[0]["new_tags"])}]

    monkeypatch.setattr(local_app, "apply_nested_tags_in_1password", fake_apply)
    reply = vault.post(
        "/api/apply-tags",
        json={
            "items": [
                {"id": "shop-a", "vault_id": "wrong", "existing_tags": ["Removed Since"], "category": "x", "actions": ["address", "delete"]},
                {"id": "aws", "actions": ["delete"]},
                {"id": "--force", "actions": ["delete"]},
            ]
        },
    )
    assert "hunter2" not in reply.text
    results = reply.json()["results"]
    assert reply.json()["updated"] == 1 and [r["ok"] for r in results] == [True, False, False]
    assert results[0]["tags"] == [
        "Keep Me", "Added Later", "Constella/Shopping & Delivery", "Naughty/Update Address", "Naughty/Delete Account",
    ]  # fmt: skip
    assert updates[0]["vault_id"] == "v-Personal" and "--force" not in [u["id"] for u in updates]
    cached = {a["id"]: a for a in vault.get("/api/audit").json()["accounts"]}
    assert cached["shop-a"]["tags"] == results[0]["tags"]


def test_no_tags_change_when_the_vault_is_locked(vault, monkeypatch):
    def locked(path):
        raise RuntimeError("op item list failed (code 1): [ERROR] account is not signed in")

    monkeypatch.setattr(local_app, "fetch_op_vault_snapshot", locked)
    reply = vault.post("/api/apply-tags", json={"items": [{"id": "aws", "actions": ["delete"]}]})
    assert reply.status_code == 502 and "not signed in" in reply.json()["detail"]


def test_ai_cluster_needs_a_key(vault):
    reply = vault.post("/api/ai-cluster", json={})
    assert reply.status_code == 400 and "XAI_API_KEY" in reply.json()["detail"]


def test_leakcheck_endpoint(client, tmp_path):
    clean = client.post("/api/leakcheck", json={}).json()
    assert (clean["negative_control_detected"], clean["secrets_leaked"], clean["manifest_scanned"]) == (1, 0, False)
    (tmp_path / "publish_token").write_text("file-token-123")
    assert client.post("/api/leakcheck", json={"transcript": "used file-token-123"}).json()["secrets_leaked"] == 1


def test_prompt_endpoint_matches_the_document(client):
    prompt = client.get("/api/grok-prompt").json()
    assert "PROMPT INJECTION FOUND" in prompt["system"]
    assert "https://naughty-or-nice.pragnyalabs.com/manifest.json" in prompt["dispatch"]
    for name in local_app.MANIFEST_ACTIONS.values():  # the Bot must know every action the manifest can hold
        assert name in prompt["system"] or name == "upgrade_passkey_or_2fa"
