#!/usr/bin/env python3
"""生成模拟广告报表数据用于测试"""
import pandas as pd
import numpy as np
import os

np.random.seed(42)
n = 30

campaigns = [f"Campaign_{chr(65+i)}" for i in range(5)]
ad_groups = [f"AdGroup_{i:02d}" for i in range(n)]

data = {
    "campaign": [campaigns[i % len(campaigns)] for i in range(n)],
    "ad_group": ad_groups,
    "impressions": np.random.randint(500, 50000, n),
    "clicks": np.random.randint(10, 2000, n),
    "spend": np.round(np.random.uniform(50, 5000, n), 2),
    "conversions": np.random.randint(0, 100, n),
    "revenue": np.round(np.random.uniform(0, 15000, n), 2),
}

df = pd.DataFrame(data)

# 注入一些坏账数据 (0 clicks but has spend)
df.loc[3, "clicks"] = 0
df.loc[3, "spend"] = 320.5
df.loc[7, "clicks"] = 0
df.loc[7, "spend"] = 150.0

# 注入一些空值
df.loc[12, "revenue"] = None
df.loc[15, "conversions"] = None
df.loc[20, "impressions"] = None

os.makedirs("reports", exist_ok=True)
df.to_csv("reports/sample_report.csv", index=False)
print(f"生成 {len(df)} 行样本数据 → reports/sample_report.csv")
print(df.describe())
