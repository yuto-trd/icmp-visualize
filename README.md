# icmp-visualize

PCが受信したICMP(IPv4)とICMPv6のパケットを、ブラウザー上で可視化するダッシュボードです。macOSでは管理者権限なしで動きます。

## 機能

- **受信したICMPの可視化**: 届いたパケットを時刻と往復時間のグラフに並べ、種類を色と形で区別して表示します。
- **定期ping**: 複数の宛先へ1秒ごとにpingを送り、往復時間とロス率を表示します。
- **経路の表示**: TTLを1ずつ増やしてpingを送り、途中の機器と往復時間を表示します。
- **IPv4とIPv6の両方に対応**: 宛先を追加するときに、使うバージョンを選べます。

## 必要なもの

- macOS(Linuxでは管理者権限が必要です。Linuxでの動作は未検証です)
- Python 3.13以上
- [uv](https://docs.astral.sh/uv/)

## 使い方

```sh
uv run app.py
```

ブラウザーで http://127.0.0.1:5050 を開きます。別のターミナルで `ping 9.9.9.9` や `ping6 ::1` を実行すると、届いたICMPがグラフに表示されます。

受信したICMPをコンソールに表示するだけの簡易版もあります。こちらはIPv4のみで、管理者権限が必要です。

```sh
sudo python3 icmp_monitor.py
```

## 構成

| ファイル | 役割 |
| --- | --- |
| `app.py` | FlaskのサーバーとAPI |
| `prober.py` | ICMPソケットの送受信、pingとtracerouteの実行、結果の保持 |
| `icmp_packet.py` | ICMPとICMPv6のパケットの組み立てと解析 |
| `icmp_monitor.py` | 受信したICMPをコンソールに表示する簡易版 |
| `templates/`、`static/` | ダッシュボードの画面 |

## 仕組み

- macOSでは、`SOCK_DGRAM`のICMPソケットを管理者権限なしで作成できます。このソケットには、ほかのプログラムが送ったpingへの応答も届きます。
- macOSのraw socketには、他の機器から届いたIPv4のEcho Requestは渡されません。カーネルが直接応答するためです。IPv6のEcho Requestは受信できます。
- 往復時間は、カーネルが記録した受信時刻(`SO_TIMESTAMP`)から求めます。プログラムの処理が待たされた時間を含めないためです。
- ほかのプログラムが送ったpingの往復時間は、`ping`コマンドがパケットに埋め込む送信時刻から求めます。
