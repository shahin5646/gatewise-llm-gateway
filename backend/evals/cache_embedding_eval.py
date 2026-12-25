"""Compare embed_text_local vs. local ONNX multilingual-e5-small on EN/BN/Banglish.

No live LLM calls are made. Keeps ``build_guard_signature`` active for both
embedders so number, date, and negation mismatches are always blocked.
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = BACKEND_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from app.cache.store import build_guard_signature, embed_text_local  # noqa: E402

MODEL_REPO = "Xenova/multilingual-e5-small"
MODEL_REVISION = "761b726dd34fb83930e26aab4e9ac3899aa1fa78"
MODEL_FILE = "onnx/model_quantized.onnx"
TOKENIZER_FILE = "tokenizer.json"
THRESHOLDS = (0.85, 0.88, 0.90, 0.92, 0.95)


@dataclass(frozen=True)
class CachePair:
    """A paraphrase (should_match=True) or near-miss (should_match=False) pair."""

    pair_id: str
    lang: Literal["en", "bn", "banglish"]
    should_match: bool
    query_a: str
    query_b: str


CACHE_PAIRS: list[CachePair] = [
    # English paraphrases (6)
    CachePair(
        "en-para-1",
        "en",
        True,
        "What is the send money fee?",
        "How much does it cost to send money?",
    ),
    CachePair(
        "en-para-2",
        "en",
        True,
        "How do I reset my PIN?",
        "I forgot my PIN, how can I set a new one?",
    ),
    CachePair(
        "en-para-3",
        "en",
        True,
        "What is the daily cash-out limit?",
        "How much money can I cash out in a day?",
    ),
    CachePair(
        "en-para-4",
        "en",
        True,
        "How do I add money from a bank card?",
        "Can you tell me the steps to top up using a debit card?",
    ),
    CachePair(
        "en-para-5",
        "en",
        True,
        "What is the Kolpona Pay customer helpline?",
        "Which phone number do I call for Kolpona Pay support?",
    ),
    CachePair(
        "en-para-6",
        "en",
        True,
        "Why is my payment still pending?",
        "My transfer hasn't completed yet, why is it pending?",
    ),
    # English near-misses (6)
    CachePair(
        "en-miss-1",
        "en",
        False,
        "What is the send money fee?",
        "What is the cash-out fee?",
    ),
    CachePair(
        "en-miss-2",
        "en",
        False,
        "Can I send 5000 BDT in one day?",
        "Can I send 25000 BDT in one day?",
    ),
    CachePair(
        "en-miss-3",
        "en",
        False,
        "How do I reset my PIN?",
        "How do I change my registered phone number?",
    ),
    CachePair(
        "en-miss-4",
        "en",
        False,
        "Can I cash out without an agent?",
        "Can I cash out with an agent?",
    ),
    CachePair(
        "en-miss-5",
        "en",
        False,
        "What is the daily cash-out limit?",
        "What is the monthly cash-out limit?",
    ),
    CachePair(
        "en-miss-6",
        "en",
        False,
        "What is the fee for adding money from a bank card?",
        "What is the minimum amount for adding money from a bank card?",
    ),
    # Bangla paraphrases (6)
    CachePair(
        "bn-para-1",
        "bn",
        True,
        "সেন্ড মানি চার্জ কত?",
        "টাকা পাঠাতে কত ফি লাগে?",
    ),
    CachePair(
        "bn-para-2",
        "bn",
        True,
        "পিন ভুলে গেছি, কীভাবে রিসেট করব?",
        "নতুন পিন সেট করার উপায় কী?",
    ),
    CachePair(
        "bn-para-3",
        "bn",
        True,
        "দৈনিক ক্যাশ আউট সীমা কত?",
        "এক দিনে সর্বোচ্চ কত টাকা ক্যাশ আউট করা যায়?",
    ),
    CachePair(
        "bn-para-4",
        "bn",
        True,
        "ব্যাংক কার্ড থেকে টাকা যোগ করব কীভাবে?",
        "ডেবিট কার্ড দিয়ে ওয়ালেটে টাকা আনার নিয়ম কী?",
    ),
    CachePair(
        "bn-para-5",
        "bn",
        True,
        "কল্পনা পে-এর হেল্পলাইন নম্বর কত?",
        "সাপোর্টের জন্য কোন নম্বরে কল করব?",
    ),
    CachePair(
        "bn-para-6",
        "bn",
        True,
        "আমার পেমেন্ট এখনো পেন্ডিং কেন?",
        "টাকা পাঠিয়েছি কিন্তু এখনো যায়নি কেন?",
    ),
    # Bangla near-misses (6)
    CachePair(
        "bn-miss-1",
        "bn",
        False,
        "সেন্ড মানি চার্জ কত?",
        "ক্যাশ আউট চার্জ কত?",
    ),
    CachePair(
        "bn-miss-2",
        "bn",
        False,
        "এক দিনে ৫০০০ টাকা পাঠানো যাবে?",
        "এক দিনে ২৫০০০ টাকা পাঠানো যাবে?",
    ),
    CachePair(
        "bn-miss-3",
        "bn",
        False,
        "পিন রিসেট করব কীভাবে?",
        "অ্যাকাউন্টের মোবাইল নম্বর বদলাব কীভাবে?",
    ),
    CachePair(
        "bn-miss-4",
        "bn",
        False,
        "এজেন্ট ছাড়া ক্যাশ আউট করা যায়?",
        "এজেন্ট থেকে ক্যাশ আউট করা যায়?",
    ),
    CachePair(
        "bn-miss-5",
        "bn",
        False,
        "দৈনিক ক্যাশ আউট সীমা কত?",
        "মাসিক ক্যাশ আউট সীমা কত?",
    ),
    CachePair(
        "bn-miss-6",
        "bn",
        False,
        "ব্যাংক কার্ড থেকে টাকা যোগ করার চার্জ কত?",
        "ব্যাংক কার্ড থেকে সর্বনিম্ন কত টাকা যোগ করা যায়?",
    ),
    # Banglish paraphrases (6)
    CachePair(
        "banglish-para-1",
        "banglish",
        True,
        "send money charge koto?",
        "taka pathate koto fee lage?",
    ),
    CachePair(
        "banglish-para-2",
        "banglish",
        True,
        "PIN vule gesi, reset korbo kivabe?",
        "notun PIN set korar niom ta ki?",
    ),
    CachePair(
        "banglish-para-3",
        "banglish",
        True,
        "daily cash out limit koto?",
        "ek dine maximum koto taka cash out kora jay?",
    ),
    CachePair(
        "banglish-para-4",
        "banglish",
        True,
        "bank card theke add money korbo kivabe?",
        "debit card diye wallet e taka anar steps ki?",
    ),
    CachePair(
        "banglish-para-5",
        "banglish",
        True,
        "Kolpona Pay helpline number koto?",
        "support er jonno kon number e call dibo?",
    ),
    CachePair(
        "banglish-para-6",
        "banglish",
        True,
        "amar payment ekhono pending keno?",
        "taka pathaisi kintu pouchay nai keno?",
    ),
    # Banglish near-misses (6)
    CachePair(
        "banglish-miss-1",
        "banglish",
        False,
        "send money charge koto?",
        "cash out charge koto?",
    ),
    CachePair(
        "banglish-miss-2",
        "banglish",
        False,
        "ek dine 5000 taka pathano jabe?",
        "ek dine 25000 taka pathano jabe?",
    ),
    CachePair(
        "banglish-miss-3",
        "banglish",
        False,
        "PIN reset korbo kivabe?",
        "registered phone number change korbo kivabe?",
    ),
    CachePair(
        "banglish-miss-4",
        "banglish",
        False,
        "agent chara cash out kora jay?",
        "agent theke cash out kora jay?",
    ),
    CachePair(
        "banglish-miss-5",
        "banglish",
        False,
        "daily cash out limit koto?",
        "monthly cash out limit koto?",
    ),
    CachePair(
        "banglish-miss-6",
        "banglish",
        False,
        "bank card theke add money fee koto?",
        "bank card theke minimum koto taka add kora jay?",
    ),
]


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def _load_onnx_embedder() -> Any:
    import numpy as np
    import onnxruntime as ort
    from huggingface_hub import hf_hub_download
    from tokenizers import Tokenizer

    tok_path = hf_hub_download(
        repo_id=MODEL_REPO, filename=TOKENIZER_FILE, revision=MODEL_REVISION
    )
    model_path = hf_hub_download(
        repo_id=MODEL_REPO, filename=MODEL_FILE, revision=MODEL_REVISION
    )
    tokenizer = Tokenizer.from_file(tok_path).compile()
    session = ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])
    input_names = {inp.name for inp in session.get_inputs()}

    def embed(text: str) -> list[float]:
        enc = tokenizer.encode(f"query: {text}")
        input_ids = np.array([enc.ids[:128]], dtype=np.int64)
        attention_mask = np.array([enc.attention_mask[:128]], dtype=np.int64)
        feeds: dict[str, Any] = {
            "input_ids": input_ids,
            "attention_mask": attention_mask,
        }
        if "token_type_ids" in input_names:
            feeds["token_type_ids"] = np.zeros_like(input_ids)
        outputs = session.run(None, feeds)
        token_embeddings = outputs[0]  # [1, seq, dim]
        mask = np.expand_dims(attention_mask, axis=-1).astype(np.float32)
        pooled = (token_embeddings * mask).sum(axis=1) / np.clip(
            mask.sum(axis=1), 1e-9, None
        )
        norm = np.linalg.norm(pooled, axis=1, keepdims=True)
        unit = pooled / np.clip(norm, 1e-9, None)
        return [float(x) for x in unit[0]]

    # Warm up once so model initialization isn't counted in query latency.
    embed("warmup")
    return embed


def _score_embedder(
    name: str, embed_fn: Any, pairs: list[CachePair]
) -> dict[str, object]:
    latencies_ms: list[float] = []
    pair_scores: list[tuple[CachePair, float, bool]] = []

    for pair in pairs:
        t0 = time.perf_counter()
        va = embed_fn(pair.query_a)
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)

        t1 = time.perf_counter()
        vb = embed_fn(pair.query_b)
        latencies_ms.append((time.perf_counter() - t1) * 1000.0)

        guards_match = build_guard_signature(pair.query_a) == build_guard_signature(
            pair.query_b
        )
        sim = _cosine(va, vb)
        pair_scores.append((pair, sim, guards_match))

    by_threshold: dict[str, dict[str, object]] = {}
    for thr in THRESHOLDS:
        para_hits = 0
        wrong_hits = 0
        wrong_ids: list[str] = []
        per_lang: dict[str, dict[str, int]] = {}
        for pair, sim, guards_match in pair_scores:
            bucket = per_lang.setdefault(
                pair.lang, {"para_hits": 0, "para_total": 0, "wrong_hits": 0}
            )
            hit = guards_match and sim >= thr
            if pair.should_match:
                bucket["para_total"] += 1
                if hit:
                    para_hits += 1
                    bucket["para_hits"] += 1
            elif hit:
                wrong_hits += 1
                bucket["wrong_hits"] += 1
                wrong_ids.append(f"{pair.pair_id}({sim:.3f})")

        by_threshold[f"{thr:.2f}"] = {
            "paraphrase_hits": para_hits,
            "paraphrase_total": sum(1 for p in pairs if p.should_match),
            "wrong_hits": wrong_hits,
            "wrong_total": sum(1 for p in pairs if not p.should_match),
            "wrong_ids": wrong_ids,
            "per_lang": per_lang,
        }

    return {
        "embedder": name,
        "p50_ms": _percentile(latencies_ms, 50),
        "p95_ms": _percentile(latencies_ms, 95),
        "by_threshold": by_threshold,
    }


def main() -> None:
    hash_res = _score_embedder("embed_text_local", embed_text_local, CACHE_PAIRS)
    onnx_embed = _load_onnx_embedder()
    onnx_res = _score_embedder(
        f"{MODEL_REPO}@{MODEL_REVISION[:7]}", onnx_embed, CACHE_PAIRS
    )
    added_p95 = round(float(onnx_res["p95_ms"]) - float(hash_res["p95_ms"]), 3)
    print(
        json.dumps(
            {
                "added_p95_ms": added_p95,
                "hash": hash_res,
                "onnx": onnx_res,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
