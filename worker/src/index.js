/**
 * Rules Hub — 个人配置私有分发 Worker
 *
 * 为什么需要它：
 *   dare2live/rules-hub 是公开仓库，个人配置里带节点明文口令，
 *   推上去等于把 VPS 密码公开。所以个人配置放 Cloudflare KV，
 *   用一个不可枚举的随机路径当"密码"，设备端只认这个 URL。
 *
 * 路由：
 *   GET /<token>/                 -> 链接清单页（方便复制到 QX / Shadowrocket / Clash）
 *   GET /<token>/clash.yaml       -> mihomo / Clash 配置
 *   GET /<token>/qx.conf          -> Quantumult X 配置
 *   GET /<token>/shadowrocket.conf -> Shadowrocket 配置
 *   GET /<token>/surge.conf       -> Surge 配置（未上传则 404）
 *   其它一切                      -> 404
 */

const FILES = {
  "clash.yaml": { key: "clash", type: "text/yaml; charset=utf-8", label: "Clash / mihomo 完整配置" },
  "clash.yml": { key: "clash", type: "text/yaml; charset=utf-8", label: "Clash / mihomo 完整配置" },
  "module.conf": { key: "module", type: "text/plain; charset=utf-8", label: "Clash 模块 · 波点音乐（已验证锚点）" },
  "module-vip.conf": { key: "module-vip", type: "text/plain; charset=utf-8", label: "Clash 模块 · VIP 解锁（Spotify/网盘/FotMob+）" },
  "module-ads.conf": { key: "module-ads", type: "text/plain; charset=utf-8", label: "Clash 模块 · 高频去广告（油管/高德/小红书/闲鱼）" },
  "module-weibo.conf": { key: "module-weibo", type: "text/plain; charset=utf-8", label: "Clash 模块 · 微博净化" },
  "module-bodian-qx.conf": { key: "module-bodian-qx", type: "text/plain; charset=utf-8", label: "Clash 模块 · 波点音乐（QX 兼容层，脚本可发请求）" },
  "module-bodian-lite.conf": { key: "module-bodian-lite", type: "text/plain; charset=utf-8", label: "Clash 模块 · 波点音乐（极速版，启动最快）" },
  "module-bodian-debug.conf": { key: "module-bodian-debug", type: "text/plain; charset=utf-8", label: "Clash 模块 · 波点调试（只回传报文，排障用）" },
  "module-bodian-play.conf": { key: "module-bodian-play", type: "text/plain; charset=utf-8", label: "Clash 模块 · 波点播放（换直链，去语音广告）" },
  "module-bodian-vip.conf": { key: "module-bodian-vip", type: "text/plain; charset=utf-8", label: "Clash 模块 · 波点会员（自研轻量脚本，毫秒级）" },
  "qx.conf": { key: "qx", type: "text/plain; charset=utf-8", label: "Quantumult X 完整配置" },
  "quantumultx.conf": { key: "qx", type: "text/plain; charset=utf-8", label: "Quantumult X 完整配置" },
  "shadowrocket.conf": { key: "shadowrocket", type: "text/plain; charset=utf-8", label: "Shadowrocket 完整配置" },
  "sr.conf": { key: "shadowrocket", type: "text/plain; charset=utf-8", label: "Shadowrocket 完整配置" },
  "surge.conf": { key: "surge", type: "text/plain; charset=utf-8", label: "Surge 完整配置" },
  "nodes.yaml": { key: "nodes-clash", type: "text/yaml; charset=utf-8", label: "节点订阅 · Clash provider" },
  "nodes.txt": { key: "nodes-qx", type: "text/plain; charset=utf-8", label: "节点订阅 · 全协议 base64 (HY2+SS)" },
};

const NO_STORE = {
  "cache-control": "no-store, no-cache, must-revalidate, max-age=0",
  "x-robots-tag": "noindex, nofollow, noarchive",
  "referrer-policy": "no-referrer",
};

/**
 * 探针（仅用于客户端排障，不是分发入口）
 *
 *   GET /<token>/probe/<name>  记录一次命中，返回一段空脚本
 *   GET /<token>/probe-log     以 JSON 读回命中记录
 *
 * 用途：把模块里的 script-path、或 [URL Rewrite] 的 302 目标指向这里。
 * 客户端只要真的解析了模块 / 真的做了 MITM 拦截，请求就会落到 Worker，
 * 从而把「文件没被读取」和「MITM 没生效」这两类原因分开，
 * 不用再靠改字节和猜。
 */
const PROBE_JS = "// probe: ok\n";

const PROBE_KEEP = 40;
const PROBE_MIN_GAP_MS = 1500;

async function recordProbe(kv, name, request) {
  const now = Date.now();
  let log = {};
  try {
    log = JSON.parse((await kv.get("__probe")) || "{}") || {};
  } catch {
    log = {};
  }
  const hits = Array.isArray(log[name]) ? log[name] : [];
  const last = hits.length ? Number(hits[hits.length - 1].t) || 0 : 0;
  // 同一目标 1.5 秒内只记一次，避免脚本被执行 N 次时刷爆 KV 写入额度
  if (now - last < PROBE_MIN_GAP_MS) return;
  const cf = request.cf || {};
  hits.push({
    t: now,
    ua: (request.headers.get("user-agent") || "").slice(0, 120),
    country: cf.country || "",
    asn: cf.asn || "",
  });
  log[name] = hits.slice(-PROBE_KEEP);
  await kv.put("__probe", JSON.stringify(log));
}

const DBG_KEEP = 40;
const DBG_GAP_MS = 700;
const DBG_MAX_BYTES = 12000;

/**
 * 自研会员脚本的默认规格（KV 键 vip-spec 未写入时用它兜底）。
 *
 * 字段全部来自 2026-12-08 真机抓到的服务端原始响应，不是猜的：
 *   /api/ucenter/users/pub/<uid>  ->  data.userInfo.isVip / vipType
 *                                    data.payInfo.isVip / isVipBoolean / *ExpireDate
 *   /api/play/music/v2/checkRight ->  data.status（7 = 需要会员，1 = 可播）
 *   /api/service/global/config/scene -> data.HotSplashOrPop（开屏弹窗开关）
 *
 * 为什么要做成「规格 + 脚本」两层：规格放 KV，改字段值不用动脚本、
 * 不用让设备重装模块，我这边写一次 KV 就生效。
 */
const DEFAULT_VIP_SPEC = {
  pub: {
    // isVip=1 让徽章出现（实测有效），但颜色是灰的 —— 灰通常代表"非有效会员"，
    // 因此层级字段按「更高的 vipType」再试一档，并把有效期全部推满。
    userInfo: { isVip: 1, vipType: 2, payVipType: 2 },
    payInfo: {
      isVip: 1,
      isVipBoolean: true,
      isPayVipBoolean: true,
      isBigVipBoolean: true,
      isBigPayVipBoolean: true,
      isCtVipBoolean: true,
      isCtPayVipBoolean: true,
      isActVipBoolean: true,
      vipType: 2,
      payVipType: 2,
      expireDate: 4102444800000,
      payExpireDate: 4102444800000,
      bigExpireDate: 4102444800000,
      bigPayExpireDate: 4102444800000,
      ctExpireDate: 4102444800000,
      actExpireDate: 4102444800000,
    },
  },
  checkRight: { status: 1 },
  scene: { HotSplashOrPop: 0 },
  info: { $deep: { vip: "0" } },
};

/**
 * 动态下发自研会员脚本。
 *
 * 和 debugScript 一样必须由 Worker 下发：脚本要回取规格，地址含口令。
 * 脚本本体不含业务字段值，字段值在 /vip-spec.json 里，方便热调。
 */
function vipScript(origin, token) {
  const specUrl = `${origin}/${token}/vip-spec.json`;
  const tele = `${origin}/${token}/dbg/vip`;
  return `/*
 * 波点音乐 · 自研会员脚本（替代 176KB 混淆脚本）
 * 只做三件事：会员标识、播放权限、开屏开关。执行是毫秒级。
 */
(function () {
  var SPEC_URL = ${JSON.stringify(specUrl)};
  var TELE = ${JSON.stringify(tele)};
  // 内置兜底规格：即使取不到 KV 规格（$httpClient 不支持 get / 网络不通），
  // 也要能生效。取到 KV 的以 KV 为准，方便热调字段值。
  var FALLBACK = ${JSON.stringify(DEFAULT_VIP_SPEC)};
  var reqUrl = ($request && $request.url) || "";
  var body = ($response && $response.body) || "";

  function kindOf(u) {
    if (u.indexOf("/users/pub") >= 0) return "pub";
    if (u.indexOf("/checkRight") >= 0) return "checkRight";
    if (u.indexOf("/config/scene") >= 0) return "scene";
    if (u.indexOf("/service/music/info") >= 0) return "info";
    if (u.indexOf("/audioUrl") >= 0) return "audioUrl";
    return "";
  }

  // 深度改写指定键名（歌曲信息里的 vip 标记藏在嵌套层，spec 的浅合并够不到）
  function deepSet(o, key, val, depth) {
    if (!o || typeof o !== "object" || depth > 6) return 0;
    var n = 0;
    for (var k in o) {
      var v = o[k];
      if (k === key && (typeof v === "string" || typeof v === "number")) { o[k] = val; n++; }
      else if (v && typeof v === "object") n += deepSet(v, key, val, depth + 1);
    }
    return n;
  }

  var finished = false;
  function finish(opt) {
    if (finished) return;
    finished = true;
    $done(opt || {});
  }

  function merge(dst, patch) {
    for (var k in patch) {
      var v = patch[k];
      if (v && typeof v === "object" && !Array.isArray(v)
          && dst[k] && typeof dst[k] === "object") {
        merge(dst[k], v);
      } else {
        dst[k] = v;
      }
    }
  }

  function apply(spec, src) {
    var kind = kindOf(reqUrl);
    if (!kind) { finish(); return; }

    // audioUrl 只观察不改写：VIP 歌播放失败到底是「权限没放开」还是
    // 「这个接口返回了错误/广告地址」，只有拿到 VIP 歌的真实响应才能判断。
    if (kind === "audioUrl") {
      var raw = "";
      try {
        var ao = JSON.parse(body);
        raw = "code=" + ao.code + ",respCode=" + (ao.data && ao.data.respCode)
            + ",fmt=" + (ao.data && ao.data.format)
            + ",dur=" + (ao.data && ao.data.duration)
            + ",url=" + String((ao.data && (ao.data.audioHttpsUrl || ao.data.audioUrl)) || "").slice(0, 90);
      } catch (e) { raw = "非JSON:" + String(body).slice(0, 80); }
      try {
        $httpClient.post({ url: TELE + kind, body: JSON.stringify({ k: kind, s: "observe", b: raw, a: raw }) },
          function () { finish(); });
        setTimeout(function () { finish(); }, 1200);
      } catch (e) { finish(); }
      return;
    }

    if (!spec || !spec[kind]) { finish(); return; }
    var obj;
    try { obj = JSON.parse(body); } catch (e) { finish(); return; }
    if (!obj || typeof obj !== "object") { finish(); return; }
    if (!obj.data || typeof obj.data !== "object") obj.data = {};

    // 记录改写前的关键值，事后能判断是「没跑」「没取到规格」还是「字段猜错」
    var before = "";
    if (kind === "pub" && obj.data.userInfo) {
      before = "isVip=" + obj.data.userInfo.isVip
             + ",vipType=" + obj.data.userInfo.vipType
             + ",isVipBool=" + (obj.data.payInfo ? obj.data.payInfo.isVipBoolean : "?");
    } else if (kind === "checkRight") {
      before = "status=" + obj.data.status;
    } else if (kind === "scene") {
      before = "splash=" + obj.data.HotSplashOrPop;
    }

    // $deep 是深度改写指令，不能直接合并进响应体
    var patch = spec[kind];
    if (patch && patch.$deep) {
      var clean = {};
      for (var pk in patch) if (pk !== "$deep") clean[pk] = patch[pk];
      patch = clean;
    }
    merge(obj.data, patch);

    // 歌曲信息：把嵌套各层的 vip 标记抹平，否则列表里仍按 VIP 曲处理
    if (kind === "info" && spec.info && spec.info.$deep) {
      for (var dk in spec.info.$deep) deepSet(obj.data, dk, spec.info.$deep[dk], 0);
    }

    var after = "";
    if (kind === "pub" && obj.data.userInfo) {
      after = "isVip=" + obj.data.userInfo.isVip
            + ",vipType=" + obj.data.userInfo.vipType
            + ",isVipBool=" + (obj.data.payInfo ? obj.data.payInfo.isVipBoolean : "?")
            + ",exp=" + (obj.data.payInfo ? obj.data.payInfo.expireDate : "?");
    } else if (kind === "checkRight") {
      after = "status=" + obj.data.status;
    } else if (kind === "scene") {
      after = "splash=" + obj.data.HotSplashOrPop;
    }

    var out = { body: JSON.stringify(obj) };
    // 自检回传：确认脚本真的跑到了这个接口、规格真的取到了
    try {
      $httpClient.post(
        { url: TELE + kind, headers: { "content-type": "application/json" },
          body: JSON.stringify({ k: kind, s: src || "kv", b: before, a: after }) },
        function () { finish(out); }
      );
      setTimeout(function () { finish(out); }, 1200);
    } catch (e) { finish(out); }
  }

  if (typeof $httpClient === "undefined") {
    // 连 $httpClient 都没有：直接用内置规格改写，别放行
    apply(FALLBACK, "no-client");
    return;
  }

  try {
    $httpClient.get({ url: SPEC_URL, timeout: 4 }, function (err, resp, data) {
      if (err || !data) { apply(FALLBACK, "fallback"); return; }
      var spec = null;
      try { spec = JSON.parse(data); } catch (e) { spec = null; }
      apply(spec || FALLBACK, spec ? "kv" : "fallback");
    });
    // 规格接口拿不到时不能在 $done 之外干等，否则请求会挂到超时
    setTimeout(function () { finish(); }, 5000);
  } catch (e) { apply(FALLBACK, "fallback"); }
})();
`;
}

/**
 * 真机报文回传（仅排障用）
 *
 * 为什么需要它：iOS 上没法 attach 进程，Clash 的日志又会丢行（实测 dropped 97
 * lines）。把脚本放在设备侧、把「原始 URL + 响应体」POST 回 Worker 落 KV，就能
 * 拿到未经任何改写的真实报文 —— 不用装 mitmproxy、不用改 Wi-Fi 代理、
 * 不用再靠改字节和猜。
 *
 * 同一 name 700ms 内只记一条：脚本被并发执行时会刷爆 KV 写入额度。
 */
async function recordDebug(kv, name, payload) {
  const now = Date.now();
  let log = {};
  try {
    log = JSON.parse((await kv.get("__dbg")) || "{}") || {};
  } catch {
    log = {};
  }
  const arr = Array.isArray(log[name]) ? log[name] : [];
  const last = arr.length ? Number(arr[arr.length - 1].t) || 0 : 0;
  if (now - last < DBG_GAP_MS) return;
  arr.push({ t: now, d: String(payload).slice(0, DBG_MAX_BYTES) });
  log[name] = arr.slice(-DBG_KEEP);
  await kv.put("__dbg", JSON.stringify(log));
}

/**
 * 动态下发排障脚本。
 *
 * 关键点：脚本要 POST 回 Worker，就必须知道自己的上报地址，而地址里含口令。
 * 把脚本托管在 Pages 上等于把口令公开，所以脚本只从 Worker 的 token 路径下发，
 * 口令在生成时内联进去 —— 能拿到模块 URL 的人本来就有口令，不新增泄露面。
 */
function debugScript(origin, token) {
  const sink = `${origin}/${token}/dbg/`;
  return `/*
 * 波点音乐 · 真机报文回传（只读，不改任何响应）
 * 由 Worker 动态生成，口令已内联，请勿外传。
 */
(function () {
  var SINK = ${JSON.stringify(sink)};
  var reqUrl = ($request && $request.url) || "";
  var body = ($response && $response.body) || "";
  var status = ($response && $response.status) || 0;
  var rec = { u: reqUrl, s: status, b: String(body).slice(0, 8000) };
  var payload = JSON.stringify(rec);

  // 按 URL 末段分组（pub / checkRight / info / audioUrl …），
  // 这样一次复现就能把多个接口的报文分开存，读回时一眼能对上。
  var tail = reqUrl.split("?")[0].split("/").pop() || "x";
  var name = tail.replace(/[^\\w.-]/g, "").slice(0, 20) || "x";

  // $done 必须等上报回调回来再调：Clash 在 $done 之后会销毁脚本上下文，
  // 先 $done 再发请求的话，请求会连同回调一起被丢掉（这是"装了没数据"的经典坑）。
  // 同时留 3 秒兜底，避免上报卡住把播放拖死。
  var finished = false;
  function finish() {
    if (finished) return;
    finished = true;
    $done({});
  }

  if (typeof $httpClient === "undefined") { finish(); return; }

  try {
    $httpClient.post(
      { url: SINK + name, headers: { "content-type": "application/json" }, body: payload },
      function (err) {
        if (!err) { finish(); return; }
        // 部分内核只有 get，退化成查询串（截断到 1500 字符，防 URL 过长被拒）
        try {
          $httpClient.get(
            { url: SINK + name + "-g?v=" + encodeURIComponent(payload.slice(0, 1500)) },
            function () { finish(); }
          );
        } catch (e) { finish(); }
      }
    );
    setTimeout(finish, 1500);
  } catch (e) { finish(); }
})();
`;
}

function notFound() {
  return new Response("Not Found\n", {
    status: 404,
    headers: { ...NO_STORE, "content-type": "text/plain; charset=utf-8" },
  });
}

/** 定长比较，避免用响应时间逐字节爆破口令 */
function safeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const enc = new TextEncoder();
  const x = enc.encode(a);
  const y = enc.encode(b);
  if (x.length !== y.length) return false;
  let diff = 0;
  for (let i = 0; i < x.length; i++) diff |= x[i] ^ y[i];
  return diff === 0;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function indexPage(origin, token, available) {
  const rows = available
    .map(
      (f) =>
        `<tr><td>${escapeHtml(f.label)}</td><td><code>${escapeHtml(origin)}/${escapeHtml(token)}/${escapeHtml(f.file)}</code></td></tr>`
    )
    .join("\n");

  return `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="robots" content="noindex,nofollow">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Rules Hub · 个人订阅</title>
<style>
  :root{color-scheme:light dark}
  body{font:15px/1.6 -apple-system,BlinkMacSystemFont,"SF Pro SC","PingFang SC",sans-serif;
       max-width:880px;margin:6vh auto;padding:0 20px}
  h1{font-size:20px;margin:0 0 4px}
  p.sub{color:#888;margin:0 0 28px;font-size:13px}
  table{width:100%;border-collapse:collapse}
  td{padding:12px 8px;border-bottom:1px solid rgba(128,128,128,.22);vertical-align:top}
  td:first-child{white-space:nowrap;font-weight:600;width:150px}
  code{font:12.5px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace;word-break:break-all;
       background:rgba(128,128,128,.14);padding:3px 7px;border-radius:5px;display:inline-block}
  .note{margin-top:26px;padding:14px 16px;border-left:3px solid #f0a020;
        background:rgba(240,160,32,.09);border-radius:0 6px 6px 0;font-size:13px}
  .note b{color:#c07800}
</style></head><body>
<h1>Rules Hub · 个人订阅</h1>
<p class="sub">这个页面本身不加密，靠的是 URL 里那串口令 —— 别截图、别转发。</p>
<table>${rows}</table>
<div class="note">
  <b>规则会自动更新，节点不会。</b><br>
  规则、策略组的分流条目已经指向 gh-pages，客户端每天自己拉；<br>
  这里只在「换了节点 / 改了策略组结构」时才需要重新发布一次。
</div>
</body></html>`;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const segs = url.pathname.split("/").filter(Boolean);

    // /<token>/dbg/<name> 需要 POST 上报报文，其余一律只读。
    const isDbgPost = segs[1] === "dbg" && request.method === "POST";
    if (!isDbgPost && request.method !== "GET" && request.method !== "HEAD") {
      return new Response("Method Not Allowed\n", {
        status: 405,
        headers: { ...NO_STORE, allow: "GET, HEAD", "content-type": "text/plain; charset=utf-8" },
      });
    }

    const kv = env.RULES_PERSONAL;
    if (!kv) {
      return new Response("KV binding RULES_PERSONAL missing\n", {
        status: 503,
        headers: { ...NO_STORE, "content-type": "text/plain; charset=utf-8" },
      });
    }

    // 口令本身就是唯一凭据。没配口令时一律 404，不给"未配置"的探测信号。
    const token = ((await kv.get("__token")) || "").trim();
    if (!token || segs.length === 0 || !safeEqual(segs[0], token)) {
      // 排障用：只输出长度与首尾各 3 字符，不打印口令本体。
      // 用来区分「根本没带口令」「口令长度不对」「长度对但中间打错」。
      const got = segs[0] || "";
      console.log(
        "tokMismatch " +
          JSON.stringify({
            segs: segs.length,
            gotLen: got.length,
            wantLen: token.length,
            head: got.slice(0, 3),
            tail: got.slice(-3),
          })
      );
      return notFound();
    }

    // /<token>/probe/<name>  ->  探针命中记录 + 空脚本
    if (segs[1] === "probe" && segs.length >= 3) {
      const name = segs[2].replace(/[^\w.-]/g, "").slice(0, 40);
      if (name) await recordProbe(kv, name, request);
      return new Response(PROBE_JS, {
        headers: { ...NO_STORE, "content-type": "application/javascript; charset=utf-8" },
      });
    }

    // /<token>/probe-log  ->  读回命中记录
    if (segs[1] === "probe-log") {
      const raw = (await kv.get("__probe")) || "{}";
      return new Response(raw + "\n", {
        headers: { ...NO_STORE, "content-type": "application/json; charset=utf-8" },
      });
    }

    // /<token>/dbg-script.js  ->  动态下发排障脚本（口令内联在脚本里）
    if (segs[1] === "dbg-script.js") {
      return new Response(debugScript(url.origin, token), {
        headers: { ...NO_STORE, "content-type": "application/javascript; charset=utf-8" },
      });
    }

    // /<token>/vip-script.js  ->  动态下发自研会员脚本
    if (segs[1] === "vip-script.js") {
      return new Response(vipScript(url.origin, token), {
        headers: { ...NO_STORE, "content-type": "application/javascript; charset=utf-8" },
      });
    }

    // /<token>/vip-spec.json  ->  会员字段规格（改这里即可热调，不用重装模块）
    if (segs[1] === "vip-spec.json") {
      const raw = (await kv.get("vip-spec")) || JSON.stringify(DEFAULT_VIP_SPEC);
      return new Response(raw + "\n", {
        headers: { ...NO_STORE, "content-type": "application/json; charset=utf-8" },
      });
    }

    // /<token>/dbg/<name>  ->  设备侧上报报文
    if (segs[1] === "dbg" && segs.length >= 3) {
      const name = segs[2].replace(/[^\w.-]/g, "").slice(0, 24) || "default";
      let payload = "";
      if (request.method === "POST") {
        payload = await request.text();
      } else {
        payload = url.searchParams.get("d") || "";
      }
      if (payload) await recordDebug(kv, name, payload);
      return new Response("ok\n", {
        headers: { ...NO_STORE, "content-type": "text/plain; charset=utf-8" },
      });
    }

    // /<token>/dbg-log  ->  读回报文
    if (segs[1] === "dbg-log") {
      const raw = (await kv.get("__dbg")) || "{}";
      return new Response(raw + "\n", {
        headers: { ...NO_STORE, "content-type": "application/json; charset=utf-8" },
      });
    }

    // /<token>/dbg-reset  ->  清空报文（排障前先清，避免旧数据混淆）
    if (segs[1] === "dbg-reset") {
      await kv.delete("__dbg");
      return new Response("cleared\n", {
        headers: { ...NO_STORE, "content-type": "text/plain; charset=utf-8" },
      });
    }

    // /<token>  ->  链接清单
    if (segs.length === 1) {
      const names = Object.keys(FILES);
      const available = [];
      const seen = new Set();
      for (const name of names) {
        const meta = FILES[name];
        if (seen.has(meta.key)) continue;
        if ((await kv.get(meta.key)) === null) continue;
        seen.add(meta.key);
        available.push({ file: name, label: meta.label });
      }
      if (available.length === 0) return notFound();
      return new Response(indexPage(url.origin, token, available), {
        headers: { ...NO_STORE, "content-type": "text/html; charset=utf-8" },
      });
    }

    const meta = FILES[segs[1]];
    if (!meta) return notFound();

    const body = await kv.get(meta.key);
    if (body === null) return notFound();

    const headers = {
      ...NO_STORE,
      "content-type": meta.type,
      // 客户端拿到的永远是刚写进去的那份，别让中间层缓存
      "content-length": String(new TextEncoder().encode(body).length),
      "x-content-type-options": "nosniff",
    };

    return new Response(request.method === "HEAD" ? null : body, { headers });
  },
};
