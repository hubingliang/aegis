import datetime
import os
import socket
import sys
import time
from zoneinfo import ZoneInfo

import requests
import urllib3.util.connection as urllib3_connection

# ==================== 个人配置 ====================
# BARK_KEY 请用环境变量注入（GitHub Actions Secret / 本地 export）
BARK_KEY = os.environ.get("BARK_KEY", "").strip()
SYMBOL = os.environ.get("SYMBOL", "BTC-USDT-SWAP")
# OKX 时间戳是 UTC；展示一律转成北京时间，避免 Actions(UTC) 显示成 08:00
BJ = ZoneInfo("Asia/Shanghai")
# ==================================================

def _fmt_bj(ms_ts: int | str) -> str:
    """把 OKX 毫秒时间戳格式化为北京时间 mm-dd HH:MM。"""
    return datetime.datetime.fromtimestamp(int(ms_ts) / 1000.0, tz=BJ).strftime("%m-%d %H:%M")


def _now_bj() -> datetime.datetime:
    return datetime.datetime.now(tz=BJ)


def _is_bad_ip(ip: str) -> bool:
    """过滤明显无效 / 污染解析（含 RFC1918 私网与 link-local）。"""
    if ip.startswith(("169.254.", "0.", "127.")):
        return True
    parts = ip.split(".")
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        return True
    a, b = int(parts[0]), int(parts[1])
    if a == 10:
        return True
    if a == 192 and b == 168:
        return True
    if a == 172 and 16 <= b <= 31:
        return True
    return False


def _resolve_okx_ip(hostname="www.okx.com"):
    """本机 DNS 若被污染，改用 Cloudflare DoH，并尝试多条 A 记录。"""
    try:
        ip = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)[0][4][0]
        if not _is_bad_ip(ip):
            return ip
        print(f"⚠️  本机 DNS 解析异常 ({ip})，改用 DoH")
    except OSError as e:
        print(f"⚠️  本机 DNS 失败 ({e})，改用 DoH")

    resp = requests.get(
        "https://cloudflare-dns.com/dns-query",
        params={"name": hostname, "type": "A"},
        headers={"accept": "application/dns-json"},
        timeout=10,
    )
    resp.raise_for_status()
    ips = [a["data"] for a in resp.json().get("Answer", []) if a.get("type") == 1]
    for ip in ips:
        if not _is_bad_ip(ip):
            return ip
    raise RuntimeError(f"无法解析 {hostname}，DoH 返回: {ips}")


def _patch_okx_dns(ip, host="www.okx.com"):
    """临时强制 www.okx.com 连到干净 IP；返回 restore 函数。"""
    orig = urllib3_connection.create_connection

    def patched(address, *args, **kwargs):
        dest_host, dest_port = address
        if dest_host == host:
            address = (ip, dest_port)
        return orig(address, *args, **kwargs)

    urllib3_connection.create_connection = patched
    return lambda: setattr(urllib3_connection, "create_connection", orig)


def okx_get(path, timeout=10, retries=3):
    """带超时与有限重试的 OKX GET。"""
    url = f"https://www.okx.com{path}"
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
            if data.get("code") not in ("0", 0):
                raise RuntimeError(f"OKX API code={data.get('code')} msg={data.get('msg')} path={path}")
            if "data" not in data:
                raise RuntimeError(f"OKX API 无 data: {data}")
            return data
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(0.6 * attempt)
                continue
            raise RuntimeError(f"OKX 请求失败 {path}: {last_err}") from last_err


def _fmt_metric(value, fmt: str, suffix: str = "") -> str:
    """成功取值用格式化字符串；失败用 N/A，避免伪装成真实指标。"""
    if value is None:
        return "N/A"
    return f"{value:{fmt}}{suffix}"


def _fetch_oi_trend_24h(coin: str):
    """用 1H period 对比最新与约 24 小时前的 OI，返回变化率(%) 或 None。"""
    # data: [ts, oi, vol]，按时间倒序；1H × 24 ≈ 一天
    rows = okx_get(
        f"/api/v5/rubik/stat/contracts/open-interest-volume?ccy={coin}&period=1H",
        timeout=8,
        retries=2,
    )["data"]
    if len(rows) < 25:
        raise RuntimeError(f"OI 历史不足 24h（仅 {len(rows)} 条）")
    latest = float(rows[0][1])
    prev = float(rows[24][1])
    if prev == 0:
        raise RuntimeError("OI 基期为 0")
    return ((latest - prev) / prev) * 100


def _fetch_ls_ratio(coin: str):
    """多空账户比；返回最新 ratio 或抛错。data 项为 [ts, ratio]。"""
    rows = okx_get(
        f"/api/v5/rubik/stat/contracts/long-short-account-ratio?ccy={coin}&period=1H",
        timeout=8,
        retries=2,
    )["data"]
    if not rows:
        raise RuntimeError("多空比数据为空")
    return float(rows[0][1])


def _fetch_taker_buy_ratio_4h(coin: str):
    """
    近 4 小时主动买入占比(%)。
    OKX taker-volume: [ts, sellVol, buyVol]（合约需 instType=CONTRACTS）。
    period 无 4H，用 1H 最近 4 根求和。
    """
    rows = okx_get(
        f"/api/v5/rubik/stat/taker-volume?ccy={coin}&instType=CONTRACTS&period=1H",
        timeout=8,
        retries=2,
    )["data"]
    if len(rows) < 4:
        raise RuntimeError(f"taker-volume 不足 4 根（仅 {len(rows)} 条）")
    sell = sum(float(r[1]) for r in rows[:4])
    buy = sum(float(r[2]) for r in rows[:4])
    total = buy + sell
    if total <= 0:
        raise RuntimeError("taker 成交量为 0")
    return (buy / total) * 100


def get_okx_clean_data(symbol="BTC-USDT-SWAP"):
    """抓取 OKX 核心行情、衍生品、深度多空博弈底牌及 12 根 4H K 线数据。"""
    coin = symbol.split("-")[0].upper()
    print(f"📡 [1/5] 开始获取 {symbol} 基础行情...")

    ticker_data = okx_get(f"/api/v5/market/ticker?instId={symbol}")["data"][0]
    last_price = float(ticker_data["last"])
    high_24h = float(ticker_data["high24h"])
    low_24h = float(ticker_data["low24h"])
    vol_24h = float(ticker_data["vol24h"])

    print("📡 [2/5] 获取基础衍生品指标...")
    funding = okx_get(f"/api/v5/public/funding-rate?instId={symbol}")["data"][0]
    funding_rate = float(funding["fundingRate"]) * 100
    next_funding_time = _fmt_bj(funding["fundingTime"])

    open_interest = float(
        okx_get(f"/api/v5/public/open-interest?instId={symbol}")["data"][0]["oiCcy"]
    )

    # Rubik 为可选增强指标：失败标 N/A，绝不填「看起来像真」的默认值
    print("📡 [3/5] 正在提取多空底牌数据 (Rubik 接口)...")
    oi_trend = None
    try:
        oi_trend = _fetch_oi_trend_24h(coin)
    except Exception as e:
        print(f"⚠️  [提示] 24h 持仓变化率获取失败: {e}")

    ls_ratio = None
    try:
        ls_ratio = _fetch_ls_ratio(coin)
    except Exception as e:
        print(f"⚠️  [提示] 多空人数比获取失败: {e}")

    taker_buy_ratio = None
    try:
        taker_buy_ratio = _fetch_taker_buy_ratio_4h(coin)
    except Exception as e:
        print(f"⚠️  [提示] 4H 主动买入比获取失败: {e}")

    print("📡 [4/5] 获取 12 根 4H K 线走势...")
    kline_res = okx_get(f"/api/v5/market/candles?instId={symbol}&bar=4H&limit=12")
    table_lines = ["时间(北京) 开 高 低 收 量(张)"]
    for k in kline_res["data"][::-1]:
        time_str = _fmt_bj(k[0])
        table_lines.append(
            f"{time_str} {float(k[1]):.1f} {float(k[2]):.1f} "
            f"{float(k[3]):.1f} {float(k[4]):.1f} {float(k[5]):.0f}"
        )

    kline_table_text = "\n".join(table_lines)
    print("📡 [5/5] 数据包打包完成！")

    oi_trend_s = _fmt_metric(oi_trend, "+.2f", "%")
    ls_ratio_s = _fmt_metric(ls_ratio, ".2f")
    taker_s = _fmt_metric(taker_buy_ratio, ".1f", "%")

    return f"""请结合以下 OKX 核心数据、衍生品多空底牌与 K 线进行全局诊断，并为我制定一笔【单次最大亏损 10U】的 4H 级别合约狙击计划（给出精确入场位、防守止损位和目标止盈位）。
注意：标注为 N/A 的字段表示本次未取到真实数据，请勿当作中性/默认行情解读。

💰 [行情基础]
- 24h 价格: 现价 {last_price} | 最高 {high_24h} | 最低 {low_24h}
- 24h 成交: {vol_24h:,.0f} 张

⚡ [衍生品多空底牌]
- 资金费率: {funding_rate:.4f}% (下期收取: {next_funding_time} 北京时间)
- 持仓总量 (OI): {open_interest:,.2f} {coin} (24h 变化率: {oi_trend_s})
- 多空人数比: {ls_ratio_s} (数值 > 1 多头多，数值 < 1 空头多；N/A=未取到)
- 4H 主动买入比: {taker_s} (高于 50% 表明多头占优；N/A=未取到)

📊 [4H K线 12根（最近两日走势，开盘时间=北京时间）]：
{kline_table_text}"""


# Bark 实测：单条 body 约 1300 汉字；若再写 copy 字段会翻倍体积，容易 413
BARK_CHUNK_CHARS = 1300


def _chunk_text(text, size=BARK_CHUNK_CHARS):
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]


def send_to_bark(title, content):
    """POST 推送到 Bark；超长时按序拆成多条，保证全文不截断。"""
    url = f"https://api.day.app/{BARK_KEY}"
    chunks = _chunk_text(content)
    total = len(chunks)

    for idx, chunk in enumerate(chunks, start=1):
        part_title = title if total == 1 else f"{title} ({idx}/{total})"
        payload = {
            "title": part_title,
            "body": chunk,
            "autoCopy": 1,
            "group": "BTC-Trading-Data",
            "icon": "https://cdn-icons-png.flaticon.com/512/5968/5968260.png",
            "isArchive": 1,
        }
        response = requests.post(url, json=payload, timeout=15)
        if response.status_code != 200:
            raise RuntimeError(f"Bark HTTP {response.status_code}: {response.text}")
        body = response.json()
        if body.get("code") != 200:
            raise RuntimeError(f"Bark 返回失败: {body}")
        print(f"🚀 已成功推送 Bark {idx}/{total}（点击通知已自动复制该数据段）")


def main():
    if not BARK_KEY:
        print("❌ 错误: 缺少环境变量 BARK_KEY，请先配置后再运行。")
        sys.exit(1)

    print(f"[{_now_bj().strftime('%Y-%m-%d %H:%M:%S')} 北京] 开始获取 OKX 数据...")
    restore = None
    try:
        ip = _resolve_okx_ip()
        print(f"OKX 解析成功 IP: {ip}")
        restore = _patch_okx_dns(ip)

        data_packet = get_okx_clean_data(SYMBOL)
        title = f"{SYMBOL.split('-')[0]} 4H 收线数据 ({_now_bj().strftime('%m-%d %H:%M')} 北京)"
        print(f"数据包长度: {len(data_packet)} 字符")

        send_to_bark(title, data_packet)
    except Exception as e:
        print(f"❌ 执行失败: {e}")
        sys.exit(1)
    finally:
        if restore:
            restore()


if __name__ == "__main__":
    main()
