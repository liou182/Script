package org.fengfei.lanproxy.server.metrics;

import java.io.Serializable;

/**
 * 访问统计（按“来源IP + 端口”维度聚合）
 *
 * <p>用于记录谁（来源IP）访问了代理服务器的哪个端口、访问时间、访问次数以及被拦截的次数，
 * 便于排查不安全的访问请求。</p>
 *
 * @author xiayy
 * @date 2024/08/19
 */
public class AccessStat implements Serializable {

    private static final long serialVersionUID = 1L;

    /** 来源IP */
    private String ip;

    /** 被访问的代理服务器端口 */
    private int port;

    /** 访问次数（建立连接的次数） */
    private long accessCount;

    /** 被拦截次数（无对应代理客户端 / 认证失败等被拒绝的连接） */
    private long blockedCount;

    /** 首次访问时间 */
    private long firstTime;

    /** 最近访问时间 */
    private long lastTime;

    /** 累计读取字节数 */
    private long readBytes;

    /** 累计写入字节数 */
    private long wroteBytes;

    /** 该端口映射的后端真实地址（运行时填充），格式 ip:port */
    private String lan;

    /** 客户端名称（运行时填充），访问服务端自身端口时为 LanProxy_server */
    private String clientName;

    /** 代理映射名称（运行时填充），即端口映射的 name */
    private String mappingName;

    /** IP归属地（运行时填充），如"广东省 深圳市 电信" */
    private String region;

    /**
     * 累加一次访问，返回累计访问次数
     *
     * @param now 当前时间
     * @return 累计访问次数
     */
    public synchronized long increaseAccessCount(long now) {
        accessCount++;
        lastTime = now;
        return accessCount;
    }

    /**
     * 累加一次被拦截的访问，返回累计被拦截次数
     *
     * <p>不重复累加 {@code accessCount}：每次连接建立时已由访问日志处理程序记过一次访问，
     * 被拦截的本次仅是其中“被拒绝”的子集，这样 {@code accessCount - blockedCount} 即为放行次数。</p>
     *
     * @param now 当前时间
     * @return 累计被拦截次数
     */
    public synchronized long increaseBlockedCount(long now) {
        blockedCount++;
        lastTime = now;
        return blockedCount;
    }

    public synchronized void addReadBytes(long bytes) {
        readBytes += bytes;
    }

    public synchronized void addWroteBytes(long bytes) {
        wroteBytes += bytes;
    }

    public String getIp() {
        return ip;
    }

    public void setIp(String ip) {
        this.ip = ip;
    }

    public int getPort() {
        return port;
    }

    public void setPort(int port) {
        this.port = port;
    }

    public long getAccessCount() {
        return accessCount;
    }

    public void setAccessCount(long accessCount) {
        this.accessCount = accessCount;
    }

    public long getBlockedCount() {
        return blockedCount;
    }

    public void setBlockedCount(long blockedCount) {
        this.blockedCount = blockedCount;
    }

    public long getFirstTime() {
        return firstTime;
    }

    public void setFirstTime(long firstTime) {
        this.firstTime = firstTime;
    }

    public long getLastTime() {
        return lastTime;
    }

    public void setLastTime(long lastTime) {
        this.lastTime = lastTime;
    }

    public long getReadBytes() {
        return readBytes;
    }

    public void setReadBytes(long readBytes) {
        this.readBytes = readBytes;
    }

    public long getWroteBytes() {
        return wroteBytes;
    }

    public void setWroteBytes(long wroteBytes) {
        this.wroteBytes = wroteBytes;
    }

    public String getLan() {
        return lan;
    }

    public void setLan(String lan) {
        this.lan = lan;
    }

    public String getClientName() {
        return clientName;
    }

    public void setClientName(String clientName) {
        this.clientName = clientName;
    }

    public String getMappingName() {
        return mappingName;
    }

    public void setMappingName(String mappingName) {
        this.mappingName = mappingName;
    }

    public String getRegion() {
        return region;
    }

    public void setRegion(String region) {
        this.region = region;
    }

}
