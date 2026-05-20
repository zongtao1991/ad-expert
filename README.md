# 📊 广告分析专家系统 (Ad Expert)

自动化广告投放分析: CSV 报表 → 数据清洗 → 健康评分 → AI 建议 → 飞书播报

## 快速开始

```bash
pip install -r requirements.txt

# 生成测试数据
python3 generate_sample.py

# 仅分析不推送
python3 ad_expert.py --dry-run

# 完整运行（需配置飞书 Webhook）
export FEISHU_WEBHOOK_URL="https://open.feishu.cn/open-apis/bot/v2/hook/xxx"
export FEISHU_WEBHOOK_SECRET="your-secret"    # 可选
export OPENAI_API_KEY="sk-xxx"                # 可选，无则用规则引擎
python3 ad_expert.py
```

## 架构

```
CSV 报表 → DataCleaner → ScoreEngine → InsightAgent → FeishuPusher
               ↓              ↓              ↓              ↓
           去噪/对齐     健康评分/分类   AI决策建议     互动卡片推送
```

## 模块说明

| 模块 | 功能 |
|------|------|
| `DataCleaner` | 空值填充、坏账去除、IQR 异常裁剪、多平台字段映射 |
| `ScoreEngine` | 加权评分 `Score = ROI×w1 + CVR×w2 - CPA_Var×w3`，分类为 Scaling/Watchlist/Drain |
| `InsightAgent` | LLM API 生成决策建议，无 API Key 时降级为规则引擎 |
| `FeishuPusher` | 飞书互动卡片（含明细表、AI 摘要、操作按钮） |

## 配置 (`config.json`)

所有权重、阈值、字段映射均在 `config.json` 中配置，无需改代码:

- `scoring.weights` — ROI/CVR/CPA_Variance 权重系数
- `scoring.thresholds` — Scaling/Watchlist/Drain 分数边界
- `cleaning` — 清洗参数（最低展示量、空值策略、IQR 因子）
- `field_mapping` — 多平台字段映射（Google/Meta/TikTok）
- `ai` — LLM 配置（模型、温度、system prompt）
- `feishu` — Webhook URL、卡片样式

## 支持平台

自动识别或通过 `--platform` 指定:
- Google Ads
- Meta Ads (Facebook)
- TikTok Ads
- 自定义（在 config.json 添加映射）

## 容错机制

- 清洗异常 → 自动回滚至原始数据
- AI 调用失败 → 降级为规则引擎
- 飞书推送失败 → 记录日志不阻塞
- 每次运行保存快照至 `snapshots/`（原始 → 清洗 → 评分 → 报告）
