package org.fengfei.lanproxy.common;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.io.IOException;
import java.io.InputStream;
import java.util.Map;
import java.util.Properties;
import java.util.concurrent.ConcurrentHashMap;

/**
 * 读取配置文件 默认的config.properties 和自定义都支持
 *
 * @author xiayy
 * @date 2024/08/19
 */
public class Config {

    private static final String DEFAULT_CONF = "config.properties";

    private static final Map<String, Config> INSTANCES = new ConcurrentHashMap<String, Config>();
    private static final Logger log = LoggerFactory.getLogger(Config.class);

    private final Properties configuration = new Properties();

    private Config() {
        initConfig(DEFAULT_CONF);
    }

    private Config(String configFile) {
        initConfig(configFile);
    }

    private void initConfig(String configFile) {
        InputStream is = Config.class.getClassLoader().getResourceAsStream(configFile);
        try {
            configuration.load(is);
        } catch (IOException ex) {
            throw new RuntimeException(ex);
        }finally {
            if (is != null) {
                try {
                    is.close();
                } catch (IOException e) {
                    log.error("close config file error", e);
                }
            }
        }

    }

    /**
     * 获得Configuration实例。 默认为config.property
     *
     * @return Configuration实例
     */
    public static Config getInstance() {
        return getInstance(DEFAULT_CONF);
    }

    /**
     * 自定义文件解析**.property
     *
     * @param configFile 配置文件
     * @return {@link Config }
     */
    public static Config getInstance(String configFile) {
        Config config = INSTANCES.get(configFile);
        if (config == null) {
            synchronized (INSTANCES) {
                config = INSTANCES.get(configFile);
                if (config == null) {
                    config = new Config(configFile);
                    INSTANCES.put(configFile, config);
                }
            }
        }
        return config;
    }

    /**
     * 获得配置项。
     *
     * @param key 配置关键字
     * @return 配置项
     */
    public String getStringValue(String key) {
        return configuration.getProperty(key);
    }

    /**
     * 获取字符串值
     *
     * @param key          钥匙
     * @param defaultValue 默认值
     * @return {@link String }
     */
    public String getStringValue(String key, String defaultValue) {
        String value = this.getStringValue(key);
        if (value == null) {
            return defaultValue;
        } else {
            return value;
        }
    }

    public int getIntValue(String key, int defaultValue) {
        return LangUtil.parseInt(configuration.getProperty(key), defaultValue);
    }

    public int getIntValue(String key) {
        return LangUtil.parseInt(configuration.getProperty(key));
    }

    public double getDoubleValue(String key, Double defaultValue) {
        return LangUtil.parseDouble(configuration.getProperty(key), defaultValue);
    }

    public double getDoubleValue(String key) {
        return LangUtil.parseDouble(configuration.getProperty(key));
    }

    public double getLongValue(String key, Long defaultValue) {
        return LangUtil.parseLong(configuration.getProperty(key), defaultValue);
    }

    public double getLongValue(String key) {
        return LangUtil.parseLong(configuration.getProperty(key));
    }

    public Boolean getBooleanValue(String key, Boolean defaultValue) {
        return LangUtil.parseBoolean(configuration.getProperty(key), defaultValue);
    }

    public Boolean getBooleanValue(String key) {
        return LangUtil.parseBoolean(configuration.getProperty(key));
    }

}