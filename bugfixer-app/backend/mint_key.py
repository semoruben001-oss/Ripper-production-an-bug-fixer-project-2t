"""Mint an access key: python mint_key.py --tier 79 [--label name] [--limit N]

Prints the new key once. Only its SHA-256 hash is stored.
"""
import argparse

import store


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--tier", required=True, choices=sorted(store.TIERS))
    p.add_argument("--label", default="")
    p.add_argument("--limit", type=int, default=None, help="override monthly run limit")
    a = p.parse_args()
    store.init_db()
    raw = store.mint_key(a.tier, a.label, a.limit)
    print(raw)


if __name__ == "__main__":
    main()
