"""ICMPダッシュボードのWebサーバー。

使い方:
    uv run app.py
    ブラウザーで http://127.0.0.1:5050 を開く
"""

import re
import subprocess
import sys

from flask import Flask, jsonify, render_template, request

from prober import HISTORY_SECONDS, Prober, ProberError

PORT = 5050  # 5000番はmacOSのAirPlayレシーバーが使う
DEFAULT_TARGETS = ["8.8.8.8", "1.1.1.1"]


def create_app(prober: Prober) -> Flask:
    app = Flask(__name__)

    @app.errorhandler(ProberError)
    def handle_prober_error(error: ProberError):
        return jsonify(error=str(error)), 400

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/state")
    def state():
        seconds = request.args.get("seconds", 300, type=int)
        return jsonify(
            prober.snapshot(
                seconds=min(max(seconds, 10), HISTORY_SECONDS),
                include_pings=request.args.get("pings") == "show",
            )
        )

    # 変更系のAPIはJSONだけを受け付ける。ほかのサイトのフォームからは送信できない
    @app.post("/api/targets")
    def add_target():
        body = request.get_json()
        host = str(body.get("host", "")).strip()
        if not host:
            raise ProberError("ホスト名かIPアドレスを入力してください。")
        version = {"4": 4, "6": 6}.get(body.get("version"))
        return jsonify(id=prober.add_target(host, version)), 201

    @app.delete("/api/targets/<int:target_id>")
    def remove_target(target_id: int):
        prober.remove_target(target_id)
        return "", 204

    @app.post("/api/traces")
    def start_trace():
        prober.start_trace(request.get_json().get("target_id"))
        return "", 202

    return app


def find_gateway() -> str | None:
    """既定のルーターのアドレスを返す(macOSのみ)。"""
    if sys.platform != "darwin":
        return None
    result = subprocess.run(
        ["/sbin/route", "-n", "get", "default"], capture_output=True, text=True
    )
    match = re.search(r"gateway: ([\d.]+)$", result.stdout, re.MULTILINE)
    return match and match[1]


def main() -> None:
    try:
        prober = Prober()
    except PermissionError:
        sys.exit("ICMPソケットを作成できません。管理者権限で実行してください。")

    if gateway := find_gateway():
        prober.add_target(gateway, is_gateway=True)
    for host in DEFAULT_TARGETS:
        prober.add_target(host)
    prober.start()
    create_app(prober).run(host="127.0.0.1", port=PORT)


if __name__ == "__main__":
    main()
