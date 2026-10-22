package org.fengfei.lanproxy.client.listener;

import io.netty.channel.Channel;

/**
 * 代理频道监听器
 *
 * @author xiayy
 * @date 2024/08/19
 */
public interface ProxyChannelBorrowListener {

    void success(Channel channel);

    void error(Throwable cause);

}
