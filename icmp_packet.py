"""ICMP(IPv4)とICMPv6のパケットの組み立てと解析。"""

import socket
import struct
from dataclasses import dataclass

# タイプ番号はIPのバージョンによって違うため、よく使う種類には共通の名前を付ける
ECHO_REPLY = "echo_reply"
ECHO_REQUEST = "echo_request"
TIME_EXCEEDED = "time_exceeded"
UNREACHABLE = "unreachable"
OTHER = "other"

KINDS = {
    4: {0: ECHO_REPLY, 3: UNREACHABLE, 8: ECHO_REQUEST, 11: TIME_EXCEEDED},
    6: {1: UNREACHABLE, 3: TIME_EXCEEDED, 128: ECHO_REQUEST, 129: ECHO_REPLY},
}

TYPE_NAMES = {
    4: {
        0: "Echo Reply",
        3: "Destination Unreachable",
        5: "Redirect",
        8: "Echo Request",
        11: "Time Exceeded",
        12: "Parameter Problem",
        13: "Timestamp Request",
        14: "Timestamp Reply",
    },
    6: {
        1: "Destination Unreachable",
        2: "Packet Too Big",
        3: "Time Exceeded",
        4: "Parameter Problem",
        128: "Echo Request",
        129: "Echo Reply",
        130: "Multicast Listener Query",
        131: "Multicast Listener Report",
        132: "Multicast Listener Done",
        133: "Router Solicitation",
        134: "Router Advertisement",
        135: "Neighbor Solicitation",
        136: "Neighbor Advertisement",
        137: "Redirect",
        143: "Multicast Listener Report v2",
    },
}

IPV6_HEADER_LENGTH = 40


@dataclass(frozen=True)
class IcmpPacket:
    version: int  # IPのバージョン(4か6)
    src: str
    dst: str
    ttl: int  # IPv6ではホップリミット
    length: int  # IPヘッダーを含むバイト数
    type: int
    code: int
    kind: str
    # Echoの識別子とシーケンス番号。エラー通知では、原因になったEcho Requestの値
    identifier: int | None = None
    sequence: int | None = None
    # エラー通知の原因になったパケットの宛先
    original_dst: str | None = None
    # pingコマンドがデータの先頭に埋め込む送信時刻。ほかのプログラムでは無意味な値になる
    timestamp: float | None = None

    @property
    def name(self) -> str:
        return TYPE_NAMES[self.version].get(self.type, "Unknown")


def checksum(data: bytes) -> int:
    """16ビットごとの1の補数和の、1の補数(RFC 1071)。"""
    if len(data) % 2:
        data += b"\x00"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def build_echo_request(version: int, identifier: int, sequence: int) -> bytes:
    payload = bytes(range(56))  # pingコマンドと同じ56バイト
    if version == 6:
        # ICMPv6のチェックサムは送信元アドレスも含めて計算するため、カーネルに任せる
        return struct.pack("!BBHHH", 128, 0, 0, identifier, sequence) + payload
    value = checksum(struct.pack("!BBHHH", 8, 0, 0, identifier, sequence) + payload)
    return struct.pack("!BBHHH", 8, 0, value, identifier, sequence) + payload


def parse_packet(data: bytes) -> IcmpPacket:
    """IPv4ヘッダーから始まる受信データを解析する。壊れたデータはValueErrorにする。"""
    try:
        return _parse_icmp(
            version=4,
            # 先頭バイトの下位4ビットがIPヘッダー長(4バイト単位)
            icmp=data[(data[0] & 0x0F) * 4 :],
            src=socket.inet_ntoa(data[12:16]),
            dst=socket.inet_ntoa(data[16:20]),
            ttl=data[8],
            # IPヘッダーの全長フィールドはmacOSで書き換えられるため、受信サイズを使う
            length=len(data),
        )
    except (IndexError, OSError, struct.error) as error:
        raise ValueError("ICMPパケットとして解析できません") from error


def parse_packet6(data: bytes, src: str, dst: str, hop_limit: int) -> IcmpPacket:
    """ICMPv6ヘッダーから始まる受信データを解析する。

    IPv6のソケットはIPヘッダーを渡さないため、その中の値は引数で受け取る。
    """
    try:
        return _parse_icmp(6, data, src, dst, hop_limit, IPV6_HEADER_LENGTH + len(data))
    except (IndexError, OSError, struct.error) as error:
        raise ValueError("ICMPv6パケットとして解析できません") from error


def _parse_icmp(
    version: int, icmp: bytes, src: str, dst: str, ttl: int, length: int
) -> IcmpPacket:
    icmp_type, code, _checksum, identifier, sequence = struct.unpack_from("!BBHHH", icmp)
    kind = KINDS[version].get(icmp_type, OTHER)

    original_dst = timestamp = None
    if kind in (UNREACHABLE, TIME_EXCEEDED):
        original_dst, identifier, sequence = _parse_original(version, icmp[8:])
    elif kind not in (ECHO_REPLY, ECHO_REQUEST):
        identifier = sequence = None
    elif len(icmp) >= 16:
        sent_seconds, sent_microseconds = struct.unpack_from("!II", icmp, 8)
        timestamp = sent_seconds + sent_microseconds / 1_000_000

    return IcmpPacket(
        version=version,
        src=src,
        dst=dst,
        ttl=ttl,
        length=length,
        type=icmp_type,
        code=code,
        kind=kind,
        identifier=identifier,
        sequence=sequence,
        original_dst=original_dst,
        timestamp=timestamp,
    )


def _parse_original(version: int, original: bytes) -> tuple[str, int | None, int | None]:
    """エラー通知に入っている、原因になったパケットの先頭部分を解析する。

    宛先と、Echo Requestだった場合は識別子とシーケンス番号を返す。
    """
    if version == 4:
        header_length = (original[0] & 0x0F) * 4
        is_icmp = original[9] == socket.IPPROTO_ICMP
        dst = socket.inet_ntoa(original[16:20])
    else:
        header_length = IPV6_HEADER_LENGTH
        is_icmp = original[6] == socket.IPPROTO_ICMPV6
        dst = socket.inet_ntop(socket.AF_INET6, original[24:40])

    if is_icmp:
        icmp_type, _, _, identifier, sequence = struct.unpack_from(
            "!BBHHH", original, header_length
        )
        if KINDS[version].get(icmp_type) == ECHO_REQUEST:
            return dst, identifier, sequence
    return dst, None, None
