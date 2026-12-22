/* Provider keys widget
 *
 * A reviewed module widget: a classic script in an opaque-origin sandboxed
 * frame. Its only network is window.OuroborosWidget.fetch, limited by the host
 * to this skill's own routes. It renders GET /api/extensions/provider_keys/snapshot
 * (schema provider_keys.snapshot/2) and asks for a refresh
 * with POST .../refresh.
 *
 * Display law: what the provider did not report is a dash, never $0; money is
 * never added across rows, pockets or sources; Ouroboros's own figures live
 * in Costs. Provider fields are rendered through textContent.
 */
(function () {
    'use strict';

    var BASE = '/api/extensions/provider_keys/';
    var BUNDLE_SETTING = 'OUROBOROS_EXTRA_CA_BUNDLE';
    var REQUEST_TIMEOUT_MS = 16000;
    var JOIN_TIMEOUT_MS = 14000;
    var JOIN_POLL_MS = 1000;
    var CLOCK_TICK_MS = 30000;
    var LOOK_AFTER_MS = [4000, 8000, 16000];

    var root = document.getElementById('root') || document.body.appendChild(document.createElement('div'));
    var snap = null;            // last good snapshot
    var loadFault = '';         // 'unreachable' keeps the last snapshot; 'closed' does not
    var result = { text: '', tone: '' };
    var pending = null;
    var look = null;            // the next check for a late answer, see lookAgain
    var stopped = false, disposed = false;
    var themeOff = null;
    var clockTimer = null;
    var openRows = Object.create(null);
    var drawFault = false;       // set only while the fallback head is drawn

    function now() { return Date.now(); }

    // ---------- style ----------
    var STYLE = [
        ':root{color-scheme:dark;--neutral-rgb:255,255,255;',
        '--text-primary:#efeff2;--text-meta:rgba(255,255,255,.7);--text-secondary:rgba(255,255,255,.58);',
        '--accent:#f45152;--accent-light:#fe7d85;--green:#2fd359;--amber:#f7cb58;--red:#ef4444;',
        '--status-ok-fg:#83e499;--status-warn-fg:#f7cb58;--status-error-fg:#fe9498;',
        '--status-warn-bg:rgba(255,255,255,.08);--status-warn-border:rgba(255,255,255,.1);',
        '--status-error-bg:rgba(255,255,255,.08);--status-error-border:rgba(255,255,255,.1);',
        '--status-neutral-fg:var(--text-meta);--status-neutral-bg:rgba(var(--neutral-rgb),.06);--status-neutral-border:rgba(var(--neutral-rgb),.12);',
        '--warn-word:var(--status-warn-fg);--error-word:var(--status-error-fg);',
        '--divider:rgba(var(--neutral-rgb),.07);--track:rgba(var(--neutral-rgb),.1);--skeleton:rgba(var(--neutral-rgb),.08);',
        '--capsule:rgba(255,255,255,.09);--capsule-hover:rgba(255,255,255,.13);--capsule-shadow:none;',
        '--tray:rgba(var(--neutral-rgb),.045);--focus:#fe7d85;',
        '--font-sans:-apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;',
        '--type-meta:12px;--type-body:14px;--line-meta:1.35;--line-body:1.5;--tap:32px}',
        ':root[data-theme=light]{color-scheme:light;--neutral-rgb:32,35,43;',
        '--text-primary:#20232b;--text-meta:#555d69;--text-secondary:#626977;',
        '--accent:#c93545;--accent-light:#bf2f40;--green:#22c55e;--amber:#f59e0b;',
        '--status-ok-fg:#176b49;--status-warn-fg:#805300;--status-error-fg:#b42332;',
        '--status-warn-bg:rgba(245,158,11,.15);--status-warn-border:rgba(245,158,11,.3);',
        '--status-error-bg:rgba(239,68,68,.12);--status-error-border:rgba(239,68,68,.3);',
        '--warn-word:var(--status-warn-fg);--error-word:var(--status-error-fg);',
        '--capsule:#fff;--capsule-hover:#f5f6f8;--capsule-shadow:0 1px 2px rgba(28,33,51,.08),0 4px 12px rgba(28,33,51,.07);',
        '--tray:rgba(var(--neutral-rgb),.035);--focus:#bf2f40}',
        '@media (pointer:coarse){:root{--tap:44px}}',
        'html,body{margin:0;background:transparent}',
        'body{font:400 var(--type-body)/var(--line-body) var(--font-sans);color:var(--text-primary);-webkit-font-smoothing:antialiased}',
        '#root{box-sizing:border-box;padding:2px 16px 16px}',
        '.pk{container-type:inline-size;display:flex;flex-direction:column;gap:14px;min-width:0}',
        '.pk *{box-sizing:border-box}',
        '.num{font-variant-numeric:tabular-nums}',
        ':focus-visible{outline:2px solid var(--focus);outline-offset:2px}',
        // head
        '.pk-head{display:flex;flex-wrap:wrap;align-items:center;gap:8px 16px}',
        '.pk-summary{display:flex;align-items:baseline;gap:8px;flex:1 1 220px;min-width:0;margin:0;font-weight:600}',
        '.pk-summary .dot{transform:translateY(-1px)}',
        '.pk-side{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-left:auto}',
        '.pk-read{font-size:var(--type-meta);line-height:var(--line-meta);color:var(--text-meta)}',
        '.pk-result{font-size:var(--type-meta);line-height:var(--line-meta);color:var(--text-meta)}',
        '.pk-result[data-tone=warn]{color:var(--warn-word)}',
        '.pk-btn{appearance:none;font:inherit;font-size:var(--type-body);color:var(--text-primary);background:var(--capsule);',
        'box-shadow:var(--capsule-shadow);border:0;border-radius:999px;min-height:max(32px,var(--tap));padding:0 14px;',
        'display:inline-flex;align-items:center;gap:8px;cursor:pointer}',
        '.pk-btn:hover{background:var(--capsule-hover)}',
        '.pk-btn[aria-disabled=true]{cursor:default}',
        '.spin{width:12px;height:12px;border-radius:50%;border:2px solid rgba(var(--neutral-rgb),.22);border-top-color:var(--text-primary);animation:pk-spin .9s linear infinite;flex:none}',
        '@keyframes pk-spin{to{transform:rotate(360deg)}}',
        '@media (prefers-reduced-motion:reduce){.spin{animation:none;border-top-color:rgba(var(--neutral-rgb),.22);border-right-color:var(--text-primary)}.sk{animation:none}}',
        // dots
        '.dot{width:7px;height:7px;border-radius:50%;flex:none;display:inline-block;background:rgba(var(--neutral-rgb),.38)}',
        '.dot[data-level=ok]{background:var(--green)}.dot[data-level=warn]{background:var(--amber)}.dot[data-level=bad]{background:var(--red)}',
        '.dot[data-level=unknown]{background:transparent;box-shadow:inset 0 0 0 1.5px rgba(var(--neutral-rgb),.45)}',
        // callout
        '.pk-callout{margin:0;padding:12px 14px;border-radius:12px;background:var(--status-neutral-bg);box-shadow:inset 0 0 0 1px var(--status-neutral-border);color:var(--text-meta);font-size:var(--type-meta);line-height:var(--line-meta)}',
        '.pk-callout b{display:block;color:var(--text-primary);font-size:var(--type-body);font-weight:600;margin-bottom:2px}',
        '.pk-callout[data-tone=bad]{background:var(--status-error-bg);box-shadow:inset 0 0 0 1px var(--status-error-border)}',
        '.pk-callout[data-tone=bad] b{color:var(--error-word)}',
        '.pk-callout[data-tone=warn]{background:var(--status-warn-bg);box-shadow:inset 0 0 0 1px var(--status-warn-border)}',
        // groups and rows
        '.pk-group{display:flex;flex-direction:column;gap:6px}',
        '.pk-group h3{margin:6px 0 0;font-size:var(--type-body);font-weight:600;line-height:1.3}',
        '.pk-rows{list-style:none;margin:0 -12px;padding:0;display:flex;flex-direction:column}',
        '.pk-row{position:relative;padding:12px;border-radius:12px;display:flex;flex-direction:column;gap:6px;min-width:0}',
        '.pk-row+.pk-row::before{content:"";position:absolute;left:12px;right:12px;top:0;height:1px;background:var(--divider)}',
        '.pk-row[data-tint]::before,.pk-row[data-tint]+.pk-row::before{display:none}',
        '.pk-row[data-tint=bad]{background:var(--status-error-bg);box-shadow:inset 0 0 0 1px var(--status-error-border)}',
        '.pk-row[data-tint=warn]{background:var(--status-warn-bg);box-shadow:inset 0 0 0 1px var(--status-warn-border)}',
        '.pk-row[data-tint]+.pk-row[data-tint]{margin-top:6px}',
        '.pk-rh{display:flex;flex-wrap:wrap;align-items:center;gap:4px 8px;min-width:0}',
        '.chip{font-size:var(--type-meta);line-height:var(--line-meta);color:var(--status-neutral-fg);background:var(--status-neutral-bg);box-shadow:inset 0 0 0 1px var(--status-neutral-border);border-radius:999px;padding:1px 8px;white-space:nowrap;flex:none}',
        '.pk-name{font-weight:600;min-width:0;flex:0 1 auto}',
        '.pk-status{display:inline-flex;align-items:center;gap:6px;margin-left:auto;font-size:var(--type-meta);line-height:var(--line-meta);color:var(--text-meta);text-align:right}',
        '.pk-status[data-level=warn] .t{color:var(--warn-word)}.pk-status[data-level=bad] .t{color:var(--error-word)}',
        '@container (max-width:440px){.pk-status{margin-left:0;flex-basis:100%;text-align:left}}',
        '.pk-limit{display:flex;flex-direction:column;gap:5px;margin-top:2px}',
        '.pk-limit+.pk-limit{margin-top:6px}',
        '.pk-ll{display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap}',
        '.pk-ll .left{font-weight:600;white-space:nowrap}',
        '.pk-ll .left[data-level=bad]{color:var(--error-word)}.pk-ll .left[data-level=warn]{color:var(--warn-word)}',
        '.bar{height:6px;border-radius:999px;background:var(--track);overflow:hidden}',
        '.bar>i{display:block;height:100%;border-radius:inherit;background:var(--accent)}',
        '.meta{margin:0;font-size:var(--type-meta);line-height:var(--line-meta);color:var(--text-meta)}',
        '.meta .lbl{color:var(--text-secondary)}',
        '.meta .v{color:var(--text-primary)}',
        '.meta .v[data-level=bad]{color:var(--error-word);font-weight:600}.meta .v[data-level=warn]{color:var(--warn-word);font-weight:600}',
        '.meta[data-tone=warn]{color:var(--warn-word)}.meta[data-tone=bad]{color:var(--error-word)}',
        '.items{display:flex;flex-wrap:wrap;column-gap:12px;row-gap:2px}',
        '.items>span{white-space:nowrap}',
        '.line-dot{display:flex;gap:6px;align-items:baseline}.line-dot .dot{transform:translateY(-1px)}',
        '.tray{margin:2px 0 0;padding:8px 10px;border-radius:10px;background:var(--tray)}',
        // skeleton
        '.sk{display:block;height:10px;border-radius:6px;background:var(--skeleton);animation:pk-pulse 1.4s ease-in-out infinite}',
        '@keyframes pk-pulse{50%{opacity:.45}}',
        // details
        '.pk-det{margin-top:2px}',
        '.pk-det>summary{list-style:none;cursor:pointer;display:inline-flex;align-items:center;gap:6px;min-height:var(--tap);font-size:var(--type-meta);color:var(--text-primary);border-radius:8px;padding:0 4px;margin:0 -4px}',
        '.pk-det>summary::-webkit-details-marker{display:none}',
        '.pk-det>summary::before{content:"";width:6px;height:6px;border-right:1.5px solid currentColor;border-bottom:1.5px solid currentColor;transform:rotate(-45deg);margin-right:2px;transition:transform .15s}',
        '.pk-det[open]>summary::before{transform:rotate(45deg) translate(-1px,-1px)}',
        '.pk-dl{margin:4px 0 0;display:grid;grid-template-columns:minmax(120px,max-content) 1fr;gap:4px 16px;font-size:var(--type-meta);line-height:var(--line-meta)}',
        '.pk-dl dt{color:var(--text-meta)}.pk-dl dd{margin:0;color:var(--text-primary);min-width:0}',
        '@container (max-width:440px){.pk-dl{grid-template-columns:1fr;gap:0}.pk-dl dd{margin-bottom:6px}}',
        '.pk-foot{display:flex;flex-direction:column;gap:4px}',
        // management-key account section
        '.pk-acct{display:flex;flex-direction:column;gap:16px}',
        '.pk-acct h4{margin:0;font-size:var(--type-body);font-weight:600;line-height:1.3}',
        '.pk-subhead{display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 10px}',
        '.pk-kpi .s{font-size:var(--type-meta);line-height:var(--line-meta);color:var(--text-secondary)}',
        '.pk-acct>.pk-rh{padding-top:6px}',
        '.pk-acct h3{margin:0;font-size:var(--type-body);font-weight:600;line-height:1.3}',
        '.pk-kpis{display:flex;flex-wrap:wrap;gap:6px 28px;align-items:baseline}',
        '.pk-kpi{display:flex;flex-direction:column;gap:1px;min-width:0}',
        '.pk-kpi .k{font-size:var(--type-meta);line-height:var(--line-meta);color:var(--text-meta)}',
        '.pk-kpi .n{font-size:16px;font-weight:600;line-height:1.3}',
        '.pk-kpi .n[data-level=bad]{color:var(--error-word)}.pk-kpi .n[data-level=warn]{color:var(--warn-word)}',
        '.pk-sub{display:flex;flex-direction:column;gap:2px}',
        '.pk-sub>.pk-subhead{margin-bottom:2px}',
        '.pk-sub .pk-row{padding:10px 12px;gap:4px}',
        '.pk-sub .pk-ll .left{font-weight:600}',
        '.pk-est{display:inline-flex;align-items:baseline;gap:6px;white-space:nowrap}',
        '.pk-est .n{font-weight:600}',
        '.pk-est .n[data-level=bad]{color:var(--error-word)}.pk-est .n[data-level=warn]{color:var(--warn-word)}',
        '.pk-name .chip{margin-left:6px;vertical-align:1px}',
        '.pk-cred{list-style:none;margin:4px 0 0;padding:0;display:grid;grid-template-columns:minmax(0,1fr) max-content max-content;gap:2px 16px;font-size:var(--type-meta);line-height:var(--line-meta)}',
        '.pk-cred li{display:contents}',
        '.pk-cred .nm{color:var(--text-primary);min-width:0;overflow-wrap:anywhere}',
        '.pk-cred .am{color:var(--text-primary);text-align:right}',
        '.pk-cred .dy{color:var(--text-meta)}',
        '.pk-cred .off{color:var(--text-meta)}',
        '.bar.thin{height:4px}',
        '@container (max-width:440px){.pk-kpis{gap:6px 20px}.pk-cred{grid-template-columns:minmax(0,1fr) max-content}.pk-cred .dy{grid-column:1/-1;margin-bottom:4px}}'
    ].join('\n');

    function installStyle() {
        if (document.getElementById('pk-style')) return;
        var s = document.createElement('style');
        s.id = 'pk-style';
        s.textContent = STYLE;
        document.head.appendChild(s);
    }

    // ---------- small helpers ----------
    function el(tag, cls, text) {
        var n = document.createElement(tag);
        if (cls) n.className = cls;
        if (text !== undefined && text !== null) n.textContent = String(text);
        return n;
    }
    function add(parent) {
        for (var i = 1; i < arguments.length; i++) {
            var c = arguments[i];
            if (c === null || c === undefined || c === false) continue;
            parent.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
        }
        return parent;
    }
    function dot(level) {
        var d = el('span', 'dot');
        d.setAttribute('data-level', level || 'unknown');
        d.setAttribute('aria-hidden', 'true');
        return d;
    }
    function isNum(x) { return typeof x === 'number' && isFinite(x); }
    function ms(iso) {
        if (!iso || typeof iso !== 'string') return null;
        var t = Date.parse(iso);
        return isFinite(t) ? t : null;
    }

    // ---------- money ----------
    var USD0 = new Intl.NumberFormat('en-US', { maximumFractionDigits: 0 });
    var USD2 = new Intl.NumberFormat('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    var USD3 = new Intl.NumberFormat('en-US', { minimumFractionDigits: 3, maximumFractionDigits: 3 });
    function usdWhole(x) { return '$' + USD0.format(x); }
    function usdCents(x) { return '$' + USD2.format(x); }
    function usdSigned(x) { return x < 0 ? '\u2212$' + USD2.format(-x) : usdCents(x); }
    // Spend on its own: round up to whole dollars from $1,000, cents below, words for a trace.
    function usd(x) {
        if (!isNum(x)) return '—';
        if (x === 0) return '$0';
        var a = Math.abs(x);
        if (a < 0.01) return 'less than $0.01';
        return a >= 1000 ? usdWhole(Math.ceil(x - 1e-9)) : usdCents(x);
    }
    // Exact for Details: cents, three decimals under a dollar.
    function usdExact(x) {
        if (!isNum(x)) return '—';
        if (x > 0 && x < 0.001) return 'less than $0.001';
        if (x !== 0 && Math.abs(x) < 1) return '$' + USD3.format(x);
        return usdCents(x);
    }
    function isWhole(x) { return isNum(x) && Math.abs(x - Math.round(x)) < 1e-9; }
    function allowance(x, remaining) {
        if (!isNum(x)) return '—';
        if (x > 0 && x < 0.01) return 'less than $0.01';
        if (remaining) x = Math.floor(x * 100 + 1e-8) / 100;
        return isWhole(x) ? usdWhole(x) : usdCents(x);
    }

    // ---------- time ----------
    var F_TIME = new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
    var F_WDAY = new Intl.DateTimeFormat('en-GB', { weekday: 'short' });
    var F_DAY = new Intl.DateTimeFormat('en-GB', { weekday: 'short', day: 'numeric', month: 'short' });
    var F_FULL = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
    var F_UTC = new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone: 'UTC' });
    function dayStart(t) { var d = new Date(t); d.setHours(0, 0, 0, 0); return d.getTime(); }
    function dayDiff(t) { return Math.round((dayStart(t) - dayStart(now())) / 86400000); }
    function clock(t) { return F_TIME.format(new Date(t)); }
    // "19:43" today, "yesterday 19:43", "Mon 16 Nov, 19:43" otherwise; the year once a date is months away.
    function when(t) {
        if (t === null) return '—';
        var d = dayDiff(t);
        if (d === 0) return clock(t);
        if (d === -1) return 'yesterday ' + clock(t);
        if (d === 1) return 'tomorrow ' + clock(t);
        if (Math.abs(d) > 180) return F_FULL.format(new Date(t));
        return F_DAY.format(new Date(t)) + ', ' + clock(t);
    }
    function ago(t) {
        if (t === null) return 'never';
        var s = Math.max(0, (now() - t) / 1000);
        if (s < 45) return 'just now';
        var m = Math.round(s / 60);
        if (m < 60) return m + ' min ago';
        var h = Math.floor(m / 60);
        if (h < 24) return h + ' h ago';
        return 'on ' + F_DAY.format(new Date(t));
    }
    function resetPhrase(t) {
        var d = dayDiff(t);
        if (d === 0) return 'resets today at ' + clock(t);
        if (d === 1) return 'resets tomorrow at ' + clock(t);
        if (d > 1 && d < 7) return 'resets ' + F_WDAY.format(new Date(t)) + ' at ' + clock(t);
        return 'resets ' + F_DAY.format(new Date(t)) + ' at ' + clock(t);
    }
    function exactWhen(t) { return F_FULL.format(new Date(t)) + ' (' + F_UTC.format(new Date(t)) + ' UTC)'; }

    // ---------- words ----------
    var PERIOD = { daily: 'Daily', weekly: 'Weekly', monthly: 'Monthly', lifetime: 'Lifetime' };
    var ENDPOINT = {
        key: 'Key limit', credits: 'Account credit', models: 'Key check', api_key: 'Key check',
        costs: 'Organization costs', usage: 'Usage report', balance: 'Balance', rate_limits: 'Rate limits'
    };
    var ERROR_REASONS = { key_rejected: 1, api_key_invalid: 1, forbidden: 1, payment_required: 1, rate_limited: 1,
        provider_error: 1, invalid_response: 1, request_timeout: 1, unreachable: 1, tls_untrusted: 1,
        ca_bundle_unreadable: 1, ca_bundle_invalid: 1, ca_bundle_der: 1, ca_bundle_changed: 1, response_cap: 1 };
    var PHASE = { deferred: 'deferred to a later refresh', unfinished: 'did not finish within this refresh',
        not_attempted: 'not attempted yet', retry_wait: 'waiting to retry' };
    var RATE_LIMIT_WORDS = 'No rate-limit figures from the free metadata read';
    function endpointName(e) { return ENDPOINT[e] || (e ? e.charAt(0).toUpperCase() + e.slice(1).replace(/_/g, ' ') : 'Reading'); }
    function rowName(r) {
        var names = [];
        (r.uses || []).forEach(function (u) {
            if (u && u.label && names.indexOf(u.label) < 0) names.push(u.label);
        });
        // A connection's own name first: it is how the owner calls the key.
        names.sort(function (a, b) {
            var ca = useSource(r, a) === 'connection', cb = useSource(r, b) === 'connection';
            return ca === cb ? 0 : (ca ? -1 : 1);
        });
        return names.length ? names.join(' · ') : (r.provider_label || 'Key');
    }
    function rowNameById(id) {
        var r = ((snap && snap.rows) || []).find(function (x) { return x && x.id === id; });
        return r ? rowName(r) : '';
    }
    function useSource(r, label) {
        for (var i = 0; i < (r.uses || []).length; i++) if (r.uses[i].label === label) return r.uses[i].source;
        return '';
    }
    function ageCutoff() {
        return ((snap && snap.refresh && snap.refresh.stale_after_s) || 1800) * 1000;
    }
    function outOfDate(t) { return t !== null && now() - t >= ageCutoff(); }
    function endpointStale(r, endpoint) {
        var m = (r.endpoints || {})[endpoint] || {};
        return m.stale === true || Boolean(m.reason) || outOfDate(ms(m.ok_at));
    }
    function endpointWaiting(r, endpoint) {
        return ['unfinished', 'deferred', 'retry_wait'].includes(((r.endpoints || {})[endpoint] || {}).phase);
    }
    function rowAged(r) {
        return outOfDate(ms(r.read && r.read.ok_at)) || Object.values(r.endpoints || {}).some(function (m) {
            return m && outOfDate(ms(m.ok_at));
        });
    }
    function rowStatus(r) {
        var s = r.status || {};
        // An idle tab can outlive the budget window in its last snapshot. Do
        // not carry an old green status (or a limit alarm) into the next one.
        var source = { low_credit: 'credits', key_disabled: 'api_key', unavailable_balance: 'balance' }[s.code];
        var budget = s.budget && r[s.budget];
        if (budget && oldWindow(budget)) return { level: 'warn', text: 'Current budget window not read' };
        if ((source && endpointStale(r, source)) || (budget && budgetStale(r, budget))) {
            return { level: 'warn', text: 'Out of date' };
        }
        if (s.level === 'ok') {
            if (visibleBudgets(r).some(function (pair) { return oldWindow(pair[1]); })) {
                return { level: 'warn', text: 'Current budget window not read' };
            }
            if ((r.read && r.read.stale) || rowAged(r)) return { level: 'warn', text: 'Out of date' };
        }
        return { level: s.level || 'unknown', text: s.text || '—' };
    }

    // ---------- network ----------
    function endRequest(request) {
        pending = null;
        clearTimeout(request.poll);
        clearTimeout(request.deadline);
        request.controller.abort();
    }

    // These are HTTP answers from the widget route, not provider statuses
    // (provider refusals are described in a successful snapshot response).
    function routeClosed(error) {
        return Boolean(error) && [401, 403, 404, 409, 410].indexOf(error.status) !== -1;
    }

    function failRequest(request, error, text) {
        if (pending !== request) return;
        endRequest(request);
        var closed = routeClosed(error);
        if (closed) snap = null;
        loadFault = closed ? 'closed' : 'unreachable';
        result = { text: closed ? '' : (text || 'Refresh result unknown'), tone: 'warn' };
        render();
    }

    async function readRoute(path, method, request, timeout) {
        var response = await window.OuroborosWidget.fetch(BASE + path, {
            method: method, timeoutMs: timeout, signal: request.controller.signal
        });
        if (!response.ok) throw Object.assign(new Error('Widget request not served'), { status: response.status });
        return response.json();
    }

    function adoptSnapshot(next, reason) {
        if (!next || !Array.isArray(next.rows)) throw new Error('Invalid snapshot');
        var closed = reason === 'access_closed' || (next.settings && next.settings.state === 'access_closed');
        snap = closed ? null : next;
        loadFault = closed ? 'closed' : '';
    }

    function describeOutcome(o, manual) {
        var words = [];
        var notes = { too_soon: 'Refresh interval not reached', waiting: 'No new reading',
            settings_unreadable: 'Settings could not be read', settings_changed: 'Settings changed during the refresh',
            no_readable_keys: 'No keys could be read' };
        if (notes[o.reason] && (manual || o.reason === 'settings_changed' || o.reason === 'settings_unreadable')) words.push(notes[o.reason]);
        if (o.succeeded) words.push(o.succeeded + (o.succeeded === 1 ? ' reading updated' : ' readings updated'));
        if (o.failed) words.push(o.failed + ' failed');
        if (o.deferred) words.push(o.deferred + ' deferred');
        if (o.unfinished) words.push(o.unfinished + ' unfinished');
        if (o.retry_wait) words.push(o.retry_wait + ' waiting to retry');
        return { text: words.join(' · '), tone: o.failed || o.deferred || o.unfinished || o.retry_wait ||
            o.reason === 'settings_changed' || o.reason === 'settings_unreadable' ? 'warn' : '' };
    }

    function waitForSnapshot(request) {
        request.poll = setTimeout(async function () {
            try {
                var next = await readRoute('snapshot', 'GET', request, 4000);
                if (pending !== request) return;
                adoptSnapshot(next);
                if (!loadFault && next.refresh && next.refresh.state === 'refreshing') waitForSnapshot(request);
                else {
                    endRequest(request);
                    // A passive GET reports the snapshot, not the other tab's counts.
                    result = loadFault ? { text: '', tone: '' } : {
                        text: next.refresh && next.refresh.state === 'idle'
                            ? 'Latest snapshot loaded · Refresh result not reported' : 'Refresh result unknown', tone: ''
                    };
                    lookAgain(0);
                }
                render();
            } catch (error) { failRequest(request, error); }
        }, JOIN_POLL_MS);
    }

    // A refresh can end before every read has. A late answer reaches the figures here only with a later snapshot,
    // and it may be an access refusal that takes older ones away. So while a read is unfinished, look at the
    // snapshot three more times. It is served from the backend's memory: no look starts a provider request.
    function endLook() {
        if (!look) return;
        clearTimeout(look.timer);
        look.controller.abort();
        look = null;
    }

    function readsUnfinished() {
        return Boolean(snap) && (snap.accounts || []).concat(snap.rows).some(function (r) {
            return r && Object.values(r.endpoints || {}).some(function (m) { return m && m.phase === 'unfinished'; });
        });
    }

    function lookAgain(turn) {
        endLook();
        if (pending || stopped || document.visibilityState === 'hidden' || turn >= LOOK_AFTER_MS.length || !readsUnfinished()) return;
        var mine = look = { controller: new AbortController(), timer: null };
        mine.timer = setTimeout(async function () {
            var next = null, fault = null;
            try { next = await readRoute('snapshot', 'GET', mine, 4000); } catch (error) { fault = error; }
            if (look !== mine) return; // a Refresh, a hidden page or the end of the card came first
            try {
                if (routeClosed(fault)) { snap = null; loadFault = 'closed'; }
                else if (!fault) adoptSnapshot(next);
                if (loadFault) result = { text: '', tone: '' };
            } catch (error) { /* an unreadable answer changes nothing: the figures shown keep their dates */ }
            render();
            lookAgain(turn + 1);
        }, LOOK_AFTER_MS[turn]);
    }

    async function refresh(manual) {
        if (pending || stopped) return;
        endLook();
        var request = pending = { controller: new AbortController(), poll: null, deadline: null };
        result = { text: '', tone: '' };
        render();
        request.deadline = setTimeout(function () { failRequest(request); }, REQUEST_TIMEOUT_MS);
        try {
            var reply = await readRoute('refresh' + (manual ? '' : '?mode=auto'), 'POST', request, REQUEST_TIMEOUT_MS);
            if (pending !== request || stopped) return;
            if (!reply || !reply.outcome || typeof reply.outcome.reason !== 'string') throw new Error('Invalid refresh result');
            var o = reply.outcome;
            adoptSnapshot(reply.snapshot, o.reason);
            if (!loadFault && o.reason === 'already_refreshing') {
                clearTimeout(request.deadline);
                request.deadline = setTimeout(function () {
                    if (pending !== request) return;
                    endRequest(request);
                    result = { text: 'Could not confirm that the other refresh finished', tone: 'warn' };
                    render();
                }, JOIN_TIMEOUT_MS);
                result = { text: 'Waiting for another refresh', tone: '' };
                waitForSnapshot(request);
            } else {
                endRequest(request);
                result = loadFault ? { text: '', tone: '' } : describeOutcome(o, manual);
                lookAgain(0);
            }
            render();
        } catch (error) { failRequest(request, error); }
    }

    // ---------- render ----------
    function render() {
        var focusKey = document.activeElement && document.activeElement.getAttribute && document.activeElement.getAttribute('data-focus');
        root.querySelectorAll('.pk-det > summary').forEach(function (summary) {
            openRows[summary.getAttribute('data-focus')] = summary.parentNode.open;
        });
        var tree;
        try {
            tree = build();
        } catch (e) {
            // A reading this version cannot draw: say so visibly, keep Refresh, try again next reading.
            tree = el('div', 'pk');
            drawFault = true;
            try { add(tree, head()); } finally { drawFault = false; }
            add(tree, callout('warn', '', 'Try Refresh, or check the provider’s own page.'));
        }
        // A clock tick that changes nothing visible keeps the drawn tree: focus, disclosures and scroll stay put.
        if (root.firstChild && root.childNodes.length === 1 && root.firstChild.outerHTML === tree.outerHTML) {
            scheduleClock();
            return;
        }
        root.replaceChildren(tree);
        if (focusKey) {
            var target = Array.from(root.querySelectorAll('[data-focus]')).find(function (node) {
                return node.getAttribute('data-focus') === focusKey;
            });
            if (target) target.focus({ preventScroll: true });
        }
        scheduleClock();
    }

    function scheduleClock() {
        clearTimeout(clockTimer);
        if (stopped || !snap || !(snap.rows.length || (snap.accounts || []).length) || document.visibilityState === 'hidden') return;
        var at = now(), delay = CLOCK_TICK_MS, cutoff = ageCutoff();
        function sooner(t) { if (t !== null && t > at) delay = Math.min(delay, t - at); }
        function expiry(iso) { var t = ms(iso); if (t !== null) sooner(t + cutoff); }
        expiry(snap.refresh && snap.refresh.last_read_at);
        (snap.accounts || []).forEach(function (a) {
            if (!a) return;
            if (a.read) expiry(a.read.ok_at);
            Object.values(a.endpoints || {}).forEach(function (m) { if (m) expiry(m.ok_at); });
        });
        snap.rows.forEach(function (r) {
            if (!r) return;
            expiry(r.read && r.read.ok_at);
            Object.values(r.endpoints || {}).forEach(function (m) { if (m) expiry(m.ok_at); });
            visibleBudgets(r).forEach(function (pair) { sooner(budgetBoundary(pair[1])); });
            (r.budgets_extra || []).forEach(function (b) { sooner(budgetBoundary(b)); });
        });
        clockTimer = setTimeout(render, delay);
    }

    function build() {
        var pk = el('div', 'pk');
        add(pk, head());
        if (!snap) {
            if (loadFault === 'closed') add(pk, callout('bad', 'Provider keys access is unavailable', 'Check that the skill is enabled and still has access in Skills.'));
            else if (loadFault) add(pk, callout('bad', 'The widget could not read its backend', 'Try Refresh when it is available.'));
            else add(pk, skeletonGroup());
            return pk;
        }
        if (loadFault) {
            var date = ms(snap.generated_at);
            add(pk, callout('warn', 'The widget could not read its backend',
                (date === null ? 'Showing the last available snapshot' : 'Showing the snapshot from ' + exactWhen(date)) +
                '. These figures were not refreshed.'));
        }
        var settings = snap.settings || {};
        var rows0 = (snap.rows || []).length;
        if (settings.state === 'settings_unreadable' || settings.state === 'access_closed') {
            add(pk, callout('bad', rows0 ? 'Settings could not be read' : '', 'The widget cannot tell which keys are configured' + (rows0 ? '; the figures below are from earlier.' : '.')));
        }
        var denied = (settings.not_granted || []).filter(Boolean);
        var deniedKeys = denied.filter(function (s) { return s !== BUNDLE_SETTING; });
        var bundleDenied = denied.indexOf(BUNDLE_SETTING) !== -1;
        if (deniedKeys.length) {
            add(pk, callout('', 'Grant ' + (deniedKeys.length === 1 ? 'this key' : 'these keys') + ' to the widget in Skills',
                deniedKeys.length + (deniedKeys.length === 1 ? ' setting is' : ' settings are') + ' not readable by Provider keys: ' + deniedKeys.join(', ') + '.'));
        }
        if (bundleDenied) {
            add(pk, callout('', '', "Provider keys can't read Extra certificate bundle. HTTPS uses the default certificates."));
        }
        var accounts = Array.isArray(snap.accounts) ? snap.accounts : [];
        var accountIds = Object.create(null);
        accounts.forEach(function (a) { if (a && a.id) accountIds[a.id] = true; });
        var allRows = snap.rows || [];
        // A regular key the account section lists by its hash is drawn there; its own card stays one click away.
        function inAccount(r) { return !!(r.shown_in_account && accountIds[r.shown_in_account]); }
        var rows = allRows.filter(function (r) { return !inAccount(r); });
        var folded = allRows.filter(inAccount);
        var model = rows.filter(function (r) { return r.group !== 'other'; });
        var other = rows.filter(function (r) { return r.group === 'other'; });
        if (!allRows.length && !accounts.length && !deniedKeys.length &&
                (settings.state === 'ok' || (settings.state === 'not_granted' && bundleDenied))) {
            add(pk, callout('', '', 'No readable keys are configured. Add a supported key in Settings → Accounts and keys.'));
        }
        var names = Object.create(null);
        allRows.forEach(function (r) { names[r.id] = rowName(r); });
        accounts.forEach(function (a) { if (a) add(pk, accountSection(a)); });
        add(pk, managementNote(settings.management));
        if (model.length) add(pk, group(accounts.length ? 'Configured keys' : '', model, names));
        if (folded.length) {
            var fg = el('section', 'pk-group');
            if (!model.length) add(fg, el('h3', '', 'Configured keys'));
            add(fg, lazyFold('folded-cards', folded.length + (folded.length === 1 ? ' configured key' : ' configured keys') +
                ' also listed in the account above', function () {
                var ul = el('ul', 'pk-rows');
                folded.forEach(function (r) { add(ul, row(r, names)); });
                return ul;
            }));
            add(pk, fg);
        }
        if (other.length) add(pk, group('Other keys', other, names));
        add(pk, foot());
        return pk;
    }

    function callout(tone, title, text) {
        var c = el('div', 'pk-callout');
        if (tone) c.setAttribute('data-tone', tone);
        add(c, title ? el('b', '', title) : null, text ? el('span', '', text) : null);
        return c;
    }

    function head() {
        var h = el('div', 'pk-head');
        var sum = el('p', 'pk-summary');
        var level = 'unknown', text = 'Reading provider keys…';
        if (drawFault) { level = 'warn'; text = 'The latest reading could not be drawn'; }
        else if (loadFault) {
            level = snap ? 'warn' : 'bad';
            text = snap ? 'Showing last available readings' : 'Provider keys could not be read';
        }
        else if (snap) {
            var s = snap.summary || {};
            var rows = (snap.rows || []).concat(Array.isArray(snap.accounts) ? snap.accounts : []);
            var anyRead = rows.some(function (r) { return r.read && r.read.ok_at; });
            var rank = { bad: 3, warn: 2, unknown: 1, ok: 0 };
            var worst = rows.reduce(function (a, r) {
                var st = r.account ? accountStatus(r) : rowStatus(r);
                return !a || rank[st.level] > rank[a.status.level] ? { row: r, status: st } : a;
            }, null);
            if (!rows.length) {
                level = s.level || 'unknown';
                text = s.text || 'No readable provider keys';
            }
            else if (!anyRead && pending) { level = 'unknown'; text = 'Reading provider keys…'; }
            else {
                level = worst.status.level;
                var original = worst.row.status || {};
                text = level === 'ok' ? 'Provider metadata read' :
                    (s.row_id === worst.row.id && s.text && original.level === level && original.text === worst.status.text
                        ? s.text : (worst.row.account || rowName(worst.row)) + ': ' + worst.status.text);
            }
        }
        add(sum, dot(level), el('span', '', text));
        add(h, sum);

        var side = el('div', 'pk-side');
        if (snap && snap.refresh) {
            var t = ms(snap.refresh.last_read_at);
            if (t !== null) {
                var read = el('span', 'pk-read', 'Last read ' + when(t) + (outOfDate(t) ? ' · out of date' : ''));
                read.title = 'Last successful reading ' + exactWhen(t);
                add(side, read);
            }
        }
        var busy = !drawFault && !!pending;
        var btn = el('button', 'pk-btn');
        btn.type = 'button';
        btn.setAttribute('data-focus', 'refresh');
        if (busy) {
            btn.setAttribute('aria-disabled', 'true');
            btn.setAttribute('aria-busy', 'true');
            add(btn, el('span', 'spin'), 'Refreshing…');
        } else {
            add(btn, 'Refresh');
        }
        btn.addEventListener('click', function () { if (!busy) refresh(true); });
        add(side, btn);
        var res = el('span', 'pk-result', result.text);
        res.setAttribute('aria-live', 'polite');
        res.setAttribute('role', 'status');
        if (result.tone) res.setAttribute('data-tone', result.tone);
        add(side, res);
        add(h, side);
        return h;
    }

    function skeletonGroup() {
        var g = el('div', 'pk-group');
        var ul = el('ul', 'pk-rows');
        for (var i = 0; i < 3; i++) {
            var li = el('li', 'pk-row');
            li.setAttribute('aria-hidden', 'true');
            var rh = el('div', 'pk-rh');
            var a = el('span', 'sk'); a.style.width = '72px'; a.style.height = '18px'; a.style.borderRadius = '999px';
            var b = el('span', 'sk'); b.style.width = (110 + i * 30) + 'px'; b.style.height = '12px';
            add(rh, a, b);
            var c = el('span', 'sk'); c.style.width = '100%'; c.style.height = '6px';
            var d = el('span', 'sk'); d.style.width = '46%';
            add(li, rh, c, d);
            add(ul, li);
        }
        add(g, ul);
        return g;
    }

    function group(title, rows, names) {
        var g = el('section', 'pk-group');
        if (title) add(g, el('h3', '', title));
        var ul = el('ul', 'pk-rows');
        rows.forEach(function (r) { add(ul, row(r, names)); });
        add(g, ul);
        return g;
    }

    function row(r, names) {
        var li = el('li', 'pk-row');
        var status = rowStatus(r), level = status.level;
        if (level === 'bad' || level === 'warn') li.setAttribute('data-tint', level);
        var reading = !(r.read && r.read.ok_at);
        var refreshing = !!(pending && r.read && r.read.refreshing);

        // head: chip, name, status
        var rh = el('div', 'pk-rh');
        add(rh, el('span', 'chip', r.provider_label || r.kind || 'Provider'), el('span', 'pk-name', names[r.id]));
        var st = el('span', 'pk-status');
        st.setAttribute('data-level', level);
        if (refreshing) add(st, el('span', 'spin'));
        else add(st, dot(level));
        add(st, el('span', 't', reading && refreshing ? 'Reading…' : status.text));
        add(rh, st);
        add(li, rh);

        if (reading && refreshing) {
            var a = el('span', 'sk'); a.style.width = '100%'; a.style.height = '6px';
            var b = el('span', 'sk'); b.style.width = '52%';
            add(li, a, b);
            return li;
        }

        var caps = visibleBudgets(r);
        caps.forEach(function (pair) { add(li, limitBlock(r, pair[0], pair[1], caps.length > 1)); });
        add(li, creditLine(r, names));
        add(li, balanceLine(r));
        add(li, spendLine(r));
        add(li, byokLine(r));
        (r.unavailable || []).forEach(function (u) { add(li, unavailableLine(r, u)); });
        add(li, staleLine(r));
        add(li, details(r, names));
        return li;
    }

    var SCOPE = { key_limit: 'Key limit', api_key: 'API key limit', member: 'Member limit',
        workspace_default_member: 'Workspace default member limit', workspace_default_key: 'Workspace default key limit' };
    function scopeWords(scope) {
        if (!scope) return 'Scope not reported';
        if (Object.hasOwn(SCOPE, scope)) return SCOPE[scope];
        var s = String(scope).replace(/_(limit|budget)$/, '').replace(/_/g, ' ');
        return s.charAt(0).toUpperCase() + s.slice(1) + ' limit';
    }
    function budgetBoundary(k) { return ms(k.resets_at) ?? ms(k.calendar_ends_at); }
    function oldWindow(k) {
        var reset = budgetBoundary(k);
        return Boolean(k.window_state) || (reset !== null && reset <= now());
    }
    function budgetStale(r, k) { return k.stale === true || endpointStale(r, 'key'); }
    function visibleBudgets(r) {
        // The backend removes true aliases before projection. Equal numbers
        // and public scopes do not identify the same budget.
        return [['key', r.key_limit], ['effective', r.effective_budget]].filter(function (pair) { return pair[1]; });
    }
    function budgetTitle(kind, k) {
        if (kind === 'effective') return 'Effective budget · ' + scopeWords(k.scope);
        return k.scope === 'key_limit' || k.scope === 'api_key' ? scopeWords(k.scope) : 'Key limit · ' + scopeWords(k.scope);
    }
    function budgetWindow(r, k, exact) {
        var bits = [PERIOD[k.interval] || 'Window not reported'];
        var t = ms(k.resets_at);
        if (t !== null) {
            bits.push(exact ? 'Provider reset: ' + exactWhen(t) :
                (t > now() ? resetPhrase(t) : 'reset ' + when(t)));
        } else if (k.calendar_ends_at) bits.push('Calendar boundary: ' + k.calendar_ends_at.slice(0, 10) + ' 00:00 UTC');
        else if (k.window_state === 'crossed') bits.push('Read crossed a UTC calendar boundary');
        else if (k.interval === 'lifetime') bits.push('Does not reset');
        else if (PERIOD[k.interval]) bits.push('Reset time not reported');
        if (oldWindow(k)) bits.push('Current window not read');
        if (budgetStale(r, k)) {
            var read = ms(((r.endpoints || {}).key || {}).ok_at);
            bits.push('Out of date' + (read === null ? '' : ' · last read ' + (exact ? exactWhen(read) : when(read))));
        }
        if (k.includes_byok === true) bits.push('counts BYOK spend');
        if (exact && k.includes_byok === false) bits.push('excludes BYOK spend');
        return bits;
    }
    function limitBlock(r, kind, k, pair) {
        var box = el('div', 'pk-limit');
        box.setAttribute('data-budget', kind);
        var named = kind === 'effective' || pair || (k.scope && k.scope !== 'key_limit' && k.scope !== 'api_key');
        if (named) add(box, add(el('p', 'meta'), el('span', 'v', budgetTitle(kind, k))));
        var ended = oldWindow(k), spent = ended ? null : k.spent_usd, left = ended ? null : k.remaining_usd;
        var cap = k.limit_usd, meta = el('p', 'meta', budgetWindow(r, k, false).join(' · '));
        if (!isNum(cap)) {
            // Only a provider's assertion is unlimited; unknown is not none.
            var label = named ? 'limit' : 'key limit';
            return add(box, add(el('p', 'meta'), el('span', 'v', k.no_limit === true ? 'No ' + label :
                label.charAt(0).toUpperCase() + label.slice(1) + ' not reported'),
                isNum(spent) ? ' · ' + usd(spent) + ' used' : '', isNum(left) ? ' · ' + usd(left) + ' left' : ''), meta);
        }
        var whole = isWhole(cap);
        var spentText = !isNum(spent) ? '—' : (!whole ? (spent > 0 && spent < 0.01 ? 'less than $0.01' : usdCents(spent)) :
            (spent > 0 && spent < 1 ? 'less than $1' : usdWhole(Math.ceil(spent))));
        var capText = whole ? usdWhole(cap) : usdCents(cap);
        var leftText;
        if (!isNum(left)) leftText = '— left';
        else if (left <= 0) leftText = 'nothing left';
        else leftText = (whole ? (left < 1 ? 'less than $1' : usdWhole(Math.floor(left))) :
            (left < 0.01 ? 'less than $0.01' : usdCents(left))) + ' left';

        var ll = el('div', 'pk-ll');
        var used = el('span', 'num', spentText + ' of ' + capText);
        var lv = el('span', 'left num', leftText);
        var share = isNum(left) && cap > 0 ? left / cap : null;
        if (!budgetStale(r, k)) {
            if (isNum(left) && left <= 0) lv.setAttribute('data-level', 'bad');
            else if (share !== null && share <= 0.2) lv.setAttribute('data-level', 'warn');
        }
        add(ll, used, lv);
        var bar = el('div', 'bar');
        bar.setAttribute('aria-hidden', 'true');
        var fill = el('i');
        var frac = isNum(spent) && cap > 0 ? Math.min(1, Math.max(0, spent / cap)) : 0;
        fill.style.width = (frac * 100).toFixed(2) + '%';
        add(bar, fill);
        add(box, ll, isNum(spent) && cap > 0 ? bar : null, meta);
        return box;
    }

    // Native-currency balances (DeepSeek): one figure per currency, never converted or added.
    var CURRENCY = { USD: '$', CNY: '\u00a5' };
    function money(x, cur) {
        if (!isNum(x)) return '\u2014';
        var sym = CURRENCY[cur];
        var small = x > 0 && x < 0.01;
        var n = (sym || '') + USD2.format(small ? 0.01 : x);
        return (small ? 'less than ' : '') + n + (cur === 'USD' ? '' : ' ' + (cur || ''));
    }
    function balanceLine(r) {
        var list = Array.isArray(r.balances) ? r.balances.filter(function (b) { return b && b.currency; }) : [];
        if (!list.length && r.is_available !== false) return null;
        var stale = endpointStale(r, 'balance');
        var p = el('p', 'meta');
        var items = el('span', 'items');
        add(items, el('span', 'lbl', 'Balance'));
        list.forEach(function (b) {
            var v = el('span', 'v num', money(b.total_balance, b.currency));
            if (!stale && isNum(b.total_balance) && b.total_balance <= 0) v.setAttribute('data-level', 'bad');
            add(items, add(el('span', 'num'), v));
        });
        if (!list.length) add(items, el('span', 'v', '\u2014'));
        add(p, items);
        if (r.is_available === false) {
            var w = el('p', 'meta', stale ? 'Last reading: balance was not available for requests' :
                'The provider reports the balance as not available for requests');
            if (!stale) w.setAttribute('data-tone', 'warn');
            return add(document.createDocumentFragment(), p, w);
        }
        return p;
    }

    // Bought credit can run out while an active grant still pays for some requests.
    var GRANT_WORDS = 'active grant credit not counted';
    function creditLine(r, names) {
        var c = r.credits;
        if (!c) return null;
        var left = c.remaining_usd, total = c.total_usd, stale = c.state === 'stale' || endpointStale(r, 'credits');
        var p = el('p', 'meta');
        add(p, el('span', 'lbl', 'Account credit '));
        var v;
        if (!isNum(left)) v = el('span', 'v num', '—');
        else {
            var txt = left < 0 ? usdSigned(left) + ', more used than bought' : left === 0 ? 'none left' : (left < 0.01 ? 'less than $0.01' : usdCents(left)) + ' left';
            v = el('span', 'v num', txt);
            var share = isNum(total) && total > 0 ? left / total : null;
            if (!stale && !c.uncounted_grants) {
                if (left <= 0.10 || (share !== null && share <= 0.02)) v.setAttribute('data-level', 'bad');
                else if (left < 1) v.setAttribute('data-level', 'warn');
            }
        }
        add(p, v);
        if (isNum(total)) add(p, el('span', 'num', ' of ' + (isWhole(total) ? usdWhole(total) : usdCents(total)) + ' bought'));
        if (c.uncounted_grants) add(p, ' · ' + GRANT_WORDS);
        var shared = (c.shared_with || []).map(function (id) { return names[id]; }).filter(Boolean);
        if (shared.length) add(p, ' · shared with ' + shared.join(', '));
        var creditFailed = (r.unavailable || []).some(function (u) { return u && u.endpoint === 'credits' && ERROR_REASONS[u.reason]; });
        var ep = (r.endpoints || {}).credits;
        var ok = ep ? ms(ep.ok_at) : null;
        if (stale && !creditFailed) {
            add(p, ' · last read ' + when(ok));
        }
        return p;
    }

    function spendLine(r) {
        var s = r.provider_spend;
        if (!s) return null;
        var p = el('p', 'meta');
        var items = el('span', 'items');
        add(items, el('span', 'lbl', (r.provider_label || 'Provider') + ' reports' + sampleDate(s.as_of)));
        [['day', s.day_usd], ['week', s.week_usd], ['month', s.month_usd]].forEach(function (pair) {
            add(items, add(el('span', 'num'), pair[0] + ' ', el('span', 'v', usd(pair[1])), spendWindow(s, pair)));
        });
        add(p, items);
        return p;
    }

    function byokLine(r) {
        var b = r.provider_spend && r.provider_spend.byok;
        if (!b) return null;
        var any = [b.day_usd, b.week_usd, b.month_usd].some(function (x) { return isNum(x) && x > 0; });
        if (!any) return null;
        var p = el('p', 'meta');
        var items = el('span', 'items');
        add(items, el('span', 'lbl', 'BYOK, billed by the upstream provider'));
        [['day', b.day_usd], ['week', b.week_usd], ['month', b.month_usd]].forEach(function (pair) {
            add(items, add(el('span', 'num'), pair[0] + ' ', el('span', 'v', usd(pair[1])), spendWindow(r.provider_spend, pair)));
        });
        add(p, items);
        return p;
    }

    function sampleDate(iso) {
        return typeof iso === 'string' ? ' · read ' + iso.slice(0, 10) + ' UTC' : '';
    }
    function spendWindow(s, pair) {
        if (!isNum(pair[1])) return '';
        var d = (s.period_start_utc || {})[pair[0].toLowerCase()];
        return d ? ' (from ' + d + ' UTC)' : ' (UTC window unclear)';
    }

    function unavailableLine(r, u) {
        if (!u || u.endpoint === 'rate_limits') return null;
        if (ERROR_REASONS[u.reason] || PHASE[u.reason]) {
            var ok = ms(u.ok_at), tried = ms(u.attempt_at);
            var p = el('p', 'meta');
            var org = u.endpoint === 'costs' || u.endpoint === 'usage';
            if (ERROR_REASONS[u.reason] && !u.scope_hint) p.setAttribute('data-tone', !org &&
                (u.reason === 'key_rejected' || u.reason === 'api_key_invalid' || u.reason === 'payment_required') ? 'bad' : 'warn');
            // The status beside the dot may already name this reason; then the line keeps only the times.
            var said = r.status && r.status.code === u.reason;
            var explanation = u.text || PHASE[u.reason] || u.reason;
            if (u.reason === 'provider_error' && isNum(u.status)) explanation += ' (HTTP ' + u.status + ')';
            var bits = [endpointName(u.endpoint) + (said && !u.scope_hint ? '' : ': ' + explanation)];
            bits.push(ok !== null ? 'last read ' + when(ok) : 'never read');
            if (tried !== null) bits.push('tried ' + when(tried));
            var retry = ms(u.retry_at);
            if (retry !== null && retry > now()) bits.push('next try after ' + when(retry));
            add(p, bits.join(' · '));
            return p;
        }
        var text = u.text || '';
        if (!text) return null;
        return el('p', 'meta', text);
    }

    function staleLine(r) {
        if (!r.read || !(r.read.stale || rowAged(r))) return null;
        var errored = (r.unavailable || []).some(function (u) { return ERROR_REASONS[u.reason]; });
        if (errored) return null; // the failed endpoint already says its last read
        var t = ms(r.read.ok_at);
        return el('p', 'meta', 'Some figures are out of date · latest successful read ' + ago(t));
    }

    function details(r, names) {
        var d = el('details', 'pk-det');
        var focusKey = 'det-' + r.id;
        if (openRows[focusKey]) d.open = true;
        var s = el('summary', '', 'Details');
        s.setAttribute('data-focus', focusKey);
        add(d, s);
        var dl = el('dl', 'pk-dl');
        function item(label, value) {
            if (value === null || value === undefined || value === '') return;
            add(dl, el('dt', '', label), el('dd', 'num', value));
        }
        function budgetDetails(label, b) {
            var ended = oldWindow(b), spent = ended ? null : b.spent_usd, left = ended ? null : b.remaining_usd;
            var bits = [];
            if (isNum(b.limit_usd)) {
                bits.push(usdExact(spent) + ' of ' + usdExact(b.limit_usd) + ' used', usdExact(left) + ' left');
            } else {
                bits.push(b.no_limit === true ? 'None (the provider reports no limit)' : 'Limit not reported');
                if (isNum(spent)) bits.push(usdExact(spent) + ' used');
                if (isNum(left)) bits.push(usdExact(left) + ' left');
            }
            item(label, bits.concat(budgetWindow(r, b, true)).join(' · '));
        }
        var caps = visibleBudgets(r);
        caps.forEach(function (pair) { budgetDetails(budgetTitle(pair[0], pair[1]), pair[1]); });
        var ps = r.provider_spend;
        var period = r.key_limit && !oldWindow(r.key_limit) && r.key_limit.includes_byok &&
            { daily: 'day', weekly: 'week', monthly: 'month' }[r.key_limit.interval];
        var field = period && ps && (ps.period_start_utc || {})[period] && period + '_usd';
        if (field && ps && isNum(ps[field]) && ps.byok && isNum(ps.byok[field])) {
            item('Same named spend interval', usdExact(ps[field]) + ' ' + (r.provider_label || 'provider') +
                ' credit · ' + usdExact(ps.byok[field]) + ' BYOK');
        }
        (Array.isArray(r.balances) ? r.balances : []).forEach(function (b) {
            if (!b || !b.currency) return;
            item('Balance (' + b.currency + ')', money(b.total_balance, b.currency) + ' total \u00b7 ' + money(b.granted_balance, b.currency) +
                ' granted \u00b7 ' + money(b.topped_up_balance, b.currency) + ' topped up');
        });
        if (r.is_available === true || r.is_available === false) item('Balance usable', r.is_available ? 'Yes' : 'No');
        (r.budgets_extra || []).forEach(function (b) {
            budgetDetails(b.label || ('Budget · ' + scopeWords(b.scope)), b);
        });
        var c = r.credits;
        if (c) {
            var cbits = [usdExact(c.used_usd) + ' used of ' + usdExact(c.total_usd) + ' bought', usdExact(c.remaining_usd) + ' left'];
            if (c.uncounted_grants) cbits.push(GRANT_WORDS);
            var sh = (c.shared_with || []).map(function (id) { return names[id]; }).filter(Boolean);
            if (sh.length) cbits.push('same account as ' + sh.join(', '));
            item('Account credit', cbits.join(' · '));
        }
        var ps2 = r.provider_spend;
        if (ps2) {
            var life = [usdExact(ps2.lifetime_usd) + ' ' + (r.provider_label || 'provider') + ' credit'];
            if (ps2.byok && isNum(ps2.byok.lifetime_usd)) life.push(usdExact(ps2.byok.lifetime_usd) + ' BYOK');
            item('Lifetime usage', life.join(' · '));
            if (ps2.byok) {
                var byok = [['Day', ps2.byok.day_usd], ['Week', ps2.byok.week_usd], ['Month', ps2.byok.month_usd]];
                // Mixed nonzero windows already make the BYOK line visible on the card.
                if (byok.some(function (p) { return p[1] === 0; }) && !byok.some(function (p) { return p[1] > 0; })) {
                    item('BYOK usage', byok.map(function (p) { return p[0] + ' ' + usdExact(p[1]) + spendWindow(ps2, p); }).join(' · '));
                }
            }
            var asOf = ms(ps2.as_of);
            if (asOf !== null) item('Spend reading', exactWhen(asOf));
        }
        var fr = r.free_requests;
        if (fr) {
            var counts = [];
            if (isNum(fr.used) || isNum(fr.limit)) counts.push((isNum(fr.used) ? USD0.format(fr.used) : '—') + ' of ' + (isNum(fr.limit) ? USD0.format(fr.limit) : '—'));
            if (isNum(fr.remaining)) counts.push(USD0.format(fr.remaining) + ' left');
            if (counts.length) {
                if (fr.interval === 'daily') counts.push('Daily' + (fr.period_start_utc ? ' from ' + fr.period_start_utc + ' UTC' : ' · UTC window unclear'));
                item('Free-model requests', counts.join(' · '));
            }
        }
        (r.facts || []).forEach(function (f) { if (f && f.label) item(f.label, f.value === null || f.value === undefined ? '—' : String(f.value)); });
        (r.unavailable || []).forEach(function (u) {
            if (!u) return;
            var parts = [u.endpoint === 'rate_limits' ? RATE_LIMIT_WORDS : (u.text || PHASE[u.reason] || u.reason || 'Not read')];
            if (isNum(u.status)) parts.push('answered ' + u.status);
            var at = ms(u.attempt_at);
            if (at !== null) parts.push('tried ' + when(at));
            var ok = ms(u.ok_at);
            if (ERROR_REASONS[u.reason]) parts.push(ok !== null ? 'last read ' + when(ok) : 'never read');
            item(endpointName(u.endpoint), parts.join(' · '));
        });
        var eps = r.endpoints || {};
        var reads = Object.keys(eps).map(function (key) {
            var m = eps[key] || {};
            var ok = ms(m.ok_at);
            var t = endpointName(key) + ': ' + (PHASE[m.phase] || (ok !== null ? 'read ' + when(ok) : 'not read'));
            if (PHASE[m.phase] && ok !== null) t += ' · last read ' + when(ok);
            if (m.phase === 'retry_wait' && m.retry_at) t += ' · after ' + when(ms(m.retry_at));
            if (isNum(m.latency_ms)) t += ' (' + Math.round(m.latency_ms) + ' ms)';
            if (m.stale || outOfDate(ok)) t += ' · out of date';
            return t;
        });
        if (reads.length) item('Read', reads.join(' · '));
        if (!dl.firstChild) return null;
        add(d, dl);
        return d;
    }

    // ---------- OpenRouter account (management key) ----------
    var ACCOUNT_READ = { credits: 'Balance', keys: 'API keys', byok: 'BYOK keys', activity: 'Spend by provider' };
    var ACCOUNT_NEXT = {
        key_expired: 'Create a new Read only management key in OpenRouter (Settings → Management keys) and replace the saved one.',
        key_rejected: 'OpenRouter does not accept this management key. Check that it was copied whole, or create a new one.',
        not_management_key: 'This setting holds a regular API key. Use a key from OpenRouter Settings → Management keys.',
        forbidden: 'Read only access is enough; check the key’s access level in OpenRouter.',
        withdrawn: 'Refresh reads what this key may still see. If that should be more, check the key’s workspace and access level in OpenRouter.'
    };
    var F_DATE = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' });
    function utcDay(iso) { return iso ? F_DATE.format(new Date(iso + 'T00:00:00Z')) : '—'; }
    // A tab left open past midnight UTC keeps its snapshot: "today" and an estimate are judged by the clock.
    function utcToday() { return new Date(now()).toISOString().slice(0, 10); }
    function dayRange(a, b) {
        if (!a || !b || a > b) return '';
        return a === b ? utcDay(a) : (a.slice(0, 7) === b.slice(0, 7) ? utcDay(a).split(' ')[0] : utcDay(a)) + '–' + utcDay(b);
    }
    function ordinal(n) {
        var v = n % 100;
        return n + (v >= 11 && v <= 13 ? 'th' : ({ 1: 'st', 2: 'nd', 3: 'rd' }[n % 10] || 'th'));
    }
    function accountStatus(a) {
        var s = a.status || {};
        if (s.level === 'ok' && ((a.read && a.read.stale) || rowAged(a))) return { level: 'warn', text: 'Out of date' };
        if (s.level === 'ok' && a.activity && (a.activity.current === false || a.activity.as_of !== utcToday())) return { level: 'warn', text: 'Out of date' };
        // Keys read on an earlier UTC day, or across midnight, are not today's figures.
        if (s.level === 'ok' && a.api_keys && !(a.period_start_utc && a.period_start_utc.day === utcToday())) return { level: 'warn', text: 'Out of date' };
        return { level: s.level || 'unknown', text: s.text || '—' };
    }
    function kpi(label, value, level, title, sub) {
        var k = el('div', 'pk-kpi');
        var n = el('span', 'n num', value);
        if (level) n.setAttribute('data-level', level);
        add(k, el('span', 'k', label), n, sub ? el('span', 's', sub) : null);
        if (title) k.title = title;
        return k;
    }
    // BYOK: the upstream provider's cost; credits: what OpenRouter charged its own credits. Two different
    // pockets, never added or subtracted. A side whose
    // every window is a reported zero is said once at the end instead of as $0 in each window.
    function zeroSide(windows, field) {
        return windows.every(function (w) { return !w || w[field] === 0; });
    }
    function spendItems(list) {
        var ws = list.map(function (x) { return x[1]; });
        var noByok = zeroSide(ws, 'byok_usd'), noBal = zeroSide(ws, 'usage_usd');
        var items = el('span', 'items');
        if (noByok && noBal) return add(el('p', 'meta'), 'No spend in these windows');
        list.forEach(function (x) {
            if (!x[1]) return;
            var bits = [];
            if (!noByok) bits.push(usd(x[1].byok_usd) + ' BYOK');
            if (!noBal) bits.push(usd(x[1].usage_usd) + ' credits');
            add(items, add(el('span', 'num'), el('span', 'lbl', x[0] + ' '), el('span', 'v', bits.join(' · '))));
        });
        if (noBal) add(items, el('span', '', 'no credits used'));
        if (noByok) add(items, el('span', '', 'no BYOK'));
        return add(el('p', 'meta'), items);
    }
    // A closed group builds its contents when first opened; an open one (kept across redraws) builds them now.
    function lazyFold(key, label, make) {
        var d = el('details', 'pk-det');
        var s = el('summary', '', label);
        s.setAttribute('data-focus', key);
        add(d, s);
        var filled = false;
        function fill() { if (!filled) { filled = true; add(d, make()); } }
        if (openRows[key]) { d.open = true; fill(); }
        d.addEventListener('toggle', function () { if (d.open) fill(); });
        return d;
    }
    function utcWeekStart(iso) {
        var d = new Date(iso + 'T00:00:00Z');
        d.setUTCDate(d.getUTCDate() - (d.getUTCDay() + 6) % 7);
        return d.toISOString().slice(0, 10);
    }
    // When a section's own reading is out of date or failed while others are fresh, say so by the section.
    function readNote(a, endpoint, label) {
        var t = ms(((a.endpoints || {})[endpoint] || {}).ok_at);
        if (t === null) return '';
        if (endpointWaiting(a, endpoint)) return label + ' last read ' + when(t) + ' · refresh incomplete';
        return endpointStale(a, endpoint) ? label + ' read ' + when(t) + ', out of date' : '';
    }
    function fold(key, label, body) {
        var d = el('details', 'pk-det');
        if (openRows[key]) d.open = true;
        var s = el('summary', '', label);
        s.setAttribute('data-focus', key);
        add(d, s, body);
        return d;
    }

    function accountSection(a) {
        var sec = el('section', 'pk-acct');
        var status = accountStatus(a);
        var refreshing = !!(pending && a.read && a.read.refreshing);
        var rh = el('div', 'pk-rh');
        add(rh, el('span', 'chip', 'OpenRouter account'), el('h3', 'pk-name', a.account || 'OpenRouter'));
        var st = el('span', 'pk-status');
        st.setAttribute('data-level', status.level);
        add(st, refreshing ? el('span', 'spin') : dot(status.level), el('span', 't', !(a.read && a.read.ok_at) && refreshing ? 'Reading…' : status.text));
        add(rh, st);
        add(sec, rh);
        if (!(a.read && a.read.ok_at) && refreshing) {
            var sk1 = el('span', 'sk'); sk1.style.width = '60%'; sk1.style.height = '18px';
            var sk2 = el('span', 'sk'); sk2.style.width = '100%';
            add(sec, sk1, sk2);
            return sec;
        }
        var next = ACCOUNT_NEXT[(a.status || {}).code];
        if (next && status.level !== 'ok') add(sec, el('p', 'meta', next)).lastChild.setAttribute('data-tone', status.level === 'bad' ? 'bad' : 'warn');
        add(sec, accountKpis(a), providerBlock(a), keysBlock(a), accountFoot(a));
        return sec;
    }

    function accountKpis(a) {
        var box = el('div', 'pk-kpis');
        var c = a.credits;
        if (c) {
            var left = c.remaining_usd, level = '';
            var cm = (a.endpoints || {}).credits || {}, read = ms(cm.ok_at);
            if (isNum(left) && !c.uncounted_grants && !endpointStale(a, 'credits') && !endpointWaiting(a, 'credits')) level = left <= 0.10 ? 'bad' : (left < 1 ? 'warn' : '');
            var sub = [];
            if (isNum(c.total_usd)) sub.push('of ' + (isWhole(c.total_usd) ? usdWhole(c.total_usd) : usdCents(c.total_usd)) + ' bought');
            if (c.uncounted_grants) sub.push(GRANT_WORDS);
            if (read !== null) sub.push(readNote(a, 'credits', 'Balance') || 'read ' + when(read));
            add(box, kpi('Credit balance', isNum(left) ? usdSigned(left) : '—', level,
                'OpenRouter credits bought minus credits used. BYOK spend is paid to the provider, not from here.' +
                (c.uncounted_grants ? ' OpenRouter also reports active grant credit, which may expire or be limited to some models or providers; it is not added here.' : ''),
                sub.join(' · ')));
        }
        var t = a.today;
        if (t) {
            var day = t.date === utcToday() ? 'today' : 'on ' + utcDay(t.date);
            var whose = t.keys + (t.keys === 1 ? ' listed key' : ' listed keys') +
                (t.complete ? '' : ', part of the account') + ' · UTC ' + utcDay(t.date);
            var tip = 'Daily fields of the keys OpenRouter lists now. Deleted keys and unread workspaces are not included.';
            add(box, kpi('BYOK ' + day, usd(t.byok_usd), '', tip, whose));
            add(box, kpi('Credits used ' + day, usd(t.usage_usd), '', tip, 'same keys'));
        }
        return box.firstChild ? box : null;
    }

    var DOUBT = {
        byok_partial: 'not every BYOK key was read',
        activity_scope: 'the spend report may cover one workspace only',
        stale: 'readings are out of date',
        refresh_incomplete: 'the spend report or BYOK list has not been refreshed',
        lagging: 'the spend report does not reach yesterday',
        name_unmatched: 'no spend under this name in the report',
        slot: 'the report does not name spend by BYOK slot (such as anthropic/2)',
        before_report: 'a renewal is older than the 30-day report',
        gap: 'the report has a gap in BYOK spend',
        since_renewal: 'the report has no day since the renewal yet',
        state_unknown: 'OpenRouter did not report whether every BYOK key is active'
    };
    function doubts(e) {
        return (e.doubts || []).map(function (d) { return DOUBT[d]; }).filter(Boolean);
    }
    function estimateWords(p, e) {
        var bits = [];
        if (!e.confident) {
            bits.push('No estimate: ' + doubts(e).join('; ') + '.');
            if ((e.doubts || []).indexOf('name_unmatched') >= 0) bits.push('BYOK keys name a provider and the report names where a request ran; when they do not match, real spend looks like none.');
            bits.push(usdCents(e.amount_usd) + ' is named in ' + e.counted + (e.counted === 1 ? ' key' : ' keys') +
                ', counted from ' + utcDay(e.since) + '.');
        } else {
            var named = usdCents(e.amount_usd) + ' named in ' + e.counted + (e.counted === 1 ? ' key' : ' keys');
            var spentText = usdCents(e.spent_usd) + ' BYOK spend in OpenRouter’s report ' + dayRange(e.since, e.through) + ' (UTC)';
            bits.push(e.remaining_usd < 0 ? 'Spend is ' + usdCents(-e.remaining_usd) + ' over the named bonus: ' + named + ', ' + spentText + '.'
                : '≈ ' + usdCents(e.remaining_usd) + ' = ' + named + ' − ' + spentText + '.');
            bits.push('Counted from ' + utcDay(e.since) + ', the earliest last renewal day named among these keys. An approximate figure that assumes each key names its own bonus: keys sharing one bonus make it too high. Spend outside OpenRouter is not counted, and BYOK dollars are OpenRouter’s calculation, not the provider’s bill.');
            if (e.unreported_from) bits.push('Spend from ' + utcDay(e.unreported_from) + ' through today is not in the report yet, so the figure leans high.');
        }
        if (e.uncounted_keys) bits.push(e.uncounted_keys + (e.uncounted_keys === 1 ? ' active key names' : ' active keys name') +
            ' no amount or no renewal day and ' + (e.uncounted_keys === 1 ? 'is' : 'are') + ' left out' +
            (e.confident ? '; spend through ' + (e.uncounted_keys === 1 ? 'it' : 'them') + ' is still subtracted, so the figure leans low.' : '.'));
        if (p.global_keys) bits.push('Whether OpenRouter lists every global BYOK key (one not tied to a workspace) here is not confirmed; a missing one would leave its bonus out.');
        bits.push(p.label + ' does not report the remaining bonus. The exact figure is in the provider’s own billing page.');
        return bits.join(' ');
    }

    function providerBlock(a) {
        var list = a.providers || [];
        var act = a.activity;
        if (!list.length && !act) {
            return null;
        }
        var box = el('div', 'pk-sub');
        var head = el('div', 'pk-subhead');
        add(head, el('h4', '', 'By provider'));
        var weekLabel = 'Week', monthLabel = 'Month';
        if (act && act.through) {
            var wk = dayRange(act.week_start, act.through), mo = dayRange(act.month_start, act.through);
            // A window that ended before today's week or month (by this tab's clock: a saved snapshot ages), or
            // starts before the report, is named by its dates. No reported day this week is not a zero.
            var todayIso = utcToday();
            var weekCur = utcWeekStart(act.through) === utcWeekStart(todayIso);
            var monthCur = act.through.slice(0, 7) === todayIso.slice(0, 7);
            if (!weekCur || act.week_cut) weekLabel = wk;
            if (!monthCur || act.month_cut) monthLabel = mo;
            add(head, el('span', 'meta', 'Completed UTC days through ' + utcDay(act.through) + ' · ' +
                (weekCur ? 'week ' + wk : 'this week: no day reported yet') + ' · ' +
                (monthCur ? 'month ' + mo : 'this month: no day reported yet') + ' · today is not in this report'));
        } else if (act) {
            add(head, el('span', 'meta', 'No activity in the last 30 completed UTC days'));
        } else {
            add(head, el('span', 'meta', 'spend not read'));
        }
        add(box, head);
        var fresh = [readNote(a, 'activity', 'Spend'), readNote(a, 'byok', 'BYOK keys')].filter(Boolean);
        if (fresh.length) add(box, el('p', 'meta', fresh.join(' · '))).lastChild.setAttribute('data-tone', 'warn');
        var notes = [];
        if (act && act.through && act.lagging) notes.push('The report ends ' + utcDay(act.through) + ', not yesterday: it lags or yesterday had no spend.');
        if (act && (act.week_cut || act.month_cut)) notes.push('The 30-day report starts ' + utcDay(act.covered_from) + '; earlier days of the ' + (act.month_cut ? 'month' : 'week') + ' are not in these figures.');
        // Read on an earlier UTC day, or its spend or BYOK reading aged out on this open tab's clock:
        // what it estimated then is not a current figure.
        var live = !!act && act.as_of === utcToday() && !endpointStale(a, 'activity') && !endpointStale(a, 'byok');
        if (act && act.scope === 'workspace') notes.push('Spend covers this key’s workspace only.');
        else if (act && act.scope === 'unconfirmed') notes.push('Whether spend covers the whole account is not confirmed.');
        var bs = a.byok_scope;
        if (bs && bs.words) notes.push('BYOK keys: ' + bs.words + '.' + nextRead(a, 'byok'));
        if (notes.length) add(box, el('p', 'meta', notes.join(' '))).lastChild.setAttribute('data-tone', 'warn');
        var ul = el('ul', 'pk-rows');
        list.forEach(function (p) {
            var li = el('li', 'pk-row');
            var ll = el('div', 'pk-ll');
            add(ll, el('span', 'pk-name', p.label));
            var e = p.estimate && p.estimate.confident && !live
                ? Object.assign({}, p.estimate, { confident: false, doubts: (p.estimate.doubts || []).concat('stale') }) : p.estimate;
            var estNote = null;
            if (e && e.confident && isNum(e.remaining_usd)) {
                var est = el('span', 'pk-est');
                var n = el('span', 'n num', e.remaining_usd < 0 ? 'spend ' + usd(-e.remaining_usd) + ' over the named bonus'
                    : '≈ ' + usd(e.remaining_usd) + ' bonus left');
                if (e.remaining_usd < 0) n.setAttribute('data-level', 'warn');
                add(est, n, el('span', 'chip', 'estimate'));
                add(ll, est);
                estNote = el('p', 'meta', 'from key names · through ' + utcDay(e.through));
            } else if (e) {
                add(ll, el('span', 'meta', 'No bonus estimate: ' + (doubts(e)[0] || 'spend not readable')));
            } else if (p.credentials.length && p.disabled === p.credentials.length) {
                // Disabled keys are never counted: their names, amounts included, give no estimate.
                add(ll, el('span', 'meta', p.disabled === 1 ? 'Its BYOK key is disabled' : 'All ' + p.disabled + ' BYOK keys disabled'));
            } else if (p.state_unknown) {
                add(ll, el('span', 'meta', 'No bonus estimate: ' + DOUBT.state_unknown));
            } else if (p.credentials.length && p.without_day && !p.with_amount) {
                add(ll, el('span', 'meta', 'No renewal day in key names'));
            } else if (p.credentials.length && !p.with_amount) {
                add(ll, el('span', 'meta', 'No amounts in key names'));
            }
            add(li, ll, estNote);
            var w = p.activity;
            if (w) {
                add(li, spendItems([[weekLabel, w.week], [monthLabel, w.month]]));
            } else if (p.credentials.length && !(p.slots || []).length) {
                add(li, el('p', 'meta', 'OpenRouter named a provider this widget cannot read, so no spend is matched'));
            } else if (act && act.through && !e) {
                add(li, el('p', 'meta', 'No spend under this name in the report'));
            }
            if (p.credentials.length) {
                var counts = [p.credentials.length + (p.credentials.length === 1 ? ' BYOK key' : ' BYOK keys')];
                if (p.without_amount) counts.push(p.without_amount + ' without an amount');
                if (p.without_day) counts.push(p.without_day + ' without a renewal day');
                if (p.disabled) counts.push(p.disabled + ' disabled');
                if (p.state_unknown) counts.push(p.state_unknown + ' with no state reported');
                if (p.global_keys) counts.push(p.global_keys + ' global');
                var body = el('div');
                if (e) add(body, el('p', 'meta', estimateWords(p, e)));
                else if (p.global_keys) add(body, el('p', 'meta', 'Whether OpenRouter lists every global BYOK key (one not tied to a workspace) here is not confirmed.'));
                var cl = el('ul', 'pk-cred');
                p.credentials.forEach(function (c) {
                    var li2 = el('li');
                    var slot = c.provider && c.provider.indexOf('/') >= 0 ? ' · ' + c.provider : '';
                    var state = c.disabled ? ' · disabled' : c.disabled === false ? '' : ' · state not reported';
                    add(li2, keyName(c, 'nm' + (state ? ' off' : ''), slot + state),
                        el('span', 'am num' + (isNum(c.amount_usd) ? '' : ' off'), isNum(c.amount_usd) ? (isWhole(c.amount_usd) ? usdWhole(c.amount_usd) : usdCents(c.amount_usd)) : 'no amount'),
                        el('span', 'dy', c.renew_day ? 'renews on the ' + ordinal(c.renew_day) : (isNum(c.amount_usd) ? 'no renewal day' : '')));
                    add(cl, li2);
                });
                add(body, cl);
                add(li, fold('byok-' + a.id + '-' + p.label, counts.join(' · '), body));
            }
            add(ul, li);
        });
        if (list.length) add(box, ul);
        return box;
    }

    // A partial list stopped by a 429 keeps OpenRouter's Retry-After: say when the next read is allowed.
    function nextRead(a, endpoint) {
        var t = ms(((a.endpoints || {})[endpoint] || {}).retry_at);
        return t !== null && t > now() ? ' Next read after ' + when(t) + '.' : '';
    }
    // The backend keeps a name back when it looks like a key: that key has a name, unlike an unnamed one.
    function keyName(k, cls, more) {
        var n = el('span', cls, (k.name || (k.name_hidden ? 'Name hidden' : 'Unnamed key')) + more);
        if (!k.name && k.name_hidden) n.title = 'This name is over 80 characters, has unprintable ones or looks like a key, so it is not shown.';
        return n;
    }
    function keyWindows(k, labels) {
        return spendItems([[labels.day, k.day], [labels.week, k.week], [labels.month, k.month]]);
    }
    function spent(k, w) {
        return [k[w].byok_usd, k[w].usage_usd].some(function (v) { return !isNum(v) || v !== 0; });
    }
    function keyRow(a, k, quiet, labels) {
        var li = el('li', 'pk-row');
        var ll = el('div', 'pk-ll');
        var name = keyName(k, 'pk-name', '');
        if (k.ouroboros) add(name, el('span', 'chip', 'Used by Ouroboros'));
        if (k.disabled) add(name, el('span', 'chip', 'Disabled'));
        add(ll, name);
        var stale = endpointStale(a, 'keys') || endpointWaiting(a, 'keys');
        // A daily, weekly or monthly limit read in an earlier window has reset since: its remainder is history.
        var periods = { daily: 'day', weekly: 'week', monthly: 'month' };
        var period = Object.hasOwn(periods, k.reset) ? periods[k.reset] : null;
        // Unclear: no reset was confirmed, or the read crossed midnight UTC for a calendar limit.
        // Neither shows a current alarm; only a proven old window has reset since.
        var ended = !!period && labels.known && labels.current[period] !== true;
        var unclear = k.reset !== 'never' && (!period || !labels.known);
        if (isNum(k.limit_usd)) {
            var left = k.remaining_usd;
            var lv = el('span', 'left num', (left <= 0 && isNum(left) ? 'nothing left' : allowance(left, true) + ' left') +
                ' of ' + allowance(k.limit_usd) + (ended ? ' on ' + labels.asOf : unclear ? ' (window unclear)' : ''));
            if (!stale && !ended && !unclear && isNum(left) && !k.disabled) {
                if (left <= 0) lv.setAttribute('data-level', 'bad');
                else if (k.limit_usd > 0 && left / k.limit_usd <= 0.2) lv.setAttribute('data-level', 'warn');
            }
            add(ll, lv);
        } else {
            add(ll, el('span', 'meta', k.no_limit ? 'No limit' : 'Limit not reported'));
        }
        add(li, ll);
        if (!quiet && !ended && !unclear && isNum(k.limit_usd) && isNum(k.remaining_usd) && k.limit_usd > 0) {
            var bar = el('div', 'bar thin');
            bar.setAttribute('aria-hidden', 'true');
            var fill = el('i');
            fill.style.width = (Math.min(1, Math.max(0, (k.limit_usd - k.remaining_usd) / k.limit_usd)) * 100).toFixed(2) + '%';
            add(li, add(bar, fill));
        }
        var facts = [];
        if (isNum(k.limit_usd)) facts.push(k.reset === 'never' ? 'Does not reset' : (period ? PERIOD[k.reset] : 'Reset not reported'));
        if (isNum(k.limit_usd) && ended) facts.push('reset since this reading');
        if (isNum(k.limit_usd) && k.includes_byok === true) facts.push('counts BYOK');
        if (isNum(k.limit_usd) && k.includes_byok === false) facts.push('BYOK not counted');
        var exp = ms(k.expires_at);
        if (exp !== null) facts.push((exp <= now() ? 'expired ' : 'expires ') + F_DAY.format(new Date(exp)));
        if (facts.length) add(li, el('p', 'meta', facts.join(' · ')));
        if (!quiet) add(li, keyWindows(k, labels));
        return li;
    }

    function keysBlock(a) {
        var keys = a.api_keys;
        if (!keys) return null;
        var box = el('div', 'pk-sub');
        var head = el('div', 'pk-subhead');
        add(head, el('h4', '', 'API keys · ' + keys.length));
        var p = a.period_start_utc;
        var ks = a.keys_scope || {};
        var where = ks.complete && ks.workspaces_listed > 1 ? 'all ' + ks.workspaces_listed + ' workspaces · ' : '';
        var todayIso = utcToday();
        var today = !!p && p.day === todayIso;
        add(head, el('span', 'meta', where + (p ? 'UTC · ' + (today ? 'today ' : 'day ') + utcDay(p.day) + ' · week from ' + utcDay(p.week) + ' · month from ' + utcDay(p.month)
            : 'read crossed midnight UTC, windows unclear')));
        add(box, head);
        var keysRead = readNote(a, 'keys', 'API keys');
        if (keysRead) add(box, el('p', 'meta', keysRead)).lastChild.setAttribute('data-tone', 'warn');
        // A window is "Today", "Week" or "Month" only while it is still the current UTC one; else its dates.
        var cur = p ? { day: today, week: p.week === utcWeekStart(todayIso), month: p.month === todayIso.slice(0, 8) + '01' }
            : { day: false, week: false, month: false };
        var labels = {
            day: !p ? 'Day (date unclear)' : today ? 'Today' : utcDay(p.day),
            week: !p ? 'Week (dates unclear)' : cur.week ? 'Week' : 'Week from ' + utcDay(p.week),
            month: !p ? 'Month (dates unclear)' : cur.month ? 'Month' : 'Month from ' + utcDay(p.month),
            current: cur, known: !!p, asOf: p ? utcDay(p.day) : ''
        };
        if (ks.words) add(box, el('p', 'meta', 'Not the whole account: ' + ks.words + '.' + nextRead(a, 'keys'))).lastChild.setAttribute('data-tone', 'warn');
        // Not finding the configured key's hash proves nothing about the account: the key may have been moved
        // or deleted. Its own card stays in Configured keys.
        if (a.peer_listed === false) {
            var unmatched = (a.peer_unmatched || []).map(rowNameById).filter(Boolean);
            var who = !unmatched.length ? 'Configured ' + (a.account || 'OpenRouter') + ' key' :
                (unmatched.length > 1 ? 'Configured keys ' : 'Configured key ') +
                unmatched.map(function (n) { return '“' + n + '”'; }).join(', ');
            add(box, el('p', 'meta', who + ' not matched in ' + (ks.complete ? 'this list' : 'the workspaces read') + '; ' +
                (unmatched.length > 1 ? 'their own cards are' : 'its own card is') + ' shown below.'));
        }
        var busy = [], quiet = [];
        keys.forEach(function (k) { (spent(k, 'month') || spent(k, 'week') || k.ouroboros ? busy : quiet).push(k); });
        var ul = el('ul', 'pk-rows');
        busy.forEach(function (k) { add(ul, keyRow(a, k, false, labels)); });
        if (busy.length) add(box, ul);
        if (quiet.length) {
            var dis = quiet.filter(function (k) { return k.disabled; }).length;
            add(box, lazyFold('keys-' + a.id, quiet.length + (quiet.length === 1 ? ' key' : ' keys') + ' without spend in ' +
                (cur.week && cur.month ? 'this week or month' : 'the week or month read') + (dis ? ' · ' + dis + ' disabled' : ''), function () {
                var ul2 = el('ul', 'pk-rows');
                quiet.forEach(function (k) { add(ul2, keyRow(a, k, true, labels)); });
                return ul2;
            }));
        }
        return box;
    }

    function accountFoot(a) {
        var f = el('div', 'pk-foot');
        var un = (a.unavailable || []).filter(Boolean);
        // One key-level failure (expired, rejected, not a management key) stops every
        // read the same way: say it once instead of once per endpoint.
        var code = a.status && a.status.code;
        if (un.length > 1 && un.length >= Object.keys(a.endpoints || {}).length && un.every(function (u) { return u.reason === code && ms(u.ok_at) === null; })) {
            var tries = un.map(function (u) { return ms(u.attempt_at); }).filter(function (x) { return x !== null; });
            // A 429 on every read still names when each may be tried again: the earliest, and when all may.
            var waits = un.map(function (u) { return ms(u.retry_at); }).filter(function (x) { return x !== null && x > now(); });
            var parts = [un.some(function (u) { return u.withdrawn; }) ? 'Earlier readings removed' : 'Nothing read yet'];
            if (tries.length) parts.push('tried ' + when(Math.max.apply(null, tries)));
            if (waits.length) {
                var first = Math.min.apply(null, waits), last = Math.max.apply(null, waits);
                parts.push('next try after ' + when(first) + (when(last) !== when(first) ? ', all after ' + when(last) : ''));
            }
            add(f, el('p', 'meta', parts.join(' · ')));
            un = [];
        }
        un.forEach(function (u) {
            if (!u) return;
            var said = a.status && a.status.code === u.reason;
            var bits = [(ACCOUNT_READ[u.endpoint] || 'Reading') + (said ? '' : ': ' + (u.text || 'not read'))];
            var ok = ms(u.ok_at), tried = ms(u.attempt_at), retry = ms(u.retry_at);
            bits.push(ok !== null ? 'last read ' + when(ok) : u.withdrawn ? 'earlier reading removed' : 'never read');
            if (tried !== null) bits.push('tried ' + when(tried));
            if (retry !== null && retry > now()) bits.push('next try after ' + when(retry));
            var line = el('p', 'meta', bits.join(' · '));
            if (!said) line.setAttribute('data-tone', 'warn');
            add(f, line);
        });
        var t = ms(a.read && a.read.ok_at);
        if (t !== null && (a.read.stale || rowAged(a))) {
            // Name the oldest section reading: the newest one can be fresh while another section has aged.
            var oldest = Math.min.apply(null, Object.values(a.endpoints || {}).map(function (m) { return ms(m && m.ok_at); })
                .filter(function (x) { return x !== null; }).concat([t]));
            add(f, el('p', 'meta', 'Some figures are out of date · oldest reading ' + ago(oldest)));
        }
        return f.firstChild ? f : null;
    }

    function managementNote(slots) {
        var list = Array.isArray(slots) ? slots : [];
        var missing = list.filter(function (m) { return m && m.state === 'missing'; });
        var ungranted = list.filter(function (m) { return m && m.state === 'not_granted'; });
        var f = el('div', 'pk-foot');
        ungranted.forEach(function (m) {
            add(f, el('p', 'meta', m.standalone
                ? 'Provider keys may not read ' + m.setting + ', the optional management key for ' + m.account + ', so it cannot tell whether one is saved. If it is, allow it for Provider keys in Skills; it does not need to be entered again.'
                : 'Provider keys may not read ' + m.setting + ', the management key for ' + m.account + ', so it cannot tell whether one is saved. Allow it for Provider keys in Skills.'));
        });
        if (missing.length) {
            var p = el('p', 'meta');
            add(p, 'To see every key, BYOK credentials and spend by provider, ask Ouroboros for the protected form and enter a Read only OpenRouter management key there, not in chat: ' +
                missing.map(function (m) { return m.setting + ' for ' + m.account; }).join(', ') + '.');
            add(f, p);
        }
        return f.firstChild ? f : null;
    }

    function unsupportedList() {
        var list = snap && Array.isArray(snap.unsupported_builtin) ? snap.unsupported_builtin : [];
        return list.map(function (a) { return a && (a.label || a.kind); }).filter(Boolean);
    }

    function foot() {
        var f = el('div', 'pk-foot');
        var absent = (snap.not_configured || []).map(function (a) { return a && (a.label || a.kind); }).filter(Boolean);
        var unsupported = unsupportedList();
        if (unsupported.length) add(f, add(el('p', 'meta'), el('span', 'lbl', 'No built-in balance reader: '), unsupported.join(', ')));
        var disabled = ((snap.settings || {}).disabled || []).map(function (a) { return a.label; });
        if (disabled.length) add(f, add(el('p', 'meta'), el('span', 'lbl', 'Disabled: '), disabled.join(', ')));
        if (absent.length) add(f, add(el('p', 'meta'), el('span', 'lbl', 'Not configured: '), absent.join(', ')));
        add(f, el('p', 'meta', 'Ouroboros records its own usage in Costs.'));
        return f.firstChild ? f : null;
    }

    // ---------- lifecycle ----------
    function stop() {
        stopped = true;
        if (pending) endRequest(pending);
        endLook();
        clearTimeout(clockTimer);
        if (themeOff) { themeOff(); themeOff = null; }
    }

    function start() {
        installStyle();
        if (!themeOff && window.OuroborosWidget && typeof window.OuroborosWidget.onTheme === 'function') {
            themeOff = window.OuroborosWidget.onTheme(function (theme) {
                document.documentElement.dataset.theme = theme === 'light' ? 'light' : 'dark';
            });
        }
        render();
        refresh(false);
    }

    window.addEventListener('pagehide', stop);
    if (typeof window.__ouroWidgetOnDispose === 'function') {
        window.__ouroWidgetOnDispose(function () { disposed = true; stop(); });
    }
    window.addEventListener('pageshow', function () {
        if (disposed || !stopped) return;
        stopped = false;
        start();
    });
    document.addEventListener('visibilitychange', function () {
        if (stopped) return;
        if (document.visibilityState === 'hidden') { clearTimeout(clockTimer); endLook(); }
        else {
            if (pending) render();
            else refresh(false);
        }
    });

    start();
})();
