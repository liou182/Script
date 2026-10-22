package org.fengfei.lanproxy.server.config.web.routes;

import java.nio.charset.Charset;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Iterator;
import java.util.List;
import java.util.Map;
import java.util.Map.Entry;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;

import org.fengfei.lanproxy.common.Config;
import org.fengfei.lanproxy.common.JsonUtil;
import org.fengfei.lanproxy.server.ProxyChannelManager;
import org.fengfei.lanproxy.server.config.ProxyConfig;
import org.fengfei.lanproxy.server.config.ProxyConfig.Client;
import org.fengfei.lanproxy.server.config.web.ApiRoute;
import org.fengfei.lanproxy.server.config.web.RequestHandler;
import org.fengfei.lanproxy.server.config.web.RequestMiddleware;
import org.fengfei.lanproxy.server.config.web.ResponseInfo;
import org.fengfei.lanproxy.server.config.web.exception.ContextException;
import org.fengfei.lanproxy.server.metrics.AccessMetricsCollector;
import org.fengfei.lanproxy.server.metrics.MetricsCollector;
import org.fengfei.lanproxy.server.metrics.MetricsStore;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import com.google.gson.reflect.TypeToken;

import io.netty.channel.Channel;
import io.netty.handler.codec.http.FullHttpRequest;
import io.netty.handler.codec.http.HttpHeaders;

/**
 * 接口实现
 *
 * @author fengfei
 *
 */
public class RouteConfig {

    protected static final String AUTH_COOKIE_KEY = "token";

    private static Logger logger = LoggerFactory.getLogger(RouteConfig.class);

    /** 管理员不能同时在多个地方登录 */
    private static volatile String token;

    /** 登录失败次数上限 */
    private static final int LOGIN_MAX_FAILURES = 5;

    /** 登录失败统计窗口 */
    private static final long LOGIN_FAILURE_WINDOW_MS = 5 * 60 * 1000L;

    /** 达到失败上限后的锁定时长 */
    private static final long LOGIN_LOCK_MS = 5 * 60 * 1000L;

    /** 登录失败统计上限，防止恶意请求耗尽内存 */
    private static final int LOGIN_FAILURE_MAX_RECORDS = 10000;

    /**
     * 登录失败统计，value为 long[]{失败次数, 窗口开始时间, 锁定截止时间}
     */
    private static final Map<String, long[]> loginFailureStats = new ConcurrentHashMap<String, long[]>();

    public static void init() {

        ApiRoute.addMiddleware(new RequestMiddleware() {

            @Override
            public void preRequest(FullHttpRequest request) {
                String cookieHeader = request.headers().get(HttpHeaders.Names.COOKIE);
                boolean authenticated = false;
                if (cookieHeader != null) {
                    String[] cookies = cookieHeader.split(";");
                    for (String cookie : cookies) {
                        String[] cookieArr = cookie.split("=");
                        if (AUTH_COOKIE_KEY.equals(cookieArr[0].trim())) {
                            if (cookieArr.length == 2 && safeEquals(cookieArr[1], token)) {
                                authenticated = true;
                            }
                        }
                    }
                }

                String auth = request.headers().get(HttpHeaders.Names.AUTHORIZATION);
                if (!authenticated && auth != null) {
                    String[] authArr = auth.split(" ");
                    if (authArr.length == 2
                            && safeEquals(authArr[0], ProxyConfig.getInstance().getConfigAdminUsername())
                            && safeEquals(authArr[1], ProxyConfig.getInstance().getConfigAdminPassword())) {
                        authenticated = true;
                    }
                }

                if (!request.getUri().equals("/login") && !authenticated) {
                    throw new ContextException(ResponseInfo.CODE_UNAUTHORIZED);
                }

                logger.info("handle request for api {}", request.getUri());
            }
        });

        // 获取配置详细信息
        ApiRoute.addRoute("/config/detail", new RequestHandler() {

            @Override
            public ResponseInfo request(FullHttpRequest request) {
                List<Client> clients = ProxyConfig.getInstance().getClients();
                for (Client client : clients) {
                    Channel channel = ProxyChannelManager.getCmdChannel(client.getClientKey());
                    if (channel != null) {
                        client.setStatus(1);// online
                    } else {
                        client.setStatus(0);// offline
                    }
                }
                return ResponseInfo.build(ProxyConfig.getInstance().getClients());
            }
        });

        // 更新配置
        ApiRoute.addRoute("/config/update", new RequestHandler() {

            @Override
            public ResponseInfo request(FullHttpRequest request) {
                byte[] buf = new byte[request.content().readableBytes()];
                request.content().readBytes(buf);
                String config = new String(buf, Charset.forName("UTF-8"));
                List<Client> clients = JsonUtil.json2object(config, new TypeToken<List<Client>>() {
                });
                if (clients == null) {
                    return ResponseInfo.build(ResponseInfo.CODE_INVALID_PARAMS, "Error json config");
                }

                try {
                    ProxyConfig.getInstance().update(config);
                } catch (Exception ex) {
                    logger.error("config update error", ex);
                    return ResponseInfo.build(ResponseInfo.CODE_INVALID_PARAMS, ex.getMessage());
                }

                return ResponseInfo.build(ResponseInfo.CODE_OK, "success");
            }
        });

        ApiRoute.addRoute("/login", new RequestHandler() {

            @Override
            public ResponseInfo request(FullHttpRequest request) {
                String ip = remoteIp(request);
                if (isLoginLocked(ip)) {
                    logger.warn("login locked due to too many failed attempts, ip {}", ip);
                    return ResponseInfo.build(ResponseInfo.CODE_UNAUTHORIZED,
                            "Too many login attempts, please try again later");
                }

                byte[] buf = new byte[request.content().readableBytes()];
                request.content().readBytes(buf);
                String config = new String(buf, StandardCharsets.UTF_8);
                Map<String, String> loginParams = JsonUtil.json2object(config, new TypeToken<Map<String, String>>() {
                });
                if (loginParams == null) {
                    return ResponseInfo.build(ResponseInfo.CODE_INVALID_PARAMS, "Error login info");
                }

                String username = loginParams.get("username");
                String password = loginParams.get("password");
                if (username == null || password == null) {
                    return ResponseInfo.build(ResponseInfo.CODE_INVALID_PARAMS, "Error username or password");
                }

                if (safeEquals(username, ProxyConfig.getInstance().getConfigAdminUsername())
                        && safeEquals(password, ProxyConfig.getInstance().getConfigAdminPassword())) {
                    onLoginSuccess(ip);
                    token = UUID.randomUUID().toString().replace("-", "");
                    return ResponseInfo.build(token);
                }

                onLoginFailure(ip);
                logger.warn("login failed, ip {}", ip);
                return ResponseInfo.build(ResponseInfo.CODE_INVALID_PARAMS, "Error username or password");
            }
        });

        ApiRoute.addRoute("/logout", new RequestHandler() {

            @Override
            public ResponseInfo request(FullHttpRequest request) {
                token = null;
                return ResponseInfo.build(ResponseInfo.CODE_OK, "success");
            }
        });

        ApiRoute.addRoute("/metrics/get", new RequestHandler() {

            @Override
            public ResponseInfo request(FullHttpRequest request) {
                return ResponseInfo.build(MetricsCollector.getAllMetrics());
            }
        });

        // 访问来源审计统计（来源IP对各端口的访问时间、次数、拦截次数与流量）
        ApiRoute.addRoute("/metrics/access", new RequestHandler() {

            @Override
            public ResponseInfo request(FullHttpRequest request) {
                List<org.fengfei.lanproxy.server.metrics.AccessStat> list =
                        AccessMetricsCollector.getAllAccessStats();
                org.fengfei.lanproxy.server.config.ProxyConfig cfg =
                        org.fengfei.lanproxy.server.config.ProxyConfig.getInstance();
                Integer serverPort = cfg.getServerPort();
                Integer configPort = cfg.getConfigServerPort();
                Integer sslPort = Config.getInstance().getIntValue("server.ssl.port", 0);
                for (org.fengfei.lanproxy.server.metrics.AccessStat s : list) {
                    int p = s.getPort();
                    if (serverPort != null && p == serverPort) {
                        s.setLan("【客户端连接端口】");
                        s.setClientName("LanProxy_server");
                    } else if (sslPort != null && sslPort > 0 && p == sslPort) {
                        s.setLan("【客户端SSL连接端口】");
                        s.setClientName("LanProxy_server");
                    } else if (configPort != null && p == configPort) {
                        s.setLan("【Web管理后台】");
                        s.setClientName("LanProxy_server");
                    } else {
                        s.setLan(cfg.getLanInfo(p));
                        // 反查客户端名称和代理名称
                        fillMappingInfo(cfg, p, s);
                    }
                    // IP 归属地（内网IP/本机IP不显示）
                    s.setRegion(org.fengfei.lanproxy.server.metrics.IpRegionUtil.getRegion(s.getIp()));
                }
                return ResponseInfo.build(list);
            }
        });

        // 清空端口流量统计（不清访问记录）
        ApiRoute.addRoute("/metrics/reset/ports", new RequestHandler() {
            @Override
            public ResponseInfo request(FullHttpRequest request) {
                MetricsCollector.resetAll();
                MetricsStore.save();
                return ResponseInfo.build(ResponseInfo.CODE_OK, "port metrics cleared");
            }
        });

        // 清空访问来源记录（不清端口流量）
        ApiRoute.addRoute("/metrics/reset/access", new RequestHandler() {
            @Override
            public ResponseInfo request(FullHttpRequest request) {
                AccessMetricsCollector.reset();
                MetricsStore.save();
                return ResponseInfo.build(ResponseInfo.CODE_OK, "access stats cleared");
            }
        });
    }

    /**
     * 获取请求的真实来源IP（由服务端在{@link org.fengfei.lanproxy.server.config.web.HttpRequestHandler}
     * 中写入，客户端无法伪造）
     *
     * @param request 请求
     * @return {@link String }
     */
    private static String remoteIp(FullHttpRequest request) {
        String ip = request.headers().get(
                org.fengfei.lanproxy.server.config.web.HttpRequestHandler.REMOTE_IP_HEADER);
        return ip == null ? "" : ip;
    }

    /** 根据端口反查客户端名称和代理名称，填充到 AccessStat */
    private static void fillMappingInfo(org.fengfei.lanproxy.server.config.ProxyConfig cfg,
                                        int port,
                                        org.fengfei.lanproxy.server.metrics.AccessStat s) {
        for (org.fengfei.lanproxy.server.config.ProxyConfig.Client c : cfg.getClients()) {
            if (c.getProxyMappings() == null) continue;
            for (org.fengfei.lanproxy.server.config.ProxyConfig.ClientProxyMapping m : c.getProxyMappings()) {
                if (m.getInetPort() != null && m.getInetPort() == port) {
                    s.setClientName(c.getName());
                    s.setMappingName(m.getName());
                    return;
                }
            }
        }
        s.setClientName("-");
        s.setMappingName("-");
    }

    /**
     * 常量时间字符串比较，避免通过响应时间差异推测口令
     *
     * @param a 字符串a
     * @param b 字符串b
     * @return boolean
     */
    private static boolean safeEquals(String a, String b) {
        if (a == null || b == null) {
            return false;
        }
        return MessageDigest.isEqual(a.getBytes(StandardCharsets.UTF_8), b.getBytes(StandardCharsets.UTF_8));
    }

    private static boolean isLoginLocked(String ip) {
        long[] stat = loginFailureStats.get(ip);
        return stat != null && stat[2] > System.currentTimeMillis();
    }

    private static void onLoginSuccess(String ip) {
        if (ip != null && !ip.isEmpty()) {
            loginFailureStats.remove(ip);
        }
    }

    private static void onLoginFailure(String ip) {
        if (ip == null || ip.isEmpty()) {
            return;
        }

        long now = System.currentTimeMillis();
        long[] stat = loginFailureStats.get(ip);
        if (stat == null) {
            long[] newStat = new long[] { 0, now, 0 };
            long[] oldStat = loginFailureStats.putIfAbsent(ip, newStat);
            stat = oldStat != null ? oldStat : newStat;
        }

        synchronized (stat) {
            if (stat[2] > now) {
                // 已处于锁定状态
                return;
            }
            if (now - stat[1] > LOGIN_FAILURE_WINDOW_MS) {
                stat[0] = 0;
                stat[1] = now;
            }
            stat[0]++;
            if (stat[0] >= LOGIN_MAX_FAILURES) {
                stat[2] = now + LOGIN_LOCK_MS;
                stat[0] = 0;
                logger.warn("login locked, ip {}", ip);
            }
        }

        // 记录一次被拦截的后台访问，便于安全审计
        AccessMetricsCollector.record(ip, ProxyConfig.getInstance().getConfigServerPort(), true);
        cleanLoginFailureStats(now);
    }

    private static void cleanLoginFailureStats(long now) {
        if (loginFailureStats.size() <= LOGIN_FAILURE_MAX_RECORDS) {
            return;
        }
        Iterator<Entry<String, long[]>> ite = loginFailureStats.entrySet().iterator();
        while (ite.hasNext()) {
            Entry<String, long[]> entry = ite.next();
            long[] stat = entry.getValue();
            boolean stale;
            synchronized (stat) {
                stale = stat[2] <= now && now - stat[1] > LOGIN_FAILURE_WINDOW_MS;
            }
            if (stale) {
                ite.remove();
            }
        }
    }

}
