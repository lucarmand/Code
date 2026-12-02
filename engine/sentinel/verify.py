"""Verify the hash chain of a Sentinel journal: python -m sentinel.verify data/journal.jsonl"""
import sys

from .journal import verify

if __name__ == "__main__":
    ok, msg = verify(sys.argv[1])
    print(("VALID: " if ok else "TAMPERED: ") + msg)
    sys.exit(0 if ok else 1)
