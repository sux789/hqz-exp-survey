#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把前端静态资源打进 Capacitor 的 www/（离线 APK 内置页面）。

来源只有一份：templates/index.html + static/*（Flask 在线版与 APK 离线版共用）。
生成物：www/index.html + www/static/*（www/static 不入库，CI 与本地打 APK 前执行本脚本）。
用法：
    python3 tools/build_www.py [--base https://forest.bibook.top/exp-survey]
"""

import argparse
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASE = "https://forest.bibook.top/exp-survey"


def read_version():
    text = (ROOT / "app.py").read_text(encoding="utf-8")
    match = re.search(r'ASSET_VERSION\s*=\s*"([^"]+)"', text)
    if not match:
        raise SystemExit("无法从 app.py 读取 ASSET_VERSION")
    return match.group(1)


def render_index(base, version):
    html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    asset_re = re.compile(
        r"\{\{\s*url_for\('static',\s*filename='([^']+)'(?:\s*,\s*v=asset_version)?\)\s*\}\}"
    )

    def asset(match):
        name = match.group(1)
        full = re.search(re.escape(match.group(0)), html)
        # 只有带了 v=asset_version 的调用才拼版本串
        return f"static/{name}?v={version}" if "v=asset_version" in match.group(0) else f"static/{name}"

    html = asset_re.sub(asset, html)
    html = html.replace("{{ base }}", base)
    html = html.replace("{{ asset_version }}", version)
    leftovers = re.findall(r"\{\{.*?\}\}|\{%.*?%\}", html)
    if leftovers:
        raise SystemExit(f"index.html 仍有未替换的模板标记：{leftovers[:5]}")
    return html


def main():
    parser = argparse.ArgumentParser(description="生成 Capacitor www 静态离线页面")
    parser.add_argument("--base", default=DEFAULT_BASE, help="离线页面调 API 的绝对地址前缀")
    parser.add_argument("--out", default=str(ROOT / "www"), help="输出目录（默认 www/）")
    args = parser.parse_args()

    base = args.base.rstrip("/")
    version = read_version()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    html = render_index(base, version)
    target_static = out / "static"
    if target_static.exists():
        shutil.rmtree(target_static)
    shutil.copytree(
        ROOT / "static",
        target_static,
        # sw.js 只给浏览器端用（版本号由 app.py 注入），内置页不注册 SW，不必打进包
        ignore=shutil.ignore_patterns("__pycache__", ".DS_Store", "*.pyc", "sw.js"),
    )
    (out / "index.html").write_text(html, encoding="utf-8")

    referenced = re.findall(r"static/[A-Za-z0-9_./-]+", html)
    missing = [name for name in referenced if not (out / name).exists()]
    if missing:
        raise SystemExit(f"www 缺少被 index.html 引用的资源：{missing}")
    print(f"已生成 {out / 'index.html'}（{len(html)} 字节，base={base}，{version}）")
    print(f"静态资源 → {target_static}")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"构建失败：{exc}", file=sys.stderr)
        sys.exit(1)
