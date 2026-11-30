# option-trade

国内期权持仓监控看板。首版计划统一管理商品、股指以及 ETF 期权和相应对冲持仓，支持手动录入、实时估值、Greeks 与情景分析。

完整产品需求及技术决策参见 [V1 规格](docs/spec.md)。

## 启动看板

```bash
docker compose up --build dashboard
```

打开 [本机看板](http://127.0.0.1:8000)，设置账户本金，然后在持仓表单先选交易所与品种，再选合约月份与合约。交易所和品种清单内置在看板中，ETF 期权按标的 ETF 代码单独列出。选中合约后会显示最后交易日。

合约目录保存在本机 `data/account.sqlite3`。启动时，缺少目录的交易所从 [OpenCTP 数据中心](https://github.com/openctp/openctp#数据中心) 导入，下次启动会重试本次未导入的交易所。合约下拉和持仓保存均读取本地目录，OpenCTP 暂不可用时仍可选择已导入的合约和编辑已有持仓。

看板默认在沪深股票期权交易时段使用南华期货推送的 ETF 期权及标的行情。南华断线或合约缺少 30 秒内的报价时，使用方正中期对应合约的报价。休市或两条线路均无近期报价时，使用新浪财经快照。商品、股指也使用新浪财经快照，每 5 秒轮询。页面显示行情来源和报价时间。盘口不完整时用最新成交价估值。

开发时可设置 `DASHBOARD_QUOTE_MODE=replay` 再启动容器。回放模式使用 SimNow 期货行情及 OpenCTP TTS ETF 行情，并在页面明确标记。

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
