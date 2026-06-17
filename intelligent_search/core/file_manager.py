#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
招募说明书文件管理模块
负责文件名查询、ES搜索等功能
"""

import sys
import os
from typing import Optional
from elasticsearch import Elasticsearch

# 设置路径
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
sys.path.insert(0, parent_dir)


class FileManager:
    """招募说明书文件管理类（ES版，替代MySQL）"""
    
    ES_HOST = "http://localhost:9200"
    ES_INDEX = "reits_announcements"
    
    def __init__(self):
        """初始化文件管理器"""
        self.es = Elasticsearch([self.ES_HOST])
        # Quick connectivity check
        try:
            self.es.info()
            print("[FileManager] ES连接成功，文件管理器初始化完成")
        except Exception:
            print("[FileManager] ⚠️ ES连接失败，文件管理器初始化完成（将在查询时重试）")
    
    def determine_prospectus_file(self, fund_code: str, is_expansion: bool) -> Optional[str]:
        """确定目标招募说明书文件名（从ES查询）"""
        
        print(f"[FileManager] 查询{'扩募' if is_expansion else '首发'}招募说明书文件名...")
        
        try:
            # Build ES query: fund_code + source_file contains 招募说明书
            must_clauses = [
                {"term": {"fund_code": fund_code}},
                {"wildcard": {"source_file": "*招募说明书*"}},
                {"bool": {"must_not": {"wildcard": {"source_file": "*提示性*"}}}},
            ]
            
            if not is_expansion:
                must_clauses.append(
                    {"bool": {"must_not": {"wildcard": {"source_file": "*扩募*"}}}}
                )
            else:
                must_clauses.append(
                    {"wildcard": {"source_file": "*扩募*"}}
                )
            
            body = {
                "size": 1,
                "query": {"bool": {"must": must_clauses}},
                "sort": [{"date": "asc"}],
                "_source": ["source_file", "date"],
            }
            
            resp = self.es.search(index=self.ES_INDEX, body=body)
            hits = resp["hits"]["hits"]
            
            if hits:
                source = hits[0]["_source"]
                file_name = source.get("source_file", "")
                date = source.get("date", "")
                print(f"[FileManager] 找到{'扩募' if is_expansion else '首发'}招募说明书: {file_name} (日期: {date})")
                return file_name
            else:
                print(f"[FileManager] 未找到基金 {fund_code} 的{'扩募' if is_expansion else '首发'}招募说明书")
                return None
                
        except Exception as e:
            print(f"[FileManager] 查询招募说明书文件名异常: {e}")
            return None