#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
向量检索器
基于 FAISS + Elasticsearch 实现语义检索功能（原 Milvus 实现已迁移）

迁移说明:
  - Milvus 集合查询 → FAISS IndexFlatIP (reits_faiss.index) + ES 原文回捞
  - 智谱 embedding-3 API → 本地 BGE (bge-base-zh-v1.5, 768维, 与管道一致)
  - Top-K 结果 id → ES reits_announcements 按 global_id 取完整原文

接口保持不变: search() / _generate_embedding() 等方法签名不变。
"""

import os
import sys
from typing import List, Dict, Any, Optional

import numpy as np

# 设置路径
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

# 项目自身 db_config（ES 连接参数）
from db_config import get_elasticsearch_config
from .base_searcher import BaseSearcher, SearchResult


# ── 定位管道侧 FAISS 检索实现 (RAG-REITsTextFlow/reits_search.py) ──
def _find_rag_dir():
    """向上查找 2_公告数据/3_提取管道/RAG-REITsTextFlow 目录"""
    start = current_dir
    for _ in range(8):
        candidate = os.path.join(start, "2_公告数据", "3_提取管道", "RAG-REITsTextFlow")
        if os.path.isdir(candidate):
            return candidate
        start = os.path.dirname(start)
    return None


_RAG_DIR = _find_rag_dir()
if _RAG_DIR:
    sys.path.insert(0, _RAG_DIR)
# 重新把本地 intelligent_search 置于路径前，确保 db_config 取本地配置
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

_searcher = None


def _get_pipeline_searcher():
    """懒加载管道侧 ReitsSearcher（FAISS 索引 + 元数据 + BGE 编码）"""
    global _searcher
    if _searcher is None:
        from reits_search import ReitsSearcher
        _searcher = ReitsSearcher()
    return _searcher


_ES_FIELDS = [
    "global_id", "chunk_id", "source_file", "page_num", "text",
    "fund_code", "date", "short_name", "prev_chunks", "next_chunks",
]


def _es_fetch_by_ids(es_config, ids):
    """批量按 global_id 从 ES 取完整原文"""
    if not ids:
        return {}
    import requests
    url = "{scheme}://{host}:{port}/reits_announcements/_search".format(
        scheme=es_config.get("scheme", "http"),
        host=es_config.get("host", "127.0.0.1"),
        port=es_config.get("port", 9200),
    )
    body = {
        "query": {"ids": {"values": list(ids)}},
        "size": len(ids),
        "_source": _ES_FIELDS,
    }
    resp = requests.post(url, json=body, timeout=20)
    resp.raise_for_status()
    hits = resp.json().get("hits", {}).get("hits", [])
    return {h["_id"]: h["_source"] for h in hits}


def _norm_fund_code(code):
    """基金代码归一化: 508056.SH → 508056"""
    if not code:
        return ""
    return str(code).replace(".SH", "").replace(".SZ", "").strip()


class VectorSearcher(BaseSearcher):
    """向量检索器，基于 FAISS + ES（原 Milvus 实现）"""

    def __init__(self):
        """初始化向量检索器"""
        self._es_config = get_elasticsearch_config()

        # 兼容旧属性（原 get_vector_db_config 的 Milvus 配置已废弃）
        self.vector_config = {
            "host": self._es_config.get("host", "127.0.0.1"),
            "port": self._es_config.get("port", 9200),
        }
        self.collection_name = "reits_announcement"
        self.alias_name = "intelligent_search_connection"

        # 调用父类初始化（会调用_initialize_connection）
        super().__init__(self._es_config)

        print("[VectorSearcher] 向量检索器初始化完成（FAISS + ES）")

    def _initialize_connection(self):
        """初始化检索连接（FAISS 为文件索引，懒加载 ReitsSearcher，无需显式连接）"""
        self._connection = None
        print("[VectorSearcher] FAISS 索引 + ES 原文回捞 已就绪")

    def _init_embedding_client(self):
        """[兼容保留] 原智谱 embedding 客户端已由管道侧 BGE 编码替代"""
        self.embedding_client = None
        self.embedding_model = "bge-base-zh-v1.5"

    def search(
        self,
        query: str,
        fund_code: Optional[str] = None,
        source_file: Optional[str] = None,
        top_k: int = 10,
        chunk_range: Optional[tuple] = None,
        intent: str = "content",
        **kwargs
    ) -> List[SearchResult]:
        """
        执行向量检索：FAISS 粗筛 → 过滤 → ES 原文回捞

        Args:
            query: 查询字符串
            fund_code: 基金代码过滤
            source_file: 源文件过滤
            top_k: 返回结果数量
            chunk_range: chunk 序号范围过滤 (start, end)
            intent: 检索意图

        Returns:
            List[SearchResult]: 检索结果列表
        """
        query = "" if query is None else str(query).strip()
        print(f"[VectorSearcher] 开始向量检索: {query[:50]}..., 意图={intent}")

        try:
            # 1. 生成查询向量
            query_vector = self._generate_embedding(query)
            if not query_vector:
                print("[VectorSearcher] 查询向量生成失败")
                return []

            # 2. FAISS 粗筛（放大候选池以便过滤）
            searcher = _get_pipeline_searcher()
            idx = searcher.index
            id_map = searcher.meta.get("id_map", [])

            search_k = max(top_k * 5, 100)
            qv = np.asarray([query_vector], dtype=np.float32)
            distances, indices = idx.search(qv, min(search_k, idx.ntotal))

            # 3. 过滤候选（fund_code / source_file / chunk_range）
            _ = self._build_filter_expression(
                fund_code=fund_code,
                source_file=source_file,
                chunk_range=chunk_range,
                intent=intent,
            )
            fund_code_norm = _norm_fund_code(fund_code)
            source_file_norm = (source_file or "").strip()

            candidates = []
            seen = set()
            for doc_id, dist in zip(indices[0], distances[0]):
                if doc_id < 0 or doc_id >= len(id_map):
                    continue
                info = id_map[doc_id]

                if fund_code_norm and _norm_fund_code(info.get("fund_code", "")) != fund_code_norm:
                    continue
                if source_file_norm:
                    doc_name = info.get("doc_name", "")
                    if (doc_name + ".pdf") != source_file_norm and doc_name != source_file_norm:
                        continue
                if chunk_range and any(v is not None for v in chunk_range):
                    start_chunk, end_chunk = chunk_range
                    chunk_idx = info.get("chunk_idx", 0)
                    if start_chunk is not None and chunk_idx < start_chunk:
                        continue
                    if end_chunk is not None and chunk_idx > end_chunk:
                        continue

                gid = info.get("global_id", "")
                if not gid or gid in seen:
                    continue
                seen.add(gid)
                candidates.append((info, float(dist)))
                if len(candidates) >= top_k:
                    break

            # 4. ES 回捞完整原文（含完整 text / page_num / short_name）
            es_docs = _es_fetch_by_ids(
                self._es_config, [c[0].get("global_id", "") for c in candidates]
            )

            formatted_results = []
            for info, dist in candidates:
                gid = info.get("global_id", "")
                es = es_docs.get(gid, {})
                raw = {
                    "_source": {
                        "global_id": gid,
                        "chunk_id": es.get("chunk_id", info.get("chunk_idx", 0)),
                        "source_file": es.get("source_file") or (info.get("doc_name", "") + ".pdf"),
                        "page_num": es.get("page_num", ""),
                        "text": es.get("text") or info.get("text", ""),
                        "fund_code": es.get("fund_code") or info.get("fund_code", ""),
                        "date": es.get("date") or info.get("date", ""),
                        "short_name": es.get("short_name", ""),
                    }
                }
                # FAISS IP 得分即 cosine 相似度，越大越相似，直接作为 score
                formatted_results.append(self._format_search_result(raw, dist, "vector"))

            print(f"[VectorSearcher] 向量检索完成，返回 {len(formatted_results)} 条结果")
            return formatted_results

        except Exception as e:
            print(f"[VectorSearcher] 向量检索失败: {e}")
            return []

    def _generate_embedding(self, text: str) -> Optional[List[float]]:
        """生成文本的向量表示（BGE-base-zh-v1.5, 768维, 与管道索引一致）"""
        try:
            # 限制文本长度，避免超出模型限制
            if len(text) > 8000:
                text = text[:8000]

            searcher = _get_pipeline_searcher()
            vec = searcher.encode([text])
            embedding = vec[0].tolist()
            print(f"[VectorSearcher] 向量生成成功，维度: {len(embedding)}")
            return embedding

        except Exception as e:
            print(f"[VectorSearcher] 向量生成失败: {e}")
            return None

    def _build_search_params(self) -> Dict[str, Any]:
        """构建向量搜索参数（兼容保留，FAISS 直接搜索，无需参数）"""
        return {"metric_type": "IP", "params": {"nprobe": 16}}

    def _build_filter_expression(
        self,
        fund_code: Optional[str] = None,
        source_file: Optional[str] = None,
        chunk_range: Optional[tuple] = None,
        intent: str = "content"
    ) -> Optional[str]:
        """构建过滤条件（兼容 Milvus 表达式风格，用于说明过滤范围）"""
        conditions = []

        _ = intent  # 保留参数，便于根据意图调整过滤策略

        if fund_code:
            conditions.append(f'fund_code == "{fund_code}"')

        if source_file:
            conditions.append(f'source_file == "{source_file}"')

        if chunk_range and any(value is not None for value in chunk_range):
            start_chunk, end_chunk = chunk_range
            if start_chunk is not None:
                conditions.append(f'chunk_id >= {start_chunk}')
            if end_chunk is not None:
                conditions.append(f'chunk_id <= {end_chunk}')

        return " and ".join(conditions) if conditions else None

    def _process_search_results(self, milvus_results) -> List[SearchResult]:
        """[兼容保留] 原 Milvus 结果处理已由 search() 内联完成"""
        return []

    def close_connection(self):
        """关闭连接（FAISS 无持久连接）"""
        print("[VectorSearcher] FAISS 连接已关闭（无持久连接）")
