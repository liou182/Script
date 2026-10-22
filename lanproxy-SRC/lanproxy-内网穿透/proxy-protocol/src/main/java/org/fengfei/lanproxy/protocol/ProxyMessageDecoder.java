package org.fengfei.lanproxy.protocol;

import java.nio.charset.StandardCharsets;

import io.netty.buffer.ByteBuf;
import io.netty.channel.ChannelHandlerContext;
import io.netty.handler.codec.LengthFieldBasedFrameDecoder;

/**
 * 代理消息解码器
 *
 * @author xiayy
 * @date 2024/08/19
 */
public class ProxyMessageDecoder extends LengthFieldBasedFrameDecoder {

    private static final byte HEADER_SIZE = 4;

    private static final int TYPE_SIZE = 1;

    private static final int SERIAL_NUMBER_SIZE = 8;

    private static final int URI_LENGTH_SIZE = 1;

    /** 消息体的最小长度：type + serialNumber + uriLength */
    private static final int MIN_BODY_LENGTH = TYPE_SIZE + SERIAL_NUMBER_SIZE + URI_LENGTH_SIZE;

    /**
     * 代理消息解码器
     *
     * @param maxFrameLength      最大帧长度
     * @param lengthFieldOffset   长度字段偏移
     * @param lengthFieldLength   length 字段长度
     * @param lengthAdjustment    长度调整
     * @param initialBytesToStrip 要剥离初始字节数
     */
    public ProxyMessageDecoder(int maxFrameLength, int lengthFieldOffset, int lengthFieldLength, int lengthAdjustment,
            int initialBytesToStrip) {
        super(maxFrameLength, lengthFieldOffset, lengthFieldLength, lengthAdjustment, initialBytesToStrip);
    }


    /**
     * 代理消息解码器
     *
     * @param maxFrameLength      最大帧长度
     * @param lengthFieldOffset   长度字段偏移
     * @param lengthFieldLength   length 字段长度
     * @param lengthAdjustment    长度调整
     * @param initialBytesToStrip 要剥离初始字节数
     * @param failFast            快速失败
     */
    public ProxyMessageDecoder(int maxFrameLength, int lengthFieldOffset, int lengthFieldLength, int lengthAdjustment,
            int initialBytesToStrip, boolean failFast) {
        super(maxFrameLength, lengthFieldOffset, lengthFieldLength, lengthAdjustment, initialBytesToStrip, failFast);
    }

    /**
     * 解码
     *
     * @param ctx CTX公司
     * @param in2 在2
     * @return {@link ProxyMessage }
     * @throws Exception 例外
     */
    @Override
    protected ProxyMessage decode(ChannelHandlerContext ctx, ByteBuf in2) throws Exception {
        ByteBuf in = (ByteBuf) super.decode(ctx, in2);
        if (in == null) {
            return null;
        }

        // 无论解析成功与否，都必须释放帧缓冲区，避免ByteBuf泄漏
        try {
            if (in.readableBytes() < HEADER_SIZE + MIN_BODY_LENGTH) {
                ctx.close();
                return null;
            }

            int frameLength = in.readInt();
            if (frameLength < MIN_BODY_LENGTH || in.readableBytes() < frameLength) {
                ctx.close();
                return null;
            }

            ProxyMessage proxyMessage = new ProxyMessage();
            byte type = in.readByte();
            long sn = in.readLong();

            proxyMessage.setSerialNumber(sn);
            proxyMessage.setType(type);

            // uriLength为无符号单字节，需要与0xFF按位与，避免出现负数导致异常
            int uriLength = in.readByte() & 0xFF;
            if (uriLength > in.readableBytes()) {
                ctx.close();
                return null;
            }
            byte[] uriBytes = new byte[uriLength];
            in.readBytes(uriBytes);
            proxyMessage.setUri(new String(uriBytes, StandardCharsets.UTF_8));

            int dataLength = frameLength - MIN_BODY_LENGTH - uriLength;
            if (dataLength < 0 || dataLength > in.readableBytes()) {
                ctx.close();
                return null;
            }
            byte[] data = new byte[dataLength];
            in.readBytes(data);
            proxyMessage.setData(data);

            return proxyMessage;
        } finally {
            in.release();
        }
    }
}
