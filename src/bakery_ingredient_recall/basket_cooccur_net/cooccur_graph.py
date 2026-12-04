from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict, deque
from typing import Mapping, Sequence

from bakery_ingredient_recall.bakery_demand_norm import normalize_query_text

from .dto import (
    CacheTelemetry,
    CooccurConfig,
    CooccurGraphCycleError,
    CooccurHit,
    CooccurOutcome,
    StaleCacheRejectedError,
)

CODE_VERSION = "cooccur-net-1.0.0"


def _sha256_json(payload: object) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_cache_key(
    config: CooccurConfig,
    upstream_digest: str,
    *,
    code_version: str = CODE_VERSION,
) -> tuple[str, str]:
    config_hash = _sha256_json(config.to_dict())
    composite = _sha256_json(
        {
            "code_version": code_version,
            "config_hash": config_hash,
            "upstream_digest": upstream_digest,
        }
    )
    return composite, config_hash


def validate_derivation_dag(edges: Sequence[tuple[str, str]]) -> tuple[str, ...]:
    adjacency: dict[str, list[str]] = defaultdict(list)
    in_degree: dict[str, int] = defaultdict(int)
    nodes: set[str] = set()

    for src, dst in edges:
        s_node = src.strip()
        d_node = dst.strip()
        if not s_node or not d_node:
            continue
        nodes.add(s_node)
        nodes.add(d_node)
        if s_node == d_node:
            raise CooccurGraphCycleError((s_node, d_node))
        adjacency[s_node].append(d_node)
        in_degree[d_node] += 1
        in_degree.setdefault(s_node, 0)

    queue: deque[str] = deque(sorted(node for node in nodes if in_degree[node] == 0))
    topo_order: list[str] = []
    while queue:
        current = queue.popleft()
        topo_order.append(current)
        for nxt in sorted(adjacency.get(current, ())):
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    if len(topo_order) == len(nodes):
        return tuple(topo_order)

    # Reconstruct an explicit cycle path for actionable diagnostics
    visited: dict[str, int] = {}
    stack: list[str] = []

    def dfs(node: str) -> tuple[str, ...] | None:
        visited[node] = 1
        stack.append(node)
        for nxt in sorted(adjacency.get(node, ())):
            state = visited.get(nxt, 0)
            if state == 1:
                start_idx = stack.index(nxt)
                return tuple(stack[start_idx:] + [nxt])
            if state == 0:
                found = dfs(nxt)
                if found is not None:
                    return found
        stack.pop()
        visited[node] = 2
        return None

    for candidate in sorted(nodes):
        if visited.get(candidate, 0) == 0:
            cycle = dfs(candidate)
            if cycle is not None:
                raise CooccurGraphCycleError(cycle)

    raise CooccurGraphCycleError(tuple(sorted(nodes)))


class BasketCooccurEngine:
    def __init__(
        self,
        baskets: Sequence[Sequence[str]],
        derivation_edges: Sequence[tuple[str, str]] = (),
        *,
        config: CooccurConfig | None = None,
        code_version: str = CODE_VERSION,
    ) -> None:
        self._code_version = code_version
        self._config = config or CooccurConfig()
        self._baskets: tuple[tuple[str, ...], ...] = ()
        self._derivation_edges: tuple[tuple[str, str], ...] = ()
        self._topo_order: tuple[str, ...] = ()
        self._upstream_digest = ""
        self._config_hash = ""
        self._active_cache_key = ""

        self._build_count = 0
        self._cache_hits = 0
        self._invalidations = 0
        self._stale_rejections = 0

        self._graph_cache: dict[str, dict[str, dict[str, tuple[float, int]]]] = {}
        self._query_cache: dict[str, dict[tuple[str, ...], tuple[CooccurHit, ...]]] = {}
        self.update_upstream(baskets, derivation_edges)

    @property
    def active_cache_key(self) -> str:
        return self._active_cache_key

    @property
    def topological_order(self) -> tuple[str, ...]:
        return self._topo_order

    def telemetry(self) -> CacheTelemetry:
        return CacheTelemetry(
            active_cache_key=self._active_cache_key,
            code_version=self._code_version,
            config_hash=self._config_hash,
            upstream_digest=self._upstream_digest,
            build_count=self._build_count,
            cache_hits=self._cache_hits,
            invalidations=self._invalidations,
            stale_rejections=self._stale_rejections,
        )

    def _refresh_active_key(self) -> None:
        new_key, new_cfg_hash = compute_cache_key(
            self._config,
            self._upstream_digest,
            code_version=self._code_version,
        )
        if self._active_cache_key and new_key != self._active_cache_key:
            self._invalidations += 1
            self._graph_cache.clear()
            self._query_cache.clear()
        self._config_hash = new_cfg_hash
        self._active_cache_key = new_key

    def update_config(self, new_config: CooccurConfig) -> CacheTelemetry:
        self._config = new_config
        self._refresh_active_key()
        return self.telemetry()

    def update_upstream(
        self,
        baskets: Sequence[Sequence[str]],
        derivation_edges: Sequence[tuple[str, str]] = (),
    ) -> CacheTelemetry:
        normalized_baskets = tuple(
            tuple(sorted({item.strip() for item in basket if item.strip()}))
            for basket in baskets
            if basket
        )
        normalized_edges = tuple(
            sorted((src.strip(), dst.strip()) for src, dst in derivation_edges if src.strip() and dst.strip())
        )
        self._topo_order = validate_derivation_dag(normalized_edges)
        self._baskets = normalized_baskets
        self._derivation_edges = normalized_edges
        self._upstream_digest = _sha256_json(
            {
                "baskets": [list(b) for b in normalized_baskets],
                "derivation_edges": [list(e) for e in normalized_edges],
            }
        )
        self._refresh_active_key()
        return self.telemetry()

    def _ensure_graph_built(self) -> tuple[dict[str, dict[str, tuple[float, int]]], bool]:
        key = self._active_cache_key
        cached = self._graph_cache.get(key)
        if cached is not None:
            return cached, True

        total_baskets = len(self._baskets)
        item_counts: Counter[str] = Counter()
        pair_counts: Counter[tuple[str, str]] = Counter()
        for basket in self._baskets:
            for item in basket:
                item_counts[item] += 1
            for idx_i in range(len(basket)):
                for idx_j in range(idx_i + 1, len(basket)):
                    left, right = basket[idx_i], basket[idx_j]
                    pair_counts[(left, right)] += 1
                    pair_counts[(right, left)] += 1

        adjacency: dict[str, dict[str, tuple[float, int]]] = defaultdict(dict)
        if total_baskets > 0:
            for (src, dst), support in pair_counts.items():
                if support < self._config.min_support:
                    continue
                p_xy = support / total_baskets
                p_x = item_counts[src] / total_baskets
                p_y = item_counts[dst] / total_baskets
                pmi = math.log2(p_xy / (p_x * p_y)) if (p_x > 0 and p_y > 0) else 0.0
                union = item_counts[src] + item_counts[dst] - support
                jaccard = support / union if union > 0 else 0.0
                weight = max(0.0, pmi) + jaccard
                if weight >= self._config.pmi_floor:
                    adjacency[src][dst] = (weight, support)

        for src, dst in self._derivation_edges:
            prev_w, prev_s = adjacency[src].get(dst, (0.0, 0))
            adjacency[src][dst] = (prev_w + 0.35, max(prev_s, 1))

        built = {node: dict(neighbors) for node, neighbors in adjacency.items()}
        self._graph_cache[key] = built
        self._query_cache[key] = {}
        self._build_count += 1
        return built, False

    def verify_cached_artifact(self, artifact: Mapping[str, object]) -> bool:
        provided = str(artifact.get("cache_key", ""))
        if provided != self._active_cache_key:
            self._stale_rejections += 1
            raise StaleCacheRejectedError(self._active_cache_key, provided)
        return True

    def export_cache_envelope(self) -> dict[str, object]:
        graph, _ = self._ensure_graph_built()
        return {
            "cache_key": self._active_cache_key,
            "code_version": self._code_version,
            "config_hash": self._config_hash,
            "upstream_digest": self._upstream_digest,
            "edge_count": sum(len(neighbors) for neighbors in graph.values()),
        }

    def recall_companions(
        self,
        seed_skus: Sequence[str],
        *,
        top_k: int = 10,
        include_seeds: bool = False,
    ) -> CooccurOutcome:
        cleaned_seeds = tuple(sorted({s.strip() for s in seed_skus if normalize_query_text(s)}))
        if not cleaned_seeds or top_k <= 0:
            return CooccurOutcome(
                seed_skus=cleaned_seeds,
                cache_key=self._active_cache_key,
                served_from_cache=False,
                hits=(),
                status="EMPTY_SEEDS",
            )

        graph, _ = self._ensure_graph_built()
        q_cache = self._query_cache.setdefault(self._active_cache_key, {})
        cache_sig = cleaned_seeds + (f"inc={int(include_seeds)}", f"k={top_k}")
        if cache_sig in q_cache:
            self._cache_hits += 1
            return CooccurOutcome(
                seed_skus=cleaned_seeds,
                cache_key=self._active_cache_key,
                served_from_cache=True,
                hits=q_cache[cache_sig],
                status="OK" if q_cache[cache_sig] else "EMPTY_CANDIDATES",
            )

        scores: dict[str, float] = defaultdict(float)
        best_support: dict[str, int] = defaultdict(int)
        best_hop: dict[str, int] = {}
        best_path: dict[str, tuple[str, ...]] = {}
        seed_set = set(cleaned_seeds)

        for seed in cleaned_seeds:
            if include_seeds:
                scores[seed] += 1.0
                best_support[seed] = max(best_support[seed], 1)
                best_hop.setdefault(seed, 0)
                best_path.setdefault(seed, (seed,))

            frontier: list[tuple[str, float, int, tuple[str, ...]]] = [(seed, 1.0, 0, (seed,))]
            for hop in range(1, self._config.max_hops + 1):
                next_frontier: list[tuple[str, float, int, tuple[str, ...]]] = []
                decay = self._config.hop_decay ** (hop - 1)
                for cur_node, cur_scale, _, path in frontier:
                    for neighbor, (edge_w, sup) in graph.get(cur_node, {}).items():
                        if neighbor in path:
                            continue
                        if not include_seeds and neighbor in seed_set:
                            continue
                        contrib = cur_scale * edge_w * decay
                        scores[neighbor] += contrib
                        if sup > best_support[neighbor]:
                            best_support[neighbor] = sup
                        if neighbor not in best_hop or hop < best_hop[neighbor]:
                            best_hop[neighbor] = hop
                            best_path[neighbor] = path + (neighbor,)
                        if hop < self._config.max_hops:
                            next_frontier.append((neighbor, contrib, hop, path + (neighbor,)))
                frontier = next_frontier

        ranked = sorted(scores.keys(), key=lambda sku: (-scores[sku], sku))[:top_k]
        hits = tuple(
            CooccurHit(
                sku_id=sku,
                score=scores[sku],
                support=best_support[sku],
                hops=best_hop.get(sku, 1),
                via_path=best_path.get(sku, (sku,)),
                rank=rank_pos,
            )
            for rank_pos, sku in enumerate(ranked, start=1)
        )
        q_cache[cache_sig] = hits
        return CooccurOutcome(
            seed_skus=cleaned_seeds,
            cache_key=self._active_cache_key,
            served_from_cache=False,
            hits=hits,
            status="OK" if hits else "EMPTY_CANDIDATES",
        )
