"""仓库简称多作业歧义治理测试。

覆盖任务要求的三条验收线：

1. 问句写明要查哪项作业时，作业锚点保护排序，别的作业条文不得反超成为
   首条引文（``tests`` 中以 CST-1307 一般贸易散货出库 / CST-1301 拼箱
   分拨核注清单 两个冲突时限作业对拍）；
2. 晚于查询时刻生效的词典释义按半开时间窗剔除，其规范名不进入召回扩展
   词、其作业条文不进入引文；
3. 两种释义都成立且引文时限处置冲突时，``grounded_answer`` 与
   ``disambiguation`` 逐项说明各作业适用的时限与逐字引文。

另含纯函数解析、自定义别名端到端（经词典/目录写接口）与 HTTP/CLI 契约测试。
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from customsfaq.cli import run_cst_cli
from customsfaq.db_store import CustomsRagLedger
from customsfaq.dialog_rewriter.ambiguity import (
    CST_EXCLUSION_FUTURE,
    cst_resolve_lexicon,
)
from customsfaq.dialog_rewriter.contracts import BondedClauseTermRule
from customsfaq.http_app import create_cst_http_server
from customsfaq.pipeline import CustomsQaPipeline
from customsfaq.seed_loader import load_cst_baseline_seed

AT = "2026-12-02T10:00:00Z"
LATE_AT = "2026-12-21T10:00:00Z"
ZONE = "洋山保税区"
USER = "broker-01"

ALIAS = "拼箱掏箱单"
LCL_CANON = "保税仓拼箱分拨核注清单"
BULK_CANON = "一般贸易散货出库单"
CB_CANON = "保税仓跨境电商拼箱直提作业规程"


class TestLexiconAmbiguityResolver(unittest.TestCase):
    """纯函数层：时间窗过滤、锚点识别与歧义模式。"""

    def _rules(self) -> list[BondedClauseTermRule]:
        return [
            BondedClauseTermRule("Q-01", ALIAS, LCL_CANON, 24, "cus-lcl",
                                 "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z"),
            BondedClauseTermRule("Q-02", ALIAS, BULK_CANON, 5, "cus-bulk",
                                 "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z"),
            BondedClauseTermRule("Q-04", ALIAS, CB_CANON, 99, "cus-crossborder",
                                 "2026-12-20T00:00:00Z", "2027-03-01T00:00:00Z"),
        ]

    def test_future_definition_excluded_at_query_time(self) -> None:
        res = cst_resolve_lexicon(self._rules(), f"{ALIAS} 申报时限", AT)
        by_id = {c.cst_rule_id: c for c in res.cst_candidates}
        self.assertTrue(by_id["Q-01"].cst_active_at)
        self.assertTrue(by_id["Q-02"].cst_active_at)
        self.assertFalse(by_id["Q-04"].cst_active_at)
        self.assertEqual(by_id["Q-04"].cst_exclusion_reason, CST_EXCLUSION_FUTURE)
        # 未来释义的规范名不得进入召回扩展词。
        self.assertNotIn(CB_CANON, res.cst_recall_terms)
        self.assertIn(LCL_CANON, res.cst_recall_terms)
        self.assertIn(BULK_CANON, res.cst_recall_terms)
        self.assertEqual(res.cst_mode, "CST_LEXICON_AMBIGUOUS")
        self.assertEqual(res.cst_anchored_group_keys, ())

    def test_half_open_window_boundaries(self) -> None:
        rules = self._rules()
        # 起点精确时刻生效（左闭）。
        at_start = "2026-12-20T00:00:00Z"
        res_start = cst_resolve_lexicon(rules, f"{ALIAS} 申报时限", at_start)
        q04_start = next(c for c in res_start.cst_candidates if c.cst_rule_id == "Q-04")
        self.assertTrue(q04_start.cst_active_at)
        # 终点精确时刻释放（右开），Q-01/Q-02 窗终点 2027-01-01。
        at_end = "2027-01-01T00:00:00Z"
        res_end = cst_resolve_lexicon(rules, f"{ALIAS} 申报时限", at_end)
        q01_end = next(c for c in res_end.cst_candidates if c.cst_rule_id == "Q-01")
        self.assertFalse(q01_end.cst_active_at)
        self.assertEqual(q01_end.cst_exclusion_reason, "CST_RULE_EXPIRED")

    def test_explicit_operation_anchor_detects_either_branch(self) -> None:
        rules = self._rules()
        bulk_q = f"{ALIAS} 一般贸易散货出库 申报时限"
        res_bulk = cst_resolve_lexicon(rules, bulk_q, AT)
        self.assertEqual(res_bulk.cst_mode, "CST_LEXICON_EXPLICIT_OPERATION")
        self.assertEqual(res_bulk.cst_anchored_group_keys, ("cus-bulk",))
        bulk_cand = next(c for c in res_bulk.cst_candidates if c.cst_rule_id == "Q-02")
        self.assertEqual(bulk_cand.cst_anchor_source, "query_text")

        lcl_q = f"{ALIAS} {LCL_CANON} 申报时限"
        res_lcl = cst_resolve_lexicon(rules, lcl_q, AT)
        self.assertEqual(res_lcl.cst_mode, "CST_LEXICON_EXPLICIT_OPERATION")
        self.assertEqual(res_lcl.cst_anchored_group_keys, ("cus-lcl",))

    def test_history_canonical_phrase_acts_as_context_anchor(self) -> None:
        res = cst_resolve_lexicon(
            self._rules(),
            f"{ALIAS} 拆箱申报时限",
            AT,
            cst_history=[f"{LCL_CANON}怎么报"],
        )
        self.assertEqual(res.cst_mode, "CST_LEXICON_CONTEXT_ANCHORED")
        self.assertEqual(res.cst_anchored_group_keys, ("cus-lcl",))


class _PipelineHarness(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "lexicon_ambiguity.sqlite3"
        self.store = CustomsRagLedger(self.db_path)
        load_cst_baseline_seed(self.store.connection)
        self.pipe = CustomsQaPipeline(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def ask(self, query: str, at: str = AT, zone: str = ZONE,
            user_id: Optional[str] = USER, history: Optional[list[str]] = None,
            limit: int = 5) -> Dict[str, Any]:
        return self.pipe.execute_cst_query(
            query_text=query, at=at, zone=zone, limit=limit,
            user_id=user_id, history=history,
        )


class TestExplicitOperationRankingProtection(_PipelineHarness):
    """验收线 1：问句写明作业时，目标作业条文必须是首条引文。"""

    def test_explicit_bulk_query_first_citation_is_bulk_deadline_clause(self) -> None:
        res = self.ask(f"{ALIAS} 一般贸易散货出库 申报时限")
        self.assertEqual(res["outcome_code"], "CST_OK")
        self.assertGreaterEqual(len(res["cited_passages"]), 1)
        first = res["cited_passages"][0]
        self.assertEqual(first["clause_id"], "CST-1307")
        self.assertIn("六小时", first["citation"]["quote"])
        # 排序保护轨迹与召回首位分组一致。
        self.assertEqual(res["recall"]["hits"][0]["clause_id"], "CST-1307")
        self.assertEqual(res["recall"]["hits"][0]["operation_group"], "cus-bulk")
        self.assertEqual(res["recall"]["hits"][0]["ranking_guard"], "CST_OPERATION_ANCHOR_PIN")
        # 别的作业条文可以在后排，但不得占据首条。
        order = [c["clause_id"] for c in res["cited_passages"]]
        self.assertIn("CST-1301", order)
        self.assertLess(order.index("CST-1307"), order.index("CST-1301"))
        dg = res["disambiguation"]
        self.assertEqual(dg["resolution_mode"], "CST_LEXICON_EXPLICIT_OPERATION")
        self.assertEqual(dg["anchored_operation_group"], "cus-bulk")
        self.assertIn(BULK_CANON, res["grounded_answer"])
        self.assertIn("六小时", res["grounded_answer"])

    def test_explicit_lcl_query_first_citation_is_lcl_deadline_clause(self) -> None:
        res = self.ask(f"{ALIAS} {LCL_CANON} 申报时限")
        first = res["cited_passages"][0]
        self.assertEqual(first["clause_id"], "CST-1301")
        self.assertIn("二十四小时", first["citation"]["quote"])
        self.assertEqual(res["recall"]["hits"][0]["operation_group"], "cus-lcl")
        order = [c["clause_id"] for c in res["cited_passages"]]
        self.assertLess(order.index("CST-1301"), order.index("CST-1307"))
        self.assertIn(LCL_CANON, res["grounded_answer"])
        self.assertIn("二十四小时", res["grounded_answer"])
        # 答复必须提示另一项作业的冲突时限，防止错申报。
        self.assertIn(BULK_CANON, res["grounded_answer"])
        self.assertIn("六小时", res["grounded_answer"])

    def test_history_anchored_normal_query_fixes_overflow_overtake(self) -> None:
        """回归：原基线问句中溢出件条文 CST-1302 曾以 RRF+IPS 反超时限条文 CST-1301。"""
        res = self.ask(
            f"{ALIAS} 拆箱申报时限",
            history=[f"{LCL_CANON}怎么报"],
        )
        order = [c["clause_id"] for c in res["cited_passages"]]
        self.assertEqual(order[0], "CST-1301")
        self.assertLess(order.index("CST-1301"), order.index("CST-1302"))
        self.assertIn("二十四小时", res["grounded_answer"])

    def test_canonical_only_query_without_alias_still_pins(self) -> None:
        """问句直接写规范名（未出现简称）时同样识别作业锚点并锁定首条引文。"""
        res = self.ask(f"{BULK_CANON} 申报时限")
        self.assertEqual(res["cited_passages"][0]["clause_id"], "CST-1307")
        self.assertEqual(
            res["disambiguation"]["resolution_mode"],
            "CST_LEXICON_EXPLICIT_OPERATION",
        )
        self.assertIn("六小时", res["grounded_answer"])
        self.assertNotIn("简称“简称”", res["grounded_answer"])

    def test_partial_distinctive_fragment_anchors_bulk(self) -> None:
        """只写作业独有词片“散货出库”也应锚定一般贸易散货作业。"""
        res = self.ask(f"{ALIAS} 散货出库 时限")
        self.assertEqual(res["cited_passages"][0]["clause_id"], "CST-1307")
        self.assertEqual(
            res["disambiguation"]["anchored_operation_group"], "cus-bulk"
        )

    def test_query_naming_both_operations_lists_both_deadlines(self) -> None:
        res = self.ask(f"{ALIAS} {LCL_CANON} {BULK_CANON} 申报时限")
        self.assertEqual(
            res["disambiguation"]["resolution_mode"],
            "CST_LEXICON_EXPLICIT_OPERATION",
        )
        answer = res["grounded_answer"]
        self.assertIn(LCL_CANON, answer)
        self.assertIn(BULK_CANON, answer)
        self.assertIn("二十四小时", answer)
        self.assertIn("六小时", answer)


class TestFutureEffectiveDefinitionGating(_PipelineHarness):
    """验收线 2：晚于查询时刻生效的释义不进入召回。"""

    def test_future_rule_absent_from_recall_at_early_time(self) -> None:
        res = self.ask(f"{ALIAS} 申报时限", history=[])
        qa = res["query_analysis"]
        resolution = qa["lexicon_resolution"]
        excluded_ids = {c["rule_id"] for c in resolution["excluded_definitions"]}
        self.assertIn("Q-04", excluded_ids)
        q04 = next(c for c in resolution["excluded_definitions"] if c["rule_id"] == "Q-04")
        self.assertEqual(q04["exclusion_reason"], CST_EXCLUSION_FUTURE)
        # 未来释义规范名既不在扩展词，也不在答复/引文中。
        self.assertNotIn(CB_CANON, qa["expanded_terms"])
        cited_ids = {c["clause_id"] for c in res["cited_passages"]}
        self.assertNotIn("CST-1309", cited_ids)
        self.assertNotIn("跨境电商", res["grounded_answer"])
        self.assertNotIn("十二小时", res["grounded_answer"])

    def test_future_rule_enters_recall_after_effective_time(self) -> None:
        res = self.ask(f"{ALIAS} 申报时限", at=LATE_AT, history=[])
        resolution = res["query_analysis"]["lexicon_resolution"]
        active_ids = {c["rule_id"] for c in resolution["candidates"] if c["active_at_query"]}
        self.assertIn("Q-04", active_ids)
        self.assertIn(CB_CANON, res["query_analysis"]["expanded_terms"])
        cited_ids = [c["clause_id"] for c in res["cited_passages"]]
        self.assertIn("CST-1309", cited_ids)
        self.assertIn(CB_CANON, res["grounded_answer"])
        self.assertIn("十二小时", res["grounded_answer"])


class TestAmbiguousConflictingOperationsAnswer(_PipelineHarness):
    """验收线 3：两释义均成立且处置冲突时，答复分作业说明适用时限。"""

    def test_bare_alias_query_reports_both_operations_and_conflicting_deadlines(self) -> None:
        res = self.ask(f"{ALIAS} 申报时限", history=[])
        dg = res["disambiguation"]
        self.assertEqual(dg["resolution_mode"], "CST_LEXICON_AMBIGUOUS")
        self.assertTrue(dg["conflict"])
        self.assertEqual(dg["conflict_type"], "deadline_mismatch")
        self.assertEqual(dg["answer_policy"], "multi_operation_compare")

        answer = res["grounded_answer"]
        # 两项作业的规范名、各自时限与条文号都必须出现在答复中。
        self.assertIn(LCL_CANON, answer)
        self.assertIn(BULK_CANON, answer)
        self.assertIn("二十四小时", answer)
        self.assertIn("六小时", answer)
        self.assertIn("CST-1301", answer)
        self.assertIn("CST-1307", answer)
        # 答复必须显式说明各自适用的作业，而不是只给一个时限。
        self.assertIn("适用作业", answer)
        self.assertIn("实际办理的作业", answer)

        ops = {op["operation_group"]: op for op in dg["operations"] if op["cited_clause_ids"]}
        self.assertIn("cus-lcl", ops)
        self.assertIn("cus-bulk", ops)
        self.assertEqual(ops["cus-lcl"]["primary_clause_id"], "CST-1301")
        self.assertEqual(ops["cus-bulk"]["primary_clause_id"], "CST-1307")
        self.assertEqual(ops["cus-lcl"]["deadline"]["norm_key"], "hour:24")
        self.assertEqual(ops["cus-bulk"]["deadline"]["norm_key"], "hour:6")

        cited_ids = {c["clause_id"] for c in res["cited_passages"]}
        self.assertTrue({"CST-1301", "CST-1307"} <= cited_ids)
        # 歧义排序轨迹保留多样性代表优先。
        self.assertIn(
            "cst:ambiguous_operation_diversity_order",
            res["recall"]["relaxation_trace"],
        )


class TestDataDrivenCustomAliasScenario(_PipelineHarness):
    """不依赖种子专属 ID：经词典/目录写接口构造一对冲突作业，验证通用机制。"""

    def _publish_two_operations(self) -> None:
        self.pipe.upsert_cst_lexicon_rule(
            {
                "rule_id": "L-CUST-A",
                "source": "港区通简称",
                "canonical": "甲类仓入库申报规程",
                "priority": 10,
                "equiv_group": "grp-a",
                "eff_start": "2026-01-01T00:00:00Z",
                "eff_end": "2027-01-01T00:00:00Z",
            },
            AT,
        )
        self.pipe.upsert_cst_lexicon_rule(
            {
                "rule_id": "L-CUST-B",
                "source": "港区通简称",
                "canonical": "乙类仓出库申报规程",
                "priority": 8,
                "equiv_group": "grp-b",
                "eff_start": "2026-01-01T00:00:00Z",
                "eff_end": "2027-01-01T00:00:00Z",
            },
            AT,
        )
        rows = [
            {
                "item_id": "CST-TA",
                "title": "甲类仓入库申报规程 入库时限条款",
                "zone": ZONE,
                "code": "CUST-A-01",
                "tags": ["甲类仓入库申报规程", "入库", "申报时限"],
                "base_metric": 0.9,
                "base_score": 0.9,
                "exposure_pos": 1,
                "is_new": False,
                "passage": "甲类仓货物入库后须在八小时内完成入库申报，逾期不得上架。",
            },
            {
                "item_id": "CST-TB",
                "title": "乙类仓出库申报规程 出库时限条款",
                "zone": ZONE,
                "code": "CUST-B-01",
                "tags": ["乙类仓出库申报规程", "出库", "申报时限"],
                "base_metric": 0.9,
                "base_score": 0.9,
                "exposure_pos": 1,
                "is_new": False,
                "passage": "乙类仓货物出库前须在两小时内完成出库申报并核验放行。",
            },
        ]
        self.pipe.stage_cst_catalog_batch("custom-amb-batch", rows, AT)
        pub = self.pipe.publish_cst_catalog_batch("custom-amb-batch", 1, AT)
        self.assertEqual(pub["generation"], 2)

    def test_explicit_custom_branch_pins_and_ambiguous_lists_both(self) -> None:
        self._publish_two_operations()

        explicit = self.ask("港区通简称 乙类仓出库 申报时限")
        self.assertEqual(explicit["cited_passages"][0]["clause_id"], "CST-TB")
        self.assertIn("两小时", explicit["grounded_answer"])
        self.assertEqual(explicit["disambiguation"]["anchored_operation_group"], "grp-b")

        ambiguous = self.ask("港区通简称 申报时限", history=[])
        dg = ambiguous["disambiguation"]
        self.assertEqual(dg["resolution_mode"], "CST_LEXICON_AMBIGUOUS")
        self.assertTrue(dg["conflict"])
        answer = ambiguous["grounded_answer"]
        self.assertIn("甲类仓入库申报规程", answer)
        self.assertIn("乙类仓出库申报规程", answer)
        self.assertIn("八小时", answer)
        self.assertIn("两小时", answer)
        ids = {c["clause_id"] for c in ambiguous["cited_passages"]}
        self.assertTrue({"CST-TA", "CST-TB"} <= ids)


class TestAmbiguityHttpAndCliContract(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "amb_http.sqlite3"
        self.store = CustomsRagLedger(self.db_path)
        load_cst_baseline_seed(self.store.connection)
        self.pipe = CustomsQaPipeline(self.store)
        self.server = create_cst_http_server("127.0.0.1", 0, self.pipe)
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2.0)
        self.store.close()
        self._tmp.cleanup()

    def _post(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        url = f"http://127.0.0.1:{self.port}/api/v1/answers"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return int(err.code), json.loads(err.read().decode("utf-8"))

    def test_http_explicit_answer_carries_disambiguation(self) -> None:
        st, qr = self._post({
            "text": f"{ALIAS} 一般贸易散货出库 申报时限",
            "at": AT, "zone": ZONE, "user_id": USER,
        })
        self.assertEqual(st, 200)
        self.assertEqual(qr["cited_passages"][0]["clause_id"], "CST-1307")
        self.assertIn("disambiguation", qr)
        self.assertEqual(qr["disambiguation"]["resolution_mode"],
                         "CST_LEXICON_EXPLICIT_OPERATION")
        self.assertIn("六小时", qr["grounded_answer"])

    def test_cli_ask_customs_emits_structured_ambiguity(self) -> None:
        buf = io.StringIO()
        argv = [
            "--db", str(self.db_path), "ask-customs",
            "--query", f"{ALIAS} 申报时限",
            "--at", AT, "--zone", ZONE, "--user-id", USER,
        ]
        with redirect_stdout(buf):
            rc = run_cst_cli(argv)
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["disambiguation"]["resolution_mode"], "CST_LEXICON_AMBIGUOUS")
        self.assertTrue(out["disambiguation"]["conflict"])
        self.assertIn("二十四小时", out["grounded_answer"])
        self.assertIn("六小时", out["grounded_answer"])


if __name__ == "__main__":
    unittest.main()
