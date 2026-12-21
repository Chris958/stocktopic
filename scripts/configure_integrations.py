from __future__ import annotations

import argparse
import getpass
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from stocktopic.feishu import FeishuDeliveryError, validate_feishu_webhook

APP_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = APP_DIR / ".env"


def read_values() -> dict[str, str]:
    values: dict[str, str] = {}
    if not ENV_PATH.exists():
        raise SystemExit("未找到.env，请先运行 ./scripts/install_macos.sh")
    for raw in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def prompt_value(
    label: str,
    current: str,
    *,
    secret: bool = False,
    allow_clear: bool = False,
) -> str:
    if secret and current:
        suffix = " [已配置，回车保留"
        if allow_clear:
            suffix += "，输入-清空"
        suffix += "]"
    else:
        suffix = f" [{current}]" if current else ""
    prompt = f"{label}{suffix}: "
    value = getpass.getpass(prompt) if secret else input(prompt)
    if allow_clear and value.strip() == "-":
        return ""
    return value.strip() or current


def prompt_bool(label: str, current: str, *, default: bool) -> str:
    normalized = current.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        enabled = True
    elif normalized in {"0", "false", "no", "off"}:
        enabled = False
    else:
        enabled = default
    choice = input(f"{label} [{'Y/n' if enabled else 'y/N'}]: ").strip().lower()
    if not choice:
        return "true" if enabled else "false"
    if choice in {"y", "yes", "1", "true", "on"}:
        return "true"
    if choice in {"n", "no", "0", "false", "off"}:
        return "false"
    raise SystemExit(f"{label}只能输入y或n。")


def upsert(lines: list[str], updates: dict[str, str]) -> list[str]:
    remaining = dict(updates)
    result: list[str] = []
    for line in lines:
        match = re.match(r"^([A-Z][A-Z0-9_]*)=", line)
        if match and match.group(1) in remaining:
            key = match.group(1)
            result.append(f"{key}={remaining.pop(key)}")
        else:
            result.append(line)
    if remaining:
        if result and result[-1].strip():
            result.append("")
        result.extend(f"{key}={value}" for key, value in remaining.items())
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="安全更新本机集成配置")
    parser.add_argument("--feishu-only", action="store_true", help="只更新飞书机器人配置")
    args = parser.parse_args()
    values = read_values()
    print("===== STOCKTOPIC INTEGRATION CONFIG =====")
    print("敏感值不会显示；秘密字段直接回车会保留原值。")
    print("AI模型固定为 gpt-5.6-sol；所有AI任务使用同一模型。")
    updates = {} if args.feishu_only else {
        "TUSHARE_TOKEN": prompt_value(
            "Tushare官方Token（推荐）",
            values.get("TUSHARE_TOKEN", ""),
            secret=True,
            allow_clear=True,
        ),
        "TUSHARE_MCP_URL": prompt_value(
            "Tushare MCP URL（不用中转请输入-清空）",
            values.get("TUSHARE_MCP_URL", ""),
            secret=True,
            allow_clear=True,
        ),
        "STOCKTOPIC_RT_K_OPT_IN": prompt_bool(
            "已单独订阅并启用rt_k盘中实时行情",
            values.get("STOCKTOPIC_RT_K_OPT_IN", "false"),
            default=False,
        ),
        "OPENAI_API_KEY": prompt_value(
            "OpenAI API Key", values.get("OPENAI_API_KEY", ""), secret=True
        ),
        "OPENAI_BASE_URL": prompt_value(
            "OpenAI Base URL",
            values.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        ),
        "OPENAI_MODEL": "gpt-5.6-sol",
        "OPENAI_CATALYST_MODEL": "gpt-5.6-sol",
        "OPENAI_ADMISSION_MODEL": "gpt-5.6-sol",
        "OPENAI_CLUSTER_MODEL": "gpt-5.6-sol",
    }
    updates.update({
        "FEISHU_BOT_WEBHOOK": prompt_value(
            "飞书机器人完整Webhook",
            values.get("FEISHU_BOT_WEBHOOK", ""), secret=True, allow_clear=True,
        ),
        "FEISHU_BOT_SECRET": prompt_value(
            "飞书签名密钥（仅启用签名校验时填写，可留空）",
            values.get("FEISHU_BOT_SECRET", ""), secret=True, allow_clear=True,
        ),
    })
    if any("\n" in value or "\r" in value for value in updates.values()):
        raise SystemExit("配置值不能包含换行。")
    try:
        if updates["FEISHU_BOT_WEBHOOK"]:
            validate_feishu_webhook(updates["FEISHU_BOT_WEBHOOK"])
    except FeishuDeliveryError as error:
        raise SystemExit(str(error)) from None
    if args.feishu_only:
        write_updates(updates)
        return
    updates["TUSHARE_RT_K_ENABLED"] = updates["STOCKTOPIC_RT_K_OPT_IN"]
    mcp_url = urlsplit(updates["TUSHARE_MCP_URL"])
    if updates["TUSHARE_MCP_URL"] and not (
        mcp_url.scheme in {"http", "https"}
        and mcp_url.netloc
        and mcp_url.username is None
        and mcp_url.password is None
        and not mcp_url.fragment
    ):
        raise SystemExit("Tushare MCP URL必须是完整的http(s)地址，且不能包含用户信息或片段。")
    if not (updates["TUSHARE_MCP_URL"] or updates["TUSHARE_TOKEN"]):
        raise SystemExit("Tushare MCP URL和Tushare Token至少配置一项。")
    base = urlsplit(updates["OPENAI_BASE_URL"])
    if updates["OPENAI_API_KEY"] and (base.scheme not in {"http", "https"} or not base.netloc):
        raise SystemExit("OpenAI Base URL必须是完整的http(s)地址。")
    write_updates(updates)


def write_updates(updates: dict[str, str]) -> None:
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    new_lines = upsert(lines, updates)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".env.", dir=APP_DIR, text=True)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write("\n".join(new_lines).rstrip() + "\n")
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, ENV_PATH)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)
    print("配置已安全写入.env。")


if __name__ == "__main__":
    main()
