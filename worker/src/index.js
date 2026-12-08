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

    if (request.method !== "GET" && request.method !== "HEAD") {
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

    const segs = url.pathname.split("/").filter(Boolean);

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
