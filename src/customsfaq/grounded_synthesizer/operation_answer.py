"""作业感知的逐字引文答复合成与简称歧义处置说明。

当同一仓库简称在查询时刻存在多项有效释义时，本模块把前排引文按作业
分组，抽取各作业条文中的申报时限表达并比较处置是否冲突：

- 问句已写明作业（锚点）：直接给出该作业可引用的时限与逐字引文，
  并提示简称的其他释义，防止审单员误用；
- 两种释义都成立且各自有授权引文、时限处置冲突：答复逐项说明
  “哪项作业适用哪条时限 + 哪条逐字引文”，不替审单员二选一；
- 无歧义或零命中：回退到既有 ``[clause_id] 引文`` 拼接 / 拒答语义。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from customsfaq.clause_corpus.contracts import BondedClauseCatalogItem
from customsfaq.dialog_rewriter.ambiguity import (
    CST_MODE_CONTEXT_ANCHORED,
    CST_MODE_EXPLICIT,
    cst_compact_text,
)
from customsfaq.dialog_rewriter.contracts import BondedClauseLexiconResolution
from customsfaq.grounded_synthesizer.contracts import BondedClauseRankedEntry
from customsfaq.passage_retriever.operation_guard import cst_clause_operation_group

_CN_DIGIT: Dict[str, int] = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}

_CST_DEADLINE_RE = re.compile(
    r"(\d+|[一二两三四五六七八九十百千]+)\s*(个?工作日|工作日|小时|分钟|日|天)"
)
_CST_SENTENCE_RE = re.compile(r"[^。；;！!？?]+[。；;！!？?]?")
_CST_DECLARE_CUES: Tuple[str, ...] = ("申报", "报关", "报核", "核注", "放行")


@dataclass(frozen=True)
class BondedClauseDeadline:
    cst_raw: str
    cst_number: float
    cst_unit: str
    cst_hours: Optional[float]
    cst_norm_key: str

    def serialize_cst_deadline(self) -> Dict[str, Any]:
        return {
            "raw_expression": self.cst_raw,
            "number": self.cst_number,
            "unit": self.cst_unit,
            "hours": self.cst_hours,
            "norm_key": self.cst_norm_key,
        }


@dataclass(frozen=True)
class BondedClauseOperationAnswer:
    cst_answer_text: str
    cst_mode: str
    cst_conflict: bool
    cst_conflict_type: str
    cst_policy: str
    cst_payload: Dict[str, Any] = field(default_factory=dict)

    def serialize_cst_operation_answer(self) -> Dict[str, Any]:
        return dict(self.cst_payload)


def cst_parse_cn_number(cst_text: str) -> Optional[float]:
    cst_text = cst_text.strip()
    if cst_text.isdigit():
        return float(int(cst_text))
    cst_total = 0
    cst_current = 0
    cst_matched = False
    for cst_ch in cst_text:
        if cst_ch in _CN_DIGIT:
            cst_current = _CN_DIGIT[cst_ch]
            cst_matched = True
        elif cst_ch == "十":
            cst_total += (cst_current or 1) * 10
            cst_current = 0
            cst_matched = True
        elif cst_ch == "百":
            cst_total += (cst_current or 1) * 100
            cst_current = 0
            cst_matched = True
        else:
            return None
    if not cst_matched:
        return None
    return float(cst_total + cst_current)


def cst_normalize_deadline(cst_num: float, cst_unit: str) -> Tuple[Optional[float], str]:
    cst_u = cst_unit.strip()
    if cst_u in ("小时",):
        return cst_num, f"hour:{cst_num:g}"
    if cst_u == "分钟":
        cst_h = cst_num / 60.0
        return cst_h, f"hour:{cst_h:g}"
    if cst_u in ("日", "天"):
        return cst_num * 24.0, f"hour:{cst_num * 24.0:g}"
    if "工作日" in cst_u:
        return None, f"workday:{cst_num:g}"
    return None, f"other:{cst_num:g}{cst_u}"


def cst_extract_deadline(cst_text: str) -> Optional[BondedClauseDeadline]:
    """从条文/引文抽取最可能的申报时限表达；优先取含申报动作的句子。"""
    if not cst_text:
        return None
    cst_compact = cst_compact_text(cst_text)
    cst_matches = list(_CST_DEADLINE_RE.finditer(cst_compact))
    if not cst_matches:
        return None

    def _build(match: re.Match) -> BondedClauseDeadline:
        cst_raw_num, cst_unit = match.group(1), match.group(2)
        cst_num = cst_parse_cn_number(cst_raw_num)
        if cst_num is None:
            cst_num = float(re.sub(r"[^0-9.]", "", cst_raw_num) or 0)
        cst_hours, cst_key = cst_normalize_deadline(cst_num, cst_unit)
        return BondedClauseDeadline(
            cst_raw=f"{cst_raw_num}{cst_unit}",
            cst_number=cst_num,
            cst_unit=cst_unit,
            cst_hours=cst_hours,
            cst_norm_key=cst_key,
        )

    for cst_sent in _CST_SENTENCE_RE.findall(cst_compact):
        if any(cst_cue in cst_sent for cst_cue in _CST_DECLARE_CUES):
            cst_sm = _CST_DEADLINE_RE.search(cst_sent)
            if cst_sm is not None:
                return _build(cst_sm)
    return _build(cst_matches[0])


def _cst_quote_line(cst_entry: BondedClauseRankedEntry) -> str:
    return f"[{cst_entry.clause_id}] 「{cst_entry.cst_quote}」"


def cst_build_operation_answer(
    cst_resolution: Optional[BondedClauseLexiconResolution],
    cst_entries: Sequence[BondedClauseRankedEntry],
    cst_items: Sequence[BondedClauseCatalogItem],
    cst_at: str,
) -> BondedClauseOperationAnswer:
    """根据词典解析与前排引文构造分作业答复与结构化歧义说明。"""
    cst_imap = {it.clause_id: it for it in cst_items}
    cst_mode = cst_resolution.cst_mode if cst_resolution else "CST_LEXICON_NO_MATCH"

    if not cst_entries:
        cst_payload = {
            "query_at": cst_at,
            "resolution_mode": cst_mode,
            "mode": cst_mode,
            "conflict": False,
            "conflict_type": "",
            "answer_policy": "refused",
            "operations": [],
            "candidates": [],
            "excluded_definitions": (
                cst_resolution.serialize_cst_resolution().get("excluded_definitions", [])
                if cst_resolution else []
            ),
            "answer_text": "",
        }
        return BondedClauseOperationAnswer("", cst_mode, False, "", "refused", cst_payload)

    # 无简称命中（或没有解析结果）时保持既有逐字引文拼接行为。
    if cst_resolution is None or cst_mode == "CST_LEXICON_NO_MATCH":
        cst_text = " ; ".join(
            f"[{e.clause_id}] {e.cst_quote}" if e.cst_quote else f"[{e.clause_id}]"
            for e in cst_entries
        )
        cst_payload = {
            "query_at": cst_at,
            "resolution_mode": cst_mode,
            "mode": cst_mode,
            "conflict": False,
            "conflict_type": "",
            "answer_policy": "raw_citations",
            "operations": [],
            "candidates": [],
            "excluded_definitions": [],
            "answer_text": cst_text,
        }
        return BondedClauseOperationAnswer(
            cst_text, cst_mode, False, "", "raw_citations", cst_payload
        )

    cst_group_entries: Dict[str, List[BondedClauseRankedEntry]] = {}
    for cst_entry in cst_entries:
        cst_item = cst_imap.get(cst_entry.clause_id)
        cst_gk = cst_clause_operation_group(cst_item, cst_resolution) if cst_item else ""
        cst_group_entries.setdefault(cst_gk or "__unlinked__", []).append(cst_entry)

    cst_cand_by_group: Dict[str, List[Any]] = {}
    for cst_cand in cst_resolution.cst_candidates:
        if cst_cand.cst_active_at:
            cst_cand_by_group.setdefault(cst_cand.cst_group_key, []).append(cst_cand)

    cst_alias_label = (
        cst_resolution.cst_matched_aliases[0]
        if cst_resolution.cst_matched_aliases
        else (
            cst_resolution.cst_candidates[0].cst_source_phrase
            if cst_resolution.cst_candidates
            else "简称"
        )
    )

    cst_operations: List[Dict[str, Any]] = []
    cst_deadline_keys: List[str] = []
    cst_anchor_group = (
        cst_resolution.cst_anchored_group_keys[0]
        if len(cst_resolution.cst_anchored_group_keys) == 1
        else ""
    )

    def _summarize_group(cst_gk: str, cst_group_entries_list: Sequence[BondedClauseRankedEntry]) -> Dict[str, Any]:
        cst_cands = cst_cand_by_group.get(cst_gk, [])
        cst_primary_entry = cst_group_entries_list[0] if cst_group_entries_list else None
        cst_primary_item = cst_imap.get(cst_primary_entry.clause_id) if cst_primary_entry else None
        cst_deadline: Optional[BondedClauseDeadline] = None
        if cst_primary_item is not None:
            cst_deadline = cst_extract_deadline(str(cst_primary_item.cst_meta.get("passage", "")))
        if cst_deadline is None and cst_primary_entry is not None and cst_primary_entry.cst_quote:
            cst_deadline = cst_extract_deadline(cst_primary_entry.cst_quote)
        if cst_deadline is not None:
            cst_deadline_keys.append(cst_deadline.cst_norm_key)
        cst_label_cand = sorted(
            cst_cands, key=lambda c: (-c.cst_rule_prio, c.cst_rule_id)
        )[0] if cst_cands else None
        return {
            "operation_group": cst_gk,
            "canonical_phrase": cst_label_cand.cst_canonical if cst_label_cand else (
                cst_primary_entry.clause_title if cst_primary_entry else cst_gk
            ),
            "equiv_group": cst_label_cand.cst_equiv_group if cst_label_cand else "",
            "rule_ids": [c.cst_rule_id for c in cst_cands],
            "anchor_source": next(
                (c.cst_anchor_source for c in cst_cands if c.cst_anchor_source), ""
            ),
            "cited_clause_ids": [e.clause_id for e in cst_group_entries_list],
            "primary_clause_id": cst_primary_entry.clause_id if cst_primary_entry else "",
            "primary_title": cst_primary_entry.clause_title if cst_primary_entry else "",
            "verbatim_quote": cst_primary_entry.cst_quote if cst_primary_entry else "",
            "deadline": cst_deadline.serialize_cst_deadline() if cst_deadline else None,
        }

    # 先按词典候选顺序输出有候选的作业分组，再补未关联分组。
    cst_seen_groups = set()
    for cst_gk in cst_cand_by_group:
        cst_seen_groups.add(cst_gk)
        cst_operations.append(_summarize_group(cst_gk, cst_group_entries.get(cst_gk, ())))
    for cst_gk, cst_ges in cst_group_entries.items():
        if cst_gk not in cst_seen_groups:
            cst_operations.append(_summarize_group(cst_gk, cst_ges))

    cst_evidenced = [op for op in cst_operations if op["cited_clause_ids"]]
    # 事实层：各作业引文抽取到的时限是否互不相同。
    cst_deadline_conflict = len({k for k in cst_deadline_keys}) >= 2
    # 决策层：只有问句未锚定作业、两种释义“都说得通”时，冲突才构成
    # 需要答复同时说明各作业适用关系的歧义情形；显式锚定的查询已选定
    # 作业，其他作业的不同时限只作为防误用提示。
    cst_conflict = cst_deadline_conflict and cst_mode == "CST_LEXICON_AMBIGUOUS"
    cst_conflict_type = "deadline_mismatch" if cst_conflict else ""

    cst_candidate_payload = []
    for cst_cand in cst_resolution.cst_candidates:
        cst_gk = cst_cand.cst_group_key
        cst_group_ids: List[str] = []
        cst_primary_cid = ""
        for cst_op in cst_operations:
            if cst_op["operation_group"] == cst_gk:
                cst_group_ids = list(cst_op["cited_clause_ids"])
                cst_primary_cid = cst_op["primary_clause_id"]
                break
        cst_candidate_payload.append(
            {
                **cst_cand.serialize_cst_candidate(),
                "cited_clause_ids": cst_group_ids,
                "primary_clause_id": cst_primary_cid,
            }
        )

    cst_excluded_payload = cst_resolution.serialize_cst_resolution().get(
        "excluded_definitions", []
    )

    # ---- 答复正文合成 ----
    cst_lines: List[str] = []
    cst_policy = "multi_operation_compare"
    if (cst_mode == CST_MODE_EXPLICIT or cst_mode == CST_MODE_CONTEXT_ANCHORED) and cst_anchor_group:
        cst_anchor_op = next(
            (op for op in cst_operations if op["operation_group"] == cst_anchor_group),
            None,
        )
        if cst_anchor_op is not None and cst_anchor_op["cited_clause_ids"]:
            cst_policy = "direct_citable"
            cst_anchor_word = (
                "问句已明确写明该作业"
                if cst_mode == "CST_LEXICON_EXPLICIT_OPERATION"
                else "多轮上下文已明确指向该作业"
            )
            cst_dl = cst_anchor_op["deadline"]
            cst_dl_text = (
                f"申报时限为「{cst_dl['raw_expression']}」"
                if cst_dl
                else "申报时限以所附逐字引文为准"
            )
            cst_lines.append(
                f"【{cst_anchor_op['canonical_phrase']}】（词典规则 "
                f"{','.join(cst_anchor_op['rule_ids'])}，作业分组 {cst_anchor_op['operation_group']}；"
                f"{cst_anchor_word}，召回首条引文已锁定该作业）"
            )
            cst_lines.append(f"适用时限：{cst_dl_text}。")
            cst_lines.append(
                f"可引用规程条文 {cst_anchor_op['primary_clause_id']}："
                f"「{cst_anchor_op['verbatim_quote']}」"
            )
            cst_other_ops = [
                op for op in cst_evidenced
                if op["operation_group"] != cst_anchor_group
            ]
            cst_other_active = [
                op for op in cst_operations
                if op["operation_group"] != cst_anchor_group
            ]
            for cst_op in cst_other_active:
                cst_dl2 = cst_op["deadline"]
                cst_dl2_text = cst_dl2["raw_expression"] if cst_dl2 else "见其引文"
                if cst_op["cited_clause_ids"]:
                    cst_lines.append(
                        f"提示：简称“{cst_alias_label}”在查询时刻 {cst_at} 还对应作业"
                        f"「{cst_op['canonical_phrase']}」（规则 {','.join(cst_op['rule_ids'])}，"
                        f"时限 {cst_dl2_text}，条文 {cst_op['primary_clause_id']}）；"
                        f"若实际办理的是该项作业，须改用对应时限申报，切勿按本答复时限混用。"
                    )
                else:
                    cst_lines.append(
                        f"提示：简称“{cst_alias_label}”在查询时刻 {cst_at} 还对应作业"
                        f"「{cst_op['canonical_phrase']}」（规则 {','.join(cst_op['rule_ids'])}），"
                        f"但当前授权/分区范围内没有可引用条文，未纳入本次时限结论。"
                    )
        else:
            cst_policy = "multi_operation_compare"
            cst_lines.append(
                f"问句指向的作业分组 {cst_anchor_group} 在当前授权与查询时刻下"
                f"没有可引用条文；以下为同简称其他有效释义的检索结果，请核对实际作业。"
            )
            cst_lines.extend(
                _cst_format_operation_line(cst_op, cst_alias_label, cst_at, cst_conflict)
                for cst_op in cst_evidenced
            )
    else:
        # 无唯一锚点：两种（或多种）释义都说得通。
        cst_policy = "multi_operation_compare" if len(cst_evidenced) >= 2 else "single_evidence"
        if cst_conflict:
            cst_lines.append(
                f"简称“{cst_alias_label}”在查询时刻 {cst_at} 有 {len(cst_evidenced)} 项均有效、"
                f"且均有授权逐字引文支撑的作业释义；两项作业的申报时限处置不一致，"
                f"须按实际办理的作业分别适用，不能互相套用："
            )
        else:
            cst_lines.append(
                f"简称“{cst_alias_label}”在查询时刻 {cst_at} 对应 {len(cst_evidenced)} 项有效作业释义，"
                f"各自适用条文如下，请按实际作业核对："
            )
        for cst_i, cst_op in enumerate(cst_evidenced, start=1):
            cst_lines.append(
                _cst_format_operation_line(cst_op, cst_alias_label, cst_at, cst_conflict, cst_i)
            )
        if cst_conflict:
            cst_lines.append(
                "审单提示：请先确认本次申报对应的实际作业（拼箱分拨核注清单 / 一般贸易散货出库单等），"
                "再采用上述对应时限与引文；在作业未明确前不要任选一条时限申报。"
            )

    cst_answer_text = "\n".join(cst_lines)
    cst_payload: Dict[str, Any] = {
        "query_at": cst_at,
        "alias": cst_alias_label,
        "matched_aliases": list(cst_resolution.cst_matched_aliases),
        "resolution_mode": cst_mode,
        "mode": cst_mode,
        "ambiguous": cst_mode == "CST_LEXICON_AMBIGUOUS",
        "requires_operation_choice": (
            cst_mode == "CST_LEXICON_AMBIGUOUS" and len(cst_evidenced) >= 2
        ),
        "anchored_operation_group": cst_anchor_group,
        "conflict": cst_conflict,
        "conflict_type": cst_conflict_type,
        "deadline_conflict_fact": cst_deadline_conflict,
        "answer_policy": cst_policy,
        "operations": cst_operations,
        "candidates": cst_candidate_payload,
        "excluded_definitions": cst_excluded_payload,
        "answer_text": cst_answer_text,
        "answer": cst_answer_text,
    }
    return BondedClauseOperationAnswer(
        cst_answer_text=cst_answer_text,
        cst_mode=cst_mode,
        cst_conflict=cst_conflict,
        cst_conflict_type=cst_conflict_type,
        cst_policy=cst_policy,
        cst_payload=cst_payload,
    )


def _cst_format_operation_line(
    cst_op: Dict[str, Any],
    cst_alias_label: str,
    cst_at: str,
    cst_conflict: bool,
    cst_index: Optional[int] = None,
) -> str:
    cst_dl = cst_op.get("deadline")
    cst_dl_text = f"申报时限：{cst_dl['raw_expression']}" if cst_dl else "申报时限：以引文为准"
    cst_head = f"作业{cst_index}：" if cst_index else "作业："
    cst_line = (
        f"{cst_head}「{cst_op['canonical_phrase']}」"
        f"（词典规则 {','.join(cst_op['rule_ids'])}，分组 {cst_op['operation_group']}，"
        f"查询时刻 {cst_at} 有效）——适用作业：{cst_op['canonical_phrase']}。"
        f"{cst_dl_text}。"
        f"逐字引文 [{cst_op['primary_clause_id']}]：「{cst_op['verbatim_quote']}」"
    )
    return cst_line
