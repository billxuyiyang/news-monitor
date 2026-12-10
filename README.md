# News Monitor · 美股盘中 AI 新闻监控

自动监测美股新闻，用 AI 翻译成中文、判断利多/利空和影响大小，重要消息推送到手机。

> ⚠️ 仅供学习交流，不构成任何投资建议。AI 判断可能出错，请以实际盘面为准。

## 功能

- **中文推送**：抓取 Yahoo 财经、Google 新闻、SEC 公告、美联储公告等免费新闻源，由 AI 翻译并给出 1-5 分的影响评分，重要消息推送到 iPhone（Bark）
- **持仓优先**：每天设置持仓后，相关消息优先推送、门槛更低；支持杠杆 ETF，并自动换算这条消息对你的仓位有利还是不利
- **板块覆盖**：内置 AI 硬件、AI 软件与云、生物科技、医药医疗、加密货币、航空航天等板块，近 100 只标的，可以自行增减
- **盘面反应**：推送后第 5 分钟和第 15 分钟，分别检查股价有没有因为这条消息异动。判断时会扣除大盘影响，对照这只股票平时的波动幅度，并检查成交量、消息发布前是否已经在动、同一时段有没有其他消息，避免把每次涨跌都归因给新闻
- **收盘汇总**：每天美东 16:30 推送当天的重要催化、收盘和盘后涨跌、下一个交易日的财报

只用 Python 自带的库，不需要安装任何依赖。

## 快速开始（Mac）

1. 下载本项目，把 `config.example.json` 复制一份，改名为 `config.json`
2. 申请免费的 Gemini API key：https://aistudio.google.com/apikey ，填进 `llm.api_key`
3. 在 iPhone 上安装 **Bark**，把 App 首页显示的 `https://api.day.app/你的key/` 填进 `push.bark_url`
4. 打开终端，进入项目文件夹：

```bash
python3 news_monitor.py --test-push      # 测试推送
python3 news_monitor.py --test-ai        # 测试 AI
python3 news_monitor.py 持仓 NVDL TSLL    # 设置今天的持仓（可选）
caffeinate -i python3 news_monitor.py    # 开始监控（防止 Mac 睡眠）
```

其他推送方式：配置里的 `push.method` 还支持 `ntfy`（安卓/iPhone）、`wxpusher`、`pushplus`、`wecom`（企业微信群机器人）。

## 常用设置（config.json）

| 设置 | 作用 |
|---|---|
| `sectors` | 板块、成分股、匹配用的英文关键词 |
| `watchlist` | 长期关注的股票 |
| `etf_map` | 杠杆 ETF 对应的正股和倍数 |
| `min_impact_*` | 各类消息的推送门槛（1-5），消息太多就调高 |
| `reaction_check_minutes` | 盘面反应的检查时间点 |
| `data_expectations` | 经济数据的市场预期（比如 CPI），AI 会拿实际值和预期对比 |
| `llm.fallback_models` | 主模型繁忙时依次改用的备用模型 |

## 已知限制

- 免费新闻源通常比专业终端慢 1-5 分钟
- 行情来自 Yahoo 财经的非官方接口，可能限流或失效
- 盘面反应只是统计上的相关性判断，不能证明因果
- 免费版 Gemini 在高峰期可能繁忙，程序会自动切换备用模型

## 安全提示

`config.json`（含 API key 和推送地址）、`monitor.db`、`monitor.log` 都包含个人信息，已经写进 `.gitignore`，**请不要上传**。

## License

MIT
