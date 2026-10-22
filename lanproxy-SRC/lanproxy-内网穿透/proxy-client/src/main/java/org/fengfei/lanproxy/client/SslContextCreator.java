package org.fengfei.lanproxy.client;

import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.net.URL;
import java.nio.file.Files;
import java.security.KeyManagementException;
import java.security.KeyStore;
import java.security.KeyStoreException;
import java.security.NoSuchAlgorithmException;
import java.security.UnrecoverableKeyException;
import java.security.cert.CertificateException;

import javax.net.ssl.KeyManagerFactory;
import javax.net.ssl.SSLContext;
import javax.net.ssl.TrustManager;
import javax.net.ssl.TrustManagerFactory;

import org.fengfei.lanproxy.common.Config;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/**
 * SSL 上下文创建者
 *
 * @author xiayy
 * @date 2024/08/19
 */
public class SslContextCreator {

    private static final Logger logger = LoggerFactory.getLogger(SslContextCreator.class);

    public static SSLContext createSslContext() {
        return new SslContextCreator().initSslContext();
    }

    public SSLContext initSslContext() {
        logger.info("Checking SSL configuration properties...");
        final String jksPath = Config.getInstance().getStringValue("ssl.jksPath");
        logger.info("Initializing SSL context. KeystorePath = {}.", jksPath);
        if (jksPath == null || jksPath.isEmpty()) {
            // key_store_password or key_manager_password are empty
            logger.warn("The keystore path is null or empty. The SSL context won't be initialized.");
            return null;
        }
        // if we have the port also the jks then keyStorePassword and
        // keyManagerPassword
        // has to be defined
        final String keyStorePassword = Config.getInstance().getStringValue("ssl.keyStorePassword");
        // 客户端私钥密码。未配置时默认与 keyStorePassword 相同（JKS 常见用法）。
        // 开启服务端双向认证（server.ssl.needsClientAuth=true）时，客户端必须能从
        // keystore 里读出自己的私钥并出示给服务端。
        String keyManagerPassword = Config.getInstance().getStringValue("ssl.keyManagerPassword");
        if (keyManagerPassword == null || keyManagerPassword.isEmpty()) {
            keyManagerPassword = keyStorePassword;
        }
        // if client authentification is enabled a trustmanager needs to be
        // added to the ServerContext
        try {
            logger.info("Loading keystore. KeystorePath = {}.", jksPath);
            InputStream jksInputStream = jksDatastore(jksPath);
            SSLContext clientSslContext = SSLContext.getInstance("TLS");
            final KeyStore ks = KeyStore.getInstance("JKS");
            ks.load(jksInputStream, keyStorePassword.toCharArray());

            // 初始化 KeyManager，用于向服务端出示客户端证书（双向认证时必需）
            KeyManagerFactory kmf = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm());
            kmf.init(ks, keyManagerPassword.toCharArray());

            TrustManagerFactory tmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
            tmf.init(ks);
            TrustManager[] trustManagers = tmf.getTrustManagers();

            // init sslContext
            logger.info("Initializing SSL context...");
            clientSslContext.init(kmf.getKeyManagers(), trustManagers, null);
            logger.info("The SSL context has been initialized successfully.");

            return clientSslContext;
        } catch (NoSuchAlgorithmException | CertificateException | KeyStoreException | KeyManagementException
                | IOException | UnrecoverableKeyException ex) {
            logger.error("Unable to initialize SSL context. Cause = {}, errorMessage = {}.", ex.getCause(),
                    ex.getMessage());
            return null;
        }
    }

    private InputStream jksDatastore(String jksPath) throws IOException {
        URL jksUrl = getClass().getClassLoader().getResource(jksPath);
        if (jksUrl != null) {
            logger.info("Starting with jks at {}, jks normal {}", jksUrl.toExternalForm(), jksUrl);
            return getClass().getClassLoader().getResourceAsStream(jksPath);
        }

        logger.warn("No keystore has been found in the bundled resources. Scanning filesystem...");
        File jksFile = new File(jksPath);
        if (jksFile.exists()) {
            logger.info("Loading external keystore. Url = {}.", jksFile.getAbsolutePath());
            return Files.newInputStream(jksFile.toPath());
        }

        logger.warn("The keystore file does not exist. Url = {}.", jksFile.getAbsolutePath());
        return null;
    }
}