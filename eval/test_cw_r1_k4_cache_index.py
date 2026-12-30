"""Regression tests for CW-R1-K4: _cache_note_index leak & tenant-scoped invalidation."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

import pytest

import infra.cache as cache_mod
from eval._fixtures import bootstrap_temp_db_clean


def _make_key(
    tenant: str | None,
    category: str | None = None,
    query: str = "q",
    db: str = "/tmp/test.db",
) -> str:
    tid_part = f":tid={tenant}:ns=:aid=" if tenant is not None else ""
    cat_part = f":cat={category}:proj=None" if category is not None else ":cat=None:proj=None"
    return (
        f"{db}:{query}:5:True:True:0.1:False:True:False:False:False:deadbeef"
        f":mode=general{cat_part}:hybrid=0:light=0:sw=1:dr=0:sf=0:if=0:fl=5"
        f":as_of=None:bs=:es=:ft=:ms=:swm=0:uh=1:hs=0{tid_part}"
    )


def _all_indexed_keys() -> set[str]:
    out: set[str] = set()
    for keys in cache_mod._cache_note_index.values():
        out.update(keys)
    return out


@pytest.fixture(autouse=True)
def _reset_cache():
    cache_mod._search_cache.clear()
    yield
    cache_mod._search_cache.clear()


def test_lru_eviction_cleans_note_index_and_reverse_map():
    max_size = 50
    for i in range(max_size):
        k = _make_key("tenant_a", "lessons", query=f"q{i}")
        cache_mod.cache_put(k, {"results": [{"id": f"n{i}"}]}, max_size=max_size)
        cache_mod.register_cache_note_ids(k, [f"n{i}"])

    # Positive precondition before eviction
    assert len(cache_mod._search_cache) == max_size
    assert len(cache_mod._cache_key_notes) == max_size
    assert len(cache_mod._cache_note_index) == max_size

    # Insert 450 more entries to force 450 LRU evictions
    for i in range(max_size, 500):
        k = _make_key("tenant_a", "lessons", query=f"q{i}")
        cache_mod.cache_put(k, {"results": [{"id": f"n{i}"}]}, max_size=max_size)
        cache_mod.register_cache_note_ids(k, [f"n{i}"])

    assert len(cache_mod._search_cache) == max_size
    assert len(cache_mod._cache_key_notes) == max_size
    assert len(cache_mod._cache_note_index) == max_size
    assert _all_indexed_keys().issubset(set(cache_mod._search_cache.keys()))
    for evicted_i in range(450):
        assert f"n{evicted_i}" not in cache_mod._cache_note_index
    for kept_i in range(450, 500):
        assert f"n{kept_i}" in cache_mod._cache_note_index


def test_lru_eviction_with_shared_note_id_keeps_live_key():
    k1 = _make_key("tenant_a", "lessons", query="first")
    k2 = _make_key("tenant_a", "lessons", query="second")
    k3 = _make_key("tenant_a", "lessons", query="third")

    cache_mod.cache_put(k1, {"results": [{"id": "shared"}]}, max_size=2)
    cache_mod.register_cache_note_ids(k1, ["shared", "only_k1"])
    cache_mod.cache_put(k2, {"results": [{"id": "shared"}]}, max_size=2)
    cache_mod.register_cache_note_ids(k2, ["shared"])

    assert cache_mod._cache_note_index["shared"] == {k1, k2}
    assert "only_k1" in cache_mod._cache_note_index

    # Evicts k1 only
    cache_mod.cache_put(k3, {"results": [{"id": "only_k3"}]}, max_size=2)
    cache_mod.register_cache_note_ids(k3, ["only_k3"])

    assert k1 not in cache_mod._cache_key_notes
    assert "only_k1" not in cache_mod._cache_note_index
    assert cache_mod._cache_note_index["shared"] == {k2}
    assert cache_mod._cache_note_index["only_k3"] == {k3}


def test_direct_search_cache_clear_empties_both_indexes():
    for i in range(200):
        k = _make_key("tenant_a", "lessons", query=f"q{i}")
        cache_mod.cache_put(k, {"results": [{"id": f"n{i}"}]}, max_size=200)
        cache_mod.register_cache_note_ids(k, [f"n{i}"])

    assert len(cache_mod._search_cache) == 200
    assert len(cache_mod._cache_note_index) == 200
    assert len(cache_mod._cache_key_notes) == 200

    cache_mod._search_cache.clear()

    assert len(cache_mod._search_cache) == 0
    assert len(cache_mod._cache_note_index) == 0
    assert len(cache_mod._cache_key_notes) == 0


def test_unknown_note_with_missing_tenant_clears_200_entries_zero_orphans():
    for i in range(200):
        k = _make_key(f"t{i % 3}", "lessons", query=f"q{i}")
        cache_mod.cache_put(k, {"results": [{"id": f"n{i}"}]}, max_size=200)
        cache_mod.register_cache_note_ids(k, [f"n{i}"])

    assert len(cache_mod._search_cache) == 200
    assert len(cache_mod._cache_note_index) == 200

    evicted = cache_mod.invalidate_cache_for_note("brand_new_note")
    assert evicted == 200
    assert len(cache_mod._search_cache) == 0
    assert len(cache_mod._cache_note_index) == 0
    assert len(cache_mod._cache_key_notes) == 0


def test_pop_and_del_clean_both_indexes():
    k1 = _make_key("tenant_a", "lessons", query="p1")
    k2 = _make_key("tenant_a", "lessons", query="p2")
    cache_mod.cache_put(k1, {"v": 1}, max_size=10)
    cache_mod.register_cache_note_ids(k1, ["np1"])
    cache_mod.cache_put(k2, {"v": 2}, max_size=10)
    cache_mod.register_cache_note_ids(k2, ["np2"])

    assert cache_mod._search_cache.pop(k1) is not None
    assert "np1" not in cache_mod._cache_note_index
    assert k1 not in cache_mod._cache_key_notes

    del cache_mod._search_cache[k2]
    assert "np2" not in cache_mod._cache_note_index
    assert k2 not in cache_mod._cache_key_notes


def test_reregister_cache_key_replaces_stale_note_ids():
    k = _make_key("tenant_a", "lessons", query="same")
    cache_mod.cache_put(k, {"v": 1}, max_size=10)
    cache_mod.register_cache_note_ids(k, ["old_1", "keep"])
    assert "old_1" in cache_mod._cache_note_index

    cache_mod.register_cache_note_ids(k, ["keep", "new_1"])
    assert "old_1" not in cache_mod._cache_note_index
    assert cache_mod._cache_note_index["keep"] == {k}
    assert cache_mod._cache_note_index["new_1"] == {k}
    assert cache_mod._cache_key_notes[k] == {"keep", "new_1"}


def test_tenant_and_category_scoped_fallback_invalidation():
    ka_lessons = _make_key("tenant_a", "lessons", query="a_lessons")
    ka_decisions = _make_key("tenant_a", "decisions", query="a_decisions")
    ka_unfiltered = _make_key("tenant_a", None, query="a_all")
    kb_lessons = _make_key("tenant_b", "lessons", query="b_lessons")
    kb_unfiltered = _make_key("tenant_b", None, query="b_all")
    k_untagged = "legacy_untagged_key"

    for k, nid in [
        (ka_lessons, "na1"),
        (ka_decisions, "na2"),
        (ka_unfiltered, "na3"),
        (kb_lessons, "nb1"),
        (kb_unfiltered, "nb2"),
        (k_untagged, "nu1"),
    ]:
        cache_mod.cache_put(k, {"results": [{"id": nid}]}, max_size=20)
        cache_mod.register_cache_note_ids(k, [nid])

    # Unknown new note in tenant_a / Lessons (case-insensitive)
    evicted = cache_mod.invalidate_cache_for_note(
        "lessons/new-note", tenant_id="tenant_a", category="Lessons"
    )
    assert evicted == 3
    assert ka_lessons not in cache_mod._search_cache
    assert ka_unfiltered not in cache_mod._search_cache
    assert k_untagged not in cache_mod._search_cache  # fail-closed
    assert ka_decisions in cache_mod._search_cache
    assert kb_lessons in cache_mod._search_cache
    assert kb_unfiltered in cache_mod._search_cache

    # Zero orphans for evicted keys
    for dead_nid in ("na1", "na3", "nu1"):
        assert dead_nid not in cache_mod._cache_note_index
    for live_nid in ("na2", "nb1", "nb2"):
        assert live_nid in cache_mod._cache_note_index

    # Fallback with category=None evicts remaining tenant_a entries only
    evicted2 = cache_mod.invalidate_cache_for_note(
        "decisions/new-note", tenant_id="tenant_a", category=None
    )
    assert evicted2 == 1
    assert ka_decisions not in cache_mod._search_cache
    assert kb_lessons in cache_mod._search_cache
    assert kb_unfiltered in cache_mod._search_cache


def test_spoofed_tid_in_query_prefix_does_not_misclassify_tenant():
    k_real_a = _make_key(
        "tenant_a", "lessons", query="hello :tid=tenant_b:ns=:aid="
    )
    k_real_b = _make_key("tenant_b", "lessons", query="legit_b")
    cache_mod.cache_put(k_real_a, {"results": [{"id": "ra"}]}, max_size=10)
    cache_mod.register_cache_note_ids(k_real_a, ["ra"])
    cache_mod.cache_put(k_real_b, {"results": [{"id": "rb"}]}, max_size=10)
    cache_mod.register_cache_note_ids(k_real_b, ["rb"])

    cache_mod.invalidate_cache_for_note(
        "lessons/new-a", tenant_id="tenant_a", category="lessons"
    )
    assert k_real_a not in cache_mod._search_cache
    assert k_real_b in cache_mod._search_cache


@pytest.mark.parametrize(
    "bad_tenant",
    [None, "", "   ", "unknown", "UNKNOWN", "none", "null", 123],
)
def test_missing_or_unknown_tenant_fails_closed(bad_tenant):
    ka = _make_key("tenant_a", "lessons", query="qa")
    kb = _make_key("tenant_b", "decisions", query="qb")
    cache_mod.cache_put(ka, {"results": [{"id": "a1"}]}, max_size=10)
    cache_mod.register_cache_note_ids(ka, ["a1"])
    cache_mod.cache_put(kb, {"results": [{"id": "b1"}]}, max_size=10)
    cache_mod.register_cache_note_ids(kb, ["b1"])

    evicted = cache_mod.invalidate_cache_for_note(
        "lessons/unknown-new", tenant_id=bad_tenant, category="lessons"
    )
    assert evicted == 2
    assert len(cache_mod._search_cache) == 0
    assert len(cache_mod._cache_note_index) == 0
    assert len(cache_mod._cache_key_notes) == 0


def test_shared_cached_object_is_not_mutated():
    k = _make_key("tenant_a", "lessons", query="immutable")
    payload = {"results": [{"id": "n_imm"}], "meta": {"ok": True}}
    snapshot = {"results": [{"id": "n_imm"}], "meta": {"ok": True}}
    cache_mod.cache_put(k, payload, max_size=10)
    cache_mod.register_cache_note_ids(k, ["n_imm"])
    cache_mod.invalidate_cache_for_note(
        "lessons/other", tenant_id="tenant_a", category="lessons"
    )
    assert payload == snapshot


def test_post_save_hooks_global_clears_all_private_scopes_tenant(tmp_path: Path):
    from save.post_save_hooks import _run_post_save_hooks

    ka = _make_key("tenant_a", "lessons", query="a")
    kb = _make_key("tenant_b", "lessons", query="b")
    cache_mod.cache_put(ka, {"results": [{"id": "a1"}]}, max_size=10)
    cache_mod.cache_put(kb, {"results": [{"id": "b1"}]}, max_size=10)

    db_path = tmp_path / "memory.db"
    _run_post_save_hooks(
        tmp_path, db_path, "lessons/new-private", "lessons", "new-private",
        "body", [], False, False, False, 0.0, conn=None, tenant_id="tenant_a",
    )
    assert ka not in cache_mod._search_cache
    assert kb in cache_mod._search_cache

    cache_mod.cache_put(ka, {"results": [{"id": "a1"}]}, max_size=10)
    _run_post_save_hooks(
        tmp_path, db_path, "lessons/new-global", "lessons", "new-global",
        "body", [], False, True, False, 0.0, conn=None, tenant_id="tenant_a",
    )
    assert len(cache_mod._search_cache) == 0


def test_invalidate_lock_contention_does_not_drop_index_entry():
    k = _make_key("tenant_a", "lessons", query="locked")
    cache_mod.cache_put(k, {"results": [{"id": "n_locked"}]}, max_size=10)
    cache_mod.register_cache_note_ids(k, ["n_locked"])

    entered = threading.Event()
    release = threading.Event()

    def _hold_lock():
        with cache_mod._search_cache_lock:
            entered.set()
            release.wait(timeout=2.0)

    t = threading.Thread(target=_hold_lock)
    t.start()
    assert entered.wait(timeout=2.0)
    try:
        evicted = cache_mod.invalidate_cache_for_note(
            "n_locked", tenant_id="tenant_a", category="lessons"
        )
        assert evicted == 0
        assert "n_locked" in cache_mod._cache_note_index
        assert k in cache_mod._search_cache
    finally:
        release.set()
        t.join(timeout=2.0)


def test_read_after_write_freshness_preserves_other_tenant(tmp_path: Path):
    from save.pipeline import save_memory
    from search.orchestrator import search_memories

    db_path = tmp_path / "memory.db"
    bootstrap_temp_db_clean(db_path)

    with (
        patch.dict("os.environ", {"MEMORY_DATA_DIR": str(tmp_path), "MEMORY_DB_PATH": str(db_path), "MEMORY_CACHE": "1"}),
    ):
        # Seed tenant_a and tenant_b with distinct notes
        save_memory(
            "uniquealpha initial note", "lessons", "alpha-init",
            db_path=str(db_path), tenant_id="tenant_a", safety_wiring=False,
        )
        save_memory(
            "uniquebeta initial note", "lessons", "beta-init",
            db_path=str(db_path), tenant_id="tenant_b", safety_wiring=False,
        )

        # Warm caches for both tenants
        res_a1 = search_memories(db_path, "uniquealpha", tenant_id="tenant_a", category="lessons")
        assert res_a1.get("results") or res_a1.get("result_items")
        res_b1 = search_memories(db_path, "uniquebeta", tenant_id="tenant_b", category="lessons")
        assert res_b1.get("results") or res_b1.get("result_items")

        b_keys_before = [
            k for k in cache_mod._search_cache.keys()
            if cache_mod._extract_cache_key_scope(k)[0] == "tenant_b"
        ]
        assert b_keys_before, "expected tenant_b cache entry to be populated"

        # Save a brand-new note for tenant_a containing a new term
        save_memory(
            "uniquealpha brandnewfreshword", "lessons", "alpha-fresh",
            db_path=str(db_path), tenant_id="tenant_a", safety_wiring=False,
        )

        # tenant_b's cached entry must survive tenant_a's new save
        b_keys_after = [
            k for k in cache_mod._search_cache.keys()
            if cache_mod._extract_cache_key_scope(k)[0] == "tenant_b"
        ]
        assert set(b_keys_before).issubset(set(b_keys_after))

        # tenant_a's read-after-write search must immediately include the new note
        res_a2 = search_memories(db_path, "uniquealpha", tenant_id="tenant_a", category="lessons")
        items_a2 = res_a2.get("results") or res_a2.get("result_items") or []
        ids_a2 = {item.get("id") for item in items_a2}
        assert "lessons/alpha-fresh" in ids_a2


def _make_full_key(
    tenant: str | None,
    category: str | None = "",
    *,
    query: str = "q",
    project: str | None = None,
    tags: list[str] | None = None,
    ns: str = "",
    aid: str = "",
    db: str = "/tmp/test.db",
    include_global: bool = True,
) -> str:
    tags_part = f":tags={','.join(sorted(tags))}" if tags else ""
    tid_part = f":tid={tenant}:ns={ns}:aid={aid}" if tenant is not None else ""
    return (
        f"{db}:{query}:5:True:True:0.1:False:{include_global}:False:False:False:deadbeef"
        f":mode=general:cat={category}:proj={project}:hybrid=0:light=0:sw=1:dr=0:sf=0:if=0:fl=5"
        f":as_of=None:bs=:es=:ft=:ms={tags_part}:swm=0:uh=1:hs=0{tid_part}"
    )


def test_same_slug_collision_across_tenants_preserves_other_and_invalidates_fallback():
    shared_slug = "lessons/shared-slug"
    kb = _make_full_key("tenant_b", "lessons", query="b_search")
    ka_fallback = _make_full_key("tenant_a", "lessons", query="a_search")
    ka_other_cat = _make_full_key("tenant_a", "decisions", query="a_dec")

    cache_mod.cache_put(kb, {"results": [{"id": shared_slug}]}, max_size=20)
    cache_mod.register_cache_note_ids(kb, [shared_slug])
    cache_mod.cache_put(ka_fallback, {"results": [{"id": "lessons/old-a"}]}, max_size=20)
    cache_mod.register_cache_note_ids(ka_fallback, ["lessons/old-a"])
    cache_mod.cache_put(ka_other_cat, {"results": [{"id": "decisions/old-a"}]}, max_size=20)
    cache_mod.register_cache_note_ids(ka_other_cat, ["decisions/old-a"])

    # tenant_a saves a brand-new note with the same slug cached by tenant_b
    evicted = cache_mod.invalidate_cache_for_note(
        shared_slug, tenant_id="tenant_a", category="lessons"
    )
    assert evicted == 1
    assert kb in cache_mod._search_cache
    assert cache_mod._cache_note_index[shared_slug] == {kb}
    assert ka_fallback not in cache_mod._search_cache
    assert "lessons/old-a" not in cache_mod._cache_note_index
    assert ka_other_cat in cache_mod._search_cache


def test_dead_indexed_key_falls_through_to_tenant_fallback():
    slug = "lessons/dead-slug"
    k_live_a = _make_full_key("tenant_a", "lessons", query="live_a")
    k_live_b = _make_full_key("tenant_b", "lessons", query="live_b")
    k_dead_a = _make_full_key("tenant_a", "lessons", query="dead_a")

    cache_mod.cache_put(k_live_a, {"results": [{"id": "la"}]}, max_size=20)
    cache_mod.register_cache_note_ids(k_live_a, ["la"])
    cache_mod.cache_put(k_live_b, {"results": [{"id": "lb"}]}, max_size=20)
    cache_mod.register_cache_note_ids(k_live_b, ["lb"])

    # Inject a dead indexed key for tenant_a without an entry in _search_cache
    with cache_mod._cache_note_index_lock:
        cache_mod._cache_note_index[slug] = {k_dead_a}
        cache_mod._cache_key_notes[k_dead_a] = {slug}

    evicted = cache_mod.invalidate_cache_for_note(
        slug, tenant_id="tenant_a", category="lessons"
    )
    assert evicted == 1
    assert k_live_a not in cache_mod._search_cache
    assert slug not in cache_mod._cache_note_index
    assert k_dead_a not in cache_mod._cache_key_notes
    assert k_live_b in cache_mod._search_cache


def test_extract_cache_key_scope_cat_in_tags_and_project():
    k_tags = _make_full_key("tenant_a", "", query="q1", tags=["meta:cat=decisions"])
    k_proj = _make_full_key("tenant_a", "", query="q2", project="p:cat=decisions")
    k_proj_lessons = _make_full_key(
        "tenant_a", "lessons", query="q3", project="p:cat=decisions"
    )
    k_b = _make_full_key("tenant_b", "decisions", query="qb")

    assert cache_mod._extract_cache_key_scope(k_tags) == ("tenant_a", None, True)
    assert cache_mod._extract_cache_key_scope(k_proj) == ("tenant_a", None, True)
    assert cache_mod._extract_cache_key_scope(k_proj_lessons) == ("tenant_a", "lessons", True)

    for k in (k_tags, k_proj, k_proj_lessons, k_b):
        cache_mod.cache_put(k, {"results": []}, max_size=20)

    evicted = cache_mod.invalidate_cache_for_note(
        "lessons/new-a", tenant_id="tenant_a", category="lessons"
    )
    assert evicted == 3
    assert k_tags not in cache_mod._search_cache
    assert k_proj not in cache_mod._search_cache
    assert k_proj_lessons not in cache_mod._search_cache
    assert k_b in cache_mod._search_cache


@pytest.mark.parametrize(
    "hostile_key,expected",
    [
        # Untrusted legacy keys without canonical :swm=:uh=:tid=:ns=:aid= suffix
        ("/tmp/test.db:q :tid=tenant_b:5:True:True:0.1:False:True:False:False:False:deadbeef", (None, None, None)),
        ("/tmp/test.db:q :tid=tenant_b:ns=:aid=:5:True:True:0.1:False:True:False:False:False:deadbeef", (None, None, None)),
        # Spoofed :tid= / :ns= / :aid= inside _agent_id or _ns
        (_make_full_key("tenant_a", "lessons", aid="bot:tid=tenant_b"), (None, "lessons", True)),
        (_make_full_key("tenant_a", "lessons", aid="bot:ns=other"), (None, "lessons", True)),
        (_make_full_key("tenant_a", "lessons", aid="bot:tid=tenant_b:ns=x:aid=y"), (None, "lessons", True)),
        (_make_full_key("tenant_a", "lessons", ns="team:tid=tenant_b"), (None, "lessons", True)),
        (_make_full_key("tenant_a", "lessons", ns="team:ns=other"), (None, "lessons", True)),
        # Spoofed :tid= anchor inside query or _agent_id
        (_make_full_key("tenant_a", "lessons", query=":swm=0:uh=1:hs=0:tid=tenant_b:ns=:aid="), (None, None, None)),
        (_make_full_key("tenant_a", "lessons", aid="x:swm=0:uh=1:hs=0:tid=tenant_b:ns=:aid=y"), (None, None, None)),
        # Ambiguous :mode=...:cat=...:proj= inside query or tags fails cat and include_global closed to None
        (_make_full_key("tenant_a", "lessons", query=":mode=x:cat=decisions:proj=y"), ("tenant_a", None, None)),
        (_make_full_key("tenant_a", "lessons", tags=["t:mode=x:cat=decisions:proj=y"]), ("tenant_a", None, None)),
        # Spoofed include_global segment inside query fails include_global closed to None
        (
            _make_full_key(
                "tenant_a",
                "lessons",
                query=":5:True:True:0.1:False:False:False:False:False:deadbeef:mode=x",
                include_global=False,
            ),
            ("tenant_a", "lessons", None),
        ),
    ],
)
def test_extract_cache_key_scope_hostile_vectors_fail_closed(hostile_key, expected):
    assert cache_mod._extract_cache_key_scope(hostile_key) == expected


def test_indexed_search_cache_direct_overwrite_and_update_unlink_stale_notes():
    k1 = _make_full_key("tenant_a", "lessons", query="ow1")
    k2 = _make_full_key("tenant_a", "lessons", query="ow2")
    k3 = _make_full_key("tenant_a", "lessons", query="ow3")

    cache_mod.cache_put(k1, {"v": 1}, max_size=10)
    cache_mod.register_cache_note_ids(k1, ["stale_setitem"])
    cache_mod._search_cache[k1] = (1.0, {"v": 2})
    assert "stale_setitem" not in cache_mod._cache_note_index
    assert k1 not in cache_mod._cache_key_notes

    cache_mod.cache_put(k2, {"v": 1}, max_size=10)
    cache_mod.register_cache_note_ids(k2, ["stale_update_map"])
    cache_mod.cache_put(k3, {"v": 1}, max_size=10)
    cache_mod.register_cache_note_ids(k3, ["stale_update_iter"])

    cache_mod._search_cache.update({k2: (2.0, {"v": 2})})
    assert "stale_update_map" not in cache_mod._cache_note_index
    assert k2 not in cache_mod._cache_key_notes

    cache_mod._search_cache.update([(k3, (3.0, {"v": 3}))])
    assert "stale_update_iter" not in cache_mod._cache_note_index
    assert k3 not in cache_mod._cache_key_notes


def test_register_cache_note_ids_empty_unlinks_prior_ids():
    k = _make_full_key("tenant_a", "lessons", query="empty_reg")
    cache_mod.cache_put(k, {"v": 1}, max_size=10)
    cache_mod.register_cache_note_ids(k, ["old_a", "old_b"])
    assert "old_a" in cache_mod._cache_note_index

    cache_mod.register_cache_note_ids(k, [])
    assert "old_a" not in cache_mod._cache_note_index
    assert "old_b" not in cache_mod._cache_note_index
    assert k not in cache_mod._cache_key_notes

    cache_mod.register_cache_note_ids(k, ["old_c"])
    assert "old_c" in cache_mod._cache_note_index
    cache_mod.register_cache_note_ids(k, [""])
    assert "old_c" not in cache_mod._cache_note_index
    assert k not in cache_mod._cache_key_notes


def test_cache_put_negative_max_size_does_not_raise():
    k = _make_full_key("tenant_a", "lessons", query="neg")
    cache_mod.cache_put(k, {"v": 1}, max_size=-5)
    assert len(cache_mod._search_cache) == 0
    assert len(cache_mod._cache_note_index) == 0
    assert len(cache_mod._cache_key_notes) == 0


def test_default_tenant_new_save_evicts_include_global_true_preserves_false(tmp_path: Path):
    from save.post_save_hooks import _run_post_save_hooks

    ka_global_lessons = _make_full_key("tenant_a", "lessons", query="ag_l", include_global=True)
    ka_global_all = _make_full_key("tenant_a", "", query="ag_all", include_global=True)
    ka_global_decisions = _make_full_key("tenant_a", "decisions", query="ag_d", include_global=True)
    ka_private_lessons = _make_full_key("tenant_a", "lessons", query="ap_l", include_global=False)
    k_default_private = _make_full_key("default", "lessons", query="dp_l", include_global=False)

    for k, nid in (
        (ka_global_lessons, "lessons/old-1"),
        (ka_global_all, "lessons/old-2"),
        (ka_global_decisions, "decisions/old-1"),
        (ka_private_lessons, "lessons/private-a"),
        (k_default_private, "lessons/old-def"),
    ):
        cache_mod.cache_put(k, {"results": [{"id": nid}]}, max_size=20)
        cache_mod.register_cache_note_ids(k, [nid])

    # New default-tenant save with is_global=False (DB dir flag, not cross-tenant visibility)
    _run_post_save_hooks(
        tmp_path, tmp_path / "memory.db", "lessons/new-default", "lessons", "new-default",
        "body", [], False, False, False, 0.0, conn=None, tenant_id="default",
    )

    assert ka_global_lessons not in cache_mod._search_cache
    assert ka_global_all not in cache_mod._search_cache
    assert k_default_private not in cache_mod._search_cache
    assert ka_private_lessons in cache_mod._search_cache
    assert ka_global_decisions in cache_mod._search_cache
    assert "lessons/old-1" not in cache_mod._cache_note_index
    assert "lessons/old-2" not in cache_mod._cache_note_index
    assert "lessons/old-def" not in cache_mod._cache_note_index
    assert "lessons/private-a" in cache_mod._cache_note_index
    assert "decisions/old-1" in cache_mod._cache_note_index


def test_default_tenant_tracked_note_update_evicts_include_global_true_preserves_false(
    tmp_path: Path,
):
    from save.post_save_hooks import _run_post_save_hooks

    tracked_id = "lessons/shared-default"
    ka_global = _make_full_key("tenant_a", "lessons", query="ag", include_global=True)
    ka_private = _make_full_key("tenant_a", "lessons", query="ap", include_global=False)
    k_default = _make_full_key("default", "lessons", query="dp", include_global=False)

    for k in (ka_global, ka_private, k_default):
        cache_mod.cache_put(k, {"results": [{"id": tracked_id}]}, max_size=20)
        cache_mod.register_cache_note_ids(k, [tracked_id])

    _run_post_save_hooks(
        tmp_path, tmp_path / "memory.db", tracked_id, "lessons", "shared-default",
        "updated body", [], False, False, False, 0.0, conn=None, tenant_id="default",
    )

    assert ka_global not in cache_mod._search_cache
    assert k_default not in cache_mod._search_cache
    assert ka_private in cache_mod._search_cache
    assert cache_mod._cache_note_index[tracked_id] == {ka_private}


def test_default_tenant_ambiguous_legacy_key_without_include_global_fails_closed():
    k_legacy_no_ig = (
        "/tmp/test.db:q_legacy:mode=general:cat=lessons:proj=None"
        ":swm=0:uh=1:hs=0:tid=tenant_a:ns=:aid="
    )
    k_spoofed_ig = _make_full_key(
        "tenant_a",
        "lessons",
        query=":5:True:True:0.1:False:False:False:False:False:deadbeef:mode=x",
        include_global=False,
    )
    k_private_ok = _make_full_key("tenant_a", "lessons", query="safe_priv", include_global=False)

    assert cache_mod._extract_cache_key_scope(k_legacy_no_ig) == ("tenant_a", "lessons", None)
    assert cache_mod._extract_cache_key_scope(k_spoofed_ig) == ("tenant_a", "lessons", None)
    assert cache_mod._extract_cache_key_scope(k_private_ok) == ("tenant_a", "lessons", False)

    # Tracked-note update loop fails closed for unknown include_global
    tracked = "lessons/tracked-def"
    for k in (k_legacy_no_ig, k_spoofed_ig, k_private_ok):
        cache_mod.cache_put(k, {"results": [{"id": tracked}]}, max_size=20)
        cache_mod.register_cache_note_ids(k, [tracked])

    evicted_tracked = cache_mod.invalidate_cache_for_note(
        tracked, tenant_id="default", category="lessons"
    )
    assert evicted_tracked == 2
    assert k_legacy_no_ig not in cache_mod._search_cache
    assert k_spoofed_ig not in cache_mod._search_cache
    assert k_private_ok in cache_mod._search_cache

    # Fallback loop fails closed for unknown include_global
    cache_mod.cache_put(k_legacy_no_ig, {"results": []}, max_size=20)
    cache_mod.cache_put(k_spoofed_ig, {"results": []}, max_size=20)

    evicted_fallback = cache_mod.invalidate_cache_for_note(
        "lessons/brand-new-default", tenant_id="default", category="lessons"
    )
    assert evicted_fallback == 2
    assert k_legacy_no_ig not in cache_mod._search_cache
    assert k_spoofed_ig not in cache_mod._search_cache
    assert k_private_ok in cache_mod._search_cache


def test_extract_cache_key_scope_rejects_colon_in_tail_and_lone_include_global():
    # Non-orchestrator key embedding delimiter + trailing :limit:5 fails closed
    spoofed_colon = "custom:swm=0:uh=1:hs=0:tid=tenant_b:ns=:aid=foo:limit:5"
    assert cache_mod._extract_cache_key_scope(spoofed_colon) == (None, None, None)

    # Valid colon inside tid or ns also fails closed on tid
    bad_tid = "/tmp/db:q:5:True:True:0.1:False:True:False:False:False:deadbeef:mode=g:cat=x:proj=None:swm=0:uh=1:hs=0:tid=a:b:ns=:aid="
    assert cache_mod._extract_cache_key_scope(bad_tid)[0] is None

    # Lone _INCLUDE_GLOBAL_MODE_RE without cat_matches must fail closed (include_global=None)
    lone_ig = (
        "/tmp/db:q:5:True:True:0.1:False:False:False:False:False:deadbeef"
        ":mode=general:swm=0:uh=1:hs=0:tid=tenant_a:ns=:aid="
    )
    assert cache_mod._extract_cache_key_scope(lone_ig) == ("tenant_a", None, None)

    # Canonical :fc=:mcc= suffix from search_memories is preserved cleanly,
    # while a colon inside aid before :fc=:mcc= still fails closed.
    canonical_fc = _make_full_key("tenant_a", "lessons", aid="default") + ":fc=0:mcc=1200"
    assert cache_mod._extract_cache_key_scope(canonical_fc) == ("tenant_a", "lessons", True)
    spoofed_fc = _make_full_key("tenant_a", "lessons", aid="bot:tid=tenant_b") + ":fc=0:mcc=1200"
    assert cache_mod._extract_cache_key_scope(spoofed_fc)[0] is None
