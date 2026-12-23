"""Make fake requests with labelled personal data. Standard library only."""

from __future__ import annotations

import json
import random
from pathlib import Path

# Params: edit these, then run `python3 data/generate.py`
SEED = 7
COUNT = 600
OUTPUT = Path(__file__).resolve().parent / "generated" / "requests.jsonl"

BANGLA_DIGITS = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")

TEMPLATES = {
    "en": [
        "Customer {pii} has not received the refund of {keep}. Draft a reply.",
        "Please update the ticket for {pii}; the amount was {keep}.",
    ],
    "bn": [
        "গ্রাহক {pii} এখনো {keep} রিফান্ড পাননি। একটি উত্তর লিখুন।",
        "{pii} এর অভিযোগটি দেখুন, পরিমাণ {keep}।",
    ],
    "banglish": [
        "Customer {pii} ekhono {keep} refund pay nai, ekta reply likhe dao.",
        "{pii} er complaint ta dekho, amount {keep}.",
    ],
}


def digits(rng: random.Random, n: int) -> str:
    return "".join(rng.choice("0123456789") for _ in range(n))


def phone(rng: random.Random) -> tuple[str, str]:
    local = f"01{rng.choice('3456789')}000{digits(rng, 5)}"
    style = rng.choice(["plain", "plus", "code", "dash", "space", "bangla"])
    text = {
        "plain": local,
        "plus": f"+88{local}",
        "code": f"88{local}",
        "dash": f"{local[:5]}-{local[5:]}",
        "space": f"{local[:5]} {local[5:]}",
        "bangla": local.translate(BANGLA_DIGITS),
    }[style]
    return text, "PHONE"


def nid(rng: random.Random) -> tuple[str, str]:
    length = rng.choice([10, 13, 17])
    value = "000" + digits(rng, length - 3)  # leading zeros mark it as fake
    if rng.random() < 0.3:
        value = value.translate(BANGLA_DIGITS)
    return f"NID {value}", "NID"


def email(rng: random.Random) -> tuple[str, str]:
    return f"user{digits(rng, 4)}@example.{rng.choice(['com', 'org'])}", "EMAIL"


def keep(rng: random.Random) -> str:
    """A look-alike that must not be masked."""
    return rng.choice(
        [
            f"৳{rng.randint(100, 99999)}",
            f"TK {rng.randint(100, 99999)}",
            f"TrxID TEST{digits(rng, 6)}",
        ]
    )


def make_row(i: int, rng: random.Random) -> dict:
    language = rng.choice(list(TEMPLATES))
    maker = rng.choice([phone, nid, email])
    text, kind = maker(rng)
    value = text.removeprefix("NID ")
    other = keep(rng)
    message = rng.choice(TEMPLATES[language]).format(pii=text, keep=other)
    return {
        "id": f"R{i:04d}",
        "language": language,
        "message": message,
        "expected": [{"type": kind, "value": value}],
        "keep": [other],
    }


def main() -> None:
    rng = random.Random(SEED)
    rows = [make_row(i, rng) for i in range(1, COUNT + 1)]
    for row in rows:
        assert all(e["value"] in row["message"] for e in row["expected"]), row
        assert all(k in row["message"] for k in row["keep"]), row
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with OUTPUT.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"Wrote {len(rows)} rows to {OUTPUT}")


if __name__ == "__main__":
    main()
