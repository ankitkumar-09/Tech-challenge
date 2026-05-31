/**
 * Store Intelligence — Live Dashboard Controller
 *
 * Connects to the Store Intelligence API via HTTP polling and WebSocket,
 * rendering real-time KPIs, funnel, heatmap, anomalies, and event feed.
 */

const API_BASE = window.location.hostname === '' || window.location.protocol === 'file:'
    ? 'http://localhost:8000'
    : `${window.location.protocol}//${window.location.hostname}:8000`;

const WS_URL = API_BASE.replace('http', 'ws') + '/ws/dashboard';

const POLL_INTERVAL_MS = 3000;   // HTTP poll every 3s
const RECONNECT_DELAY_MS = 5000; // WebSocket reconnect delay
const MAX_FEED_ITEMS = 50;

// ── State ────────────────────────────────────────────────────────────────

let currentStoreId = 'STORE_BLR_002';
let ws = null;
let pollTimer = null;
let prevMetrics = null;
let eventFeedItems = [];

// ── DOM Helpers ──────────────────────────────────────────────────────────

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => document.querySelectorAll(sel);

function animateValue(el, newText) {
    if (el.textContent !== newText) {
        el.textContent = newText;
        el.classList.remove('value-updated');
        void el.offsetWidth; // force reflow
        el.classList.add('value-updated');
    }
}

function setTrend(trendEl, current, previous) {
    if (previous == null || current === previous) {
        trendEl.textContent = '';
        trendEl.className = 'kpi-trend';
        return;
    }
    const isUp = current > previous;
    trendEl.textContent = isUp ? '▲' : '▼';
    trendEl.className = `kpi-trend ${isUp ? 'up' : 'down'}`;
}

function setConnectionStatus(status) {
    const el = $('#connectionStatus');
    el.className = `connection-status ${status}`;
    const text = el.querySelector('.status-text');
    const labels = { connected: 'Connected', disconnected: 'Disconnected', connecting: 'Connecting...' };
    text.textContent = labels[status] || status;
}

// ── API Fetchers ─────────────────────────────────────────────────────────

async function fetchJSON(path) {
    try {
        const resp = await fetch(`${API_BASE}${path}`);
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        return await resp.json();
    } catch (err) {
        console.warn(`Fetch error ${path}:`, err.message);
        return null;
    }
}

// ── KPI Updaters ─────────────────────────────────────────────────────────

async function updateMetrics() {
    const data = await fetchJSON(`/stores/${currentStoreId}/metrics`);
    if (!data) return;

    animateValue($('#visitorCount'), String(data.unique_visitors ?? 0));
    animateValue($('#staffCount'), String(data.staff_count ?? 0));
    animateValue($('#conversionRate'), `${((data.conversion_rate ?? 0) * 100).toFixed(1)}%`);
    animateValue($('#queueDepth'), String(data.current_queue_depth ?? 0));
    animateValue($('#abandonRate'), `${((data.abandonment_rate ?? 0) * 100).toFixed(1)}%`);

    if (prevMetrics) {
        setTrend($('#visitorTrend'), data.unique_visitors, prevMetrics.unique_visitors);
        setTrend($('#staffTrend'), data.staff_count, prevMetrics.staff_count);
        setTrend($('#conversionTrend'), data.conversion_rate, prevMetrics.conversion_rate);
        setTrend($('#queueTrend'), data.current_queue_depth, prevMetrics.current_queue_depth);
        setTrend($('#abandonTrend'), data.abandonment_rate, prevMetrics.abandonment_rate);
    }

    // Dwell chart
    if (data.avg_dwell_by_zone && typeof data.avg_dwell_by_zone === 'object') {
        renderDwellChart(data.avg_dwell_by_zone);
    }

    prevMetrics = data;
    $('#lastUpdate').textContent = `Updated ${new Date().toLocaleTimeString()}`;
}

async function updateFunnel() {
    const data = await fetchJSON(`/stores/${currentStoreId}/funnel`);
    if (!data || !data.stages) return;

    const stageMap = {};
    data.stages.forEach(s => { stageMap[s.stage] = s; });

    const maxCount = Math.max(1, ...data.stages.map(s => s.count));

    const stages = [
        { key: 'Entry', barId: 'funnelEntry', countId: 'funnelEntryCount' },
        { key: 'Zone Visit', barId: 'funnelZone', countId: 'funnelZoneCount' },
        { key: 'Billing Queue', barId: 'funnelBilling', countId: 'funnelBillingCount' },
        { key: 'Purchase', barId: 'funnelPurchase', countId: 'funnelPurchaseCount' },
    ];

    stages.forEach((s, i) => {
        const stageData = stageMap[s.key];
        const count = stageData?.count ?? 0;
        const pct = (count / maxCount * 100).toFixed(0);

        const bar = $(`#${s.barId}`);
        if (bar) bar.style.width = `${pct}%`;

        const countEl = $(`#${s.countId}`);
        if (countEl) animateValue(countEl, String(count));

        // Drop-off arrows
        if (i > 0) {
            const dropEl = $(`#dropoff${i}`);
            if (dropEl && stageData) {
                const dropPct = stageData.drop_off_pct ?? 0;
                dropEl.textContent = dropPct > 0 ? `↓ ${dropPct.toFixed(0)}% drop` : '';
            }
        }
    });

    $('#funnelSessions').textContent = `${data.total_sessions ?? 0} sessions`;
}

async function updateHeatmap() {
    const data = await fetchJSON(`/stores/${currentStoreId}/heatmap`);
    if (!data || !data.zones) return;

    const grid = $('#heatmapGrid');
    grid.innerHTML = '';

    if (data.zones.length === 0) {
        grid.innerHTML = '<div class="empty-state"><p>No zone data yet</p></div>';
        return;
    }

    data.zones.forEach(zone => {
        const intensity = zone.intensity ?? 0;
        const color = getHeatColor(intensity);

        const el = document.createElement('div');
        el.className = 'heatmap-zone';
        el.style.background = color;
        el.innerHTML = `
            <span class="zone-name">${zone.zone_id.replace(/_/g, ' ')}</span>
            <span class="zone-visits">${zone.visit_count}</span>
            <span class="zone-dwell">${formatDwell(zone.avg_dwell_ms)}</span>
        `;
        grid.appendChild(el);
    });

    const hasLow = data.zones.some(z => z.data_confidence === 'low');
    $('#heatmapConfidence').textContent = hasLow ? '⚠ Low confidence' : '✓ High confidence';
    $('#heatmapConfidence').style.color = hasLow ? '#f59e0b' : '#10b981';
}

async function updateAnomalies() {
    const data = await fetchJSON(`/stores/${currentStoreId}/anomalies`);
    if (!data || !data.anomalies) return;

    const list = $('#anomalyList');
    const count = data.anomalies.length;
    $('#anomalyCount').textContent = String(count);

    if (count === 0) {
        list.innerHTML = `
            <div class="empty-state">
                <svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" opacity="0.3">
                    <path d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z"/>
                </svg>
                <p>No anomalies detected</p>
            </div>`;
        return;
    }

    list.innerHTML = data.anomalies.map(a => `
        <div class="anomaly-item">
            <div class="anomaly-severity ${a.severity}"></div>
            <div class="anomaly-text">
                <div class="anomaly-type">${a.anomaly_type.replace(/_/g, ' ')}</div>
                <div class="anomaly-desc">${a.description}</div>
                <div class="anomaly-action">💡 ${a.suggested_action}</div>
            </div>
        </div>
    `).join('');
}

async function updateHealth() {
    const data = await fetchJSON('/health');
    if (!data) {
        $('#healthStatus').textContent = '❌ API unreachable';
        return;
    }

    const warnings = (data.warnings || []).length;
    if (data.status === 'healthy' && warnings === 0) {
        $('#healthStatus').textContent = '✓ API healthy';
        $('#healthStatus').style.color = '#10b981';
    } else if (data.status === 'degraded' || warnings > 0) {
        $('#healthStatus').textContent = `⚠ ${warnings} warning(s)`;
        $('#healthStatus').style.color = '#f59e0b';
    } else {
        $('#healthStatus').textContent = '❌ Unhealthy';
        $('#healthStatus').style.color = '#f43f5e';
    }
}

// ── Chart Renderers ──────────────────────────────────────────────────────

function renderDwellChart(dwellByZone) {
    const chart = $('#dwellChart');
    chart.innerHTML = '';

    const entries = Object.entries(dwellByZone);
    if (entries.length === 0) {
        chart.innerHTML = '<div class="empty-state"><p>No dwell data</p></div>';
        return;
    }

    const maxDwell = Math.max(1, ...entries.map(([, v]) => v));
    const colors = ['#3b82f6', '#8b5cf6', '#06b6d4', '#10b981', '#f59e0b', '#f43f5e', '#f97316'];

    entries.forEach(([zone, dwell], i) => {
        const pct = (dwell / maxDwell * 100).toFixed(0);
        const color = colors[i % colors.length];
        const label = formatDwell(dwell);

        const container = document.createElement('div');
        container.className = 'dwell-bar-container';
        container.innerHTML = `
            <div class="dwell-bar-wrapper">
                <div class="dwell-bar" style="height: ${pct}%; background: ${color}" data-value="${label}"></div>
            </div>
            <span class="dwell-zone-label">${zone.replace(/_/g, ' ')}</span>
        `;
        chart.appendChild(container);
    });
}

// ── Utility ──────────────────────────────────────────────────────────────

function getHeatColor(intensity) {
    // Map 0-100 to a color gradient (dark blue → purple → red)
    const t = intensity / 100;
    if (t < 0.33) {
        return `rgba(59, 130, 246, ${0.05 + t * 0.3})`;
    } else if (t < 0.66) {
        const u = (t - 0.33) / 0.33;
        return `rgba(${59 + u * 80}, ${130 - u * 60}, ${246 - u * 100}, ${0.15 + u * 0.2})`;
    } else {
        const u = (t - 0.66) / 0.34;
        return `rgba(${139 + u * 105}, ${70 - u * 40}, ${146 - u * 52}, ${0.35 + u * 0.3})`;
    }
}

function formatDwell(ms) {
    if (!ms || ms <= 0) return '0s';
    const sec = ms / 1000;
    if (sec < 60) return `${sec.toFixed(0)}s`;
    const min = Math.floor(sec / 60);
    const rem = Math.round(sec % 60);
    return `${min}m ${rem}s`;
}

// ── WebSocket ────────────────────────────────────────────────────────────

function connectWebSocket() {
    try {
        ws = new WebSocket(WS_URL);

        ws.onopen = () => {
            setConnectionStatus('connected');
            console.log('WebSocket connected');
        };

        ws.onclose = () => {
            setConnectionStatus('disconnected');
            console.log('WebSocket disconnected, reconnecting...');
            setTimeout(connectWebSocket, RECONNECT_DELAY_MS);
        };

        ws.onerror = (err) => {
            console.warn('WebSocket error:', err);
        };

        ws.onmessage = (event) => {
            try {
                const data = JSON.parse(event.data);
                if (data.type === 'events_ingested') {
                    // New events arrived — refresh all panels
                    refreshAll();
                    // Add to event feed
                    if (data.events) {
                        data.events.forEach(addEventToFeed);
                    }
                } else if (data.type === 'pong') {
                    // Keepalive
                }
            } catch (e) {
                // Non-JSON message
            }
        };
    } catch (err) {
        console.warn('WebSocket connection failed:', err);
        setConnectionStatus('disconnected');
        setTimeout(connectWebSocket, RECONNECT_DELAY_MS);
    }
}

function addEventToFeed(event) {
    const feed = $('#eventFeed');
    // Remove empty state
    const empty = feed.querySelector('.empty-state');
    if (empty) empty.remove();

    const time = event.timestamp
        ? new Date(event.timestamp).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
        : '--:--';

    const detail = event.zone_id ? `Zone: ${event.zone_id}` : (event.visitor_id || '');

    const el = document.createElement('div');
    el.className = 'event-item';
    el.innerHTML = `
        <div class="event-dot ${event.event_type}"></div>
        <span class="event-time">${time}</span>
        <span class="event-type ${event.event_type}">${event.event_type}</span>
        <span class="event-detail">${detail}</span>
    `;

    feed.insertBefore(el, feed.firstChild);

    // Limit feed size
    eventFeedItems.push(el);
    while (eventFeedItems.length > MAX_FEED_ITEMS) {
        const old = eventFeedItems.shift();
        old.remove();
    }

    // Update event rate badge
    const rate = eventFeedItems.length;
    $('#eventRate').textContent = `${Math.min(rate, 99)}+ events`;
}

// ── Polling ──────────────────────────────────────────────────────────────

async function refreshAll() {
    await Promise.allSettled([
        updateMetrics(),
        updateFunnel(),
        updateHeatmap(),
        updateAnomalies(),
        updateHealth(),
    ]);
}

function startPolling() {
    // Initial load
    refreshAll();

    // Poll periodically
    pollTimer = setInterval(refreshAll, POLL_INTERVAL_MS);
}

// ── Init ─────────────────────────────────────────────────────────────────

document.addEventListener('DOMContentLoaded', () => {
    // Store selector
    $('#storeSelect').addEventListener('change', (e) => {
        currentStoreId = e.target.value;
        prevMetrics = null;
        refreshAll();
    });

    // Start
    setConnectionStatus('connecting');
    startPolling();
    connectWebSocket();
});
