'use strict';

const byId = id => document.getElementById(id);
const stockSelect = byId('stock');
const dateSelect = byId('date');
const chart = byId('plot');
const money = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const unitPrice = new Intl.NumberFormat('en-US', { maximumFractionDigits: 5, minimumFractionDigits: 2 });
const clock = new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit', timeZone: 'UTC' });
const sources = { helper: 'Torn Helper', short_ml: 'Short-term ML', long_ml: 'Long-term ML' };
const quoteTime = timestamp => clock.format(new Date(timestamp * 1000));
let snapshot;
let selectedDate = '';
let requestNumber = 0;

function options(select, values, active) {
  select.replaceChildren(...values.map(([value, label]) => new Option(label, value)));
  select.value = String(active ?? '');
}

async function refresh() {
  const request = ++requestNumber;
  const query = new URLSearchParams({ stock: stockSelect.value || '1' });
  if (selectedDate) query.set('date', selectedDate);
  try {
    const response = await fetch('/api/dashboard?' + query);
    if (!response.ok) throw new Error('Dashboard unavailable');
    const result = await response.json();
    if (request !== requestNumber) return;
    snapshot = result;
    render();
  } catch {
    if (request === requestNumber) byId('status').textContent = 'Could not load the ledger. Retrying automatically.';
  }
}

function render() {
  const { stock, cash, dates, day, reports, ticks, trades, history, history_error: historyError, last_poll: poll } = snapshot;
  const today = new Date().toISOString().slice(0, 10);
  const follow = ['', day && dates.length ? `Latest · ${day}` : 'Latest available'];
  if (!stockSelect.options.length) {
    for (let index = 0; index < snapshot.symbols.length; index += 2) {
      const group = document.createElement('optgroup');
      group.label = 'DB' + (index / 2 + 1);
      for (const [offset, name] of snapshot.symbols.slice(index, index + 2).entries()) {
        group.append(new Option(name, index + offset + 1));
      }
      stockSelect.append(group);
    }
  }
  stockSelect.value = String(stock);
  options(dateSelect, [follow, ...dates.map(date => [date, date])], selectedDate);
  dateSelect.disabled = dates.length === 0;
  byId('balance').textContent = money.format(cash);
  byId('status').textContent = poll
    ? `Paper trading · Last check ${new Date(poll.at * 1000).toISOString().slice(0, 10)} ${quoteTime(poll.at)} UTC${poll.errors === '[]' ? '' : ' · Some feeds unavailable'}`
    : 'Paper trading · Waiting for the simulator worker';
  if (historyError) byId('status').textContent += ' · Stock history temporarily unavailable';
  const chartCsv = byId('chart-csv');
  chartCsv.hidden = ticks.length === 0 && history.length === 0;
  if (!chartCsv.hidden) chartCsv.href = '/download/chart?' + new URLSearchParams({ date: day, stock });
  const csv = byId('csv');
  csv.hidden = trades.length === 0;
  if (trades.length) csv.href = '/download/trades?' + new URLSearchParams({ date: day });
  byId('reports').replaceChildren(...reports.map(ending => {
    const link = document.createElement('a');
    link.href = '/download/report/' + ending;
    link.textContent = reports.length === 1 ? 'Download daily report' : `Download report · ${quoteTime(ending)} UTC`;
    return link;
  }));
  renderSignals(ticks.at(-1), day === today);
  renderTrades(trades);
  drawChart();
}

function renderSignals(last, latestDay) {
  const stale = latestDay && last && Date.now() / 1000 - last.quote_at > 180;
  byId('signals').replaceChildren(...Object.entries(sources).map(([key, label]) => {
    const term = document.createElement('dt');
    term.textContent = label;
    const value = document.createElement('dd');
    const signal = last?.[key]?.toLowerCase();
    const display = stale ? 'Stale' : signal ? signal[0].toUpperCase() + signal.slice(1) : 'Unavailable';
    value.textContent = display;
    if (!stale && ['buy', 'sell'].includes(signal)) value.className = signal;
    const cell = document.createElement('div');
    cell.append(term, value);
    return cell;
  }));
}

function outcomeText(value) {
  return Number(value) < 0 ? `lost ${money.format(-Number(value))}` : `gained ${money.format(value)}`;
}

function renderTrades(trades) {
  byId('empty-log').hidden = trades.length > 0;
  byId('count').textContent = trades.length ? `${trades.length} ${trades.length === 1 ? 'fill' : 'fills'}` : '';
  byId('trades').replaceChildren(...trades.map(trade => {
    const isBuy = trade.side === 'buy';
    const row = document.createElement('li');
    row.className = 'trade';
    const body = document.createElement('div');
    const message = document.createElement('p');
    message.className = 'trade-message ' + trade.side;
    const shares = `${trade.shares.toLocaleString()} ${trade.shares === 1 ? 'share' : 'shares'}`;
    message.textContent = isBuy
      ? `Bought ${shares} of ${trade.stock_symbol} for ${money.format(trade.outlay)}`
      : `Sold ${shares} of ${trade.stock_symbol} and ${outcomeText(trade.pnl)}`;
    const meta = document.createElement('p');
    meta.className = 'trade-meta';
    const details = [`$${unitPrice.format(trade.price)} per share`];
    if (!isBuy) details.push(`Fee ${money.format(trade.fee)}`);
    if (isBuy && trade.closed_pnl !== null) details.push('Closed · ' + outcomeText(trade.closed_pnl));
    if (isBuy && trade.open_pnl !== null) details.push('Open P/L · ' + outcomeText(trade.open_pnl));
    details.push(trade.reason);
    meta.textContent = details.join(' · ');
    body.append(message, meta);
    const time = document.createElement('time');
    time.dateTime = new Date(trade.at * 1000).toISOString();
    time.textContent = quoteTime(trade.at);
    row.append(body, time);
    return row;
  }));
}

function svg(name, attributes, label) {
  const item = document.createElementNS('http://www.w3.org/2000/svg', name);
  for (const [key, value] of Object.entries(attributes)) item.setAttribute(key, value);
  if (label !== undefined) item.textContent = label;
  return item;
}

function markersFor(ticks, trades) {
  const markers = [];
  const previous = {};
  for (const tick of ticks) {
    for (const [key, source] of Object.entries(sources)) {
      const action = tick[key]?.toLowerCase();
      if (action !== previous[key] && ['buy', 'sell'].includes(action)) {
        markers.push({ ...tick, kind: action, type: 'signal', label: `${source} ${action} signal` });
      }
      previous[key] = action;
    }
    if (tick.dip && tick.dip !== previous.dip) {
      const recovering = tick.dip === 'recovering';
      markers.push({ ...tick, at: tick.quote_at, kind: recovering ? 'recovery' : 'dip',
        label: recovering ? 'Recovering dip' : 'Dip' });
    }
    previous.dip = tick.dip;
  }
  return markers.concat(trades.map(fill => ({ ...fill, at: fill.quote_at, kind: fill.side,
    type: 'fill', label: `${fill.side === 'buy' ? 'Bought' : 'Sold'} ${fill.shares.toLocaleString()} shares · ${fill.reason}` })));
}

function drawChart() {
  if (!snapshot) return;
  const { ticks, stock, trades } = snapshot;
  const fills = trades.filter(trade => trade.stock === stock);
  const pricePoints = new Map(snapshot.history.map(point => [point.quote_at, Number(point.price)]));
  for (const tick of ticks) pricePoints.set(tick.quote_at, Number(tick.price));
  for (const fill of fills) pricePoints.set(fill.quote_at, Number(fill.price));
  const points = [...pricePoints.entries()].sort((a, b) => a[0] - b[0]);
  chart.replaceChildren();
  byId('empty-chart').hidden = points.length > 0;
  byId('marker-detail').textContent = '';
  byId('price').textContent = points.length ? '$' + unitPrice.format(points.at(-1)[1]) : '—';
  const change = byId('change');
  change.textContent = '';
  if (!points.length) return;
  const delta = (points.at(-1)[1] / points[0][1] - 1) * 100;
  if (points.length > 1) {
    change.textContent = `${delta >= 0 ? '+' : ''}${delta.toFixed(3)}%`;
    change.className = delta >= 0 ? 'buy' : 'sell';
  }

  const width = chart.clientWidth;
  const height = chart.clientHeight;
  if (!width || !height) return;
  chart.setAttribute('viewBox', `0 0 ${width} ${height}`);
  const markers = markersFor(ticks, fills);
  const firstTime = Math.min(points[0][0], ...markers.map(marker => marker.at));
  const lastTime = Math.max(points.at(-1)[0], firstTime + 60, ...markers.map(marker => marker.at));
  const prices = points.map(([, price]) => price);
  const min = Math.min(...prices);
  const max = Math.max(...prices);
  const margin = (max - min) * .16 || min * .001;
  const left = 74;
  const right = width - 16;
  const top = 20;
  const bottom = height - 25;
  const x = at => left + (at - firstTime) / (lastTime - firstTime) * (right - left);
  const y = price => bottom - (price - min + margin) / (max - min + 2 * margin) * (bottom - top);

  for (let index = 0; index <= 4; index++) {
    const price = max + margin - index * (max - min + 2 * margin) / 4;
    const level = y(price);
    chart.append(svg('line', { x1: left, x2: right, y1: level, y2: level, class: 'grid' }));
    chart.append(svg('text', { x: left - 8, y: level + 4, class: 'axis', 'text-anchor': 'end' },
      '$' + unitPrice.format(price)));
  }
  const intervals = width < 500 ? 2 : 4;
  for (let index = 0; index <= intervals; index++) {
    const at = firstTime + index * (lastTime - firstTime) / intervals;
    const anchor = index === 0 ? 'start' : index === intervals ? 'end' : 'middle';
    chart.append(svg('text', { x: x(at), y: height - 4, class: 'axis', 'text-anchor': anchor }, quoteTime(at)));
  }

  const line = points.map(([at, price], index) =>
    `${index === 0 || at - points[index - 1][0] > 240 ? 'M' : 'L'} ${x(at)} ${y(price)}`).join(' ');
  chart.append(svg('path', { d: line, class: 'price-line' }));
  points.forEach(([at, price], index) => {
    const disconnectedBefore = !points[index - 1] || at - points[index - 1][0] > 240;
    const disconnectedAfter = !points[index + 1] || points[index + 1][0] - at > 240;
    if (disconnectedBefore && disconnectedAfter) {
      chart.append(svg('circle', { cx: x(at), cy: y(price), r: 3, class: 'price-point' }));
    }
  });

  // Merge identical visual markers while keeping the sources available in their label.
  const grouped = new Map();
  for (const marker of markers) {
    const key = [marker.at, marker.kind, marker.type].join('/');
    if (grouped.has(key)) grouped.get(key).label += ' · ' + marker.label;
    else grouped.set(key, marker);
  }
  for (const marker of grouped.values()) {
    const direction = marker.kind === 'sell' ? 1 : -1;
    const offset = marker.type === 'signal' ? 9 : marker.type === 'fill' ? 20 : 32;
    const position = Math.min(bottom - 1, Math.max(8, y(marker.price) + offset * direction));
    const label = `${quoteTime(marker.at)} UTC · ${marker.label} · $${unitPrice.format(marker.price)}`;
    const node = svg('g', { transform: `translate(${x(marker.at)} ${position})`,
      class: `marker ${marker.kind} ${marker.type || ''}`, tabindex: '0', 'aria-label': label });
    const shape = marker.kind === 'buy' ? 'M0,-6 L6,5 L-6,5 Z' : marker.kind === 'sell'
      ? 'M0,6 L6,-5 L-6,-5 Z' : 'M0,-5 L5,0 L0,5 L-5,0 Z';
    node.append(svg('title', {}, label), svg('path', { d: shape }));
    for (const event of ['pointerenter', 'focus', 'click']) {
      node.addEventListener(event, () => { byId('marker-detail').textContent = label; });
    }
    chart.append(node);
  }
}

stockSelect.addEventListener('change', refresh);
dateSelect.addEventListener('change', () => { selectedDate = dateSelect.value; refresh(); });
new ResizeObserver(drawChart).observe(chart);
refresh();
setInterval(refresh, 20000);
