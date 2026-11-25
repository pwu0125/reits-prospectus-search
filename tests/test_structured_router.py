#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
structured_router 触发矩阵单测（裸 assert, reitsragpipe 环境直跑）
PIT 对账条款断言: 上了锁要证明锁拦得住
  用例1/2: 时间点词 → 拒绝路由(走 distribution_event_asof)
  用例3: 非分派类 → 不路由
  用例4: 开关关闭 → 旁路
  用例5: 分派类+基金 → 触发
  用例6: route_distributions 实查(输出标注/回链/证据分档)
  用例7: 统一入口集成(路由置顶+检索通道对照)
  用例8: 非分派类走纯检索(路由零干扰)
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from intelligent_search.structured_router import should_route, route_distributions

passed, failed = 0, 0


def check(name, cond):
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS {name}")
    else:
        failed += 1
        print(f"  FAIL {name}")


print("=== 触发矩阵 ===")
ok, reason = should_route("180101 的可供分配金额是多少")
check("0 可供分配类排除(方案边界)", ok is False and "excluded" in reason)
ok, reason = should_route("180101 最近一次分红是多少")
check("1 时间点词拒绝(最近)", ok is False and "timepoint" in reason)
ok, reason = should_route("508056 最新分红方案")
check("2 时间点词拒绝(最新)", ok is False and "timepoint" in reason)
ok, reason = should_route("180101 出租率是多少")
check("3 非分派类拒绝", ok is False and "not-distrib" in reason)
os.environ["STRUCTURED_ROUTE"] = "0"
ok, reason = should_route("180101 分红记录")
check("4 开关关闭旁路", ok is False and reason == "disabled")
os.environ["STRUCTURED_ROUTE"] = "1"
ok, reason = should_route("180101 分红记录有哪些")
check("5 分派类触发", ok is True and reason == "distrib")

print("=== route_distributions 实查(180101) ===")
rows = route_distributions("180101", top_k=5)
check("6a 有结果", len(rows) > 0)
if rows:
    r0 = rows[0]
    check("6b 提取档标注", "【提取档" in r0.text and "非 as-of 口径" in r0.text)
    check("6c 证据分档 metadata", r0.metadata.get("evidence_tier") == "extracted")
    check("6d as-of 标记=False", r0.metadata.get("asof_compliant") is False)
    check("6e source_file 回链非空", bool(r0.metadata.get("source_file")))
    check("6f score=1.0 固定置信", r0.score == 1.0)
    print(f"      样例: {r0.text[:100]}")
    print(f"      回链: {r0.metadata.get('source_file', '')[:70]}")

print("=== doc_tables 路由（二期）===")
from intelligent_search.doc_tables_router import should_route as dt_should_route, route_metric_tables  # noqa: E402

os.environ["DOC_TABLES_ROUTE"] = "0"
ok, reason = dt_should_route("180101 出租率是多少")
check("dt0 开关关闭旁路", ok is False and reason == "disabled")
os.environ["DOC_TABLES_ROUTE"] = "1"
ok, reason = dt_should_route("180101 最新出租率")
check("dt1 时间点词拒绝", ok is False and "timepoint" in reason)
ok, reason = dt_should_route("180101 分红记录有哪些")
check("dt2 非指标类拒绝(与结构化路由分工)", ok is False and "not-metric" in reason)
ok, reason = dt_should_route("180101 出租率是多少")
check("dt3 指标类触发", ok is True and reason == "metric")

rows_dt = route_metric_tables("508003", "出租率", top_k=3)
check("dt4 PG 实查有结果(508003 有41张合格出租率表)", len(rows_dt) > 0)
if rows_dt:
    r0 = rows_dt[0]
    check("dt5 表格解析档标注", "【表格解析档" in r0.text)
    check("dt6 证据分档 metadata", r0.metadata.get("evidence_tier") == "table_parsed")
    check("dt7 页码回链", r0.metadata.get("page") is not None)
    print(f"      样例: {r0.text[:110]}")
    print(f"      回链: page={r0.metadata.get('page')} src={r0.metadata.get('source_file','')[:60]}")

print("=== 统一入口集成(reits_search_nl) ===")
from intelligent_search.reits_search_nl import prospectus_searcher  # noqa: E402

rows7 = prospectus_searcher.search(fund_code="180101", query="分红记录有哪些", top_k=10)
check("7a 路由行置顶", len(rows7) > 0 and rows7[0].metadata.get("router") == "structured_router/distribution_events")
check("7b 检索通道对照仍在", any("router" not in r.metadata or r.metadata.get("router") is None for r in rows7))
check("7c 检索行不被路由行挤占(路由置顶≤3,检索行≥5)", sum(
    1 for r in rows7 if r.metadata.get("router") is None) >= 5)
rows8 = prospectus_searcher.search(fund_code="508003", query="出租率", top_k=10)
check("8 结构化路由零干扰(非分派题不触发DuckDB路由)", len(rows8) > 0 and all(
    r.metadata.get("router") != "structured_router/distribution_events" for r in rows8))
check("8b 表格路由行置顶(508003出租率题)", any(r.metadata.get("router") == "doc_tables_router" for r in rows8))

print(f"\n=== 结果: {passed} passed / {failed} failed (总 {passed + failed}) ===")
sys.exit(1 if failed else 0)
