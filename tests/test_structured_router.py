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
check("7a 检索流前10纯净(无路由行)", len(rows7) >= 10 and all(
    r.metadata.get("router") is None for r in rows7[:10]))
check("7b 路由证据在尾部(引用分层)", any(
    r.metadata.get("router") == "structured_router/distribution_events" for r in rows7[10:]))
check("7c 检索流完整 top_k(检索行≥10)", sum(
    1 for r in rows7 if r.metadata.get("router") is None) >= 10)
check("7d last_route_evidence 可读", len(getattr(prospectus_searcher, "last_route_evidence", [])) > 0)
rows8 = prospectus_searcher.search(fund_code="508003", query="出租率", top_k=10)
check("8 表格路由行在尾部(508003出租率题)", any(r.metadata.get("router") == "doc_tables_router" for r in rows8[10:]))

print("=== 零回归硬断言: 路由开关前后检索流逐位一致 ===")
r_on = prospectus_searcher.search(fund_code="180101", query="出租率是多少", top_k=10)
os.environ["STRUCTURED_ROUTE"] = "0"
os.environ["DOC_TABLES_ROUTE"] = "0"
r_off = prospectus_searcher.search(fund_code="180101", query="出租率是多少", top_k=10)
os.environ["STRUCTURED_ROUTE"] = "1"
os.environ["DOC_TABLES_ROUTE"] = "1"
ids_on = [r.metadata.get("global_id") or r.source for r in r_on[:10]]
ids_off = [r.metadata.get("global_id") or r.source for r in r_off[:10]]
check("9 检索流逐位一致(路由只增证据不改排序)", ids_on == ids_off)

print("=== S5 时间感知引导（as-of 提示行）===")
rows_t = prospectus_searcher.search(fund_code="508066", query="508066 最新一期披露的日均车流量是多少", top_k=10)
hint_rows = [r for r in rows_t if r.metadata.get("router") == "asof_hint"]
check("10a T类题触发as-of提示行", len(hint_rows) == 1)
check("10b 提示行在尾部不进检索流(前10无asof_hint)", all(
    r.metadata.get("router") != "asof_hint" for r in rows_t[:10]))
check("10c 提示行文本含asof引导", "distribution_event_asof" in hint_rows[0].text)
rows_noTP = prospectus_searcher.search(fund_code="508003", query="出租率", top_k=10)
check("10d 非时间点题不触发提示", all(
    r.metadata.get("router") != "asof_hint" for r in rows_noTP))
rows_r = prospectus_searcher.search(fund_code="180101", query="分红记录有哪些", top_k=10)
check("10e 分派类已被结构化路由接住不重复提示", all(
    r.metadata.get("router") != "asof_hint" for r in rows_r))

print(f"\n=== 结果: {passed} passed / {failed} failed (总 {passed + failed}) ===")
sys.exit(1 if failed else 0)
