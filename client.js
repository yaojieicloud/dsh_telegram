/**
 * DSH Telegram 视图 — Client 半区（单文件，无构建）
 *
 * 渲染面：sidebar.panellist（Telegram 入口）+ main（三栏视图）
 * 数据通道：tgview_api 桥接 http://127.0.0.1:35999（CORS *，直连）
 * 状态：分组/选中会话/滚动位置/消息缓存 存模块级 store + localStorage，
 *       面板切走再切回不丢状态；消息缓存做 stale-while-revalidate（先显缓存再后台刷新）。
 * 版式：TG 官方会话流；媒体气泡统一宽度（视频 320×420 带缩略图海报，图片 320×240 裁切），
 *       视频点击在气泡内联播放，右上角按钮弹出全屏播放。
 * 范围（P1，纯消费端）：分组/列表/未读/置顶/搜索、消息流、翻页、信息抽屉、查看器、下载、已读记录（本地水位+绿勾角标）。无输入框。
 */
window.__ModuleLoader__.load({
  id: "@local/dsh-tgview",
  factory(require) {
    const React = require("react");
    const h = React.createElement;
    const { useState, useEffect, useMemo, useRef, useCallback } = React;

    const API = "http://127.0.0.1:35999";
    const SIDEBAR_ID = "dsh-tgview";
    const DEFAULT_DL = "C:\\Users\\Yaojie\\Downloads";
    const LS_KEY = "dsh-tgview-state";
    const DLG_CACHE_KEY = "tgv_dialogs_v1"; // 会话列表本地快照:面板秒开,后台 RPC 再覆盖
    const FOLD_CACHE_KEY = "tgv_folders_v1";
    const READ_KEY = "dsh-tgview-read-v2"; // 已读水位本地存储(不同步 TG 服务器);v2=清空旧记录

    /* 一次性清理历史已读状态:抹掉所有已读水位(绿勾全部复位),
       只清 read 状态本身,不碰会话快照/消息缓存等其他数据;后续滚动照常记录 */
    try {
      if (!localStorage.getItem("dsh-tgview-read-cleaned-v4")) {
        Object.keys(localStorage)
          .filter((k) => k.indexOf("dsh-tgview-read-") === 0)
          .forEach((k) => localStorage.removeItem(k));
        localStorage.setItem("dsh-tgview-read-cleaned-v3", "1");
      }
    } catch (e) {}

    /* 模块级 store：面板卸载重挂不丢；localStorage 存跨刷新的部分 */
    const MEM = { folder: "all", chatId: null, msgs: {}, topicMode: "h", listCollapsed: false, dlDir: "", recentDirs: [], urlCache: {}, linkCache: {}, read: {} };
    try {
      const saved = JSON.parse(localStorage.getItem(LS_KEY) || "{}");
      if (saved.folder) MEM.folder = saved.folder;
      if (saved.chatId) MEM.chatId = saved.chatId;
      if (saved.topicMode) MEM.topicMode = saved.topicMode;
      if (saved.listCollapsed != null) MEM.listCollapsed = saved.listCollapsed;
      if (saved.dlDir) MEM.dlDir = saved.dlDir;
      if (Array.isArray(saved.recentDirs)) MEM.recentDirs = saved.recentDirs;
    } catch (e) {}
    try {
      const rd = JSON.parse(localStorage.getItem(READ_KEY) || "{}");
      if (rd && typeof rd === "object") MEM.read = rd;
    } catch (e) {}
    /* 滚动位置与每频道最后话题:切回会话时恢复"我在哪";跨刷新保留 */
    const SCROLL_KEY = "dsh-tgview-scrollpos-v1";
    const LASTTOPIC_KEY = "dsh-tgview-lasttopic-v1";
    try {
      const sp = JSON.parse(localStorage.getItem(SCROLL_KEY) || "{}");
      if (sp && typeof sp === "object") MEM.scrollPos = sp;
    } catch (e) {
      MEM.scrollPos = {};
    }
    try {
      const lt = JSON.parse(localStorage.getItem(LASTTOPIC_KEY) || "{}");
      if (lt && typeof lt === "object") MEM.lastTopic = lt;
    } catch (e) {
      MEM.lastTopic = {};
    }
    if (!MEM.scrollPos) MEM.scrollPos = {};
    if (!MEM.lastTopic) MEM.lastTopic = {};
    const persistScrollPos = () => {
      try {
        localStorage.setItem(SCROLL_KEY, JSON.stringify(MEM.scrollPos));
      } catch (e) {}
    };
    const persistLastTopic = () => {
      try {
        localStorage.setItem(LASTTOPIC_KEY, JSON.stringify(MEM.lastTopic));
      } catch (e) {}
    };
    const persist = () => {
      try {
        localStorage.setItem(
          LS_KEY,
          JSON.stringify({ folder: MEM.folder, chatId: MEM.chatId })
        );
      } catch (e) {}
    };
    /** 内存缓存封顶:超出上限时删插入序最早的键(JS object 保持插入序) */
    const trimCache = (obj, max) => {
      const ks = Object.keys(obj);
      if (ks.length <= max) return;
      for (let i = 0; i < ks.length - max; i++) delete obj[ks[i]];
    };

    /** 已读水位：key(chatId 或 chatId:topic) -> 该会话/话题里读过的最大消息 id。
     *  只存本地 localStorage，不调 markRead RPC，手机端未读不受影响。 */
    const readWmOf = (key) => (key != null ? MEM.read[key] || 0 : 0);
    let _readSaveTimer = null;
    const markRead = (key, id) => {
      if (!(id > readWmOf(key))) return false;
      MEM.read[key] = id;
      trimCache(MEM.read, 200);
      if (!_readSaveTimer)
        _readSaveTimer = setTimeout(() => {
          _readSaveTimer = null;
          try {
            localStorage.setItem(READ_KEY, JSON.stringify(MEM.read));
          } catch (e) {}
        }, 800);
      return true;
    };

    const ICONS = {
      chat: '<path d="M4 5h16v11H9l-5 4z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/>',
      folder: '<path d="M3 6a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/>',
      play: '<path d="M8 5v14l11-7z" fill="currentColor"/>',
      download: '<path d="M12 3v10m0 0 4-4m-4 4-4-4M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/>',
      image: '<rect x="3" y="5" width="18" height="14" rx="2" stroke="currentColor" stroke-width="2" fill="none"/><circle cx="9" cy="10" r="1.6" fill="currentColor"/><path d="M5 17l5-5 3 3 3-3 3 3" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/>',
      file: '<path d="M6 3h8l4 4v14H6z" stroke="currentColor" stroke-width="2" fill="none" stroke-linejoin="round"/><path d="M14 3v4h4" stroke="currentColor" stroke-width="2" fill="none"/>',
      info: '<circle cx="12" cy="12" r="9" stroke="currentColor" stroke-width="2" fill="none"/><path d="M12 11v5" stroke="currentColor" stroke-width="2" stroke-linecap="round"/><circle cx="12" cy="8" r="1.2" fill="currentColor"/>',
      search: '<circle cx="10.5" cy="10.5" r="6" stroke="currentColor" stroke-width="2" fill="none"/><path d="M15 15l5 5" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
      pin: '<path d="M9 4h6l-1 6 3 3H7l3-3z" fill="currentColor"/><path d="M12 13v7" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
      check: '<path d="M4 12l5 5L20 7" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/>',
      expand: '<path d="M4 9V4h5M20 15v5h-5M15 4h5v5M9 20H4v-5" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/>',
      back: '<path d="M15 5l-7 7 7 7" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/>',
      cols: '<rect x="3" y="4" width="18" height="16" rx="2" stroke="currentColor" stroke-width="2" fill="none"/><path d="M9 4v16" stroke="currentColor" stroke-width="2"/>',
      chevL: '<path d="M11 7l-5 5 5 5M18 7l-5 5 5 5" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/>',
      chevR: '<path d="M13 7l5 5-5 5M6 7l5 5-5 5" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/>',
      chevUp: '<path d="M6 14l6-6 6 6" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/>',
      chevDown: '<path d="M6 10l6 6 6-6" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/>',
      refresh: '<path d="M20 12a8 8 0 1 1-3-6.3M20 4v5h-5" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/>',
      settings: '<circle cx="12" cy="12" r="3" stroke="currentColor" stroke-width="2" fill="none"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M19.1 4.9L17 7M7 17l-2.1 2.1" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
      external: '<rect x="4" y="10" width="10" height="10" rx="2" stroke="currentColor" stroke-width="2" fill="none"/><path d="M10 4h10v10M20 4l-8 8" stroke="currentColor" stroke-width="2" fill="none" stroke-linecap="round" stroke-linejoin="round"/>',
      close: '<path d="M6 6l12 12M18 6L6 18" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
      hdd: '<rect x="3" y="4" width="18" height="7" rx="2" stroke="currentColor" stroke-width="1.8" fill="none"/><rect x="3" y="13" width="18" height="7" rx="2" stroke="currentColor" stroke-width="1.8" fill="none"/><circle cx="7" cy="7.5" r="1.1" fill="currentColor"/><circle cx="7" cy="16.5" r="1.1" fill="currentColor"/>',
    };
    const ic = (name, size = 18, color = null) =>
      h("span", {
        style: { display: "inline-flex", verticalAlign: "middle", color: color || "inherit" },
        dangerouslySetInnerHTML: {
          __html: `<svg width="${size}" height="${size}" viewBox="0 0 24 24">${ICONS[name] || ""}</svg>`,
        },
      });

    const CSS = `
      .tgv-root { display: grid; grid-template-columns: 64px 340px 1fr; height: 100%; min-height: 0;
        background: var(--dsw-alias-bg-base, #0e1621); color: var(--dsw-alias-label-primary, #f5f5f5); font-size: 14px; position: relative; }
      .tgv-root * { box-sizing: border-box; }
      .tgv-root.tgv-collapsed { grid-template-columns: 64px 0 1fr; }
      .tgv-root.tgv-collapsed .tgv-list { display: none; }
      /* display:none 会把 list 移出 grid 流,会话区得显式占回第三轨 */
      .tgv-root.tgv-collapsed .tgv-view { grid-column: 3; }
      .tgv-list { position: relative; }
      .tgv-edge { position: absolute; top: 0; bottom: 0; right: 0; width: 22px; display: flex; align-items: center; justify-content: center; cursor: pointer; color: var(--dsw-alias-label-secondary, #708499); z-index: 3; background: transparent; border: none; }
      .tgv-edge:hover { background: var(--dsw-alias-bg-layer-2, #202b36); color: var(--dsw-alias-label-primary, #f5f5f5); }
      .tgv-edge-expand { position: absolute; left: 0; top: 0; bottom: 0; right: auto; }
      .tgv-fab { position: absolute; left: 10px; bottom: 44px; z-index: 6; width: 32px; height: 32px; border-radius: 50%; background: var(--dsw-alias-bg-layer-2, #202b36); border: 1px solid var(--dsw-alias-border-l1, #2c3547); color: var(--dsw-alias-label-primary, #f5f5f5); display: flex; align-items: center; justify-content: center; cursor: pointer; }
      .tgv-fab:hover { background: var(--dsw-alias-bg-layer-1, #141d27); }
      .tgv-root { position: relative; }
      .tgv-dlpanel { position: absolute; inset: 0; z-index: 40; background: var(--dsw-alias-bg-base, #0e1621); display: flex; flex-direction: column; }
      .tgv-dltop { display: flex; align-items: center; gap: 10px; padding: 14px 16px 10px; }
      .tgv-dltitle { font-size: 16px; font-weight: 700; color: var(--dsw-alias-label-primary, #f5f5f5); }
      .tgv-dlcount { font-size: 12px; color: var(--dsw-alias-label-secondary, #708499); }
      .tgv-dlgrow { flex: 1; }
      .tgv-bbadge { flex: none; font-size: 11px; line-height: 16px; padding: 0 6px; border-radius: 4px; background: rgba(240, 83, 83, 0.16); color: #f05353; margin-left: 6px; vertical-align: middle; white-space: nowrap; }
      .tgv-tcache { margin-left: 6px; font-size: 10px; color: var(--dsw-alias-state-success-primary, #5fb46a); flex: none; }
      .tgv-tcache.off { color: var(--dsw-alias-label-tertiary, #5c6672); }
      .tgv-xbtn { flex: none; width: 26px; height: 26px; border-radius: 6px; background: transparent; border: none; color: var(--dsw-alias-label-secondary, #708499); font-size: 14px; line-height: 26px; cursor: pointer; padding: 0; }
      .tgv-xbtn:hover { background: rgba(255, 255, 255, 0.08); color: #fff; }
      .tgv-ctxmenu { position: fixed; z-index: 90; min-width: 168px; background: var(--dsw-alias-bg-layer-2, #222e3a); border: 1px solid var(--dsw-alias-border-l1, #101921); border-radius: 8px; padding: 4px; box-shadow: 0 8px 24px rgba(0, 0, 0, 0.4); }
      .tgv-ctxitem { padding: 7px 10px; border-radius: 6px; cursor: pointer; font-size: 13px; color: var(--dsw-alias-label-primary, #f5f5f5); }
      .tgv-ctxitem:hover { background: rgba(255, 255, 255, 0.08); }
      .tgv-ctxitem.dis { color: var(--dsw-alias-label-tertiary, #5c6672); cursor: default; }
      .tgv-ctxitem.dis:hover { background: transparent; }
      .tgv-qdrawer { position: absolute; top: 0; right: 0; bottom: 0; width: 360px; background: var(--dsw-alias-bg-layer-1, #17212b); border-left: 1px solid var(--dsw-alias-border-l1, #101921); display: flex; flex-direction: column; z-index: 8; }
      .tgv-qhead { display: flex; align-items: center; gap: 8px; padding: 10px 12px; border-bottom: 1px solid var(--dsw-alias-border-l1, #101921); flex: none; }
      .tgv-qstate { font-size: 11px; padding: 2px 8px; border-radius: 10px; white-space: nowrap; }
      .tgv-qstate.run { background: rgba(95, 180, 106, 0.16); color: #5fb46a; }
      .tgv-qstate.pause { background: rgba(230, 162, 60, 0.16); color: #e6a23c; }
      .tgv-qstate.stop { background: rgba(140, 150, 160, 0.16); color: #8c96a0; }
      .tgv-qstate.stall { background: rgba(240, 83, 83, 0.16); color: #f05353; }
      .tgv-qbtn { padding: 4px 10px; border-radius: 6px; border: 1px solid var(--dsw-alias-border-l1, #101921); background: transparent; color: var(--dsw-alias-label-primary, #f5f5f5); font-size: 12px; cursor: pointer; }
      .tgv-qbtn:hover { background: rgba(255, 255, 255, 0.08); }
      .tgv-qlist { flex: 1; overflow-y: auto; padding: 8px; display: flex; flex-direction: column; gap: 8px; }
      .tgv-qitem { border: 1px solid var(--dsw-alias-border-l1, #101921); border-radius: 8px; padding: 8px 10px; background: var(--dsw-alias-bg-layer-2, #1c2733); }
      .tgv-qrow1 { display: flex; align-items: center; gap: 6px; }
      .tgv-qdot { width: 8px; height: 8px; border-radius: 50%; flex: none; }
      .tgv-qdot.pending { background: #8c96a0; }
      .tgv-qdot.running { background: #4a9eff; }
      .tgv-qdot.done { background: #5fb46a; }
      .tgv-qdot.failed { background: #f05353; }
      .tgv-qdot.cancelled { background: #5c6672; }
      .tgv-qdot.skipped { background: #d9a13f; }
      .tgv-qt { font-weight: 600; font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
      .tgv-qscope { font-size: 11px; color: var(--dsw-alias-label-secondary, #708499); white-space: nowrap; }
      .tgv-qprog { font-size: 11px; color: var(--dsw-alias-label-secondary, #708499); margin-top: 4px; }
      .tgv-qerr { font-size: 11px; color: #f05353; margin-top: 4px; }
      .tgv-qacts { display: flex; gap: 6px; margin-top: 6px; flex-wrap: wrap; align-items: center; }
      .tgv-qacts { justify-content: flex-end; gap: 4px; margin-top: 8px; }
      .tgv-qact { padding: 3px 9px; border-radius: 6px; border: 1px solid var(--dsw-alias-border-l1, #101921); background: transparent; color: var(--dsw-alias-label-secondary, #708499); font-size: 11px; cursor: pointer; }
      .tgv-qact:hover { background: rgba(255, 255, 255, 0.08); color: #f5f5f5; }
      .tgv-qact.danger:hover { color: #f05353; border-color: rgba(240, 83, 83, 0.4); }
      .tgv-qset { display: flex; align-items: center; gap: 6px; margin-left: auto; }
      .tgv-qset input { width: 56px; background: transparent; color: inherit; border: 1px solid var(--dsw-alias-border-l1, #101921); border-radius: 4px; padding: 2px 6px; }
      .tgv-qlog { flex: none; height: 150px; overflow-y: auto; padding: 6px 10px; font-family: Consolas, monospace; font-size: 11px; line-height: 1.5; color: var(--dsw-alias-label-secondary, #708499); border-top: 1px solid var(--dsw-alias-border-l1, #101921); background: rgba(0, 0, 0, 0.18); }
      .tgv-qlog div { white-space: pre-wrap; word-break: break-all; }
      .tgv-qfoot { padding: 8px 12px; border-top: 1px solid var(--dsw-alias-border-l1, #101921); display: flex; gap: 6px; flex-wrap: wrap; align-items: center; flex: none; }
      .tgv-chipsf { display: flex; gap: 6px; padding: 0 12px 8px; flex-wrap: wrap; }
      .tgv-chipf { padding: 3px 10px; border-radius: 12px; border: 1px solid var(--dsw-alias-border-l1, #101921); font-size: 12px; cursor: pointer; color: var(--dsw-alias-label-secondary, #708499); }
      .tgv-chipf.on { background: rgba(74, 158, 255, 0.16); color: #4a9eff; border-color: rgba(74, 158, 255, 0.4); }
      .tgv-dlsearch { width: 150px; background: transparent; color: inherit; border: 1px solid var(--dsw-alias-border-l1, #101921); border-radius: 6px; padding: 3px 8px; font-size: 12px; }
      .tgv-dldirrow { display: flex; gap: 8px; align-items: center; padding: 0 16px 10px; }
      .tgv-dllabel { font-size: 12px; color: var(--dsw-alias-label-secondary, #708499); flex: none; }
      .tgv-dldir { flex: 1; min-width: 0; background: var(--dsw-alias-bg-layer-1, #17212b); border: 1px solid var(--dsw-alias-border-l1, #22303c); border-radius: 8px; color: var(--dsw-alias-label-primary, #f5f5f5); padding: 7px 10px; font-size: 13px; outline: none; }
      .tgv-dldir:focus { border-color: var(--dsw-alias-brand-primary, #2aabee); }
      .tgv-dlrecents { display: flex; gap: 6px; padding: 0 16px 10px; flex-wrap: wrap; }
      .tgv-dllist { flex: 1; overflow-y: auto; padding: 4px 16px 16px; }
      .tgv-dlgrid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
      @media (min-width: 1100px) { .tgv-dlgrid { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
      @media (min-width: 1600px) { .tgv-dlgrid { grid-template-columns: repeat(4, minmax(0, 1fr)); } }
      @media (min-width: 2100px) { .tgv-dlgrid { grid-template-columns: repeat(5, minmax(0, 1fr)); } }
      .tgv-dlsection { margin: 18px 0 10px; font-size: 14px; font-weight: 700; color: var(--dsw-alias-label-primary, #f5f5f5); }
      .tgv-dlrow { background: var(--dsw-alias-bg-layer-1, #17212b); border: 1px solid var(--dsw-alias-border-l1, #1b2735); border-radius: 12px; overflow: hidden; display: flex; flex-direction: column; }
      .tgv-dlthumbwrap { position: relative; background: #0b141d; aspect-ratio: 16 / 9; flex: none; }
      .tgv-dlthumb { position: absolute; inset: 0; width: 100%; height: 100%; border-radius: 0; object-fit: cover; background: #0b141d; }
      .tgv-dlthumbwrap .tgv-dlpill { position: absolute; top: 8px; right: 8px; z-index: 2; box-shadow: 0 1px 4px rgba(0,0,0,.5); }
      .tgv-dldur { position: absolute; right: 8px; bottom: 8px; z-index: 2; background: rgba(0,0,0,.65); color: #fff; font-size: 11px; border-radius: 5px; padding: 2px 6px; }
      .tgv-dlbody { padding: 10px 12px 12px; display: flex; flex-direction: column; gap: 4px; flex: 1; }
      .tgv-dlinfo { min-width: 0; }
      .tgv-dlsrc { color: var(--dsw-alias-label-secondary, #708499); font-size: 11px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .tgv-dlname { font-size: 13px; line-height: 1.35; color: var(--dsw-alias-label-primary, #f5f5f5); display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; word-break: break-all; }
      .tgv-dlpct { font-size: 11px; color: var(--dsw-alias-label-secondary, #708499); flex: none; }
      /* 状态胶囊:语义色固定,任何主题下都可读,不吃主题 bg/brand(你主题的品牌色偏白会白底白字) */
      .tgv-dlpill { flex: none; font-size: 11px; border-radius: 999px; padding: 2px 8px; }
      .tgv-dlpill.q { background: rgba(125, 139, 157, 0.28); color: #c6d2df; }
      .tgv-dlpill.d { background: #2aabee; color: #fff; }
      .tgv-dlpill.ok { background: #3f9e6e; color: #fff; }
      .tgv-dlpill.err { background: #f05353; color: #fff; }
      .tgv-dlmeta { font-size: 12px; color: var(--dsw-alias-label-secondary, #708499); margin-top: 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .tgv-dlbar { height: 6px; border-radius: 3px; background: var(--dsw-alias-bg-layer-2, #202b36); overflow: hidden; margin-top: 10px; }
      .tgv-dlfill { height: 100%; background: var(--dsw-alias-brand-primary, #2aabee); transition: width .3s; }
      .tgv-dlacts { display: flex; gap: 6px; margin-top: auto; padding-top: 10px; flex-wrap: wrap; }
      .tgv-dlact { background: var(--dsw-alias-bg-layer-2, #202b36); border: none; border-radius: 6px; color: var(--dsw-alias-label-primary, #f5f5f5); font-size: 12px; padding: 4px 10px; cursor: pointer; }
      .tgv-dlact:hover { background: var(--dsw-alias-bg-layer-1, #141d27); }
      .tgv-dlact:disabled { opacity: 0.4; cursor: default; }
      .tgv-pfpill { font-size: 11px; color: var(--dsw-alias-label-secondary, #708499); background: var(--dsw-alias-bg-layer-2, #202b36); border-radius: 8px; padding: 2px 8px; align-self: center; white-space: nowrap; }
      .tgv-dlempty { margin: 40px auto; text-align: center; color: var(--dsw-alias-label-secondary, #708499); font-size: 13px; }
      .tgv-dlbadge { position: absolute; top: 2px; right: 2px; min-width: 14px; height: 14px; border-radius: 7px; background: #f05353; color: #fff; font-size: 10px; line-height: 14px; text-align: center; padding: 0 3px; }
      .tgv-rail { border-right: 1px solid var(--dsw-alias-border-l1, #101921); display: flex; flex-direction: column; align-items: center; padding: 8px 0; gap: 4px; overflow-y: auto; }
      .tgv-rail-item { width: 56px; padding: 8px 0 6px; border-radius: 8px; text-align: center; cursor: pointer; position: relative; flex: none; }
      .tgv-rail-item:hover { background: var(--dsw-alias-bg-layer-2, #202b36); }
      .tgv-rail-item .dot { position: absolute; top: 2px; right: 6px; background: #f05353; color: #fff; font-size: 10px; border-radius: 8px; padding: 0 5px; }
      .tgv-rail-item .nm { font-size: 11px; margin-top: 2px; }
      .tgv-rail-grow { flex: 1 1 auto; }
      .tgv-list { border-right: 1px solid var(--dsw-alias-border-l1, #101921); display: flex; flex-direction: column; min-height: 0; }
      .tgv-search { padding: 10px; border-bottom: 1px solid var(--dsw-alias-border-l1, #101921); }
      .tgv-search input { width: 100%; background: var(--dsw-alias-bg-layer-1, #0e1621); border: 1px solid var(--dsw-alias-border-l1, #22303c); border-radius: 8px; color: var(--dsw-alias-label-primary, #f5f5f5); padding: 8px 12px; outline: none; }
      .tgv-search input:focus { border-color: var(--dsw-alias-brand-primary, #2aabee); }
      .tgv-folders { display: flex; gap: 6px; padding: 8px 10px; overflow-x: auto; flex: none; }
      .tgv-folders::-webkit-scrollbar { height: 6px; }
      .tgv-folders::-webkit-scrollbar-thumb { background: var(--dsw-alias-bg-layer-2, #202b36); border-radius: 3px; }
      .tgv-fchip { display: flex; align-items: center; gap: 6px; padding: 5px 10px; border-radius: 14px; background: transparent; color: var(--dsw-alias-label-secondary, #708499); cursor: pointer; font-size: 13px; white-space: nowrap; flex: none; }
      .tgv-fchip:hover { background: var(--dsw-alias-bg-layer-1, #141d27); }
      .tgv-fchip.on { background: var(--dsw-alias-bg-layer-2, #1b2836); color: var(--dsw-alias-label-primary, #f5f5f5); }
      .tgv-fcount { background: var(--dsw-alias-bg-layer-2, #222e3a); color: var(--dsw-alias-label-secondary, #9aa6bd); border-radius: 10px; font-size: 11px; padding: 0 6px; }
      .tgv-fchip.on .tgv-fcount { background: var(--dsw-alias-bg-base, #0e1621); color: var(--dsw-alias-label-primary, #f5f5f5); }
      .tgv-chats { flex: 1; overflow-y: auto; min-height: 0; }
      .tgv-chat { display: flex; gap: 10px; padding: 9px 10px; cursor: pointer; border-left: 2px solid transparent; }
      .tgv-chat:hover { background: var(--dsw-alias-bg-layer-1, #141d27); }
      .tgv-chat.on { background: var(--dsw-alias-bg-layer-2, #1b2836); border-left-color: var(--dsw-alias-brand-primary, #2aabee); }
      .tgv-ava { width: 54px; height: 54px; border-radius: 8px; flex: none; display: flex; align-items: center; justify-content: center; font-size: 18px; font-weight: 600; color: #fff; position: relative; overflow: hidden; }
      .tgv-ava img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
      .tgv-ava-round { border-radius: 50%; }
      .tgv-cbar { margin: 8px -10px -6px; padding: 10px 12px; color: var(--dsw-alias-brand-primary, #2aabee); cursor: pointer; display: flex; gap: 8px; align-items: center; font-size: 13px; border-top: 1px solid var(--dsw-alias-border-l1, #1b2735); border-radius: 0 0 11px 11px; user-select: none; }
      .tgv-cbar:hover { background: var(--dsw-alias-bg-layer-2, #1c2733); }
      .tgv-cbar .grow { flex: 1; }
      .tgv-cbar .arr { display: inline-flex; color: var(--dsw-alias-label-secondary, #708499); }
      .tgv-lp { margin-top: 8px; border: 1px solid var(--dsw-alias-border-l1, #1b2735); border-left: 3px solid #e05a63; border-radius: 8px; padding: 8px 10px; background: var(--dsw-alias-bg-layer-1, #141d27); }
      .tgv-lp-hd { font-size: 12px; color: var(--dsw-alias-label-secondary, #708499); margin-bottom: 4px; }
      .tgv-lp-tx { font-size: 13px; white-space: pre-wrap; word-break: break-word; margin-bottom: 6px; max-height: 150px; overflow: hidden; }
      .tgv-lp-load { color: var(--dsw-alias-label-secondary, #708499); font-size: 12px; }
      /* 相册:瀑布流列布局,按原始比例完整显示(竖图竖放、横图横放) */
      .tgv-album { column-gap: 2px; border-radius: 8px; }
      .tgv-album { content-visibility: auto; contain-intrinsic-size: auto 320px; }
      .tgv-album .cell { break-inside: avoid; margin-bottom: 2px; position: relative; overflow: hidden; cursor: pointer; background: var(--dsw-alias-bg-layer-2, #1a242e); border-radius: 4px; }
      .tgv-album .cell img { width: 100%; height: auto; display: block; }
      .tgv-album .cell .play { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; pointer-events: none; }
      .tgv-album .cell .play span { width: 40px; height: 40px; border-radius: 50%; background: rgba(0, 0, 0, 0.45); display: flex; align-items: center; justify-content: center; color: #fff; }
      .tgv-chat .mid { flex: 1; min-width: 0; }
      .tgv-chat .row1 { display: flex; align-items: baseline; gap: 6px; }
      .tgv-chat .nm { flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-weight: 500; }
      .tgv-chat .tm { color: var(--dsw-alias-label-secondary, #708499); font-size: 11px; flex: none; display: inline-flex; }
      .tgv-chat .row2 { display: flex; align-items: center; gap: 6px; color: var(--dsw-alias-label-secondary, #708499); font-size: 12px; }
      .tgv-chat .pv { flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .tgv-chat .bd { background: #f05353; color: #fff; border-radius: 10px; font-size: 11px; padding: 0 6px; flex: none; }
      .tgv-view { display: flex; flex-direction: column; min-width: 0; min-height: 0; position: relative; }
      .tgv-vhead { display: flex; align-items: center; gap: 10px; padding: 10px 14px; border-bottom: 1px solid var(--dsw-alias-border-l1, #101921); flex: none; }
      .tgv-vhead .nm { font-weight: 600; }
      .tgv-vhead .sub { color: var(--dsw-alias-label-secondary, #708499); font-size: 12px; }
      .tgv-grow { flex: 1; }
      .tgv-iconbtn { width: 34px; height: 34px; border-radius: 8px; display: flex; align-items: center; justify-content: center; cursor: pointer; color: var(--dsw-alias-label-secondary, #708499); border: none; background: none; }
      .tgv-iconbtn:hover { background: var(--dsw-alias-bg-layer-1, #141d27); color: var(--dsw-alias-label-primary, #f5f5f5); }
      .tgv-msgs { flex: 1; overflow-y: auto; min-height: 0; padding: 12px 16px; display: flex; flex-direction: column; gap: 10px; overflow-anchor: none; }
      .tgv-sep { flex: none; align-self: center; background: var(--dsw-alias-bg-layer-1, rgba(0, 0, 0, 0.35)); border-radius: 10px; padding: 2px 10px; font-size: 11px; color: var(--dsw-alias-label-secondary, #cfdae6); }
      .tgv-oldload { flex: none; align-self: center; margin: 4px 0; padding: 4px 10px; border-radius: 10px; background: var(--dsw-alias-bg-layer-1, rgba(0, 0, 0, 0.3)); color: var(--dsw-alias-label-secondary, #708499); font-size: 12px; }
      .tgv-msg { flex: none; width: 100%; background: var(--dsw-alias-bg-layer-1, #17212b); border: 1px solid var(--dsw-alias-border-l1, #1b2735); border-radius: 12px; padding: 8px 10px 6px; content-visibility: auto; contain-intrinsic-size: auto 240px; }
      .tgv-msg { position: relative; }
      .tgv-cbadge { display: inline-flex; align-items: center; gap: 3px; flex: none; color: #52a8e8; font-size: 11px; }
      .tgv-cdot { position: absolute; top: 4px; left: 4px; z-index: 3; display: inline-flex; color: #52a8e8; background: rgba(14, 22, 33, 0.72); border-radius: 6px; padding: 2px 3px; pointer-events: none; }
      .tgv-cpulse { animation: tgv-cpulse 1.2s ease-in-out infinite; }
      @keyframes tgv-cpulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.35; } }
      .tgv-meta { display: flex; justify-content: flex-end; gap: 6px; align-items: center; color: var(--dsw-alias-label-secondary, #708499); font-size: 11px; margin-top: 4px; }
      .tgv-read { display: inline-flex; align-items: center; color: #64b04e; }
      .tgv-cap { margin-top: 4px; white-space: pre-wrap; word-break: break-word; }
      .tgv-quote { margin-bottom: 6px; border-left: 2px solid var(--dsw-alias-brand-primary, #6c7bff); background: var(--dsw-alias-bg-layer-2, rgba(108, 123, 255, 0.08)); border-radius: 6px; padding: 8px 10px; color: var(--dsw-alias-label-secondary, #b9c4d6); font-size: 13px; }
      /* 媒体框:撑满气泡宽度,高度随视口自适应 */
      .tgv-media { width: 100%; position: relative; }
      .tgv-vcard { position: relative; width: 100%; aspect-ratio: 9/16; max-height: 70vh; border-radius: 8px; overflow: hidden; cursor: pointer; background: #000; border: 1px solid var(--dsw-alias-border-l1, #22303c); }
      .tgv-vcard img { width: 100%; height: 100%; object-fit: contain; display: block; }
      .tgv-vcard .dur { position: absolute; top: 8px; left: 8px; background: rgba(0, 0, 0, 0.65); border-radius: 10px; padding: 1px 8px; font-size: 12px; }
      .tgv-dur { position: absolute; top: 6px; left: 6px; background: rgba(0, 0, 0, 0.65); border-radius: 10px; padding: 1px 8px; font-size: 12px; color: #fff; z-index: 2; pointer-events: none; }
      .tgv-vcard .play { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; }
      .tgv-vcard .play span { width: 54px; height: 54px; border-radius: 50%; background: rgba(0, 0, 0, 0.45); display: flex; align-items: center; justify-content: center; color: #fff; }
      .tgv-corner { position: absolute; top: 8px; right: 8px; display: flex; gap: 6px; z-index: 2; }
      .tgv-corner button { background: rgba(0, 0, 0, 0.55); border: none; border-radius: 8px; padding: 6px; cursor: pointer; color: #fff; display: inline-flex; }
      .tgv-corner button:hover { background: rgba(0, 0, 0, 0.75); }
      .tgv-dlbtn { position: absolute; right: 8px; bottom: 8px; background: rgba(0, 0, 0, 0.55); color: #fff; border: none; border-radius: 8px; padding: 6px; cursor: pointer; display: inline-flex; align-items: center; z-index: 2; }
      .tgv-dlbtn:hover { background: rgba(0, 0, 0, 0.75); }
      .tgv-local { position: absolute; left: 8px; bottom: 8px; background: #3f9e6e; color: #fff; border-radius: 8px; padding: 2px 8px; font-size: 11px; display: inline-flex; align-items: center; gap: 4px; z-index: 2; pointer-events: none; }
      .tgv-player video { width: 100%; max-height: 70vh; object-fit: contain; background: #000; border-radius: 8px; display: block; }
      .tgv-photo { border-radius: 8px; overflow: hidden; display: block; cursor: pointer; border: 1px solid var(--dsw-alias-border-l1, #22303c); width: 100%; }
      .tgv-photo img { display: block; width: 100%; height: auto; max-height: 70vh; object-fit: contain; background: var(--dsw-alias-bg-layer-2, #1a242e); }
      .tgv-photo .ph { width: 100%; height: 40vh; display: flex; align-items: center; justify-content: center; color: var(--dsw-alias-label-secondary, #708499); }
      .tgv-file { display: flex; gap: 10px; align-items: center; background: var(--dsw-alias-bg-layer-2, #17212b); border: 1px solid var(--dsw-alias-border-l1, #22303c); border-radius: 8px; padding: 10px 12px; cursor: pointer; width: 100%; }
      .tgv-file .fi { width: 42px; height: 42px; border-radius: 50%; background: #2aabee; display: flex; align-items: center; justify-content: center; color: #fff; flex: none; }
      .tgv-more { flex: none; align-self: center; background: var(--dsw-alias-bg-layer-1, #17212b); color: var(--dsw-alias-brand-primary, #2aabee); border: 1px solid var(--dsw-alias-border-l1, #22303c); border-radius: 8px; padding: 6px 16px; cursor: pointer; }
      .tgv-notice { text-align: center; color: var(--dsw-alias-label-secondary, #708499); font-size: 12px; padding: 10px; flex: none; }
      .tgv-body { flex: 1; display: flex; min-height: 0; min-width: 0; }
      .tgv-right { flex: 1; display: flex; flex-direction: column; min-width: 0; min-height: 0; position: relative; }
      .tgv-sbtns { position: absolute; right: 20px; bottom: 24px; display: flex; flex-direction: column; gap: 8px; z-index: 5; }
      .tgv-sbtn { width: 38px; height: 38px; border-radius: 50%; border: 1px solid var(--dsw-alias-border-l1, #22303c); background: var(--dsw-alias-bg-layer-1, #17212b); color: var(--dsw-alias-label-secondary, #708499); cursor: pointer; display: flex; align-items: center; justify-content: center; box-shadow: 0 4px 14px rgba(0, 0, 0, 0.35); }
      .tgv-sbtn:hover { color: var(--dsw-alias-label-primary, #f5f5f5); background: var(--dsw-alias-bg-layer-2, #202b36); }
      .tgv-vtopics { width: 180px; flex: none; border-right: 1px solid var(--dsw-alias-border-l1, #101921); overflow-y: auto; padding: 8px 6px; display: flex; flex-direction: column; gap: 2px; }
      .tgv-vtopic { flex: none; padding: 8px 10px; border-radius: 8px; cursor: pointer; font-size: 13px; line-height: 18px; color: var(--dsw-alias-label-secondary, #708499); display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; border-left: 2px solid transparent; }
      .tgv-vtopic:hover { background: var(--dsw-alias-bg-layer-1, #141d27); }
      .tgv-vtopic.on { background: var(--dsw-alias-bg-layer-2, #1b2836); color: var(--dsw-alias-label-primary, #f5f5f5); border-left-color: var(--dsw-alias-brand-primary, #2aabee); }
      .tgv-chips { display: flex; gap: 6px; overflow-x: auto; padding: 8px 12px; border-bottom: 1px solid var(--dsw-alias-border-l1, #101921); flex: none; }
      .tgv-chips::-webkit-scrollbar { height: 6px; }
      .tgv-chips::-webkit-scrollbar-thumb { background: var(--dsw-alias-bg-layer-2, #202b36); border-radius: 3px; }
      .tgv-chip { padding: 4px 10px; border-radius: 14px; background: var(--dsw-alias-bg-layer-1, #17212b); color: var(--dsw-alias-label-secondary, #708499); cursor: pointer; font-size: 12px; white-space: nowrap; flex: none; border: 1px solid transparent; }
      .tgv-chip:hover { background: var(--dsw-alias-bg-layer-2, #202b36); }
      .tgv-chip.on { background: var(--dsw-alias-bg-layer-2, #1b2836); color: var(--dsw-alias-label-primary, #f5f5f5); border-color: var(--dsw-alias-brand-primary, #2aabee); }
      .tgv-drawer { position: absolute; top: 0; right: 0; bottom: 0; width: 300px; background: var(--dsw-alias-bg-layer-1, #17212b); border-left: 1px solid var(--dsw-alias-border-l1, #101921); padding: 18px; display: flex; flex-direction: column; gap: 12px; z-index: 5; }
      .tgv-drawer .ava { width: 84px; height: 84px; border-radius: 50%; margin: 0 auto; font-size: 26px; }
      .tgv-drawer .nm { text-align: center; font-weight: 600; }
      .tgv-kv { display: flex; justify-content: space-between; color: var(--dsw-alias-label-secondary, #708499); font-size: 13px; border-bottom: 1px solid var(--dsw-alias-border-l1, #101921); padding: 8px 0; }
      .tgv-kv b { color: var(--dsw-alias-label-primary, #f5f5f5); font-weight: 500; }
      /* 查看器遮罩:固定深色半透明——浮在任意主题上都成立,也不吃会解析成灰板的 bg-overlay */
      .tgv-modal { position: fixed; inset: 0; background: rgba(8, 11, 16, 0.92); z-index: 50; display: flex; align-items: center; justify-content: center; }
      .tgv-modal .inner { max-width: 92vw; max-height: 92vh; display: flex; flex-direction: column; gap: 10px; align-items: center; }
      .tgv-modal img, .tgv-modal video { max-width: 92vw; max-height: 84vh; border-radius: 10px; box-shadow: 0 14px 44px rgba(0, 0, 0, 0.55); }
      .tgv-modal audio { width: min(560px, 80vw); }
      .tgv-modal .bar { display: flex; gap: 10px; align-items: center; color: #cfdae6; }
      .tgv-modal .stage { position: relative; display: flex; align-items: center; justify-content: center; }
      /* X 默认隐藏,鼠标移到媒体右上角的感应区才浮现——不挡画面,也避开窗口控制键 */
      .tgv-modal .xhover { position: absolute; top: 0; right: 0; padding: 10px; display: flex; justify-content: flex-end; align-items: flex-start; }
      .tgv-modal .xclose { width: 34px; height: 34px; border-radius: 50%; border: none; background: rgba(0, 0, 0, 0.55); color: #fff; cursor: pointer; display: flex; align-items: center; justify-content: center; opacity: 0; pointer-events: none; transition: opacity 0.15s ease; }
      .tgv-modal .xhover:hover .xclose { opacity: 1; pointer-events: auto; }
      .tgv-modal .xclose:hover { background: rgba(0, 0, 0, 0.75); }
      .tgv-toast { position: fixed; left: 50%; bottom: 26px; transform: translateX(-50%); background: var(--dsw-alias-bg-layer-2, #222e3a); border: 1px solid var(--dsw-alias-border-l1, #101921); color: var(--dsw-alias-label-primary, #f5f5f5); padding: 9px 16px; border-radius: 8px; z-index: 60; }
      .tgv-empty { flex: 1; display: flex; align-items: center; justify-content: center; color: var(--dsw-alias-label-secondary, #708499); }
      .tgv-err { color: var(--dsw-alias-state-error-primary, #f05353); padding: 12px; }
      /* 加载转圈:圆环 + 旋转动画,颜色跟随主题语义灰 */
      .tgv-spin { flex: none; width: 14px; height: 14px; border-radius: 50%; border: 2px solid var(--dsw-alias-label-secondary, #708499); border-top-color: transparent; display: inline-block; animation: tgv-spin-rot 0.8s linear infinite; }
      @keyframes tgv-spin-rot { to { transform: rotate(360deg); } }
    `;

    const getJson = async (path) => {
      const r = await fetch(API + path);
      if (!r.ok) throw new Error(path + " -> " + r.status);
      return r.json();
    };
    const postJson = async (path, body) => {
      const r = await fetch(API + path, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!r.ok) throw new Error(path + " -> " + r.status);
      return r.json();
    };

    const fmtDur = (s) => {
      if (!s) return "";
      const m = Math.floor(s / 60);
      const ss = Math.floor(s % 60);
      return m + ":" + String(ss).padStart(2, "0");
    };
    const fmtSize = (b) =>
      !b ? "" : b > 1048576 ? (b / 1048576).toFixed(1) + " MB" : Math.round(b / 1024) + " KB";
    // 引用块占位标签:有文字用文字,没文字按媒体类型给官方同款占位
    const quoteKindLabel = (q) => {
      const mime = q.mime || "";
      if (mime.startsWith("video/")) return "[视频]";
      if (mime.startsWith("image/")) return "[图片]";
      if (mime.startsWith("audio/")) return "[音频]";
      if (q.kind === "MessageMediaPhoto") return "[图片]";
      if (q.kind === "MessageMediaVideo") return "[视频]";
      if (q.kind === "MessageMediaDocument") return "[文件]";
      if (q.kind === "MessageMediaWebPage") return "[链接]";
      return "[媒体]";
    };
    const fmtListTime = (iso) => {
      if (!iso) return "";
      const d = new Date(iso);
      const now = new Date();
      return d.toDateString() === now.toDateString()
        ? d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })
        : d.toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" });
    };
    const fmtSep = (iso) =>
      new Date(iso).toLocaleDateString("zh-CN", { year: "numeric", month: "long", day: "numeric" });

    /** 正文裸链接渲染成可点 <a>（fidelity 遗留项） */
    const URL_RE = /(https?:\/\/[^\s<>"')]+)/g;
    const linkify = (s) => {
      if (!s) return [s];
      const out = [];
      let last = 0;
      const str = String(s);
      str.replace(URL_RE, (m, url, idx) => {
        if (idx > last) out.push(str.slice(last, idx));
        out.push(
          h(
            "a",
            { href: url, target: "_blank", rel: "noreferrer", style: { color: "var(--dsw-alias-brand-primary, #2aabee)" } },
            url
          )
        );
        last = idx + url.length;
        return m;
      });
      if (last < str.length) out.push(str.slice(last));
      return out;
    };

    const mediaKind = (m) => {
      const md = m.media;
      if (!md) return null;
      const k = md.kind;
      if (k === "MessageMediaVideo") return "video";
      if (k === "MessageMediaPhoto") return "image";
      if (k === "MessageMediaDocument") {
        const mime = md.mime || "";
        if (mime.startsWith("video/")) return "video";
        if (mime.startsWith("audio/")) return "audio";
        if (mime.startsWith("image/")) return "image";
        return "file";
      }
      // 链接预览（"评论区观看"类评论多为 t.me 链接）：不渲染文件卡，链接文字已可点
      if (k === "MessageMediaWebPage") return null;
      return "file";
    };

    const PanelIcon = () => ic("chat", 22);

    /** 头像：频道/群资料图优先，加载失败回退色块首字 */
    const Ava = ({ id, color, ch, size = 54, round = false }) =>
      h(
        "div",
        {
          className: "tgv-ava" + (round ? " tgv-ava-round" : ""),
          style: { background: color, width: size, height: size },
        },
        h("span", null, ch),
        id
          ? h("img", {
              src: API + "/avatar?id=" + id,
              loading: "lazy",
              alt: "",
              onError: (e) => {
                e.target.style.display = "none";
              },
            })
          : null
      );

    /* ---------------- 媒体组件（统一 320 宽） ---------------- */
    const VideoCard = ({ m, chatId, dl, dlPath, onDownload, onExpand, onPlayVlc }) => {
      const [playing, setPlaying] = useState(false);
      const st = dl[m.id];
      const stream = dlPath
        ? API + "/file?path=" + encodeURIComponent(dlPath)
        : API + "/stream?chat=" + chatId + "&id=" + m.id;
      if (playing) {
        return h(
          "div",
          { className: "tgv-media" },
          h(
            "div",
            { className: "tgv-corner" },
            h("button", { title: "弹出全屏播放", onClick: () => onExpand(m) }, ic("expand", 14, "#fff")),
            h("button", { title: "用 VLC 播放", onClick: () => onPlayVlc(m) }, ic("external", 14, "#fff"))
          ),
          h(
            "div",
            { className: "tgv-player" },
            h("video", { src: stream, controls: true, autoPlay: true, preload: "auto" })
          )
        );
      }
      return h(
        "div",
        { className: "tgv-media" },
        h(
          "div",
          { className: "tgv-vcard", onClick: () => setPlaying(true) },
          h("img", {
            src: API + "/thumbimg?chat=" + chatId + "&id=" + m.id,
            loading: "lazy",
            alt: "",
            onError: (e) => {
              e.target.style.display = "none";
            },
          }),
          h("span", { className: "dur" }, fmtDur(m.media && m.media.duration)),
          st === "done" ? h("span", { className: "tgv-local", title: "已下载，播放走本地缓存" }, ic("check", 12, "#fff"), "本地") : null,
          h("div", { className: "play" }, h("span", null, ic("play", 24, "#fff")))
        ),
        h(
          "div",
          { className: "tgv-corner" },
          h("button", { title: "弹出全屏播放", onClick: () => onExpand(m) }, ic("expand", 14, "#fff")),
          h("button", { title: "用 VLC 播放", onClick: () => onPlayVlc(m) }, ic("external", 14, "#fff"))
        ),
        h(
          "button",
          {
            className: "tgv-dlbtn",
            onClick: (e) => {
              e.stopPropagation();
              if (st !== "busy") onDownload(m);
            },
          },
          st === "busy" ? "下载中…" : st === "done" ? ic("check", 14, "#fff") : ic("download", 14, "#fff")
        )
      );
    };

    const PhotoCard = ({ m, chatId, onPlay }) =>
      h(
        "div",
        { className: "tgv-photo", onClick: () => onPlay(m), title: "点击查看" },
        h("img", {
          src: API + "/thumbimg?chat=" + chatId + "&id=" + m.id,
          loading: "lazy",
          alt: "",
          style: {
            aspectRatio:
              m.media && m.media.w && m.media.h
                ? m.media.w + " / " + m.media.h
                : "4 / 3",
            objectFit: "cover",
          },
          onError: (e) => {
            e.target.style.display = "none";
            const ph = e.target.parentNode.querySelector(".ph");
            if (ph) ph.style.display = "flex";
          },
        }),
        h("div", { className: "ph", style: { display: "none" } }, ic("image", 28))
      );

    const FileCard = ({ m, dl, onDownload }) => {
      const st = dl[m.id];
      const meta = m.media || {};
      return h(
        "div",
        { className: "tgv-file", onClick: () => st !== "busy" && onDownload(m) },
        h("div", { className: "fi" }, ic("file", 18, "#fff")),
        h(
          "div",
          null,
          h("div", null, meta.name || "文件"),
          h("div", { style: { color: "var(--dsw-alias-label-secondary, #708499)", fontSize: 12 } },
            fmtSize(meta.size) + (st === "done" ? " · 已下载" : " · 点击下载"))
        )
      );
    };

    /** 相册组合气泡：grouped_id 相同的连续媒体消息拼一张网格（官方版式） */
    const Album = ({ ms, chatId, dl, onExpand, onDownload, srcOf, prevMsg, onThread, wm, onPlayVlc }) => {
      const n = ms.length;
      const [playingId, setPlayingId] = useState(null);
      const sep =
        !prevMsg || new Date(prevMsg.date).toDateString() !== new Date(ms[0].date).toDateString();
      const cap = (ms.find((m) => m.text) || {}).text;
      const last = ms[ms.length - 1];
      const cell = (m) => {
        const isVid = mediaKind(m) === "video";
        const playing = isVid && playingId === m.id;
        return h(
          "div",
          {
            className: "cell",
            key: m.id,
            "data-mid": m.id,
            onClick: () => {
              if (isVid) setPlayingId((p) => (p === m.id ? null : m.id));
              else {
                const imgs = ms.filter((x) => mediaKind(x) === "image");
                onExpand(m, imgs, imgs.indexOf(m));
              }
            },
          },
          playing
            ? h("video", {
                src: srcOf(m, chatId),
                controls: true,
                autoPlay: true,
                preload: "auto",
                style: { width: "100%", display: "block", background: "#000" },
              })
            : h("img", {
                src: API + "/thumbimg?chat=" + chatId + "&id=" + m.id,
                loading: "lazy",
                alt: "",
                style: {
                  // 预留宽高比:视口外的懒加载图加载前高度为 0,
                  // 不预留的话向上 prepend 时 masonry 布局塌陷、滚动补偿失效
                  aspectRatio:
                    m.media && m.media.w && m.media.h
                      ? m.media.w + " / " + m.media.h
                      : "4 / 3",
                  objectFit: "cover",
                },
                onError: (e) => {
                  e.target.style.display = "none";
                },
              }),
          isVid && !playing
            ? h("div", { className: "play" }, h("span", null, ic("play", 20, "#fff")))
            : null,
          isVid && !playing && m.media && m.media.duration
            ? h("span", { className: "tgv-dur" }, fmtDur(m.media.duration))
            : null,
          isVid && !playing && dl[m.id] === "done"
            ? h("span", { className: "tgv-local", title: "已下载，播放走本地缓存" }, ic("check", 12, "#fff"), "本地")
            : null,
          // 相册视频格也挂角标:最大化 + VLC(和单视频卡一致),stopPropagation 别触发格子点击
          isVid
            ? h(
                "div",
                { className: "tgv-corner" },
                h("button", { title: "弹出全屏播放", onClick: (e) => { e.stopPropagation(); onExpand(m); } }, ic("expand", 14, "#fff")),
                h("button", { title: "用 VLC 播放", onClick: (e) => { e.stopPropagation(); onPlayVlc(m); } }, ic("external", 14, "#fff"))
              )
            : null,
          isVid
            ? h(
                "button",
                {
                  className: "tgv-dlbtn",
                  title: "下载",
                  onClick: (e) => {
                    e.stopPropagation();
                    if (dl[m.id] !== "busy") onDownload(m);
                  },
                },
                ic("download", 14, "#fff")
              )
            : null
        );
      };
      const inner = [
        h(
          "div",
          { className: "tgv-album", key: "g", style: { columnCount: n >= 6 ? 3 : 2 } },
          ms.map(cell)
        ),
      ];
      if (cap) inner.push(h("div", { className: "tgv-cap", key: "cap" }, linkify(cap)));
      inner.push(
        h(
          "div",
          { className: "tgv-meta", key: "m" },
          wm && last.id <= wm ? h("span", { className: "tgv-read", title: "已读" }, ic("check", 11)) : null,
          h("span", null, fmtListTime(last.date))
        )
      );
      // 评论入口挂在组内带评论数的那条上（官方版式也是整组显示）
      const withComments = ms.find((m) => m.comments > 0);
      if (withComments && onThread)
        inner.push(
          h(
            "div",
            { className: "tgv-cbar", key: "cb", onClick: () => onThread(withComments) },
            ic("chat", 15),
            h("span", null, withComments.comments + " 条评论"),
            h("span", { className: "grow" }),
            h("span", { className: "arr" }, ic("chevR", 14))
          )
        );
      return h(
        React.Fragment,
        { key: ms[0].id },
        sep ? h("div", { className: "tgv-sep" }, fmtSep(ms[0].date)) : null,
        h("div", { className: "tgv-msg" }, inner)
      );
    };

    /** t.me 帖子链接内联展开（网页版 INSTANT VIEW 对应物）：拉目标帖子渲染文字/图片/视频，可播可下载 */
    const LinkPost = ({ url, onExpandIn, onDownloadIn }) => {
      const [data, setData] = useState(MEM.linkCache[url] || null);
      const [failed, setFailed] = useState(false);
      useEffect(() => {
        if (MEM.linkCache[url]) {
          setData(MEM.linkCache[url]);
          return;
        }
        let on = true;
        getJson("/linkpost?url=" + encodeURIComponent(url))
          .then((d) => {
            if (on && d && d.rows) {
              MEM.linkCache[url] = d;
              trimCache(MEM.linkCache, 50);
              setData(d);
            }
          })
          .catch(() => {
            if (on) setFailed(true);
          });
        return () => {
          on = false;
        };
      }, [url]);
      if (failed || (data && !data.rows.length)) return null;
      if (!data) return h("div", { className: "tgv-lp tgv-lp-load" }, "加载完整版…");
      const cid = data.chat.id;
      const mediaRows = data.rows.filter((x) => mediaKind(x) === "image" || mediaKind(x) === "video");
      const imgs = data.rows.filter((x) => mediaKind(x) === "image");
      const texts = data.rows.map((r) => r.text).filter(Boolean).join("\n");
      return h(
        "div",
        { className: "tgv-lp", key: url },
        h("div", { className: "tgv-lp-hd" }, "Telegram · " + data.chat.title),
        texts ? h("div", { className: "tgv-lp-tx" }, linkify(texts.slice(0, 400))) : null,
        mediaRows.length
          ? h(
              "div",
              { className: "tgv-album", style: { columnCount: imgs.length >= 6 ? 3 : 2 } },
              mediaRows.map((r) => {
                const k = mediaKind(r);
                if (k === "video")
                  return h(
                    "div",
                    { className: "cell", key: r.id },
                    h("video", {
                      src: API + "/stream?chat=" + cid + "&id=" + r.id,
                      controls: true,
                      preload: "none",
                      style: { width: "100%", display: "block", background: "#000" },
                    }),
                    r.media && r.media.duration
                      ? h("span", { className: "tgv-dur" }, fmtDur(r.media.duration))
                      : null,
                    h(
                      "button",
                      { className: "tgv-dlbtn", title: "下载", onClick: () => onDownloadIn(cid, r) },
                      ic("download", 14, "#fff")
                    )
                  );
                return h(
                  "div",
                  { className: "cell", key: r.id, onClick: () => onExpandIn(cid, r, imgs, imgs.indexOf(r)) },
                  h("img", {
                    src: API + "/thumbimg?chat=" + cid + "&id=" + r.id,
                    loading: "lazy",
                    alt: "",
                    onError: (e) => {
                      e.target.style.display = "none";
                    },
                  })
                );
              })
            )
          : null
      );
    };

    /** 把消息流切成 单条 / 相册 两种渲染单元 */
    const buildItems = (list) => {
      const out = [];
      let cur = null;
      let lastM = null;
      for (const m of list) {
        const isImgVid = m.media && (mediaKind(m) === "image" || mediaKind(m) === "video");
        if (m.gid && isImgVid && cur && cur.gid === m.gid) {
          cur.ms.push(m);
        } else {
          cur = { gid: m.gid && isImgVid ? m.gid : null, ms: [m], prevMsg: lastM };
          out.push(cur);
        }
        lastM = m;
      }
      return out.map((it) => ({
        single: it.ms.length === 1 ? it.ms[0] : null,
        ms: it.ms,
        prevMsg: it.prevMsg,
      }));
    };

    const MsgBlock = ({ m, prev, chatId, dl, dlPath, onDownload, onExpand, onPlayVlc, onThread, inThread, onExpandIn, onDownloadIn, wm, cached }) => {
      const sep = !prev || new Date(prev.date).toDateString() !== new Date(m.date).toDateString();
      const kind = mediaKind(m);
      const inner = [];
      if (m.quote) {
        const q = m.quote;
        inner.push(
          h("div", { className: "tgv-quote", key: "q" }, typeof q === "string" ? q : q.text || quoteKindLabel(q))
        );
      }
      if (kind === "video") inner.push(h(VideoCard, { m, chatId, dl, dlPath, onDownload, onExpand, onPlayVlc, key: "v" }));
      else if (kind === "image") inner.push(h(PhotoCard, { m, chatId, onPlay: onExpand, key: "p" }));
      else if (kind === "file") inner.push(h(FileCard, { m, dl, onDownload, key: "f" }));
      else if (kind === "audio")
        inner.push(
          h(
            "div",
            { className: "tgv-file", key: "a", onClick: () => onExpand(m) },
            h("div", { className: "fi" }, ic("play", 18, "#fff")),
            h(
              "div",
              null,
              h("div", null, (m.media && m.media.name) || "语音"),
              h(
                "div",
                { style: { color: "var(--dsw-alias-label-secondary, #708499)", fontSize: 12 } },
                fmtSize(m.media && m.media.size) + " · 点击播放"
              )
            )
          )
        );
      if (m.text) inner.push(h("div", { className: "tgv-cap", key: "t" }, linkify(m.text)));
      // 评论里的 t.me 帖子链接 → 内联展开目标帖子（网页版 INSTANT VIEW 对应物）
      if (inThread) {
        const u =
          (m.media && m.media.url && /t\.me\/(?:c\/)?[A-Za-z][\w]+\/\d+/.test(m.media.url) && m.media.url) ||
          ((m.text || "").match(/https?:\/\/t\.me\/(?:c\/)?[A-Za-z][\w]+\/\d+/) || [])[0];
        if (u) inner.push(h(LinkPost, { url: u, onExpandIn, onDownloadIn, key: "lp" }));
      }
      inner.push(
        h(
          "div",
          { className: "tgv-meta", key: "meta" },
          wm && m.id <= wm ? h("span", { className: "tgv-read", title: "已读" }, ic("check", 11)) : null,
          m.views ? h("span", null, m.views + " 次查看") : null,
          h("span", null, fmtListTime(m.date))
        )
      );
      // 评论入口：气泡底部整行可点（官方版式），上分隔线 + 右侧箭头
      if (m.comments > 0 && onThread)
        inner.push(
          h(
            "div",
            { className: "tgv-cbar", key: "c", onClick: () => onThread(m) },
            ic("chat", 15),
            h("span", null, m.comments + " 条评论"),
            h("span", { className: "grow" }),
            h("span", { className: "arr" }, ic("chevR", 14))
          )
        );
      return h(
        React.Fragment,
        { key: m.id },
        sep ? h("div", { className: "tgv-sep" }, fmtSep(m.date)) : null,
        h("div", { className: "tgv-msg", "data-mid": m.id }, cached ? h("span", { className: "tgv-cdot", title: "此帖已缓存到本地" }, ic("hdd", 10)) : null, inner)
      );
    };

    /** 下载任务行:缩略图预览 + 来源(频道›小组) + 时长 + 定位帖子 + 删除(回收站) */
    const DlRow = ({ t, title, topicTitle, onPlay, onRetry, onPlayVlc, onJump, onDelete, cachedOnly }) => {
      const pct = Math.round((t.progress || 0) * 100);
      const pill = cachedOnly
        ? { c: "ok", s: "缓存 · " + (t.source || "") }
        : t.status === "done"
          ? { c: "ok", s: "完成" }
          : t.status === "error"
            ? { c: "err", s: "失败" }
            : t.status === "downloading"
              ? { c: "d", s: "下载中 " + pct + "%" }
              : { c: "q", s: "排队中" };
      const src =
        (title || "会话" + t.chat) +
        (topicTitle ? " › " + topicTitle : "") +
        " · #" + t.mid +
        (t.duration ? " · " + fmtDur(t.duration) : "");
      const meta =
        (t.status === "done"
          ? fmtSize(t.size)
          : t.status === "downloading"
            ? fmtSize(t.done) + " / " + fmtSize(t.total)
            : "") +
        (t.status === "done" && t.path ? " · " + t.path : t.message ? " · " + t.message : "");
      return h(
        "div",
        { className: "tgv-dlrow" },
        h(
          "div",
          { className: "tgv-dlthumbwrap" },
          h("img", {
            className: "tgv-dlthumb",
            src: API + "/thumbimg?chat=" + t.chat + "&id=" + t.mid,
            loading: "lazy",
            alt: "",
            onError: (e) => {
              e.target.style.display = "none";
            },
          }),
          h("span", { className: "tgv-dlpill " + pill.c }, pill.s),
          t.duration ? h("span", { className: "tgv-dldur" }, fmtDur(t.duration)) : null
        ),
        h(
          "div",
          { className: "tgv-dlbody" },
          h(
            "div",
            { className: "tgv-dlinfo" },
            h("div", { className: "tgv-dlname", title: t.name }, t.name),
            h("div", { className: "tgv-dlsrc", title: src }, src)
          ),
          meta
            ? h("div", { className: "tgv-dlmeta", title: t.path || t.message }, meta)
            : null,
          t.status === "downloading" || t.status === "queued"
            ? h("div", { className: "tgv-dlbar" }, h("div", { className: "tgv-dlfill", style: { width: pct + "%" } }))
            : null,
          h(
            "div",
            { className: "tgv-dlacts" },
            t.status === "done" ? h("button", { className: "tgv-dlact", onClick: () => onPlay(t) }, "播放") : null,
            t.status === "done" && t.path
              ? h("button", { className: "tgv-dlact", onClick: () => onPlayVlc(t.path) }, "VLC")
              : null,
            t.status === "error" ? h("button", { className: "tgv-dlact", onClick: () => onRetry(t) }, "重试") : null,
            h("button", { className: "tgv-dlact", title: "跳到这条帖子", onClick: () => onJump(t) }, "定位"),
            h("button", { className: "tgv-dlact", title: cachedOnly ? "删缓存文件(进回收站)" : "删任务与文件(进回收站)", onClick: () => onDelete(t) }, "删除")
          )
        )
      );
    };

    /* ---------------- 主页面 ---------------- */

    const QueueItem = ({ it, act, onReorder }) => {
      const prog = it.progress || {};
      const pending = it.status === "pending";
      const scope = it.topic ? "分组 #" + it.topic : "主消息流 + 全部分组";
      const totalTxt = it.total_posts
        ? String(it.total_posts)
        : it.status === "running" || it.status === "pending" ? "统计中" : "—";
      const postsN =
        (it.base_imgs || 0) + (it.base_texts || 0) + (prog.texts || 0) + (prog.imgs || 0);
      const vidsN = (it.base_vids || 0) + (prog.vids || 0);
      const countTxt =
        it.base_imgs === undefined
          ? "已缓存 " + ((it.base_cached || 0) + (prog.posts || 0)) + " / 总 " + totalTxt
          : "帖 " + postsN + " · 视频 " + vidsN + " / 总 " + totalTxt;
      const parts = [
        prog.pages ? "页" + prog.pages : null,
        prog.imgs ? "图" + prog.imgs : null,
        prog.vids ? "视频" + prog.vids : null,
        prog.skipped ? "跳过" + prog.skipped : null,
        prog.errors ? "错" + prog.errors : null,
      ].filter(Boolean);
      // 水位/游标：记录的位置看得见（heads=已缓存到的最新消息；cursors=续扫点）
      const scopeKey = it.topic ? "topic" + it.topic : "main";
      const head = (prog.heads || {})[scopeKey];
      const cursor = (prog.cursors || {})[scopeKey];
      const markTxt = head ? "水位 #" + head : cursor ? "续扫点 #" + cursor : null;
      const finished =
        it.status === "failed" || it.status === "cancelled" ||
        it.status === "done" || it.status === "skipped";
      return h(
        "div",
        {
          className: "tgv-qitem",
          draggable: pending,
          onDragStart: (e) => e.dataTransfer.setData("text/plain", it.id),
          onDragOver: (e) => { if (pending) e.preventDefault(); },
          onDrop: (e) => { e.preventDefault(); onReorder(e.dataTransfer.getData("text/plain"), it.id); },
        },
        h(
          "div",
          { className: "tgv-qrow1" },
          h("span", { className: "tgv-qdot " + it.status }),
          h("span", { className: "tgv-qt", title: it.title }, it.title),
          h("div", { className: "tgv-grow" }),
          h(
            "div",
            { style: { textAlign: "right", flex: "none" } },
            h("div", { className: "tgv-qscope" }, scope),
            h("div", { className: "tgv-qscope" }, countTxt),
            markTxt ? h("div", { className: "tgv-qscope", title: "下次执行从这里接着走，不重头" }, markTxt) : null
          )
        ),
        parts.length ? h("div", { className: "tgv-qprog" }, parts.join(" · ")) : null,
        it.error ? h("div", { className: "tgv-qerr" }, it.error) : null,
        h(
          "div",
          { className: "tgv-qacts" },
          pending || it.status === "running"
            ? h("button", { className: "tgv-qact", onClick: () => act("cancel", it.id) }, "取消")
            : null,
          finished
            ? h("button", {
                className: "tgv-qact",
                title: "保留水位：只补新消息、接着没走完的扫",
                onClick: () => act("retry", it.id),
              }, "重试")
            : null,
          finished
            ? h("button", {
                className: "tgv-qact",
                title: "清水位从头全量重扫",
                onClick: () => act("rescan", it.id),
              }, "重新扫")
            : null,
          h("button", { className: "tgv-qact danger", onClick: () => act("remove", it.id) }, "删除")
        )
      );
    };

    const CachedVidRow = ({ v, onPlay, onVlc, onJump, onDelete }) => {
      const d = new Date(v.mtime * 1000);
      const meta =
        (v.title || "") + " · " + fmtSize(v.size) + " · " + (d.getMonth() + 1) + "/" + d.getDate();
      return h(
        "div",
        { className: "tgv-dlrow" },
        h(
          "div",
          { className: "tgv-dlthumbwrap" },
          h("span", { className: "tgv-dlpill ok" }, "缓存")
        ),
        h(
          "div",
          { className: "tgv-dlbody" },
          h(
            "div",
            { className: "tgv-dlinfo" },
            h("div", { className: "tgv-dlname", title: v.name }, v.name),
            h("div", { className: "tgv-dlsrc", title: meta }, meta)
          ),
          h(
            "div",
            { className: "tgv-dlacts" },
            h("button", { className: "tgv-dlact", onClick: () => onPlay(v) }, "播放"),
            h("button", { className: "tgv-dlact", onClick: () => onVlc(v.path) }, "VLC"),
            v.chat && v.mid
              ? h("button", { className: "tgv-dlact", title: "跳到这条帖子", onClick: () => onJump({ chat: v.chat, mid: v.mid }) }, "定位")
              : null,
            h("button", { className: "tgv-dlact", title: "移入回收站", onClick: () => onDelete(v) }, "删除")
          )
        )
      );
    };

    const QueueDrawer = ({ snap, onClose, act, onReorder }) => {
      const items = (snap && snap.items) || [];
      const st = (snap && snap.state) || "stopped";
      const logRef = useRef(null);
      const logLen = ((snap && snap.log) || []).length;
      useEffect(() => {
        const el = logRef.current;
        if (el) el.scrollTop = el.scrollHeight;
      }, [logLen]);
      const hbAll = items.reduce((m, it) => Math.max(m, (it.progress || {}).hb || 0), 0);
      const age = hbAll ? Math.round(Date.now() / 1000 - hbAll) : null;
      const stall = st === "running" && age !== null && age > 60;
      const stateCls = st === "running" ? (stall ? "stall" : "run") : st === "paused" ? "pause" : "stop";
      const stateTxt =
        st === "running" ? (stall ? "停滞 · 心跳 " + age + "s" : "运行中 · 心跳 " + (age === null ? "?" : age + "s"))
        : st === "paused" ? "暂停" : "停止";
      return h(
        "div",
        { className: "tgv-qdrawer" },
        h(
          "div",
          { className: "tgv-qhead" },
          h("span", { className: "tgv-qstate " + stateCls }, stateTxt),
          h("div", { className: "tgv-grow" }),
          st !== "running" ? h("button", { className: "tgv-qbtn", onClick: () => act("start") }, "启动") : null,
          st === "running" ? h("button", { className: "tgv-qbtn", onClick: () => act("pause") }, "暂停") : null,
          st === "paused" ? h("button", { className: "tgv-qbtn", onClick: () => act("start") }, "继续") : null,
          st !== "stopped" ? h("button", { className: "tgv-qbtn", onClick: () => act("stop") }, "停止") : null,
          h("button", { className: "tgv-xbtn", title: "关闭", onClick: onClose }, "✕")
        ),
        h(
          "div",
          { className: "tgv-qlist" },
          items.length === 0
            ? h("div", { className: "tgv-dlempty" }, "队列为空 · 右键频道或分组加入")
            : items.map((it) => h(QueueItem, { it, key: it.id, act, onReorder }))
        ),
        h(
          "div",
          { className: "tgv-qlog", ref: logRef },
          ((snap && snap.log) || []).map((l, i) => h("div", { key: i }, l))
        ),
        h(
          "div",
          { className: "tgv-qfoot" },
          h("button", { className: "tgv-qbtn", title: "只清列表里已完成的条目，不删文件", onClick: () => act("clear_done") }, "清已完成条目"),
          h("button", { className: "tgv-qbtn", title: "逐个校验盘上已有视频的完整性，验不过的坏文件删掉", onClick: () => act("scan") }, "完整性体检"),
          h(
            "span",
            { className: "tgv-qset" },
            h("span", { className: "tgv-qscope" }, "视频门槛"),
            h("input", {
              key: "vm-" + (((snap && snap.settings) || {}).video_min || 600),
              type: "number", min: 0, step: 60,
              defaultValue: ((snap && snap.settings) || {}).video_min || 600,
              onBlur: (e) => act("video_min", null, e.target.value),
            }),
            h("span", { className: "tgv-qscope" }, "s")
          ),
          h(
            "span",
            { className: "tgv-qscope" },
            "已用缓存 " + (((snap && snap.cache_gb) || 0)) + " GB"
          )
        )
      );
    };

    const Page = () => {
      const [folders, setFolders] = useState(() => {
        try {
          return JSON.parse(localStorage.getItem(FOLD_CACHE_KEY) || "[]");
        } catch (e) {
          return [];
        }
      });
      const [dialogs, setDialogs] = useState(() => {
        try {
          return JSON.parse(localStorage.getItem(DLG_CACHE_KEY) || "[]");
        } catch (e) {
          return [];
        }
      });
      const [listLoading, setListLoading] = useState(true);
      const [folder, setFolderState] = useState(MEM.folder);
      const [search, setSearch] = useState("");
      const [chatId, setChatIdState] = useState(MEM.chatId);
      const [msgs, setMsgsState] = useState(MEM.msgs[MEM.chatId] || []);
      const [loading, setLoading] = useState(false);
      const [err, setErr] = useState(null);
      const [drawer, setDrawer] = useState(false);
      const [channel, setChannel] = useState(null);
      const [viewer, setViewer] = useState(null);
      const [thread, setThread] = useState(null); // {chatId, mid} 评论线程视图
      const [threadChat, setThreadChat] = useState(null);
      const [threadRows, setThreadRows] = useState([]);
      const [topics, setTopics] = useState([]); // 论坛话题列表
      const [topic, setTopicState] = useState("all");
      const [topicMode, setTopicModeState] = useState(MEM.topicMode || "h"); // h 横条 / v 竖栏
      const [listCollapsed, setListCollapsedState] = useState(!!MEM.listCollapsed);
      const setListCollapsed = (v) => {
        setListCollapsedState(v);
        MEM.listCollapsed = v;
        persist();
      };
      const [downloads, setDownloads] = useState([]);
      const [cachedVideos, setCachedVideos] = useState([]);
      const [showDl, setShowDl] = useState(false);
      const [queueOpen, setQueueOpen] = useState(false);
      const [qSnap, setQSnap] = useState(null);
      const [ctxMenu, setCtxMenu] = useState(null);
      const [dlFilter, setDlFilter] = useState("all");
      const [dlTab, setDlTab] = useState("dl"); // 下载面板页签 dl=下载任务 / cv=缓存视频（BUG-1 双滚动条根治）
      const [cachedVids, setCachedVids] = useState([]);
      const [cvSearch, setCvSearch] = useState("");
      const [bulkStats, setBulkStats] = useState({});
      const [cachedMids, setCachedMids] = useState(() => new Set());
      const [dlDir, setDlDirState] = useState(MEM.dlDir || DEFAULT_DL);
      const [recentDirs, setRecentDirs] = useState(MEM.recentDirs || []);
      const setDlDir = (v) => {
        setDlDirState(v);
        MEM.dlDir = v;
        persist();
      };
      const refreshDownloads = useCallback(() => {
        getJson("/downloads").then(setDownloads).catch(() => {});
      }, []);
      const refreshCachedVideos = useCallback(() => {
        getJson("/cached-videos").then(setCachedVideos).catch(() => {});
      }, []);
      useEffect(() => {
        if (showDl) refreshCachedVideos();
      }, [showDl, refreshCachedVideos]);
      const loadCachedVids = (name) => {
        getJson("/cachedvids?name=" + encodeURIComponent(name || "")).then(setCachedVids).catch(() => {});
      };
      useEffect(() => {
        if (showDl) loadCachedVids(cvSearch);
        // eslint-disable-next-line
      }, [showDl]);
      useEffect(() => {
        const t = setTimeout(() => loadCachedVids(cvSearch), 400);
        return () => clearTimeout(t);
      }, [cvSearch]);
      useEffect(() => {
        const close = () => setCtxMenu(null);
        const onOverlay = (e) => {
          const w = e.detail && e.detail.what;
          if (w === "dl") setShowDl(true);
          if (w === "queue") setQueueOpen(true);
        };
        window.addEventListener("click", close);
        window.addEventListener("tgv-overlay", onOverlay);
        return () => {
          window.removeEventListener("click", close);
          window.removeEventListener("tgv-overlay", onOverlay);
        };
      }, []);
      useEffect(() => {
        if (!queueOpen) return undefined;
        let on = true;
        const tick = () => getJson("/queue").then((s) => on && setQSnap(s)).catch(() => {});
        tick();
        const t = setInterval(tick, 2000);
        return () => { on = false; clearInterval(t); };
      }, [queueOpen]);
      useEffect(() => {
        refreshDownloads();
        const t = setInterval(refreshDownloads, 4000);
        return () => clearInterval(t);
      }, [refreshDownloads]);
      const localBy = useMemo(() => {
        const m = {};
        downloads.forEach((t) => {
          if (t.status === "done" && t.path) m[t.chat + ":" + t.mid] = t.path;
        });
        return m;
      }, [downloads]);
      const dl = useMemo(() => {
        const o = {};
        downloads
          .filter((t) => t.chat === chatId)
          .forEach((t) => {
            o[t.mid] = t.status === "done" ? "done" : t.status === "error" ? undefined : "busy";
          });
        return o;
      }, [downloads, chatId]);
      const dlActive = useMemo(
        () => downloads.filter((t) => t.status === "queued" || t.status === "downloading").length,
        [downloads]
      );
      const [toast, setToast] = useState(null);
      const toastTimer = useRef(null);
      const msgsRef = useRef(null);
      const restoredFor = useRef(null);
      const msgsKeyRef = useRef(null); // 当前 msgs 里装载的数据 key(chatId 或 chatId:topic)
      const activeKeyRef = useRef(null); // loadMsgs 最近一次发起请求的数据 key,用于丢弃过期异步回调
      const hasMoreRef = useRef(true); // 还有更旧的历史可拉(滚到顶部触发)
      const loadingOlderRef = useRef(false); // 向上无限滚防重入
      const coversDoneRef = useRef({}); // key -> true:该会话/话题的"补拉到已读位置"已完成或无需补
      const jumpingRef = useRef(false); // 跳转中:按钮触发的滚动路过内容不标已读
      const jumpTimerRef = useRef(0);
    const compensateRef = useRef(null); // {oldTop, oldH}: 向上插入旧消息后待补偿的滚动位置
    const jumpRef = useRef(null); // {key, mid}: 下载面板"定位"待锚定的帖子
    const jumpEnsuredRef = useRef(null); // 跳转补拉去重:key:mid
    const manualScrollRef = useRef(false); // 补偿窗口内用户手动滚过就停止拽回
    const lastDbgRef = useRef(0);
    // 滚动探针:指标送桥接 /__dbg 落盘,验证滚动行为用数据不用截图
    const dbg = (ev, extra) => {
      try {
        const el = msgsRef.current;
        fetch("http://127.0.0.1:35999/__dbg", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            ev,
            key: activeKeyRef.current,
            top: el ? Math.round(el.scrollTop) : -1,
            sh: el ? Math.round(el.scrollHeight) : -1,
            t: Date.now(),
            ...(extra || {}),
          }),
        }).catch(() => {});
      } catch {}
    };
      const posTimerRef = useRef(null); // 滚动位置持久化去抖
      const sentinelRef = useRef(null); // 顶部哨兵:官方 IntersectionObserver 同款触发源
    const [scrollPos, setScrollPos] = useState({ up: false, down: false }); // 回顶/回底按钮可见性
    const [olderLoading, setOlderLoading] = useState(false); // 顶部"加载更早"指示器
      const [readVer, setReadVer] = useState(0); // 已读水位变化后 bump 触发角标重渲染(节流,不逐条刷)
      const readBumpRef = useRef(0);
      const notifyRead = useCallback(() => {
        if (readBumpRef.current) return;
        readBumpRef.current = setTimeout(() => {
          readBumpRef.current = 0;
          setReadVer((v) => v + 1);
        }, 500);
      }, []);

      const persist = useCallback(() => {
        try {
          localStorage.setItem(
            LS_KEY,
              JSON.stringify({ folder, chatId: MEM.chatId, topicMode: MEM.topicMode, listCollapsed: MEM.listCollapsed, dlDir: MEM.dlDir, recentDirs: MEM.recentDirs })
          );
        } catch (e) {}
      }, [folder, chatId]);

      const setTopicMode = (v) => {
        setTopicModeState(v);
        MEM.topicMode = v;
        persist();
      };

      const showToast = useCallback((t) => {
        setToast(t);
        clearTimeout(toastTimer.current);
        toastTimer.current = setTimeout(() => setToast(null), 2600);
      }, []);

      const loadLists = useCallback((silent) => {
        getJson("/filters")
          .then((fs) => {
            setFolders(fs);
            try {
              localStorage.setItem(FOLD_CACHE_KEY, JSON.stringify(fs));
            } catch (e) {}
          })
          .catch(() => {});
        return getJson("/dialogs?limit=300")
          .then((ds) => {
            setDialogs(ds);
            try {
              localStorage.setItem(DLG_CACHE_KEY, JSON.stringify(ds));
            } catch (e) {}
          })
          .catch((e) => { if (!silent) setErr(String(e)); })
          .finally(() => setListLoading(false));
      }, []);
      useEffect(() => {
        loadLists(false);
        // 官方 APP 里调分组/增删频道后最多 3 分钟自己跟上，不用手动
        const iv = setInterval(() => loadLists(true), 180000);
        return () => clearInterval(iv);
      }, [loadLists]);
      const refreshLists = () => {
        getJson("/filters")
          .then((fs) => {
            setFolders(fs);
            try {
              localStorage.setItem(FOLD_CACHE_KEY, JSON.stringify(fs));
            } catch (e) {}
          })
          .catch(() => {});
        getJson("/dialogs?limit=300&fresh=1")
          .then((ds) => {
            setDialogs(ds);
            try {
              localStorage.setItem(DLG_CACHE_KEY, JSON.stringify(ds));
            } catch (e) {}
          })
          .catch((e) => setErr(String(e)))
          .finally(() => {
            setListLoading(false);
            showToast("频道与分组已刷新");
          });
      };

      const chat = useMemo(() => dialogs.find((d) => d.id === chatId) || null, [dialogs, chatId]);

      const setFolder = (v) => {
        setFolderState(v);
        MEM.folder = v;
        persist();
      };
      const setChatId = (v) => {
        setChatIdState(v);
        MEM.chatId = v;
        persist();
      };
      /** 话题选择统一入口:记下每频道最后话题(切回时恢复我在哪个小组) */
      const pickTopic = (t) => {
        if (chatId != null) {
          MEM.lastTopic[chatId] = t;
          persistLastTopic();
        }
        setTopicState(t);
      };
      const setMsgs = (updater) => {
        setMsgsState((old) => {
          const next = typeof updater === "function" ? updater(old) : updater;
          if (chatId != null) MEM.msgs[chatId] = next;
          return next;
        });
      };

      /** 目标消息比已装首屏还旧时,逐页向前补拉旧历史(最多 6 页),让定位/恢复能找到它 */
      const ensureCoversTo = useCallback(async (key, list, target) => {
        if (!target || !list || !list.length || target >= list[0].id) return list;
        const parts = String(key).split(":");
        const tp = parts[1] ? `&topic=${parts[1]}` : "";
        let cur = list;
        for (let i = 0; i < 6; i++) {
          if (!cur.length || target >= cur[0].id || cur.length < 100) break;
          let older = null;
          try {
            older = await getJson(`/messages?id=${parts[0]}&limit=100&quotes=0&before_id=${cur[0].id}` + tp);
          } catch (e) {
            break;
          }
          if (!Array.isArray(older) || !older.length) break;
          const have = new Set(cur.map((r) => r.id));
          const added = older.filter((r) => !have.has(r.id));
          if (!added.length) break;
          cur = [...added, ...cur];
        }
        return cur;
      }, []);
      const ensureCoversWm = useCallback(
        (key, list) => ensureCoversTo(key, list, readWmOf(key)),
        [ensureCoversTo]
      );

      /** 打开会话：缓存秒显 + 后台静默增量补新；手动刷新或无缓存才全量拉 */
      const loadMsgs = useCallback(
        (id, topicId, force) => {
          const key = topicId ? id + ":" + topicId : id;
          activeKeyRef.current = key;
          hasMoreRef.current = true;
          loadingOlderRef.current = false;
          coversDoneRef.current[key] = false; // 本次装载的补拉状态重置,防上次会话的旧标记让恢复定位抢跑
          const topicParam = topicId ? `&topic=${topicId}` : "";
          if (!force && MEM.msgs[key]) {
            // 缓存秒显;已读位置没被首屏覆盖时后台补旧历史;再增量补最新一页;更早的靠向上滚动懒加载
            setMsgsState(MEM.msgs[key]);
            msgsKeyRef.current = key;
            setLoading(false);
            const cached = MEM.msgs[key];
            if (readWmOf(key) && cached.length && readWmOf(key) < cached[0].id) {
              ensureCoversWm(key, cached).then((list) => {
                coversDoneRef.current[key] = true;
                if (activeKeyRef.current !== key) return;
                setMsgsState((old) => {
                  const have = new Set(old.map((r) => r.id));
                  const added = list.filter((r) => !have.has(r.id));
                  if (!added.length) return [...old];
                  const next = [...old, ...added].sort((a, b) => a.id - b.id);
                  MEM.msgs[key] = next.slice(-10000);
                  return next;
                });
              });
            } else {
              coversDoneRef.current[key] = true;
            }
        getJson(`/messages?id=${id}&limit=40` + topicParam)
              .then((rows) => {
                if (!Array.isArray(rows)) return;
                if (activeKeyRef.current !== key) {
                  const cache = MEM.msgs[key] || [];
                  const have = new Set(cache.map((r) => r.id));
                  const added = rows.filter((r) => !have.has(r.id));
                  if (added.length) MEM.msgs[key] = [...cache, ...added].slice(-10000);
                  return;
                }
                setMsgsState((old) => {
                  const have = new Set(old.map((r) => r.id));
                  const added = rows.filter((r) => !have.has(r.id));
                  if (!added.length) return old;
                  const next = [...old, ...added].slice(-10000);
                  MEM.msgs[key] = next;
                  return next;
                });
              })
              .catch(() => {});
            return;
          }
          // 无缓存:最新 100 条(官方同款节奏,默认落底);已读位置更旧就先补拉几页;更早的滚到顶部再拉
          setMsgsState([]);
          setLoading(true);
      getJson(`/messages?id=${id}&limit=100` + topicParam)
            .then(async (rows) => {
              if (activeKeyRef.current !== key) return;
              if (!Array.isArray(rows)) {
                // 瞬时失败哨兵:清屏后自动重试一次,别当已耗尽
                setLoading(false);
                setTimeout(() => {
                  if (activeKeyRef.current === key) loadMsgs(id, topicId);
                }, 3000);
                return;
              }
              let list = rows;
              list = await ensureCoversWm(key, list);
              coversDoneRef.current[key] = true;
              if (activeKeyRef.current !== key) return;
              setMsgsState(list);
              MEM.msgs[key] = list.slice(-10000);
              msgsKeyRef.current = key;
              hasMoreRef.current = rows.length >= 100;
              setLoading(false);
            })
            .catch((e) => {
              if (activeKeyRef.current === key) {
                setErr(String(e));
                setLoading(false);
              }
            });
        },
        [ensureCoversWm]
      );

      useEffect(() => {
        if (!chatId) {
          setMsgsState([]);
          setChannel(null);
          setTopics([]);
          setTopicState("all");
          restoredFor.current = null;
          msgsKeyRef.current = null;
          activeKeyRef.current = null;
          hasMoreRef.current = true;
          loadingOlderRef.current = false;
          setOlderLoading(false);
          setScrollPos({ up: false, down: false });
          return;
        }
        // 切会话:话题/频道信息/滚动恢复状态复位,防止旧频道数据带进新频道
        setTopicState(MEM.lastTopic[chatId] || "all");
        setTopics([]);
        setChannel(null);
        restoredFor.current = null;
        msgsKeyRef.current = null;
        hasMoreRef.current = true;
        loadingOlderRef.current = false;
        setOlderLoading(false);
        setScrollPos({ up: false, down: false });
        let on = true;
        getJson(`/topics?id=${chatId}`)
          .then((ts) => {
            if (on) setTopics(ts);
          })
          .catch(() => {
            if (on) setTopics([]);
          });
        getJson(`/channel?id=${chatId}`)
          .then((ch) => {
            if (on) setChannel(ch);
          })
          .catch(() => {
            if (on) setChannel(null);
          });
        return () => {
          on = false;
        };
      }, [chatId]);

      useEffect(() => {
        if (!chatId) return;
        loadMsgs(chatId, topic === "all" ? null : topic);
      }, [chatId, topic, loadMsgs]);

      const refreshChat = () => {
        if (!chatId) return;
        const key = topic === "all" ? chatId : chatId + ":" + topic;
        delete MEM.msgs[key];
        loadMsgs(chatId, topic === "all" ? null : topic, true);
      };

      /* 滚动恢复:有阅读记录就定位到那条消息(官方同款),否则去底部(最新);补拉未完时等一轮 */
      useEffect(() => {
        if (!chatId || !msgs.length) return;
        const key = topic === "all" ? chatId : chatId + ":" + topic;
        if (msgsKeyRef.current !== key) return; // msgs 不是当前会话/话题的数据,不恢复
        if (jumpRef.current && jumpRef.current.key === key) return; // 下载面板定位优先,恢复别抢滚动条
        if (restoredFor.current === key) return;
        const wm = readWmOf(key);
        const cur = MEM.msgs[key] || [];
        // 水位比已装首屏旧且补拉还没完:等下一轮 msgs 更新再定位
        if (wm && cur.length && wm < cur[0].id && !coversDoneRef.current[key]) return;
        restoredFor.current = key;
        requestAnimationFrame(() => {
          const el = msgsRef.current;
          if (!el) return;
          const node = wm ? el.querySelector('[data-mid="' + wm + '"]') : null;
          const savedPos = MEM.scrollPos[key];
          if (savedPos != null && el.scrollHeight - el.clientHeight >= savedPos - 60) {
            // 上次记下的滚动位置优先(切回恢复"我在哪");内容不够高再退阅读锚定/落底
            el.scrollTop = Math.min(savedPos, Math.max(0, el.scrollHeight - el.clientHeight));
          } else if (node) {
            const r = node.getBoundingClientRect();
            const cr = el.getBoundingClientRect();
            el.scrollTop = Math.max(0, el.scrollTop + r.top - cr.top - 8);
            // 懒加载图片会改变布局,增量纠正几次把锚点消息钉在视口顶
            [250, 800, 2000].forEach((ms) =>
              setTimeout(() => {
                if (restoredFor.current !== key) return; // 会话已切走,停止锚定
                const n2 = el.querySelector('[data-mid="' + wm + '"]');
                if (!n2) return;
                const r2 = n2.getBoundingClientRect();
                const c2 = el.getBoundingClientRect();
                el.scrollTop = Math.max(0, el.scrollTop + r2.top - c2.top - 8);
              }, ms)
            );
          } else {
            el.scrollTop = el.scrollHeight;
            // 懒加载图片/渐进渲染会把底部继续往下推,纠正几次确保真落底
            [900, 2200].forEach((ms) =>
              setTimeout(() => {
                if (msgsRef.current) msgsRef.current.scrollTop = msgsRef.current.scrollHeight;
              }, ms)
            );
          }
          // 定位后同步一次按钮可见性(程序化滚动未必触发 scroll 事件)
          const nearBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 120;
          const nearTop = el.scrollTop < 160;
          setScrollPos({ up: !nearTop, down: !nearBottom });
        });
      }, [msgs, chatId, topic]);
      /* 提交后锚定:向上插入旧消息会把视口往下推,DOM 更新完成后把原顶部消息节点钉回视口顶;
         用节点 rect 的相对差值而非 scrollHeight 差值(masonry+懒加载下高度差不可靠),渐进收敛 */
      useEffect(() => {
        const c = compensateRef.current;
        if (!c || !msgsRef.current) return;
        compensateRef.current = null;
        const apply = () => {
          // 补偿窗口内用户手动滚过就别再拽回视口,跟他抢滚动条是"乱了"的根源
          if (manualScrollRef.current || !msgsRef.current) {
            dbg("comp-skip-manual");
            return;
          }
          if (activeKeyRef.current !== c.key) return; // 会话已切走,别再拽滚动条
          // 按消息 id 现查节点:相册跨边界重挂时旧节点已死,闭包节点补偿会放弃导致跳视
          const node = msgsRef.current.querySelector('[data-mid="' + c.mid + '"]');
          if (!node) {
            dbg("comp-skip-node", { mid: c.mid });
            return;
          }
          const r = node.getBoundingClientRect();
          const cr = msgsRef.current.getBoundingClientRect();
          const delta = Math.round(r.top - cr.top - 8);
          dbg("comp", { mid: c.mid, delta });
          msgsRef.current.scrollTop += r.top - cr.top - 8;
        };
        apply();
        [250, 800, 2000].forEach((ms) => setTimeout(apply, ms));
      }, [msgs]);
      /* 手动滚动意图标记:wheel/触摸/翻页键都会置位,补偿纠正据此让路 */
      useEffect(() => {
        const el = msgsRef.current;
        if (!el) return;
        const mark = () => { manualScrollRef.current = true; };
        el.addEventListener("wheel", mark, { passive: true });
        el.addEventListener("touchmove", mark, { passive: true });
        const onKey = (e) => {
          if (["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "].includes(e.key)) mark();
        };
        window.addEventListener("keydown", onKey);
        return () => {
          el.removeEventListener("wheel", mark);
          el.removeEventListener("touchmove", mark);
          window.removeEventListener("keydown", onKey);
        };
      }, [chatId]);
      /** 向上无限滚:接近顶部时拉上一块 100 条,插入后补偿 scrollTop 保持视觉位置不动 */
      const loadOlder = () => {
        const el = msgsRef.current;
        if (!el || !msgs.length || thread != null || !chatId) return;
        // 程序化跳转(回顶/落底)途中别插旧消息:补偿会跟平滑动画抢滚动条
        if (jumpingRef.current) return;
        if (!hasMoreRef.current || loadingOlderRef.current) return;
        const topicId = topic === "all" ? null : topic;
        const key = topicId ? chatId + ":" + topicId : chatId;
        if (activeKeyRef.current !== key) return;
        const oldestId = msgs[0].id;
        dbg("loadOlder", { oldestId });
        loadingOlderRef.current = true;
        setOlderLoading(true);
        getJson(
          `/messages?id=${chatId}&limit=100&before_id=${oldestId}` +
            (topicId ? `&topic=${topicId}` : "")
        )
          .then((rows) => {
            loadingOlderRef.current = false;
            setOlderLoading(false);
            if (activeKeyRef.current !== key) return;
            if (!Array.isArray(rows)) {
              // 瞬时失败:hasMore 保持,自动重试(别一次超时就整会话杀死上滚)
              setTimeout(() => {
                if (activeKeyRef.current === key) loadOlder();
              }, 2500);
              return;
            }
            if (!rows.length) {
              hasMoreRef.current = false;
              return;
            }
            // 记住当前顶部消息的 DOM 节点;提交后由 compensate effect 把它钉回视口顶,视口内容不跳
            // 存消息 id 不存节点:提交后按 id 现查,相册重挂也不丢锚点
            manualScrollRef.current = false;
            compensateRef.current = { mid: oldestId, key };
            setMsgsState((old) => {
              const have = new Set(old.map((r) => r.id));
              const added = rows.filter((r) => !have.has(r.id));
              if (!added.length) {
                compensateRef.current = null; // bail 不触发 msgs effect,清掉残留补偿标记
                dbg("prepend-empty");
                return old;
              }
              dbg("prepend", { added: added.length, first: added[0].id });
              const next = [...added, ...old];
              MEM.msgs[key] = next.slice(-10000);
              return next;
            });
            if (rows.length < 100) hasMoreRef.current = false;
          })
          .catch(() => {
            loadingOlderRef.current = false;
            setOlderLoading(false);
          });
      };
      /* 顶部哨兵:哨兵进入视口(含 200px 预取边距)就拉上一页——不依赖 scroll 事件,
         滚轮顶到边界浏览器不发 scroll 事件时照样能加载(官方就是这么做的) */
      useEffect(() => {
        const el = sentinelRef.current;
        const sc = msgsRef.current;
        if (!el || !sc) return;
        const io = new IntersectionObserver(
          (entries) => {
            for (const e of entries) {
              if (e.isIntersecting) loadOlder();
            }
          },
          { root: sc, rootMargin: "600px 0px 0px 0px", threshold: 0 }
        );
        io.observe(el);
        return () => io.disconnect();
      }, [msgs]);
      /* 下载面板"定位":切到对应频道/子分组并锚定到那条消息;比首屏旧就先补拉 */
      const anchorJump = (j) => {
        const anchor = (tries) => {
          requestAnimationFrame(() => {
            const el = msgsRef.current;
            if (!el) return;
            const node = el.querySelector('[data-mid="' + j.mid + '"]');
            if (!node) {
              if (tries < 4) setTimeout(() => anchor(tries + 1), 400);
              else {
                jumpRef.current = null;
                showToast("目标帖子不在已加载范围");
              }
              return;
            }
            jumpingRef.current = true;
            clearTimeout(jumpTimerRef.current);
            jumpTimerRef.current = setTimeout(() => {
              jumpingRef.current = false;
            }, 3500);
            restoredFor.current = j.key; // 定位即视为已恢复,后续 msgs 变化别再抢滚动条
            const r = node.getBoundingClientRect();
            const cr = el.getBoundingClientRect();
            el.scrollTop = Math.max(0, el.scrollTop + r.top - cr.top - 8);
            [250, 800, 2000].forEach((ms) =>
              setTimeout(() => {
                const el2 = msgsRef.current;
                const n2 = el2 && el2.querySelector('[data-mid="' + j.mid + '"]');
                if (!n2 || activeKeyRef.current !== j.key) return;
                const r2 = n2.getBoundingClientRect();
                const c2 = el2.getBoundingClientRect();
                el2.scrollTop = Math.max(0, el2.scrollTop + r2.top - c2.top - 8);
              }, ms)
            );
            jumpRef.current = null;
          });
        };
        anchor(0);
      };
      const jumpToPost = (t) => {
        const tTopic = t.topic || null;
        const key = tTopic ? t.chat + ":" + tTopic : String(t.chat);
        const j = { key, mid: t.mid };
        jumpRef.current = j;
        jumpEnsuredRef.current = null;
        MEM.lastTopic[t.chat] = tTopic || "all";
        persistLastTopic();
        setShowDl(false);
        if (t.chat !== chatId) {
          setChatId(t.chat);
          setTopicState(tTopic || "all");
          return; // 切视图:msgs 提交后由 effect 接手补拉/锚定
        }
        const nowTopic = topic === "all" ? null : topic; // 当前子分组(闭包状态)
        if (tTopic !== nowTopic) {
          setTopicState(tTopic || "all"); // 切子分组:msgs 提交后由 effect 接手
          return;
        }
        const cur = MEM.msgs[key] || [];
        if (cur.length && j.mid >= cur[0].id) {
          anchorJump(j); // 同视图且已覆盖:直接锚,不等 msgs 变化
          return;
        }
        // 未覆盖:补拉合并,提交后 effect 重跑再锚(jumpRef 还在)
        ensureCoversTo(key, cur, j.mid).then((list) => {
          if (activeKeyRef.current !== key) return;
          setMsgsState((old) => {
            const have = new Set(old.map((r) => r.id));
            const added = list.filter((r) => !have.has(r.id));
            if (!added.length) return old;
            const next = [...old, ...added].sort((a, b) => a.id - b.id);
            MEM.msgs[key] = next.slice(-10000);
            return next;
          });
        });
      };
      const onDeleteTask = (t) => {
        postJson("/downloads/delete", { id: t.id })
          .then((r) => {
            showToast(r && r.moved ? "已删除,文件在回收站" : "已删除");
            refreshDownloads();
          })
          .catch((e) => showToast("删除失败:" + e));
      };
      const onDeleteCached = (t) => {
        postJson("/cached/delete", { path: t.path })
          .then(() => {
            showToast("已删除");
            refreshCachedVideos();
          })
          .catch((e) => showToast("删除失败:" + e));
      };
      useEffect(() => {
        const j = jumpRef.current;
        if (!j || !msgs.length) return;
        if (msgsKeyRef.current !== j.key) return;
        if (j.mid < msgs[0].id) {
          if (jumpEnsuredRef.current === j.key + ":" + j.mid) return;
          jumpEnsuredRef.current = j.key + ":" + j.mid;
          const key = j.key;
          ensureCoversTo(key, msgs, j.mid).then((list) => {
            if (activeKeyRef.current !== key) return;
            setMsgsState((old) => {
              const have = new Set(old.map((r) => r.id));
              const added = list.filter((r) => !have.has(r.id));
              if (!added.length) return old;
              const next = [...old, ...added].sort((a, b) => a.id - b.id);
              MEM.msgs[key] = next.slice(-10000);
              return next;
            });
          });
          return; // 合并提交后 effect 重跑,mid 已覆盖 → 走锚定
        }
        anchorJump(j);
      }, [msgs]);
      /** 回到底部:最新已在首屏,直接落底;懒加载/渲染会把底部往下推,纠正几次确保真落底 */
      const loadToEnd = () => {
        if (!msgsRef.current) return;
        jumpingRef.current = true; // 跳转全程不标已读
        dbg("jumpBottom");
        clearTimeout(jumpTimerRef.current);
        jumpTimerRef.current = setTimeout(() => { jumpingRef.current = false; }, 3500);
        requestAnimationFrame(() => {
          if (msgsRef.current)
            msgsRef.current.scrollTo({ top: msgsRef.current.scrollHeight, behavior: "smooth" });
        });
        [900, 2200].forEach((ms) =>
          setTimeout(() => {
            if (msgsRef.current) msgsRef.current.scrollTo({ top: msgsRef.current.scrollHeight });
          }, ms)
        );
      };
      const onScroll = () => {
        if (!chatId || !msgsRef.current) return;
        const el = msgsRef.current;
        if (thread != null) return; // 评论线程的 scrollTop 不写进主列表滚动位置
        const nowDbg = Date.now();
        if (nowDbg - (lastDbgRef.current || 0) > 300) {
          lastDbgRef.current = nowDbg;
          dbg("scroll");
        }
        const nearBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 120;
        const nearTop = el.scrollTop < 160;
        const up = !nearTop;
        const down = !nearBottom;
        setScrollPos((s) => (s.up === up && s.down === down ? s : { up, down }));
        const key = topic === "all" ? chatId : chatId + ":" + topic;
        // 恢复完成前不存位置:首屏渲染自带的 scroll 事件会存下脏 0,把下次恢复钉在顶部
        if (key && restoredFor.current === key) {
          MEM.scrollPos[key] = Math.round(el.scrollTop);
          clearTimeout(posTimerRef.current);
          posTimerRef.current = setTimeout(persistScrollPos, 800);
        }
        if (el.scrollTop < 900) loadOlder(); // 提前预取:慢链路下用户到顶前就开始拉
      };

      useEffect(() => {
        if (!thread) {
          setThreadRows([]);
          setThreadChat(null);
          return;
        }
        setThreadRows([]);
        setErr(null);
        setLoading(true);
        getJson(`/thread?id=${thread.chatId}&mid=${thread.mid}`)
          .then((r) => {
            setThreadChat(r.chat);
            setThreadRows(r.rows);
          })
          .catch((e) => setErr("评论线程：" + e))
          .finally(() => setLoading(false));
      }, [thread]);
      // 进评论线程时消息容器回顶部
      useEffect(() => {
        if (thread && msgsRef.current) msgsRef.current.scrollTop = 0;
      }, [thread]);

      const onThread = (m) => setThread({ chatId, mid: m.id });

      const filtered = useMemo(() => {
        let rows = dialogs;
        if (folder !== "all") {
          const f = folders.find((x) => String(x.id) === folder);
          if (f) {
            const inc = new Set(f.include || []);
            const exc = new Set(f.exclude || []);
            rows = rows.filter((r) => inc.has(r.id) && !exc.has(r.id));
          }
        }
        if (search.trim()) rows = rows.filter((r) => r.title.includes(search.trim()));
        return rows;
      }, [dialogs, folders, folder, search]);

      /* 批量缓存可见性:轮询逐频道足迹+队列进度;当前批消息查哪些已缓存落地 */
      const dlgSig = useMemo(() => (dialogs || []).map((d) => d.id).join(","), [dialogs]);
      useEffect(() => {
        let dead = false;
        const tick = async () => {
          try {
            const titles = (filtered || []).slice(0, 80).map((d) => d.title);
            const r = await postJson("/bulkstats", { titles });
            if (dead) return;
            setBulkStats(r.chats || {});
          } catch {}
        };
        tick();
        const iv = setInterval(tick, 10000);
        return () => {
          dead = true;
          clearInterval(iv);
        };
      }, [dlgSig, filtered, folder, search]);
      useEffect(() => {
        if (!chat || !chat.title || !msgs.length) return;
        let dead = false;
        const ids = msgs.slice(0, 120).map((m) => m.id);
        postJson("/cachecheck", { title: chat.title, ids })
          .then((r) => {
            if (!dead && r && r.cached) setCachedMids(new Set(r.cached));
          })
          .catch(() => {});
        return () => {
          dead = true;
        };
      }, [msgs, chatId, thread, chat]);

      const railItems = useMemo(() => {
        const all = [{ id: "all", title: "所有聊天", icon: "chat", dot: dialogs.reduce((s, d) => s + (d.unread || 0), 0) }];
        const per = folders.map((f) => ({
          id: String(f.id),
          title: f.title,
          icon: "folder",
          dot: dialogs
            .filter((d) => (f.include || []).includes(d.id) && !(f.exclude || []).includes(d.id))
            .reduce((s, d) => s + (d.unread || 0), 0),
        }));
        return [...all, ...per];
      }, [folders, dialogs]);

      const openChat = (id) => {
        setChatId(id);
        setDrawer(false);
        setThread(null); // 切会话时清掉评论线程,视图不旧线程残留
        setErr(null);
        setDialogs((old) => old.map((d) => (d.id === id ? { ...d, unread: 0 } : d)));
      };

      const onDownloadIn = (cid, m) => {
        if (!cid) return;
        postJson("/download", { chat: cid, id: m.id, out: dlDir, topic: cid === chatId && topic !== "all" ? topic : undefined })
          .then((r) => {
            refreshDownloads();
            const t = r && r.task;
            showToast(t && t.status === "done" ? "本地已有：" + t.path : "已加入下载队列");
          })
          .catch((e) => showToast("下载失败：" + e));
      };
      const onDownload = (m) => onDownloadIn(chatId, m);

      const saveDir = () => {
        const v = dlDir.trim();
        if (!v) return;
        setDlDir(v);
        const next = [v, ...recentDirs.filter((d) => d !== v)].slice(0, 6);
        setRecentDirs(next);
        MEM.recentDirs = next;
        persist();
        showToast("目录已保存");
      };

      const playLocal = (t) => {
        const url = API + "/file?path=" + encodeURIComponent(t.path);
        const kind = /\.(mp4|mkv|webm|mov|m4v|avi|flv|wmv|ogv|3gp)$/i.test(t.name)
          ? "video"
          : /\.(mp3|wav|ogg|oga|flac|aac|m4a|opus|wma)$/i.test(t.name)
            ? "audio"
            : /\.(jpg|jpeg|png|webp|gif)$/i.test(t.name)
              ? "image"
              : null;
        if (!kind) {
          // 非媒体文件(pdf/zip 等)不进查看器,避免坏 <video>
          showToast("本地文件,请用 VLC 打开");
          return;
        }
        setViewer({ url, kind, msg: null });
      };

      const retryTask = (t) => {
        postJson("/download", { chat: t.chat, id: t.mid, out: dlDir, topic: t.topic || undefined })
          .then(() => refreshDownloads())
          .catch((e) => showToast("重试失败：" + e));
      };

      const queueAct = (action, id, value) => {
        const body = { action };
        if (id !== undefined && id !== null) body.id = id;
        if (value !== undefined) body.value = value;
        postJson("/queue", body).then((s) => setQSnap(s)).catch((e) => showToast("队列操作失败：" + e));
      };
      const reorderQueue = (fromId, toId) => {
        const items = (qSnap && qSnap.items) || [];
        const pend = items.filter((x) => x.status === "pending").map((x) => x.id);
        const fi = pend.indexOf(fromId);
        const ti = pend.indexOf(toId);
        if (fi < 0 || ti < 0 || fi === ti) return;
        pend.splice(ti, 0, pend.splice(fi, 1)[0]);
        postJson("/queue", { action: "reorder", order: pend }).then((s) => setQSnap(s)).catch(() => {});
      };
      const addToQueue = (cid, topic, title) => {
        postJson("/queue", { action: "add", cid, topic: topic || null, title })
          .then((s) => { setQSnap(s); showToast("已加入缓存队列"); })
          .catch((e) => showToast("加入队列失败：" + e));
      };
      const ctxFor = (e, items) => {
        e.preventDefault();
        e.stopPropagation();
        setCtxMenu({ x: Math.min(e.clientX, window.innerWidth - 190), y: Math.min(e.clientY, window.innerHeight - 60), items });
      };
      const delCached = (v) => {
        postJson("/cached/delete", { path: v.path })
          .then(() => loadCachedVids(cvSearch))
          .catch((e) => showToast("删除失败：" + e));
      };

      const onPlayVlc = (m, cid) => {
        const c = cid ?? chatId; // 跨频道查看器打开的媒体用消息自带的 cid
        if (!c) return;
        postJson("/play", { chat: c, id: m.id, topic: c === chatId && topic !== "all" ? topic : undefined })
          .then(() => showToast("已交给 VLC"))
          .catch((e) => showToast("VLC 播放失败：" + e));
      };

      const srcOf = (m, cid) => {
        const c = cid ?? chatId;
        const local = localBy[c + ":" + m.id];
        return local
          ? API + "/file?path=" + encodeURIComponent(local)
          : API + "/stream?chat=" + c + "&id=" + m.id +
            (c === chatId && topic !== "all" ? "&topic=" + topic : "");
      };

      const onPlayVlcPath = (path) => {
        postJson("/play", { path })
          .then(() => showToast("已交给 VLC"))
          .catch((e) => showToast("VLC 播放失败：" + e));
      };

      const [cacheStats, setCacheStats] = useState(null);
      const [scopeOpen, setScopeOpen] = useState(false);
      const [scopeCheck, setScopeCheck] = useState([]);
      const [pf, setPf] = useState(null);
      useEffect(() => {
        if (!chatId) {
          setPf(null);
          return;
        }
        let on = true;
        let timer = null;
        const poll = () => {
          getJson(`/prefetch?chat=${chatId}`)
            .then((st) => {
              if (!on) return;
              setPf(st);
              if (st && st.state === "running") timer = setTimeout(poll, 4000);
            })
            .catch(() => {});
        };
        poll();
        return () => {
          on = false;
          if (timer) clearTimeout(timer);
        };
      }, [chatId]);
      const refreshStats = useCallback(() => {
        getJson("/cache/stats").then(setCacheStats).catch(() => {});
      }, []);
      useEffect(() => {
        if (showDl) refreshStats();
      }, [showDl, refreshStats]);
      const gb = (b) => ((b || 0) / 1073741824).toFixed(1);
      const mb = (b) => Math.round((b || 0) / 1048576);
      const cleanLru = () => {
        postJson("/cache/clean", { mode: "lru" })
          .then((r) => {
            setCacheStats(r.stats);
            showToast("超上限清理：" + r.removed + " 条");
          })
          .catch((e) => showToast("清理失败：" + e));
      };
      const openScope = () => {
        getJson("/cache/scope")
          .then((r) => {
            let ids = r.ids;
            if (!ids) {
              ids = folders
                .filter((f) => (r.defaultTitles || []).includes(f.title))
                .map((f) => String(f.id));
            }
            setScopeCheck(ids || []);
            setScopeOpen(true);
          })
          .catch(() => {
            setScopeCheck([]);
            setScopeOpen(true);
          });
      };

      const saveScope = () => {
        // 分组列表还没加载出来就别存：空列表点保存等于把清单写没（2026-12-26 事故形态之一）
        if (!folders.length) {
          showToast("分组列表加载中，稍后再存");
          return;
        }
        // 顺带存标题（只作展示/回读，匹配仍按 id）
        const titles = {};
        for (const f of folders) {
          if (scopeCheck.includes(String(f.id))) titles[String(f.id)] = f.title || "";
        }
        postJson("/cache/scope", { ids: scopeCheck, titles })
          .then(() => {
            setScopeOpen(false);
            showToast("缓存范围已保存");
          })
          .catch((e) => showToast("保存失败：" + e));
      };

      const cleanAll = () => {
        if (!window.confirm("清空全部流缓存？（不动下载文件和文字镜像）")) return;
        postJson("/cache/clean", { mode: "streams-all" })
          .then((r) => {
            setCacheStats(r.stats);
            showToast("流缓存已清空");
          })
          .catch((e) => showToast("清理失败：" + e));
      };

      /** 弹出播放/看图（全屏查看器） */
      const onExpand = (m, list, gi) => {
        if (!chatId) return;
        const kind = mediaKind(m);
        const glist = list && list.length ? list : [m];
        const gidx = gi != null ? gi : 0;
        const local = localBy[chatId + ":" + m.id];
        if (kind === "image") {
          setViewer({ list: glist, gi: gidx, loading: true, msg: m });
          return;
        }
        if (local) {
          setViewer({ url: API + "/file?path=" + encodeURIComponent(local), kind, msg: m });
          return;
        }
        setViewer({
          url: API + "/stream?chat=" + chatId + "&id=" + m.id +
            (topic !== "all" ? "&topic=" + topic : ""),
          kind: kind === "audio" ? "audio" : "video",
          msg: m,
        });
      };

      /** 链接展开卡里的媒体：跨频道查看/下载（viewer 带 cid） */
      const onExpandIn = (cid, m, list, gi) => {
        const kind = mediaKind(m);
        const glist = list && list.length ? list : [m];
        if (kind === "image") {
          setViewer({ list: glist, gi: gi != null ? gi : 0, loading: true, msg: m, cid });
          return;
        }
        const local = localBy[cid + ":" + m.id];
        if (local) {
          setViewer({ url: API + "/file?path=" + encodeURIComponent(local), kind, msg: m, cid });
          return;
        }
        setViewer({
          url: API + "/stream?chat=" + cid + "&id=" + m.id,
          kind: kind === "audio" ? "audio" : "video",
          msg: m,
          cid,
        });
      };

      const inThread = thread != null;
      const viewMsgs = inThread ? threadRows : msgs;
      const viewChat = inThread ? threadChat : chatId;
      // 已读视图 key:频道=chatId,话题=chatId:topic;评论线程暂不做已读记录
      const viewKey = inThread ? null : topic === "all" ? chatId : chatId + ":" + topic;
      const wmNow = viewKey != null ? readWmOf(viewKey) : 0;

      /** 滚进视口自动标已读:只推进本地水位,不同步 TG 服务器;节流 bump 让绿勾角标跟上 */
      useEffect(() => {
        const el = msgsRef.current;
        if (!el || inThread || viewKey == null || !viewMsgs.length) return;
        const io = new IntersectionObserver(
          (entries) => {
            if (jumpingRef.current) return; // 跳转路过不算已读,落定后恢复
            // 切换瞬间 msgs 还挂着旧视图、viewKey 已是新 key:别把旧消息 id 误标进新视图的水位
            if (msgsKeyRef.current !== viewKey) return;
            let changed = false;
            for (const en of entries) {
              if (!en.isIntersecting) continue;
              const mid = Number(en.target.getAttribute("data-mid"));
              if (mid && markRead(viewKey, mid)) {
                changed = true;
                io.unobserve(en.target);
              }
            }
            if (changed) notifyRead();
          },
          { root: el, threshold: 0.15 }
        );
        el.querySelectorAll("[data-mid]").forEach((n) => io.observe(n));
        return () => io.disconnect();
      }, [viewMsgs, viewKey, inThread, readVer]);

      // 查看器组内翻页：当前图加载原图（缓存优先）
      useEffect(() => {
        if (!viewer || !viewer.list) return;
        const cur = viewer.list[viewer.gi];
        if (!cur || mediaKind(cur) !== "image") return;
        let on = true;
        const vkey = (viewer.cid || viewChat) + ":"; // 消息 id 按频道独立编号,缓存键必须带频道
        const cachedUrl = MEM.urlCache[vkey + cur.id];
        if (cachedUrl) {
          setViewer((v) =>
            v && v.list === viewer.list && v.gi === viewer.gi
              ? { ...v, url: cachedUrl, kind: "image", loading: false, msg: cur }
              : v
          );
        } else {
          setViewer((v) =>
            v && v.list === viewer.list && v.gi === viewer.gi ? { ...v, loading: true, error: null } : v
          );
          getJson(`/media?chat=${viewer.cid || viewChat}&id=${cur.id}`)
          .then((r) => {
            const u = API + "/file?path=" + encodeURIComponent(r.path);
            MEM.urlCache[vkey + cur.id] = u;
            trimCache(MEM.urlCache, 200);
            if (on)
              setViewer((v) =>
                v && v.list === viewer.list && v.gi === viewer.gi
                  ? { ...v, url: u, kind: "image", loading: false, msg: cur }
                  : v
              );
          })
          .catch((e) => {
            if (on)
              setViewer((v) =>
                v && v.list === viewer.list && v.gi === viewer.gi ? { ...v, error: String(e), loading: false } : v
              );
          });
        }
        // 邻图预取：翻过去秒出
        [viewer.gi + 1, viewer.gi - 1].forEach((i) => {
          const n = viewer.list[i];
          if (n && mediaKind(n) === "image" && !MEM.urlCache[vkey + n.id]) {
            getJson(`/media?chat=${viewer.cid || viewChat}&id=${n.id}`)
              .then((r) => {
                MEM.urlCache[vkey + n.id] = API + "/file?path=" + encodeURIComponent(r.path);
                trimCache(MEM.urlCache, 200);
              })
              .catch(() => {});
          }
        });
        return () => {
          on = false;
        };
      }, [viewer && viewer.list, viewer && viewer.gi, viewer && viewer.cid, viewChat]);

      // 键盘：左右翻图、Esc 关（单图/单视频查看器也要能 Esc）
      useEffect(() => {
        if (!viewer) return;
        const onKey = (e) => {
          if (e.key === "Escape") {
            setViewer(null);
            return;
          }
          if (!viewer.list || viewer.list.length < 2) return;
          if (e.key === "ArrowLeft")
            setViewer((v) => (v && v.gi > 0 ? { ...v, gi: v.gi - 1, loading: true, error: null } : v));
          if (e.key === "ArrowRight")
            setViewer((v) => (v && v.gi < v.list.length - 1 ? { ...v, gi: v.gi + 1, loading: true, error: null } : v));
        };
        window.addEventListener("keydown", onKey);
        return () => window.removeEventListener("keydown", onKey);
      }, [viewer && viewer.list, viewer && viewer.gi]);


      return h(
        "div",
        { className: "tgv-root" + (listCollapsed ? " tgv-collapsed" : "") },
        h("style", null, CSS),
        h(
          "nav",
          { className: "tgv-rail" },
          railItems.map((f) =>
            h(
              "div",
              { key: f.id, className: "tgv-rail-item" + (folder === f.id ? " on" : ""), onClick: () => setFolder(f.id), title: f.title },
              f.dot > 0 ? h("span", { className: "dot" }, f.dot > 999 ? "999+" : f.dot) : null,
              h(
                "div",
                { style: { color: folder === f.id ? "var(--dsw-alias-label-primary, #e8ecf3)" : "var(--dsw-alias-label-secondary, #7d8b9d)" } },
                ic(f.icon, 20)
              ),
              h("div", { className: "nm" }, f.title)
            )
          ),
          h("div", { className: "tgv-rail-grow" }),
          h(
            "div",
            {
              className: "tgv-rail-item",
              title: "下载管理",
              onClick: () => window.dispatchEvent(new CustomEvent("tgv-overlay", { detail: { what: "dl" } })),
            },
            h("div", { style: { color: "var(--dsw-alias-label-secondary, #7d8b9d)" } }, ic("download", 20)),
            h("div", { className: "nm" }, "下载管理")
          ),
          h(
            "div",
            {
              className: "tgv-rail-item",
              title: "缓存管理",
              onClick: () => window.dispatchEvent(new CustomEvent("tgv-overlay", { detail: { what: "queue" } })),
            },
            h("div", { style: { color: "var(--dsw-alias-label-secondary, #7d8b9d)" } }, ic("hdd", 20)),
            h("div", { className: "nm" }, "缓存管理")
          )
        ),
        h(
          "section",
          { className: "tgv-list" },
          h("div", { className: "tgv-search" },
            h("input", { value: search, placeholder: "搜索", onChange: (e) => setSearch(e.target.value) })
          ),
          h(
            "div",
            { className: "tgv-edge", title: "收起频道列表", onClick: () => setListCollapsed(true) },
            ic("chevL", 14)
          ),
          h(
            "div",
            { className: "tgv-chats" },
            listLoading && !dialogs.length
              ? h(
                  "div",
                  {
                    className: "tgv-dlempty",
                    style: { display: "flex", gap: 8, alignItems: "center", justifyContent: "center" },
                  },
                  h("span", { className: "tgv-spin" }),
                  "加载中…"
                )
              : null,
            filtered.map((d) =>
              h(
                "div",
                {
                  key: d.id,
                  className: "tgv-chat" + (d.id === chatId ? " on" : ""),
                  onClick: () => openChat(d.id),
                  onContextMenu: (e) => ctxFor(e, [
                    {
                      label: "加入缓存队列",
                      disabled: d.banned,
                      title: d.banned ? "频道被封 · 仅本地缓存" : "",
                      onClick: () => addToQueue(d.id, null, d.title),
                    },
                  ]),
                },
                h(Ava, { id: d.id, color: d.color, ch: (d.title || "?")[0] }),
                h(
                  "div",
                  { className: "mid" },
                  h("div", { className: "row1" },
                    h("span", { className: "nm" }, d.title),
                    d.banned ? h("span", { className: "tgv-bbadge", title: "频道被封 · 仅本地缓存" }, "封禁") : null,
                    d.pinned ? h("span", { className: "tm" }, ic("pin", 12)) : null,
                    h("span", { className: "tm" }, fmtListTime(d.time))
                  ),
                  h("div", { className: "row2" },
                    bulkStats[d.title] && bulkStats[d.title].files > 0
                      ? h(
                          "span",
                          {
                            className: "tgv-cbadge",
                            title:
                              "本地缓存 " + bulkStats[d.title].files + " 个文件 · " +
                              (bulkStats[d.title].bytes / 1048576).toFixed(1) + " MB · " + bulkStats[d.title].mids + " 帖",
                          },
                          ic("hdd", 12),
                          (bulkStats[d.title].bytes / 1048576).toFixed(1) + "M"
                        )
                      : null,
                    h("span", { className: "pv" }, d.preview || (d.kind === "Channel" ? "频道" : "会话")),
                    d.unread > 0 ? h("span", { className: "bd" }, d.unread > 999 ? "999+" : d.unread) : null
                  )
                )
              )
            )
          )
        ),
        h(
          "section",
          { className: "tgv-view" },
            listCollapsed
              ? h(
                  "div",
                  { className: "tgv-fab", title: "展开频道列表", onClick: () => setListCollapsed(false) },
                  ic("chevR", 16)
                )
              : null,
            queueOpen
              ? h(QueueDrawer, {
                  snap: qSnap,
                  onClose: () => setQueueOpen(false),
                  act: queueAct,
                  onReorder: reorderQueue,
                })
              : null,
          inThread
            ? h(
                "header",
                { className: "tgv-vhead" },
                h("button", { className: "tgv-iconbtn", title: "返回频道", onClick: () => setThread(null) }, ic("back", 18)),
                h(
                  "button",
                  {
                    className: "tgv-iconbtn",
                    title: listCollapsed ? "展开频道列表" : "收起频道列表",
                    onClick: () => setListCollapsed(!listCollapsed),
                  },
                  ic(listCollapsed ? "chevR" : "chevL", 18)
                ),
                h("div", null,
                  h("div", { className: "nm" }, "评论"),
                  h("div", { className: "sub" }, chat ? `${chat.title} · #${thread.mid}` : "")
                ),
                h("div", { className: "tgv-grow" })
              )
            : chat
              ? h(
                  "header",
                  { className: "tgv-vhead" },
                  h("div", null,
                    h("div", { className: "nm" }, chat.title,
                      chat.banned ? h("span", { className: "tgv-bbadge", title: "频道被封 · 仅本地缓存" }, "已封禁 · 本地缓存") : null),
                    h("div", { className: "sub" }, channel ? `${channel.participants ?? "?"} 位成员` : "")
                  ),
                  pf && pf.state === "running"
                    ? h(
                        "span",
                        { className: "tgv-pfpill", title: "后台预抓文字+图片中" },
                        "预抓 " + (pf.msgs || 0) + " 文 " + (pf.imgsDone || 0) + "/" + (pf.imgs || 0) + " 图"
                      )
                    : pf && pf.persisted && pf.state === "done"
                      ? h(
                          "span",
                          {
                            className: "tgv-pfpill",
                            title: "预抓已完成 · 水位 #" + (pf.head || "?") + " · 再触发只补新消息",
                          },
                          "已预抓 " + (pf.msgs || 0) + " 文"
                        )
                      : pf && pf.persisted && pf.state === "stopped"
                        ? h(
                            "span",
                            {
                              className: "tgv-pfpill",
                              title: "预抓被停 · 游标 #" + (pf.cursor || "?") + " · 可续扫不重头",
                            },
                            "预抓已停 · 可续"
                          )
                        : null,
                  h("div", { className: "tgv-grow" }),
                  h(
                    "button",
                    { className: "tgv-iconbtn", title: "刷新本频道消息", onClick: refreshChat },
                    ic("refresh", 18)
                  ),
                  h(
                    "button",
                    { className: "tgv-iconbtn", title: "刷新频道与分组", onClick: refreshLists },
                    ic("folder", 18)
                  ),
                  h(
                    "button",
                    {
                      className: "tgv-iconbtn",
                      title: listCollapsed ? "展开频道列表" : "收起频道列表",
                      onClick: () => setListCollapsed(!listCollapsed),
                    },
                    ic(listCollapsed ? "chevR" : "chevL", 18)
                  ),
                  topics.length
                    ? h(
                        "button",
                        {
                          className: "tgv-iconbtn",
                          title: topicMode === "h" ? "话题改为左侧竖栏" : "话题改为顶部横条",
                          onClick: () => setTopicMode(topicMode === "h" ? "v" : "h"),
                        },
                        ic("cols", 18)
                      )
                    : null,
                  h("button", { className: "tgv-iconbtn", title: "频道信息", onClick: () => setDrawer(!drawer) }, ic("info", 18))
                )
              : h(
                  "header",
                  { className: "tgv-vhead" },
                  h("div", { className: "sub" }, "选择一个会话"),
                  h("div", { className: "tgv-grow" }),
                  h(
                    "button",
                    {
                      className: "tgv-iconbtn",
                      title: listCollapsed ? "展开频道列表" : "收起频道列表",
                      onClick: () => setListCollapsed(!listCollapsed),
                    },
                    ic(listCollapsed ? "chevR" : "chevL", 18)
                  )
                ),
          err
            ? h(
                "div",
                { className: "tgv-err" },
                h("span", null, err),
                h(
                  "button",
                  { className: "tgv-dlact", style: { marginLeft: 10 }, onClick: () => setErr(null) },
                  "关闭"
                )
              )
            : null,
          h(
            "div",
            { className: "tgv-body" },
            topicMode === "v" && topics.length && !inThread
              ? h(
                  "div",
                  { className: "tgv-vtopics" },
                  h(
                    "div",
                    { className: "tgv-vtopic" + (topic === "all" ? " on" : ""), onClick: () => pickTopic("all") },
                    "全部"
                  ),
                  topics.map((t) =>
                    h(
                      "div",
                      {
                        key: t.id, className: "tgv-vtopic" + (topic === t.id ? " on" : ""), onClick: () => pickTopic(t.id),
                        onContextMenu: (e) => ctxFor(e, [
                          { label: "加入缓存队列", onClick: () => addToQueue(chatId, t.id, t.title + " · 分组") },
                        ]),
                      },
                      t.title,
                      h("span", {
                        className: "tgv-tcache" + (t.cached ? "" : " off"),
                        title: t.cached ? "有本地缓存（" + (t.cached_rows || 0) + " 条）" : "无本地缓存",
                      }, t.cached ? "●" : "○")
                    )
                  )
                )
              : null,
            h(
              "div",
              { className: "tgv-right" },
              topicMode === "h" && topics.length && !inThread
                ? h(
                    "div",
                    { className: "tgv-chips" },
                    h(
                      "div",
                      { className: "tgv-chip" + (topic === "all" ? " on" : ""), onClick: () => pickTopic("all") },
                      "全部"
                    ),
                    topics.map((t) =>
                      h(
                        "div",
                        {
                          key: t.id, className: "tgv-chip" + (topic === t.id ? " on" : ""), onClick: () => pickTopic(t.id),
                          onContextMenu: (e) => ctxFor(e, [
                            { label: "加入缓存队列", onClick: () => addToQueue(chatId, t.id, t.title + " · 分组") },
                          ]),
                        },
                        t.title,
                        h("span", {
                          className: "tgv-tcache" + (t.cached ? "" : " off"),
                          title: t.cached ? "有本地缓存（" + (t.cached_rows || 0) + " 条）" : "无本地缓存",
                        }, t.cached ? "●" : "○")
                      )
                    )
                  )
                : null,
              inThread || chat
                ? h(
                    "div",
                    { className: "tgv-msgs", ref: msgsRef, onScroll },
                    h("div", { ref: sentinelRef, key: "sentinel", style: { height: 1, flex: "none" } }),
                    olderLoading
                      ? h("div", { className: "tgv-oldload" }, "加载更早的消息…")
                      : null,
                    loading && !viewMsgs.length
                      ? h(
                          "div",
                          { className: "tgv-empty", style: { gap: 8 } },
                          h("span", { className: "tgv-spin" }),
                          "加载中…"
                        )
                      : null,
                    buildItems(viewMsgs).map((it) =>
                      it.single
                        ? h(MsgBlock, { m: it.single, cached: cachedMids.has(it.single.id), prev: it.prevMsg, chatId: viewChat, dl, dlPath: localBy[viewChat + ":" + it.single.id], onDownload, onExpand, onPlayVlc, onThread, inThread, onExpandIn, onDownloadIn, wm: wmNow, key: it.single.id })
                        : h(Album, { ms: it.ms, chatId: viewChat, dl, onExpand, onDownload, srcOf, prevMsg: it.prevMsg, onThread, wm: wmNow, onPlayVlc, key: it.ms[0].id })
                    )
                  )
                : h("div", { className: "tgv-empty" }, "左侧选一个频道/会话"),
              chat && !inThread ? h("div", { className: "tgv-notice" }, "此群组不允许发送消息。") : null,
              !inThread && msgs.length && (scrollPos.up || scrollPos.down)
                ? h(
                    "div",
                    { className: "tgv-sbtns" },
                    scrollPos.up
                      ? h(
                          "button",
                          {
                            className: "tgv-sbtn",
                            title: "回到顶部",
                            onClick: () => {
                              // 精准跳到频道第一条;路过的内容不标已读
                              jumpingRef.current = true;
                              dbg("jumpTop");
                              clearTimeout(jumpTimerRef.current);
                              jumpTimerRef.current = setTimeout(() => {
                                jumpingRef.current = false;
                                // 跳完若真在顶部,补触发一次上翻加载(途中被门挡掉的哨兵)
                                const el2 = msgsRef.current;
                                if (el2 && el2.scrollTop < 900) loadOlder();
                              }, 1500);
                              if (msgsRef.current) msgsRef.current.scrollTo({ top: 0, behavior: "smooth" });
                            },
                          },
                          ic("chevUp", 18)
                        )
                      : null,
                    scrollPos.down
                      ? h(
                          "button",
                          {
                            className: "tgv-sbtn",
                            title: "回到底部",
                            onClick: () => loadToEnd(),
                          },
                          ic("chevDown", 18)
                        )
                      : null
                  )
                : null
            )
          ),
          drawer && chat
            ? h(
                "aside",
                { className: "tgv-drawer" },
                h(Ava, { id: chat.id, color: chat.color, ch: chat.title[0], size: 84, round: true }),
                h("div", { className: "nm" }, chat.title),
                h("div", { className: "tgv-kv" }, h("span", null, "成员"), h("b", null, channel ? channel.participants ?? "?" : "…")),
                h("div", { className: "tgv-kv" }, h("span", null, "简介"), h("b", null, channel && channel.about ? channel.about.slice(0, 40) : "—")),
                h("div", { className: "tgv-kv" }, h("span", null, "链接"), h("b", null, chat.link || "—")),
                h("button", { className: "tgv-more", onClick: () => setDrawer(false) }, "关闭")
              )
            : null
        ),
        viewer
          ? h(
              "div",
              { className: "tgv-modal", onClick: () => setViewer(null) },
              h(
                "div",
                { className: "inner", onClick: (e) => e.stopPropagation() },
                h(
                  "div",
                  { className: "stage" },
                  viewer.error
                    ? h("div", { className: "tgv-err" }, viewer.error)
                    : viewer.loading
                      ? h("div", { className: "tgv-empty" }, "拉取媒体中…")
                      : viewer.kind === "video"
                        ? h("video", { src: viewer.url, controls: true, autoPlay: true, preload: "auto" })
                        : viewer.kind === "audio"
                          ? h("audio", { src: viewer.url, controls: true, autoPlay: true })
                          : h("img", { src: viewer.url }),
                  h(
                    "div",
                    { className: "xhover" },
                    h(
                      "button",
                      { className: "xclose", title: "关闭（Esc）", onClick: () => setViewer(null) },
                      ic("close", 18)
                    )
                  )
                ),
                h(
                  "div",
                  { className: "bar" },
                  h("span", null, viewer.msg ? "#" + viewer.msg.id : ""),
                  viewer.list && viewer.list.length > 1
                    ? h(
                        "span",
                        { style: { display: "inline-flex", alignItems: "center", gap: 6 } },
                        h(
                          "button",
                          { className: "tgv-dlact", disabled: viewer.gi <= 0, onClick: () => setViewer((v) => ({ ...v, gi: v.gi - 1, loading: true, error: null })) },
                          "上一张"
                        ),
                        h(
                          "span",
                          { style: { fontSize: 12, color: "var(--dsw-alias-label-secondary, #708499)" } },
                          viewer.gi + 1 + " / " + viewer.list.length
                        ),
                        h(
                          "button",
                          { className: "tgv-dlact", disabled: viewer.gi >= viewer.list.length - 1, onClick: () => setViewer((v) => ({ ...v, gi: v.gi + 1, loading: true, error: null })) },
                          "下一张"
                        )
                      )
                    : null,
                  viewer.msg
                    ? h("button", { className: "tgv-more", onClick: () => onPlayVlc(viewer.msg, viewer.cid) }, "VLC")
                    : null,
                  h("button", { className: "tgv-more", onClick: () => setViewer(null) }, "关闭")
                )
              )
            )
          : null,
        showDl
          ? h(
              "div",
              { className: "tgv-dlpanel" },
              h(
                "div",
                { className: "tgv-dltop" },
                h("span", { className: "tgv-dltitle" }, "下载管理"),
                h("span", { className: "tgv-dlcount" },
                  dlTab === "dl"
                    ? downloads.length + " 个任务 · " + dlActive + " 进行中"
                    : cachedVids.length + " 条缓存视频"),
                h("div", { className: "tgv-dlgrow" }),
                h("button", { className: "tgv-xbtn", title: "关闭", onClick: () => setShowDl(false) }, "✕")
              ),
              /* BUG-1 修复（2026-12-27）：页签互斥 + 全面板唯一滚动区。
                 病根是加法生长——缓存视频列表后来插入下载面板，与下载任务列表
                 各自带 overflow-y:auto 的 flex:1 容器平分面板高度 → 双滚动条
                 各占半屏；且同一批缓存视频有两个数据源（/cachedvids 与
                 /cached-videos）各自渲染、互不去重。 */
              h(
                "div",
                { className: "tgv-chipsf" },
                h("span", {
                  className: "tgv-chipf" + (dlTab === "dl" ? " on" : ""),
                  onClick: () => setDlTab("dl"),
                }, "下载任务"),
                h("span", {
                  className: "tgv-chipf" + (dlTab === "cv" ? " on" : ""),
                  onClick: () => setDlTab("cv"),
                }, "缓存视频")
              ),
              dlTab === "dl"
                ? h(
                    "div",
                    { className: "tgv-chipsf" },
                    [["all", "全部"], ["active", "进行中"], ["error", "失败"], ["done", "完成"]].map(([k, lab]) =>
                      h("span", {
                        key: k, className: "tgv-chipf" + (dlFilter === k ? " on" : ""),
                        onClick: () => setDlFilter(k),
                      }, lab)
                    )
                  )
                : null,
              dlTab === "dl"
                ? h(
                    "div",
                    { className: "tgv-dldirrow" },
                    h("span", { className: "tgv-dllabel" }, "保存到"),
                    h("input", { className: "tgv-dldir", value: dlDir, placeholder: "下载目录", onChange: (e) => setDlDir(e.target.value) }),
                    h("button", { className: "tgv-dlact", onClick: saveDir }, "保存")
                  )
                : null,
              dlTab === "dl" && recentDirs.length
                ? h(
                    "div",
                    { className: "tgv-dlrecents" },
                    recentDirs.map((d) =>
                      h("button", { key: d, className: "tgv-dlact", onClick: () => setDlDir(d), title: d }, d.split("\\").filter(Boolean).pop() || d)
                    )
                  )
                : null,
              dlTab === "cv"
                ? h(
                    "div",
                    { className: "tgv-dldirrow" },
                    h("span", { className: "tgv-dllabel" }, "搜索"),
                    h("input", {
                      className: "tgv-dlsearch", style: { flex: 1 }, value: cvSearch,
                      placeholder: "搜文件名/频道",
                      onChange: (e) => setCvSearch(e.target.value),
                      onKeyDown: (e) => { if (e.key === "Enter") loadCachedVids(cvSearch); },
                    })
                  )
                : null,
              dlTab === "cv"
                ? h(
                    "div",
                    { className: "tgv-dldirrow" },
                    h("span", { className: "tgv-dllabel" }, "缓存"),
                    h(
                      "span",
                      { className: "tgv-dlmeta", style: { flex: 1, margin: 0 } },
                      cacheStats
                        ? "流 " + gb(cacheStats.streams.bytes) + "GB(" + cacheStats.streams.count +
                          " 条) · 缩略 " + mb(cacheStats.thumbs.bytes) + "MB · 镜像 " + mb(cacheStats.mirror.bytes) +
                          "MB · 上限 " + gb(cacheStats.capBytes) + "GB"
                        : ""
                    ),
                    h("button", { className: "tgv-dlact", onClick: cleanLru }, "清理超上限"),
                    h("button", { className: "tgv-dlact", onClick: cleanAll }, "清流缓存")
                  )
                : null,
              /* 唯一滚动区：两页签互斥渲染，全面板仅此一个 .tgv-dllist（flex:1 overflow-y:auto） */
              h(
                "div",
                { className: "tgv-dllist" },
                dlTab === "dl"
                  ? (downloads.length === 0
                      ? h("div", { className: "tgv-dlempty" }, "暂无下载任务")
                      : h(
                          "div",
                          { className: "tgv-dlgrid" },
                          downloads
                            .filter((t) =>
                              dlFilter === "all"
                                ? true
                                : dlFilter === "active"
                                  ? t.status === "downloading" || t.status === "queued"
                                  : dlFilter === "error"
                                    ? t.status === "error"
                                    : t.status === "done")
                            .map((t) =>
                          h(DlRow, {
                            t,
                            key: t.id,
                            title: (dialogs.find((d) => d.id === t.chat) || {}).title,
                            topicTitle: t.topic_title,
                            onPlay: playLocal,
                            onRetry: retryTask,
                            onPlayVlc: onPlayVlcPath,
                            onJump: jumpToPost,
                            onDelete: onDeleteTask,
                          })
                        )
                      ))
                  : [
                      cachedVids.length === 0
                        ? h("div", { className: "tgv-dlempty", key: "cv-empty" }, "无缓存视频" + (cvSearch ? " · 搜不到" : ""))
                        : cachedVids.map((v) =>
                            h(CachedVidRow, {
                              v, key: v.path, onPlay: playLocal, onVlc: onPlayVlcPath,
                              onJump: jumpToPost, onDelete: delCached,
                            })
                          ),
                      (() => {
                        /* 数据收敛：/cached-videos 里既不在下载任务、也不在上方 bulk
                           列表的（根缓存/流缓存来源）才在此出现——每条缓存只展示一次 */
                        const seen = new Set(
                          cachedVids
                            .map((v) => (v.chat != null && v.mid != null ? v.chat + ":" + v.mid : null))
                            .filter(Boolean)
                        );
                        const extra = cachedVideos.filter((cv) => {
                          if (downloads.some((d) => d.chat === cv.chat && d.mid === cv.mid && d.status === "done")) return false;
                          const k = cv.chat != null && cv.mid != null ? cv.chat + ":" + cv.mid : null;
                          return !(k && seen.has(k));
                        });
                        if (!extra.length) return null;
                        return [
                          h("div", {
                            className: "tgv-dlsection", key: "cached-h",
                            title: "根缓存与流缓存中的视频，不在上方 bulk 归档列表里",
                          }, "其他本地缓存 · " + extra.length + " 个"),
                          h(
                            "div",
                            { className: "tgv-dlgrid", key: "cached-g" },
                            extra.map((cv) =>
                              h(DlRow, {
                                t: { ...cv, id: "cache_" + cv.chat + "_" + cv.mid, status: "done" },
                                key: "cache_" + cv.chat + "_" + cv.mid,
                                title: (dialogs.find((d) => d.id === cv.chat) || {}).title,
                                onPlay: playLocal,
                                onPlayVlc: onPlayVlcPath,
                                onJump: jumpToPost,
                                onDelete: onDeleteCached,
                                cachedOnly: true,
                              })
                            )
                          ),
                        ];
                      })(),
                    ]
              )
            )
          : null,
        scopeOpen
          ? h(
              "div",
              { className: "tgv-modal", onClick: () => setScopeOpen(false) },
              h(
                "div",
                {
                  className: "inner",
                  onClick: (e) => e.stopPropagation(),
                  style: { maxWidth: 480 },
                },
                h(
                  "div",
                  {
                    style: {
                      padding: "14px 16px 6px",
                      fontSize: 15,
                      fontWeight: 700,
                      color: "var(--dsw-alias-label-primary, #f5f5f5)",
                    },
                  },
                  "缓存范围"
                ),
                h(
                  "div",
                  {
                    style: {
                      padding: "0 16px 10px",
                      fontSize: 12,
                      color: "var(--dsw-alias-label-secondary, #708499)",
                    },
                  },
                  "勾选的分组才落本地（文字镜像 / 流缓存 / 缩略图）；未勾选的只读缓存不写。查看器里点开过的原图始终缓存。"
                ),
                h(
                  "div",
                  {
                    style: {
                      display: "flex",
                      flexDirection: "column",
                      gap: 6,
                      padding: "0 16px 12px",
                      maxHeight: "50vh",
                      overflowY: "auto",
                    },
                  },
                  folders.length === 0
                    ? h("div", { style: { fontSize: 12, color: "var(--dsw-alias-label-secondary, #708499)", padding: "4px 0" } },
                        "分组列表加载中…加载完成前保存会被拦住，防止把清单写空。")
                    : [{ id: "all", title: "所有聊天" }, ...folders].map((f) =>
                    h(
                      "label",
                      {
                        key: f.id,
                        style: {
                          display: "flex",
                          alignItems: "center",
                          gap: 8,
                          fontSize: 13,
                          color: "var(--dsw-alias-label-primary, #f5f5f5)",
                          cursor: "pointer",
                        },
                      },
                      h("input", {
                        type: "checkbox",
                        checked: scopeCheck.includes(String(f.id)),
                        onChange: () =>
                          setScopeCheck((old) =>
                            old.includes(String(f.id))
                              ? old.filter((x) => x !== String(f.id))
                              : [...old, String(f.id)]
                          ),
                      }),
                      f.title
                    )
                  )
                ),
                h(
                  "div",
                  { className: "bar" },
                  h("div", { className: "tgv-grow" }),
                  h("button", {
                    className: "tgv-more",
                    disabled: folders.length === 0,
                    style: folders.length === 0 ? { opacity: 0.5, cursor: "default" } : null,
                    onClick: saveScope,
                  }, "保存"),
                  h("button", { className: "tgv-more", onClick: () => setScopeOpen(false) }, "取消")
                )
              )
            )
          : null,
        ctxMenu
          ? h(
              "div",
              { className: "tgv-ctxmenu", style: { left: ctxMenu.x, top: ctxMenu.y }, onClick: (e) => e.stopPropagation() },
              ctxMenu.items.map((it, i) =>
                h(
                  "div",
                  {
                    key: i,
                    className: "tgv-ctxitem" + (it.disabled ? " dis" : ""),
                    title: it.title || "",
                    onClick: () => {
                      if (!it.disabled && it.onClick) it.onClick();
                      setCtxMenu(null);
                    },
                  },
                  it.label
                )
              )
            )
          : null,
        toast ? h("div", { className: "tgv-toast" }, toast) : null
      );
    };

    const inject = ["slots"];

    function apply(ctx) {
      ctx.slots.inject("sidebar.panellist", () =>
        ctx.slots.register(
          { name: "sidebar.panellist", id: SIDEBAR_ID, order: 41, label: () => "Telegram" },
          PanelIcon
        )
      );
      ctx.slots.inject("main", () =>
        ctx.slots.register({ name: "main", key: SIDEBAR_ID }, Page)
      );
    }

    return { inject, apply };
  },
});
