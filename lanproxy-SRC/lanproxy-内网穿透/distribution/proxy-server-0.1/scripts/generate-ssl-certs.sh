#!/bin/bash
# ============================================================
# lanproxy SSL 双向认证证书生成脚本
#
# 前置条件:
#   - 已安装 JDK 8+ (需要 keytool 命令)
#   - 在 Linux / macOS / Git Bash 下运行
#
# ------------------------------------------------------------
# 用法
# ------------------------------------------------------------
#
#   方式一: 直接用默认值跑 (仅测试/内网用, 不要上生产)
#       ./generate-ssl-certs.sh
#
#   方式二: 通过环境变量自定义 (推荐)
#       SERVER_IP=47.121.176.145 \
#       SERVER_DNS=proxy.example.com \
#       CA_PASS='my-ca-password' \
#       SERVER_PASS='my-server-pass' \
#       CLIENT_PASS='my-client-pass' \
#       OUT_DIR=./certs \
#       ./generate-ssl-certs.sh
#
#   方式三: 服务端既有 IP 又有多个域名时, SERVER_DNS 用逗号分隔
#       SERVER_IP=47.121.176.145 \
#       SERVER_DNS=proxy.example.com,www.example.com \
#       ./generate-ssl-certs.sh
#
# ------------------------------------------------------------
# 环境变量说明
# ------------------------------------------------------------
#   SERVER_IP      服务端公网 IP (至少和 SERVER_DNS 填一个)
#   SERVER_DNS     服务端域名, 多个用逗号分隔
#   CA_PASS        根 CA keystore 密码 (默认 changeit)
#   SERVER_PASS    服务端 server.jks 密码 (默认 serverpass)
#   CLIENT_PASS    客户端 client.jks 密码 (默认 clientpass)
#   OUT_DIR        产物输出目录 (默认 ./certs)
#
# ------------------------------------------------------------
# 产物 (都在 OUT_DIR 下)
# ------------------------------------------------------------
#   ca.jks         根 CA 证书库 —— 务必妥善保管, 不要分发!
#                  以后给新客户端签发证书还要用它
#   ca.cer         根 CA 证书 (PEM 文本, 备查)
#   server.jks     服务端证书库 -> 拷到 proxy-server-0.1/conf/
#   client.jks     客户端证书库 -> 拷到 proxy-client-0.1/conf/
#
# ------------------------------------------------------------
# 部署步骤
# ------------------------------------------------------------
#   1) 把 server.jks 拷到 proxy-server-0.1/conf/
#   2) 把 client.jks 拷到 proxy-client-0.1/conf/
#   3) 修改服务端 conf/config.properties:
#        server.ssl.enable=true
#        server.ssl.needsClientAuth=true
#        server.ssl.jksPath=server.jks
#        server.ssl.keyStorePassword=<SERVER_PASS>
#        server.ssl.keyManagerPassword=<SERVER_PASS>
#   4) 修改客户端 conf/config.properties:
#        ssl.enable=true
#        server.port=4993
#        ssl.jksPath=client.jks
#        ssl.keyStorePassword=<CLIENT_PASS>
#        ssl.keyManagerPassword=<CLIENT_PASS>
#   5) 重启 server 和 client
#
# ------------------------------------------------------------
# 常见问题
# ------------------------------------------------------------
#   - SSLHandshakeException: certificate_unknown
#       客户端没出示证书, 或服务端 server.jks 里没导入根 CA
#   - SSLHandshakeException: No subject alternative names matching ...
#       server 证书的 SAN 没填对服务端 IP/域名, 重新跑脚本并改 SERVER_IP/SERVER_DNS
#   - UnrecoverableKeyException
#       keyStorePassword / keyManagerPassword 填错
# ============================================================

set -e

# ---------- 可配置项(环境变量覆盖) ----------
CA_PASS="${CA_PASS:-changeit}"
SERVER_PASS="${SERVER_PASS:-serverpass}"
CLIENT_PASS="${CLIENT_PASS:-clientpass}"

# 服务端公网 IP 和域名(至少填一个;多个用逗号分隔,见 keytool -ext SAN 语法)
SERVER_IP="${SERVER_IP:-47.121.176.145}"
SERVER_DNS="${SERVER_DNS:-}"

# 输出目录
OUT_DIR="${OUT_DIR:-./certs}"

# 证书有效期(天)
DAYS_CA=3650
DAYS_CERT=825

# ---------- 拼接 SAN ----------
SAN_PARTS=""
if [ -n "$SERVER_IP" ]; then
    SAN_PARTS="IP:$SERVER_IP"
fi
if [ -n "$SERVER_DNS" ]; then
    if [ -n "$SAN_PARTS" ]; then
        SAN_PARTS="$SAN_PARTS,DNS:$SERVER_DNS"
    else
        SAN_PARTS="DNS:$SERVER_DNS"
    fi
fi
if [ -z "$SAN_PARTS" ]; then
    echo "[ERROR] 必须至少设置 SERVER_IP 或 SERVER_DNS 之一"
    exit 1
fi

CN_SERVER="${SERVER_DNS:-$SERVER_IP}"

mkdir -p "$OUT_DIR"
cd "$OUT_DIR"

echo "============================================================"
echo " 输出目录: $(pwd)"
echo " 服务端 SAN: $SAN_PARTS"
echo "============================================================"

# ---------- 1. 根 CA ----------
if [ ! -f ca.jks ]; then
    echo "[1/8] 生成根 CA (ca.jks)..."
    keytool -genkeypair -alias lanproxy-ca -keyalg RSA -keysize 2048 \
        -validity $DAYS_CA \
        -dname "CN=lanproxy Root CA, OU=Ops, O=lanproxy, L=City, ST=State, C=CN" \
        -keystore ca.jks -storepass "$CA_PASS" -keypass "$CA_PASS" \
        -ext bc:c
else
    echo "[1/8] ca.jks 已存在,跳过根 CA 生成"
fi

keytool -exportcert -alias lanproxy-ca -keystore ca.jks -storepass "$CA_PASS" \
    -rfc -file ca.cer

# ---------- 2. 服务端证书 ----------
echo "[2/8] 生成服务端密钥对 (server.jks)..."
rm -f server.jks
keytool -genkeypair -alias lanproxy-server -keyalg RSA -keysize 2048 \
    -validity $DAYS_CERT \
    -dname "CN=$CN_SERVER, OU=Ops, O=lanproxy, L=City, ST=State, C=CN" \
    -keystore server.jks -storepass "$SERVER_PASS" -keypass "$SERVER_PASS" \
    -ext "SAN=$SAN_PARTS"

echo "[3/8] 导出服务端 CSR..."
keytool -certreq -alias lanproxy-server -keystore server.jks -storepass "$SERVER_PASS" \
    -file server.csr

echo "[4/8] 用根 CA 签发服务端证书..."
keytool -gencert -alias lanproxy-ca -keystore ca.jks -storepass "$CA_PASS" \
    -infile server.csr -outfile server.cer -validity $DAYS_CERT \
    -ext "EKU=serverAuth,clientAuth" \
    -ext "SAN=$SAN_PARTS"

echo "[5/8] 导入根 CA 到 server.jks..."
keytool -importcert -alias lanproxy-ca -keystore server.jks -storepass "$SERVER_PASS" \
    -file ca.cer -noprompt

echo "       导入签发后的服务端证书..."
keytool -importcert -alias lanproxy-server -keystore server.jks -storepass "$SERVER_PASS" \
    -file server.cer

# ---------- 3. 客户端证书 ----------
echo "[6/8] 生成客户端密钥对 (client.jks)..."
rm -f client.jks
keytool -genkeypair -alias lanproxy-client -keyalg RSA -keysize 2048 \
    -validity $DAYS_CERT \
    -dname "CN=lanproxy-client, OU=Ops, O=lanproxy, L=City, ST=State, C=CN" \
    -keystore client.jks -storepass "$CLIENT_PASS" -keypass "$CLIENT_PASS"

keytool -certreq -alias lanproxy-client -keystore client.jks -storepass "$CLIENT_PASS" \
    -file client.csr

echo "[7/8] 用根 CA 签发客户端证书..."
keytool -gencert -alias lanproxy-ca -keystore ca.jks -storepass "$CA_PASS" \
    -infile client.csr -outfile client.cer -validity $DAYS_CERT \
    -ext "EKU=clientAuth,serverAuth"

keytool -importcert -alias lanproxy-ca -keystore client.jks -storepass "$CLIENT_PASS" \
    -file ca.cer -noprompt

keytool -importcert -alias lanproxy-client -keystore client.jks -storepass "$CLIENT_PASS" \
    -file client.cer

echo "[8/8] 清理临时文件..."
rm -f server.csr client.csr

echo ""
echo "============================================================"
echo " 完成! 产物清单:"
ls -1
echo "============================================================"
echo ""
echo " 部署步骤:"
echo "   1) 把 server.jks 拷到 proxy-server-0.1/conf/"
echo "   2) 把 client.jks 拷到 proxy-client-0.1/conf/"
echo "   3) 服务端 conf/config.properties:"
echo "        server.ssl.enable=true"
echo "        server.ssl.needsClientAuth=true"
echo "        server.ssl.jksPath=server.jks"
echo "        server.ssl.keyStorePassword=$SERVER_PASS"
echo "        server.ssl.keyManagerPassword=$SERVER_PASS"
echo "   4) 客户端 conf/config.properties:"
echo "        ssl.enable=true"
echo "        server.port=4993"
echo "        ssl.jksPath=client.jks"
echo "        ssl.keyStorePassword=$CLIENT_PASS"
echo "        ssl.keyManagerPassword=$CLIENT_PASS"
echo ""
echo " 注意: ca.jks / ca.cer 请妥善保管,不要分发,以后签新客户端证书还要用。"
