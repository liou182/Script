package org.fengfei.lanproxy.server.metrics;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

import org.fengfei.lanproxy.common.JsonUtil;
import org.fengfei.lanproxy.server.config.ProxyConfig;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import com.google.gson.reflect.TypeToken;

/**
 * 统计数据持久化：把端口流量和访问记录定时落到 JSON 文件，重启后自动恢复。
 *
 * 文件位置：{config.data.path}/metrics.json（和 config.json 同目录）
 * 保存策略：启动时加载 → 每 30 秒自动保存一次 → JVM 关闭时强制保存一次。
 *
 * @author doubao
 */
public class MetricsStore {

    private static final Logger logger = LoggerFactory.getLogger(MetricsStore.class);

    private static final long SAVE_INTERVAL_SECONDS = 30;

    private static final File STORE_FILE = new File(
            new File(ProxyConfig.CONFIG_FILE).getParentFile(), "metrics.json");

    private static ScheduledExecutorService scheduler;

    /** 可序列化的持久化结构 */
    public static class PersistedData {
        public List<PortMetric> ports = new ArrayList<PortMetric>();
        public List<AccessStat> accesses = new ArrayList<AccessStat>();
        public long totalAccess;
        public long totalBlocked;
    }

    public static class PortMetric {
        public int port;
        public long readBytes;
        public long wroteBytes;
        public long readMsgs;
        public long wroteMsgs;
    }

    /** 启动时加载历史数据，并启动定时保存任务 */
    public static synchronized void init() {
        load();
        startScheduler();
        Runtime.getRuntime().addShutdownHook(new Thread(new Runnable() {
            @Override
            public void run() {
                save();
            }
        }, "metrics-store-shutdown"));
        logger.info("metrics store initialized, file: {}", STORE_FILE.getAbsolutePath());
    }

    /** 从 metrics.json 恢复内存数据 */
    private static void load() {
        if (!STORE_FILE.exists()) {
            return;
        }
        try {
            byte[] buf = Files.readAllBytes(STORE_FILE.toPath());
            String json = new String(buf, StandardCharsets.UTF_8);
            PersistedData data = JsonUtil.json2object(json, new TypeToken<PersistedData>() {});
            if (data == null) return;

            // 恢复端口流量
            if (data.ports != null) {
                for (PortMetric pm : data.ports) {
                    MetricsCollector c = MetricsCollector.getCollector(pm.port);
                    c.incrementReadBytes(pm.readBytes);
                    c.incrementWroteBytes(pm.wroteBytes);
                    c.incrementReadMsgs(pm.readMsgs);
                    c.incrementWroteMsgs(pm.wroteMsgs);
                }
            }

            // 恢复访问记录（lan 是运行时字段，不持久化，清空避免脏数据）
            if (data.accesses != null) {
                for (AccessStat as : data.accesses) {
                    as.setLan(null);
                    AccessMetricsCollector.restore(as);
                }
            }

            if (data.totalAccess > 0) AccessMetricsCollector.setTotalAccess(data.totalAccess);
            if (data.totalBlocked > 0) AccessMetricsCollector.setTotalBlocked(data.totalBlocked);

            logger.info("metrics restored: {} ports, {} access records",
                    data.ports == null ? 0 : data.ports.size(),
                    data.accesses == null ? 0 : data.accesses.size());
        } catch (Exception e) {
            logger.warn("load metrics.json failed, start with empty metrics: {}", e.getMessage());
        }
    }

    /** 把当前内存数据写入 metrics.json（先写临时文件再原子替换，避免写一半崩溃损坏文件） */
    public static synchronized void save() {
        File tmp = null;
        try {
            PersistedData data = new PersistedData();

            // 端口流量（channels 是实时连接数，不持久化）
            List<Metrics> portMetrics = MetricsCollector.getAllMetrics();
            for (Metrics m : portMetrics) {
                PortMetric pm = new PortMetric();
                pm.port = m.getPort();
                pm.readBytes = m.getReadBytes();
                pm.wroteBytes = m.getWroteBytes();
                pm.readMsgs = m.getReadMsgs();
                pm.wroteMsgs = m.getWroteMsgs();
                data.ports.add(pm);
            }

            // 访问记录（lan 是运行时字段，不持久化；先备份→清空→序列化→恢复，避免影响内存中的对象）
            List<AccessStat> accesses = AccessMetricsCollector.getAllAccessStats();
            String[] savedLan = new String[accesses.size()];
            for (int i = 0; i < accesses.size(); i++) {
                savedLan[i] = accesses.get(i).getLan();
                accesses.get(i).setLan(null);
            }
            data.accesses = accesses;
            data.totalAccess = AccessMetricsCollector.getTotalAccess();
            data.totalBlocked = AccessMetricsCollector.getTotalBlocked();

            String json = JsonUtil.object2json(data);

            // 恢复 lan 字段，避免后续请求拿到脏数据
            for (int i = 0; i < accesses.size(); i++) {
                accesses.get(i).setLan(savedLan[i]);
            }
            tmp = new File(STORE_FILE.getParentFile(), "metrics.json.tmp");
            try (FileOutputStream out = new FileOutputStream(tmp)) {
                out.write(json.getBytes(StandardCharsets.UTF_8));
                out.flush();
            }
            // 原子替换
            Files.move(tmp.toPath(), STORE_FILE.toPath(),
                    java.nio.file.StandardCopyOption.REPLACE_EXISTING,
                    java.nio.file.StandardCopyOption.ATOMIC_MOVE);
        } catch (Exception e) {
            logger.warn("save metrics.json failed: {}", e.getMessage());
            if (tmp != null && tmp.exists()) {
                tmp.delete();
            }
        }
    }

    private static void startScheduler() {
        scheduler = Executors.newSingleThreadScheduledExecutor();
        scheduler.scheduleWithFixedDelay(new Runnable() {
            @Override
            public void run() {
                save();
            }
        }, SAVE_INTERVAL_SECONDS, SAVE_INTERVAL_SECONDS, TimeUnit.SECONDS);
    }
}
