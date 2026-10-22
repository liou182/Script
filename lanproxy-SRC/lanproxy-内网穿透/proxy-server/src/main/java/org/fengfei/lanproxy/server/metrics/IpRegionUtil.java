package org.fengfei.lanproxy.server.metrics;

import org.lionsoul.ip2region.xdb.Searcher;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.io.InputStream;

/**
 * IP归属地查询工具，基于 ip2region.xdb 离线库。
 *
 * xdb 文件放在 classpath 根目录（ip2region.xdb），启动时全量加载到内存，
 * 查询为内存二分查找，微秒级，无需联网。
 */
public class IpRegionUtil {

    private static final Logger logger = LoggerFactory.getLogger(IpRegionUtil.class);

    private static Searcher searcher = null;

    static {
        init();
    }

    private static void init() {
        InputStream is = null;
        try {
            is = IpRegionUtil.class.getResourceAsStream("/ip2region.xdb");
            if (is == null) {
                logger.warn("ip2region.xdb not found in classpath, IP region lookup disabled");
                return;
            }
            byte[] cBuff = readAll(is);
            searcher = Searcher.newWithBuffer(cBuff);
            logger.info("ip2region.xdb loaded, size={}", cBuff.length);
        } catch (Exception e) {
            logger.warn("load ip2region.xdb failed: {}", e.getMessage());
        }
    }

    private static byte[] readAll(InputStream is) throws Exception {
        java.io.ByteArrayOutputStream bos = new java.io.ByteArrayOutputStream();
        byte[] buf = new byte[8192];
        int n;
        while ((n = is.read(buf)) != -1) bos.write(buf, 0, n);
        is.close();
        return bos.toByteArray();
    }

    /**
     * 查询 IP 归属地，返回简短的"省份 城市 ISP"格式。
     */
    public static String getRegion(String ip) {
        if (searcher == null || ip == null || ip.isEmpty()) return "";
        try {
            String region = searcher.search(ip);
            if (region == null || region.isEmpty()) return "";
            return formatRegion(region);
        } catch (Exception e) {
            return "";
        }
    }

    private static String formatRegion(String region) {
        // 格式：国家|区域|省份|城市|ISP
        String[] parts = region.split("\\|");
        StringBuilder sb = new StringBuilder();
        if (parts.length >= 3 && !"0".equals(parts[2])) sb.append(parts[2]);
        if (parts.length >= 4 && !"0".equals(parts[3])) {
            if (sb.length() > 0) sb.append(" ");
            sb.append(parts[3]);
        }
        if (parts.length >= 5 && !"0".equals(parts[4])) {
            if (sb.length() > 0) sb.append(" ");
            sb.append(parts[4]);
        }
        if (sb.length() == 0 && parts.length > 0 && !"0".equals(parts[0])) {
            sb.append(parts[0]);
        }
        return sb.toString();
    }
}
