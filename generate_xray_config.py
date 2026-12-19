#!/usr/bin/env python3
"""
从 VLESS 链接生成 Xray 配置文件
"""

import urllib.parse
import json
import os
import re
import sys
from typing import NoReturn

def _fail(msg: str) -> NoReturn:
    print(f"❌ {msg}", file=sys.stderr)
    sys.exit(1)

def parse_vless(vless_url):
    """解析 VLESS 链接"""
    if not vless_url or not vless_url.startswith('vless://'):
        _fail("无效的 VLESS 链接（必须以 vless:// 开头）")

    body = vless_url[len('vless://'):]

    # 提取节点名称
    name = "VLESS-Node"
    if '#' in body:
        body, frag = body.split('#', 1)
        name = urllib.parse.unquote(frag) or "VLESS-Node"

    # 分离 UUID 和地址
    if '@' not in body:
        _fail("缺少 @ 分隔符")
    uuid, rest = body.split('@', 1)

    # 分离地址端口和参数
    if '?' in rest:
        address_port, query = rest.split('?', 1)
        params = dict(urllib.parse.parse_qsl(query))
    else:
        address_port = rest
        params = {}

    address_port = address_port.rstrip('/')     # 有些面板导出的链接写成 host:443/?...

    # 分离地址和端口：IPv6 必须带方括号，[2001:db8::1]:443
    if address_port.startswith('['):
        m = re.match(r'^\[([^\]]+)\](?::(\d+))?$', address_port)
        if not m:
            _fail(f"IPv6 地址格式不对: {address_port!r}")
        address = m.group(1)
        port = int(m.group(2) or 443)
    elif address_port.count(':') == 1:
        address, port_s = address_port.split(':', 1)
        address = address.strip('[]')
        port = 443
        if port_s:
            if not port_s.isdigit():
                _fail(f"端口不是数字: {port_s!r}")
            port = int(port_s)
    else:
        # 无端口，或裸 IPv6（没方括号，无法区分端口，按默认 443）
        address = address_port
        port = 443

    if not address:
        _fail("地址为空")
    if not uuid:
        _fail("UUID 为空")

    return {
        "name": name,
        "uuid": uuid,
        "address": address,
        "port": port,
        "encryption": params.get('encryption') or 'none',
        "security": params.get('security') or 'none',
        "network": params.get('type') or 'tcp',
        "ws_path": params.get('path') or '/',
        "ws_host": params.get('host') or params.get('sni') or address,
        "sni": params.get('sni') or params.get('host') or address,
        "fingerprint": params.get('fp') or 'chrome',
        "flow": params.get('flow') or '',
        "pbk": params.get('pbk') or '',
        "sid": params.get('sid') or '',
        "spx": params.get('spx') or '/',
        "alpn": [a for a in (params.get('alpn') or '').split(',') if a],
        "grpc_service": params.get('serviceName') or params.get('path') or '',
        "allow_insecure": params.get('allowInsecure') in ('1', 'true', 'True'),
        "mode": params.get('mode') or '',
        "raw": vless_url
    }

def generate_xray_config(vless_url):
    """生成 Xray 配置"""
    node = parse_vless(vless_url)

    config = {
        "log": {
            "loglevel": "warning"
        },
        "inbounds": [
            {
                "port": 10808,
                "protocol": "socks",
                "settings": {
                    "auth": "noauth",
                    "udp": True
                },
                "streamSettings": {
                    "network": "tcp"
                }
            }
        ],
        "outbounds": [
            {
                "protocol": "vless",
                "settings": {
                    "vnext": [
                        {
                            "address": node["address"],
                            "port": node["port"],
                            "users": [
                                {
                                    "id": node["uuid"],
                                    "encryption": node["encryption"]
                                }
                            ]
                        }
                    ]
                },
                "streamSettings": {
                    "network": node["network"],
                    "security": node["security"]
                }
            }
        ]
    }

    out_stream = config["outbounds"][0]["streamSettings"]

    # 添加 flow
    if node["flow"]:
        config["outbounds"][0]["settings"]["vnext"][0]["users"][0]["flow"] = node["flow"]

    # WebSocket 配置
    if node["network"] == "ws":
        # host 两处都给：旧版 Xray 读 headers.Host，新版（26.x）迁到顶层 host，
        # 只给 headers 会被警告 deprecated
        out_stream["wsSettings"] = {
            "path": node["ws_path"],
            "host": node["ws_host"],
            "headers": {
                "Host": node["ws_host"]
            }
        }
    elif node["network"] == "grpc":
        # 原来用 path 当 serviceName，但 VLESS 链接里服务名在 serviceName 参数，
        # path 一般是空的 —— 结果生成 serviceName=""，grpc 节点必然连不上
        out_stream["grpcSettings"] = {
            "serviceName": node["grpc_service"].lstrip("/"),
        }
        if node["mode"]:
            out_stream["grpcSettings"]["multiMode"] = node["mode"] == "multi"

    # TLS 配置
    if node["security"] == "tls":
        tls = {
            "serverName": node["sni"],
            "fingerprint": node["fingerprint"],
            "allowInsecure": node["allow_insecure"]
        }
        if node["alpn"]:
            tls["alpn"] = node["alpn"]
        out_stream["tlsSettings"] = tls
    elif node["security"] == "reality":
        out_stream["realitySettings"] = {
            "serverName": node["sni"],
            "fingerprint": node["fingerprint"],
            "publicKey": node["pbk"],
            "shortId": node["sid"],
            "spiderX": node["spx"],
        }

    return config

def main():
    vless_url = os.environ.get('VLESS_NODE', '')

    if not vless_url:
        print("❌ 错误: 未设置 VLESS_NODE 环境变量", file=sys.stderr)
        sys.exit(1)

    try:
        config = generate_xray_config(vless_url)
        print(json.dumps(config, indent=2))
    except Exception as e:
        print(f"❌ 生成配置失败: {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()
