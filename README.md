# option-trade

国内期权持仓监控看板。首版计划统一管理商品、股指以及 ETF 期权和相应对冲持仓，支持手动录入、实时估值、Greeks 与情景分析。

完整产品需求及技术决策参见 [V1 规格](docs/spec.md)。当前已有白银期权回放看板。

## 启动看板

```bash
docker compose up --build dashboard
```

打开 [本机看板](http://127.0.0.1:8000)，设置账户本金并录入上期所回放合约 `ag2701C9700`。看板订阅该期权及标的 `ag2701`，按有效买卖中间价和每手 15 千克的合约乘数计算浮动盈亏。行情来自 SimNow 7×24 回放，页面显示报价时间及已估值笔数。SQLite 数据保存在本机 `data/account.sqlite3`。

在已有 Python 3.11 的环境中可运行确定性接口测试，测试使用可控行情。

```bash
python -m pip install -r requirements-dashboard.txt httpx==0.28.1
python -m unittest discover -s tests -v
```

## 环境

- Docker，容器平台 `linux/amd64`（Apple Silicon 可通过 Docker 的 x86_64 转译运行）
- Python 3.11 / Debian Bookworm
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

使用 `--source sopt`，配合已获授权的股票期权行情前置、BrokerID 及有效合约。若前置要求账户认证，可添加 `--user` 并在交互终端输入密码。ETF 实盘前置及实时性尚待验证。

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
