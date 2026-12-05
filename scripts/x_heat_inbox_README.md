# x_heat_inbox — 给 Susie / Grok Bot / memeboss

扫链 Python **不能**直接调 Grok Bot 的 X MCP（`search_posts_all` 等）。
KOL 真帖由 agent 拉取后写入本目录，`x_heat.py` 每轮自动读入、打分、匹配 CA、推 【X热】。

## 写入格式

文件：`x_heat_inbox/<任意名>.json`

```json
{
  "posts": [
    {
      "id": "2113010437587718563",
      "username": "blknoiz06",
      "created_at": "2026-10-21T20:52:00.000Z",
      "text": "原文…",
      "url": "https://x.com/blknoiz06/status/2113010437587718563",
      "public_metrics": {
        "like_count": 610,
        "reply_count": 238,
        "retweet_count": 41,
        "quote_count": 23,
        "impression_count": 108648,
        "bookmark_count": 22
      },
      "followers": 1449386,
      "mint": "可选_若帖内有CA",
      "cashtags": ["PUMP"]
    }
  ],
  "source": "x_mcp_search_posts_all"
}
```

## 推荐拉取（agent）

1. 读 `/workspace/scan-bot/config.yaml` → `x_heat.kol_handles`
2. `x` 命名空间 `search_posts_all`：
   - query 例：`(from:0xSunNFT OR from:0xcryptowizard OR from:aa_AFeng OR from:blknoiz06 OR from:traderpow OR from:Cupseyy OR from:Cented7 OR from:orangie) (solana OR pump OR meme OR 币) -is:retweet`
   - `post.fields=created_at,public_metrics,author_id,entities,text`
   - `expansions=author_id` + `user.fields=username,public_metrics`
3. 也可 `search_news` / 加密相关 query 的热点新闻标题写入同结构（`username` 用媒体号）
4. 注意公开 X 读限额：约 30/分钟、1000/天；建议每 15–30 分钟刷新一次、每轮 ≤3 次 search
5. 写完文件即可；**不要**在 inbox 里让脚本替用户发 TG

## Susie 怎么接到

- `push_susie_on_ca: true` 且匹配到 Solana CA 时，`x_heat.py` POST 现有 `susie_webhook_url`
- payload.`track` = `"X热"`；`note` 写明「硬门槛未在此轨判定」
- Susie 应核验：**讨论度、阅读量（impressions）、帖子质量**，硬伤仍否决；热度轨 **不** 覆盖 hardgate

## 启停

```bash
cd /workspace/scan-bot
.venv/bin/python x_heat.py --once --dry-run   # 只打日志
# config: x_heat.push_tg: true 后才推 TG
./start.sh   # 同时拉起 scanner + x_heat + watchdog
./stop.sh
```

## KOL 分批查询（2026-10-22 起 kol_handles = 90 个）

X 搜索 query 上限约 512 字符，90 个 `from:` 一次塞不下，**必须分批**：

```bash
cd /workspace/scan-bot
.venv/bin/python scripts/kol_query_batches.py --suffix '(solana OR pump OR meme OR 币 OR CA) -is:retweet'
# 输出 6 条 query（每条 15 个 handle，约 300 字符），直接逐条喂给 search_posts_all
```

- 每批 ~15 个 handle；脚本自动保证单条 ≤512 字符（`--size` / `--max-len` 可调）
- **轮转**：每轮（20 分钟）只跑 2–3 批，按批次序号轮转，约 40–60 分钟覆盖全部 90 人；
  这样每天 ~150 次 search，远低于 1000/天的公开读限额
- 第 1 批（原 16 位核心大佬）可每轮都跑，其余批轮转
- 每批建议 `max_results=50`、`start_time` = 上次拉取时间，避免重复
- 写入 inbox 时保留 `followers` / `public_metrics`，x_heat.py 会据此打热度分

## Keyword 定向灌帖（2026-11-16）

keyword 路径要统计作者，必须有 `keyword_fill_*.json`（或文件级 `source` 含 `keyword`）。
不要再灌没有 CA / cashtag 的 Solana 闲聊。

由 X热度灌inbox routine 在 KOL 灌帖之后追加：

```bash
cd /workspace/scan-bot
# 1) 从近 18h 预警 / near_miss（可选 --from-vps）生成只含 CA 或 $cashtag 的 query
.venv/bin/python scripts/x_heat_keyword_fill.py queries --from-vps
# 2) 对每条 query 调用 X MCP search_posts_all（max_results=50，-is:retweet；不要搜代币名或 solana 闲聊）
# 3) 把原始结果写成 JSON 后过滤写入（正文不含 CA/cashtag 的帖会被丢掉；0 条不写文件）
.venv/bin/python scripts/x_heat_keyword_fill.py write --posts /tmp/kw_posts.json
# 4) 与 KOL 灌帖一起同步到 VPS
/workspace/scan-bot-deploy/.tools/bin/python /workspace/scan-bot-deploy/remote.py sync-inbox YOUR_VPS_IP
```

写入格式与 KOL 相同，但文件名以 `keyword` 开头，`source` 为 `x_mcp_keyword`。
