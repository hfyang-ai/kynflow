启发式重排在 `backend/app/services/rag/rerank.py`，**不调用任何模型**，就是“已有检索分 + 关键词/路径/标题匹配 + 少量加权 Bonus”。

### 1. 流程

`rerank_documents(query, candidates, limit)` 做三件事：

1. 取前 `max(settings.rag_rerank_top_n, limit)` 个候选，当前配置是 `24`
2. 对每个候选算 `_heuristic_score()`
3. 按 `rerank_score` 降序排序，返回前 `limit` 个

对应 `rerank.py:117-149`。

### 2. 分词

`_tokens()` 在 `rerank.py:9-17`：

- 英文/数字：正则 `[a-z0-9_\-]+`
- 中文：先按单个字拆，再补所有相邻双字组合

例如：

```text
"登录超时" -> ["登", "录", "超", "时", "登录", "录超", "超时"]
```

英文：

```text
"login token auth" -> ["login", "token", "auth"]
```

### 3. 候选文本

`_candidate_text()` 在 `rerank.py:26-35`，把三部分拼成小写文本：

```text
title + metadata.path + snippet
```

匹配时看 query token 是否作为子串出现在这段文本里。

### 4. 打分公式

核心在 `rerank.py:58-114`：

```text
score =
  0.31 * base
+ 0.20 * vector_score
+ 0.16 * keyword_score
+ 0.17 * coverage
+ 0.04 * min(title_hits, 3) / 3
+ 0.02 * min(path_hits, 3) / 3
+ 0.12 * 完整 query 短语命中
+ 0.08 * 至少命中 2 个不同 query token
+ 0.05 * 同时被 vector 和 keyword 召回
+ 0.04/0.02/0 * 新鲜度
+ 0.03 * source_type 命中 query token
```

各项含义：

| 项 | 含义 |
|---|---|
| `base` | 候选原有的 `score`，先 clamp 到 `[0,1]` |
| `vector_score` | 向量检索相似度 |
| `keyword_score` | BM25 / 关键词分 |
| `coverage` | 命中了多少种 query token |
| `title_hits` | title 中命中的 token 数，最多算 3 个 |
| `path_hits` | path 中命中的 token 数，最多算 3 个 |
| `phrase_bonus` | query 完整字符串出现在候选文本里加 `0.12` |
| `source_bonus` | 命中至少 2 个不同 token 加 `0.08` |
| `dual_recall_bonus` | `retrieval.sources` 同时含 `vector` 和 `keyword` 加 `0.05` |
| `freshness_bonus` | metadata 中 `updated_at/created_at/merged_at/closed_at` 30 天内 `0.04`，180 天内 `0.02` |
| `source_type_bonus` | `source_type` 里含 query token 加 `0.03` |

理论加权和最高约 `1.22`，最后会被 `_normalise()` 压回 `[0,1]`。

### 5. 输出

每个候选会被写回这些字段（`rerank.py:128-140`）：

```python
{
    "score": 0.7321,
    "rerank_score": 0.7321,
    "rank_reason": "matched 4/4 query terms, title match, path match, dual recall",
    "retrieval": {
        "rerank_mode": "heuristic",
        "rerank_score": 0.7321,
        "rank_reason": "...",
    },
}
```

`rank_reason` 只是给人看的解释字符串，不参与排序。

### 6. 效果示例

测试 `backend/app/tests/test_rag_rerank.py` 里：

- 文档 A：`score=0.8`, `vector=0.8`，但内容和 query 无关
- 文档 B：`score=0.5`, `vector=0.5`，但 title/path/snippet 命中 `login token auth middleware`

结果是 B 排在 A 前面，因为关键词覆盖、path/title 命中、短语命中和双路召回加起来超过了基础分差距。

### 7. 局限

- 中文是按字和相邻双字切，没有语义理解，容易有噪声
- 纯子串匹配，长文档更容易命中
- 只重排前 `24` 个候选，后面的候选即使更好也不会参与排序
- qwen 的 `relevance_score` 和启发式分数不是同一量纲，所以回退到 heuristic 时会把分数门槛压到 `0.6` 上限，见 `knowledge_base.py:24-26`

简单说：**它是规则打分器，不是语义重排模型；优势是零依赖、快、可解释，劣势是语义能力弱。**