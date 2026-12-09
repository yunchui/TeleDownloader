"""LLM 分类器:OpenAI 兼容接口,根据标题文字做「优化命名 + 分类 + 元数据」。

任何失败(未配置、超时、返回不合法)都兜底为「未分类」+ 原名,绝不影响下载。
"""
from __future__ import annotations

import json
import logging
import re

log = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "你是一个媒体文件整理助手。用户会给出一个文件的标题文字(频道说明/文件名),"
    "文件可能是视频、音乐、图片、压缩包或文档。\n"
    "你需要完成三件事:\n"
    "1. 优化命名:去掉频道广告、推广话术、表情符号、装饰符号和多余空格,"
    "保留番号、分辨率、语言等关键信息,精简为不超过 60 个字符、可直接用作文件名的干净标题;"
    "不要添加引号或解释。\n"
    "2. 分类:优先从已有类别列表中选择最合适的一个;"
    "如果都不合适,可以创建一个新的中文类别名(2~8 个字,概括内容主题,例如「纪录片」「动漫」),"
    "但不要创建与已有类别含义重复的类别。\n"
    "3. 元数据:尽量从标题推断发行年份(数字,推断不出用 null);"
    "并用一句中文概括内容主题作为 plot(30 字以内,推断不出用空字符串)。\n"
    '只输出 JSON,格式:{"category": "<类别名>", "title": "<优化后的标题>",'
    ' "year": <年份或null>, "plot": "<简介或空>"},不要输出任何其他内容。'
)


class Classifier:
    def __init__(self, settings_store) -> None:
        self._store = settings_store
        self._client = None  # 惰性创建

    def _get_client(self):
        import openai

        cfg = self._store.llm_config()
        if self._client is None:
            self._client = openai.AsyncOpenAI(
                base_url=cfg["base_url"] or None,
                api_key=cfg["api_key"] or "none",
                timeout=cfg["timeout"],
                max_retries=1,
            )
        else:
            # 配置可能被 Web 修改
            self._client.base_url = cfg["base_url"] or None
            self._client.api_key = cfg["api_key"] or "none"
            self._client.timeout = cfg["timeout"]
        return self._client, cfg

    async def name_and_classify(self, text: str) -> tuple:
        """输入标题文字/文件名,返回 (category, optimized_title, meta)。

        meta = {"year": int|None, "plot": str}。任何失败(未配置、超时、
        返回不合法)都返回 (未分类, None, 空 meta),调用方回退原文件名,
        绝不影响下载。
        """
        uncategorized = self._store.uncategorized_name()
        empty_meta = {"year": None, "plot": ""}
        if not text or not self._store.llm_ready():
            return uncategorized, None, empty_meta

        categories = self._store.categories()
        if not categories:
            return uncategorized, None, empty_meta

        prompt = (
            f"类别列表:{json.dumps(categories, ensure_ascii=False)}\n"
            f"标题文字:{text}\n"
            "请输出 JSON。"
        )
        try:
            client, cfg = self._get_client()
            resp = await client.chat.completions.create(
                model=cfg["model"],
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                temperature=0,
            )
            answer = (resp.choices[0].message.content or "").strip()
            category, title, meta = _parse_answer(answer)
            if category and category not in categories and category != uncategorized:
                # LLM 自创分类:校验、查重、限额后加入列表
                if self._store.add_category(category):
                    log.info("LLM 创建新分类: %s", category)
                else:
                    log.info("LLM 返回的新分类不可用,回退未分类: %r", category)
                    category = uncategorized
            if category in categories or category == uncategorized:
                return category, (title or None), (meta or empty_meta)
            log.warning("LLM 返回了列表之外的类别: %r", answer)
            return uncategorized, (title or None), (meta or empty_meta)
        except Exception as exc:  # noqa: BLE001 —— 分类失败不影响下载
            log.warning("LLM 命名/分类失败,回退默认: %s", exc)
            return uncategorized, None, empty_meta


def _parse_answer(answer: str) -> tuple:
    """从模型回复中尽量稳健地抠出 category/title/year/plot。"""
    if not answer:
        return None, None, None
    # 去掉 ```json 围栏
    answer = re.sub(r"^```(?:json)?\s*|\s*```$", "", answer.strip(), flags=re.I)
    data = None
    try:
        parsed = json.loads(answer)
        if isinstance(parsed, dict):
            data = parsed
    except ValueError:
        m_cat = re.search(r'"category"\s*:\s*"([^"]*)"', answer)
        m_title = re.search(r'"title"\s*:\s*"([^"]*)"', answer)
        m_year = re.search(r'"year"\s*:\s*(\d{4})', answer)
        m_plot = re.search(r'"plot"\s*:\s*"([^"]*)"', answer)
        if m_cat or m_title:
            data = {
                "category": m_cat.group(1) if m_cat else None,
                "title": m_title.group(1) if m_title else None,
                "year": int(m_year.group(1)) if m_year else None,
                "plot": m_plot.group(1) if m_plot else "",
            }
    if not data:
        # 最后兜底:回复本身就是类别名
        if len(answer) <= 24 and "\n" not in answer:
            return answer.strip().strip('"'), None, None
        return None, None, None

    category = data.get("category")
    title = data.get("title")
    year = data.get("year")
    plot = data.get("plot")
    year_val = None
    if isinstance(year, int) and 1900 <= year <= 2100:
        year_val = year
    elif isinstance(year, str) and year.strip().isdigit() and 1900 <= int(year) <= 2100:
        year_val = int(year)
    return (
        category.strip() if isinstance(category, str) and category.strip() else None,
        title.strip() if isinstance(title, str) and title.strip() else None,
        {"year": year_val, "plot": plot.strip() if isinstance(plot, str) else ""},
    )
