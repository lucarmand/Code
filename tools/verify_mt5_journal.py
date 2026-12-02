"""Verify the hash chain of the MT5 EA's CSV journal (MQL5/Files/Sentinel/journal_*.csv).

Each line: <payload fields...>,<prev_hash>,<hash>   where hash = sha256(prev_hash + "|" + payload)
Usage: python tools/verify_mt5_journal.py journal_EURUSD_26120201.csv
"""
import hashlib
import sys


def main(path: str) -> int:
    prev = "GENESIS"
    with open(path, encoding="latin-1") as fh:
        for n, raw in enumerate(fh, 1):
            line = raw.rstrip("\r\n")
            if not line or line.startswith("time,"):
                continue
            payload, p, h = line.rsplit(",", 2)
            if p != prev or hashlib.sha256((prev + "|" + payload).encode("latin-1")).hexdigest() != h:
                print(f"TAMPERED: chain broken at line {n}")
                return 1
            prev = h
    print("VALID")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
