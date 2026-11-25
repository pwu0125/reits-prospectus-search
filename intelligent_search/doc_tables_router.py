#!/usr/bin/env python3
"""
doc_tables_router.py — 指标表格召回路由（二期: doc_tables 表格检索接口）

┌─ 定位与证据分档 ────────────────────────────────────────────────────────────┐
│ doc_table_cells 的 text 解析自公告 PDF 原文表格, 属【披露档·表格解析】——证据等级高于        │
│ DuckDB 分派事件(加工推导档), 低于/等同于 ES 原文 chunk。输出强制回链 source_file+page,      │
│ 标注「表格解析档」。PIT 对账条款同 structured_router.py（时间点问题让位 as-of、只读、       │
│ 不碰写库连接、B 项与运营 PIT 分开授权）。                                                 │
└────────────────────────────────────────────────────────────────────────────────┘

触发: 查询含指标类关键词 且 不含时间点词 → 查 PG radix doc_tables(documents 映射基金)
输出: SearchResult 兼容列表(text=指标行组装, source_file/page 回链, 标注表格解析档)
回落: 未触发/未命中/异常 → []（纯检索兜底, 路由只增不损）
回退: 环境变量 DOC_TABLES_ROUTE=0 → 整模块旁路
连接: psycopg2 + options="-c default_transaction_read_only=on"（会话级只读防呆锁）
"""

import os
import logging
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

# ── 触发词表（2026-11-25 召回率扩测定档, 合格表=n_rows>=3 且 header<400）──
# 强覆盖(≥25%基金): 可供分配金额 87只98.9%·净利润50%·出租面积43.2%·出租率34.1%·租金单价27.3%·建筑面积25%
# 中覆盖(8~17%): 租金收入30.7%·营业成本17%·募集资金15.9%·收缴率12.5%·分派率11.4%·车流量8%·评估值8%·发电量6.8%
# 零覆盖已移除: 入住率0·出租单价0; 「日均」过泛移除(车流量/发电量专词已覆盖)
METRIC_KEYWORDS = ("出租率", "可供分配金额", "净利润", "营业收入", "营业成本",
                   "租金收入", "出租面积", "建筑面积", "车流量", "发电量",
                   "上网电量", "评估值", "分派率", "募集资金", "收缴率", "租金单价")
TIMEPOINT_WORDS = ("最近", "最新", "上次", "上一次", "这一次", "何时",
                   "什么时候", "哪天", "哪一天", "多少次", "几次")

DEFAULT_PG = dict(host=os.environ.get("PG_HOST", "127.0.0.1"),
                  port=int(os.environ.get("PG_PORT", "5432")),
                  dbname=os.environ.get("PG_DB", "radix"),
                  user=os.environ.get("PG_USER", "postgres"),
                  password=os.environ.get("PG_PASSWORD", ""))
TAG = "【表格解析档·披露原文·非 as-of 口径】"

# 每基金每问题最多返回的表格行数
MAX_TABLES = 3
ROWS_PER_TABLE = 3


def should_route(query: str) -> Tuple[bool, str]:
    """触发判定。返回 (是否路由, 原因)。时间点词拒绝(让位 as-of), 沿用 structured_router 纪律。"""
    if os.environ.get("DOC_TABLES_ROUTE", "1") != "1":
        return False, "disabled"
    if not query:
        return False, "empty"
    if any(w in query for w in TIMEPOINT_WORDS):
        return False, "timepoint(走 distribution_event_asof)"
    if not any(w in query for w in METRIC_KEYWORDS):
        return False, "not-metric"
    return True, "metric"


def route_metric_tables(fund_code: str, query: str, top_k: int = 5) -> List:
    """查 doc_tables(documents 映射基金), 返回 reits_search_nl.SearchResult 兼容列表。

    每个基金的每类指标最多 MAX_TABLES 张表, 每张表取含查询关键词的 ROWS_PER_TABLE 行组装。
    输出强制带 source_file+page 回链与表格解析档标注。
    异常 → 返回 [] 回落检索(fail-open, 路由只增不损)。
    """
    from .reits_search_nl import SearchResult

    fc = (fund_code or "").replace(".SH", "").replace(".SZ", "").strip()
    if not fc:
        return []
    try:
        import psycopg2
        kw = next((w for w in METRIC_KEYWORDS if w in (query or "")), None)
        if not kw:
            return []
        conn = psycopg2.connect(
            **DEFAULT_PG, options="-c default_transaction_read_only=on"
        )  # PIT 条款2: 会话级只读防呆锁
        try:
            cur = conn.cursor()
            # 质量过滤: n_rows>=3 且 header 长度<400（列名短; 长段落=pymupdf 误判伪表格, 实例 180101 中报 n_rows=1 伪表）
            cur.execute(
                """
                select t.table_id, t.title, t.header_json::text, t.page_start,
                       t.page_end, t.n_rows, t.n_cols, d.title, d.ann_date
                from doc_tables t join documents d on t.doc_id = d.doc_id
                where d.fund_code = %s
                  and (t.header_json::text like %s or t.title like %s)
                  and t.n_rows >= 3
                  and length(t.header_json::text) < 400
                order by t.extracted_at desc
                limit %s
                """,
                (fc, f"%{kw}%", f"%{kw}%", MAX_TABLES),
            )
            tables = cur.fetchall()
            out = []
            for (table_id, title, header_json, p_start, p_end,
                 n_rows, n_cols, doc_title, ann_date) in tables:
                cur.execute(
                    """
                    select row, col, text, value_num, unit
                    from doc_table_cells where table_id = %s
                    order by row, col
                    """,
                    (table_id,),
                )
                cells = cur.fetchall()
                if not cells:
                    continue
                # 组装: 表头行 + 含关键词的行(至多 ROWS_PER_TABLE 行)
                header = [c[2] for c in cells if c[0] == 0]
                kw_col = next((c[1] for c in cells if c[0] == 0 and kw in (c[2] or "")), None)
                body_rows = sorted({c[0] for c in cells if c[0] > 0})
                picked = []
                for rr in body_rows:
                    rowtext = " | ".join((c[2] or "") for c in cells if c[0] == rr)
                    if kw in rowtext or (kw_col is not None and any(
                            c[1] == kw_col and c[0] == rr and (c[2] or "").strip() not in ("", "-")
                            for c in cells)):
                        picked.append((rr, rowtext))
                    if len(picked) >= ROWS_PER_TABLE:
                        break
                if not picked:
                    continue
                src = doc_title or ""
                ann = str(ann_date) if ann_date else ""
                lines = [TAG, f"基金{fc}·{doc_title or ''}（{ann}）·第{p_start}页·表《{title or ''}》"]
                lines.append("表头: " + " | ".join(header) if header else "")
                for rr, rowtext in picked:
                    lines.append(f"  行{rr}: {rowtext}")
                page = p_start
                out.append(SearchResult(
                    text="\n".join(x for x in lines if x),
                    page=page,
                    chunk_id=None,
                    score=1.0,  # 固定置信: 置顶但不掩盖检索通道
                    source=src[:120],
                    metadata={
                        "fund_code": fc,
                        "evidence_tier": "table_parsed",  # 表格解析档(披露原文的表格解析)
                        "asof_compliant": False,           # 非 as-of 口径
                        "source_file": src,
                        "page": page,
                        "router": "doc_tables_router",
                    },
                ))
            return out[:top_k]
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001 — 回落兜底, 路由故障不阻塞检索
        logger.warning(f"[DocTablesRouter] 路由查询失败, 回落检索: {e}")
        return []
