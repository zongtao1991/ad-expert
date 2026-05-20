#!/usr/bin/env python3
"""
ad_expert.py — 广告分析专家系统
报表规范化 → 评分引擎 → AI 深度分析 → 飞书自动播报

Usage:
    python ad_expert.py                          # 处理 ./reports 下所有 CSV
    python ad_expert.py --file report.csv        # 处理指定文件
    python ad_expert.py --platform meta_ads      # 指定平台映射
    python ad_expert.py --dry-run                # 仅分析不推送飞书
    python ad_expert.py --config alt_config.json # 使用其他配置
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import hmac
import base64
import glob
import json
import logging
import os
import shutil
import sys
import time
import traceback
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Optional

import pandas as pd
import numpy as np
import requests

# ─────────────────────────────────────────────
# 0. CONFIG & LOGGING
# ─────────────────────────────────────────────

def load_config(path: str = "config.json") -> dict:
    """加载配置文件，失败时抛出明确错误。"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"配置文件不存在: {p.resolve()}")
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def setup_logging(log_file: str) -> logging.Logger:
    logger = logging.getLogger("ad_expert")
    logger.setLevel(logging.DEBUG)
    fmt = logging.Formatter(
        "[%(asctime)s] %(levelname)-7s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    # 控制台
    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)
    logger.addHandler(ch)
    # 文件
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    return logger


# ─────────────────────────────────────────────
# 1. DATA CLEANING MODULE
# ─────────────────────────────────────────────

class DataCleaner:
    """数据清洗 — 去噪、字段对齐、异常值处理"""

    def __init__(self, config: dict, logger: logging.Logger):
        self.cfg = config["cleaning"]
        self.field_map = config.get("field_mapping", {})
        self.log = logger

    def load_and_map(self, filepath: str, platform: str | None = None) -> pd.DataFrame:
        """读取 CSV 并将字段映射为标准字段。"""
        df = pd.read_csv(filepath, encoding="utf-8-sig")
        self.log.info(f"读取 {filepath}: {len(df)} 行, 字段: {list(df.columns)}")

        # 自动检测平台
        if platform is None:
            platform = self._detect_platform(df)
        if platform and platform in self.field_map:
            mapping = self.field_map[platform]
            df = df.rename(columns=mapping)
            self.log.info(f"字段映射 [{platform}] 完成")
        else:
            # 尝试小写匹配
            df.columns = [c.strip().lower() for c in df.columns]
            self.log.warning("未匹配平台映射，使用小写原始字段")

        return df

    def _detect_platform(self, df: pd.DataFrame) -> str | None:
        """根据字段名推断平台。"""
        cols = set(c.lower() for c in df.columns)
        for platform, mapping in self.field_map.items():
            source_cols = set(k.lower() for k in mapping.keys())
            overlap = cols & source_cols
            if len(overlap) >= 3:
                self.log.info(f"自动识别平台: {platform} (匹配 {len(overlap)} 个字段)")
                return platform
        return None

    def clean(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        主清洗流程:
        1. 去空值
        2. 去坏账 (0 点击有消耗)
        3. 异常值裁剪
        4. 派生指标
        """
        original_len = len(df)
        snapshot = df.copy()  # 保留快照用于回滚

        try:
            df = self._fill_nulls(df)
            df = self._remove_bad_debt(df)
            df = self._clip_outliers(df)
            df = self._derive_metrics(df)
            self.log.info(
                f"清洗完成: {original_len} → {len(df)} 行 "
                f"(移除 {original_len - len(df)} 行)"
            )
            return df
        except Exception as e:
            self.log.error(f"清洗过程出错，回滚至原始数据: {e}")
            return self._derive_metrics_safe(snapshot)

    def _fill_nulls(self, df: pd.DataFrame) -> pd.DataFrame:
        """空值处理 — 数值列用中位数/0填充。"""
        numeric_cols = df.select_dtypes(include=[np.number]).columns
        strategy = self.cfg.get("null_fill_strategy", "median")

        null_counts = df[numeric_cols].isnull().sum()
        if null_counts.any():
            self.log.info(f"空值统计:\n{null_counts[null_counts > 0]}")

        for col in numeric_cols:
            if df[col].isnull().any():
                if strategy == "median":
                    fill_val = df[col].median()
                elif strategy == "mean":
                    fill_val = df[col].mean()
                else:
                    fill_val = 0
                # 如果整列都是 NaN，填 0
                if pd.isna(fill_val):
                    fill_val = 0
                df[col] = df[col].fillna(fill_val)

        # 非数值列填空字符串
        for col in df.select_dtypes(exclude=[np.number]).columns:
            df[col] = df[col].fillna("unknown")

        return df

    def _remove_bad_debt(self, df: pd.DataFrame) -> pd.DataFrame:
        """去坏账: 有消耗但 0 点击的行。"""
        if "clicks" not in df.columns or "spend" not in df.columns:
            return df

        threshold = self.cfg.get("zero_click_spend_threshold", 0)
        bad_mask = (df["clicks"] <= 0) & (df["spend"] > threshold)
        bad_count = bad_mask.sum()
        if bad_count > 0:
            bad_spend = df.loc[bad_mask, "spend"].sum()
            self.log.warning(
                f"坏账数据: {bad_count} 行, 浪费消耗: ¥{bad_spend:,.2f} — 已标记移除"
            )
            df = df[~bad_mask].copy()
        return df

    def _clip_outliers(self, df: pd.DataFrame) -> pd.DataFrame:
        """IQR 法裁剪数值异常。"""
        factor = self.cfg.get("outlier_iqr_factor", 1.5)
        clip_cols = ["spend", "clicks", "impressions"]
        for col in clip_cols:
            if col not in df.columns:
                continue
            q1, q3 = df[col].quantile(0.25), df[col].quantile(0.75)
            iqr = q3 - q1
            if iqr == 0:
                continue
            lower, upper = q1 - factor * iqr, q3 + factor * iqr
            outliers = ((df[col] < lower) | (df[col] > upper)).sum()
            if outliers > 0:
                df[col] = df[col].clip(lower=max(lower, 0), upper=upper)
                self.log.info(f"[{col}] 裁剪 {outliers} 个异常值 → [{max(lower,0):.1f}, {upper:.1f}]")
        return df

    def _derive_metrics(self, df: pd.DataFrame) -> pd.DataFrame:
        """派生标准指标: CTR, CPC, CVR, ROI, CPA"""
        if "impressions" in df.columns and "clicks" in df.columns:
            df["ctr"] = np.where(
                df["impressions"] > 0,
                df["clicks"] / df["impressions"],
                0,
            )

        if "clicks" in df.columns and "spend" in df.columns:
            df["cpc"] = np.where(
                df["clicks"] > 0, df["spend"] / df["clicks"], 0
            )

        if "conversions" in df.columns and "clicks" in df.columns:
            df["cvr"] = np.where(
                df["clicks"] > 0, df["conversions"] / df["clicks"], 0
            )

        if "revenue" in df.columns and "spend" in df.columns:
            df["roi"] = np.where(
                df["spend"] > 0, df["revenue"] / df["spend"], 0
            )

        if "spend" in df.columns and "conversions" in df.columns:
            df["cpa"] = np.where(
                df["conversions"] > 0, df["spend"] / df["conversions"], 0
            )

        return df

    def _derive_metrics_safe(self, df: pd.DataFrame) -> pd.DataFrame:
        """安全版派生指标 — 回滚时使用，不抛异常。"""
        try:
            return self._derive_metrics(df)
        except Exception:
            return df


# ─────────────────────────────────────────────
# 2. SCORING ENGINE
# ─────────────────────────────────────────────

@dataclass
class ScoreResult:
    ad_group: str
    campaign: str
    score: float
    tier: str  # Scaling / Watchlist / Drain
    roi: float
    cvr: float
    cpa: float
    cpa_variance: float
    spend: float
    revenue: float
    conversions: float
    details: dict = field(default_factory=dict)


class ScoreEngine:
    """
    资产健康评分引擎
    Score = (ROI × w_roi) + (CVR × w_cvr) - (CPA_Variance × w_cpa_var)
    归一化至 0-100
    """

    def __init__(self, config: dict, logger: logging.Logger):
        self.weights = config["scoring"]["weights"]
        self.thresholds = config["scoring"]["thresholds"]
        self.norm = config["scoring"]["normalization"]
        self.log = logger

    def score_all(self, df: pd.DataFrame) -> list[ScoreResult]:
        """对每个广告组计算健康分。"""
        required = {"roi", "cvr", "cpa", "spend"}
        missing = required - set(df.columns)
        if missing:
            self.log.error(f"缺少评分所需字段: {missing}")
            return []

        # 计算全局 CPA 均值用于 variance
        global_cpa = df["cpa"].mean() if df["cpa"].mean() > 0 else 1

        results: list[ScoreResult] = []
        for idx, row in df.iterrows():
            try:
                result = self._score_row(row, global_cpa)
                results.append(result)
            except Exception as e:
                self.log.warning(f"行 {idx} 评分失败: {e}")

        # 排序: Scaling > Watchlist > Drain, 分数降序
        tier_order = {"Scaling": 0, "Watchlist": 1, "Drain": 2}
        results.sort(key=lambda r: (tier_order.get(r.tier, 9), -r.score))

        # 统计
        tier_counts = {}
        for r in results:
            tier_counts[r.tier] = tier_counts.get(r.tier, 0) + 1
        self.log.info(f"评分完成: {len(results)} 个广告组 → {tier_counts}")

        return results

    def _score_row(self, row: pd.Series, global_cpa: float) -> ScoreResult:
        """计算单行分数。"""
        roi_raw = float(row.get("roi", 0))
        cvr_raw = float(row.get("cvr", 0))
        cpa_raw = float(row.get("cpa", 0))

        # CPA 方差 = |当前 CPA - 全局均值| / 全局均值
        cpa_variance = abs(cpa_raw - global_cpa) / global_cpa if global_cpa > 0 else 0

        # 归一化到 0-1
        roi_norm = min(roi_raw / self.norm["roi_cap"], 1.0)
        cvr_norm = min(cvr_raw / self.norm["cvr_cap"], 1.0)
        cpav_norm = min(cpa_variance / self.norm["cpa_variance_cap"], 1.0)

        # 加权评分 → 映射到 0-100
        raw_score = (
            roi_norm * self.weights["roi"]
            + cvr_norm * self.weights["cvr"]
            - cpav_norm * self.weights["cpa_variance"]
        )
        # raw_score 理论范围 [-0.2, 0.8], 映射到 [0, 100]
        score = max(0, min(100, (raw_score + 0.2) / 1.0 * 100))

        # 分类
        if score >= self.thresholds["scaling_min"]:
            tier = "Scaling"
        elif score >= self.thresholds["watchlist_min"]:
            tier = "Watchlist"
        else:
            tier = "Drain"

        return ScoreResult(
            ad_group=str(row.get("ad_group", row.get("adgroup", f"row_{row.name}"))),
            campaign=str(row.get("campaign", "unknown")),
            score=round(score, 1),
            tier=tier,
            roi=round(roi_raw, 3),
            cvr=round(cvr_raw, 4),
            cpa=round(cpa_raw, 2),
            cpa_variance=round(cpa_variance, 3),
            spend=round(float(row.get("spend", 0)), 2),
            revenue=round(float(row.get("revenue", 0)), 2),
            conversions=round(float(row.get("conversions", 0)), 1),
            details={
                "roi_norm": round(roi_norm, 3),
                "cvr_norm": round(cvr_norm, 3),
                "cpav_norm": round(cpav_norm, 3),
                "raw_score": round(raw_score, 4),
            },
        )


# ─────────────────────────────────────────────
# 3. AI INSIGHT AGENT
# ─────────────────────────────────────────────

class InsightAgent:
    """AI 决策建议生成 — 拒绝平铺直叙，给出可执行动作。"""

    def __init__(self, config: dict, logger: logging.Logger):
        self.cfg = config.get("ai", {})
        self.log = logger
        self.enabled = self.cfg.get("enabled", False)
        self.api_key = os.environ.get(self.cfg.get("api_key_env", ""), "")

    def generate(self, results: list[ScoreResult], df_summary: dict) -> str:
        """生成 AI 分析报告。"""
        if not self.enabled or not self.api_key:
            self.log.info("AI 分析已禁用或缺少 API Key，使用规则引擎生成建议")
            return self._rule_based_insights(results, df_summary)

        prompt = self._build_prompt(results, df_summary)
        try:
            return self._call_llm(prompt)
        except Exception as e:
            self.log.error(f"AI 调用失败，回退规则引擎: {e}")
            return self._rule_based_insights(results, df_summary)

    def _build_prompt(self, results: list[ScoreResult], summary: dict) -> str:
        """构建分析提示词。"""
        lines = ["## 今日广告数据摘要\n"]
        lines.append(f"- 总消耗: ¥{summary.get('total_spend', 0):,.2f}")
        lines.append(f"- 总收入: ¥{summary.get('total_revenue', 0):,.2f}")
        lines.append(f"- 整体 ROI: {summary.get('overall_roi', 0):.2f}")
        lines.append(f"- 广告组数: {len(results)}")
        lines.append("")

        for tier_name in ["Scaling", "Watchlist", "Drain"]:
            tier_items = [r for r in results if r.tier == tier_name]
            if not tier_items:
                continue
            lines.append(f"\n### {tier_name} ({len(tier_items)} 个)")
            for r in tier_items[:10]:  # 最多 10 个
                lines.append(
                    f"- [{r.score}分] {r.campaign}/{r.ad_group} | "
                    f"消耗¥{r.spend:,.0f} ROI={r.roi:.2f} CVR={r.cvr:.2%} CPA=¥{r.cpa:.0f}"
                )

        lines.append("\n## 请给出：")
        lines.append("1. 对每个 Drain 资产：关停理由（一句话，锋利直接）")
        lines.append("2. 对每个 Scaling 资产：加预算建议（具体金额或比例）")
        lines.append("3. 对 Watchlist 资产：观察策略")
        lines.append("4. 整体投放策略建议（不超过3条）")

        return "\n".join(lines)

    def _call_llm(self, prompt: str) -> str:
        """调用 LLM API。"""
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.cfg.get("model", "gpt-4o"),
            "messages": [
                {"role": "system", "content": self.cfg.get("system_prompt", "")},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": self.cfg.get("max_tokens", 2000),
            "temperature": self.cfg.get("temperature", 0.3),
        }
        resp = requests.post(
            f"{self.cfg['api_base']}/chat/completions",
            headers=headers,
            json=payload,
            timeout=60,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]

    def _rule_based_insights(self, results: list[ScoreResult], summary: dict) -> str:
        """规则引擎 — 无 AI 时的降级方案。"""
        lines = ["# 📊 广告资产分析报告（规则引擎）\n"]
        lines.append(f"**日期:** {dt.date.today()}")
        lines.append(f"**总消耗:** ¥{summary.get('total_spend', 0):,.2f}")
        lines.append(f"**总收入:** ¥{summary.get('total_revenue', 0):,.2f}")
        lines.append(f"**整体 ROI:** {summary.get('overall_roi', 0):.2f}\n")

        # Drain — 关停建议
        drains = [r for r in results if r.tier == "Drain"]
        if drains:
            lines.append("## 🔴 沉没资产 — 建议关停\n")
            for r in drains:
                reason = self._drain_reason(r)
                lines.append(f"- **{r.campaign}/{r.ad_group}** [{r.score}分]")
                lines.append(f"  消耗 ¥{r.spend:,.0f} | ROI {r.roi:.2f} | CPA ¥{r.cpa:.0f}")
                lines.append(f"  ⛔ 关停理由: {reason}\n")

        # Scaling — 加预算建议
        scalings = [r for r in results if r.tier == "Scaling"]
        if scalings:
            lines.append("## 🟢 核心资产 — 建议加码\n")
            for r in scalings:
                suggestion = self._scaling_suggestion(r)
                lines.append(f"- **{r.campaign}/{r.ad_group}** [{r.score}分]")
                lines.append(f"  消耗 ¥{r.spend:,.0f} | ROI {r.roi:.2f} | CVR {r.cvr:.2%}")
                lines.append(f"  🚀 建议: {suggestion}\n")

        # Watchlist
        watchlist = [r for r in results if r.tier == "Watchlist"]
        if watchlist:
            lines.append("## 🟡 潜力资产 — 持续观察\n")
            for r in watchlist:
                lines.append(
                    f"- **{r.campaign}/{r.ad_group}** [{r.score}分] "
                    f"ROI {r.roi:.2f} | CVR {r.cvr:.2%} — 再观察 24-48h"
                )

        # 整体建议
        lines.append("\n## 📌 整体策略\n")
        total_drain_spend = sum(r.spend for r in drains)
        if total_drain_spend > 0:
            lines.append(
                f"1. 立即关停 {len(drains)} 个沉没资产，释放预算 ¥{total_drain_spend:,.0f}"
            )
        if scalings:
            avg_roi = np.mean([r.roi for r in scalings])
            lines.append(
                f"2. 核心资产均 ROI {avg_roi:.2f}，建议将释放预算的 70% 追加至 Top3"
            )
        lines.append("3. Watchlist 资产设置 48h 观察期，达标晋升，不达标降级")

        return "\n".join(lines)

    def _drain_reason(self, r: ScoreResult) -> str:
        """为 Drain 资产生成关停理由。"""
        reasons = []
        if r.roi < 0.5:
            reasons.append(f"ROI 仅 {r.roi:.2f}，每投 1 元只回收 {r.roi:.0%}")
        if r.cpa_variance > 1.0:
            reasons.append(f"CPA 偏离均值 {r.cpa_variance:.0%}，成本严重失控")
        if r.cvr < 0.005:
            reasons.append(f"CVR {r.cvr:.2%}，几乎无转化能力")
        if r.spend > 0 and r.conversions == 0:
            reasons.append(f"消耗 ¥{r.spend:.0f} 零转化，纯烧钱")
        return "；".join(reasons) if reasons else f"综合评分 {r.score} 远低于阈值，资金效率极差"

    def _scaling_suggestion(self, r: ScoreResult) -> str:
        """为 Scaling 资产生成加预算建议。"""
        if r.roi > 3:
            pct = "50-80%"
        elif r.roi > 2:
            pct = "30-50%"
        else:
            pct = "15-30%"
        extra = r.spend * 0.3  # 默认建议加 30%
        return f"日预算加 {pct}（约 +¥{extra:,.0f}/天），ROI {r.roi:.2f} 支撑扩量空间充足"


# ─────────────────────────────────────────────
# 4. FEISHU CARD BUILDER & PUSH
# ─────────────────────────────────────────────

class FeishuPusher:
    """飞书互动卡片推送"""

    def __init__(self, config: dict, logger: logging.Logger):
        self.cfg = config.get("feishu", {})
        self.log = logger
        self.webhook_url = os.environ.get(self.cfg.get("webhook_url_env", ""), "")
        self.webhook_secret = os.environ.get(self.cfg.get("webhook_secret_env", ""), "")

    def push(self, results: list[ScoreResult], insight_text: str, summary: dict) -> bool:
        """推送分析结果到飞书。"""
        if not self.webhook_url:
            self.log.warning("飞书 Webhook URL 未配置，跳过推送")
            return False

        card = self._build_card(results, insight_text, summary)
        return self._send(card)

    def _build_card(self, results: list[ScoreResult], insight: str, summary: dict) -> dict:
        """构建飞书互动卡片 JSON。"""
        title = self.cfg.get("card_title", "📊 广告资产日报")
        color = self.cfg.get("card_color", "blue")
        max_items = self.cfg.get("max_items_per_card", 20)

        # 指标汇总
        header_md = (
            f"**日期:** {dt.date.today()}\n"
            f"**总消耗:** ¥{summary.get('total_spend', 0):,.2f}  |  "
            f"**总收入:** ¥{summary.get('total_revenue', 0):,.2f}  |  "
            f"**ROI:** {summary.get('overall_roi', 0):.2f}\n\n"
            f"广告组: {len(results)} 个  "
            f"🟢 Scaling: {sum(1 for r in results if r.tier=='Scaling')}  "
            f"🟡 Watchlist: {sum(1 for r in results if r.tier=='Watchlist')}  "
            f"🔴 Drain: {sum(1 for r in results if r.tier=='Drain')}"
        )

        # 明细表
        table_lines = ["| 广告组 | 分数 | 分类 | 消耗 | ROI | CVR | CPA |",
                        "| --- | --- | --- | --- | --- | --- | --- |"]
        for r in results[:max_items]:
            tier_emoji = {"Scaling": "🟢", "Watchlist": "🟡", "Drain": "🔴"}.get(r.tier, "⚪")
            table_lines.append(
                f"| {r.ad_group[:20]} | {r.score} | {tier_emoji}{r.tier} | "
                f"¥{r.spend:,.0f} | {r.roi:.2f} | {r.cvr:.2%} | ¥{r.cpa:.0f} |"
            )
        table_md = "\n".join(table_lines)

        # AI 分析摘要 (截取前 800 字符)
        insight_short = insight[:800] + ("..." if len(insight) > 800 else "")

        elements = [
            {"tag": "markdown", "content": header_md},
            {"tag": "hr"},
            {"tag": "markdown", "content": "### 📋 资产明细"},
            {"tag": "markdown", "content": table_md},
            {"tag": "hr"},
            {"tag": "markdown", "content": "### 🧠 AI 分析建议"},
            {"tag": "markdown", "content": insight_short},
        ]

        # 操作按钮
        drains = [r for r in results if r.tier == "Drain"]
        if drains:
            total_drain = sum(r.spend for r in drains)
            elements.append({"tag": "hr"})
            elements.append({
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": f"⛔ 关停 {len(drains)} 个沉没资产 (释放 ¥{total_drain:,.0f})"},
                        "type": "danger",
                        "value": {"action": "stop_drains"},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "📊 查看完整报告"},
                        "type": "default",
                        "value": {"action": "view_report"},
                    },
                ],
            })

        card = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": title},
                    "template": color,
                },
                "elements": elements,
            },
        }
        return card

    def _gen_sign(self, timestamp: str) -> str:
        """生成飞书 Webhook 签名。"""
        string_to_sign = f"{timestamp}\n{self.webhook_secret}"
        hmac_code = hmac.new(
            string_to_sign.encode("utf-8"), digestmod=hashlib.sha256
        ).digest()
        return base64.b64encode(hmac_code).decode("utf-8")

    def _send(self, card: dict) -> bool:
        """发送卡片到飞书。"""
        try:
            payload = card.copy()
            if self.webhook_secret:
                timestamp = str(int(time.time()))
                payload["timestamp"] = timestamp
                payload["sign"] = self._gen_sign(timestamp)

            resp = requests.post(
                self.webhook_url,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=15,
            )
            body = resp.json()
            if body.get("code") == 0 or body.get("StatusCode") == 0:
                self.log.info("✅ 飞书推送成功")
                return True
            else:
                self.log.error(f"飞书推送失败: {body}")
                return False
        except Exception as e:
            self.log.error(f"飞书推送异常: {e}")
            return False


# ─────────────────────────────────────────────
# 5. PIPELINE ORCHESTRATOR
# ─────────────────────────────────────────────

class Pipeline:
    """
    主流水线:
    CSV → 清洗 → 评分 → AI分析 → 飞书推送
    包含完整错误回滚和快照机制。
    """

    def __init__(self, config: dict, logger: logging.Logger):
        self.config = config
        self.log = logger
        self.pipe_cfg = config.get("pipeline", {})

        # 确保目录存在
        for d in ["archive_dir", "snapshot_dir"]:
            Path(self.pipe_cfg.get(d, f"./{d}")).mkdir(parents=True, exist_ok=True)

        self.cleaner = DataCleaner(config, logger)
        self.scorer = ScoreEngine(config, logger)
        self.agent = InsightAgent(config, logger)
        self.feishu = FeishuPusher(config, logger)

    def run(
        self,
        files: list[str] | None = None,
        platform: str | None = None,
        dry_run: bool = False,
    ) -> dict:
        """
        执行完整管线。

        Returns:
            dict: 运行结果摘要
        """
        run_id = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        self.log.info(f"{'='*50}")
        self.log.info(f"Pipeline 启动 [run_id={run_id}]")
        self.log.info(f"{'='*50}")

        result = {
            "run_id": run_id,
            "status": "pending",
            "files_processed": 0,
            "total_ad_groups": 0,
            "tiers": {},
            "feishu_pushed": False,
            "errors": [],
        }

        try:
            # 收集文件
            if not files:
                input_dir = self.pipe_cfg.get("input_dir", "./reports")
                files = sorted(glob.glob(os.path.join(input_dir, "*.csv")))
            if not files:
                self.log.warning("无 CSV 文件可处理")
                result["status"] = "no_data"
                return result

            # 合并所有文件
            dfs: list[pd.DataFrame] = []
            for f in files:
                try:
                    df = self.cleaner.load_and_map(f, platform)
                    dfs.append(df)
                    result["files_processed"] += 1
                except Exception as e:
                    self.log.error(f"文件 {f} 加载失败: {e}")
                    result["errors"].append(f"load_error: {f}: {str(e)}")

            if not dfs:
                result["status"] = "all_files_failed"
                return result

            merged = pd.concat(dfs, ignore_index=True)
            self.log.info(f"合并后: {len(merged)} 行")

            # 保存原始快照
            snapshot_path = Path(self.pipe_cfg.get("snapshot_dir", "./snapshots"))
            merged.to_csv(snapshot_path / f"raw_{run_id}.csv", index=False)

            # 清洗
            cleaned = self.cleaner.clean(merged)
            cleaned.to_csv(snapshot_path / f"cleaned_{run_id}.csv", index=False)

            # 过滤低展示量
            min_imp = self.config["cleaning"].get("min_impressions", 100)
            if "impressions" in cleaned.columns:
                before = len(cleaned)
                cleaned = cleaned[cleaned["impressions"] >= min_imp].copy()
                self.log.info(f"展示量过滤 (<{min_imp}): {before} → {len(cleaned)} 行")

            if cleaned.empty:
                self.log.warning("清洗后无有效数据")
                result["status"] = "empty_after_clean"
                return result

            # 评分
            scores = self.scorer.score_all(cleaned)
            result["total_ad_groups"] = len(scores)

            for tier in ["Scaling", "Watchlist", "Drain"]:
                items = [s for s in scores if s.tier == tier]
                result["tiers"][tier] = len(items)

            # 保存评分
            scores_data = [asdict(s) for s in scores]
            with open(snapshot_path / f"scores_{run_id}.json", "w", encoding="utf-8") as f:
                json.dump(scores_data, f, ensure_ascii=False, indent=2)

            # 数据摘要
            summary = {
                "total_spend": float(cleaned["spend"].sum()) if "spend" in cleaned.columns else 0,
                "total_revenue": float(cleaned["revenue"].sum()) if "revenue" in cleaned.columns else 0,
                "overall_roi": 0,
            }
            if summary["total_spend"] > 0:
                summary["overall_roi"] = round(
                    summary["total_revenue"] / summary["total_spend"], 2
                )

            # AI 分析
            self.log.info("正在生成 AI 分析...")
            insight = self.agent.generate(scores, summary)

            # 保存分析报告
            report_path = snapshot_path / f"report_{run_id}.md"
            with open(report_path, "w", encoding="utf-8") as f:
                f.write(insight)
            self.log.info(f"分析报告已保存: {report_path}")

            # 飞书推送
            if not dry_run:
                result["feishu_pushed"] = self.feishu.push(scores, insight, summary)
            else:
                self.log.info("Dry-run 模式，跳过飞书推送")

            # 归档
            if self.pipe_cfg.get("auto_archive", True) and not dry_run:
                archive_dir = Path(self.pipe_cfg.get("archive_dir", "./reports/archive"))
                for f in files:
                    try:
                        dest = archive_dir / f"{run_id}_{Path(f).name}"
                        shutil.move(f, dest)
                        self.log.info(f"已归档: {f} → {dest}")
                    except Exception as e:
                        self.log.warning(f"归档失败: {f}: {e}")

            result["status"] = "success"
            self.log.info(f"Pipeline 完成 ✅ {result}")

        except Exception as e:
            result["status"] = "error"
            result["errors"].append(traceback.format_exc())
            self.log.error(f"Pipeline 异常: {e}\n{traceback.format_exc()}")

        return result


# ─────────────────────────────────────────────
# 6. CLI ENTRY POINT
# ─────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="广告分析专家系统 — 报表清洗 → 评分 → AI分析 → 飞书播报"
    )
    parser.add_argument("--config", default="config.json", help="配置文件路径")
    parser.add_argument("--file", nargs="*", help="指定 CSV 文件（默认读取 reports/）")
    parser.add_argument("--platform", help="平台名 (google_ads/meta_ads/tiktok_ads)")
    parser.add_argument("--dry-run", action="store_true", help="仅分析不推送")
    args = parser.parse_args()

    config = load_config(args.config)
    logger = setup_logging(config.get("pipeline", {}).get("log_file", "ad_expert.log"))

    pipeline = Pipeline(config, logger)
    result = pipeline.run(
        files=args.file,
        platform=args.platform,
        dry_run=args.dry_run,
    )

    # 输出结果
    print(f"\n{'='*50}")
    print(f"运行结果: {json.dumps(result, ensure_ascii=False, indent=2)}")
    print(f"{'='*50}")

    sys.exit(0 if result["status"] == "success" else 1)


if __name__ == "__main__":
    main()
