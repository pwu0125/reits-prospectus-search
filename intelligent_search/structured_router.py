#!/usr/bin/env python3
"""
structured_router.py — 分派类问题结构化召回路由（一期: 分派事件子域）

┌─ PIT 对账条款（2026-11-25 Grok report 复核意见, 施工硬约束, 改动本模块前必读）─────────┐
│ 1. 路由只服务检索召回（候选排序增强）, 不对外承担"标准答案"口径。                          │
│    时间点问题一律让位已验收的 distribution_event_asof（main.distribution_event_versions, │
│    disclosure_date= Tk + knowledge_to 日级可见性）。                                      │
│    本模块: 不读版本表、不复制 as-of 语义、不回读 distribution_events 编造可见性。          │
│ 2. DuckDB 一律 read_only=True 打开; 不指向生产库写入连接; 不拿隔离快照当检索后端。          │
│ 3. B 项运营指标补录若立项, 与尚未收口的运营 PIT 分开授权, 不与本路由捆绑。                  │
│ 4. 时间点词命中 → 拒绝路由（单测断言"时间点词→拒绝路由", 上了锁要证明锁拦得住）。           │
└──────────────────────────────────────────────────────────────────────────────────────┘

触发: 查询含分派类关键词 且 不含时间点词 → 查 distribution_events（现行表, 召回素材）
输出: SearchResult 兼容列表, 强制标注「提取档·非 as-of 口径」+ source_file 回链披露原文
回落: 未触发/未命中/异常 → 返回 []（纯检索兜底, 路由只增不损）
回退: 环境变量 STRUCTURED_ROUTE=0 → 整模块旁路
"""

import os
import logging
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

# ── 触发词表 ──
DISTRIB_KEYWORDS = ("分红", "派息", "分派", "分配")
TIMEPOINT_WORDS = ("最近", "最新", "上次", "上一次", "这一次", "何时",
                   "什么时候", "哪天", "哪一天", "多少次", "几次")
# 负向排除(PIT/方案边界): "可供分配金额"含"分配"字样但属检索子域(结构化库字段NaN), 一期不路由
EXCLUDE_WORDS = ("可供分配",)

# DuckDB 路径（read_only 打开; 禁指向隔离快照或写入连接）
DEFAULT_DUCKDB_PATH = os.path.join(
    os.path.expanduser("~"), "REITs", "建设方案", "duckdb", "reits_data.db"
)
TAG = "【提取档·结构化库·非 as-of 口径】"


def should_route(query: str) -> Tuple[bool, str]:
    """触发判定。返回 (是否路由, 原因)。

    PIT 条款4: 时间点词命中 → 拒绝路由（时点问题走 distribution_event_asof）。
    """
    if os.environ.get("STRUCTURED_ROUTE", "1") != "1":
        return False, "disabled"
    if not query:
        return False, "empty"
    if any(w in query for w in EXCLUDE_WORDS):
        return False, "excluded(可供分配类回落检索)"
    if any(w in query for w in TIMEPOINT_WORDS):
        return False, "timepoint(走 distribution_event_asof)"
    if not any(w in query for w in DISTRIB_KEYWORDS):
        return False, "not-distrib"
    return True, "distrib"


def route_distributions(fund_code: str, top_k: int = 5) -> List:
    """查 distribution_events 现行表, 返回 reits_search_nl.SearchResult 兼容列表。

    连接纪律(PIT 条款2): duckdb.connect(read_only=True), 用完即关, 不持常驻句柄。
    基金代码归一沿用 vector_searcher._norm_fund_code 语义(去 .SH/.SZ)。
    异常 → 返回 [] 回落检索(fail-open: 路由只增不损, 不产生错误答案)。
    """
    from .reits_search_nl import SearchResult

    fc = (fund_code or "").replace(".SH", "").replace(".SZ", "").strip()
    if not fc:
        return []
    try:
        import duckdb
        path = os.environ.get("STRUCTURED_DUCKDB_PATH", DEFAULT_DUCKDB_PATH)
        con = duckdb.connect(path, read_only=True)  # PIT 条款2: 只读, 不指向写入连接
        try:
            rows = con.execute(
                """
                select announcement_date, base_period_end, distribution_pct,
                       per_10_share_amt, total_amount_yuan, year_sequence, source_file
                from distribution_events
                where fund_code = ? and parse_ok
                order by announcement_date desc
                limit ?
                """,
                [fc, int(top_k)],
            ).fetchall()
        finally:
            con.close()
    except Exception as e:  # noqa: BLE001 — 回落兜底, 路由故障不阻塞检索
        logger.warning(f"[StructuredRouter] 路由查询失败, 回落检索: {e}")
        return []

    out = []
    for (ann_dt, base_end, pct, per10, total, seq, src) in rows:
        parts = [TAG, f"基金{fc}"]
        if seq:
            parts.append(str(seq))
        if base_end is not None:
            parts.append(f"基准期截止{base_end}")
        if pct:
            parts.append(f"分配比例{pct}")
        if per10 is not None:
            parts.append(f"每10份派{per10}元")
        if total is not None:
            parts.append(f"分派总额{total:,.2f}元")
        if ann_dt is not None:
            parts.append(f"公告日{ann_dt}")
        text = "；".join(parts)
        out.append(SearchResult(
            text=text,
            page=None,
            chunk_id=None,
            score=1.0,  # 固定置信: 置顶但不掩盖检索通道(score 语义与 BM25/cosine 不同空间)
            source=(src or "")[:120],
            metadata={
                "fund_code": fc,
                "evidence_tier": "extracted",   # 提取档(区别于披露档), 下游展示须标证据分档
                "asof_compliant": False,         # 非 as-of 口径, 时间点问题走 distribution_event_asof
                "source_file": src or "",
                "router": "structured_router/distribution_events",
            },
        ))
    return out
