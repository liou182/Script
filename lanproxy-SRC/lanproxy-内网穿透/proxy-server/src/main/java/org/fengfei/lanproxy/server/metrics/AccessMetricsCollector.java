package org.fengfei.lanproxy.server.metrics;

import java.net.InetSocketAddress;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.Iterator;
import java.util.List;
import java.util.Map;
import java.util.Map.Entry;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicLong;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import io.netty.channel.Channel;

/**
 * 访问审计统计收集器
 *
 * <p>以“来源IP + 端口”为维度记录代理服务器被访问的时间、次数、被拦截次数与流量，
 * 同时将每一次访问以结构化日志写入独立的访问日志（access.log），用于排查不安全的访问请求。</p>
 *
 * @author xiayy
 * @date 2024/08/19
 */
public class AccessMetricsCollector {

    private static final Logger accessLogger = LoggerFactory.getLogger("lanproxy.access");

    /** 最多记录的不同”来源IP + 端口”组合数量，防止恶意连接耗尽内存 */
    private static final int MAX_RECORDS = 10000;

    private static final Map<String, AccessStat> accessStats = new ConcurrentHashMap<String, AccessStat>();

    private static final AtomicLong totalAccess = new AtomicLong();

    private static final AtomicLong totalBlocked = new AtomicLong();

    private static final AtomicLong lastOverflowWarn = new AtomicLong(0);

    private AccessMetricsCollector() {
    }

    /**
     * 记录一次访问（未被拦截）
     *
     * @param channel 通道
     * @return 对应的访问统计对象，可能为 {@code null}
     */
    public static AccessStat recordAccess(Channel channel) {
        return record(channel, false);
    }

    /**
     * 记录一次被拦截的访问
     *
     * @param channel 通道
     * @return 对应的访问统计对象，可能为 {@code null}
     */
    public static AccessStat recordBlocked(Channel channel) {
        return record(channel, true);
    }

    private static AccessStat record(Channel channel, boolean blocked) {
        if (channel == null) {
            return null;
        }
        InetSocketAddress remote = (InetSocketAddress) channel.remoteAddress();
        InetSocketAddress local = (InetSocketAddress) channel.localAddress();
        if (remote == null || local == null) {
            return null;
        }

        return record(remoteAddress(remote), local.getPort(), blocked);
    }

    /**
     * 记录一次访问
     *
     * @param ip      来源IP
     * @param port    被访问的端口
     * @param blocked 是否被拦截
     * @return 对应的访问统计对象，可能为 {@code null}
     */
    public static AccessStat record(String ip, int port, boolean blocked) {
        if (ip == null) {
            return null;
        }

        String key = ip + ":" + port;
        long now = System.currentTimeMillis();
        AccessStat stat = accessStats.get(key);
        if (stat == null) {
            if (accessStats.size() >= MAX_RECORDS) {
                // 淘汰最近访问时间最早的条目，归档到文件后腾出槽位
                evictOldest();
            }

            AccessStat newStat = new AccessStat();
            newStat.setIp(ip);
            newStat.setPort(port);
            newStat.setFirstTime(now);
            AccessStat oldStat = accessStats.putIfAbsent(key, newStat);
            stat = oldStat != null ? oldStat : newStat;
        }

        long count;
        if (blocked) {
            count = stat.increaseBlockedCount(now);
            totalBlocked.incrementAndGet();
        } else {
            count = stat.increaseAccessCount(now);
        }
        totalAccess.incrementAndGet();

        accessLogger.info("ACCESS ip={} port={} time={} count={} blocked={}", ip, port, now, count, blocked);
        return stat;
    }

    /**
     * 淘汰最近访问时间最早的一条记录，腾出内存槽位。
     * 只在内存满（>=MAX_RECORDS）时调用，频率低，遍历开销可接受。
     * 被淘汰的历史访问已记录在 logs/access.log_日期.log 中，无需额外归档。
     */
    private static synchronized void evictOldest() {
        Entry<String, AccessStat> oldest = null;
        for (Entry<String, AccessStat> e : accessStats.entrySet()) {
            if (oldest == null || e.getValue().getLastTime() < oldest.getValue().getLastTime()) {
                oldest = e;
            }
        }
        if (oldest == null) return;
        AccessStat stat = oldest.getValue();
        accessStats.remove(oldest.getKey());
        accessLogger.info("ACCESS evicted ip={} port={} lastTime={}",
                stat.getIp(), stat.getPort(), stat.getLastTime());
    }

    /**
     * 累加某个连接读取的字节数
     *
     * @param stat  访问统计对象
     * @param bytes 字节数
     */
    public static void addReadBytes(AccessStat stat, long bytes) {
        if (stat != null) {
            stat.addReadBytes(bytes);
        }
    }

    /**
     * 累加某个连接写入的字节数
     *
     * @param stat  访问统计对象
     * @param bytes 字节数
     */
    public static void addWroteBytes(AccessStat stat, long bytes) {
        if (stat != null) {
            stat.addWroteBytes(bytes);
        }
    }

    /**
     * 获取所有访问统计数据，按访问次数倒序排列
     *
     * @return {@link List }<{@link AccessStat }>
     */
    public static List<AccessStat> getAllAccessStats() {
        List<AccessStat> list = new ArrayList<AccessStat>(accessStats.values());
        Collections.sort(list, new Comparator<AccessStat>() {

            @Override
            public int compare(AccessStat o1, AccessStat o2) {
                if (o1.getAccessCount() != o2.getAccessCount()) {
                    return o1.getAccessCount() > o2.getAccessCount() ? -1 : 1;
                }
                if (o1.getPort() != o2.getPort()) {
                    return o1.getPort() - o2.getPort();
                }
                return o1.getIp().compareTo(o2.getIp());
            }
        });
        return list;
    }

    public static long getTotalAccess() {
        return totalAccess.get();
    }

    public static long getTotalBlocked() {
        return totalBlocked.get();
    }

    /** 清空所有访问记录和计数器 */
    public static void reset() {
        accessStats.clear();
        totalAccess.set(0);
        totalBlocked.set(0);
    }

    /** 从持久化数据恢复一条访问记录 */
    public static void restore(AccessStat stat) {
        if (stat == null || stat.getIp() == null) return;
        String key = stat.getIp() + ":" + stat.getPort();
        accessStats.put(key, stat);
    }

    /** 从持久化数据恢复总访问数 */
    public static void setTotalAccess(long v) {
        totalAccess.set(v);
    }

    /** 从持久化数据恢复总拦截数 */
    public static void setTotalBlocked(long v) {
        totalBlocked.set(v);
    }

    /**
     * 解析socket地址中的主机地址，避免触发反向DNS解析
     *
     * @param address socket地址
     * @return {@link String }
     */
    public static String remoteAddress(InetSocketAddress address) {
        if (address == null) {
            return null;
        }
        if (address.getAddress() != null) {
            return address.getAddress().getHostAddress();
        }
        return address.getHostString();
    }

}
