# LP 未领取手续费每日快照 → Dune

每天定点用 RPC 静态模拟 `NonfungiblePositionManager.collect()`，把 PancakeSwap V3
仓位的未领取手续费写进 Dune 上传表。

## 环境变量

| 变量 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `DUNE_API_KEY` | 是 | — | Dune API key，需要 **Read/Write** 权限 |
| `DUNE_NAMESPACE` | | `fourmeme` | Dune 工作区名 |
| `DUNE_TABLE` | | `lp_unclaimed_fees` | 表名 |
| `WALLET` | | `0x46cDf0…44fd7` | 目标钱包 |
| `POOL` | | `0xbec6906a…b54aB` | 目标池 |
| `RUN_MODE` | | `loop` | `loop` 常驻定时 / `once` 跑一次退出 |
| `RUN_AT_HOUR` | | `0` | 每天几点跑 |
| `TZ_OFFSET` | | `8` | 时区偏移，8 = 北京时间 |
| `RUN_ON_START` | | `true` | 启动时先跑一次 |
| `RPC_URLS` | | 4 个公共节点 | 逗号分隔，按顺序尝试 |

## Dune 表

首次启动自动建表（幂等）。建完之后在 Dune 里这样查：

```sql
SELECT snapshot_date, token_id, symbol0, symbol1, unclaimed0, unclaimed1
FROM dune.fourmeme.dataset_lp_unclaimed_fees
ORDER BY snapshot_date DESC, token_id
```

**注意：Dune 上传表的 schema 建好后不可修改。** 要加字段只能先删表
（user settings → data → delete）再让脚本重建。

每天一行追加，不覆盖历史，所以能直接画未领取手续费的增长曲线。

## 部署到 Zeabur

1. 把这三个文件（`main.py` / `requirements.txt` / `Dockerfile`）推到一个 Git 仓库
2. Zeabur → 新建项目 → Deploy Service → 选 Git 仓库
3. 在服务的 **Variables** 里至少填 `DUNE_API_KEY`
4. 部署完看 Logs，应该能看到建表和第一次写入的日志

服务是常驻进程，自己算到下一个整点睡过去，不需要平台的 cron 功能。
Zeabur 的免费实例可能会休眠，如果发现漏跑就升级到不休眠的方案，
或者改用平台的 Cron Job 类型 + `RUN_MODE=once`。

## 本地测试

```bash
pip install -r requirements.txt
DUNE_API_KEY=xxx RUN_MODE=once python main.py
```
