# 期权持仓看板技术架构

项目是一个本地单账户看板。浏览器录入本金和持仓，FastAPI 读取 SQLite、选取行情并计算看板快照，再通过 WebSocket 将账户汇总、标的
Greeks、逐笔持仓和行情状态送回页面。

## 模块总览

```mermaid
---
config:
  flowchart:
    wrappingWidth: 220
    nodeSpacing: 25
    rankSpacing: 43
---
flowchart TB
    UI["浏览器 · Vue 3<br/>index.html / app.js / dashboard.css"]:::entry
    API["FastAPI · 应用入口<br/>dashboard/app.py"]:::entry
    VIEW["看板快照<br/>dashboard_snapshot.py"]:::entry
    CAT["合约目录与选择规则<br/>catalog.py / products.py"]:::data
    DB["SQLite 访问<br/>database.py"]:::data
    STORE[("账户与持仓<br/>合约目录与手录利率")]:::data
    ROUTER["行情路由与订阅<br/>market_routing.py"]:::market
    STREAM["CTP 推送适配器<br/>market.py"]:::market
    SNAP["HTTP 快照适配器<br/>snapshots.py"]:::market
    GREEKS["IV 与 Greeks<br/>greeks.py"]:::valuation
    VALUE["持仓估值与账户汇总<br/>valuation.py"]:::valuation
    UI <-->|" HTTP / WebSocket "| API
    API -->|" 查询可选合约、解析持仓合约 "| CAT
    API -->|" 写入本金与持仓 "| DB
    API -->|" HTTP 查询与 WebSocket 推送 "| VIEW
    VIEW -->|" 读取本金与持仓 "| DB
    VIEW -->|" 批量识别标的与品种名称 "| CAT
    VIEW -->|" 持仓代码与标的 "| ROUTER
    ROUTER -->|" 交易时段 "| CAT
    ROUTER -->|" 订阅 / Tick "| STREAM
    ROUTER -->|" 查询 / 快照 "| SNAP
    ROUTER -->|" 报价配对 "| GREEKS
    VIEW -->|" 持仓、报价与年化利率 "| VALUE
    VALUE -->|" 定价输入 "| GREEKS
    CAT --> DB
    DB <--> STORE
    classDef entry fill: #e7f0ff, stroke: #3b6cb4, color: #112b4d
    classDef data fill: #fff4db, stroke: #b08029, color: #48320c
    classDef market fill: #daf5eb, stroke: #438974, color: #13372d
    classDef valuation fill: #f2eaff, stroke: #8764b9, color: #321c52
```

生产入口是 [`dashboard.app:app`](../dashboard/app.py)。[`compose.yaml`](../compose.yaml) 构建 [
`Dockerfile`](../Dockerfile) 的 `dashboard` 目标，以 `linux/amd64` 运行 Python 3.11、SQLite 3.54.1 和 Uvicorn，宿主机通过
`127.0.0.1:8000` 访问。Node 构建阶段将 Vue 3 和页面资源复制到 `dashboard/static/`，由同一个 FastAPI 应用提供 `/` 和
`/assets`。Compose 将 `./data` 挂载到 `/data`，数据库文件为 `/data/account.sqlite3`。各路报价保存在适配器的进程内缓存中。

## 从录入持仓到页面刷新

```mermaid
---
config:
  sequence:
    mirrorActors: false
---
sequenceDiagram
    actor U as 浏览器 · app.js
    participant A as FastAPI · app.py
    participant S as 看板快照 · dashboard_snapshot.py
    participant C as 合约目录 · catalog.py
    participant D as SQLite · database.py
    participant M as 行情路由 · market_routing.py
    participant V as 估值 · valuation.py
    U ->> A: 按交易所、品种查合约
    A ->> C: 查询、按需刷新目录
    C ->> D: 读取本地合约目录
    C -->> A: 返回合约条款
    A -->> U: 返回可选合约
    U ->> A: POST /api/positions
    A ->> C: 解析可录入的合约
    C -->> A: 返回校验后的合约，或报告目录状态
    A ->> D: 写入持仓，再读取所有当前合约及标的
    A ->> M: 持仓行情订阅模块重算目标订阅
    A -->> U: 201 和持仓 ID

    loop /ws 已连接时按秒推送
        A ->> S: 生成看板快照
        S ->> D: 开启读事务，读取本金、持仓及合约条款
        S ->> C: 批量识别标的 Greeks 分组
        C ->> D: 同一读事务内查找所需期货品种和品种资料
        C -->> S: 按输入顺序返回标的或空值
        S ->> D: 结束读事务
        S ->> M: 选取合约与标的行情
        M -->> S: 报价、来源、状态及可用的定价输入
        S ->> V: 提供持仓、配对报价和年化利率
        V -->> S: 逐笔估值、账户汇总及标的 Greeks
        S -->> A: 组装公开字段
        A -->> U: 推送完整 JSON
    end
```

- **应用生命周期**。`lifespan()` 初始化账户表和目录、恢复已有持仓的订阅，再启动行情适配器。退出时先等待目录刷新任务结束，再关闭行情适配器。
  `market.py` 负责在 CTP 重新登录后同步所需合约。
- **表单和写入**。`GET /api/contracts/exchanges`、`GET /api/contracts/products`、`GET /api/contracts` 为表单提供选项。
  `POST /api/contracts`、`POST /api/contracts/refresh`、`POST /api/market-metadata/sync`
  支持手动刷新。`ContractCatalog` 决定何时刷新、哪些合约可新选，以及编辑持仓时是否可沿用过期或下架的原合约。
  目录按交易所首次按需导入，距上次成功超过一周时可在后台刷新，失败时可继续使用已有目录。FastAPI 把目录结果转换为 HTTP 响应。
  `PUT /api/capital` 更新本金。编辑和删除持仓分别使用 `PUT`、`DELETE /api/positions/{position_id}`。
- **持仓行情订阅**。持仓写入、合约目录导入和标的修复在提交后触发 `position_subscriptions.py` 重算。模块串行读取已提交的持仓和合约条款并交接给行情路由。
  手动刷新和显式等待刷新的请求在交接后返回，自动周更在后台完成交接。行情适配器异步提交订阅、获取报价。
- **读取和显示**。`GET /api/dashboard` 和 `/ws` 共用 `DashboardSnapshot.build()`，由看板快照模块按持仓顺序关联行情与估值，并显式映射公开字段。
  浏览器使用 `/ws` 更新 Vue
  的看板状态，断线约一秒后重连。`app.js` 的 `usePositionForm()` 管理录入与编辑草稿，负责重置联动选项、读取合约目录和显示刷新进度。
  只有当前选择器内对应列表的最新请求可以填写选项和提示；关闭表单或切走后回到同一选项，旧响应也会失效。实时推送只更新看板快照。

## 行情从哪里来

```mermaid
---
config:
  flowchart:
    wrappingWidth: 275
---
flowchart LR
    MODE{"DASHBOARD_QUOTE_MODE"}:::entry
    LATEST["latest · 默认模式"]:::market
    REPLAY["replay · 开发回放"]:::replay
    ETFL["ETF 实时柜台<br/>南华期货 → 方正中期"]:::market
    FUTL["商品、股指<br/>新浪财经快照"]:::market
    ETFR["ETF 期权及标的<br/>OpenCTP TTS"]:::replay
    FUTR["期货及期权<br/>SimNow 7×24"]:::replay
    ETF_RULES["ETF 路由<br/>逐合约选源和补缺"]:::market
    FUT_RULES["期货与股指路由<br/>休市时整对切换"]:::market
    ROUTED["MarketRouter<br/>合约与标的报价<br/>行情状态、定价输入"]:::entry
    OPENCTP["OpenCTP 收盘快照"]:::market
    MODE --> LATEST
    MODE --> REPLAY
    LATEST --> ETFL
    LATEST --> FUTL
    REPLAY --> ETFR
    REPLAY --> FUTR
    ETFL --> ETF_RULES
    ETFR --> ETF_RULES
    FUTL --> FUT_RULES
    FUTR --> FUT_RULES
    ETF_RULES <--> ROUTED
    FUT_RULES <--> ROUTED
    ROUTED <-->|" latest 模式合并后按需读取 "| OPENCTP
    classDef entry fill: #e7f0ff, stroke: #3b6cb4, color: #112b4d
    classDef market fill: #daf5eb, stroke: #438974, color: #13372d
    classDef replay fill: #f2eaff, stroke: #8764b9, color: #321c52
```

| 模块                                                  | 外部输入及处理                                                                                                                                                                                                                                                                                                                         |
|-------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| [`market.py`](../dashboard/market.py)                 | `CtpReplay` 同时接柜台实时和开发回放。柜台用 `openctp-ctpopt`，SimNow 用 `ctp-python`，OpenCTP TTS 用 `openctp-tts`。SDK Tick 归一为 `Quote`，统一保存交易日、自然日、时刻及盘口。                                                                                                                                                     |
| [`snapshots.py`](../dashboard/snapshots.py)           | `SinaSnapshots` 默认每五秒轮询商品、股指及其衍生品。`OpenCTPSnapshots` 按缺价或收盘计算需要访问 OpenCTP `prices`，立即返回缓存，后台补齐。 批量结果通过 `initial` 标出尚未完成首次获取的代码，重试与后台刷新不重复标记。 |
| [`market_routing.py`](../dashboard/market_routing.py) | ETF、期货及股指按各自的市场规则订阅、选源和配对。`MarketRouter` 合并并去重 OpenCTP 所需代码，按输入顺序返回逐笔报价与定价输入。ETF 开市时逐合约优先取南华期货 30 秒内的有效价，其次方正中期，缺价或休市时用 OpenCTP。商品和股指盘中使用新浪报价，休市时切到 OpenCTP，期权与标的收盘价配对成功后才计算 Greeks。SimNow 回放不订阅数字代码的现货指数。 |
| [`catalog.py`](../dashboard/catalog.py)               | 从 OpenCTP `markets`、`products`、`times` 和 `instruments` 同步基础资料。合约用交易所和代码联合识别，中金所股指期权解析到实际指数代码。品种和 ETF 现货有 [`products.py`](../dashboard/products.py) 内置数据。                                                                                                                          |
| [`etf_market.py`](../dashboard/etf_market.py) | `EtfSelection` 按交易所和报价代码选取实时价，向路由交出缺价代码。补入快照后，逐笔行情与来源汇总共用同一份只读的 `EtfSelectionResult`。只列实际采用的有效来源，按优先级去重。 |

ETF 行情状态只按本次看板快照所需的 ETF 报价判断。期货缓存、其他市场的请求和 Greeks 配对失败均不影响覆盖情况。看板保持 `source`、`mode`、`status` 字段，未采用任何报价时汇总来源为空字符串，逐笔来源为空值。

| ETF 报价覆盖情况 | status | 看板显示 |
|---|---|---|
| 无需订阅 | idle | 未订阅 |
| 尚无有效报价，仍有代码等待首次获取完成 | connecting | 获取中 |
| 所需报价全部有效 | connected | 正常 |
| 仅部分有效 | partial | 部分缺价 |
| 首次获取均已结束，仍无有效报价 | no_quotes | 暂无报价 |

## 标的 Greeks 如何分组

看板快照读取账户和逐笔持仓，在同一 SQLite 读事务内调用 `ContractCatalog.greeks_underlyings()`。合约目录只使用交易所、品种、期权类型和标的代码，按输入顺序返回 `GreeksUnderlying` 或空值。读事务在获取行情前结束。

- ETF 和股指期权按交易所和标的代码识别，无需查找标的期货。
- 商品期权先按交易所和原始标的代码去重，再批量查找同交易所的非期权合约。大小写完全匹配优先，其次优先采用目录导入记录，仍有多个候选时按代码升序选择。已下架合约仍可用于识别。
- 对只有期权资料的旧目录或回放数据，先校验标的代码及月份，再用同交易所的期货品种资料或内置品种验证代码前缀。分组名称和回退所用的品种资料在同一读事务中读取一次。
- 账户估值只汇总期权。商品按交易所和品种跨月合并，无法识别的期权计入未归组笔数。分组不改变行情订阅和逐笔定价使用的标的代码。

## 估值如何汇合

1. `MarketRouter.snapshot()` 合并快照需求。`greeks.py` 对 ETF 双实时和回放检查同日与时差，对双快照检查同日。ETF 混合配对按实时侧时刻估值，快照不限年龄，结果标为估算。默认模式下商品和股指的盘中报价可用于普通估值，当前盘中本地 Greeks 留空。
2. `dashboard_snapshot.py` 将持仓和行情路由结果交给 `valuation.py`，同时提供合约目录识别的标的和手录年化利率。
   `valuation.py` 计算期限并调用 `greeks.py` 定价。原始报价只包含行情，看板快照将本地计算的 IV 与 Greeks 填入报价字段。ETF 和股指现货期权采用零分红 Black-Scholes，商品期货期权采用美式二叉树估算。
   缺少有效配对或无法反解 IV 时，当前本地 Greeks 留空。[定价输入口径](greeks-inputs.md)
3. `valuation.py` 优先用有效买卖中间价计算逐笔浮动盈亏，`latest` 在盘口不可用时可回退到最近价。总持仓杠杆率以逐笔绝对敞口之和除以估算账户权益。
   期权敞口沿用计算 Delta 时的标的价。期货及 ETF 现货使用价格乘实际单位数。
   标的 Greeks 按 ETF、指数或商品品种聚合，缺值时返回覆盖笔数。`dashboard_snapshot.py` 将这些结果连同行情来源与时间组装进快照。

## 代码入口

| 从哪里开始           | 对应代码                                                                                                                                                                                                                                                                                                                                                                             |
|----------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| 看页面和维护表单     | [`frontend/index.html`](../frontend/index.html) 为模板，[`frontend/app.js`](../frontend/app.js) 管理状态、HTTP 与 WebSocket，[`frontend/dashboard.css`](../frontend/dashboard.css) 管理样式。[`package.json`](../frontend/package.json) 与 [`package-lock.json`](../frontend/package-lock.json) 固定前端依赖。                                                                       |
| 跟踪应用组装和持久化 | [`app.py`](../dashboard/app.py) 的 `create_app()` 和 `lifespan()` 是主入口。持仓行情订阅由 [`position_subscriptions.py`](../dashboard/position_subscriptions.py) 管理。[`database.py`](../dashboard/database.py) 管理 SQLite 连接。`app.py` 初始化 `account` 和 `positions`。`catalog.py` 初始化 `contracts`、`contract_sync`、`market_metadata`。 |
| 跟踪看板快照         | [`dashboard_snapshot.py`](../dashboard/dashboard_snapshot.py) 读取本金和持仓、关联行情与估值并生成 HTTP 与 WebSocket 共用的输出。                                                                                                                                                                                                                                                    |
| 跟踪行情和计算       | [`market_routing.py`](../dashboard/market_routing.py) 的 `replace_subscriptions()` 和 `snapshot()` 连接持仓与 [`market.py`](../dashboard/market.py)、[`snapshots.py`](../dashboard/snapshots.py)。[`greeks.py`](../dashboard/greeks.py) 定价，[`valuation.py`](../dashboard/valuation.py) 输出持仓及账户指标。                                                                       |
| 检查运行环境与数据源 | [`Dockerfile`](../Dockerfile)、[`compose.yaml`](../compose.yaml)、[`requirements.txt`](../requirements.txt) 和 [`requirements-dashboard.txt`](../requirements-dashboard.txt) 定义构建、运行和依赖。[`ctp_market_data_smoke.py`](../scripts/ctp_market_data_smoke.py) 由 `market-data` 容器独立运行，直连指定 SDK 前置，订阅一个合约，输出首条 Tick 后释放 SDK。                      |
| 验证端到端行为和模型 | [`test_dashboard.py`](../tests/test_dashboard.py) 用可控行情验证 API、WebSocket、目录、持久化及估值。[`test_greeks.py`](../tests/test_greeks.py) 覆盖模型、利率设置、行情配对以及看板集成。                                                                                                                                                                                          |

架构以当前工作区代码为准。[V1 规格](spec.md) 中的当日估算盈亏和情景损益仍是需求，当前页面与 `DashboardResponse` 尚未提供这两项。
