"""词典简称歧义解析：查询时刻生效窗过滤 + 问句作业指向识别。

业务背景：同一个仓库简称（如“拼箱掏箱单”）在词典中可能映射到两项作业
（保税仓拼箱分拨核注清单 / 一般贸易散货出库单）。本模块在**查询时刻**
（``at``）上做三件事：

1. 按半开生效窗 ``[eff_start, eff_end)`` 过滤释义，晚于查询时刻生效的
   释义标记为 ``CST_RULE_FUTURE_EFFECTIVE``，绝不进入召回扩展词；
2. 识别当前问句（或多轮历史）是否显式写出了某一项作业的规范名或独有
   词片，给出作业锚点（anchor），供召回排序做首条引文保护；
3. 保留同一简称下全部“在查询时刻说得通”的有效释义，供上层在处置冲突
   时输出分作业答复，而不是在词典层悄悄二选一。
"""

from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

from customsfaq.dialog_rewriter.contracts import (
    BondedClauseLexiconCandidate,
    BondedClauseLexiconResolution,
    BondedClauseTermRule,
)
from customsfaq.dialog_rewriter.turn_resolver import (
    _CST_TOKEN_RE,
    cst_project_nfkc_offsets,
)

CST_MODE_NO_MATCH = "CST_LEXICON_NO_MATCH"
CST_MODE_UNIQUE = "CST_LEXICON_UNIQUE"
CST_MODE_AMBIGUOUS = "CST_LEXICON_AMBIGUOUS"
CST_MODE_EXPLICIT = "CST_LEXICON_EXPLICIT_OPERATION"
CST_MODE_CONTEXT_ANCHORED = "CST_LEXICON_CONTEXT_ANCHORED"

CST_EXCLUSION_FUTURE = "CST_RULE_FUTURE_EFFECTIVE"
CST_EXCLUSION_EXPIRED = "CST_RULE_EXPIRED"

CST_ANCHOR_QUERY = "query_text"
CST_ANCHOR_HISTORY = "dialog_history"


def cst_compact_text(cst_text: str) -> str:
    """NFKC 规范化、去组合音标与全部空白后的小写紧凑文本（用于短语包含判定）。"""
    _, cst_norm, _ = cst_project_nfkc_offsets(str(cst_text or ""))
    return "".join(ch for ch in cst_norm if not ch.isspace())


def cst_rule_alias_key(cst_rule: BondedClauseTermRule) -> str:
    _, cst_norm, _ = cst_project_nfkc_offsets(cst_rule.cst_alias_src)
    return cst_norm.strip()


def cst_rule_canonical_key(cst_rule: BondedClauseTermRule) -> str:
    _, cst_norm, _ = cst_project_nfkc_offsets(cst_rule.cst_canon_dst)
    return cst_norm.strip()


def cst_rule_active_at(cst_rule: BondedClauseTermRule, cst_at: str) -> bool:
    """词典释义生效窗按左闭右开 [start, end) 判定，与授权/禁售窗口径一致。"""
    return cst_rule.cst_eff_start <= cst_at < cst_rule.cst_eff_end


def cst_exclusion_reason(cst_rule: BondedClauseTermRule, cst_at: str) -> str:
    if cst_rule.cst_eff_start > cst_at:
        return CST_EXCLUSION_FUTURE
    if cst_at >= cst_rule.cst_eff_end:
        return CST_EXCLUSION_EXPIRED
    return ""


def cst_discriminator_bigrams(cst_alias_compact: str, cst_canon_compact: str) -> Tuple[str, ...]:
    """取规范名的二字片语，并剔除简称自身已包含的片语（避免简称自匹配锚点）。"""
    cst_out: List[str] = []
    cst_seen = set()
    for cst_i in range(len(cst_canon_compact) - 1):
        cst_bg = cst_canon_compact[cst_i:cst_i + 2]
        if cst_bg in cst_seen:
            continue
        cst_seen.add(cst_bg)
        if cst_alias_compact and cst_bg in cst_alias_compact:
            continue
        cst_out.append(cst_bg)
    return tuple(cst_out)


def cst_detect_operation_anchor(
    cst_query_compact: str,
    cst_history_compact: str,
    cst_alias_compact: str,
    cst_canon_compact: str,
    cst_extra_exclude: Sequence[str] = (),
) -> Tuple[str, Tuple[str, ...]]:
    """判断问句/历史是否显式写出了该释义对应的作业。

    判定优先级：规范名完整出现 > 规范名的**作业独有**二字片语命中 >=2。
    独有片语已剔除：简称自身包含的片语，以及同一简称下其他有效释义
    规范名共有的通用片语（如“申报/规程/类仓”），避免同构作业名互相
    误锚。当前问句命中记 ``query_text``；仅多轮历史命中记
    ``dialog_history``。
    """
    if not cst_canon_compact:
        return "", ()
    cst_exclude = set(cst_extra_exclude)
    cst_bgs = [
        bg
        for bg in cst_discriminator_bigrams(cst_alias_compact, cst_canon_compact)
        if bg not in cst_exclude
    ]

    def _score(haystack: str) -> Tuple[int, List[str], bool]:
        if not haystack:
            return 0, [], False
        cst_hits = [bg for bg in cst_bgs if bg in haystack]
        cst_full = cst_canon_compact in haystack
        return len(set(cst_hits)), cst_hits, cst_full

    cst_q_score, cst_q_hits, cst_q_full = _score(cst_query_compact)
    if cst_q_full or cst_q_score >= 2:
        return CST_ANCHOR_QUERY, tuple(sorted(set(cst_q_hits)) or (cst_canon_compact,))

    cst_h_score, cst_h_hits, cst_h_full = _score(cst_history_compact)
    if cst_h_full or cst_h_score >= 2:
        return CST_ANCHOR_HISTORY, tuple(sorted(set(cst_h_hits)) or (cst_canon_compact,))

    return "", ()


def cst_find_matched_alias_keys(cst_query: str, cst_alias_keys: Sequence[str]) -> Tuple[str, ...]:
    """复刻改写器的 token 精确 + 最长键子串匹配，返回问句实际命中的简称键。"""
    _, cst_norm_txt, _ = cst_project_nfkc_offsets(cst_query)
    cst_keys = sorted({k for k in cst_alias_keys if k}, key=lambda k: (-len(k), k))
    cst_matched: List[str] = []
    cst_seen = set()
    for cst_m in _CST_TOKEN_RE.finditer(cst_norm_txt):
        cst_tn = cst_m.group(0)
        cst_hit = cst_tn if cst_tn in cst_keys else None
        if cst_hit is None:
            for cst_sk in cst_keys:
                if cst_sk in cst_tn:
                    cst_hit = cst_sk
                    break
        if cst_hit and cst_hit not in cst_seen:
            cst_seen.add(cst_hit)
            cst_matched.append(cst_hit)
    return tuple(cst_matched)


def cst_resolve_lexicon(
    cst_rules: Sequence[BondedClauseTermRule],
    cst_query: str,
    cst_at: str,
    cst_history: Optional[Sequence[str]] = None,
) -> BondedClauseLexiconResolution:
    """生成查询时刻的词典歧义解析结果（纯函数，不触库）。"""
    cst_alias_map: Dict[str, List[BondedClauseTermRule]] = {}
    for cst_rule in cst_rules:
        cst_key = cst_rule_alias_key(cst_rule)
        if cst_key:
            cst_alias_map.setdefault(cst_key, []).append(cst_rule)

    cst_matched = cst_find_matched_alias_keys(cst_query, tuple(cst_alias_map.keys()))
    cst_q_compact = cst_compact_text(cst_query)
    cst_hist_compact = cst_compact_text(" ".join(list(cst_history or ())[-3:]))

    # 问句也可能不出现简称、直接写出某条释义的规范名；此时同样视为作业
    # 显式锚定，并把该简称下的全部释义纳入解析。
    cst_direct_alias_keys: List[str] = []
    cst_direct_rule_ids = set()
    for cst_key, cst_rules_for_alias in cst_alias_map.items():
        for cst_rule in cst_rules_for_alias:
            cst_cn = cst_rule_canonical_key(cst_rule)
            if cst_rule_active_at(cst_rule, cst_at) and cst_cn and cst_cn in cst_q_compact:
                cst_direct_rule_ids.add(cst_rule.cst_rule_id)
                if cst_key not in cst_direct_alias_keys:
                    cst_direct_alias_keys.append(cst_key)

    cst_process_keys: List[str] = []
    for cst_key in (*cst_matched, *cst_direct_alias_keys):
        if cst_key not in cst_process_keys:
            cst_process_keys.append(cst_key)

    cst_candidates: List[BondedClauseLexiconCandidate] = []
    cst_candidate_rule_ids = set()
    cst_recall_terms: List[str] = []
    cst_term_seen = set()
    cst_anchored_groups: List[str] = []
    cst_anchor_seen_groups = set()

    for cst_alias_key in cst_process_keys:
        cst_alias_rules = sorted(
            cst_alias_map[cst_alias_key],
            key=lambda r: (-int(r.cst_rule_prio), r.cst_rule_id),
        )
        # 同一简称下“查询时刻有效”的兄弟释义共有片语视为非区分性片语，
        # 锚点判定时从每条候选的独有片语中剔除。
        cst_active_siblings = [
            r for r in cst_alias_rules if cst_rule_active_at(r, cst_at)
        ]
        cst_bg_sets = {
            r.cst_rule_id: set(
                cst_discriminator_bigrams(cst_alias_key, cst_rule_canonical_key(r))
            )
            for r in cst_active_siblings
        }
        cst_bg_freq: Dict[str, int] = {}
        for cst_bgs in cst_bg_sets.values():
            for cst_bg in cst_bgs:
                cst_bg_freq[cst_bg] = cst_bg_freq.get(cst_bg, 0) + 1
        cst_shared_bgs = {bg for bg, n in cst_bg_freq.items() if n >= 2}

        for cst_rule in cst_alias_rules:
            if cst_rule.cst_rule_id in cst_candidate_rule_ids:
                continue
            cst_candidate_rule_ids.add(cst_rule.cst_rule_id)
            cst_canon_norm = cst_rule_canonical_key(cst_rule)
            cst_active = cst_rule_active_at(cst_rule, cst_at)
            cst_reason = "" if cst_active else cst_exclusion_reason(cst_rule, cst_at)
            cst_anchor_src, cst_anchor_terms = cst_detect_operation_anchor(
                cst_q_compact,
                cst_hist_compact,
                cst_alias_key,
                cst_canon_norm,
                cst_extra_exclude=cst_shared_bgs if cst_active else (),
            )
            # 直接完整写出规范名的规则必为问句显式锚点。
            if cst_active and cst_rule.cst_rule_id in cst_direct_rule_ids:
                cst_anchor_src = CST_ANCHOR_QUERY
                cst_anchor_terms = (cst_canon_norm,)
            cst_cand = BondedClauseLexiconCandidate(
                cst_rule_id=cst_rule.cst_rule_id,
                cst_alias_key=cst_alias_key,
                cst_source_phrase=cst_rule.cst_alias_src,
                cst_canonical=cst_rule.cst_canon_dst,
                cst_canonical_norm=cst_canon_norm,
                cst_equiv_group=cst_rule.cst_equiv_grp,
                cst_rule_prio=int(cst_rule.cst_rule_prio),
                cst_eff_start=cst_rule.cst_eff_start,
                cst_eff_end=cst_rule.cst_eff_end,
                cst_active_at=cst_active,
                cst_exclusion_reason=cst_reason,
                cst_anchor_source=cst_anchor_src,
                cst_anchor_terms=cst_anchor_terms,
            )
            cst_candidates.append(cst_cand)
            if cst_active and cst_canon_norm and cst_canon_norm not in cst_term_seen:
                cst_term_seen.add(cst_canon_norm)
                cst_recall_terms.append(cst_canon_norm)
            if cst_anchor_src and cst_active:
                cst_gk = cst_cand.cst_group_key
                if cst_gk not in cst_anchor_seen_groups:
                    cst_anchor_seen_groups.add(cst_gk)
                    cst_anchored_groups.append(cst_gk)

    cst_active_cands = [c for c in cst_candidates if c.cst_active_at]
    cst_group_keys = {c.cst_group_key for c in cst_active_cands}
    cst_query_anchored = [c for c in cst_active_cands if c.cst_anchor_source == CST_ANCHOR_QUERY]
    cst_history_anchored = [
        c for c in cst_active_cands if c.cst_anchor_source == CST_ANCHOR_HISTORY
    ]

    if cst_query_anchored:
        cst_mode = CST_MODE_EXPLICIT
    elif cst_history_anchored:
        cst_mode = CST_MODE_CONTEXT_ANCHORED
    elif not cst_process_keys or not cst_active_cands:
        cst_mode = CST_MODE_NO_MATCH
    elif len(cst_group_keys) >= 2:
        cst_mode = CST_MODE_AMBIGUOUS
    else:
        cst_mode = CST_MODE_UNIQUE

    cst_primary_id = ""
    if cst_active_cands:
        cst_primary_pool = cst_query_anchored or cst_history_anchored or cst_active_cands
        cst_primary = sorted(
            cst_primary_pool, key=lambda c: (-c.cst_rule_prio, c.cst_rule_id)
        )[0]
        cst_primary_id = cst_primary.cst_rule_id

    return BondedClauseLexiconResolution(
        cst_at=cst_at,
        cst_matched_aliases=tuple(cst_matched),
        cst_candidates=tuple(cst_candidates),
        cst_recall_terms=tuple(cst_recall_terms),
        cst_mode=cst_mode,
        cst_anchored_group_keys=tuple(cst_anchored_groups),
        cst_primary_rule_id=cst_primary_id,
    )


def cst_build_anchor_primary_map(
    cst_rules: Sequence[BondedClauseTermRule],
    cst_resolution: BondedClauseLexiconResolution,
) -> Dict[str, BondedClauseTermRule]:
    """在按优先级选出的基础映射上，用问句作业锚点覆盖对应简称的首选释义。

    返回 ``alias_key -> rule`` 映射，供字符区间改写器使用；无锚点时与
    ``cst_select_best_rules`` 的优先级结果完全一致。
    """
    from customsfaq.dialog_rewriter.turn_resolver import cst_select_best_rules

    cst_map = dict(cst_select_best_rules(cst_rules, cst_resolution.cst_at))
    cst_rule_by_id = {r.cst_rule_id: r for r in cst_rules}
    cst_anchor_by_alias: Dict[str, List[BondedClauseLexiconCandidate]] = {}
    for cst_cand in cst_resolution.cst_candidates:
        if cst_cand.cst_active_at and cst_cand.cst_anchor_source:
            cst_anchor_by_alias.setdefault(cst_cand.cst_alias_key, []).append(cst_cand)
    for cst_alias_key, cst_cands in cst_anchor_by_alias.items():
        cst_chosen = sorted(cst_cands, key=lambda c: (-c.cst_rule_prio, c.cst_rule_id))[0]
        cst_rule = cst_rule_by_id.get(cst_chosen.cst_rule_id)
        if cst_rule is not None:
            cst_map[cst_alias_key] = cst_rule
    return cst_map
