#!/usr/bin/env node
/**
 * Trae CN（trae.cn / Trae Work）每日签到脚本 —— 本机登录态版
 *
 * 流程：定位本机客户端 storage.json -> 解密/读取登录态 -> 临期自动刷新 token
 *      -> 先查 status，今日已签则跳过，未签则 claim -> 复核 -> 邮件推送。
 *
 * 特点：
 *   - 零第三方依赖，仅用 Node.js 内置模块（要求 Node >= 16；HTTP 用内置 https 实现，不依赖全局 fetch）。
 *   - 幂等：服务端按天去重，同一天重复运行不会重复发放。
 *   - 令牌只在内存，绝不打印、绝不写盘、绝不外发到非官方地址。
 *
 * 退出码：0 成功（本次领取成功或今日已签）/ 1 未捕获错误 / 2 状态读取失败 / 3 领取失败。
 *
 * 说明：本地登录态解密与接口路径为逆向自官方客户端的非公开实现，可能随客户端版本变化，
 *       失效时需对照新版客户端更新；仅供本人自有账号的个人自动化使用。
 */
"use strict";

const crypto = require("crypto");
const fs = require("fs");
const os = require("os");
const path = require("path");
const net = require("net");
const tls = require("tls");
const https = require("https");

const SCRIPT_DIR = __dirname;
const LOG_DIR = path.join(SCRIPT_DIR, "logs");
const LOG_FILE = path.join(LOG_DIR, "checkin.log");
const CONFIG_FILE = path.join(SCRIPT_DIR, "config.json");

/* ------------------------------------------------------------------ */
/* 日志（只记结果摘要，绝不输出 token / cookie / refreshToken 等凭据） */
/* ------------------------------------------------------------------ */
function ts() {
  return new Date().toLocaleString("zh-CN", { hour12: false });
}
function log(line) {
  try {
    fs.mkdirSync(LOG_DIR, { recursive: true });
    fs.appendFileSync(LOG_FILE, `[${ts()}] ${line}\n`, "utf8");
  } catch {
    /* 日志写盘失败不影响主流程 */
  }
  console.log(line);
}

/* ------------------------------------------------------------------ */
/* 1. 定位本机客户端 storage.json（Windows 优先，同时兼容 macOS / Linux） */
/* ------------------------------------------------------------------ */
function storageCandidates() {
  const home = os.homedir();
  const roots = [];
  if (process.env.APPDATA) roots.push(process.env.APPDATA);              // Windows: %APPDATA%
  roots.push(path.join(home, "AppData", "Roaming"));                    // Windows 兜底
  roots.push(path.join(home, "Library", "Application Support"));        // macOS
  roots.push(path.join(home, ".config"));                               // Linux 兜底
  const names = ["Trae CN", "TRAE SOLO CN", "Trae", "TRAE SOLO"];
  const out = [];
  for (const root of roots) {
    for (const n of names) {
      out.push(path.join(root, n, "User", "globalStorage", "storage.json"));
    }
  }
  return out;
}

// 多客户端并存时按修改时间取最新的登录态，避免读到旧客户端的过期令牌
function existingCandidates() {
  return storageCandidates()
    .filter((p) => { try { return fs.existsSync(p); } catch { return false; } })
    .sort((a, b) => {
      try { return fs.statSync(b).mtimeMs - fs.statSync(a).mtimeMs; } catch { return 0; }
    });
}

/* ------------------------------------------------------------------ */
/* 2. tc 格式登录态解密（AES-128-CBC，SHA-512 派生密钥 + SHA-512 校验）  */
/* ------------------------------------------------------------------ */
const SALT_A = Uint8Array.from([82,9,106,213,48,54,165,56,191,64,163,158,129,243,215,251,124,227,57,130,155,47,255,135,52,142,67,68,196,222,233,203,84,123,148,50,166,194,35,61,238,76,149,11,66,250,195,78,8,46,161,102,40,217,36,178,118,91,162,73,109,139,209,37]);
const SALT_B = Uint8Array.from([31,221,168,51,136,7,199,49,177,18,16,89,39,128,236,95,96,81,127,169,25,181,74,13,45,229,122,159,147,201,156,239,160,224,59,77,174,42,245,176,200,235,187,60,131,83,153,97,23,43,4,126,186,119,214,38,225,105,20,99,85,33,12,125]);

function xor(a, b, n) {
  const r = new Uint8Array(n);
  for (let i = 0; i < n; i++) r[i] = a[i] ^ b[i];
  return r;
}

function decryptAuthValue(b64) {
  const buf = Buffer.from(b64, "base64");
  const hd = buf.slice(0, 6), rb = buf.slice(6, 38), enc = buf.slice(38);
  // tc 格式头：74 63("tc") 05 10 00 00
  if (!(hd[0] === 0x74 && hd[1] === 0x63 && hd[2] === 0x05 && hd[3] === 0x10 && hd[4] === 0 && hd[5] === 0)) {
    throw new Error("未知的登录态加密格式（header 不匹配），可能客户端已更新加密方式");
  }
  const salt = xor(SALT_A, SALT_B, 64);
  const finalHash = crypto.createHash("sha512")
    .update(Buffer.concat([crypto.createHash("sha512").update(rb).digest(), Buffer.from(salt)]))
    .digest();
  const dc = crypto.createDecipheriv("aes-128-cbc", finalHash.slice(0, 16), finalHash.slice(16, 32));
  const plain = Buffer.concat([dc.update(enc), dc.final()]);
  const stored = plain.slice(0, 64);
  const payload = plain.slice(64);
  const computed = crypto.createHash("sha512").update(payload).digest();
  if (!stored.equals(computed)) throw new Error("解密校验失败（SHA-512 不符），登录态可能已损坏");
  return JSON.parse(payload.toString("utf8"));
}

function loadAuth() {
  for (const p of existingCandidates()) {
    let storage;
    try { storage = JSON.parse(fs.readFileSync(p, "utf8")); } catch { continue; }
    const enc = storage["iCubeAuthInfo://icube.cloudide"];
    if (!enc) continue;
    try {
      if (String(enc).trim().startsWith("{")) return JSON.parse(enc); // 国际版明文
      return decryptAuthValue(String(enc));
    } catch { continue; } // 该文件解密失败则尝试下一个候选
  }
  throw new Error("未找到 Trae 本地登录态（storage.json）。请先安装并登录 Trae/TraeWork 桌面端。");
}

/* ------------------------------------------------------------------ */
/* 3. 本机稳定设备标识（读不到才回退随机，避免每次请求指纹漂移）        */
/* ------------------------------------------------------------------ */
function readDeviceIds() {
  const out = {};
  for (const p of existingCandidates()) {
    let s;
    try { s = JSON.parse(fs.readFileSync(p, "utf8")); } catch { continue; }
    if (typeof s["telemetry.machineId"] === "string" && s["telemetry.machineId"]) {
      out.machineId = s["telemetry.machineId"];
    }
    for (const k of Object.keys(s)) {
      const m = /^iCubeAuthInfo:\/\/icube-dc:(\d+)$/.exec(k);
      if (m && m[1]) { out.deviceId = m[1]; break; }
    }
    break;
  }
  return out;
}

function readClientVersion() {
  for (const p of existingCandidates()) {
    let s;
    try { s = JSON.parse(fs.readFileSync(p, "utf8")); } catch { continue; }
    const v = s["iCubeLastVersion"];
    if (typeof v === "string" && v.trim()) {
      return { ideVersion: v.trim(), ideVersionCode: v.trim().replace(/\./g, "") || v.trim() };
    }
    break;
  }
  return null;
}

let cachedOsInfo = null;
function detectOs() {
  if (cachedOsInfo) return cachedOsInfo;
  const platform = process.platform;
  const release = os.release();
  if (platform === "darwin") cachedOsInfo = { deviceType: "mac", osVersion: `Darwin ${release}` };
  else if (platform === "win32") cachedOsInfo = { deviceType: "windows", osVersion: `Windows ${release}` };
  else cachedOsInfo = { deviceType: "linux", osVersion: `Linux ${release}` };
  return cachedOsInfo;
}

function randomDeviceId() {
  return crypto.randomBytes(16).toString("hex");
}

function buildHeaders(token, uid, fp) {
  const osInfo = detectOs();
  return {
    "Authorization": `Cloud-IDE-JWT ${token}`,
    "X-Cloudide-Token": token,
    "x-uid": String(uid),
    "x-app-id": "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8",
    "x-device-id": fp.deviceId,
    "x-machine-id": fp.machineId,
    "x-request-id": crypto.randomUUID(),
    "x-ide-version": fp.ideVersion || "3.3.67",
    "x-ide-version-code": fp.ideVersionCode || "20260401",
    "x-device-type": osInfo.deviceType,
    "x-os-version": osInfo.osVersion,
    "Content-Type": "application/json",
    "Accept": "application/json",
  };
}

/* ------------------------------------------------------------------ */
/* 3b. 简易 HTTPS POST + JSON（用内置 https 实现，兼容 Node 16 无 fetch） */
/* ------------------------------------------------------------------ */
function httpPostJson(baseUrl, path, headers, body) {
  return new Promise((resolve, reject) => {
    let url;
    try { url = new URL(path, baseUrl); } catch (e) { return reject(e); }
    const h = { "Content-Type": "application/json", ...(headers || {}) };
    const req = https.request(url, { method: "POST", headers: h }, (res) => {
      let data = "";
      res.setEncoding("utf8");
      res.on("data", (c) => (data += c));
      res.on("end", () => {
        let json = {};
        try { json = JSON.parse(data); } catch { /* 非 JSON 响应 */ }
        resolve({ status: res.statusCode, json });
      });
    });
    req.on("error", reject);
    req.setTimeout(20000, () => req.destroy(new Error("请求超时")));
    req.write(JSON.stringify(body || {}));
    req.end();
  });
}

/* ------------------------------------------------------------------ */
/* 4. 带自动刷新的 HTTP 客户端（401 用 refreshToken 换新后重试一次）     */
/* ------------------------------------------------------------------ */
function createClient(auth) {
  const host = auth.host || "https://api.trae.cn";
  const uid = String(auth.userId || "");
  const fingerprint = { ...readDeviceIds(), ...(readClientVersion() || {}) };
  // 回退指纹只生成一次，避免每次请求随机漂移（服务端设备校验会失败）
  if (!fingerprint.deviceId) fingerprint.deviceId = randomDeviceId();
  if (!fingerprint.machineId) fingerprint.machineId = crypto.randomBytes(32).toString("hex");
  let token = auth.token;
  let refreshing = null;

  async function refresh() {
    if (!auth.refreshToken) return false;
    if (refreshing) return refreshing;
    refreshing = (async () => {
      try {
        const r = await httpPostJson(host, "/cloudide/api/v3/trae/oauth/ExchangeToken", {}, {
          ClientID: "ono9krqynydwx5",
          RefreshToken: auth.refreshToken,
          ClientSecret: "-",
          UserID: uid,
        });
        const j = r.json;
        if (j && j.Result && j.Result.Token) { token = j.Result.Token; return true; }
      } catch { /* 刷新失败交给上层按 401/失败处理 */ }
      return false;
    })();
    try { return await refreshing; } finally { refreshing = null; }
  }

  // 访问令牌临近过期（30 分钟内）先刷新
  if (!auth.expiredAt || (new Date(auth.expiredAt).getTime() - Date.now()) < 30 * 60 * 1000) {
    refresh(); // 失败不阻断，主请求 401 时还会再试一次
  }

  async function post(p, body) {
    const doPost = () => httpPostJson(host, p, buildHeaders(token, uid, fingerprint), body);
    let resp = await doPost();
    if (resp.status === 401) {
      await refresh();
      resp = await doPost();
    }
    return resp; // { status, json }
  }

  return { post };
}

/* ------------------------------------------------------------------ */
/* 5. 邮件推送（QQ 邮箱 SMTP，尽力而为，失败只记日志，绝不影响退出码）   */
/* ------------------------------------------------------------------ */
function loadConfig() {
  try {
    if (fs.existsSync(CONFIG_FILE)) return JSON.parse(fs.readFileSync(CONFIG_FILE, "utf8"));
  } catch { /* 配置损坏则视为无配置 */ }
  return {};
}

async function notify(cfg, { status, title, content }) {
  const time = ts();
  // QQ 邮箱 SMTP 邮件推送（mail_enabled 开启）
  if (cfg.mail_enabled) {
    if (!cfg.mail_user || !cfg.mail_pass || !cfg.mail_to) {
      log("[推送] 邮件已启用但缺少 mail_user / mail_pass / mail_to，请检查 config.json");
    } else {
      try {
        await sendMail({
          host: cfg.mail_smtp || "smtp.qq.com",
          port: cfg.mail_port || 465,
          user: cfg.mail_user,
          pass: cfg.mail_pass,
          to: cfg.mail_to,
          subject: `【Trae签到】${title}`,
          text: `${title}\n${content}\n${time}`,
        });
        log(`[推送] 邮件已发送至 ${cfg.mail_to}`);
      } catch (e) {
        log(`[推送] 邮件发送失败：${e.message}`);
      }
    }
  }
}

/* ------------------------------------------------------------------ */
/* 5b. SMTP 邮件发送（Node 内置 net/tls 实现，零第三方依赖）            */
/*     默认 smtp.qq.com:465(SSL)；端口 587 时自动 STARTTLS 升级。       */
/*     mail_pass 请填 QQ 邮箱「SMTP 授权码」，不是 QQ 登录密码。         */
/* ------------------------------------------------------------------ */
function b64(s) {
  return Buffer.from(String(s), "utf8").toString("base64");
}

// RFC 2047 encoded-word，中文主题/发件人显示名
function encodeWord(s) {
  return "=?UTF-8?B?" + Buffer.from(String(s), "utf8").toString("base64") + "?=";
}

function wrapBase64(text) {
  const b = Buffer.from(String(text), "utf8").toString("base64");
  const lines = [];
  for (let i = 0; i < b.length; i += 76) lines.push(b.slice(i, i + 76));
  return lines.join("\r\n");
}

async function sendMail({ host, port, user, pass, to, subject, text }) {
  // 防 SMTP 命令注入：地址/参数不允许换行符
  if (/[\r\n]/.test(String(user)) || /[\r\n]/.test(String(to))) {
    throw new Error("SMTP 地址含非法字符");
  }
  const secure = Number(port) === 465;
  let sock = secure
    ? tls.connect({ host, port: Number(port), servername: host, rejectUnauthorized: true })
    : net.connect(Number(port), host);
  sock.setEncoding("utf8");
  sock.setTimeout(20000, () => sock.destroy(new Error("SMTP 连接超时")));

  let buf = "";
  let waiters = [];
  const fail = (e) => { const ws = waiters; waiters = []; for (const w of ws) w.reject(e); };
  const pump = () => {
    for (;;) {
      const idx = buf.indexOf("\r\n");
      if (idx < 0) return;
      const line = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      if (/^\d{3}-/.test(line)) continue; // 多行响应，继续等最终行
      const w = waiters.shift();
      if (w) w.resolve({ code: parseInt(line, 10), line });
    }
  };
  sock.on("data", (d) => { buf += d; pump(); });
  sock.on("error", fail);
  sock.on("close", () => fail(new Error("SMTP 连接被关闭")));

  const expect = (okCodes) =>
    new Promise((resolve, reject) => {
      waiters.push({
        resolve: (r) => (okCodes.includes(r.code) ? resolve(r) : reject(new Error(`SMTP ${r.code}: ${r.line}`))),
        reject,
      });
    });
  const cmd = (line, okCodes) => { sock.write(line + "\r\n"); return expect(okCodes); };

  const upgradeTls = () =>
    new Promise((resolve, reject) => {
      // 旧 socket 交给 TLS 层接管，先移除旧监听避免 close 误报
      sock.removeAllListeners("data");
      sock.removeAllListeners("error");
      sock.removeAllListeners("close");
      sock.removeAllListeners("timeout");
      const tlsSock = tls.connect({ socket: sock, servername: host, rejectUnauthorized: true });
      tlsSock.setEncoding("utf8");
      tlsSock.setTimeout(20000, () => tlsSock.destroy(new Error("SMTP 连接超时")));
      tlsSock.on("data", (d) => { buf += d; pump(); });
      tlsSock.on("error", fail);
      tlsSock.on("close", () => fail(new Error("SMTP 连接被关闭")));
      sock = tlsSock;
      tlsSock.once("secureConnect", () => resolve());
      tlsSock.once("error", reject);
    });

  await new Promise((resolve, reject) => {
    const evt = secure ? "secureConnect" : "connect";
    const onOk = () => { sock.off("error", onErr); resolve(); };
    const onErr = (e) => { sock.off(evt, onOk); reject(e); };
    sock.once(evt, onOk);
    sock.once("error", onErr);
  });

  try {
    await expect([220]);                                  // 服务就绪
    await cmd(`EHLO ${os.hostname() || "localhost"}`, [250]);
    if (!secure) {
      await cmd("STARTTLS", [220]);
      await upgradeTls();
      await cmd(`EHLO ${os.hostname() || "localhost"}`, [250]);
    }
    await cmd("AUTH LOGIN", [334]);
    await cmd(b64(user), [334]);
    await cmd(b64(pass), [235]);
    await cmd(`MAIL FROM:<${user}>`, [250]);
    await cmd(`RCPT TO:<${to}>`, [250, 251]);
    await cmd("DATA", [354]);
    const msg = [
      `From: ${encodeWord("Trae签到")} <${user}>`,
      `To: <${to}>`,
      `Subject: ${encodeWord(subject)}`,
      "MIME-Version: 1.0",
      "Content-Type: text/plain; charset=UTF-8",
      "Content-Transfer-Encoding: base64",
      "X-Mailer: trae-checkin",
      "",
      wrapBase64(text),
    ].join("\r\n");
    sock.write(msg + "\r\n.\r\n");
    await expect([250]);
    await cmd("QUIT", [221]);
    sock.end();
    return true;
  } catch (e) {
    try { sock.destroy(); } catch { /* 忽略 */ }
    throw e;
  }
}

/* ------------------------------------------------------------------ */
/* 6. 主流程                                                           */
/* ------------------------------------------------------------------ */
async function main() {
  const cfg = loadConfig();
  let client, auth;
  try {
    auth = loadAuth();
    client = createClient(auth);
  } catch (e) {
    log(`[初始化失败] ${e.message}`);
    await notify(cfg, { status: "fail", title: "签到失败", content: `初始化失败：${e.message}` });
    process.exit(1);
  }

  // 6.1 查状态
  const status = await client.post("/trae/api/v2/ug/checkin_credits/status", {});
  if (!(status.json && status.json.code === 0)) {
    const msg = (status.json && status.json.message) || `HTTP ${status.status}`;
    log(`[签到状态读取失败] ${msg}`);
    await notify(cfg, { status: "fail", title: "签到失败", content: `读取状态失败：${msg}` });
    process.exit(2);
  }
  const s = status.json;

  // 6.2 今日已签 -> 跳过
  if (s.checked_in) {
    const credits = s.credits != null ? `（今日可领基础 ${s.credits}` + (s.extra_credits != null ? ` + 额外 ${s.extra_credits}` : "") + "）" : "";
    log(`今日已签到，跳过领取。${credits}`.trim());
    await notify(cfg, { status: "already", title: "今日已签到", content: `今日已签到，无需重复领取。${credits}` });
    process.exit(0);
  }

  // 6.3 未签 -> 领取
  const claim = await client.post("/trae/api/v2/ug/checkin_credits/claim", {});
  if (!(claim.json && claim.json.code === 0)) {
    const msg = (claim.json && claim.json.message) || `HTTP ${claim.status}`;
    // 只把可能用到的业务字段写进日志，避免响应里的敏感字段落盘
    const safeKeys = ["code", "message", "gained_credits", "credits_gained", "reward", "extra_credits"];
    const safeResp = claim.json && typeof claim.json === "object"
      ? JSON.stringify(Object.fromEntries(safeKeys.filter((k) => claim.json[k] != null).map((k) => [k, claim.json[k]]))).slice(0, 300)
      : "";
    log(`[签到失败] ${msg}${safeResp ? "；原始返回:" + safeResp : ""}`);
    await notify(cfg, { status: "fail", title: "签到失败", content: `领取失败：${msg}` });
    process.exit(3);
  }

  // 6.4 复核：再查一次状态确认 checked_in=true，避免把非零响应当成成功
  const recheck = await client.post("/trae/api/v2/ug/checkin_credits/status", {});
  const gained = claim.json.gained_credits ?? claim.json.credits_gained ?? claim.json.reward ?? claim.json.extra_credits ?? "";
  const verified = recheck.json && recheck.json.code === 0 && recheck.json.checked_in;

  if (verified) {
    log(`签到成功 ✔ ${gained ? "本次领取积分 " + gained : "已领取"}`);
    await notify(cfg, { status: "success", title: "签到成功", content: `签到成功${gained ? "，领取积分 " + gained : ""}。` });
    process.exit(0);
  } else {
    // claim 返回成功但复核未置位：如实报失败，不谎报
    log(`[签到结果待确认] claim 已返回，但复核状态未置为已签，请手动查看。`);
    await notify(cfg, { status: "fail", title: "签到待确认", content: "领取接口已响应，但复核未确认已签，请手动检查。" });
    process.exit(3);
  }
}

main().catch((e) => {
  log(`[错误] ${e.message}`);
  process.exit(1);
});
