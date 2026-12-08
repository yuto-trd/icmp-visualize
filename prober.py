"""pingとtracerouteを実行し、結果を保持する。

送信したEcho Requestをシーケンス番号ごとにProbeとして記録し、
受信スレッドが応答やエラー通知と突き合わせて往復時間(RTT)を求める。
"""

import ipaddress
import itertools
import random
import socket
import statistics
import struct
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from icmp_packet import (
    ECHO_REPLY,
    TIME_EXCEEDED,
    UNREACHABLE,
    IcmpPacket,
    build_echo_request,
    parse_packet,
    parse_packet6,
)

PING_INTERVAL = 1.0  # 秒
PING_TIMEOUT = 2.0  # 秒。これを過ぎても応答がなければロスとみなす
HISTORY_SECONDS = 900
MAX_TARGETS = 8
PACKET_LIMIT = 200  # 一覧に表示する受信パケットの上限
RECEIVED_HISTORY = 2000  # グラフ用に保持する、定期ping以外の受信パケットの上限
MAX_PLAUSIBLE_RTT = 10.0  # 秒。これを超えるRTTは、送信時刻の読み違いとみなす

# macOSの<sys/socket.h>の値。Pythonのsocketモジュールには定義がない
SO_TIMESTAMP = 0x0400
SCM_TIMESTAMP = 0x02

FAMILIES = {4: socket.AF_INET, 6: socket.AF_INET6}

TRACE_MAX_HOPS = 30
TRACE_PROBES_PER_HOP = 3
TRACE_TIMEOUT = 1.0  # 秒
TRACE_MAX_SILENT_HOPS = 5  # 応答のないホップがこれだけ続いたら打ち切る


class ProberError(Exception):
    """利用者にそのまま見せられるメッセージを持つエラー。"""


@dataclass
class Probe:
    round_at: float  # グラフ上の時刻。同じ回のpingでは全宛先で共通
    sent_at: float  # 実際に送信した時刻
    rtt_ms: float | None = None
    reply: IcmpPacket | None = None


@dataclass
class ReceivedPacket:
    time: float
    packet: IcmpPacket
    is_ping: bool  # 定期pingの結果かどうか
    rtt_ms: float | None  # 送信時刻が分からない場合はNone


@dataclass
class Target:
    id: int
    host: str
    version: int  # IPのバージョン(4か6)
    address: str
    sockaddr: tuple  # 送信に使うアドレス。リンクローカルの場合はインターフェースも含む
    is_gateway: bool = False
    probes: deque[Probe] = field(
        default_factory=lambda: deque(maxlen=int(HISTORY_SECONDS / PING_INTERVAL))
    )


@dataclass
class Hop:
    ttl: int
    address: str | None = None
    name: str | None = None
    rtt_ms: float | None = None
    replies: int = 0


@dataclass
class Trace:
    host: str
    address: str
    # running / reached / unreachable / silent / too_far / failed
    status: str = "running"
    hops: list[Hop] = field(default_factory=list)


def open_icmp_socket(version: int) -> socket.socket:
    # macOSのSOCK_DGRAMは管理者権限なしで使え、エラー通知も受信できる。
    # ほかのOSでは受信できるものが限られるため、SOCK_RAW(要root)を使う
    kind = socket.SOCK_DGRAM if sys.platform == "darwin" else socket.SOCK_RAW
    protocol = socket.IPPROTO_ICMP if version == 4 else socket.IPPROTO_ICMPV6
    sock = socket.socket(FAMILIES[version], kind, protocol)
    if sys.platform == "darwin":
        sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMP, 1)
    if version == 6:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_RECVHOPLIMIT, 1)
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_RECVPKTINFO, 1)
    return sock


def receive(sock: socket.socket) -> tuple[IcmpPacket, float]:
    """受信したパケットと受信時刻を返す。解析できなければValueErrorにする。

    プログラムの処理が待たされた時間をRTTに含めないよう、
    カーネルが記録した受信時刻があればそれを使う。
    """
    data, ancillary, _, sender = sock.recvmsg(65535, 256)
    received_at = time.time()
    dst, hop_limit = "", 0
    for level, kind, value in ancillary:
        if level == socket.SOL_SOCKET and kind == SCM_TIMESTAMP and sys.platform == "darwin":
            seconds, microseconds = struct.unpack_from("@qi", value)
            received_at = seconds + microseconds / 1_000_000
        elif level == socket.IPPROTO_IPV6 and kind == socket.IPV6_HOPLIMIT:
            hop_limit = struct.unpack_from("@i", value)[0]
        elif level == socket.IPPROTO_IPV6 and kind == socket.IPV6_PKTINFO:
            dst = socket.inet_ntop(socket.AF_INET6, value[:16])
    if sock.family == socket.AF_INET6:
        return parse_packet6(data, format_address(sender), dst, hop_limit), received_at
    return parse_packet(data), received_at


def format_address(sockaddr: tuple) -> str:
    """表示用のアドレス。リンクローカルの場合は「fe80::1%en0」の形になる。"""
    return socket.getnameinfo(sockaddr, socket.NI_NUMERICHOST | socket.NI_NUMERICSERV)[0]


def resolve(host: str, version: int | None = None) -> tuple[int, tuple]:
    """ホスト名を、IPのバージョンと送信用のアドレスに変換する。

    versionを省略すると、OSが優先するバージョンを選ぶ。
    """
    family = FAMILIES[version] if version else socket.AF_UNSPEC
    try:
        results = socket.getaddrinfo(host, None, family, socket.SOCK_DGRAM)
    except (OSError, UnicodeError):
        results = []
    # IPv6を指定してもIPv4しかない宛先には、macOSが「::ffff:192.0.2.1」の形で返す。
    # ICMPv6では送れないため除く
    results = [result for result in results if not result[4][0].startswith("::ffff:")]
    if not results:
        if version:
            raise ProberError(
                f"「{host}」のIPv{version}アドレスが見つかりません。"
                f"つづりが正しければ、IPv{version}に対応していない宛先です。"
            )
        raise ProberError(
            f"「{host}」のIPアドレスが見つかりません。つづりを確認してください。"
        )

    for found_family, _, _, _, sockaddr in results:
        if found_family == socket.AF_INET or _has_ipv6_route(sockaddr):
            break
    else:
        raise ProberError(
            f"{format_address(sockaddr)} へ届く経路がありません。"
            "接続中のネットワークがIPv6に対応しているか確認してください。"
        )

    address = format_address(sockaddr)
    ip = ipaddress.ip_address(address)
    if ip.is_multicast or ip.is_unspecified or address == "255.255.255.255":
        raise ProberError(f"{address} は1台の機器を指すアドレスではないため追加できません。")
    return (4 if found_family == socket.AF_INET else 6), sockaddr


def _has_ipv6_route(sockaddr: tuple) -> bool:
    # UDPソケットのconnectは何も送信せず、経路の有無だけを確かめられる
    address, _, flow_info, scope_id = sockaddr
    with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect((address, 9, flow_info, scope_id))
        except OSError:
            return False
    return True


class Prober:
    def __init__(self) -> None:
        self._sockets = {version: open_icmp_socket(version) for version in FAMILIES}
        # 受信したパケットがどの送信への応答かを、識別子で見分ける
        self._ping_identifier, self._trace_identifier = random.sample(range(1, 0x10000), 2)
        self._sequences = itertools.count()
        self._target_ids = itertools.count(1)
        # 以下の状態はすべて_changedで保護し、応答が届くたびに通知する
        self._changed = threading.Condition()
        self._probes: dict[int, Probe] = {}
        self._targets: dict[int, Target] = {}
        # 毎秒届く定期pingの結果がほかのパケットを押し出さないよう、分けて保持する
        self._ping_packets: deque[ReceivedPacket] = deque(maxlen=PACKET_LIMIT)
        self._other_packets: deque[ReceivedPacket] = deque(maxlen=RECEIVED_HISTORY)
        self._trace: Trace | None = None

    def start(self) -> None:
        for sock in self._sockets.values():
            threading.Thread(target=self._receive_loop, args=(sock,), daemon=True).start()
        threading.Thread(target=self._ping_loop, daemon=True).start()

    # --- 宛先 ---

    def add_target(
        self, host: str, version: int | None = None, is_gateway: bool = False
    ) -> int:
        version, sockaddr = resolve(host, version)
        address = format_address(sockaddr)
        with self._changed:
            if any(target.address == address for target in self._targets.values()):
                raise ProberError(f"{address} はすでに計測しています。")
            if len(self._targets) >= MAX_TARGETS:
                raise ProberError(
                    f"宛先は{MAX_TARGETS}件までです。不要な宛先を外してから追加してください。"
                )
            target = Target(
                next(self._target_ids), host, version, address, sockaddr, is_gateway
            )
            self._targets[target.id] = target
            return target.id

    def remove_target(self, target_id: int) -> None:
        with self._changed:
            self._targets.pop(target_id, None)

    # --- 送受信 ---

    def _send_echo(
        self, sock: socket.socket, target: Target, identifier: int, round_at: float
    ) -> Probe:
        sequence = next(self._sequences) & 0xFFFF
        packet = build_echo_request(target.version, identifier, sequence)
        probe = Probe(round_at, time.time())
        with self._changed:
            self._probes[sequence] = probe
        probe.sent_at = time.time()
        try:
            sock.sendto(packet, target.sockaddr)
        except OSError:
            pass  # ネットワーク切断などで送れなかった場合は、応答なしとして扱う
        return probe

    def _ping_loop(self) -> None:
        next_round = time.monotonic()
        while True:
            round_at = time.time()
            with self._changed:
                targets = list(self._targets.values())
            for target in targets:
                probe = self._send_echo(
                    self._sockets[target.version], target, self._ping_identifier, round_at
                )
                with self._changed:
                    target.probes.append(probe)
            # スリープ復帰後などに遅れを取り戻そうとして連続送信しないようにする
            next_round = max(next_round + PING_INTERVAL, time.monotonic())
            time.sleep(max(0.0, next_round - time.monotonic()))

    def _receive_loop(self, sock: socket.socket) -> None:
        while True:
            try:
                packet, received_at = receive(sock)
            except ValueError:
                continue
            self._record(packet, received_at)

    def _record(self, packet: IcmpPacket, received_at: float) -> None:
        with self._changed:
            probe = self._match(packet, received_at)
            rtt_ms = probe.rtt_ms if probe else _rtt_from_timestamp(packet, received_at)
            is_ping = packet.identifier == self._ping_identifier
            packets = self._ping_packets if is_ping else self._other_packets
            packets.append(ReceivedPacket(received_at, packet, is_ping, rtt_ms))

    def _match(self, packet: IcmpPacket, received_at: float) -> Probe | None:
        """受信したパケットに対応する送信を探し、RTTを記録する。"""
        if packet.kind not in (ECHO_REPLY, UNREACHABLE, TIME_EXCEEDED):
            return None
        if packet.identifier not in (self._ping_identifier, self._trace_identifier):
            return None  # ほかのプログラムが送ったping
        probe = self._probes.pop(packet.sequence, None)
        if probe is not None:
            probe.rtt_ms = max(0.0, received_at - probe.sent_at) * 1000
            probe.reply = packet
            self._changed.notify_all()
        return probe

    # --- traceroute ---

    def start_trace(self, target_id: int) -> None:
        with self._changed:
            target = self._targets.get(target_id)
            if target is None:
                raise ProberError("この宛先はすでに外されています。")
            if self._trace is not None and self._trace.status == "running":
                raise ProberError("別の経路を調べています。終わってからもう一度実行してください。")
            trace = self._trace = Trace(target.host, target.address)
        threading.Thread(target=self._run_trace, args=(trace, target), daemon=True).start()

    def _run_trace(self, trace: Trace, target: Target) -> None:
        status = "failed"
        try:
            # TTLの変更が通常のpingに影響しないよう、送信には別のソケットを使う
            with open_icmp_socket(target.version) as sock:
                status = self._trace_hops(trace, target, sock)
        finally:
            with self._changed:
                trace.status = status

    def _trace_hops(self, trace: Trace, target: Target, sock: socket.socket) -> str:
        if target.version == 4:
            ttl_option = (socket.IPPROTO_IP, socket.IP_TTL)
        else:
            ttl_option = (socket.IPPROTO_IPV6, socket.IPV6_UNICAST_HOPS)
        silent_hops = 0
        for ttl in range(1, TRACE_MAX_HOPS + 1):
            sock.setsockopt(*ttl_option, ttl)
            probes = [
                self._send_echo(sock, target, self._trace_identifier, time.time())
                for _ in range(TRACE_PROBES_PER_HOP)
            ]
            hop = Hop(ttl)
            with self._changed:
                self._changed.wait_for(
                    lambda: all(probe.reply for probe in probes), TRACE_TIMEOUT
                )
                answered = [probe for probe in probes if probe.reply]
                if answered:
                    fastest = min(answered, key=lambda probe: probe.rtt_ms)
                    hop.address = fastest.reply.src
                    hop.rtt_ms = fastest.rtt_ms
                    hop.replies = len(answered)
                trace.hops.append(hop)

            if not answered:
                silent_hops += 1
                if silent_hops == TRACE_MAX_SILENT_HOPS:
                    return "silent"
                continue
            silent_hops = 0
            threading.Thread(target=self._look_up_name, args=(hop,), daemon=True).start()
            kinds = {probe.reply.kind for probe in answered}
            if ECHO_REPLY in kinds:
                return "reached"
            if UNREACHABLE in kinds:
                return "unreachable"
        return "too_far"

    def _look_up_name(self, hop: Hop) -> None:
        try:
            name = socket.gethostbyaddr(hop.address)[0]
        except OSError:
            return
        with self._changed:
            hop.name = name

    # --- 画面への出力 ---

    def snapshot(self, seconds: int, include_pings: bool) -> dict:
        now = time.time()
        with self._changed:
            targets = [
                (target, _samples(target, now, seconds)) for target in self._targets.values()
            ]
            others = list(self._other_packets)
            pings = list(self._ping_packets) if include_pings else []
            trace = self._trace and {
                "host": self._trace.host,
                "address": self._trace.address,
                "status": self._trace.status,
                "hops": [vars(hop).copy() for hop in self._trace.hops],
            }
        packets = sorted(others + pings, key=lambda entry: entry.time, reverse=True)
        return {
            "now": now,
            "seconds": seconds,
            "targets": [_describe_target(target, samples) for target, samples in targets],
            "trace": trace,
            # グラフ用。定期pingの結果は宛先ごとのsamplesに含まれる
            "received": [
                {
                    "time": entry.time,
                    "src": entry.packet.src,
                    "kind": entry.packet.kind,
                    "name": entry.packet.name,
                    "identifier": entry.packet.identifier,
                    "sequence": entry.packet.sequence,
                    "rtt_ms": entry.rtt_ms,
                }
                for entry in others
                if entry.time >= now - seconds
            ],
            "packets": [
                {
                    "time": entry.time,
                    "name": entry.packet.name,
                    "is_ping": entry.is_ping,
                    "rtt_ms": entry.rtt_ms,
                    **vars(entry.packet),
                }
                for entry in packets[:PACKET_LIMIT]
            ],
        }


def _rtt_from_timestamp(packet: IcmpPacket, received_at: float) -> float | None:
    """ほかのプログラムが送ったpingのRTTを、パケットに埋め込まれた送信時刻から求める。"""
    if packet.kind != ECHO_REPLY or packet.timestamp is None:
        return None
    rtt = received_at - packet.timestamp
    return rtt * 1000 if 0 <= rtt <= MAX_PLAUSIBLE_RTT else None


def _samples(
    target: Target, now: float, seconds: int
) -> list[tuple[float, float | None]]:
    """(時刻, RTT)の一覧。ロスはNoneで表し、応答待ちのものは含めない。"""
    samples = []
    for probe in target.probes:
        if probe.round_at < now - seconds:
            continue
        if probe.reply is None and now - probe.sent_at < PING_TIMEOUT:
            continue
        replied = probe.reply is not None and probe.reply.kind == ECHO_REPLY
        samples.append((probe.round_at, round(probe.rtt_ms, 2) if replied else None))
    return samples


def _describe_target(target: Target, samples: list[tuple[float, float | None]]) -> dict:
    rtts = [rtt for _, rtt in samples if rtt is not None]
    return {
        "id": target.id,
        "host": target.host,
        "address": target.address,
        "is_gateway": target.is_gateway,
        "samples": samples,
        "latest": samples[-1][1] if samples else None,
        "median": statistics.median(rtts) if rtts else None,
        "max": max(rtts, default=None),
        "sent": len(samples),
        "lost": len(samples) - len(rtts),
    }
