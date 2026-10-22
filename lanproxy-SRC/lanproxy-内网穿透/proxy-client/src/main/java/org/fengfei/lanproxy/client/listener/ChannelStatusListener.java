package org.fengfei.lanproxy.client.listener;

import io.netty.channel.ChannelHandlerContext;

/**
 * 频道状态侦听器 接口
 *
 * @author xiayy
 * @date 2024/08/19
 */
public interface ChannelStatusListener {

    void channelInactive(ChannelHandlerContext ctx);

}
