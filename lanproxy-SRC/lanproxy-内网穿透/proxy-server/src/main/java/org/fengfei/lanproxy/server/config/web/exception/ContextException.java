package org.fengfei.lanproxy.server.config.web.exception;

/**
 * 上下文异常
 *
 * @author xiayy
 * @date 2024/08/19
 */
public class ContextException extends RuntimeException {

    private static final long serialVersionUID = 1L;

    /**
     * 法典
     */
    private final int code;

    public ContextException(int code, String message) {
        super(message);
        this.code = code;
    }

    public ContextException(int code) {
        super();
        this.code = code;
    }

    public int getCode() {
        return code;
    }
}
