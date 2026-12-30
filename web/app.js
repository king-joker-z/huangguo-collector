/* 黄果媒体库 · 前端（无构建依赖） */
(() => {
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const API = '/api';
  const QUALITY_MBPS = { hevc: 2.36, h264: 8.3, '720p': 2.2 };
  const QUALITY_LABEL = { hevc: 'HEVC 原画', h264: 'H264 原画', '720p': '720P 压缩' };

  // 顶栏/侧栏入口按分区独立：写真的左侧不能出现短剧工具，短剧左侧也不再挂写真入口。
  const NAV_GROUPS = {
    library: ['duanju', 'film'],
    tasks: ['duanju', 'film', 'photo', 'comic'],
    subscriptions: ['duanju', 'film'],
    photos: ['photo'],
    'photo-undone': ['photo'],
    'photo-done': ['photo'],
    comics: ['comic'],
    'comic-undone': ['comic'],
    'comic-done': ['comic'],
    settings: ['duanju', 'film', 'photo', 'comic'],
    health: ['duanju', 'film'],
    downloads: ['duanju', 'film'],
    subtitles: ['duanju', 'film'],
    updates: ['duanju', 'film'],
    scans: ['duanju', 'film'],
    duplicates: ['duanju'],
    schedules: ['duanju', 'film', 'photo', 'comic'],
    tags: ['duanju', 'film'],
    creators: ['film'],
  };
  const GROUP_ROUTES = {
    duanju: new Set(['hub', 'library', 'module', 'drama', 'tasks', 'subscriptions', 'settings', 'health', 'downloads', 'subtitles', 'updates', 'scans', 'schedules', 'tags', 'duplicates']),
    film: new Set(['hub', 'library', 'module', 'drama', 'tasks', 'subscriptions', 'settings', 'health', 'downloads', 'subtitles', 'updates', 'scans', 'schedules', 'tags', 'creators', 'creator']),
    photo: new Set(['hub', 'photos', 'tasks', 'schedules', 'settings']),
    comic: new Set(['hub', 'comics', 'tasks', 'schedules', 'settings']),
  };

  const DEFAULT_GROUPS = [
    { key: 'duanju', label: '短剧', icon: '▶', desc: 'AI 短剧 / 漫剧 / 原创' },
    { key: 'film', label: '欧美影视', icon: '▷', desc: '博主 / 创作者影片，按演员订阅采集' },
    { key: 'photo', label: '写真采集', icon: '◫', desc: '写真套图采集，合并为 CBZ 后清理原图' },
    { key: 'comic', label: '漫画采集', icon: '▤', desc: '绅士漫画三个汉化入口，CBZ' },
  ];
  const DEFAULT_MODULES = [
    { key: 'original', label: '原创', icon: '◆', group: 'duanju', desc: '黄果原创', media_type: 'tv' },
    { key: 'duanju', label: '短剧', icon: '▶', group: 'duanju', desc: 'AI 短剧', media_type: 'tv' },
    { key: 'manju', label: '漫剧', icon: '✦', group: 'duanju', desc: 'AI 漫剧', media_type: 'tv' },
    { key: 'yeguo', label: '野果短剧', icon: '🍑', group: 'duanju', desc: 'yeguodj.com', media_type: 'tv' },
    { key: 'ph_creator', label: '博主影片', icon: '▷', group: 'film', desc: '按演员订阅采集博主影片', media_type: 'movie' },
    { key: 'xh_creator', label: 'xHamster 博主', icon: '◈', group: 'film', desc: 'xHamster 创作者主页影片（演员订阅）', media_type: 'movie' },
    { key: 'xr', label: '写真套图', icon: '◫', group: 'photo', desc: '秀人网 / Danryoku 套图', media_type: 'photo' },
    { key: 'wnacg', label: '绅士漫画', icon: '▤', group: 'comic', desc: '三个汉化入口', media_type: 'comic' },
  ];
  // 启动时用 /api/modules 覆盖：后端注册新模块后前端无需改动。
  let GROUPS = DEFAULT_GROUPS.slice();
  let MODULES = DEFAULT_MODULES.slice();
  const STATUSES = [
    { key: 'all', label: '全部', cls: '' },
    { key: 'none', label: '未下载', cls: 'none' },
    { key: 'downloading', label: '下载中', cls: 'down' },
    { key: 'partial', label: '部分下载', cls: 'partial' },
    { key: 'done', label: '已完成', cls: 'done' },
    { key: 'update', label: '有更新', cls: 'update' },
    { key: 'favorite', label: '收藏', cls: 'fav' },
    { key: 'subscribed', label: '已订阅', cls: 'sub' },
  ];

  const state = {
    route: { name: 'hub' },
    group: localStorage.getItem('hg_group') || 'duanju',
    module: 'all',
    q: '',
    status: 'all',
    tag: '',
    siteTag: '',
    scoreMin: 0,
    year: 0,
    actor: '',
    actorOptions: [],
    hubOverview: null,
    hubLoading: false,
    sort: 'updated',
    page: 1,
    per_page: 36,
    items: [],
    total: 0,
    pages: 1,
    selected: new Set(),
    filteredIds: [],
    selectMode: false,
    tags: [],
    excludedTags: [],
    tagSearch: '',
    stats: {},
    activity: { scan: { state: 'idle' }, tasks: [], summary: {} },
    health: {},
    settings: {},
    detail: null,
    detailActiveCount: 0,
    epSelected: new Set(),
    tasks: [],
    history: [],
    subscriptions: [],
    subTotal: 0,
    subPage: 1,
    subPages: 1,
    subQ: '',
    subPerPage: 50,
    subUpdates: 0,
    subAuto: 0,
    creators: [],
    creatorFocus: null,
    creatorFresh: true,
    creatorSite: localStorage.getItem('hg_creator_site') || 'all',
    detailFromCreator: 0,
    schedules: [],
    duplicates: [],
    dupTotal: 0,
    dupPage: 1,
    dupPages: 1,
    dupQ: '',
    dupPerPage: 30,
    dupSelected: new Set(),
    scanRuns: [],
    covers: { state: 'idle' },
    lastCoverState: 'idle',
    lastTranslateState: 'idle',
    lastScanState: 'idle',
    failureDismissed: false,
    quality: localStorage.getItem('hg_quality') || 'hevc',
    density: localStorage.getItem('hg_density') || 'comfortable',
    savedViews: [],
    photo: {
      categories: [],
      tree: [],
      sources: [],
      tags: [],
      stats: {},
      items: [],
      total: 0,
      page: 1,
      pages: 1,
      per_page: 30,
      category: '',
      source: '',
      tag: '',
      q: '',
      state: 'all',
      scope: 'all',
      catsOpen: false,
      sort: 'published',
      selected: new Set(),
      job: null,
      scan: null,
      merge: null,
      tagJob: null,
      repair: null,
      // 收起的终态横幅：`${kind}:${finished_at}`，避免 2 秒轮询又把它刷出来
      dismissed: new Set(),
      loaded: false,
    },
    comic: {
      categories: [],
      stats: {},
      items: [],
      total: 0,
      page: 1,
      pages: 1,
      per_page: 30,
      category: '',
      q: '',
      state: 'all',
      scope: 'all',
      sort: 'updated',
      selected: new Set(),
      dismissed: new Set(),
      scan: null,
      job: null,
      merge: null,
      detail: null,
      scanModal: null,
      detailModal: null,
      root: '',
      loaded: false,
    },
  };

  // ------------------------------------------------------------------ utils
  function h(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[ch]));
  }

  function fmtBytes(bytes) {
    const n = Number(bytes) || 0;
    if (n <= 0) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
    const i = Math.min(units.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
    const value = n / Math.pow(1024, i);
    return `${value >= 100 || i === 0 ? value.toFixed(0) : value.toFixed(1)} ${units[i]}`;
  }

  function fmtDuration(seconds) {
    const n = Number(seconds) || 0;
    if (!n) return '';
    return `${Math.floor(n / 60)}:${String(n % 60).padStart(2, '0')}`;
  }

  // 队列 ETA 用「人话」：90 秒比 1:30 更容易一眼看懂还剩多久。
  function fmtEta(seconds) {
    const n = Math.round(Number(seconds) || 0);
    if (!n) return '';
    if (n < 60) return `${n} 秒`;
    if (n < 3600) return `${Math.round(n / 60)} 分钟`;
    return `${Math.floor(n / 3600)} 小时 ${Math.round((n % 3600) / 60)} 分`;
  }

  // 「12 秒前更新」：任务卡住还是只是慢，用户需要这个判断依据（审计 P2）。
  function agoText(stamp) {
    const at = parseTime(stamp);
    if (!at) return '';
    const sec = Math.max(0, Math.round((Date.now() - at) / 1000));
    if (sec < 60) return `${sec} 秒前`;
    if (sec < 3600) return `${Math.round(sec / 60)} 分钟前`;
    if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`;
    return `${Math.floor(sec / 86400)} 天前`;
  }

  function pct(done, total) {
    if (!total) return 0;
    // 取整别再 Math.round：99.6% 会被舍成 100%，看上去像「跑完了还在转」（P1-2）。
    return Math.max(0, Math.min(100, Math.floor((done / total) * 100)));
  }

  // ---------------------------------------------------------- 统一进度渲染
  // 只认后端 app/domain/progress.py 的契约：state/percent/indeterminate/done/total/
  // unit/failed/sub_done/sub_total。旧 job（只有 done/total/current_*）在这里兜底
  // 换算，页面不再各自算百分比——这正是「running 显示 100%」「总数未知画 3%」
  // 的根源。
  const TERMINAL_STATES = new Set(['done', 'error', 'partial', 'canceled']);
  const STATE_LABEL = { idle: '空闲', queued: '排队', running: '进行中', done: '完成', partial: '部分完成', error: '失败', canceled: '已停止' };

  function parseTime(value) {
    if (!value) return 0;
    const stamp = Date.parse(String(value).replace(' ', 'T'));
    return Number.isFinite(stamp) ? stamp : 0;
  }

  function jobProgress(job, unit = '') {
    if (!job) return null;
    const state = String(job.state || 'idle');
    if (!state || state === 'idle') return null;
    if (job.progress && typeof job.progress === 'object' && job.progress.state) return job.progress;
    let done = Number(job.done || 0);
    let total = Number(job.total || 0);
    if (!total) {
      // 旧字段：只有 current_done/current_total 的任务
      done = Number(job.current_done || done);
      total = Number(job.current_total || 0);
    }
    const failed = Number(job.failed || 0);
    const running = state === 'running' || state === 'queued';
    let percent = null;
    if (total > 0) {
      const counted = done + (state === 'partial' || state === 'error' ? failed : 0);
      percent = Math.max(0, Math.min(running ? 99 : 100, Math.round((counted / total) * 100)));
    } else if (state === 'done') {
      percent = 100;
    }
    const subTotal = Number(job.sub_total != null ? job.sub_total : (job.current_total || 0)) || 0;
    return {
      state,
      done,
      total: total || null,
      failed,
      unit: job.unit || unit || '',
      sub_done: subTotal ? Number(job.sub_done != null ? job.sub_done : (job.current_done || 0)) : null,
      sub_total: subTotal || null,
      sub_unit: job.sub_unit || '',
      message: job.current || job.message || '',
      percent,
      indeterminate: running && percent === null,
      terminal: TERMINAL_STATES.has(state),
      tone: state === 'done' ? 'ok' : state === 'partial' || state === 'canceled' ? 'warn' : state === 'error' ? 'bad' : '',
    };
  }

  function progressCount(progress, unit = '') {
    if (!progress) return '—';
    const tail = (progress.unit || unit) ? ` ${progress.unit || unit}` : '';
    const bits = [];
    if (progress.total) bits.push(`${progress.done} / ${progress.total}${tail}`);
    else if (progress.done) bits.push(`已处理 ${progress.done}${tail}`);
    if (progress.failed) bits.push(`失败 ${progress.failed}`);
    return bits.join(' · ') || '—';
  }

  function progressSubline(progress) {
    if (!progress || !progress.sub_total) return '';
    const tail = progress.sub_unit ? ` ${progress.sub_unit}` : '';
    return `当前 ${progress.sub_done || 0}/${progress.sub_total}${tail}`;
  }

  function progressHTML(progress, opts = {}) {
    if (!progress) return '';
    const undetermined = !!progress.indeterminate;
    const width = undetermined ? 30 : Math.max(0, Math.min(100, Number(progress.percent) || 0));
    const cls = ['jprog', progress.tone || '', undetermined ? 'indeterminate' : ''].filter(Boolean).join(' ');
    // 读屏软件要能读到进度（P2）：未知总量时不给 valuenow，只标 busy。
    const aria = undetermined
      ? 'role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-busy="true"'
      : `role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${width}"`;
    return `<div class="${cls}">
      <div class="track" ${aria}><i style="width:${width}%"></i></div>
      ${opts.count === false ? '' : `<span class="count">${h(opts.label || progressCount(progress, opts.unit))}</span>`}
    </div>`;
  }

  function shortTime(value) {
    if (!value) return '';
    const text = String(value).replace('T', ' ');
    const match = text.match(/\d{4}-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/);
    return match ? `${match[1]}-${match[2]} ${match[3]}:${match[4]}` : text.slice(0, 16);
  }

  function debounce(fn, wait = 280) {
    let timer;
    return (...args) => { clearTimeout(timer); timer = setTimeout(() => fn(...args), wait); };
  }

  async function api(path, options = {}) {
    const opts = { ...options };
    // 默认 45s 超时：长请求（重采详情、扫描）单独传 timeout。
    // 没有超时的话，后端卡住时页面会一直转圈，用户只能刷新或以为程序挂了。
    const timeout = Number(opts.timeout) > 0 ? Number(opts.timeout) : 45000;
    delete opts.timeout;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
    if (!opts.signal) opts.signal = controller.signal;
    opts.headers = { ...(options.headers || {}) };
    if (opts.body && typeof opts.body !== 'string') {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(opts.body);
    }
    let response;
    try {
      response = await fetch(API + path, opts);
    } catch (err) {
      if (err && err.name === 'AbortError') {
        throw new Error(`请求超时（${Math.round(timeout / 1000)}s），请稍后重试`);
      }
      throw new Error(err && err.message ? `网络请求失败：${err.message}` : '网络请求失败');
    } finally {
      clearTimeout(timer);
    }
    let data = null;
    try { data = await response.json(); } catch (_) {}
    if (!response.ok) {
      const message = (data && (data.detail || data.message)) || `请求失败 (${response.status})`;
      throw new Error(typeof message === 'string' ? message : JSON.stringify(message));
    }
    return data;
  }

  // 所有按分区隔离的请求统一带上 group，避免切换分区后看到另一边的数据。
  function gurl(path) {
    const sep = path.includes('?') ? '&' : '?';
    return `${path}${sep}group=${encodeURIComponent(state.group)}`;
  }

  function toast(message, type = '', action = null) {
    const root = $('#toasts');
    const el = document.createElement('div');
    el.className = `toast ${type}`;
    el.textContent = message;
    if (action && action.label && typeof action.onClick === 'function') {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'toast-act';
      btn.textContent = action.label;
      btn.addEventListener('click', () => {
        el.remove();
        action.onClick();
      });
      el.appendChild(btn);
    }
    root.appendChild(el);
    setTimeout(() => {
      el.style.opacity = '0';
      el.style.transform = 'translateY(6px)';
      el.style.transition = '.25s';
      setTimeout(() => el.remove(), 260);
    }, action ? 8000 : 3600);
  }

  // ------------------------------------------------------------ 页面滚动快捷按钮
  // 列表页卡片很多，滚轮到顶/底太慢；右下角浮层「到顶 / 到底」一键跳转。
  // 页面本身是 window/document 滚动（侧栏是 sticky），所以直接滚 window。
  let scrollDockPending = false;

  function scrollRoot() {
    return document.scrollingElement || document.documentElement || document.body;
  }

  function updateScrollDock() {
    scrollDockPending = false;
    const dock = $('#scroll-dock');
    if (!dock) return;
    const root = scrollRoot();
    const viewport = window.innerHeight || (document.documentElement ? document.documentElement.clientHeight : 0) || 0;
    const height = root ? root.scrollHeight : 0;
    const max = Math.max(0, height - viewport);
    const y = typeof window.scrollY === 'number'
      ? window.scrollY
      : (root ? root.scrollTop || 0 : 0);
    // 页面可滚动才显示；很短、一屏能看全的页面不占位置。
    dock.classList.toggle('show', max > 24);
    const topBtn = $('#scroll-top-btn');
    const bottomBtn = $('#scroll-bottom-btn');
    if (topBtn) topBtn.disabled = y <= 4;
    if (bottomBtn) bottomBtn.disabled = y >= max - 4;
  }

  function scheduleScrollDock() {
    if (scrollDockPending) return;
    scrollDockPending = true;
    const raf = window.requestAnimationFrame || ((fn) => setTimeout(fn, 16));
    raf(updateScrollDock);
  }

  function scrollPageTo(edge) {
    const root = scrollRoot();
    const viewport = window.innerHeight || (document.documentElement ? document.documentElement.clientHeight : 0) || 0;
    const top = edge === 'bottom'
      ? Math.max(0, (root ? root.scrollHeight : 0) - viewport)
      : 0;
    const reduce = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
    const behavior = reduce ? 'auto' : 'smooth';
    try {
      window.scrollTo({ top, behavior });
    } catch (_) {
      window.scrollTo(0, top);
    }
    // 平滑滚动是异步的，滚动过程会持续触发 scroll 事件重新计算按钮状态。
    scheduleScrollDock();
  }

  // ---------------------------------------------------------------- 轮询调度
  // 审计 P1-6 / P1-4：以前每个视图自己 setTimeout/setInterval，写真页同时有
  // activity 2s + photo 1.2s + queue 1.2s，NAS 上就是持续的小请求风暴；五个
  // 「启动 + 轮询」的 action 还各写了一遍同样的代码。
  //
  // 现在全站只有一个 500ms 的调度器：
  // · 同名订阅（key）去重，不会因为重复进页面叠加请求；
  // · 同一个订阅在途时不重发（慢接口不会越积越多）；
  // · 全站同时最多 3 个在途轮询，超出的顺延到下一 tick；
  // · 页面隐藏时统一降到 15 秒，切回前台立即补一次；
  // · 连续失败 3 次退避到 30 秒并只提示一次，恢复后自动回到正常间隔。
  const pollHub = new Map();
  const POLL_TICK_MS = 750;
  const POLL_MAX_INFLIGHT = 3;
  const POLL_HIDDEN_MS = 15000;
  const POLL_BACKOFF_MS = 30000;
  const POLL_LOST_AFTER = 3;
  let pollTicker = null;

  function pollInflightCount() {
    let count = 0;
    pollHub.forEach((entry) => { if (entry.inFlight) count += 1; });
    return count;
  }

  function pollEnsureTicker() {
    if (pollTicker) return;
    pollTicker = setInterval(pollTick, POLL_TICK_MS);
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) return;
      // 切回前台：把被后台降频拖住的订阅提前，立刻补一帧，不用等 15 秒。
      const now = Date.now();
      pollHub.forEach((entry) => {
        entry.nextAt = Math.min(entry.nextAt, now);
        entry.lost = false;
      });
    });
  }

  function pollSubscribe(key, every, fn, opts = {}) {
    const wait = Math.max(POLL_TICK_MS, Number(every) || 2000);
    const prev = pollHub.get(key);
    if (prev && prev.inFlight && prev.fn === fn) return prev; // 同一订阅还在跑，别重置节奏
    pollEnsureTicker();
    const entry = {
      key,
      every: wait,
      fn,
      when: opts.when || null,
      priority: !!opts.priority,
      onError: opts.onError || null,
      dynamicEvery: opts.dynamicEvery || null,
      inFlight: false,
      fails: 0,
      lost: false,
      lastRun: prev ? prev.lastRun : 0,
      nextAt: Date.now() + (opts.immediate === false ? wait : 0),
    };
    pollHub.set(key, entry);
    return entry;
  }

  function pollStop(key) {
    pollHub.delete(key);
  }

  function pollStopPrefix(prefix) {
    Array.from(pollHub.keys()).forEach((key) => {
      if (key.startsWith(prefix)) pollHub.delete(key);
    });
  }

  function pollKick(key) {
    const entry = pollHub.get(key);
    if (!entry) return;
    entry.fails = 0;
    entry.lost = false;
    entry.nextAt = Date.now();
  }

  function pollEvery(entry) {
    if (typeof entry.dynamicEvery === 'function') {
      const value = Number(entry.dynamicEvery());
      if (value > 0) return Math.max(POLL_TICK_MS, value);
    }
    return entry.every;
  }

  async function pollRun(entry) {
    if (entry.inFlight || !pollHub.has(entry.key)) return;
    if (entry.when && !entry.when()) {
      entry.nextAt = Date.now() + pollEvery(entry);
      return;
    }
    if (!entry.priority && pollInflightCount() >= POLL_MAX_INFLIGHT) {
      entry.nextAt = Date.now() + POLL_TICK_MS;
      return;
    }
    entry.inFlight = true;
    entry.lastRun = Date.now();
    try {
      await entry.fn();
      if (entry.fails >= POLL_LOST_AFTER && entry.onError) entry.onError(null, entry, true);
      entry.fails = 0;
      entry.lost = false;
      entry.nextAt = Date.now() + (document.hidden ? Math.max(POLL_HIDDEN_MS, pollEvery(entry)) : pollEvery(entry));
    } catch (err) {
      entry.fails += 1;
      if (entry.fails >= POLL_LOST_AFTER) {
        entry.lost = true;
        entry.nextAt = Date.now() + POLL_BACKOFF_MS;
        if (entry.onError) {
          try { entry.onError(err, entry, false); } catch (_) { /* 提示失败不影响轮询 */ }
        }
      } else {
        entry.nextAt = Date.now() + Math.max(pollEvery(entry), 2000) * entry.fails;
      }
    } finally {
      entry.inFlight = false;
    }
  }

  function pollTick() {
    const now = Date.now();
    pollHub.forEach((entry) => {
      if (entry.inFlight || entry.nextAt > now) return;
      // 后台标签页统一 15 秒：nextAt 可能是隐藏前按 1.2 秒排的。
      if (document.hidden && entry.lastRun && now - entry.lastRun < POLL_HIDDEN_MS) {
        entry.nextAt = entry.lastRun + POLL_HIDDEN_MS;
        return;
      }
      pollRun(entry);
    });
  }

  // 「启动接口 → 轮询状态 → 终态收尾」收敛成一个函数（审计 P1-4）：
  // 以前 NFO 重建、本地同步、补图、集封面、封面刷新各写一遍，字段改名要改九处。
  const JOB_ACTIVE_STATES = new Set(['running', 'queued', 'pending', 'waiting']);
  async function runJob(opts) {
    const {
      key, start, status, every = 2000, onUpdate, onDone, onLost,
    } = opts;
    if (start) await start();
    if (!key || typeof status !== 'function') throw new Error('runJob 缺少 key/status');
    pollSubscribe(key, every, async () => {
      const snapshot = await status();
      if (onUpdate) onUpdate(snapshot);
      if (!snapshot || !JOB_ACTIVE_STATES.has(String(snapshot.state || ''))) {
        pollStop(key);
        if (onDone) onDone(snapshot || {});
      }
    }, {
      immediate: true,
      onError: (err, entry, recovered) => {
        if (!onLost) return;
        onLost(err, entry, recovered);
      },
    });
  }

  function thumbURL(src, width = 360, version = '') {
    const raw = String(src || '');
    if (!raw.startsWith('/covers/')) return raw;
    const rel = raw.split('?')[0].slice('/covers/'.length);
    if (!rel) return raw;
    // 带上条目更新时间：封面重采后 URL 变化，浏览器不会继续用 30 天的旧缩略图。
    const ver = version ? `&v=${encodeURIComponent(String(version).replace(/\s+/g, ''))}` : '';
    return `/cover-thumb/${rel.split('/').map(encodeURIComponent).join('/')}?w=${width}${ver}`;
  }

  // 首屏前几张封面用高优先级加载，其余保持 lazy：网格一渲染 40 张时，
  // 浏览器会把并发连接平均分给全部图片，首屏那几张反而要等。
  let coverPriority = 0;
  const COVER_EAGER = 8;
  function resetCoverPriority() { coverPriority = 0; }

  function coverHTML(item, extra = '') {
    const src = item.cover || '';
    const thumb = thumbURL(src, 360, item.updated_at);
    const fallback = item.cover_url && item.cover_url !== src ? item.cover_url : '';
    const char = h((item.title || '?').trim().charAt(0));
    const eager = coverPriority < COVER_EAGER;
    coverPriority += 1;
    const onerr = fallback
      ? `if(this.dataset.fb){this.src=this.dataset.fb;this.removeAttribute('data-fb')}else{this.style.display='none'}`
      : `this.style.display='none'`;
    return `${src ? `<img src="${h(thumb)}" data-fb="${h(fallback)}" alt="${h(item.title || '')}" loading="${eager ? 'eager' : 'lazy'}" ${eager ? 'fetchpriority="high" ' : ''}decoding="async" referrerpolicy="no-referrer" ${extra} onerror="${onerr}">` : ''}
      <div class="ph">${char}</div>`;
  }

  function moduleLabel(key) {
    return (MODULES.find((m) => m.key === key) || {}).label || key;
  }

  function moduleMediaType(key) {
    const mod = MODULES.find((m) => m.key === key);
    return mod && mod.media_type === 'movie' ? 'movie' : 'tv';
  }

  function groupMeta(key) {
    return GROUPS.find((g) => g.key === key) || GROUPS[0];
  }

  function modulesOfGroup(key) {
    return MODULES.filter((m) => m.group === (key || state.group));
  }

  function groupAllowsRoute(group, name) {
    const allowed = GROUP_ROUTES[group];
    return !allowed || allowed.has(name);
  }

  function setGroup(key) {
    const meta = groupMeta(key);
    state.group = meta.key;
    localStorage.setItem('hg_group', meta.key);
    const allowed = new Set(modulesOfGroup(meta.key).map((m) => m.key));
    if (state.module !== 'all' && !allowed.has(state.module)) state.module = 'all';
    state.page = 1;
    state.selected.clear();
    state.filteredIds = [];
    if ($('#module-list')) renderSidebar();
  }

  function enterGroup(key) {
    setGroup(key);
    updateBatchBar();
    if (key === 'photo') { navigate('/photos'); return; }
    if (key === 'comic') { navigate('/comics'); return; }
    if (location.hash === '#/library') render();
    else navigate('/library');
  }

  function statusLabel(key) {
    return (STATUSES.find((s) => s.key === key) || {}).label || key;
  }

  function downloadStateText(item) {
    if (item.download_state === 'done') return '已下载';
    if (item.download_state === 'partial') return `已下载 ${item.done_ep}/${item.total_ep}`;
    if (item.download_state === 'downloading') return '下载中';
    return '未下载';
  }

  // -------------------------------------------------------------- navigation
  function parseHash() {
    const raw = (location.hash || '#/hub').replace(/^#/, '');
    const parts = raw.split('/').filter(Boolean);
    if (!parts.length) return { name: 'hub' };
    if (parts[0] === 'hub' || parts[0] === 'home') return { name: 'hub' };
    if (parts[0] === 'module' && parts[1]) return { name: 'module', module: parts[1] };
    if (parts[0] === 'drama' && parts[1]) return { name: 'drama', id: Number(parts[1]) };
    if (parts[0] === 'creator' && parts[1]) return { name: 'creator', id: Number(parts[1]) };
    if (parts[0] === 'photo-undone') return { name: 'photos', photo_scope: 'undone' };
    if (parts[0] === 'photo-done') return { name: 'photos', photo_scope: 'done' };
    if (parts[0] === 'photos') {
      const scope = parts[1] === 'undone' || parts[1] === 'done' ? parts[1] : 'all';
      return { name: 'photos', photo_scope: scope };
    }
    if (parts[0] === 'comic-undone') return { name: 'comics', comic_scope: 'undone' };
    if (parts[0] === 'comic-done') return { name: 'comics', comic_scope: 'done' };
    if (parts[0] === 'comics') {
      const scope = parts[1] === 'undone' || parts[1] === 'done' ? parts[1] : 'all';
      return { name: 'comics', comic_scope: scope };
    }
    if (['library', 'updates', 'downloads', 'subtitles', 'tags', 'settings', 'subscriptions', 'schedules', 'duplicates', 'scans', 'creators', 'tasks', 'health', 'photos', 'comics'].includes(parts[0])) return { name: parts[0] };
    return { name: 'hub' };
  }

  function navigate(path) {
    if (location.hash === '#' + path) return;
    location.hash = path;
  }

  function openDrama(id) {
    // 记住是不是从「博主的影片」点进去的，详情页返回时能回到该博主列表（保留筛选）
    state.detailFromCreator = (state.route.name === 'creator' && state.creatorFocus)
      ? (Number(state.creatorFocus.id) || 0)
      : 0;
    navigate(`/drama/${id}`);
  }

  function updateDocumentTitle() {
    const r = state.route;
    if (r.name === 'hub') document.title = '导航 · 黄果媒体库';
    else if (r.name === 'drama') document.title = `${state.detail ? state.detail.title : '剧集详情'} · 黄果媒体库`;
    else if (r.name === 'downloads') document.title = '下载队列 · 黄果媒体库';
    else if (r.name === 'tasks') document.title = '任务中心 · 黄果媒体库';
    else if (r.name === 'health') document.title = '资产体检 · 黄果媒体库';
    else if (r.name === 'subtitles') document.title = '字幕翻译 · 黄果媒体库';
    else if (r.name === 'updates') document.title = '更新提醒 · 黄果媒体库';
    else if (r.name === 'tags') document.title = '标签管理 · 黄果媒体库';
    else if (r.name === 'settings') document.title = '设置 · 黄果媒体库';
    else if (r.name === 'subscriptions') document.title = '订阅追更 · 黄果媒体库';
    else if (r.name === 'creators') document.title = '演员订阅 · 黄果媒体库';
    else if (r.name === 'creator') document.title = `${(state.creatorFocus && state.creatorFocus.name) || '博主影片'} · 黄果媒体库`;
    else if (r.name === 'duplicates') document.title = '重复剧 · 黄果媒体库';
    else if (r.name === 'scans') document.title = '扫描历史 · 黄果媒体库';
    else if (r.name === 'schedules') document.title = '定时任务 · 黄果媒体库';
    else if (r.name === 'photos') {
      const scope = r.photo_scope || 'all';
      document.title = `${scope === 'undone' ? '未下载合成' : scope === 'done' ? '已下载合成' : '写真采集'} · 黄果媒体库`;
    }
    else if (r.name === 'comics') {
      const scope = r.comic_scope || 'all';
      document.title = `${scope === 'undone' ? '未打包漫画' : scope === 'done' ? '已打包漫画' : '漫画采集'} · 黄果媒体库`;
    }
    else document.title = '黄果媒体库 · Huangguo Library';
  }

  // ------------------------------------------------------------------ chrome
  function filterCount() {
    let n = 0;
    if (state.module !== 'all') n += 1;
    if (state.status !== 'all') n += 1;
    if (state.tag) n += 1;
    if (state.siteTag) n += 1;
    if (state.scoreMin) n += 1;
    if (state.year) n += 1;
    if (state.q) n += 1;
    return n;
  }

  function updateHeader() {
    const s = state.stats || {};
    const status = s.status || {};
    const photo = s.photos || state.photo.stats || {};
    const comic = s.comics || state.comic.stats || {};
    if (state.group === 'photo') {
      if ($('#hs-total-box')) $('#hs-total-box').innerHTML = `共 <b id="hs-total">${photo.total || 0}</b> 套`;
      if ($('#hs-done-box')) $('#hs-done-box').innerHTML = `已下载合成 <b id="hs-done">${photo.done || 0}</b> 份`;
      if ($('#hs-updates-box')) $('#hs-updates-box').innerHTML = `未下载合成 <b id="hs-updates">${photo.undone || Math.max(0, (photo.total || 0) - (photo.done || 0))}</b>`;
      if ($('#hs-subs-box')) $('#hs-subs-box').innerHTML = `文件 <b id="hs-subs">${fmtBytes(photo.pdf_bytes || 0)}</b>`;
    } else if (state.group === 'comic') {
      if ($('#hs-total-box')) $('#hs-total-box').innerHTML = `共 <b id="hs-total">${comic.total || 0}</b> 本`;
      if ($('#hs-done-box')) $('#hs-done-box').innerHTML = `已打包 <b id="hs-done">${comic.done || 0}</b> 本`;
      if ($('#hs-updates-box')) $('#hs-updates-box').innerHTML = `未打包 <b id="hs-updates">${comic.undone || 0}</b>`;
      if ($('#hs-subs-box')) $('#hs-subs-box').innerHTML = `CBZ <b id="hs-subs">${fmtBytes(comic.cbz_bytes || 0)}</b>`;
    } else {
      if ($('#hs-total-box')) $('#hs-total-box').innerHTML = `共 <b id="hs-total">${s.total || 0}</b> 部`;
      if ($('#hs-done-box')) $('#hs-done-box').innerHTML = `已下载 <b id="hs-done">${s.episodes_done || 0}</b> 集`;
      if ($('#hs-updates-box')) $('#hs-updates-box').innerHTML = `更新 <b id="hs-updates">${status.update || 0}</b>`;
      if ($('#hs-subs-box')) $('#hs-subs-box').innerHTML = `订阅 <b id="hs-subs">${s.subscriptions || 0}</b>`;
    }
    const updated = s.last_scraped_at ? `更新于 ${shortTime(s.last_scraped_at)}` : '等待首次采集';
    $('#updated-at').textContent = updated;
    const count = filterCount();
    const badge = $('#filter-count');
    badge.textContent = count;
    badge.classList.toggle('hidden', !count);
  }

  function notificationItems() {
    const s = state.stats || {};
    const status = s.status || {};
    const summary = (state.activity && state.activity.summary) || {};
    const subCounts = (s.subtitles && s.subtitles.counts) || {};
    const items = [];
    if (Number(summary.failed)) items.push({ key: 'failed', tone: 'bad', icon: '!', title: `${summary.failed} 个下载失败`, desc: '失败任务不会被排队埋掉', href: '#/downloads' });
    if (Number(status.update)) items.push({ key: 'update', tone: 'warn', icon: '↻', title: `${status.update} 部有更新`, desc: '发现新分集，可一键补全', href: '#/updates' });
    if (Number(subCounts.failed)) items.push({ key: 'sub', tone: 'bad', icon: '字', title: `${subCounts.failed} 条字幕失败`, desc: '可在字幕页重试', href: '#/subtitles' });
    const jobs = (state.jobs || []).filter((j) => j.state === 'running' || j.state === 'queued');
    if (jobs.length) items.push({ key: 'job', tone: 'info', icon: '◎', title: `${jobs.length} 个维护任务进行中`, desc: jobs[0].message || '', href: '#/tasks' });
    if (Number(summary.paused_tasks)) items.push({ key: 'paused', tone: 'warn', icon: 'Ⅱ', title: `${summary.paused_tasks} 个任务已暂停`, desc: '可在下载队列恢复', href: '#/downloads' });
    return items;
  }

  function updateNotifications() {
    const items = notificationItems();
    const dot = $('#notify-dot');
    if (dot) {
      dot.textContent = items.length > 99 ? '99+' : String(items.length);
      dot.classList.toggle('hidden', !items.length);
    }
    const panel = $('#notify-panel');
    if (!panel) return;
    panel.innerHTML = `<div class="notify-head"><b>通知中心</b><span>${items.length ? `${items.length} 条待处理` : '全部正常'}</span></div>
      ${items.length ? items.map((item) => `
        <a class="notify-item ${item.tone}" href="${item.href}">
          <span class="ni-icon">${item.icon}</span>
          <span class="ni-text"><b>${h(item.title)}</b><small>${h(item.desc || '')}</small></span>
          <span class="ni-go">→</span>
        </a>`).join('') : '<div class="notify-empty">没有需要处理的提醒</div>'}
      <div class="notify-foot"><a href="#/tasks">打开任务中心 →</a></div>`;
  }

  function updateSidebarCounts() {
    const s = state.stats || {};
    const status = s.status || {};
    const byModule = s.by_module || {};
    const statusBox = $('#status-list');
    if (statusBox) {
      STATUSES.forEach((item) => {
        const row = $(`#status-list [data-status="${item.key}"]`);
        if (!row) return;
        row.classList.toggle('on', state.status === item.key);
        const count = row.querySelector('i');
        if (count) count.textContent = status[item.key] || 0;
      });
    }
    MODULES.forEach((mod) => {
      const row = $(`#module-list [data-module="${mod.key}"]`);
      if (!row) return;
      row.classList.toggle('on', state.module === mod.key);
      const count = row.querySelector('i');
      if (count) count.textContent = mod.key === 'xr'
        ? (((state.stats || {}).photos || state.photo.stats || {}).total || '')
        : mod.key === 'wnacg'
          ? (((state.stats || {}).comics || state.comic.stats || {}).total || '')
          : (byModule[mod.key] || 0);
    });
    $$('#tag-list [data-tag]').forEach((row) => {
      row.classList.toggle('on', !state.siteTag && state.tag === row.dataset.tag);
    });
    $$('#tag-list [data-site-tag]').forEach((row) => {
      row.classList.toggle('on', state.siteTag === row.dataset.siteTag);
    });

    const photoMode = state.group === 'photo';
    const comicMode = state.group === 'comic';
    const photoStats = s.photos || state.photo.stats || {};
    const comicStats = s.comics || state.comic.stats || {};
    $('#nav-updates').textContent = status.update || 0;
    const activeTasks = ((state.activity && state.activity.summary) || {}).downloading || 0;
    const queuedTasks = ((state.activity && state.activity.summary) || {}).queued || 0;
    const busyTasks = activeTasks + queuedTasks;
    // 写真/漫画模式下的「采集队列」显示各自分区的排队数。
    const photoQueue = Number(photoStats.queued) || 0;
    const comicQueue = Number(comicStats.queued) || 0;
    const taskBadge = photoMode ? (photoQueue || Number(photoStats.downloading) || 0)
      : comicMode ? (comicQueue || Number(comicStats.downloading) || 0)
        : busyTasks;
    $('#nav-tasks').textContent = taskBadge || '';
    if ($('#nav-downloads')) $('#nav-downloads').textContent = busyTasks || '';
    if ($('#bnav-tasks')) $('#bnav-tasks').textContent = busyTasks || '';
    if ($('#bnav-photo-tasks')) $('#bnav-photo-tasks').textContent = (photoQueue || Number(photoStats.downloading) || 0) || '';
    if ($('#bnav-comic-tasks')) $('#bnav-comic-tasks').textContent = (comicQueue || Number(comicStats.downloading) || 0) || '';
    $('#nav-subs').textContent = s.subscriptions || 0;
    if ($('#nav-photos')) $('#nav-photos').textContent = photoStats.total || '';
    if ($('#nav-photo-undone')) $('#nav-photo-undone').textContent = photoStats.undone || '';
    if ($('#nav-photo-done')) $('#nav-photo-done').textContent = photoStats.done || '';
    if ($('#bnav-photo-pending')) $('#bnav-photo-pending').textContent = photoStats.undone || '';
    if ($('#nav-comics')) $('#nav-comics').textContent = comicStats.total || '';
    if ($('#nav-comic-undone')) $('#nav-comic-undone').textContent = comicStats.undone || '';
    if ($('#nav-comic-done')) $('#nav-comic-done').textContent = comicStats.done || '';
    if ($('#bnav-comic-pending')) $('#bnav-comic-pending').textContent = comicStats.undone || '';
    const subCounts = (s.subtitles && s.subtitles.counts) || {};
    const subBusy = (subCounts.queued || 0) + (subCounts.running || 0);
    if ($('#nav-subs-n')) $('#nav-subs-n').textContent = subBusy || '';
    $('#nav-dups').textContent = s.duplicates || 0;
    const creatorsCount = $('#nav-creators-count');
    if (creatorsCount) creatorsCount.textContent = (state.creators || []).length || '';
    $$('.snav').forEach((link) => {
      let active = link.dataset.nav === state.route.name
        || (link.dataset.nav === 'library' && state.route.name === 'module')
        || (link.dataset.nav === 'creators' && state.route.name === 'creator');
      if (state.route.name === 'photos') {
        const scope = state.route.photo_scope || 'all';
        if (link.dataset.nav === 'photos') active = scope === 'all';
        if (link.dataset.nav === 'photo-undone') active = scope === 'undone';
        if (link.dataset.nav === 'photo-done') active = scope === 'done';
      }
      if (state.route.name === 'comics') {
        const scope = state.route.comic_scope || 'all';
        if (link.dataset.nav === 'comics') active = scope === 'all';
        if (link.dataset.nav === 'comic-undone') active = scope === 'undone';
        if (link.dataset.nav === 'comic-done') active = scope === 'done';
      }
      link.classList.toggle('on', active);
    });

    $('#tag-list')?.classList.toggle('hidden', photoMode || comicMode);
    const bottom = $('#bottom-nav');
    const bottomPhoto = $('#bottom-nav-photo');
    const bottomComic = $('#bottom-nav-comic');
    if (bottom) bottom.classList.toggle('hidden', photoMode || comicMode);
    if (bottomPhoto) bottomPhoto.classList.toggle('hidden', !photoMode);
    if (bottomComic) bottomComic.classList.toggle('hidden', !comicMode);
    $$('#bottom-nav a, #bottom-nav-photo a, #bottom-nav-comic a').forEach((link) => {
      const active = link.dataset.nav === state.route.name
        || (link.dataset.nav === 'library' && (state.route.name === 'module' || state.route.name === 'creator'))
        || (link.dataset.nav === 'tasks' && state.route.name === 'downloads');
      link.classList.toggle('on', active);
    });

    const used = photoMode ? (photoStats.pdf_bytes || 0)
      : comicMode ? (comicStats.cbz_bytes || 0)
        : (s.storage_bytes || 0);
    const free = (state.health && state.health.disk_free) || 0;
    if ($('#storage-label')) $('#storage-label').textContent = photoMode ? '写真文件' : comicMode ? '漫画 CBZ' : '媒体库占用';
    $('#storage-used').textContent = fmtBytes(used);
    $('#storage-free').textContent = free ? `磁盘剩余 ${fmtBytes(free)}` : '磁盘剩余 --';
    $('#storage-eps').textContent = photoMode ? `${photoStats.done || 0} 套已合成`
      : comicMode ? `${comicStats.done || 0} 本已打包`
        : `${s.episodes_done || 0} 集`;
    const total = used + free;
    $('#storage-fill').style.width = total > 0 ? `${Math.min(100, (used / total) * 100).toFixed(2)}%` : '0%';
    if ($('#module-total')) $('#module-total').textContent = modulesOfGroup(state.group).length;
    if ($('#group-name')) $('#group-name').textContent = groupMeta(state.group).label;
    if ($('#tag-total')) $('#tag-total').textContent = ((state.tags || []).length + ((s.site_tags || []).length));
    if (state.health) {
      const ok = state.health.ffmpeg;
      const logBad = state.health.log_writable === false;
      const coverBad = state.health.covers_writable === false;
      $('#health-dot').style.background = (ok && !logBad && !coverBad) ? 'var(--ok)' : 'var(--accent)';
      if (!ok) $('#health-text').textContent = 'ffmpeg 未就绪';
      else if (logBad) $('#health-text').textContent = '日志目录不可写';
      else if (coverBad) $('#health-text').textContent = '封面目录不可写';
      else {
        const tail = state.group === 'photo' ? '写真采集' : state.group === 'comic' ? '漫画采集' : `${state.health.workers || 0} 路下载`;
        $('#health-text').textContent = `v${state.health.version || '1.15.16'} · ${tail}`;
      }
    }
  }

  function renderSidebar() {
    const status = (state.stats && state.stats.status) || {};
    const photoMode = state.group === 'photo';
    const comicMode = state.group === 'comic';
    const specialMode = photoMode || comicMode;
    $$('.snav[data-nav]').forEach((link) => {
      const groups = NAV_GROUPS[link.dataset.nav] || [];
      link.style.display = groups.includes(state.group) ? '' : 'none';
    });
    if ($('#btn-filter')) $('#btn-filter').style.display = specialMode ? 'none' : '';
    if ($('#btn-scan')) $('#btn-scan').style.display = specialMode ? 'none' : '';
    if ($('#search-input')) {
      const compact = window.matchMedia('(max-width: 620px)').matches;
      $('#search-input').placeholder = photoMode
        ? (compact ? '搜索套图…' : '搜索套图标题 / 标签…')
        : comicMode
          ? (compact ? '搜索漫画…' : '搜索漫画标题 / 作者 / 标签…')
          : (compact ? '搜索标题…' : '搜索标题 / 标签 / 站点 ID…');
    }
    if ($('#module-head')) $('#module-head').classList.toggle('hidden', specialMode);
    if ($('#module-list')) $('#module-list').classList.toggle('hidden', specialMode);
    if ($('#nav-primary-label')) $('#nav-primary-label').textContent = photoMode ? '写真' : comicMode ? '漫画' : '导航';
    if ($('#nav-tasks-label')) $('#nav-tasks-label').textContent = specialMode ? '采集队列' : '任务中心';
    if ($('#nav-tools-label')) $('#nav-tools-label').textContent = specialMode ? '管理' : '工具';
    const statusBox = $('#status-list');
    if (statusBox) {
      statusBox.innerHTML = STATUSES.map((item) => `
      <button class="sseg ${item.cls} ${state.status === item.key ? 'on' : ''}" data-action="set-status" data-status="${item.key}">
        <span class="dot"></span><span>${item.label}</span><i>${status[item.key] || 0}</i>
      </button>`).join('');
    }

    const byModule = (state.stats && state.stats.by_module) || {};
    const cross = photoMode ? 0 : ((state.stats && state.stats.cross_listed) || 0);
    const duplicates = photoMode ? 0 : ((state.stats && state.stats.duplicates) || 0);    $('#module-list').innerHTML = modulesOfGroup(state.group).map((mod) => `
      <button class="smod ${state.module === mod.key ? 'on' : ''}" data-action="set-module" data-module="${h(mod.key)}">
        <span class="ic">${h(mod.icon)}</span><span>${h(mod.label)}</span><i>${byModule[mod.key] || 0}</i>
      </button>`).join('') + (cross ? `<div class="side-note">跨模块 ${cross} 部同时收录</div>` : '') +
      (duplicates ? `<div class="side-note">同名合并 ${duplicates} 部</div>` : '');

    renderTagList();
    updateSidebarCounts();
  }

  function renderTagList() {
    const wrap = $('#tag-list');
    if (!wrap) return;
    const keyword = state.tagSearch.trim().toLowerCase();
    const excluded = new Set((state.excludedTags || []).map((t) => t.name));
    const siteTags = ((state.stats && state.stats.site_tags) || [])
      .filter((t) => !keyword || t.name.toLowerCase().includes(keyword));
    const customTags = (state.tags || [])
      .slice().sort((a, b) => (b.count || 0) - (a.count || 0))
      .filter((t) => !excluded.has(t.name))
      .filter((t) => !keyword || t.name.toLowerCase().includes(keyword));
    if (!siteTags.length && !customTags.length) {
      wrap.innerHTML = `<div class="tag-empty">${state.tags.length || (state.stats.site_tags || []).length ? '没有匹配的标签' : '还没有标签'}</div>`;
      return;
    }
    const rows = [];
    if (customTags.length) {
      rows.push('<div class="tag-group">自建标签</div>');
      rows.push(customTags.map((tag) => `
        <button class="tag-row ${state.tag === tag.name ? 'on' : ''}" data-action="set-tag" data-tag="${h(tag.name)}">
          <span class="tag-dot" style="background:${h(tag.color || '#8d94a6')}"></span>
          <span class="tag-name">${h(tag.name)}</span><i>${tag.count || 0}</i>
        </button>`).join(''));
    }
    if (siteTags.length) {
      rows.push('<div class="tag-group">题材</div>');
      rows.push(siteTags.map((tag) => `
        <button class="tag-row ${state.siteTag === tag.name ? 'on' : ''}" data-action="set-site-tag" data-site-tag="${h(tag.name)}">
          <span class="tag-dot" style="background:#7db6d9"></span>
          <span class="tag-name">${h(tag.name)}</span><i>${tag.count || 0}</i>
        </button>`).join(''));
    }
    wrap.innerHTML = rows.join('');
  }

  // ------------------------------------------------------------------- data
  async function loadModules() {
    try {
      const res = await api('/modules');
      if (res.groups && res.groups.length) GROUPS = res.groups;
      if (res.modules && res.modules.length) MODULES = res.modules;
    } catch (_) {}
  }

  let statsPromise = null;
  async function loadStats() {
    if (statsPromise) return statsPromise;
    statsPromise = (async () => {
      try { state.stats = await api(gurl('/stats?groups=0')); } catch (_) {}
      updateHeader();
      if ($('#status-list') && !$('#status-list').children.length) renderSidebar();
      else renderTagList();
      updateSidebarCounts();
    })().finally(() => { statsPromise = null; });
    return statsPromise;
  }

  async function loadTags() {
    try {
      const res = await api(gurl('/tags'));
      state.tags = res.tags || [];
      state.excludedTags = res.excluded || [];
    } catch (_) {}
    renderTagList();
    updateSidebarCounts();
  }

  async function loadHealth() {
    try { state.health = await api(gurl('/health')); } catch (_) {}
    updateSidebarCounts();
  }

  async function refreshActivity(strict = false) {
    try {
      const detailId = state.route.name === 'drama' && state.detail ? Number(state.detail.id) : 0;
      const data = await api(gurl('/activity?include_stats=0' + (detailId ? `&drama_id=${detailId}` : '')));
      const knownPhotos = (state.stats && state.stats.photos) || (state.photo && state.photo.stats);
      state.activity = data;
      state.stats = data.stats || state.stats;
      // /activity 只返回短剧/影视统计，写真统计单独来自 /photos 或 /stats?group=photo。
      if (knownPhotos && !state.stats.photos) state.stats.photos = knownPhotos;
      updateHeader();
      updateSidebarCounts();
      updateNotifications();
      updateScanBanner(data.scan);
      updateCoverBanner(data.covers);
      updateTranslateBanner(data.translate);
      updateFailureBanner(data.summary);
      if (state.route.name === 'downloads') refreshQueueLive();
      if (state.route.name === 'drama' && state.detail) {
        const activeForDetail = (data.tasks || []).filter((t) => Number(t.drama_id) === Number(state.detail.id));
        activeForDetail.forEach((task) => updateEpisodeTile(task.ep, task.state));
        if (state.detailActiveCount > 0 && activeForDetail.length === 0) {
          loadDetail(state.detail.id);
        }
        state.detailActiveCount = activeForDetail.length;
      }
      state.activityFailedAt = 0;
    } catch (err) {
      // strict 模式给轮询调度器用：连续失败要退避并提示，不能静默停在上一帧（F4）。
      state.activityFailedAt = Date.now();
      if (strict) throw err;
    }
  }

  // 旧横幅（扫描/封面/翻译）共用：总量未知时不画 3% 假进度，改成 indeterminate。
  function setBarFill(fillEl, done, total) {
    if (!fillEl) return;
    const bar = fillEl.parentElement;
    const unknown = !Number(total);
    if (bar) bar.classList.toggle('indeterminate', unknown);
    fillEl.style.width = unknown ? '32%' : `${Math.min(99.9, (Number(done) / Number(total)) * 100).toFixed(1)}%`;
  }

  function updateCoverBanner(covers) {
    const banner = $('#cover-banner');
    if (!banner) return;
    if (!covers || covers.state !== 'running') {
      banner.classList.add('hidden');
      if (state.lastCoverState === 'running' && covers && covers.state !== 'running') {
        toast(covers.message || '封面补全完成', covers.state === 'error' ? 'err' : 'ok');
        if (state.route.name === 'drama' && state.detail) loadDetail(state.detail.id);
      }
      state.lastCoverState = covers ? covers.state : 'idle';
      return;
    }
    state.lastCoverState = 'running';
    banner.classList.remove('hidden');
    $('#cover-message').textContent = covers.message || '正在处理…';
    const total = Number(covers.total) || 0;
    const done = Number(covers.done) || 0;
    $('#cover-counter').textContent = total ? `${done} / ${total} 集` : (done ? `已处理 ${done} 集` : '');
    setBarFill($('#cover-fill'), done, total);
  }

  // 批量翻译进度条：任务跑起来时显示 done/total，失败时留在屏幕上给「重试失败项」
  function updateTranslateBanner(job) {
    const banner = $('#translate-banner');
    if (!banner) return;
    const retry = $('#translate-retry');
    const dismiss = $('#translate-dismiss');
    const running = job && job.state === 'running';
    if (!running) {
      // retry_ids = 真正失败的 + 提前停止时没轮到的，重试一次都覆盖上
      const failedIds = ((job && (job.retry_ids || job.failed_ids)) || []).map(Number).filter(Boolean);
      if (failedIds.length) {
        // 有失败项：保留横幅，提示原因并允许只重试这些
        banner.classList.remove('hidden');
        $('#translate-message').textContent = job.message || `失败 ${failedIds.length} 个`;
        $('#translate-counter').textContent = `${failedIds.length} 个待重试`;
        $('#translate-fill').style.width = '100%';
        if (retry) {
          retry.classList.remove('hidden');
          retry.textContent = `重试待译 ${failedIds.length} 个`;
          retry.disabled = false;
          retry.onclick = async () => {
            retry.disabled = true;
            try {
              const res = await api(gurl('/translate'), { method: 'POST', body: { ids: failedIds, group: state.group } });
              toast(res.message || '重试已开始', 'ok');
              state.lastTranslateState = 'running';
              watchTranslateJob();
            } catch (err) {
              toast(err.message, 'err');
              retry.disabled = false;
            }
          };
        }
        if (dismiss) {
          dismiss.classList.remove('hidden');
          dismiss.onclick = () => banner.classList.add('hidden');
        }
        if (state.lastTranslateState === 'running' && job) {
          toast(job.message || '翻译完成', 'err');
          if (state.route.name === 'creators') renderCreatorsView();
          if (state.route.name === 'creator') renderCreatorVideosView(state.route.id);
          if (state.route.name === 'library' || state.route.name === 'module') loadLibrary();
        }
        state.lastTranslateState = job ? job.state : 'idle';
        return;
      }
      banner.classList.add('hidden');
      if (retry) retry.classList.add('hidden');
      if (dismiss) dismiss.classList.add('hidden');
      if (state.lastTranslateState === 'running' && job) {
        toast(job.message || '翻译完成', job.state === 'error' ? 'err' : 'ok');
        if (state.route.name === 'creators') renderCreatorsView();
        if (state.route.name === 'creator') renderCreatorVideosView(state.route.id);
        if (state.route.name === 'library' || state.route.name === 'module') loadLibrary();
      }
      state.lastTranslateState = job ? job.state : 'idle';
      return;
    }
    state.lastTranslateState = 'running';
    banner.classList.remove('hidden');
    if (retry) retry.classList.add('hidden');
    if (dismiss) dismiss.classList.add('hidden');
    $('#translate-message').textContent = job.message || '正在翻译…';
    const total = Number(job.total) || 0;
    const done = Number(job.done) || 0;
    $('#translate-counter').textContent = total ? `${done} / ${total}` : (done ? `已译 ${done} 部` : '');
    setBarFill($('#translate-fill'), done, total);
  }

  function updateFailureBanner(summary) {
    const banner = $('#failure-banner');
    if (!banner) return;
    const failed = Number(summary && summary.failed) || 0;
    // 失败数比上次多时重新弹出横幅：否则用户关过一次后，本次会话再也看不到新失败。
    if (failed > (state.lastFailureCount || 0)) state.failureDismissed = false;
    state.lastFailureCount = failed;
    const hide = !failed || state.failureDismissed || state.route.name === 'downloads';
    banner.classList.toggle('hidden', hide);
    if (failed) $('#failure-count').textContent = failed;
  }

  function updateScanBanner(scan) {
    const banner = $('#scan-banner');
    if (!scan || scan.state !== 'running') {
      banner.classList.add('hidden');
      if (state.lastScanState === 'running' && scan && scan.state !== 'running') {
        const msg = scan.state === 'done' ? '采集完成' : scan.state === 'error' ? '采集异常' : '采集已停止';
        toast(`${msg}：${scan.message || ''}`, scan.state === 'error' ? 'err' : 'ok');
        loadStats().then(() => {
          if (['library', 'module', 'creator', 'updates', 'subscriptions', 'schedules', 'creators'].includes(state.route.name)) render({ keepScroll: true });
        });
      }
      state.lastScanState = scan ? scan.state : 'idle';
      return;
    }
    state.lastScanState = 'running';
    banner.classList.remove('hidden');
    $('#scan-title').textContent = scan.module_label ? `正在采集「${scan.module_label}」` : '正在采集';
    $('#scan-message').textContent = scan.message || '准备中…';
    const detailTotal = scan.detail_total || 0;
    const detailDone = scan.detail_done || 0;
    if (detailTotal) {
      $('#scan-counter').textContent = `${detailDone} / ${detailTotal} 部`;
      setBarFill($('#scan-fill'), detailDone, detailTotal);
    } else {
      const pages = scan.pages || 0;
      const done = scan.done_pages || 0;
      $('#scan-counter').textContent = pages ? `${done} / ${pages} 页` : (done ? `已扫 ${done} 页` : '');
      setBarFill($('#scan-fill'), done, pages);
    }
  }

  // --------------------------------------------------------------------- hub
  async function renderHubView() {
    if (!state.hubOverview && !state.hubLoading) {
      state.hubLoading = true;
      api('/overview').then((full) => {
        state.hubOverview = full || {};
        state.hubLoading = false;
        if (state.route.name === 'hub') renderHubView();
      }).catch(() => {
        state.hubLoading = false;
        state.hubOverview = { by_group: {}, by_module: {}, last_scraped_at: '' };
        if (state.route.name === 'hub') renderHubView();
      });
    }
    const stats = state.hubOverview || {};
    const loading = !state.hubOverview;
    const byGroup = stats.by_group || {};
    const byModule = stats.by_module || {};
    const cards = GROUPS.map((g) => {
      const mods = modulesOfGroup(g.key);
      const total = byGroup[g.key] || 0;
      const isCurrent = state.group === g.key;
      const modChips = mods.length
        ? mods.map((m) => `<span class="hub-mod">${h(m.icon || '▶')} ${h(m.label)} <i>${loading ? '—' : (m.key === 'xr' ? (byGroup.photo || 0) : (byModule[m.key] || 0))}</i></span>`).join('')
        : '<span class="hub-mod muted">尚未接入模块</span>';
      return `<div class="hub-card ${isCurrent ? 'is-current' : ''} ${!loading && !total ? 'is-empty' : ''}">
        <div class="hub-glyph">${h(g.icon || '▶')}</div>
        <div class="hub-body">
          <h2>${h(g.label)}<span class="hub-badge">${loading ? '读取中…' : `${total} 部`}</span></h2>
          <p>${h(g.desc || '')}</p>
          <div class="hub-mods">${modChips}</div>
          <div class="hub-meta">${loading ? '正在读取分区统计…' : (stats.last_scraped_at ? `最近采集 ${shortTime(stats.last_scraped_at)}` : '尚未采集')}</div>
        </div>
        <div class="hub-acts"><button class="btn ${isCurrent ? '' : 'pri'}" data-action="enter-group" data-group="${h(g.key)}">${isCurrent ? '当前分区' : '进入'}</button></div>
      </div>`;
    }).join('');
    $('#view').innerHTML = `<div class="hub">
      <div class="hub-head">
        <h1>黄果媒体库</h1>
        <p>按分区管理不同类型的站点内容：短剧（黄果 / 野果）与欧美影视（演员订阅）。媒体库、设置与下载目录按分区互相独立。</p>
      </div>
      <div class="hub-grid">${cards}</div>
      <div class="hub-foot">
        <a class="btn sm" href="#/settings">分区设置</a>
        <a class="btn sm ghost" href="#/library">直接进媒体库</a>
        <span class="hub-hint">切换分区可随时点侧栏左下角的「切换分区」。</span>
      </div>
    </div>`;
  }

  // ----------------------------------------------------------------- library
  const actorOptionsCache = new Map();
  const actorOptionsPending = new Map();

  function refreshActorSlot() {
    const slot = $('#actor-slot');
    if (slot) slot.innerHTML = actorSelectHTML();
  }

  async function loadActorOptions() {
    const group = state.group;
    if (actorOptionsCache.has(group)) {
      state.actorOptions = actorOptionsCache.get(group);
      refreshActorSlot();
      return;
    }
    let pending = actorOptionsPending.get(group);
    if (!pending) {
      pending = api(gurl('/actor-options'))
        .then((res) => {
          const items = (res && res.items) || [];
          actorOptionsCache.set(group, items);
          return items;
        })
        .catch(() => [])
        .finally(() => actorOptionsPending.delete(group));
      actorOptionsPending.set(group, pending);
    }
    const items = await pending;
    if (state.group !== group) return;
    state.actorOptions = items;
    refreshActorSlot();
  }

  async function loadLibrary() {
    const token = ++renderToken;
    const view = $('#view');
    state.actorOptions = actorOptionsCache.get(state.group) || [];
    view.innerHTML = `<div class="toolbar"><div class="skeleton" style="width:90px;height:20px"></div><div class="skeleton" style="width:110px;height:32px"></div><div class="skeleton" style="width:520px;height:32px"></div></div>
      <div class="grid">${Array.from({ length: 12 }).map(() => '<div class="card"><div class="skeleton sk-cover"></div><div style="padding:10px"><div class="skeleton sk-line"></div><div class="skeleton sk-line" style="width:60%"></div></div></div>').join('')}</div>`;
    const params = new URLSearchParams({
      module: state.module,
      q: state.q,
      status: state.status,
      tag: state.tag,
      site_tag: state.siteTag,
      sort: state.sort,
      page: String(state.page),
      per_page: String(state.per_page),
      score_min: String(state.scoreMin || 0),
      year: String(state.year || 0),
      creator: state.actor,
    });
    // 上一个列表请求还没回来就改筛选时直接中止，不让 NAS 白跑一次 LIKE 全表扫描。
    // libraryAbort 是模块级变量（见文件下方），否则每次调用都重置为 null，abort 永不生效。
    if (libraryAbort) libraryAbort.abort();
    libraryAbort = new AbortController();
    try {
      // 演员下拉不阻塞列表：它常有一两千个订阅，慢的时候要好几秒。
      const data = await api(gurl('/dramas?' + params.toString()), { signal: libraryAbort.signal });
      if (token !== renderToken) return;
      state.items = data.items || [];
      state.total = data.total || 0;
      state.pages = data.pages || 1;
      state.page = data.page || 1;
      renderLibraryView();
      loadActorOptions();
    } catch (err) {
      if (token === renderToken) view.innerHTML = emptyHTML('加载失败', err.message, '重试', 'reload');
    }
  }

  function renderLibraryView() {
    const view = $('#view');
    const totalInLibrary = Number((state.stats || {}).total) || 0;
    const creator = state.route.name === 'creator' ? state.creatorFocus : null;
    const hasFilters = state.status !== 'all' || !!state.q || !!state.tag || !!state.siteTag || !!state.scoreMin || !!state.year;
    const empty = creator
      ? emptyHTML(
        hasFilters ? '这位博主没有符合条件的影片' : '这位博主还没有影片',
        hasFilters ? '换个状态筛选，或点「清除筛选」看全部。' : '回到演员订阅页点「立即采集」抓取这位博主的影片。',
        hasFilters ? '清除筛选' : '返回演员订阅',
        hasFilters ? 'clear-all' : 'open-creators'
      )
      : (totalInLibrary > 0
        ? emptyHTML('没有符合条件的剧集', '试试清空搜索或筛选条件。', '清除筛选', 'clear-all')
        : onboardingHTML());
    // 电影模块（欧美影视）：横版卡片网格，列更宽
    const movieGrid = state.items.length > 0
      && state.items.every((item) => moduleMediaType(item.module) === 'movie');
    resetCoverPriority();
    const showTools = totalInLibrary > 0 || !!creator;
    view.innerHTML = `${creator ? creatorVideosHeaderHTML(creator) : ''}
      ${showTools ? toolbarHTML() + activeFiltersHTML() : ''}
      ${state.items.length ? `<div class="grid ${state.density === 'compact' ? 'compact' : ''} ${state.selectMode ? 'selecting' : ''} ${movieGrid ? 'movie' : ''}">${state.items.map(cardHTML).join('')}</div>` : empty}
      ${state.items.length ? pagerHTML() : ''}`;
    syncSelectionDOM();
  }

  function onboardingHTML() {
    if (state.group === 'film') {
      return `<div class="onboarding">
        <div class="onb-glyph">▷</div>
        <h3>接入欧美影视</h3>
        <p>三步开始采集博主影片：</p>
        <ol>
          <li><b>填写站点地址</b>：设置 → 欧美影视站点，填站点根地址并测试连通。</li>
          <li><b>添加演员订阅</b>：粘贴博主页地址，自动抓取博主头像与名称。</li>
          <li><b>采集</b>：演员订阅里点「立即采集」，新影片自动下载并刮削为 Emby 电影。</li>
        </ol>
        <div class="onb-actions">
          <a class="btn pri" href="#/settings">填写站点地址</a>
          <button class="btn" data-action="creator-add">＋ 添加博主</button>
        </div>
      </div>`;
    }
    return `<div class="onboarding">
      <div class="onb-glyph">▦</div>
      <h3>先把媒体库扫进来</h3>
      <p>第一次使用按这三步走，后面基本不用管。</p>
      <ol>
        <li><b>扫描站点</b>：选择原创 / 短剧 / 漫剧，第一次建议全量。</li>
        <li><b>设置下载目录</b>：填 NAS 路径，或点“浏览”选择文件夹。</li>
        <li><b>订阅 + 定时</b>：定时扫库，发现新集自动下载。</li>
      </ol>
      <div class="onb-actions">
        <button class="btn pri" data-action="open-scan">开始采集</button>
        <a class="btn" href="#/settings">设置下载目录</a>
        <a class="btn" href="#/schedules">创建定时任务</a>
      </div>
    </div>`;
  }

  function pageAllSelected() {
    return state.items.length > 0 && state.items.every((item) => state.selected.has(item.id));
  }

  function actorFilterLabel(value) {
    const current = String(value || '');
    const opt = (state.actorOptions || []).find((o) => o.value === current);
    if (opt && opt.label) return opt.label;
    if (state.creatorFocus && String(state.creatorFocus.creator_key || '').trim()
        && current === `creator:${String(state.creatorFocus.creator_key).trim()}`) {
      return state.creatorFocus.name || state.creatorFocus.creator_key || current;
    }
    return current.split(':').slice(1).join(':');
  }

  function actorSelectHTML() {
    // 博主影片页固定按当前博主筛选，不再显示「全部演员」下拉（避免切走后又丢掉页面上下文）
    if (state.route.name === 'creator') return '';
    const options = state.actorOptions || [];
    if (!options.length && !state.actor) return '';
    const current = state.actor;
    const label = current ? actorFilterLabel(current) : '全部演员';
    return `<select class="select" id="actor-filter" title="按演员筛选">
      <option value="" ${current ? '' : 'selected'}>全部演员</option>
      ${options.map((o) => `<option value="${h(o.value)}" ${current === o.value ? 'selected' : ''}>${h(o.label)}${Number(o.count) ? ` (${o.count})` : ''}</option>`).join('')}
      ${current && !options.some((o) => o.value === current) ? `<option value="${h(current)}" selected>${h(label)}</option>` : ''}
    </select>`;
  }

  function readSavedViews() {
    try {
      const rows = JSON.parse(localStorage.getItem('hg_views') || '[]');
      return Array.isArray(rows) ? rows.filter((row) => row && row.name) : [];
    } catch (_) { return []; }
  }

  function writeSavedViews(rows) {
    state.savedViews = rows;
    localStorage.setItem('hg_views', JSON.stringify(rows));
  }

  function currentViewFilter() {
    return {
      module: state.module, status: state.status, tag: state.tag, siteTag: state.siteTag,
      scoreMin: state.scoreMin, year: state.year, sort: state.sort, q: state.q,
    };
  }

  function savedViewsHTML() {
    const rows = state.savedViews || [];
    return `<select class="select view-select" id="saved-view-select" title="保存的视图">
      <option value="">保存的视图…</option>
      ${rows.map((row, index) => `<option value="${index}">${h(row.name)}</option>`).join('')}
    </select>
    <button class="btn sm ghost" data-action="save-view" title="把当前筛选保存为视图">＋ 存视图</button>
    ${rows.length ? '<button class="btn sm ghost" data-action="delete-view" title="删除当前选中的视图">删</button>' : ''}`;
  }

  function statusChipsHTML() {
    const st = (state.stats && state.stats.status) || {};
    const creatorMode = state.route.name === 'creator';
    return `<div class="status-chips">${STATUSES.map((item) => `
      <button class="schip ${item.cls} ${state.status === item.key ? 'on' : ''}" data-action="set-status" data-status="${item.key}">
        ${item.label}${!creatorMode && st[item.key] ? `<i>${st[item.key]}</i>` : ''}
      </button>`).join('')}</div>`;
  }

  function toolbarHTML() {
    const s = state.stats || {};
    const creatorMode = state.route.name === 'creator' && !!state.creatorFocus;
    const done = creatorMode ? (Number(state.creatorFocus.done) || 0) : (s.episodes_done || 0);
    const total = creatorMode ? (Number(state.creatorFocus.videos) || 0) : (s.episodes_total || 0);
    const progress = pct(done, total);
    const sorts = [
      ['updated', '最近更新'], ['added', '最近入库'], ['score', '评分最高'],
      ['episodes', '集数最多'], ['progress', '完成度'], ['title', '标题'],
    ];
    return `<div class="toolbar">
      <div class="count">当前 <b>${state.total}</b> 条</div>
      <button class="btn sm mobile-filter" data-action="open-filter">筛选</button>
      <select class="select" id="sort-filter">
        ${sorts.map(([key, label]) => `<option value="${key}" ${state.sort === key ? 'selected' : ''}>${label}</option>`).join('')}
      </select>
      <span id="actor-slot">${actorSelectHTML()}</span>
      <button class="toggle ${state.status === 'none' ? 'on' : ''}" data-action="toggle-unwatched"><span class="sw"></span>只看未下载</button>
      <button class="toggle ${pageAllSelected() ? 'on' : ''}" data-action="select-page"><span class="sw"></span>全选当前</button>
      <button class="btn sm ${state.filteredIds.length && state.filteredIds.every((id) => state.selected.has(id)) ? 'on' : ''}" data-action="select-filtered">${state.filteredIds.length && state.filteredIds.every((id) => state.selected.has(id)) ? '已全选筛选结果' : '全选筛选结果'}</button>
      <div class="progress"><span>已下载 <b>${done}</b> / ${total} ${creatorMode ? '部' : '集'}</span><div class="pbar"><i style="width:${progress}%"></i></div></div>
      <div class="toolbar-row toolbar-extra">
        ${statusChipsHTML()}
        <div class="density-switch" title="卡片密度">
          <button class="${state.density !== 'compact' ? 'on' : ''}" data-action="set-density" data-density="comfortable" title="舒适">▦</button>
          <button class="${state.density === 'compact' ? 'on' : ''}" data-action="set-density" data-density="compact" title="紧凑">▤</button>
        </div>
        ${savedViewsHTML()}
      </div>
    </div>`;
  }

  function activeFiltersHTML() {
    const chips = [];
    if (state.module !== 'all') chips.push(['module', `模块：${moduleLabel(state.module)}`]);
    if (state.status !== 'all') chips.push(['status', `状态：${statusLabel(state.status)}`]);
    if (state.tag) chips.push(['tag', `标签：${state.tag}`]);
    if (state.siteTag) chips.push(['siteTag', `题材：${state.siteTag}`]);
    if (state.scoreMin) chips.push(['score', `评分 ≥ ${state.scoreMin.toFixed(1)}`]);
    if (state.year) chips.push(['year', `年份：${state.year}`]);
    if (state.actor && state.route.name !== 'creator') {
      chips.push(['actor', `演员：${actorFilterLabel(state.actor)}`]);
    }
    if (state.q) chips.push(['q', `搜索：${state.q}`]);
    if (!chips.length) return '';
    return `<div class="activefilters">
      ${chips.map(([kind, label]) => `<span class="fchip"><b>${h(label)}</b><span class="x" data-action="clear-filter" data-kind="${kind}" title="移除">×</span></span>`).join('')}
      <button class="fclear" data-action="clear-all">清除全部</button>
    </div>`;
  }

  function cardHTML(item) {
    const selected = state.selected.has(item.id);
    const total = item.total_ep || 0;
    const done = item.done_ep || 0;
    const progress = pct(done, total);
    const siteTags = (item.tags_site || []).slice(0, 2);
    const custom = (item.tags || []).filter((t) => t.kind !== 'system').slice(0, 1);
    const chips = siteTags.map((t) => `<span class="chip tag">${h(t)}</span>`).join('') +
      custom.map((t) => `<span class="chip custom">${h(t.name)}</span>`).join('');
    const stateCls = item.download_state === 'done' ? 'ok' : item.download_state === 'partial' ? 'warn' : item.has_update ? 'accent' : '';
    const date = item.premiered || (item.year ? String(item.year) : '');
    const scope = item.has_update ? 'new' : 'all';
    const complete = total > 0 && done >= total;
    const moduleText = ((item.module_labels && item.module_labels.length) ? item.module_labels : [item.module_label || moduleLabel(item.module)]).join(' · ');
    const isMovie = moduleMediaType(item.module) === 'movie';
    const dlLabel = item.has_update ? '补下更新' : complete ? '已下载' : done > 0 ? '继续下载' : (isMovie ? '下载影片' : '下载整部');
    // 电影卡片：模块/集数角标移到封面下方（不遮住横版封面）
    const badges = isMovie
      ? `<div class="card-badges"><span class="cbadge module ${item.module}">${h(moduleText)}</span><span class="cbadge ep">${total ? `全 ${total} 集` : '待同步'}</span></div>`
      : '';
    const coverBadges = isMovie ? '' : `
        <div class="cover-bottom">
          <span class="cbadge module ${item.module}">${h(moduleText)}</span>
          <span class="cbadge ep">${total ? `全 ${total} 集` : '待同步'}</span>
        </div>`;
    return `<article class="card ${isMovie ? 'movie' : ''} ${selected ? 'sel' : ''}" data-id="${item.id}">
      <div class="cover">
        ${coverHTML(item)}
        <div class="cover-top">
          <span class="code">#${h(item.raw_site_id || item.site_id)}</span>
          ${item.score ? `<span class="score">${Number(item.score).toFixed(1)}<span>分</span></span>` : ''}
        </div>
        <div class="check" data-action="toggle-select" data-id="${item.id}"></div>
        ${item.has_update ? '<span class="update-ribbon">有更新</span>' : ''}
        ${coverBadges}
      </div>
      <div class="body">
        ${badges}
        <h3 class="title" title="${h(item.title)}">${h(item.title)}</h3>
        <div class="meta">
          ${date ? `<span>${h(date)}</span>` : ''}
          ${item.views ? `<span>${h(item.views)} 播放</span>` : ''}
          ${isMovie && item.duration_text ? `<span>${h(item.duration_text)}</span>` : ''}
          <span class="${stateCls}">${h(downloadStateText(item))}</span>
        </div>
        <div class="chips">${chips}</div>
        <div class="card-progress ${total && done >= total ? 'done' : ''}">
          <div class="bar"><i style="width:${progress}%"></i></div><span>${done}/${total || '?'} 集</span>
        </div>
        <div class="acts">
          <button class="dl ${item.has_update && !complete ? 'update' : ''}" data-action="${complete ? 'quick-redownload' : 'quick-download'}" data-id="${item.id}" data-scope="${complete ? 'all' : scope}" title="${complete ? '重新下载并覆盖已有文件' : ''}">${complete ? '重新下载' : dlLabel}</button>
          <button class="icon" data-action="open-detail" data-id="${item.id}" title="详情">ⓘ</button>
          <button class="icon sub ${item.subscribed ? 'on' : ''}" data-action="toggle-subscription" data-id="${item.id}" title="${item.subscribed ? '取消订阅' : '订阅追更'}">◉</button>
          <button class="icon" data-action="quick-watch" data-id="${item.id}" title="观看">▶</button>
          <button class="icon fav ${item.favorite ? 'on' : ''}" data-action="toggle-fav" data-id="${item.id}" title="收藏">★</button>
        </div>
      </div>
    </article>`;
  }

  function pagerHTML() {
    const { page, pages, total } = state;
    const nums = [];
    for (let i = Math.max(1, page - 2); i <= Math.min(pages, page + 2); i++) nums.push(i);
    const btn = (p, label, disabled = false, active = false) =>
      `<button data-action="page" data-page="${p}" ${disabled ? 'disabled' : ''} class="${active ? 'active' : ''}">${label}</button>`;
    return `<div class="pager">
      ${btn(1, '«', page <= 1)}${btn(page - 1, '‹', page <= 1)}
      ${nums.map((n) => btn(n, n, false, n === page)).join('')}
      ${btn(page + 1, '›', page >= pages)}${btn(pages, '»', page >= pages)}
      <span class="info">共 ${total} 部 · ${pages} 页</span>
    </div>`;
  }

  function emptyHTML(title, desc, actionLabel, action) {
    return `<div class="empty"><div class="glyph">▦</div><h3>${h(title)}</h3><p>${h(desc || '')}</p>
      ${actionLabel ? `<button class="btn" data-action="${action}">${h(actionLabel)}</button>` : ''}</div>`;
  }

  // ---------------------------------------------------------------- selection
  function updateBatchBar() {
    const bar = $('#batchbar');
    if (!state.selected.size) {
      bar.classList.remove('show');
      bar.innerHTML = '';
      return;
    }
    const selectedItems = (state.items || []).filter((item) => state.selected.has(item.id));
    const allSubscribed = selectedItems.length > 0 && selectedItems.every((item) => item.subscribed);
    const allFavorite = selectedItems.length > 0 && selectedItems.every((item) => item.favorite);
    const hasUpdates = selectedItems.some((item) => item.has_update);
    bar.innerHTML = `<span class="n">已选 <b>${state.selected.size}</b> 项</span><span class="divider"></span>
      <button class="btn sm pri" data-action="batch-download">下载整部</button>
      <button class="btn sm" data-action="batch-download-new">只下更新</button>
      <button class="btn sm" data-action="batch-redownload">重下整部</button>
      <button class="btn sm ghost" data-action="batch-cancel-download">取消下载</button>
      <button class="btn sm ${allSubscribed ? 'sub-on' : ''}" data-action="batch-subscribe" data-mode="${allSubscribed ? 'unsubscribe' : 'subscribe'}">${allSubscribed ? '取消订阅' : '批量订阅'}</button>
      <button class="btn sm" data-action="batch-tag">加标签</button>
      <button class="btn sm" data-action="batch-scan">同步详情</button>
      <button class="btn sm" data-action="batch-covers">补集封面</button>
      <button class="btn sm" data-action="batch-fav" data-value="${allFavorite ? 0 : 1}">${allFavorite ? '取消收藏' : '收藏'}</button>
      ${hasUpdates ? '<button class="btn sm ghost" data-action="batch-clear-update">忽略更新</button>' : ''}
      <button class="btn sm ghost" data-action="batch-clear">取消选择</button>`;
    bar.classList.add('show');
  }

  function syncSelectionDOM() {
    $$('.card[data-id]').forEach((card) => {
      card.classList.toggle('sel', state.selected.has(Number(card.dataset.id)));
    });
    const toggle = $('[data-action="select-page"]');
    if (toggle) toggle.classList.toggle('on', pageAllSelected());
    updateBatchBar();
  }

  function toggleSelect(id) {
    if (state.selected.has(id)) state.selected.delete(id);
    else state.selected.add(id);
    syncSelectionDOM();
  }

  function selectPage() {
    if (pageAllSelected()) state.items.forEach((item) => state.selected.delete(item.id));
    else state.items.forEach((item) => state.selected.add(item.id));
    syncSelectionDOM();
  }

  async function selectFiltered() {
    const allSelected = state.filteredIds.length > 0 && state.filteredIds.every((id) => state.selected.has(id));
    if (allSelected) {
      state.filteredIds.forEach((id) => state.selected.delete(id));
      state.filteredIds = [];
      syncSelectionDOM();
      return;
    }
    const params = new URLSearchParams({
      module: state.module, q: state.q, status: state.status, tag: state.tag,
      site_tag: state.siteTag, sort: state.sort,
      score_min: String(state.scoreMin || 0), year: String(state.year || 0),
      creator: state.actor || '',
    });
    try {
      const res = await api(gurl('/drama-ids?' + params.toString()));
      const ids = (res.ids || []).map(Number);
      if (!ids.length) { toast('当前筛选没有剧集', 'err'); return; }
      if (ids.length > 200 && !confirm(`当前筛选共 ${ids.length} 部，确定全部选中？后续批量操作会作用于全部。`)) return;
      state.filteredIds = ids;
      state.selected = new Set(ids);
      syncSelectionDOM();
      toast(`已选中筛选结果 ${ids.length} 部`, 'ok');
    } catch (err) { toast(err.message, 'err'); }
  }

  // ------------------------------------------------------------------- detail
  async function loadDetail(id) {
    const token = ++renderToken;
    state.detail = null;
    state.detailActiveCount = 0;
    state.epSelected = new Set();
    $('#view').innerHTML = '<div class="skeleton" style="height:340px;border-radius:14px"></div>';
    try {
      const res = await api(`/dramas/${id}`);
      if (token !== renderToken) return;
      state.detail = res.drama;
      renderDetailView();
      updateDocumentTitle();
    } catch (err) {
      if (token === renderToken) $('#view').innerHTML = emptyHTML('打不开剧集', err.message, '返回媒体库', 'go-library');
    }
  }

  async function startRecollectJob(dramaId, opts = {}) {
    try {
      const res = await api(`/dramas/${dramaId}/recollect-job`, { method: 'POST', body: { force: true } });
      const job = res.job || {};
      if (!opts.silent) toast(`已加入后台任务 #${job.id}，可在任务中心看进度`, 'ok');
      watchJob(job.id, dramaId);
      return job;
    } catch (err) {
      toast(err.message, 'err');
      return null;
    }
  }

  // 维护任务（重采等）的轮询。审计 P1-3：以前最多 180 次 × 1.2s 就 return，
  // 什么也不提示，UI 永久停在「进行中」。现在不设上限，交给调度器：连续 3 次
  // 请求失败才提示「连接断了」，并给一个立即重试的按钮，后台恢复后自动继续。
  function watchJob(jobId, dramaId = 0) {
    const key = `job:${jobId}`;
    runJob({
      key,
      every: 1200,
      status: async () => (await api(`/jobs/${jobId}`)).job || {},
      onDone: (job) => {
        if (job.state === 'done') {
          toast(job.message || '后台任务完成', 'ok');
          if (dramaId && state.route.name === 'drama' && state.detail && Number(state.detail.id) === Number(dramaId)) {
            loadDetail(dramaId);
          }
          loadStats();
          refreshActivity();
          if (state.route.name === 'tasks') loadTaskCenter(false);
          if (state.route.name === 'health') loadAssetHealth(true);
        } else if (job.state === 'error') {
          toast(job.error || job.message || '后台任务失败', 'err');
          if (state.route.name === 'tasks') loadTaskCenter(false);
        }
      },
      onLost: (err, entry, recovered) => {
        if (recovered) return;
        toast('进度连接已断开，任务可能仍在后台跑；恢复后会自动继续', 'warn', {
          label: '立即重试',
          onClick: () => pollKick(key),
        });
      },
    }).catch((err) => toast(err.message, 'err'));
  }

  async function openCoverDiagnose(dramaId) {
    const modal = openModal(`
      ${modalHead('封面诊断')}
      <div class="mbody diag-body" id="diag-body"><div class="empty-line">正在逐项检查运行环境、封面目录和站点图片…</div></div>
      <div class="mfoot"><button class="btn ghost" data-close>关闭</button><button class="btn pri" id="diag-recollect">后台重采</button></div>
    `, { wide: true });
    try {
      const res = await api(`/dramas/${dramaId}/cover/diagnose`);
      const body = modal.q('#diag-body');
      body.innerHTML = `<div class="diag-head ${res.ok ? 'ok' : 'bad'}">${res.ok ? '✓ 封面链路正常' : '× 有一步失败，按红项排查'}</div>
        <div class="diag-steps">${(res.steps || []).map((step) => `
          <div class="diag-step ${step.ok ? 'ok' : 'bad'}">
            <span class="diag-ico">${step.ok ? '✓' : '×'}</span>
            <span class="diag-name">${h(step.name)}</span>
            <span class="diag-detail">${h(step.detail || '')}</span>
            <span class="diag-ms">${step.ms ? `${step.ms} ms` : ''}</span>
          </div>`).join('')}</div>
        <div class="diag-note">在 NAS 上跑时，重点看「目录可写」「拉取详情」「下载图片」三项；失败原因会直接写在这里。</div>`;
      modal.q('#diag-recollect').addEventListener('click', () => {
        modal.close();
        startRecollectJob(dramaId);
      });
    } catch (err) {
      modal.q('#diag-body').innerHTML = `<div class="empty-line">诊断失败：${h(err.message)}</div>`;
    }
  }

  function renderDetailView() {
    const d = state.detail;
    if (!d) return;
    const total = d.total_ep || 0;
    const done = d.done_ep || 0;
    const missing = Math.max(0, total - done);
    const customTags = (d.tags || []).filter((t) => t.kind !== 'system');
    const siteTags = d.tags_site || [];
    const year = d.year || (d.premiered ? String(d.premiered).slice(0, 4) : '');
    const episodes = d.episodes || [];
    const queuedCount = episodes.filter((e) => e.state === 'queued').length;
    const downloadingCount = episodes.filter((e) => e.state === 'downloading').length;
    const failedCount = episodes.filter((e) => e.state === 'failed').length;
    const doneBytes = episodes.filter((e) => e.state === 'done').reduce((sum, e) => sum + (Number(e.file_size) || 0), 0);
    const progressPct = pct(done, total);
    const estimate = d.estimate || {};
    const complete = total > 0 && done >= total;
    const epCovered = episodes.filter((e) => !!(e.cover_path || e.thumb)).length;
    const epCoverMissing = Math.max(0, episodes.length - epCovered);
    const posterOk = !!(d.cover_path || d.cover);
    const moduleText = ((d.module_labels && d.module_labels.length) ? d.module_labels : [d.module_label || moduleLabel(d.module)]).join(' · ');
    const backHref = state.detailFromCreator
      ? `#/creator/${state.detailFromCreator}`
      : `#/${state.module === 'all' ? 'library' : 'module/' + state.module}`;
    const backLabel = state.detailFromCreator ? '← 返回博主影片' : '← 返回列表';
    $('#view').innerHTML = `
      <a class="detail-back" href="${backHref}">${backLabel}</a>
      ${d.is_duplicate && d.duplicate_preferred ? `<div class="merge-banner">同名剧已保留集数更多的版本：
        <a href="#/drama/${d.duplicate_preferred.id}">${h(d.duplicate_preferred.title)}（${d.duplicate_preferred.total_ep} 集）</a>
        ，当前条目已从媒体库隐藏，文件不会删除。</div>` : ''}
      ${d.tag_excluded ? '<div class="merge-banner">该剧含有已排除的标签，已从媒体库/更新/订阅中隐藏；在「标签管理」里恢复标签后会重新显示。</div>' : ''}
      <div class="detail-hero ${moduleMediaType(d.module) === 'movie' ? 'detail-hero-movie' : ''}">
        <div class="detail-cover ${moduleMediaType(d.module) === 'movie' ? 'movie' : ''}">
          ${coverHTML(d)}
          <span class="cbadge module ${d.module}">${h(moduleText)}</span>
          ${d.score ? `<div class="score">${Number(d.score).toFixed(1)}<span>分</span></div>` : ''}
        </div>
        <div class="detail-info">
          <div class="detail-kicker">
            <span class="pill">${h(d.status_text || (total ? `更新至 ${total} 集` : '待同步'))}</span>
            ${moduleMediaType(d.module) === 'movie' ? '<span class="pill">电影</span>' : ''}
            ${d.premiered ? `<span class="pill">上线 ${h(d.premiered)}</span>` : ''}
            <span class="pill ${done >= total && total ? 'ok' : ''}">已下载 ${done} / ${total || '?'}</span>
            <span class="pill ${posterOk && !epCoverMissing ? 'ok' : 'warn'}" title="海报与分集封面完整度">
              资产 ${posterOk ? '海报✓' : '海报缺'} · 集封面 ${epCovered}/${episodes.length || 0}
            </span>
            ${d.has_update ? '<span class="pill warn">有更新</span>' : ''}
            ${d.subscribed ? '<span class="pill sub">已订阅</span>' : ''}
          </div>
          <div class="detail-title-row">
            <h1 class="detail-title">${h(d.title)}</h1>
            <button class="detail-fav ${d.favorite ? 'on' : ''}" data-action="detail-fav" title="${d.favorite ? '取消收藏' : '收藏'}">★</button>
          </div>
          ${d.title_translated && d.title_original ? `<div class="detail-orig">原文：${h(d.title_original)} <button class="linkbtn" data-action="translate-drama">重新翻译</button></div>` : `<div class="detail-orig"><button class="linkbtn" data-action="translate-drama">翻译标题</button></div>`}
          <div class="detail-meta-line">
            <span>评分 <b>${d.score ? Number(d.score).toFixed(1) : '—'}</b></span>
            <span>播放 <b>${h(d.views || '—')}</b></span>
            <span>单集 <b>${h(d.duration_text || '—')}</b></span>
            <span>年份 <b>${year || '—'}</b></span>
            <span>出品 <b>${h(d.author || (d.source === 'yeguo' ? '野果短剧' : d.source === 'ph' ? (d.creator_key || d.author || '博主') : '黄果短剧'))}</b></span>
          </div>
          <div class="detail-tags">
            ${siteTags.map((t) => `<span class="chip tag">${h(t)}</span>`).join('')}
            ${customTags.map((t) => `<span class="chip custom">${h(t.name)}<span class="x" data-action="detail-tag-remove" data-name="${h(t.name)}">×</span></span>`).join('')}
            <span class="chip add" data-action="detail-tag-add">＋ 标签</span>
          </div>
          ${(d.actors || []).length ? `<div class="detail-actors">${(d.actors || []).map((a) => {
            const file = String(a.thumb || '').replace(/\\/g, '/').split('/').pop();
            const avatar = file ? `/avatars/${encodeURIComponent(file)}` : '';
            return `<div class="actor-chip" data-action="filter-actor" data-actor="${h(a.name)}" title="筛选这位演员的影片">
              ${avatar ? `<img src="${h(avatar)}" alt="演员头像" loading="lazy" onerror="this.style.display='none'">` : '<span class="actor-fallback">☺</span>'}
              <div class="actor-text"><b>${h(a.name)}</b>${a.role ? `<small>${h(a.role)}</small>` : ''}</div>
            </div>`;
          }).join('')}</div>` : ''}
          <div class="detail-plot clamped" id="detail-plot">${h(d.description || (moduleMediaType(d.module) === 'movie' ? d.title : '') || '暂无简介')}</div>
          <button class="detail-plot-toggle" data-action="detail-plot">展开简介</button>
          <div class="detail-actions">
            <button class="btn pri" data-action="${complete ? 'detail-redownload' : 'detail-download-all'}">${complete ? '重新下载整部' : (done > 0 ? `继续下载 · 缺 ${missing} 集` : `下载全集${total ? ` · ${total} 集` : ''}`)}</button>
            <button class="btn" data-action="detail-watch">▶ 观看</button>
            <button class="btn ${d.subscribed ? 'sub-on' : ''}" data-action="detail-subscribe">${d.subscribed ? '◉ 已订阅' : '◉ 订阅追更'}</button>
            <details class="more-menu">
              <summary class="btn ghost">维护 ▾</summary>
              <div class="more-menu-body">
                <button data-action="detail-download-new" ${missing ? '' : 'disabled'}>下载新增${missing ? ` · ${missing} 集` : ''}</button>
                <button data-action="detail-redownload-selected">重下选中分集</button>
                <button data-action="detail-scan">同步详情</button>
                <button data-action="detail-recollect" title="后台重抓详情、海报与分集封面">重采本剧（后台）</button>
                <button data-action="detail-diagnose">封面诊断</button>
                <button data-action="detail-covers">补集封面</button>
                <button data-action="detail-nfo">生成 NFO</button>
                <button data-action="detail-subtitle">生成中文字幕</button>
                <button data-action="detail-folder">打开目录</button>
              </div>
            </details>
          </div>
          <div class="detail-kv">
            <div><span>总集数</span><b>${total || '—'}</b></div>
            <div><span>已下载</span><b>${done}</b></div>
            <div><span>年份</span><b>${year || '—'}</b></div>
            <div><span>存储位置</span><b class="path" title="${h(d.folder)}">${h(d.folder)}</b></div>
          </div>
        </div>
        <div class="detail-side">
          <div class="side-card">
            <div class="sc-label">下载进度</div>
            <div class="sc-big">${progressPct}<span>%</span></div>
            <div class="sc-bar"><i style="width:${progressPct}%"></i></div>
            <div class="sc-sub">${done} / ${total || '?'} 集 · 已用 ${fmtBytes(doneBytes)}</div>
          </div>
          <div class="side-card">
            <div class="sc-label">体积估算</div>
            <div class="est-row"><span>HEVC 原画</span><b>${fmtBytes(estimate.hevc || 0)}</b></div>
            <div class="est-row"><span>H264 原画</span><b>${fmtBytes(estimate.h264 || 0)}</b></div>
            <div class="est-row"><span>720P 压缩</span><b>${fmtBytes(estimate['720p'] || 0)}</b></div>
          </div>
          <div class="side-card">
            <div class="sc-label">媒体刮削</div>
            <div class="est-row"><span>NFO</span><b>自动写入</b></div>
            <div class="est-row"><span>结构</span><b>${moduleMediaType(d.module) === 'movie' ? '电影' : '电视剧'}</b></div>
            <div class="sc-sub">Emby / Jellyfin 可直接识别</div>
            <button class="btn sm" data-action="detail-nfo" style="margin-top:9px">刷新 NFO</button>
          </div>
        </div>
      </div>

      <div class="ep-panel">
        <div class="ep-head">
          <h2>${moduleMediaType(d.module) === 'movie' ? '正片' : '分集'} <small>${episodes.length} 集 · 已下载 ${done} 集 · 待下载 ${missing} 集${queuedCount ? ` · 排队 ${queuedCount}` : ''}${downloadingCount ? ` · 下载中 ${downloadingCount}` : ''}${failedCount ? ` · 失败 ${failedCount}` : ''}</small></h2>
          <div class="spacer"></div>
          <div class="ep-actions">
            <select class="select" id="detail-quality">
              <option value="hevc" ${state.quality === 'hevc' ? 'selected' : ''}>HEVC 原画</option>
              <option value="h264" ${state.quality === 'h264' ? 'selected' : ''}>H264 原画</option>
              <option value="720p" ${state.quality === '720p' ? 'selected' : ''}>720P 压缩</option>
            </select>
            <button class="btn sm" data-action="ep-select-missing">全选未下载</button>
            <button class="btn sm" data-action="ep-select-all">全选</button>
            <button class="btn sm" data-action="ep-clear">清空</button>
            <button class="btn sm pri" data-action="detail-download-selected">下载选中 <span id="ep-selected-count">0</span></button>
          </div>
        </div>
        ${episodes.length ? `<div class="ep-grid" id="ep-grid">${episodes.map(epHTML).join('')}</div><div class="ep-foot">单击分集选中，双击直接观看</div>` : emptyHTML('还没有视频数据', '点击「同步详情」拉取视频信息。', '', '')}
      </div>

      <div class="scrape-panel">
        <div class="txt">已完成分集自动生成 <b>${moduleMediaType(d.module) === 'movie' ? '与视频同名的 .nfo' : 'tvshow.nfo'}</b>、<b>poster.jpg</b>、<b>fanart.jpg</b> 与分集 NFO。<br>目录：<code>${h(d.folder)}</code></div>
        <div class="btns"><button class="btn sm" data-action="detail-nfo">刷新 NFO</button><button class="btn sm" data-action="detail-folder">打开文件夹</button></div>
      </div>`;
    updateEpSelection();
  }

  function updateEpisodeTile(number, taskState) {
    const el = $(`.ep[data-ep="${Number(number)}"]`);
    if (!el) return;
    el.classList.remove('done', 'downloading', 'queued', 'failed');
    const mapped = taskState === 'downloading' ? 'downloading' : 'queued';
    el.classList.add(mapped);
    const small = el.querySelector('small');
    if (small) small.textContent = taskState === 'downloading' ? '下载中' : '排队中';
  }

  function epHTML(ep) {
    const selected = state.epSelected.has(ep.ep);
    const stateClass = ep.state === 'done' ? 'done' : ep.state === 'downloading' ? 'downloading' : ep.state === 'queued' ? 'queued' : ep.state === 'failed' ? 'failed' : '';
    const stateText = ep.state === 'done' ? '已下载' : ep.state === 'downloading' ? '下载中' : ep.state === 'queued' ? '排队中' : ep.state === 'failed' ? '失败' : (ep.duration ? fmtDuration(ep.duration) : '待下载');
    return `<div class="ep ${stateClass} ${selected ? 'selected' : ''}" data-ep="${ep.ep}" title="${h(ep.synopsis || ep.title || '')}">
      ${ep.thumb ? `<img src="${h(ep.thumb)}" alt="第${h(ep.ep)}集封面" loading="lazy" referrerpolicy="no-referrer" ${ep.cover_url ? `data-fb="${h(ep.cover_url)}"` : ''} onerror="if(this.dataset.fb){this.src=this.dataset.fb;this.removeAttribute('data-fb')}else{this.style.display='none'}">` : ''}
      <b>${String(ep.ep).padStart(2, '0')}</b>
      <small>${stateText}</small>
      <span class="ep-dot"></span>
    </div>`;
  }

  function updateEpSelection() {
    $$('.ep[data-ep]').forEach((el) => el.classList.toggle('selected', state.epSelected.has(Number(el.dataset.ep))));
    const count = $('#ep-selected-count');
    if (count) count.textContent = state.epSelected.size;
  }

  // ---------------------------------------------------------------- downloads
  // 队列页的结构：状态卡片（点一下切分页）+ 吸顶工具条（搜索/排序/批量）+ 分页列表。
  // 关键点：失败永远单独成页并在进入时优先展示，几百条排队也不会把它顶到看不见。
  const QUEUE_TAB_STATE = { active: 'downloading,queued,paused', failed: 'failed', all: 'all' };
  const QUEUE_STATE_LABEL = {
    downloading: '下载中', queued: '排队中', failed: '失败', done: '完成', canceled: '已取消', paused: '已暂停',
  };
  let queueToken = 0;
  let queueLiveAt = 0;

  function queueState() {
    if (!state.queue) {
      state.queue = {
        tab: 'active', q: '', sort: 'auto', page: 1, pageSize: 50,
        total: 0, counts: {}, summary: {}, items: [], rendered: '', selected: new Set(),
      };
    }
    return state.queue;
  }

  function queueParams(tab, compact = false) {
    const q = queueState();
    const params = new URLSearchParams({
      limit: String(q.pageSize),
      offset: String((q.page - 1) * q.pageSize),
      q: q.q,
      sort: q.sort,
    });
    if (compact) params.set('compact', '1');
    if (state.group) params.set('group', state.group);
    if (tab !== 'done') params.set('state', QUEUE_TAB_STATE[tab] || 'all');
    return params.toString();
  }

  function queueTabTotal(tab) {
    const c = queueState().counts || {};
    if (tab === 'failed') return Number(c.failed) || 0;
    if (tab === 'all') return Number(c.all) || 0;
    if (tab === 'done') return queueDoneTotal();
    return (Number(c.downloading) || 0) + (Number(c.queued) || 0) + (Number(c.paused) || 0);
  }

  // ------------------------------------------------------------ 资产体检
  let assetData = { summary: {}, items: [], generated_at: '' };
  let assetFilter = 'all';

  const ASSET_GAP_LABEL = {
    cover: '缺海报', episode_covers: '缺集封面', path: '路径失效', duplicate: '重复条目',
  };

  function assetSummaryHTML() {
    const s = assetData.summary || {};
    const tile = (key, label, value, note, tone) => `
      <button class="asset-tile ${tone || ''} ${assetFilter === key ? 'on' : ''}" data-action="asset-filter" data-gap="${key}">
        <span class="k">${label}</span><b class="v">${value}</b><span class="s">${note}</span>
      </button>`;
    return tile('all', '待处理条目', s.items_total ?? s.gaps_total ?? 0, `${s.total || 0} 部在库`, '')
      + tile('cover', '缺海报', s.cover_missing || 0, '没有 poster.jpg', s.cover_missing ? 'bad' : '')
      + tile('episode_covers', '缺集封面', s.episodes_missing || 0, `${s.episode_missing_dramas || 0} 部已下载剧`, s.episodes_missing ? 'warn' : '')
      + tile('path', '路径失效', s.path_invalid || 0, '记录存在但文件没了', s.path_invalid ? 'bad' : '')
      + tile('duplicate', '重复条目', s.duplicates || 0, '同名合并候选', '');
  }

  function assetRowsHTML() {
    let rows = assetData.items || [];
    if (assetFilter !== 'all') rows = rows.filter((row) => (row.gaps || []).includes(assetFilter));
    if (!rows.length) {
      return emptyHTML('这一类没有缺口', '换一个筛选，或点右上角重新体检。', '重新体检', 'asset-refresh');
    }
    return rows.map((row) => `
      <div class="asset-row">
        <div class="asset-main">
          <a class="asset-title" href="#/drama/${row.id}">${h(row.title || `剧集 ${row.id}`)}</a>
          <div class="asset-badges">
            ${(row.gaps || []).map((gap) => `<span class="asset-badge ${gap}">${ASSET_GAP_LABEL[gap] || gap}</span>`).join('')}
            ${row.episodes_missing ? `<span class="asset-badge episode_covers">缺 ${row.episodes_missing} 张</span>` : ''}
          </div>
          <div class="asset-sub">${h(row.source || '')} · ${h(row.site_id || '')} · 已下载 ${row.done_ep || 0} 集</div>
        </div>
        <div class="asset-actions">
          ${(row.gaps || []).includes('cover') ? `<button class="btn sm" data-action="asset-diagnose" data-id="${row.id}">诊断</button>` : ''}
          <button class="btn sm" data-action="asset-recollect" data-id="${row.id}">后台重采</button>
          ${row.episodes_missing ? `<button class="btn sm ghost" data-action="asset-covers" data-id="${row.id}">补集封面</button>` : ''}
        </div>
      </div>`).join('');
  }

  async function renderAssetHealthView() {
    $('#view').innerHTML = `
      <div class="page-head">
        <div class="ph-main"><h1>资产体检</h1><p>只看会直接影响 Emby 展示的缺口：海报、分集封面、失效路径和重复条目。</p></div>
        <div class="right">
          <button class="btn sm" data-action="asset-refresh">重新体检</button>
          <a class="btn sm ghost" href="#/tasks">任务中心</a>
        </div>
      </div>
      <div class="asset-summary" id="asset-summary"><div class="skeleton" style="height:88px"></div></div>
      <section class="panel asset-panel">
        <div class="panel-head">
          <div class="ph-title"><h2>缺口清单</h2><span class="hint" id="asset-meta">读取中…</span></div>
          <button class="btn sm ghost" data-action="asset-recollect-batch">批量后台重采</button>
        </div>
        <div class="asset-list" id="asset-list"><div class="empty-line">体检中…</div></div>
      </section>`;
    await loadAssetHealth(true);
  }

  async function loadAssetHealth(fresh = false) {
    try {
      const res = await api(gurl(`/assets/health${fresh ? '?fresh=1' : ''}`));
      assetData = { summary: res.summary || {}, items: res.items || [], generated_at: res.generated_at || '' };
      const sum = $('#asset-summary');
      if (sum) sum.innerHTML = assetSummaryHTML();
      const list = $('#asset-list');
      if (list) list.innerHTML = assetRowsHTML();
      const meta = $('#asset-meta');
      if (meta) {
        meta.textContent = `${assetData.items.length} 条${res.truncated ? '（仅显示前 300 条）' : ''} · ${assetData.generated_at || ''}`;
      }
      const nav = $('#nav-health');
      if (nav) nav.textContent = assetData.items.length || '';
    } catch (err) {
      const list = $('#asset-list');
      if (list) list.innerHTML = emptyHTML('体检失败', err.message, '重试', 'asset-refresh');
    }
  }

  // ------------------------------------------------------------ 任务中心
  let taskBusy = false;
  let taskCenter = { summary: {}, jobs: [], downloads: [], logs: [] };

  function tcTile(label, value, note, tone, href) {
    const body = `<div class="tc-tile ${tone || ''}">
      <span class="k">${label}</span><b class="v">${value}</b><span class="s">${note || '&nbsp;'}</span>
    </div>`;
    return href ? `<a class="tc-tile-link" href="${href}">${body}</a>` : body;
  }

  function tcSummaryHTML() {
    const s = taskCenter.summary || {};
    return [
      tcTile('下载中', s.download_active || 0, s.download_queued ? `排队 ${s.download_queued}` : '队列空闲', 'blue', '#/downloads'),
      tcTile('下载失败', s.download_failed || 0, s.download_failed ? '需要处理' : '没有失败', s.download_failed ? 'bad' : '', '#/downloads'),
      tcTile('已暂停', s.download_paused || 0, s.download_paused ? '可逐条恢复' : '没有暂停', s.download_paused ? 'warn' : '', '#/downloads'),
      tcTile('维护任务', s.jobs_active || 0, s.jobs_active ? '后台执行中' : '空闲', s.jobs_active ? 'blue' : '', '#/tasks'),
      tcTile('采集', s.scan_state === 'running' ? '进行中' : '空闲', s.scan_state === 'running' ? '正在扫描站点' : '等待下次扫描', s.scan_state === 'running' ? 'blue' : '', '#/scans'),
      tcTile('写真',
        s.photo_state === 'running' ? `${s.photo_label || '任务'}中` : (s.photo_state && s.photo_state !== 'idle' ? (STATE_LABEL[s.photo_state] || '空闲') : `待采 ${s.photo_pending || 0}`),
        s.photo_failed ? `失败 ${s.photo_failed}` : (s.photo_merge_state === 'running' ? '合并中' : (s.photo_merge_queue ? `合并队列 ${s.photo_merge_queue}` : (s.photo_queue ? `下载队列 ${s.photo_queue}` : '队列正常'))),
        s.photo_failed ? 'bad' : (s.photo_state === 'running' || s.photo_merge_state === 'running' ? 'blue' : ''),
        '#/photos'),
      tcTile('字幕', s.subtitles_busy || 0, s.subtitles_failed ? `失败 ${s.subtitles_failed}` : '队列正常', s.subtitles_failed ? 'warn' : '', '#/subtitles'),
    ].join('');
  }

  function tcJobHTML(job) {
    const tone = job.state === 'error' ? 'bad' : (job.state === 'running' ? 'blue' : (job.state === 'done' ? 'good' : ''));
    const stateText = { queued: '排队', running: '进行中', done: '完成', error: '失败' }[job.state] || job.state;
    const logs = (job.logs || []).map((line) => `<div class="tc-logline ${line.level || 'info'}"><span>${h(line.at || '')}</span>${h(line.message || '')}</div>`).join('');
    // P0-5：维护任务的 progress 是 0–100 的整数，这里包一层契约渲染，别再用三段跳。
    const percent = Math.max(0, Math.min(100, Number(job.progress) || 0));
    const progress = {
      percent,
      indeterminate: job.state === 'running' && percent <= 0,
      tone: job.state === 'error' ? 'bad' : job.state === 'done' ? 'ok' : '',
      done: percent, total: null, unit: '', failed: 0,
    };
    return `<details class="tc-job ${tone}" data-job="${job.id}">
      <summary>
        <span class="tc-job-state">${stateText}</span>
        <span class="tc-job-title">${h(job.title || '')}</span>
        <span class="tc-job-time">${h(String(job.started_at || job.created_at || '').slice(11, 19))}</span>
      </summary>
      <div class="tc-job-body">
        <div class="tc-job-meta">${progressHTML(progress, { count: false })}${job.message ? h(job.message) : ''}${job.error ? `<b class="bad">${h(job.error)}</b>` : ''}</div>
        <div class="tc-job-logs">${logs || '<span class="dim">暂无日志</span>'}</div>
        ${job.drama_id ? `<a class="btn sm ghost" href="#/drama/${job.drama_id}">打开剧集</a>` : ''}
      </div>
    </details>`;
  }

  function tcDownloadsHTML() {
    const rows = taskCenter.downloads || [];
    if (!rows.length) return '<div class="tc-empty">没有最近的下载任务</div>';
    return rows.slice(0, 12).map((task) => {
      const st = task.state || '';
      const label = { queued: '排队', downloading: '下载中', done: '完成', failed: '失败', paused: '已暂停', canceled: '已取消' }[st] || st;
      return `<a class="tc-dl ${st}" href="#/drama/${task.drama_id}">
        <span class="tc-dl-state">${label}</span>
        <span class="tc-dl-title">${h(task.drama_title || task.title || `剧集 ${task.drama_id}`)}<small>第 ${task.ep} 集</small></span>
        <span class="tc-dl-num">${st === 'downloading' ? `${Math.round(Number(task.progress) || 0)}%` : (task.error ? '!' : '')}</span>
      </a>`;
    }).join('');
  }

  function tcLogsHTML() {
    const lines = taskCenter.logs || [];
    if (!lines.length) return '<div class="tc-empty">还没有日志；执行重采或扫描后会写在这里</div>';
    return lines.map((line) => {
      const level = / ERROR /.test(line) ? 'error' : (/ WARNING /.test(line) ? 'warn' : 'info');
      return `<div class="tc-logline ${level}">${h(line)}</div>`;
    }).join('');
  }

  // 写真自己的任务/队列页：只读 /api/photos/*，不混入短剧下载任务与全局维护任务。
  let photoTaskBusy = false;

  function photoTaskJobRows(status) {
    const defs = [
      ['扫描', 'scan', status.scan, '页'],
      ['采集', 'collect', status.collect, '本'],
      ['合并', 'merge', status.merge, '本'],
      ['标签', 'tag', status.tag, '本'],
    ];
    return defs.map(([label, key, job, unit]) => {
      const progress = jobProgress(job, unit);
      const state = (job && job.state) || 'idle';
      const message = (job && (job.current || job.message)) || '等待任务';
      const tone = state === 'error' ? 'failed' : (progress && progress.state === 'running' ? 'downloading' : '');
      return `<div class="tc-dl ${tone}">
        <span class="tc-dl-state">${h(STATE_LABEL[state] || state)}</span>
        <div class="tc-dl-title">
          <span>${h(label)}</span><small>${h(message)}</small>
          ${progress ? progressHTML(progress, { unit }) : ''}
        </div>
        <span class="tc-dl-num">${progress ? progressCount(progress, unit) : '—'}</span>
      </div>`;
    }).join('');
  }

  function photoTaskListRows(items, kind, limit = 50) {
    if (!items.length) {
      const text = kind === 'failed' ? '没有失败套图' : (kind === 'downloading' ? '当前没有正在下载的套图' : '没有待采集套图');
      return `<div class="tc-empty">${text}</div>`;
    }
    return items.slice(0, limit).map((item) => {
      const total = Number(item.total_images || 0);
      const done = Number(item.downloaded_images || 0);
      const error = item.error ? `<small class="bad">${h(item.error)}</small>` : '';
      const action = kind === 'failed'
        ? `<button class="btn sm pri" data-action="photo-collect" data-id="${item.id}">重试</button>`
        : (kind === 'pending' ? `<button class="btn sm" data-action="photo-collect" data-id="${item.id}">采集</button>` : '');
      return `<div class="tc-dl ${kind === 'failed' ? 'failed' : (kind === 'downloading' ? 'downloading' : '')}">
        <span class="tc-dl-state">${h(PHOTO_STATE_LABEL[item.state] || item.state || '')}</span>
        <div class="tc-dl-title"><span>${h(item.title || item.site_id || `#${item.id}`)}</span><small>${h(item.category_label || '')}</small>${error}</div>
        <span class="tc-dl-num">${total ? `${done}/${total}` : '—'}</span>
        ${action}
      </div>`;
    }).join('');
  }

  async function renderPhotoTaskCenter() {
    $('#view').innerHTML = `
      <div class="page-head">
        <div class="ph-main"><h1>写真采集队列</h1><p>只管理写真扫描、图片下载、CBZ 打包与失败重试；不混入短剧下载队列。</p><p class="hint" id="pt-root">根目录读取中…</p></div>
        <div class="right">
          <button class="btn sm" data-action="photo-task-refresh">刷新</button>
          <button class="btn sm" data-action="photo-scan-open">＋ 扫描套图</button>
          <button class="btn sm" data-action="photo-tag-sync">同步标签</button>
          <button class="btn sm ghost" data-action="photo-stop">停止队列</button>
        </div>
      </div>
      <div class="tc-summary" id="pt-kpis"><div class="skeleton" style="height:90px"></div></div>
      <div id="pt-banners"></div>
      <div class="tc-grid">
        <section class="panel tc-panel">
          <div class="panel-head"><div class="ph-title"><h2>当前任务</h2><span class="hint" id="pt-jobs-meta">读取中…</span></div></div>
          <div class="tc-jobs" id="pt-jobs"><div class="empty-line">读取中…</div></div>
        </section>
        <section class="panel tc-panel">
          <div class="panel-head"><div class="ph-title"><h2>正在下载</h2><span class="hint" id="pt-active-meta">图片进度</span></div></div>
          <div class="tc-dls" id="pt-active"><div class="empty-line">读取中…</div></div>
        </section>
        <section class="panel tc-panel">
          <div class="panel-head"><div class="ph-title"><h2>待采集</h2><span class="hint" id="pt-pending-meta"></span></div></div>
          <div class="tc-dls" id="pt-pending"><div class="empty-line">读取中…</div></div>
        </section>
        <section class="panel tc-panel">
          <div class="panel-head"><div class="ph-title"><h2>失败重试</h2><span class="hint" id="pt-failed-meta"></span></div><button class="btn sm ghost" data-action="photo-retry-failed">全部重试</button></div>
          <div class="tc-dls" id="pt-failed"><div class="empty-line">读取中…</div></div>
        </section>
      </div>`;
    await loadPhotoTaskCenter(true);
    let photoTaskTick = 0;
    pollSubscribe('tasks:photo', 4000, async () => {
      photoTaskTick += 1;
      // 状态每 2.5 秒刷新；三个列表较慢，10 秒刷一次，避免 NAS 上四个请求一起打满。
      await loadPhotoTaskCenter(false, photoTaskTick % 4 === 0);
    }, { when: () => state.route.name === 'tasks' && state.group === 'photo' && !document.hidden });
  }

  async function loadPhotoTaskCenter(initial = false, refreshLists = true) {
    if (photoTaskBusy) return;
    photoTaskBusy = true;
    try {
      const status = await api('/photos/status');
      let active = null;
      let failed = null;
      let pending = null;
      if (initial || refreshLists) {
        [active, failed, pending] = await Promise.all([
          api('/photos?state=downloading&per_page=60'),
          api('/photos?state=failed&per_page=60'),
          api('/photos?state=new&per_page=60'),
        ]);
      }
      state.photo.stats = status.stats || {};
      state.photo.scan = status.jobs.scan || null;
      state.photo.job = status.jobs.collect || null;
      // P0-4：任务中心以前漏掉 merge，合并队列在跑时四个状态卡全显示空闲
      state.photo.merge = status.jobs.merge || null;
      state.photo.tagJob = status.jobs.tag || null;
      state.photo.loaded = true;
      state.stats.photos = state.photo.stats;
      updateHeader();
      updateSidebarCounts();
      const kpis = $('#pt-kpis');
      if (kpis) kpis.innerHTML = photoStatsHTML(state.photo.stats);
      const banners = $('#pt-banners');
      if (banners) banners.innerHTML = photoBannersHTML();
      const jobs = $('#pt-jobs');
      if (jobs) jobs.innerHTML = photoTaskJobRows(status.jobs || {});
      const jm = $('#pt-jobs-meta');
      if (jm) jm.textContent = `${Number((status.jobs.collect || {}).queue ?? status.queue) || 0} 本排队`;
      const ptRoot = $('#pt-root');
      if (ptRoot) ptRoot.textContent = `写真根目录：${status.root || '未知'}`;
      const activeBox = $('#pt-active');
      if (activeBox && active) activeBox.innerHTML = photoTaskListRows(active.items || [], 'downloading');
      const am = $('#pt-active-meta');
      if (am && active) am.textContent = `${active.total || 0} 本正在下载`;
      const pendingBox = $('#pt-pending');
      if (pendingBox && pending) pendingBox.innerHTML = photoTaskListRows(pending.items || [], 'pending', 20);
      const pm = $('#pt-pending-meta');
      if (pm && pending) pm.textContent = `共 ${pending.total || 0} 本${pending.total > 20 ? ' · 显示前 20' : ''}`;
      const failedBox = $('#pt-failed');
      if (failedBox && failed) failedBox.innerHTML = photoTaskListRows(failed.items || [], 'failed');
      const fm = $('#pt-failed-meta');
      if (fm && failed) fm.textContent = `${failed.total || 0} 本`;
    } catch (err) {
      if (initial) {
        const jobs = $('#pt-jobs');
        if (jobs) jobs.innerHTML = `<div class="tc-empty">写真队列加载失败：${h(err.message)}</div>`;
      }
    } finally {
      photoTaskBusy = false;
    }
  }

  // 漫画自己的任务页：只读 /api/comics/*，不混入短剧下载与写真队列。
  function comicTaskJobRows(status) {
    const defs = [
      ['列表扫描', 'scan', status.scan, '页'],
      ['采集/下载', 'collect', status.collect, '本'],
      ['CBZ 合并', 'merge', status.merge, '本'],
    ];
    return defs.map(([label, key, job, unit]) => {
      const progress = jobProgress(job, unit);
      const state = (job && job.state) || 'idle';
      const message = (job && (job.current || job.message)) || '等待任务';
      return `<div class="tc-dl ${state === 'error' ? 'failed' : (progress && progress.state === 'running' ? 'downloading' : '')}">
        <span class="tc-dl-state">${h(STATE_LABEL[state] || state)}</span>
        <div class="tc-dl-title"><span>${h(label)}</span><small>${h(message)}</small>${progress ? progressHTML(progress, { unit }) : ''}</div>
        <span class="tc-dl-num">${progress ? progressCount(progress, unit) : '—'}</span>
      </div>`;
    }).join('');
  }

  function comicTaskListHTML(items, kind) {
    if (!items.length) {
      return `<div class="tc-empty">${kind === 'failed' ? '没有失败漫画' : kind === 'active' ? '当前没有正在采集的漫画' : '没有待采集漫画'}</div>`;
    }
    return items.slice(0, 50).map((item) => {
      const pages = Number(item.page_count || 0);
      const downloaded = Number(item.downloaded_pages || 0);
      const error = item.error ? `<small class="bad">${h(item.error)}</small>` : '';
      const retryPartial = kind === 'failed' && item.state === 'partial';
      const action = kind === 'failed'
        ? `<button class="btn sm pri" data-action="comic-collect" data-id="${item.id}" data-force="${retryPartial ? 'false' : 'true'}">${retryPartial ? '补缺页' : '重试'}</button>`
        : (kind === 'pending' ? `<button class="btn sm" data-action="comic-collect" data-id="${item.id}" data-force="true">采集</button>` : '');
      return `<div class="tc-dl ${kind === 'failed' ? 'failed' : (kind === 'active' ? 'downloading' : '')}">
        <span class="tc-dl-state">${h(COMIC_STATE_LABEL[item.state] || item.state || '')}</span>
        <div class="tc-dl-title"><span>${h(item.title || item.site_id || `#${item.id}`)}</span><small>${h(item.category_label || '')}</small>${error}</div>
        <span class="tc-dl-num">${pages ? `${downloaded}/${pages}` : '—'}</span>
        ${action}
      </div>`;
    }).join('');
  }

  async function loadComicTaskCenter(initial = false) {
    const p = state.comic;
    try {
      const [status, undone, failed, partial] = await Promise.all([
        api('/comics/status'),
        api('/comics?state=undone&per_page=100&sort=updated'),
        api('/comics?state=failed&per_page=50&sort=updated'),
        api('/comics?state=partial&per_page=50&sort=updated'),
      ]);
      p.stats = status.stats || p.stats;
      p.scan = status.scan;
      p.job = status.collect;
      p.merge = status.merge;
      const allUndone = undone.items || [];
      const active = allUndone.filter((item) => ['queued', 'downloading', 'merging'].includes(item.state));
      const pending = allUndone.filter((item) => item.state === 'new');
      const fails = [
        ...(failed.items || []),
        ...(partial.items || []),
      ];
      if (!fails.length) {
        fails.push(...allUndone.filter((item) => ['failed', 'partial'].includes(item.state)));
      }
      if ($('#ct-kpis')) $('#ct-kpis').innerHTML = comicStatsHTML(p.stats);
      if ($('#ct-banners')) $('#ct-banners').innerHTML = comicBannersHTML();
      if ($('#ct-root')) $('#ct-root').textContent = `下载根：${status.root || p.root || '未设置'}`;
      if ($('#ct-jobs')) $('#ct-jobs').innerHTML = comicTaskJobRows(status);
      if ($('#ct-active')) $('#ct-active').innerHTML = comicTaskListHTML(active, 'active');
      if ($('#ct-pending')) $('#ct-pending').innerHTML = comicTaskListHTML(pending, 'pending');
      if ($('#ct-failed')) $('#ct-failed').innerHTML = comicTaskListHTML(fails, 'failed');
      if ($('#ct-jobs-meta')) $('#ct-jobs-meta').textContent = status.active ? '后台执行中' : '空闲';
      state.stats.comics = p.stats;
      updateHeader();
    } catch (err) {
      if (initial && $('#ct-jobs')) $('#ct-jobs').innerHTML = `<div class="empty-line err">${h(err.message)}</div>`;
    }
  }

  async function renderComicTaskCenter() {
    $('#view').innerHTML = `
      <div class="page-head">
        <div class="ph-main"><h1>漫画采集队列</h1><p>只管理 Wnacg 漫画的列表扫描、详情/页表、图片下载与 CBZ 合并；不混入短剧下载和写真队列。</p><p class="hint" id="ct-root">下载根读取中…</p></div>
        <div class="right">
          <button class="btn sm" data-action="comic-task-refresh">刷新</button>
          <button class="btn sm" data-action="comic-scan-open">＋ 扫描漫画</button>
          <a class="btn sm ghost" href="#/comics">返回漫画库</a>
          <button class="btn sm ghost" data-action="comic-stop">停止采集</button>
          <button class="btn sm ghost" data-action="comic-merge-stop">停止合并</button>
        </div>
      </div>
      <div class="tc-summary" id="ct-kpis"><div class="skeleton" style="height:90px"></div></div>
      <div id="ct-banners"></div>
      <div class="tc-grid">
        <section class="panel tc-panel">
          <div class="panel-head"><div class="ph-title"><h2>当前任务</h2><span class="hint" id="ct-jobs-meta">读取中…</span></div></div>
          <div class="tc-jobs" id="ct-jobs"><div class="empty-line">读取中…</div></div>
        </section>
        <section class="panel tc-panel">
          <div class="panel-head"><div class="ph-title"><h2>正在采集</h2><span class="hint">按本进度</span></div></div>
          <div class="tc-dls" id="ct-active"><div class="empty-line">读取中…</div></div>
        </section>
        <section class="panel tc-panel">
          <div class="panel-head"><div class="ph-title"><h2>待采集</h2><span class="hint">新入库</span></div></div>
          <div class="tc-dls" id="ct-pending"><div class="empty-line">读取中…</div></div>
        </section>
        <section class="panel tc-panel">
          <div class="panel-head"><div class="ph-title"><h2>失败 / 缺页重试</h2><span class="hint">详情/页表、图片失败或源站坏页</span></div></div>
          <div class="tc-dls" id="ct-failed"><div class="empty-line">读取中…</div></div>
        </section>
      </div>`;
    await loadComicTaskCenter(true);
    pollSubscribe('tasks:comic', 4000, () => loadComicTaskCenter(false), {
      when: () => state.route.name === 'tasks' && state.group === 'comic' && !document.hidden,
    });
  }

  async function renderTaskCenter() {
    if (state.group === 'photo') { await renderPhotoTaskCenter(); return; }
    if (state.group === 'comic') { await renderComicTaskCenter(); return; }
    $('#view').innerHTML = `
      <div class="page-head">
        <div class="ph-main"><h1>任务中心</h1><p>下载、采集、补图、字幕与后台维护集中在这里；失败项永远优先显示。</p></div>
        <div class="right">
          <button class="btn sm" data-action="tc-refresh">刷新</button>
          <a class="btn sm ghost" href="#/downloads">下载队列</a>
          <a class="btn sm ghost" href="#/health">资产体检</a>
        </div>
      </div>
      <div class="tc-summary" id="tc-summary"><div class="skeleton" style="height:90px"></div></div>
      <section class="panel tc-panel tc-recent-panel">
        <div class="panel-head"><div class="ph-title"><h2>最近任务</h2><span class="hint" id="tc-recent-meta">统一进度 · 重启后仍能看到「上次中断」</span></div></div>
        <div class="tc-recent-list" id="tc-recent"><div class="empty-line">读取中…</div></div>
      </section>
      <div class="tc-grid">
        <section class="panel tc-panel">
          <div class="panel-head"><div class="ph-title"><h2>后台维护</h2><span class="hint" id="tc-jobs-meta">读取中…</span></div></div>
          <div class="tc-jobs" id="tc-jobs"><div class="empty-line">读取中…</div></div>
        </section>
        <section class="panel tc-panel">
          <div class="panel-head"><div class="ph-title"><h2>最近下载</h2><span class="hint">按失败优先排序</span></div><a class="link" href="#/downloads">全部 →</a></div>
          <div class="tc-dls" id="tc-dls"><div class="empty-line">读取中…</div></div>
        </section>
      </div>
      <section class="panel tc-panel tc-logpanel">
        <div class="panel-head">
          <div class="ph-title"><h2>运行日志</h2><span class="hint" id="tc-log-meta">最近 200 行 · data/logs/app.log</span></div>
          <div class="tc-logtools">
            <input id="tc-log-q" type="search" placeholder="搜关键词，如 重采 / 429 / 超时" autocomplete="off">
            <select id="tc-log-level"><option value="">全部级别</option><option value="ERROR">ERROR</option><option value="WARNING">WARNING</option><option value="INFO">INFO</option></select>
            <label class="mini-check"><input type="checkbox" id="tc-log-follow" checked> 自动刷新</label>
            <button class="btn sm ghost" data-action="tc-log-refresh">刷新</button>
          </div>
        </div>
        <pre class="tc-logs" id="tc-logs">读取中…</pre>
      </section>`;
    bindTaskCenter();
    await loadTaskCenter(true);
    pollSubscribe('tasks:center', 5000, () => loadTaskCenter(false), {
      when: () => state.route.name === 'tasks' && !document.hidden,
    });
  }

  function tcRecentHTML() {
    const rows = taskCenter.recent || [];
    if (!rows.length) {
      return '<div class="tc-empty">还没有登记过的长任务。扫描、采集、封面补全、翻译跑起来后会出现在这里，重启容器也不会丢。</div>';
    }
    return rows.map((row) => {
      const p = row.progress || {};
      const state = STATE_LABEL[row.state] || row.state || '';
      const progress = {
        state: row.state,
        percent: p.percent != null ? p.percent : null,
        indeterminate: !!p.indeterminate,
        tone: p.tone || '',
        done: p.done || 0,
        total: p.total != null ? p.total : null,
        unit: p.unit || '',
        failed: p.failed || 0,
      };
      const meta = [p.message || '', p.updated_at ? agoText(p.updated_at) : ''].filter(Boolean).join(' · ');
      return `<div class="tc-recent-row ${p.tone || ''}">
        <span class="tc-recent-title">${h(row.title || row.key || '')}</span>
        <span class="tc-recent-state">${h(state)}</span>
        <span class="tc-recent-prog">${progressHTML(progress, { unit: p.unit || '' })}</span>
        <span class="tc-recent-msg">${h(meta)}</span>
      </div>`;
    }).join('');
  }

  function bindTaskCenter() {
    $('#tc-log-q').addEventListener('input', debounce(() => loadTaskCenter(false, true), 350));
    $('#tc-log-level').addEventListener('change', () => loadTaskCenter(false, true));
    const prompt = $('#tc-log-q');
    if (prompt) {
      prompt.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') { event.preventDefault(); loadTaskCenter(false, true); }
      });
    }
  }

  async function loadTaskCenter(initial = false, logsOnly = false) {
    if (taskBusy) return;
    taskBusy = true;
    try {
      if (!logsOnly) {
        const data = await api(gurl('/task-center'));
        taskCenter = {
          summary: data.summary || {},
          jobs: data.jobs || [],
          recent: data.recent || [],
          downloads: data.downloads || [],
          logs: taskCenter.logs || [],
        };
        state.jobs = taskCenter.jobs;
        if (initial || !$('#tc-jobs')) {
          // 首次渲染时保留外壳，只填内容
        }
        const summary = $('#tc-summary');
        if (summary) summary.innerHTML = tcSummaryHTML();
        const jobs = $('#tc-jobs');
        if (jobs) {
          const openJobs = new Set($$('#tc-jobs details[open]').map((node) => node.dataset.job));
          jobs.innerHTML = taskCenter.jobs.length ? taskCenter.jobs.map(tcJobHTML).join('') : '<div class="tc-empty">没有后台维护任务。<br>在剧集详情点「重采本剧」会出现在这里。</div>';
          openJobs.forEach((id) => {
            const node = jobs.querySelector(`details[data-job="${id}"]`);
            if (node) node.open = true;
          });
        }
        const meta = $('#tc-jobs-meta');
        if (meta) meta.textContent = taskCenter.jobs.length ? `${taskCenter.jobs.length} 条 · 每 3 秒刷新` : '空闲';
        const recent = $('#tc-recent');
        if (recent) recent.innerHTML = tcRecentHTML();
        const recentMeta = $('#tc-recent-meta');
        if (recentMeta) recentMeta.textContent = taskCenter.recent.length ? `${taskCenter.recent.length} 条 · 统一进度 · 重启后仍可查` : '统一进度 · 重启后仍能看到「上次中断」';
        const dls = $('#tc-dls');
        if (dls) dls.innerHTML = tcDownloadsHTML();
        updateNotifications();
      }
      await loadTaskLogs();
    } catch (err) {
      if (initial) {
        const logs = $('#tc-logs');
        if (logs) logs.textContent = `任务中心加载失败：${err.message}`;
      }
    } finally {
      taskBusy = false;
    }
  }

  async function loadTaskLogs() {
    const q = ($('#tc-log-q') && $('#tc-log-q').value.trim()) || '';
    const level = ($('#tc-log-level') && $('#tc-log-level').value) || '';
    const params = new URLSearchParams({ limit: '200' });
    if (q) params.set('q', q);
    if (level) params.set('level', level);
    const res = await api(`/logs/tail?${params.toString()}`);
    taskCenter.logs = res.lines || [];
    const pre = $('#tc-logs');
    if (pre) {
      const stick = $('#tc-log-follow') && $('#tc-log-follow').checked;
      const first = pre.dataset.ready !== '1';
      const nearBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 40;
      pre.innerHTML = tcLogsHTML();
      if (stick && (nearBottom || first)) pre.scrollTop = pre.scrollHeight;
      pre.dataset.ready = '1';
    }
    const meta = $('#tc-log-meta');
    if (meta) meta.textContent = `最近 ${taskCenter.logs.length} 行 · ${res.path || 'app.log'}${q ? ` · 匹配「${q}」` : ''}`;
  }

  async function renderDownloadsView() {
    const q = queueState();
    q.q = '';
    q.sort = 'auto';
    q.page = 1;
    q.rendered = '';
    q.selected = new Set();
    $('#view').innerHTML = '<div class="skeleton" style="height:120px;border-radius:12px"></div>';
    // 先探一次计数，再决定落在哪一页：有失败就直接开在失败页，绝不让它被排队埋掉
    try {
      const probe = await api(`/tasks?limit=1&state=all${state.group ? `&group=${encodeURIComponent(state.group)}` : ''}`);
      q.counts = probe.counts || {};
      q.summary = probe.summary || {};
    } catch (_) {}
    q.tab = Number(q.counts.failed) > 0 ? 'failed' : 'active';
    await loadQueuePage(true);
  }

  async function loadQueuePage(initial = false) {
    const q = queueState();
    const token = ++queueToken;
    try {
      const res = await api(`/${q.tab === 'done' ? 'history' : 'tasks'}?${queueParams(q.tab, !initial)}`);
      if (token !== queueToken) return;
      if (res.total == null) res.total = queueTabTotal(q.tab);
      applyQueueData(res);
      if (initial || !$('#queue-list')) renderQueueShell();
      else { renderQueueList(); updateQueueTiles(); }
    } catch (err) {
      if (token !== queueToken) return;
      if (initial || !$('#queue-list')) {
        $('#view').innerHTML = emptyHTML('下载队列加载失败', err.message, '重试', 'queue-reload');
      } else {
        toast(err.message, 'err');
      }
    }
  }

  function applyQueueData(res) {
    const q = queueState();
    const isDone = q.tab === 'done';
    q.items = (isDone ? res.items : res.tasks) || [];
    if (res.total != null) q.total = Number(res.total) || 0;
    if (isDone) {
      state.history = q.items;
    } else {
      if (res.counts) q.counts = res.counts || {};
      if (res.summary) q.summary = res.summary || {};
      if ('fail_summary' in res) q.failSummary = res.fail_summary || null;
      state.tasks = q.items;
    }
    q.rendered = queueSignature(q.items);
  }

  function queueSignature(items) {
    const q = queueState();
    return items.map((it) => (q.tab === 'done' ? `${it.drama_id}:${it.ep}` : `${it.id}:${it.state}`)).join(',');
  }

  function queueDoneTotal() {
    const q = queueState();
    return Number((state.stats || {}).episodes_done) || (q.tab === 'done' ? q.total : 0);
  }

  function queueTilesHTML() {
    const q = queueState();
    const c = q.counts || {};
    const downloading = Number(c.downloading) || 0;
    const queued = Number(c.queued) || 0;
    const failed = Number(c.failed) || 0;
    const canceled = Number(c.canceled) || 0;
    const paused = Number(c.paused) || 0;
    const doneTotal = queueDoneTotal();
    const storage = fmtBytes(Number((state.stats || {}).storage_bytes) || 0);
    const tile = (key, icon, num, label, sub, extra = '') => `
      <button class="q-tile ${q.tab === key ? 'on' : ''} ${extra}" data-action="q-tab" data-tab="${key}">
        <span class="q-tile-top"><span class="q-ico">${icon}</span><b class="q-num">${num}</b></span>
        <span class="q-label">${label}</span>
        <span class="q-sub">${sub}</span>
      </button>`;
    return tile('active', '↓', downloading + queued + paused, '进行中', `${downloading} 下载 · ${queued} 排队${paused ? ` · ${paused} 暂停` : ''}`)
      + tile('failed', '!', failed, '失败', failed ? '需要处理，点进去重试' : '没有失败任务', failed ? 'danger' : '')
      + tile('done', '✓', doneTotal, '已完成', `累计 ${doneTotal} 集${doneTotal ? ` · ${storage}` : ''}`)
      + tile('all', '≡', Number(c.all) || 0, '全部任务', canceled ? `含 ${canceled} 个已取消` : '队列全部记录');
  }

  // 队列整体进度（P1-1）：完成集数 / 总集数 + 当前总速度 + 预估剩余时间。
  // 字节数来自后端 summary 的 remaining_bytes（下载中按 progress 反推、
  // 排队中按已完成任务的平均体积估），拿不到就只显示速度和剩余集数。
  function queueOverallHTML() {
    const q = queueState();
    const s = q.summary || {};
    const c = q.counts || {};
    const downloading = Number(c.downloading) || 0;
    const queued = Number(c.queued) || 0;
    const paused = Number(c.paused) || 0;
    const waiting = Number(c.waiting_disk) || 0;
    const done = Number(c.done) || 0;
    const failed = Number(c.failed) || 0;
    const active = downloading + queued + paused + waiting;
    const total = done + failed + active;
    if (!total) return '';
    const percent = Math.min(active ? 99 : 100, Math.round((done / total) * 100));
    const speed = Number(s.speed) || 0;
    const eta = Number(s.eta_seconds) || 0;
    const tone = active ? '' : (failed ? 'warn' : 'ok');
    const bits = [];
    if (active) bits.push(`剩余 ${active} 集`);
    if (failed) bits.push(`失败 ${failed} 集`);
    if (speed > 0) bits.push(`当前 ${fmtBytes(speed)}/s`);
    if (eta > 0) bits.push(`预计还要 ${fmtEta(eta)}`);
    return `<div class="jprog ${tone}">
        <div class="track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}"><i style="width:${percent}%"></i></div>
        <span class="count">整体 ${done} / ${total} 集 · ${percent}%</span>
      </div>
      <div class="q-overall-meta">${bits.length ? bits.join(' · ') : '队列空闲'}</div>`;
  }

  function queueBulkHTML() {
    const q = queueState();
    const failed = Number((q.counts || {}).failed) || 0;
    const sel = q.selected ? q.selected.size : 0;
    const total = Number(q.total) || 0;
    if (q.tab === 'failed') {
      if (!failed) return '';
      return '<button class="btn sm pri" data-action="retry-all-failed">↻ 重试全部失败</button>'
        + '<button class="btn sm ghost" data-action="clear-failed">清理失败记录</button>';
    }
    if (q.tab === 'all') {
      return (sel ? `<button class="btn sm" data-action="queue-bulk-cancel" data-mode="selected">取消选中 ${sel} 条</button>` : '')
        + '<button class="btn sm ghost" data-action="tasks-clear">清理已完成记录</button>';
    }
    // active：可勾选后取消，也可按当前筛选（搜索词 + 状态）一次取消全部
    const bits = [];
    if (sel) bits.push(`<button class="btn sm" data-action="queue-bulk-cancel" data-mode="selected">取消选中 ${sel} 条</button>`);
    if (total) {
      if (sel < total) bits.push(`<button class="btn sm ghost" data-action="queue-select-filtered">全选筛选结果</button>`);
      bits.push(`<button class="btn sm ghost" data-action="queue-bulk-cancel" data-mode="filtered">按当前筛选取消 ${total} 条</button>`);
    }
    return bits.join('');
  }

  function queueAlertHTML() {
    const q = queueState();
    const failed = Number((q.counts || {}).failed) || 0;
    if (!failed || q.tab === 'failed') return '';
    return `<button class="q-alert" data-action="q-tab" data-tab="failed">
      <span class="q-alert-dot"></span><b>${failed}</b> 个任务下载失败，点这里查看并重试<span class="q-alert-go">→</span>
    </button>`;
  }

  function queueFailureSummaryHTML() {
    const q = queueState();
    if (q.tab !== 'failed' || !q.items.length) return '';
    // 后端按错误末行聚合全部失败任务；老接口没有该字段时退回当前页聚合。
    const summary = q.failSummary;
    const groups = new Map();
    if (summary && Array.isArray(summary.errors)) {
      summary.errors.forEach((item) => groups.set(item.text, Number(item.count) || 0));
    } else {
      q.items.forEach((item) => {
        const line = String(item.error || '').split('\n').map((s) => s.trim()).filter(Boolean).slice(-1)[0] || '未知错误';
        groups.set(line, (groups.get(line) || 0) + 1);
      });
    }
    const top = [...groups.entries()].sort((a, b) => b[1] - a[1]).slice(0, 2);
    const total = Number(summary && summary.total) || Number(q.total) || q.items.length;
    return `<div class="q-fail-summary">
      <div class="q-fail-main">
        <b>${total} 个失败任务</b>
        ${top.map(([text, n], i) => `<span>${i === 0 ? '最多' : '其次'} ${n} 条：${h(String(text).slice(0, 110))}</span>`).join('')}
      </div>
      <div class="q-fail-note">同类错误反复出现时，先检查站点播放接口，不建议直接逐条重试。</div>
    </div>`;
  }

  function updateQueueTiles() {
    const tiles = $('#q-tiles');
    if (tiles) tiles.innerHTML = queueTilesHTML();
    const overall = $('#q-overall');
    if (overall) overall.innerHTML = queueOverallHTML();
    const bulk = $('#q-bulk');
    if (bulk) bulk.innerHTML = queueBulkHTML();
    const alert = $('#q-alert');
    if (alert) alert.innerHTML = queueAlertHTML();
    const summary = $('#q-fail-summary');
    if (summary) summary.innerHTML = queueFailureSummaryHTML();
    updateQueueToggleLabel();
  }

  function updateQueueToggleLabel() {
    const btn = document.querySelector('[data-action="queue-toggle"]');
    if (!btn) return;
    const paused = !!((queueState().summary || {}).paused);
    btn.textContent = paused ? '▶ 继续队列' : 'Ⅱ 暂停队列';
    btn.classList.toggle('pri', paused);
  }

  function renderQueueShell() {
    const q = queueState();
    const summary = q.summary || (state.activity && state.activity.summary) || {};
    $('#view').innerHTML = `
      <div class="page-head queue-head">
        <h1>下载队列</h1><p>进行中、失败与历史分开看，失败永远排在最前</p>
        <div class="right">
          <button class="btn sm ${summary.paused ? 'pri' : ''}" data-action="queue-toggle">${summary.paused ? '▶ 继续队列' : 'Ⅱ 暂停队列'}</button>
          <button class="btn sm ghost" data-action="queue-reload">刷新</button>
        </div>
      </div>
      <div class="q-tiles" id="q-tiles">${queueTilesHTML()}</div>
      <div class="q-overall" id="q-overall">${queueOverallHTML()}</div>
      <div class="q-toolbar">
        <label class="q-search"><span>⌕</span><input id="q-search" type="search" placeholder="搜索剧名或站点 ID…" value="${h(q.q)}" autocomplete="off"><button class="clr" data-action="q-search-clear" title="清空">×</button></label>
        <select class="select" id="q-sort">
          <option value="auto" ${q.sort === 'auto' ? 'selected' : ''}>智能排序：失败优先</option>
          <option value="new" ${q.sort === 'new' ? 'selected' : ''}>最新任务在前</option>
          <option value="title" ${q.sort === 'title' ? 'selected' : ''}>按剧名排序</option>
        </select>
        <div class="q-bulk" id="q-bulk">${queueBulkHTML()}</div>
      </div>
      <div id="q-alert">${queueAlertHTML()}</div>
      <div id="q-fail-summary">${queueFailureSummaryHTML()}</div>
      <div class="q-list" id="queue-list"></div>
      <div class="pager" id="q-pager"></div>`;
    renderQueueList();
    updateQueuePager();
    bindQueueSearch();
  }

  function bindQueueSearch() {
    const input = $('#q-search');
    if (!input) return;
    const apply = () => {
      queueState().q = input.value.trim();
      queueState().page = 1;
      loadQueuePage();
    };
    input.addEventListener('input', debounce(apply, 320));
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') { event.preventDefault(); apply(); }
    });
  }

  function queueEmptyHTML() {
    const q = queueState();
    if (q.q) return emptyHTML('没有匹配的任务', `没找到和「${q.q}」相关的队列记录。`, '清空搜索', 'q-search-reset');
    if (q.tab === 'failed') return emptyHTML('没有失败任务', '所有任务都跑通了，队列很干净。', '', '');
    if (q.tab === 'done') return emptyHTML('还没有已完成的分集', '下载完成的集会按时间倒序列在这里。', '去媒体库', 'open-library');
    if (q.tab === 'all') return emptyHTML('队列里没有任务', '去媒体库挑剧集开始下载，任务会出现在这里。', '去媒体库', 'open-library');
    return emptyHTML('队列空闲', '没有正在下载或排队的任务。', '去媒体库', 'open-library');
  }

  function renderQueueList() {
    const q = queueState();
    const list = $('#queue-list');
    if (!list) return;
    const items = q.items || [];
    if (!items.length) {
      list.innerHTML = queueEmptyHTML();
      updateQueuePager();
      return;
    }
    let html = '';
    let lastState = '';
    items.forEach((item, index) => {
      if (q.tab === 'all') {
        const st = String(item.state || 'done');
        if (st !== lastState) { html += queueGroupHTML(st); lastState = st; }
      }
      html += q.tab === 'done' ? historyRow(item) : taskRow(item, index);
    });
    const anchor = window.scrollY;
    list.innerHTML = html;
    if (anchor) window.scrollTo(0, anchor);
    const summary = $('#q-fail-summary');
    if (summary) summary.innerHTML = queueFailureSummaryHTML();
    updateQueuePager();
  }

  function queueGroupHTML(st) {
    const q = queueState();
    const n = Number((q.counts || {})[st]) || 0;
    return `<div class="q-group ${st}"><span>${QUEUE_STATE_LABEL[st] || st}</span><i>${n} 个任务</i></div>`;
  }

  function queueMetaHTML(task, st, index) {
    const q = queueState();
    const bits = [`第 ${task.ep} 集`, moduleLabel(task.module), QUALITY_LABEL[task.quality] || task.quality || ''];
    if (st === 'downloading' && task.started_at) bits.push(`开始于 ${shortTime(task.started_at)}`);
    if ((st === 'done' || st === 'canceled') && task.finished_at) bits.push(shortTime(task.finished_at));
    const body = bits.filter(Boolean).map((bit) => `<span>${h(bit)}</span>`).join('<i>·</i>');
    if (st === 'failed') {
      const line = String(task.error || '').split('\n').map((s) => s.trim()).filter(Boolean).slice(-1)[0] || '未知错误';
      return `<div class="q-meta">${body}<i>·</i><button class="q-err" data-action="task-error" data-id="${task.id}" title="${h(task.error || '')}">${h(line.slice(0, 90))}</button></div>`;
    }
    return `<div class="q-meta">${body}</div>`;
  }

  function queueOps(task, st) {
    if (st === 'failed') {
      return `<button class="btn sm pri" data-action="task-retry" data-id="${task.id}" data-drama="${task.drama_id}" data-ep="${task.ep}" title="重新下载这一集">↻ 重试</button>`
        + `<button class="q-icon" data-action="task-error" data-id="${task.id}" title="查看完整错误">ⓘ</button>`
        + `<button class="q-icon danger" data-action="task-delete" data-id="${task.id}" title="移除这条失败记录">✕</button>`;
    }
    if (st === 'downloading' || st === 'queued') {
      return (st === 'queued' ? `<button class="btn sm ghost" data-action="task-bump" data-id="${task.id}" title="排到队列最前面">置顶</button>` : '')
        + `<button class="btn sm ghost" data-action="task-pause" data-id="${task.id}" title="暂停这一集，稍后可恢复">暂停</button>`
        + `<button class="btn sm ghost" data-action="task-cancel" data-id="${task.id}" title="取消这一集">取消</button>`;
    }
    if (st === 'paused') {
      return `<button class="btn sm pri" data-action="task-resume" data-id="${task.id}" title="重新排队下载这一集">继续</button>`
        + `<button class="btn sm ghost" data-action="task-cancel" data-id="${task.id}" title="取消这一集">取消</button>`;
    }
    return `<button class="q-icon" data-action="open-detail" data-id="${task.drama_id}" title="打开详情">ⓘ</button>`
      + `<button class="q-icon" data-action="task-retry" data-id="${task.id}" data-drama="${task.drama_id}" data-ep="${task.ep}" title="重新下载">↻</button>`;
  }

  function taskRow(task, index) {
    const st = String(task.state || 'queued');
    const progress = Math.max(0, Math.min(100, Number(task.progress) || 0));
    const speed = Number(task.speed) || 0;
    // 下载中一律封顶 99%：后端进度可能已经 99.6，四舍五入成 100% 会让人以为卡死（P1-2）。
    const pct = st === 'done' ? 100 : Math.min(99, Math.floor(progress));
    const pos = (queueState().page - 1) * queueState().pageSize + index + 1;
    let bar;
    if (st === 'failed') bar = '<span class="q-prog-na">等待重试</span>';
    else if (st === 'queued') {
      bar = `<span class="q-queue-pos">${queueState().tab === 'active' ? `队列第 ${pos} 位` : '等待中'}</span>`;
    } else {
      bar = `<div class="q-bar ${st === 'done' ? 'done' : ''}"><span style="width:${pct}%"></span></div><b class="q-pct">${pct.toFixed(0)}%</b>`;
    }
    const selectable = st === 'queued' || st === 'downloading' || st === 'paused';
    const checked = !!queueState().selected && queueState().selected.has(Number(task.id));
    return `<div class="qrow ${st}${checked ? ' sel' : ''}" data-task-id="${task.id}">
      <span class="q-lead">${selectable ? `<input type="checkbox" class="q-check" data-q-check="${task.id}" ${checked ? 'checked' : ''} aria-label="选中任务">` : ''}<span class="q-badge ${st}">${QUEUE_STATE_LABEL[st] || st}</span></span>
      <div class="q-main"><a class="q-title" href="#/drama/${task.drama_id}">${h(task.drama_title || '')}</a>${queueMetaHTML(task, st, index)}</div>
      <div class="q-prog">${bar}</div>
      <div class="q-size">${task.size ? fmtBytes(task.size) : '—'}</div>
      <div class="q-speed">${st === 'downloading' && speed ? `${fmtBytes(speed)}/s` : ''}</div>
      <div class="q-ops">${queueOps(task, st)}</div>
    </div>`;
  }

  function historyRow(item) {
    return `<div class="qrow done history">
      <span class="q-badge done">完成</span>
      <div class="q-main"><a class="q-title" href="#/drama/${item.drama_id}">${h(item.title)}</a>
        <div class="q-meta"><span>第 ${item.ep} 集</span><i>·</i><span>${h(moduleLabel(item.module))}</span>${item.downloaded_at ? `<i>·</i><span>${h(shortTime(item.downloaded_at))}</span>` : ''}</div></div>
      <div class="q-prog"><div class="q-bar done"><span style="width:100%"></span></div></div>
      <div class="q-size">${item.file_size ? fmtBytes(item.file_size) : '—'}</div>
      <div class="q-speed"></div>
      <div class="q-ops"><button class="q-icon" data-action="open-detail" data-id="${item.drama_id}" title="打开详情">ⓘ</button></div>
    </div>`;
  }

  function updateQueuePager() {
    const el = $('#q-pager');
    if (!el) return;
    const q = queueState();
    const pages = Math.max(1, Math.ceil(q.total / q.pageSize));
    if (q.page > pages) q.page = pages;
    const btn = (p, label, disabled = false, active = false) =>
      `<button data-action="q-page" data-page="${p}" ${disabled ? 'disabled' : ''} class="${active ? 'active' : ''}">${label}</button>`;
    const nums = [];
    for (let i = Math.max(1, q.page - 2); i <= Math.min(pages, q.page + 2); i++) nums.push(i);
    const unit = q.tab === 'done' ? '集' : '条';
    el.innerHTML = `${btn(1, '«', q.page <= 1)}${btn(q.page - 1, '‹', q.page <= 1)}`
      + nums.map((n) => btn(n, n, false, n === q.page)).join('')
      + `${btn(q.page + 1, '›', q.page >= pages)}${btn(pages, '»', q.page >= pages)}`
      + `<span class="info">共 ${q.total} ${unit} · ${q.page}/${pages} 页</span>`
      + `<select class="select sm" id="q-size">${[50, 100, 200].map((n) => `<option value="${n}" ${q.pageSize === n ? 'selected' : ''}>${n} 条/页</option>`).join('')}</select>`;
  }

  function patchQueueRows(items) {
    items.forEach((task) => {
      const row = document.querySelector(`.qrow[data-task-id="${task.id}"]`);
      if (!row) return;
      const pct = Math.max(0, Math.min(100, Number(task.progress) || 0));
      const bar = row.querySelector('.q-bar span');
      if (bar) bar.style.width = `${task.state === 'done' ? 100 : pct}%`;
      const pctEl = row.querySelector('.q-pct');
      if (pctEl) pctEl.textContent = task.state === 'queued' ? '排队' : `${pct.toFixed(0)}%`;
      const sizeEl = row.querySelector('.q-size');
      if (sizeEl) sizeEl.textContent = task.size ? fmtBytes(task.size) : '—';
      const speedEl = row.querySelector('.q-speed');
      if (speedEl) speedEl.textContent = task.state === 'downloading' && Number(task.speed) ? `${fmtBytes(task.speed)}/s` : '';
    });
  }

  // 轮询只做增量：成员没变就只改进度条/体积/速度，避免整页每两秒重画一次
  async function refreshQueueLive(force = false) {
    const q = queueState();
    if (state.route.name !== 'downloads' || document.hidden || !$('#queue-list')) return;
    if (!force && Date.now() - queueLiveAt < 1200) return;
    queueLiveAt = Date.now();
    const token = ++queueToken;
    try {
      const res = await api(`/${q.tab === 'done' ? 'history' : 'tasks'}?${queueParams(q.tab)}`);
      if (token !== queueToken || state.route.name !== 'downloads') return;
      const prevSig = q.rendered;
      const prevTotal = q.total;
      applyQueueData(res);
      updateQueueTiles();
      if (q.rendered !== prevSig || q.total !== prevTotal) renderQueueList();
      else { patchQueueRows(q.items); updateQueuePager(); }
    } catch (_) {}
  }

  // ------------------------------------------------------------------ updates
  async function renderUpdatesView() {
    const token = ++renderToken;
    $('#view').innerHTML = '<div class="skeleton" style="height:120px;border-radius:12px"></div>';
    try {
      const res = await api(gurl('/updates'));
      if (token !== renderToken) return;
      const items = res.items || [];
      $('#view').innerHTML = `
        <div class="page-head"><h1>更新提醒</h1><p>发现新分集，一键补全</p>
          <div class="right">${items.length ? '<button class="btn pri" data-action="update-all">一键下载全部更新</button>' : ''}</div></div>
        ${items.length ? items.map(updateRow).join('') : emptyHTML('暂时没有更新', '重新扫描模块后，新分集会自动出现在这里。', '去采集', 'open-scan')}`;
    } catch (err) {
      if (token === renderToken) $('#view').innerHTML = emptyHTML('加载失败', err.message, '重试', 'reload');
    }
  }

  function updateRow(item) {
    const added = Math.max(0, (item.total_ep || 0) - (item.prev_total_ep || 0));
    return `<div class="update-row">
      <img src="${h(thumbURL(item.cover, 240, item.updated_at))}" alt="${h(item.title || '')}" loading="lazy" decoding="async" onerror="this.style.visibility='hidden'">
      <div>
        <div class="update-title">${h(item.title)}</div>
        <div class="update-sub">${h(item.module_label || '')} · 已下载 ${item.done_ep || 0}/${item.total_ep || 0} 集 · ${h(item.status_text || '')}</div>
        <div class="update-delta">↑ 新增 ${added} 集${item.prev_total_ep ? `（${item.prev_total_ep} → ${item.total_ep}）` : ''}</div>
      </div>
      <div class="update-actions">
        <button class="btn sm pri" data-action="update-download" data-id="${item.id}">下载更新</button>
        <button class="btn sm" data-action="open-detail" data-id="${item.id}">详情</button>
        <button class="btn sm ghost" data-action="update-ignore" data-id="${item.id}">忽略</button>
      </div>
    </div>`;
  }

  // -------------------------------------------------------------- subscriptions
  async function renderSubscriptionsView() {
    const token = ++renderToken;
    $('#view').innerHTML = '<div class="skeleton" style="height:120px;border-radius:12px"></div>';
    try {
      const params = new URLSearchParams({
        page: String(state.subPage), per_page: String(state.subPerPage), q: state.subQ || '',
      });
      const res = await api(gurl('/subscriptions?' + params.toString()));
      if (token !== renderToken) return;
      state.subscriptions = res.items || [];
      state.subTotal = Number(res.total) || 0;
      state.subPages = Number(res.pages) || 0;
      state.subPage = Number(res.page) || 1;
      state.subUpdates = Number(res.updates) || 0;
      state.subAuto = Number(res.auto) || 0;
      const from = state.subTotal ? (state.subPage - 1) * state.subPerPage + 1 : 0;
      const to = Math.min(state.subTotal, state.subPage * state.subPerPage);
      $('#view').innerHTML = `
        <div class="page-head"><h1>订阅追更</h1><p>扫库发现新分集后自动下载；可单独设置画质</p>
          <div class="right">
            <button class="btn sm" data-action="sub-download-all">下载全部更新</button>
            <button class="btn pri" data-action="open-scan">＋ 开始采集</button>
          </div></div>
        <div class="summary-row">
          <span>订阅 <b>${state.subTotal}</b> 部</span>
          <span class="accent">有更新 <b>${state.subUpdates}</b></span>
          <span class="ok">自动下载 <b>${state.subAuto}</b></span>
        </div>
        <div class="list-toolbar">
          <input id="sub-q" type="search" value="${h(state.subQ)}" placeholder="搜索标题 / 站点 ID…" autocomplete="off">
          <button class="btn sm ghost" data-action="sub-search">搜索</button>
          ${state.subPages > 1 ? `<span class="list-page">第 <b>${state.subPage}</b> / ${state.subPages} 页 · ${from}–${to} / ${state.subTotal}</span>
            <button class="btn sm ghost" data-action="sub-prev" ${state.subPage <= 1 ? 'disabled' : ''}>上一页</button>
            <button class="btn sm ghost" data-action="sub-next" ${state.subPage >= state.subPages ? 'disabled' : ''}>下一页</button>` : ''}
        </div>
        ${state.subscriptions.length ? state.subscriptions.map(subRow).join('') : emptyHTML(state.subQ ? '没有匹配的订阅' : '还没有订阅',
          state.subQ ? '换个关键词试试。' : '在媒体库卡片上点 ◉，或进入详情页点「订阅追更」。', '', '')}`;
      const sq = $('#sub-q');
      if (sq) sq.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') { event.preventDefault(); $('[data-action="sub-search"]')?.click(); }
      });
    } catch (err) {
      if (token === renderToken) $('#view').innerHTML = emptyHTML('订阅页加载失败', err.message, '重试', 'reload');
    }
  }

  function subRow(item) {
    const total = item.total_ep || 0;
    const done = item.done_ep || 0;
    const progress = pct(done, total);
    const quality = item.sub_quality || state.quality;
    const lastAuto = item.last_auto_at ? `上次自动 ${shortTime(item.last_auto_at)} +${item.last_auto_count || 0} 集` : '尚未自动下载';
    return `<div class="sub-row">
      <img src="${h(thumbURL(item.cover, 240, item.updated_at))}" alt="${h(item.title || '')}" loading="lazy" decoding="async" onerror="this.style.visibility='hidden'">
      <div class="sub-main">
        <div class="sub-title">${h(item.title)}
          ${item.has_update ? '<span class="badge red">有更新</span>' : ''}
          <span class="badge ${item.sub_auto ? 'amber' : ''}">${item.sub_auto ? '自动下载' : '仅提醒'}</span>
        </div>
        <div class="sub-meta">
          <span>${h(item.module_label || '')}</span>
          <span>已下载 ${done}/${total || '?'} 集</span>
          <span>${h(QUALITY_LABEL[quality] || quality)}</span>
          <span>${h(lastAuto)}</span>
        </div>
        <div class="sub-progress"><div class="bar"><i style="width:${progress}%"></i></div><span>${progress}%</span></div>
      </div>
      <div class="sub-actions">
        <select class="select" data-sub-quality data-id="${item.id}">
          <option value="hevc" ${quality === 'hevc' ? 'selected' : ''}>HEVC 原画</option>
          <option value="h264" ${quality === 'h264' ? 'selected' : ''}>H264 原画</option>
          <option value="720p" ${quality === '720p' ? 'selected' : ''}>720P 压缩</option>
        </select>
        <label class="sub-auto"><input type="checkbox" data-sub-auto data-id="${item.id}" ${item.sub_auto ? 'checked' : ''}> 自动下载新集</label>
        <div class="line">
          <button class="btn sm pri" data-action="sub-download" data-id="${item.id}">下载更新</button>
          <button class="btn sm" data-action="open-detail" data-id="${item.id}">详情</button>
          <button class="btn sm ghost" data-action="sub-unsubscribe" data-id="${item.id}">取消</button>
        </div>
      </div>
    </div>`;
  }

  // ----------------------------------------------------------------- creators
  function creatorVideosHeaderHTML(creator) {
    const name = creator.name || creator.creator_key || '博主';
    const avatar = creator.avatar
      ? `<img class="creator-avatar" src="${h(creator.avatar)}" alt="${h(name)}" loading="lazy" onerror="this.style.display='none'">`
      : `<div class="creator-avatar creator-avatar-empty">${h(String(name).trim().charAt(0).toUpperCase() || '?')}</div>`;
    const videos = Number(creator.videos) || 0;
    const done = Number(creator.done) || 0;
    const downloading = Number(creator.downloading) || 0;
    const pending = Number(creator.translate_pending) || 0;
    return `<div class="creator-videos-head" id="creator-videos-head">
      <button class="btn sm ghost creator-back" data-action="open-creators">← 返回演员订阅</button>
      <div class="creator-videos-id">
        ${avatar}
        <div class="creator-videos-meta">
          <h1>${h(name)}</h1>
          <p>共 ${videos} 部影片 · 已下载 ${done} 部${downloading ? ` · 下载中 ${downloading} 部` : ''}${pending ? ` · 待翻译 ${pending} 部` : ''}</p>
        </div>
      </div>
      <div class="right">
        <button class="btn sm" data-action="creator-scan" data-id="${creator.id}">立即采集</button>
        <button class="btn sm" data-action="creator-translate" data-id="${creator.id}" ${pending ? '' : 'disabled title="该博主的标题都已是中文"'}>翻译标题${pending ? ` (${pending})` : ''}</button>
      </div>
    </div>`;
  }

  async function renderCreatorVideosView(creatorId) {
    const token = ++renderToken;
    const view = $('#view');
    let creator = (state.creators || []).find((c) => Number(c.id) === Number(creatorId)) || null;
    if (!creator) view.innerHTML = '<div class="skeleton" style="height:120px;border-radius:12px"></div>';
    try {
      // 每次进入都刷新博主统计（影片/已下载/待译），列表数据走 /api/dramas?creator=creator:KEY
      const res = await api(gurl('/creator-subs'));
      if (token !== renderToken) return;
      state.creators = res.items || [];
      creator = state.creators.find((c) => Number(c.id) === Number(creatorId)) || null;
    } catch (err) {
      if (token !== renderToken) return;
      if (!creator) {
        view.innerHTML = emptyHTML('打不开博主影片', err.message, '返回演员订阅', 'open-creators');
        return;
      }
    }
    if (!creator) {
      view.innerHTML = emptyHTML('找不到这个博主', '演员订阅可能已被删除。', '返回演员订阅', 'open-creators');
      return;
    }
    const key = String(creator.creator_key || '').trim();
    if (!key) {
      view.innerHTML = emptyHTML('这位博主缺少 creator_key', '回到演员订阅页点「刷新资料」重新抓取后再试。', '返回演员订阅', 'open-creators');
      return;
    }
    const prev = state.creatorFocus;
    const switching = state.creatorFresh
      || !prev
      || Number(prev.id) !== Number(creator.id)
      || state.actor !== `creator:${key}`;
    state.creatorFocus = creator;
    state.creatorFresh = false;
    if (switching) {
      // 只保留当前博主筛选；搜索/状态/标签/排序全部回到默认，打开就是该博主的完整影片列表
      state.actor = `creator:${key}`;
      state.module = 'all';
      state.q = '';
      state.status = 'all';
      state.tag = '';
      state.siteTag = '';
      state.scoreMin = 0;
      state.year = 0;
      state.sort = 'updated';
      state.page = 1;
      state.selected.clear();
      state.filteredIds = [];
      if ($('#search-input')) $('#search-input').value = '';
      if ($('#search-wrap')) $('#search-wrap').classList.remove('has');
    }
    updateDocumentTitle();
    await loadLibrary();
  }

  async function renderCreatorsView() {
    const token = ++renderToken;
    $('#view').innerHTML = '<div class="skeleton" style="height:120px;border-radius:12px"></div>';
    try {
      const res = await api(gurl('/creator-subs'));
      if (token !== renderToken) return;
      state.creators = res.items || [];
      const enabled = state.creators.filter((c) => c.enabled).length;
      const auto = state.creators.filter((c) => c.auto_download).length;
      const videos = state.creators.reduce((sum, c) => sum + (c.videos || 0), 0);
      const done = state.creators.reduce((sum, c) => sum + (c.done || 0), 0);
      const phCount = state.creators.filter((c) => String(c.source || 'ph') === 'ph').length;
      const xhCount = state.creators.filter((c) => String(c.source || 'ph') === 'xh').length;
      const site = state.creatorSite || 'all';
      const visible = site === 'all' ? state.creators : state.creators.filter((c) => String(c.source || 'ph') === site);
      const baseOk = !!res.base;
      $('#view').innerHTML = `
        <div class="page-head"><h1>演员订阅</h1><p>订阅博主主页，扫描遍历全部翻页；新影片自动下载并刮削为 Emby 电影。也可以只粘贴一个视频地址，下载单部影片。</p>
          <div class="right">
            <button class="btn sm" data-action="creator-download-all">下载全部未完成</button>
            <button class="btn sm" data-action="open-scan">扫描全部博主</button>
            ${Number(res.translate_pending) ? `<button class="btn sm" data-action="creator-translate-all">翻译待译 ${res.translate_pending}</button>` : ''}
            <button class="btn" data-action="video-add">＋ 单个影片</button>
            <button class="btn pri" data-action="creator-add">＋ 添加博主</button>
          </div></div>
        <div class="creator-summary">
          <div class="glyph">▷</div>
          <div class="info">
            <b>欧美影视站点 ${baseOk ? '已配置' : '未配置'} <span class="site-pill ${baseOk ? 'ok' : 'warn'}" style="margin-left:6px">${baseOk ? h(res.base) : '去设置页填写'}</span></b>
            <span>订阅 <b style="display:inline;color:var(--text)">${state.creators.length}</b> 位博主（启用 ${enabled} · 自动下载 ${auto}） · 影片 <b style="display:inline;color:var(--text)">${videos}</b> 部 · 已下载 <b style="display:inline;color:var(--text)">${done}</b> 部 · Pornhub ${phCount} / xHamster ${xhCount}</span>
          </div>
          <div class="right">
            <button class="btn sm" data-action="site-check" data-source="ph">测试连接</button>
            <a class="btn sm ghost" href="#/settings">站点设置</a>
          </div>
        </div>
        <div class="creator-site-filter" style="display:flex;gap:8px;align-items:center;margin:8px 0 10px">
          <span class="hint">按站点：</span>
          ${[['all', '全部站点', state.creators.length], ['ph', 'Pornhub', phCount], ['xh', 'xHamster', xhCount]].map(([key, label, n]) => `<button class="btn sm ${site === key ? 'pri' : 'ghost'}" data-action="creator-site-filter" data-site="${key}">${label} <b>${n}</b></button>`).join('')}
        </div>
        ${state.creators.length
          ? (visible.length ? `<div class="creator-grid">${visible.map(creatorCard).join('')}</div>`
            : emptyHTML('这个站点还没有订阅', '换一个站点筛选，或点「全部站点」查看全部。', '', ''))
          : emptyHTML('还没有演员订阅', '粘贴博主页地址（model / channels / users 页面链接）订阅博主，头像与名称会自动抓取。', '添加博主', 'creator-add')}`;
    } catch (err) {
      if (token === renderToken) $('#view').innerHTML = emptyHTML('演员订阅加载失败', err.message, '重试', 'reload');
    }
  }

  function videoSourceLabel(value) {
    const key = String(value || 'tagged');
    if (key === 'both') return '上传+标记';
    if (key === 'upload') return '仅上传';
    return '仅标记';
  }

  function creatorCard(item) {
    const quality = item.quality || '';
    const vsrc = item.video_sources || 'tagged';
    const cname = item.name || item.creator_key || '博主';
    const avatarInner = item.avatar
      ? `<img class="creator-avatar" src="${h(item.avatar)}" alt="${h(item.name || '演员头像')}" loading="lazy" onerror="this.style.display='none'">`
      : `<div class="creator-avatar creator-avatar-empty">${h((item.name || '?').trim().charAt(0).toUpperCase())}</div>`;
    const avatar = `<button type="button" class="creator-avatar-btn" data-action="creator-videos" data-id="${item.id}" title="查看 ${h(cname)} 的影片" aria-label="查看 ${h(cname)} 的影片">${avatarInner}<span class="creator-avatar-go" aria-hidden="true">▶</span></button>`;
    const lastScan = item.last_scan_at
      ? `上次采集 ${shortTime(item.last_scan_at)}${Number(item.last_new_count) ? ` · 新增 ${item.last_new_count} 部` : ''}`
      : '尚未采集';
    return `<div class="creator-card ${item.enabled ? '' : 'off'}">
      <div class="creator-head">
        ${avatar}
        <div class="creator-id">
          <div class="creator-name"><button type="button" class="creator-name-link" data-action="creator-videos" data-id="${item.id}" title="查看这位博主的影片">${h(cname)}</button>
            ${item.enabled ? '' : '<span class="badge">已停用</span>'}
            <span class="badge ${item.auto_download ? 'amber' : ''}">${item.auto_download ? '自动下载' : '仅采集'}</span>
            <span class="badge">${item.source === 'xh' ? 'xHamster' : 'Pornhub'}</span>
            <span class="badge">${videoSourceLabel(vsrc)}</span>
            ${Number(item.translate_pending) ? `<span class="badge">待译 ${item.translate_pending}</span>` : ''}
          </div>
          <div class="creator-url" title="${h(item.page_url || '')}">${h(item.page_url || item.creator_key || '')}</div>
        </div>
      </div>
      <div class="creator-stats">
        <div class="creator-stat"><b>${item.videos || 0}</b><span>影片</span></div>
        <div class="creator-stat ok"><b>${item.done || 0}</b><span>已下载</span></div>
        <div class="creator-stat ${Number(item.downloading) ? 'accent' : ''}"><b>${item.downloading || 0}</b><span>下载中</span></div>
        <div class="creator-stat"><b>${Number(item.max_pages) > 0 ? item.max_pages : '全部'}</b><span>采集页数</span></div>
      </div>
      <div class="creator-meta"><span>${h(lastScan)}</span></div>
      <div class="creator-foot">
        <select data-creator-sources data-id="${item.id}" title="采集哪些视频">
          <option value="tagged" ${vsrc === 'tagged' ? 'selected' : ''}>仅标记</option>
          <option value="upload" ${vsrc === 'upload' ? 'selected' : ''}>仅上传</option>
          <option value="both" ${vsrc === 'both' ? 'selected' : ''}>上传 + 标记</option>
        </select>
        <select data-creator-quality data-id="${item.id}">
          <option value="" ${!quality ? 'selected' : ''}>默认画质</option>
          <option value="hevc" ${quality === 'hevc' ? 'selected' : ''}>HEVC 原画</option>
          <option value="h264" ${quality === 'h264' ? 'selected' : ''}>H264 原画</option>
          <option value="720p" ${quality === '720p' ? 'selected' : ''}>720P 压缩</option>
        </select>
        <label class="creator-auto"><input type="checkbox" data-creator-auto data-id="${item.id}" ${item.auto_download ? 'checked' : ''}> 自动下载新片</label>
        <div class="creator-actions">
          <button class="btn sm pri" data-action="creator-scan" data-id="${item.id}">立即采集</button>
          <button class="btn sm" data-action="creator-translate" data-id="${item.id}" ${Number(item.translate_pending) ? '' : 'disabled title="该演员的标题都已是中文"'}>翻译标题${Number(item.translate_pending) ? ` (${item.translate_pending})` : ''}</button>
          <button class="btn sm" data-action="creator-refresh" data-id="${item.id}">刷新资料</button>
          <button class="btn sm ghost" data-action="creator-probe" data-id="${item.id}" title="抓一页博主页，看解析到多少条">解析诊断</button>
          <button class="btn sm ghost" data-action="creator-toggle" data-id="${item.id}">${item.enabled ? '停用' : '启用'}</button>
          <button class="btn sm ghost" data-action="creator-delete" data-id="${item.id}">删除</button>
        </div>
      </div>
    </div>`;
  }

  function openVideoAddModal() {
    const modal = openModal(`
      ${modalHead('添加单个影片')}
      <div class="mbody">
        <div class="field"><label>影片详情页地址</label>
          <input id="video-url" type="text" placeholder="Pornhub: https://…/view_video.php?viewkey=…　xHamster: https://xhamster.com/videos/…">
          <div class="help">粘贴视频页链接：Pornhub 链接里需含 viewkey=；xHamster 支持 https://xhamster.com/videos/&lt;slug&gt;-&lt;id&gt;。只入库这一部影片，不需要订阅整个博主；添加后可直接选画质下载。</div>
        </div>
        <div class="scan-note" style="margin-top:12px">「自动下载最短时长」只拦截后台自动下载，手动添加/下载不受限制。</div>
      </div>
      <div class="mfoot"><button class="btn ghost" data-close>取消</button><button class="btn pri" id="video-save">添加影片</button></div>
    `);
    modal.q('#video-save').addEventListener('click', async () => {
      const url = modal.q('#video-url').value.trim();
      if (!url) { toast('请填写影片地址', 'err'); return; }
      modal.q('#video-save').disabled = true;
      try {
        const res = await api('/film/video', { method: 'POST', body: { url } });
        modal.close();
        toast(res.message || '已添加影片', 'ok');
        loadStats();
        if (state.route.name === 'creators') renderCreatorsView();
        if (res.drama_id) openDownloadDialog([res.drama_id]);
      } catch (err) {
        modal.q('#video-save').disabled = false;
        toast(err.message, 'err');
      }
    });
  }

  function openCreatorAddModal() {
    const modal = openModal(`
      ${modalHead('添加演员订阅')}
      <div class="mbody">
        <div class="field"><label>博主页地址</label>
          <input id="creator-url" type="text" placeholder="Pornhub: /model/用户名 或 xHamster: /creators/… /channels/… /pornstars/… /users/…/videos">
          <div class="help">粘贴博主主页或视频列表页链接，名称与头像会自动抓取。支持 Pornhub 的 model / channels / users / pornstar 页面与 xHamster 的 creators / channels / pornstars / users/…/videos 页面。同名博主已在其它站点订阅时不会重复添加，会提示已有站点。</div>
        </div>
        <div class="field"><label>采集哪些视频</label>
          <div style="display:flex;gap:16px;align-items:center">
            <label class="checkbox-line"><input type="checkbox" id="creator-src-upload" checked> 已上传的视频</label>
            <label class="checkbox-line"><input type="checkbox" id="creator-src-tagged" checked> 标记的视频</label>
          </div>
          <div class="help">pornstar 主页有两条列表：她上传的视频 / 打了她标记的视频。可单选，也可以两个都选。</div>
        </div>
        <div class="field"><label>下载画质</label>
          <select id="creator-quality">
            <option value="">跟随分区默认</option>
            <option value="hevc">HEVC 原画（取最高画质直链）</option>
            <option value="h264">H264 原画</option>
            <option value="720p">720P</option>
          </select></div>
        <div class="field"><label>采集页数上限（0 = 全部页）</label><input type="number" id="creator-pages" min="0" value="0"></div>
        <label class="checkbox-line" style="margin-bottom:7px"><input type="checkbox" id="creator-auto" checked> 扫描发现新影片时自动下载</label>
        <label class="checkbox-line"><input type="checkbox" id="creator-enabled" checked> 立即启用订阅</label>
        <div class="scan-note" style="margin-top:12px">需要先到「设置 → 欧美影视站点」填写站点根地址。采集会遍历该博主全部翻页，每部影片单独刮削为 Emby 电影（标题自动翻译可用设置开关）。</div>
      </div>
      <div class="mfoot"><button class="btn ghost" data-close>取消</button><button class="btn pri" id="creator-save">添加订阅</button></div>
    `);
    modal.q('#creator-save').addEventListener('click', async () => {
      const url = modal.q('#creator-url').value.trim();
      if (!url) { toast('请填写博主页地址', 'err'); return; }
      const isXh = /xhamster\./i.test(url);
      const srcs = [];
      if (!isXh) {
        if (modal.q('#creator-src-upload').checked) srcs.push('upload');
        if (modal.q('#creator-src-tagged').checked) srcs.push('tagged');
        if (!srcs.length) { toast('请至少选择一种视频来源（已上传 / 标记）', 'err'); return; }
      }
      const payload = {
        url,
        quality: modal.q('#creator-quality').value,
        max_pages: Number(modal.q('#creator-pages').value) || 0,
        auto_download: modal.q('#creator-auto').checked,
        enabled: modal.q('#creator-enabled').checked,
        video_sources: isXh ? 'tagged' : srcs.join(','),
      };
      modal.q('#creator-save').disabled = true;
      try {
        const res = await api(gurl('/creator-subs'), { method: 'POST', body: payload });
        modal.close();
        toast(res.message || '已添加演员订阅', res.warning ? '' : 'ok');
        renderCreatorsView();
      } catch (err) {
        toast(err.message, 'err');
        modal.q('#creator-save').disabled = false;
      }
    });
  }

  // ----------------------------------------------------------------- schedules
  const WEEKDAY_LABELS = ['一', '二', '三', '四', '五', '六', '日'];

  async function renderSchedulesView() {
    const token = ++renderToken;
    $('#view').innerHTML = '<div class="skeleton" style="height:120px;border-radius:12px"></div>';
    try {
      const res = await api(gurl('/schedules'));
      if (token !== renderToken) return;
      state.schedules = res.items || [];
      const runningId = res.active_schedule_id;
      const marks = res.marks || [];
      const markLabel = (key) => {
        const m = marks.find((x) => x.module === key);
        if (!m || !m.full_at) return '<span style="color:var(--dim)">未全量</span>';
        return `已全量 <span style="color:var(--dim)">${h(shortTime(m.full_at) || '')}</span>`;
      };
      $('#view').innerHTML = `
        <div class="page-head"><h1>定时任务</h1><p>增量模式：已经完整翻完过一遍的模块只扫最新 1 页，没全量过的模块先全量扫一次并记录；手动「开始采集」且不限页数即视为全量</p>
          <div class="right"><button class="btn pri" data-action="sched-new">＋ 新建定时任务</button></div></div>
        <div class="summary-row">
          <span>任务 <b>${state.schedules.length}</b> 个</span>
          <span class="ok">启用 <b>${state.schedules.filter((s) => s.enabled).length}</b></span>
          <span>${runningId ? `正在由任务 #${runningId} 执行` : '调度器运行中'}</span>
        </div>
        ${marks.length ? `<div class="summary-row" style="margin:8px 0 4px">全量覆盖：${marks.map((m) => `<span>${h(moduleLabel(m.module))} ${markLabel(m.module)}</span>`).join('')}</div>` : ''}
        <div class="summary-row" style="margin:0 0 4px">
          <button class="btn sm" data-action="mark-full">把现有库标记为已全量</button>
          <span style="color:var(--dim)">老库早先手动扫过但没记录时点这个，避免定时任务再全量跑一遍</span>
        </div>
        ${state.schedules.length ? `<div class="sched-grid">${state.schedules.map((s) => scheduleCard(s, runningId)).join('')}</div>`
          : emptyHTML('还没有定时任务', '例如每天 03:00 自动扫全库，扫完后自动补下订阅剧的新集。', '新建定时任务', 'sched-new')}
        <div class="scan-note" style="margin-top:14px">增量规则：某模块第一次被定时任务扫到、且从没全量过，会完整扫一遍并记录；之后每次只扫最新 1 页抓更新。手动「开始采集」且不限页数也算全量。时区跟随服务器本地时间（当前为 Asia/Shanghai），离线期间错过的任务不补跑。</div>`;
    } catch (err) {
      if (token === renderToken) $('#view').innerHTML = emptyHTML('定时任务加载失败', err.message, '重试', 'reload');
    }
  }

  function scheduleCard(schedule, runningId) {
    const days = new Set(schedule.weekdays || []);
    const modules = (schedule.modules || []).map(moduleLabel).join(' / ') || '全部模块';
    const excludeCount = (schedule.photo_exclude || []).length;
    const moduleText = `${modules}${excludeCount ? ` · 排除 ${excludeCount} 个分类` : ''}`;
    const running = Number(runningId) === Number(schedule.id);
    return `<div class="sched-card ${schedule.enabled ? '' : 'off'}">
      <div class="sched-top">
        <div class="sched-time">${h(schedule.time)}</div>
        <div style="flex:1;min-width:0">
          <div class="sched-name">${h(schedule.name)}</div>
          <div class="sched-days">${WEEKDAY_LABELS.map((label, i) => `<span class="${days.has(i) ? 'on' : ''}">${label}</span>`).join('')}</div>
        </div>
        <span class="badge ${running ? 'amber' : schedule.enabled ? 'green' : ''}">${running ? '执行中' : schedule.enabled ? '启用' : '暂停'}</span>
      </div>
      <div class="sched-meta">
        <span>模块：<b>${h(moduleText)}</b></span>
        <span>下次：<b>${h(shortTime(schedule.next_run_at) || '—')}</b></span>
      </div>
      <div class="sched-meta">
        <span>上次：<b>${h(shortTime(schedule.last_run_at) || '—')}</b></span>
        <span>${h(schedule.last_status || '等待执行')}${schedule.last_message ? ` · ${h(schedule.last_message)}` : ''}</span>
      </div>
      <div class="sched-actions">
        <button class="btn sm pri" data-action="sched-run" data-id="${schedule.id}">立即执行</button>
        <button class="btn sm" data-action="sched-toggle" data-id="${schedule.id}">${schedule.enabled ? '暂停' : '启用'}</button>
        <button class="btn sm" data-action="sched-edit" data-id="${schedule.id}">编辑</button>
        <button class="btn sm ghost" data-action="sched-delete" data-id="${schedule.id}">删除</button>
      </div>
    </div>`;
  }

  async function openScheduleModal(schedule = null) {
    const editing = !!schedule;
    const current = schedule || {
      name: '每日全量扫库', time: '03:00', weekdays: [0, 1, 2, 3, 4, 5, 6],
      modules: modulesOfGroup(state.group).map((m) => m.key), details: 1, enabled: 1,
      photo_exclude: [],
    };
    const days = new Set((current.weekdays || []).map(Number));
    const modules = new Set(current.modules || []);
    const photoExclude = new Set(current.photo_exclude || []);
    let photoCats = [];
    if (state.group === 'photo') {
      try {
        const res = await api('/photos/categories');
        photoCats = (res.items || []).filter((item) => item.kind !== 'external');
      } catch (_) {}
    }
    const catDepth = (item) => item.kind === 'group' ? 0 : item.kind === 'channel' ? 1 : 2;
    const photoExcludeHTML = state.group === 'photo' ? `
        <div class="field"><label>排除子模块 / 子分类</label>
          <div class="photo-scan-cats" style="max-height:240px">
            ${photoCats.length ? photoCats.map((item) => `<label class="check-card ${item.kind === 'group' ? 'group' : ''}"><input type="checkbox" class="sched-photo-exclude" value="${h(item.key)}" ${photoExclude.has(String(item.key)) ? 'checked' : ''}><span class="name" style="padding-left:${catDepth(item) * 12}px">${h(item.label)}</span><span class="desc">${item.kind === 'group' ? '整组' : h(item.key)}</span></label>`).join('') : '<div class="help">还没有分类数据，先到写真页点「刷新分类」。</div>'}
          </div>
          <div class="help" style="margin-top:8px">只影响当前定时任务：勾选后扫描时跳过这些分类，勾选一级分组会跳过整组。写真设置里的全局排除仍然生效。已选 <b id="sched-photo-exclude-count">${photoExclude.size}</b> 个。</div>
        </div>` : '';
    const modal = openModal(`
      ${modalHead(editing ? '编辑定时任务' : '新建定时任务')}
      <div class="mbody">
        <div class="field"><label>任务名称</label><input id="sched-name" type="text" value="${h(current.name || '')}" placeholder="每日全量扫库"></div>
        <div class="field"><label>执行时间</label><input id="sched-time" type="time" value="${h(current.time || '03:00')}"></div>
        <div class="field"><label>执行日</label><div class="fchips" id="sched-days">
          ${WEEKDAY_LABELS.map((label, i) => `<button class="gb ${days.has(i) ? 'on' : ''}" data-day="${i}">周${label}</button>`).join('')}
        </div></div>
        <div class="field"><label>采集模块</label><div class="scan-options">
          ${modulesOfGroup(state.group).map((m) => `<label class="check-card"><input type="checkbox" class="sched-module" value="${h(m.key)}" ${modules.has(m.key) ? 'checked' : ''}><span class="name">${h(m.label)}</span></label>`).join('')}
        </div>${state.group === 'photo' ? '<div class="help">写真分区只有「写真套图」一个模块，排除范围在下面按子分类选择。</div>' : ''}</div>
        ${photoExcludeHTML}
        <label class="checkbox-line" style="margin-bottom:8px"><input type="checkbox" id="sched-details" ${current.details ? 'checked' : ''}> ${state.group === 'photo' ? '同步详情与标签（写真采集必需，用于按标签筛选）' : '同步详情与分集（自动下载必需）'}</label>
        <label class="checkbox-line"><input type="checkbox" id="sched-enabled" ${current.enabled ? 'checked' : ''}> 创建后立即启用</label>
        <div class="scan-note" style="margin-top:12px">${state.group === 'photo' ? '写真定时任务只扫最新 1 页，扫描完成后自动入队新套图（最多 50 本），打包 CBZ 后删除原图。这个任务勾选的排除分类只对本任务生效；写真设置里的全局排除仍会叠加。写真任务需要单独创建，不能和短剧/欧美模块混排。' : '定时任务执行的是全量扫库（最新 + 热播 + 精选 / 演员订阅），会按订阅设置自动下载新集。'}</div>
      </div>
      <div class="mfoot"><button class="btn ghost" data-close>取消</button><button class="btn pri" id="sched-save">保存</button></div>
    `, { wide: true });
    $$('#sched-days .gb', modal.mask).forEach((btn) => btn.addEventListener('click', () => btn.classList.toggle('on')));
    $$('.sched-photo-exclude', modal.mask).forEach((box) => box.addEventListener('change', () => {
      const count = modal.q('#sched-photo-exclude-count');
      if (count) count.textContent = $$('.sched-photo-exclude', modal.mask).filter((item) => item.checked).length;
    }));
    modal.q('#sched-save').addEventListener('click', async () => {
      const name = modal.q('#sched-name').value.trim() || '全量扫库';
      const time = modal.q('#sched-time').value || '03:00';
      const selectedDays = $$('#sched-days .gb', modal.mask).filter((b) => b.classList.contains('on')).map((b) => Number(b.dataset.day));
      const selectedModules = $$('.sched-module', modal.mask).filter((i) => i.checked).map((i) => i.value);
      if (!selectedDays.length) { toast('至少选择一天', 'err'); return; }
      if (!selectedModules.length) { toast('至少选择一个模块', 'err'); return; }
      const payload = {
        name, time, weekdays: selectedDays, modules: selectedModules, group: state.group,
        details: modal.q('#sched-details').checked,
        enabled: modal.q('#sched-enabled').checked,
      };
      if (state.group === 'photo') {
        payload.photo_exclude = $$('.sched-photo-exclude', modal.mask).filter((i) => i.checked).map((i) => i.value);
      }
      try {
        if (editing) await api(`/schedules/${schedule.id}`, { method: 'PUT', body: payload });
        else await api('/schedules', { method: 'POST', body: payload });
        modal.close();
        toast(editing ? '定时任务已更新' : '定时任务已创建', 'ok');
        renderSchedulesView();
      } catch (err) { toast(err.message, 'err'); }
    });
  }

  // --------------------------------------------------------------------- photos
  const PHOTO_STATES = [
    { key: 'all', label: '全部' },
    { key: 'failed', label: '失败' },
    { key: 'favorite', label: '收藏' },
  ];
  const PHOTO_STATE_LABEL = { new: '待采集', queued: '排队中', downloading: '下载中', merging: '合并中', done: '已合成', failed: '合成失败', partial: '部分合成' };

  function photoSynthSwitchHTML(stats = {}) {
    const p = state.photo;
    const scope = p.scope || 'all';
    const done = Number(stats.done || 0);
    const undone = Number(stats.undone != null ? stats.undone : Math.max(0, Number(stats.total || 0) - done));
    return `<div class="photo-synth-switch">
      <a class="photo-synth ok ${scope === 'done' ? 'on' : ''}" href="#/photos/done">
        <span class="photo-synth-icon">✓</span>
        <span class="photo-synth-body"><b>${done}</b><em>已下载合成</em><small>CBZ 已生成，可直接打开</small></span>
      </a>
      <a class="photo-synth miss ${scope === 'undone' ? 'on' : ''}" href="#/photos/undone">
        <span class="photo-synth-icon">○</span>
        <span class="photo-synth-body"><b>${undone}</b><em>未下载合成</em><small>待采集 / 合成中 / 失败 / 部分合成</small></span>
      </a>
    </div>`;
  }

  function photoStatsHTML(stats = {}) {
    return `<div class="photo-kpis">
      <div><b>${stats.total || 0}</b><span>套图</span></div>
      <div class="ok"><b>${stats.done || 0}</b><span>已下载合成</span></div>
      <div class="warn"><b>${stats.undone || 0}</b><span>未下载合成</span></div>
      <div class="${Number(stats.failed) ? 'bad' : ''}"><b>${stats.failed || 0}</b><span>失败</span></div>
      <div><b>${stats.images || 0}</b><span>图片</span></div>
      <div><b>${fmtBytes(stats.pdf_bytes || 0)}</b><span>文件体积</span></div>
    </div>${photoSynthSwitchHTML(stats)}`;
  }

  // P0-7：终态至少保留 10 分钟供前端展示，结果（成功/失败数）不会一闪而过；
  // 用户可以手动收起，收起后按 finished_at 记住，不会被 2 秒轮询又刷出来。
  const PHOTO_TERMINAL_KEEP_MS = 10 * 60 * 1000;

  function photoTerminalVisible(key, job) {
    if (!job || !TERMINAL_STATES.has(String(job.state || ''))) return false;
    const finished = parseTime(job.finished_at);
    if (!finished || Date.now() - finished > PHOTO_TERMINAL_KEEP_MS) return false;
    return !state.photo.dismissed.has(`${key}:${job.finished_at}`);
  }

  function photoJobHTML(label, job, opts = {}) {
    if (!job) return '';
    const options = typeof opts === 'string' ? { tone: opts } : (opts || {});
    const progress = jobProgress(job, options.unit || '');
    if (!progress) return '';
    const key = options.key || '';
    const terminal = TERMINAL_STATES.has(progress.state);
    if (terminal && (!key || !photoTerminalVisible(key, job))) return '';
    const tone = terminal ? (progress.tone || '') : (options.tone || 'busy');
    const message = (terminal ? job.message : (job.current || job.message)) || '准备中…';
    const tagTotal = Number(job.detail_total || 0);
    const tagInfo = !terminal && tagTotal
      ? ` · 标签 ${Number(job.detail_done || 0)}/${tagTotal}${Number(job.detail_failed || 0) ? `（失败 ${Number(job.detail_failed || 0)}）` : ''}`
      : '';
    const extra = Number(job.queue || progress.queue || 0) ? ` · 队列 ${job.queue || progress.queue}` : '';
    const sub = terminal ? '' : progressSubline(progress);
    // 运行中补一句「最后一次进度更新」：超过 45 秒没动就直说，别让用户猜是不是卡死。
    const stamp = job.updated_at || progress.updated_at || job.started_at || '';
    const ago = terminal || !stamp ? '' : agoText(stamp);
    const stale = !terminal && stamp && Date.now() - parseTime(stamp) > 45000;
    const subline = terminal ? '' : [sub, ago ? (stale ? `${ago}没更新，上游可能较慢` : `更新于 ${ago}`) : ''].filter(Boolean).join(' · ');
    const title = terminal ? `${label}${STATE_LABEL[progress.state] || ''}` : label;
    return `<div class="photo-banner ${tone} ${progress.indeterminate ? 'indeterminate' : ''}">
      ${terminal ? '' : '<div class="photo-pulse"></div>'}
      <div class="photo-banner-text">
        <b>${h(title)}</b>
        <span>${h(message)}${h(tagInfo)}${h(extra)}</span>
        ${subline ? `<small class="dim">${h(subline)}</small>` : ''}
      </div>
      ${progressHTML(progress, { unit: options.unit || '' })}
      ${terminal ? `<button class="photo-banner-close" data-action="photo-banner-close" data-key="${h(key)}" data-stamp="${h(job.finished_at || '')}" title="收起">×</button>` : ''}
    </div>`;
  }

  function photoRepairBannerHTML() {
    const job = state.photo.repair;
    if (!job || job.state !== 'running') return '';
    const bits = [`已修 ${job.repaired || 0} 条`];
    if (job.renamed) bits.push(`改名 ${job.renamed}`);
    if (job.fetch_used) bits.push(`回源 ${job.fetch_used}`);
    if (job.elapsed) bits.push(`已跑 ${fmtDuration(job.elapsed)}`);
    // 计数十几秒没动时给一句解释：大概率是卡在某个详情页回源上，不是死了。
    const seen = state.photo.repairSeen;
    if (seen && Date.now() - seen.at > 12000) bits.push('上游较慢，仍在跑');
    return photoJobHTML('正在修复乱码标题', {
      state: 'running',
      current_done: job.scanned || 0,
      current_total: job.total || 0,
      current: bits.join(' · '),
    }, { tone: 'soft', unit: '本' });
  }

  function photoBannersHTML() {
    const p = state.photo;
    return [
      photoJobHTML('写真扫描', p.scan, { key: 'scan', unit: '页', tone: 'busy' }),
      photoJobHTML('套图采集', p.job, { key: 'collect', unit: '本', tone: 'busy' }),
      photoJobHTML('CBZ 合并', p.merge, { key: 'merge', unit: '本', tone: 'soft' }),
      photoJobHTML('标签同步', p.tagJob, { key: 'tag', unit: '本', tone: 'soft' }),
      photoRepairBannerHTML(),
    ].join('');
  }

  function photoCatsHTML() {
    const p = state.photo;
    const stats = p.stats || {};
    const scopeTotal = p.scope === 'undone' ? (stats.undone || 0) : p.scope === 'done' ? (stats.done || 0) : (stats.total || 0);
    const roots = (p.tree || []);
    const sourceLabels = Object.fromEntries((p.sources || []).map((item) => [item.key, item.label]));
    const hostOf = (url) => { try { return new URL(url).host; } catch (_) { return ''; } };
    const sourceHosts = (p.sources || []).map((item) => hostOf(item.base)).filter(Boolean);
    const rootLabel = (root) => {
      if (p.source) return root.label;
      const label = sourceLabels[root.source] || '';
      return label ? `${label} · ${root.label}` : root.label;
    };
    const all = `<button class="photo-cat ${!p.category ? 'on' : ''}" data-action="photo-cat" data-cat="">全部<span>${scopeTotal}</span></button>`;
    const rootHTML = roots.map((root) => {
      const key = String(root.key || '');
      const selected = p.category === key || p.category.startsWith(key + '-') && root.kind === 'group';
      if (root.kind === 'external') {
        const sameSite = sourceHosts.includes(hostOf(root.url || ''));
        return `<a class="photo-cat ext" href="${h(root.url || '#')}" target="_blank" rel="noopener" title="不在采集范围，点开是站点页面">${h(rootLabel(root))}<span>${sameSite ? '不采集' : '外站'}</span></a>`;
      }
      return `<button class="photo-cat ${selected ? 'on' : ''}" data-action="photo-cat" data-cat="${h(key)}">${h(rootLabel(root))}<span>${root.sets_count || 0}</span></button>`;
    }).join('');
    const root = roots.find((item) => item.key === p.category
      || (item.children || []).some((child) => child.key === p.category));
    const currentLabel = root ? rootLabel(root) : '全部分类';
    const children = root && root.children && root.children.length
      ? `<div class="photo-subcats">
          <button class="photo-sub ${p.category === root.key ? 'on' : ''}" data-action="photo-cat" data-cat="${h(root.key)}">全部 ${h(root.label)}</button>
          ${root.children.map((child) => `<button class="photo-sub ${p.category === child.key ? 'on' : ''}" data-action="photo-cat" data-cat="${h(child.key)}">${h(child.label)}<i>${child.sets_count || 0}</i></button>`).join('')}
        </div>`
      : '';
    return `<div class="photo-cats-wrap ${p.catsOpen ? 'open' : ''}">
      <button class="photo-cats-toggle" data-action="photo-cats-toggle">分类筛选 <b>${h(currentLabel)}</b><span>▾</span></button>
      <div class="photo-cats">${all}${rootHTML}</div>${children}
    </div>`;
  }

  function photoFiltersHTML() {
    const p = state.photo;
    const chips = (p.scope && p.scope !== 'all') ? '' : PHOTO_STATES.map((item) => {
      const count = item.key === 'favorite' ? '' : (p.stats || {})[item.key] || (item.key === 'pending' ? (p.stats || {}).pending : '');
      return `<button class="photo-chip ${p.state === item.key ? 'on' : ''}" data-action="photo-state" data-state="${item.key}">${item.label}${count ? `<i>${count}</i>` : ''}</button>`;
    }).join('');
    const sourceOptions = ['<option value="">全部站点</option>']
      .concat((p.sources || []).map((item) => `<option value="${h(item.key)}" ${p.source === item.key ? 'selected' : ''}>${h(item.label)}（${item.total || 0}）</option>`))
      .join('');
    const tagOptions = ['<option value="">全部标签</option>']
      .concat((p.tags || []).map((tag) => `<option value="${h(tag.name)}" ${p.tag === tag.name ? 'selected' : ''}>${h(tag.name)}（${tag.count}）</option>`))
      .join('');
    return `<div class="photo-controls">
      <div class="photo-chips">${chips}</div>
      <select class="select sm" id="photo-source-filter" title="按站点筛选">${sourceOptions}</select>
      <select class="select sm" id="photo-tag-filter" title="按标签筛选">${tagOptions}</select>
      <select class="select sm" id="photo-sort-filter" title="排序">
        <option value="published" ${p.sort === 'published' ? 'selected' : ''}>按发布时间</option>
        <option value="updated" ${p.sort === 'updated' ? 'selected' : ''}>按更新时间</option>
        <option value="images" ${p.sort === 'images' ? 'selected' : ''}>按图片数</option>
        <option value="title" ${p.sort === 'title' ? 'selected' : ''}>按标题</option>
      </select>
    </div>`;
  }

  function photoToolbarHTML() {
    const p = state.photo;
    const doneScope = p.scope === 'done';
    const bulkLabel = doneScope ? (p.category ? '采集该分类未下载全部' : '采集全部未下载') : '采集当前筛选全部';
    const bulkAction = doneScope ? 'photo-collect-undone' : 'photo-collect-filter';
    return `<div class="photo-toolbar">
      <label class="photo-checkall"><input type="checkbox" id="photo-check-all"> 全选本页</label>
      <span class="photo-total" id="photo-toolbar-count">共 ${p.total || 0} 套</span>
      <span class="spacer"></span>
      <button class="btn sm pri" data-action="photo-collect-selected">采集选中 <b id="photo-selected-count">${p.selected.size}</b></button>
      <button class="btn sm" data-action="${bulkAction}">${bulkLabel}</button>
      <button class="btn sm ghost" data-action="photo-tag-sync">同步标签</button>
      <button class="btn sm ghost" data-action="photo-title-repair">修复乱码标题</button>
      <button class="btn sm ghost" data-action="photo-stop">停止队列</button>
    </div>`;
  }

  function photoCardHTML(item) {
    const p = state.photo;
    const selected = p.selected.has(Number(item.id));
    const stateKey = String(item.state || 'new');
    const synthesized = stateKey === 'done' && !!item.pdf_url;
    const busyState = stateKey === 'queued' || stateKey === 'downloading' || stateKey === 'merging';
    const stateText = synthesized ? '已合成' : (PHOTO_STATE_LABEL[stateKey] || '待采集');
    const cls = synthesized ? 'ok' : stateKey === 'failed' ? 'bad' : busyState ? 'busy' : '';
    const tags = (item.tags || []).slice(0, 3).map((tag) => `<span>${h(tag)}</span>`).join('');
    const cover = thumbURL(item.cover || '', 360);
    const fallback = item.cover_url && item.cover_url !== cover ? item.cover_url : '';
    const onerr = fallback ? `if(this.dataset.fb){this.src=this.dataset.fb;this.removeAttribute('data-fb')}else{this.style.display='none'}` : `this.style.display='none'`;
    const pdf = item.pdf_url ? `<a class="photo-pdf" href="${h(item.pdf_url)}" target="_blank" rel="noopener" title="打开 CBZ">CBZ ✓</a>` : '';
    const progress = busyState && item.total_images
      ? `<span class="photo-progress">${item.downloaded_images || 0}/${item.total_images}</span>` : '';
    const pdfMeta = synthesized
      ? [item.page_count ? `${item.page_count} 页` : '', item.pdf_size ? fmtBytes(item.pdf_size) : ''].filter(Boolean).join(' · ')
      : '';
    const synthText = synthesized
      ? (item.error ? h(item.error).slice(0, 36) : (pdfMeta || 'CBZ 可打开'))
      : (item.error ? h(item.error).slice(0, 30) : '');
    const synthLine = synthText
      ? `<div class="photo-synth-line ${synthesized ? 'ok' : 'miss'}"><em>${synthText}</em></div>`
      : '';
    return `<article class="photo-card ${selected ? 'selected' : ''}" data-photo-id="${item.id}">
      <label class="photo-check"><input type="checkbox" data-photo-check="${item.id}" ${selected ? 'checked' : ''}></label>
      <div class="photo-cover">
        ${cover ? `<img src="${h(cover)}" data-fb="${h(fallback)}" alt="${h(item.title || '写真封面')}" loading="lazy" decoding="async" referrerpolicy="no-referrer" onerror="${onerr}">` : '<div class="photo-ph">◫</div>'}
        <span class="photo-state ${cls}">${h(stateText)}</span>
        ${progress}
        ${pdf}
      </div>
      <div class="photo-body">
        <div class="photo-title" title="${h(item.title || '')}">${h(item.title || '未命名')}</div>
        <div class="photo-meta"><span>${h(item.category_label || item.category_key || '未分类')}</span><span>${h(item.published_at || '')}</span></div>
        <div class="photo-tags">${tags || '<span class="dim">未同步标签</span>'}<em>${item.total_images ? `${item.total_images} 图` : '待同步'}</em></div>
        ${synthLine}
        <div class="photo-actions">
          <button class="btn sm ${synthesized ? '' : 'pri'}" data-action="photo-collect" data-id="${item.id}" ${busyState ? 'disabled' : ''}>${synthesized ? '重新生成' : '采集'}</button>
          <button class="photo-fav ${item.favorite ? 'on' : ''}" data-action="photo-fav" data-id="${item.id}" title="${item.favorite ? '取消收藏' : '收藏'}">${item.favorite ? '★' : '☆'}</button>
        </div>
      </div>
    </article>`;
  }

  function photoPagerHTML() {
    const p = state.photo;
    if ((p.pages || 1) <= 1) return '';
    const current = p.page;
    const pages = p.pages;
    const nums = [];
    const start = Math.max(1, current - 2);
    const end = Math.min(pages, start + 4);
    for (let i = start; i <= end; i += 1) nums.push(i);
    return `<div class="photo-pager">
      <button class="btn sm" data-action="photo-page" data-page="${current - 1}" ${current <= 1 ? 'disabled' : ''}>上一页</button>
      ${nums.map((n) => `<button class="photo-page ${n === current ? 'on' : ''}" data-action="photo-page" data-page="${n}">${n}</button>`).join('')}
      <button class="btn sm" data-action="photo-page" data-page="${current + 1}" ${current >= pages ? 'disabled' : ''}>下一页</button>
      <span>第 ${current} / ${pages} 页</span>
    </div>`;
  }

  async function loadPhotoCategories() {
    const p = state.photo;
    const qs = p.source ? `?source=${encodeURIComponent(p.source)}` : '';
    const res = await api(`/photos/categories${qs}`);
    p.categories = res.items || [];
    p.tree = res.tree || [];
    p.sources = res.sources || [];
    p.tags = res.tags || [];
    p.stats = res.stats || {};
    state.stats.photos = p.stats;
  }

  function photoCategoryTotal() {
    const p = state.photo;
    if (!p.category) return Number((p.stats || {}).total || 0);
    const root = (p.tree || []).find((item) => item.key === p.category
      || (item.children || []).some((child) => child.key === p.category));
    if (!root) return 0;
    if (root.key === p.category) return Number(root.sets_count || 0);
    const child = (root.children || []).find((item) => item.key === p.category);
    return Number((child && child.sets_count) || 0);
  }

  function photoQuery() {
    const p = state.photo;
    // 收藏是额外条件：state 必须归到 all，否则后端会把 'favorite' 当成
    // 一个不存在的 state 去匹配，和 favorite=1 取 AND 后结果恒为空。
    const stateParam = p.state === 'favorite' ? 'all' : (p.state || 'all');
    const params = new URLSearchParams({
      category: p.category || '', tag: p.tag || '', q: p.q || '', state: stateParam,
      sort: p.sort || 'published', page: String(p.page || 1), per_page: String(p.per_page || 30),
      source: p.source || '',
    });
    if (p.state === 'favorite') params.set('favorite', '1');
    return params.toString();
  }

  async function loadPhotoList() {
    const p = state.photo;
    // 独立的列表 token：直接翻页/筛选不经过 renderPhotosView 的 ++renderToken，
    // 复用 renderToken 会让两个在途列表请求共享同一 token，后到的旧响应覆盖新数据。
    const token = ++photoListToken;
    try {
      const res = await api(`/photos?${photoQuery()}`);
      if (token !== photoListToken) return;
      p.items = res.items || [];
      p.total = res.total || 0;
      p.page = res.page || 1;
      p.pages = res.pages || 1;
      p.stats = res.stats || p.stats;
      p.sources = res.sources || p.sources;
      state.stats.photos = p.stats;
      updateHeader();
      const results = $('#photo-results');
      if (results) {
        results.innerHTML = p.items.length
          ? p.items.map(photoCardHTML).join('')
          : emptyHTML('还没有写真套图', '先点「刷新分类」拉取站点导航，再点「扫描套图」抓列表。', '扫描套图', 'photo-scan-open');
        const count = $('#photo-toolbar-count');
        if (count) {
          const catTotal = p.scope !== 'all' && p.category ? photoCategoryTotal() : 0;
          count.textContent = `共 ${p.total} 套${catTotal ? ` / 分类共 ${catTotal}` : ''}`;
        }
        const pager = $('#photo-pager');
        if (pager) pager.innerHTML = photoPagerHTML();
        syncPhotoSelection();
      }
      const kpis = $('#photo-kpis');
      if (kpis) kpis.innerHTML = photoStatsHTML(p.stats);
    } catch (err) {
      toast(`写真列表加载失败：${err.message}`, 'err');
    }
  }

  async function renderPhotosView() {
    const token = ++renderToken;
    const p = state.photo;
    if ($('#search-input')) $('#search-input').value = p.q || '';
    if ($('#search-wrap')) $('#search-wrap').classList.toggle('has', !!p.q);
    $('#view').innerHTML = '<div class="skeleton" style="height:120px;border-radius:12px"></div>';
    try {
      if (!p.tree.length) await loadPhotoCategories();
      if (token !== renderToken) return;
      const scope = p.scope || 'all';
      const title = scope === 'undone' ? '未下载合成' : scope === 'done' ? '已下载合成' : '写真采集';
      const subtitle = scope === 'undone'
        ? '待采集、合成中、失败与部分合成的写真套图；这里只看还没出 CBZ 的。'
        : scope === 'done'
          ? 'CBZ 已生成、可直接打开的写真套图；按分类或发布时间继续筛。'
          : '秀人网 + Danryoku + 绅士漫画 Cosplay · 按分类抓套图，打包 CBZ 后自动删除原图';
      $('#view').innerHTML = `
        <div class="page-head photo-head">
          <div><h1>${title}</h1><p>${subtitle}</p></div>
          <div class="right">
            <button class="btn sm" data-action="photo-nav-refresh">刷新分类</button>
            <button class="btn sm pri" data-action="photo-scan-open">＋ 开始采集</button>
            ${p.scan && p.scan.state === 'running' ? '<button class="btn sm ghost" data-action="photo-scan-stop">停止扫描</button>' : ''}
          </div>
        </div>
        <div id="photo-kpis">${photoStatsHTML(p.stats)}</div>
        <div id="photo-banners">${photoBannersHTML()}</div>
        <div class="photo-filterbar">${photoCatsHTML()}${photoFiltersHTML()}</div>
        ${photoToolbarHTML()}
        <div id="photo-results" class="photo-grid"><div class="skeleton" style="height:260px"></div></div>
        <div id="photo-pager"></div>`;
      await loadPhotoList();
      if (token === renderToken) startPhotoPolling();
      if (token === renderToken) syncPhotoRepair();
    } catch (err) {
      if (token === renderToken) $('#view').innerHTML = emptyHTML('写真采集加载失败', err.message, '重试', 'reload');
    }
  }

  function syncPhotoSelection() {
    const p = state.photo;
    $$('#photo-results .photo-card').forEach((card) => {
      const id = Number(card.dataset.photoId);
      const selected = p.selected.has(id);
      card.classList.toggle('selected', selected);
      const check = card.querySelector('[data-photo-check]');
      if (check) check.checked = selected;
    });
    const count = $('#photo-selected-count');
    if (count) count.textContent = String(p.selected.size);
    $$('[data-action="photo-collect-selected"]').forEach((btn) => { btn.disabled = p.selected.size === 0; });
    const all = $('#photo-check-all');
    if (all) all.checked = p.items.length > 0 && p.items.every((item) => p.selected.has(Number(item.id)));
  }

  async function refreshPhotoStatus() {
    if (state.route.name !== 'photos') return;
    const p = state.photo;
    try {
      const qs = p.source ? `?source=${encodeURIComponent(p.source)}` : '';
      const res = await api(`/photos/status${qs}`);
      const wasRunning = [p.scan, p.job, p.merge, p.tagJob].some((job) => job && job.state === 'running');
      p.scan = res.jobs.scan;
      p.job = res.jobs.collect;
      p.merge = res.jobs.merge;
      p.tagJob = res.jobs.tag;
      p.stats = res.stats || p.stats;
      p.tags = res.tags || p.tags;
      p.sources = res.sources || p.sources;
      const banners = $('#photo-banners');
      if (banners) banners.innerHTML = photoBannersHTML();
      const kpis = $('#photo-kpis');
      if (kpis) kpis.innerHTML = photoStatsHTML(p.stats);
      state.stats.photos = p.stats;
      updateHeader();
      const nowRunning = [p.scan, p.job, p.merge, p.tagJob].some((job) => job && job.state === 'running');
      if (wasRunning && !nowRunning) {
        await loadPhotoCategories();
        await loadPhotoList();
      }
    } catch (_) {}
  }

  // 写真页只需要订阅一条状态流：有任务 1.2 秒、空闲 5 秒，交给调度器按 when 判断
  // 路由（离开页面自动停摆，不再靠 setTimeout 自己续命）。
  function startPhotoPolling() {
    const busy = () => {
      const p = state.photo || {};
      return [p.scan, p.job, p.merge, p.tagJob].some((job) => job && job.state === 'running');
    };
    const entry = pollSubscribe('photo:status', 1200, refreshPhotoStatus, {
      when: () => state.route.name === 'photos',
      immediate: true,
    });
    // 空闲时不必 1.2 秒一次：每次跑完根据任务状态改间隔。
    entry.dynamicEvery = () => (busy() ? 1200 : 5000);
  }

  // --------------------------------------------------------------------- comics
  // 漫画页与写真页共用一套视觉语言，但数据源、任务和下载目录完全独立。
  const COMIC_STATE_LABEL = {
    new: '待采集', queued: '排队中', downloading: '下载中', merging: '打包中',
    done: '已打包', failed: '失败', partial: '部分完成',
  };

  function comicTerminalVisible(key, job) {
    if (!job || !TERMINAL_STATES.has(String(job.state || ''))) return false;
    const finished = parseTime(job.finished_at);
    if (!finished || Date.now() - finished > PHOTO_TERMINAL_KEEP_MS) return false;
    return !state.comic.dismissed.has(`${key}:${job.finished_at}`);
  }

  function comicJobHTML(label, job, opts = {}) {
    if (!job) return '';
    const options = typeof opts === 'string' ? { tone: opts } : (opts || {});
    const progress = jobProgress(job, options.unit || '');
    if (!progress) return '';
    const key = options.key || '';
    const terminal = TERMINAL_STATES.has(progress.state);
    if (terminal && (!key || !comicTerminalVisible(key, job))) return '';
    const tone = terminal ? (progress.tone || '') : (options.tone || 'busy');
    const message = (terminal ? job.message : (job.current || job.message)) || '准备中…';
    const extra = Number(job.queue || progress.queue || 0) ? ` · 队列 ${job.queue || progress.queue}` : '';
    const sub = terminal ? '' : progressSubline(progress);
    const terminalErrors = terminal && Array.isArray(job.errors) && job.errors.length
      ? `最近错误：${job.errors.slice(-2).join('；')}`.slice(0, 260)
      : '';
    const stamp = job.updated_at || progress.updated_at || job.started_at || '';
    const ago = terminal || !stamp ? '' : agoText(stamp);
    const stale = !terminal && stamp && Date.now() - parseTime(stamp) > 45000;
    const subline = terminal ? terminalErrors : [sub, ago ? (stale ? `${ago}没更新，上游可能较慢` : `更新于 ${ago}`) : ''].filter(Boolean).join(' · ');
    return `<div class="photo-banner ${tone} ${progress.indeterminate ? 'indeterminate' : ''}">
      ${terminal ? '' : '<div class="photo-pulse"></div>'}
      <div class="photo-banner-text">
        <b>${h(label)}</b>
        <span>${h(message)}${h(extra)}</span>
        ${subline ? `<small class="dim">${h(subline)}</small>` : ''}
      </div>
      ${progressHTML(progress, { unit: options.unit || '' })}
      ${terminal ? `<button class="photo-banner-close" data-action="comic-banner-close" data-key="${h(key)}" data-stamp="${h(job.finished_at || '')}" title="收起">×</button>` : ''}
    </div>`;
  }

  function comicStatsHTML(stats = {}) {
    const p = state.comic;
    const scope = p.scope || 'all';
    const partial = Number(stats.partial || 0);
    const packed = Number(stats.done || 0) + partial;
    return `<div class="photo-kpis">
      <div><b>${stats.total || 0}</b><span>漫画</span></div>
      <div class="ok"><b>${packed}</b><span>已打包 CBZ</span></div>
      <div class="warn"><b>${stats.undone || 0}</b><span>未打包</span></div>
      <div class="${Number(stats.failed) ? 'bad' : ''}"><b>${stats.failed || 0}</b><span>失败</span></div>
      <div><b>${stats.categories_complete || 0}/${stats.categories || 0}</b><span>分类已全量</span></div>
      <div><b>${fmtBytes(stats.cbz_bytes || 0)}</b><span>CBZ 体积</span></div>
    </div>
    <div class="photo-synth-switch">
      <a class="photo-synth ok ${scope === 'done' ? 'on' : ''}" href="#/comics/done">
        <span class="photo-synth-icon">✓</span>
        <span class="photo-synth-body"><b>${packed}</b><em>已打包漫画</em><small>CBZ 已生成${partial ? `，其中 ${partial} 本缺页待补` : ''}</small></span>
      </a>
      <a class="photo-synth miss ${scope === 'undone' ? 'on' : ''}" href="#/comics/undone">
        <span class="photo-synth-icon">○</span>
        <span class="photo-synth-body"><b>${stats.undone || 0}</b><em>未打包漫画</em><small>待采集 / 下载中 / 失败</small></span>
      </a>
    </div>`;
  }

  function comicBannersHTML() {
    const p = state.comic;
    return [
      comicJobHTML('漫画列表扫描', p.scan, { key: 'scan', unit: '页', tone: 'busy' }),
      comicJobHTML('漫画采集', p.job, { key: 'collect', unit: '本', tone: 'busy' }),
      comicJobHTML('漫画 CBZ 合并', p.merge, { key: 'merge', unit: '本', tone: 'soft' }),
    ].join('');
  }

  function comicCatsHTML() {
    const p = state.comic;
    const cats = p.categories || [];
    const scopeTotal = (p.stats || {}).total || 0;
    const all = `<button class="photo-cat ${!p.category ? 'on' : ''}" data-action="comic-cat" data-cat="">全部<span>${scopeTotal}</span></button>`;
    return `<div class="photo-cats">
      ${all}
      ${cats.map((cat) => {
        const selected = p.category === cat.key;
        const pages = Number(cat.total_pages || 0);
        const scanned = Number(cat.next_page || 0);
        const mark = cat.complete ? '✓' : (pages ? `${Math.max(0, scanned - 1)}/${pages}` : '未扫');
        return `<button class="photo-cat ${selected ? 'on' : ''}" data-action="comic-cat" data-cat="${h(cat.key)}" title="${h(cat.label || '')} · ${h(mark)}">
          ${h(cat.label || cat.key)}<span>${cat.total_books || 0}</span>
        </button>`;
      }).join('')}
    </div>`;
  }

  function comicFiltersHTML() {
    const p = state.comic;
    const stats = p.stats || {};
    const items = [
      { key: 'all', label: '全部', count: stats.total },
      { key: 'undone', label: '未打包', count: stats.undone },
      { key: 'done', label: '已打包', count: stats.done },
      { key: 'failed', label: '失败', count: stats.failed },
      { key: 'favorite', label: '收藏' },
    ];
    return `<div class="photo-controls">
      <div class="photo-chips">${items.map((item) => {
        const count = item.count != null ? item.count : 0;
        return `<button class="photo-chip ${p.state === item.key ? 'on' : ''}" data-action="comic-state" data-state="${item.key}">${item.label}${count ? `<i>${count}</i>` : ''}</button>`;
      }).join('')}</div>
      <select class="select sm" id="comic-sort-filter" title="排序">
        <option value="updated" ${p.sort === 'updated' ? 'selected' : ''}>按更新时间</option>
        <option value="published" ${p.sort === 'published' ? 'selected' : ''}>按发布时间</option>
        <option value="pages" ${p.sort === 'pages' ? 'selected' : ''}>按页数</option>
        <option value="title" ${p.sort === 'title' ? 'selected' : ''}>按标题</option>
      </select>
    </div>`;
  }

  function comicToolbarHTML() {
    const p = state.comic;
    return `<div class="photo-toolbar">
      <label class="photo-checkall"><input type="checkbox" id="comic-check-all"> 全选本页</label>
      <span class="photo-total" id="comic-toolbar-count">共 ${p.total || 0} 本</span>
      <span class="spacer"></span>
      <button class="btn sm pri" data-action="comic-collect-selected" ${p.selected.size ? '' : 'disabled'}>采集选中 <b id="comic-selected-count">${p.selected.size}</b></button>
      <button class="btn sm" data-action="comic-collect-category">${p.category ? '采集该分类未打包全部' : '采集全部未打包（不限量）'}</button>
      <button class="btn sm ghost" data-action="comic-collect-undone">快速采集前 100 本</button>
      <button class="btn sm ghost" data-action="comic-stop">停止采集队列</button>
      <button class="btn sm ghost" data-action="comic-merge-stop">停止 CBZ 合并</button>
    </div>`;
  }

  function comicCardHTML(item) {
    const p = state.comic;
    const stateKey = String(item.state || 'new');
    const labels = { done: 'ok', downloading: '', merging: 'warn', failed: 'bad', partial: 'warn' };
    const cls = labels[stateKey] || '';
    const busy = ['queued', 'downloading', 'merging'].includes(stateKey);
    const cover = item.cover_url ? thumbURL(item.cover_url, 360, item.updated_at || '') : '';
    const tags = (item.tags || []).slice(0, 3).map((tag) => `<span>${h(tag)}</span>`).join('');
    const pages = Number(item.page_count || 0);
    const downloaded = Number(item.downloaded_pages || 0);
    const chapters = Number(item.chapter_count || (item.chapters || []).length || 0);
    const progress = stateKey === 'downloading' && pages
      ? `<div class="photo-progress"><i style="width:${Math.min(100, Math.round((downloaded / pages) * 100))}%"></i></div><small class="dim">${downloaded}/${pages} 页</small>`
      : '';
    const error = stateKey === 'failed' && item.error ? `<div class="photo-error" title="${h(item.error)}">${h(item.error)}</div>` : '';
    const cbz = item.has_cbz
      ? `<a class="btn sm" href="/api/comics/${item.id}/cbz" target="_blank" rel="noopener">CBZ</a>`
      : '';
    const selected = p.selected.has(Number(item.id));
    return `<article class="photo-card comic-card ${cls} ${selected ? 'selected' : ''}" data-comic-id="${item.id}">
      <div class="photo-cover">
        <label class="photo-check"><input type="checkbox" data-comic-check="${item.id}" ${selected ? 'checked' : ''}></label>
        <span class="photo-state ${cls}">${h(COMIC_STATE_LABEL[stateKey] || stateKey)}</span>
        ${cover ? `<img loading="lazy" src="${h(cover)}" alt="${h(item.title || '')}" data-action="comic-detail" data-id="${item.id}">` : `<div class="photo-noimg" data-action="comic-detail" data-id="${item.id}">无封面</div>`}
        ${progress}
      </div>
      <div class="photo-body">
        <div class="photo-title" title="${h(item.title || '')}">${h(item.title || '未命名')}</div>
        <div class="photo-meta"><span>${h(item.category_label || item.category_key || '未分类')}</span><span>${h(item.published_at || '')}</span></div>
        <div class="photo-tags">${tags || '<span class="dim">暂无标签</span>'}<em>${chapters ? `${chapters} 话 · ` : ''}${pages ? `${pages} 页` : '页数待同步'}</em></div>
        ${error}
        <div class="photo-actions">
          <button class="btn sm" data-action="comic-detail" data-id="${item.id}">详情</button>
          <button class="btn sm ${item.state === 'done' ? '' : 'pri'}" data-action="comic-collect" data-id="${item.id}" data-force="${item.state === 'partial' ? 'false' : 'true'}" ${busy ? 'disabled' : ''}>${item.state === 'done' ? '重新采集' : item.state === 'partial' ? '补缺页' : '采集'}</button>
          ${cbz}
          <button class="photo-fav ${item.favorite ? 'on' : ''}" data-action="comic-fav" data-id="${item.id}" title="${item.favorite ? '取消收藏' : '收藏'}">${item.favorite ? '★' : '☆'}</button>
        </div>
      </div>
    </article>`;
  }

  function comicPagerHTML() {
    const p = state.comic;
    if ((p.pages || 1) <= 1) return '';
    const current = p.page;
    const pages = p.pages;
    const nums = [];
    const start = Math.max(1, current - 2);
    const end = Math.min(pages, start + 4);
    for (let i = start; i <= end; i += 1) nums.push(i);
    return `<div class="photo-pager">
      <button class="btn sm" data-action="comic-page" data-page="${current - 1}" ${current <= 1 ? 'disabled' : ''}>上一页</button>
      ${nums.map((n) => `<button class="photo-page ${n === current ? 'on' : ''}" data-action="comic-page" data-page="${n}">${n}</button>`).join('')}
      <button class="btn sm" data-action="comic-page" data-page="${current + 1}" ${current >= pages ? 'disabled' : ''}>下一页</button>
      <span>第 ${current} / ${pages} 页</span>
    </div>`;
  }

  async function loadComicCategories() {
    const p = state.comic;
    const res = await api('/comics/categories');
    p.categories = res.categories || [];
    p.stats = res.stats || p.stats;
    p.root = res.root || p.root;
  }

  async function loadComicList() {
    const p = state.comic;
    const params = new URLSearchParams();
    if (p.category) params.set('category', p.category);
    if (p.q) params.set('q', p.q);
    if (p.state && p.state !== 'all') params.set('state', p.state);
    params.set('sort', p.sort || 'updated');
    params.set('page', String(p.page || 1));
    params.set('per_page', '30');
    try {
      const res = await api(`/comics?${params.toString()}`);
      p.items = res.items || [];
      p.total = res.total || 0;
      p.page = res.page || 1;
      p.pages = res.pages || 1;
      p.categories = res.categories || p.categories;
      p.stats = res.stats || p.stats;
      p.root = res.root || p.root;
      p.loaded = true;
      const grid = $('#comic-results');
      if (grid) {
        grid.innerHTML = p.items.length
          ? p.items.map(comicCardHTML).join('')
          : emptyHTML('还没有漫画', '先刷新分类并扫描列表；首次会自动扫完所有分页，之后每次只扫前三页拿新增。', '开始扫描', 'comic-scan-open');
      }
      const pager = $('#comic-pager');
      if (pager) pager.innerHTML = comicPagerHTML();
      const count = $('#comic-toolbar-count');
      if (count) count.textContent = `共 ${p.total || 0} 本`;
      const kpis = $('#comic-kpis');
      if (kpis) kpis.innerHTML = comicStatsHTML(p.stats);
      const cats = document.querySelector('.photo-cats');
      if (cats) cats.outerHTML = comicCatsHTML();
      syncComicSelection();
      state.stats.comics = p.stats;
      updateHeader();
    } catch (err) {
      const grid = $('#comic-results');
      if (grid) grid.innerHTML = `<div class="empty-line err">漫画列表加载失败：${h(err.message)}</div>`;
    }
  }

  function syncComicSelection() {
    const p = state.comic;
    $$('#comic-results .comic-card').forEach((card) => {
      const id = Number(card.dataset.comicId);
      const selected = p.selected.has(id);
      card.classList.toggle('selected', selected);
      const check = card.querySelector('[data-comic-check]');
      if (check) check.checked = selected;
    });
    const count = $('#comic-selected-count');
    if (count) count.textContent = String(p.selected.size);
    $$('[data-action="comic-collect-selected"]').forEach((btn) => { btn.disabled = p.selected.size === 0; });
    const all = $('#comic-check-all');
    if (all) all.checked = p.items.length > 0 && p.items.every((item) => p.selected.has(Number(item.id)));
  }

  async function refreshComicStatus() {
    if (state.route.name !== 'comics') return;
    const p = state.comic;
    try {
      const wasRunning = [p.scan, p.job, p.merge].some((job) => job && job.state === 'running');
      const res = await api('/comics/status');
      p.scan = res.jobs.scan;
      p.job = res.jobs.collect;
      p.merge = res.jobs.merge;
      p.stats = res.stats || p.stats;
      p.categories = res.categories || p.categories;
      p.root = res.root || p.root;
      const banners = $('#comic-banners');
      if (banners) banners.innerHTML = comicBannersHTML();
      const kpis = $('#comic-kpis');
      if (kpis) kpis.innerHTML = comicStatsHTML(p.stats);
      const cats = document.querySelector('.photo-cats');
      if (cats) cats.outerHTML = comicCatsHTML();
      state.stats.comics = p.stats;
      updateHeader();
      const nowRunning = [p.scan, p.job, p.merge].some((job) => job && job.state === 'running');
      if (wasRunning && !nowRunning) {
        await loadComicList();
      }
    } catch (_) {}
  }

  function startComicPolling() {
    const busy = () => {
      const p = state.comic || {};
      return [p.scan, p.job, p.merge].some((job) => job && job.state === 'running');
    };
    pollSubscribe('comic:status', 1200, refreshComicStatus, {
      when: () => state.route.name === 'comics',
      immediate: false,
    }).dynamicEvery = () => (busy() ? 1200 : 5000);
  }

  async function renderComicsView() {
    const token = ++renderToken;
    const p = state.comic;
    if ($('#search-input')) $('#search-input').value = p.q || '';
    if ($('#search-wrap')) $('#search-wrap').classList.toggle('has', !!p.q);
    $('#view').innerHTML = '<div class="skeleton" style="height:120px;border-radius:12px"></div>';
    try {
      if (!p.categories.length) await loadComicCategories();
      if (token !== renderToken) return;
      const scope = p.state === 'done' ? 'done' : p.state === 'undone' ? 'undone' : 'all';
      p.scope = scope;
      const title = scope === 'undone' ? '未打包漫画' : scope === 'done' ? '已打包漫画' : '漫画采集';
      const subtitle = scope === 'undone'
        ? '还没生成 CBZ 的汉化漫画；可按分类筛选后批量采集。'
        : scope === 'done'
          ? '已生成 CBZ 的汉化漫画，点 CBZ 直接下载或交给阅读器。'
          : 'Wnacg 同人誌 / 單行本 / 雜誌&短篇 三个汉化入口 · 首次全量扫描，之后定时只扫前三页拿新增。';
      $('#view').innerHTML = `
        <div class="page-head photo-head">
          <div><h1>${title}</h1><p>${subtitle}</p></div>
          <div class="right">
            <button class="btn sm" data-action="comic-cat-refresh">刷新分类</button>
            <button class="btn sm pri" data-action="comic-scan-open">＋ 扫描漫画</button>
            ${p.scan && p.scan.state === 'running' ? '<button class="btn sm ghost" data-action="comic-scan-stop">停止扫描</button>' : ''}
          </div>
        </div>
        <div id="comic-kpis">${comicStatsHTML(p.stats)}</div>
        <div id="comic-banners">${comicBannersHTML()}</div>
        <div class="photo-filterbar">${comicCatsHTML()}${comicFiltersHTML()}</div>
        ${comicToolbarHTML()}
        <div id="comic-results" class="photo-grid"><div class="skeleton" style="height:260px"></div></div>
        <div id="comic-pager"></div>`;
      await loadComicList();
      if (token === renderToken) startComicPolling();
    } catch (err) {
      if (token === renderToken) $('#view').innerHTML = emptyHTML('漫画采集加载失败', err.message, '重试', 'reload');
    }
  }

  function openComicScanModal() {
    const p = state.comic;
    const cats = p.categories || [];
    const pending = cats.filter((cat) => !cat.complete);
    const selected = new Set((pending.length ? pending : cats).map((cat) => cat.key));
    const modal = openModal(`
      ${modalHead('扫描漫画列表')}
      <div class="mbody">
        <div class="field"><label>扫描方式</label>
          <select id="comic-scan-mode">
            <option value="auto">自动：没全量过的分类先扫完，全量后只扫前三页</option>
            <option value="full">全量：三类从头重新扫一遍（很慢）</option>
            <option value="incremental">增量：只扫前三页拿新增</option>
          </select>
          <div class="help">首次使用请选「自动」，会按分类断点续扫；扫描只读列表页，不在列表阶段打开详情页。全量完成后自动切到前三页。扫描按「设置 → 漫画 → 扫描最小间隔」全局限速，默认 1.5 秒/页；遇到 403/429 会全站冷却 60 秒并自动降速续扫，连续失败才在断点处保留，不是卡死。</div>
        </div>
        <div class="field"><label>分类（只扫勾选的）</label>
          <div class="photo-scan-cats">
            ${cats.length ? cats.map((cat) => `<label class="check-card"><input type="checkbox" data-comic-scan-cat value="${h(cat.key)}" ${selected.has(cat.key) ? 'checked' : ''}><span class="name">${h(cat.label || cat.key)}</span><span class="desc">${cat.complete ? `已全量 · ${cat.total_pages || 0} 页` : `断点 ${cat.next_page || 1}/${cat.total_pages || '?'} 页`}</span></label>`).join('') : '<div class="help">还没有分类，先点「刷新分类」。</div>'}
          </div>
        </div>
        <div class="field"><label>最多扫多少页（0 = 按分类总页数 / 三页增量）</label>
          <input type="number" id="comic-scan-max-pages" min="0" max="9999" value="0">
          <div class="help">用于先小范围试跑；正常首次全量保持 0。</div>
        </div>
        <div class="switch-row">
          <div><div class="label">扫描后自动采集新入库的漫画</div><div class="desc">默认关闭，避免只扫一眼就意外下载；定时任务会按设置里的上限自动入队</div></div>
          <button class="switch" id="comic-scan-auto-collect"></button>
        </div>
        <div class="switch-row">
          <div><div class="label">清空已扫断点后重扫</div><div class="desc">勾选后 full 模式会从第 1 页开始，已下载的 CBZ 不受影响</div></div>
          <button class="switch" id="comic-scan-reset"></button>
        </div>
      </div>
      <div class="mfoot"><button class="btn ghost" data-close>取消</button><button class="btn pri" data-action="comic-scan-start">开始扫描</button></div>
    `, { wide: true });
    state.comic.scanModal = modal;
    const auto = modal.q('#comic-scan-auto-collect');
    if (auto) auto.addEventListener('click', () => auto.classList.toggle('on'));
    const reset = modal.q('#comic-scan-reset');
    if (reset) reset.addEventListener('click', () => reset.classList.toggle('on'));
  }

  async function openComicDetail(id) {
    try {
      const res = await api(`/comics/${id}`);
      const book = res.book || {};
      if (state.comic.detailModal) { try { state.comic.detailModal.close(); } catch (_) {} }
      const tags = (book.tags || []).map((tag) => `<span>${h(tag)}</span>`).join('') || '<span class="dim">暂无标签</span>';
      const chapters = (book.chapters || []).map((chapter, index) => `<li><b>${h(chapter.title || `第${index + 1}话`)}</b><span>${chapter.page_count || 0} 页</span></li>`).join('');
      const cover = book.cover_url ? thumbURL(book.cover_url, 520, book.updated_at || '') : '';
      const modal = openModal(`
        ${modalHead(book.title || '漫画详情')}
        <div class="mbody comic-detail">
          <div class="comic-detail-head">
            ${cover ? `<img src="${h(cover)}" alt="${h(book.title || '')}">` : '<div class="photo-noimg">无封面</div>'}
            <div>
              <div class="photo-meta"><span>${h(book.category_label || '未分类')}</span><span>${h(book.published_at || '')}</span></div>
              <div class="comic-detail-stats"><b>${book.page_count || 0}</b> 页 · <b>${book.chapter_count || (book.chapters || []).length || 0}</b> 话 · <b>${h(COMIC_STATE_LABEL[book.state] || book.state || '')}</b></div>
              <div class="photo-tags">${tags}</div>
              <div class="help">作者：${h(book.author || '未知')}${book.detail_scraped_at ? ` · 详情同步于 ${h(book.detail_scraped_at)}` : ' · 详情未同步'}</div>
            </div>
          </div>
          <div class="comic-detail-desc">${h(book.description || '暂无简介')}</div>
          ${chapters ? `<div class="comic-chapters"><h3>章节</h3><ul>${chapters}</ul></div>` : ''}
          ${book.error ? `<div class="photo-error">${h(book.error)}</div>` : ''}
        </div>
        <div class="mfoot">
          <button class="btn ghost" data-action="comic-sync" data-id="${book.id}">同步详情</button>
          <button class="photo-fav ${book.favorite ? 'on' : ''}" data-action="comic-fav" data-id="${book.id}">${book.favorite ? '★ 已收藏' : '☆ 收藏'}</button>
          ${book.has_cbz ? `<a class="btn" href="/api/comics/${book.id}/cbz" target="_blank" rel="noopener">下载 CBZ</a>` : ''}
          <button class="btn pri" data-action="comic-collect" data-id="${book.id}" data-force="${book.state === 'partial' ? 'false' : 'true'}">${book.state === 'done' ? '重新采集' : book.state === 'partial' ? '补缺页' : '采集这本'}</button>
          <button class="btn ghost" data-close>关闭</button>
        </div>
      `, { wide: true });
      state.comic.detailModal = modal;
    } catch (err) { toast(err.message, 'err'); }
  }

  async function comicCollectSelected() {
    const p = state.comic;
    if (!p.selected.size) { toast('先勾选要采集的漫画', 'err'); return; }
    try {
      const res = await api('/comics/collect', { method: 'POST', body: { ids: Array.from(p.selected), force: true } });
      toast(res.message || '已加入漫画采集队列', 'ok');
      p.selected.clear();
      await refreshComicStatus();
      await loadComicList();
    } catch (err) { toast(err.message, 'err'); }
  }

  async function comicCollectCategory() {
    const p = state.comic;
    const category = p.category || '';
    const q = p.q || '';
    const params = new URLSearchParams({
      category, q, state: 'undone', page: '1', per_page: '1',
    });
    let total = 0;
    try {
      const res = await api(`/comics?${params.toString()}`);
      total = Number(res.total || 0);
    } catch (err) { toast(err.message, 'err'); return; }
    if (!total) {
      toast(category ? '该分类没有未打包漫画' : '没有未打包漫画', 'err');
      return;
    }
    const cat = (p.categories || []).find((item) => item.key === category);
    const scope = category
      ? `「${(cat && cat.label) || category}」分类未打包`
      : '全部未打包';
    const searchNote = q ? `（含搜索条件「${q}」）` : '';
    if (!confirm(`${scope}${searchNote}共 ${total} 本，将全部加入采集队列。继续？`)) return;
    try {
      const res = await api('/comics/collect', {
        method: 'POST',
        body: { filters: { category, q, state: 'undone' }, limit: 0 },
      });
      toast(res.message || '已加入漫画采集队列', 'ok');
      p.selected.clear();
      await refreshComicStatus();
      await loadComicList();
    } catch (err) { toast(err.message, 'err'); }
  }

  async function renderComicSettingsView() {
    await loadHealth();
    try { state.settings = (await api(gurl('/settings'))).settings || {}; } catch (_) {}
    try {
      const status = await api('/comics/status');
      state.comic.stats = status.stats || state.comic.stats;
      state.comic.categories = status.categories || state.comic.categories;
      state.comic.root = status.root || state.comic.root;
    } catch (_) {}
    const s = state.settings || {};
    const health = state.health || {};
    const free = health.disk_free || 0;
    const rootVal = s.download_root || '';
    const finalRootVal = s.comic_root || '';
    const subdirVal = s.comic_subdir == null ? '漫画' : s.comic_subdir;
    const rootBase = String(rootVal).replace(/[\\/]+$/, '');
    const subClean = String(subdirVal).replace(/^[\\/]+|[\\/]+$/g, '');
    const actualRoot = String(state.comic.root || (finalRootVal || `${rootBase || '全局下载目录'}${subClean ? '/' + subClean : ''}`)).replace(/[\\/]+$/, '');
    const rootHelp = `${actualRoot}/分类/标题 [站点ID].cbz`;
    $('#view').innerHTML = `
      <div class="page-head set-head">
        <div class="ph-main">
          <h1>漫画设置</h1>
          <p>Wnacg 汉化漫画 · 独立下载目录、独立扫描/采集/合并队列。只影响漫画分区，不碰写真和短剧。</p>
        </div>
        <div class="right">
          <span class="set-dirty hidden" id="set-dirty"><i></i>未保存</span>
          <button class="btn ghost hidden" id="set-reset" data-action="settings-reset">撤销</button>
          <button class="btn pri" data-action="settings-save">保存设置</button>
        </div>
      </div>
      <div class="set-layout">
        <nav class="set-tabs">
          <button class="on" data-action="set-jump" data-target="set-comic-storage"><b>存储</b><span>独立下载根与子目录</span></button>
          <button data-action="set-jump" data-target="set-comic-collect"><b>采集</b><span>扫描、章节与页并发</span></button>
          <button data-action="set-jump" data-target="set-comic-cbz"><b>CBZ</b><span>转码、压缩与质量</span></button>
          <button data-action="set-jump" data-target="set-comic-runtime"><b>运行状态</b><span>分类进度、磁盘、版本</span></button>
        </nav>
        <div class="set-wrap">
          <section class="panel set-card" id="set-comic-storage">
            <div class="set-card-head"><div class="set-idx">1</div><div><h2>存储</h2><p>漫画 CBZ 独立落盘，路径是「根目录 / 漫画子目录 / 分类 / 标题 [站点ID].cbz」。</p></div></div>
            <div class="set-card-body"><div class="set-grid">
              <div class="field span2"><label>漫画最终下载目录（推荐直接填 /漫画）</label>
                <input type="text" data-setting="comic_root" value="${h(finalRootVal)}" placeholder="留空自动使用 /漫画（若容器已挂载），否则用下面的根目录+子目录">
                <div class="help">设置后直接写入这个目录，不再拼漫画子目录；Docker 里挂载了 /漫画 时留空也会自动用它。实际写入：${h(rootHelp)}</div>
              </div>
              <div class="field span2"><label>漫画下载根目录（备用）</label>
                <div class="field-row">
                  <input type="text" data-setting="download_root" id="setting-root" value="${h(rootVal)}" placeholder="留空沿用全局下载根目录">
                  <button class="btn sm" data-action="browse-path">浏览</button>
                  <button class="btn sm" data-action="check-path">检测</button>
                </div>
                <div class="help" id="path-check">最终目录为空时才使用这里。当前实际写入：${h(rootHelp)}</div>
              </div>
              <div class="field"><label>漫画子目录（可留空）</label>
                <input type="text" data-setting="comic_subdir" value="${h(subdirVal)}" placeholder="留空 = 直接放根目录">
                <div class="help">默认「漫画」，避免和写真/短剧目录混在一起；如果根目录本身已以「漫画」结尾，不会重复拼成 /漫画/漫画。</div>
              </div>
              <div class="field"><label>漫画磁盘最低保留（GB）</label>
                <input type="number" min="0" max="200" step="1" data-setting="min_free_gb" value="${h(s.min_free_gb || '3')}">
                <div class="help">只对漫画队列生效，低于该值停止入队。</div>
              </div>
            </div></div>
          </section>
          <section class="panel set-card" id="set-comic-collect">
            <div class="set-card-head"><div class="set-idx">2</div><div><h2>采集</h2><p>列表扫描一次拿整页，不在列表阶段打开详情；采集时才读详情和阅读器页表。总下载并发 = 同时采集本数 × 每章图片并发。</p></div></div>
            <div class="set-card-body"><div class="set-grid">
              <div class="field"><label>列表扫描并发（页）</label><input type="number" min="1" max="16" step="1" data-setting="comic_scan_workers" value="${h(s.comic_scan_workers || '3')}"><div class="help">默认 3；扫描间隔才是总闸，并发只决定排队线程数。风控时降到 2。</div></div>
              <div class="field"><label>扫描最小间隔（秒）</label><input type="number" min="0" max="10" step="0.05" data-setting="comic_scan_interval" value="${h(s.comic_scan_interval || '1.5')}"><div class="help">全站所有扫描线程共享；默认 1.5（约 40 页/分钟，首次全量约 3.5 小时）。实测 0.65 秒会在第 56 页触发 429，1.5 秒连续 450+ 页稳定；被 403/429 时会自动再拉大。</div></div>
              <div class="field"><label>403/429 冷却（秒）</label><input type="number" min="0" max="600" step="1" data-setting="comic_block_cooldown" value="${h(s.comic_block_cooldown || '60')}"><div class="help">触发站点保护后，所有漫画请求一起暂停这么久，再慢速续扫。</div></div>
              <div class="field"><label>章节清单并发（话）</label><input type="number" min="1" max="16" step="1" data-setting="comic_chapter_workers" value="${h(s.comic_chapter_workers || '3')}"><div class="help">合集有多话时，同时读几个阅读器页表。单行本通常只有 1 话。</div></div>
              <div class="field"><label>每章图片并发</label><input type="number" min="1" max="16" step="1" data-setting="comic_page_workers" value="${h(s.comic_page_workers || '6')}"><div class="help">一本内的图片同时下载数。</div></div>
              <div class="field"><label>允许缺页上限</label><input type="number" min="0" max="20" step="1" data-setting="comic_missing_page_tolerance" value="${h(s.comic_missing_page_tolerance ?? '1')}"><div class="help">0=严格；1=至少允许 1 页坏图，仍把剩余页打包并标「部分完成」，重试时只补缺页。默认 1。</div></div>
              <div class="field"><label>允许缺页比例（%）</label><input type="number" min="0" max="10" step="0.1" data-setting="comic_missing_page_ratio" value="${h(s.comic_missing_page_ratio ?? '1')}"><div class="help">按总页数自动放宽，默认 1%；例如 200 页允许 2 页坏图，避免几百页只坏一两页就整本失败。上限为 0 时本项不生效。</div></div>
              <div class="field"><label>同时采集漫画数</label><input type="number" min="1" max="4" step="1" data-setting="comic_book_concurrency" value="${h(s.comic_book_concurrency || '2')}"><div class="help">总下载线程 = 本值 × 每章图片并发。站点限流或磁盘吃紧时降到 1。</div></div>
              <div class="field"><label>批量采集兜底上限</label><input type="number" min="1" max="1000" step="1" data-setting="comic_batch_limit" value="${h(s.comic_batch_limit || '30')}"><div class="help">仅接口未传 limit 时使用；页面「采集选中」不受此限制。</div></div>
              <div class="field"><label>扫描后自动入队上限</label><input type="number" min="0" max="500" step="1" data-setting="comic_auto_collect_limit" value="${h(s.comic_auto_collect_limit || '30')}"><div class="help">0 = 扫描后不自动采集。</div></div>
              <div class="field"><label>保留原图</label><select data-setting="comic_keep_images"><option value="0" ${String(s.comic_keep_images || '0') === '0' ? 'selected' : ''}>关闭（打包后删除原图）</option><option value="1" ${String(s.comic_keep_images || '0') === '1' ? 'selected' : ''}>保留（排障用）</option></select><div class="help">开启后原图放在 CBZ 同目录的「标题_images」。</div></div>
            </div></div>
          </section>
          <section class="panel set-card" id="set-comic-cbz">
            <div class="set-card-head"><div class="set-idx">3</div><div><h2>CBZ</h2><p>阅读器里的每张图按顺序写入 CBZ；webp 等内容按文件头嗅探，需要时转 JPEG，避免阅读器不认后缀。</p></div></div>
            <div class="set-card-body"><div class="set-grid">
              <div class="field"><label>兜底转码</label><select data-setting="comic_cbz_transcode"><option value="1" ${String(s.comic_cbz_transcode ?? '1') === '1' ? 'selected' : ''}>开启（webp/avif 转 JPEG）</option><option value="0" ${String(s.comic_cbz_transcode ?? '1') === '0' ? 'selected' : ''}>关闭（原格式照装）</option></select><div class="help">这次实测站点图片后缀 .jpg 实际可能是 webp，建议开启。</div></div>
              <div class="field"><label>按需压缩</label><select data-setting="comic_cbz_shrink"><option value="1" ${String(s.comic_cbz_shrink ?? '1') === '1' ? 'selected' : ''}>开启（仅压超阈值的大图）</option><option value="0" ${String(s.comic_cbz_shrink ?? '1') === '0' ? 'selected' : ''}>关闭（原图直通）</option></select></div>
              <div class="field"><label>压缩长边上限</label><input type="number" min="0" max="8000" step="100" data-setting="comic_cbz_max_side" value="${h(s.comic_cbz_max_side || '1800')}"><div class="help">0=不压缩；1800 足够全屏阅读。</div></div>
              <div class="field"><label>压缩质量</label><input type="number" min="1" max="100" step="1" data-setting="comic_cbz_quality" value="${h(s.comic_cbz_quality || '88')}"></div>
              <div class="field"><label>并行转码/缩放页数</label><input type="number" min="1" max="8" step="1" data-setting="comic_pdf_workers" value="${h(s.comic_pdf_workers || '2')}"><div class="help">一本内同时处理几页；多核 NAS 可到 4。</div></div>
            </div></div>
          </section>
          <section class="panel set-card" id="set-comic-runtime">
            <div class="set-card-head"><div class="set-idx">4</div><div><h2>运行状态</h2><p>分类全量进度与磁盘余量。</p></div></div>
            <div class="set-card-body"><div class="set-grid">
              <div class="field"><label>版本</label><input type="text" value="${h(health.version || '')}" readonly></div>
              <div class="field"><label>磁盘剩余</label><input type="text" value="${free ? fmtBytes(free) : '--'}" readonly></div>
              <div class="field"><label>分类全量</label><input type="text" value="${(state.comic.stats || {}).categories_complete || 0} / ${(state.comic.stats || {}).categories || 0}" readonly></div>
            </div></div>
          </section>
          <p class="foot-note">漫画只保存在本地。请遵守站点条款与当地法律法规，不要公开传播下载内容。</p>
        </div>
      </div>`;
  }

  async function photoScanStart(payload, close = null) {
    try {
      const res = await api('/photos/scan', { method: 'POST', body: payload, timeout: 60000 });
      toast(res.message || '已开始扫描', 'ok');
      if (close) close();
      await loadPhotoCategories();
      await renderPhotosView();
      await refreshPhotoStatus();
    } catch (err) { toast(err.message, 'err'); }
  }

  function openPhotoScanModal() {
    const p = state.photo;
    const leaves = [];
    const srcLabels = Object.fromEntries((p.sources || []).map((item) => [item.key, item.label]));
    const prefix = (item) => (p.source ? '' : (srcLabels[item.source] ? `${srcLabels[item.source]} / ` : ''));
    (p.tree || []).forEach((root) => {
      if (root.kind === 'external') return;
      if (root.children && root.children.length) {
        root.children.forEach((child) => leaves.push({
          key: child.key, source: child.source || root.source,
          label: `${prefix(root)}${root.label} / ${child.label}`,
        }));
      } else {
        leaves.push({ key: root.key, source: root.source, label: `${prefix(root)}${root.label}` });
      }
    });
    if (!leaves.length && p.categories.length) {
      p.categories.filter((item) => item.kind !== 'group' && item.kind !== 'external')
        .forEach((item) => leaves.push({ key: item.key, source: item.source, label: item.label }));
    }
    const selected = new Set(p.category ? [p.category] : leaves.map((item) => item.key));
    // Danryoku 的列表页不显示日期，默认勾上详情同步，扫描时就补发布日期和标签。
    // 同时选了 Wnacg Cosplay 时默认不勾：Cosplay 有 900+ 页、上万本，
    // 每本再开详情页性价比低，且更容易触发站点 429；采集时会自动补标签。
    const hasWnacgCos = leaves.some((item) => item.source === 'wnacg_cos' && selected.has(item.key));
    const detailDefault = !hasWnacgCos && leaves.some((item) => item.source === 'danryoku' && selected.has(item.key));
    const modal = openModal(`
      ${modalHead('扫描写真套图')}
      <div class="mbody">
        <div class="field"><label>分类（可多选）</label>
          <div class="photo-scan-cats">
            ${leaves.map((item) => `<label class="check-card"><input type="checkbox" class="photo-scan-cat" value="${h(item.key)}" ${selected.has(item.key) ? 'checked' : ''}><span class="name">${h(item.label)}</span></label>`).join('')}
          </div>
        </div>
        <div class="field"><label>每个分类页数上限（0 = 全部页）</label><input id="photo-scan-pages" type="number" min="0" value="0"></div>
        <label class="checkbox-line"><input type="checkbox" id="photo-scan-details" ${detailDefault ? 'checked' : ''}> 同时同步详情与标签（并发抓取，推荐）</label>
        <label class="checkbox-line"><input type="checkbox" id="photo-scan-auto"> 扫描完成后自动入队采集新套图（最多 50 本）</label>
        <div class="scan-note" style="margin-top:12px">首次会按 ${leaves.length} 个叶子分类逐页抓列表；如果全部分类都选、页数填 0，会翻完站点全部分页。详情/标签不再是等全部分类扫完再跑第二轮：每页新套图会立刻进入详情队列，和后续列表页并发抓取（并发数在「写真设置 → 采集」里调），扫描横幅会同时显示「页进度 + 标签 x/y」。Danryoku 的列表不显示日期，勾选详情同步会补上发布日期与模特标签；Wnacg Cosplay 列表已含日期和页数，默认不勾详情，采集时会自动补标签。Cosplay 所有页请求共享 1.5 秒最小间隔，6 个 worker 也是排队发送，遇到 429 会冷却后从断点续扫。</div>
      </div>
      <div class="mfoot"><button class="btn ghost" data-close>取消</button><button class="btn pri" id="photo-scan-start">开始扫描</button></div>
    `, { wide: true });
    modal.q('#photo-scan-start').addEventListener('click', () => {
      const categories = $$('.photo-scan-cat', modal.mask).filter((box) => box.checked).map((box) => box.value);
      if (!categories.length) { toast('至少选择一个分类', 'err'); return; }
      photoScanStart({
        categories,
        pages: Number(modal.q('#photo-scan-pages').value || 0),
        details: modal.q('#photo-scan-details').checked,
        auto_collect: modal.q('#photo-scan-auto').checked,
      }, modal.close);
    });
  }

  async function photoCollectSelected() {
    const p = state.photo;
    const ids = Array.from(p.selected);
    if (!ids.length) { toast('先勾选要采集的套图', 'err'); return; }
    if (!confirm(`将把 ${ids.length} 本写真加入采集队列，打包 CBZ 后删除原图。继续？`)) return;
    try {
      const res = await api('/photos/collect', { method: 'POST', body: { ids } });
      toast(res.message || '已加入采集队列', 'ok');
      p.selected.clear();
      syncPhotoSelection();
      await refreshPhotoStatus();
    } catch (err) { toast(err.message, 'err'); }
  }

  async function photoCollectFilter(forceState = '') {
    const p = state.photo;
    const targetState = forceState || (p.state === 'favorite' ? 'all' : p.state);
    let total = p.total;
    if (forceState && forceState !== p.state) {
      try {
        const params = new URLSearchParams({
          category: p.category || '', tag: p.tag || '', q: p.q || '', state: targetState,
          favorite: '0', sort: p.sort || 'published', page: '1', per_page: '1',
          source: p.source || '',
        });
        const res = await api(`/photos?${params.toString()}`);
        total = res.total || 0;
      } catch (err) { toast(err.message, 'err'); return; }
    }
    if (!total) { toast('当前筛选没有套图', 'err'); return; }
    const label = forceState === 'undone'
      ? (p.category ? '该分类未下载合成' : '全部未下载合成')
      : '当前筛选';
    if (!confirm(`${label}共 ${total} 本，将全部加入采集队列。继续？`)) return;
    try {
      const res = await api('/photos/collect', {
        method: 'POST',
        // 0 = 当前筛选全部；分页由后端继续翻页取完。
        body: { filters: { category: p.category, tag: p.tag, q: p.q, state: targetState, favorite: targetState === 'all' && p.state === 'favorite', source: p.source || '' }, limit: 0 },
      });
      toast(res.message || '已加入采集队列', 'ok');
      await refreshPhotoStatus();
    } catch (err) { toast(err.message, 'err'); }
  }

  async function photoSyncTags() {
    const p = state.photo;
    if (!confirm('将按当前筛选同步全部套图的详情标签（可随时点“停止”中断）。并发抓取，比逐个点快很多。继续？')) return;
    try {
      const res = await api('/photos/tags/sync', {
        method: 'POST',
        body: { filters: { category: p.category, tag: p.tag, q: p.q, state: p.state === 'favorite' ? 'all' : p.state, source: p.source || '' }, limit: 0 },
      });
      toast(res.message || '已开始同步标签', 'ok');
      await refreshPhotoStatus();
    } catch (err) { toast(err.message, 'err'); }
  }

  async function photoRepairTitles() {
    // 已经有一轮在跑：直接把进度条顶出来，不重复触发。
    let current = null;
    try { current = await api('/photos/title-repair/status'); } catch (err) { /* 老版本没有这个接口 */ }
    if (current && current.state === 'running') {
      state.photo.repair = current;
      markRepairProgress(current);
      updatePhotoBanners();
      startPhotoRepairPolling();
      toast('已经在修复了，进度见上方', 'warn');
      return;
    }
    // 预览是纯数据库判断，不碰文件系统，所以很快。
    let preview;
    try {
      preview = await api('/photos/title-repair');
    } catch (err) { toast(err.message, 'err'); return; }
    if (!preview.suspect) {
      toast('没有发现乱码标题', 'ok');
      return;
    }
    const sample = (preview.samples || []).find((s) => s.old && s.new && s.old !== s.new);
    const hint = sample ? `\n例如：${sample.old}\n→ ${sample.new}` : '';
    if (!preview.repaired && !preview.needs_fetch) {
      toast(`发现 ${preview.suspect} 条疑似乱码，但都缺详情页地址，只能手改`, 'warn');
      return;
    }
    const parts = [];
    if (preview.repaired) parts.push(`可离线还原 ${preview.repaired} 条`);
    if (preview.needs_fetch) parts.push(`${preview.needs_fetch} 条需要回源重抓`);
    if (preview.with_pdf) parts.push(`涉及 ${preview.with_pdf} 个文件`);
    const fetchAll = preview.needs_fetch > 0;
    if (!confirm(`发现 ${preview.suspect} 条疑似乱码：${parts.join('，')}。`
      + (fetchAll ? '\n\n回源要一条条打开详情页，会慢一些（每条 1～2 秒）。' : '')
      + hint + '\n\n继续？')) return;
    try {
      const job = await api('/photos/title-repair', {
        method: 'POST',
        body: { fetch: fetchAll, fetch_limit: 100 },
        timeout: 30000,
      });
      state.photo.repair = job;
      markRepairProgress(job);
      updatePhotoBanners();
      startPhotoRepairPolling();
    } catch (err) { toast(err.message, 'err'); }
  }

  // 记下「计数最后一次变化的时间」，用来判断是卡住了还是只是慢。
  function markRepairProgress(job) {
    if (!job) return;
    const key = `${job.scanned || 0}|${job.repaired || 0}|${job.fetch_used || 0}`;
    const seen = state.photo.repairSeen;
    if (!seen || seen.key !== key) state.photo.repairSeen = { key, at: Date.now() };
  }

  function updatePhotoBanners() {
    const el = $('#photo-banners');
    if (el) el.innerHTML = photoBannersHTML();
  }

  // 修复是后台任务：进度交给全站调度器，重复进入页面不会叠加请求（同名订阅去重）。
  function startPhotoRepairPolling() {
    pollSubscribe('photo:repair', 1200, async () => {
      const job = await api('/photos/title-repair/status');
      state.photo.repair = job;
      markRepairProgress(job);
      updatePhotoBanners();
      if (!job || job.state !== 'running') {
        pollStop('photo:repair');
        toast((job && job.message) || '修复结束', job && job.state === 'error' ? 'err' : 'ok');
        await refreshPhotoStatus();
        if (state.route.name === 'photos') await renderPhotosView();
      }
    }, {
      onLost: () => {
        pollStop('photo:repair');
        toast('修复进度连接断开，可稍后回来看结果', 'warn');
      },
    });
  }

  // 进入页面时对齐一次：任务可能是在别的页面启动的，也可能早就跑完了。
  async function syncPhotoRepair() {
    try {
      const job = await api('/photos/title-repair/status');
      if (!job || !job.state || job.state === 'idle') return;
      state.photo.repair = job;
      markRepairProgress(job);
      updatePhotoBanners();
      if (job.state === 'running') startPhotoRepairPolling();
    } catch (err) { /* 旧版后端没有这个接口，忽略 */ }
  }

  // --------------------------------------------------------------------- scans
  async function renderScansView() {
    const token = ++renderToken;
    $('#view').innerHTML = '<div class="skeleton" style="height:120px;border-radius:12px"></div>';
    try {
      const res = await api(gurl('/scans?limit=60'));
      if (token !== renderToken) return;
      state.scanRuns = res.items || [];
      $('#view').innerHTML = `
        <div class="page-head"><h1>扫描历史</h1><p>最近 60 次扫库记录；中断后可继续（已同步详情会跳过）</p></div>
        ${state.scanRuns.length ? state.scanRuns.map((run) => {
          const opts = run.options || {};
          const modules = (opts.modules || []).map(moduleLabel).join(' / ') || run.module || '—';
          const running = run.state === 'running';
          const resumable = ['canceled', 'error', 'interrupted'].includes(run.state);
          const stateText = running ? '扫描中' : run.state === 'done' ? '完成' : run.state === 'canceled' ? '已停止' : run.state === 'error' ? '异常' : run.state === 'interrupted' ? '已中断' : run.state;
          return `<div class="scan-run ${run.state}">
            <div class="scan-run-main">
              <div class="scan-run-title"><b>#${run.id}</b><span class="state">${h(stateText)}</span><span>${h(modules)}</span></div>
              <div class="scan-run-sub">${h(shortTime(run.started_at) || '')} → ${h(shortTime(run.finished_at) || '进行中')}</div>
              <div class="scan-run-stats"><span>发现 <b>${run.found || 0}</b></span><span>新增 <b>${run.new_count || 0}</b></span><span>更新 <b>${run.updated_count || 0}</b></span></div>
              <div class="scan-run-msg">${h(run.message || '')}</div>
            </div>
            <div class="scan-run-actions">
              ${run.resumed_from ? `<span class="tag">续 #${run.resumed_from}</span>` : ''}
              ${resumable ? `<button class="btn sm pri" data-action="scan-resume" data-id="${run.id}">继续扫描</button>` : ''}
              ${running ? '<span class="tag">进行中</span>' : ''}
            </div>
          </div>`;
        }).join('') : emptyHTML('还没有扫描记录', '开始一次采集后，这里会保留历史。', '开始采集', 'open-scan')}
      `;
    } catch (err) {
      if (token === renderToken) $('#view').innerHTML = emptyHTML('扫描历史加载失败', err.message, '重试', 'reload');
    }
  }

  // ---------------------------------------------------------------- duplicates
  function syncDupSelection() {
    const count = state.dupSelected.size;
    const label = $('#dup-selected-count');
    if (label) label.textContent = count;
    $$('.dup-card[data-dup-id]').forEach((card) => {
      const id = Number(card.dataset.dupId);
      const selected = state.dupSelected.has(id);
      card.classList.toggle('selected', selected);
      const check = card.querySelector('input[data-action="dup-check"]');
      if (check) check.checked = selected;
    });
    $$('[data-action^="dup-batch-"]').forEach((btn) => { btn.disabled = count === 0; });
  }

  function allDuplicateItems() {
    return (state.duplicates || []).flatMap((g) => g.items || []);
  }

  async function renderDuplicatesView() {
    const token = ++renderToken;
    if (state.group === 'film') {
      // 欧美影视不参与同名去重：同名影片各自独立展示
      $('#view').innerHTML = `
        <div class="page-head"><h1>重复剧</h1><p>同名去重只作用于短剧分区</p></div>
        ${emptyHTML('欧美影视不参与同名去重', '同名影片各自独立展示，无需处理重复版本。', '', '')}
      `;
      return;
    }
    $('#view').innerHTML = '<div class="skeleton" style="height:120px;border-radius:12px"></div>';
    try {
      const params = new URLSearchParams({
        page: String(state.dupPage), per_page: String(state.dupPerPage), q: state.dupQ || '',
      });
      const res = await api(gurl('/duplicates?' + params.toString()));
      if (token !== renderToken) return;
      state.duplicates = res.groups || [];
      state.dupTotal = Number(res.total) || 0;
      state.dupPages = Number(res.pages) || 0;
      state.dupPage = Number(res.page) || 1;
      const existingIds = new Set(state.duplicates.flatMap((g) => g.items.map((i) => i.id)));
      state.dupSelected = new Set([...state.dupSelected].filter((id) => existingIds.has(id)));
      const from = state.dupTotal ? (state.dupPage - 1) * state.dupPerPage + 1 : 0;
      const to = Math.min(state.dupTotal, state.dupPage * state.dupPerPage);
      $('#view').innerHTML = `
        <div class="page-head"><h1>重复剧</h1><p>同名剧默认只展示一个版本；内容不同的可「独立保留」，目录名会自动带站点 ID 防止覆盖</p></div>
        <div class="dup-toolbar">
          <input id="dup-q" type="search" class="dup-search" value="${h(state.dupQ)}" placeholder="搜索标题…" autocomplete="off">
          <button class="btn sm ghost" data-action="dup-search">搜索</button>
          <span>已选 <b id="dup-selected-count">${state.dupSelected.size}</b> 个版本</span>
          <button class="btn sm ghost" data-action="dup-select-all">全选本页</button>
          <button class="btn sm ghost" data-action="dup-select-hidden">全选隐藏</button>
          <button class="btn sm ghost" data-action="dup-select-clear">清空</button>
          <span class="divider"></span>
          <button class="btn sm" data-action="dup-batch-keep">独立保留</button>
          <button class="btn sm ghost" data-action="dup-batch-unkeep">取消独立</button>
          <button class="btn sm" data-action="dup-batch-subscribe">批量订阅</button>
          <button class="btn sm pri" data-action="dup-batch-download">批量下载</button>
          <span class="dup-hint">批量订阅/下载会自动独立保留隐藏版本</span>
        </div>
        ${state.duplicates.length ? state.duplicates.map((group) => `
          <div class="dup-group">
            <div class="dup-head"><b>${h(group.title)}</b><span>${group.items.length} 个版本</span>${group.manual ? '<span class="pill warn">手动指定</span>' : ''}</div>
            <div class="dup-grid">
              ${group.items.map((item) => `<div class="dup-card ${item.is_duplicate ? 'hidden-version' : 'preferred'} ${item.keep_separate ? 'kept-version' : ''} ${state.dupSelected.has(item.id) ? 'selected' : ''}" data-dup-id="${item.id}">
                <label class="dup-check" title="选择"><input type="checkbox" data-action="dup-check" data-id="${item.id}" ${state.dupSelected.has(item.id) ? 'checked' : ''}></label>
                <img src="${h(thumbURL(item.cover, 160, item.updated_at))}" alt="${h(item.title || '')}" loading="lazy" decoding="async" onerror="this.style.visibility='hidden'">
                <div class="dup-main">
                  <div class="dup-title">${h(item.title)}</div>
                  <div class="dup-sub">${h(item.source_label || '')} · ${h(item.module_label || '')} · #${h(item.raw_site_id || '')} · ${item.done_ep || 0}/${item.total_ep || 0} 集</div>
                  <div class="dup-tags">
                    <span class="tag">${item.is_duplicate ? '已隐藏' : '当前展示'}</span>
                    ${item.keep_separate ? '<span class="tag">独立保留</span>' : ''}
                    ${item.manual_preferred ? '<span class="tag">手动主版本</span>' : ''}
                  </div>
                </div>
                <div class="dup-actions">
                  ${item.is_duplicate ? `<button class="btn sm pri" data-action="dup-prefer" data-id="${item.id}">设为主版本</button>` : ''}
                  ${item.keep_separate ? `<button class="btn sm ghost" data-action="dup-keep" data-id="${item.id}" data-keep="0">取消独立</button>` : `<button class="btn sm" data-action="dup-keep" data-id="${item.id}" data-keep="1">独立保留</button>`}
                  <button class="btn sm" data-action="dup-subscribe" data-id="${item.id}">${item.subscribed ? '已订阅' : '订阅'}</button>
                  <button class="btn sm pri" data-action="dup-download" data-id="${item.id}">下载</button>
                  ${!item.is_duplicate && group.manual ? `<button class="btn sm ghost" data-action="dup-auto" data-id="${item.id}">恢复自动</button>` : ''}
                </div>
              </div>`).join('')}
            </div>
          </div>`).join('') : emptyHTML(state.dupQ ? '没有匹配的重复剧' : '没有同名重复剧',
            state.dupQ ? '换个关键词试试。' : '当前媒体库没有同名分组。', '', '')}
        ${state.dupPages > 1 ? `<div class="dup-pager">
          <button class="btn sm ghost" data-action="dup-prev" ${state.dupPage <= 1 ? 'disabled' : ''}>上一页</button>
          <span>第 <b>${state.dupPage}</b> / ${state.dupPages} 页 · ${from}–${to} / ${state.dupTotal} 组</span>
          <button class="btn sm ghost" data-action="dup-next" ${state.dupPage >= state.dupPages ? 'disabled' : ''}>下一页</button>
        </div>` : ''}
      `;
      const dq = $('#dup-q');
      if (dq) dq.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
          event.preventDefault();
          $('[data-action="dup-search"]')?.click();
        }
      });
      syncDupSelection();
    } catch (err) {
      if (token === renderToken) $('#view').innerHTML = emptyHTML('重复剧加载失败', err.message, '重试', 'reload');
    }
  }

  // --------------------------------------------------------------------- tags
  async function renderTagsView() {
    await loadTags();
    const tags = state.tags || [];
    const excluded = state.excludedTags || [];
    const excludedNames = new Set(excluded.map((t) => t.name));
    const siteTags = (state.stats && state.stats.site_tags) || [];
    const allNames = [...new Set([...siteTags.map((t) => t.name), ...tags.map((t) => t.name), ...excluded.map((t) => t.name)])];
    $('#view').innerHTML = `
      <div class="page-head"><h1>标签管理</h1><p>整理媒体库；排除的标签会全局隐藏相关剧集</p></div>

      <div class="panel" style="margin-bottom:14px">
        <h2 style="font-size:13px;margin-bottom:6px">排除标签</h2>
        <p class="hint" style="margin-bottom:9px">加入后，含该标签的剧不再出现在媒体库、更新提醒、订阅和统计中。恢复后重新显示，文件不会删除。</p>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          <input id="exclude-tag-input" list="all-tag-names" type="text" placeholder="输入或选择要排除的标签，例如：乱伦 / 已下载" style="height:36px;padding:0 11px;border-radius:8px;border:1px solid var(--line2);background:var(--bg2);outline:none;min-width:240px;flex:1;max-width:380px">
          <datalist id="all-tag-names">${allNames.map((n) => `<option value="${h(n)}"></option>`).join('')}</datalist>
          <button class="btn pri" data-action="exclude-tag">排除标签</button>
        </div>
        <div class="excluded-list" style="margin-top:10px">
          ${excluded.length ? excluded.map((t) => `<span class="excluded-chip">${h(t.name)}<button data-action="restore-tag" data-name="${h(t.name)}" title="恢复显示">恢复</button></span>`).join('') : '<span class="hint">还没有排除标签</span>'}
        </div>
      </div>

      <div class="panel" style="margin-bottom:14px">
        <h2 style="font-size:13px;margin-bottom:9px">题材标签 <small style="color:var(--dim);font-weight:400">${siteTags.length} 个</small></h2>
        <div class="tag-grid">
          ${siteTags.length ? siteTags.map((tag) => `<div class="tag-card">
            <span class="tag-dot" style="background:#7db6d9"></span>
            <b>${h(tag.name)}</b><small>${tag.count} 部</small>
            <button class="icon" data-action="set-site-tag" data-site-tag="${h(tag.name)}" title="筛选">⌕</button>
            <button class="icon" data-action="exclude-tag" data-name="${h(tag.name)}" title="排除该标签">⊘</button>
          </div>`).join('') : '<div class="tag-empty">暂无可排除的题材标签</div>'}
        </div>
      </div>

      <div class="panel">
        <h2 style="font-size:13px;margin-bottom:9px">自建标签</h2>
        <div style="display:flex;gap:9px;flex-wrap:wrap;align-items:center;margin-bottom:12px">
          <input id="new-tag-name" type="text" placeholder="新标签，例如：精品 / 待二刷" style="height:36px;padding:0 11px;border-radius:8px;border:1px solid var(--line2);background:var(--bg2);outline:none;min-width:240px;flex:1;max-width:380px">
          <input id="new-tag-color" type="color" value="#ff5c7a" style="width:36px;height:36px;border:1px solid var(--line2);border-radius:8px;background:var(--bg2);padding:3px">
          <button class="btn pri" data-action="tag-create">创建标签</button>
        </div>
        <div class="tag-grid">
          ${tags.length ? tags.filter((tag) => !excludedNames.has(tag.name)).map((tag) => `<div class="tag-card">
            <span class="tag-dot" style="background:${h(tag.color)}"></span>
            <b>${h(tag.name)}</b><small>${tag.count} 部${tag.kind === 'system' ? ' · 自动' : ''}</small>
            <button class="icon" data-action="set-tag" data-tag="${h(tag.name)}" title="筛选">⌕</button>
            <button class="icon" data-action="exclude-tag" data-name="${h(tag.name)}" title="排除该标签">⊘</button>
            ${tag.kind === 'system' ? '' : `<button class="icon" data-action="tag-delete" data-id="${tag.id}" title="删除">×</button>`}
          </div>`).join('') : '<div class="tag-empty">还没有自建标签</div>'}
        </div>
      </div>`;
    const input = $('#exclude-tag-input');
    if (input) input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        $('[data-action="exclude-tag"]').click();
      }
    });
  }

  // ----------------------------------------------------------------- settings
  // ------------------------------------------------------------- 字幕翻译（独立页）
  async function renderSubtitlesView() {
    let conf = {};
    try { conf = await api('/subtitles/config'); } catch (_) {}
    const s = conf || {};
    subUI.state = 'all';
    subUI.q = '';
    subUI.page = 1;
    subUI.logSig = '';
    subUI.wired = false;
    const asrKind = s.asr_kind === 'local' ? '本地 Whisper（faster-whisper）'
      : (s.asr_kind === 'deepseek' ? 'DeepSeek /v1/tools/asr' : 'OpenAI /audio/transcriptions');
    $('#view').innerHTML = `
      <div class="page-head">
        <div class="ph-main">
          <h1>字幕翻译</h1>
          <p>抽内嵌字幕（没有就语音识别）→ 逐句译成中文 → 只保留 <code>&lt;视频&gt;.zh.srt</code>。配置跨分区生效。</p>
        </div>
        <div class="right">
          <button class="btn" id="sub-pause-btn" data-action="subtitle-pause">暂停队列</button>
          <button class="btn" id="sub-stop-btn" data-action="subtitle-stop">停止队列</button>
          <button class="btn" data-action="sub-save">保存配置</button>
          <button class="btn pri" data-action="subtitle-queue">生成缺失字幕</button>
        </div>
      </div>

      <div class="sub-stats" id="subtitle-summary">
        ${['进行中', '排队', '失败', '完成', '未生成'].map((k) => `
          <div class="stat-tile"><div class="k">${k}</div><div class="v">–</div><div class="s">&nbsp;</div></div>`).join('')}
      </div>

      <div class="sub-split">
      <section class="panel sub-queue">
        <div class="panel-head">
          <div class="ph-title"><h2>任务队列</h2><span class="hint" id="sub-queue-meta">读取中…</span></div>
          <div class="sub-tools">
            <label class="mini-search"><span>⌕</span>
              <input id="sub-search" type="search" placeholder="搜索剧名 / 消息" autocomplete="off">
            </label>
            <select id="sub-page-size" title="每页条数">
              <option value="20">20 条/页</option>
              <option value="30" selected>30 条/页</option>
              <option value="50">50 条/页</option>
              <option value="100">100 条/页</option>
            </select>
            <label class="mini-check" title="每 2 秒刷新队列与日志">
              <input type="checkbox" id="sub-live" checked> 实时刷新
            </label>
          </div>
        </div>
        <div class="sub-filters" id="sub-filters"></div>
        <div class="sub-list" id="subtitle-board"><div class="empty-line">读取中…</div></div>
        <div class="sub-foot">
          <div class="sub-pager" id="sub-pager"></div>
          <div class="sub-bulk">
            <button class="btn sm" data-action="subtitle-retry">重试全部失败</button>
            <button class="btn sm ghost" data-action="subtitle-clear">清理已结束</button>
          </div>
        </div>
      </section>

      <section class="panel sub-log-card">
        <div class="panel-head">
          <div class="ph-title"><h2>运行日志</h2><span class="hint" id="sub-log-meta">最近 200 行 · 来自 app.subtitles</span></div>
          <div class="sub-tools">
            <label class="mini-check"><input type="checkbox" id="sub-log-follow" checked> 自动滚到底</label>
            <button class="btn sm" data-action="subtitle-log-refresh">刷新</button>
            <button class="btn sm ghost" data-action="subtitle-log-copy">复制</button>
          </div>
        </div>
        <pre class="sub-log" id="subtitle-log">（暂无字幕日志）</pre>
      </section>
      </div>

      <details class="panel sub-config" id="sub-config" ${s.llm_ready ? '' : 'open'}>
        <summary>
          <span class="sum-title">翻译与识别配置</span>
          <span class="site-pill ${s.llm_ready ? 'ok' : 'warn'}">${s.llm_ready ? '大模型已配置' : '大模型未配置'}</span>
          <span class="site-pill ${s.asr_ready ? 'ok' : 'warn'}">${s.asr_ready ? '语音识别可用' : '语音识别不可用'}</span>
          <span class="sum-hint">日常不用改，配好一次就行</span>
        </summary>
        <div class="sub-cfg-grid">
          <div class="cfg-card">
            <h3>① 大模型（翻译）</h3>
            <div class="field">
              <label>接口地址</label>
              <input type="text" data-sub="llm_base" value="${h(s.llm_base || '')}" placeholder="https://api.deepseek.com/v1">
            </div>
            <div class="field">
              <label>模型名</label>
              <input type="text" data-sub="llm_model" value="${h(s.llm_model || '')}" placeholder="deepseek-flash">
            </div>
            <div class="field">
              <label>API Key</label>
              <input type="password" data-sub="llm_key" value="${h(s.llm_key || '')}" placeholder="sk-...">
            </div>
            <div class="help">DeepSeek 地址用 <code>https://api.deepseek.com/v1</code>，模型名 <code>deepseek-flash</code>。留空则复用设置页那套 OpenAI 兼容配置。</div>
            <div class="cfg-actions">
              <button class="btn sm" data-action="sub-test">测试连接</button>
              <span class="help" id="subtitle-test-result"></span>
            </div>
          </div>

          <div class="cfg-card">
            <h3>② 语音识别（没有内嵌字幕时）</h3>
            <div class="field">
              <label>识别引擎</label>
              <select data-sub="asr_engine">
                <option value="auto" ${(s.asr_engine || 'auto') === 'auto' ? 'selected' : ''}>自动（装了本地就本地，否则云端）</option>
                <option value="local" ${s.asr_engine === 'local' ? 'selected' : ''}>本地 Whisper（免费 / 离线 / 时间戳准）</option>
                <option value="openai" ${s.asr_engine === 'openai' ? 'selected' : ''}>云端 OpenAI 兼容 /audio/transcriptions</option>
                <option value="deepseek" ${s.asr_engine === 'deepseek' ? 'selected' : ''}>DeepSeek /v1/tools/asr</option>
              </select>
              <div class="help">当前生效：<b>${h(asrKind)}</b>；本地引擎 ${s.local_installed ? '<b>已安装</b>' : '未安装（<code>pip install faster-whisper</code>）'}，模型 <b>${h(s.asr_local_model || 'small')}</b> ${s.local_model_present ? '已下载' : '未下载（首次自动下）'}。</div>
            </div>
            <div class="field-row">
              <div class="field"><label>本地模型</label>
                <select data-sub="asr_local_model">
                  ${(s.local_models || ['small']).map((m) => `<option value="${m}" ${(s.asr_local_model || 'small') === m ? 'selected' : ''}>${m} · ${h((s.local_model_hint || {})[m] || '')}</option>`).join('')}
                </select></div>
              <div class="field"><label>模型下载源</label>
                <input type="text" data-sub="asr_hf_mirror" value="${h(s.asr_hf_mirror || '')}" placeholder="https://hf-mirror.com"></div>
            </div>
            <div class="field-row">
              <div class="field"><label>同时跑几集</label>
                <input type="number" min="1" max="4" data-sub="asr_workers" value="${h(s.asr_workers || '2')}"></div>
              <div class="field"><label>每路 CPU 线程（0=自动）</label>
                <input type="number" min="0" max="32" data-sub="asr_threads" value="${h(s.asr_threads || '0')}"></div>
            </div>
            <div class="help">并发 2 路大约快 1.8 倍；核少调到 1。改完保存并重启程序生效。</div>
            <details class="cfg-fold">
              <summary>云端接口（选本地引擎就不用填）</summary>
              <div class="field-row">
                <div class="field"><label>接口地址</label>
                  <input type="text" data-sub="asr_base" value="${h(s.asr_base || '')}" placeholder="留空复用上面的地址"></div>
                <div class="field"><label>模型</label>
                  <input type="text" data-sub="asr_model" value="${h(s.asr_model || '')}" placeholder="whisper-1"></div>
              </div>
              <div class="field-row">
                <div class="field"><label>API Key</label>
                  <input type="password" data-sub="asr_key" value="${h(s.asr_key || '')}" placeholder="留空复用上面的 Key"></div>
                <div class="field"><label>语言</label>
                  <input type="text" data-sub="asr_lang" value="${h(s.asr_lang || '')}" placeholder="留空自动（zh / en）"></div>
              </div>
            </details>
            <div class="cfg-actions">
              <button class="btn sm" data-action="sub-test-asr">测试语音识别</button>
              <span class="hint">会抽 20 秒真音频跑一遍，本地首次要下模型</span>
            </div>
            <div class="site-check" id="sub-asr-result"></div>
          </div>

          <div class="cfg-card">
            <h3>③ 批量、审校与术语</h3>
            <div class="switch-row">
              <div><div class="label">新下载自动生成中文字幕</div><div class="desc">下载完成后自动进队列</div></div>
              <button class="switch ${s.auto !== '0' ? 'on' : ''}" data-sub="auto"></button>
            </div>
            <div class="field"><label>翻译策略</label>
              <div class="field-row">
                <select data-sub="trans_engine">
                  <option value="google"${s.trans_engine !== 'llm' ? ' selected' : ''}>谷歌翻译优先（大模型兜底）</option>
                  <option value="llm"${s.trans_engine === 'llm' ? ' selected' : ''}>只用大模型</option>
                </select>
                <select data-sub="trans_review">
                  <option value="suspect"${s.trans_review !== 'off' && s.trans_review !== 'all' ? ' selected' : ''}>可疑行审校</option>
                  <option value="off"${s.trans_review === 'off' ? ' selected' : ''}>不审校（最快）</option>
                  <option value="all"${s.trans_review === 'all' ? ' selected' : ''}>全部审校（最准最慢）</option>
                </select>
                <input type="number" min="1" max="8" data-sub="trans_workers" value="${h(s.trans_workers || '4')}" title="谷歌接口并发">
              </div>
              <div class="help">谷歌逐句免费翻；空结果、没中文、照抄原文的行才送大模型。谷歌状态：${s.google_available === false ? '端点冷却中，暂时全走大模型' : '可用'}。</div>
            </div>
            <div class="field"><label>每批句数 / 每批字符 / 并发</label>
              <div class="field-row">
                <input type="number" min="4" max="60" data-sub="batch_lines" value="${h(s.batch_lines || '20')}">
                <input type="number" min="300" max="4000" data-sub="batch_chars" value="${h(s.batch_chars || '1200')}">
                <input type="number" min="1" max="4" data-sub="workers" value="${h(s.workers || '2')}">
              </div>
              <div class="help">句数越少越稳越慢；并发高更容易被限流。</div>
            </div>
            <div class="field"><label>术语表（一行一个：原名=译名）</label>
              <textarea data-sub="glossary" rows="4" placeholder="原名=译名，一行一个">${h(s.glossary || '')}</textarea>
            </div>
            <div class="field"><label>单次入队上限（0 = 全部缺失）</label>
              <input type="number" min="0" id="sub-queue-limit" value="0" placeholder="0">
              <div class="help">库太大时先跑最近 N 集，按入库倒序。</div>
            </div>
          </div>
        </div>
      </details>`;
    setTimeout(() => { loadSubtitleBoard(); }, 20);
  }

  async function renderPhotoSettingsView() {
    await loadHealth();
    // 设置页只需要配置与磁盘信息；全量 stats 由后台缓存预热，不再阻塞页面。
    try { state.settings = (await api(gurl('/settings'))).settings || {}; } catch (_) {}
    const s = state.settings || {};
    const health = state.health || {};
    const free = health.disk_free || 0;
    const rootVal = s.download_root || '';
    const subdirVal = s.photo_subdir == null ? '写真' : s.photo_subdir;
    const rootBase = rootVal.replace(/[\\/]+$/, '');
    const subClean = subdirVal.replace(/^[\\/]+|[\\/]+$/g, '');
    const rootHelp = `${rootBase || '全局下载目录'}${subClean ? '/' + subClean : ''}/分类/标题.cbz`;
    let photoCats = [];
    try {
      const catRes = await api('/photos/categories?include_hidden=1');
      photoCats = (catRes.items || []).filter((item) => item.kind !== 'external');
    } catch (_) {}
    const excluded = new Set(String(s.photo_scan_exclude || '').split(',').map((item) => item.trim()).filter(Boolean));
    const hiddenCats = new Set(String(s.photo_hide_categories || '').split(',').map((item) => item.trim()).filter(Boolean));
    $('#view').innerHTML = `
      <div class="page-head set-head">
        <div class="ph-main">
          <h1>写真设置</h1>
          <p>写真采集 · 秀人网 + Danryoku · CBZ 输出。只影响写真分区，不碰短剧和欧美影视。</p>
        </div>
        <div class="right">
          <span class="set-dirty hidden" id="set-dirty"><i></i>未保存</span>
          <button class="btn ghost hidden" id="set-reset" data-action="settings-reset">撤销</button>
          <button class="btn pri" data-action="settings-save">保存设置</button>
        </div>
      </div>

      <div class="set-layout">
        <nav class="set-tabs">
          <button class="on" data-action="set-jump" data-target="set-storage"><b>存储</b><span>文件根目录与空间守卫</span></button>
          <button data-action="set-jump" data-target="set-photo-collect"><b>采集</b><span>并发、分页与批量上限</span></button>
          <button data-action="set-jump" data-target="set-photo-pdf"><b>CBZ</b><span>压缩质量与封面宽度</span></button>
          <button data-action="set-jump" data-target="set-runtime"><b>运行状态</b><span>依赖、磁盘、版本</span></button>
        </nav>

        <div class="set-wrap">
          <section class="panel set-card" id="set-storage">
            <div class="set-card-head">
              <div class="set-idx">1</div>
              <div><h2>存储</h2><p>CBZ 落盘位置。实际路径是「根目录 / 写真子目录 / 分类 / 标题.cbz」。</p></div>
            </div>
            <div class="set-card-body">
              <div class="set-grid">
                <div class="field span2"><label>写真独立下载根目录</label>
                  <div class="field-row">
                    <input type="text" data-setting="download_root" id="setting-root" value="${h(rootVal)}" placeholder="留空沿用全局下载根目录">
                    <button class="btn sm" data-action="browse-path">浏览</button>
                    <button class="btn sm" data-action="check-path">检测</button>
                  </div>
                  <div class="help" id="path-check">保存后只影响写真，不再跟随短剧/欧美影视的下载根目录。实际写入：${h(rootHelp)}</div>
                </div>
                <div class="field"><label>写真子目录（可留空）</label>
                  <input type="text" data-setting="photo_subdir" value="${h(subdirVal)}" placeholder="留空 = 直接放根目录">
                  <div class="help">留空时 CBZ 直接放「写真独立下载根目录」下。</div>
                </div>
                <div class="field"><label>写真磁盘最低保留（GB）</label>
                  <input type="number" min="0" max="200" step="1" data-setting="min_free_gb" value="${h(s.min_free_gb || '3')}">
                  <div class="help">只对写真队列生效，低于该值停止入队。</div>
                </div>
              </div>
            </div>
          </section>

          <section class="panel set-card" id="set-photo-collect">
            <div class="set-card-head">
              <div class="set-idx">2</div>
              <div><h2>采集</h2><p>每本内部可并行下载图片，多本套图也可同时采集；总并发 = 同时套图数 × 每本图片并发。</p></div>
            </div>
            <div class="set-card-body">
              <div class="set-grid">
                <div class="field"><label>每本图片并发</label>
                  <input type="number" min="1" max="8" step="1" data-setting="photo_workers" value="${h(s.photo_workers || '4')}">
                  <div class="help">默认 4；站点抖动或磁盘吃紧时降到 2，带宽充足可到 6-8。</div>
                </div>
                <div class="field"><label>同时采集套图数</label>
                  <input type="number" min="1" max="6" step="1" data-setting="photo_set_concurrency" value="${h(s.photo_set_concurrency || '2')}">
                  <div class="help">默认 2；总下载线程 = 本值 × 每本图片并发。站点限流或磁盘吃紧时降到 1。</div>
                </div>
                <div class="field"><label>列表扫描并发（页）</label>
                  <input type="number" min="1" max="32" step="1" data-setting="photo_scan_workers" value="${h(s.photo_scan_workers || '6')}">
                  <div class="help">同时翻多少页。书籍多时调高到 8-12 可数倍加速；被站点限流时调低。</div>
                </div>
                <div class="field"><label>绅士漫画 Cosplay 扫描间隔（秒）</label>
                  <input type="number" min="0" max="10" step="0.05" data-setting="photo_wnacg_scan_interval" value="${h(s.photo_wnacg_scan_interval || '1.5')}">
                  <div class="help">只作用于 Wnacg Cosplay；默认 1.5。所有页请求共享这个间隔，6 个扫描 worker 也会排队，不会把发送速率打高。</div>
                </div>
                <div class="field"><label>绅士漫画 403/429 冷却（秒）</label>
                  <input type="number" min="0" max="600" step="1" data-setting="photo_wnacg_block_cooldown" value="${h(s.photo_wnacg_block_cooldown || '60')}">
                  <div class="help">只作用于 Wnacg Cosplay；被限流时全站暂停，冷却结束自动续扫，断点保留。</div>
                </div>
                <div class="field"><label>详情/标签并发（本）</label>
                  <input type="number" min="1" max="32" step="1" data-setting="photo_detail_workers" value="${h(s.photo_detail_workers || '8')}">
                  <div class="help">同时打开多少本详情页抓标签。扫描同步详情、批量同步标签都用它。调到 8-16 明显更快。</div>
                </div>
                <div class="field"><label>同时打包 CBZ 数</label>
                  <input type="number" min="1" max="2" step="1" data-setting="photo_merge_concurrency" value="${h(s.photo_merge_concurrency || '1')}">
                  <div class="help">合并很吃 CPU，建议 1；下载完会立刻释放下载槽，进入独立合并队列。</div>
                </div>
                <div class="field"><label>扫描默认页数</label>
                  <input type="number" min="0" max="999" step="1" data-setting="photo_max_pages" value="${h(s.photo_max_pages || '0')}">
                  <div class="help">0 = 全部分页；定时任务始终只扫最新 1 页。</div>
                </div>
                <div class="field"><label>批量采集兜底上限</label>
                  <input type="number" min="1" max="1000" step="1" data-setting="photo_batch_limit" value="${h(s.photo_batch_limit || '30')}">
                  <div class="help">仅接口/旧入口未传上限时使用；页面上的「采集当前筛选全部」不受此限制。</div>
                </div>
                <div class="field"><label>扫描后自动入队上限</label>
                  <input type="number" min="0" max="500" step="1" data-setting="photo_auto_collect_limit" value="${h(s.photo_auto_collect_limit || '50')}">
                  <div class="help">0 = 不自动入队。</div>
                </div>
                <div class="field"><label>标签同步跳过天数</label>
                  <input type="number" min="0" max="3650" step="1" data-setting="photo_tag_resync_days" value="${h(s.photo_tag_resync_days ?? '7')}">
                  <div class="help">最近 N 天已同步过、已有标签的套图在「同步标签」时自动跳过；0 = 每次都全量刷新。</div>
                </div>
                <div class="field span2"><label>每日全量扫描排除分类</label>
                  <div class="photo-scan-cats" style="max-height:240px">
                    ${photoCats.length ? photoCats.map((item) => `<label class="check-card ${item.kind === 'group' ? 'group' : ''}"><input type="checkbox" data-photo-exclude value="${h(item.key)}" ${excluded.has(String(item.key)) ? 'checked' : ''}><span class="name">${h(item.label)}</span><span class="desc">${item.kind === 'group' ? '整组' : h(item.key)}</span></label>`).join('') : '<div class="help">还没有分类数据，先到写真页点「刷新分类」。</div>'}
                  </div>
                  <div class="help">勾选后，写真定时任务和全量扫描会跳过这些分类；勾选一级分组会排除其下所有子分类。手动扫描弹窗里明确勾选的分类不受影响。已保存 <b id="photo-exclude-saved">${excluded.size}</b> 个，当前勾选 <b id="photo-exclude-count">${excluded.size}</b> 个，修改后点右上角保存生效。</div>
                </div>
                <div class="field span2"><label>不展示分类</label>
                  <div class="photo-scan-cats" style="max-height:240px">
                    ${photoCats.length ? photoCats.map((item) => `<label class="check-card ${item.kind === 'group' ? 'group' : ''}"><input type="checkbox" data-photo-hide value="${h(item.key)}" ${hiddenCats.has(String(item.key)) ? 'checked' : ''}><span class="name">${h(item.label)}</span><span class="desc">${item.kind === 'group' ? '整组隐藏' : '不展示'}</span></label>`).join('') : '<div class="help">还没有分类数据，先到写真页点「刷新分类」。</div>'}
                  </div>
                  <div class="help">只影响写真页的分类树、套图列表、标签和统计，不会删除已下载文件，也不会停止定时采集。勾选一级分组会连同子分类一起隐藏。已保存 <b id="photo-hide-saved">${hiddenCats.size}</b> 个，当前勾选 <b id="photo-hide-count">${hiddenCats.size}</b> 个。</div>
                </div>
                <div class="field"><label>保留原图</label>
                  <select data-setting="photo_keep_images">
                    <option value="0" ${String(s.photo_keep_images || '0') === '0' ? 'selected' : ''}>关闭（打包后删除原图）</option>
                    <option value="1" ${String(s.photo_keep_images || '0') === '1' ? 'selected' : ''}>保留（排障用）</option>
                  </select>
                  <div class="help">开启后原图放在 CBZ 同目录的「标题_images」。</div>
                </div>
              </div>
              <div class="help" id="photo-concurrency-hint">当前总下载并发：--</div>
            </div>
          </section>

          <section class="panel set-card" id="set-photo-pdf">
            <div class="set-card-head">
              <div class="set-idx">3</div>
              <div><h2>CBZ</h2><p>CBZ 就是一个装图片的 zip：下载到的图默认原样打包成 001.jpg、002.jpg。为控制体积，长边超过阈值的页会保比例缩到该阈值并按设定质量重编一次，小图（不足 400KB 或没超限）原样直通、不做二次编码；webp/avif 这类阅读器不认的格式另做兜底转 JPEG。缺图会跳过并提示，页数按实际可用图片校验。</p></div>
            </div>
            <div class="set-card-body">
              <div class="set-grid">
                <div class="field"><label>兜底转码</label>
                  <select data-setting="photo_cbz_transcode">
                    <option value="1" ${String(s.photo_cbz_transcode ?? '1') === '1' ? 'selected' : ''}>开启（webp/avif 转 JPEG）</option>
                    <option value="0" ${String(s.photo_cbz_transcode ?? '1') === '0' ? 'selected' : ''}>关闭（原格式照装，兼容性自负）</option>
                  </select>
                  <div class="help">极空间、群晖相册对 webp 支持不全，建议开启；JPEG/PNG 本来就不会转。</div>
                </div>
                <div class="field"><label>按需压缩</label>
                  <select data-setting="photo_cbz_shrink">
                    <option value="1" ${String(s.photo_cbz_shrink ?? '1') === '1' ? 'selected' : ''}>开启（仅压超阈值的大图）</option>
                    <option value="0" ${String(s.photo_cbz_shrink ?? '1') === '0' ? 'selected' : ''}>关闭（全部原图直通）</option>
                  </select>
                  <div class="help">已经压得很小的图不会被二次编码——那只会更大更糊。</div>
                </div>
                <div class="field"><label>压缩长边上限</label>
                  <input type="number" min="0" max="8000" step="100" data-setting="photo_cbz_max_side" value="${h(s.photo_cbz_max_side || '1800')}">
                  <div class="help">长边超过此值的页才会被缩小重编，0=不压缩。1800 足够全屏看清细节。</div>
                </div>
                <div class="field"><label>压缩质量</label>
                  <input type="number" min="1" max="100" step="1" data-setting="photo_cbz_quality" value="${h(s.photo_cbz_quality || '85')}">
                  <div class="help">仅作用于被压缩的页，85 基本看不出差别。</div>
                </div>
                <div class="field"><label>并行转码/缩放页数</label>
                  <input type="number" min="1" max="8" step="1" data-setting="photo_pdf_workers" value="${h(s.photo_pdf_workers || '4')}">
                  <div class="help">一本内同时处理几页，按需压缩与兜底转码时生效。多核 NAS 建议 4，CPU 强可到 6-8；画质不受影响。</div>
                </div>
                <div class="field"><label>列表封面宽度</label>
                  <input type="number" min="300" max="1200" step="50" data-setting="photo_cover_width" value="${h(s.photo_cover_width || '600')}">
                  <div class="help">只影响列表缩略图，不影响 CBZ。</div>
                </div>
              </div>
            </div>
          </section>

          <section class="panel set-card" id="set-runtime">
            <div class="set-card-head">
              <div class="set-idx">4</div>
              <div><h2>运行状态</h2><p>当前版本与磁盘余量。</p></div>
            </div>
            <div class="set-card-body">
              <div class="set-grid">
                <div class="field"><label>版本</label><input type="text" value="${h(health.version || '1.15.16')}" readonly></div>
                <div class="field"><label>磁盘剩余</label><input type="text" value="${free ? fmtBytes(free) : '--'}" readonly></div>
                <div class="field"><label>FFmpeg</label><input type="text" value="${health.ffmpeg ? '就绪' : '未就绪'}" readonly></div>
              </div>
            </div>
          </section>

          <div class="set-savebar" id="set-savebar" hidden>
            <span class="dot"></span>
            <div class="txt">设置已修改但还没保存</div>
            <button class="btn ghost" data-action="settings-reset">撤销</button>
            <button class="btn pri" data-action="settings-save">保存设置</button>
          </div>

          <p class="foot-note">写真只保存在本地。请遵守站点条款与当地法律法规，不要公开传播下载内容。</p>
        </div>
      </div>`;
    updatePhotoConcurrencyHint();
  }

  function updatePhotoConcurrencyHint() {
    const el = $('#photo-concurrency-hint');
    if (!el) return;
    const workers = Number(($('[data-setting="photo_workers"]') || {}).value) || 0;
    const sets = Number(($('[data-setting="photo_set_concurrency"]') || {}).value) || 0;
    const total = workers * sets;
    el.classList.toggle('warn', total > 12);
    el.textContent = total
      ? `当前总下载并发：${total}（每本 ${workers} × 同时 ${sets} 本）${total > 12 ? '，偏高；Z4Pro 建议不超过 12' : ''}`
      : '当前总下载并发：--';
  }

  async function renderSettingsView() {
    if (state.group === 'photo') { await renderPhotoSettingsView(); return; }
    if (state.group === 'comic') { await renderComicSettingsView(); return; }
    await loadHealth();
    try { state.settings = (await api(gurl('/settings'))).settings || {}; } catch (_) {}
    const s = state.settings || {};
    const health = state.health || {};
    const runtimeConc = Number(health.concurrency || health.workers || 0);
    const runtimeSite = Number(health.site_concurrency || 0);
    const runtimeEff = Number(health.effective_concurrency || 0);
    const isFilm = state.group === 'film';
    const siteCard = isFilm ? `
      <section class="panel set-card" id="set-site">
        <div class="set-card-head">
          <div class="set-idx">站</div>
          <div><h2>影视站点</h2><p>博主页列表 + 详情页解析 + 直链下载，仅电影分区生效。</p></div>
          <span class="site-pill ${s.ph_base ? 'ok' : 'warn'}">${s.ph_base ? '已配置' : '未配置'}</span>
        </div>
        <div class="set-card-body">
          <div class="set-grid">
            <div class="field span2"><label>站点根地址</label>
              <div class="field-row">
                <input type="text" data-setting="ph_base" value="${h(s.ph_base || '')}" placeholder="https://站点根地址">
                <button class="btn" data-action="site-check" data-source="ph">测试连接</button>
                <button class="btn ghost" data-action="open-creators">管理演员订阅</button>
              </div>
              <div class="help">保存后点「测试连接」确认能打开博主页与详情页。</div>
            </div>
            <div class="field span2"><label>xHamster 站点根地址</label>
              <div class="field-row">
                <input type="text" data-setting="xh_base" value="${h(s.xh_base || '')}" placeholder="https://xhamster.com">
                <button class="btn" data-action="site-check" data-source="xh">测试连接</button>
              </div>
              <div class="help">xHamster 订阅（/creators/名字、/channels/名字、/pornstars/名字、/users/名字/videos）使用此地址。</div>
            </div>
            <div class="field"><label>每位博主页数上限（0 = 全部）</label>
              <input type="number" min="0" data-setting="ph_max_pages" value="${h(s.ph_max_pages || '0')}">
            </div>
            <div class="field"><label>自动下载最短时长（分钟）</label>
              <input type="number" min="0" step="0.5" data-setting="ph_min_duration" value="${h(s.ph_min_duration || '1')}">
              <div class="help">低于该时长不自动下载，手动下载不受限制。</div>
            </div>
          </div>
          <div class="site-check" id="ph-check-result"></div>
        </div>
      </section>` : '';

    $('#view').innerHTML = `
      <div class="page-head set-head">
        <div class="ph-main">
          <h1>设置</h1>
          <p>${h(groupMeta(state.group).label)} · 下载、刮削与网络。按分区独立保存，改完记得保存。</p>
        </div>
        <div class="right">
          <span class="set-dirty hidden" id="set-dirty"><i></i>未保存</span>
          <button class="btn ghost hidden" id="set-reset" data-action="settings-reset">撤销</button>
          <button class="btn pri" data-action="settings-save">保存设置</button>
        </div>
      </div>

      <div class="set-layout">
      <nav class="set-tabs">
        <button class="on" data-action="set-jump" data-target="set-storage"><b>存储与命名</b><span>下载目录、模板、画质</span></button>
        ${isFilm ? '<button data-action="set-jump" data-target="set-site"><b>影视站点</b><span>博主站点与连接</span></button>' : ''}
        <button data-action="set-jump" data-target="set-download"><b>下载与网络</b><span>并发、限速、磁盘守卫</span></button>
        <button data-action="set-jump" data-target="set-scrape"><b>刮削与元数据</b><span>NFO、fanart、译名</span></button>
        <button data-action="set-jump" data-target="set-maint"><b>媒体维护</b><span>补图、重建、同步</span></button>
        <button data-action="set-jump" data-target="set-runtime"><b>运行状态</b><span>依赖、磁盘、日志</span></button>
      </nav>

      <div class="set-wrap">
        <section class="panel set-card" id="set-storage">
          <div class="set-card-head">
            <div class="set-idx">1</div>
            <div><h2>存储与命名</h2><p>下载落在哪里、文件夹长什么样。按分区独立，可指向不同磁盘。</p></div>
          </div>
          <div class="set-card-body">
            <div class="set-grid">
              <div class="field span2"><label>下载根目录</label>
                <div class="field-row">
                  <input type="text" data-setting="download_root" id="setting-root" value="${h(s.download_root || '')}" placeholder="留空沿用全局默认">
                  <button class="btn sm" data-action="browse-path">浏览</button>
                  <button class="btn sm" data-action="check-path">检测</button>
                </div>
                <div class="help" id="path-check">未单独设置时沿用全局默认；Docker 里用 <code>HUANGGUO_DOWNLOAD_ROOT</code> 指定挂载目录。</div>
              </div>
              <div class="field span2"><label>目录模板</label>
                <input type="text" data-setting="folder_template" value="${h(s.folder_template || '{module}/{title} ({year})')}">
                <div class="help">可用变量：{module} {title} {year} {site_id} {actor}。电影模块会自动按演员分目录。只影响新下载。</div>
              </div>
              <div class="field"><label>默认画质</label>
                <select data-setting="quality">
                  <option value="hevc" ${s.quality === 'hevc' ? 'selected' : ''}>HEVC 原画（约 17 MB/分钟，推荐）</option>
                  <option value="h264" ${s.quality === 'h264' ? 'selected' : ''}>H264 原画（约 30–60 MB/分钟）</option>
                  <option value="720p" ${s.quality === '720p' ? 'selected' : ''}>720P 压缩（转码慢）</option>
                </select>
              </div>
            </div>
          </div>
        </section>

        ${siteCard}

        <section class="panel set-card" id="set-download">
          <div class="set-card-head">
            <div class="set-idx">2</div>
            <div><h2>下载与网络</h2><p>并发越界会拖慢站点或触发风控，按机器和站点情况调。</p></div>
          </div>
          <div class="set-card-body">
            <div class="set-grid grid3">
              <div class="field"><label>下载并发</label>
                <input type="number" min="1" max="16" data-setting="concurrency" value="${h(s.concurrency || '2')}">
                <div class="help">同时下载的分集数，最多 16；保存后自动生效。</div>
                <div class="help" id="concurrency-runtime">当前进程 ${runtimeConc} 路，实际最多 ${runtimeEff} 集同时下载（同站 ${runtimeSite > 0 ? runtimeSite : '不限'}${runtimeSite > 0 && runtimeSite < runtimeConc ? '，正在限制总并发' : ''}）。</div>
              </div>
              <div class="field"><label>磁盘保留空间（GB）</label>
                <input type="number" min="0" max="200" step="1" data-setting="min_free_gb" value="${h(s.min_free_gb || '3')}">
                <div class="help">剩余空间低于该值时暂停入队，避免写满 NAS。</div>
              </div>
              <div class="field"><label>同站同时下载</label>
                <input type="number" min="0" max="16" step="1" data-setting="site_concurrency" value="${h(s.site_concurrency ?? '0')}">
                <div class="help">0 = 不额外限制；大于 0 时实际并发 = min(下载并发, 同站上限)。</div>
              </div>
              <div class="field"><label>单任务限速（Mbps）</label>
                <input type="number" min="0" max="200" step="1" data-setting="max_speed_mbps" value="${h(s.max_speed_mbps || '0')}">
                <div class="help">0 表示不限速；分片流按平均速度节流，避免占满上行。</div>
              </div>
              <div class="field"><label>详情扫描并发</label>
                <input type="number" min="1" max="12" data-setting="scan_workers" value="${h(s.scan_workers || '6')}">
                <div class="help">采集详情页的线程数。</div>
              </div>
              <div class="field"><label>定时任务增量页数</label>
                <input type="number" min="1" max="10" data-setting="incremental_pages" value="${h(s.incremental_pages || '1')}">
                <div class="help">已全量扫过的模块每次只扫最新 N 页。</div>
              </div>
              <div class="field"><label>请求间隔（秒）</label>
                <input type="number" min="0" max="5" step="0.05" data-setting="request_delay" value="${h(s.request_delay || '0.15')}">
                <div class="help">被站点限流时调大到 0.3–0.5。</div>
              </div>
              <div class="field"><label>HTTP 代理（可选）</label>
                <input type="text" data-setting="proxy" value="${h(s.proxy || '')}" placeholder="http://127.0.0.1:7890">
                <div class="help">留空直连；支持 http / socks5。</div>
              </div>
            </div>
            <details class="cfg-fold">
              <summary>站点 Cookie（可选，公开内容不用填）</summary>
              <div class="field"><label>Cookie</label>
                <textarea data-setting="cookie" rows="4" placeholder="登录后复制整段 Cookie">${h(s.cookie || '')}</textarea>
                <div class="help">用于需要登录才能看的站点；改动后点保存并测试连接。</div>
              </div>
            </details>
          </div>
        </section>

        <section class="panel set-card" id="set-scrape">
          <div class="set-card-head">
            <div class="set-idx">3</div>
            <div><h2>刮削与元数据</h2><p>生成 Emby / Jellyfin / Kodi 能识别的 NFO、图片和中文标题。</p></div>
          </div>
          <div class="set-card-body">
            <div class="set-grid">
              <div class="set-switches">
                <div class="switch-row"><div><div class="label">写入 NFO</div><div class="desc">tvshow.nfo 与分集 nfo</div></div><button class="switch ${s.write_nfo === '1' ? 'on' : ''}" data-switch="write_nfo"></button></div>
                <div class="switch-row"><div><div class="label">生成 fanart</div><div class="desc">模糊背景图（16:9）</div></div><button class="switch ${s.write_fanart === '1' ? 'on' : ''}" data-switch="write_fanart"></button></div>
                <div class="switch-row"><div><div class="label">完成后打「已下载」标签</div><div class="desc">全集完成时自动</div></div><button class="switch ${s.auto_tag_done === '1' ? 'on' : ''}" data-switch="auto_tag_done"></button></div>
                <div class="switch-row"><div><div class="label">翻译英文标题</div><div class="desc">只影响展示与 NFO</div></div><button class="switch ${s.translate_titles === '1' ? 'on' : ''}" data-switch="translate_titles"></button></div>
                <div class="switch-row"><div><div class="label">译名同步本地文件</div><div class="desc">改名目录/视频，重建 NFO 与海报</div></div><button class="switch ${s.translate_sync_local !== '0' ? 'on' : ''}" data-switch="translate_sync_local"></button></div>
              </div>
              <div>
                <div class="field"><label>翻译目标语言</label>
                  <select data-setting="translate_target">
                    <option value="zh-CN" ${s.translate_target !== 'zh-TW' ? 'selected' : ''}>简体中文（zh-CN）</option>
                    <option value="zh-TW" ${s.translate_target === 'zh-TW' ? 'selected' : ''}>繁體中文（zh-TW）</option>
                  </select>
                  <div class="help">译名写入 NFO 的 &lt;title&gt;，&lt;originaltitle&gt; 保留原文。</div>
                </div>
                <div class="cfg-actions">
                  <button class="btn sm" data-action="translate-all">翻译全部标题</button>
                  <span class="hint" id="translate-all-hint"></span>
                </div>
                <details class="cfg-fold">
                  <summary>备用翻译源（Google 不可用时）</summary>
                  <div class="field"><label>LibreTranslate 地址 / Key</label>
                    <div class="field-row">
                      <input type="text" data-setting="translate_libre_url" value="${h(s.translate_libre_url || '')}" placeholder="http://192.168.1.2:5000">
                      <input type="text" data-setting="translate_libre_key" value="${h(s.translate_libre_key || '')}" placeholder="API Key（可选）">
                    </div>
                  </div>
                  <div class="field"><label>OpenAI 兼容接口</label>
                    <div class="field-row">
                      <input type="text" data-setting="translate_llm_base" value="${h(s.translate_llm_base || '')}" placeholder="https://api.deepseek.com/v1">
                      <input type="text" data-setting="translate_llm_model" value="${h(s.translate_llm_model || '')}" placeholder="deepseek-chat">
                      <input type="password" data-setting="translate_llm_key" value="${h(s.translate_llm_key || '')}" placeholder="Key">
                    </div>
                    <div class="help">顺序：Google → LibreTranslate → OpenAI 兼容 → MyMemory。填任意一个即可绕开封锁。本地推理服务（如 vLLM / Magnitude）Key 可留空；若服务只监听 127.0.0.1，需用端口转发或反向代理暴露给 NAS。</div>
                  </div>
                  <div class="cfg-actions">
                    <button class="btn sm" data-action="translate-test">测试翻译源</button>
                    <span class="help" id="translate-test-result"></span>
                  </div>
                </details>
              </div>
            </div>
          </div>
        </section>

        <section class="panel set-card" id="set-maint">
          <div class="set-card-head">
            <div class="set-idx">4</div>
            <div><h2>媒体维护</h2><p>改过命名规则或译名后，用这些工具把已下载的文件同步一遍。耗时操作，按需执行。</p></div>
          </div>
          <div class="set-card-body">
            <div class="tool-grid">
              <div class="tool">
                <div><b>同步本地译名</b><span>只处理还没同步的集，改名 + 重建 NFO/海报</span></div>
                <button class="btn sm" data-action="local-sync">开始</button>
              </div>
              <div class="tool">
                <div><b>补全缺失图片</b><span>扫描海报/封面缺口（含未下载的短剧），重新采集</span></div>
                <button class="btn sm" data-action="image-repair">开始</button>
              </div>
              <div class="tool">
                <div><b>补全短剧集封面</b><span>逐部抓分集封面，柚子短剧走站点原图，较慢</span></div>
                <button class="btn sm" data-action="episode-covers">开始</button>
              </div>
              <div class="tool">
                <div><b>重建 NFO / 海报</b><span>全部重写并同步改名，最彻底也最慢</span></div>
                <button class="btn sm" data-action="nfo-rebuild">开始</button>
              </div>
              <div class="tool">
                <div><b>刷新 fanart / thumb</b><span>用 poster 重新生成背景图与缩略图</span></div>
                <button class="btn sm" data-action="art-refresh">开始</button>
              </div>
              <div class="tool">
                <div><b>补全已下载集封面</b><span>逐集抽取并写入封面图</span></div>
                <button class="btn sm" data-action="all-covers">开始</button>
              </div>
            </div>
            <div class="tool-status">
              <div class="hint" id="local-sync-status"></div>
              <div class="hint" id="image-repair-status"></div>
              <div class="hint" id="episode-covers-status"></div>
              <div class="hint" id="nfo-rebuild-status"></div>
              <div class="hint" id="art-refresh-status"></div>
            </div>
          </div>
        </section>

        <section class="panel set-card" id="set-runtime">
          <div class="set-card-head">
            <div class="set-idx">5</div>
            <div><h2>运行状态</h2><p>依赖是否就绪、磁盘够不够，以及站点连通性。</p></div>
            <span class="health-badge ${health.ffmpeg ? 'ok' : 'warn'}">${health.ffmpeg ? '依赖正常' : '缺少 ffmpeg'}</span>
          </div>
          <div class="set-card-body">
            <div class="health-grid">
              <div class="health-cell"><span>ffmpeg</span><b class="${health.ffmpeg ? 'ok' : 'warn'}">${health.ffmpeg ? '已就绪' : '未找到'}</b></div>
              <div class="health-cell"><span>下载线程</span><b>${health.workers || 0} 路</b></div>
              <div class="health-cell"><span>磁盘剩余</span><b>${fmtBytes(health.disk_free || 0)}</b></div>
              <div class="health-cell"><span>媒体库占用</span><b>${fmtBytes((state.stats && state.stats.storage_bytes) || 0)}</b></div>
              <div class="health-cell"><span>服务版本</span><b>${h(health.version || '')}</b></div>
              <div class="health-cell"><span>字幕翻译</span><b><a class="link" href="#/subtitles">打开字幕翻译 →</a></b></div>
            </div>
            <div class="runtime-actions">
              <button class="btn sm" data-action="view-logs">查看运行日志</button>
              ${isFilm
                ? '<span class="hint">站点连接测试在「影视站点」卡片</span>'
                : `<button class="btn sm" data-action="site-check" data-source="huangguo">测试黄果</button>
                   <button class="btn sm" data-action="site-check" data-source="yeguo">测试野果</button>`}
            </div>
            <div class="hint" id="site-check-result"></div>
          </div>
        </section>

        <div class="set-savebar" id="set-savebar" hidden>
          <span class="dot"></span>
          <div class="txt">设置已修改但还没保存</div>
          <button class="btn ghost" data-action="settings-reset">撤销</button>
          <button class="btn pri" data-action="settings-save">保存设置</button>
        </div>

        <p class="foot-note">本地采集器，仅用于个人媒体库整理。请遵守站点条款与当地法律法规，不要公开传播下载内容。</p>
      </div>
      </div>`;
  }

  // 设置页改动提示：输入/下拉/开关任一改动都亮起「未保存」，保存或撤销后熄灭
  function markSettingsDirty(on) {
    const flag = $('#set-dirty');
    const bar = $('#set-savebar');
    const reset = $('#set-reset');
    if (flag) flag.classList.toggle('hidden', !on);
    if (bar) bar.hidden = !on;
    if (reset) reset.classList.toggle('hidden', !on);
  }
  function updatePhotoPathHelp() {
    const root = $('[data-setting="download_root"]');
    const sub = $('[data-setting="photo_subdir"]');
    const help = $('#path-check');
    if (!root || !sub || !help) return;
    const base = (root.value.trim() || '全局下载目录').replace(/[\\/]+$/, '');
    const child = sub.value.trim().replace(/^[\\/]+|[\\/]+$/g, '');
    help.textContent = `保存后只影响写真，不再跟随短剧/欧美影视的下载根目录。实际写入：${base}${child ? '/' + child : ''}/分类/标题.cbz`;
  }
  document.addEventListener('input', (event) => {
    if (event.target.matches('[data-setting]') && $('#set-savebar')) markSettingsDirty(true);
    if (event.target.matches('[data-setting="download_root"], [data-setting="photo_subdir"]')) updatePhotoPathHelp();
    if (event.target.matches('[data-setting="photo_workers"], [data-setting="photo_set_concurrency"]')) updatePhotoConcurrencyHint();
  });
  document.addEventListener('change', (event) => {
    if (event.target.matches('[data-setting]') && $('#set-savebar')) markSettingsDirty(true);
    if (event.target.matches('[data-setting="photo_workers"], [data-setting="photo_set_concurrency"]')) updatePhotoConcurrencyHint();
    if (event.target.matches('[data-photo-exclude]')) {
      if ($('#set-savebar')) markSettingsDirty(true);
      const count = $('#photo-exclude-count');
      if (count) count.textContent = String($$('[data-photo-exclude]:checked').length);
    }
    if (event.target.matches('[data-photo-hide]')) {
      if ($('#set-savebar')) markSettingsDirty(true);
      const count = $('#photo-hide-count');
      if (count) count.textContent = String($$('[data-photo-hide]:checked').length);
    }
    if (event.target.id === 'saved-view-select') {
      const index = Number(event.target.value);
      const row = readSavedViews()[index];
      if (!row || !row.filter) return;
      const f = row.filter;
      state.module = f.module || 'all';
      state.status = f.status || 'all';
      state.tag = f.tag || '';
      state.siteTag = f.siteTag || '';
      state.scoreMin = Number(f.scoreMin) || 0;
      state.year = Number(f.year) || 0;
      state.sort = f.sort || 'updated';
      state.q = f.q || '';
      if ($('#search-input')) $('#search-input').value = state.q;
      const mod = MODULES.find((m) => m.key === state.module);
      if (mod) setGroup(mod.group);
      applyFilters();
    }
  });

  // 字幕队列：状态卡 + 筛选/搜索/分页 + 日志，停留期间每 2 秒刷新
  const subUI = { state: 'all', q: '', page: 1, size: 30, total: 0, logSig: '', rowsSig: '', wired: false };
  const SUB_STATE_LABEL = {
    queued: '排队', running: '翻译中', done: '完成', failed: '失败',
    canceled: '已取消', skipped: '跳过',
  };

  function subtitlePayload() {
    const payload = {};
    $$('[data-sub]').forEach((el) => {
      if (el.dataset.sub === 'auto') return;
      payload['sub_' + el.dataset.sub] = el.value;
    });
    const auto = $('[data-sub="auto"]');
    if (auto) payload.sub_auto = auto.classList.contains('on') ? '1' : '0';
    return payload;
  }

  function subAgo(value) {
    if (!value) return '';
    const text = String(value).replace('T', ' ');
    const ms = Date.parse(text.replace(' ', 'T'));
    if (!ms || Number.isNaN(ms)) return shortTime(value);
    const diff = Math.max(0, (Date.now() - ms) / 1000);
    if (diff < 60) return '刚刚';
    if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
    if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
    return shortTime(value).slice(0, 10);
  }

  function subEta(seconds) {
    const eta = Number(seconds) || 0;
    if (!eta) return '';
    return eta >= 3600 ? `约 ${(eta / 3600).toFixed(1)} 小时` : `约 ${Math.max(1, Math.ceil(eta / 60))} 分钟`;
  }

  function subStatTile(key, label, value, note, tone) {
    return `<div class="stat-tile ${tone || ''}" data-stat="${key}">
      <div class="k">${label}</div>
      <div class="v">${value}</div>
      <div class="s">${note || '&nbsp;'}</div>
    </div>`;
  }

  function subStatsHTML(st, res) {
    const c = st.counts || {};
    const eta = subEta(st.eta_seconds);
    const stopped = (!st.enabled || !st.queue_running)
      ? `<div class="sub-paused"><b>队列已停止</b><span>点右上「启动队列」开始处理；停止状态重启后仍保持</span></div>` : '';
    const paused = (!stopped && st.paused)
      ? `<div class="sub-paused"><b>队列已暂停</b><span>${h(st.paused_reason || '手动暂停')}，点右上「继续队列」恢复</span></div>` : '';
    return stopped + paused + [
      subStatTile('running', '进行中', c.running || 0,
        st.workers ? `${st.workers} 路并行` : '空闲', 'blue'),
      subStatTile('queued', '排队', c.queued || 0, eta ? `预计 ${eta}` : '等待调度', ''),
      subStatTile('failed', '失败', c.failed || 0, c.failed ? '可一键重试' : '没有失败', c.failed ? 'bad' : ''),
      subStatTile('done', '完成', c.done || 0,
        st.avg_seconds ? `单集均 ${Math.round(st.avg_seconds)}s` : '', 'good'),
      subStatTile('pending', '未生成', res.pending || 0, '已下载但没字幕', ''),
    ].join('');
  }

  function subFiltersHTML(counts) {
    const items = [
      ['all', '全部', counts.total || 0],
      ['running', '进行中', counts.running || 0],
      ['queued', '排队', counts.queued || 0],
      ['failed', '失败', counts.failed || 0],
      ['done', '完成', counts.done || 0],
      ['canceled', '已取消', counts.canceled || 0],
      ['skipped', '跳过', counts.skipped || 0],
    ];
    return items.map(([key, label, n]) => `
      <button class="sub-filter ${subUI.state === key ? 'on' : ''}" data-sub-filter="${key}">
        ${label}<i>${n}</i>
      </button>`).join('');
  }

  function subtitleJobRow(job) {
    const label = SUB_STATE_LABEL[job.state] || job.state;
    const total = Number(job.total_cues || 0);
    const done = Number(job.done_cues || 0);
    const title = job.drama_title || `#${job.drama_id}`;
    const msg = String(job.error || job.message || job.stage || '');
    const actions = [];
    if (['queued', 'running'].includes(job.state)) {
      actions.push(`<button class="btn sm ghost" data-action="subtitle-cancel" data-id="${job.id}">取消</button>`);
    }
    if (['failed', 'canceled', 'skipped'].includes(job.state)) {
      actions.push(`<button class="btn sm" data-action="subtitle-retry-one" data-id="${job.id}">重试</button>`);
    }
    // P0-6：ASR 阶段还没有总句数，画 indeterminate + 「已识别 N 句」，
    // 不再拿 done/total=0 算出一个假的 0% 或直接写 3%。
    let bar = job.progress;
    if (!bar) {
      const running = job.state === 'running' || job.state === 'queued';
      bar = {
        state: job.state, done, total: total || null, unit: '句', failed: 0,
        percent: total ? Math.min(running ? 99 : 100, Math.round((done / total) * 100)) : (job.state === 'done' ? 100 : null),
        indeterminate: running && !total,
        tone: job.state === 'done' ? 'ok' : job.state === 'failed' ? 'bad' : '',
        sub_total: null,
      };
    }
    const showBar = job.state === 'running' || job.state === 'queued' || total > 0;
    const asr = String(job.stage || '') === 'asr';
    const barHTML = showBar
      ? progressHTML(bar, { unit: '句', label: asr ? `已识别 ${done} 句` : '' })
      : '';
    const progress = showBar
      ? `${barHTML}${job.state === 'queued' ? '<span class="c-pct">等待调度</span>' : ''}`
      : '';
    return `<div class="sub-row ${job.state}">
      <div class="c-state">
        <span class="st ${job.state}">${h(label)}</span>
        ${Number(job.attempts) > 1 ? `<span class="try">第 ${job.attempts} 次</span>` : ''}
      </div>
      <div class="c-main">
        <div class="c-title"><span class="t">${h(title)}</span><span class="c-ep">第 ${job.ep} 集</span></div>
        <div class="c-sub">
          <div class="c-msg" title="${h(msg)}">${h(msg) || '—'}</div>
          ${progress}
        </div>
      </div>
      <div class="c-act">
        <span class="c-time" title="${h(job.updated_at || '')}">${h(subAgo(job.updated_at))}</span>
        ${actions.join('')}
      </div>
    </div>`;
  }

  function subPagerHTML() {
    const total = Number(subUI.total || 0);
    const size = Number(subUI.size || 30);
    const pages = Math.max(1, Math.ceil(total / size));
    const page = Math.min(Math.max(1, subUI.page), pages);
    const start = total ? (page - 1) * size + 1 : 0;
    const end = Math.min(total, page * size);
    return `<span class="pager-text">${total ? `${start}–${end} / 共 ${total} 条` : '0 条'}</span>
      <button class="btn sm ghost" data-action="subtitle-page" data-page="${page - 1}" ${page <= 1 ? 'disabled' : ''}>上一页</button>
      <span class="pager-page">${page} / ${pages}</span>
      <button class="btn sm ghost" data-action="subtitle-page" data-page="${page + 1}" ${page >= pages ? 'disabled' : ''}>下一页</button>`;
  }

  function subLogLine(line) {
    const text = String(line || '');
    let cls = '';
    if (/\b(ERROR|CRITICAL|Traceback)\b/i.test(text) || /失败|错误/.test(text)) cls = 'err';
    else if (/\b(WARNING|WARN)\b/i.test(text) || /跳过|重试|限流/.test(text)) cls = 'warn';
    return `<span class="log-line ${cls}">${h(text) || ' '}</span>`;
  }

  async function loadSubtitleLog(force = false) {
    const pre = $('#subtitle-log');
    if (!pre) return;
    try {
      const res = await api('/subtitles/logs?lines=200');
      const lines = res.lines || [];
      const sig = `${lines.length}|${lines[0] || ''}|${lines[lines.length - 1] || ''}`;
      if (!force && sig === subUI.logSig) return;
      subUI.logSig = sig;
      pre.innerHTML = lines.length ? lines.map(subLogLine).join('') : '<span class="log-line dim">（暂无字幕日志）</span>';
      const follow = $('#sub-log-follow');
      if (follow && follow.checked) pre.scrollTop = pre.scrollHeight;
    } catch (_) {}
  }

  function wireSubtitleUI() {
    const search = $('#sub-search');
    if (search && !search.dataset.wired) {
      search.dataset.wired = '1';
      search.addEventListener('input', debounce(() => {
        subUI.q = search.value.trim();
        subUI.page = 1;
        loadSubtitleBoard();
      }, 300));
    }
    const size = $('#sub-page-size');
    if (size && !size.dataset.wired) {
      size.dataset.wired = '1';
      size.value = String(subUI.size);
      size.addEventListener('change', () => {
        subUI.size = Number(size.value) || 30;
        subUI.page = 1;
        loadSubtitleBoard();
      });
    }
    const live = $('#sub-live');
    if (live && !live.dataset.wired) {
      live.dataset.wired = '1';
      live.addEventListener('change', () => { if (live.checked) loadSubtitleBoard(); });
    }
  }

  // 字幕页的实时刷新：调度器负责去重、在途不重发、后台 15 秒；这里只管「是否开着」。
  function ensureSubtitleTimer() {
    pollSubscribe('subtitles', 3000, async () => {
      const live = $('#sub-live');
      if (!$('#subtitle-board') || !live || !live.checked) return;
      await Promise.all([loadSubtitleBoard(true), loadSubtitleLog(false)]);
    }, { when: () => !!$('#subtitle-board') && !document.hidden });
  }

  async function loadSubtitleBoard(silent = false) {
    const board = $('#subtitle-board');
    if (!board) {
      pollStop('subtitles');
      return;
    }
    wireSubtitleUI();
    const params = new URLSearchParams({
      state: subUI.state === 'all' ? '' : subUI.state,
      q: subUI.q,
      limit: String(subUI.size),
      offset: String((subUI.page - 1) * subUI.size),
    });
    try {
      const res = await api(gurl('/subtitles?' + params.toString()));
      const st = res.subtitles || {};
      const counts = st.counts || {};
      subUI.total = Number(res.total || 0);
      const stats = $('#subtitle-summary');
      if (stats) stats.innerHTML = subStatsHTML(st, res);
      const filters = $('#sub-filters');
      if (filters) {
        filters.innerHTML = subFiltersHTML(counts);
        filters.querySelectorAll('[data-sub-filter]').forEach((btn) => {
          btn.addEventListener('click', () => {
            subUI.state = btn.dataset.subFilter;
            subUI.page = 1;
            loadSubtitleBoard();
          });
        });
      }
      const meta = $('#sub-queue-meta');
      if (meta) {
        const live = $('#sub-live');
        const auto = !live || live.checked ? ' · 每 2 秒刷新' : ' · 自动刷新已关';
        meta.textContent = `共 ${subUI.total} 条${auto}`;
      }
      const pauseBtn = $('#sub-pause-btn');
      const stopBtn = $('#sub-stop-btn');
      const stopped = (!st.enabled || !st.queue_running);
      if (pauseBtn) {
        // 队列已停止时“暂停/继续”没意义，隐藏；运行中才按 paused 切换。
        pauseBtn.style.display = stopped ? 'none' : '';
        if (st.paused) {
          pauseBtn.textContent = '继续队列';
          pauseBtn.dataset.action = 'subtitle-resume';
          pauseBtn.classList.add('sub-on');
        } else {
          pauseBtn.textContent = '暂停队列';
          pauseBtn.dataset.action = 'subtitle-pause';
          pauseBtn.classList.remove('sub-on');
        }
      }
      if (stopBtn) {
        if (stopped) {
          stopBtn.textContent = '启动队列';
          stopBtn.dataset.action = 'subtitle-start';
          stopBtn.classList.add('sub-on');
        } else {
          stopBtn.textContent = '停止队列';
          stopBtn.dataset.action = 'subtitle-stop';
          stopBtn.classList.remove('sub-on');
        }
      }
      const jobs = res.jobs || [];
      if (!jobs.length && subUI.page > 1 && subUI.total > 0) {
        subUI.page = 1;
        await loadSubtitleBoard(silent);
        return;
      }
      const rowsSig = jobs.map((j) => `${j.id}:${j.state}:${j.done_cues}:${j.updated_at}`).join('|');
      if (rowsSig !== subUI.rowsSig) {
        subUI.rowsSig = rowsSig;
        board.innerHTML = jobs.length
          ? jobs.map(subtitleJobRow).join('')
          : `<div class="empty-line">${subUI.q || subUI.state !== 'all'
              ? '没有符合条件的任务，换个筛选或清空搜索试试。'
              : '还没有字幕任务。点右上「生成缺失字幕」，或在影片详情页单独生成。'}</div>`;
      }
      const pager = $('#sub-pager');
      if (pager) pager.innerHTML = subPagerHTML();
      await loadSubtitleLog(false);
      ensureSubtitleTimer();
    } catch (err) {
      if (!silent) board.innerHTML = `<div class="empty-line err">读取失败：${h(err.message)}</div>`;
    }
  }

  // ------------------------------------------------------------------ modals
  const modalStack = [];

  function openModal(inner, opts = {}) {
    const mask = document.createElement('div');
    mask.className = 'mask';
    mask.innerHTML = `<div class="modal ${opts.wide ? 'wide' : ''} ${opts.className || ''}">${inner}</div>`;
    document.getElementById('modal-root').appendChild(mask);
    document.body.classList.add('modal-open');
    const close = () => {
      if (opts.onClose) { try { opts.onClose(); } catch (_) {} }
      mask.remove();
      const index = modalStack.indexOf(close);
      if (index >= 0) modalStack.splice(index, 1);
      if (!modalStack.length) document.body.classList.remove('modal-open');
    };
    modalStack.push(close);
    mask.addEventListener('click', (event) => { if (event.target === mask) close(); });
    $$('[data-close]', mask).forEach((btn) => btn.addEventListener('click', close));
    return { mask, close, q: (sel) => mask.querySelector(sel) };
  }

  function modalHead(title) {
    return `<div class="mhead"><h2>${h(title)}</h2></div><button class="close" data-close>×</button>`;
  }

  function openFolderPicker() {
    const input = $('#setting-root');
    const modal = openModal(`
      ${modalHead('选择下载目录')}
      <div class="mbody">
        <div class="picker-tools">
          <button class="btn sm" id="picker-up">↑ 上一级</button>
          <span class="picker-current" id="picker-current"></span>
        </div>
        <div class="picker-drives" id="picker-drives"></div>
        <div class="picker-list" id="picker-list"></div>
        <div class="picker-new">
          <input id="picker-new-name" type="text" placeholder="在当前目录新建文件夹">
          <button class="btn sm" id="picker-new-btn">新建</button>
        </div>
        <div class="sc-sub" id="picker-info"></div>
      </div>
      <div class="mfoot"><button class="btn ghost" data-close>取消</button><button class="btn pri" id="picker-select">选择此目录</button></div>
    `, { wide: true });

    let current = '';
    let parent = '';
    let data = null;

    function render() {
      if (!data) return;
      current = data.current;
      parent = data.parent;
      modal.q('#picker-current').textContent = current;
      modal.q('#picker-up').disabled = !parent;
      modal.q('#picker-drives').innerHTML = (data.drives || []).map((drive) =>
        `<button class="picker-drive" data-path="${h(drive)}">${h(drive)}</button>`).join('');
      modal.q('#picker-list').innerHTML = (data.dirs || []).map((dir) => `
        <button class="picker-item" data-path="${h(dir.path)}">
          <span class="picker-ico">▸</span><span class="picker-name">${h(dir.name)}</span>
          ${dir.writable ? '' : '<span class="tag">只读</span>'}
        </button>`).join('') || '<div class="tag-empty">没有子文件夹</div>';
      modal.q('#picker-info').textContent = data.writable ? '当前目录可写' : '当前目录不可写，请选择其他目录';
      modal.q('#picker-select').disabled = !data.writable;
    }

    async function load(path) {
      try {
        data = await api(gurl('/fs/list?path=' + encodeURIComponent(path || '')));
        render();
      } catch (err) { toast(err.message, 'err'); }
    }

    modal.q('#picker-list').addEventListener('click', (event) => {
      const item = event.target.closest('[data-path]');
      if (item) load(item.dataset.path);
    });
    modal.q('#picker-drives').addEventListener('click', (event) => {
      const item = event.target.closest('[data-path]');
      if (item) load(item.dataset.path);
    });
    modal.q('#picker-up').addEventListener('click', () => { if (parent) load(parent); });
    modal.q('#picker-new-btn').addEventListener('click', async () => {
      const name = modal.q('#picker-new-name').value.trim();
      if (!name) { toast('请输入文件夹名', 'err'); return; }
      try {
        const res = await api('/fs/mkdir', { method: 'POST', body: { parent: current, name, group: state.group } });
        modal.q('#picker-new-name').value = '';
        toast('文件夹已创建', 'ok');
        load(res.path);
      } catch (err) { toast(err.message, 'err'); }
    });
    modal.q('#picker-select').addEventListener('click', async () => {
      if (!data) return;
      if (input) input.value = data.current;
      try {
        const res = await api('/settings/check-path', { method: 'POST', body: { path: data.current, group: state.group } });
        const message = $('#path-check');
        if (message) message.innerHTML = `目录可用：<code>${h(res.path)}</code> · 剩余 ${fmtBytes(res.free || 0)}`;
      } catch (err) { toast(err.message, 'err'); }
      modal.close();
      toast('已选择下载目录，记得点「保存设置」', 'ok');
    });
    load(input ? input.value : '');
  }

  async function openScanModal() {
    const group = groupMeta(state.group);
    const mods = modulesOfGroup(state.group);
    if (!mods.length) {
      toast(`「${group.label}」还没有接入站点，先注册一个模块`, 'err');
      return;
    }
    const isFilm = state.group === 'film';
    const byModule = (state.stats && state.stats.by_module) || {};
    let creators = (state.creators || []).filter((c) => c.enabled);
    if (isFilm && !(state.creators || []).length) {
      try {
        const res = await api(gurl('/creator-subs'));
        state.creators = res.items || [];
        creators = state.creators.filter((c) => c.enabled);
      } catch (_) {}
    }
    const moduleCards = mods.map((m) => `
      <label class="check-card"><input type="checkbox" value="${h(m.key)}" class="scan-module" checked>
        <span class="ic">${h(m.icon || '▶')}</span><span class="name">${h(m.label)}</span>
        <span class="desc">${byModule[m.key] || 0} 部</span></label>`).join('');
    const head = isFilm
      ? `<div class="scan-head">
          <div class="glyph">▷</div>
          <div class="tt"><b>${h(group.label)}</b><span>${creators.length ? `将采集 ${creators.length} 位启用的博主` : '还没有启用的博主'}</span></div>
          <span class="scan-pill ${creators.length ? '' : 'warn'}">${creators.length ? '按演员订阅采集' : '先添加博主'}</span>
        </div>`
      : `<div class="scan-head">
          <div class="glyph">▶</div>
          <div class="tt"><b>${h(group.label)}</b><span>将采集 ${mods.length} 个模块的站点列表</span></div>
          <span class="scan-pill">按模块列表采集</span>
        </div>`;
    const note = isFilm
      ? `${creators.length
          ? '每个启用的博主会遍历其全部翻页（受页数上限约束），新影片自动入库；订阅开了自动下载的直接加入队列，影片单独刮削为 Emby 电影。'
          : '欧美影视按「演员订阅」采集：先到「演员订阅」添加博主（粘贴博主页地址），再回来开始采集。'}`
      : '黄果每个模块扫「最近更新 / 当前热播 / 精选推荐」，野果扫探索列表（约 75 页 / 1500 部）。同名剧只保留集数最多的版本。首次全量约 5–12 分钟。';
    const modal = openModal(`
      ${modalHead('采集站点内容')}
      <div class="mbody">
        ${head}
        <div class="scan-options">${moduleCards}</div>
        <div class="field"><label>采集页数（留空 = 全部）</label><input type="number" id="scan-pages" min="1" placeholder="例如 3，只采前 3 页"></div>
        <label class="checkbox-line" style="margin-bottom:7px"><input type="checkbox" id="scan-details" checked> 同步每部剧的详情与分集（下载必需）</label>
        <label class="checkbox-line" style="margin-bottom:12px"><input type="checkbox" id="scan-refresh"> 强制刷新已有详情</label>
        <div class="scan-note">${note}</div>
      </div>
      <div class="mfoot">${isFilm && !creators.length ? '<button class="btn pri" data-action="creator-add">去添加博主</button><button class="btn ghost" data-close>取消</button>' : '<button class="btn ghost" data-close>取消</button><button class="btn pri" id="scan-start">开始采集</button>'}</div>
    `);
    const startBtn = modal.q('#scan-start');
    if (!startBtn) return;
    startBtn.addEventListener('click', async () => {
      const modules = $$('.scan-module', modal.mask).filter((el) => el.checked).map((el) => el.value);
      if (!modules.length) { toast('至少选择一个模块', 'err'); return; }
      const pages = modal.q('#scan-pages').value.trim();
      startBtn.disabled = true;
      try {
        const res = await api('/scan', { method: 'POST', body: {
          modules, group: state.group, pages: pages ? Number(pages) : null,
          details: modal.q('#scan-details').checked,
          refresh: modal.q('#scan-refresh').checked,
        } });
        modal.close();
        toast(res.message || '已开始采集', 'ok');
        state.lastScanState = 'running';
        refreshActivity();
      } catch (err) {
        startBtn.disabled = false;
        toast(err.message, 'err');
      }
    });
  }

  function openFilterModal() {
    const draft = {
      module: state.module, status: state.status, tag: state.tag,
      siteTag: state.siteTag, scoreMin: state.scoreMin, year: state.year,
    };
    const status = (state.stats && state.stats.status) || {};
    const byModule = (state.stats && state.stats.by_module) || {};
    const years = (state.stats && state.stats.years) || [];
    const scores = [[0, '不限'], [8, '8.0+'], [8.5, '8.5+'], [9, '9.0+']];
    const siteTags = (state.stats && state.stats.site_tags) || [];
    const tagCloud = (state.tags || []).slice().sort((a, b) => (b.count || 0) - (a.count || 0));
    const modal = openModal(`
      <div class="fmodal">
        <div class="fhead"><h3>筛选</h3></div>
        <div class="fbody">
          <div class="fgroup"><div class="gh">模块</div><div class="fchips">
            <button class="gb ${draft.module === 'all' ? 'on' : ''}" data-fk="module" data-fv="all">全部 <i>${state.stats.total || 0}</i></button>
            ${modulesOfGroup(state.group).map((m) => `<button class="gb ${draft.module === m.key ? 'on' : ''}" data-fk="module" data-fv="${h(m.key)}">${h(m.label)} <i>${byModule[m.key] || 0}</i></button>`).join('')}
          </div></div>
          <div class="fgroup"><div class="gh">状态</div><div class="fchips">
            ${STATUSES.map((s) => `<button class="gb ${draft.status === s.key ? 'on' : ''}" data-fk="status" data-fv="${s.key}">${s.label} <i>${status[s.key] || 0}</i></button>`).join('')}
          </div></div>
          <div class="fgroup"><div class="gh">评分</div><div class="fchips">
            ${scores.map(([v, label]) => `<button class="gb ${Number(draft.scoreMin) === v ? 'on' : ''}" data-fk="scoreMin" data-fv="${v}">${label}</button>`).join('')}
          </div></div>
          ${years.length ? `<div class="fgroup"><div class="gh">年份</div><div class="fchips">
            <button class="gb ${!draft.year ? 'on' : ''}" data-fk="year" data-fv="0">全部</button>
            ${years.map((y) => `<button class="gb ${Number(draft.year) === y.year ? 'on' : ''}" data-fk="year" data-fv="${y.year}">${y.year} <i>${y.count}</i></button>`).join('')}
          </div></div>` : ''}
          ${siteTags.length ? `<div class="fgroup"><div class="gh">题材</div><div class="fchips">
            <button class="gb ${!draft.siteTag ? 'on' : ''}" data-fk="siteTag" data-fv="">全部</button>
            ${siteTags.map((t) => `<button class="gb ${draft.siteTag === t.name ? 'on' : ''}" data-fk="siteTag" data-fv="${h(t.name)}">${h(t.name)} <i>${t.count}</i></button>`).join('')}
          </div></div>` : ''}
          <div class="fgroup"><div class="gh">自建标签</div><div class="fchips">
            <button class="gb ${!draft.tag ? 'on' : ''}" data-fk="tag" data-fv="">全部</button>
            ${tagCloud.length ? tagCloud.map((t) => `<button class="gb ${draft.tag === t.name ? 'on' : ''}" data-fk="tag" data-fv="${h(t.name)}">${h(t.name)} <i>${t.count}</i></button>`).join('') : '<span style="color:var(--dim);font-size:11px;padding:5px 2px">还没有自建标签，可在「标签管理」创建</span>'}
          </div></div>
        </div>
        <div class="ffoot">
          <span class="n">已选 <b id="f-count">0</b> 个条件</span>
          <button class="btn sm ghost" id="f-clear">清除筛选</button>
          <button class="btn sm pri" id="f-apply">显示结果</button>
        </div>
      </div>
      <button class="close" data-close>×</button>
    `, { wide: true });

    const draftCount = () => [draft.module !== 'all', draft.status !== 'all', !!draft.tag, !!draft.siteTag, !!draft.scoreMin, !!draft.year].filter(Boolean).length;
    const refreshDraftCount = () => {
      const el = modal.q('#f-count');
      if (el) el.textContent = draftCount();
    };
    refreshDraftCount();

    $$('.gb', modal.mask).forEach((btn) => {
      btn.addEventListener('click', () => {
        const key = btn.dataset.fk;
        const value = btn.dataset.fv;
        const group = btn.parentElement;
        $$('.gb', group).forEach((b) => b.classList.remove('on'));
        btn.classList.add('on');
        draft[key] = ['scoreMin', 'year'].includes(key) ? Number(value) : value;
        refreshDraftCount();
      });
    });
    modal.q('#f-clear').addEventListener('click', () => {
      state.module = 'all'; state.status = 'all'; state.tag = ''; state.siteTag = '';
      state.scoreMin = 0; state.year = 0; state.q = '';
      $('#search-input').value = '';
      $('#search-wrap').classList.remove('has');
      modal.close();
      if (state.route.name === 'module') navigate('/library'); else applyFilters();
    });
    modal.q('#f-apply').addEventListener('click', () => {
      state.module = draft.module;
      state.status = draft.status;
      state.tag = draft.tag;
      state.siteTag = draft.siteTag;
      state.scoreMin = draft.scoreMin;
      state.year = draft.year;
      modal.close();
      if (state.module !== 'all') {
        if (state.route.name === 'module' && state.route.module === state.module) applyFilters();
        else navigate(`/module/${state.module}`);
      } else if (state.route.name === 'module') {
        navigate('/library');
      } else {
        applyFilters();
      }
    });
  }

  async function openBatchSubscribeDialog(ids, mode = 'subscribe') {
    ids = ids.map(Number).filter(Boolean);
    if (!ids.length) return;
    if (mode === 'unsubscribe') {
      if (!confirm(`取消这 ${ids.length} 部剧的订阅？已下载文件不会删除。`)) return;
      try {
        const res = await api('/dramas/batch', { method: 'POST', body: { ids, action: 'unsubscribe', group: state.group } });
        toast(res.message || '已取消订阅', 'ok');
        state.selected.clear();
        loadStats();
        render();
      } catch (err) { toast(err.message, 'err'); }
      return;
    }
    const modal = openModal(`
      ${modalHead(`批量订阅 ${ids.length} 部剧`)}
      <div class="mbody">
        <div class="field"><label>订阅画质</label>
          <div class="quality-list">
            ${['hevc', 'h264', '720p'].map((key) => `<label class="quality-opt">
              <input type="radio" name="sub-quality" value="${key}" ${state.quality === key ? 'checked' : ''}>
              <span class="q">${QUALITY_LABEL[key]}</span>
            </label>`).join('')}
          </div>
        </div>
        <div style="display:flex;flex-direction:column;gap:7px">
          <label class="checkbox-line"><input type="checkbox" id="sub-auto" checked> 扫库发现新集时自动下载</label>
          <label class="checkbox-line"><input type="checkbox" id="sub-now"> 订阅后立即补下已有分集（会同步详情并加入下载队列）</label>
        </div>
        <div class="scan-note" style="margin-top:12px">只影响新订阅；之前已订阅的剧会更新为本次画质/自动下载设置。</div>
      </div>
      <div class="mfoot"><button class="btn ghost" data-close>取消</button><button class="btn pri" id="sub-confirm">确认订阅</button></div>
    `, { wide: true });
    modal.q('#sub-confirm').addEventListener('click', async () => {
      const quality = modal.q('input[name="sub-quality"]:checked').value;
      state.quality = quality;
      localStorage.setItem('hg_quality', quality);
      modal.q('#sub-confirm').disabled = true;
      try {
        const res = await api('/dramas/batch', {
          method: 'POST',
          body: {
            ids, action: 'subscribe', quality, group: state.group,
            auto_download: modal.q('#sub-auto').checked,
            download_now: modal.q('#sub-now').checked,
          },
        });
        modal.close();
        toast(res.message || '已订阅', 'ok');
        state.selected.clear();
        loadStats();
        refreshActivity();
        render();
      } catch (err) {
        modal.q('#sub-confirm').disabled = false;
        toast(err.message, 'err');
      }
    });
  }

  async function openDownloadDialog(ids, scope = 'all', eps = [], force = false) {
    ids = ids.map(Number).filter(Boolean);
    if (!ids.length) return;
    let detail = null;
    let count = 0;
    let duration = 0;
    let title = '';
    if (ids.length === 1) {
      try {
        detail = (await api(`/dramas/${ids[0]}`)).drama;
        if (!(detail.episodes || []).length || (detail.episodes || []).length < (detail.total_ep || 0)) {
          detail = (await api(`/dramas/${ids[0]}/scan`, { method: 'POST' })).drama;
        }
        let list = detail.episodes || [];
        if (!force) list = list.filter((e) => e.state !== 'done');
        if (scope === 'eps') list = list.filter((e) => eps.includes(e.ep));
        count = list.length;
        duration = list.reduce((sum, e) => sum + (Number(e.duration) || 0), 0) || count * 480;
        title = detail.title;
        if (!count) { toast(force ? '没有可重下的分集' : '没有需要下载的分集', 'err'); return; }
      } catch (err) { toast(err.message, 'err'); return; }
    } else {
      for (const id of ids) {
        const item = state.items.find((i) => i.id === id);
        if (item) {
          const total = item.total_ep || 0;
          const done = item.done_ep || 0;
          count += force ? Math.max(1, total) : (total > 0 ? Math.max(0, total - done) : 1);
        } else {
          count += 6;
        }
      }
      if (!count) { toast('所选剧集都已下载完成', 'err'); return; }
      duration = count * 480;
      title = `${ids.length} 部剧集`;
    }
    const estimate = {};
    Object.entries(QUALITY_MBPS).forEach(([key, mbps]) => { estimate[key] = duration * mbps * 1e6 / 8; });
    const free = (state.health && state.health.disk_free) || 0;
    const modal = openModal(`
      ${modalHead('确认下载')}
      <div class="mbody">
        <div class="dl-summary">
          ${detail ? `<img src="${h(detail.cover || '')}" alt="${h(title)}" loading="lazy" onerror="this.style.visibility='hidden'">` : ''}
          <div><div class="t">${h(title)}</div><div class="s">共 ${count} 集 · 预计时长 ${Math.round(duration / 60)} 分钟</div></div>
        </div>
        <div class="quality-list">
          ${['hevc', 'h264', '720p'].map((key) => `<label class="quality-opt">
            <input type="radio" name="dl-quality" value="${key}" ${state.quality === key ? 'checked' : ''}>
            <span class="q">${QUALITY_LABEL[key]}</span>
            <span class="size">约 ${fmtBytes(estimate[key])}</span>
          </label>`).join('')}
        </div>
        ${free && estimate.hevc > free ? `<div class="scan-note" style="margin-top:12px;border-color:rgba(255,92,122,.35);color:#ff9b9e">磁盘剩余 ${fmtBytes(free)}，当前体积可能放不下，请先清理空间。</div>` : ''}
        ${force ? `<div class="scan-note" style="margin-top:12px;border-color:rgba(255,180,92,.4);color:#ffc47a">重新下载：会覆盖同名的已下载文件，完成后重写该集的 NFO 与缩略图。</div>` : ''}
        <div class="scan-note" style="margin-top:12px">后台下载，可在「下载队列」看进度；完成后自动写入 NFO/海报。</div>
      </div>
      <div class="mfoot"><button class="btn ghost" data-close>取消</button><button class="btn pri" id="dl-confirm">${force ? '开始重新下载' : '开始下载'}</button></div>
    `);
    modal.q('#dl-confirm').addEventListener('click', async () => {
      const quality = modal.q('input[name="dl-quality"]:checked').value;
      state.quality = quality;
      localStorage.setItem('hg_quality', quality);
      modal.q('#dl-confirm').disabled = true;
      try {
        let res;
        if (ids.length === 1) {
          res = await api(`/dramas/${ids[0]}/download`, { method: 'POST', body: { scope, eps, quality, force } });
        } else {
          res = await api('/dramas/batch', { method: 'POST', body: { ids, action: scope === 'new' ? 'download_new' : 'download', quality, group: state.group, force } });
        }
        modal.close();
        toast(res.message || '已加入下载队列', 'ok');
        refreshActivity();
        if (state.route.name === 'drama') loadDetail(state.route.id);
      } catch (err) {
        modal.q('#dl-confirm').disabled = false;
        toast(err.message, 'err');
      }
    });
  }

  async function openTagDialog(ids) {
    ids = ids.map(Number).filter(Boolean);
    if (!ids.length) return;
    await loadTags();
    let current = new Set();
    if (ids.length === 1 && state.detail && state.detail.id === ids[0]) {
      current = new Set((state.detail.tags || []).filter((t) => t.kind !== 'system').map((t) => t.name));
    }
    const available = state.tags.filter((t) => t.kind !== 'system');
    const modal = openModal(`
      ${modalHead('编辑标签')}
      <div class="mbody">
        <p class="hint" style="color:var(--dim);font-size:11.5px;margin:0 0 12px">点击标签切换选中；输入新名称会同时创建。</p>
        <div class="fchips" id="tag-picker" style="margin-bottom:14px">
          ${available.length ? available.map((t) => `<button class="gb ${current.has(t.name) ? 'on' : ''}" data-tag="${h(t.name)}">${h(t.name)} <i>${t.count}</i></button>`).join('') : '<span style="color:var(--dim);font-size:11.5px">暂无标签</span>'}
        </div>
        <div class="field"><label>新标签（逗号分隔）</label><input type="text" id="tag-new" placeholder="例如：精品, 待二刷"></div>
      </div>
      <div class="mfoot"><button class="btn ghost" data-close>取消</button><button class="btn pri" id="tag-save">保存</button></div>
    `);
    $$('[data-tag]', modal.mask).forEach((chip) => chip.addEventListener('click', () => chip.classList.toggle('on')));
    modal.q('#tag-save').addEventListener('click', async () => {
      const picked = $$('[data-tag]', modal.mask).filter((el) => el.classList.contains('on')).map((el) => el.dataset.tag);
      const fresh = modal.q('#tag-new').value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
      const add = [...new Set([...picked, ...fresh])];
      const remove = [...current].filter((name) => !picked.includes(name));
      try {
        for (const id of ids) await api(`/dramas/${id}/tags`, { method: 'POST', body: { add, remove } });
        modal.close();
        toast('标签已更新', 'ok');
        await loadTags();
        if (state.route.name === 'drama') loadDetail(state.route.id);
        else if (state.route.name === 'tags') renderTagsView();
      } catch (err) { toast(err.message, 'err'); }
    });
  }

  let hlsLoader = null;
  function loadHls() {
    if (window.Hls) return Promise.resolve(window.Hls);
    if (hlsLoader) return hlsLoader;
    hlsLoader = new Promise((resolve, reject) => {
      const script = document.createElement('script');
      script.src = '/static/hls.min.js?v=1.15.16';
      script.async = true;
      script.onload = () => resolve(window.Hls);
      script.onerror = () => reject(new Error('播放器加载失败'));
      document.head.appendChild(script);
    }).catch((err) => {
      hlsLoader = null;
      throw err;
    });
    return hlsLoader;
  }

  async function openPlayer(dramaId, startEp) {
    let detail = state.detail;
    if (!detail || detail.id !== dramaId) {
      try { detail = (await api(`/dramas/${dramaId}`)).drama; } catch (err) { toast(err.message, 'err'); return; }
    }
    const episodes = detail.episodes || [];
    if (!episodes.length) { toast('还没有分集数据，请先同步详情', 'err'); return; }
    const epNumbers = episodes.map((e) => e.ep);
    let current = epNumbers.includes(Number(startEp)) ? Number(startEp) : epNumbers[0];
    let hls = null;
    const modal = openModal(`
      <div class="mhead" style="display:flex;align-items:center;justify-content:space-between;padding:14px 18px 6px"><h2 style="font-size:14px">${h(detail.title)}</h2></div>
      <button class="close" data-close>×</button>
      <div class="mbody" style="padding-top:6px">
        <div class="player-stage"><video id="player-video" controls playsinline></video><div class="player-loading" id="player-loading">正在加载…</div></div>
        <div class="player-bar"><div><div class="title" id="player-title"></div><div class="sub" id="player-sub"></div></div>
          <div class="player-nav"><button class="btn sm" id="player-prev">上一集</button><button class="btn sm" id="player-next">下一集</button></div></div>
        <div class="player-eps" id="player-eps">${episodes.map((ep) => `<button data-ep="${ep.ep}" class="${ep.ep === current ? 'active' : ''}">${ep.ep}</button>`).join('')}</div>
      </div>
    `, { wide: true, className: 'player-modal', onClose: () => { if (hls) hls.destroy(); } });
    const video = modal.q('#player-video');
    const loading = modal.q('#player-loading');
    const titleEl = modal.q('#player-title');
    const subEl = modal.q('#player-sub');

    async function load(ep) {
      current = ep;
      loading.style.display = 'grid';
      loading.textContent = window.Hls ? '正在加载…' : '正在加载播放器…';
      titleEl.textContent = `第 ${ep} 集`;
      subEl.textContent = `共 ${detail.total_ep || episodes.length} 集 · ${QUALITY_LABEL[state.quality] || ''}`;
      $$('#player-eps button', modal.mask).forEach((btn) => btn.classList.toggle('active', Number(btn.dataset.ep) === ep));
      if (hls) { hls.destroy(); hls = null; }
      video.removeAttribute('src');
      video.load();
      if (!window.Hls) {
        try { await loadHls(); } catch (_) { /* 回退到原生播放 */ }
        if (current !== ep) return;
        loading.textContent = '正在加载…';
      }
      const src = `/api/watch/${dramaId}/${ep}`;
      if (window.Hls && window.Hls.isSupported()) {
        hls = new window.Hls({ maxBufferLength: 40, enableWorker: true });
        hls.loadSource(src);
        hls.attachMedia(video);
        hls.on(window.Hls.Events.MANIFEST_PARSED, () => { loading.style.display = 'none'; video.play().catch(() => {}); });
        hls.on(window.Hls.Events.ERROR, (_event, data) => {
          if (data.fatal) {
            loading.style.display = 'grid';
            loading.textContent = data.type === window.Hls.ErrorTypes.NETWORK_ERROR ? '播放失败：视频源不可用' : '播放失败：' + data.details;
          }
        });
      } else {
        video.src = src;
        video.play().catch(() => {});
        loading.style.display = 'none';
      }
    }

    modal.q('#player-prev').addEventListener('click', () => {
      const i = epNumbers.indexOf(current);
      if (i > 0) load(epNumbers[i - 1]);
    });
    modal.q('#player-next').addEventListener('click', () => {
      const i = epNumbers.indexOf(current);
      if (i >= 0 && i < epNumbers.length - 1) load(epNumbers[i + 1]);
    });
    modal.q('#player-eps').addEventListener('click', (event) => {
      const btn = event.target.closest('button[data-ep]');
      if (btn) load(Number(btn.dataset.ep));
    });
    load(current);
  }

  // ------------------------------------------------------------------ filters
  function applyFilters() {
    state.page = 1;
    state.selected.clear();
    state.filteredIds = [];
    if (state.route.name === 'photos') {
      state.photo.q = state.q;
      state.photo.page = 1;
      state.photo.selected.clear();
      updateHeader();
      loadPhotoList();
      return;
    }
    if (state.route.name === 'comics') {
      state.comic.q = state.q;
      state.comic.page = 1;
      state.comic.selected.clear();
      updateHeader();
      loadComicList();
      return;
    }
    updateBatchBar();
    updateHeader();
    updateSidebarCounts();
    closeMobileSidebar();
    if (!['library', 'module', 'creator'].includes(state.route.name)) {
      navigate('/library');
    } else {
      loadLibrary();
    }
  }

  function clearFilter(kind) {
    if (kind === 'module') { state.module = 'all'; navigate('/library'); return; }
    if (kind === 'actor' && state.route.name === 'creator') {
      state.actor = '';
      state.creatorFocus = null;
      navigate('/library');
      return;
    }
    if (kind === 'status') state.status = 'all';
    if (kind === 'tag') state.tag = '';
    if (kind === 'siteTag') state.siteTag = '';
    if (kind === 'score') state.scoreMin = 0;
    if (kind === 'year') state.year = 0;
    if (kind === 'actor') state.actor = '';
    if (kind === 'q') { state.q = ''; $('#search-input').value = ''; $('#search-wrap').classList.remove('has'); }
    applyFilters();
  }

  function clearAllFilters() {
    state.module = 'all'; state.status = 'all'; state.tag = ''; state.siteTag = ''; state.scoreMin = 0; state.year = 0; state.q = '';
    $('#search-input').value = '';
    $('#search-wrap').classList.remove('has');
    // 博主影片页的「清除筛选」只清状态/搜索等，保留当前博主，留在本页
    if (state.route.name === 'creator') { applyFilters(); return; }
    state.actor = '';
    if (state.route.name !== 'library') navigate('/library');
    else applyFilters();
  }

  // ------------------------------------------------------------------ actions
  // 批量翻译在后台线程跑：交给自己调度器轮询（以前是 300 次 for 循环，超时就悄悄
  // 不更新了）。终态由横幅展示 + 失败项可重试。
  function watchTranslateJob() {
    const key = 'translate';
    runJob({
      key,
      every: 1000,
      status: async () => (await api(gurl('/translate'))).translate || {},
      onUpdate: (job) => updateTranslateBanner(job),
      onDone: (job) => {
        updateTranslateBanner(job);
        if (job.state === 'done') loadStats();
      },
      onLost: () => toast('翻译进度连接已断开，横幅可能停在上一帧；可刷新查看结果', 'warn', {
        label: '立即重试',
        onClick: () => pollKick(key),
      }),
    }).catch(() => { /* 启动失败时由调用方 toast */ });
  }

  async function handleAction(el) {
    const action = el.dataset.action;
    const id = Number(el.dataset.id || 0);
    switch (action) {
      case 'scroll-top': scrollPageTo('top'); break;
      case 'scroll-bottom': scrollPageTo('bottom'); break;
      case 'open-scan': openScanModal(); break;
      case 'open-filter': openFilterModal(); break;
      case 'photo-cats-toggle': {
        state.photo.catsOpen = !state.photo.catsOpen;
        const wrap = document.querySelector('.photo-cats-wrap');
        if (wrap) wrap.classList.toggle('open', state.photo.catsOpen);
        break;
      }
      case 'photo-cat': {
        const p = state.photo;
        p.category = el.dataset.cat || '';
        p.page = 1;
        p.selected.clear();
        await renderPhotosView();
        break;
      }
      case 'photo-state': {
        const p = state.photo;
        p.state = el.dataset.state || 'all';
        p.page = 1;
        p.selected.clear();
        await renderPhotosView();
        break;
      }
      case 'photo-page': {
        const p = state.photo;
        p.page = Math.max(1, Number(el.dataset.page || 1));
        p.selected.clear();
        await loadPhotoList();
        break;
      }
      case 'photo-nav-refresh': {
        try {
          const res = await api('/photos/nav/refresh', { method: 'POST', body: { source: state.photo.source || '' }, timeout: 60000 });
          toast(res.message || '分类已刷新', 'ok');
          state.photo.category = '';
          await loadPhotoCategories();
          await renderPhotosView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'photo-scan-open': openPhotoScanModal(); break;
      case 'photo-task-refresh': await loadPhotoTaskCenter(true); break;
      case 'photo-retry-failed': {
        try {
          const res = await api('/photos/collect', {
            method: 'POST',
            body: { filters: { state: 'failed' }, limit: 200 },
          });
          toast(res.message || '已加入失败重试队列', 'ok');
          await loadPhotoTaskCenter(true);
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'photo-scan-stop':
        try { await api('/photos/scan/stop', { method: 'POST' }); toast('已请求停止扫描', 'ok'); } catch (err) { toast(err.message, 'err'); }
        break;
      case 'photo-collect-selected': await photoCollectSelected(); break;
      case 'photo-collect-filter': await photoCollectFilter(); break;
      case 'photo-collect-undone': await photoCollectFilter('undone'); break;
      case 'photo-banner-close': {
        // P0-7：终态横幅可以手动收起，收起后按 finished_at 记住
        const key = el.dataset.key || '';
        const stamp = el.dataset.stamp || '';
        if (key) state.photo.dismissed.add(`${key}:${stamp}`);
        if (state.route.name === 'tasks' && state.group === 'photo') await loadPhotoTaskCenter(false, false);
        else updatePhotoBanners();
        break;
      }
      case 'photo-tag-sync': await photoSyncTags(); break;
      case 'photo-title-repair': await photoRepairTitles(); break;
      case 'photo-stop':
        try {
          await api('/photos/collect/stop', { method: 'POST' });
          toast('已停止写真采集队列，正在合并的 CBZ 会继续完成', 'ok');
          if (state.route.name === 'tasks' && state.group === 'photo') await loadPhotoTaskCenter(true);
          else await refreshPhotoStatus();
        } catch (err) { toast(err.message, 'err'); }
        break;
      case 'photo-collect': {
        try {
          const res = await api(`/photos/${id}/collect`, { method: 'POST', body: { force: true } });
          toast(res.message || '已加入采集队列', 'ok');
          if (state.route.name === 'tasks' && state.group === 'photo') await loadPhotoTaskCenter(true);
          else await refreshPhotoStatus();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'photo-fav': {
        try {
          const res = await api(`/photos/${id}/favorite`, { method: 'POST' });
          toast(res.message || '已更新收藏', 'ok');
          await loadPhotoList();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'comic-task-refresh': await loadComicTaskCenter(false); break;
      case 'comic-cat-refresh': {
        try {
          const res = await api('/comics/categories/refresh', { method: 'POST', timeout: 60000 });
          state.comic.categories = res.categories || [];
          toast(res.message || '漫画分类已刷新', 'ok');
          await renderComicsView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'comic-scan-open': openComicScanModal(); break;
      case 'comic-scan-stop':
        try {
          await api('/comics/scan/stop', { method: 'POST' });
          toast('已请求停止漫画扫描', 'ok');
          if (state.route.name === 'tasks') await loadComicTaskCenter(false);
        } catch (err) { toast(err.message, 'err'); }
        break;
      case 'comic-scan-start': {
        const modal = state.comic.scanModal;
        if (!modal) break;
        const mode = (modal.q('#comic-scan-mode') || {}).value || 'auto';
        const maxPages = Number((modal.q('#comic-scan-max-pages') || {}).value || 0);
        const categories = Array.from(modal.mask.querySelectorAll('[data-comic-scan-cat]')).filter((box) => box.checked).map((box) => box.value);
        const autoCollect = !!(modal.q('#comic-scan-auto-collect') || {}).classList?.contains('on');
        const reset = !!(modal.q('#comic-scan-reset') || {}).classList?.contains('on');
        try {
          const res = await api('/comics/scan', { method: 'POST', body: { mode, categories, max_pages: maxPages, auto_collect: autoCollect, reset }, timeout: 60000 });
          toast(res.message || '已开始扫描漫画', 'ok');
          modal.close();
          state.comic.scanModal = null;
          if (state.route.name === 'tasks') await loadComicTaskCenter(false);
          else { await renderComicsView(); await refreshComicStatus(); }
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'comic-cat': {
        const p = state.comic;
        if (p.categories.length === 0) { try { await loadComicCategories(); } catch (_) {} }
        p.category = el.dataset.cat || '';
        p.page = 1;
        p.selected.clear();
        await renderComicsView();
        break;
      }
      case 'comic-state': {
        const p = state.comic;
        p.state = el.dataset.state || 'all';
        p.page = 1;
        p.selected.clear();
        await renderComicsView();
        break;
      }
      case 'comic-page': {
        const p = state.comic;
        p.page = Math.max(1, Number(el.dataset.page || 1));
        p.selected.clear();
        await loadComicList();
        break;
      }
      case 'comic-collect-selected': await comicCollectSelected(); break;
      case 'comic-collect-category': await comicCollectCategory(); break;
      case 'comic-collect-undone': {
        try {
          const res = await api('/comics/collect', { method: 'POST', body: { state: 'undone', limit: 100, force: true } });
          toast(res.message || '已加入漫画采集队列', 'ok');
          if (state.route.name === 'tasks') await loadComicTaskCenter(false);
          else await refreshComicStatus();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'comic-stop':
        try {
          await api('/comics/collect/stop', { method: 'POST' });
          toast('已停止漫画采集队列，正在合并的 CBZ 会继续完成', 'ok');
          if (state.route.name === 'tasks') await loadComicTaskCenter(false);
          else await refreshComicStatus();
        } catch (err) { toast(err.message, 'err'); }
        break;
      case 'comic-merge-stop':
        try {
          await api('/comics/merge/stop', { method: 'POST' });
          toast('已停止 CBZ 合并', 'ok');
          if (state.route.name === 'tasks') await loadComicTaskCenter(false);
          else await refreshComicStatus();
        } catch (err) { toast(err.message, 'err'); }
        break;
      case 'comic-collect': {
        try {
          const res = await api(`/comics/${id}/collect`, {
            method: 'POST',
            body: { force: el.dataset.force !== 'false' },
          });
          toast(res.message || '已加入漫画采集队列', 'ok');
          if (state.comic.detailModal) { try { state.comic.detailModal.close(); state.comic.detailModal = null; } catch (_) {} }
          if (state.route.name === 'tasks') await loadComicTaskCenter(false);
          else { await refreshComicStatus(); await loadComicList(); }
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'comic-fav': {
        try {
          const res = await api(`/comics/${id}/favorite`, { method: 'POST' });
          toast(res.message || '已更新收藏', 'ok');
          if (state.comic.detailModal) await openComicDetail(id);
          else await loadComicList();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'comic-detail': await openComicDetail(id); break;
      case 'comic-sync': {
        try {
          el.disabled = true;
          const res = await api(`/comics/${id}/detail`, { method: 'POST', timeout: 60000 });
          toast(res.message || '漫画详情已更新', 'ok');
          await openComicDetail(id);
        } catch (err) { toast(err.message, 'err'); el.disabled = false; }
        break;
      }
      case 'comic-banner-close': {
        const key = el.dataset.key || '';
        const stamp = el.dataset.stamp || '';
        if (key) state.comic.dismissed.add(`${key}:${stamp}`);
        const banners = $('#comic-banners');
        if (banners) banners.innerHTML = comicBannersHTML();
        break;
      }
      case 'open-hub': navigate('/hub'); break;
      case 'enter-group': enterGroup(el.dataset.group); break;
      case 'open-creators': navigate('/creators'); break;
      case 'creator-videos': if (id) navigate(`/creator/${id}`); break;
      case 'cancel-scan': await api('/scan/cancel', { method: 'POST' }).catch(() => {}); refreshActivity(); break;
      case 'open-root': {
        try { const res = await api(gurl('/open-root'), { method: 'POST' }); toast(res.message || '已打开下载目录', 'ok'); }
        catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'reload': render(); break;
      case 'go-library': navigate('/library'); break;
      case 'manage-tags': navigate('/tags'); break;
      case 'set-module': {
        const mod = el.dataset.module;
        if (mod === 'xr') { navigate('/photos'); break; }
        if (mod === 'wnacg') { navigate('/comics'); break; }
        state.module = mod; state.page = 1;
        state.selected.clear(); state.filteredIds = []; updateBatchBar();
        if (mod === 'all') {
          if (state.route.name === 'library') loadLibrary(); else navigate('/library');
        } else if (state.route.name === 'module' && state.route.module === mod) {
          loadLibrary();
        } else {
          navigate(`/module/${mod}`);
        }
        break;
      }
      case 'set-jump': {
        const target = document.getElementById(el.dataset.target || '');
        if (target) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
        break;
      }
      case 'set-status':
        state.status = el.dataset.status;
        applyFilters();
        break;
      case 'tc-refresh':
        await loadTaskCenter(true);
        toast('任务中心已刷新', 'ok');
        break;
      case 'asset-refresh':
        await loadAssetHealth(true);
        toast('体检完成', 'ok');
        break;
      case 'asset-filter':
        assetFilter = el.dataset.gap || 'all';
        if ($('#asset-summary')) $('#asset-summary').innerHTML = assetSummaryHTML();
        if ($('#asset-list')) $('#asset-list').innerHTML = assetRowsHTML();
        break;
      case 'asset-recollect':
        await startRecollectJob(Number(el.dataset.id), { label: '重采' });
        break;
      case 'asset-covers': {
        try {
          const res = await api('/covers/backfill', { method: 'POST', body: { drama_ids: [Number(el.dataset.id)], group: state.group } });
          toast(res.message || '已开始补集封面', 'ok');
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'asset-diagnose':
        await openCoverDiagnose(Number(el.dataset.id));
        break;
      case 'asset-recollect-batch': {
        const rows = (assetData.items || []).filter((row) => (row.gaps || []).includes('cover')).slice(0, 20);
        if (!rows.length) { toast('没有缺海报的条目', 'ok'); break; }
        if (!confirm(`把前 ${rows.length} 部缺海报的剧加入后台重采？`)) break;
        for (const row of rows) await startRecollectJob(row.id, { silent: true });
        toast(`已加入 ${rows.length} 个后台任务`, 'ok');
        navigate('/tasks');
        break;
      }
      case 'tc-log-refresh':
        await loadTaskLogs();
        break;
      case 'set-density':
        state.density = el.dataset.density === 'compact' ? 'compact' : 'comfortable';
        localStorage.setItem('hg_density', state.density);
        renderLibraryView();
        break;
      case 'save-view': {
        const name = (prompt('给这套筛选起个名字（同名会覆盖）：', '我的视图') || '').trim();
        if (!name) break;
        const rows = readSavedViews().filter((row) => row.name !== name);
        rows.unshift({ name, at: Date.now(), filter: currentViewFilter() });
        writeSavedViews(rows.slice(0, 20));
        toast(`已保存视图「${name}」`, 'ok');
        renderLibraryView();
        break;
      }
      case 'delete-view': {
        const sel = $('#saved-view-select');
        const index = Number(sel && sel.value);
        const rows = readSavedViews();
        if (!sel || sel.value === '' || !rows[index]) { toast('先在下拉里选一个视图', 'err'); break; }
        const name = rows[index].name;
        writeSavedViews(rows.filter((_, i) => i !== index));
        toast(`已删除视图「${name}」`, 'ok');
        renderLibraryView();
        break;
      }
      case 'set-tag':
        state.tag = el.dataset.tag;
        state.siteTag = '';
        applyFilters();
        break;
      case 'set-site-tag':
        state.siteTag = el.dataset.siteTag;
        state.tag = '';
        applyFilters();
        break;
      case 'clear-filter': clearFilter(el.dataset.kind); break;
      case 'filter-actor': {
        const name = String(el.dataset.actor || '').trim();
        if (!name) break;
        state.actor = /^(creator|actor):/.test(name) ? name : `actor:${name}`;
        state.page = 1;
        state.selected.clear(); state.filteredIds = [];
        updateBatchBar();
        if (state.route.name === 'library' || state.route.name === 'module') loadLibrary();
        else navigate('/library');
        break;
      }
      case 'clear-all': clearAllFilters(); break;
      case 'toggle-unwatched':
        state.status = state.status === 'none' ? 'all' : 'none';
        applyFilters();
        break;
      case 'page':
        state.page = Number(el.dataset.page);
        loadLibrary();
        window.scrollTo({ top: 0, behavior: 'smooth' });
        break;
      case 'select-page': selectPage(); break;
      case 'select-filtered': await selectFiltered(); break;
      case 'toggle-select': toggleSelect(id); break;
      case 'open-detail': openDrama(id); break;
      case 'quick-watch': openPlayer(id, 1); break;
      case 'toggle-fav': {
        try {
          const res = await api(`/dramas/${id}/favorite`, { method: 'POST', body: {} });
          const item = state.items.find((i) => i.id === id);
          if (item) item.favorite = res.favorite ? 1 : 0;
          el.classList.toggle('on', !!res.favorite);
          toast(res.favorite ? '已收藏' : '已取消收藏', 'ok');
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'toggle-subscription': {
        try {
          const item = state.items.find((i) => i.id === id);
          const enable = !(item && item.subscribed);
          const res = await api(`/dramas/${id}/subscribe`, {
            method: 'POST',
            body: { enabled: enable, quality: state.quality, auto_download: true },
          });
          if (item) {
            item.subscribed = enable;
            item.sub_quality = res.quality || state.quality;
          }
          el.classList.toggle('on', enable);
          el.title = enable ? '取消订阅' : '订阅追更';
          toast(res.message || (enable ? '已订阅' : '已取消订阅'), 'ok');
          loadStats();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'detail-subscribe': {
        const enable = !state.detail.subscribed;
        try {
          const res = await api(`/dramas/${state.detail.id}/subscribe`, {
            method: 'POST',
            body: { enabled: enable, quality: state.quality, auto_download: true },
          });
          state.detail.subscribed = enable;
          renderDetailView();
          toast(res.message || (enable ? '已订阅' : '已取消订阅'), 'ok');
          loadStats();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'quick-download': openDownloadDialog([id], el.dataset.scope || 'all'); break;
      case 'quick-redownload': openDownloadDialog([id], 'all', [], true); break;
      case 'detail-redownload': openDownloadDialog([state.detail.id], 'all', [], true); break;
      case 'detail-redownload-selected': {
        const eps = [...state.epSelected];
        if (!eps.length) { toast('先选中要重下的分集', 'err'); break; }
        openDownloadDialog([state.detail.id], 'eps', eps, true);
        break;
      }
      case 'batch-download': openDownloadDialog([...state.selected], 'all'); break;
      case 'batch-redownload': openDownloadDialog([...state.selected], 'all', [], true); break;
      case 'batch-download-new': openDownloadDialog([...state.selected], 'new'); break;
      case 'batch-cancel-download': {
        const ids = [...state.selected];
        if (!ids.length) break;
        if (!confirm(`取消选中 ${ids.length} 部影片在下载队列中的任务？\n下载中的会中断，已下载的文件不受影响。`)) break;
        try {
          const res = await api('/tasks/bulk-cancel', { method: 'POST', body: { drama_ids: ids } });
          toast(res.message || '已取消下载任务', 'ok');
          refreshActivity();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'batch-subscribe': openBatchSubscribeDialog([...state.selected], el.dataset.mode || 'subscribe'); break;
      case 'batch-tag': openTagDialog([...state.selected]); break;
      case 'batch-scan': {
        const res = await api('/dramas/batch', { method: 'POST', body: { ids: [...state.selected], action: 'scan' } }).catch((err) => ({ message: err.message }));
        toast(res.message || '已开始同步', 'ok');
        break;
      }
      case 'scan-resume': {
        try {
          const res = await api(`/scans/${id}/resume`, { method: 'POST' });
          toast(res.message || '已继续扫描', 'ok');
          refreshActivity();
          renderScansView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'creator-site-filter': {
        state.creatorSite = String(el.dataset.site || 'all');
        try { localStorage.setItem('hg_creator_site', state.creatorSite); } catch (_) {}
        await renderCreatorsView();
        break;
      }
      case 'creator-add':
        openCreatorAddModal();
        break;
      case 'video-add':
        openVideoAddModal();
        break;
      case 'creator-scan': {
        try {
          const res = await api(gurl(`/creator-subs/${id}/scan`), { method: 'POST' });
          toast(res.message || '开始采集', 'ok');
          refreshActivity();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'creator-probe': {
        el.disabled = true;
        try {
          const res = await api(gurl(`/creator-subs/${id}/probe?page=1`));
          const modal = openModal(`
            ${modalHead('博主页解析诊断')}
            <div class="mbody">
              <div class="scan-note" style="margin-bottom:10px">${h(res.message || '')}</div>
              <div class="hint" style="word-break:break-all">${h(res.url || '')}</div>
              <div class="hint">HTML ${res.html_bytes || 0} 字节 · 总页数 ${res.pages || 1}</div>
              <div class="field" style="margin-top:10px"><label>前几条解析结果</label>
                <div class="hint">${(res.titles || []).map((t) => h(t)).join('<br>') || '（没有解析到卡片）'}</div>
              </div>
            </div>
            <div class="mfoot"><button class="btn pri" data-close>知道了</button></div>
          `);
          if (Number(res.parsed) < Number(res.page_viewkeys)) {
            toast(`只解析到 ${res.parsed}/${res.page_viewkeys} 条，解析规则需要调整`, 'err');
          } else {
            toast(`第 1 页解析到 ${res.parsed} 条`, 'ok');
          }
        } catch (err) { toast(err.message, 'err'); }
        finally { el.disabled = false; }
        break;
      }
      case 'creator-refresh': {
        el.disabled = true;
        try {
          const res = await api(gurl(`/creator-subs/${id}/refresh`), { method: 'POST' });
          toast(res.message || '已刷新', 'ok');
          renderCreatorsView();
        } catch (err) { toast(err.message, 'err'); }
        finally { el.disabled = false; }
        break;
      }
      case 'creator-translate': {
        el.disabled = true;
        try {
          const res = await api(gurl('/translate'), {
            method: 'POST',
            body: { group: 'film', creator_ids: [id] },
          });
          toast(res.message || '已开始翻译', 'ok');
          if ((res.translate || {}).total) { state.lastTranslateState = 'running'; watchTranslateJob(); }
        } catch (err) { toast(err.message, 'err'); }
        finally { el.disabled = false; }
        break;
      }
      case 'creator-translate-all': {
        el.disabled = true;
        try {
          const res = await api(gurl('/translate'), { method: 'POST', body: { group: 'film' } });
          toast(res.message || '已开始翻译', 'ok');
          if ((res.translate || {}).total) { state.lastTranslateState = 'running'; watchTranslateJob(); }
        } catch (err) { toast(err.message, 'err'); }
        finally { el.disabled = false; }
        break;
      }
      case 'creator-toggle': {
        const item = state.creators.find((c) => Number(c.id) === id);
        try {
          await api(gurl(`/creator-subs/${id}`), { method: 'PUT', body: { enabled: !(item && item.enabled) } });
          toast(item && item.enabled ? '已停用订阅' : '已启用订阅', 'ok');
          renderCreatorsView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'creator-delete': {
        const item = state.creators.find((c) => Number(c.id) === id);
        if (!confirm(`删除「${(item && item.name) || '该博主'}」的订阅？\n该博主还没下完的排队任务会一起取消；已下载的影片不受影响。`)) break;
        try {
          const res = await api(gurl(`/creator-subs/${id}`), { method: 'DELETE' });
          toast(res.message || '已删除演员订阅', 'ok');
          renderCreatorsView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'creator-download-all': {
        el.disabled = true;
        try {
          const res = await api(gurl('/creator-subs/download'), { method: 'POST', body: { group: state.group } });
          toast(res.message || '已加入队列', 'ok');
        } catch (err) { toast(err.message, 'err'); }
        finally { el.disabled = false; }
        break;
      }
      case 'dup-check': {
        if (el.checked) state.dupSelected.add(id);
        else state.dupSelected.delete(id);
        syncDupSelection();
        break;
      }
      case 'dup-search':
        state.dupQ = String(($('#dup-q') && $('#dup-q').value) || '').trim();
        state.dupPage = 1;
        state.dupSelected.clear();
        renderDuplicatesView();
        break;
      case 'dup-prev':
        if (state.dupPage > 1) {
          state.dupPage -= 1;
          state.dupSelected.clear();
          renderDuplicatesView();
        }
        break;
      case 'dup-next':
        if (state.dupPage < state.dupPages) {
          state.dupPage += 1;
          state.dupSelected.clear();
          renderDuplicatesView();
        }
        break;
      case 'dup-select-all':
        state.dupSelected = new Set(allDuplicateItems().map((item) => item.id));
        syncDupSelection();
        break;
      case 'dup-select-hidden':
        state.dupSelected = new Set(allDuplicateItems().filter((item) => item.is_duplicate).map((item) => item.id));
        syncDupSelection();
        break;
      case 'dup-select-clear':
        state.dupSelected.clear();
        syncDupSelection();
        break;
      case 'dup-batch-keep':
      case 'dup-batch-unkeep':
      case 'dup-batch-subscribe':
      case 'dup-batch-download': {
        const act = el.dataset.action.replace('dup-batch-', '');
        const ids = [...state.dupSelected];
        if (!ids.length) { toast('先勾选版本', 'err'); break; }
        if (act === 'download' && !confirm(`下载选中的 ${ids.length} 个版本？已下载分集会跳过。`)) break;
        try {
          const res = await api('/duplicates/batch', {
            method: 'POST',
            body: {
              ids, action: act, quality: state.quality, auto_download: true, group: state.group,
              page: state.dupPage, per_page: state.dupPerPage, q: state.dupQ,
            },
          });
          state.dupSelected.clear();
          toast(res.message || '批量操作完成', 'ok');
          refreshActivity();
          await renderDuplicatesView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'dup-keep': {
        const keep = el.dataset.keep !== '0';
        try {
          const res = await api(`/duplicates/${id}/keep`, {
            method: 'POST',
            body: { keep, group: state.group, page: state.dupPage, per_page: state.dupPerPage, q: state.dupQ },
          });
          toast(keep ? '已独立保留，会作为独立剧集出现' : '已取消独立', 'ok');
          await renderDuplicatesView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'dup-subscribe': {
        try {
          const item = (state.duplicates || []).flatMap((g) => g.items).find((x) => Number(x.id) === id);
          if (item && item.is_duplicate) {
            await api(`/duplicates/${id}/keep`, {
              method: 'POST',
              body: { keep: true, group: state.group, page: state.dupPage, per_page: state.dupPerPage, q: state.dupQ },
            });
          }
          const res = await api(`/dramas/${id}/subscribe`, {
            method: 'POST',
            body: { quality: state.quality, auto_download: true, download_now: false },
          });
          toast(res.message || '已订阅', 'ok');
          await renderDuplicatesView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'dup-download': {
        if (!confirm('下载这个版本？已下载的分集会跳过。')) break;
        try {
          const item = (state.duplicates || []).flatMap((g) => g.items).find((x) => Number(x.id) === id);
          if (item && item.is_duplicate) {
            await api(`/duplicates/${id}/keep`, {
              method: 'POST',
              body: { keep: true, group: state.group, page: state.dupPage, per_page: state.dupPerPage, q: state.dupQ },
            });
          }
          const res = await api(`/dramas/${id}/download`, {
            method: 'POST',
            body: { scope: 'all', quality: state.quality },
          });
          toast(res.message || '已加入下载队列', 'ok');
          refreshActivity();
          await renderDuplicatesView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'dup-prefer': {
        if (!confirm('设为主版本？会合并重复版本的标签和收藏，已下载文件不会删除。')) break;
        try {
          const res = await api(`/duplicates/${id}/prefer`, {
            method: 'POST',
            body: {
              merge_metadata: true, group: state.group,
              page: state.dupPage, per_page: state.dupPerPage, q: state.dupQ,
            },
          });
          toast(res.message || '已设为主版本', 'ok');
          await renderDuplicatesView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'dup-auto': {
        try {
          const res = await api(`/duplicates/${id}/auto`, {
            method: 'POST',
            body: { group: state.group, page: state.dupPage, per_page: state.dupPerPage, q: state.dupQ },
          });
          toast(res.message || '已恢复自动选择', 'ok');
          loadStats();
          await renderDuplicatesView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'batch-fav': {
        const value = Number(el.dataset.value ?? 1);
        const res = await api('/dramas/batch', { method: 'POST', body: { ids: [...state.selected], action: 'favorite', value, group: state.group } }).catch((err) => ({ message: err.message }));
        toast(res.message || (value ? '已收藏' : '已取消收藏'), 'ok');
        loadStats();
        render();
        break;
      }
      case 'batch-clear-update': {
        try {
          const res = await api('/dramas/batch', { method: 'POST', body: { ids: [...state.selected], action: 'clear_update' } });
          toast(res.message || '已忽略更新', 'ok');
          state.selected.clear();
          loadStats();
          render();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'batch-clear':
        state.selected.clear();
        syncSelectionDOM();
        break;
      case 'detail-fav': {
        const res = await api(`/dramas/${state.detail.id}/favorite`, { method: 'POST', body: {} });
        state.detail.favorite = res.favorite ? 1 : 0;
        renderDetailView();
        toast(res.favorite ? '已收藏' : '已取消收藏', 'ok');
        break;
      }
      case 'detail-download-all': openDownloadDialog([state.detail.id], 'all'); break;
      case 'detail-download-new': openDownloadDialog([state.detail.id], 'new'); break;
      case 'detail-download-selected': {
        const eps = [...state.epSelected];
        if (!eps.length) { toast('先选中要下载的分集', 'err'); break; }
        openDownloadDialog([state.detail.id], 'eps', eps);
        break;
      }
      case 'detail-watch': openPlayer(state.detail.id, state.epSelected.size ? Math.min(...state.epSelected) : 1); break;
      case 'detail-scan': {
        el.disabled = true;
        try {
          const res = await api(`/dramas/${state.detail.id}/scan`, { method: 'POST' });
          state.detail = res.drama;
          renderDetailView();
          toast('详情已同步', 'ok');
          loadStats();
        } catch (err) { toast(err.message, 'err'); }
        el.disabled = false;
        break;
      }
      case 'detail-recollect': {
        await startRecollectJob(state.detail.id);
        if (el.closest('details')) el.closest('details').open = false;
        break;
      }
      case 'detail-diagnose':
        await openCoverDiagnose(state.detail.id);
        if (el.closest('details')) el.closest('details').open = false;
        break;
      case 'detail-nfo': {
        el.disabled = true;
        try { const res = await api(`/dramas/${state.detail.id}/nfo`, { method: 'POST' }); toast(res.message, 'ok'); }
        catch (err) { toast(err.message, 'err'); }
        el.disabled = false;
        break;
      }
      case 'detail-covers': {
        try {
          const res = await api('/covers/backfill', { method: 'POST', body: { drama_ids: [state.detail.id], group: state.group } });
          toast(res.message || '开始补全集封面', 'ok');
          refreshActivity();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'batch-covers': {
        const ids = [...state.selected];
        if (!ids.length) { toast('先选择剧集', 'err'); break; }
        try {
          const res = await api('/covers/backfill', { method: 'POST', body: { drama_ids: ids, group: state.group } });
          toast(res.message || '开始补全集封面', 'ok');
          refreshActivity();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'all-covers': {
        if (!confirm('为所有已下载分集补全封面？')) break;
        try {
          const res = await api('/covers/backfill', { method: 'POST', body: { all: true, group: state.group } });
          toast(res.message || '开始补全', 'ok');
          refreshActivity();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'detail-folder': {
        try { const res = await api(`/dramas/${state.detail.id}/open-folder`, { method: 'POST' }); toast(res.message || '已打开目录', 'ok'); }
        catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'detail-tag-add': openTagDialog([state.detail.id]); break;
      case 'detail-tag-remove': {
        await api(`/dramas/${state.detail.id}/tags`, { method: 'POST', body: { remove: [el.dataset.name] } });
        state.detail.tags = (state.detail.tags || []).filter((t) => t.name !== el.dataset.name);
        renderDetailView();
        loadTags();
        break;
      }
      case 'detail-plot': {
        const plot = $('#detail-plot');
        const clamped = plot.classList.toggle('clamped');
        el.textContent = clamped ? '展开简介' : '收起简介';
        break;
      }
      case 'nfo-rebuild': {
        el.disabled = true;
        const status = $('#nfo-rebuild-status');
        if (status) status.textContent = '正在准备重建…';
        try {
          const res = await api(gurl('/nfo/rebuild'), { method: 'POST', body: { group: state.group } });
          toast(res.message || '重建已开始', 'ok');
          await runJob({
            key: `nfo:${state.group}`,
            every: 2000,
            status: async () => (await api(gurl('/nfo/rebuild'))).rebuild,
            onUpdate: (st) => { if (status) status.textContent = st.message || ''; },
            onDone: (st) => {
              el.disabled = false;
              toast(st.message || '重建完成', st.state === 'error' ? 'err' : 'ok');
            },
            onLost: () => { el.disabled = false; toast('重建进度连接断开，可稍后回来查看结果', 'warn'); },
          });
        } catch (err) {
          if (status) status.textContent = err.message;
          toast(err.message, 'err');
          el.disabled = false;
        }
        break;
      }
      case 'local-sync': {
        el.disabled = true;
        const status = $('#local-sync-status');
        if (status) status.textContent = '正在扫描本地是否还是旧标题…';
        try {
          const pending = await api(gurl('/local/sync/pending'));
          if (!pending.count) {
            if (status) status.textContent = '本地文件名都已经跟当前标题一致，无需同步';
          } else {
            const res = await api(gurl('/local/sync'), { method: 'POST', body: { group: state.group } });
            toast(res.message || '同步已开始', 'ok');
            await runJob({
              key: `local-sync:${state.group}`,
              every: 2000,
              status: async () => (await api(gurl('/local/sync'))).local,
              onUpdate: (st) => { if (status) status.textContent = st.message || ''; },
              onDone: (st) => {
                el.disabled = false;
                toast(st.message || '同步完成', st.state === 'error' ? 'err' : 'ok');
              },
              onLost: () => { el.disabled = false; toast('同步进度连接断开，可稍后回来查看结果', 'warn'); },
            });
            break;
          }
          el.disabled = false;
        } catch (err) {
          if (status) status.textContent = err.message;
          toast(err.message, 'err');
          el.disabled = false;
        }
        break;
      }
      case 'image-repair': {
        el.disabled = true;
        const status = $('#image-repair-status');
        if (status) status.textContent = '正在扫描海报/封面缺口…';
        try {
          const pending = await api(gurl('/images/repair/pending'));
          if (!pending.count) {
            if (status) status.textContent = '当前分区的海报和封面都齐了，无需补全';
          } else {
            const res = await api(gurl('/images/repair'), { method: 'POST', body: { group: state.group } });
            toast(res.message || '补图已开始', 'ok');
            await runJob({
              key: `image-repair:${state.group}`,
              every: 2000,
              status: async () => (await api(gurl('/images/repair'))).images,
              onUpdate: (st) => { if (status) status.textContent = st.message || ''; },
              onDone: (st) => {
                el.disabled = false;
                const errs = (st.errors || []).slice(0, 3).join('；');
                toast(st.message || '补全完成', st.state === 'error' || st.failed ? 'err' : 'ok');
                if (errs && status) status.textContent = `${st.message || ''}（${errs}）`;
              },
              onLost: () => { el.disabled = false; toast('补图进度连接断开，可稍后回来查看结果', 'warn'); },
            });
            break;
          }
          el.disabled = false;
        } catch (err) {
          if (status) status.textContent = err.message;
          toast(err.message, 'err');
          el.disabled = false;
        }
        break;
      }
      case 'episode-covers': {
        el.disabled = true;
        const status = $('#episode-covers-status');
        if (status) status.textContent = '正在统计缺集封面的剧集…';
        try {
          const pending = await api(gurl('/images/repair/pending?episodes=1'));
          const hits = (pending.items || []).filter((x) => (x.gaps || []).includes('episode_covers'));
          if (!hits.length) {
            if (status) status.textContent = '这个分区没有缺集封面的剧，不用补。';
          } else {
            const res = await api(gurl('/images/repair'), { method: 'POST', body: { group: state.group, episodes: true } });
            toast(res.message || '集封面补全已开始', 'ok');
            await runJob({
              key: `episode-covers:${state.group}`,
              every: 2500,
              status: async () => (await api(gurl('/images/repair'))).images,
              onUpdate: (st) => { if (status) status.textContent = st.message || ''; },
              onDone: (st) => {
                el.disabled = false;
                toast(st.message || '集封面补全完成', st.state === 'error' || st.failed ? 'err' : 'ok');
              },
              onLost: () => { el.disabled = false; toast('集封面进度连接断开，可稍后回来查看结果', 'warn'); },
            });
            break;
          }
          el.disabled = false;
        } catch (err) {
          if (status) status.textContent = err.message;
          toast(err.message, 'err');
          el.disabled = false;
        }
        break;
      }
      case 'open-subtitles': navigate('/subtitles'); break;
      case 'sub-save': {
        el.disabled = true;
        try {
          await api('/settings', { method: 'PUT', body: subtitlePayload() });
          toast('字幕配置已保存', 'ok');
        } catch (err) { toast(err.message, 'err'); }
        finally { el.disabled = false; }
        break;
      }
      case 'sub-test': {
        el.disabled = true;
        const out = $('#subtitle-test-result');
        if (out) out.textContent = '保存配置并请求中…';
        try {
          await api('/settings', { method: 'PUT', body: subtitlePayload() });
          const res = await api('/subtitles/test', { method: 'POST', body: {} });
          if (res.ok) {
            if (out) out.textContent = `可用 · 模型 ${res.model} · 返回：${res.sample}`;
            toast('字幕大模型可用', 'ok');
          } else {
            if (out) {
              out.textContent = `失败：${res.error || '未知原因'}`
                + (res.url ? `｜实际请求 ${res.url}` : '')
                + (res.model ? `｜模型 ${res.model}` : '')
                + (res.key_set === false ? '｜Key 未填' : '');
            }
            toast('字幕大模型不可用', 'err');
          }
        } catch (err) {
          if (out) out.textContent = `失败：${err.message}`;
          toast(err.message, 'err');
        } finally { el.disabled = false; }
        break;
      }
      case 'sub-test-asr': {
        el.disabled = true;
        const out = $('#sub-asr-result');
        if (out) out.textContent = '保存配置并抽 20 秒音频实测中（本地引擎首次要下模型，可能几分钟）…';
        try {
          await api('/settings', { method: 'PUT', body: subtitlePayload() });
          const res = await api('/subtitles/test-asr', { method: 'POST', body: {} });
          if (res.ok) {
            if (out) {
              out.textContent = `可用 · 引擎 ${res.engine} · 模型 ${res.model} · ${res.cues} 句 · ${res.seconds}s`
                + `｜识别到：${res.text || '（空）'}`;
            }
            toast('语音识别可用', 'ok');
          } else {
            if (out) out.textContent = `失败：${res.error || '没识别出内容'}（引擎 ${res.engine || '?'}）`;
            toast('语音识别不可用', 'err');
          }
        } catch (err) {
          if (out) out.textContent = `失败：${err.message}`;
          toast(err.message, 'err');
        } finally { el.disabled = false; }
        break;
      }
      case 'subtitle-queue': {
        el.disabled = true;
        try {
          const limitEl = $('#sub-queue-limit');
          const limit = limitEl ? Math.max(0, parseInt(limitEl.value, 10) || 0) : 0;
          const res = await api(gurl('/subtitles/queue'), {
            method: 'POST', body: { group: state.group, limit },
          });
          toast(res.message || '已加入字幕队列', 'ok');
          loadSubtitleBoard();
        } catch (err) { toast(err.message, 'err'); }
        finally { el.disabled = false; }
        break;
      }
      case 'subtitle-retry': {
        el.disabled = true;
        try {
          const res = await api(gurl('/subtitles/retry'), { method: 'POST', body: {} });
          toast(res.message || '已重新排队', 'ok');
          loadSubtitleBoard();
        } catch (err) { toast(err.message, 'err'); }
        finally { el.disabled = false; }
        break;
      }
      case 'subtitle-retry-one': {
        el.disabled = true;
        try {
          const res = await api(gurl('/subtitles/retry'), {
            method: 'POST', body: { job_id: Number(id) },
          });
          toast(res.message || '已重新排队', 'ok');
          loadSubtitleBoard();
        } catch (err) { toast(err.message, 'err'); }
        finally { el.disabled = false; }
        break;
      }
      case 'subtitle-clear': {
        if (!confirm('清空已完成 / 已取消 / 跳过的队列记录？已生成的字幕文件不会删除。')) break;
        try {
          const res = await api(gurl('/subtitles/clear'), {
            method: 'POST', body: { states: ['done', 'canceled', 'skipped'] },
          });
          toast(res.message || '已清理', 'ok');
          subUI.page = 1;
          loadSubtitleBoard();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'subtitle-page': {
        const page = Math.max(1, Number(el.dataset.page) || 1);
        subUI.page = page;
        loadSubtitleBoard();
        break;
      }
      case 'subtitle-log-refresh':
        await loadSubtitleLog(true);
        break;
      case 'subtitle-log-copy': {
        const pre = $('#subtitle-log');
        const text = pre ? pre.innerText : '';
        try {
          await navigator.clipboard.writeText(text);
          toast('日志已复制', 'ok');
        } catch (_) {
          toast('浏览器不允许读剪贴板，请手动选中复制', 'err');
        }
        break;
      }
      case 'settings-reset': {
        renderSettingsView();
        break;
      }
      case 'subtitle-pause':
      case 'subtitle-resume': {
        try {
          const action = el.dataset.action === 'subtitle-pause' ? 'pause' : 'resume';
          const res = await api(gurl(`/subtitles/${action}`), { method: 'POST', body: {} });
          toast(res.message || 'ok', 'ok');
          loadSubtitleBoard();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'subtitle-stop':
      case 'subtitle-start': {
        try {
          const action = el.dataset.action === 'subtitle-stop' ? 'stop' : 'start';
          const res = await api(gurl(`/subtitles/${action}`), { method: 'POST', body: {} });
          toast(res.message || 'ok', 'ok');
          loadSubtitleBoard();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'subtitle-cancel': {
        try {
          await api(gurl(`/subtitles/${id}/cancel`), { method: 'POST', body: {} });
          toast('已取消', 'ok');
          loadSubtitleBoard();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'detail-subtitle': {
        el.disabled = true;
        try {
          const res = await api(gurl('/subtitles/queue'), {
            method: 'POST', body: { drama_id: state.detail.id, force: false },
          });
          toast(res.message || '已加入字幕队列', 'ok');
        } catch (err) { toast(err.message, 'err'); }
        finally { el.disabled = false; }
        break;
      }
      case 'translate-test': {
        el.disabled = true;
        const out = $('#translate-test-result');
        if (out) out.textContent = '测试中…（最长约 20 秒）';
        try {
          const res = await api(gurl('/translate/test'), { method: 'POST', body: {} });
          if (out) out.textContent = res.available ? `可用：${res.value}` : `不可用：${res.error || '未知原因'}`;
          toast(res.available ? '翻译源可用' : '翻译源不可用', res.available ? 'ok' : 'err');
        } catch (err) {
          if (out) out.textContent = `失败：${err.message}`;
          toast(err.message, 'err');
        } finally { el.disabled = false; }
        break;
      }
      case 'art-refresh': {
        el.disabled = true;
        const status = $('#art-refresh-status');
        if (status) status.textContent = '正在准备刷新…';
        try {
          const res = await api(gurl('/art/refresh'), { method: 'POST', body: { group: state.group } });
          toast(res.message || '刷新已开始', 'ok');
          await runJob({
            key: `art-refresh:${state.group}`,
            every: 2000,
            status: async () => (await api(gurl('/art/refresh'))).art,
            onUpdate: (st) => { if (status) status.textContent = st.message || ''; },
            onDone: (st) => {
              el.disabled = false;
              toast(st.message || '刷新完成', st.state === 'error' ? 'err' : 'ok');
            },
            onLost: () => { el.disabled = false; toast('刷新进度连接断开，可稍后回来查看结果', 'warn'); },
          });
        } catch (err) {
          if (status) status.textContent = err.message;
          toast(err.message, 'err');
          el.disabled = false;
        }
        break;
      }
      case 'translate-all': {
        el.disabled = true;
        try {
          const res = await api(gurl('/translate'), { method: 'POST', body: { group: state.group } });
          toast(res.message || '翻译任务已开始', 'ok');
          if ((res.translate || {}).total) { state.lastTranslateState = 'running'; watchTranslateJob(); }
        } catch (err) { toast(err.message, 'err'); }
        finally { el.disabled = false; }
        break;
      }
      case 'view-logs': {
        try {
          const res = await api('/logs/tail?lines=300');
          const rows = res.lines || [];
          const modal = openModal(`
            ${modalHead('运行日志')}
            <div class="mbody">
              <div class="help" style="margin-bottom:8px">${h(res.path || '')} · 最近 ${rows.length} 行</div>
              <pre id="log-tail" style="max-height:60vh;overflow:auto;background:rgba(0,0,0,.28);border:1px solid var(--line);border-radius:8px;padding:10px;margin:0;font-size:12px;line-height:1.65;white-space:pre-wrap;word-break:break-all">${h(rows.join('\n') || '（还没有日志）')}</pre>
            </div>
            <div class="mfoot">
              <button class="btn ghost" data-close>关闭</button>
              <button class="btn" id="log-refresh">刷新</button>
            </div>`);
          const load = async () => {
            try {
              const fresh = await api('/logs/tail?lines=300');
              modal.q('#log-tail').textContent = (fresh.lines || []).join('\n') || '（还没有日志）';
            } catch (err) { toast(err.message, 'err'); }
          };
          modal.q('#log-refresh').addEventListener('click', load);
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'translate-drama': {
        const dramaId = state.route.name === 'drama' ? state.detail.id : id;
        el.disabled = true;
        try {
          const res = await api(`/dramas/${dramaId}/translate`, { method: 'POST' });
          if (res.drama && state.route.name === 'drama' && state.detail && state.detail.id === dramaId) {
            state.detail = res.drama;
            renderDetailView();
          }
          toast(res.message || (res.title_zh ? `译名：${res.title_zh}` : '该标题无需翻译'), 'ok');
        } catch (err) { toast(err.message, 'err'); }
        finally { el.disabled = false; }
        break;
      }
      case 'ep-select-missing':
        state.epSelected.clear();
        (state.detail.episodes || []).forEach((ep) => { if (ep.state !== 'done') state.epSelected.add(ep.ep); });
        updateEpSelection();
        break;
      case 'ep-select-all':
        state.epSelected = new Set((state.detail.episodes || []).map((ep) => ep.ep));
        updateEpSelection();
        break;
      case 'ep-clear':
        state.epSelected.clear();
        updateEpSelection();
        break;
      case 'update-download': openDownloadDialog([id], 'new'); break;
      case 'update-ignore':
        await api(`/dramas/${id}/clear-update`, { method: 'POST' });
        toast('已忽略该更新', 'ok');
        renderUpdatesView();
        loadStats();
        break;
      case 'update-all': {
        const ids = $$('[data-action="update-download"]').map((b) => Number(b.dataset.id));
        if (ids.length) openDownloadDialog(ids, 'new');
        break;
      }
      case 'sub-search':
        state.subQ = String(($('#sub-q') && $('#sub-q').value) || '').trim();
        state.subPage = 1;
        renderSubscriptionsView();
        break;
      case 'sub-prev':
        if (state.subPage > 1) { state.subPage -= 1; renderSubscriptionsView(); }
        break;
      case 'sub-next':
        if (state.subPage < state.subPages) { state.subPage += 1; renderSubscriptionsView(); }
        break;
      case 'sub-download': openDownloadDialog([id], 'new'); break;
      case 'sub-download-all': {
        try {
          const res = await api(gurl('/subscriptions/download'), { method: 'POST', body: { group: state.group } });
          toast(res.message || '已加入队列', 'ok');
          refreshActivity();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'sub-unsubscribe': {
        if (!confirm('取消订阅？不会删除已下载文件。')) break;
        try {
          await api(`/subscriptions/${id}`, { method: 'DELETE' });
          toast('已取消订阅', 'ok');
          if (state.subscriptions.length === 1 && state.subPage > 1) state.subPage -= 1;
          renderSubscriptionsView();
          loadStats();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'sched-new': openScheduleModal(); break;
      case 'sched-edit': {
        const schedule = state.schedules.find((s) => Number(s.id) === id);
        if (schedule) openScheduleModal(schedule);
        break;
      }
      case 'sched-toggle': {
        const schedule = state.schedules.find((s) => Number(s.id) === id);
        if (!schedule) break;
        try {
          await api(`/schedules/${id}`, { method: 'PUT', body: {
            name: schedule.name, time: schedule.time, weekdays: schedule.weekdays,
            modules: schedule.modules, details: !!schedule.details, enabled: !schedule.enabled,
            photo_exclude: schedule.photo_exclude || [],
          } });
          renderSchedulesView();
          toast(schedule.enabled ? '已暂停' : '已启用', 'ok');
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'mark-full': {
        if (!confirm('把当前所有模块标记为「已全量」？之后定时任务只扫最新 1 页。')) break;
        try {
          const res = await api('/scan-marks/full', { method: 'POST', body: {} });
          toast(`已标记 ${res.marked.length} 个模块`, 'ok');
          renderSchedulesView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'sched-run': {
        try {
          const res = await api(`/schedules/${id}/run`, { method: 'POST' });
          toast(res.message || '已开始执行', 'ok');
          refreshActivity();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'sched-delete': {
        if (!confirm('删除这个定时任务？')) break;
        try {
          await api(`/schedules/${id}`, { method: 'DELETE' });
          toast('定时任务已删除', 'ok');
          renderSchedulesView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'task-bump':
        try {
          await api(`/tasks/${id}/bump`, { method: 'POST' });
          toast('已置顶，下一集先下它', 'ok');
          refreshQueueLive(true);
        } catch (err) { toast(err.message, 'err'); }
        break;
      case 'task-pause':
        try {
          await api(`/tasks/${id}/pause`, { method: 'POST' });
          toast('任务已暂停，可随时继续', 'ok');
          refreshActivity();
          refreshQueueLive(true);
        } catch (err) { toast(err.message, 'err'); }
        break;
      case 'task-resume':
        try {
          await api(`/tasks/${id}/resume`, { method: 'POST' });
          toast('任务已恢复，重新排队', 'ok');
          refreshActivity();
          refreshQueueLive(true);
        } catch (err) { toast(err.message, 'err'); }
        break;
      case 'task-cancel':
        try {
          await api(`/tasks/${id}/cancel`, { method: 'POST' });
          toast('已请求取消', 'ok');
          refreshActivity();
          refreshQueueLive(true);
        } catch (err) { toast(err.message, 'err'); }
        break;
      case 'retry-all-failed': {
        try {
          const res = await api(gurl('/tasks/retry-failed'), { method: 'POST' });
          toast(res.message || '已重新入队', 'ok');
          const q = queueState();
          q.tab = 'active';   // 重试后任务变成排队，直接切到进行中看进度
          q.page = 1;
          await loadQueuePage(true);
          refreshActivity();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'clear-failed': {
        if (!confirm('清理所有失败任务记录？分集状态会保留，可重新下载。')) break;
        try {
          await api('/tasks/clear', { method: 'POST', body: { states: ['failed'], group: state.group } });
          toast('已清理失败记录', 'ok');
          await loadQueuePage(true);
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'task-delete': {
        try {
          await api('/tasks/clear', { method: 'POST', body: { states: ['failed'], ids: [Number(id)] } });
          toast('已移除这条失败记录', 'ok');
          queueState().rendered = '';
          await loadQueuePage();
          refreshActivity();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'q-tab': {
        const tab = String(el.dataset.tab || '');
        if (!QUEUE_TAB_STATE[tab] && tab !== 'done') break;
        const q = queueState();
        if (q.tab === tab) break;
        q.tab = tab;
        q.page = 1;
        q.selected = new Set();
        // 先切选中态和列表骨架，再等接口；不整页重绘，避免切「进行中/失败」时闪一下。
        updateQueueTiles();
        const list = $('#queue-list');
        if (list) list.innerHTML = '<div class="empty-line">加载中…</div>';
        await loadQueuePage(false);
        break;
      }
      case 'q-page': {
        const page = Math.max(1, Number(el.dataset.page) || 1);
        const q = queueState();
        if (q.page === page) break;
        q.page = page;
        await loadQueuePage();
        $('#q-tiles') && window.scrollTo({ top: $('#q-tiles').offsetTop - 70, behavior: 'smooth' });
        break;
      }
      case 'q-search-clear':
      case 'q-search-reset': {
        queueState().q = '';
        queueState().page = 1;
        const input = $('#q-search');
        if (input) input.value = '';
        await loadQueuePage();
        break;
      }
      case 'queue-reload':
        queueLiveAt = 0;
        await loadQueuePage();
        break;
      case 'task-error': {
        const task = (state.tasks || []).find((t) => Number(t.id) === Number(el.dataset.id));
        if (!task) break;
        state.copyText = task.error || '';
        openModal(`
          ${modalHead('下载失败')}
          <div class="mbody">
            <div class="task-error-title">${h(task.drama_title || '')} · 第 ${task.ep} 集</div>
            <pre class="task-error-box">${h(task.error || '未知错误')}</pre>
          </div>
          <div class="mfoot"><button class="btn" data-action="copy-text">复制错误</button><button class="btn pri" data-close>关闭</button></div>
        `);
        break;
      }
      case 'copy-text': {
        try {
          await navigator.clipboard.writeText(state.copyText || '');
          toast('错误信息已复制', 'ok');
        } catch (_) {
          toast('复制失败，请手动选择文本', 'err');
        }
        break;
      }
      case 'task-retry': {
        const dramaId = Number(el.dataset.drama);
        const ep = Number(el.dataset.ep);
        try {
          await api(`/dramas/${dramaId}/download`, { method: 'POST', body: { scope: 'eps', eps: [ep], quality: state.quality, force: true } });
          toast('已重新加入队列', 'ok');
          refreshActivity();
          refreshQueueLive(true);
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'queue-toggle': {
        const paused = !!((state.activity && state.activity.summary) || {}).paused;
        try {
          const res = await api(paused ? '/downloads/resume' : '/downloads/pause', { method: 'POST' });
          toast(res.message || (paused ? '已继续队列' : '已暂停队列'), 'ok');
          await refreshActivity();
          queueLiveAt = 0;
          await loadQueuePage();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'queue-select-filtered': {
        const q = queueState();
        try {
          const res = await api(`/tasks/ids?${queueParams(q.tab)}`);
          q.selected = new Set((res.ids || []).map(Number));
          renderQueueList();
          updateQueueTiles();
          toast(`已选中当前筛选 ${q.selected.size} 条`, 'ok');
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'queue-bulk-cancel': {
        const q = queueState();
        const mode = el.dataset.mode || 'selected';
        const ids = mode === 'selected' ? Array.from(q.selected || []).map(Number) : [];
        if (mode === 'selected' && !ids.length) break;
        if (mode === 'filtered' && !Number(q.total)) break;
        const n = mode === 'selected' ? ids.length : Number(q.total);
        const tip = mode === 'selected' ? `选中的 ${n} 个任务` : `当前筛选的 ${n} 个任务`;
        if (!confirm(`取消${tip}并从下载队列移除？\n下载中的会中断，已下载的文件不受影响，之后可重新下载。`)) break;
        try {
          const body = mode === 'selected'
            ? { ids }
            : { group: state.group || '', q: q.q || '', states: QUEUE_TAB_STATE[q.tab] || QUEUE_TAB_STATE.active };
          const res = await api('/tasks/bulk-cancel', { method: 'POST', body });
          toast(res.message || '已取消', 'ok');
          q.selected = new Set();
          q.page = 1;
          queueLiveAt = 0;
          await loadQueuePage(true);
          refreshActivity();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'tasks-clear':
        await api('/tasks/clear', { method: 'POST', body: { group: state.group } });
        toast('已清理任务记录', 'ok');
        queueLiveAt = 0;
        await loadQueuePage(true);
        break;
      case 'open-library':
        navigate('/library');
        break;
      case 'exclude-tag': {
        const input = $('#exclude-tag-input');
        const name = String(el.dataset.name || (input ? input.value : '') || '').trim();
        if (!name) { toast('请输入要排除的标签', 'err'); break; }
        try {
          const res = await api('/excluded-tags', { method: 'POST', body: { name } });
          state.excludedTags = res.excluded || [];
          if (state.tag === name) state.tag = '';
          if (state.siteTag === name) state.siteTag = '';
          loadStats();
          await loadTags();
          toast(res.message || '已排除标签', 'ok');
          renderTagsView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'restore-tag': {
        const name = String(el.dataset.name || '').trim();
        if (!name) break;
        try {
          const res = await api(`/excluded-tags?name=${encodeURIComponent(name)}`, { method: 'DELETE' });
          state.excludedTags = res.excluded || [];
          loadStats();
          await loadTags();
          toast(res.message || '已恢复标签', 'ok');
          renderTagsView();
        } catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'tag-create': {
        const name = $('#new-tag-name').value.trim();
        const color = $('#new-tag-color').value;
        if (!name) { toast('请输入标签名', 'err'); break; }
        try { await api(gurl('/tags'), { method: 'POST', body: { name, color, group: state.group } }); toast('标签已创建', 'ok'); renderTagsView(); }
        catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'tag-delete':
        if (!confirm('删除这个标签？不会删除剧集文件。')) break;
        await api(gurl(`/tags/${id}`), { method: 'DELETE' });
        renderTagsView();
        break;
      case 'settings-save': {
        const payload = {};
        $$('[data-setting]').forEach((input) => { payload[input.dataset.setting] = input.value; });
        $$('[data-switch]').forEach((btn) => { payload[btn.dataset.switch] = btn.classList.contains('on') ? '1' : '0'; });
        const excludeBoxes = $$('[data-photo-exclude]');
        if (excludeBoxes.length) {
          payload.photo_scan_exclude = excludeBoxes.filter((box) => box.checked).map((box) => box.value).join(',');
        }
        const hideBoxes = $$('[data-photo-hide]');
        if (hideBoxes.length) {
          payload.photo_hide_categories = hideBoxes.filter((box) => box.checked).map((box) => box.value).join(',');
        }
        try {
          await api(gurl('/settings'), { method: 'PUT', body: payload });
          const restart = 'concurrency' in payload || 'site_concurrency' in payload;
          if (excludeBoxes.length) {
            const saved = $('#photo-exclude-saved');
            if (saved) saved.textContent = String(excludeBoxes.filter((box) => box.checked).length);
          }
          if (hideBoxes.length) {
            const saved = $('#photo-hide-saved');
            if (saved) saved.textContent = String(hideBoxes.filter((box) => box.checked).length);
          }
          toast(restart ? '设置已保存，下载并发会自动调整' : '设置已保存', 'ok');
          markSettingsDirty(false);
          loadStats();
        }
        catch (err) { toast(err.message, 'err'); }
        break;
      }
      case 'check-path': {
        const input = $('#setting-root');
        const message = $('#path-check');
        if (!input) break;
        try {
          const res = await api('/settings/check-path', { method: 'POST', body: { path: input.value.trim() } });
          if (message) message.innerHTML = `目录可用：<code>${h(res.path)}</code> · 剩余 ${fmtBytes(res.free || 0)}`;
          toast('目录可用', 'ok');
        } catch (err) {
          if (message) message.textContent = err.message;
          toast(err.message, 'err');
        }
        break;
      }
      case 'browse-path':
        openFolderPicker();
        break;
      case 'site-check': {
        el.disabled = true;
        const source = el.dataset.source || 'huangguo';
        const result = $('#site-check-result');
        const phResult = $('#ph-check-result');
        if (result) result.textContent = '正在连接站点…';
        if (phResult) { phResult.textContent = '正在连接站点…'; phResult.className = 'site-check'; }
        try {
          const res = await api(gurl(`/site-check?source=${encodeURIComponent(source)}`));
          const message = res.message || `站点连接正常 · ${res.latency_ms}ms`;
          if (result) result.textContent = message;
          if (phResult) { phResult.textContent = message; phResult.className = 'site-check ok'; }
          toast(res.message || '站点连接正常', 'ok');
        } catch (err) {
          const message = err.message;
          if (result) result.textContent = message;
          if (phResult) { phResult.textContent = message; phResult.className = 'site-check err'; }
          toast(message, 'err');
        } finally {
          el.disabled = false;
        }
        break;
      }
      default: break;
    }
  }

  // ------------------------------------------------------------------- events
  document.addEventListener('click', async (event) => {
    const actionEl = event.target.closest('[data-action]');
    if (actionEl) {
      event.preventDefault();
      event.stopPropagation();
      try { await handleAction(actionEl); } catch (err) { toast(err.message, 'err'); }
      return;
    }
    const switchEl = event.target.closest('[data-switch]');
    if (switchEl) {
      switchEl.classList.toggle('on');
      if (switchEl.closest('.set-wrap')) markSettingsDirty(true);
      return;
    }
    const card = event.target.closest('.card[data-id]');
    if (card) { openDrama(card.dataset.id); return; }
    const epTile = event.target.closest('.ep[data-ep]');
    if (epTile && state.route.name === 'drama') {
      const ep = Number(epTile.dataset.ep);
      if (state.epSelected.has(ep)) state.epSelected.delete(ep); else state.epSelected.add(ep);
      updateEpSelection();
    }
  });

  document.addEventListener('dblclick', (event) => {
    const epTile = event.target.closest('.ep[data-ep]');
    if (epTile && state.route.name === 'drama' && state.detail) openPlayer(state.detail.id, Number(epTile.dataset.ep));
  });

  document.addEventListener('change', (event) => {
    if (event.target.id === 'photo-check-all') {
      const p = state.photo;
      p.selected.clear();
      if (event.target.checked) p.items.forEach((item) => p.selected.add(Number(item.id)));
      syncPhotoSelection();
    } else if (event.target.matches('[data-photo-check]')) {
      const p = state.photo;
      const id = Number(event.target.dataset.photoCheck);
      if (event.target.checked) p.selected.add(id); else p.selected.delete(id);
      syncPhotoSelection();
    } else if (event.target.id === 'photo-source-filter') {
      const p = state.photo;
      p.source = event.target.value;
      p.category = '';
      p.tag = '';
      p.page = 1;
      p.selected.clear();
      (async () => {
        await loadPhotoCategories();
        await renderPhotosView();
      })().catch((err) => toast(err.message, 'err'));
    } else if (event.target.id === 'photo-tag-filter') {
      const p = state.photo;
      p.tag = event.target.value;
      p.page = 1;
      p.selected.clear();
      renderPhotosView();
    } else if (event.target.id === 'photo-sort-filter') {
      const p = state.photo;
      p.sort = event.target.value;
      p.page = 1;
      p.selected.clear();
      renderPhotosView();
    } else if (event.target.id === 'comic-check-all') {
      const p = state.comic;
      p.selected.clear();
      if (event.target.checked) p.items.forEach((item) => p.selected.add(Number(item.id)));
      syncComicSelection();
    } else if (event.target.matches('[data-comic-check]')) {
      const p = state.comic;
      const id = Number(event.target.dataset.comicCheck);
      if (event.target.checked) p.selected.add(id); else p.selected.delete(id);
      syncComicSelection();
    } else if (event.target.id === 'comic-sort-filter') {
      const p = state.comic;
      p.sort = event.target.value;
      p.page = 1;
      p.selected.clear();
      loadComicList();
    } else if (event.target.matches('[data-q-check]')) {
      const q = queueState();
      const id = Number(event.target.dataset.qCheck);
      if (event.target.checked) q.selected.add(id); else q.selected.delete(id);
      const row = event.target.closest('.qrow');
      if (row) row.classList.toggle('sel', event.target.checked);
      updateQueueTiles();
    } else if (event.target.id === 'q-sort') {
      queueState().sort = event.target.value;
      queueState().page = 1;
      loadQueuePage();
    } else if (event.target.id === 'q-size') {
      queueState().pageSize = Number(event.target.value) || 50;
      queueState().page = 1;
      loadQueuePage();
    } else if (event.target.id === 'sort-filter') {
      state.sort = event.target.value; state.page = 1; loadLibrary();
    } else if (event.target.id === 'actor-filter') {
      state.actor = event.target.value; state.page = 1;
      state.selected.clear(); state.filteredIds = []; updateBatchBar();
      loadLibrary();
    } else if (event.target.id === 'detail-quality') {
      state.quality = event.target.value;
      localStorage.setItem('hg_quality', state.quality);
    } else if (event.target.matches('[data-sub-quality], [data-sub-auto]')) {
      const row = event.target.closest('.sub-row');
      if (!row || row.classList.contains('creator-card')) return;
      const id = Number(event.target.dataset.id);
      const quality = row.querySelector('[data-sub-quality]').value;
      const auto = row.querySelector('[data-sub-auto]').checked;
      api('/subscriptions/auto', { method: 'POST', body: { drama_id: id, quality, auto_download: auto } })
        .then(() => {
          const item = state.subscriptions.find((i) => i.id === id);
          if (item) { item.sub_quality = quality; item.sub_auto = auto; }
          toast('订阅设置已保存', 'ok');
        })
        .catch((err) => toast(err.message, 'err'));
    } else if (event.target.matches('[data-creator-quality], [data-creator-auto], [data-creator-sources]')) {
      const row = event.target.closest('.creator-card');
      if (!row) return;
      const id = Number(event.target.dataset.id);
      const quality = row.querySelector('[data-creator-quality]').value;
      const auto = row.querySelector('[data-creator-auto]').checked;
      const sources = row.querySelector('[data-creator-sources]').value;
      api(gurl(`/creator-subs/${id}`), { method: 'PUT', body: { quality, auto_download: auto, video_sources: sources } })
        .then(() => {
          const item = state.creators.find((i) => Number(i.id) === id);
          if (item) { item.quality = quality; item.auto_download = auto; item.video_sources = sources; }
          toast('演员订阅设置已保存', 'ok');
        })
        .catch((err) => toast(err.message, 'err'));
    }
  });

  const debouncedSearch = debounce(() => {
    state.q = $('#search-input').value.trim();
    $('#search-wrap').classList.toggle('has', !!state.q);
    applyFilters();
  }, 320);

  $('#search-input').addEventListener('input', debouncedSearch);
  $('#search-input').addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      state.q = event.target.value.trim();
      $('#search-wrap').classList.toggle('has', !!state.q);
      applyFilters();
    }
  });
  $('#search-clear').addEventListener('click', () => {
    $('#search-input').value = '';
    state.q = '';
    $('#search-wrap').classList.remove('has');
    applyFilters();
  });
  $('#failure-close').addEventListener('click', () => {
    state.failureDismissed = true;
    $('#failure-banner').classList.add('hidden');
  });
  if ($('#tag-search')) $('#tag-search').addEventListener('input', (event) => {
    state.tagSearch = event.target.value;
    renderTagList();
  });

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && modalStack.length) { modalStack[modalStack.length - 1](); return; }
    if (event.key === '/' && !['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) {
      event.preventDefault();
      $('#search-input').focus();
    }
  });

  $('#btn-scan').addEventListener('click', () => state.group === 'photo' ? openPhotoScanModal() : state.group === 'comic' ? openComicScanModal() : openScanModal());
  $('#btn-notify').addEventListener('click', (event) => {
    event.stopPropagation();
    const panel = $('#notify-panel');
    updateNotifications();
    panel.classList.toggle('hidden');
  });
  document.addEventListener('click', (event) => {
    const panel = $('#notify-panel');
    if (!panel || panel.classList.contains('hidden')) return;
    if (!panel.contains(event.target) && event.target.id !== 'btn-notify' && !event.target.closest('#btn-notify')) {
      panel.classList.add('hidden');
    }
  });
  $('#notify-panel').addEventListener('click', (event) => {
    if (event.target.closest('a')) $('#notify-panel').classList.add('hidden');
  });
  document.addEventListener('click', (event) => {
    const tab = event.target.closest('.set-tabs button');
    if (!tab) return;
    $$('.set-tabs button').forEach((link) => link.classList.toggle('on', link === tab));
  });
  $('#btn-filter').addEventListener('click', openFilterModal);
  $('#btn-open-root').addEventListener('click', async () => {
    try { const res = await api(gurl('/open-root'), { method: 'POST' }); toast(res.message || '已打开目录', 'ok'); }
    catch (err) { toast(err.message, 'err'); }
  });
  $('#scan-cancel').addEventListener('click', async () => {
    try { await api('/scan/cancel', { method: 'POST' }); toast('正在停止…', 'ok'); } catch (err) { toast(err.message, 'err'); }
  });

  function closeMobileSidebar() {
    $('#sidebar').classList.remove('open');
    $('#side-backdrop').classList.remove('show');
  }
  $('#mobile-menu').addEventListener('click', () => {
    $('#sidebar').classList.toggle('open');
    $('#side-backdrop').classList.toggle('show');
  });
  $('#side-backdrop').addEventListener('click', closeMobileSidebar);

  // 滚动快捷按钮：滚动/改窗口大小/内容高度变化（异步加载卡片、筛选结果）都刷新可用状态。
  window.addEventListener('scroll', scheduleScrollDock, { passive: true });
  window.addEventListener('resize', scheduleScrollDock);
  if (window.ResizeObserver) {
    const scrollDockObserver = new ResizeObserver(scheduleScrollDock);
    scrollDockObserver.observe(document.body);
    const viewEl = $('#view');
    if (viewEl) scrollDockObserver.observe(viewEl);
  }
  updateScrollDock();

  window.addEventListener('hashchange', () => {
    const prevName = state.route.name;
    state.route = parseHash();
    if (state.route.name === 'creator') {
      setGroup('film');
      // 从别的页面点进来时重置筛选；从详情页返回 / 后台刷新时保留原来的状态筛选
      if (prevName !== 'drama' && prevName !== 'creator') state.creatorFresh = true;
    } else if (state.route.name !== 'drama' && state.creatorFocus
        && String(state.actor || '').startsWith('creator:')) {
      // 离开博主影片页（进详情除外）后不再保留该博主的筛选，回媒体库/演员订阅看到的是完整列表
      state.actor = '';
      state.creatorFocus = null;
    }
    if (state.route.name === 'module') {
      const mod = MODULES.find((m) => m.key === state.route.module);
      if (mod) setGroup(mod.group);
      state.module = state.route.module;
    }
    if (state.route.name === 'library') {
      state.module = 'all';
      state.creatorFocus = null;
    }
    state.selected.clear();
    updateBatchBar();
    closeMobileSidebar();
    render();
  });

  // -------------------------------------------------------------------- boot
  let renderToken = 0;
  let photoListToken = 0;
  let libraryAbort = null;

  async function render(opts = {}) {
    updateDocumentTitle();
    updateHeader();
    // 路由相关的轮询由调度器的 when 条件自己停摆，不再靠 clearTimeout 逐个收尾。
    // 离开写真页时把修复/CBZ 这类「页面专属」订阅停掉，避免空转。
    if (state.route.name !== 'photos') {
      pollStopPrefix('photo:');
    }
    const r = state.route;
    // 分区独立：写真只允许套图、任务、定时和设置；短剧/影视也不能串到写真页面。
    if (r.name !== 'hub' && r.name !== 'photos' && !groupAllowsRoute(state.group, r.name)) {
      navigate(state.group === 'photo' ? '/photos' : '/library');
      return;
    }
    if (r.name === 'hub') {
      renderSidebar();
      await renderHubView();
    } else if (r.name === 'library' || r.name === 'module') {
      if (state.group === 'photo') { navigate('/photos'); return; }
      if (state.group === 'comic') { navigate('/comics'); return; }
      if (r.name === 'module') {
        const mod = MODULES.find((m) => m.key === r.module);
        if (mod) setGroup(mod.group);
        state.module = r.module;
      }
      loadStats();
      await loadLibrary();
    } else if (r.name === 'creator') {
      if (state.group !== 'film') setGroup('film');
      loadStats();
      await renderCreatorVideosView(r.id);
    } else if (r.name === 'drama') {
      await loadDetail(r.id);
    } else if (r.name === 'updates') {
      await renderUpdatesView();
    } else if (r.name === 'downloads') {
      await renderDownloadsView();
    } else if (r.name === 'tasks') {
      await renderTaskCenter();
    } else if (r.name === 'health') {
      await renderAssetHealthView();
    } else if (r.name === 'subtitles') {
      await renderSubtitlesView();
    } else if (r.name === 'tags') {
      await renderTagsView();
    } else if (r.name === 'subscriptions') {
      await renderSubscriptionsView();
    } else if (r.name === 'creators') {
      await renderCreatorsView();
    } else if (r.name === 'duplicates') {
      await renderDuplicatesView();
    } else if (r.name === 'schedules') {
      await renderSchedulesView();
    } else if (r.name === 'photos') {
      setGroup('photo');
      const scope = r.photo_scope || 'all';
      state.photo.scope = scope;
      state.photo.state = scope;
      loadStats();
      await renderPhotosView();
    } else if (r.name === 'comics') {
      setGroup('comic');
      const scope = r.comic_scope || 'all';
      state.comic.scope = scope;
      state.comic.state = scope;
      await renderComicsView();
    } else if (r.name === 'scans') {
      await renderScansView();
    } else if (r.name === 'settings') {
      await renderSettingsView();
    }
    updateSidebarCounts();
    // 后台扫描/下载结束后的自动刷新不跳回顶部，避免用户正在浏览时被“闪一下”
    if (!opts.keepScroll) window.scrollTo({ top: 0 });
    scheduleScrollDock();
  }

  async function boot() {
    await loadModules();
    state.savedViews = readSavedViews();
    // 支持 ?group=film 直接进入某个分区，也方便分享链接。
    const urlGroup = new URLSearchParams(location.search).get('group');
    if (urlGroup && GROUPS.some((g) => g.key === urlGroup)) setGroup(urlGroup);
    state.route = parseHash();
    if (state.route.name === 'module') {
      const mod = MODULES.find((m) => m.key === state.route.module);
      if (mod) setGroup(mod.group);
      state.module = state.route.module;
    }
    if (state.route.name === 'creator') {
      setGroup('film');
      state.creatorFresh = true;
    }
    await Promise.all([loadTags(), loadHealth()]);
    const routeName = state.route.name;
    const skipBootStats = routeName === 'hub'
      || routeName === 'library' || routeName === 'module' || routeName === 'creator'
      || (state.group === 'photo' && (routeName === 'settings' || routeName === 'tasks'))
      || (state.group === 'comic' && (routeName === 'settings' || routeName === 'tasks'));
    if (!skipBootStats) loadStats();
    updateNotifications();
    renderSidebar();
    await render();
    // 全局活动流的订阅放在 boot 之后：首屏渲染不需要和它抢请求（调度器最多 3 个在途）。
    pollSubscribe('activity', 3000, () => refreshActivity(true), {
      priority: true,
      when: () => !document.hidden,
      onLost: (err, entry, recovered) => {
        if (recovered || document.hidden) return;
        // F4：以前这里静默 catch，后端 500 时页面继续显示上一帧「进行中」。
        toast('状态刷新连续失败，页面可能停在旧数据；已自动退避重试', 'warn', {
          label: '立即重试',
          onClick: () => pollKick('activity'),
        });
      },
      dynamicEvery: () => {
        const activity = state.activity || {};
        const tasks = activity.summary || {};
        const busy = !!(tasks.downloading || tasks.queued)
          || ((activity.scan || {}).state === 'running')
          || ((activity.covers || {}).state === 'running')
          || ((activity.translate || {}).state === 'running')
          || (((state.photo || {}).merge || {}).state === 'running')
          || (((state.comic || {}).job || {}).state === 'running');
        return busy ? 2000 : 8000;
      },
    });
    pollKick('activity');
  }

  // 全局活动流不再自己 setTimeout 递归：2s/8s/后台 15s 由调度器的 dynamicEvery 决定，
  // 切回前台时 visibilitychange 已经会让所有订阅立刻补一帧。

  boot();
})();
