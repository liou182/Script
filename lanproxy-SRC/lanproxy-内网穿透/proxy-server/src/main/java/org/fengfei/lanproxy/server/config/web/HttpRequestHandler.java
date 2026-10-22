package org.fengfei.lanproxy.server.config.web;

import java.io.File;
import java.io.IOException;
import java.io.RandomAccessFile;
import java.net.InetSocketAddress;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.util.Objects;

import io.netty.handler.codec.http.*;
import org.fengfei.lanproxy.common.JsonUtil;
import org.fengfei.lanproxy.server.metrics.AccessMetricsCollector;

import io.netty.buffer.Unpooled;
import io.netty.channel.ChannelFuture;
import io.netty.channel.ChannelFutureListener;
import io.netty.channel.ChannelHandlerContext;
import io.netty.channel.DefaultFileRegion;
import io.netty.channel.SimpleChannelInboundHandler;
import io.netty.handler.ssl.SslHandler;
import io.netty.handler.stream.ChunkedNioFile;

import static io.netty.handler.codec.http.HttpHeaderNames.*;

/**
 * HTTP 请求处理程序
 *
 * @author xiayy
 * @date 2024/08/19
 */
public class HttpRequestHandler extends SimpleChannelInboundHandler<FullHttpRequest> {

    /** 真实来源IP请求头，由服务端写入，用于接口鉴权与访问限制，客户端无法伪造 */
    public static final String REMOTE_IP_HEADER = "x-lanproxy-remote-ip";

    private static final String SERVER_VS = "LPS";

    private static final String PAGE_FOLDER = System.getProperty("app.home", System.getProperty("user.dir"))
            + "/webpages";

    /** 静态资源根目录（规范化路径，用于防止目录穿越） */
    private static final File WEB_ROOT = canonicalWebRoot();

    @Override
    protected void channelRead0(ChannelHandlerContext ctx, FullHttpRequest request) throws Exception {

        // 记录真实来源IP，供后台接口鉴权/限流使用；使用 set 覆盖客户端可能伪造的同名请求头
        String remoteIp = AccessMetricsCollector.remoteAddress((InetSocketAddress) ctx.channel().remoteAddress());
        request.headers().set(REMOTE_IP_HEADER, remoteIp == null ? "" : remoteIp);

        // GET返回页面；POST请求接口
        if (!Objects.equals(request.method(), HttpMethod.POST)) {
            outputPages(ctx, request);
            return;
        }

        // 限制 POST body 最大 1MB，防止恶意大请求撑爆内存
        if (request.content().readableBytes() > 1024 * 1024) {
            outputContent(ctx, request, HttpResponseStatus.REQUEST_ENTITY_TOO_LARGE.code(),
                    "Request body too large", "text/plain");
            return;
        }

        ResponseInfo responseInfo = ApiRoute.run(request);

        int responseCode = responseInfo != null ? responseInfo.getCode() : ResponseInfo.CODE_SYSTEM_ERROR;
        // 错误码规则：除100取整为http状态码
        outputContent(ctx, request, responseCode / 100, JsonUtil.object2json(responseInfo),
                "Application/json;charset=utf-8");
    }

    private void outputContent(ChannelHandlerContext ctx, FullHttpRequest request, int code, String content,
                               String mimeType) {

        FullHttpResponse response = new DefaultFullHttpResponse(HttpVersion.HTTP_1_1, HttpResponseStatus.valueOf(code),
                Unpooled.wrappedBuffer(content.getBytes(StandardCharsets.UTF_8)));
        response.headers().set(CONTENT_TYPE, mimeType);
        response.headers().set(CONTENT_LENGTH, response.content().readableBytes());
        response.headers().set(SERVER, SERVER_VS);
        setSecurityHeaders(response);
        ChannelFuture future = ctx.writeAndFlush(response);
        if (!HttpUtil.isKeepAlive(request)) {
            future.addListener(ChannelFutureListener.CLOSE);
        }

    }

    /**
     * 输出静态资源数据
     *
     * @param ctx     CTX公司
     * @param request 请求
     * @throws Exception 例外
     */
    private void outputPages(ChannelHandlerContext ctx, FullHttpRequest request) throws Exception {
        HttpResponseStatus status = HttpResponseStatus.OK;
        URI uri = new URI(request.uri());
        String uriPath = uri.getPath();
        if (uriPath == null || uriPath.isEmpty()) {
            uriPath = "/";
        }

        File rfile = resolveFile(uriPath);
        if (rfile == null) {

            // 越权访问静态资源根目录之外的路径
            outputContent(ctx, request, HttpResponseStatus.FORBIDDEN.code(), HttpResponseStatus.FORBIDDEN.toString(),
                    "text/html");
            return;
        }

        if (rfile.isDirectory()) {
            rfile = new File(rfile, "index.html");
        }

        if (!rfile.exists() || !rfile.isFile()) {
            outputContent(ctx, request, HttpResponseStatus.NOT_FOUND.code(), HttpResponseStatus.NOT_FOUND.toString(),
                    "text/html");
            return;
        }

        if (HttpUtil.is100ContinueExpected(request)) {
            send100Continue(ctx);
        }

        String mimeType = MimeType.getMimeType(MimeType.parseSuffix(rfile.getPath()));
        final RandomAccessFile raf = new RandomAccessFile(rfile, "r");
        boolean transferStarted = false;
        try {
            long length = raf.length();

            HttpResponse response = new DefaultHttpResponse(request.protocolVersion(), status);
            response.headers().set(CONTENT_TYPE, mimeType);
            boolean keepAlive = HttpUtil.isKeepAlive(request);
            if (keepAlive) {
                response.headers().set(CONTENT_LENGTH, length);
                response.headers().set(CONNECTION, HttpHeaderValues.KEEP_ALIVE);
            }

            response.headers().set(SERVER, SERVER_VS);
            setSecurityHeaders(response);
            ctx.write(response);

            if (ctx.pipeline().get(SslHandler.class) == null) {
                ctx.write(new DefaultFileRegion(raf.getChannel(), 0, length));
            } else {
                ctx.write(new ChunkedNioFile(raf.getChannel(), 0, length, 8192));
            }

            // 文件传输完成后关闭文件句柄，避免句柄泄漏
            ChannelFuture future = ctx.writeAndFlush(LastHttpContent.EMPTY_LAST_CONTENT);
            future.addListener(new ChannelFutureListener() {

                @Override
                public void operationComplete(ChannelFuture f) throws Exception {
                    closeQuietly(raf);
                }
            });
            transferStarted = true;
            if (!keepAlive) {
                future.addListener(ChannelFutureListener.CLOSE);
            }
        } finally {
            if (!transferStarted) {
                closeQuietly(raf);
            }
        }
    }

    /**
     * 将URI路径解析为静态资源文件，并校验其未超出静态资源根目录
     *
     * @param uriPath URI路径
     * @return 文件对象，非法路径返回 {@code null}
     */
    private static File resolveFile(String uriPath) {
        try {

            // 拒绝空字节与反斜杠，避免不同平台（尤其是Windows）路径语义差异被利用
            if (uriPath.indexOf('\0') >= 0 || uriPath.indexOf('\\') >= 0) {
                return null;
            }

            String relative = uriPath.startsWith("/") ? uriPath.substring(1) : uriPath;
            if (relative.isEmpty()) {
                return WEB_ROOT;
            }

            File file = new File(WEB_ROOT, relative).getCanonicalFile();
            String rootPath = WEB_ROOT.getPath();
            String filePath = file.getPath();

            // 规范化后必须仍位于根目录内，防止 ../ 目录穿越
            if (!filePath.equals(rootPath) && !filePath.startsWith(rootPath + File.separator)) {
                return null;
            }
            return file;
        } catch (Exception e) {
            return null;
        }
    }

    private static void setSecurityHeaders(HttpResponse response) {
        response.headers().set("X-Content-Type-Options", "nosniff");
        response.headers().set("X-Frame-Options", "DENY");
        response.headers().set(CACHE_CONTROL, "no-cache, no-store, must-revalidate");
        response.headers().set(PRAGMA, "no-cache");
    }

    private static void closeQuietly(RandomAccessFile raf) {
        if (raf == null) {
            return;
        }
        try {
            raf.close();
        } catch (IOException e) {
            // ignore
        }
    }

    private static File canonicalWebRoot() {
        try {
            return new File(PAGE_FOLDER).getCanonicalFile();
        } catch (IOException e) {
            return new File(PAGE_FOLDER);
        }
    }

    private static void send100Continue(ChannelHandlerContext ctx) {
        FullHttpResponse response = new DefaultFullHttpResponse(HttpVersion.HTTP_1_1, HttpResponseStatus.CONTINUE);
        ctx.writeAndFlush(response);
    }

}
