#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
main.py — 每日快照 → Dune 上传表

两个任务，每天同一时间各跑一次，互不影响（一个挂了另一个照常）：

  1. lp_unclaimed_fees  PancakeSwap V3 仓位未领取手续费
                        (静态模拟 NonfungiblePositionManager.collect())
  2. dev_fee_snapshot   FeeRouter 上按 (quoteAsset, presetId) 累积的 dev fee
                        + 收款地址的 quote 代币余额

运行模式（环境变量 RUN_MODE）：
  loop  (默认) 常驻进程，每天到点跑一次。适合 Zeabur 普通服务。
  once         跑一次就退出。适合平台自带的 Cron Job。

首次启动自动建表（幂等）。Dune 上传表 schema 建好后不可修改，
要改字段只能先删表再让脚本重建。
"""

import json
import os
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

import requests
from web3 import Web3

# ============================ 通用配置 ============================

DUNE_API_KEY = os.getenv("DUNE_API_KEY", "")
DUNE_NAMESPACE = os.getenv("DUNE_NAMESPACE", "fourmeme")

RUN_MODE = os.getenv("RUN_MODE", "loop").lower()
RUN_AT_HOUR = int(os.getenv("RUN_AT_HOUR", "0"))
TZ_OFFSET = int(os.getenv("TZ_OFFSET", "8"))
RUN_ON_START = os.getenv("RUN_ON_START", "true").lower() == "true"

RPC_URLS = [u.strip() for u in os.getenv("RPC_URLS", ",".join([
    "https://bsc-rpc.publicnode.com",
    "https://binance.llamarpc.com",
    "https://bsc.drpc.org",
    "https://bsc-dataseed.bnbchain.org",
])).split(",") if u.strip()]

DUNE_BASE = "https://api.dune.com/api/v1/uploads"

# ---------------------- 任务 1: LP 未领手续费 ----------------------

LP_TABLE = os.getenv("DUNE_TABLE", "lp_unclaimed_fees")
POOL = os.getenv("POOL", "0xbec6906a984f4695aca0f15BaFa7de5Eb45b54aB")

# 仓位来源，二选一：
#   TOKEN_IDS 非空 -> 直接盯这些 tokenId，跟谁持有无关（推荐，NFT 转移不受影响）
#   TOKEN_IDS 留空 -> 退回按 WALLET 枚举它当前持有的仓位
TOKEN_IDS = [int(x.strip()) for x in os.getenv(
    "TOKEN_IDS", "7368018,7411791").split(",") if x.strip()]
WALLET = os.getenv("WALLET", "0x46cDf0f5e4776421E07673b02eE83a6EAB944fd7")

NFPM_ADDR = "0x46A15B0b27311cedF172AB29E4f4766fbE7F4364"
MASTERCHEF3_ADDR = "0x556B9306565093C855AEA9AE92A594704c2Cd59e"
MAX_UINT128 = (1 << 128) - 1

LP_SCHEMA = [
    {"name": "snapshot_at", "type": "timestamp", "nullable": False},
    {"name": "snapshot_date", "type": "varchar", "nullable": False},
    {"name": "wallet", "type": "varchar", "nullable": False},
    {"name": "pool", "type": "varchar", "nullable": False},
    {"name": "token_id", "type": "varchar", "nullable": False},
    {"name": "symbol0", "type": "varchar", "nullable": True},
    {"name": "symbol1", "type": "varchar", "nullable": True},
    {"name": "unclaimed0", "type": "double", "nullable": True},
    {"name": "unclaimed1", "type": "double", "nullable": True},
    {"name": "tokens_owed0", "type": "double", "nullable": True},
    {"name": "tokens_owed1", "type": "double", "nullable": True},
    {"name": "liquidity", "type": "varchar", "nullable": True},
    {"name": "block_number", "type": "bigint", "nullable": True},
]

# ---------------------- 任务 2: FeeRouter dev fee ----------------------

DEVFEE_TABLE = os.getenv("DEVFEE_TABLE", "dev_fee_snapshot")
FEE_ROUTER = os.getenv("FEE_ROUTER", "0x7383B244B416Db16Aa9dd0AB7C296Aa60255B9A2")
QUOTE_ASSET = os.getenv("QUOTE_ASSET", "0x7C8D5502b544dDAf8852Fc46D1174E34876D545C")
BALANCE_ACCOUNT = os.getenv("BALANCE_ACCOUNT", "0x7cF6b1C47B4a199A4Af6da22726C2C8bfA64a3f1")
PRESET_IDS = [int(x.strip()) for x in os.getenv(
    "PRESET_IDS", "1778027615733,1778027615722").split(",") if x.strip()]

DEVFEE_SCHEMA = [
    {"name": "snapshot_at", "type": "timestamp", "nullable": False},
    {"name": "snapshot_date", "type": "varchar", "nullable": False},
    {"name": "fee_router", "type": "varchar", "nullable": False},
    {"name": "quote_asset", "type": "varchar", "nullable": False},
    {"name": "quote_symbol", "type": "varchar", "nullable": True},
    {"name": "preset_id", "type": "varchar", "nullable": False},
    {"name": "dev_fee", "type": "double", "nullable": True},
    {"name": "dev_fee_raw", "type": "varchar", "nullable": True},
    {"name": "balance_account", "type": "varchar", "nullable": True},
    {"name": "account_balance", "type": "double", "nullable": True},
    {"name": "block_number", "type": "bigint", "nullable": True},
]

# ============================ ABI ============================

NFPM_ABI = [
    {"inputs": [{"name": "owner", "type": "address"}], "name": "balanceOf",
     "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "owner", "type": "address"}, {"name": "index", "type": "uint256"}],
     "name": "tokenOfOwnerByIndex", "outputs": [{"name": "", "type": "uint256"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "tokenId", "type": "uint256"}], "name": "ownerOf",
     "outputs": [{"name": "", "type": "address"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "tokenId", "type": "uint256"}], "name": "positions", "outputs": [
        {"name": "nonce", "type": "uint96"}, {"name": "operator", "type": "address"},
        {"name": "token0", "type": "address"}, {"name": "token1", "type": "address"},
        {"name": "fee", "type": "uint24"}, {"name": "tickLower", "type": "int24"},
        {"name": "tickUpper", "type": "int24"}, {"name": "liquidity", "type": "uint128"},
        {"name": "feeGrowthInside0LastX128", "type": "uint256"},
        {"name": "feeGrowthInside1LastX128", "type": "uint256"},
        {"name": "tokensOwed0", "type": "uint128"}, {"name": "tokensOwed1", "type": "uint128"},
    ], "stateMutability": "view", "type": "function"},
    {"inputs": [{"components": [
        {"name": "tokenId", "type": "uint256"}, {"name": "recipient", "type": "address"},
        {"name": "amount0Max", "type": "uint128"}, {"name": "amount1Max", "type": "uint128"},
    ], "name": "params", "type": "tuple"}], "name": "collect", "outputs": [
        {"name": "amount0", "type": "uint256"}, {"name": "amount1", "type": "uint256"},
    ], "stateMutability": "payable", "type": "function"},
]

MASTERCHEF3_ABI = [
    {"inputs": [{"name": "owner", "type": "address"}], "name": "balanceOf",
     "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "owner", "type": "address"}, {"name": "index", "type": "uint256"}],
     "name": "tokenOfOwnerByIndex", "outputs": [{"name": "", "type": "uint256"}],
     "stateMutability": "view", "type": "function"},
]

POOL_ABI = [
    {"inputs": [], "name": "token0", "outputs": [{"name": "", "type": "address"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "token1", "outputs": [{"name": "", "type": "address"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "fee", "outputs": [{"name": "", "type": "uint24"}],
     "stateMutability": "view", "type": "function"},
]

ERC20_ABI = [
    {"inputs": [], "name": "symbol", "outputs": [{"name": "", "type": "string"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "decimals", "outputs": [{"name": "", "type": "uint8"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "account", "type": "address"}], "name": "balanceOf",
     "outputs": [{"name": "", "type": "uint256"}],
     "stateMutability": "view", "type": "function"},
]

FEE_ROUTER_ABI = [{
    "inputs": [{"name": "quoteAsset", "type": "address"},
               {"name": "presetId", "type": "uint256"}],
    "name": "devFeeByQuoteAndPreset",
    "outputs": [{"name": "", "type": "uint256"}],
    "stateMutability": "view", "type": "function",
}]

# ============================ 工具 ============================


def log(msg):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}Z] {msg}", flush=True)


def connect_w3():
    last = None
    for url in RPC_URLS:
        try:
            w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 30}))
            if w3.is_connected():
                w3.eth.block_number
                log(f"RPC 已连接: {url}")
                return w3
        except Exception as e:
            last = e
            log(f"RPC 不可用 {url}: {e}")
    raise RuntimeError(f"所有 RPC 都连不上，最后错误: {last}")


def token_meta(w3, addr):
    c = w3.eth.contract(address=addr, abi=ERC20_ABI)
    try:
        sym = c.functions.symbol().call()
    except Exception:
        sym = addr[:10]
    try:
        dec = c.functions.decimals().call()
    except Exception:
        dec = 18
    return sym, dec


# ============================ Dune ============================


def dune_headers(content_type=None):
    h = {"X-DUNE-API-KEY": DUNE_API_KEY}
    if content_type:
        h["Content-Type"] = content_type
    return h


def ensure_table(table_name, schema, description):
    payload = {
        "namespace": DUNE_NAMESPACE,
        "table_name": table_name,
        "description": description,
        "is_private": False,
        "schema": schema,
    }
    r = requests.post(DUNE_BASE, json=payload,
                      headers=dune_headers("application/json"), timeout=60)
    if r.status_code in (200, 201):
        body = r.json()
        state = "已存在" if body.get("already_existed") else "已创建"
        log(f"表{state}: {body.get('full_name')}")
        return
    if "already exist" in r.text.lower():
        log(f"表已存在: dune.{DUNE_NAMESPACE}.{table_name}")
        return
    raise RuntimeError(f"建表失败 {table_name} {r.status_code}: {r.text}")


def insert_rows(table_name, rows):
    body = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
    url = f"{DUNE_BASE}/{DUNE_NAMESPACE}/{table_name}/insert"
    r = requests.post(url, data=body.encode("utf-8"),
                      headers=dune_headers("application/x-ndjson"), timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"写入失败 {table_name} {r.status_code}: {r.text}")
    log(f"写入 {table_name} 成功: {r.json()}")


# ============================ 任务 1: LP 未领手续费 ============================


def snapshot_lp_fees(w3, now):
    pool_addr = Web3.to_checksum_address(POOL)
    nfpm = w3.eth.contract(address=Web3.to_checksum_address(NFPM_ADDR), abi=NFPM_ABI)
    mc3 = w3.eth.contract(address=Web3.to_checksum_address(MASTERCHEF3_ADDR),
                          abi=MASTERCHEF3_ABI)

    block = w3.eth.block_number
    pool = w3.eth.contract(address=pool_addr, abi=POOL_ABI)
    t0 = Web3.to_checksum_address(pool.functions.token0().call())
    t1 = Web3.to_checksum_address(pool.functions.token1().call())
    fee = pool.functions.fee().call()
    sym0, dec0 = token_meta(w3, t0)
    sym1, dec1 = token_meta(w3, t1)
    log(f"[LP] 池 {pool_addr}  {sym0}/{sym1}  fee={fee}  block={block:,}")

    if TOKEN_IDS:
        ids = list(TOKEN_IDS)
        log(f"[LP] 使用指定仓位: {ids}")
    else:
        wallet = Web3.to_checksum_address(WALLET)
        ids = []
        for holder, tag in ((nfpm, "wallet"), (mc3, "masterchef")):
            try:
                n = holder.functions.balanceOf(wallet).call()
                for i in range(n):
                    ids.append(holder.functions.tokenOfOwnerByIndex(wallet, i).call())
                log(f"[LP] {tag}: {n} 个仓位 NFT")
            except Exception as e:
                log(f"[LP] {tag} 枚举失败(可忽略): {e}")

    rows = []
    for tid in sorted(set(ids)):
        try:
            p = nfpm.functions.positions(tid).call()
        except Exception as e:
            log(f"[LP] tokenId {tid} positions() 失败: {e}")
            continue
        if (Web3.to_checksum_address(p[2]), Web3.to_checksum_address(p[3]), p[4]) != (t0, t1, fee):
            log(f"[LP] tokenId {tid} 不属于目标池，跳过")
            continue

        liquidity, owed0, owed1 = p[7], p[10], p[11]
        try:
            owner = Web3.to_checksum_address(nfpm.functions.ownerOf(tid).call())
        except Exception as e:
            log(f"[LP] tokenId {tid} ownerOf 失败: {e}")
            continue
        try:
            un0, un1 = nfpm.functions.collect({
                "tokenId": tid, "recipient": owner,
                "amount0Max": MAX_UINT128, "amount1Max": MAX_UINT128,
            }).call({"from": owner})
        except Exception as e:
            log(f"[LP] tokenId {tid} collect 模拟失败: {e}")
            continue

        rows.append({
            "snapshot_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "snapshot_date": now.strftime("%Y-%m-%d"),
            "wallet": owner.lower(),          # 快照时刻的实际持有者
            "pool": pool_addr.lower(),
            "token_id": str(tid),
            "symbol0": sym0, "symbol1": sym1,
            "unclaimed0": un0 / 10 ** dec0,
            "unclaimed1": un1 / 10 ** dec1,
            "tokens_owed0": owed0 / 10 ** dec0,
            "tokens_owed1": owed1 / 10 ** dec1,
            "liquidity": str(liquidity),
            "block_number": block,
        })
        log(f"[LP] tokenId {tid}: 未领 {un0 / 10 ** dec0:,.6f} {sym0} / "
            f"{un1 / 10 ** dec1:,.6f} {sym1}")

    return rows


# ============================ 任务 2: FeeRouter dev fee ============================


def snapshot_dev_fee(w3, now):
    quote = Web3.to_checksum_address(QUOTE_ASSET)
    router = w3.eth.contract(address=Web3.to_checksum_address(FEE_ROUTER),
                             abi=FEE_ROUTER_ABI)
    token = w3.eth.contract(address=quote, abi=ERC20_ABI)

    block = w3.eth.block_number
    sym, dec = token_meta(w3, quote)

    try:
        bal = token.functions.balanceOf(
            Web3.to_checksum_address(BALANCE_ACCOUNT)).call()
        bal_fmt = bal / 10 ** dec
    except Exception as e:
        log(f"[DevFee] 余额查询失败: {e}")
        bal_fmt = None

    log(f"[DevFee] router {FEE_ROUTER}  quote={sym}  block={block:,}")

    rows = []
    for pid in PRESET_IDS:
        try:
            amt = router.functions.devFeeByQuoteAndPreset(quote, pid).call()
        except Exception as e:
            log(f"[DevFee] presetId {pid} 查询失败: {e}")
            continue
        rows.append({
            "snapshot_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "snapshot_date": now.strftime("%Y-%m-%d"),
            "fee_router": FEE_ROUTER.lower(),
            "quote_asset": quote.lower(),
            "quote_symbol": sym,
            "preset_id": str(pid),
            "dev_fee": amt / 10 ** dec,
            "dev_fee_raw": str(amt),
            "balance_account": BALANCE_ACCOUNT.lower(),
            "account_balance": bal_fmt,
            "block_number": block,
        })
        log(f"[DevFee] preset {pid}: {amt / 10 ** dec:,.6f} {sym}")

    if bal_fmt is not None:
        log(f"[DevFee] 收款地址余额: {bal_fmt:,.6f} {sym}")

    return rows


# ============================ 调度 ============================


TASKS = [
    ("LP 未领手续费", LP_TABLE, LP_SCHEMA,
     "PancakeSwap V3 未领取手续费每日快照 (collect 静态模拟)", snapshot_lp_fees),
    ("FeeRouter dev fee", DEVFEE_TABLE, DEVFEE_SCHEMA,
     "FeeRouter devFeeByQuoteAndPreset 累积值 + 收款地址余额每日快照", snapshot_dev_fee),
]


def run_once():
    if not DUNE_API_KEY:
        raise RuntimeError("缺少环境变量 DUNE_API_KEY")

    w3 = connect_w3()
    now = datetime.now(timezone.utc)
    failed = []

    for name, table, schema, desc, fn in TASKS:
        try:
            ensure_table(table, schema, desc)
            rows = fn(w3, now)
            if rows:
                insert_rows(table, rows)
            else:
                log(f"[{name}] 没有数据，跳过写入")
        except Exception:
            failed.append(name)
            log(f"[{name}] 失败:\n" + traceback.format_exc())

    if failed:
        raise RuntimeError(f"以下任务失败: {', '.join(failed)}")


def seconds_until_next_run():
    tz = timezone(timedelta(hours=TZ_OFFSET))
    now = datetime.now(tz)
    target = now.replace(hour=RUN_AT_HOUR, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds(), target


def main():
    log(f"启动 RUN_MODE={RUN_MODE}  任务数={len(TASKS)}")

    if RUN_MODE == "once":
        run_once()
        return

    if RUN_ON_START:
        try:
            run_once()
        except Exception:
            log("首次运行有任务失败:\n" + traceback.format_exc())

    while True:
        secs, target = seconds_until_next_run()
        log(f"下次运行 {target.strftime('%Y-%m-%d %H:%M:%S %z')}，等待 {secs / 3600:.2f} 小时")
        time.sleep(secs)
        for attempt in range(3):
            try:
                run_once()
                break
            except Exception:
                log(f"第 {attempt + 1} 次尝试有任务失败:\n" + traceback.format_exc())
                time.sleep(60 * (attempt + 1))
        time.sleep(60)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("致命错误:\n" + traceback.format_exc())
        sys.exit(1)
