/*
 * 波点音乐 · 播放地址修复（Clash 原生脚本，只接管 audioUrl 接口）
 *
 * 为什么需要它
 * ------------
 * 波点免费档请求 `/api/play/music/v2/audioUrl` 时，服务端返回的 audioUrl
 * 本身就是一条「酷我音乐为您提供播放」的语音广告文件。上游大脚本
 * （bdyybata1.js，176KB 混淆）虽然也处理这个接口，但它靠
 * `$request.body` 里的 rid 去换直链 —— Clash 的 http-response 脚本拿不到
 * 请求体（那是 http-request 脚本才有的字段），rid 取不到 → 换链失败 →
 * 播放器照旧播广告语音。
 *
 * 本脚本改成从**响应体**里找 rid，再用酷我 mobi 接口换签名直链，然后把
 * 响应体里所有音频地址字段就地替换掉。体积 < 5KB，执行是毫秒级，
 * 不会像大脚本那样拖到十几秒。
 *
 * 失败时的行为：原样放行（`$done({})`），并把原因用系统通知打出来，
 * 保证「最差等于没装」，不会把播放搞得更坏。
 */

(function () {
  var reqUrl = ($request && $request.url) || "";
  var body = ($response && $response.body) || "";

  function note(sub, text) {
    try { $notification.post("波点播放", sub, String(text).slice(0, 180)); } catch (e) {}
  }
  function pass(reason) {
    note("放行", reason);
    $done({});
  }

  // Clash 的部分内核没有 $httpClient（沙箱里拿不到网络能力）。
  // 这是必须单独报出来的一种情况：不报的话会表现为「装了没用」，无法定位。
  if (typeof $httpClient === "undefined") {
    pass("本机内核无 $httpClient，换不了直链");
    return;
  }

  var obj;
  try {
    obj = JSON.parse(body);
  } catch (e) {
    pass("响应不是 JSON：" + body.slice(0, 60));
    return;
  }

  // ---- 1) 从响应体里找 rid ----
  // 波点各接口字段名不统一，按优先级匹配；只看短键名，避免把 id 类字段误当 rid。
  var RID_KEY = /^(rid|musicrid|musicid|audioid|resourceid|songid)$/i;
  var rid = "";

  function findRid(o, depth) {
    if (rid || !o || typeof o !== "object" || depth > 6) return;
    for (var k in o) {
      var v = o[k];
      if (v === null || v === undefined) continue;
      if (typeof v !== "object" && RID_KEY.test(k) && /^\d{3,}$/.test(String(v))) {
        rid = String(v);
        return;
      }
      if (v && typeof v === "object") findRid(v, depth + 1);
      if (rid) return;
    }
  }
  findRid(obj, 0);

  if (!rid) {
    var m = reqUrl.match(/[?&](?:rid|musicId|musicrid|id)=(\d{3,})/);
    if (m) rid = m[1];
  }
  if (!rid) {
    pass("响应里没有 rid，顶层键=" + Object.keys(obj).slice(0, 10).join(","));
    return;
  }

  // ---- 2) 用 rid 换签名直链 ----
  var api = "https://mobi.kuwo.cn/mobi.s?f=web&user=5637018&source=kwplayerhd"
          + "&type=convert_url_with_sign&br=320kmp3&rid=" + rid;

  $httpClient.get({ url: api, timeout: 8 }, function (err, resp, data) {
    if (err) {
      pass("换链请求失败：" + err);
      return;
    }
    var j = null;
    try { j = JSON.parse(data); } catch (e) {
      pass("换链接口返回非 JSON：" + String(data).slice(0, 60));
      return;
    }
    var d = (j && j.data) || {};
    var real = d.url || d.playUrl || "";
    if (!real) {
      pass("换链接口无 url（code=" + (j && j.code) + " rid=" + rid + "）");
      return;
    }
    if (real.indexOf("http://") === 0) real = "https://" + real.slice(7);

    // ---- 3) 就地替换响应体里的音频地址 ----
    var AUDIO_KEY = /^(audiourl|audiohttpsurl|playurl|url|src|fileurl|audio|soundurl)$/i;
    var hits = [];

    function swap(o, path, depth) {
      if (!o || typeof o !== "object" || depth > 8) return;
      for (var k in o) {
        var v = o[k];
        if (typeof v === "string") {
          if (AUDIO_KEY.test(k) && /^https?:\/\//i.test(v)) {
            o[k] = real;
            hits.push(path + k);
          }
        } else if (v && typeof v === "object") {
          swap(v, path + k + ".", depth + 1);
        }
      }
    }
    swap(obj, "", 0);

    // P2P 源 id 必须跟刚换的直链同源。留着旧的等于让播放器继续按广告资源
    // 走 P2P，白换；接口给了新的就换成新的，没给就清空强制走 HTTP 直链。
    var p2p = d.p2p_audiosourceid || d.p2pAudioSourceId || "";
    function fixP2P(o, depth) {
      if (!o || typeof o !== "object" || depth > 8) return;
      for (var k in o) {
        if (/^p2p/i.test(k) && typeof o[k] === "string") {
          o[k] = p2p;
          hits.push("p2p:" + k + (p2p ? "=新" : "=清空"));
        } else if (o[k] && typeof o[k] === "object") {
          fixP2P(o[k], depth + 1);
        }
      }
    }
    fixP2P(obj, 0);

    // 状态码 / 码率 / 时长跟真实资源对齐，否则播放器会按「无权限」处理
    if (d.bitrate) {
      if ("bitrate" in obj) obj.bitrate = d.bitrate;
      if (obj.data && "bitrate" in obj.data) obj.data.bitrate = d.bitrate;
    }
    if (d.duration && obj.data && "duration" in obj.data) obj.data.duration = d.duration;
    if (d.format && obj.data && "format" in obj.data) obj.data.format = d.format;
    if ("respCode" in obj) obj.respCode = 200;
    if ("code" in obj) obj.code = 200;

    note(
      hits.length ? "已换直链" : "未命中音频字段",
      hits.length ? hits.slice(0, 6).join(",") : Object.keys(obj).slice(0, 10).join(",")
    );
    $done({ body: JSON.stringify(obj) });
  });
})();
