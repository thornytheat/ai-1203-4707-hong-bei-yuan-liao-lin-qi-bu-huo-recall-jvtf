from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from typing import Iterable, Mapping, Sequence

from bakery_ingredient_recall.bakery_demand_norm import normalize_query_text

from .dto import (
    Bm25Config,
    Bm25Document,
    Bm25Hit,
    Bm25SearchOutcome,
    EmptyPositivePolicy,
    EvalBatchMetrics,
    QueryEvalRecord,
    RecallStatus,
)

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+(?:[.%][a-z0-9]+)*%?")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokenize_bakery_text(text: str) -> list[str]:
    normalized = normalize_query_text(text)
    if not normalized:
        return []
    tokens: list[str] = []
    for ascii_token in _ASCII_TOKEN_RE.findall(normalized):
        tokens.append(ascii_token)
        if ascii_token.endswith("%") and len(ascii_token) > 1:
            tokens.append(ascii_token[:-1])
    for cjk_run in _CJK_RUN_RE.findall(normalized):
        for ch in cjk_run:
            tokens.append(ch)
        for idx in range(len(cjk_run) - 1):
            tokens.append(cjk_run[idx : idx + 2])
        if len(cjk_run) >= 3:
            for idx in range(len(cjk_run) - 2):
                tokens.append(cjk_run[idx : idx + 3])
    return tokens


class IngredientBm25Index:
    def __init__(self, documents: Sequence[Bm25Document], config: Bm25Config | None = None) -> None:
        self.config = config or Bm25Config()
        self._docs: list[Bm25Document] = list(documents)
        self._doc_term_weights: list[dict[str, float]] = []
        self._doc_lengths: list[float] = []
        self._postings: dict[str, list[tuple[int, float]]] = defaultdict(list)
        self._doc_freq: dict[str, int] = {}
        self._avg_doc_len: float = 0.0
        self._build_index()

    @property
    def document_count(self) -> int:
        return len(self._docs)

    def _extract_weighted_tf(self, doc: Bm25Document) -> tuple[dict[str, float], float]:
        boosts = self.config.field_boosts
        term_tf: dict[str, float] = defaultdict(float)

        field_pairs: tuple[tuple[str, Sequence[str]], ...] = (
            ("name", (doc.name,)),
            ("aliases", doc.aliases),
            ("category", (doc.category,)),
            ("craft_tags", doc.craft_tags),
        )
        total_len = 0.0
        for field_name, texts in field_pairs:
            weight = float(boosts.get(field_name, 1.0))
            for text in texts:
                toks = tokenize_bakery_text(text)
                if not toks:
                    continue
                counts = Counter(toks)
                total_len += len(toks) * weight
                for tok, cnt in counts.items():
                    term_tf[tok] += cnt * weight
        return dict(term_tf), total_len

    def _build_index(self) -> None:
        if not self._docs:
            self._avg_doc_len = 0.0
            return
        total_len = 0.0
        for doc_idx, doc in enumerate(self._docs):
            tf_map, doc_len = self._extract_weighted_tf(doc)
            self._doc_term_weights.append(tf_map)
            self._doc_lengths.append(doc_len)
            total_len += doc_len
            for term, weight in tf_map.items():
                self._postings[term].append((doc_idx, weight))
        self._avg_doc_len = total_len / len(self._docs) if self._docs else 0.0
        self._doc_freq = {term: len(plist) for term, plist in self._postings.items()}

    def _idf(self, term: str) -> float:
        total_docs = len(self._docs)
        df = self._doc_freq.get(term, 0)
        if total_docs == 0 or df == 0:
            return 0.0
        return math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))

    def search(self, query_text: str, *, top_k: int = 10) -> Bm25SearchOutcome:
        if top_k <= 0:
            return Bm25SearchOutcome(
                query_text=query_text,
                query_tokens=(),
                status=RecallStatus.EMPTY_CANDIDATES,
                hits=(),
                empty_reason="Requested top_k is non-positive",
            )
        if not self._docs:
            return Bm25SearchOutcome(
                query_text=query_text,
                query_tokens=(),
                status=RecallStatus.EMPTY_INDEX,
                hits=(),
                empty_reason="BM25 ingredient index contains zero documents",
            )

        q_tokens = tokenize_bakery_text(query_text)
        if not q_tokens:
            return Bm25SearchOutcome(
                query_text=query_text,
                query_tokens=(),
                status=RecallStatus.EMPTY_QUERY,
                hits=(),
                empty_reason="Query contains no indexable ingredient terms",
            )

        q_counts = Counter(q_tokens)
        k1 = self.config.k1
        b = self.config.b
        avgdl = self._avg_doc_len if self._avg_doc_len > 0.0 else 1.0

        scores: dict[int, float] = defaultdict(float)
        matched_map: dict[int, set[str]] = defaultdict(set)

        for term, q_freq in q_counts.items():
            postings = self._postings.get(term)
            if not postings:
                continue
            idf = self._idf(term)
            if idf <= 0.0:
                continue
            q_weight = 1.0 + math.log1p(q_freq - 1.0)
            for doc_idx, tf in postings:
                dl = self._doc_lengths[doc_idx]
                denom = tf + k1 * (1.0 - b + b * (dl / avgdl))
                if denom <= 0.0:
                    continue
                scores[doc_idx] += idf * ((tf * (k1 + 1.0)) / denom) * q_weight
                matched_map[doc_idx].add(term)

        if not scores:
            return Bm25SearchOutcome(
                query_text=query_text,
                query_tokens=tuple(sorted(q_counts)),
                status=RecallStatus.EMPTY_CANDIDATES,
                hits=(),
                empty_reason="No ingredient document matched any query token",
            )

        ranked_indices = sorted(
            scores.keys(),
            key=lambda idx: (-scores[idx], self._docs[idx].sku_id, self._docs[idx].batch_id),
        )[:top_k]

        hits = tuple(
            Bm25Hit(
                sku_id=self._docs[idx].sku_id,
                batch_id=self._docs[idx].batch_id,
                score=scores[idx],
                matched_terms=tuple(sorted(matched_map[idx])),
                rank=rank_pos,
            )
            for rank_pos, idx in enumerate(ranked_indices, start=1)
        )
        return Bm25SearchOutcome(
            query_text=query_text,
            query_tokens=tuple(sorted(q_counts)),
            status=RecallStatus.OK,
            hits=hits,
        )


def compute_pr_auc(scored_labels: Sequence[tuple[float, int]]) -> tuple[float, str]:
    total_positives = sum(1 for _, label in scored_labels if label > 0)
    if total_positives == 0:
        return 0.0, "NO_POSITIVE_LABELS"

    ordered = sorted(scored_labels, key=lambda pair: (-pair[0], -pair[1]))
    tp = 0
    fp = 0
    prev_recall = 0.0
    prev_precision = 1.0
    area = 0.0

    for _, label in ordered:
        if label > 0:
            tp += 1
        else:
            fp += 1
        precision = tp / (tp + fp)
        recall = tp / total_positives
        area += (recall - prev_recall) * ((precision + prev_precision) * 0.5)
        prev_recall = recall
        prev_precision = precision

    return max(0.0, min(1.0, area)), "OK"


def evaluate_retrieval_batch(
    relevant_by_query: Mapping[str, Iterable[str]],
    predicted_by_query: Mapping[str, Sequence[tuple[str, float]]],
    *,
    k: int = 10,
    empty_policy: EmptyPositivePolicy = EmptyPositivePolicy.EXCLUDE_FROM_MEAN,
) -> EvalBatchMetrics:
    query_ids = sorted(set(relevant_by_query.keys()) | set(predicted_by_query.keys()))
    records: list[QueryEvalRecord] = []
    scored_pairs: list[tuple[float, int]] = []

    empty_pos_count = 0
    empty_hit_count = 0
    micro_tp = 0
    micro_fp = 0
    micro_fn = 0

    for qid in query_ids:
        positives = set(relevant_by_query.get(qid, ()))
        preds = list(predicted_by_query.get(qid, ()))[: max(k, 0)]
        pred_ids = [sku for sku, _ in preds]

        for sku, score in preds:
            scored_pairs.append((float(score), 1 if sku in positives else 0))

        if not preds:
            empty_hit_count += 1

        if not positives:
            empty_pos_count += 1
            micro_fp += len(pred_ids)
            records.append(
                QueryEvalRecord(
                    query_id=qid,
                    positive_count=0,
                    hit_count=len(pred_ids),
                    precision_at_k=0.0,
                    recall_at_k=0.0,
                    f1_at_k=0.0,
                    ndcg_at_k=0.0,
                    status="EMPTY_POSITIVE_SET",
                )
            )
            continue

        tp = sum(1 for sku in pred_ids if sku in positives)
        fp = len(pred_ids) - tp
        fn = len(positives) - tp
        micro_tp += tp
        micro_fp += fp
        micro_fn += fn

        precision = tp / len(pred_ids) if pred_ids else 0.0
        recall = tp / len(positives)
        f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0.0 else 0.0

        dcg = 0.0
        for rank_idx, sku in enumerate(pred_ids, start=1):
            if sku in positives:
                dcg += 1.0 / math.log2(rank_idx + 1.0)
        ideal_hits = min(len(positives), max(k, 0))
        idcg = sum(1.0 / math.log2(rank_idx + 1.0) for rank_idx in range(1, ideal_hits + 1))
        ndcg = (dcg / idcg) if idcg > 0.0 else 0.0

        status = "EMPTY_HITS" if not pred_ids else "OK"
        records.append(
            QueryEvalRecord(
                query_id=qid,
                positive_count=len(positives),
                hit_count=len(pred_ids),
                precision_at_k=precision,
                recall_at_k=recall,
                f1_at_k=f1,
                ndcg_at_k=ndcg,
                status=status,
            )
        )

    all_negative = all(rec.positive_count == 0 for rec in records)
    pr_auc, pr_status = compute_pr_auc(scored_pairs)
    micro_denom = 2 * micro_tp + micro_fp + micro_fn
    micro_f1 = (2.0 * micro_tp / micro_denom) if micro_denom > 0 else 0.0

    if empty_policy == EmptyPositivePolicy.EXCLUDE_FROM_MEAN:
        active = [rec for rec in records if rec.positive_count > 0]
    else:
        active = list(records)

    if not active:
        return EvalBatchMetrics(
            evaluated_queries=len(records),
            empty_positive_queries=empty_pos_count,
            empty_hit_queries=empty_hit_count,
            all_negative_bucket=all_negative,
            metric_status="ALL_NEGATIVE_BUCKET" if all_negative else pr_status,
            macro_precision=0.0,
            macro_recall=0.0,
            macro_f1=0.0,
            micro_f1=micro_f1,
            mean_ndcg=0.0,
            pr_auc=pr_auc,
            per_query=tuple(records),
        )

    count = len(active)
    return EvalBatchMetrics(
        evaluated_queries=len(records),
        empty_positive_queries=empty_pos_count,
        empty_hit_queries=empty_hit_count,
        all_negative_bucket=all_negative,
        metric_status="OK" if empty_pos_count == 0 else "PARTIAL_EMPTY_POSITIVES",
        macro_precision=sum(rec.precision_at_k for rec in active) / count,
        macro_recall=sum(rec.recall_at_k for rec in active) / count,
        macro_f1=sum(rec.f1_at_k for rec in active) / count,
        micro_f1=micro_f1,
        mean_ndcg=sum(rec.ndcg_at_k for rec in active) / count,
        pr_auc=pr_auc,
        per_query=tuple(records),
    )
