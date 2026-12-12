# option-trade

国内期权持仓监控看板。首版计划统一管理商品、股指以及 ETF 期权和相应对冲持仓，支持手动录入、实时估值、Greeks 与情景分析。

完整产品需求及技术决策参见 [V1 规格](docs/spec.md)。

代码模块、行情路由及端到端流程参见 [技术架构图](docs/architecture.md)。

## 启动看板

```bash
docker compose up --build dashboard
```

打开 [本机看板](http://127.0.0.1:8000)，设置账户本金，然后在持仓表单先选交易所与品种。录入期权时选合约月份、认购或认沽和行权价，录入期货时选合约月份，录入
ETF 现货时选标的并按股填写数量。编辑已有持仓时，可直接修改方向、数量和开仓均价，也可点「更换合约」。

交易所、品种、交易时段和合约目录保存在本机 `data/account.sqlite3`
。前三类缺失时从 [OpenCTP 数据中心](http://openctp.cn/DataCenter.html)
补齐，之后通过「手动同步基础资料」更新。查询某交易所合约时，缺失的目录立即导入，距上次成功同步超过一周的目录在后台刷新。可点击「刷新合约」立即更新当前交易所。刷新期间和失败时继续读本地目录。过期或下架的合约退出新建持仓下拉，已有持仓仍可编辑。

看板默认在沪深股票期权交易时段优先使用南华期货，其次使用方正中期。两条线路都缺少合格报价时，该合约使用 OpenCTP
最新快照。商品期货和股指盘中使用新浪财经快照。各品种的非交易时段统一使用 OpenCTP，交易时段结束后看板会主动刷新快照。页面显示行情来源、交易日和报价时间。

看板按标的类型本地计算 Greeks。ETF 和股指现货期权用零分红 Black-Scholes，商品期货期权用美式二叉树估算。ETF
期权和标的分别选源。一边实时、一边快照时按实时侧时刻估算，快照不限制日期。请核对报价日期，尤其是标为“含估算”的杠杆率和标的 Greeks。
两边都是快照时要求同一交易日，休市优先使用成对收盘价。商品和股指 Greeks
使用收盘快照或可配对的回放数据。取不到有效输入时相应字段留空。 [本地定价口径](docs/greeks-inputs.md)

在“账户本金”卡片点击“设置本金与利率”，输入年化百分数（填 1.5 表示 1.5%，可填 0）。默认 1.5%，保存至本地账户，全部本地定价含回放统一使用该设置。

开发时可设置 `DASHBOARD_QUOTE_MODE=replay` 再启动容器。回放模式使用 SimNow 期货行情及 OpenCTP TTS ETF 行情，并在页面明确标记。

接口测试使用可控行情。直接运行测试时，使用 Python 3.11 和下方所列的 SQLite 版本。

```bash
python -m pip install -r requirements-dashboard.txt httpx2
python -m unittest discover -s tests -v
```

## 环境

- Docker，容器平台 `linux/amd64`（Apple Silicon 可通过 Docker 的 x86_64 转译运行）
- Python 3.11 / Debian Bookworm
- 看板容器的 Python `sqlite3` 使用 SQLite 3.54.1
- `ctp-python`、`openctp-tts`、`openctp-ctpopt`，分别用于期货期权、开发回放、股票期权行情接入

无需在 Mac 原生安装 CTP SDK。构建统一容器：

```bash
docker compose build
```

## 行情测试

脚本通过单合约订阅接收首条 Tick，输出 JSON 报价并释放 API。输出包含合约、交易日、行情时间、最新价、买卖一档及数量。

**SimNow 盘后回放（白银期权）**

```bash
docker compose run --rm market-data --source ctp \
  --front tcp://182.254.243.31:40011 --broker 9999 \
  --instrument ag2701C9700
```

**OpenCTP 7×24 回放（50ETF 期权）**

```bash
docker compose run --rm market-data --source tts \
  --front tcp://trading.openctp.cn:30011 --broker 9999 \
  --instrument 10011428
```

ETF 现货可将合约替换为 `510050`，认沽期权示例为 `10011437`。回放数据时间以报价中的 `ActionDay`、`UpdateTime` 为准。示例合约为 2026 年 11 月验证时的合约，过期后请使用有效合约。

**SimNow 盘中行情**

将期货行情前置改为 `tcp://182.254.243.31:30011`，须在交易时段测试。

**CTP 股票期权行情**

使用 `--source sopt`。南华期货主线为 `tcp://101.230.216.141:42313`，参数为 `--broker 8050`。方正中期备用为 `tcp://101.230.84.189:61213`，参数为 `--broker ''`。两条线路均已在 2026 年 11 月 30 日盘中用只读行情登录验证沪深 ETF 期权及标的报价。

## 目录

```text
docs/spec.md                      V1 产品规格及验收标准
scripts/ctp_market_data_smoke.py  三类行情 SDK 的连接与报价验证
requirements.txt                 已验证的行情 SDK 依赖版本
Dockerfile                       Linux 容器构建
compose.yaml                     统一容器执行入口
```

## 官方资料

- [SimNow API 下载](https://www.simnow.com.cn/static/apiDownload.action)
- [OpenCTP API](http://openctp.cn/CTPAPI.html)
- [OpenCTP 7×24 与仿真环境](http://openctp.cn/Trading.html)
- [OpenCTP GitHub](https://github.com/openctp/openctp)
