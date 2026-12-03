"""词典歧义驱动的召回排序保护。

在 M4 双路 RRF 融合结果之上做一层**作业感知重排**（仅编排管道调用，
不改变 M4 单元测试直接使用的原始 RRF 顺序与分数）：

- 问句显式锚定某一项作业（``CST_LEXICON_EXPLICIT_OPERATION``，或多轮
  历史明确指向）时，把该作业分组的候选整体前置，并按“是否命中申报时限
  类意图”做组内精排，保证别的作业条文不可能反超成为首条引文；
- 简称两释义都说得通且无锚点时，按作业分组做代表优先的多样性排序，
  让每项作业最贴合所问时限意图的条文都进入前排，供合成层分作业答复。
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Dict, List, Optional, Sequence, Tuple

from customsfaq.clause_corpus.contracts import BondedClauseCatalogItem
from customsfaq.dialog_rewriter.ambiguity import (
    CST_MODE_AMBIGUOUS,
    CST_MODE_CONTEXT_ANCHORED,
    CST_MODE_EXPLICIT,
    cst_compact_text,
)
from customsfaq.dialog_rewriter.contracts import BondedClauseLexiconResolution
from customsfaq.passage_retriever.contracts import BondedClauseRecallHit, BondedClauseRecallResult

# 申报时限类意图线索（出现在标题/标签即视为强意图匹配）。
_CST_DEADLINE_CUES: Tuple[str, ...] = (
    "申报时限",
    "办理时限",
    "申报时间",
    "时限",
    "期限",
    "截止时间",
    "截止",
    "时效要求",
    "时效",
)

# 中文/阿拉伯数字 + 时间单位的时限表达式。
_CST_TIME_EXPR_RE = re.compile(
    r"(\d+|[一二两三四五六七八九十百千]+)\s*(个?工作日|工作日|小时|分钟|日|天)"
)

CST_GUARD_ANCHOR_PIN = "CST_OPERATION_ANCHOR_PIN"
CST_GUARD_DIVERSITY = "CST_OPERATION_DIVERSITY"


def cst_clause_operation_group(
    clause_doc: BondedClauseCatalogItem,
    resolution: Optional[BondedClauseLexiconResolution],
) -> str:
    """把一条目录条文关联到词典释义对应的作业分组键。

    关联优先级：``extra_meta.operation_group/equiv_group`` 显式声明 >
    标题+标签包含某有效释义规范名 > ``extra_meta.operation_label`` 包含。
    无法关联时返回空串（归入未分组）。
    """
    if resolution is None:
        return ""
    cst_cands = [c for c in resolution.cst_candidates if c.cst_active_at]
    cst_meta_group = str(
        clause_doc.cst_meta.get("operation_group")
        or clause_doc.cst_meta.get("equiv_group")
        or ""
    ).strip().lower()
    if cst_meta_group:
        for cst_cand in cst_cands:
            if cst_cand.cst_group_key == cst_meta_group or (
                cst_cand.cst_equiv_group and cst_cand.cst_equiv_group.lower() == cst_meta_group
            ):
                return cst_cand.cst_group_key

    cst_title_tags = cst_compact_text(
        f"{clause_doc.clause_title} {' '.join(clause_doc.cst_tags)}"
    )
    for cst_cand in cst_cands:
        cst_cn = cst_cand.cst_canonical_norm
        if cst_cn and cst_cn in cst_title_tags:
            return cst_cand.cst_group_key

    cst_label = cst_compact_text(str(clause_doc.cst_meta.get("operation_label", "")))
    if cst_label:
        for cst_cand in cst_cands:
            cst_cn = cst_cand.cst_canonical_norm
            if cst_cn and (cst_cn in cst_label or cst_label in cst_cn):
                return cst_cand.cst_group_key
    return ""


def cst_aspect_bucket(clause_doc: BondedClauseCatalogItem) -> int:
    """评估条文与“申报时限”意图的贴合档位：2=标题/标签直指时限；1=正文含时限表达；0=其他。"""
    cst_title_tags = cst_compact_text(
        f"{clause_doc.clause_title} {' '.join(clause_doc.cst_tags)}"
    )
    if any(cst_cue in cst_title_tags for cst_cue in _CST_DEADLINE_CUES):
        return 2
    cst_pass = cst_compact_text(str(clause_doc.cst_meta.get("passage", "")))
    if _CST_TIME_EXPR_RE.search(cst_pass):
        return 1
    return 0


def _cst_sort_key(
    cst_entry: Tuple[BondedClauseRecallHit, str, int],
) -> Tuple[int, float, str]:
    cst_hit, _gk, cst_bucket = cst_entry
    return (-cst_bucket, -cst_hit.cst_rrf, cst_hit.clause_id)


def cst_apply_operation_guard(
    cst_recall: BondedClauseRecallResult,
    cst_resolution: Optional[BondedClauseLexiconResolution],
    cst_items: Sequence[BondedClauseCatalogItem],
) -> BondedClauseRecallResult:
    """对 RRF 候选施加作业锚点保护 / 歧义多样性重排，返回新的召回结果。"""
    if not cst_recall.cst_hits or cst_resolution is None:
        return cst_recall

    cst_imap = {it.clause_id: it for it in cst_items}
    cst_annotated: List[Tuple[BondedClauseRecallHit, str, int]] = []
    for cst_hit in cst_recall.cst_hits:
        cst_item = cst_imap.get(cst_hit.clause_id)
        if cst_item is None:
            cst_annotated.append((cst_hit, "", 0))
            continue
        cst_group = cst_clause_operation_group(cst_item, cst_resolution)
        cst_bucket = cst_aspect_bucket(cst_item)
        cst_annotated.append((cst_hit, cst_group, cst_bucket))

    cst_trace = list(cst_recall.cst_trace)
    cst_anchored = tuple(cst_resolution.cst_anchored_group_keys)
    cst_pin_group = (
        cst_anchored[0]
        if len(cst_anchored) == 1
        and cst_resolution.cst_mode in (CST_MODE_EXPLICIT, CST_MODE_CONTEXT_ANCHORED)
        else ""
    )
    cst_pinned = [x for x in cst_annotated if cst_pin_group and x[1] == cst_pin_group]

    cst_ordered: List[Tuple[BondedClauseRecallHit, str, int, str]] = []
    if cst_pin_group and cst_pinned:
        cst_pinned_sorted = sorted(cst_pinned, key=_cst_sort_key)
        cst_others = sorted(
            [x for x in cst_annotated if x[1] != cst_pin_group], key=_cst_sort_key
        )
        for cst_x in cst_pinned_sorted:
            cst_ordered.append((cst_x[0], cst_x[1], cst_x[2], CST_GUARD_ANCHOR_PIN))
        for cst_x in cst_others:
            cst_ordered.append((cst_x[0], cst_x[1], cst_x[2], ""))
        cst_trace.append(f"cst:operation_anchor_pin:{cst_pin_group}")
    else:
        # 无唯一锚点：按作业分组，每组取意图最贴合的代表先行，保证歧义时
        # 每项作业都有机会成为前排引文；其余候选按意图档/RRF 接续。
        cst_groups: Dict[str, List[Tuple[BondedClauseRecallHit, str, int]]] = {}
        for cst_x in cst_annotated:
            cst_groups.setdefault(cst_x[1] or "__unlinked__", []).append(cst_x)
        cst_reps: List[Tuple[BondedClauseRecallHit, str, int]] = []
        for cst_gx in cst_groups.values():
            cst_gx.sort(key=_cst_sort_key)
            cst_reps.append(cst_gx[0])
        cst_reps.sort(key=_cst_sort_key)
        cst_rep_ids = {x[0].clause_id for x in cst_reps}
        cst_rest = sorted(
            [x for x in cst_annotated if x[0].clause_id not in cst_rep_ids],
            key=_cst_sort_key,
        )
        for cst_x in cst_reps:
            cst_ordered.append((cst_x[0], cst_x[1], cst_x[2], CST_GUARD_DIVERSITY))
        for cst_x in cst_rest:
            cst_ordered.append((cst_x[0], cst_x[1], cst_x[2], ""))
        if cst_resolution.cst_mode == CST_MODE_AMBIGUOUS:
            cst_trace.append("cst:ambiguous_operation_diversity_order")

    cst_new_hits: List[BondedClauseRecallHit] = []
    for cst_hit, cst_group, _bucket, cst_guard in cst_ordered:
        cst_new_hits.append(
            replace(
                cst_hit,
                cst_operation_group=cst_group,
                cst_guard_reason=cst_guard or cst_hit.cst_guard_reason,
            )
        )

    return BondedClauseRecallResult(
        cst_status=cst_recall.cst_status,
        cst_tier_used=cst_recall.cst_tier_used,
        cst_trace=tuple(cst_trace),
        cst_hits=tuple(cst_new_hits),
    )
