"""knowledge_graph subpackage — unified knowledge graph package.

Consolidated from knowledge_graph/ (schema, DB, extraction, search) and
kg/ (contradiction detection, CRDT replication, entity dedup, graph
analytics/communities, traversal).
"""

import logging
logger = logging.getLogger(__name__)

from knowledge_graph.kg_db import (  # noqa: F401
    _upsert_edge,
    _upsert_entity,
    get_active_edges_for_entity,
    index_kg_for_memory,
    index_kg_for_memory_batch,
    invalidate_edge,
)
from knowledge_graph.kg_extract import (
    clear_extraction_cache,
    extract_entities,
    extract_relations,
)
from knowledge_graph.kg_schema import ensure_kg_schema
from knowledge_graph.kg_search import (  # noqa: F401
    _row_to_edge_dict,
    _row_to_entity_dict,
    _temporal_edge_clause,
    clear_graph_cache,
    graph_search,
    graph_search_db,
    graph_stats,
    graph_stats_db,
    index_kg_for_memory_db,
)
from knowledge_graph.graph_analytics import (  # noqa: F401
    compute_betweenness,
    compute_pagerank,
    update_betweenness,
    update_graph_analytics,
)
from knowledge_graph.graph_communities import (  # noqa: F401
    compute_communities,
    connected_components,
    louvain_communities,
    write_community_ids,
)
from knowledge_graph.contradiction_detector import (  # noqa: F401
    classify_operation,
    detect_contradictions,
    detect_contradictions_all,
    detect_contradictions_semantic,
    significant_words,
    split_segments,
    split_sentences,
)
from knowledge_graph.contradiction_resolver import (
    auto_resolve_contradiction_pair,
)
from knowledge_graph.kg_crdt import (  # noqa: F401
    EdgeOp,
    EntityOp,
    apply_edge_crdt_to_db,
    apply_entity_crdt_to_db,
    compute_edge_crdt_state,
    compute_entity_crdt_state,
    ensure_kg_crdt_schema,
    merge_edge_ops,
    merge_entity_ops,
)
from knowledge_graph.kg_dedup import (  # noqa: F401
    compute_semantic_merge_candidates,
    dedup_entities,
    merge_entities,
)
from knowledge_graph.kg_traversal import (  # noqa: F401
    find_neighbors,
    find_shortest_path,
    traverse_graph,
)

__all__ = [
    "KG_ENABLED",
    "ensure_kg_schema",
    "extract_entities",
    "extract_relations",
    "index_kg_for_memory",
    "index_kg_for_memory_batch",
    "graph_search",
    "graph_stats",
    "graph_search_db",
    "graph_stats_db",
    "index_kg_for_memory_db",
    "clear_extraction_cache",
    "clear_graph_cache",
    "invalidate_edge",
    "get_active_edges_for_entity",
    # graph_analytics
    "compute_pagerank",
    "update_graph_analytics",
    "compute_betweenness",
    "update_betweenness",
    # graph_communities
    "connected_components",
    "louvain_communities",
    "compute_communities",
    "write_community_ids",
    # contradiction_detector
    "detect_contradictions",
    "detect_contradictions_semantic",
    "detect_contradictions_all",
    "split_segments",
    "split_sentences",
    "significant_words",
    "classify_operation",
    # contradiction_resolver
    "auto_resolve_contradiction_pair",
    # kg_crdt
    "EntityOp",
    "EdgeOp",
    "merge_entity_ops",
    "merge_edge_ops",
    "apply_entity_crdt_to_db",
    "apply_edge_crdt_to_db",
    "compute_entity_crdt_state",
    "compute_edge_crdt_state",
    "ensure_kg_crdt_schema",
    # kg_dedup
    "dedup_entities",
    "compute_semantic_merge_candidates",
    "merge_entities",
    # kg_traversal
    "find_shortest_path",
    "find_neighbors",
    "traverse_graph",
]

_KG_ENABLED_CACHE: bool | None = None


def __getattr__(name: str):
    if name == "KG_ENABLED":
        global _KG_ENABLED_CACHE
        if _KG_ENABLED_CACHE is not None:
            return _KG_ENABLED_CACHE
        try:
            from infra.config import get_config

            _KG_ENABLED_CACHE = bool(getattr(get_config(), "knowledge_graph", True))
        except Exception as e:
            logger.warning("__getattr__ failed: %s", e)
            _KG_ENABLED_CACHE = True
        return _KG_ENABLED_CACHE
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _clear_kg_enabled_cache() -> None:
    global _KG_ENABLED_CACHE
    _KG_ENABLED_CACHE = None
