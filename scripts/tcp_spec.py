"""Export a redacted protocol outline. Never execute remote code or open quote sockets."""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import tempfile
from pathlib import Path

from stocktopic.config import Settings
from stocktopic.db import Database
from stocktopic.providers.board import FIELDS
from stocktopic.providers.ccw import CCWError, Client

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = set(FIELDS) | set("""
code name stock_code source_code timestamp server_time date time updated_at total count rows
data items page page_size page_count offset limit order sort asc desc total_count list
net_inflow_speed current_hands one_month_change_percent one_year_change_percent rising_days
month_change_percent year_change_percent utf-8 utf8 gbk gb18030 ascii latin1 big little
ignore replace strict zlib gzip deflate connection protocol type timeout tcp ssl host port
market id fields columns last_close close change volume amount price high low prev_close
""".split())
STRUCT = re.compile(r"[<>!=@][0-9xcbB?hHiIlLqQnNefdspP ]{1,48}")


def field_name(key):
    return key if key in PUBLIC or re.fullmatch(r"f[0-9]{1,3}", key) else "field"


def shape(value, depth=0):
    if depth >= 5:
        return "..."
    if isinstance(value, dict):
        return [(field_name(k), shape(v, depth+1)) for k, v in list(value.items())[:60]]
    if isinstance(value, list):
        return [shape(value[0], depth+1)] if value else []
    return type(value).__name__


class Outline(ast.NodeTransformer):
    def visit_Constant(self, node):
        x = node.value
        if isinstance(x, bytes):
            return ast.Constant(f"<bytes:{len(x)}>")
        if isinstance(x, str):
            if x in PUBLIC or STRUCT.fullmatch(x) or x in ("", "\n", "\r\n", ",", "|", ":"):
                return node
            return ast.Constant(f"<str:{len(x)}>")
        if isinstance(x, (int, float, complex)) and abs(x) > 65535:
            return ast.Constant("<number>")
        return node

    def visit_JoinedStr(self, node):
        return ast.JoinedStr([self.visit(v) for v in node.values])

    def visit_Assign(self, node):
        if any(re.search(r"(?i)passw|secret|cookie|credent|api_?key|authorization|token|auth_",
                         ast.unparse(t)) for t in node.targets):
            node.value = ast.Constant("<redacted>")
            return node
        return self.generic_visit(node)


def outline(data):
    example = data.get("python_example")
    if not isinstance(example, str) or not 0 < len(example) <= 300_000:
        raise CCWError("no_python_example")
    tree = ast.parse(example)
    if sum(1 for _ in ast.walk(tree)) > 30000:
        raise CCWError("example_too_large")
    body = ast.unparse(Outline().visit(tree))
    layout = json.dumps(shape(data.get("connection")), ensure_ascii=False)
    return "connection types only\n" + layout + "\n\nredacted outline\n" + body + "\n"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("page", choices=("dcag", "thsag", "ag"), nargs="?", default="dcag")
    page = parser.parse_args().page
    os.chdir(ROOT)
    cfg = Settings.from_env(require_secrets=False)
    if not cfg.db_path.is_file() or not cfg.ccw_radar_enabled:
        raise SystemExit("请在已启用 CCW 的 Mac mini 上运行")
    client = Client(cfg, Database(cfg.db_path, cfg.archive_dir))
    report = outline(client.get(page, {"mode": "realtime"}))
    for key in (cfg.ccw_api_key, cfg.tushare_token, cfg.app_api_token, cfg.admin_password):
        if key and len(key) >= 6 and key in report:
            raise CCWError("redaction_failed")
    folder = Path.home() / "Downloads"
    folder.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=page+"-protocol-",
                                     suffix=".txt", dir=folder, delete=False) as output:
        output.write(report)
    print("仅导出脱敏结构，未执行示例。文件保存在", output.name)


if __name__ == "__main__":
    try:
        main()
    except CCWError as exc:
        raise SystemExit(f"无法导出 {exc}") from None
    except Exception:
        raise SystemExit("无法安全导出。请勿发送原始响应。") from None
