#!/usr/bin/env python3
"""编组交接服务启动入口（含货运财务结算）。

用法:
    python3 run_server.py --host 127.0.0.1 --port 8080 \
        --data-file handover-data.json

默认把状态快照持久化到 ``handover-data.json``，进程重启后货运与结算
状态均可继续查询和办理；``--data-file ""`` 可退回纯内存模式。
"""

from __future__ import annotations

import argparse
import os
import sys

# 支持以 `python3 -I run_server.py` 方式启动：隔离模式下脚本目录不在 sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from handover.httpapi import create_server


def main() -> None:
    parser = argparse.ArgumentParser(description="编组交接服务（含货运财务结算）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--data-file", default="handover-data.json",
                        help="状态快照文件；传空字符串禁用持久化（纯内存）")
    args = parser.parse_args()

    data_file = args.data_file or None
    server = create_server(args.host, args.port, data_file=data_file)
    actual_host, actual_port = server.server_address
    print(f"编组交接服务已启动: http://{actual_host}:{actual_port}")
    if data_file:
        print(f"状态快照文件: {os.path.abspath(data_file)}（重启自动恢复）")
    else:
        print("纯内存模式：重启即清空。")
    print("就绪，等待设备报告（支持离线补传，report_id 幂等）。Ctrl+C 退出。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
