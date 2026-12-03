---
name: train_ticket
description: 查中国铁路车次、余票、票价。用户提到「高铁/动车/火车/车次/几点的车/车票/票价/查票」时使用。
mcp: 12306
triggers: [高铁, 动车, 火车, 车次, 车票, 票价, 查票, 出发]
port: 8000
health: http://127.0.0.1:8000/health
idle_ttl: 600
launch_cwd: mcp-server-12306
launch_env:
  PYTHONPATH: src
  PYTHONUTF8: "1"
launch_cmd:
  - "{python}"
  - "-m"
  - "mcp_12306.server"
---
# 火车票查询（12306 MCP）

## 实现什么
把「出发地 + 目的地 + 日期」转成真实车次列表（车次号 / 时刻 / 历时 / 余票 / 各席别票价）。

## 什么时候用
用户句子里出现出行意图 + 至少一个城市时。只问"推荐酒店"不该触发本 Skill。

## 怎么用
1. 必填 `from_station` / `to_station` / `train_date`（`YYYY-MM-DD`）。
2. 日期留空时先按今天查；今天已无可售车次则自动改查明天，并告知用户。
3. **预售期 15 天**：超出窗口返回空是「没放票」，不是故障，必须如实说明最远可查日期。
4. 票价按 `(出发站, 到达站, 发车时刻)` 匹配，不要只按车次号——同一车次号可能对应多个站对。
5. 普速列车（Z/K/T）没有二等座，票价挂在「硬座」上，取价要依次回退。

## 输出契约
- `all_trains` 非空 = 成功；空 = 必须降级说明原因（未放票 / 已过期 / 无车次），**不得伪造车次**。
- 数据来源字段标记为 `12306-mcp`，仅在真的匹配到数据时才写。

## 失败处理
进程未启动时由 `McpProcessManager.ensure_ready` 冷启动；启动失败则本 Skill 返回空并把
`ticket_source` 置为 `unavailable`，不做任何兜底编造。
