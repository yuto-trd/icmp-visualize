"""受信したICMP(IPv4)パケットをコンソールに表示する。

使い方:
    sudo python3 icmp_monitor.py

注意: macOSではEcho Requestをカーネルが処理するため、raw socketには届かない。
"""

import socket
import sys
from datetime import datetime

from icmp_packet import ECHO_REPLY, ECHO_REQUEST, IcmpPacket, parse_packet


def format_packet(packet: IcmpPacket) -> str:
    time = datetime.now().strftime("%H:%M:%S.%f")[:-3]
    line = (
        f"[{time}] {packet.src} -> {packet.dst}  {packet.name} "
        f"type={packet.type} code={packet.code} ttl={packet.ttl} len={packet.length}"
    )
    if packet.kind in (ECHO_REPLY, ECHO_REQUEST):
        line += f" id={packet.identifier} seq={packet.sequence}"
    return line


def monitor(sock: socket.socket) -> None:
    while True:
        data = sock.recv(65535)
        try:
            print(format_packet(parse_packet(data)), flush=True)
        except ValueError:
            print(f"解析できないパケットを受信しました: {data.hex()}", flush=True)


def main() -> None:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
    except PermissionError:
        sys.exit("raw socketの作成には管理者権限が必要です。sudoを付けて実行してください。")

    with sock:
        print("ICMPパケットを待機中 (Ctrl+Cで終了)", flush=True)
        try:
            monitor(sock)
        except KeyboardInterrupt:
            print("\n終了しました")


if __name__ == "__main__":
    main()
