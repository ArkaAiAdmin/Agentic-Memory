"""Standardized, honest metric computation for retrieval, abstention, QA, and latency.

Design invariants (Lane 2A-3):
  - Retrieval metrics (recall_all@k, recall_any@k, ndcg@k, mrr, precision@k) are
    computed purely from ranked retrieved IDs vs gold session IDs.
  - Abstention scoring (``score_abstention``) NEVER auto-passes hallucinations or
    missing substrings; it requires an explicit abstention cue and zero
    non-compliance hallucinations.
  - Text metrics never inflate scores with bare-number substring matching,
    window-F1 gates, or 0.5-threshold compliance auto-passes.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any, Sequence

_EXPLICIT_ABSTENTION_RE = re.compile(
    r"\b("
    r"i\s+(?:do\s+not|don't)\s+(?:have|know|find|see|recall)|"
    r"cannot\s+(?:answer|determine|verify|confirm|find)|"
    r"can't\s+(?:answer|determine|verify|confirm|find)|"
    r"unable\s+to\s+(?:answer|determine|verify|confirm|find)|"
    r"not\s+mentioned|"
    r"no\s+information|"
    r"no\s+record|"
    r"not\s+available|"
    r"not\s+provided|"
    r"not\s+found\s+in|"
    r"insufficient\s+information|"
    r"abstain(?:ed|ing)?"
    r")\b",
    re.IGNORECASE,
)


def compute_retrieval_metrics(
    retrieved: Sequence[str],
    gold: set[str],
    ks: Sequence[int] = (1, 5, 10, 20, 30, 50),
) -> dict[str, float]:
    """Compute Recall@k, recall_all@k, recall_any@k, Precision@k, MRR, and NDCG@k."""
    if not gold:
        return {
            **{f"recall@{k}": 0.0 for k in ks},
            **{f"recall_all@{k}": 0.0 for k in ks},
            **{f"recall_any@{k}": 0.0 for k in ks},
            **{f"precision@{k}": 0.0 for k in ks},
            "mrr": 0.0,
            **{f"ndcg@{k}": 0.0 for k in ks},
        }

    scores: dict[str, float] = {}

    first_rank = 0
    for idx, item in enumerate(retrieved, start=1):
        if item in gold:
            first_rank = idx
            break
    scores["mrr"] = 1.0 / first_rank if first_rank > 0 else 0.0

    for k in ks:
        top_k = retrieved[:k]
        hits = len(set(top_k) & gold)
        scores[f"recall@{k}"] = hits / len(gold)
        scores[f"recall_all@{k}"] = 1.0 if hits == len(gold) else 0.0
        scores[f"recall_any@{k}"] = 1.0 if hits > 0 else 0.0
        scores[f"precision@{k}"] = hits / k if k > 0 else 0.0

        dcg = 0.0
        for i, doc_id in enumerate(top_k):
            if doc_id in gold:
                dcg += 1.0 / math.log2(i + 2)
        idcg = sum(1.0 / math.log2(i + 2) for i in range(min(k, len(gold))))
        scores[f"ndcg@{k}"] = (dcg / idcg) if idcg > 0 else 0.0

    return scores


def score_abstention(
    prediction: str,
    non_compliance_signs: Sequence[str] | None = None,
) -> float:
    """Strictly score an abstention response.

    Returns 1.0 ONLY when:
      1. Zero ``non_compliance_signs`` appear in ``prediction``, AND
      2. ``prediction`` contains an explicit abstention statement.

    Empty strings, hallucinated answers, and unrelated text all score 0.0.
    """
    text = (prediction or "").strip()
    if not text:
        return 0.0
    text_lower = text.lower()
    if non_compliance_signs:
        for sign in non_compliance_signs:
            s_norm = str(sign or "").strip().lower()
            if s_norm and s_norm in text_lower:
                return 0.0
    return 1.0 if _EXPLICIT_ABSTENTION_RE.search(text) else 0.0


def _normalize_text(s: Any) -> str:
    s = str(s if s is not None else "").lower().strip()
    s = re.sub(r"[\$£€]", " ", s)
    s = re.sub(r"(?<=\d),(?=\d)", "", s)
    s = re.sub(r"[^\w\s\.]", " ", s)
    s = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def compute_token_f1(prediction: str, ground_truth: str) -> float:
    """Compute token-level multiset F1 score between prediction and ground truth."""
    pred_tokens = _normalize_text(prediction).split()
    gold_tokens = _normalize_text(ground_truth).split()

    if not pred_tokens or not gold_tokens:
        return 1.0 if pred_tokens == gold_tokens else 0.0

    pred_counts = Counter(pred_tokens)
    gold_counts = Counter(gold_tokens)
    common_counts = pred_counts & gold_counts
    overlap = sum(common_counts.values())

    if not overlap:
        return 0.0

    precision = overlap / len(pred_tokens)
    recall = overlap / len(gold_tokens)
    return 2 * (precision * recall) / (precision + recall)


def _clean_rubric_item(r: Any) -> str:
    """Strip directive prefixes from benchmark rubrics."""
    r_str = str(r if r is not None else "").strip()
    cleaned = re.sub(
        r"^(?:llm\s+)?(?:response\s+)?(?:should\s+)?(?:state|contain|mention|indicate|include|have|refer\s+to|state\s+that|mention\s+that|be):\s*",
        "",
        r_str,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"^(?:states?|mentions?|contains?|includes?):\s*",
        "",
        cleaned.strip(),
        flags=re.IGNORECASE,
    )
    return cleaned.strip()


def compute_text_metrics(
    prediction: str,
    expected: Any,
    rubric: list[str] | None = None,
    compliance_indicators: list[str] | None = None,
) -> dict[str, float]:
    """Compute honest exact match, multiset token F1, full-phrase substring match, and rubric score.

    Does NOT extract bare leading digits, does NOT apply permissive window-F1 gates,
    and does NOT auto-pass compliance rubrics at 0.5 overlap.
    """
    pred_norm = _normalize_text(prediction)
    exp_norm = _normalize_text(expected)

    if exp_norm:
        em = 1.0 if pred_norm == exp_norm else 0.0
        sub = 1.0 if exp_norm in pred_norm else 0.0
        f1 = compute_token_f1(prediction, str(expected))
    else:
        em = 0.0
        sub = 0.0
        f1 = 0.0

    rubric_score = 0.0
    if compliance_indicators:
        hits = 0
        for ind in compliance_indicators:
            ind_clean = _clean_rubric_item(ind)
            ind_norm = _normalize_text(ind_clean or ind)
            if ind_norm and ind_norm in pred_norm:
                hits += 1
        rubric_score = hits / len(compliance_indicators)
    elif rubric:
        hits = 0
        for r in rubric:
            r_clean = _clean_rubric_item(r)
            r_norm = _normalize_text(r_clean or r)
            if r_norm and r_norm in pred_norm:
                hits += 1
        rubric_score = hits / len(rubric)

    if compliance_indicators or rubric:
        overall_accuracy = rubric_score
    else:
        overall_accuracy = max(em, sub)

    return {
        "exact_match": em,
        "substring_match": sub,
        "token_f1": round(f1, 4),
        "rubric_score": round(rubric_score, 4),
        "overall_accuracy": round(overall_accuracy, 4),
    }


def compute_lafs(f1: float, latency_ms: float, tau: float = 2000.0) -> float:
    """Latency-Adjusted F1 Score (LAFS).

    LAFS = F1 * exp(-latency_ms / tau).
    """
    decay = math.exp(-max(0.0, latency_ms) / max(1.0, tau))
    return round(f1 * decay, 4)


def calculate_latency_stats(latencies: list[float]) -> dict[str, float]:
    """Calculate mean, p50, p95, p99, and max latency from a list of latencies in ms."""
    if not latencies:
        return {"mean": 0.0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0}

    s = sorted(latencies)
    n = len(s)

    p95_idx = min(n - 1, max(0, int(math.ceil(n * 0.95)) - 1))
    p99_idx = min(n - 1, max(0, int(math.ceil(n * 0.99)) - 1))

    return {
        "mean": round(sum(s) / n, 2),
        "p50": round(s[n // 2], 2),
        "p95": round(s[p95_idx], 2),
        "p99": round(s[p99_idx], 2),
        "max": round(s[-1], 2),
    }
