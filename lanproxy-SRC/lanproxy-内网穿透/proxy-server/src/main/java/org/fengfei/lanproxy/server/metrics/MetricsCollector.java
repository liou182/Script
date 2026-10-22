package org.fengfei.lanproxy.server.metrics;

import java.util.ArrayList;
import java.util.Iterator;
import java.util.List;
import java.util.Map;
import java.util.Map.Entry;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;

/**
 * 指标收集器
 *
 * @author xiayy
 * @date 2024/08/19
 */
public class MetricsCollector {

    private static final Map<Integer, MetricsCollector> metricsCollectors = new ConcurrentHashMap<Integer, MetricsCollector>();

    private Integer port;

    private final AtomicLong readBytes = new AtomicLong();

    private final AtomicLong wroteBytes = new AtomicLong();

    private final AtomicLong readMsgs = new AtomicLong();

    private final AtomicLong wroteMsgs = new AtomicLong();

    private final AtomicInteger channels = new AtomicInteger();

    private MetricsCollector() {
    }

    public static MetricsCollector getCollector(Integer port) {
        MetricsCollector collector = metricsCollectors.get(port);
        if (collector == null) {
            synchronized (metricsCollectors) {
                collector = metricsCollectors.get(port);
                if (collector == null) {
                    collector = new MetricsCollector();
                    collector.setPort(port);
                    metricsCollectors.put(port, collector);
                }
            }
        }

        return collector;
    }

    public static List<Metrics> getAndResetAllMetrics() {
        List<Metrics> allMetrics = new ArrayList<Metrics>();
        for (Entry<Integer, MetricsCollector> integerMetricsCollectorEntry : metricsCollectors.entrySet()) {
            allMetrics.add(integerMetricsCollectorEntry.getValue().getAndResetMetrics());
        }

        return allMetrics;
    }

    public static List<Metrics> getAllMetrics() {
        List<Metrics> allMetrics = new ArrayList<Metrics>();
        for (Entry<Integer, MetricsCollector> integerMetricsCollectorEntry : metricsCollectors.entrySet()) {
            allMetrics.add(integerMetricsCollectorEntry.getValue().getMetrics());
        }

        return allMetrics;
    }

    /** 清空所有端口的累计流量计数；同时移除无活跃连接且流量为0的端口条目 */
    public static void resetAll() {
        Iterator<Entry<Integer, MetricsCollector>> it = metricsCollectors.entrySet().iterator();
        while (it.hasNext()) {
            Entry<Integer, MetricsCollector> e = it.next();
            MetricsCollector c = e.getValue();
            c.readBytes.set(0);
            c.wroteBytes.set(0);
            c.readMsgs.set(0);
            c.wroteMsgs.set(0);
            if (c.channels.get() == 0) {
                it.remove();
            }
        }
    }

    public Metrics getAndResetMetrics() {
        Metrics metrics = new Metrics();
        metrics.setChannels(channels.get());
        metrics.setPort(port);
        metrics.setReadBytes(readBytes.getAndSet(0));
        metrics.setWroteBytes(wroteBytes.getAndSet(0));
        metrics.setTimestamp(System.currentTimeMillis());
        metrics.setReadMsgs(readMsgs.getAndSet(0));
        metrics.setWroteMsgs(wroteMsgs.getAndSet(0));

        return metrics;
    }

    public Metrics getMetrics() {
        Metrics metrics = new Metrics();
        metrics.setChannels(channels.get());
        metrics.setPort(port);
        metrics.setReadBytes(readBytes.get());
        metrics.setWroteBytes(wroteBytes.get());
        metrics.setTimestamp(System.currentTimeMillis());
        metrics.setReadMsgs(readMsgs.get());
        metrics.setWroteMsgs(wroteMsgs.get());

        return metrics;
    }

    public void incrementReadBytes(long bytes) {
        readBytes.addAndGet(bytes);
    }

    public void incrementWroteBytes(long bytes) {
        wroteBytes.addAndGet(bytes);
    }

    public void incrementReadMsgs(long msgs) {
        readMsgs.addAndGet(msgs);
    }

    public void incrementWroteMsgs(long msgs) {
        wroteMsgs.addAndGet(msgs);
    }

    public AtomicInteger getChannels() {
        return channels;
    }

    public Integer getPort() {
        return port;
    }

    public void setPort(Integer port) {
        this.port = port;
    }

}