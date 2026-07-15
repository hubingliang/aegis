import datetime
import os
import socket
import sys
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


def _resolve_okx_ip(hostname="www.okx.com"):
    """本机 DNS 若被污染（如解析到 169.254.*），改用 Cloudflare DoH。"""
    try:
        ip = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)[0][4][0]
        if not ip.startswith("169.254."):
            return ip
    except OSError:
        pass

    resp = requests.get(
        "https://cloudflare-dns.com/dns-query",
        params={"name": hostname, "type": "A"},
        headers={"accept": "application/dns-json"},
        timeout=10,
    )
    resp.raise_for_status()
    for answer in resp.json().get("Answer", []):
        if answer.get("type") == 1:
            return answer["data"]
    raise RuntimeError(f"无法解析 {hostname}")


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


def okx_get(path, timeout=15):
    url = f"https://www.okx.com{path}"
    resp = requests.get(url, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    if "data" not in data:
        raise RuntimeError(f"OKX API 异常: {data}")
    return data


def get_okx_clean_data(symbol="BTC-USDT-SWAP"):
    """抓取 OKX 核心行情、衍生品及 12 根 4H K 线数据。"""
    ticker_data = okx_get(f"/api/v5/market/ticker?instId={symbol}")["data"][0]
    last_price = float(ticker_data["last"])
    high_24h = float(ticker_data["high24h"])
    low_24h = float(ticker_data["low24h"])
    vol_24h = float(ticker_data["vol24h"])

    funding = okx_get(f"/api/v5/public/funding-rate?instId={symbol}")["data"][0]
    funding_rate = float(funding["fundingRate"]) * 100
    next_funding_time = _fmt_bj(funding["fundingTime"])

    open_interest = float(okx_get(f"/api/v5/public/open-interest?instId={symbol}")["data"][0]["oiCcy"])

    kline_res = okx_get(f"/api/v5/market/candles?instId={symbol}&bar=4H&limit=12")
    # 紧凑行：时间(北京) O/H/L/C 成交量，便于单条 Bark 装下全文
    table_lines = ["时间(北京) 开 高 低 收 量(张)"]
    for k in kline_res["data"][::-1]:
        time_str = _fmt_bj(k[0])
        table_lines.append(
            f"{time_str} {float(k[1]):.1f} {float(k[2]):.1f} "
            f"{float(k[3]):.1f} {float(k[4]):.1f} {float(k[5]):.0f}"
        )

    kline_table_text = "\n".join(table_lines)
    return f"""请结合以下 OKX 数据做全局诊断，给出今日合约防守计划：

1. 24h: 现价 {last_price} | 高/低 {high_24h}/{low_24h} | 量 {vol_24h:,.0f} 张
2. 衍生品: 资金费率 {funding_rate:.4f}% (下次 {next_funding_time} 北京时间) | OI {open_interest:,.2f} BTC
3. 4H K线 12根（开盘时间=北京时间）：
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
        print(f"已推送 Bark {idx}/{total}（点击通知可自动复制该段）")


def main():
    if not BARK_KEY:
        print("缺少环境变量 BARK_KEY，请先配置后再运行。")
        sys.exit(1)

    print(f"[{_now_bj().strftime('%Y-%m-%d %H:%M:%S')} 北京] 开始获取 OKX 数据...")
    restore = None
    try:
        ip = _resolve_okx_ip()
        print(f"OKX 连接 IP: {ip}")
        restore = _patch_okx_dns(ip)
        data_packet = get_okx_clean_data(SYMBOL)
        title = f"BTC 4H 收线数据 ({_now_bj().strftime('%m-%d %H:%M')} 北京)"
        print(f"数据包长度: {len(data_packet)} 字符")
        send_to_bark(title, data_packet)
    except Exception as e:
        print(f"执行失败: {e}")
        sys.exit(1)
    finally:
        if restore:
            restore()


if __name__ == "__main__":
    main()
