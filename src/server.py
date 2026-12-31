"""
Clash 订阅服务器

监听随机端口（由 setup.sh 首次运行时生成，保存在 /root/clash-sub-port.txt），将 VLESS 链接动态转换为 Clash YAML 配置供客户端订阅。
零外部依赖，仅使用 Python 内置库。

端点:
  GET /sub?token=<token>  — 返回 Clash YAML 配置（token 由 setup.sh 生成）
  GET /version            — 返回服务器状态
"""

import sys
import os
import ipaddress
import re
import shutil
import ssl
import subprocess
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, quote

# 确保当前目录在 path 中，以便 import convert 模块
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import convert

TOKEN_FILE = "/root/clash-token.txt"
VLESS_FILE = "/root/vless-link.txt"
SUB_NAME_FILE = "/root/clash-sub-name.txt"
# 流量信息文件：由外部脚本写入，内容为完整的 subscription-userinfo 响应头值
USERINFO_FILE = "/root/clash-sub-userinfo.txt"
DEFAULT_SUB_NAME = "VPN"
# Xray 从该版本起 REALITY 支持后量子密钥交换 X25519MLKEM768
MLKEM_MIN_XRAY_VERSION = (25, 5, 16)
LISTEN_HOST = "0.0.0.0"
PORT_FILE = "/root/clash-sub-port.txt"
DEFAULT_PORT = 25500
TLS_FLAG_FILE = "/root/clash-sub-tls.txt"
CERT_FILE = "/usr/local/etc/xray/cert/fullchain.cer"
KEY_FILE = "/usr/local/etc/xray/cert/private.key"


def load_token():
    """读取 auth token"""
    try:
        with open(TOKEN_FILE, "r") as f:
            return f.read().strip()
    except FileNotFoundError:
        return None


def load_vless_text():
    """读取 VLESS 链接文本"""
    try:
        with open(VLESS_FILE, "r") as f:
            return f.read().strip()
    except FileNotFoundError:
        return None


def load_sub_name():
    """读取订阅名称，未设置时使用默认值"""
    try:
        with open(SUB_NAME_FILE, "r", encoding="utf-8") as f:
            name = f.read().strip()
            return name or DEFAULT_SUB_NAME
    except FileNotFoundError:
        return DEFAULT_SUB_NAME


def load_userinfo():
    """读取流量信息响应头值，原样返回第一个非空行；文件不存在或为空时返回 None"""
    try:
        with open(USERINFO_FILE, "r", encoding="utf-8") as f:
            for line in f:
                # 只取单行，防止换行符导致响应头注入
                line = line.strip()
                if line:
                    return line
    except (FileNotFoundError, UnicodeDecodeError):
        pass
    return None


def load_port():
    """读取监听端口，文件不存在或无效时使用默认端口"""
    try:
        with open(PORT_FILE, "r") as f:
            port = int(f.read().strip())
            if 1 <= port <= 65535:
                return port
    except (FileNotFoundError, ValueError):
        pass
    return DEFAULT_PORT


def get_xray_version():
    """获取本机 Xray 版本号元组，如 (25, 10, 15)；获取失败返回 None"""
    xray = shutil.which("xray") or "/usr/local/bin/xray"
    try:
        out = subprocess.run([xray, "version"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"Xray\s+v?(\d+)\.(\d+)\.(\d+)", out)
    return tuple(int(x) for x in m.groups()) if m else None


def xray_supports_mlkem():
    """服务端 Xray 是否支持 X25519MLKEM768（每次请求时检测，升级 Xray 后自动生效）"""
    version = get_xray_version()
    return version is not None and version >= MLKEM_MIN_XRAY_VERSION


DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)*"
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$"
)


def parse_server_addr(value):
    """校验 server 参数，支持 IPv4/IPv6 或合法域名；无效时返回 None"""
    value = value.strip()
    if not value:
        return None
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    # 排除纯数字末尾段（避免将 999.999.999.999 等非法 IPv4 误判为域名）
    if DOMAIN_RE.match(value) and not value.split(".")[-1].isdigit():
        return value
    return None


def parse_port(value):
    """校验端口参数，返回 1-65535 的整数；无效时返回 None"""
    value = value.strip()
    if not value.isdigit():
        return None
    port = int(value)
    return port if 1 <= port <= 65535 else None


class RequestHandler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, format, *args):
        sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), format % args))

    def _send_response(self, code, content, content_type="text/plain; charset=utf-8", extra_headers=None):
        if isinstance(content, str):
            content = content.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Connection", "close")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)
        token = load_token()

        if path == "/version":
            self._send_response(200, '{"status":"ok"}', "application/json")
            return

        if path == "/sub":
            req_token = params.get("token", [""])[0]

            if not token or not req_token:
                self._send_response(403, "缺少 token 参数")
                return

            if req_token != token:
                self._send_response(403, "token 无效")
                return

            reality_server = None
            raw_reality_server = params.get("reality_server", [""])[0]
            if raw_reality_server:
                reality_server = parse_server_addr(raw_reality_server)
                if not reality_server:
                    self._send_response(400, "reality_server 不是有效的 IP 或域名")
                    return

            reality_port = None
            raw_reality_port = params.get("reality_port", [""])[0]
            if raw_reality_port:
                reality_port = parse_port(raw_reality_port)
                if not reality_port:
                    self._send_response(400, "reality_port 不是有效的端口（1-65535）")
                    return

            ws_server = None
            raw_ws_server = params.get("ws_server", [""])[0]
            if raw_ws_server:
                ws_server = parse_server_addr(raw_ws_server)
                if not ws_server:
                    self._send_response(400, "ws_server 不是有效的 IP 或域名")
                    return

            ws_port = None
            raw_ws_port = params.get("ws_port", [""])[0]
            if raw_ws_port:
                ws_port = parse_port(raw_ws_port)
                if not ws_port:
                    self._send_response(400, "ws_port 不是有效的端口（1-65535）")
                    return

            vless_text = load_vless_text()
            if not vless_text:
                self._send_response(500, "VLESS 链接文件不存在，请先运行 setup.sh")
                return

            try:
                sub_name = load_sub_name()
                config = convert.build_clash_config(
                    vless_text,
                    sub_name,
                    xray_supports_mlkem(),
                    reality_server,
                    reality_port,
                    ws_server,
                    ws_port,
                )
                # Clash 客户端从 Content-Disposition 读取订阅名称（缺失时会用 URL 路径 "sub"）
                # 使用 RFC 5987 编码以支持中文
                headers = {
                    "Content-Disposition": "attachment; filename*=UTF-8''%s" % quote(sub_name, safe=""),
                }
                # 订阅流量、到期信息响应头，仅在成功返回订阅时设置
                subscription_userinfo = load_userinfo()
                if subscription_userinfo:
                    headers["subscription-userinfo"] = subscription_userinfo
                self._send_response(200, config, "text/yaml; charset=utf-8", headers)
            except Exception as e:
                sys.stderr.write("生成配置失败: %s\n" % e)
                self._send_response(500, "配置生成失败: %s" % e)
            return

        self._send_response(404, "Not Found")


def is_tls_enabled():
    """检查是否启用 HTTPS（由 setup.sh 写入标记文件，且证书与私钥均存在）"""
    try:
        with open(TLS_FLAG_FILE, "r") as f:
            if f.read().strip() != "1":
                return False
    except FileNotFoundError:
        return False
    return os.path.isfile(CERT_FILE) and os.path.isfile(KEY_FILE)


class SubHTTPServer(ThreadingHTTPServer):
    request_queue_size = 128

    def __init__(self, server_address, RequestHandlerClass, ssl_context=None):
        super().__init__(server_address, RequestHandlerClass)
        self.ssl_context = ssl_context

    def finish_request(self, request, client_address):
        if self.ssl_context is not None:
            request.settimeout(self.RequestHandlerClass.timeout)
            try:
                request = self.ssl_context.wrap_socket(request, server_side=True)
            except (ssl.SSLError, OSError):
                return
            with request:
                super().finish_request(request, client_address)
            return
        super().finish_request(request, client_address)


def main():
    port = load_port()
    ssl_context = None
    scheme = "http"
    if is_tls_enabled():
        ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_context.load_cert_chain(certfile=CERT_FILE, keyfile=KEY_FILE)
        scheme = "https"
    server = SubHTTPServer((LISTEN_HOST, port), RequestHandler, ssl_context=ssl_context)
    print("Clash 订阅服务器已启动: %s://%s:%s" % (scheme, LISTEN_HOST, port), file=sys.stderr)
    token = load_token()
    if token:
        print("订阅端点: /sub?token=%s" % token, file=sys.stderr)
    print("状态检查: /version", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
