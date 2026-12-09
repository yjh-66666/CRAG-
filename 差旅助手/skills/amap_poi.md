---
name: amap_poi
description: 查目的地城市的酒店、美食、景点。用户提到「住哪/推荐酒店/吃什么/推荐美食/有什么好玩的/景点」时使用。
mcp: amap
triggers: [酒店, 住宿, 住哪, 住哪里, 美食, 吃什么, 景点, 好玩, 推荐]
mode: in_process
idle_ttl: 0
---
# 目的地 POI（高德地图 HTTP API）

## 实现什么
按城市名检索真实 POI（名称 / 地址 / 评分 / 高德跳转链接），供「周边推荐」使用。

## 什么时候用
已确定目的地城市之后。没有城市时先追问，不要瞎猜。

## 怎么用
1. 调用高德 `place/text` 接口，`city` + `keywords`（酒店 / 美食 / 景点）。
2. 结果取前 3 条，拼 `amap_url` 跳转链接。
3. `status != "1"` 或超时 → 返回空列表，`poi_source=unavailable`，**不得拼接模板地点**。

## 输出契约
`nearby_hotels` / `nearby_foods` / `nearby_attractions` 非空才算拿到数据；
空则必须在回复里说明高德本次不可用。

## 与 train_ticket 的区别
本 Skill 是**进程内 HTTP 调用**（无需常驻进程，`mode: in_process`），
不需要 McpProcessManager 拉起；只有 `mode: stdio|http` 的 Skill 才涉及进程生命周期。
