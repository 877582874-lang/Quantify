# CHANGELOG

## 2026-12-02 — 模拟盘策略首笔成交（Muse）
16:44–16:46 出现合格三连阳（60,186.0→60,188.8→60,213.9），
策略 16:47:18 按规则反向做空，16 张成交均价 60,207.67，
下单链路实测打通（报告 006 中“尚未触发”的状态就此更新）。
另：保证金模式已按 Cl 指令由逐仓改为全仓（3a20fa2）。

## 2026-12-02 — QUANT-V2-DEMO-STRATEGY-20261202-006 模拟盘测试策略上线（Muse）
按 Cl 指令在 OKX 模拟盘（Demo 专项例外授权内）上线测试策略
quant-strategy（demo_strategy.py）：连续三根 1m 单边（三阳
逐高/三阴逐低，数据源自家库 OKX 永续 1m）→ 反向进场；100 倍
逐仓、每笔保证金 ≤100 USDT（张数向下取整）；浮盈 ROE ≥ +20%
止盈、≤ −50% 止损，每 5 秒轮询交易所持仓，平仓以 OKX 持仓
历史 realizedPnl 记账。面板新增策略区（持仓/浮盈亏/已实现/
最近平仓表），每分钟同步；网页密码按 Cl 指令未更改。
上线时模拟盘可用 55,747.04 USDT，账户空仓，服务运行无错误；
费用拖累与跳空越止损风险已在报告 006 中写明。

## 2026-11-29 — QUANT-V2-DASHBOARD-INTERACTIVE-20261129-005 走势图交互化（Muse）
按 Cl 追加要求：静态 SVG 换为 TradingView Lightweight Charts
v4.2.0（本地托管 /assets/，不用外部 CDN）——十字线 + 信息浮窗
（时间/开高低收/涨跌幅/EMA20/EMA60/量，浮窗自动避让不溢出）；
时段四档 1分/30分/4小时/1天（30分由 1m 聚合、1天由 4h 按北京
时间聚合，聚合经 SQL 独立对账一致）；滚轮/双指缩放 + 拖动平移，
时段与缩放范围跨 30 秒刷新保留。浏览器实测未完成（云端测试
浏览器无法到达 DuckDNS 站点，站点本身 curl 实测正常），已如实
记录于报告 005，未冒充通过。

## 2026-11-29 — QUANT-V2-DASHBOARD-20261129-004 数据面板重建（Muse）
TWAP 页面删除后，按 Cl 确认重建只读面板：新增 dashboard_gen.py
（每分钟只读查库/归档/服务状态，渲染静态页；归档行数按
(路径,大小) 缓存）+ quant-dashboard.service/.timer。
magacquant 站点恢复 basic_auth（用户 cl，密码重新生成、仅聊天
交付）。页面：大状态徽标、五线状态表（含今日量）、BTC 现货
1m 近 12h 图（价格/EMA20/EMA60/量柱，SVG）、页脚磁盘/内存。
公网实测 401/200 通过，页面数字与库/归档独立计数对账一致。
四条数据线代码与服务零改动。报告:
quant-v2/reports/2026-11-29/quant-v2-dashboard-20261129-004-report.txt

## 2026-11-28 — TWAP 服务与网页端下线（Muse）
按 Cl 指令删除：quant-twap 服务、twap_service.py、magacquant
站点与页面全部移除（实测与 Chainlink 页面的同刻差约 +51 美元，
主因是其网页延迟数据的相位差 + 永续基差已修正；Cl 判定事件
合约按结算价定胜负，该误差不可接受，且不占用量化系统资源）。
代码保留在本仓库历史（f86d799 / 3df653f）作存档，服务器上
已不存在。量化五服务未受影响。

## 2026-11-28 — QUANT-V2-TWAP-20261128-003（Muse）
自算 BTC/USD TWAP-60s（quant-twap 服务）：四源逐笔成交事件驱动
精确积分 + 中位数合成，1 秒发布；Chainlink 官方流为凭证制付费
产品（Feed ID 打码），本服务为同口径最近似，源间价差随值发布
（上线实测 ≈4.7 bps）。网页端 magacquant.duckdns.org 恢复
（全清时删除）：TWAP 现值页 + 分源表 + 2 小时走势，basic_auth
重新生成密码（仅聊天交付，未落盘）。报告：
quant-v2/reports/2026-11-28/quant-v2-twap-20261128-003-report.txt

## 2026-11-28 — QUANT-V2-CLEAN-AGG-20261128-002（Muse）
数据管道加固：清洗层（逐笔时间戳护栏/值域隔离/对侧比价 suspect、
快照倒挂跳过+连续强制重建/中间价脱节标记、K 线周期对齐+未来戳
隔离；上线即抓到 Binance 永续 2 笔 0 价成交并隔离）；回补端点
实测修正（OKX trades-history 出口 404 → /market/trades 500 条页
+GAP_UNFILLED；Binance 现货 fromId → historicalTrades 免 key，
上限提至 10 万笔）；双时钟（逐笔 recv_ms、K 线 available_ms）；
聚合层 quant-aggregator（1s/1m/5m 时间条、10 BTC Volume Bar、
100 万 USDT Dollar Bar、1m 盘口特征，derived.db）；对齐层
aligned_1m/5m（资金费率+盘口 as-of ≤ 收盘时刻，防未来信息）；
磁盘管家 quant-janitor（每日监控+投影报警，只监控不删除，
保留天数待 Cl 定）。服务器巡检：负载 0.06、内存可用 2.7G、
磁盘可用 23.93G、五服务全 active。
报告：quant-v2/reports/2026-11-28/quant-v2-cleaning-aggregation-20261128-002-report.txt

## 2026-11-28 — QUANT-V2-STREAMS-20261128-001（Muse）
新系统数据层补齐：新增 quant-trades（4 路 WS 逐笔成交 + REST 断线回补 +
归档尾锚定重启恢复）与 quant-books（4 路本地订单簿：Binance 序号/pu 链
校验、OKX seqId 链校验——其实测 checksum 恒为 0；5 秒前 100 档快照）。
归档为按天/小时 JSONL，当前小时明文、整点轮转 gzip 并校验；两服务内置
8 GiB 磁盘地板停采守卫。实测 1 小时：逐笔 340,612 笔（≈800 万/日）、
快照 ≈69,000 张/日、合计 ≈178 MB/日、地板余量可撑 ≈90 天、订单簿
0 重建、K 线采集无回归。上线调试期归档写入缺陷（gzip 追加坏缝）已
重构修复，调试期逐笔归档损失如实记录于报告第五节。
报告：quant-v2/reports/2026-11-28/quant-v2-streams-20261128-001-report.txt

## 2026-11-28 — 仓库清空重建（Muse）
按 Cl 指示清空旧量化系统全部内容（服务器 + 本仓库），为新系统保留
仓库与各 AI 访问权限。旧条目随旧历史一并移除。
