# lanproxy 内网穿透

**lanproxy 可以把局域网里的电脑、服务器安全地暴露到公网**，支持任意 TCP 协议（HTTP 网站、SSH、远程桌面、支付回调调试、数据库、游戏服务器……），无需公网 IP、无需路由器端口映射，自带 Web 配置后台。

> 类似花生壳、TeamViewer、GoToMyCloud，但数据完全掌握在自己手里：只占用你自己的一台公网服务器，流量不经过任何第三方，免费、无限制。

![架构图](lanproxy.png)

---

## 目录

- [工作原理](#工作原理)
- [环境要求](#环境要求)
- [目录结构](#目录结构)
- [快速开始（5 分钟上手）](#快速开始5-分钟上手)
- [服务端配置详解](#服务端配置详解)
- [客户端配置详解](#客户端配置详解)
- [Web 后台操作](#web-后台操作)
- [开启 SSL 加密（可选）](#开启-ssl-加密可选)
- [从源码编译](#从源码编译)
- [其他平台客户端（免装 Java）](#其他平台客户端免装-java)
- [停止服务](#停止服务)
- [常见问题](#常见问题)

---

## 工作原理

```
公网用户 ──访问──> 公网服务器(proxy-server) ──加密隧道──> 内网机器(proxy-client) ──> 内网服务
                     ↑ 公网IP:端口                          ↑ 主动连出，无需公网IP
                     ↑ 例: 1.2.3.4:8080                      例: 192.168.1.100:8080
```

- **proxy-server**：部署在有公网 IP 的服务器上，接收公网访问流量；
- **proxy-client**：部署在内网机器上，主动与 server 建立连接，把流量转发到本机/局域网服务；
- 两者之间是长连接加密隧道，**内网机器不需要公网 IP，也不需要路由器做端口映射**；
- 一个 server 可以同时服务多个 client（多个内网机器、多个项目）。

---

## 环境要求

| 角色 | 要求 |
|---|---|
| 公网服务器 | 有公网 IP 的云服务器/主机，安装 **Java 8+**（推荐 11/17 等 LTS 版本） |
| 内网机器 | 普通电脑即可，安装 **Java 8+**（推荐 LTS 版本；或使用免 Java 的其他平台客户端） |
| 防火墙/安全组 | 服务器需放行：代理通信端口、后台端口、以及所有对外映射端口（见下文） |

---

## 目录结构

```
lanproxy-内网穿透/
├── proxy-server/          # 服务端源码
├── proxy-client/          # 客户端源码
├── proxy-common/          # 公共模块
├── proxy-protocol/        # 通信协议模块
├── distribution/          # ★ 已打包好的发布目录，直接用这个
│   ├── proxy-server-0.1/  #   服务端发布包（部署到公网服务器）
│   │   ├── bin/           #     启动脚本 startup.sh / startup.bat / stop.sh
│   │   ├── conf/          #     配置文件 config.properties、SSL证书 test.jks
│   │   ├── lib/           #     依赖 jar（已齐全，无需再装）
│   │   └── webpages/      #     Web 后台页面
│   └── proxy-client-0.1/  # 客户端发布包（部署到内网机器）
│       ├── bin/           #     启动脚本
│       ├── conf/          #     配置文件
│       └── lib/
└── README.md
```

> `distribution/` 里已经是编译好的完整发布包，**日常使用无需源码编译**，直接部署即可。

---

## 快速开始（5 分钟上手）

以「把家里电脑 `192.168.1.100:8080` 的网站暴露到公网」为例：

### 第 1 步：部署服务端（公网服务器）

把 `distribution/proxy-server-0.1` 整个目录上传到公网服务器，编辑 `conf/config.properties`（一般只需确认端口）：

```properties
# 代理通信端口（明文）
server.port=18080
# Web 后台端口
config.server.port=18082
# 后台登录密码，务必改掉默认值
config.admin.password=123
```

### 第 2 步：启动服务端

```bash
# Linux / Mac
cd proxy-server-0.1
./bin/startup.sh
```

Windows 服务器：双击 `proxy-server-0.1\bin\startup.bat`。

**放行防火墙/安全组端口**（云服务器在控制台安全组里加规则，本机在系统防火墙放行）：

| 端口 | 用途 |
|---|---|
| `18080` | 客户端连接（明文模式） |
| `18082` | Web 配置后台 |
| `8080` 等映射端口 | 每个对外映射的公网端口 |

### 第 3 步：Web 后台添加客户端和映射

浏览器打开 `http://服务器IP:18082`，用 `admin / 123`（你改过的密码）登录：

1. **添加客户端**：菜单「添加客户端」→ 填名称 → 点「随机生成」生成密钥 `clientKey` → **保存好这个密钥**；
2. **添加端口映射**：客户端列表点「新增」→ 填：
   - 代理名称：`我的网站`
   - 公网端口：`8080`
   - 后端IP端口：`192.168.1.100:8080`

### 第 4 步：配置客户端（内网机器）

把 `distribution/proxy-client-0.1` 复制到内网机器，编辑 `conf/config.properties`：

```properties
# 服务端地址（公网 IP 或域名）
server.host=1.2.3.4
# 服务端通信端口（明文填 18080；SSL 模式填 18081）
server.port=18080
# 第 3 步在后台生成的密钥
client.key=后台生成的clientKey
# 必须与服务端 server.ssl.enable 一致
ssl.enable=false
```

### 第 5 步：启动客户端，完成！

```bash
# Linux / Mac
cd proxy-client-0.1
./bin/startup.sh
```

Windows：双击 `proxy-client-0.1\bin\startup.bat`。

现在公网任意地方访问 **`http://1.2.3.4:8080`** 即可打开家里的网站。

---

## 服务端配置详解

文件：`proxy-server-0.1/conf/config.properties`

| 配置项 | 含义 | 示例 |
|---|---|---|
| `server.bind` | 代理服务监听地址，`0.0.0.0` 监听所有网卡 | `0.0.0.0` |
| `server.port` | **明文**通信端口（客户端 `ssl.enable=false` 时连这个） | `18080` |
| `server.ssl.enable` | 是否启用 SSL 加密（**客户端必须同步一致**） | `false` |
| `server.ssl.bind` | SSL 监听地址 | `0.0.0.0` |
| `server.ssl.port` | **SSL** 通信端口（客户端 `ssl.enable=true` 时连这个） | `18081` |
| `server.ssl.jksPath` | JKS 格式证书文件，相对 `conf/` 目录 | `test.jks` |
| `server.ssl.keyStorePassword` | 证书库密码 | `123456` |
| `server.ssl.keyManagerPassword` | 证书管理器密码（一般同 keyStorePassword） | `123456` |
| `server.ssl.needsClientAuth` | 是否双向认证，一般保持 `false` | `false` |
| `config.server.bind` | Web 后台监听地址 | `0.0.0.0` |
| `config.server.port` | **Web 后台端口**，浏览器访问 `http://IP:端口` | `18082` |
| `config.admin.username` | 后台登录用户名 | `admin` |
| `config.admin.password` | 后台登录密码（**生产环境务必改强密码**） | `123` |
| `config.data.path` | 配置数据存放目录，留空默认 `~/.lanproxy/` | 可选 |

> 配置数据（客户端、端口映射、流量统计）自动保存在 `~/.lanproxy/` 下的 `config.json` 和 `metrics.json`，重启不丢失。可用 `config.data.path` 指定其他目录。

---

## 客户端配置详解

文件：`proxy-client-0.1/conf/config.properties`

| 配置项 | 含义 | 示例 |
|---|---|---|
| `server.host` | 服务端公网 IP 或域名 | `1.2.3.4` |
| `server.port` | 连接端口：服务端明文模式填 `18080`，SSL 模式填 `18081` | `18080` |
| `client.key` | **客户端密钥，必须与后台添加客户端时生成的 clientKey 完全一致** | `f417a5...` |
| `ssl.enable` | 是否 SSL 连接，**必须与服务端 `server.ssl.enable` 一致** | `false` |
| `ssl.jksPath` | 证书文件（双向认证时需同时含私钥+证书和根 CA） | `test.jks` |
| `ssl.keyStorePassword` | 证书库密码 | `123456` |
| `ssl.keyManagerPassword` | 私钥密码，未配置默认同 keyStorePassword | `123456` |

> 每个客户端用不同的 `client.key`，服务端据此区分不同机器的端口映射。一个 key 对应一个客户端、可以挂多个映射。

---

## Web 后台操作

登录 `http://服务器IP:18082`（用户名/密码见服务端配置），左侧菜单：

| 菜单 | 作用 |
|---|---|
| 客户端管理 | 查看/删除客户端、查看其端口映射、添加映射 |
| 添加客户端 | 新建客户端：填「客户端名称」+「客户端密钥」（可点随机生成） |
| 配置管理 | 直接编辑 `config.json` 配置数据 |
| 数据统计 | 查看各端口流量与访问来源 |

**添加端口映射**（每个客户端下）：

| 字段 | 填写内容 |
|---|---|
| 代理名称 | 任意备注，如 `我的网站` |
| 公网端口 | 对外端口，如 `8080`（确保服务器未被占用） |
| 后端IP端口 | 内网服务地址，格式 `IP:端口`，如 `192.168.1.100:8080` |

> 一个公网端口只能映射一个内网服务；一台服务器端口有限，可以购买域名配合使用。

---

## 开启 SSL 加密（可选）

默认 `ssl.enable=false` 已能使用；需要加密隧道时，**两端必须同时开启**：

1. 服务端 `config.properties`：
   ```properties
   server.ssl.enable=true
   server.ssl.port=18081
   ```
2. 客户端 `config.properties`：
   ```properties
   ssl.enable=true
   server.port=18081
   ```
3. 两端都重启。生产环境请用 `proxy-server-0.1/scripts/generate-ssl-certs.sh` 生成自己的证书替换 `test.jks`。

---

## 从源码编译

```bash
mvn clean package
```

编译产物输出到 `distribution/` 目录（`proxy-server-0.1`、`proxy-client-0.1`），目录内 lib 已齐全，直接部署运行。

---

## 其他平台客户端（免装 Java）

不想装 Java 运行环境？使用 Go 版客户端：

- 源码：[github.com/ffay/lanproxy-go-client](https://github.com/ffay/lanproxy-go-client)
- 下载：[github.com/ffay/lanproxy-go-client/releases](https://github.com/ffay/lanproxy-go-client/releases)

**明文模式**（`-s` 服务端 IP，`-p` 端口，`-k` 密钥）：

```bash
# Linux 64 位
nohup ./client_linux_amd64 -s SERVER_IP -p 18080 -k CLIENT_KEY &

# Windows 64 位（命令行窗口）
./client_windows_amd64.exe -s SERVER_IP -p 18080 -k CLIENT_KEY

# Mac 64 位
nohup ./client_darwin_amd64 -s SERVER_IP -p 18080 -k CLIENT_KEY &
```

**SSL 模式**（加 `-ssl true`，端口改为 `18081`）：

```bash
nohup ./client_linux_amd64 -s SERVER_IP -p 18081 -k CLIENT_KEY -ssl true &
```

---

## 停止服务

- Linux / Mac：`./bin/stop.sh`
- Windows：关闭命令行窗口，或 `Ctrl+C`

---

## 常见问题

| 现象 | 排查方法 |
|---|---|
| 客户端日志报连接失败 | ① `server.host` 是否公网可达；② `server.port` 与服务端模式匹配（明文 18080 / SSL 18081）；③ 服务器防火墙/安全组是否放行；④ 两端 `ssl.enable` 是否一致 |
| 连上但访问不通 | ① 后台「后端IP端口」填的是**内网机器能访问到的地址**；② 公网映射端口是否被防火墙拦截；③ 目标服务本身是否正常 |
| 提示 key 不对 | 客户端 `client.key` 必须与后台该客户端生成的 `clientKey` **逐字符一致** |
| 改了配置没生效 | 修改 `config.properties` 后需重启对应进程 |
| 想改端口 | 服务端改 `server.port` / `server.ssl.port` 后，客户端 `server.port` 同步修改；后台和映射端口互不影响 |
| 80/443 只有一个 | 正常网站 80/443 端口全局唯一，一个公网端口只能给一个内网服务用 |
| 日志在哪 | `logs/stdout.log`（Linux/Mac 启动脚本自动生成） |
