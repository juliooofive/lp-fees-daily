#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
main.py — 每日快照 PancakeSwap V3 未领取手续费，写入 Dune 上传表。

运行模式（环境变量 RUN_MODE）：
  loop  (默认) 常驻进程，每天到点跑一次。适合 Zeabur 普通服务。
  once         跑一次就退出。适合平台自带的 Cron Job。

首次启动会自动建表（幂等，已存在则跳过）。注意 Dune 上传表建好后
schema 不可更改，要改字段只能删表重建。
"""

import io
import json
import os
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone

import requests
from web3 import Web3

# ============================ 配置（全部走环境变量）============================

WALLET = os.getenv("WALLET", "0x46cDf0f5e4776421E07673b02eE83a6EAB944fd7")
POOL = os.getenv("POOL", "0xbec6906a984f4695aca0f15BaFa7de5Eb45b54aB")

DUNE_API_KEY = os.getenv("DUNE_API_KEY", "")
DUNE_NAMESPACE = os.getenv("DUNE_NAMESPACE", "fourmeme")
DUNE_TABLE = os.getenv("DUNE_TABLE", "lp_unclaimed_fees")

RUN_MODE = os.getenv("RUN_MODE", "loop").lower()
RUN_AT_HOUR = int(os.getenv("RUN_AT_HOUR", "0"))       # 本地几点跑
TZ_OFFSET = int(os.getenv("TZ_OFFSET", "8"))            # 时区偏移，北京时间 = 8
RUN_ON_START = os.getenv("RUN_ON_START", "true").lower() == "true"

RPC_URLS = [u.strip() for u in os.getenv("RPC_URLS", ",".join([
    "https://bsc-rpc.publicnode.com",
    "https://binance.llamarpc.com",
    "https://bsc.drpc.org",
    "https://bsc-dataseed.bnbchain.org",
])).split(",") if u.strip()]

NFPM_ADDR = "0x46A15B0b27311cedF172AB29E4f4766fbE7F4364"
MASTERCHEF3_ADDR = "0x556B9306565093C855AEA9AE92A594704c2Cd59e"
MAX_UINT128 = (1 << 128) - 1

DUNE_BASE = "https://api.dune.com/api/v1/uploads"

TABLE_SCHEMA = [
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
]

# ============================ 工具 ============================


def log(msg):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}Z] {msg}", flush=True)


def connect_w3():
    """依次尝试节点，返回第一个能用的。"""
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


def ensure_table():
    """建表，幂等。已存在时 Dune 会返回错误或 already_existed，都当成功。"""
    payload = {
        "namespace": DUNE_NAMESPACE,
        "table_name": DUNE_TABLE,
        "description": "PancakeSwap V3 未领取手续费每日快照 (RPC collect 静态模拟)",
        "is_private": False,
        "schema": TABLE_SCHEMA,
    }
    r = requests.post(DUNE_BASE, json=payload,
                      headers=dune_headers("application/json"), timeout=60)
    if r.status_code in (200, 201):
        body = r.json()
        if body.get("already_existed"):
            log(f"表已存在: {body.get('full_name')}")
        else:
            log(f"表已创建: {body.get('full_name')}")
        return
    if "already exists" in r.text.lower() or "already_exist" in r.text.lower():
        log(f"表已存在: dune.{DUNE_NAMESPACE}.dataset_{DUNE_TABLE}")
        return
    raise RuntimeError(f"建表失败 {r.status_code}: {r.text}")


def insert_rows(rows):
    """NDJSON 追加写入。"""
    body = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
    url = f"{DUNE_BASE}/{DUNE_NAMESPACE}/{DUNE_TABLE}/insert"
    r = requests.post(url, data=body.encode("utf-8"),
                      headers=dune_headers("application/x-ndjson"), timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"写入失败 {r.status_code}: {r.text}")
    log(f"写入成功: {r.json()}")


# ============================ 快照 ============================


def take_snapshot():
    w3 = connect_w3()
    wallet = Web3.to_checksum_address(WALLET)
    pool_addr = Web3.to_checksum_address(POOL)
    nfpm = w3.eth.contract(address=Web3.to_checksum_address(NFPM_ADDR), abi=NFPM_ABI)
    mc3 = w3.eth.contract(address=Web3.to_checksum_address(MASTERCHEF3_ADDR), abi=MASTERCHEF3_ABI)

    block = w3.eth.block_number
    pool = w3.eth.contract(address=pool_addr, abi=POOL_ABI)
    t0 = Web3.to_checksum_address(pool.functions.token0().call())
    t1 = Web3.to_checksum_address(pool.functions.token1().call())
    fee = pool.functions.fee().call()
    sym0, dec0 = token_meta(w3, t0)
    sym1, dec1 = token_meta(w3, t1)
    log(f"池 {pool_addr}  {sym0}/{sym1}  fee={fee}  block={block:,}")

    # 自动发现仓位（钱包直接持有 + MasterChefV3 质押）
    ids = []
    for holder, tag in ((nfpm, "wallet"), (mc3, "masterchef")):
        try:
            n = holder.functions.balanceOf(wallet).call()
            for i in range(n):
                ids.append(holder.functions.tokenOfOwnerByIndex(wallet, i).call())
            log(f"{tag}: {n} 个仓位 NFT")
        except Exception as e:
            log(f"{tag} 枚举失败(可忽略): {e}")

    now = datetime.now(timezone.utc)
    rows = []

    for tid in sorted(set(ids)):
        try:
            p = nfpm.functions.positions(tid).call()
        except Exception as e:
            log(f"tokenId {tid} positions() 失败: {e}")
            continue
        if (Web3.to_checksum_address(p[2]), Web3.to_checksum_address(p[3]), p[4]) != (t0, t1, fee):
            continue

        liquidity, owed0, owed1 = p[7], p[10], p[11]
        try:
            owner = Web3.to_checksum_address(nfpm.functions.ownerOf(tid).call())
        except Exception:
            owner = wallet
        try:
            un0, un1 = nfpm.functions.collect({
                "tokenId": tid, "recipient": wallet,
                "amount0Max": MAX_UINT128, "amount1Max": MAX_UINT128,
            }).call({"from": owner})
        except Exception as e:
            log(f"tokenId {tid} collect 模拟失败: {e}")
            continue

        rows.append({
            "snapshot_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "snapshot_date": now.strftime("%Y-%m-%d"),
            "wallet": wallet.lower(),
            "pool": pool_addr.lower(),
            "token_id": str(tid),
            "symbol0": sym0,
            "symbol1": sym1,
            "unclaimed0": un0 / 10 ** dec0,
            "unclaimed1": un1 / 10 ** dec1,
            "tokens_owed0": owed0 / 10 ** dec0,
            "tokens_owed1": owed1 / 10 ** dec1,
            "liquidity": str(liquidity),
            "block_number": block,
        })
        log(f"tokenId {tid}: 未领 {un0 / 10 ** dec0:,.6f} {sym0} / "
            f"{un1 / 10 ** dec1:,.6f} {sym1}")

    return rows


def run_once():
    if not DUNE_API_KEY:
        raise RuntimeError("缺少环境变量 DUNE_API_KEY")
    ensure_table()
    rows = take_snapshot()
    if not rows:
        log("没有找到该池的仓位，本次不写入。")
        return
    insert_rows(rows)


# ============================ 调度 ============================


def seconds_until_next_run():
    """算到下一个 RUN_AT_HOUR 点（按 TZ_OFFSET 时区）还有多少秒。"""
    tz = timezone(timedelta(hours=TZ_OFFSET))
    now = datetime.now(tz)
    target = now.replace(hour=RUN_AT_HOUR, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds(), target


def main():
    log(f"启动 RUN_MODE={RUN_MODE} 目标钱包={WALLET} 池={POOL}")

    if RUN_MODE == "once":
        run_once()
        return

    if RUN_ON_START:
        try:
            run_once()
        except Exception:
            log("首次运行失败:\n" + traceback.format_exc())

    while True:
        secs, target = seconds_until_next_run()
        log(f"下次运行 {target.strftime('%Y-%m-%d %H:%M:%S %z')}，等待 {secs / 3600:.2f} 小时")
        time.sleep(secs)
        for attempt in range(3):
            try:
                run_once()
                break
            except Exception:
                log(f"第 {attempt + 1} 次尝试失败:\n" + traceback.format_exc())
                time.sleep(60 * (attempt + 1))
        time.sleep(60)  # 避免同一分钟内重复触发


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log("致命错误:\n" + traceback.format_exc())
        sys.exit(1)
