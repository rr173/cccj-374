#!/usr/bin/env python3
"""编组交接服务启动入口。

用法:
    python3 run_server.py --host 127.0.0.1 --port 8080
"""

from __future__ import annotations

import argparse
import os
import sys

# 支持以 `python3 -I run_server.py` 方式启动：隔离模式下脚本目录不在 sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from handover.httpapi import create_server


def main() -> None:
    parser = argparse.ArgumentParser(description="编组交接服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    server = create_server(args.host, args.port)
    actual_host, actual_port = server.server_address
    print(f"编组交接服务已启动: http://{actual_host}:{actual_port}")
    print("就绪，等待设备报告（支持离线补传，report_id 幂等）。Ctrl+C 退出。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
