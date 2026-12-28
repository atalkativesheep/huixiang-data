#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
回响 - 自动抓取社会事件与后续进展
- 无 LLM_API_KEY：规则抓取真实新闻/通报，写入 events.json
- 有 LLM_API_KEY：自动抽取五要素、判断状态、生成结构化时间轴
"""

import os
import re
import json
import time
import hashlib
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(BASE_DIR, "events.json")
CST = timezone(timedelta(hours=8))

LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.deepseek.com/chat/completions").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-chat").strip()

MAX_NEWS_PER_RUN = int(os.getenv("MAX_NEWS_PER_RUN", "12"))
MAX_FOLLOW_PER_RUN = int(os.getenv("MAX_FOLLOW_PER_RUN", "20"))
USER_AGENT = "Mozilla/5.0 (Linux; Android 11) AppleWebKit/537.36 Chrome/131.0 Safari/537.36 HuixiangBot/1.0"

# 可自行增删关键词与信源查询
QUERIES = [
    '("情况通报" OR "调查结果" OR "处理决定" OR "问责通报" OR "官方通报") 中国 事件',
    '("事件追踪" OR "最新进展" OR "后续处理" OR "调查组通报") 中国',
    '("食品安全" OR "校园餐" OR "违规排污" OR "安全生产事故" OR "物业纠纷" OR "助学金" OR "虚假带货") ("通报" OR "处罚" OR "调查")',
    '("养老机构" OR "预付费" OR "烂尾" OR "执法争议" OR "司法判决") ("调查" OR "通报" OR "回应")'
]

FOLLOW_QUERY_TEMPLATE = '"{kw}" ("通报" OR "调查结果" OR "处理" OR "问责" OR "判决" OR "最新进展")'

CATEGORY_RULES = [
    ("食品安全", ["食品", "校园餐", "预制菜", "过期", "食堂", "黑作坊", "食材", "外卖"]),
    ("生态环境", ["排污", "污染", "环保", "河道", "废水", "偷排", "生态", "废气", "噪声"]),
    ("公共安全", ["安全", "事故", "坍塌", "燃气", "火灾", "消防", "桥梁", "天桥", "交通", "爆炸", "疏散"]),
    ("法治司法", ["法院", "判决", "执法", "扣车", "刑事", "立案", "撤职", "问责", "冤案", "司法"]),
    ("民生维权", ["物业", "小区", "业主", "欠薪", "维权", "安置", "退费", "公共收益", "消费"]),
    ("科技网络", ["直播", "平台", "AI", "数据", "网络", "带货", "主播", "算法", "诈骗", "手机"]),
    ("财经商业", ["金融", "暴雷", "预付", "公司", "财经", "罚款", "上市", "理财", "中介"]),
    ("文教舆情", ["学校", "学院", "助学金", "教师", "学生", "教材", "学术", "考试", "文旅"]),
]

RESOLVED_WORDS = ["最终调查", "调查结果公布", "处分通报", "判处", "撤职", "吊销", "问责名单", "处罚决定书", "判决"]
ONGOING_WORDS = ["立案调查", "成立调查组", "专案组", "通报", "责令", "停业", "核查", "约谈", "查封"]


def now_cst():
    return datetime.now(CST)


def today_str():
    return now_cst().strftime("%Y-%m-%d")


def md5_short(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()[:8]


def http_get(url: str, timeout=20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def clean_text(s: str) -> str:
    if not s:
        return ""
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def guess_category(text: str) -> str:
    for cat, words in CATEGORY_RULES:
        for w in words:
            if w in text:
                return cat
    return "公共安全"


def guess_status(text: str) -> str:
    if any(w in text for w in RESOLVED_WORDS):
        return "resolved"
    if any(w in text for w in ONGOING_WORDS):
        return "ongoing"
    return "pending"


def fetch_rss_news(query: str, limit=10):
    """抓取 Google News RSS（GitHub Actions 海外环境可访问）"""
    url = "https://news.google.com/rss/search?" + urllib.parse.urlencode({
        "q": query,
        "hl": "zh-CN",
        "gl": "CN",
        "ceid": "CN:zh-Hans"
    })
    items = []
    try:
        raw = http_get(url)
        root = ET.fromstring(raw)
        for item in root.findall(".//item")[:limit]:
            title = clean_text(item.findtext("title") or "")
            link = (item.findtext("link") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            desc = clean_text(item.findtext("description") or "")
            pub_date = today_str()
            if pub:
                try:
                    dt = parsedate_to_datetime(pub).astimezone(CST)
                    pub_date = dt.strftime("%Y-%m-%d")
                except Exception:
                    pass
            if title and link:
                items.append({
                    "title": title,
                    "link": link,
                    "date": pub_date,
                    "summary": desc[:300]
                })
    except Exception as e:
        print(f"[WARN] RSS fetch failed for query={query[:30]}... err={e}")
    return items


def call_llm_structured(news_items):
    """可选：调用大模型将新闻整理成符合字段的结构；无 Key 返回 None"""
    if not LLM_API_KEY or not news_items:
        return None
    prompt = f"""
你是社会公共事件档案整理助手。请把下面新闻条目整理为 JSON 数组，严格输出 JSON，不要 markdown。
字段要求：
id, title, category(从 公共安全/民生维权/法治司法/食品安全/生态环境/科技网络/财经商业/文教舆情 选一个),
status(resolved/ongoing/pending), location, lng, lat, startDate, exposeDate, lastUpdate,
persons, cause, process, dispute, result, resultOrg, docNo, resolvedDate,
timeline: [{{date, text, source, srcType(official/media/net)}}]

规则：
1. 只整理有明确社会事件/官方通报/调查结果的内容，不要普通宣传稿。
2. 如果信息不足，字段写“待补充”或空字符串，不要编造具体处罚数字或人名。
3. timeline 按时间从早到晚，保留新闻真实日期，source 写媒体名，srcType 一般填 media，