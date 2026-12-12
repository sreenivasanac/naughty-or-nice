"""Zero-leakage verifier: scans manifests and transcripts for secrets, and proves it can find one first.

It knows only what it can check: secret values present in this environment, common API key shapes,
payment card numbers, and secret-named JSON keys. It never knows your vault passwords, because
nothing in this project reads them.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

SECRET_ENV_VARS = ("XAI_API_KEY", "KRAMPUS_DEMO_PASSWORD", "NAUGHTY_PUBLISH_TOKEN")
MIN_SECRET_LENGTH = 6
CANARY = "canary-secret-password-9991"

# The lookbehind keeps words such as "task-..." from matching "sk-"; the digit lookahead skips plain slugs.
API_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:(?:xai-|sk-|ops_|ghp_)(?=[\w-]*\d)[\w-]{12,}|AKIA[0-9A-Z]{16}(?![0-9A-Z]))"
)
# 15 or 16 digits, optionally split by single spaces or dashes. Card networks start at 2 to 6.
PAN_RE = re.compile(r"(?<!\d)[2-6](?:[ -]?\d){14,15}(?!\d)")
# Quoted keys only: prose such as "password: I will not type one" in a transcript is not a leak.
SECRET_KEY_RE = re.compile(r'\\?"(password|passwd|cvv|totp|card_number|secret)\\?"\s*:', re.IGNORECASE)


def _luhn_valid(digits: str) -> bool:
    total = 0
    for idx, char in enumerate(reversed(digits)):
        value = int(char)
        if idx % 2:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def scan_for_leaks(text: str, extra_secrets: list[str] | None = None) -> list[dict[str, Any]]:
    """Return one entry per check. Entries carry counts only, never the matched text."""
    candidates = [os.environ.get(name, "") for name in SECRET_ENV_VARS] + list(extra_secrets or [])
    secrets = {s.strip() for s in candidates if s and len(s.strip()) >= MIN_SECRET_LENGTH}
    # A secret inside JSON is escaped, so look for both spellings.
    known = sum(1 for s in secrets if s in text or json.dumps(s)[1:-1] in text)
    pans = sum(1 for m in PAN_RE.finditer(text) if _luhn_valid(re.sub(r"\D", "", m.group())))
    return [
        {"name": "Known secret values", "detail": f"{len(secrets)} values compared", "found": known},
        {"name": "API key shapes", "detail": "xai-, sk-, ops_, ghp_, AKIA", "found": len(API_KEY_RE.findall(text))},
        {"name": "Payment card numbers", "detail": "15 to 16 digits, Luhn-valid", "found": pans},
        {
            "name": "Secret-named JSON keys",
            "detail": "password, cvv, totp, card_number, secret",
            "found": len(SECRET_KEY_RE.findall(text)),
        },
    ]


def run_leak_check(
    texts: list[str],
    extra_secrets: list[str] | None = None,
    include_negative_control: bool = True,
) -> dict[str, Any]:
    """Scan texts. With the negative control, the same detector must first catch a planted secret."""
    control = 0
    if include_negative_control:
        planted = scan_for_leaks(f"agent note: typed {CANARY} into the form", [CANARY])
        control = int(planted[0]["found"] > 0)

    checks = scan_for_leaks("\n".join(texts), extra_secrets)
    leaked = sum(c["found"] for c in checks)
    return {
        "negative_control_detected": control,
        "secrets_leaked": leaked,
        "characters_scanned": sum(len(t) for t in texts),
        "passed": leaked == 0 and (control == 1 or not include_negative_control),
        "checks": checks,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Check a published manifest and agent transcript for leaked secrets")
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--transcript", type=Path)
    parser.add_argument("--negative-control", action="store_true", help="Prove the detector works on a planted secret")
    args = parser.parse_args()

    paths = [p for p in (args.manifest, args.transcript) if p]
    if not paths:
        parser.error("give --manifest, --transcript, or both")
    try:
        texts = [p.read_text(encoding="utf-8") for p in paths]
    except OSError as exc:
        parser.error(f"cannot read {exc.filename}: {exc.strerror}")

    result = run_leak_check(texts, include_negative_control=args.negative_control)
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
