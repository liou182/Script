package org.fengfei.lanproxy.server.metrics.handler;

import org.fengfei.lanproxy.server.metrics.AccessMetricsCollector;
import org.fengfei.lanproxy.server.metrics.AccessStat;

import io.netty.channel.ChannelHandlerContext;
import io.netty.channel.ChannelInboundHandlerAdapter;
import io.netty.util.AttributeKey;

/**
 * 访问审计处理程序
 *
 * <p>在连接建立时记录“来源IP -> 端口”的一次访问，并把对应的访问统计对象缓存在通道属性上，
 * 供数据统计（出入流量）复用，避免在数据读取的热路径上重复查询。</p>
 *
 * @author xiayy
 * @date 2024/08/19
 */
public class AccessLogHandler extends ChannelInboundHandlerAdapter {

    /** 通道上的访问统计缓存 */
    public static final AttributeKey<AccessStat> ACCESS_STAT = AttributeKey.newInstance("access_stat");

    @Override
    public void channelActive(ChannelHandlerContext ctx) throws Exception {
        AccessStat stat = AccessMetricsCollector.recordAccess(ctx.channel());
        if (stat != null) {
            ctx.channel().attr(ACCESS_STAT).set(stat);
        }
        super.channelActive(ctx);
    }

}
