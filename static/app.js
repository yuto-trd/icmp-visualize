const POLL_INTERVAL = 1000;
const TOOLTIP_RECEIVED_ROWS = 6;

// グラフの寸法(px)
const RECEIVED = { height: 340, left: 44, right: 16, top: 14, bottom: 270, unknown: 296 };
const STRIP = { height: 84, left: 34, right: 8, top: 8, bottom: 66, lossTop: 72, lossHeight: 8 };

// 受信したICMPの種類。色だけに頼らず、形でも見分けられるようにする
const CIRCLE = "M-4.5 0a4.5 4.5 0 1 0 9 0a4.5 4.5 0 1 0-9 0";
const KINDS = [
  { kind: "echo_reply", key: "reply", label: "Echo Reply(pingへの応答)", shape: CIRCLE },
  { kind: "echo_request", key: "request", label: "Echo Request(pingの要求)", shape: CIRCLE },
  { kind: "time_exceeded", key: "exceeded", label: "Time Exceeded(TTL切れ)", shape: "M0-6L6 0L0 6L-6 0Z" },
  { kind: "unreachable", key: "unreachable", label: "Destination Unreachable(到達不能)", shape: "M0-6L6 5H-6Z" },
];
const OTHER_KIND = { key: "other", label: "その他", shape: "M-4.5-4.5h9v9h-9Z" };

const $ = (id) => document.getElementById(id);
const strips = new Map(); // 宛先のid → 帯グラフの要素
let snapshot = null;
let seconds = 300;
let frozen = false;
let hoverTime = null;
let hoverChart = null;
let pulseAfter = Infinity; // この時刻より後に届いたパケットを、届いた直後として強調する

// --- 共通の部品 ---

function element(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

function svg(tag, attributes = {}, text = "") {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, value);
  node.textContent = text;
  return node;
}

const formatRtt = (ms) => (ms < 10 ? ms.toFixed(1) : Math.round(ms).toLocaleString("ja-JP"));
const formatTime = (time) => new Date(time * 1000).toLocaleTimeString("ja-JP", { hour12: false });

// --- グラフの共通部分 ---

function timeScale(chart, { left, right }) {
  const plotWidth = chart.clientWidth - left - right;
  const start = snapshot.now - seconds;
  return {
    plotWidth,
    x: (time) => left + ((time - start) / seconds) * plotWidth,
    time: (x) => start + ((x - left) / plotWidth) * seconds,
  };
}

// 値が収まる10倍刻みの範囲をとる対数目盛。stepsは各桁の中で目盛を打つ位置
function rttScale(rtts, { top, bottom }, steps) {
  const known = rtts.filter((rtt) => rtt !== null).map((rtt) => Math.log10(Math.max(rtt, 0.1)));
  const low = Math.min(0, ...known.map(Math.floor));
  const high = Math.max(2, ...known.map(Math.ceil));
  const ticks = [];
  for (let power = low; power < high; power++) ticks.push(...steps.map((step) => step * 10 ** power));
  ticks.push(10 ** high);
  const y = (rtt) => bottom - ((Math.log10(Math.max(rtt, 0.1)) - low) / (high - low)) * (bottom - top);
  return { ticks, y };
}

function drawGrid(chart, { left, right }, { ticks, y }) {
  return ticks.flatMap((tick, i) => [
    svg("line", {
      class: i === 0 ? "baseline" : "gridline",
      x1: left,
      x2: chart.clientWidth - right,
      y1: y(tick),
      y2: y(tick),
    }),
    svg("text", { x: left - 6, y: y(tick) + 4, "text-anchor": "end" }, tick.toLocaleString("ja-JP")),
  ]);
}

function drawTimeLabels(chart, layout, y) {
  const { x } = timeScale(chart, layout);
  const step = { 60: 15, 300: 60, 900: 180 }[seconds];
  const labels = [];
  for (let ago = seconds; ago >= 0; ago -= step) {
    const text = ago === 0 ? "現在" : ago < 60 ? `${ago}秒前` : `${ago / 60}分前`;
    const anchor = ago === 0 ? "end" : ago === seconds ? "start" : "middle";
    labels.push(svg("text", { x: x(snapshot.now - ago), y, "text-anchor": anchor }, text));
  }
  return labels;
}

function drawCrosshair(chart, layout, bottom) {
  if (hoverTime === null) return [];
  const x = timeScale(chart, layout).x(hoverTime);
  return [svg("line", { class: "crosshair", x1: x, x2: x, y1: 0, y2: bottom })];
}

function linePath(samples, x, y, maxGap) {
  let path = "";
  let previous = null;
  for (const [time, rtt] of samples) {
    if (rtt !== null) {
      const connected = previous !== null && time - previous < maxGap;
      // h0は、前後がロスで孤立した1点も丸として描くため
      path += `${connected ? "L" : "M"}${x(time).toFixed(1)} ${y(rtt).toFixed(1)}${connected ? "" : "h0"}`;
    }
    previous = rtt === null ? null : time;
  }
  return path;
}

// --- 受信したICMPのグラフ ---

const kindOf = (packet) => KINDS.find(({ kind }) => kind === packet.kind) ?? OTHER_KIND;

function createLegend() {
  const items = [...KINDS, OTHER_KIND].map((kind) => {
    const symbol = svg("svg", { viewBox: "-8 -8 16 16", "aria-hidden": "true" });
    symbol.append(svg("path", { class: `mark ${kind.key}`, d: kind.shape }));
    kind.count = element("strong");
    return element("li", {}, symbol, element("span", { textContent: kind.label }), kind.count);
  });
  const pings = element("li", { id: "ping-key" }, element("i", { className: "key-ping" }), "定期ping(宛先ごとの線)");
  $("kinds").replaceChildren(...items, pings);
}

// 同じpingの応答を、シーケンス番号が続いている間ひとまとめにする
function findReplyRuns(received) {
  const latest = new Map();
  const runs = [];
  for (const packet of received) {
    if (packet.kind !== "echo_reply" || packet.rtt_ms === null) continue;
    const key = `${packet.src} ${packet.identifier}`;
    const run = latest.get(key);
    if (run?.at(-1).sequence === packet.sequence - 1) {
      run.push(packet);
    } else {
      latest.set(key, [packet]);
      runs.push(latest.get(key));
    }
  }
  return runs;
}

// 応答の送信元を、まとまりの最後の点の上か下に添える。場所が足りなければ件数の多いものを優先する
function drawRunLabels(runs, x, y) {
  const placed = [];
  const labels = [];
  for (const run of runs.toSorted((a, b) => b.length - a.length)) {
    const { src, time, rtt_ms } = run.at(-1);
    const width = src.length * 7.5;
    const right = Math.max(x(time) + 6, RECEIVED.left + width);
    const left = right - width;
    const isFree = (baseline) =>
      baseline >= 12 &&
      placed.every(
        (other) => Math.abs(other.baseline - baseline) >= 16 || other.left > right + 8 || other.right < left - 8,
      );
    const baseline = [y(rtt_ms) - 12, y(rtt_ms) + 22].find(isFree);
    if (baseline === undefined) continue;
    placed.push({ left, right, baseline });
    labels.push(svg("text", { class: "run-label", x: right, y: baseline, "text-anchor": "end" }, src));
  }
  return labels;
}

function renderReceived() {
  const { received, targets } = snapshot;
  const showPings = !$("hide-pings").checked;
  const chart = $("received-chart").querySelector("svg");
  const { x } = timeScale(chart, RECEIVED);
  const pingRtts = showPings ? targets.flatMap((target) => target.samples.map(([, rtt]) => rtt)) : [];
  const scale = rttScale([...received.map((packet) => packet.rtt_ms), ...pingRtts], RECEIVED, [1, 2, 5]);
  const { y } = scale;
  const position = (packet) => [x(packet.time), packet.rtt_ms === null ? RECEIVED.unknown : y(packet.rtt_ms)];

  const runs = findReplyRuns(received);
  const line = (className, samples) => svg("path", { class: className, d: linePath(samples, x, y, Infinity) });
  chart.replaceChildren(
    ...drawGrid(chart, RECEIVED, scale),
    svg("text", { x: RECEIVED.left - 6, y: RECEIVED.unknown + 4, "text-anchor": "end" }, "なし"),
    ...drawTimeLabels(chart, RECEIVED, RECEIVED.height - 6),
    ...(showPings ? targets.map((target) => line("ping-line", target.samples)) : []),
    ...runs.map((run) => line("run-line", run.map((packet) => [packet.time, packet.rtt_ms]))),
    ...drawCrosshair(chart, RECEIVED, RECEIVED.unknown + 12),
    ...received
      .filter((packet) => packet.time > pulseAfter)
      .map((packet) => {
        const [cx, cy] = position(packet);
        return svg("circle", { class: `pulse ${kindOf(packet).key}`, cx, cy, r: 6 });
      }),
    ...received.map((packet) => {
      const { key, shape } = kindOf(packet);
      return svg("path", { class: `mark ${key}`, d: shape, transform: `translate(${position(packet).join(" ")})` });
    }),
    ...drawRunLabels(runs, x, y),
  );

  for (const kind of [...KINDS, OTHER_KIND]) {
    const count = received.filter((packet) => kindOf(packet) === kind).length;
    kind.count.textContent = `${count.toLocaleString("ja-JP")}件`;
  }
  $("ping-key").hidden = !showPings;
  $("no-received").hidden = received.length > 0 || showPings;
  $("no-received").textContent =
    `この${seconds / 60}分間、定期ping以外のICMPは届いていません。` +
    "ターミナルで「ping 9.9.9.9」を実行するか、下の「経路を調べる」を押すと、届いたICMPがここに現れます。";
}

// --- 定期pingの帯グラフ ---

function createStrip(target) {
  const stat = (label) => {
    const value = element("dd");
    return { value, node: element("div", {}, element("dt", { textContent: label }), value) };
  };
  const stats = { latest: stat("最新"), median: stat("中央値"), max: stat("最大"), loss: stat("ロス率") };
  const trace = element("button", { type: "button", textContent: "経路を調べる" });
  const remove = element("button", { type: "button", textContent: "外す" });
  trace.setAttribute("aria-label", `${target.host} までの経路を調べる`);
  remove.setAttribute("aria-label", `${target.host} を外す`);
  trace.addEventListener("click", () => send("POST", "/api/traces", { target_id: target.id }));
  remove.addEventListener("click", () => send("DELETE", `/api/targets/${target.id}`));

  const address = target.is_gateway ? "ルーター" : target.host === target.address ? "" : target.address;
  const chart = svg("svg", { "aria-hidden": "true" });
  const root = element(
    "div",
    { className: "strip" },
    element(
      "div",
      {},
      element("h3", { textContent: target.host }),
      element("div", { className: "address", textContent: address }),
      element("div", { className: "actions" }, trace, remove),
    ),
    chart,
    element("dl", { className: "stats" }, ...Object.values(stats).map(({ node }) => node)),
  );
  return { root, chart, stats, trace };
}

function drawStrip(chart, target, scale) {
  const { x, plotWidth } = timeScale(chart, STRIP);
  const { y } = scale;
  const lossWidth = Math.max(2, plotWidth / seconds);
  const losses = target.samples
    .filter(([, rtt]) => rtt === null)
    .map(([time]) =>
      svg("rect", {
        class: "loss",
        x: Math.max(STRIP.left, x(time) - lossWidth / 2),
        y: STRIP.lossTop,
        width: lossWidth,
        height: STRIP.lossHeight,
      }),
    );
  const last = target.samples.at(-1);
  const end = last && last[1] !== null ? [svg("circle", { class: "rtt-end", cx: x(last[0]), cy: y(last[1]), r: 5 })] : [];
  chart.replaceChildren(
    ...drawGrid(chart, STRIP, scale),
    ...losses,
    svg("path", { class: "rtt-line", d: linePath(target.samples, x, y, 2.5) }),
    ...end,
    ...drawCrosshair(chart, STRIP, STRIP.height),
  );
}

function renderStrips() {
  const { targets, trace } = snapshot;
  const ids = new Set(targets.map((target) => target.id));
  for (const [id, strip] of strips) {
    if (ids.has(id)) continue;
    strip.root.remove();
    strips.delete(id);
  }
  for (const target of targets) {
    if (strips.has(target.id)) continue;
    const strip = createStrip(target);
    strips.set(target.id, strip);
    $("strips").append(strip.root);
  }
  $("no-targets").hidden = targets.length > 0;
  $("time-axis").toggleAttribute("hidden", targets.length === 0);
  if (targets.length === 0) return;

  const rtts = targets.flatMap((target) => target.samples.map(([, rtt]) => rtt));
  const scale = rttScale(rtts, STRIP, [1]);
  const tracing = trace?.status === "running";
  for (const target of targets) {
    const { chart, stats, trace: traceButton } = strips.get(target.id);
    const show = (value) => (value === null ? "—" : formatRtt(value));
    stats.latest.value.textContent = target.sent > 0 && target.latest === null ? "ロス" : show(target.latest);
    stats.median.value.textContent = show(target.median);
    stats.max.value.textContent = show(target.max);
    const loss = target.sent > 0 ? (target.lost / target.sent) * 100 : null;
    stats.loss.value.textContent = loss === null ? "—" : `${loss > 0 && loss < 10 ? loss.toFixed(1) : Math.round(loss)}%`;
    stats.loss.node.classList.toggle("lossy", loss > 0);
    traceButton.disabled = tracing;
    drawStrip(chart, target, scale);
  }
  $("time-axis").replaceChildren(...drawTimeLabels($("time-axis"), STRIP, 14));
}

// --- 時刻を選んで値を読む ---

const isNear = (a, b) => Math.abs(a - b) <= 0.5;

const receivedTimes = () => snapshot.received.map((packet) => packet.time);
const pingTimes = () => [
  ...new Set(snapshot.targets.flatMap((target) => target.samples.map(([time]) => time))),
];

function selectTime(time, chart = null) {
  hoverTime = time;
  hoverChart = chart;
  renderCharts();
}

function tooltipList(rows) {
  const nodes = rows.flatMap(({ name, value, lost }, i) => {
    const pair = [
      element("dt", { textContent: name }),
      element("dd", { textContent: value, className: lost ? "lost" : "" }),
    ];
    for (const node of pair) node.style.setProperty("--row", i + 1);
    return pair;
  });
  return element("dl", {}, ...nodes);
}

// 同じ機器から届いた同じ種類のパケットは1行にまとめる
function summarizeReceived(packets) {
  const groups = Map.groupBy(packets, (packet) => `${packet.src} ${packet.name}`);
  const rows = [...groups].map(([name, group]) => {
    const rtts = group.map((packet) => packet.rtt_ms).filter((rtt) => rtt !== null);
    return {
      name: group.length > 1 ? `${name} ${group.length}件` : name,
      value: rtts.length > 0 ? `${formatRtt(Math.min(...rtts))} ms` : "不明",
    };
  });
  const hidden = rows.length - TOOLTIP_RECEIVED_ROWS;
  return hidden > 0
    ? [...rows.slice(0, TOOLTIP_RECEIVED_ROWS), { name: `ほか${hidden}種類`, value: "" }]
    : rows;
}

function renderTooltip() {
  const tooltip = $("tooltip");
  tooltip.hidden = hoverTime === null;
  if (tooltip.hidden) return;

  const sections = [];
  const received = summarizeReceived(snapshot.received.filter(({ time }) => isNear(time, hoverTime)));
  if (received.length > 0) sections.push(["受信したICMP", received]);
  const onReceivedChart = $("received-chart").contains(hoverChart);
  if (snapshot.targets.length > 0 && !(onReceivedChart && $("hide-pings").checked)) {
    const targets = snapshot.targets.map((target) => {
      const sample = target.samples.find(([time]) => isNear(time, hoverTime));
      const lost = sample?.[1] === null;
      return { name: target.host, value: !sample ? "—" : lost ? "ロス" : `${formatRtt(sample[1])} ms`, lost };
    });
    sections.push(["定期ping", targets]);
  }
  tooltip.replaceChildren(
    element("div", { textContent: formatTime(hoverTime) }),
    ...sections.flatMap(([heading, rows]) => [
      element("div", { className: "tooltip-heading", textContent: heading }),
      tooltipList(rows),
    ]),
  );

  const box = hoverChart.getBoundingClientRect();
  const x = box.left + timeScale(hoverChart, onReceivedChart ? RECEIVED : STRIP).x(hoverTime);
  const fitsRight = x + 16 + tooltip.offsetWidth < window.innerWidth;
  tooltip.style.left = `${Math.max(8, fitsRight ? x + 16 : x - 16 - tooltip.offsetWidth)}px`;
  tooltip.style.top = `${Math.max(8, box.top)}px`;
}

function enableTimeSelection(container, layout, findTimes) {
  container.addEventListener("pointermove", (event) => {
    if (!snapshot) return;
    const chart = event.target.closest("svg");
    const times = findTimes();
    if (!chart || times.length === 0) return selectTime(null);
    const pointed = timeScale(chart, layout).time(event.clientX - chart.getBoundingClientRect().left);
    selectTime(times.reduce((a, b) => (Math.abs(b - pointed) < Math.abs(a - pointed) ? b : a)), chart);
  });
  container.addEventListener("pointerleave", () => snapshot && selectTime(null));
  container.addEventListener("blur", () => snapshot && selectTime(null));
  container.addEventListener("keydown", (event) => {
    if (event.target !== container || !snapshot) return;
    if (event.key === "Escape") return selectTime(null);
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    const times = findTimes().sort((a, b) => a - b);
    // ほぼ同時に届いたパケットは1つの時刻として読めるため、まとめて飛ばす
    const next =
      event.key === "ArrowLeft"
        ? times.findLast((time) => hoverTime === null || (time < hoverTime && !isNear(time, hoverTime)))
        : times.find((time) => hoverTime !== null && time > hoverTime && !isNear(time, hoverTime));
    if (next !== undefined) selectTime(next, container.querySelector("svg"));
  });
}

function renderCharts() {
  renderReceived();
  renderStrips();
  renderTooltip();
}

// --- 経路 ---

function describeTrace({ host, address, status, hops }) {
  const name = host === address ? host : `${host} (${address})`;
  return {
    running: `${name} までの経路を調べています。`,
    reached: `${name} まで${hops.length}ホップで届きました。`,
    unreachable: `${name} には到達できないと、途中の機器から通知がありました。`,
    silent: `応答のない機器が続いたため、${hops.length}ホップで終了しました。`,
    too_far: `${hops.length}ホップ以内に ${name} へ届きませんでした。`,
    failed: `${name} までの経路を調べられませんでした。もう一度実行してください。`,
  }[status];
}

function renderTrace() {
  const { trace } = snapshot;
  if (!trace) return;
  $("trace-summary").textContent = describeTrace(trace);
  $("trace-note").hidden = !trace.hops.some((hop) => hop.address);

  const longest = Math.max(...trace.hops.map((hop) => hop.rtt_ms ?? 0));
  const row = (className, ttl, place, ...rest) =>
    element(
      "li",
      { className },
      element("span", { className: "ttl", textContent: ttl }),
      element("span", { className: "rail" }),
      element("span", { className: "place" }, ...place),
      ...rest,
    );
  const rows = trace.hops.map((hop) => {
    if (!hop.address) return row("silent", hop.ttl, ["応答なし"]);
    const bar = element("span", { className: "bar" });
    bar.style.width = `${(hop.rtt_ms / longest) * 100}%`;
    const place = hop.name ? [hop.name, element("small", { textContent: hop.address })] : [hop.address];
    return row("", hop.ttl, place, bar, element("span", { className: "rtt", textContent: `${formatRtt(hop.rtt_ms)} ms` }));
  });
  $("hops").replaceChildren(row("origin", "", ["このコンピューター"]), ...rows);
}

// --- 受信パケット ---

// コードの意味はIPのバージョンによって違う
const UNREACHABLE_REASONS = {
  4: {
    0: "ネットワークに到達不能",
    1: "ホストに到達不能",
    3: "ポートが閉じている",
    4: "分割が必要",
    13: "管理者が通信を禁止",
  },
  6: {
    0: "宛先への経路がない",
    1: "管理者が通信を禁止",
    3: "アドレスに到達不能",
    4: "ポートが閉じている",
  },
};
const ICMPV6_MEANINGS = {
  2: "パケットが大きすぎる",
  133: "ルーターを探す問い合わせ",
  134: "ルーターからの案内",
  135: "近くの機器を探す問い合わせ",
  136: "近くの機器からの返答",
};

function describePacket(packet) {
  const { version, kind, type, code, identifier, sequence } = packet;
  const about = packet.original_dst ? `(${packet.original_dst} 宛て)` : "";
  switch (kind) {
    case "echo_reply":
      return packet.is_ping ? `定期pingへの応答 seq=${sequence}` : `pingへの応答 id=${identifier} seq=${sequence}`;
    case "echo_request":
      return packet.is_ping ? `定期pingの要求 seq=${sequence}` : `pingの要求 id=${identifier} seq=${sequence}`;
    case "unreachable":
      return `${UNREACHABLE_REASONS[version][code] ?? `到達不能 コード${code}`}${about}`;
    case "time_exceeded":
      return `${code === 0 ? "TTL切れ" : "断片の組み立てが時間切れ"}${about}`;
    default:
      return (version === 6 && ICMPV6_MEANINGS[type]) || `タイプ${type} コード${code}`;
  }
}

function renderPackets() {
  const { packets } = snapshot;
  $("packets").replaceChildren(
    ...packets.map((packet) =>
      element(
        "tr",
        { className: `${packet.kind === "unreachable" ? "error" : ""} ${packet.is_ping ? "routine" : ""}` },
        element("td", { textContent: formatTime(packet.time) }),
        element("td", { textContent: packet.src }),
        element("td", { textContent: packet.name }),
        element("td", { textContent: describePacket(packet) }),
        element("td", { className: "number", textContent: packet.rtt_ms === null ? "—" : formatRtt(packet.rtt_ms) }),
        element("td", { className: "number", textContent: packet.ttl }),
        element("td", { className: "number", textContent: packet.length }),
      ),
    ),
  );
  $("no-packets").hidden = packets.length > 0;
}

// --- サーバーとのやり取り ---

function render() {
  if (hoverTime !== null && hoverTime < snapshot.now - seconds) hoverTime = null;
  renderCharts();
  pulseAfter = Infinity; // カーソル移動による再描画では、強調を繰り返さない
  renderTrace();
  renderPackets();
}

async function refresh() {
  const pings = $("hide-pings").checked ? "hide" : "show";
  const requested = seconds;
  try {
    const response = await fetch(`/api/state?seconds=${requested}&pings=${pings}`);
    if (!response.ok) throw new Error(response.statusText);
    const latest = await response.json();
    if (requested !== seconds) return; // 待っている間に範囲が切り替わった
    if (snapshot) pulseAfter = Math.max(snapshot.now, latest.now - 3);
    snapshot = latest;
    $("connection").textContent = "";
  } catch {
    $("connection").textContent =
      "サーバーに接続できません。app.pyが動いているか確認してください。接続できると自動で再開します。";
    return;
  }
  render();
}

async function send(method, url, body) {
  $("message").textContent = "";
  try {
    const response = await fetch(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: body && JSON.stringify(body),
    });
    if (!response.ok) {
      const { error } = await response.json();
      $("message").textContent = error;
      return false;
    }
  } catch {
    $("message").textContent = "サーバーに接続できないため、実行できませんでした。";
    return false;
  }
  setFrozen(false);
  await refresh();
  return true;
}

function setFrozen(value) {
  frozen = value;
  $("freeze").setAttribute("aria-pressed", String(value));
}

$("freeze").addEventListener("click", () => {
  setFrozen(!frozen);
  if (!frozen) refresh();
});
for (const radio of document.querySelectorAll("input[name=seconds]")) {
  radio.addEventListener("change", () => {
    seconds = Number(radio.value);
    setFrozen(false);
    refresh();
  });
}
$("hide-pings").addEventListener("change", () => {
  setFrozen(false);
  refresh();
});
$("add-target").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector("button");
  button.disabled = true;
  if (await send("POST", "/api/targets", { host: form.host.value, version: form.version.value })) form.reset();
  button.disabled = false;
});
enableTimeSelection($("received-chart"), RECEIVED, () =>
  $("hide-pings").checked ? receivedTimes() : [...receivedTimes(), ...pingTimes()],
);
enableTimeSelection($("strips"), STRIP, pingTimes);
const resizeObserver = new ResizeObserver(() => snapshot && renderCharts());
resizeObserver.observe($("received-chart"));
resizeObserver.observe($("strips"));
createLegend();

async function poll() {
  if (!frozen) await refresh();
  setTimeout(poll, POLL_INTERVAL);
}
// 再読み込み時にブラウザーが復元した選択に合わせる
seconds = Number(document.querySelector("input[name=seconds]:checked").value);
poll();
