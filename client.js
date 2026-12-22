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
    const READ_KEY = "dsh-tgview-read-v1"; // 已读水位本地存储(不同步 TG 服务器)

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
      .tgv-dldirrow { display: flex; gap: 8px; align-items: center; padding: 0 16px 10px; }
      .tgv-dllabel { font-size: 12px; color: var(--dsw-alias-label-secondary, #708499); flex: none; }
      .tgv-dldir { flex: 1; min-width: 0; background: var(--dsw-alias-bg-layer-1, #17212b); border: 1px solid var(--dsw-alias-border-l1, #22303c); border-radius: 8px; color: var(--dsw-alias-label-primary, #f5f5f5); padding: 7px 10px; font-size: 13px; outline: none; }
      .tgv-dldir:focus { border-color: var(--dsw-alias-brand-primary, #2aabee); }
      .tgv-dlrecents { display: flex; gap: 6px; padding: 0 16px 10px; flex-wrap: wrap; }
      .tgv-dllist { flex: 1; overflow-y: auto; padding: 4px 16px 16px; display: flex; flex-direction: column; gap: 8px; }
      .tgv-dlrow { background: var(--dsw-alias-bg-layer-1, #17212b); border: 1px solid var(--dsw-alias-border-l1, #1b2735); border-radius: 10px; padding: 10px 12px; }
      .tgv-dlrow1 { display: flex; align-items: center; gap: 8px; }
      .tgv-dlname { font-size: 13px; color: var(--dsw-alias-label-primary, #f5f5f5); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; flex: 1; min-width: 0; }
      .tgv-dlpct { font-size: 11px; color: var(--dsw-alias-label-secondary, #708499); flex: none; }
      /* 状态胶囊:语义色固定,任何主题下都可读,不吃主题 bg/brand(你主题的品牌色偏白会白底白字) */
      .tgv-dlpill { flex: none; font-size: 11px; border-radius: 999px; padding: 2px 8px; }
      .tgv-dlpill.q { background: rgba(125, 139, 157, 0.28); color: #c6d2df; }
      .tgv-dlpill.d { background: #2aabee; color: #fff; }
      .tgv-dlpill.ok { background: #3f9e6e; color: #fff; }
      .tgv-dlpill.err { background: #f05353; color: #fff; }
      .tgv-dlmeta { font-size: 12px; color: var(--dsw-alias-label-secondary, #708499); margin-top: 4px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .tgv-dlbar { height: 5px; border-radius: 3px; background: var(--dsw-alias-bg-layer-2, #202b36); overflow: hidden; margin-top: 8px; }
      .tgv-dlfill { height: 100%; background: var(--dsw-alias-brand-primary, #2aabee); transition: width .3s; }
      .tgv-dlacts { display: flex; gap: 8px; margin-top: 8px; }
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
      .tgv-msgs { flex: 1; overflow-y: auto; min-height: 0; padding: 12px 16px; display: flex; flex-direction: column; gap: 10px; }
      .tgv-sep { flex: none; align-self: center; background: var(--dsw-alias-bg-layer-1, rgba(0, 0, 0, 0.35)); border-radius: 10px; padding: 2px 10px; font-size: 11px; color: var(--dsw-alias-label-secondary, #cfdae6); }
      .tgv-msg { flex: none; width: 100%; background: var(--dsw-alias-bg-layer-1, #17212b); border: 1px solid var(--dsw-alias-border-l1, #1b2735); border-radius: 12px; padding: 8px 10px 6px; }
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
            h("button", { title: "弹出全屏播放", onClick: () => onExpand(m) }, ic("expand", 14, "#fff"))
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
    const Album = ({ ms, chatId, dl, onExpand, onDownload, srcOf, prevMsg, onThread, wm }) => {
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

    const MsgBlock = ({ m, prev, chatId, dl, dlPath, onDownload, onExpand, onPlayVlc, onThread, inThread, onExpandIn, onDownloadIn, wm }) => {
      const sep = !prev || new Date(prev.date).toDateString() !== new Date(m.date).toDateString();
      const kind = mediaKind(m);
      const inner = [];
      if (m.quote) inner.push(h("div", { className: "tgv-quote", key: "q" }, m.quote));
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
        h("div", { className: "tgv-msg", "data-mid": m.id }, inner)
      );
    };

    /** 下载任务行 */
    const DlRow = ({ t, title, onPlay, onRetry, onPlayVlc }) => {
      const pct = Math.round((t.progress || 0) * 100);
      const pill =
        t.status === "done"
          ? { c: "ok", s: "完成" }
          : t.status === "error"
            ? { c: "err", s: "失败" }
            : t.status === "downloading"
              ? { c: "d", s: "下载中" }
              : { c: "q", s: "排队中" };
      const meta =
        (title ? title + " · #" + t.mid : "#" + t.mid) +
        (t.status === "done"
          ? " · " + fmtSize(t.size)
          : t.status === "downloading"
            ? " · " + fmtSize(t.done) + " / " + fmtSize(t.total)
            : "") +
        (t.status === "done" && t.path ? " · " + t.path : t.message ? " · " + t.message : "");
      return h(
        "div",
        { className: "tgv-dlrow" },
        h(
          "div",
          { className: "tgv-dlrow1" },
          h("span", { className: "tgv-dlname", title: t.name }, t.name),
          t.status === "downloading" ? h("span", { className: "tgv-dlpct" }, pct + "%") : null,
          h("span", { className: "tgv-dlpill " + pill.c }, pill.s)
        ),
        h("div", { className: "tgv-dlmeta", title: t.path || t.message }, meta),
        t.status === "downloading" || t.status === "queued"
          ? h("div", { className: "tgv-dlbar" }, h("div", { className: "tgv-dlfill", style: { width: pct + "%" } }))
          : null,
        t.status === "done" || t.status === "error"
          ? h(
              "div",
              { className: "tgv-dlacts" },
              t.status === "done" ? h("button", { className: "tgv-dlact", onClick: () => onPlay(t) }, "播放") : null,
              t.status === "done" && t.path
                ? h("button", { className: "tgv-dlact", onClick: () => onPlayVlc(t.path) }, "VLC")
                : null,
              t.status === "error" ? h("button", { className: "tgv-dlact", onClick: () => onRetry(t) }, "重试") : null
            )
          : null
      );
    };

    /* ---------------- 主页面 ---------------- */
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
      const [showDl, setShowDl] = useState(false);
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
      const [scrollPos, setScrollPos] = useState({ up: false, down: false }); // 回顶/回底按钮可见性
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
              JSON.stringify({ folder, chatId, topicMode: MEM.topicMode, listCollapsed: MEM.listCollapsed, dlDir: MEM.dlDir, recentDirs: MEM.recentDirs })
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

      useEffect(() => {
        getJson("/filters")
          .then((fs) => {
            setFolders(fs);
            try {
              localStorage.setItem(FOLD_CACHE_KEY, JSON.stringify(fs));
            } catch (e) {}
          })
          .catch(() => {});
        getJson("/dialogs?limit=300")
          .then((ds) => {
            setDialogs(ds);
            try {
              localStorage.setItem(DLG_CACHE_KEY, JSON.stringify(ds));
            } catch (e) {}
          })
          .catch((e) => setErr(String(e)))
          .finally(() => setListLoading(false));
      }, []);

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
      const setMsgs = (updater) => {
        setMsgsState((old) => {
          const next = typeof updater === "function" ? updater(old) : updater;
          if (chatId != null) MEM.msgs[chatId] = next;
          return next;
        });
      };

      /** 最后已读的消息比已装首屏还旧时,逐页向前补拉旧历史(最多 6 页),让恢复定位能找到它 */
      const ensureCoversWm = useCallback(async (key, list) => {
        const wm = readWmOf(key);
        if (!wm || !list || !list.length || wm >= list[0].id) return list;
        const parts = String(key).split(":");
        const tp = parts[1] ? `&topic=${parts[1]}` : "";
        let cur = list;
        for (let i = 0; i < 6; i++) {
          if (!cur.length || wm >= cur[0].id || cur.length < 100) break;
          let older = null;
          try {
            older = await getJson(`/messages?id=${parts[0]}&limit=100&quotes=0&before_id=${cur[0].id}` + tp);
          } catch (e) {
            break;
          }
          if (!older || !older.length) break;
          const have = new Set(cur.map((r) => r.id));
          const added = older.filter((r) => !have.has(r.id));
          if (!added.length) break;
          cur = [...added, ...cur];
        }
        return cur;
      }, []);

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
                // 基于当前缓存合并(增量补新可能已先写入),防用旧列表覆盖;
                // 无新增也回传新数组,让"恢复定位"effect 再跑一轮(消息已删时兜底去底部)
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
            getJson(`/messages?id=${id}&limit=40&quotes=0` + topicParam)
              .then((rows) => {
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
          // 无缓存:只拉最新 100 条(官方同款节奏);已读位置更旧就先补拉几页;更早的滚到顶部再拉
          setMsgsState([]);
          setLoading(true);
          getJson(`/messages?id=${id}&limit=100&quotes=0` + topicParam)
            .then(async (rows) => {
              if (activeKeyRef.current !== key) return;
              let list = rows || [];
              list = await ensureCoversWm(key, list);
              coversDoneRef.current[key] = true;
              if (activeKeyRef.current !== key) return;
              setMsgsState(list);
              MEM.msgs[key] = list.slice(-10000);
              msgsKeyRef.current = key;
              hasMoreRef.current = (rows || []).length >= 100;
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
          setScrollPos({ up: false, down: false });
          return;
        }
        // 切会话:话题/频道信息/滚动恢复状态复位,防止旧频道数据带进新频道
        setTopicState("all");
        setTopics([]);
        setChannel(null);
        restoredFor.current = null;
        msgsKeyRef.current = null;
        hasMoreRef.current = true;
        loadingOlderRef.current = false;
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

      /* 滚动恢复:定位到"最后已读"那条消息(频道/话题分开记,官方同款行为);无水位或消息已删则去底部 */
      useEffect(() => {
        if (!chatId || !msgs.length) return;
        const key = topic === "all" ? chatId : chatId + ":" + topic;
        if (msgsKeyRef.current !== key) return; // msgs 不是当前会话/话题的数据,不恢复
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
          if (node) {
            const r = node.getBoundingClientRect();
            const cr = el.getBoundingClientRect();
            el.scrollTop = Math.max(0, el.scrollTop + r.top - cr.top - 8);
          } else {
            el.scrollTop = el.scrollHeight;
          }
        });
      }, [msgs, chatId, topic]);
      /** 向上无限滚:接近顶部时拉上一块 100 条,插入后补偿 scrollTop 保持视觉位置不动 */
      const loadOlder = () => {
        const el = msgsRef.current;
        if (!el || !msgs.length || thread != null || !chatId) return;
        if (!hasMoreRef.current || loadingOlderRef.current) return;
        const topicId = topic === "all" ? null : topic;
        const key = topicId ? chatId + ":" + topicId : chatId;
        if (activeKeyRef.current !== key) return;
        const oldestId = msgs[0].id;
        loadingOlderRef.current = true;
        const oldTop = el.scrollTop;
        const oldH = el.scrollHeight;
        getJson(
          `/messages?id=${chatId}&limit=100&quotes=0&before_id=${oldestId}` +
            (topicId ? `&topic=${topicId}` : "")
        )
          .then((rows) => {
            loadingOlderRef.current = false;
            if (activeKeyRef.current !== key) return;
            if (!rows || !rows.length) {
              hasMoreRef.current = false;
              return;
            }
            setMsgsState((old) => {
              const have = new Set(old.map((r) => r.id));
              const added = rows.filter((r) => !have.has(r.id));
              if (!added.length) return old;
              const next = [...added, ...old];
              MEM.msgs[key] = next.slice(-10000);
              return next;
            });
            // 顶部插入内容会把视口往下推,补回差值让当前看的内容不动
            requestAnimationFrame(() =>
              requestAnimationFrame(() => {
                if (msgsRef.current)
                  msgsRef.current.scrollTop = msgsRef.current.scrollHeight - oldH + oldTop;
              })
            );
            if (rows.length < 100) hasMoreRef.current = false;
          })
          .catch(() => {
            loadingOlderRef.current = false;
          });
      };
      const onScroll = () => {
        if (!chatId || !msgsRef.current) return;
        const el = msgsRef.current;
        if (thread != null) return; // 评论线程的 scrollTop 不写进主列表滚动位置
        const nearBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 120;
        const nearTop = el.scrollTop < 160;
        const up = !nearTop;
        const down = !nearBottom;
        setScrollPos((s) => (s.up === up && s.down === down ? s : { up, down }));
        if (nearTop) loadOlder();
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
        postJson("/download", { chat: cid, id: m.id, out: dlDir })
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
        postJson("/download", { chat: t.chat, id: t.mid, out: dlDir })
          .then(() => refreshDownloads())
          .catch((e) => showToast("重试失败：" + e));
      };

      const onPlayVlc = (m, cid) => {
        const c = cid ?? chatId; // 跨频道查看器打开的媒体用消息自带的 cid
        if (!c) return;
        postJson("/play", { chat: c, id: m.id })
          .then(() => showToast("已交给 VLC"))
          .catch((e) => showToast("VLC 播放失败：" + e));
      };

      const srcOf = (m, cid) => {
        const c = cid ?? chatId;
        const local = localBy[c + ":" + m.id];
        return local
          ? API + "/file?path=" + encodeURIComponent(local)
          : API + "/stream?chat=" + c + "&id=" + m.id;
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
        postJson("/cache/scope", { ids: scopeCheck })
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
          url: API + "/stream?chat=" + chatId + "&id=" + m.id,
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
                { key: d.id, className: "tgv-chat" + (d.id === chatId ? " on" : ""), onClick: () => openChat(d.id) },
                h(Ava, { id: d.id, color: d.color, ch: (d.title || "?")[0] }),
                h(
                  "div",
                  { className: "mid" },
                  h("div", { className: "row1" },
                    h("span", { className: "nm" }, d.title),
                    d.pinned ? h("span", { className: "tm" }, ic("pin", 12)) : null,
                    h("span", { className: "tm" }, fmtListTime(d.time))
                  ),
                  h("div", { className: "row2" },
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
                    h("div", { className: "nm" }, chat.title),
                    h("div", { className: "sub" }, channel ? `${channel.participants ?? "?"} 位成员` : "")
                  ),
                  pf && pf.state === "running"
                    ? h(
                        "span",
                        { className: "tgv-pfpill", title: "后台预抓文字+图片中" },
                        "预抓 " + (pf.msgs || 0) + " 文 " + (pf.imgsDone || 0) + "/" + (pf.imgs || 0) + " 图"
                      )
                    : null,
                  h("div", { className: "tgv-grow" }),
                  h(
                    "button",
                    { className: "tgv-iconbtn", title: "缓存设置", onClick: openScope },
                    ic("settings", 18)
                  ),
                  h(
                    "button",
                    { className: "tgv-iconbtn", title: "刷新本频道消息", onClick: refreshChat },
                    ic("refresh", 18)
                  ),
                  h(
                    "button",
                    { className: "tgv-iconbtn", title: "下载管理", onClick: () => setShowDl(true), style: { position: "relative" } },
                    ic("download", 18),
                    dlActive > 0 ? h("span", { className: "tgv-dlbadge" }, dlActive > 99 ? "99+" : dlActive) : null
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
                    { className: "tgv-iconbtn", title: "下载管理", onClick: () => setShowDl(true), style: { position: "relative" } },
                    ic("download", 18),
                    dlActive > 0 ? h("span", { className: "tgv-dlbadge" }, dlActive > 99 ? "99+" : dlActive) : null
                  ),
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
                    { className: "tgv-vtopic" + (topic === "all" ? " on" : ""), onClick: () => setTopicState("all") },
                    "全部"
                  ),
                  topics.map((t) =>
                    h(
                      "div",
                      { key: t.id, className: "tgv-vtopic" + (topic === t.id ? " on" : ""), onClick: () => setTopicState(t.id) },
                      t.title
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
                      { className: "tgv-chip" + (topic === "all" ? " on" : ""), onClick: () => setTopicState("all") },
                      "全部"
                    ),
                    topics.map((t) =>
                      h(
                        "div",
                        { key: t.id, className: "tgv-chip" + (topic === t.id ? " on" : ""), onClick: () => setTopicState(t.id) },
                        t.title
                      )
                    )
                  )
                : null,
              inThread || chat
                ? h(
                    "div",
                    { className: "tgv-msgs", ref: msgsRef, onScroll },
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
                        ? h(MsgBlock, { m: it.single, prev: it.prevMsg, chatId: viewChat, dl, dlPath: localBy[viewChat + ":" + it.single.id], onDownload, onExpand, onPlayVlc, onThread, inThread, onExpandIn, onDownloadIn, wm: wmNow, key: it.single.id })
                        : h(Album, { ms: it.ms, chatId: viewChat, dl, onExpand, onDownload, srcOf, prevMsg: it.prevMsg, onThread, wm: wmNow, key: it.ms[0].id })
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
                            onClick: () => msgsRef.current && msgsRef.current.scrollTo({ top: 0, behavior: "smooth" }),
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
                            onClick: () =>
                              msgsRef.current &&
                              msgsRef.current.scrollTo({ top: msgsRef.current.scrollHeight, behavior: "smooth" }),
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
                h("span", { className: "tgv-dltitle" }, "下载"),
                h("span", { className: "tgv-dlcount" }, downloads.length + " 个任务 · " + dlActive + " 进行中"),
                h("div", { className: "tgv-dlgrow" }),
                h("button", { className: "tgv-dlact", onClick: () => setShowDl(false) }, "关闭")
              ),
              h(
                "div",
                { className: "tgv-dldirrow" },
                h("span", { className: "tgv-dllabel" }, "保存到"),
                h("input", { className: "tgv-dldir", value: dlDir, placeholder: "下载目录", onChange: (e) => setDlDir(e.target.value) }),
                h("button", { className: "tgv-dlact", onClick: saveDir }, "保存")
              ),
              recentDirs.length
                ? h(
                    "div",
                    { className: "tgv-dlrecents" },
                    recentDirs.map((d) =>
                      h("button", { key: d, className: "tgv-dlact", onClick: () => setDlDir(d), title: d }, d.split("\\").filter(Boolean).pop() || d)
                    )
                  )
                : null,
              h(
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
              ),
              h(
                "div",
                { className: "tgv-dllist" },
                downloads.length === 0
                  ? h("div", { className: "tgv-dlempty" }, "暂无下载任务")
                  : downloads.map((t) =>
                      h(DlRow, {
                        t,
                        key: t.id,
                        title: (dialogs.find((d) => d.id === t.chat) || {}).title,
                        onPlay: playLocal,
                        onRetry: retryTask,
                        onPlayVlc: onPlayVlcPath,
                      })
                    )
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
                  [{ id: "all", title: "所有聊天" }, ...folders].map((f) =>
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
                  h("button", { className: "tgv-more", onClick: saveScope }, "保存"),
                  h("button", { className: "tgv-more", onClick: () => setScopeOpen(false) }, "取消")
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
