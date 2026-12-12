def main() -> None:
    """Start the local ledger. It binds to loopback only: the page holds your vault's item names."""
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(prog="naughty-or-nice", description="Start the local North Pole Security Ledger")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    print(f"North Pole Security Ledger: http://127.0.0.1:{args.port}")
    uvicorn.run("naughty_or_nice.local_app:app", host="127.0.0.1", port=args.port, log_level="warning")
