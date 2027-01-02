#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Rules Hub - Multi-Client Configuration & Rule Set Compiler
Generates:
  - Surge: profile.conf & modular .list rulesets
  - Quantumult X: profile.conf & modular .list rulesets (ddgksf2013 structure)
  - Shadowrocket: profile.conf & modular .list rulesets
  - Merlin Router: custom proxy / bypass domain lists
"""

import os
import sys
import re
import ast
import json
import time
import base64
import hashlib
import ipaddress
import yaml
import urllib.request
import urllib.error
from pathlib import Path


def _is_ip_address(val):
    try:
        ipaddress.ip_address(str(val).strip())
        return True
    except ValueError:
        return False

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.yaml"
RULES_DIR = BASE_DIR / "rules"
DIST_DIR = BASE_DIR / "dist"
DATA_DIR = BASE_DIR / "data"

SURGE_DIST = DIST_DIR / "surge"
QX_DIST = DIST_DIR / "qx"
ROCKET_DIST = DIST_DIR / "shadowrocket"
ROUTER_DIST = DIST_DIR / "router"
FANCYSS_DIST = ROUTER_DIST / "fancyss"
WEB_DIST = DIST_DIR / "web"
REWRITES_CACHE_DIR = BASE_DIR / "rewrites" / "cached"

CONFIG_DIR = BASE_DIR / "config"


def _load_yaml(path):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


# 客户端映射、图标、策略组顺序、MITM 规则、上游数据源全部外置到 config/ 下，
# 改行为请改配置，不要改代码。
CFG_QX = _load_yaml(CONFIG_DIR / "qx.yaml")
CFG_MITM = _load_yaml(CONFIG_DIR / "mitm.yaml")
CFG_DATA = _load_yaml(CONFIG_DIR / "data_sources.yaml")
CFG_SURGE = _load_yaml(CONFIG_DIR / "surge.yaml")

# 本机专属覆盖：节点引入方式、私有直连规则。
# 这个文件在 .gitignore 里，永远不会进公开仓库 —— 里面会有 VPS IP 和自建域名。
# 不存在时（例如 CI 上构建）自动走脱敏模板，生成的产物是给外人用的。
LOCAL_SURGE_PATH = CONFIG_DIR / "local.surge.yaml"
CFG_SURGE_LOCAL = _load_yaml(LOCAL_SURGE_PATH) if LOCAL_SURGE_PATH.exists() else {}
# 有本机覆盖时，产物是拿来直接用的本地配置，不能再带 MANAGED-CONFIG
# （否则 Surge 会按订阅定时从远端拉回脱敏模板，把节点引入和私有规则一起冲掉）。
IS_LOCAL_SURGE_BUILD = bool(CFG_SURGE_LOCAL)

# Quantumult X 校验配置时必须存在的段落（缺任意一个都会导入失败）
REQUIRED_QX_SECTIONS = list(CFG_QX["required_sections"])

# 上游数据源（用于软路由规则，定期刷新并落地缓存）
CHNROUTE_URL = CFG_DATA["chnroute"]
GFWLIST_URL = CFG_DATA["gfwlist"]
CDN_URL = CFG_DATA["cdn"]
DATA_MAX_AGE = int(CFG_DATA["max_age_days"]) * 86400

# 国内解析器：直连域名的 DNS 一律指向它
QX_DOMESTIC_DNS = str(CFG_QX["domestic_dns"])
QX_DOMESTIC_DOH = [str(u).strip() for u in (CFG_QX.get("domestic_doh") or []) if str(u).strip()]

# build_rewrites() 推导出的 MITM 主机清单，供 build_qx / generate_personal_qx_config 复用
QX_MITM_STATE = {"hosts": []}

# ===== MITM 主机推导 =====
# QX 的 [mitm] hostname 必须写明要解密哪些主机，重写才会生效。
# 上游重写文件里绝大多数是裸规则（没有 hostname 行），所以这里从规则本身反推。
# 只解密「确实有重写规则」的主机，比无脑 MITM 全网更省电、也更不容易搞坏证书校验。
# 具体规则见 config/mitm.yaml。
MITM_HOST_RE = re.compile(CFG_MITM["host_regex"])
MITM_MULTI_TLD = tuple(CFG_MITM["multi_tld"])
# 正则写法无法机械转换时的映射
MITM_OVERRIDES = dict(CFG_MITM["overrides"])
MITM_DENY_SUFFIX = tuple(CFG_MITM.get("deny_suffix", []))
MITM_DENY_EXACT = set(CFG_MITM["deny_exact"])


def _expand_alternation(host):
    """展开 (a|b|c) 形式的简单交替组，最多 16 种。"""
    host = host.replace("(?:", "(")
    m = re.search(r"\(([^()]*\|[^()]*)\)", host)
    if not m:
        return [host]
    alts = m.group(1).split("|")
    if not all(re.fullmatch(r"[A-Za-z0-9.\-\\*]+", a) for a in alts):
        return [host[: m.start()] + host[m.end():]]
    out = []
    for a in alts:
        out.extend(_expand_alternation(host[: m.start()] + a + host[m.end():]))
    return out[:16]


def _strip_unmatched_leading_parens(s):
    """仅剥离包裹整条 URL 的未闭合外层左括号，绝不破坏 (a|b).foo.com 首标签交替组。"""
    while s.startswith("(") and s.count("(") > s.count(")"):
        s = s[1:]
    return s


def _host_to_mitm(host):
    """把规则里的 host 片段转成 [mitm] hostname 条目（0 或多条）。"""
    if host in MITM_OVERRIDES:
        return MITM_OVERRIDES[host]
    h_raw = host.replace(r"\.", ".").replace(r"\-", "-").replace("\\", "")
    if h_raw in MITM_OVERRIDES:
        return MITM_OVERRIDES[h_raw]
    for k, v in MITM_OVERRIDES.items():
        if k.replace(r"\.", ".").replace(r"\-", "-").replace("\\", "") == h_raw:
            return v
    h = h_raw.strip(".")
    if h in MITM_OVERRIDES:
        return MITM_OVERRIDES[h]
    if MITM_HOST_RE.fullmatch(h):
        return [h]
    # 含正则元字符：从右往左取连续的纯字母数字标签，完整保留所有确定的右缀子域
    # （例如 .*\.reader\.qq\.com -> *.reader.qq.com，绝不退化成 *.qq.com 整域通配）
    keep = []
    for lab in reversed(h.split(".")):
        if re.fullmatch(r"[A-Za-z0-9\-]+", lab):
            keep.insert(0, lab)
        else:
            break
    min_labels = 3 if len(keep) >= 2 and ".".join(keep[-2:]) in MITM_MULTI_TLD else 2
    if len(keep) < min_labels:
        return []
    suffix = ".".join(keep)
    if not re.fullmatch(r"(?:[A-Za-z0-9\-]+\.)+[A-Za-z]{2,24}", suffix):
        return []
    return ["*." + suffix]


def mitm_allowed(host):
    """该主机是否允许 MITM。

    排除「无意义的通配目标」（*.com / *.cn，等于解密整个互联网），
    以及 config/mitm.yaml 里 deny_suffix / deny_exact 列出的金融、政务、定位与超级 App 整域。
    """
    h = (host or "").strip().lower()
    if not h or h in MITM_DENY_EXACT:
        return False
    # `*` / `?` 可能出现在任意位置（Clash 的 hostname 是通配符模式），
    # 比对 deny 清单前先把通配符全部抹掉，否则 `p*.meituan.net` 会绕过整域封禁。
    bare = re.sub(r"[*?]", "", h).lstrip(".")
    if not bare or bare in MITM_DENY_EXACT:
        return False
    return not any(bare == sfx or bare.endswith("." + sfx) for sfx in MITM_DENY_SUFFIX)


def normalize_mitm_token(h):
    """清洗单条 inline hostname token 并映射上游非标通配。"""
    h = re.sub(r":\d+$", "", (h or "").strip())
    h = {
        "*.kuwo.*": "*.kuwo.cn",
        "*.xmcdn.*": "*.xmcdn.com",
        "*.xima*.*": "*.ximalaya.com",
        "*.flyert.*": "*.flyert.com",
        "*spclient.spotify.com": "*-spclient.spotify.com",
        "api-access.pangolin-sdk-toutiao.*com": "api-access.pangolin-sdk-toutiao.com",
    }.get(h, h)
    return h


def is_valid_clash_mitm_host(h):
    """校验 hostname 条目是否符合 Clash 的 [MITM] 语法。

    Clash 的 hostname 是**通配符模式列表**，不是域名列表：
      - `*` 与 `?` 允许出现在任意位置（`*.a.com` / `*1rtb.net` /
        `p*.meituan.net` / `*-spclient.spotify.com` 全部合法）；
      - 支持 `IP`、`IP:port`、`[IPv6]:port`，端口由 ModuleHostList 自行拆分。

    所以这里**不做规范化**（早期版本要求必须以 `*.` 开头、且最多一个 `*`，
    把一批上游合法条目误杀，导致对应重写规则在 Clash 上永远不生效）。
    只挡三类会真正搞坏整行的输入：
      1) 空值、含空白 / 逗号 / 分号（会把 hostname 列表截断）；
      2) 非法字符（QX 正则残留、引号等）；
      3) 命中 config/mitm.yaml 的 deny 清单，或通配到裸顶级域
         （`*.com` 等于解密整个互联网）。
    """
    h = (h or "").strip()
    if not h or any(c in h for c in " \t,;"):
        return False
    if not re.fullmatch(r"[A-Za-z0-9._\-*?\[\]:%]+", h):
        return False
    # IPv4 / IPv6（可带端口）按地址处理，不套域名通配语义
    if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}(?::\d{1,5})?", h):
        return True
    if h.startswith("[") and "]" in h:
        return True
    bare = h.strip("*?.")
    if not bare or "." not in bare:
        return False
    if not re.fullmatch(r"[A-Za-z]{2,24}", bare.rsplit(".", 1)[-1]):
        return False
    return mitm_allowed(h)


def sanitize_rewrite_content(content):
    """清洗镜像重写文件内的 inline hostname 与高危 SSL Pinning 规则。

    Quantumult X 加载 [rewrite_remote] 时会直接读取每个远程文件内部的 `hostname = ...`，
    若不在此处同步按 mitm_allowed() 过滤，上游文件内置的 *.baidu.com / *.l.qq.com /
    otheve.beacon.qq.com / 银行 / 12306 域名会绕过主配置 [mitm] 白名单直接触发 TLS 解密。
    """
    out_lines = []
    for line in content.splitlines():
        s = line.strip()
        if (
            not s.startswith(("#", ";", "//"))
            and (" url " in s or " url-and-header " in s or "\turl " in s)
        ):
            low_s = s.lower()
            if "otheve.beacon.qq.com" in low_s or any(sfx in low_s for sfx in MITM_DENY_SUFFIX):
                out_lines.append(f";{line}")
                continue
        m_hn = re.match(r"^([ \t]*hostname[ \t]*=[ \t]*)(.+)$", line, flags=re.IGNORECASE)
        if m_hn:
            prefix, hn_str = m_hn.group(1), m_hn.group(2)
            clean_hosts = []
            seen_h = set()
            for raw_h in hn_str.split(","):
                h = normalize_mitm_token(raw_h)
                if h and MITM_HOST_RE.fullmatch(h) and mitm_allowed(h) and h not in seen_h:
                    seen_h.add(h)
                    clean_hosts.append(h)
            if clean_hosts:
                out_lines.append(f"{prefix}{', '.join(clean_hosts)}")
            continue
        out_lines.append(line)
    return "\n".join(out_lines) + ("\n" if content.endswith("\n") else "")


def derive_mitm_hostnames(paths):
    """从一组重写文件里反推需要 MITM 的主机清单。"""
    hosts = set()
    for p in paths:
        try:
            text = Path(p).read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("#") or s.startswith("//") or s.startswith(";"):
                continue
            if " url " not in s and " url-and-header " not in s and "\turl " not in s:
                continue
            left = re.split(r"\s+url(?:-and-header)?\s+", s, maxsplit=1)[0]
            m = re.match(r"^\(?(\^)?https\??:\\?/\\?/(.*)$", left)
            if not m:
                continue
            rest = m.group(2).replace("(?:", "(")
            m_sep = re.search(r"\\?/|\\?\?|\$", rest)
            raw = rest[:m_sep.start()] if m_sep else rest
            raw = re.sub(r"\(:\d+\)\??", "", raw)
            candidates = [raw]
            # 仅提取顶层 `|` 分支后的备选主机名（如 bdyybata1.js），绝不扫描路径段或主机后缀子串
            for m_sub in re.finditer(
                r"(?:^|\|)\(?(?:[A-Za-z0-9\-]+|\([A-Za-z0-9.\-\|]+\))(?:\\\.[A-Za-z0-9\-]+)+(?=\\?/)",
                rest,
            ):
                candidates.append(m_sub.group(0).lstrip("|"))
            for cand in candidates:
                cand = _strip_unmatched_leading_parens(cand)
                for item in _expand_alternation(cand):
                    hosts.update(_host_to_mitm(item))

    hosts = {h for h in hosts if mitm_allowed(h)}
    hosts -= MITM_DENY_EXACT

    # 收敛：已经有 *.foo.com 就不再单列 a.foo.com
    wild = {h for h in hosts if h.startswith("*.")}
    out = set(wild)
    for h in hosts:
        if h.startswith("*."):
            continue
        parts = h.split(".")
        if not any("*." + ".".join(parts[i:]) in wild for i in range(1, len(parts))):
            out.add(h)
    return sorted(out)


def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def read_rule_file(rel_path):
    full_path = BASE_DIR / rel_path
    if not full_path.exists():
        return []
    lines = []
    with open(full_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and not line.startswith(";"):
                lines.append(line)
    return lines


UPSTREAM_CACHE_DIR = DATA_DIR / "cache" / "upstream"

# 抓取失败且没有缓存可用的来源 —— 这些是真的丢数据，构建结束要报错
DEGRADED_SOURCES = []


def _upstream_cache_path(url):
    return UPSTREAM_CACHE_DIR / (hashlib.sha1(url.encode("utf-8")).hexdigest()[:16] + ".txt")


def _read_upstream_cache(url):
    p = _upstream_cache_path(url)
    if not p.exists():
        return None, None
    age = (time.time() - p.stat().st_mtime) / 86400
    lines = [ln.strip() for ln in p.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
    return lines, age


def fetch_upstream(url, timeout=8, retries=2):
    """抓上游规则；失败时回退到「上次成功的内容」，而不是悄悄退化成空。

    为什么必须有这层缓存：
      GitHub raw 在国内很不稳，实测同一台机器连续构建，会随机有一条超时。
      原来的实现是「抓不到就只用本地 rules/*.txt」——构建照样成功、照样发布，
      但 reject.list 会从 794 条掉到 12 条，媒体清单少 800 条，而且只有一个
      ⚠️ 警告，不会让任何人停下来。等于用一次网络抖动，换一份残废配置上线。
      现在：成功就落盘缓存，失败就复用上次成功的版本并报出缓存年龄。
    """
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; RulesHubCompiler/1.0)"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as response:
                content = response.read().decode("utf-8", errors="ignore")
            lines = []
            for line in content.splitlines():
                line = line.strip()
                if line and not line.startswith("#") and not line.startswith(";"):
                    lines.append(line)
            if lines:
                try:
                    UPSTREAM_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                    _upstream_cache_path(url).write_text("\n".join(lines) + "\n", encoding="utf-8")
                except OSError:
                    pass
                return lines
            last_err = ValueError("上游返回空内容")
        except Exception as e:  # noqa: BLE001 - 网络异常种类很多，统一兜底
            last_err = e
        if attempt < retries:
            time.sleep(1.5)

    cached, age = _read_upstream_cache(url)
    if cached:
        print(f"   ⚠️  上游抓取失败（{last_err}），改用 {age:.1f} 天前的缓存: {url}")
        return cached
    print(f"   ⚠️  上游抓取失败且无缓存，该来源只剩本地规则: {url}")
    DEGRADED_SOURCES.append(url)
    return []


REWRITE_UA = "Quantumult X/1.4.2 (iPhone; iOS 18.0)"


def fetch_raw(url, timeout=12, ua=None):
    """Fetch raw text without stripping comments/blank lines (safe for JS & data files)."""
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": ua or "Mozilla/5.0 (compatible; RulesHubCompiler/1.0)"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="ignore")
    except Exception as e:
        print(f"   ⚠️  [Warning] Raw fetch failed for {url}: {e}")
        return None


def fetch_bytes(url, timeout=12):
    """Fetch raw bytes（图标等二进制资源用，走 fetch_raw 会被 utf-8 解码写坏）。"""
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; RulesHubCompiler/1.0)"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.read()
    except Exception as e:
        print(f"   ⚠️  [Warning] Binary fetch failed for {url}: {e}")
        return None


def is_html_payload(text):
    """Detect HTML landing/error pages (e.g. Cloudflare 302 -> homepage) masquerading as rule files."""
    if not text:
        return False
    head = text.lstrip()[:400].lower()
    return ("<!doctype" in head) or head.startswith("<html") or "<head>" in head or "<title>" in head


def valid_rewrite_payload(text):
    """A usable rewrite resource must contain rewrite/script directives, not an HTML page."""
    if not text or len(text.strip()) < 30 or is_html_payload(text):
        return False
    markers = ("[rewrite_local]", "[mitm]", "hostname", " url ", "url script", "script-", "reject", "http-response")
    return any(m in text for m in markers)


def read_text(path):
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""


def write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def is_fresh(path, max_age=DATA_MAX_AGE):
    try:
        return path.exists() and (time.time() - os.path.getmtime(path)) < max_age
    except Exception:
        return False


def load_cached_data(cache_path, url, parser, min_items, label):
    """Load a data file from cache when fresh, otherwise refresh from upstream with validation.

    Bad payloads never overwrite a good cache — this is what kept 4 HTML pages alive
    in the rewrite mirror before.
    """
    if is_fresh(cache_path):
        cached = read_text(cache_path)
        if cached:
            return parser(cached)
    raw = fetch_raw(url, timeout=20)
    if raw and not is_html_payload(raw):
        items = parser(raw)
        if len(items) >= min_items:
            write_text(cache_path, raw)
            print(f"   ✅ [Data] {label}: 已刷新 {len(items)} 条")
            return items
        print(f"   ⚠️  [Data] {label}: 内容过短（{len(items)} 条），疑似异常")
    cached = read_text(cache_path)
    if cached:
        print(f"   ℹ️  [Data] {label}: 使用本地缓存")
        return parser(cached)
    print(f"   ⚠️  [Data] {label}: 无可用数据")
    return []


def parse_cidr_list(text):
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith(";"):
            continue
        if "/" in s and " " not in s:
            out.append(s)
    return out


def parse_gfwlist_domains(text):
    """Decode the base64 AutoProxy gfwlist and extract plain domains."""
    try:
        decoded = base64.b64decode(text.encode("utf-8")).decode("utf-8", errors="ignore")
    except Exception:
        decoded = text
    domains = []
    for line in decoded.splitlines():
        s = line.strip()
        if not s or s.startswith("!") or s.startswith("[") or s.startswith("@@"):
            continue
        if s.startswith("/") and s.endswith("/"):
            continue
        if "*" in s:
            continue
        if s.startswith("||"):
            s = s[2:]
        elif s.startswith("|") or s.startswith("."):
            s = s[1:]
        s = s.split("/")[0].split("^")[0].split(":")[0].strip().lower()
        if re.match(r"^[a-z0-9][a-z0-9.\-]*\.[a-z]{2,}$", s):
            domains.append(s)
    return sorted(set(domains))


def parse_china_domains(text):
    """Extract domains from felixonmars dnsmasq-china-list (server=/domain/114.114.114.114)."""
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^server=/([^/]+)/", s)
        if m:
            d = m.group(1).lower()
            if re.match(r"^[a-z0-9][a-z0-9.\-]*\.[a-z]{2,}$", d):
                out.append(d)
    return sorted(set(out))


def normalize_rule(line):
    """Normalize rule syntax across different formats into clean Surge-compatible format."""
    parts = [p.strip() for p in line.split(",")]
    if not parts or not parts[0]:
        return None
    rtype = parts[0].upper()
    if rtype in ("URL-REGEX", "AND", "OR", "NOT"):
        # URL-REGEX 强依赖 MITM 解密才能看到路径，且在 QX / Clash 规则表里属于非法语法；
        # 复合逻辑规则（AND/OR/NOT）在 QX 与 Clash classical provider 中同样不兼容，直接剔除。
        return None
    if rtype in ("DOMAIN-SUFFIX", "HOST-SUFFIX"):
        return f"DOMAIN-SUFFIX,{parts[1]}"
    elif rtype in ("DOMAIN", "HOST"):
        return f"DOMAIN,{parts[1]}"
    elif rtype in ("DOMAIN-KEYWORD", "HOST-KEYWORD"):
        return f"DOMAIN-KEYWORD,{parts[1]}"
    elif rtype == "USER-AGENT":
        return f"USER-AGENT,{parts[1]}"
    elif rtype == "IP-CIDR":
        # 强制保留 no-resolve：避免 Surge / Clash 在扫描前序规则集（如 reject.list）时
        # 对所有域名请求触发同步本地 DNS 解析，拖慢国内外首包并破坏境外域名远端解析。
        return f"IP-CIDR,{parts[1]},no-resolve"
    elif rtype in ("IP-CIDR6", "IP6-CIDR"):
        return f"IP-CIDR6,{parts[1]},no-resolve"
    elif rtype == "IP-ASN":
        return f"IP-ASN,{parts[1]},no-resolve"
    elif rtype == "PROCESS-NAME":
        return f"PROCESS-NAME,{parts[1]}"
    elif "." in parts[0] and " " not in parts[0] and not parts[0].startswith("/"):
        # Pure domain format (e.g. from DNS blocklists or AdGuard)
        return f"DOMAIN-SUFFIX,{parts[0]}"
    return line


def extract_domain(rule_line):
    """Extract domain name for matching against immunity lists."""
    parts = [p.strip() for p in rule_line.split(",")]
    if len(parts) >= 2 and parts[0] in ("DOMAIN", "DOMAIN-SUFFIX", "HOST", "HOST-SUFFIX"):
        return parts[1].lower()
    return None


def get_qx_tag(rule_id):
    return CFG_QX["tag_map"].get(rule_id, rule_id)


def map_target_to_qx(target):
    if not target:
        return None
    t_upper = target.upper()
    if t_upper == "DIRECT":
        return "direct"
    elif t_upper == "REJECT":
        return "reject"
    elif t_upper == "PROXY":
        return "全球加速"
    elif t_upper == "MEDIA":
        return "国际媒体"
    return target


def to_qx_rule(line, target=None):
    """Translate Surge rule line to Quantumult X syntax with optional policy assignment.

    注意：Quantumult X 原生分流语法不支持 no-resolve。任何出现在前序订阅（如 reject.list /
    media.list）或 [filter_local] 顶部的 IP-CIDR / IP6-CIDR / IP-ASN 规则，都会迫使 QX
    在对域名请求匹配后续规则前先发起本地同步 DNS 解析：
      1) 国内站点平白多一次阻塞等待；
      2) 境外站点被送去国内 DNS（223.5.5.5）解析，触发抢答投毒或 2-5 秒超时，
         彻底破坏 [dns] 段「境外域名不在本地解析」的设计。
    因此业务分流表只输出纯域名与 UA 规则；局域网与国内 IP 判别统一收敛至末尾的 geoip_cn.list。
    """
    parts = [p.strip() for p in line.split(",")]
    if not parts or len(parts) < 2:
        return None
    rule_type = parts[0].upper()
    qx_target = map_target_to_qx(target)
    suffix = f",{qx_target}" if qx_target else ""

    if rule_type in ("DOMAIN-SUFFIX", "HOST-SUFFIX"):
        return f"HOST-SUFFIX,{parts[1]}{suffix}"
    elif rule_type in ("DOMAIN", "HOST"):
        return f"HOST,{parts[1]}{suffix}"
    elif rule_type in ("DOMAIN-KEYWORD", "HOST-KEYWORD"):
        return f"HOST-KEYWORD,{parts[1]}{suffix}"
    elif rule_type == "USER-AGENT":
        return f"USER-AGENT,{parts[1]}{suffix}"
    elif rule_type in ("IP-CIDR", "IP-CIDR6", "IP6-CIDR", "IP-ASN", "PROCESS-NAME", "URL-REGEX", "AND", "OR", "NOT"):
        return None
    return None


def extract_domains_for_router(lines):
    """Extract clean domain names for Asuswrt-Merlin custom lists."""
    domains = []
    for line in lines:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 2:
            if parts[0] in ("DOMAIN", "DOMAIN-SUFFIX"):
                domains.append(parts[1])
    return sorted(list(set(domains)))


def build_surge(config, rule_data):
    SURGE_DIST.mkdir(parents=True, exist_ok=True)
    base_url = config["meta"]["base_url"]
    
    # 1. Output individual modular .list files
    for r in config["rule_sources"]:
        rule_id = r["id"]
        if "file" in r:
            lines = rule_data.get(r["file"], [])
            list_content = [f"# {r.get('desc', rule_id)}", f"# Source: Rules Hub", ""]
            list_content.extend(lines)
            out_file = SURGE_DIST / f"{rule_id}.list"
            with open(out_file, "w", encoding="utf-8") as f:
                f.write("\n".join(list_content) + "\n")
    
    # 2. Output complete Managed Profile
    profile = []
    if IS_LOCAL_SURGE_BUILD:
        profile.append("# ===== Rules Hub — Surge 5 本机配置 =====")
        profile.append("# 由 generator/build.py 生成，直接覆盖 ~/Library/Application Support/Surge/Profiles/")
        profile.append("# 节点不在这里（#!include Proxy.dconf），私有规则在 config/local.surge.yaml，")
        profile.append("# 两边都不进仓库，所以重新生成不会冲掉它们。")
    else:
        profile.append(f"#!MANAGED-CONFIG {base_url}/surge/profile.conf interval={config['meta'].get('managed_interval', 86400)} strict=false")
        profile.append(f"# ===== Rules Hub Managed Profile for Surge 5 =====")
        profile.append(f"# Author: {config['meta']['author']}")
        profile.append(f"# 提示：此配置为安全脱敏模板，绝不包含任何私密节点密码或IP。")
        profile.append(f"# 请在客户端本地的 [Proxy] 填入您的真实节点，或在策略组中关联您的本地节点。")
    profile.append("")
    profile.append("[General]")
    # 强化项全部来自 config/surge.yaml，本机实测过的值，note 会作为注释一起输出
    for item in CFG_SURGE.get("general", []):
        note = item.get("note")
        if note:
            profile.append("# " + " ".join(note.split()))
        profile.append(f"{item['key']} = {item['value']}")
    profile.append("")

    # DNS 解析模式：显式 redir-host（基于真实 IP 路由），让 GEOIP,CN 稳定生效，
    # 国内域名（含政务站）可靠直连。默认 fake-ip 下 GEOIP 对内网/政务 IP 偶发漏判，
    # 会把国内站送进海外节点（手机 QX 用真实 IP 所以正常，Mac 却漏）。
    # DNS 防泄漏已由 encrypted-dns-server + hijack-dns 兜底，切 redir-host 不泄。
    profile.append("[DNS]")
    profile.append("enhanced-mode = redir-host")
    profile.append("")

    # Proxy：本机用 #!include 引入独立的节点文件，换模板永远不用重加节点
    profile.append("[Proxy]")
    proxy_include = CFG_SURGE_LOCAL.get("proxy_include")
    if proxy_include:
        # 注意：#!include 前面不要插入注释行。实测一旦有注释，Surge 会把这一行
        # 当普通文本吃掉，[Proxy] 拿不到任何节点，紧接着所有策略组报
        # 「unknown policy name」—— 表现非常像节点丢了，其实是指令没生效。
        profile.append(proxy_include)
    else:
        profile.append("# 节点槽位：本地添加同名节点即可无缝承载")
        for slot in CFG_SURGE.get("proxy_slots", []):
            profile.append(f"{slot} = direct")
    profile.append("")
    
    # Proxy Groups
    profile.append("[Proxy Group]")
    # Fallback groups
    # 关掉后台测速：Surge 没有 Clash 的 lazy 概念，url-test/fallback 必定周期性直连真实 IP。
    # 自建单节点本来就没有「节点池互相替换」的前提，自动测速纯属给墙发信标，故改成手动 select。
    surge_known_nodes = set(CFG_SURGE.get("proxy_slots", []))
    fallback_names_set = {fg["name"] for fg in config.get("fallback_groups", [])}
    policy_names_set = {p["name"] for p in config.get("policies", []) if p.get("type") == "select"}
    surge_allowed = surge_known_nodes | fallback_names_set | policy_names_set | {"DIRECT", "REJECT"}

    for fg in config.get("fallback_groups", []):
        g_name = fg["name"]
        fg_members = [m for m in fg["proxies"] if m in surge_allowed]
        proxies_str = ", ".join(fg_members)
        profile.append(f"{g_name} = select, {proxies_str}")
    
    profile.append("")
    # Main business policy groups
    for p in config.get("policies", []):
        p_name = p["name"]
        p_type = p["type"]
        if p_type == "select":
            members = [m for m in p["proxies"] if m != p_name and m in surge_allowed]
            # 每个组末尾都补上 Proxy 与 DIRECT，和 QX 侧一致：
            # 不补的话想临时把某个组切成直连，客户端里根本没这个选项，
            # 只能回来改配置重新生成 —— 那正是「每次更新都得手工调整」的来源。
            # 注意别把自己加进自己（Proxy 组的成员不能是 Proxy）。
            for builtin in ("Proxy", "DIRECT"):
                if builtin != p_name and builtin not in members:
                    members.append(builtin)
            default_sel = p.get("surge_default") or p.get("default_select")
            if default_sel and default_sel != p_name and default_sel in members:
                members.remove(default_sel)
                members.insert(0, default_sel)
            profile.append(f"{p_name} = select, {', '.join(members)}")
    profile.append("")
    
    # Rules section
    profile.append("[Rule]")
    # 局域网与私有直连规则必须排在 PROCESS-NAME 之前！
    # 否则 Gemini / agy / Claude 等进程访问本机 (127.0.0.1:18990) 或局域网 (192.168.50.x) 时，
    # 会先命中 PROCESS-NAME 被强行送往远端 VPS 节点，导致内置浏览器/本地通信打不开。
    local_rules = CFG_SURGE_LOCAL.get("local_rules", [])
    if local_rules:
        profile.append("# > 局域网与自己的服务器：直连，不绕道（最高优先级，防 PROCESS-NAME 劫持本地流量）")
        for line in local_rules:
            profile.append(line)
        profile.append("")
    else:
        profile.append("RULE-SET,LAN,DIRECT")
        profile.append("")

    profile.append("# > 进程级优先规则 (Surge Mac 专享防漏双保险)")
    for r in config["rule_sources"]:
        target = r.get("target")
        # process_platforms 用来声明「这条进程规则只在哪些端有效」。
        # macOS 上 WorkBuddy 两个客户端的可执行文件都叫 Electron，PROCESS-NAME 永远
        # 匹配不上，写进 Surge 就是一条死规则；iOS/QX 侧进程名是有效的，仍然保留。
        plats = r.get("process_platforms")
        if plats and "surge" not in plats:
            continue
        for proc in r.get("process", []):
            profile.append(f"PROCESS-NAME,{proc},{target}")

    profile.append("")
    profile.append("# > 模块化分流规则集 (通过本 Hub 远程订阅)")
    interval = CFG_SURGE.get("ruleset_update_interval", 86400)
    for r in config["rule_sources"]:
        rule_id = r["id"]
        target = r.get("target")
        r_type = r.get("type")
        if r_type == "GEOIP":
            country = r.get("country", "CN")
            profile.append(f"GEOIP,{country},{target}")
        elif r_type == "FINAL":
            profile.append(f"FINAL,{target},dns-failed")
        elif "file" in r:
            profile.append(f"RULE-SET,{base_url}/surge/{rule_id}.list,{target},update-interval={interval}")
    
    out_profile = SURGE_DIST / "profile.conf"
    with open(out_profile, "w", encoding="utf-8") as f:
        f.write("\n".join(profile) + "\n")


QX_NAME_MAP = dict(CFG_QX["name_map"])
QX_ICONS = dict(CFG_QX["icons"])


def build_qx_policy_block(config, node_tags, extra_resource_tags=None):
    """从 config.yaml 派生 QX 策略组，自动剔除当前不存在的节点，避免导入时报引用错误。

    2026-11-14 策略组统一规范：
      · 每个业务策略组均包含内置 `proxy`（在 QX 界面显示为 `Proxy`，跟随顶部主节点选择）、
        `direct`（直连）以及全部真实存在的自建节点（Lightsail Singapore / Oracle San Jose / Google Oregon）；
      · 不再生成名不副实的 `static=自动选择` 冗余组；
      · 各组默认首选项由 config.yaml 的 qx_default 决定。
    """
    policies = {p["name"]: p for p in config.get("policies", []) if p.get("type") == "select"}
    order = list(CFG_QX["policy_order"])
    names = {k: QX_NAME_MAP.get(k, k) for k in policies}
    node_set = set(node_tags)
    extra_tags = list(extra_resource_tags or [])
    lines = []

    # 第三方远程订阅（如 Kitty Network）单独成正则策略组并排在最前面，
    # 避免在业务策略组上混写显式节点与 resource-tag-regex（QX 中混写会导致策略组灰显且 img-url 不生效）。
    for rtag in extra_tags:
        r_icon = QX_ICONS.get(rtag) or QX_ICONS.get("全球加速")
        lines.append(f"static={rtag}, resource-tag-regex=^{rtag}$" + (f", img-url={r_icon}" if r_icon else ""))

    for key in order:
        p = policies.get(key)
        if not p:
            continue
        name = names[key]
        members = []
        for m in p.get("proxies", []):
            if m == key:
                continue
            mu = str(m).upper()
            if mu == "DIRECT":
                mm = "direct"
            elif mu == "REJECT":
                mm = "reject"
            elif mu == "PROXY":
                mm = "proxy"
            elif m in names:
                mm = names[m]
            elif m in node_set:
                mm = m
            else:
                continue
            if mm == name:
                continue
            if mm not in members:
                members.append(mm)
        # 确保每个策略组都具备 proxy（跟随顶部主 Proxy）、第三方订阅组、direct 以及全部可用节点
        for rtag in extra_tags:
            if rtag not in members:
                members.append(rtag)
        for n_tag in node_tags:
            if n_tag not in members:
                members.append(n_tag)
        if "proxy" not in members:
            members.append("proxy")
        if "direct" not in members:
            members.append("direct")

        default_first = p.get("qx_default")
        if default_first:
            df = {
                "DIRECT": "direct",
                "REJECT": "reject",
                "Proxy": "proxy",
                "proxy": "proxy",
            }.get(default_first, default_first)
            if df in members:
                members.remove(df)
                members.insert(0, df)
        if not members:
            members = ["proxy", "direct"]
        icon = QX_ICONS.get(name)
        lines.append(f"static={name}, {', '.join(members)}" + (f", img-url={icon}" if icon else ""))

    tail = []
    for t in ["proxy", "全球加速", "direct"] + list(node_tags):
        if t not in tail:
            tail.append(t)
    lines.append(f"static=兜底分流, {', '.join(tail)}, img-url={QX_ICONS['兜底分流']}")
    return lines


def validate_qx_config(text, label):
    """Import-blocking checks: required sections + policy references that QX will reject."""
    problems = []
    for sec in REQUIRED_QX_SECTIONS:
        if not re.search(r"^\[" + re.escape(sec) + r"\]\s*$", text, re.MULTILINE):
            problems.append(f"缺少段落 [{sec}]")

    defined = set(re.findall(
        r"^(?:static|url-latency-benchmark|available|round-robin|dest-hash)=([^,\n]+)", text, re.MULTILINE))
    defined |= {"direct", "reject", "proxy"}

    for pol in re.findall(r"force-policy=([^,\n]+)", text):
        if pol.strip() not in defined:
            problems.append(f"force-policy 引用了未定义的策略: {pol.strip()}")

    if problems:
        print(f"   ❌ [QX] {label} 校验未通过：")
        for p in problems:
            print(f"        - {p}")
    else:
        print(f"   ✅ [QX] {label} 校验通过（{len(REQUIRED_QX_SECTIONS)} 个必需段落齐全）")
    return problems


# ===== 自检页：用来判断 MITM / 重写到底有没有生效 =====
# 没有这一步，用户只能靠"广告还在不在"猜，而广告有没有是多个原因叠加的结果。
# 这里放一条只作用于自己站点的重写：打开页面看到绿色横幅 = MITM 通、脚本执行通。



def build_qx_selftest_rules(base_url):
    """生成 rewrite_local 里的自检规则，并落盘对应的 JS。"""
    parsed = re.sub(r"^https?://", "", base_url).strip("/")
    host = parsed.split("/")[0]
    prefix = parsed[len(host):].strip("/")
    rw_dir = QX_DIST / "rewrites"
    rw_dir.mkdir(parents=True, exist_ok=True)
    # 自检脚本外置：改脚本逻辑请改 templates/selftest.js
    (rw_dir / "selftest.js").write_text(
        read_text(BASE_DIR / "templates" / "selftest.js"), encoding="utf-8")

    # 自检页模板外置：改样式改文案请改 web/selftest.html
    tpl = read_text(BASE_DIR / "web" / "selftest.html")
    html = (tpl.replace("{{base_url}}", base_url)
               .replace("{{build_time}}", time.strftime("%Y-%m-%d %H:%M")))
    (QX_DIST / "selftest.html").write_text(html, encoding="utf-8")

    esc_host = host.replace(".", r"\.")
    path_part = ("/" + prefix if prefix else "") + "/qx/selftest"
    esc_path = path_part.replace("/", r"\/")
    return [f"^https?:\\/\\/{esc_host}{esc_path} url script-response-body {base_url}/qx/rewrites/selftest.js"]


# ===== [dns] 段：直连域名必须走国内解析器 =====
# QX 的默认 server 是 1.1.1.1 / 8.8.8.8。境外解析器不带 ECS，会把国内 CDN 域名
# 指到境外节点。实测（路由器上 ping）：
#   qq.com      1.1.1.1 → 43.169.32.67   301ms  |  223.5.5.5 → 60.29.240.41   18ms
#   bilibili    1.1.1.1 → 148.153.46.90  241ms  |  223.5.5.5 → 218.60.18.18    2ms
#   img.alicdn  1.1.1.1 → 8.25.82.183    231ms  |  223.5.5.5 → 124.95.190.99  1.9ms
#   i0.hdslb    1.1.1.1 → 157.185.179.197 260ms |  223.5.5.5 → 42.59.17.129   7.7ms
# 而且解析到境外 IP 后，geoip 会判成非 CN，把本该直连的流量送进代理。
# 所以 rules/direct.txt 里的每个 DOMAIN-SUFFIX 都要派生一条国内 DNS 规则。
# 解析器地址在 config/qx.yaml 的 domestic_dns，不再写死在这里。


def build_qx_dns_lines():
    """生成 QX 的 [dns] 段。

    两条硬约束，缺一条都会出问题：

    1) 默认解析器里不能有境外明文 DNS。
       [filter_local] 末尾是 `geoip, cn, direct` —— 任何没被前面规则命中的域名，
       都必须先本地解析出 IP 才能判断归属，这一步是真的会发 DNS 查询。
       原来默认服务器是 1.1.1.1 / 8.8.8.8，等于把这些查询明文送给境外：
       蜂窝网络下运营商全程可见，国内对这两个地址的查询还经常被投毒。
       现在只留国内解析器；境外域名交给代理服务器远端解析，本地一次都不查。

    2) 直连域名的解析必须走国内，且覆盖范围要和 [filter_local] 的直连规则一致。
       unbreak.txt 之前只进了 filter_local、没进 [dns]，于是 apple.com /
       icloud.com / crashlytics.com 这些「直连但按境外解析」的域名落到默认服务器，
       CDN 返回境外节点 —— 慢，而且解析出境外 IP 后 geoip 判成非 CN，
       本该直连的流量又被送进代理。DOMAIN 精确条目（time.apple.com 等）同理，
       之前只处理了 DOMAIN-SUFFIX。
    """
    lines = [
        "no-ipv6",
        "no-system",
        f"server={QX_DOMESTIC_DNS}",
        "server=119.29.29.29",
    ]
    if QX_DOMESTIC_DOH:
        lines.append("# 国内加密 DoH（并发查询，上方 server 作为 bootstrap 解析 DoH 域名；境外域名交节点远端解析）")
        lines.append(f"doh-server={', '.join(QX_DOMESTIC_DOH)}")
        lines.append("# 家里 DDNS 入口走系统 DNS：连家里 Wi-Fi 时由路由器 dnsmasq 秒解内网 192.168.50.152，蜂窝下走运营商解析公网 IP")
        lines.append("server=/cctv.lifehackers.cc/system")
        return lines
    lines.extend([
        "# 境外域名不在这里解析：交给代理服务器远端解析，本地不查，天然无泄露",
        "# .cn 由 CNNIC 管理，不存在污染问题，整段走国内",
        f"server=/*.cn/{QX_DOMESTIC_DNS}",
        "# 家里 DDNS 入口走系统 DNS：连家里 Wi-Fi 时由路由器 dnsmasq 秒解内网 192.168.50.152，蜂窝下走运营商解析公网 IP",
        "server=/cctv.lifehackers.cc/system",
    ])
    suffix, exact = [], []
    for rel in ("rules/unbreak.txt", "rules/direct.txt"):
        fpath = BASE_DIR / rel
        if not fpath.exists():
            continue
        for line in read_text(fpath).splitlines():
            s = line.strip()
            if not s or s.startswith("#") or s.startswith(";"):
                continue
            parts = [p.strip() for p in s.split(",")]
            if len(parts) < 2:
                continue
            kind, dom = parts[0].upper(), parts[1].lower()
            if kind == "DOMAIN-SUFFIX":
                suffix.append(dom)
            elif kind == "DOMAIN":
                exact.append(dom)
            # DOMAIN-KEYWORD 无法表达成 QX 的 server=/.../ 规则，跳过。
            # BYD 那几条 keyword 都有对应的 DOMAIN-SUFFIX，不会漏。

    seen, uniq_suffix = set(), []
    for d in suffix:
        if d not in seen and "." in d:
            seen.add(d)
            uniq_suffix.append(d)
    seen, uniq_exact = set(), []
    for d in exact:
        if d not in seen and "." in d and d != "cctv.lifehackers.cc":
            seen.add(d)
            uniq_exact.append(d)

    if uniq_suffix or uniq_exact:
        lines.append("# 直连域名走国内 DNS（由 rules/unbreak.txt + direct.txt 自动派生，勿手改）")
        for d in uniq_suffix:
            lines.append(f"server=/*.{d}/{QX_DOMESTIC_DNS}")
        for d in uniq_exact:
            # 精确域名用 /x/ 写法：/*.x/ 要求必须有子域，裸域会漏掉
            lines.append(f"server=/{d}/{QX_DOMESTIC_DNS}")
    return lines


def build_qx(config, rule_data, produced=None):
    QX_DIST.mkdir(parents=True, exist_ok=True)
    base_url = config["meta"]["base_url"]
    write_qx_geoip_list()

    # 1. Output individual modular .list files for QX
    for r in config["rule_sources"]:
        rule_id = r["id"]
        target = r.get("target")
        if "file" in r:
            raw_lines = rule_data.get(r["file"], [])
            qx_lines = []
            for line in raw_lines:
                converted = to_qx_rule(line, target)
                if converted:
                    qx_lines.append(converted)

            list_content = [f"# {r.get('desc', rule_id)} (Quantumult X)", f"# Source: Rules Hub", ""]
            list_content.extend(qx_lines)
            out_file = QX_DIST / f"{rule_id}.list"
            with open(out_file, "w", encoding="utf-8") as f:
                f.write("\n".join(list_content) + "\n")

    # 2. Output full Quantumult X configuration profile (public safe template, 无节点)
    qx = []
    qx.append("# ===== Rules Hub Quantumult X Configuration =====")
    qx.append(f"# Author: {config['meta']['author']}")
    qx.append("# 结构遵循 Quantumult X 官方段落规范，全端统一调度，无节点泄露")
    qx.append("# 本文件为公开模板：导入后请在 [server_local] 填入你的节点，策略组会自动生效")
    qx.append("")
    qx.append("[general]")
    qx.append("excluded_routes=192.168.0.0/16, 10.0.0.0/8, 172.16.0.0/12, 100.64.0.0/10, 127.0.0.0/8")
    qx.append("udp_whitelist=1-442, 444-65535")
    qx.append("udp_drop_list=443")
    qx.append("dns_exclusion_list=*.10099.com.cn, *.cmpassport.com, *.jegotrip.com.cn, *.icitymobile.mobi, id6.me, *.pingan.com.cn, *.apple.com, *.icloud.com, *.icloud-content.com, *.mzstatic.com, *.cdn-apple.com, *.aaplimg.com, *.appstore.com, *.apple-cloudkit.com, *.apple-dns.net")
    qx.append("server_check_url=http://connectivitycheck.gstatic.com/generate_204")
    qx.append("server_check_timeout=5000")
    qx.append("")
    qx.append("[dns]")
    qx.extend(build_qx_dns_lines())
    qx.append("")
    qx.append("[policy]")
    qx.append("# 策略组由 config.yaml 自动派生；无节点时全部回落到内置 proxy，保证可导入")
    qx.extend(build_qx_policy_block(config, []))
    qx.append("")
    qx.append("[server_local]")
    qx.append("# 在此填入本地节点，例如：")
    qx.append("# shadowsocks=1.2.3.4:443, method=chacha20-ietf-poly1305, password=xxx, tag=Lightsail Singapore")
    qx.append("")
    qx.append("[server_remote]")
    qx.append("")
    qx.append("[filter_local]")
    qx.append("# 内联规则优先级高于所有 filter_remote，这里只放通用兜底；")
    qx.append("# 业务分组（Claude / WorkBuddy …）一律走下面的远程资源，才不会被压掉。")
    qx.append("final, 兜底分流")
    qx.append("")
    qx.append("[filter_remote]")
    for r in config["rule_sources"]:
        rule_id = r["id"]
        target = r.get("target")
        force_target = map_target_to_qx(target)
        if "file" in r:
            qx.append(f"{base_url}/qx/{rule_id}.list, tag={get_qx_tag(rule_id)}, force-policy={force_target}, update-interval=86400, opt-parser=false, enabled=true")
    # geoip 必须是最后一条：前面所有域名规则都没命中时才轮到它
    qx.append(qx_geoip_remote_line(base_url))
    qx.append("")
    qx.append("[rewrite_local]")
    qx.extend(build_qx_selftest_rules(base_url))
    qx.append("")
    qx.append("[rewrite_remote]")
    for rw in config.get("rewrites", []):
        fn = rw["filename"]
        if produced is not None and fn not in produced:
            continue
        if rw.get("mirror_only", False):
            continue  # 只镜像到 dist 供别的重写引用，本身不是订阅条目
        name = rw["name"]
        opt_str = str(rw.get("opt_parser", False)).lower()
        enb_str = str(rw.get("enabled", True)).lower()
        qx.append(f"{base_url}/qx/rewrites/{fn}, tag={name}, update-interval=86400, opt-parser={opt_str}, enabled={enb_str}")
    qx.append("")
    qx.append("[task_local]")
    qx.append("")
    qx.append("[http_backend]")
    qx.append("")
    qx.append("[mitm]")
    qx.append("skip_validating_cert = true")
    qx.append("force_sni_domain_name = false")
    mitm_hosts = QX_MITM_STATE.get("hosts") or []
    # 注意：QX 的 hostname 只认 * 和 ? 通配符，不支持 "-" 排除语法。
    # 早期配置里那串 "-*.fcbox.com, -*huami.com, ..." 全是无效条目，
    # 等于 hostname 列表匹配不到任何主机 —— 这就是重写长期静默失效的根因。
    qx.append(f"hostname = {', '.join(mitm_hosts)}" if mitm_hosts else "hostname =")
    qx.append("")

    text = "\n".join(qx) + "\n"
    with open(QX_DIST / "profile.conf", "w", encoding="utf-8") as f:
        f.write(text)
    validate_qx_config(text, "dist/qx/profile.conf")


# 重写文件内部还会引用别的脚本（script-response-body 等），这些 URL 绝大多数
# 指向 raw.githubusercontent.com。而重写自己是被镜像到自托管地址的，
# 于是形成一个错位：文件从国内能拿到，它要用的脚本却要回 GitHub 拿。
# 国内直连环境下 QX 拉这些脚本经常超时，请求被阻塞 ——
# 表现为 App 某些页面加载不出来、提示「网络不畅」。
# 所以脚本也要跟着镜像，和设备拉重写文件走同一条路。
SCRIPT_REF_RE = re.compile(
    r"\b(script-(?:response-body|request-body|echo-response|analyze-echo-response"
    r"|request-header|response-header))\s+(https?://[^\s]+)"
)
SCRIPT_CACHE_DIR = REWRITES_CACHE_DIR / "scripts"


_KNOWN_ASSET_EXT = (".js", ".json", ".conf", ".png", ".jpg", ".jpeg", ".svg", ".webp")


def _script_mirror_name(url):
    base = url.split("?")[0].rstrip("/").split("/")[-1]
    # 保留原始扩展名：图标镜像后如果变成 xxx.png.js，GitHub Pages 会按
    # text/javascript 返回，QX 拿到错误的 MIME 就显示不出来。
    if not base.lower().endswith(_KNOWN_ASSET_EXT):
        base += ".js"
    return hashlib.md5(url.encode("utf-8")).hexdigest()[:8] + "-" + base


def mirror_inline_scripts(content, base_url, rw_id):
    """把重写文件里引用的外部脚本镜像到自托管目录，返回 (新内容, 镜像数量)。"""
    SCRIPT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    out = content
    seen = {}
    failed = 0
    for m in SCRIPT_REF_RE.finditer(content):
        url = m.group(2)
        if "github" not in url:
            continue
        # 自己托管的地址里也含 "github"（*.github.io），别把自己再镜像一遍
        if url.startswith(base_url):
            continue
        if url in seen:
            out = out.replace(url, seen[url])
            continue
        name = _script_mirror_name(url)
        cache = SCRIPT_CACHE_DIR / name
        text = ""
        if cache.exists() and time.time() - os.path.getmtime(cache) < 7 * 86400:
            text = read_text(cache)
        else:
            got = fetch_raw(url, timeout=10)
            if got and not is_html_payload(got):
                text = got
                write_text(cache, text)
            elif cache.exists():
                text = read_text(cache)
        if not text:
            # 镜像不了就保留原地址：宁可脚本偶尔拉不到，也不要把规则改成坏的。
            failed += 1
            continue
        dest_dir = QX_DIST / "rewrites" / "scripts"
        dest_dir.mkdir(parents=True, exist_ok=True)
        write_text(dest_dir / name, text)
        seen[url] = f"{base_url}/qx/rewrites/scripts/{name}"
        out = out.replace(url, seen[url])
    if failed:
        print(f"   ⚠️  [Rewrites] {rw_id}: {failed} 个脚本镜像失败，保留原地址")
    return out, len(seen)


# 自托管资源映射：{原始 URL: 自托管 URL}。
# 由 build_qx_assets() 填充（按 config/qx.yaml 的 icons + assets 清单），
# 本地和 CI 走同一份清单 —— 否则会出现「本地生成了、线上 404」。
QX_ASSET_URLS = {}


def build_qx_assets(config):
    """把 config/qx.yaml 声明的图标与外部资源镜像到 dist/qx/scripts/。

    单独一步、且**不依赖 user_qx_input.txt**，是刻意的：
    CI 上没有那个文件（gitignore）。如果靠扫描个人配置来发现要镜像什么，
    CI 会全部漏掉，生成出来的自托管链接在 GitHub Pages 上全是 404
    —— 那比直接用上游链接还糟。列在 config 里，本地和 CI 产物必然一致。
    """
    base_url = config["meta"]["base_url"]
    if CFG_QX.get("local_icons"):
        CFG_QX.setdefault("icons", {}).update(CFG_QX["local_icons"])
        QX_ICONS.update(CFG_QX["local_icons"])
    urls = [v for v in (CFG_QX.get("icons") or {}).values() if v]
    urls += [v for v in (CFG_QX.get("assets") or {}).values() if v]

    SCRIPT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    dest_dir = QX_DIST / "scripts"
    dest_dir.mkdir(parents=True, exist_ok=True)
    ok = failed = 0
    for url in urls:
        if url in QX_ASSET_URLS:
            continue
        if url.startswith("local:"):
            local_p = BASE_DIR / url[len("local:"):]
            if not local_p.exists():
                failed += 1
                print(f"   \u26a0\ufe0f  [Assets] 本地资源不存在: {local_p}")
                continue
            raw_bytes = local_p.read_bytes()
            name = hashlib.md5(raw_bytes).hexdigest()[:8] + "-" + local_p.name
            (dest_dir / name).write_bytes(raw_bytes)
            QX_ASSET_URLS[url] = f"{base_url}/qx/scripts/{name}"
            ok += 1
            continue
        name = _script_mirror_name(url)
        is_bin = url.split("?")[0].lower().endswith((".png", ".jpg", ".jpeg", ".svg", ".webp"))
        cache = SCRIPT_CACHE_DIR / name
        payload = b""
        if cache.exists() and time.time() - os.path.getmtime(cache) < 30 * 86400:
            payload = cache.read_bytes()
        else:
            if is_bin:
                got = fetch_bytes(url, timeout=12)
                if got and not got.lstrip()[:16].lower().startswith((b"<html", b"<!doc")):
                    payload = got
                    cache.write_bytes(payload)
            else:
                got = fetch_raw(url, timeout=12)
                if got and not is_html_payload(got):
                    payload = got.encode("utf-8")
                    cache.write_bytes(payload)
            if not payload and cache.exists():
                payload = cache.read_bytes()
        if not payload:
            failed += 1
            print(f"   \u26a0\ufe0f  [Assets] \u955c\u50cf\u5931\u8d25\uff08\u4e0a\u6e38\u53ef\u80fd\u5df2\u5220\uff09: {url}")
            continue
        (dest_dir / name).write_bytes(payload)
        QX_ASSET_URLS[url] = f"{base_url}/qx/scripts/{name}"
        ok += 1
    # 就地换成自托管地址：这样后面所有读 icons 的地方（公开模板、个人配置）
    # 拿到的都是我们自己的链接，不用在每个使用点再替换一次。
    # 注意 QX_ICONS 是模块 import 时的快照（562 行 dict(CFG_QX["icons"])），
    # 只改 CFG_QX 不会带上它 —— 之前 policy 段图标一直是上游地址就是因为漏了它。
    for _k, _v in (CFG_QX.get("icons") or {}).items():
        if _v in QX_ASSET_URLS:
            CFG_QX["icons"][_k] = QX_ASSET_URLS[_v]
            QX_ICONS[_k] = QX_ASSET_URLS[_v]
    print(f"   \U0001f517 [Assets] {ok} \u4e2a\u8d44\u6e90\u5df2\u81ea\u6258\u7ba1\u5230 dist/qx/scripts/\uff08\u5931\u8d25 {failed}\uff09")
    if failed:
        print("      \u2191 \u5931\u8d25\u7684\u4f1a\u4fdd\u7559\u539f\u5730\u5740\uff0c\u4e0d\u4f1a\u5199\u6210\u574f\u94fe\u63a5\uff1b\u8bf7\u6362\u4e00\u4e2a\u4ecd\u5728\u7ef4\u62a4\u7684\u4e0a\u6e38\u5730\u5740")
    return QX_ASSET_URLS


def self_host_urls_in_block(block, base_url, tag):
    """把配置段里的外部资源地址替换成自托管地址，返回 (新内容, 替换数)。

    只做替换、不自己下载 —— 下载统一由 build_qx_assets() 按 config/qx.yaml 的
    清单做，这样本地和 CI 的产物才一致。
    """
    if not block or not QX_ASSET_URLS:
        return block, 0
    out = block
    n = 0
    for src, dst in QX_ASSET_URLS.items():
        if src in out:
            out = out.replace(src, dst)
            n += 1
    if n:
        print(f"   \U0001f517 [QX] {tag}: {n} \u4e2a\u5916\u90e8\u4f9d\u8d56\u6539\u4e3a\u81ea\u6258\u7ba1")
    return out, n



def apply_projectclash_script_patch(content, rw_id):
    """ProjectClash 的模块脚本默认 10s 超时；波点脚本曾被同步超时隔离。

    隔离按脚本 body 的 SHA256 记账，单纯「更新模块」但脚本字节不变是解不开的。
    这里往波点脚本尾部加一行注释改变 body 哈希，让客户端把旧隔离条目当作不同脚本
    重新放行（幂等：已加过不会重复加）。

    注意：绝不能往 QX 重写文件（bdyybata1.js / all.conf）里写 `, timeout=30` ——
    QX 与 Clash 的 QX 兼容层都不识别脚本行尾参数，会把末尾逗号拼进脚本 URL
    导致 404（实测）。超时只由原生 [Script] 模块的 timeout= 参数表达。
    """
    if rw_id != "bodian_music":
        return content
    marker = "rules-hub: 2026-11-18 re-arm body after ProjectClash script quarantine"
    marker_line = f"// {marker} (10s default timeout -> 30s)\n"
    if marker not in content:
        content = content.rstrip("\n") + "\n" + marker_line
    return content


def _bodian_upstream_hosts():
    """从上游波点脚本自带的 [mitm] 段提取解密目标（只取 Clash 能接受的写法）。

    上游文件头部把 QX 模块头与 JS 代码打包在同一个文件里，第 18 行的
    `hostname = ...` 就是作者声明的解密范围，含多个 IP 直连目标。
    Rules 是公开仓，红线禁止写真实 IPv4 字面量，因此这里在构建期读取，
    不把 IP 固化进源码。

    过滤规则：
      - 只取 IPv4（可带端口，如 `1.2.3.4:443`）。Clash 的 hostname 支持
        `IP` 与 `IP:port` 两种写法（ModuleHostList 解析端口），上游列端口
        说明 App 存在按端口直连的行为，丢掉端口会漏解密；
      - 通配符多于一个的（如 `39.156.12*.*`、`*.kuwo.*`）丢弃：多段通配
        语义不确定，域名部分已由 base_hosts 精确覆盖。
    """
    src = REWRITES_CACHE_DIR / "bdyybata1.js"
    try:
        text = src.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    for line in text.splitlines():
        s = line.strip()
        if not s.lower().startswith("hostname"):
            continue
        _, _, raw = s.partition("=")
        picked = []
        for item in raw.split(","):
            h = item.strip()
            if not h or h.count("*") > 1:
                continue
            # 只保留 IPv4（可带端口）；域名一律由 base_hosts 精确控制。
            if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}(?::\d{1,5})?", h):
                continue
            if h not in picked:
                picked.append(h)
        return picked
    return []


# 播放地址接口的匹配式。故意不写死主机名：波点存在「IP 直连 + Host 头」访问
# API 的行为（上游 [mitm] 里列了多条 IP:port 就是这个原因），写死域名会漏。
# 该正则不含逗号，可以安全地放进 [Script] 的逗号分隔参数里。
BODIAN_PLAY_PATTERN = r"^https?:\/\/[^\/]+\/api\/play\/music\/v2\/audioUrl"


def build_projectclash_bodian_module(base_url, out_dir, filename="module.conf", lite=False):
    """生成 ProjectClash 原生语法的波点音乐模块（绕开 QX 兼容层）。

    官方模块语法见 https://clash.md/zh/guide/modules ：
      [Script] 名称 = type=http-response, pattern=<正则>, requires-body=true,
               timeout=30, script-path=<http(s) 绝对地址>
      [MITM]   hostname = %APPEND% <主机名>

    为什么需要它：QX 的 [rewrite_local] 行尾 `, timeout=N` 在 Clash 的
    ModuleQuantumultXParser 里同样会被拼进脚本 URL（实测 404），而 QX 的
    all.conf 不带该参数 —— 这正是「QX 能解锁、Clash 不能」的单点差异。
    原生段落用官方支持的 timeout= 与 requires-body=，没有歧义。

    ⚠️ 这是真机上唯一验证成功过的形态（2026-12-03，波点 VIP 解锁成功）。
    因此它就是 workers.dev 唯一入口 module.conf 的正式内容，不再降级为
    排障文件。历史反复：把 70 条脚本 / 622 条重写 / 516 个 hostname 堆成
    85KB 全量模块后，真机上波点与去广告同时失效（原生与 QX 格式各试一次，
    结果相同）。结论：**模块体积/条数是失效诱因，必须按小模块拆分**。
    任何新增能力都另起独立小模块，单条验证通过再上线，不往本文件里堆。
    """
    script_url = f"{base_url}/qx/rewrites/bdyybata1.js"
    # 这里**故意不含 audioUrl**：播放地址交给下面的小脚本单独处理。
    # 原因见 build_projectclash_bodian_play 的注释 —— 176KB 的混淆脚本跑一次
    # 要十几秒，让它参与播放链路就是「点播放半分钟才出声」的直接来源；
    # 而它换链又必然失败（拿不到请求体里的 rid），纯属白等。
    pattern = (
        r"^https?:\/\/(?:(?:bd-api|h5app|bodianyin|ab-bodian)\.kuwo\.cn\/"
        r"(?:api\/(?:ucenter\/users\/(?:pub|login)|play\/(?:music\/v2\/"
        r"(?:checkRight)|advert\/info)|service\/(?:music\/"
        r"(?:info|download\/(?:info|config))|home\/module|global\/config\/"
        r"(?:scene|vipEnter)|banner\/positions|advert\/config)|"
        r"search\/topic\/word\/list|pay\/(?:vip\/(?:invitation\/"
        r"(?:assist\/popup|swell)|lowPriceText)|sp\/actVip|audition\/url)|"
        r"advert\/free\/config|popup\/start\/info|abtest\/ui\/info|rec\/feed)"
        r"|abtest\/ui\/info)|us\.l\.qq\.com\/exapp|"
        r"xs\.gdt\.qq\.com\/style_factory\/template_list)"
    )
    # MITM 范围必须对齐上游脚本作者自己写的清单（rewrites/cached/bdyybata1.js
    # 第 18 行的 [mitm] 段），不能自己精简。上游还列了 `*.kuwo.*`、`*.l.qq.com`、
    # `bd-api.kuwo.com` 以及若干 `IP:端口` 目标 —— 说明波点 App 存在 IP 直连 +
    # Host 头访问 API 的行为，只列域名会漏掉这些连接，解密不到 → 脚本不执行 →
    # VIP 不解锁且广告照旧。
    #
    # 注意：Rules 是公开仓，红线禁止出现真实 IPv4 字面量，所以上游清单里的
    # IP 一律在构建期从上游文件读取（_bodian_upstream_hosts），不写进本源码。
    # MITM 范围只保留「pattern 真正会匹配到的 API 主机」。
    #
    # 历史版本照抄了上游 [mitm] 的 `*.kuwo.cn` / `*.kuwo.com` / `*.l.qq.com`
    # 和 bodianimgcdn / h5s，理由是「宁可多解密」。代价是：音频 CDN、图片 CDN
    # 的每条 TLS 连接都被本地解密，真机上表现为页面加载 4-5 秒、点播放半分钟
    # 才出声（2026-12-08 实测）。而 pattern 只匹配
    #   {bd-api,h5app,bodianyin,ab-bodian}.kuwo.cn  +  us.l.qq.com/exapp
    #   + xs.gdt.qq.com/style_factory/template_list
    # 其余主机即使解密也不会执行脚本，纯属开销，因此不再列入。
    # 上游清单里的 IP 直连目标仍然保留（App 存在 IP+Host 头访问 API 的行为）。
    base_hosts = [
        "bd-api.kuwo.cn", "h5app.kuwo.cn", "bodianyin.kuwo.cn",
        "ab-bodian.kuwo.cn", "us.l.qq.com", "xs.gdt.qq.com",
        # 腾讯音乐广告的音频源。波点免费档在播放前会拉这个域拿语音广告
        # （「酷我音乐为你提供播放」），不拦就会盖住真正的歌曲。
        "tmeadcomm.y.qq.com",
    ]
    hosts = list(base_hosts)
    for h in _bodian_upstream_hosts():
        # 只吸收上游清单里的 IP 直连目标；域名一律以 base_hosts 为准，
        # 否则 `*.kuwo.cn` 这类宽通配会被重新带回来，MITM 又扩到音频/图片 CDN。
        if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?", h):
            continue
        if h not in hosts:
            hosts.append(h)
    hosts = ", ".join(hosts)
    if lite:
        # 极速版：只留「决定会员标识 / 播放权限 / 下载」的接口。
        #
        # 为什么要单独出一个版本：176KB 混淆脚本单次执行 + 响应体缓冲要 1-2 秒，
        # 而全量 pattern 覆盖了开屏弹窗、首页模块、banner、推荐流、热搜词等
        # 七八个启动期请求。串起来就是真机上「进入 App 超级慢、VIP 图标要等
        # 十几秒」。极速版把这些纯展示接口放行（不跑脚本），启动只剩一次慢调用。
        #
        # 代价写清楚：开屏广告、信息流广告会回来。要同时去广告就用完整版。
        pattern = (
            r"^https?:\/\/(?:bd-api|h5app|bodianyin|ab-bodian)\.kuwo\.cn\/"
            r"(?:api\/ucenter\/users\/(?:pub|login)"
            r"|api\/play\/music\/v2\/checkRight"
            r"|api\/service\/music\/(?:info|download\/(?:info|config))"
            r"|api\/service\/global\/config\/vipEnter"
            r"|api\/pay\/(?:vip|sp|audition))"
        )
        title = "Rules Hub · 波点音乐（极速版）"
        desc = "只解锁会员与播放权限，启动最快；开屏与信息流广告不处理"
    else:
        title = "Rules Hub · 波点音乐（ProjectClash 原生）"
        desc = "官方 [Script] + [MITM] 语法；VIP 解锁 + 开屏广告拦截"

    text = (
        f"#!name={title}\n"
        f"#!desc={desc}\n"
        f"#!homepage={base_url}/\n"
        "\n"
        # 播放前插播的语音广告走 tmeadcomm.y.qq.com，返回空白 200 让播放器跳过。
        # 上游新版脚本（bdyy.js）用 `url reject-200` 做同一件事；这里用原生
        # [Map Local]，不依赖脚本版本，也不占脚本执行时间。
        "[Map Local]\n"
        "^https?:\\/\\/tmeadcomm.y.qq.com\\/ data-type=text data=\" \" status-code=200\n"
        # 开屏接口（/api/service/v2/openscreen/index、/api/popup/scene/fallback）
        # 实测服务端已经返回 data:{}，当前无开屏。这里**不再**加 Map Local 强行
        # 改写：真机上"删掉调试模块后无开屏"已验证，任何对正常链路的额外改写
        # 都可能把已经正确的状态弄坏（2026-12-08 已发生过一次）。
        "\n"
        # 开屏广告：接口层（scene.HotSplashOrPop）置 0 实测无效，说明开屏不是
        # 那个字段控制的。波点的开屏素材来自腾讯广告（广点通 gdt.qq.com 的
        # style_factory 模板 + us.l.qq.com/exapp 的投放配置），直接在 URL 层
        # reject 掉投放请求，开屏就没有素材可用。
        # 只拦广告投放域，不影响播放与接口。
        "[URL Rewrite]\n"
        "^https?:\\/\\/[^\\/]*gdt\\.qq\\.com\\/ - reject\n"
        "^https?:\\/\\/us\\.l\\.qq\\.com\\/exapp - reject\n"
        "\n"
        "[Script]\n"
        # timeout 必须留 30s：脚本正文第 30 行有作者注释
        # 「re-arm body after ProjectClash script quarantine (10s default
        # timeout -> 30s)」——175KB 混淆代码在真机上执行会超过 10s，
        # 收到 10s 会让请求按超时放行、脚本等于没跑（2026-12-08 实测：
        # 改成 10s 后 VIP 直接不解锁）。
        f"波点音乐 = type=http-response, pattern={pattern}, requires-body=true, "
        f"timeout=30, script-path={script_url}\n"
        "\n"
        "[MITM]\n"
        f"hostname = %APPEND% {hosts}\n"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / filename).write_text(text, encoding="utf-8")


def build_projectclash_bodian_play_module(base_url, out_dir, filename="module-bodian-play.conf"):
    """生成「波点播放」独立模块：只挂一条 5KB 小脚本，接管 audioUrl。

    为什么必须独立成一个模块，而不是塞进「波点音乐」模块的 [Script] 段：

      2026-12-08 真机实测 —— 把两条脚本放进同一个模块后，VIP 直接不解锁，
      而 App 启动反而变快了。这两个现象同时出现只有一个解释：大脚本根本没跑。
      也就是说该客户端（Clash for iOS）在模块的 [Script] 段里只保留/只运行了
      最后一条脚本，前面那条被覆盖。

      所以这里改成「一个模块一条脚本」，靠多个模块组合能力，不赌同段多条的
      注册顺序。pattern 也只圈 audioUrl —— 大脚本已经不含 audioUrl，
      两个模块同时装不会抢同一个响应。
    """
    script_url = f"{base_url}/qx/rewrites/bodian-play.v2.js"
    text = (
        "#!name=Rules Hub · 波点播放（换直链，去语音广告）\n"
        "#!desc=只接管 /api/play/music/v2/audioUrl：用 rid 换酷我签名直链，替换广告语音\n"
        f"#!homepage={base_url}/\n"
        "\n"
        "[Script]\n"
        # 10s：内部要串一次酷我 mobi 接口，5s 在网络差时不够，超时会原样放行。
        f"波点播放 = type=http-response, pattern={BODIAN_PLAY_PATTERN}, "
        f"requires-body=true, timeout=10, script-path={script_url}\n"
        "\n"
        "[MITM]\n"
        "hostname = %APPEND% bd-api.kuwo.cn, h5app.kuwo.cn, bodianyin.kuwo.cn, ab-bodian.kuwo.cn\n"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / filename).write_text(text, encoding="utf-8")


def build_projectclash_bodian_qx_module(base_url, out_dir, filename="module-bodian-qx.conf"):
    """生成 QX 兼容层版本的波点模块 —— 忠实复刻 QX 上已验证能播高音质的写法。

    为什么单独做这个模块：

      用户实测同一个账号在 QX 上「臻品母带 / 所选音质都能正常播放」，而在
      Clash 原生 [Script] 下高音质会失败。两者用的是同一份脚本，唯一差别是
      执行环境：QX 兼容层（ModuleScriptQuantumultX）会注入 $task / $prefs 等
      QX 专有全局，而原生 [Script] 只注入 $httpClient 那一套。脚本换高音质
      真实地址时很可能依赖其中一个，所以原生环境拿不到。

      与其猜字段，不如直接用兼容层跑同一份脚本 —— 这是离 QX 最近的路径。

    注意两个已知坑：
      1. [rewrite_local] 行尾**不能**带 `, timeout=N`：Clash 的
         ModuleQuantumultXParser 会把它拼进 script URL 导致 404。
      2. pattern 必须与 QX 原始声明一致，包含 audioUrl —— 高音质换链就靠它。
         原生模块里去掉 audioUrl 是为了避开该环境下的广告语音，兼容层里不去。
    """
    script_url = f"{base_url}/qx/rewrites/bdyybata1.js"
    pattern = (
        r"^https?:\/\/(?:(?:bd-api|h5app|bodianyin|ab-bodian)\.kuwo\.cn\/"
        r"(?:api\/(?:ucenter\/users\/(?:pub|login)|play\/(?:music\/v2\/"
        r"(?:audioUrl|checkRight)|advert\/info)|service\/(?:music\/"
        r"(?:info|download\/(?:info|config))|home\/module|global\/config\/"
        r"(?:scene|vipEnter)|banner\/positions|advert\/config)|"
        r"search\/topic\/word\/list|pay\/(?:vip\/(?:invitation\/"
        r"(?:assist\/popup|swell)|lowPriceText)|sp\/actVip|audition\/url)|"
        r"advert\/free\/config|popup\/start\/info|abtest\/ui\/info|rec\/feed)"
        r"|abtest\/ui\/info)|us\.l\.qq\.com\/exapp|"
        r"xs\.gdt\.qq\.com\/style_factory\/template_list)"
    )
    hosts = [
        "bd-api.kuwo.cn", "h5app.kuwo.cn", "bodianyin.kuwo.cn", "ab-bodian.kuwo.cn",
        "us.l.qq.com", "xs.gdt.qq.com", "tmeadcomm.y.qq.com",
    ]
    for h in _bodian_upstream_hosts():
        if re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?", h) and h not in hosts:
            hosts.append(h)
    text = (
        "#!name=Rules Hub · 波点音乐（QX 兼容层）\n"
        "#!desc=忠实复刻 QX 写法，用兼容层的 $task 换取高音质真实地址；与原生模块二选一\n"
        f"#!homepage={base_url}/\n"
        "\n"
        "[rewrite_local]\n"
        f"{pattern} url script-response-body {script_url}\n"
        r"^https?:\/\/tmeadcomm\.y\.qq\.com\/ url reject-200" "\n"
        "\n"
        "[mitm]\n"
        "hostname = " + ", ".join(hosts) + "\n"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / filename).write_text(text, encoding="utf-8")


def _extract_rewrite_rules_and_hosts(rw_list, rw_dist, base_url, include_selftest=False):
    """从指定 rewrite 配置清单提取去重规则行与合法 Clash MITM 主机名。"""
    rule_lines = []
    hosts = set()
    if include_selftest:
        rule_lines.extend(build_qx_selftest_rules(base_url))
        selftest_host = re.sub(r"^https?://", "", base_url).split("/")[0]
        if is_valid_clash_mitm_host(selftest_host):
            hosts.add(selftest_host)

    filter_prefixes = (
        "host,", "host-suffix,", "host-keyword,", "host-wildcard,",
        "ip-cidr,", "ip6-cidr,", "geoip,", "ip-asn,", "user-agent,",
        "domain,", "domain-suffix,", "domain-keyword,", "ip-cidr6,",
    )
    seen_filters = set()
    filter_lines = []

    for rw in rw_list:
        fn = rw["filename"]
        fpath = rw_dist / fn
        if not fpath.exists():
            continue
        raw_text = fpath.read_text(encoding="utf-8", errors="ignore")
        if fn.endswith(".js"):
            m_blk = re.search(r"/\*.*?\*/", raw_text, re.S)
            block = m_blk.group(0) if m_blk else ""
        else:
            block = raw_text

        for line in block.splitlines():
            s = line.strip()
            if not s or s.startswith(("#", ";", "//", "/*", "*", "*/", "[")):
                continue
            m_hn = re.match(r"^hostname\s*=\s*(.+)$", s, re.I)
            if m_hn:
                for raw_h in m_hn.group(1).split(","):
                    h = normalize_mitm_token(raw_h)
                    if is_valid_clash_mitm_host(h):
                        hosts.add(h)
                continue
            low = s.lower().replace(" ", "")
            if low.startswith(filter_prefixes):
                if low not in seen_filters:
                    seen_filters.add(low)
                    filter_lines.append(s)
            elif " url " in s or " url-and-header " in s or "\turl " in s:
                rule_lines.append(s)

        for h in derive_mitm_hostnames([fpath]):
            h = normalize_mitm_token(h)
            if is_valid_clash_mitm_host(h):
                hosts.add(h)
        if rw.get("id") == "bodian_music":
            for h in _bodian_upstream_hosts():
                if is_valid_clash_mitm_host(h):
                    hosts.add(h)

    return filter_lines, rule_lines, sorted(hosts)


def _json_script_map_local(target):
    """把「.json 后缀、内容其实是固定 $done({body:'...'})」的脚本转成 Map Local。

    WeiboAds.conf 有两条搜索净化规则引用 .json 文件，但文件内容不是 JSON 数据，
    而是 `$done({body:'<固定 JSON>'})`。Clash 的 checkScript 只看 UTF-8/空/首字符
    `<`，其实能执行；但这里直接抽成 [Map Local]，零脚本、零超时，也避开 .json
    被误判为「非 JS 文本」的歧义。

    只处理 body 是字符串字面量、且能 json.loads 的情况；动态 body 返回 None，
    由调用方按原有逻辑跳过，不猜。
    """
    name = target.rsplit("/", 1)[-1]
    path = QX_DIST / "rewrites" / "scripts" / name
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(
        r"\$done\(\{\s*body\s*:\s*('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")\s*\}\)",
        text, re.S,
    )
    if not m:
        return None
    try:
        body = ast.literal_eval(m.group(1))
        json.loads(body)
    except (ValueError, SyntaxError, TypeError):
        return None
    return body


def compile_projectclash_native_module(
    base_url,
    out_dir,
    filename,
    title,
    desc,
    filter_lines,
    rewrite_lines,
    mitm_hosts,
    include_rules=False,
):
    """将 QX 规则集与重写编译为 ProjectClash 原生语法模块（供全量存档与拆分小模块共用）。"""
    scripts, url_rewrites, map_locals, body_rewrites, rules = [], [], [], [], []
    skipped = []
    bodian_line = None

    if include_rules:
        seen_rules = set()
        for fl in filter_lines:
            conv = to_clash_rule(fl) if "to_clash_rule" in globals() else None
            if not conv:
                parts = [p.strip() for p in fl.split(",")]
                if len(parts) >= 3:
                    kind = {"HOST": "DOMAIN", "HOST-SUFFIX": "DOMAIN-SUFFIX", "HOST-KEYWORD": "DOMAIN-KEYWORD"}.get(parts[0].upper())
                    pol = parts[2].upper() if parts[2].lower() in ("reject", "direct") else None
                    if kind and pol:
                        conv = f"{kind},{parts[1]},{pol}"
            if conv and conv not in seen_rules:
                seen_rules.add(conv)
                rules.append(conv)

    for i, line in enumerate(rewrite_lines, 1):
        pattern, sep, rest = line.partition(" url ")
        if not sep:
            skipped.append((i, "缺 url 分隔符", line))
            continue
        rtype, _, target = rest.partition(" ")
        target = target.strip()

        if rtype == "reject":
            url_rewrites.append(f"{pattern} - reject")
        elif rtype == "reject-200":
            map_locals.append(f'{pattern} data-type=text data="" status-code=200')
        elif rtype == "reject-img":
            map_locals.append(f"{pattern} data-type=tiny-gif status-code=200")
        elif rtype == "reject-dict":
            map_locals.append(
                f'{pattern} data-type=text data="{{}}" status-code=200 '
                'header="Content-Type:application/json"'
            )
        elif rtype == "302":
            if re.search(r"\$\d+", target):
                skipped.append((i, "Clash 重定向目标不支持 $1 捕获组", line))
                continue
            url_rewrites.append(f"{pattern} {target} 302")
        elif rtype in ("response-body", "request-body"):
            sepword = f" {rtype} "
            parts = target.split(sepword)
            kind = "http-response" if rtype == "response-body" else "http-request"
            if len(parts) < 2 or " " in parts[-1]:
                skipped.append((i, "正文替换含空格，原生 [Body Rewrite] 无法表达", line))
                continue
            find = parts[0].replace(" ", r"\s")
            repl = sepword.join(parts[1:])
            body_rewrites.append(f"{kind} {pattern} {find} {repl}")
        elif rtype == "jsonjq-response-body":
            body_rewrites.append(f"http-response-jq {pattern} {target}")
        elif rtype in ("script-response-body", "script-request-header",
                       "script-response-header", "script-request-body"):
            if not target.startswith(("http://", "https://")):
                skipped.append((i, "脚本地址不是绝对 URL", line))
                continue
            if target.lower().endswith(".json"):
                fixed = _json_script_map_local(target)
                if fixed is None:
                    skipped.append((i, ".json 脚本不是固定 JSON，无法转 Map Local", line))
                    continue
                data = "'" + fixed.replace("\\", "\\\\").replace("'", "\\'") + "'"
                map_locals.append(f"{pattern} data-type=json data={data} status-code=200")
                continue
            # [Script] 的参数以逗号分隔；正则里的 {m,n} 量词含逗号时会破坏参数解析
            if "," in pattern:
                skipped.append((i, "正则含逗号（量词），原生 [Script] 无法表达", line))
                continue
            if rtype == "script-response-body":
                stype, needs_body = "http-response", True
            elif rtype == "script-response-header":
                stype, needs_body = "http-response", False
            elif rtype == "script-request-body":
                stype, needs_body = "http-request", True
            else:
                stype, needs_body = "http-request", False
            args = f"type={stype}, pattern={pattern}"
            if needs_body:
                args += ", requires-body=true"
            args += f", timeout=30, script-path={target}"
            if "bdyybata1.js" in target:
                bodian_line = f"波点音乐 = {args}"
            else:
                scripts.append(f"R{i:03d} = {args}")
        else:
            skipped.append((i, f"未知重写类型 {rtype}", line))

    if bodian_line:
        scripts.insert(0, bodian_line)

    clean_hosts = [h for h in mitm_hosts if is_valid_clash_mitm_host(h)]
    mitm_lines = [
        "hostname = %APPEND% " + ", ".join(clean_hosts[j:j + 20])
        for j in range(0, len(clean_hosts), 20)
    ]

    blocks = [
        f"#!name={title}",
        f"#!desc={desc}",
        f"#!homepage={base_url}/",
        "",
        "# 由 generator/build.py 自动生成自同源 QX 重写，请勿手改。",
        f"# 脚本 {len(scripts)} / URL 重写 {len(url_rewrites)} / 本地映射 {len(map_locals)} "
        f"/ 正文重写 {len(body_rewrites)} / 规则 {len(rules)}；跳过 {len(skipped)} 条。",
        "",
    ]
    for sec_title, rows in (
        ("[Rule]", rules),
        ("[Script]", scripts),
        ("[URL Rewrite]", url_rewrites),
        ("[Map Local]", map_locals),
        ("[Body Rewrite]", body_rewrites),
    ):
        if rows:
            blocks += [sec_title] + rows + [""]
    if mitm_lines:
        blocks += ["[MITM]"] + mitm_lines + [""]
    if skipped:
        blocks.append("# 未转译行（原生语法或兼容限制，已安全跳过）：")
        blocks += [f"#   [{i}] {reason}: {line[:110]}" for i, reason, line in skipped]

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / filename).write_text("\n".join(blocks) + "\n", encoding="utf-8")
    return {
        "scripts": len(scripts),
        "url_rewrites": len(url_rewrites),
        "map_locals": len(map_locals),
        "body_rewrites": len(body_rewrites),
        "rules": len(rules),
        "skipped": len(skipped),
        "hosts": len(clean_hosts),
    }


def build_projectclash_split_modules(config, base_url, out_dir, rw_dist):
    """生成按功能域拆分的 Clash 轻量原生模块，避开 iOS NetworkExtension 内存拒载阈值。

    研究结论（2026-12-07，基于 Clash.app 二进制与真机对照）：
      - 69KB/85KB 全量包失效主因是 StartUpAds.conf（497 条规则 / 25 脚本 / 400+ hostname）
        拖垮 iOS 扩展内存预算，导致 Clash 静默跳过整个模块的 scripts/rewrites。
      - `module.conf` 继续固定为已验证成功的波点音乐单条模块；
      - 其余 15 项高频刚需按「VIP 解锁 / 高频去广告 / 微博净化」拆成 3 个小模块，
        并剔除非法通配 hostname、.json 伪脚本与 $1 重定向。
    """
    enabled_by_id = {
        rw["id"]: rw for rw in config.get("rewrites", [])
        if rw.get("enabled", True) and not rw.get("mirror_only", False)
    }
    specs = [
        (
            "module-vip.conf",
            "Rules Hub · VIP 解锁增强（Spotify/网盘/FotMob+）",
            "包含 Spotify、百度网盘、西窗烛、Bloomberg、有谱么、FotMob+ 与自检页；与波点音乐 module.conf 互补",
            ["spotify_vip", "baidu_pan", "xichuangzhu", "bloomberg", "youpume", "fotmob_plus"],
            True,
        ),
        (
            "module-ads.conf",
            "Rules Hub · 高频日常去广告（油管/高德/小红书/闲鱼/喜马拉雅）",
            "覆盖 YouTube、高德地图、小红书、雪球、闲鱼、喜马拉雅与 MissAV；剥离 497 条冷门开屏防内存拒载",
            ["youtube_ads", "amap_block", "xiaohongshu_ads", "xueqiu_ads", "goofish_ads", "ximalaya_ads", "missav"],
            False,
        ),
        (
            "module-weibo.conf",
            "Rules Hub · 微博深度净化",
            "微博去开屏、去信息流与热搜净化；已自动剔除非 JS 伪脚本避免整模块拒载",
            ["weibo_ads"],
            False,
        ),
    ]
    results = {}
    for fname, title, desc, ids, has_selftest in specs:
        picked = [enabled_by_id[i] for i in ids if i in enabled_by_id]
        flines, rlines, hosts = _extract_rewrite_rules_and_hosts(
            picked, rw_dist, base_url, include_selftest=has_selftest
        )
        st = compile_projectclash_native_module(
            base_url, out_dir, fname, title, desc, flines, rlines, hosts, include_rules=True
        )
        results[fname] = st
    return results


def build_projectclash_full_module(base_url, out_dir, module_text):
    """把 QX all-in-one 重写全量转译为 ProjectClash 原生语法模块（仅本地存档）。"""
    sections = {}
    cur = None
    for line in module_text.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            cur = s[1:-1].lower()
            sections.setdefault(cur, [])
        elif cur is not None:
            sections[cur].append(line)

    def active(name):
        return [l for l in sections.get(name, [])
                if l.strip() and not l.lstrip().startswith("#")]

    hosts = ""
    for line in active("mitm"):
        head, eq, val = line.partition("=")
        if eq and head.strip().lower() == "hostname":
            hosts = re.sub(r"^%APPEND%\s*", "", val.strip())
            break
    host_items = [normalize_mitm_token(h.strip()) for h in hosts.split(",") if h.strip()]
    return compile_projectclash_native_module(
        base_url,
        out_dir,
        "module.conf",
        "Rules Hub · 全量重写（ProjectClash 原生存档）",
        "全量原生语法转译存档（含 StartUpAds）；真机请使用拆分后的轻量模块",
        active("filter_local"),
        active("rewrite_local"),
        host_items,
        include_rules=False,
    )


def build_rewrites(config):
    """Compile, mirror, and self-host Quantumult X rewrites."""
    rw_dist = QX_DIST / "rewrites"
    # 每次全量重建，避免已下线的源在 dist 里留下僵尸文件
    if rw_dist.exists():
        import shutil
        shutil.rmtree(rw_dist)
    rw_dist.mkdir(parents=True, exist_ok=True)
    REWRITES_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    base_url = config["meta"]["base_url"]
    
    rewrites = config.get("rewrites", [])
    all_hostnames = set()
    produced = set()
    
    filter_remote_snippets = [
        "# ===== Rules Hub Quantumult X 远程分流订阅集合 (直接粘贴至 [filter_remote] 下) =====",
        f"# 自动更新维护: {base_url}",
        ""
    ]
    rewrite_remote_snippets = [
        "# ===== Rules Hub Quantumult X 远程重写订阅集合 (直接粘贴至 [rewrite_remote] 下) =====",
        f"# 自动更新维护: {base_url}",
        ""
    ]
    
    for rw in rewrites:
        rw_id = rw["id"]
        name = rw["name"]
        fn = rw["filename"]
        local_rel = rw.get("local_file")
        url = rw.get("upstream_url", "")
        opt_parser = rw.get("opt_parser", False)
        enabled = rw.get("enabled", True)
        cache_file = REWRITES_CACHE_DIR / fn
        dest_file = rw_dist / fn

        content = ""
        if local_rel:
            # 本地维护的重写：不抓上游、不走缓存，改完重新构建即可
            local_path = BASE_DIR / local_rel
            if not local_path.exists():
                print(f"   ⚠️  [Rewrites] {rw_id}: 本地文件不存在 {local_rel}，跳过")
                continue
            content = read_text(local_path)
            # 本地文件是我们自己写的，不存在「上游返回 HTML 错误页」这个风险，
            # 所以只挡空文件和明显的 HTML，不要求 rewrite 指令标记。
            # 否则纯 JS 脚本会被误杀：像 amap.clean.js 这种被调用的脚本本体，
            # 本来就不含 hostname / url / script- 这些标记（标记在引用它的 .conf 里）。
            if not content or len(content.strip()) < 30 or is_html_payload(content):
                print(f"   ⚠️  [Rewrites] {rw_id}: 本地文件内容无效，跳过")
                continue
            need_fetch = False
        else:
            need_fetch = True

        if not local_rel and cache_file.exists():
            try:
                age = time.time() - os.path.getmtime(cache_file)
                cached = read_text(cache_file)
                # 只有内容合法时才允许命中缓存，避免把历史 HTML 脏数据一直带下去
                if age < 86400 and valid_rewrite_payload(cached):
                    need_fetch = False
                    content = cached
            except Exception:
                pass

        if need_fetch:
            raw_text = fetch_raw(url, timeout=8, ua=REWRITE_UA)
            if raw_text and valid_rewrite_payload(raw_text):
                content = raw_text
                write_text(cache_file, content)
            elif raw_text:
                print(f"   ⚠️  [Rewrites] {rw_id}: 上游返回无效内容（HTML/跳转页），尝试沿用本地缓存")
            if not content:
                cached = read_text(cache_file)
                content = cached if valid_rewrite_payload(cached) else ""

        if not content:
            print(f"   ⚠️  [Rewrites] {rw_id}: 无可用内容，跳过（不生成空文件）")
            continue

        content = apply_projectclash_script_patch(content, rw_id)

        # Clean / rewrite script references inside JS files to point to self-hosted URLs
        self_hosted_url = f"{base_url}/qx/rewrites/{fn}"
        if url:
            content = content.replace(url, self_hosted_url)
            if "raw.githubusercontent.com" in url:
                gh_raw_alt = url.replace("https://raw.githubusercontent.com/", "https://github.com/").replace("/refs/heads/", "/raw/")
                content = content.replace(gh_raw_alt, self_hosted_url)
            
        # 重写文件内部引用的脚本也要镜像到自托管，
        # 否则「文件从国内拿得到、它要用的脚本却要回 GitHub 拿」。
        content, n_scripts = mirror_inline_scripts(content, base_url, rw_id)
        if n_scripts:
            print(f"   📦 [Rewrites] {rw_id}: 镜像 {n_scripts} 个内联脚本")

        # 清洗镜像文件内部的 inline hostname 与高危 SSL Pinning 规则（如 otheve.beacon.qq.com / *.baidu.com / 银行域名）
        content = sanitize_rewrite_content(content)

        # Save to distribution
        with open(dest_file, "w", encoding="utf-8") as out:
            out.write(content)
        produced.add(fn)
        # 兼容尚未重新导入主配置、仍在请求旧文件名 missav.clean.js / missav.clean.v3.js / missav.clean.v4.js 的设备
        if rw_id == "missav":
            for legacy_fn in ("missav.clean.js", "missav.clean.v3.js", "missav.clean.v4.js"):
                if fn != legacy_fn:
                    with open(rw_dist / legacy_fn, "w", encoding="utf-8") as out_legacy:
                        out_legacy.write(content)
            
        # Extract hostnames for all-in-one conf（仅启用的重写才需要 MITM）
        if enabled:
            hn_matches = re.findall(r'^[ 	]*hostname[ 	]*=[ 	]*(.+)$', content, flags=re.MULTILINE)
            for hn_str in hn_matches:
                for h in hn_str.split(","):
                    h = normalize_mitm_token(h)
                    if h:
                        all_hostnames.add(h)
                    
        opt_str = str(opt_parser).lower()
        enb_str = str(enabled).lower()
        # mirror_only：文件照常镜像到 dist（别的重写会通过 URL 引用它），
        # 但不写进订阅清单 —— 否则 QX 会把它当独立订阅加载，
        # 配了 opt-parser 的纯 JS 会变成跑在所有流量上的全局脚本。
        if not rw.get("mirror_only", False):
            rewrite_remote_snippets.append(f"{self_hosted_url}, tag={name}, update-interval=86400, opt-parser={opt_str}, enabled={enb_str}")
        
    # Write rewrite_remote.snippet
    with open(QX_DIST / "rewrite_remote.snippet", "w", encoding="utf-8") as f:
        f.write("\n".join(rewrite_remote_snippets) + "\n")
        
    # Build filter_remote snippet
    for r in config.get("rule_sources", []):
        rule_id = r["id"]
        target = r.get("target")
        desc = r.get("desc", rule_id)
        if "file" in r:
            # 用映射后的策略名：QX 内置是 direct / proxy，写成 DIRECT 会引用不到
            force_target = map_target_to_qx(target)
            filter_remote_snippets.append(f"{base_url}/qx/{rule_id}.list, tag={get_qx_tag(rule_id)}, force-policy={force_target}, update-interval=86400, opt-parser=false, enabled=true")
    # 与 profile.conf 保持一致：geoip 兜底放在最后
    filter_remote_snippets.append(qx_geoip_remote_line(base_url))

    with open(QX_DIST / "filter_remote.snippet", "w", encoding="utf-8") as f:
        f.write("\n".join(filter_remote_snippets) + "\n")

    # ===== 推导 [mitm] hostname =====
    # 上游重写文件基本都是裸规则，没有 hostname 行；不反推的话 MITM 列表是空的，
    # 所有 HTTPS 重写都会静默失效（导入不报错，只是没效果）。
    enabled_paths = [
        rw_dist / rw["filename"] for rw in rewrites
        if rw.get("enabled", True) and not rw.get("mirror_only", False) \
                and (rw_dist / rw["filename"]).exists()
    ]
    derived = derive_mitm_hostnames(enabled_paths)
    declared = {h.strip() for h in all_hostnames
                if MITM_HOST_RE.fullmatch(h.strip()) and mitm_allowed(h)}
    # 自检页所在域名必须被 MITM，否则自检永远看不到横幅
    selftest_host = re.sub(r"^https?://", "", base_url).split("/")[0]
    if MITM_HOST_RE.fullmatch(selftest_host):
        declared.add(selftest_host)
    mitm_hosts = sorted(set(derived) | declared)
    QX_MITM_STATE["hosts"] = mitm_hosts
    print(f"   🔐 [MITM] 从 {len(enabled_paths)} 个重写文件推导出 {len(mitm_hosts)} 条 hostname")
    if not mitm_hosts:
        print("   ⚠️  [MITM] hostname 为空，HTTPS 重写将全部失效")

    # Build All-in-One rewrite conf (combining all active .conf & .js rewrites, filters, selftest, task & MITM)
    # 兼容 Quantumult X 与 ProjectClash/Clash-Client 的 ModuleQuantumultXParser：
    #   - #!name / #!desc / #!icon 元数据头供 Clash 模块列表展示
    #   - [filter_local] 收纳重写内置的 host / host-suffix 规则（避免混在 [rewrite_local] 被判 unreadableLine）
    #   - [rewrite_local] 收纳自检规则 + 全部 9 个 .conf 与 7 个 .js（从头部注释块提取）的 url 重写与脚本
    #   - [task_local] 收纳流媒体解锁面板/交互脚本
    #   - [mitm] 收纳自动推导的全部解密主机名
    filter_prefixes = (
        "host,", "host-suffix,", "host-keyword,", "host-wildcard,",
        "ip-cidr,", "ip6-cidr,", "geoip,", "ip-asn,", "user-agent,",
        "domain,", "domain-suffix,", "domain-keyword,", "ip-cidr6,",
    )
    aio_filters = []
    seen_filters = set()
    aio_rewrites = []
    for st_line in build_qx_selftest_rules(base_url):
        aio_rewrites.append(st_line)

    # Clash (ProjectClash/Clash-Client) 的 ModuleStore.scriptDownloadsPerScan = 32 限制单次扫描最多下载 32 个脚本：
    # 1) 将专属核心重写（高德净化、波点音乐、MissAV、油管、微博、小红书、Spotify 等）排在最前面，
    #    确保在任何扫描周期都拥有最高下载优先级；
    # 2) 将 StartUpAds.conf 中实为 $done({body:'{}'}) 的 24982b14-dict.js 还原为原生 url reject-dict（零脚本开销）；
    # 3) 过滤 StartUpAds.conf 中属于 deny_suffix 不解密域名（12306 / 农行）或无固定域名的低频脚本，
    #    使整份模块脚本总数严格控制在 <= 30 个（单次更新即可 100% 全部拉齐）。
    priority_first = {"amap_block": 0, "bodian_music": 1, "missav": 2}
    ordered_rewrites = sorted(
        rewrites,
        key=lambda r: (
            2 if r.get("id") == "startup_ads" else (0 if r.get("id") in priority_first else 1),
            priority_first.get(r.get("id"), 99),
        ),
    )
    startup_skip_scripts = (
        "2cafacd1-12306.js",      # 12306 在 deny_suffix 中，不启用 MITM
        "aa1b97a8-abchina.js",    # 农行在 deny_suffix 中，不启用 MITM
        "921a9f67-555Ad.js",      # 泛域名正则，无固定 MITM 域名
        "f8819501-amdc.js",       # 纯 HTTP 泛域名正则
        "114f6be7-ahfs.js",
        "43ded1c2-baidumap.js",   # 仅用高德地图，无需 80KB 百度地图脚本
        "7b3e1f97-baishitv.js",
        "335806cb-caixinads.js",
        "6cd2386c-fly.js",
        "b1a7e736-pupumarket.js",
        "2112519e-qidian.js",
        "37243d04-stay.js",
    )

    for rw in ordered_rewrites:
        if not rw.get("enabled", True) or rw.get("mirror_only", False):
            continue
        fn = rw["filename"]
        fpath = rw_dist / fn
        if not fpath.exists():
            continue
        raw_text = fpath.read_text(encoding="utf-8", errors="ignore")
        if fn.endswith(".js"):
            m_blk = re.search(r"/\*.*?\*/", raw_text, re.S)
            block = m_blk.group(0) if m_blk else ""
        else:
            block = raw_text

        rw_lines = []
        for line in block.splitlines():
            s = line.strip()
            if not s or s.startswith(("#", ";", "//", "/*", "*", "*/", "[")):
                continue
            if re.match(r"^hostname\s*=", s, re.I):
                continue
            low = s.lower().replace(" ", "")
            if low.startswith(filter_prefixes):
                if low not in seen_filters:
                    seen_filters.add(low)
                    aio_filters.append(s)
            elif " url " in s or " url-and-header " in s or "\turl " in s:
                if re.match(r"^\^https\?:\\/\\/20\d\d\.\d\d\.\d\d\/", s):
                    continue  # 跳过上游 StartUpAds.conf 伪装成规则的版本号水印行
                if "24982b14-dict.js" in s:
                    s = re.sub(r"\burl\s+script-response-body\s+\S+24982b14-dict\.js", "url reject-dict", s)
                if rw.get("id") == "startup_ads" and any(sk in s for sk in startup_skip_scripts):
                    continue
                rw_lines.append(s)

        if rw_lines:
            aio_rewrites.append(f"# --- {rw['name']} ---")
            aio_rewrites.extend(rw_lines)
            aio_rewrites.append("")

    global_icon = QX_ICONS.get("全球加速", f"{base_url}/qx/scripts/3ed21f4c-Global.png")
    stream_check_src = (CFG_QX.get("assets") or {}).get("streaming_check", "")
    stream_check_url = QX_ASSET_URLS.get(stream_check_src, stream_check_src)

    aio = [
        "#!name=Rules Hub 全量重写与净化",
        "#!desc=手机 Quantumult X 同源 16 项重写、去开屏、油管/微博/喜马拉雅/高德/小红书/雪球/闲鱼净化、Spotify/波点/百度网盘/西窗烛/Bloomberg/MissAV/有谱么/FotMob+ 解锁与流媒体检测",
        f"#!author={config['meta'].get('author', 'dare2live')}",
        f"#!homepage={base_url}/",
        f"#!icon={global_icon}",
        "# ===== Rules Hub All-In-One Unified Rewrites & Module (QX / Clash) =====",
        f"# Auto-synced daily at 04:00: {base_url}",
        "",
        "[filter_local]",
        *aio_filters,
        "",
        "[rewrite_local]",
        *aio_rewrites,
    ]
    if stream_check_url:
        aio.extend([
            "[task_local]",
            f"event-interaction {stream_check_url}, tag=流媒体解锁查询, img-url=arrowtriangle.right.square.system, enabled=true",
            "",
        ])
    aio.extend([
        "[mitm]",
        f"hostname = {', '.join(mitm_hosts)}",
        "",
    ])

    aio_text = "\n".join(aio) + "\n"
    with open(rw_dist / "all.conf", "w", encoding="utf-8") as f:
        f.write(aio_text)
    CLASH_DIST.mkdir(parents=True, exist_ok=True)
    # ⚠️ 真机结论（2026-12-04，两次失败）：85KB 全量模块整体失效 —— 波点不解锁、
    # 去广告不生效。唯一验证成功的形态是 1148 字节、1 条 [Script]、10 个
    # hostname 的小模块。因此 module.conf 固定为这份小模块，不再写全量。
    # 其他能力（去广告 / 其他 VIP）另起独立小模块逐个验证，不往这里堆。
    # 分发只走 workers.dev 私有订阅（KV key `module` → module.conf），
    # CI 的 Prepare 阶段剔除 dist/clash/*.conf，Pages 上不留副本。
    build_projectclash_bodian_module(base_url, CLASH_DIST)
    # 极速版：同一套宿主 / 播放脚本，只把大脚本的 pattern 收窄到会员相关接口。
    # 用于对比「慢」到底是大脚本执行成本还是网络，两个模块装哪个都行，别同时装。
    build_projectclash_bodian_module(
        base_url, CLASH_DIST, filename="module-bodian-lite.conf", lite=True
    )
    # 播放换直链单独一个模块：一个模块只放一条脚本（见该函数注释里的实测结论）。
    build_projectclash_bodian_play_module(base_url, CLASH_DIST)
    # QX 兼容层版本：唯一保留 audioUrl 的模块，用于高音质（$task 环境）
    build_projectclash_bodian_qx_module(base_url, CLASH_DIST)
    split_stats = build_projectclash_split_modules(config, base_url, CLASH_DIST, rw_dist)
    for fname, st in split_stats.items():
        print(
            f"   🧩 [Clash 模块 {fname}] 脚本 {st['scripts']} / URL {st['url_rewrites']} "
            f"/ MapLocal {st['map_locals']} / 正文 {st['body_rewrites']} "
            f"/ 规则 {st['rules']} / MITM {st['hosts']}（跳过 {st['skipped']}）"
        )
    # 全量转译保留为本地存档 dist/clash/archive/，不参与任何分发。
    archive = CLASH_DIST / "archive"
    stats = build_projectclash_full_module(base_url, archive, aio_text)
    print(
        f"   🧩 [Clash 原生全量模块] 脚本 {stats['scripts']} / URL 重写 {stats['url_rewrites']} "
        f"/ 本地映射 {stats['map_locals']} / 正文重写 {stats['body_rewrites']} "
        f"/ 未转译 {stats['skipped']}"
    )
    return produced


def build_qx_inline_direct_rules():
    """把「防误杀白名单」编译成 QX 的 filter_local 内联规则。

    为什么必须内联，而不是只靠 filter_remote 订阅：
      1. QX 的匹配顺序是 filter_local → filter_remote → final，
         内联规则的优先级最高，不受订阅是否刷新成功影响；
      2. BYD / DiLink 这类服务是「国内域名 + 部分境外 IP」，
         一旦订阅没拉到、或域名解析出境外 IP 导致 geoip,cn 不命中，
         就会被 final 兜底策略送进代理，App 直接报网络错误；
      3. 内联后即使 GitHub Pages 在国内抽风、订阅 24h 未更新，直连依然成立。

    为什么只内联 unbreak.txt、不再内联 direct.txt：
      filter_local 的优先级高于所有 filter_remote，而 direct.txt 里有一批
      大范围后缀（tencent.com / myqcloud.com / qcloud.com）。把它们内联进来，
      等于让「通用直连」压过「业务分组」：
        · copilot.tencent.com 先被 tencent.com 吃掉 → WorkBuddy（国内版）组形同虚设；
        · cos.ap-singapore.myqcloud.com 先被 myqcloud.com 吃掉 →
          海外版资源桶被强制直连，workbuddy.list 里那条规则永远不生效。
      direct.txt 现在作为远程资源 custom_direct 排在业务列表之后，
      仍然直连，只是不再抢业务规则的位置。
    """
    rules = []
    for rel in ("rules/unbreak.txt",):
        fpath = BASE_DIR / rel
        if not fpath.exists():
            continue
        for line in read_text(fpath).splitlines():
            s = line.strip()
            if not s or s.startswith("#") or s.startswith(";"):
                continue
            conv = to_qx_rule(s, "DIRECT")
            if not conv:
                continue
            head, _, tail = conv.partition(",")
            rules.append(f"{head.lower()},{tail}")
    # 去重但保持顺序（白名单靠前的优先）
    seen, out = set(), []
    for r in rules:
        if r not in seen:
            seen.add(r)
            out.append(r)
    return out


QX_GEOIP_FILE = "geoip_cn.list"


def write_qx_geoip_list():
    """国内与局域网 IP 兜底直连，写成一条独立的远程资源。

    为什么要单独成一条，且把局域网 ip-cidr 也收进来，而不是继续写在 [filter_local]：
      QX 的匹配顺序是 filter_local → filter_remote → final。任何写在 filter_local
      或前序 filter_remote 里的 ip-cidr / geoip 规则（QX 不支持 no-resolve），都会迫使
      QX 在匹配后面的远程域名规则之前，先对当前域名发起一次本地同步 DNS 解析：
        1) 任何解析到国内 IP 的域名都不可能再被业务组接管（业务规则被架空）；
        2) 每条新连接都要先本地解析一次才能判 ip-cidr / geoip，和 [dns] 里
           「境外域名不在本地解析」的设计互相打架，首包白白多一个 RTT 甚至超时。
      把所有 IP 类规则统一放到 filter_remote 的最后一条，才是真正的零 DNS 阻塞兜底：
      前面 13 个纯域名规则集先以 O(1) 零解析匹配，只有全部未命中的未知域名或纯 IP 连接
      才会走到这里做 DNS 解析与归属判别。
    """
    QX_DIST.mkdir(parents=True, exist_ok=True)
    content = [
        "# 局域网与国内 IP 兜底直连（Quantumult X）",
        "# Source: Rules Hub",
        "#",
        "# 必须排在 [filter_remote] 的最后一条：它的作用是「前面所有域名规则都没命中时」，",
        "# 而不是「优先判断」。放到前面会触发同步 DNS 解析并架空所有业务分组。",
        "",
        "ip-cidr, 10.0.0.0/8, direct",
        "ip-cidr, 127.0.0.0/8, direct",
        "ip-cidr, 172.16.0.0/12, direct",
        "ip-cidr, 192.168.0.0/16, direct",
        "ip-cidr, 100.64.0.0/10, direct",
        "ip-cidr, 224.0.0.0/24, direct",
        "geoip, cn, direct",
    ]
    (QX_DIST / QX_GEOIP_FILE).write_text("\n".join(content) + "\n", encoding="utf-8")


def qx_geoip_remote_line(base_url):
    return (
        f"{base_url}/qx/{QX_GEOIP_FILE}, tag=国内直连兜底, force-policy=direct, "
        f"update-interval=86400, opt-parser=false, enabled=true"
    )


def build_qx_dns_block(dns_block):
    """[dns] 段统一由 build_qx_dns_lines() 生成。

    原 user_qx_input.txt 里只有 1.1.1.1 / 8.8.8.8 / 8.8.4.4，一个国内解析器都没有，
    这是「国内 App 图片加载慢 / 加载不出」的直接原因之一（见 build_qx_dns_lines 注释）。
    用户手写的非标准行仍然保留，避免丢掉自定义配置。
    """
    out = build_qx_dns_lines()
    keep = []
    for line in (dns_block or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith(("server=", "doh-server=")) or s in ("no-ipv6", "no-system"):
            continue
        keep.append(s)
    if keep:
        out.append("# 以下为原配置中保留的自定义项")
        out.extend(keep)
    return "\n".join(out)


def generate_personal_qx_config(config, produced=None):
    """Rebuild a clean personal QX profile from user_qx_input.txt.

    保留原始 [general]/[dns]/[server_local]/[server_remote]/[task_local]/[http_backend]/[mitm]
    （节点、MITM 证书与口令零丢失），只重建策略组与分流/重写订阅，
    并按 QX 官方段落规范输出，杜绝「缺少模块 [rewrite_local]」类导入错误。
    """
    user_input_file = BASE_DIR / "user_qx_input.txt"
    if not user_input_file.exists():
        return

    base_url = config["meta"]["base_url"]
    raw_text = read_text(user_input_file).replace("\r\n", "\n")

    def get_section(name):
        m = re.search(r"^\[" + re.escape(name) + r"\]\s*\n(.*?)(?=^\[|\Z)",
                      raw_text, re.MULTILINE | re.DOTALL)
        return m.group(1).strip("\n") if m else ""

    general_block = get_section("general")
    dns_block = get_section("dns")
    server_local_block = get_section("server_local")
    server_remote_block = get_section("server_remote")
    task_local_block = get_section("task_local")
    http_backend_block = get_section("http_backend")
    mitm_block = get_section("mitm")

    # 原始输入里的 hostname 是 "-*.fcbox.com" 这种无效写法（QX 不支持 - 排除），
    # 等于没配 —— 用推导出来的清单整段替换掉。证书相关的 passphrase / p12 原样保留。
    _mitm_hosts = QX_MITM_STATE.get("hosts") or []
    if _mitm_hosts:
        _new_hn = f"hostname = {', '.join(_mitm_hosts)}"
        if re.search(r"^hostname\s*=.*$", mitm_block, flags=re.MULTILINE):
            mitm_block = re.sub(r"^hostname\s*=.*$", _new_hn, mitm_block,
                                count=1, flags=re.MULTILINE)
        else:
            mitm_block = mitm_block.rstrip("\n") + "\n\n" + _new_hn

    # 只保留真实存在的节点标签（含 [general]/[task_local] 外部依赖自托管），策略组据此生成，避免引用不存在的节点
    node_tags = []
    for line in server_local_block.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith(";"):
            continue
        m = re.search(r"(?:^|,)\s*tag\s*=\s*([^,]+)", s)
        if m:
            tag = m.group(1).strip()
            if tag and tag not in node_tags:
                node_tags.append(tag)

    # 节点改成订阅后，server_local 里没有 tag 了：把私有订阅的全部节点名（含 HY2）并入 node_tags，
    # 否则策略组会把所有节点成员过滤掉（Claude 组塌缩成 proxy/direct，默认落进 Proxy 组）。
    try:
        for _n in parse_nodes_for_clash():
            if _n.get("name") and _n["name"] not in node_tags:
                node_tags.append(_n["name"])
    except Exception:
        pass

    # 清理临时免费订阅（tag 含「临时」），避免几十个杂节点污染节点列表
    cleaned_remote = []
    dropped = 0
    for line in server_remote_block.splitlines():
        s = line.strip()
        if s and not s.startswith("#") and not s.startswith(";") and "临时" in s:
            cleaned_remote.append(f"; {line}  # 已由 Rules Hub 自动停用：临时免费订阅")
            dropped += 1
        else:
            cleaned_remote.append(line)
    server_remote_block = "\n".join(cleaned_remote)
    if dropped:
        print(f"   🧹 [QX] 已停用 {dropped} 条临时免费订阅，减少冗余节点")

    from datetime import datetime, timezone, timedelta
    tz_bj = timezone(timedelta(hours=8))
    gen_time = datetime.now(tz_bj).strftime("%Y-%m-%d %H:%M:%S")

    p = []
    p.append("# ===== Quantumult X 个人专属定制配置 (零丢失 / 可导入版) =====")
    p.append(f"# 生成时间: {gen_time} (北京时间)")
    p.append(f"# 规则与重写自托管: {base_url}")
    p.append(f"# 节点: {', '.join(node_tags) if node_tags else '(未检测到 server_local 节点)'}")
    p.append(f"# 说明: 已内嵌真实节点、MITM 证书与口令；分流与重写走自建订阅，日常无需改配置")
    p.append("# 本次关键修复: 业务规则（WorkBuddy / WorkBuddy AI）不再被内联直连规则压掉；")
    p.append("#               geoip 兜底移到 filter_remote 最后一条；WorkBuddy AI 固定新加坡（2026-11-07 用户定稿）")
    p.append("")

    p.append("[general]")
    p.append(general_block if general_block else "server_check_url=http://www.gstatic.com/generate_204")
    p.append("")

    p.append("[dns]")
    p.append(build_qx_dns_block(dns_block))
    p.append("")

    # 把 [server_remote] 里已启用的第三方订阅 tag（如 Kitty Network）注入策略组的 resource-tag-regex，
    # 让 BBC / 全球加速 / 国际媒体等策略组可直接选用订阅内的全部节点（例如英国节点）。
    remote_extra_tags = []
    for _line in server_remote_block.splitlines():
        _s = _line.strip()
        if not _s or _s.startswith(("#", ";")):
            continue
        if re.search(r"enabled\s*=\s*false", _s, re.I):
            continue
        _m = re.search(r"(?:^|,)\s*tag\s*=\s*([^,]+)", _s)
        if _m:
            _t = _m.group(1).strip()
            if _t and _t != "Rules-hub" and _t not in remote_extra_tags:
                remote_extra_tags.append(_t)

    p.append("[policy]")
    p.append("# 由 config.yaml 自动派生：只引用真实存在的节点，导入不会报引用错误")
    p.extend(build_qx_policy_block(config, node_tags, extra_resource_tags=remote_extra_tags))
    p.append("")

    p.append("[server_local]")
    p.append(server_local_block)
    p.append("")

    p.append("[server_remote]")
    p.append(server_remote_block)
    p.append("")

    p.append("[filter_local]")
    inline_rules = build_qx_inline_direct_rules()
    p.append("# 防误杀白名单（内联纯域名规则，优先级高于所有远程订阅，且零 DNS 解析开销）")
    p.append("# 局域网 IP 段已由 [general] excluded_routes 与末尾 geoip_cn.list 双重兜底，")
    p.append("# 不在此处写 ip-cidr，避免 QX 在匹配远程域名规则前对所有连接触发同步本地 DNS 解析。")
    p.append("# 关键：BYD / DiLink 等「国内域名 + 境外 IP」的服务必须在这里直连，")
    p.append("#       否则订阅拉取失败或域名解析出境外 IP 时，会被 final 送进代理。")
    p.extend(inline_rules)

    p.append("final, 兜底分流")
    p.append("")

    p.append("[filter_remote]")
    for r in config.get("rule_sources", []):
        rule_id = r["id"]
        target = r.get("target")
        force_target = map_target_to_qx(target)
        if "file" in r:
            p.append(f"{base_url}/qx/{rule_id}.list, tag={get_qx_tag(rule_id)}, force-policy={force_target}, update-interval=86400, opt-parser=false, enabled=true")
    # geoip 必须是最后一条：前面所有域名规则都没命中时才轮到它
    p.append(qx_geoip_remote_line(base_url))
    p.append("")

    p.append("[rewrite_local]")
    p.extend(build_qx_selftest_rules(base_url))
    p.append("")

    p.append("[rewrite_remote]")
    for rw in config.get("rewrites", []):
        fn = rw["filename"]
        if produced is not None and fn not in produced:
            continue
        if rw.get("mirror_only", False):
            continue  # 只镜像到 dist 供别的重写引用，本身不是订阅条目
        name = rw["name"]
        opt_str = str(rw.get("opt_parser", False)).lower()
        enb_str = str(rw.get("enabled", True)).lower()
        p.append(f"{base_url}/qx/rewrites/{fn}, tag={name}, update-interval=86400, opt-parser={opt_str}, enabled={enb_str}")
    p.append("")

    p.append("[task_local]")
    p.append(task_local_block)
    p.append("")

    p.append("[http_backend]")
    p.append(http_backend_block)
    p.append("")

    p.append("[mitm]")
    p.append(mitm_block)
    p.append("")

    # 最后对整份配置再过一遍外部依赖镜像。
    # 放在最末尾是刻意的：策略组图标（img-url）、任何新加进来的外链都在这里被兜住，
    # 不用在每处生成逻辑里各自记得调一次 —— 那正是之前漏掉重写内联脚本的原因。
    text, n_hosted = self_host_urls_in_block("\n".join(p) + "\n", base_url, "整份配置")
    if n_hosted:
        print(f"   🔗 [QX] 共 {n_hosted} 个外部依赖改为自托管")

    personal_conf_path = BASE_DIR / "QuantumultX_Personal.conf"
    with open(personal_conf_path, "w", encoding="utf-8") as out:
        out.write(text)
    print(f"🔒 [Rules Hub] 个人配置已生成: {personal_conf_path}（节点 {len(node_tags)} 个）")
    validate_qx_config(text, "QuantumultX_Personal.conf")


ROUTER_SYNC_SH_TEMPLATE = BASE_DIR / "templates" / "router" / "ss_rule_sync.sh"

ROUTER_INSTALL_SH_TEMPLATE = BASE_DIR / "templates" / "router" / "install.sh"


def md5_file(path):
    try:
        return hashlib.md5(Path(path).read_bytes()).hexdigest()
    except Exception:
        return "0" * 32


def build_router(config, rule_data):
    """Generate router rule files + a self-hosted fancyss subscription with weekly auto-update."""
    ROUTER_DIST.mkdir(parents=True, exist_ok=True)
    FANCYSS_DIST.mkdir(parents=True, exist_ok=True)
    base_url = config["meta"]["base_url"]

    # 1. Custom Whitelist (Always DIRECT on router: 合并 unbreak.txt 与 direct.txt，防止 unbreak 里的 cctv.lifehackers.cc 等被漏掉)
    direct_lines = rule_data.get("rules/unbreak.txt", []) + rule_data.get("rules/direct.txt", [])
    whitelist_domains = extract_domains_for_router(direct_lines)

    # 2. Custom Blacklist / GFWList (Always PROXY on router)
    #    注意：这里列的是「走代理」的业务组。
    #    WorkBuddy 是国内版（直连），只有 WorkBuddy AI（海外版）才该进黑名单。
    proxy_lines = []
    for r in config.get("rule_sources", []):
        if r.get("target") in ("Claude", "GoogleAI", "WorkBuddy AI", "OpenAI", "Media", "BBC", "Proxy"):
            rel_path = r.get("file")
            if rel_path and rel_path in rule_data:
                proxy_lines.extend(rule_data[rel_path])
    blacklist_domains = extract_domains_for_router(proxy_lines)

    write_text(ROUTER_DIST / "merlin_whitelist.txt",
               "# 华硕梅林软路由 SS 插件自定义白名单域名 (直接复制到插件白名单中)\n"
               + "\n".join(whitelist_domains) + "\n")
    write_text(ROUTER_DIST / "merlin_blacklist.txt",
               "# 华硕梅林软路由 SS 插件自定义黑名单域名 (强制走代理)\n"
               + "\n".join(blacklist_domains) + "\n")

    # 3. Fresh China CIDR list (replaces the 2015-era chnroute.txt on the router)
    chnroute = load_cached_data(DATA_DIR / "chnroute.txt", CHNROUTE_URL,
                                parse_cidr_list, 1000, "chnroute")
    write_text(FANCYSS_DIST / "chnroute.txt", "\n".join(chnroute) + "\n")

    # 4. Fresh dnsmasq gfwlist (fancyss format) = upstream gfwlist + our proxy domains - whitelist
    gfw = load_cached_data(DATA_DIR / "gfwlist.txt", GFWLIST_URL,
                           parse_gfwlist_domains, 1000, "gfwlist")
    merged = sorted((set(gfw) | set(blacklist_domains)) - set(whitelist_domains))
    gfw_lines = ["# Rules Hub - fancyss gfwlist (auto-generated, do not edit)"]
    for d in merged:
        gfw_lines.append(f"server=/.{d}/127.0.0.1#7913")
        gfw_lines.append(f"ipset=/.{d}/gfwlist")
    write_text(FANCYSS_DIST / "gfwlist.conf", "\n".join(gfw_lines) + "\n")

    # 5. Fresh China CDN domain list (used by fancyss for CDN-optimised DNS)
    cdn = load_cached_data(DATA_DIR / "cdn_domains.txt", CDN_URL,
                           parse_china_domains, 10000, "cdn")
    if len(cdn) > 160000:
        cdn = cdn[:160000]
    write_text(FANCYSS_DIST / "cdn.txt", "\n".join(cdn) + "\n")

    # 6. version1 (fancyss native update manifest: <date> # <md5> <name>)
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone(timedelta(hours=8)))
    today = now.strftime("%Y-%m-%d")
    version_lines = [
        f"{today} # {md5_file(FANCYSS_DIST / 'gfwlist.conf')} gfwlist",
        f"{today} # {md5_file(FANCYSS_DIST / 'chnroute.txt')} chnroute",
        "2016-02-26 # 7c8569e96bc6893a146d5e093a3b0434 adblock",
        f"{today} # {md5_file(FANCYSS_DIST / 'cdn.txt')} cdn",
    ]
    write_text(FANCYSS_DIST / "version1", "\n".join(version_lines) + "\n")

    # 7. Subscription scripts
    router_cfg = config.get("router", {}) or {}
    cron_line = router_cfg.get("cron", "10 4 * * 0")
    base_url_bak = (config["meta"].get("base_url_bak") or "").rstrip("/")
    base_bak_sub = f"{base_url_bak}/router/fancyss" if base_url_bak else ""
    cdn_apply = ("apply cdn.txt 10000 160000 4"
                 if router_cfg.get("update_cdn", True)
                 else "# cdn.txt 更新已关闭（config.yaml: router.update_cdn）")
    write_text(ROUTER_DIST / "ss_rule_sync.sh",
               read_text(ROUTER_SYNC_SH_TEMPLATE).replace("__BASE__", base_url)
                             .replace("__BASE_BAK_SUB__", base_bak_sub)
                             .replace("__CRON__", cron_line)
                             .replace("__CDN_APPLY__", cdn_apply))
    write_text(ROUTER_DIST / "install.sh",
               read_text(ROUTER_INSTALL_SH_TEMPLATE).replace("__BASE__", base_url).replace("__CRON__", cron_line))

    # 8. Human-readable manifest
    gen_time = now.strftime("%Y-%m-%d %H:%M:%S")
    manifest = [
        "Rules Hub - 软路由规则订阅",
        f"生成时间: {gen_time} (北京时间)",
        f"订阅根地址: {base_url}/router/fancyss",
        "",
        f"chnroute.txt      中国 IP 段 {len(chnroute)} 条（旧版 7456 行 / ipset 7464 条）",
        f"gfwlist.conf      代理域名 {len(merged)} 条（旧版 2015-08-01，11166 行）",
        f"cdn.txt           国内 CDN 域名 {len(cdn)} 条（旧版 2015-08-01，73483 行）",
        f"version1          fancyss 原生更新清单",
        f"merlin_blacklist.txt  强制代理域名 {len(blacklist_domains)} 条",
        f"merlin_whitelist.txt  强制直连域名 {len(whitelist_domains)} 条",
        "",
        "安装（路由器 SSH 执行）:",
        f"  wget -qO- {base_url}/router/install.sh | sh",
        "",
        "安装后行为:",
        "  - 立即同步一次（chnroute / gfwlist / cdn 三个文件）",
        "  - 每周日 04:10 自动同步（cru 定时任务，开机自动恢复）",
        "  - 自动备份原文件为 *.orig / *.bak，可随时回滚",
        "  - 条目数异常、下载到 HTML、md5 未变化时都不会覆盖",
        f"  - 主源失败自动回退备用源: {base_url_bak or '（未配置）'}",
        "",
        "回滚:",
        "  cp /koolshare/ss/rules/chnroute.txt.orig /koolshare/ss/rules/chnroute.txt",
        "  cp /koolshare/ss/rules/gfwlist.conf.orig /koolshare/ss/rules/gfwlist.conf",
        "  cp /koolshare/ss/rules/cdn.txt.orig /koolshare/ss/rules/cdn.txt",
        "  sh /koolshare/ss/ssconfig.sh restart",
    ]
    write_text(ROUTER_DIST / "README.txt", "\n".join(manifest) + "\n")
    print(f"   ✅ [Router] chnroute {len(chnroute)} / gfwlist {len(merged)} / cdn {len(cdn)} / 订阅脚本已生成")


SR_NAME_MAP = {
    "DIRECT": "DIRECT",
    "REJECT": "REJECT",
    "Proxy": "全球加速",
    "Media": "国际媒体",
}

SR_POLICY_ORDER = [
    "Proxy",
    "Media",
    "BBC",
    "Claude",
    "GoogleAI",
    "OpenAI",
    "WorkBuddy",
    "WorkBuddy AI",
]


def _sr_policy_name(name):
    return SR_NAME_MAP.get(name, name)


def _sr_node_regex(node_names):
    return "^(" + "|".join(re.escape(n) for n in node_names) + ")$"


def _build_shadowrocket_conf(config, rule_data, personal=False):
    """构建 Shadowrocket 原生 .conf 配置（脱敏模板与个人私有配置同源）。"""
    from datetime import datetime, timezone, timedelta

    base_url = config["meta"]["base_url"]
    tz_bj = timezone(timedelta(hours=8))
    gen_time = datetime.now(tz_bj).strftime("%Y-%m-%d %H:%M:%S")

    lines = []
    if personal:
        lines.append("# ===== Rules Hub — Shadowrocket 个人完整配置（含私有直连，请勿提交到仓库）=====")
        lines.append(f"# 生成时间: {gen_time} (北京时间)")
        lines.append(f"# 规则远程托管: {base_url}/shadowrocket/ （每日自动更新）")
        lines.append("# 请在首页订阅全协议节点 (nodes.txt)，并将全局路由设为「配置」。")
    else:
        lines.append("# ===== Rules Hub Managed Profile for Shadowrocket =====")
        lines.append(f"# Author: {config['meta']['author']}")
        lines.append("# 提示：此配置为安全脱敏模板，绝不包含任何私密节点 IP 或口令。")
        lines.append("# 请先导入节点订阅，并在首页将全局路由设为「配置」。")
    lines.append("")

    always_real_ip = (
        "*.msftncsi.com, *.msftconnecttest.com, *.srv.nintendo.net, *.stun.playstation.net, "
        "xbox.*.microsoft.com, *.xboxlive.com, *.battlenet.com.cn, *.battlenet.com, "
        "*.blzstatic.cn, *.battle.net, *.turn.twilio.com, *.stun.twilio.com, "
        "stun.syncthing.net, stun.*, "
        "*.apple.com, *.icloud.com, *.icloud-content.com, *.mzstatic.com, "
        "*.cdn-apple.com, *.aaplimg.com, *.appstore.com, *.apple-cloudkit.com, *.apple-dns.net"
    )
    if personal:
        always_real_ip += ", cctv.lifehackers.cc"

    lines.extend([
        "[General]",
        "bypass-system = true",
        "skip-proxy = 192.168.0.0/16, 10.0.0.0/8, 172.16.0.0/12, 100.64.0.0/10, localhost, *.local, captive.apple.com",
        "tun-excluded-routes = 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/4, 255.255.255.255/32",
        "dns-server = https://dns.alidns.com/dns-query, https://doh.pub/dns-query",
        "fallback-dns-server = 223.5.5.5, 119.29.29.29",
        "ipv6 = false",
        "prefer-ipv6 = false",
        "dns-direct-system = false",
        "dns-direct-fallback-proxy = true",
        "private-ip-answer = true",
        "icmp-auto-reply = true",
        "hijack-dns = :53",
        f"always-real-ip = {always_real_ip}",
        "udp-policy-not-supported-behaviour = REJECT",
        "always-reject-url-rewrite = false",
        "",
        "[Proxy Group]",
    ])

    fallback_groups = config.get("fallback_groups", [])
    fallback_names = set()
    node_to_fallback = {}
    for fg in fallback_groups:
        g_name = fg["name"]
        g_type = fg.get("type", "fallback")
        fg_nodes = fg.get("proxies", [])
        fallback_names.add(g_name)
        for n in fg_nodes:
            node_to_fallback.setdefault(n, g_name)
        interval = fg.get("interval", 180)
        params = [
            f"{g_name} = {g_type}",
            "url=http://cp.cloudflare.com/generate_204",
            f"interval={interval}",
            "timeout=5",
        ]
        if g_type == "url-test":
            params.append(f"tolerance={fg.get('tolerance', 50)}")
        params.append("select=0")
        if fg_nodes:
            params.append(f"policy-regex-filter={_sr_node_regex(fg_nodes)}")
        lines.append(", ".join(params))

    lines.append("")
    policies_by_name = {
        p["name"]: p for p in config.get("policies", []) if p.get("type") == "select"
    }
    for key in SR_POLICY_ORDER:
        p = policies_by_name.get(key)
        if not p:
            continue
        sr_name = _sr_policy_name(key)
        positional = []
        node_members = []
        for m in p.get("proxies", []):
            if m == key:
                continue
            if m in fallback_names or m in policies_by_name or m in ("DIRECT", "REJECT", "PROXY"):
                mm = _sr_policy_name(m)
                if mm != sr_name and mm not in positional:
                    positional.append(mm)
            else:
                if m not in node_members:
                    node_members.append(m)
        for builtin in ("全球加速", "PROXY", "DIRECT"):
            if builtin != sr_name and builtin not in positional:
                positional.append(builtin)

        default_select = p.get("shadowrocket_default") or p.get("default_select")
        ds_mapped = _sr_policy_name(default_select) if default_select else None
        policy_select_param = None
        if ds_mapped and ds_mapped != sr_name and ds_mapped in positional:
            positional.remove(ds_mapped)
            positional.insert(0, ds_mapped)
        elif default_select and default_select in node_members:
            fb = node_to_fallback.get(default_select)
            if fb and fb in positional:
                positional.remove(fb)
                positional.insert(0, fb)
            policy_select_param = default_select

        parts = [f"{sr_name} = select"] + positional
        if node_members:
            parts.append(f"policy-regex-filter={_sr_node_regex(node_members)}")
        if policy_select_param:
            parts.append(f"policy-select-name={policy_select_param}")
        parts.append("select=0")
        lines.append(", ".join(parts))

    lines.extend(["", "[Rule]"])
    for cidr in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "100.64.0.0/10",
        "169.254.0.0/16",
    ):
        lines.append(f"IP-CIDR,{cidr},DIRECT,no-resolve")
    lines.append("IP-CIDR6,fc00::/7,DIRECT,no-resolve")
    lines.append("IP-CIDR6,fe80::/10,DIRECT,no-resolve")

    if personal:
        emitted_local = set()

        def _emit_local(rule_str):
            if rule_str not in emitted_local:
                emitted_local.add(rule_str)
                lines.append(rule_str)

        nodes = parse_nodes_for_clash()
        for _n in nodes:
            _srv = str(_n.get("server", "")).strip()
            if not _srv:
                continue
            if _is_ip_address(_srv):
                _emit_local(f"IP-CIDR,{_srv}/32,DIRECT,no-resolve")
            else:
                _emit_local(f"DOMAIN,{_srv},DIRECT")

        priv_path = BASE_DIR / ".private" / "clash_providers.yaml"
        priv_clash = _load_yaml(priv_path) if priv_path.exists() else {}
        for d in priv_clash.get("direct_domains", []) or []:
            if d:
                _emit_local(f"DOMAIN,{d},DIRECT")
        _emit_local("DOMAIN,cctv.lifehackers.cc,DIRECT")
        for lr in CFG_SURGE_LOCAL.get("local_rules", []) or []:
            lr_s = str(lr).strip()
            if lr_s.startswith(("DOMAIN,", "DOMAIN-SUFFIX,")):
                _emit_local(lr_s)

        for raw in read_rule_file("rules/unbreak.txt"):
            norm = normalize_rule(raw)
            if not norm:
                continue
            parts = [pt.strip() for pt in norm.split(",")]
            rtype = parts[0].upper() if parts else ""
            if rtype in ("IP-CIDR", "IP-CIDR6") and len(parts) >= 2:
                _emit_local(f"{rtype},{parts[1]},DIRECT,no-resolve")
            elif rtype in ("DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD", "USER-AGENT") and len(parts) >= 2:
                _emit_local(f"{rtype},{parts[1]},DIRECT")

    lines.append("")
    for r in config["rule_sources"]:
        rule_id = r["id"]
        target = _sr_policy_name(r.get("target"))
        r_type = r.get("type")
        if r_type == "GEOIP":
            lines.append(f"GEOIP,{r.get('country', 'CN')},{target}")
        elif r_type == "FINAL":
            lines.append(f"FINAL,{target},dns-failed")
        elif "file" in r:
            lines.append(f"RULE-SET,{base_url}/shadowrocket/{rule_id}.list,{target}")

    lines.extend([
        "",
        "[URL Rewrite]",
        r"^https?://(www\.)?(g|google)\.cn https://www.google.com 302",
        "",
    ])
    return "\n".join(lines)


def build_shadowrocket(config, rule_data):
    ROCKET_DIST.mkdir(parents=True, exist_ok=True)
    # Shadowrocket directly supports Surge list format (without macOS PROCESS-NAME)
    list_count = 0
    for r in config["rule_sources"]:
        rule_id = r["id"]
        if "file" in r:
            lines = [
                ln for ln in rule_data.get(r["file"], [])
                if not ln.upper().startswith("PROCESS-NAME,")
            ]
            list_content = [f"# {r.get('desc', rule_id)} (Shadowrocket)", ""]
            list_content.extend(lines)
            write_text(ROCKET_DIST / f"{rule_id}.list", "\n".join(list_content) + "\n")
            list_count += 1

    conf_text = _build_shadowrocket_conf(config, rule_data, personal=False)
    write_text(ROCKET_DIST / "profile.conf", conf_text)
    print(f"   ✅ [Shadowrocket] {list_count} 个规则集 / profile.conf 模板已生成")


def generate_personal_shadowrocket_config(config, rule_data):
    """生成本机及 KV 分发用的 Shadowrocket 个人完整配置（gitignored）。"""
    conf_text = _build_shadowrocket_conf(config, rule_data, personal=True)
    for required_tok in ("[General]", "[Proxy Group]", "[Rule]", "FINAL,"):
        if required_tok not in conf_text:
            raise ValueError(f"Shadowrocket 个人配置缺少必要段落/规则: {required_tok}")
    if "update-interval=" in conf_text:
        raise ValueError("Shadowrocket 配置不应包含 update-interval= 参数")
    out = BASE_DIR / "Shadowrocket_Personal.conf"
    write_text(out, conf_text)
    print(f"   🔒 [Shadowrocket] 个人配置已生成: {out}")
    return out


# ===== Clash (mihomo) =====
# 目标客户端：ProjectClash/Clash-Client（iOS / iPadOS / macOS / tvOS），
# 内核是 mihomo（Clash.Meta），配置即标准 Clash YAML。
# 已验证其支持 rule-providers / proxy-providers / DOMAIN-REGEX / PROCESS-NAME 等。
CLASH_DIST = DIST_DIR / "clash"
CLASH_RULES_DIST = CLASH_DIST / "rules"


def surge_rule_to_clash(line):
    """把 Surge 语法的一条规则转成 Clash 语法（不含策略名）。

    只转「能放进 rule-provider payload」的类型：provider 里不带策略，
    策略由主配置的 RULE-SET 行决定。
    """
    s = (line or "").strip()
    if not s or s.startswith("#"):
        return None
    parts = [p.strip() for p in s.split(",")]
    kind = parts[0].upper()
    if len(parts) < 2:
        return None
    val = parts[1]

    if kind in ("DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD"):
        return f"{kind},{val}"
    if kind in ("IP-CIDR", "IP-CIDR6"):
        # no-resolve 在 Clash 里是规则尾部的选项，语义和 Surge 一致
        return f"{kind},{val},no-resolve"
    if kind == "IP-ASN":
        # mihomo 的 IP-ASN 不接受 no-resolve，带上会解析失败，这里去掉
        return f"IP-ASN,{val}"
    if kind == "PROCESS-NAME":
        return f"PROCESS-NAME,{val}"
    return None


def clash_yaml_scalar(text):
    """YAML 单引号标量：内部单引号要写成两个。"""
    return "'" + str(text).replace("'", "''") + "'"


def _clash_core_header_lines(extra_tun_excludes=None):
    """Return shared top-level, DNS, TUN, and Sniffer YAML lines for Clash (macOS 1.0.16+)."""
    lines = []
    lines.append("mixed-port: 7890")
    lines.append("allow-lan: false")
    lines.append("bind-address: 127.0.0.1")
    lines.append("mode: rule")
    lines.append("log-level: warning")
    lines.append("ipv6: false")
    lines.append("unified-delay: true")
    lines.append("tcp-concurrent: true")
    lines.append("find-process-mode: strict")
    # 手机热点 CGNAT 空闲回收激进，15s TCP 保活可避免切网或短暂停顿后长连接僵死
    lines.append("disable-keep-alive: false")
    lines.append("keep-alive-idle: 15")
    lines.append("keep-alive-interval: 15")
    # 无 GEOSITE 规则，使用轻量 geoip.metadb + memconservative 降低 8 GB 内存占用
    lines.append("geodata-mode: false")
    lines.append("geodata-loader: memconservative")
    lines.append("")
    lines.append("profile:")
    lines.append("  store-selected: true")
    lines.append("  store-fake-ip: true")
    lines.append("")

    # DNS：和 Surge / QX 保持同一套思路 —— 只用国内 DoH，境外域名交给节点远端解析。
    # 一旦在 nameserver 里放了境外明文 DNS，等于把每个查询都交给运营商和投毒者。
    lines.append("dns:")
    lines.append("  enable: true")
    lines.append("  ipv6: false")
    lines.append("  use-hosts: true")
    lines.append("  use-system-hosts: true")
    lines.append("  cache-algorithm: arc")
    lines.append("  cache-max-size: 2048")
    # 不写 listen：iOS 沙箱里绑 0.0.0.0:1053 会失败，
    # 而 TUN 的 dns-hijack 已经把 53 收进来了，本来也不需要独立监听端口。
    lines.append("  enhanced-mode: fake-ip")
    lines.append("  fake-ip-range: 198.18.0.1/16")
    lines.append("  fake-ip-filter:")
    for item in (
        "'*.lan'",
        "'*.local'",
        "'localhost'",
        "'localhost.ptlogin2.qq.com'",
        "'+.qq.com'",
        "'+.weixin.qq.com'",
        "'+.amap.com'",
        "'+.autonavi.com'",
        "'captive.apple.com'",
        "'+.push.apple.com'",
        "'+.apple.com'",
        "'+.icloud.com'",
        "'+.icloud-content.com'",
        "'+.mzstatic.com'",
        "'+.cdn-apple.com'",
        "'+.aaplimg.com'",
        "'+.appstore.com'",
        "'+.apple-cloudkit.com'",
        "'+.apple-dns.net'",
        "'cctv.lifehackers.cc'",
        "'+.msftconnecttest.com'",
        "'+.msftncsi.com'",
        "'time.*.com'",
        "'stun.*.*'",
        "'+.stun.*.*'",
        "'+.stun.*.*.*'",
        "'+.turn.*.*'",
        "'+.srv.nintendo.net'",
        "'+.stun.playstation.net'",
        "'xbox.*.microsoft.com'",
        "'+.10099.com.cn'",
        "'+.cmpassport.com'",
        "'+.jegotrip.com.cn'",
        "'+.icitymobile.mobi'",
        "'id6.me'",
        "'+.pingan.com.cn'",
    ):
        lines.append(f"    - {item}")
    lines.append("  default-nameserver:")
    lines.append("    - 223.5.5.5")
    lines.append("    - 119.29.29.29")
    # 全部走国内 DoH。境外域名不在这里解析：
    # 域名会原样交给节点，由节点侧解析，本地不产生任何境外查询。
    lines.append("  nameserver:")
    lines.append("    - https://dns.alidns.com/dns-query")
    lines.append("    - https://doh.pub/dns-query")
    lines.append("  nameserver-policy:")
    lines.append("    'cctv.lifehackers.cc': 'system'")
    lines.append("  proxy-server-nameserver:")
    lines.append("    - https://dns.alidns.com/dns-query")
    lines.append("    - https://doh.pub/dns-query")
    lines.append("  proxy-server-nameserver-policy:")
    lines.append("    'cctv.lifehackers.cc': 'system'")
    lines.append("")

    # Clash Apple 1.0.16+ 由客户端统一管理协议栈与 dns-hijack，只需保留 BBR 与私网路由排除
    lines.append("tun:")
    lines.append("  congestion-controller: bbr")
    lines.append("  route-exclude-address:")
    for cidr in (
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.168.0.0/16",
    ):
        lines.append(f"    - {cidr}")
    for cidr in (extra_tun_excludes or ()):
        lines.append(f"    - {cidr}")
    lines.append("")

    # 嗅探：不少规则与模块 MITM 靠域名匹配，但有些 App 流量进来时只有 IP 或复用已有 DNS 映射连接。
    # 必须保持 enable: true、force-dns-mapping: true、parse-pure-ip: true、override-destination: false，
    # 否则 Clash 1.0.14+ 模块引擎会判定嗅探存在缺口。
    lines.append("sniffer:")
    lines.append("  enable: true")
    lines.append("  force-dns-mapping: true")
    lines.append("  parse-pure-ip: true")
    lines.append("  override-destination: false")
    lines.append("  sniff:")
    lines.append("    HTTP:")
    lines.append("      ports: [80, 8080-8880]")
    lines.append("    TLS:")
    lines.append("      ports: [443, 8443]")
    lines.append("    QUIC:")
    lines.append("      ports: [443, 8443]")
    lines.append("  skip-domain:")
    lines.append("    - '+.lan'")
    lines.append("    - '+.local'")
    lines.append("    - 'cctv.lifehackers.cc'")
    lines.append("  skip-dst-address:")
    for cidr in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
    ):
        lines.append(f"    - {cidr}")
    lines.append("")
    return lines


def _render_clash_example_yaml(config, provider_ids):
    """Render and write dist/clash/config.example.yaml from config and built rule-providers."""
    base_url = config["meta"]["base_url"]
    policies = [p for p in config.get("policies", []) if p.get("type") == "select"]
    fb_groups = config.get("fallback_groups", [])

    L = []
    L.append("# ===== Rules Hub — Clash (mihomo) 配置模板 =====")
    L.append("# 适用客户端：ProjectClash/Clash-Client（iOS / iPadOS / macOS / tvOS）")
    L.append(f"# 规则源：{base_url}/clash/rules/  （每日自动更新，客户端按 interval 拉取）")
    L.append("#")
    L.append("# 这是公开模板，不含任何真实节点。两种用法：")
    L.append("#   1) 把自己的节点填进 proxies: 段，替换掉下面的占位项")
    L.append("#   2) 用 proxy-providers: 挂自己的订阅链接，节点自动更新")
    L.append("# 想省事就直接用本地生成的 Clash_Personal.yaml（已含节点，不进仓库）。")
    L.append("")
    L.extend(_clash_core_header_lines())

    # 占位节点：必须真实存在，否则 proxy-groups 引用会校验失败
    L.append("# 占位节点：换成自己的，或改用下面的 proxy-providers")
    L.append("proxies:")
    for name in (CFG_SURGE.get("proxy_slots") or
                 ["Lightsail Singapore HY2", "Lightsail Singapore Reality", "Lightsail Singapore TCP",
                  "Oracle San Jose HY2", "Oracle San Jose Reality", "Oracle San Jose TCP",
                  "Google Oregon HY2", "Google Oregon Reality", "Google Oregon TCP"]):
        L.append(f"  - name: {clash_yaml_scalar(name)}")
        L.append("    type: ss")
        L.append("    server: 127.0.0.1")
        L.append("    port: 8388")
        L.append("    cipher: chacha20-ietf-poly1305")
        L.append("    password: 'REPLACE_ME'")
        L.append("    udp: true")
    L.append("")

    L.append("# 有订阅链接的话，用这个替代上面的 proxies（节点会自动更新）")
    L.append("# proxy-providers:")
    L.append("#   my-sub:")
    L.append("#     type: http")
    L.append("#     url: 'https://example.com/sub?token=xxx'")
    L.append("#     interval: 86400")
    L.append("#     path: ./providers/my-sub.yaml")
    L.append("#     health-check:")
    L.append("#       enable: true")
    L.append("#       url: http://cp.cloudflare.com/generate_204")
    L.append("#       interval: 300")
    L.append("")

    # 策略组：与 Surge / QX 完全同构，只是语法不同
    L.append("proxy-groups:")
    for fg in fb_groups:
        L.append(f"  - name: {clash_yaml_scalar(fg['name'])}")
        L.append(f"    type: {fg['type']}")
        L.append("    url: http://cp.cloudflare.com/generate_204")
        L.append(f"    interval: {fg.get('interval', 300)}")
        L.append(f"    tolerance: {fg.get('tolerance', 50)}")
        # 自建单节点不需要「后台定时测速」：fallback/url-test 会周期性直连真实 IP，
        # 等于给墙发固定节拍的信标。lazy=true 只在切换到该组时才测一次，平时不探。
        L.append("    lazy: true")
        L.append("    proxies:")
        for m in fg.get("proxies", []):
            L.append(f"      - {clash_yaml_scalar(m)}")
    for p in policies:
        L.append(f"  - name: {clash_yaml_scalar(p['name'])}")
        L.append("    type: select")
        L.append("    proxies:")
        seen_m = []
        for m in p.get("proxies", []):
            if m not in seen_m:
                seen_m.append(m)
        clash_default = p.get("clash_default") or p.get("default_select")
        if clash_default and clash_default != p["name"] and clash_default in seen_m:
            seen_m.remove(clash_default)
            seen_m.insert(0, clash_default)
        for m in seen_m:
            L.append(f"      - {clash_yaml_scalar(m)}")
        # 兜底：节点全挂时至少还能上网。已有就不重复加。
        if "DIRECT" not in seen_m:
            L.append("      - DIRECT")
    L.append("")

    # rule-providers
    L.append("rule-providers:")
    for rule_id, _target, _n in provider_ids:
        L.append(f"  {rule_id}:")
        L.append("    type: http")
        L.append("    behavior: classical")
        L.append("    format: yaml")
        L.append(f"    url: {clash_yaml_scalar(f'{base_url}/clash/rules/{rule_id}.yaml')}")
        L.append("    interval: 86400")
        L.append(f"    path: ./rules/{rule_id}.yaml")
    L.append("")

    # rules：顺序与 Surge 完全一致，局域网与私有直连排在 PROCESS-NAME 之前
    L.append("rules:")
    L.append("  # ===== 1. 局域网与自己的服务器：直连，不绕道（防 PROCESS-NAME 劫持本地流量）=====")
    for cidr in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12",
                 "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16"):
        L.append(f"  - IP-CIDR,{cidr},DIRECT,no-resolve")
    L.append("  - IP-CIDR6,fc00::/7,DIRECT,no-resolve")
    L.append("  - IP-CIDR6,fe80::/10,DIRECT,no-resolve")
    L.append("  # 把「代理服务器自己的公网 IP」也放进直连，避免流量绕回自己形成环路。")
    L.append("  # 真实 IP 由个人配置生成时填入，公开示例里用 TEST-NET-3 占位。")
    L.append("  - IP-CIDR,203.0.113.10/32,DIRECT,no-resolve")
    L.append("  - DOMAIN,cctv.lifehackers.cc,DIRECT")
    # 对需要 MitM 重写的域名及 Gemini/GoogleAI 阻断 QUIC（UDP 443）：
    # 强制回落 TCP HTTP/2，使 keep-alive-idle 生效并避免代理链路上 UDP-over-TCP 静默断流；
    # 不再全局一刀切拦截 UDP 443，保留国内直连与其他海外站点的 HTTP/3 QUIC 性能。
    for quic_suffix in (
        "kuwo.cn", "kuwo.com", "l.qq.com", "gdt.qq.com", "ad.tencentmusic.com",
        "googlevideo.com", "youtubei.googleapis.com", "youtube.com",
        "gemini.google.com", "gemini.google", "googleapis.com",
    ):
        L.append(f"  - AND,((NETWORK,UDP),(DST-PORT,443),(DOMAIN-SUFFIX,{quic_suffix})),REJECT")
    for quic_proc in ("Gemini", "GeminiAppLauncher"):
        L.append(f"  - AND,((NETWORK,UDP),(DST-PORT,443),(PROCESS-NAME,{quic_proc})),REJECT")

    L.append("  # ===== 2. 进程级（macOS 专享，域名规则漏了也能兜住）=====")
    for r in config["rule_sources"]:
        plats = r.get("process_platforms")
        if plats and "clash" not in plats:
            continue
        for proc in r.get("process", []):
            L.append(f"  - PROCESS-NAME,{proc},{r['target']}")
    # sharewithyou.dpdns.org 不再硬编码 DIRECT：由 rules/proxy.txt 走代理（VsTV 走默认新加坡代理出口，见 config 规则组）

    L.append("  # ===== 3. 规则集（远程托管，每日自动更新）=====")
    for r in config["rule_sources"]:
        rule_id = r["id"]
        r_type = r.get("type")
        if r_type == "GEOIP":
            L.append(f"  - GEOIP,{r.get('country', 'CN')},{r['target']}")
        elif r_type == "FINAL":
            L.append(f"  - MATCH,{r['target']}")
        elif any(pid == rule_id for pid, _t, _n in provider_ids):
            L.append(f"  - RULE-SET,{rule_id},{r['target']}")
    L.append("")

    write_text(CLASH_DIST / "config.example.yaml", "\n".join(L) + "\n")


def build_clash(config, rule_data):
    """生成 Clash（mihomo）的远程规则集与配置模板。

    和 QX / Surge 共用同一批规则源，只是换个输出格式，保证三端分流一致。

    产物分两类：
      dist/clash/rules/*.yaml   公开的 rule-provider，客户端按 interval 自动更新
      dist/clash/config.example.yaml  模板（占位节点，供别人参考）

    真实节点不进仓库：个人配置由 generate_personal_clash_config() 在本地生成。
    """
    if CLASH_RULES_DIST.exists():
        import shutil
        shutil.rmtree(CLASH_RULES_DIST)
    CLASH_RULES_DIST.mkdir(parents=True, exist_ok=True)

    # 1. rule-provider 文件
    provider_ids = []
    for r in config.get("rule_sources", []):
        rule_id = r["id"]
        if "file" not in r:
            continue
        payload = []
        for line in rule_data.get(r["file"], []):
            conv = surge_rule_to_clash(line)
            if conv:
                payload.append(conv)
        if not payload:
            continue
        body = [
            f"# {r.get('desc', rule_id)}",
            "# 由 rules-hub 自动生成，勿手改。",
            "# 同源规则：Surge / Quantumult X / Clash 三端内容一致。",
            "payload:",
        ]
        body += [f"  - {clash_yaml_scalar(x)}" for x in payload]
        write_text(CLASH_RULES_DIST / f"{rule_id}.yaml", "\n".join(body) + "\n")
        provider_ids.append((rule_id, r.get("target"), len(payload)))

    # 2. 主配置模板
    _render_clash_example_yaml(config, provider_ids)
    total = sum(n for _i, _t, n in provider_ids)
    print(f"   -> [Clash] {len(provider_ids)} 个 rule-provider / {total} 条规则 / 模板已生成")
    return provider_ids


def parse_nodes_for_clash():
    """收集本机真实节点，供个人 Clash 配置使用。

    两个来源，能读到哪个用哪个：
      1. user_qx_input.txt 的 [server_local]（仓库内，gitignored）
      2. Surge 的 Proxy.dconf（仓库外，仅本机存在时读取，能多拿到 HY2 节点）

    返回 Clash proxies 列表（dict）。读不到就返回空列表，调用方降级。
    """
    nodes = []
    seen = set()

    def add(node):
        # 按「名字」去重，不是按 server:port。
        # 同一个节点在 Surge 和 QX 里可能写成不同端口（Google Oregon 就是
        # Proxy.dconf 写 443、user_qx_input 写 10086，两个端口都通），
        # 按地址去重会留下两个同名节点，mihomo 会直接判配置非法。
        name = node.get("name")
        if not name or name in seen:
            return
        seen.add(name)
        nodes.append(node)

    # 0. .private/nodes.yaml（首选 SSOT：含全协议 VLESS-Reality / HY2 / SS 与统一命名）
    priv_nodes_yaml = BASE_DIR / ".private" / "nodes.yaml"
    if priv_nodes_yaml.exists():
        try:
            for p in (_load_yaml(priv_nodes_yaml).get("proxies") or []):
                if isinstance(p, dict) and p.get("name") and p.get("type"):
                    add(dict(p))
            if nodes:
                return nodes
        except Exception:
            pass

    # 1. 兜底：Surge 的 Proxy.dconf（仅在 .private/nodes.yaml 不存在时读取）
    surge_proxy = Path.home() / "Library" / "Application Support" / "Surge" / "Profiles" / "Proxy.dconf"
    if surge_proxy.exists():
        for line in read_text(surge_proxy).splitlines():
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("[") or "=" not in s:
                continue
            name, _, rhs = s.partition("=")
            parts = [p.strip() for p in rhs.split(",")]
            if len(parts) < 3:
                continue
            kind = parts[0].lower()
            opts = {}
            for item in parts[3:]:
                if "=" in item:
                    k, _, v = item.partition("=")
                    opts[k.strip().lower()] = v.strip()
            if kind == "ss":
                add({
                    "name": name.strip(), "type": "ss",
                    "server": parts[1], "port": int(parts[2]),
                    "cipher": opts.get("encrypt-method", "chacha20-ietf-poly1305"),
                    "password": opts.get("password", ""), "udp": True,
                })
            elif kind == "hysteria2":
                node = {
                    "name": name.strip(), "type": "hysteria2",
                    "server": parts[1], "port": int(parts[2]),
                    "password": opts.get("password", ""),
                }
                if opts.get("sni"):
                    node["sni"] = opts["sni"]
                if opts.get("skip-cert-verify", "").lower() == "true":
                    node["skip-cert-verify"] = True
                add(node)


    # 2. QX 的 [server_local]（仓库内，CI 里也能用；同名节点让位给 Surge 的定义）
    src = BASE_DIR / "user_qx_input.txt"
    if src.exists():
        text = read_text(src)
        m = re.search(r"^\[server_local\]\s*$(.*?)(?=^\[)", text, re.S | re.M)
        for line in (m.group(1) if m else "").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or not s.startswith("shadowsocks="):
                continue
            opts = {}
            head, _, rest = s.partition("=")
            for item in rest.split(","):
                item = item.strip()
                if "=" in item:
                    k, _, v = item.partition("=")
                    opts[k.strip()] = v.strip()
                elif ":" in item and "host" not in opts:
                    host, _, port = item.rpartition(":")
                    opts["host"], opts["port"] = host, port
            if "host" in opts and "tag" in opts:
                add({
                    "name": opts["tag"],
                    "type": "ss",
                    "server": opts["host"],
                    "port": int(opts.get("port", 0) or 0),
                    "cipher": opts.get("method", "chacha20-ietf-poly1305"),
                    "password": opts.get("password", ""),
                    "udp": True,
                })
    return nodes


def _format_clash_proxy_lines(n):
    """Serialize a Clash proxy dict into YAML list item lines."""
    lines = [
        f"  - name: {clash_yaml_scalar(n['name'])}",
        f"    type: {n['type']}",
        f"    server: {n['server']}",
        f"    port: {n['port']}",
    ]
    if n["type"] == "ss":
        lines.append(f"    cipher: {n['cipher']}")
    if n.get("password"):
        lines.append(f"    password: {clash_yaml_scalar(n['password'])}")
    if n["type"] == "ss":
        lines.append("    udp: true")
    if n["type"] == "vless":
        if n.get("uuid"):
            lines.append(f"    uuid: {clash_yaml_scalar(n['uuid'])}")
        if n.get("flow"):
            lines.append(f"    flow: {n['flow']}")
        if "tls" in n:
            lines.append(f"    tls: {'true' if n['tls'] else 'false'}")
        if "udp" in n:
            lines.append(f"    udp: {'true' if n['udp'] else 'false'}")
        if n.get("servername"):
            lines.append(f"    servername: {n['servername']}")
        if n.get("client-fingerprint"):
            lines.append(f"    client-fingerprint: {n['client-fingerprint']}")
        ro = n.get("reality-opts")
        if isinstance(ro, dict) and ro:
            lines.append("    reality-opts:")
            if ro.get("public-key"):
                lines.append(f"      public-key: {clash_yaml_scalar(ro['public-key'])}")
            if ro.get("short-id"):
                lines.append(f"      short-id: {clash_yaml_scalar(ro['short-id'])}")
        lines.append("    smux:")
        lines.append("      enabled: false")
    if n.get("sni"):
        lines.append(f"    sni: {n['sni']}")
    if n.get("skip-cert-verify"):
        lines.append("    skip-cert-verify: true")
    if n["type"] == "hysteria2":
        if n.get("ports"):
            lines.append(f"    ports: {clash_yaml_scalar(n['ports'])}")
        if n.get("hop-interval") is not None:
            hv = n["hop-interval"]
            lines.append(f"    hop-interval: {clash_yaml_scalar(hv) if isinstance(hv, str) else hv}")
        if n.get("up"):
            lines.append(f"    up: {clash_yaml_scalar(n['up'])}")
        if n.get("down"):
            lines.append(f"    down: {clash_yaml_scalar(n['down'])}")
    return lines


def generate_personal_clash_config(config, rule_data):
    """生成本机用的 Clash 配置（含真实节点，gitignored，绝不进仓库）。"""
    nodes = parse_nodes_for_clash()
    if not nodes:
        print("   ⚠️  [Clash] 未找到可用节点，跳过个人配置")
        return None

    base_url = config["meta"]["base_url"]
    names = [n["name"] for n in nodes]
    L = []
    L.append("# ===== Rules Hub — Clash 个人配置（含节点，请勿提交到仓库）=====")
    L.append(f"# 生成时间: {__import__('datetime').datetime.now().strftime('%Y-%m-%d %H:%M:%S')} (北京时间)")
    L.append(f"# 规则远程托管: {base_url}/clash/rules/  （每日自动更新，无需重导）")
    L.append("# 节点改了才需要重新生成；规则变了客户端会自己拉。")
    L.append("")
    seen_servers = list(dict.fromkeys(str(n["server"]).strip() for n in nodes if n.get("server")))
    seen_ips = [s for s in seen_servers if _is_ip_address(s)]
    seen_domains = [s for s in seen_servers if not _is_ip_address(s)]
    L.extend(_clash_core_header_lines(extra_tun_excludes=[f"{ip}/32" for ip in seen_ips]))
    L.append("proxies:")
    for n in nodes:
        L.extend(_format_clash_proxy_lines(n))
    L.append("")

    priv_path = BASE_DIR / ".private" / "clash_providers.yaml"
    priv_clash = _load_yaml(priv_path) if priv_path.exists() else {}
    proxy_providers = priv_clash.get("proxy_providers", {}) or {}
    provider_groups = priv_clash.get("provider_groups", []) or []
    inject_into_policies = priv_clash.get("inject_into_policies", {}) or {}
    direct_domains = priv_clash.get("direct_domains", []) or []

    if proxy_providers:
        L.append("proxy-providers:")
        for pname, pcfg in proxy_providers.items():
            L.append(f"  {pname}:")
            if pcfg.get("type"):
                L.append(f"    type: {pcfg['type']}")
            if pcfg.get("url"):
                L.append(f"    url: {clash_yaml_scalar(pcfg['url'])}")
            if "interval" in pcfg:
                L.append(f"    interval: {pcfg['interval']}")
            if pcfg.get("header"):
                L.append("    header:")
                for hkey, hvals in pcfg["header"].items():
                    L.append(f"      {hkey}:")
                    for hv in (hvals if isinstance(hvals, list) else [hvals]):
                        L.append(f"        - {clash_yaml_scalar(hv)}")
            if pcfg.get("exclude-filter"):
                L.append(f"    exclude-filter: {clash_yaml_scalar(pcfg['exclude-filter'])}")
            if pcfg.get("filter"):
                L.append(f"    filter: {clash_yaml_scalar(pcfg['filter'])}")
            hc = pcfg.get("health-check")
            if isinstance(hc, dict):
                L.append("    health-check:")
                if "enable" in hc:
                    L.append(f"      enable: {'true' if hc['enable'] else 'false'}")
                if hc.get("url"):
                    L.append(f"      url: {clash_yaml_scalar(hc['url'])}")
                if "interval" in hc:
                    L.append(f"      interval: {hc['interval']}")
                if "timeout" in hc:
                    L.append(f"      timeout: {hc['timeout']}")
                if "lazy" in hc:
                    L.append(f"      lazy: {'true' if hc['lazy'] else 'false'}")
        L.append("")

    # 策略组：成员只保留「真实存在的节点 + 已定义的组 + DIRECT」。
    # 之前只允许节点名，结果把 🇸🇬/🇺🇸 这两个容灾组整个过滤掉了 ——
    # Claude 的成员里少了它，等于容灾链断了。
    fallback_names = [fg["name"] for fg in config.get("fallback_groups", [])]
    provider_group_names = [pg["name"] for pg in provider_groups if pg.get("name")]
    policy_names = [p["name"] for p in config.get("policies", []) if p.get("type") == "select"]
    allowed = set(names) | set(fallback_names) | set(provider_group_names) | set(policy_names) | {"DIRECT", "REJECT"}

    def members_for(p, self_name):
        out = []
        for m in p.get("proxies", []):
            if m == self_name:          # 不能引用自己，mihomo 会判循环
                continue
            if m in allowed and m not in out:
                out.append(m)
        for m in inject_into_policies.get(p["name"], []) or []:
            if m == self_name:
                continue
            if m in allowed and m not in out:
                out.append(m)
        if "DIRECT" not in out:
            out.append("DIRECT")        # 节点全挂时至少还能上网
        clash_default = p.get("clash_default") or p.get("default_select")
        if clash_default and clash_default != self_name and clash_default in out:
            out.remove(clash_default)
            out.insert(0, clash_default)
        return out

    L.append("proxy-groups:")
    for pg in provider_groups:
        if not pg.get("name"):
            continue
        L.append(f"  - name: {clash_yaml_scalar(pg['name'])}")
        L.append(f"    type: {pg.get('type', 'select')}")
        if pg.get("url"):
            L.append(f"    url: {clash_yaml_scalar(pg['url'])}")
        if "interval" in pg:
            L.append(f"    interval: {pg['interval']}")
        if "tolerance" in pg:
            L.append(f"    tolerance: {pg['tolerance']}")
        if "lazy" in pg:
            L.append(f"    lazy: {'true' if pg['lazy'] else 'false'}")
        if pg.get("exclude-filter"):
            L.append(f"    exclude-filter: {clash_yaml_scalar(pg['exclude-filter'])}")
        if pg.get("filter"):
            L.append(f"    filter: {clash_yaml_scalar(pg['filter'])}")
        if pg.get("use"):
            L.append("    use:")
            for u in pg["use"]:
                L.append(f"      - {clash_yaml_scalar(u)}")
    for fg in config.get("fallback_groups", []):
        members = [m for m in fg.get("proxies", []) if m in names]
        if not members:
            continue
        L.append(f"  - name: {clash_yaml_scalar(fg['name'])}")
        L.append(f"    type: {fg['type']}")
        L.append("    url: http://cp.cloudflare.com/generate_204")
        L.append(f"    interval: {fg.get('interval', 300)}")
        L.append(f"    tolerance: {fg.get('tolerance', 50)}")
        # 自建单节点不需要「后台定时测速」：fallback/url-test 会周期性直连真实 IP，
        # 等于给墙发固定节拍的信标。lazy=true 只在切换到该组时才测一次，平时不探。
        L.append("    lazy: true")
        L.append("    proxies:")
        for m in members:
            L.append(f"      - {clash_yaml_scalar(m)}")
    for p in config.get("policies", []):
        if p.get("type") != "select":
            continue
        members = members_for(p, p["name"])
        if not members:
            members = [names[0]]
        L.append(f"  - name: {clash_yaml_scalar(p['name'])}")
        L.append("    type: select")
        L.append("    proxies:")
        for m in members:
            L.append(f"      - {clash_yaml_scalar(m)}")
    L.append("")

    L.append("rule-providers:")
    for r in config.get("rule_sources", []):
        if "file" not in r:
            continue
        rid = r["id"]
        L.append(f"  {rid}:")
        L.append("    type: http")
        L.append("    behavior: classical")
        L.append("    format: yaml")
        L.append(f"    url: {clash_yaml_scalar(f'{base_url}/clash/rules/{rid}.yaml')}")
        L.append("    interval: 86400")
        L.append(f"    path: ./rules/{rid}.yaml")
    L.append("")

    L.append("rules:")
    # 局域网与自己的节点服务器必须排在 PROCESS-NAME 之前，防止本地流量被 PROCESS-NAME 劫持到远端节点
    for cidr in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12",
                 "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16"):
        L.append(f"  - IP-CIDR,{cidr},DIRECT,no-resolve")
    L.append("  - IP-CIDR6,fc00::/7,DIRECT,no-resolve")
    L.append("  - IP-CIDR6,fe80::/10,DIRECT,no-resolve")
    # 自己的节点服务器直连，不绕道代理（管理/SSH 流量）。
    # 之前这里硬编码了某一个 Oracle IP，既违反「公开侧不出现节点 IP」的铁律，
    # 又漏掉了另外两台 VPS。改为从节点清单动态生成，三台一起覆盖，且源码里不再有明文 IP。
    for _ip in seen_ips:
        L.append(f"  - IP-CIDR,{_ip}/32,DIRECT,no-resolve")
    emitted_local_rules = set()
    def _emit_direct_rule(rule_str):
        if rule_str not in emitted_local_rules:
            emitted_local_rules.add(rule_str)
            L.append(f"  - {rule_str}")
    for _dom in seen_domains:
        _emit_direct_rule(f"DOMAIN,{_dom},DIRECT")
    for d in direct_domains:
        if d:
            _emit_direct_rule(f"DOMAIN,{d},DIRECT")
    _emit_direct_rule("DOMAIN,cctv.lifehackers.cc,DIRECT")
    for lr in CFG_SURGE_LOCAL.get("local_rules", []) or []:
        lr_s = str(lr).strip()
        if lr_s.startswith(("DOMAIN,", "DOMAIN-SUFFIX,")):
            _emit_direct_rule(lr_s)
    # 对需要 MitM 重写的域名及 Gemini/GoogleAI 阻断 QUIC（UDP 443）：
    # 强制回落 TCP HTTP/2，使 keep-alive-idle 生效并避免代理链路上 UDP-over-TCP 静默断流；
    # 不再全局一刀切拦截 UDP 443，保留国内直连与其他海外站点的 HTTP/3 QUIC 性能。
    for quic_suffix in (
        "kuwo.cn", "kuwo.com", "l.qq.com", "gdt.qq.com", "ad.tencentmusic.com",
        "googlevideo.com", "youtubei.googleapis.com", "youtube.com",
        "gemini.google.com", "gemini.google", "googleapis.com",
    ):
        L.append(f"  - AND,((NETWORK,UDP),(DST-PORT,443),(DOMAIN-SUFFIX,{quic_suffix})),REJECT")
    for quic_proc in ("Gemini", "GeminiAppLauncher"):
        L.append(f"  - AND,((NETWORK,UDP),(DST-PORT,443),(PROCESS-NAME,{quic_proc})),REJECT")
    # 与 Surge 侧一致：process_platforms 声明「这条进程规则只在哪些端有效」。
    # macOS 上 WorkBuddy 两个客户端的可执行文件都叫 Electron，Clash 的 PROCESS-NAME
    # 同样匹配不到，写出来只是死规则 —— 这类必须按端过滤。
    for r in config["rule_sources"]:
        plats = r.get("process_platforms")
        if plats and "clash" not in plats:
            continue
        for proc in r.get("process", []):
            L.append(f"  - PROCESS-NAME,{proc},{r['target']}")
    # sharewithyou.dpdns.org 不再硬编码 DIRECT：由 rules/proxy.txt 走代理（VsTV 走默认新加坡代理出口，见 config 规则组）
    for r in config["rule_sources"]:
        if r.get("type") == "GEOIP":
            L.append(f"  - GEOIP,{r.get('country', 'CN')},{r['target']}")
        elif r.get("type") == "FINAL":
            L.append(f"  - MATCH,{r['target']}")
        elif "file" in r:
            L.append(f"  - RULE-SET,{r['id']},{r['target']}")
    L.append("")

    out = BASE_DIR / "Clash_Personal.yaml"
    write_text(out, "\n".join(L) + "\n")
    print(f"   🔒 [Clash] 个人配置已生成: {out}（节点 {len(nodes)} 个）")
    return out


PRIVATE_DIR = BASE_DIR / ".private"


def _node_to_uri(n):
    """把节点 dict 转成标准的分享链接（ss:// / hysteria2://）。"""
    import urllib.parse

    tag = urllib.parse.quote(n["name"], safe="")
    if n["type"] == "ss":
        userinfo = base64.urlsafe_b64encode(
            f"{n['cipher']}:{n['password']}".encode()
        ).decode().rstrip("=")
        return f"ss://{userinfo}@{n['server']}:{n['port']}#{tag}"
    if n["type"] == "hysteria2":
        q = f"?sni={n['sni']}" if n.get("sni") else ""
        if n.get("skip-cert-verify"):
            q += ("&" if q else "?") + "insecure=1"
        if n.get("ports"):
            q += ("&" if q else "?") + f"mport={n['ports']}"
        return f"hysteria2://{n['password']}@{n['server']}:{n['port']}{q}#{tag}"
    if n["type"] == "vless":
        ro = n.get("reality-opts") or {}
        params = ["encryption=none", "type=tcp"]
        if n.get("flow"):
            params.append(f"flow={n['flow']}")
        if ro.get("public-key"):
            params.append("security=reality")
            params.append(f"pbk={urllib.parse.quote(ro['public-key'], safe='')}")
            if ro.get("short-id"):
                params.append(f"sid={urllib.parse.quote(ro['short-id'], safe='')}")
        if n.get("servername"):
            params.append(f"sni={n['servername']}")
        if n.get("client-fingerprint"):
            params.append(f"fp={n['client-fingerprint']}")
        return f"vless://{n['uuid']}@{n['server']}:{n['port']}?{'&'.join(params)}#{tag}"
    return None


def build_private_node_subs():
    """把真实节点单独导出成「机场式」节点订阅。

    只写 .private/（gitignored），由 scripts/publish_private.py 推到 Cloudflare KV。
    gh-pages 公开产物里永远不会出现这些内容。
    """
    from datetime import datetime, timezone, timedelta

    nodes = parse_nodes_for_clash()
    if not nodes:
        print("   ⚠️  [私有] 未找到节点，跳过节点订阅生成")
        return

    if not PRIVATE_DIR.is_dir():
        PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")

    # 1) Clash / mihomo 的 proxy-provider 格式（type: http 可直接引用）
    lines = [
        "# Rules Hub — 节点订阅（Clash / mihomo proxy-provider）",
        f"# 生成时间: {ts} (北京时间)",
        f"# 节点: {', '.join(n['name'] for n in nodes)}",
        "proxies:",
    ]
    for n in nodes:
        lines.extend(_format_clash_proxy_lines(n))
    (PRIVATE_DIR / "nodes.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 2) 全协议通用分享链接（base64 包裹，与 nodes.yaml / Clash 保持一致按 VPS 分组排序），QX / Shadowrocket / Surge / v2rayN 通用
    uris = [u for u in (_node_to_uri(n) for n in nodes) if u]
    blob = base64.b64encode("\n".join(uris).encode()).decode()
    (PRIVATE_DIR / "nodes.txt").write_text(blob + "\n", encoding="utf-8")

    print(f"   🔒 [私有] 节点订阅已生成: .private/nodes.yaml + nodes.txt（{len(uris)} 个）")


def private_base_url():
    """私有订阅的分发地址（Cloudflare Worker）。

    刻意不挂自有域名：主域同时跑着 edgetunnel，是 GFW 的重点目标，
    更新入口不能跟着它一起挂。
    """
    p = BASE_DIR / "worker" / "wrangler.toml"
    if p.exists():
        m = re.search(r'DIST_URL\s*=\s*"([^"]+)"', p.read_text(encoding="utf-8"))
        if m:
            return m.group(1).rstrip("/")
    return "https://rules-personal.herokuv2.workers.dev"


def build_web_admin(config, rule_data):
    """Generate the static Web Admin dashboard for Cloudflare / GitHub Pages."""
    WEB_DIST.mkdir(parents=True, exist_ok=True)
    base_url = config["meta"]["base_url"]
    
    # Calculate timestamps and stats
    from datetime import datetime, timezone, timedelta
    tz_bj = timezone(timedelta(hours=8))
    build_time = datetime.now(tz_bj).strftime("%Y-%m-%d %H:%M:%S")
    
    total_rules = sum(len(lines) for lines in rule_data.values())
    
    # Generate source cards HTML
    source_cards_html = []
    for r in config.get("rule_sources", []):
        r_id = r["id"]
        target = r.get("target", "DIRECT")
        desc = r.get("desc", r_id)
        rel_path = r.get("file", "")
        lines = rule_data.get(rel_path, [])
        count = len(lines)
        upstreams = r.get("upstream_urls", [])
        
        up_tags = []
        if upstreams:
            for u in upstreams:
                u_name = u.split("/")[-2] if "/" in u else "Upstream"
                up_tags.append(f'<span class="badge badge-upstream">🌐 {u_name}</span>')
        else:
            up_tags.append('<span class="badge badge-local">🏠 本地维护</span>')
            
        up_tags_html = " ".join(up_tags)
        
        # Sample preview lines
        preview_text = "\n".join(lines[:50])
        if len(lines) > 50:
            preview_text += f"\n... 以及其余 {len(lines) - 50} 条规则"
            
        source_cards_html.append(f"""
        <div class="rule-detail-card">
          <div class="rule-detail-header">
            <div>
              <div class="rule-detail-title">{desc}</div>
              <div class="rule-detail-meta">分类标识: <code>{r_id}</code> | 目标策略: <strong>{target}</strong> | 包含规则: <strong>{count}</strong> 条</div>
            </div>
            <div>{up_tags_html}</div>
          </div>
          <details>
            <summary class="toggle-btn">🔍 展开查看具体规则清单 ({count} 条)</summary>
            <pre class="rule-code-block">{preview_text}</pre>
          </details>
        </div>
        """)
        
    all_sources_html = "\n".join(source_cards_html)
    
    # Generate rewrite cards HTML
    rewrites_cards_html = []
    for rw in config.get("rewrites", []):
        rw_id = rw["id"]
        name = rw["name"]
        fn = rw["filename"]
        desc = rw.get("desc", name)
        enabled = rw.get("enabled", True)
        badge = '<span class="badge badge-sg">✅ 推荐启用</span>' if enabled else '<span class="badge badge-direct">⚪️ 可选备用</span>'
        self_hosted_url = f"{base_url}/qx/rewrites/{fn}"
        
        rewrites_cards_html.append(f"""
        <div class="rule-detail-card" style="display: flex; justify-content: space-between; align-items: center; padding: 0.75rem 1.25rem;">
          <div>
            <div style="font-weight: 600; color: var(--text-main); font-size: 0.95rem;">{name} {badge}</div>
            <div style="font-size: 0.8rem; color: var(--text-muted); margin-top: 2px;">{desc} • <code>{fn}</code></div>
          </div>
          <button class="copy-btn" style="padding: 0.4rem 0.8rem; font-size: 0.8rem;" onclick="copyLink('{self_hosted_url}')">
            📋 复制订阅
          </button>
        </div>
        """)
    all_rewrites_html = "\n".join(rewrites_cards_html)

    priv_base = private_base_url()

    # 看板模板外置：改样式改结构请直接改 web/index.html，不要动 Python。
    # 模板里只有 {{base_url}} {{build_time}} {{total_rules}}
    # {{all_sources_html}} {{all_rewrites_html}} {{priv_base}} 六个占位符。
    tpl = read_text(BASE_DIR / "web" / "index.html")
    for _k, _v in (
        ("base_url", base_url),
        ("build_time", build_time),
        ("total_rules", str(total_rules)),
        ("all_sources_html", all_sources_html),
        ("all_rewrites_html", all_rewrites_html),
        ("priv_base", priv_base),
    ):
        tpl = tpl.replace("{{" + _k + "}}", _v)
    html = tpl
    with open(WEB_DIST / "index.html", "w", encoding="utf-8") as f:
        f.write(html)


def main():
    print("🚀 [Rules Hub] Starting build process...")
    config = load_config()
    
    # 1. Read local rule files
    local_data = {}
    for r in config["rule_sources"]:
        if "file" in r:
            rel_path = r["file"]
            local_data[rel_path] = read_rule_file(rel_path)
            
    # 2. Extract immunity set (unbreak & direct domains that must never be blocked by reject)
    immunity_set = set()
    direct_immunity_set = set()
    for rel_path in ("rules/unbreak.txt", "rules/direct.txt"):
        for line in local_data.get(rel_path, []):
            d = extract_domain(line)
            if d:
                immunity_set.add(d)
                if rel_path == "rules/direct.txt":
                    direct_immunity_set.add(d)

    # 3. Process each rule source: merge local + upstream, normalize, deduplicate & filter
    def _rule_matches_value(prev_type, prev_val, cur_val):
        if prev_type == "DOMAIN":
            return cur_val == prev_val
        if prev_type == "DOMAIN-SUFFIX":
            return cur_val == prev_val or cur_val.endswith("." + prev_val)
        if prev_type == "DOMAIN-KEYWORD":
            return prev_val in cur_val
        return False

    prior_domain_rules = []  # [(rtype, val, source_id)] from earlier non-unbreak rule sources
    rule_data = {}
    for r in config["rule_sources"]:
        if "file" not in r:
            continue
        rel_path = r["file"]
        r_id = r["id"]
        is_reject = (r.get("target") == "REJECT")
        
        # Local lines first (highest priority)
        local_lines = list(local_data.get(rel_path, []))
        local_count = len(local_lines)
        raw_lines = [(ln, False) for ln in local_lines]
        
        # Upstream lines (if specified)
        upstreams = r.get("upstream_urls", [])
        if upstreams:
            print(f"🌐 Fetching {len(upstreams)} upstream source(s) for [{r_id}]...")
            for u in upstreams:
                u_lines = fetch_upstream(u)
                raw_lines.extend((ln, True) for ln in u_lines)
        if r_id == "proxy":
            # 融合 GFWList 纯域名表（与软路由同源）：让 99% 海外常见站点直接在 proxy.list
            # 按域名命中（0ms 本地 DNS 等待），避免落入末尾 geoip,cn 触发 223.5.5.5 同步解析。
            # 按域名层级从短到长排序，使父域自动合并同表内的冗余子域。
            gfw_domains = load_cached_data(
                DATA_DIR / "gfwlist.txt", GFWLIST_URL, parse_gfwlist_domains, 1000, "gfwlist"
            )
            for gd in sorted(gfw_domains, key=lambda d: (len(d.split(".")), d)):
                raw_lines.append((f"DOMAIN-SUFFIX,{gd}", True))

        # Normalize, deduplicate & apply immunity / upstream shadowing protection
        seen = set()
        seen_domain_rules = []
        clean_lines = []
        for line, is_upstream in raw_lines:
            norm = normalize_rule(line)
            if not norm or norm in seen:
                continue
            
            parts = [p.strip() for p in norm.split(",")]
            rtype = parts[0].upper() if len(parts) >= 2 else ""
            dval = parts[1].lower() if len(parts) >= 2 and rtype in ("DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD") else None

            # Immunity protection: NEVER let upstream advertising block user whitelist or direct domains
            # (Covers DOMAIN, DOMAIN-SUFFIX, and DOMAIN-KEYWORD rules from upstream Advertising.list,
            #  such as HOST-KEYWORD,apiinit.amap.com / mapi.m.jd.com / ynuf.alipay.com / _vmind.qqvideo.tc.qq.com)
            if is_reject and not r.get("skip_immunity") and dval:
                if (
                    dval in immunity_set
                    or any(dval.endswith("." + imm) for imm in immunity_set)
                    or any(imm.endswith("." + dval) for imm in direct_immunity_set)
                    or (rtype == "DOMAIN-KEYWORD" and any(dval in imm for imm in direct_immunity_set))
                ):
                    continue

            # Upstream pool filtering: skip upstream rules (or broader rules) already covered by earlier lists or earlier rules in the same list
            if dval:
                if any(_rule_matches_value(pt, pv, dval) for pt, pv in seen_domain_rules):
                    continue
                if is_upstream and any(_rule_matches_value(pt, pv, dval) for pt, pv, _sid in prior_domain_rules):
                    continue
                seen_domain_rules.append((rtype, dval))
                    
            seen.add(norm)
            clean_lines.append(norm)
            
        if r_id != "unbreak":
            for rt, dv in seen_domain_rules:
                prior_domain_rules.append((rt, dv, r_id))

        rule_data[rel_path] = clean_lines
        diff = len(clean_lines) - local_count
        if diff > 0:
            print(f"   -> [{r['id']}] Local: {local_count} + Upstream: {diff} = Total: {len(clean_lines)} rules")
        else:
            print(f"   -> [{r['id']}] Total: {len(clean_lines)} rules")
            
    # Build each target
    print("🔨 Generating Surge configurations and rulesets...")
    build_surge(config, rule_data)
    
    print("🔨 Generating Quantumult X configurations and rulesets...")
    # 图标与外部资源必须在 build_rewrites / build_qx 之前镜像好：
    # all.conf、build_qx 与 generate_personal_qx_config 都直接读 QX_ICONS / QX_ASSET_URLS。
    build_qx_assets(config)
    produced = build_rewrites(config)
    build_qx(config, rule_data, produced)
    generate_personal_qx_config(config, produced)
    
    print("🔨 Generating Shadowrocket configuration and rulesets...")
    build_shadowrocket(config, rule_data)
    generate_personal_shadowrocket_config(config, rule_data)

    print("🔨 Generating Clash (mihomo) rulesets...")
    build_clash(config, rule_data)
    generate_personal_clash_config(config, rule_data)
    build_private_node_subs()
    
    print("🔨 Generating Asuswrt-Merlin soft router custom lists...")
    build_router(config, rule_data)
    
    print("🔨 Generating Web Admin dashboard for Cloudflare / GitHub Pages...")
    build_web_admin(config, rule_data)
    
    if DEGRADED_SOURCES:
        print("")
        print(f"❌ 有 {len(DEGRADED_SOURCES)} 个上游既抓不到、也没有历史缓存：")
        for u in DEGRADED_SOURCES:
            print(f"   - {u}")
        print("   继续发布会得到一份缺规则的配置（广告表、媒体表会大幅缩水），")
        print("   所以这里直接失败。等网络恢复重跑，或确认这些源已废弃后从 config.yaml 移除。")
        sys.exit(1)

    print("✅ [Rules Hub] Build completed successfully!")


if __name__ == "__main__":
    main()
