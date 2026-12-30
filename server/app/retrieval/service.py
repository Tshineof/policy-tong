from __future__ import annotations

import asyncio
import logging
import math
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import jieba
from rank_bm25 import BM25Okapi
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.clock import shanghai_today
from app.core.config import get_settings
from app.core.observability import get_current_trace, log_event, safe_text_fingerprint
from app.core.security import sha256_text
from app.db.models import (
    Claim,
    ClaimEvidence,
    Evidence,
    Job,
    Policy,
    RetrievalSet,
    RetrievalUnit,
    Revision,
    RevisionSource,
    RuleGroup,
    Segment,
)
from app.providers.base import EmbeddingProvider, RerankProvider
from app.providers.registry import get_provider_bundle
from app.publication.service import compute_manifest_hash, derive_business_effect

logger = logging.getLogger("policy_tong.retrieval")

CHUNK_VERSION = "chunk-v1"
DOMAIN_TERMS = [
    "住房公积金",
    "物业费",
    "物管费",
    "物业管理费",
    "租房提取",
    "月租金",
    "自住住房",
    "家庭名下",
    "未结清",
    "专项贷款",
    "三期",
    "两期",
    "每户每年",
    "仅受理",
    "仅选择",
    "演示入口",
    "演示入口A",
    "演示入口B",
    "演示入口C",
    "不得",
    "除外",
    "仅限",
    "甲区",
    "乙区",
    "丙区",
    "海南省",
    "海口市",
]

_DICT_INITIALIZED = False
DOMAIN_DICT_HASH = sha256_text("|".join(sorted(DOMAIN_TERMS)))


def _ensure_domain_dict() -> None:
    global _DICT_INITIALIZED
    if not _DICT_INITIALIZED:
        for term in DOMAIN_TERMS:
            jieba.add_word(term)
        _DICT_INITIALIZED = True


def tokenize_zh(text: str) -> list[str]:
    """Domain-aware Chinese tokenizer preserving doc numbers, numbers, negations, and aliases."""
    _ensure_domain_dict()
    normalized = text.strip().lower()
    raw_tokens = jieba.lcut(normalized)
    tokens: list[str] = []
    for tok in raw_tokens:
        t = tok.strip()
        if not t or re.fullmatch(r"[\s，。、；：！？（）()《》“”‘’\"'.,;:!?-]+", t):
            continue
        tokens.append(t)
    # Preserve explicit document numbers / alphanumeric codes like 琼公积金〔2025〕1号 or A/B/C
    for code in re.findall(r"[a-z0-9]+|〔\d+〕\d+号?", normalized):
        if code not in tokens:
            tokens.append(code)
    return tokens


def build_index_recipe(embedding_provider: EmbeddingProvider) -> dict[str, Any]:
    return {
        "chunk_version": CHUNK_VERSION,
        "dict_hash": DOMAIN_DICT_HASH,
        "embedding_model": embedding_provider.model_id,
        "embedding_version": embedding_provider.version,
        "embedding_dim": embedding_provider.dimensions,
    }


def validate_vector(vec: list[float], expected_dim: int) -> bool:
    if len(vec) != expected_dim:
        return False
    has_nonzero = False
    for v in vec:
        if not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            return False
        if v != 0.0:
            has_nonzero = True
    return has_nonzero


async def build_retrieval_set_for_revision(
    db: AsyncSession,
    *,
    revision_id: uuid.UUID,
    embedding_provider: EmbeddingProvider | None = None,
) -> RetrievalSet:
    """Offline index builder: builds an invisible RetrievalSet (building -> ready) for approved claims."""
    bundle = get_provider_bundle()
    emb = embedding_provider or bundle.embedding
    settings = get_settings()

    rev_res = await db.execute(
        select(Revision)
        .options(
            selectinload(Revision.policy),
            selectinload(Revision.claims)
            .selectinload(Claim.evidence_links)
            .selectinload(ClaimEvidence.evidence)
            .selectinload(Evidence.segment),
            selectinload(Revision.rule_groups),
        )
        .where(Revision.id == revision_id)
    )
    rev = rev_res.scalar_one_or_none()
    if rev is None:
        raise ValueError("Revision not found")

    approved_claims = [c for c in rev.claims if c.decision in ("approved", "resolved")]
    recipe = build_index_recipe(emb)
    manifest_hash = compute_manifest_hash(
        revision=rev,
        claims=rev.claims,
        rule_groups=rev.rule_groups,
        index_recipe=recipe,
    )

    rset = RetrievalSet(
        revision_id=rev.id,
        manifest_hash=manifest_hash,
        index_recipe=recipe,
        state="building",
        expected_count=len(approved_claims),
        ready_count=0,
    )
    db.add(rset)
    await db.flush()

    if not approved_claims:
        rset.state = "failed"
        rset.error_message = "无已批准结论可供建库。"
        await db.commit()
        return rset

    # Build canonical_text for every approved claim (title + matter + section + quote + claim text)
    unit_payloads: list[dict[str, Any]] = []
    texts_to_embed: list[str] = []
    for idx, claim in enumerate(sorted(approved_claims, key=lambda c: str(c.id)), start=1):
        ev_ids: list[str] = []
        quotes: list[str] = []
        sections: list[str] = []
        for link in claim.evidence_links:
            ev_ids.append(str(link.evidence_id))
            quotes.append(link.evidence.quote)
            if link.evidence.segment.section:
                sections.append(link.evidence.segment.section)

        section_str = " / ".join(dict.fromkeys(sections)) or "正文"
        quote_str = " ".join(dict.fromkeys(quotes))
        canonical_text = (
            f"标题：{rev.policy.title}\n"
            f"地区：{rev.policy.region_code} 事项：{rev.policy.matter_code}\n"
            f"章节：{section_str}\n"
            f"原文：{quote_str}\n"
            f"结论：{claim.text}"
        )
        tokens = tokenize_zh(canonical_text)
        unit_id = f"u_{idx:04d}_{str(claim.id)[:8]}"
        unit_payloads.append(
            {
                "unit_id": unit_id,
                "group_id": claim.group_id,
                "claim_id": claim.id,
                "evidence_ids": sorted(set(ev_ids)),
                "canonical_text": canonical_text,
                "tokens": tokens,
                "text_hash": sha256_text(canonical_text),
            }
        )
        texts_to_embed.append(canonical_text)

    try:
        vectors = await emb.embed_texts(texts_to_embed)
    except Exception as exc:
        rset.state = "failed"
        rset.error_message = f"向量生成失败：{type(exc).__name__}: {exc}"
        await db.commit()
        return rset

    if len(vectors) != len(unit_payloads):
        rset.state = "failed"
        rset.error_message = "向量返回数量与单元清单不匹配。"
        await db.commit()
        return rset

    ready_count = 0
    for payload, vec in zip(unit_payloads, vectors, strict=True):
        if not validate_vector(vec, settings.embedding_dim):
            rset.state = "failed"
            rset.error_message = f"单元 {payload['unit_id']} 向量维度或数值无效。"
            await db.commit()
            return rset
        db.add(
            RetrievalUnit(
                set_id=rset.id,
                unit_id=payload["unit_id"],
                group_id=payload["group_id"],
                claim_id=payload["claim_id"],
                evidence_ids=payload["evidence_ids"],
                canonical_text=payload["canonical_text"],
                tokens=payload["tokens"],
                text_hash=payload["text_hash"],
                embedding=vec,
                embedding_model=emb.model_id,
                embedding_version=emb.version,
            )
        )
        ready_count += 1

    rset.ready_count = ready_count
    if ready_count == rset.expected_count:
        rset.state = "ready"
        rset.error_message = None
    else:
        rset.state = "failed"
        rset.error_message = f"索引单元不完整：{ready_count}/{rset.expected_count}"

    await db.commit()
    await db.refresh(rset)
    return rset


async def execute_build_index_job(
    db: AsyncSession,
    job: Job,
    *,
    expected_lease_token: uuid.UUID | None = None,
) -> None:
    assert job.revision_id is not None
    job_id = job.id
    revision_id = job.revision_id

    if expected_lease_token is not None:
        fresh_check = (
            await db.execute(select(Job).where(Job.id == job_id).with_for_update())
        ).scalar_one_or_none()
        if (
            fresh_check is None
            or fresh_check.state != "running"
            or fresh_check.lease_token != expected_lease_token
        ):
            await db.rollback()
            return

    rset = await build_retrieval_set_for_revision(db, revision_id=revision_id)

    # Re-verify lease atomically before committing final job state (Section 9.1)
    fresh_job = (
        await db.execute(select(Job).where(Job.id == job_id).with_for_update())
    ).scalar_one_or_none()
    if fresh_job is None:
        await db.rollback()
        return
    if expected_lease_token is not None and (
        fresh_job.state != "running" or fresh_job.lease_token != expected_lease_token
    ):
        await db.rollback()
        return

    if rset.state == "ready":
        fresh_job.state = "succeeded"
        fresh_job.stage = "ready"
        fresh_job.last_error = None
    else:
        fresh_job.state = "failed"
        fresh_job.stage = "build_failed"
        fresh_job.last_error = rset.error_message or "索引构建失败"
    fresh_job.lease_until = None
    fresh_job.lease_token = None
    await db.commit()


# ==================== ONLINE RETRIEVAL PIPELINE (Section 6.2) ====================


@dataclass(frozen=True)
class UnitKey:
    revision_id: str
    unit_id: str


@dataclass
class RankedUnit:
    revision_id: str
    set_id: str
    unit_id: str
    group_id: str
    claim_id: str
    evidence_ids: list[str]
    canonical_text: str
    matter_code: str
    region_code: str
    score: float
    rank: int
    source_branch: str


@dataclass
class FusedUnit:
    revision_id: str
    set_id: str
    unit_id: str
    group_id: str
    claim_id: str
    evidence_ids: list[str]
    canonical_text: str
    matter_code: str
    region_code: str
    rrf_score: float
    best_rank: int
    bm25_rank: int | None
    dense_rank: int | None
    rerank_score: float | None = None


@dataclass
class ExpandedGroup:
    revision_id: str
    set_id: str
    group_id: str
    matter_code: str
    region_code: str
    rule_key: str | None
    rule_version: str | None
    required_claim_ids: list[str]
    required_evidence_ids: list[str]
    units: list[FusedUnit]
    claims: list[dict[str, Any]]
    evidences: list[dict[str, Any]]
    added_unit_ids: list[str] = field(default_factory=list)
    missing_claim_ids: list[str] = field(default_factory=list)
    missing_evidence_ids: list[str] = field(default_factory=list)


@dataclass
class RetrievalTrace:
    active_set_ids: list[str]
    active_revision_ids: list[str]
    bm25_hits: list[dict[str, Any]]
    dense_hits: list[dict[str, Any]]
    fused_hits: list[dict[str, Any]]
    reranked_hits: list[dict[str, Any]]
    selected_groups: list[ExpandedGroup]
    degraded: list[str]
    bm25_ms: int = 0
    dense_ms: int = 0
    rrf_ms: int = 0
    rerank_ms: int = 0
    expand_ms: int = 0
    both_failed: bool = False


def fuse_rrf(
    bm25_hits: list[RankedUnit],
    dense_hits: list[RankedUnit],
    *,
    rrf_k: int = 60,
    top_n: int = 20,
) -> list[FusedUnit]:
    """Pure RRF fusion function per TECH_SPEC 6.2.
    RRF(d) = sum(1 / (rrf_k + rank_i(d))), rank starts at 1, deduplicated by (revision_id, unit_id).
    Tie-break: descending RRF score, ascending best_rank, ascending (revision_id, unit_id).
    """
    by_key: dict[tuple[str, str], dict[str, Any]] = {}

    for hit in bm25_hits:
        key = (hit.revision_id, hit.unit_id)
        rec = by_key.setdefault(key, {"meta": hit, "bm25_rank": None, "dense_rank": None})
        if rec["bm25_rank"] is None or hit.rank < rec["bm25_rank"]:
            rec["bm25_rank"] = hit.rank

    for hit in dense_hits:
        key = (hit.revision_id, hit.unit_id)
        rec = by_key.setdefault(key, {"meta": hit, "bm25_rank": None, "dense_rank": None})
        if rec["dense_rank"] is None or hit.rank < rec["dense_rank"]:
            rec["dense_rank"] = hit.rank

    fused: list[FusedUnit] = []
    for (rev_id, unit_id), rec in by_key.items():
        meta: RankedUnit = rec["meta"]
        b_rank: int | None = rec["bm25_rank"]
        d_rank: int | None = rec["dense_rank"]
        score = 0.0
        ranks: list[int] = []
        if b_rank is not None:
            score += 1.0 / (rrf_k + b_rank)
            ranks.append(b_rank)
        if d_rank is not None:
            score += 1.0 / (rrf_k + d_rank)
            ranks.append(d_rank)
        fused.append(
            FusedUnit(
                revision_id=rev_id,
                set_id=meta.set_id,
                unit_id=unit_id,
                group_id=meta.group_id,
                claim_id=meta.claim_id,
                evidence_ids=list(meta.evidence_ids),
                canonical_text=meta.canonical_text,
                matter_code=meta.matter_code,
                region_code=meta.region_code,
                rrf_score=score,
                best_rank=min(ranks),
                bm25_rank=b_rank,
                dense_rank=d_rank,
            )
        )

    fused.sort(key=lambda u: (-u.rrf_score, u.best_rank, u.revision_id, u.unit_id))
    return fused[:top_n]


def run_bm25_recall(
    query: str,
    corpus_units: list[dict[str, Any]],
    *,
    top_k: int = 20,
) -> list[RankedUnit]:
    """BM25Okapi lexical recall over the shared active unit snapshot.
    Only returns units with at least one matched query token; avoids treating small-corpus 0/negative IDF as irrelevant.
    """
    if not corpus_units:
        return []
    q_tokens = tokenize_zh(query)
    if not q_tokens:
        return []
    q_set = set(q_tokens)

    tokenized_docs = [u["tokens"] for u in corpus_units]
    bm25 = BM25Okapi(tokenized_docs)
    raw_scores = bm25.get_scores(q_tokens)

    matched: list[tuple[float, int, str, dict[str, Any]]] = []
    for idx, unit in enumerate(corpus_units):
        doc_tokens = set(unit["tokens"])
        overlap = len(q_set & doc_tokens)
        # Also check exact substring hits for doc numbers / short terms
        exact_hits = sum(1 for qt in q_set if len(qt) >= 2 and qt in unit["canonical_text"].lower())
        if overlap == 0 and exact_hits == 0:
            continue
        # Combine BM25 score with small overlap tie-breaker for tiny corpora where IDF can be <= 0
        score = float(raw_scores[idx]) + (0.01 * overlap) + (0.02 * exact_hits)
        matched.append((score, overlap + exact_hits, str(unit["unit_id"]), unit))

    matched.sort(key=lambda x: (-x[0], -x[1], str(x[3]["revision_id"]), x[2]))
    results: list[RankedUnit] = []
    for rank, (score, _ov, _uid, unit) in enumerate(matched[:top_k], start=1):
        results.append(
            RankedUnit(
                revision_id=str(unit["revision_id"]),
                set_id=str(unit["set_id"]),
                unit_id=str(unit["unit_id"]),
                group_id=str(unit["group_id"]),
                claim_id=str(unit["claim_id"]),
                evidence_ids=list(unit["evidence_ids"]),
                canonical_text=str(unit["canonical_text"]),
                matter_code=str(unit["matter_code"]),
                region_code=str(unit["region_code"]),
                score=score,
                rank=rank,
                source_branch="bm25",
            )
        )
    return results


async def run_dense_recall(
    db: AsyncSession,
    *,
    query: str,
    active_set_ids: list[uuid.UUID],
    active_unit_pks: list[uuid.UUID],
    unit_meta_by_pk: dict[uuid.UUID, dict[str, Any]],
    embedding_provider: EmbeddingProvider,
    top_k: int = 20,
    timeout_sec: float = 4.0,
) -> list[RankedUnit]:
    """Dense vector recall via pgvector exact cosine distance restricted to shared active unit IDs."""
    if not active_set_ids or not active_unit_pks:
        return []

    settings = get_settings()
    vectors = await asyncio.wait_for(
        embedding_provider.embed_texts([query]),
        timeout=timeout_sec,
    )
    if not vectors or not validate_vector(vectors[0], settings.embedding_dim):
        raise ValueError("Invalid query embedding vector")
    q_vec = vectors[0]

    dist_expr = RetrievalUnit.embedding.cosine_distance(q_vec)
    stmt = (
        select(RetrievalUnit.id, dist_expr.label("distance"))
        .where(
            RetrievalUnit.set_id.in_(active_set_ids),
            RetrievalUnit.id.in_(active_unit_pks),
        )
        .order_by(dist_expr.asc(), RetrievalUnit.unit_id.asc())
        .limit(top_k)
    )
    rows = (await db.execute(stmt)).all()
    results: list[RankedUnit] = []
    for rank, (pk, dist) in enumerate(rows, start=1):
        meta = unit_meta_by_pk[pk]
        sim = max(0.0, 1.0 - float(dist))
        results.append(
            RankedUnit(
                revision_id=str(meta["revision_id"]),
                set_id=str(meta["set_id"]),
                unit_id=str(meta["unit_id"]),
                group_id=str(meta["group_id"]),
                claim_id=str(meta["claim_id"]),
                evidence_ids=list(meta["evidence_ids"]),
                canonical_text=str(meta["canonical_text"]),
                matter_code=str(meta["matter_code"]),
                region_code=str(meta["region_code"]),
                score=sim,
                rank=rank,
                source_branch="dense",
            )
        )
    return results


async def rerank_candidates(
    *,
    query: str,
    candidates: list[FusedUnit],
    rerank_provider: RerankProvider,
    group_k: int = 5,
    timeout_sec: float = 4.0,
) -> tuple[list[FusedUnit], bool]:
    """Rerank fused candidates via rerank_provider. Validates index bounds & uniqueness.
    Returns (selected_group_representatives, degraded_flag).
    """
    if not candidates:
        return [], False

    docs = [c.canonical_text for c in candidates]
    degraded = False
    ordered: list[FusedUnit] = []

    try:
        items = await asyncio.wait_for(
            rerank_provider.rerank(query, docs, top_n=len(docs)),
            timeout=timeout_sec,
        )
        seen_indices: set[int] = set()
        scored_pairs: list[tuple[float, FusedUnit]] = []
        if not items:
            raise ValueError("Empty rerank output")
        for it in items:
            if it.index < 0 or it.index >= len(candidates):
                raise ValueError(f"Out-of-bounds rerank index: {it.index}")
            if it.index in seen_indices:
                raise ValueError(f"Duplicate rerank index: {it.index}")
            seen_indices.add(it.index)
            cand = candidates[it.index]
            cand.rerank_score = float(it.score)
            scored_pairs.append((float(it.score), cand))

        scored_pairs.sort(
            key=lambda p: (-p[0], -p[1].rrf_score, p[1].revision_id, p[1].unit_id)
        )
        ordered = [p[1] for p in scored_pairs]
    except Exception:
        degraded = True
        ordered = list(candidates)

    # Keep highest-ranked representative per distinct (revision_id, group_id), up to group_k
    chosen: list[FusedUnit] = []
    seen_groups: set[tuple[str, str]] = set()
    for u in ordered:
        gkey = (u.revision_id, u.group_id)
        if gkey in seen_groups:
            continue
        seen_groups.add(gkey)
        chosen.append(u)
        if len(chosen) >= group_k:
            break

    return chosen, degraded


async def expand_groups(
    db: AsyncSession,
    *,
    selected_reps: list[FusedUnit],
    active_set_ids: list[uuid.UUID],
) -> list[ExpandedGroup]:
    """Expand each selected (revision_id, group_id) using reviewed RuleGroup manifest.
    Never infers completeness from hits alone; never fills missing items from another revision!
    """
    expanded: list[ExpandedGroup] = []
    active_set_id_strs = {str(s) for s in active_set_ids}

    for rep in selected_reps:
        if rep.set_id not in active_set_id_strs:
            continue
        rev_uuid = uuid.UUID(rep.revision_id)
        set_uuid = uuid.UUID(rep.set_id)

        rg = (
            await db.execute(
                select(RuleGroup).where(
                    RuleGroup.revision_id == rev_uuid,
                    RuleGroup.group_id == rep.group_id,
                )
            )
        ).scalar_one_or_none()

        # Fetch ALL units belonging to this (set_id, group_id) from the SAME active set
        group_units_rows = (
            await db.execute(
                select(RetrievalUnit)
                .where(
                    RetrievalUnit.set_id == set_uuid,
                    RetrievalUnit.group_id == rep.group_id,
                )
                .order_by(RetrievalUnit.unit_id.asc())
            )
        ).scalars().all()

        units_list: list[FusedUnit] = []
        added_unit_ids: list[str] = []
        for u in group_units_rows:
            if u.unit_id == rep.unit_id:
                units_list.append(rep)
            else:
                added_unit_ids.append(u.unit_id)
                units_list.append(
                    FusedUnit(
                        revision_id=rep.revision_id,
                        set_id=rep.set_id,
                        unit_id=u.unit_id,
                        group_id=u.group_id,
                        claim_id=str(u.claim_id),
                        evidence_ids=list(u.evidence_ids),
                        canonical_text=u.canonical_text,
                        matter_code=rep.matter_code,
                        region_code=rep.region_code,
                        rrf_score=0.0,
                        best_rank=9999,
                        bm25_rank=None,
                        dense_rank=None,
                    )
                )

        required_claim_ids = list(rg.required_claim_ids) if rg else [u.claim_id for u in units_list]
        required_evidence_ids = list(rg.required_evidence_ids) if rg else sorted(
            {eid for u in units_list for eid in u.evidence_ids}
        )

        # Load verified sources belonging strictly to THIS revision
        rs_rows = (
            await db.execute(
                select(RevisionSource)
                .options(selectinload(RevisionSource.source))
                .where(RevisionSource.revision_id == rev_uuid)
            )
        ).scalars().all()
        verified_source_ids = {
            rs.source_id for rs in rs_rows if rs.source.verification == "verified"
        }

        # Load claims strictly belonging to THIS revision and approved/resolved
        req_claim_uuids = [uuid.UUID(cid) for cid in required_claim_ids]
        if req_claim_uuids:
            claims_rows = (
                await db.execute(
                    select(Claim)
                    .options(
                        selectinload(Claim.evidence_links)
                        .selectinload(ClaimEvidence.evidence)
                        .selectinload(Evidence.segment)
                        .selectinload(Segment.source)
                    )
                    .where(
                        Claim.revision_id == rev_uuid,
                        Claim.id.in_(req_claim_uuids),
                        Claim.decision.in_(("approved", "resolved")),
                    )
                )
            ).scalars().all()
        else:
            claims_rows = []

        found_claim_ids = {str(c.id) for c in claims_rows}
        missing_claim_ids = [cid for cid in required_claim_ids if cid not in found_claim_ids]

        # Collect verified evidences belonging strictly to this revision's approved claims & verified sources
        evidences_by_id: dict[str, dict[str, Any]] = {}
        claims_out: list[dict[str, Any]] = []
        for c in claims_rows:
            c_ev_ids: list[str] = []
            for link in c.evidence_links:
                ev = link.evidence
                seg = ev.segment
                if seg.source_id not in verified_source_ids:
                    continue
                # Verify verbatim quote slice still matches segment text
                if seg.text[ev.start_cp : ev.end_cp] != ev.quote:
                    continue
                eid_str = str(ev.id)
                c_ev_ids.append(eid_str)
                if eid_str not in evidences_by_id:
                    evidences_by_id[eid_str] = {
                        "evidence_id": eid_str,
                        "revision_id": rep.revision_id,
                        "segment_id": str(seg.id),
                        "page": seg.page,
                        "section": seg.section,
                        "paragraph": seg.paragraph,
                        "quote": ev.quote,
                    }
            claims_out.append(
                {
                    "claim_id": str(c.id),
                    "slot": c.slot,
                    "subject": c.subject,
                    "scope": c.scope,
                    "text": c.text,
                    "kind": c.kind,
                    "group_id": c.group_id,
                    "inference_premise": c.inference_premise,
                    "evidence_ids": c_ev_ids,
                }
            )

        missing_evidence_ids = [
            eid for eid in required_evidence_ids if eid not in evidences_by_id
        ]

        expanded.append(
            ExpandedGroup(
                revision_id=rep.revision_id,
                set_id=rep.set_id,
                group_id=rep.group_id,
                matter_code=rep.matter_code,
                region_code=rep.region_code,
                rule_key=rg.rule_key if rg else None,
                rule_version=rg.rule_version if rg else None,
                required_claim_ids=required_claim_ids,
                required_evidence_ids=required_evidence_ids,
                units=units_list,
                claims=claims_out,
                evidences=list(evidences_by_id.values()),
                added_unit_ids=added_unit_ids,
                missing_claim_ids=missing_claim_ids,
                missing_evidence_ids=missing_evidence_ids,
            )
        )

    return expanded


async def verify_active_sets_still_valid(
    db: AsyncSession,
    *,
    revision_ids: list[str],
    set_ids: list[str],
    as_of: date | None = None,
) -> bool:
    """Re-verify before rerank, before sending facts, and before sending final result."""
    if not revision_ids or not set_ids:
        return False
    today = as_of or shanghai_today()
    rev_uuids = [uuid.UUID(r) for r in set(revision_ids)]
    set_uuids = [uuid.UUID(s) for s in set(set_ids)]

    revs = (
        await db.execute(select(Revision).where(Revision.id.in_(rev_uuids)))
    ).scalars().all()
    if len(revs) != len(rev_uuids):
        return False
    for rev in revs:
        if rev.state != "published" or derive_business_effect(rev, today) != "current":
            return False

    sets = (
        await db.execute(select(RetrievalSet).where(RetrievalSet.id.in_(set_uuids)))
    ).scalars().all()
    if len(sets) != len(set_uuids):
        return False
    return all(rset.state == "active" for rset in sets)


async def check_evidence(
    db: AsyncSession,
    *,
    groups: list[ExpandedGroup],
    revision_ids: list[str],
    set_ids: list[str],
    as_of: date | None = None,
) -> tuple[bool, str | None]:
    """Standalone evidence completeness & validity gate per TECH_SPEC Section 6.2.
    Called before emitting fact cards AND again before sending the final result.
    Returns (ok, reason_code_or_none).
    """
    if not groups:
        return False, "no_groups"
    for grp in groups:
        if grp.missing_claim_ids or grp.missing_evidence_ids or not grp.claims or not grp.evidences:
            return False, f"incomplete_group:{grp.group_id}"
    still_valid = await verify_active_sets_still_valid(
        db, revision_ids=revision_ids, set_ids=set_ids, as_of=as_of
    )
    if not still_valid:
        return False, "evidence_changed"
    return True, None


async def capture_active_corpus(
    db: AsyncSession,
    *,
    region_code: str,
    matter_code: str | None = None,
    as_of: date | None = None,
) -> tuple[list[uuid.UUID], list[uuid.UUID], list[dict[str, Any]], dict[uuid.UUID, dict[str, Any]]]:
    """Capture a single consistent snapshot of active sets & units filtered by region, date, and optional matter."""
    today = as_of or shanghai_today()
    stmt = (
        select(RetrievalSet, Revision, Policy)
        .join(Revision, RetrievalSet.revision_id == Revision.id)
        .join(Policy, Revision.policy_id == Policy.id)
        .where(
            and_(
                RetrievalSet.state == "active",
                Revision.state == "published",
                Policy.region_code == region_code,
            )
        )
    )
    if matter_code:
        stmt = stmt.where(Policy.matter_code == matter_code)

    rows = (await db.execute(stmt)).all()
    valid_sets: list[tuple[RetrievalSet, Revision, Policy]] = [
        (rset, rev, pol)
        for (rset, rev, pol) in rows
        if derive_business_effect(rev, today) == "current"
    ]
    if not valid_sets:
        return [], [], [], {}

    set_ids = [rset.id for (rset, _, _) in valid_sets]
    rev_by_set = {rset.id: (rev, pol) for (rset, rev, pol) in valid_sets}

    units = (
        await db.execute(
            select(RetrievalUnit)
            .where(RetrievalUnit.set_id.in_(set_ids))
            .order_by(RetrievalUnit.set_id, RetrievalUnit.unit_id)
        )
    ).scalars().all()

    corpus_units: list[dict[str, Any]] = []
    unit_meta_by_pk: dict[uuid.UUID, dict[str, Any]] = {}
    unit_pks: list[uuid.UUID] = []
    for u in units:
        rev, pol = rev_by_set[u.set_id]
        meta = {
            "pk": u.id,
            "set_id": u.set_id,
            "revision_id": rev.id,
            "unit_id": u.unit_id,
            "group_id": u.group_id,
            "claim_id": u.claim_id,
            "evidence_ids": list(u.evidence_ids),
            "canonical_text": u.canonical_text,
            "tokens": list(u.tokens),
            "matter_code": pol.matter_code,
            "region_code": pol.region_code,
        }
        corpus_units.append(meta)
        unit_meta_by_pk[u.id] = meta
        unit_pks.append(u.id)

    return set_ids, unit_pks, corpus_units, unit_meta_by_pk


async def hybrid_retrieve(
    db: AsyncSession,
    *,
    query: str,
    region_code: str,
    matter_code: str | None = None,
    as_of: date | None = None,
    embedding_provider: EmbeddingProvider | None = None,
    rerank_provider: RerankProvider | None = None,
    force_bm25_error: bool = False,
    force_dense_error: bool = False,
) -> RetrievalTrace:
    """Execute full Section 6.2 hybrid retrieval:
    1. Capture shared active set & unit snapshot
    2. Run BM25 (off event loop) + pgvector cosine concurrently via asyncio
    3. Deduplicate & fuse via pure fuse_rrf
    4. Re-verify active sets, rerank top-N via rerank_provider, pick top group_k distinct groups
    5. Expand full groups via reviewed RuleGroup manifests (never cross-version)
    """
    settings = get_settings()
    bundle = get_provider_bundle()
    emb = embedding_provider or bundle.embedding
    reranker = rerank_provider or bundle.rerank

    set_ids, unit_pks, corpus_units, unit_meta_by_pk = await capture_active_corpus(
        db, region_code=region_code, matter_code=matter_code, as_of=as_of
    )
    active_set_id_strs = [str(s) for s in set_ids]
    active_rev_id_strs = sorted({str(u["revision_id"]) for u in corpus_units})

    if not corpus_units:
        return RetrievalTrace(
            active_set_ids=[],
            active_revision_ids=[],
            bm25_hits=[],
            dense_hits=[],
            fused_hits=[],
            reranked_hits=[],
            selected_groups=[],
            degraded=[],
        )

    degraded: list[str] = []

    async def _sparse_branch() -> tuple[list[RankedUnit], int, str | None]:
        t0 = time.perf_counter()
        try:
            if force_bm25_error:
                raise RuntimeError("Injected BM25 failure")
            hits = await asyncio.to_thread(
                run_bm25_recall, query, corpus_units, top_k=settings.recall_k
            )
            return hits, max(1, int((time.perf_counter() - t0) * 1000)), None
        except Exception:
            return [], max(1, int((time.perf_counter() - t0) * 1000)), "sparse_unavailable"

    async def _dense_branch() -> tuple[list[RankedUnit], int, str | None]:
        t0 = time.perf_counter()
        try:
            if force_dense_error:
                raise RuntimeError("Injected Dense failure")
            hits = await run_dense_recall(
                db,
                query=query,
                active_set_ids=set_ids,
                active_unit_pks=unit_pks,
                unit_meta_by_pk=unit_meta_by_pk,
                embedding_provider=emb,
                top_k=settings.recall_k,
                timeout_sec=settings.embedding_timeout_sec,
            )
            return hits, max(1, int((time.perf_counter() - t0) * 1000)), None
        except Exception:
            return [], max(1, int((time.perf_counter() - t0) * 1000)), "dense_unavailable"

    (bm25_hits, bm25_ms, bm25_err), (dense_hits, dense_ms, dense_err) = await asyncio.gather(
        _sparse_branch(),
        _dense_branch(),
    )

    if bm25_err:
        degraded.append(bm25_err)
    if dense_err:
        degraded.append(dense_err)

    if bm25_err and dense_err:
        return RetrievalTrace(
            active_set_ids=active_set_id_strs,
            active_revision_ids=active_rev_id_strs,
            bm25_hits=[],
            dense_hits=[],
            fused_hits=[],
            reranked_hits=[],
            selected_groups=[],
            degraded=degraded,
            bm25_ms=bm25_ms,
            dense_ms=dense_ms,
            both_failed=True,
        )

    t_rrf = time.perf_counter()
    fused = fuse_rrf(
        bm25_hits,
        dense_hits,
        rrf_k=settings.rrf_k,
        top_n=settings.fusion_top_n,
    )
    rrf_ms = max(1, int((time.perf_counter() - t_rrf) * 1000))
    if not fused:
        q_fp = safe_text_fingerprint(query)
        log_event(
            logger,
            "retrieval_completed",
            region_code=region_code,
            matter_code=matter_code,
            query_len=q_fp["len"],
            query_sha256_prefix=q_fp["sha256_prefix"],
            bm25_count=len(bm25_hits),
            dense_count=len(dense_hits),
            fused_count=0,
            selected_group_count=0,
            bm25_ms=bm25_ms,
            dense_ms=dense_ms,
            rrf_ms=rrf_ms,
            rerank_ms=0,
            expand_ms=0,
            degraded_reasons=degraded,
        )
        return RetrievalTrace(
            active_set_ids=active_set_id_strs,
            active_revision_ids=active_rev_id_strs,
            bm25_hits=[],
            dense_hits=[],
            fused_hits=[],
            reranked_hits=[],
            selected_groups=[],
            degraded=degraded,
            bm25_ms=bm25_ms,
            dense_ms=dense_ms,
            rrf_ms=rrf_ms,
        )

    # Re-verify sets before external rerank
    still_valid = await verify_active_sets_still_valid(
        db, revision_ids=active_rev_id_strs, set_ids=active_set_id_strs, as_of=as_of
    )
    if not still_valid:
        return RetrievalTrace(
            active_set_ids=[],
            active_revision_ids=[],
            bm25_hits=[],
            dense_hits=[],
            fused_hits=[],
            reranked_hits=[],
            selected_groups=[],
            degraded=degraded + ["evidence_changed"],
            bm25_ms=bm25_ms,
            dense_ms=dense_ms,
            rrf_ms=rrf_ms,
        )

    t_rr = time.perf_counter()
    selected_reps, rr_degraded = await rerank_candidates(
        query=query,
        candidates=fused,
        rerank_provider=reranker,
        group_k=settings.rerank_group_k,
        timeout_sec=settings.rerank_timeout_sec,
    )
    rerank_ms = max(1, int((time.perf_counter() - t_rr) * 1000))
    if rr_degraded:
        degraded.append("rerank_unavailable")

    t_exp = time.perf_counter()
    groups = await expand_groups(db, selected_reps=selected_reps, active_set_ids=set_ids)
    expand_ms = max(1, int((time.perf_counter() - t_exp) * 1000))

    trace_acc = get_current_trace()
    if trace_acc is not None:
        trace_acc.record_retrieval(
            bm25_ms=bm25_ms,
            dense_ms=dense_ms,
            rrf_ms=rrf_ms,
            rerank_ms=rerank_ms,
            expand_ms=expand_ms,
            degraded=degraded,
        )

    q_fp = safe_text_fingerprint(query)
    log_event(
        logger,
        "retrieval_completed",
        region_code=region_code,
        matter_code=matter_code,
        query_len=q_fp["len"],
        query_sha256_prefix=q_fp["sha256_prefix"],
        active_sets=len(active_set_id_strs),
        bm25_count=len(bm25_hits),
        dense_count=len(dense_hits),
        fused_count=len(fused),
        reranked_count=len(selected_reps),
        selected_group_count=len(groups),
        bm25_ms=bm25_ms,
        dense_ms=dense_ms,
        rrf_ms=rrf_ms,
        rerank_ms=rerank_ms,
        expand_ms=expand_ms,
        degraded_reasons=degraded,
    )

    return RetrievalTrace(
        active_set_ids=active_set_id_strs,
        active_revision_ids=active_rev_id_strs,
        bm25_hits=[
            {
                "unit_id": h.unit_id,
                "group_id": h.group_id,
                "revision_id": h.revision_id,
                "claim_id": h.claim_id,
                "evidence_ids": list(h.evidence_ids),
                "canonical_text": h.canonical_text,
                "rank": h.rank,
                "score": h.score,
            }
            for h in bm25_hits
        ],
        dense_hits=[
            {
                "unit_id": h.unit_id,
                "group_id": h.group_id,
                "revision_id": h.revision_id,
                "claim_id": h.claim_id,
                "evidence_ids": list(h.evidence_ids),
                "canonical_text": h.canonical_text,
                "rank": h.rank,
                "score": h.score,
            }
            for h in dense_hits
        ],
        fused_hits=[
            {
                "unit_id": f.unit_id,
                "group_id": f.group_id,
                "revision_id": f.revision_id,
                "claim_id": f.claim_id,
                "evidence_ids": list(f.evidence_ids),
                "canonical_text": f.canonical_text,
                "rrf_score": round(f.rrf_score, 6),
                "bm25_rank": f.bm25_rank,
                "dense_rank": f.dense_rank,
            }
            for f in fused
        ],
        reranked_hits=[
            {
                "unit_id": r.unit_id,
                "group_id": r.group_id,
                "revision_id": r.revision_id,
                "claim_id": r.claim_id,
                "evidence_ids": list(r.evidence_ids),
                "canonical_text": r.canonical_text,
                "rerank_score": r.rerank_score,
            }
            for r in selected_reps
        ],
        selected_groups=groups,
        degraded=degraded,
        bm25_ms=bm25_ms,
        dense_ms=dense_ms,
        rrf_ms=rrf_ms,
        rerank_ms=rerank_ms,
        expand_ms=expand_ms,
    )
