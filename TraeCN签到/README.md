# Trae CN 每日自动签到（本机登录态 · Windows 计划任务 · QQ 邮箱推送）

自动完成 **Trae CN（trae.cn / Trae Work）** 每日签到领取积分。脚本只读本机已登录桌面端的登录态，
先查 `status`，今日已签就跳过，未签才调用 `claim`，领取后复核；结果通过 QQ 邮箱邮件推送并写本地日志。
幂等：服务端按天去重，同一天重复运行不会重复发放。

> 仅用于**你本人已登录的自己账号**做个人自动化；只向官方 `api.trae.cn` 发请求，不打印、不落盘、不外发 token。
> 登录态解密与接口为逆向自官方客户端的非公开实现，**可能随客户端版本更新而失效**，失效需对照新版客户端更新。

---

## 一、文件清单

| 文件 | 作用 |
|---|---|
| `checkin.js` | 主脚本：读登录态 → 刷新 token → 查状态 → 领取 → 复核 → 推送（零第三方依赖，Node ≥ 16） |
| `config.example.json` | 配置模板，复制为 `config.json` 后填 QQ 邮箱推送参数 |
| `run-checkin.cmd` | Windows 包装脚本：定位 node、退避重试、写日志、透传退出码（计划任务调用它） |
| `install-task.cmd` | 一键用 `schtasks` 创建每日计划任务 |
| `logs/checkin.log` | 运行日志（自动生成，只记结果，不含凭据） |

## 二、前置条件（只做一次）

1. 安装 **Node.js 16 或更高**（https://nodejs.org ，安装时勾选 Add to PATH）。
   验证：新开命令行执行 `node -v` 能看到版本号。
2. 在这台 Windows 上安装并**登录过 Trae CN 桌面端**（脚本从它的 `storage.json` 读登录态，不需要你手动复制 token）。

## 三、配置邮件推送（可选）

把 `config.example.json` 复制一份改名为 `config.json`，填好邮箱参数；`mail_enabled` 填 `false` 则只写本地日志：

```json
{
  "mail_enabled": true,
  "mail_smtp": "smtp.qq.com",
  "mail_port": 465,
  "mail_user": "你的QQ邮箱@qq.com",
  "mail_pass": "你的SMTP授权码",
  "mail_to": "收件人邮箱地址"
}
```

- **QQ 邮箱邮件**：`mail_user` 填发件 QQ 邮箱，`mail_pass` 填**SMTP 授权码**，`mail_to` 填收件邮箱（可任意邮箱）。
  获取授权码：QQ 邮箱网页版 → 设置 → 账号 →「开启 SMTP 服务」，按提示用手机发短信验证后生成一串授权码（不是 QQ 登录密码）。
  默认走 `smtp.qq.com:465` SSL 直连；若改 587 端口脚本会自动 STARTTLS。

## 四、先手动跑一次验证

双击 `run-checkin.cmd`，或在本目录命令行执行：

```bat
node checkin.js
```

成功时输出「签到成功」或「今日已签到」；打开 `logs/checkin.log` 看记录。**确认能成功、能收到邮件后再挂计划任务。**

## 五、挂载 Windows 每日计划任务

1. 右键 `install-task.cmd` → **以管理员身份运行**（默认每天 09:07 运行）。
2. 想改时间：用记事本打开 `install-task.cmd`，修改 `set "TASK_TIME=09:07"` 后重新运行。

等价的手动命令（在本目录以管理员执行）：

```bat
schtasks /Create /TN "TraeCheckin" /TR "\"%CD%\run-checkin.cmd\"" /SC DAILY /ST 09:07 /F
```

- 查看任务：`schtasks /Query /TN "TraeCheckin" /V /FO LIST`
- 卸载任务：`schtasks /Delete /TN "TraeCheckin" /F`

> 建议用 `run-checkin.cmd`（会退避重试）而不是直接把 `node checkin.js` 挂进计划任务。

## 六、退出码（计划任务据此判断成败）

| 退出码 | 含义 |
|---|---|
| 0 | 成功（本次领取成功，或今日早已签到而跳过） |
| 1 | 未捕获错误 / 找不到本地登录态 |
| 2 | 签到状态接口读取失败 |
| 3 | 领取失败，或领取后复核未确认 |

## 七、其他平台（通用版）

脚本本身跨平台（自动兼容 macOS `~/Library/Application Support`、Linux `~/.config` 下的同名客户端目录）。
Linux / macOS 用 cron 即可，例如每天 09:07：

```cron
7 9 * * * /usr/bin/node /绝对路径/trae-checkin/checkin.js >> /绝对路径/trae-checkin/logs/checkin.log 2>&1
```

## 八、常见排障

- **「未找到 Trae 本地登录态」**：确认桌面端已登录；检查本机目录名是否为 `Trae CN` / `TRAE SOLO CN`（脚本已依次尝试这些名字）。多客户端时自动取最新修改的那份。
- **返回 `9004 / order parameters are incorrect`**：设备头校验未过。务必在**已登录的本机**运行，不要把登录态搬到另一台机器；保持客户端为较新版本，重新打开一次桌面端让设备标识刷新后再试。
- **401 / 刷新失败**：refreshToken 已失效，重新在桌面端登录一次即可，脚本会用新登录态。
- **claim 返回成功但复核未确认**：脚本会如实报失败（退出码 3），不会谎报成功，请到客户端手动看一眼积分。
- **邮件发送失败**：确认 `mail_pass` 填的是 QQ 邮箱「SMTP 授权码」而非登录密码（设置→账号→开启 SMTP 服务时生成）；`mail_user` 必须与授权码属于同一邮箱；检查 `mail_to` 地址拼写。若网络对 465 端口不通，可改 `mail_port` 为 587（脚本自动 STARTTLS）。
- **计划任务没跑**：确认 `node` 在系统 PATH（`where node` 能找到）；查看 `logs/checkin.log` 与任务上次运行结果。

## 九、安全与边界

- token / refreshToken 只在内存使用，脚本不打印、不写盘、不上传，日志不含任何凭据。
- 只允许本人自有账号；禁止批量账号、刷奖、绕过登录或验证码等行为。
- 接口与本地解密为非公开逆向实现，官方调整接口或加密后可能失效，届时停止使用并等待更新，不要尝试绕过。
