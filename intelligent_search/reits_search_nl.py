#!/usr/bin/env python3
"""
reits_search_nl.py — FAISS/ES 统一检索适配器（Prospectus Search 版）

替换 intelligent_search/searchers/ 下的 KeywordSearcher/VectorSearcher/HybridSearcher
统一使用 RAG-REITsTextFlow 数据管道：FAISS 1,011,112 向量 + ES 1,133,909 chunks

接口兼容 ProspectusSearchTool 的 SearchResult 格式
"""

import os
import sys
import json
import logging
from typing import Dict, Any, List, Optional
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# ── 路径配置 ──
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# _SCRIPT_DIR = .../4_分析工具/reits-prospectus-search/intelligent_search/
# 3层上到 2_公告数据/，再进入 3_提取管道/RAG-REITsTextFlow/
_RAG_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(_SCRIPT_DIR))),
    "3_提取管道", "RAG-REITsTextFlow"
)
sys.path.insert(0, _RAG_DIR)

_searcher = None

def _get_searcher():
    global _searcher
    if _searcher is None:
        from reits_search import ReitsSearcher
        _searcher = ReitsSearcher()
        logger.info("[ProspectusAdapter] FAISS/ES 管道已连接")
    return _searcher


@dataclass
class SearchResult:
    """兼容 intelligent_search/searchers.SearchResult 格式"""
    text: str
    page: Optional[int] = None
    chunk_id: Optional[int] = None
    score: float = 0.0
    source: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "text": self.text,
            "page": self.page,
            "chunk_id": self.chunk_id,
            "score": self.score,
            "source": self.source,
            "metadata": self.metadata,
        }


class ProspectusUnifiedSearcher:
    """FAISS/ES 统一检索器 — 兼容 ProspectusSearchTool 协议"""

    @staticmethod
    def _normalize_fund_code(fund_code: str) -> str:
        if not fund_code:
            return None
        return fund_code.replace(".SH", "").replace(".SZ", "").strip()

    def search(
        self,
        fund_code: str,
        query: str,
        top_k: int = 20,
        search_type: str = "hybrid",
        start_page: Optional[int] = None,
        end_page: Optional[int] = None,
    ) -> List[SearchResult]:
        """
        兼容 HybridSearcher.search() 接口

        Args:
            fund_code: 基金代码
            query: 检索关键词/问题
            top_k: 返回结果数
            search_type: "hybrid" / "vector" / "keyword"
            start_page/end_page: 页码范围过滤（FAISS/ES 当前不支持精确页码，用于接口兼容）

        Returns:
            List[SearchResult]: 兼容原有 SearchResult 格式的结果列表
        """
        fc = self._normalize_fund_code(fund_code)
        s = _get_searcher()

        # ── 结构化路由（分派类召回增强）──
        # PIT 对账条款见 structured_router.py docstring: 只服务检索召回;
        # 时间点词拒绝路由(走 distribution_event_asof); STRUCTURED_ROUTE=0 旁路
        route_rows: List[SearchResult] = []
        try:
            from .structured_router import should_route, route_distributions
            ok, reason = should_route(query or "")
            if ok:
                route_rows = route_distributions(fc, top_k=5)
                if route_rows:
                    logger.info(
                        f"[ProspectusAdapter] 结构化路由命中 {len(route_rows)} 条"
                        f"(提取档·非as-of), 置顶+检索通道对照"
                    )
        except Exception as route_err:  # 路由故障不阻塞检索
            logger.warning(f"[ProspectusAdapter] 结构化路由旁路: {route_err}")
            route_rows = []

        # ── 指标表格路由（二期: doc_tables 表格解析档召回）──
        # 触发词表与排除规则见 doc_tables_router.py; DOC_TABLES_ROUTE=0 旁路
        try:
            from .doc_tables_router import should_route as dt_should_route, route_metric_tables
            dt_ok, dt_reason = dt_should_route(query or "")
            if dt_ok:
                dt_rows = route_metric_tables(fc, query or "", top_k=3)
                if dt_rows:
                    logger.info(f"[ProspectusAdapter] 表格路由命中 {len(dt_rows)} 行(表格解析档), 置顶")
                    route_rows = route_rows + dt_rows
        except Exception as dt_err:  # 路由故障不阻塞检索
            logger.warning(f"[ProspectusAdapter] 表格路由旁路: {dt_err}")

        # ── S5 时间感知引导（2026-11-25 挂账排期表）: 查询含时间点语义且两个路由器都没接住时,
        # 附加 as-of 引导提示行（引用分层, 不进检索流）——T 类题("最新一期出租率")检索层无
        # as-of 能力, 提示生成层: 分红分派走 distribution_event_asof, 运营指标核对报告期 ──
        try:
            from .doc_tables_router import TIMEPOINT_WORDS as _TP_WORDS
            _q = query or ""
            if fc and (not route_rows) and any(w in _q for w in _TP_WORDS):
                route_rows.append(SearchResult(
                    text="【时间点提示·非检索结果】该问题含“最新/最近”等时间点语义。分红分派类请走 "
                         "distribution_event_asof（按披露日日级可见性）; 运营指标（出租率/车流量等）"
                         "请以检索到的各期报告原文为准并核对报告期标注, 检索结果可能非最新一期。",
                    page=None, chunk_id=None, score=1.0,
                    source="asof_hint",
                    metadata={"router": "asof_hint", "fund_code": fc},
                ))
        except Exception as tp_err:
            logger.warning(f"[ProspectusAdapter] as-of 提示旁路: {tp_err}")

        # ── ES 关键词通道（2026-11-25 接回）──
        # 生产此前只有 FAISS 单通道(v6 实测 9/31); ES multi_match 通道按 v5 复刻口径接入,
        # 与 FAISS 做 RRF(k=60) 融合; 回退开关 KEYWORD_CHANNEL=0
        es_rows: List[SearchResult] = []
        if os.environ.get("KEYWORD_CHANNEL", "1") == "1" and (query or "").strip():
            try:
                import requests as _rq
                es_body = {
                    "size": top_k,
                    "query": {"bool": {
                        "must": [{"multi_match": {
                            "query": query, "fields": ["text"],
                            "type": "best_fields", "fuzziness": "AUTO"}}],
                        "filter": [{"term": {"fund_code": fc}}] if fc else [],
                    }},
                    "_source": ["text", "fund_code", "date", "source_file", "global_id"],
                }
                es_host = os.environ.get("ES_HOST", "http://localhost:9200")
                resp = _rq.post(f"{es_host}/reits_announcements/_search",
                                json=es_body, timeout=15)
                resp.raise_for_status()
                for hi, h in enumerate(resp.json()["hits"]["hits"]):
                    src = h["_source"]
                    es_rows.append(SearchResult(
                        text=src.get("text", ""),
                        page=None,
                        chunk_id=None,
                        score=float(h.get("_score", 0.0)),
                        source=src.get("source_file", ""),
                        metadata={
                            "fund_code": src.get("fund_code", ""),
                            "date": src.get("date", ""),
                            "global_id": h["_id"],
                            "channel": "es_keyword",
                        },
                    ))
            except Exception as es_err:
                logger.warning(f"[ProspectusAdapter] ES 关键词通道旁路: {es_err}")
                es_rows = []

        try:
            # 2026-11-25: 走 search()（本地过滤, 池500, 经 v5 评测验证）
            # 原 search_with_es_filter 存在 fund_code.keyword 恒杀 bug（该字段无 .keyword 子子字段,
            # 恒返回 0 条, 实证见 retrieval_eval/路由原型验证与立项方案），已标废弃待单独工单修复
            results = s.search(query=query, top_k=top_k, fund_code=fc)
        except FileNotFoundError:
            logger.warning("FAISS 索引未就绪")
            fallback = route_rows + es_rows
            return fallback[: max(top_k, len(route_rows))] if fallback else []
        except Exception as e:
            logger.error(f"[ProspectusAdapter] 检索异常: {e}")
            fallback = route_rows + es_rows
            return fallback[: max(top_k, len(route_rows))] if fallback else []

        # ── 转换为 SearchResult 格式 ──
        faiss_rows: List[SearchResult] = []
        for i, r in enumerate(results):
            text = r.get("text", "")
            if not text:
                continue
            faiss_rows.append(SearchResult(
                text=text,
                page=None,   # FAISS/ES 暂不存储页码
                chunk_id=i,
                score=r.get("score", 0.0),
                source=r.get("source", r.get("title", "")),
                metadata={
                    "fund_code": r.get("fund_code", ""),
                    "date": r.get("date", ""),
                    "global_id": r.get("global_id", ""),
                    "channel": "faiss",
                }
            ))

        # ── 融合: FAISS/ES 双通道 RRF(k=60) 纯检索流（引用分层, 路由行不进排序流）──
        def _gid(r: SearchResult) -> str:
            return r.metadata.get("global_id") or f"route::{r.source}"

        faiss_rank: Dict[str, int] = {}
        for i, r in enumerate(faiss_rows):
            faiss_rank.setdefault(_gid(r), i)
        es_rank: Dict[str, int] = {}
        for i, r in enumerate(es_rows):
            es_rank.setdefault(_gid(r), i)
        rrf_k = 60

        def _rrf_score(r: SearchResult) -> float:
            g = _gid(r)
            sc = 0.0
            if g in faiss_rank:
                sc += 1.0 / (rrf_k + faiss_rank[g] + 1)
            if g in es_rank:
                sc += 1.0 / (rrf_k + es_rank[g] + 1)
            return sc

        # 检索流: 纯 FAISS/ES RRF top_k（与路由关闭时逐位一致, 零挤位——2026-11-25 v6 实测
        # 路由行置顶会挤出 rank8/9 真命中造成 A1/B7 回归, 甲方案引用分层后消除）
        merged = sorted(faiss_rows + es_rows, key=_rrf_score, reverse=True)[:top_k]

        # 路由证据: 附加在列表尾部（引用分层）——生成层全量遍历时可见且强制回链,
        # 不占检索窗口; 判定/口径单独评估（route_only 通道）, 不用检索 Hit@10 衡量
        merged = merged + route_rows

        # 记录路由证据供消费方读取（search 返回类型保持 List[SearchResult] 不变）
        self.last_route_evidence = list(route_rows)
        return merged

    def keyword_search(
        self,
        fund_code: str,
        keyword: str,
        top_k: int = 20,
    ) -> List[SearchResult]:
        """兼容 KeywordSearcher.search() — 使用 ES 全文检索"""
        return self.search(fund_code, keyword, top_k, search_type="keyword")

    def vector_search(
        self,
        fund_code: str,
        query: str,
        top_k: int = 20,
    ) -> List[SearchResult]:
        """兼容 VectorSearcher.search() — 使用纯 FAISS 向量检索"""
        return self.search(fund_code, query, top_k, search_type="vector")


# ── 实例化单例 ──
prospectus_searcher = ProspectusUnifiedSearcher()
