package com.aion.chat;

import android.Manifest;
import android.annotation.SuppressLint;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.Message;
import android.os.PowerManager;
import android.provider.Settings;
import android.media.projection.MediaProjectionManager;
import android.content.ContentValues;
import android.provider.MediaStore;
import android.util.Base64;
import android.webkit.ConsoleMessage;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.PermissionRequest;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import java.io.InputStream;
import java.io.IOException;

import androidx.activity.result.ActivityResultLauncher;
import androidx.appcompat.app.AlertDialog;
import androidx.activity.result.contract.ActivityResultContracts;
import androidx.annotation.NonNull;
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;

import com.aion.chat.supervision.AppSupervisionBridge;
import com.aion.chat.supervision.AppSupervisionRuntime;
import com.aion.chat.infrared.HugPillowInfraredBridge;
import com.aion.chat.widget.PrivateMemoBridge;
import com.aion.chat.widget.WidgetStateSyncClient;
import androidx.core.view.WindowCompat;

/**
 * WebView 全屏聊天页
 * - 支持 JS / DOM Storage / WebSocket
 * - 自动授予麦克风权限（给 Web 端 getUserMedia 用）
 * - 支持文件上传（图片/视频选择）
 */
public class WebViewActivity extends AppCompatActivity
        implements PhoneCameraPreviewCoordinator.Client {

    private static final int REQ_AUDIO = 1001;
    private static final int REQ_CAMERA = 1002;
    private WebView webView;
    private android.app.Dialog attentionCallDialog;
    private SharedAssetCache sharedAssetCache;
    private MediaCacheStore mediaCacheStore;
    private SharedJsonStore sharedJsonStore;
    private AionRingBleBridge ringBleBridge;
    private AionMiBandBleBridge miBandBleBridge;
    private CameraBridge cameraBridge;
    private PhoneCameraBridge phoneCameraBridge;
    private PrivateMemoBridge privateMemoBridge;
    private TtsAudioBridge ttsAudioBridge;
    private LocalAsrBridge localAsrBridge;
    private String targetUrl;
    private boolean initialPageLoadStarted = false;
    private boolean pageLoaded = false;
    private boolean activityResumed = false;
    private static java.lang.ref.WeakReference<WebViewActivity> visibleChat = new java.lang.ref.WeakReference<>(null);
    private static java.lang.ref.WeakReference<WebViewActivity> activeChat = new java.lang.ref.WeakReference<>(null);
    private static long lastRenderCrashAtMs = 0L;
    private static int recentRenderCrashCount = 0;
    private BecomingNoisyMonitor becomingNoisyMonitor;

    static void checkVisibleRoom(String room, java.util.function.Consumer<Boolean> done) {
        WebViewActivity activity = visibleChat.get();
        if (activity == null || !activity.activityResumed || !activity.pageLoaded || activity.webView == null) {
            done.accept(false);
            return;
        }
        String script = "(()=>{const matches=w=>{try{return !w.document.hidden && w.crGetCurrentRoom?.()?.id==="
                + org.json.JSONObject.quote(room) + "}catch{return false}};"
                + "return matches(window)||[...document.querySelectorAll('iframe')].some(f=>"
                + "f.dataset.aionSubPageVisible!=='0'&&f.offsetWidth&&matches(f.contentWindow))})()";
        activity.mainHandler.post(() -> {
            if (!activity.activityResumed || !activity.pageLoaded || activity.webView == null) {
                done.accept(false);
                return;
            }
            activity.webView.evaluateJavascript(script, value -> done.accept(activity.activityResumed && "true".equals(value)));
        });
    }

    static void checkVisibleConversation(String convId, String roomId, java.util.function.Consumer<Boolean> done) {
        if (roomId != null && !roomId.isEmpty()) {
            checkVisibleRoom(roomId, done);
            return;
        }
        if (convId == null || convId.isEmpty()) {
            done.accept(false);
            return;
        }
        WebViewActivity activity = visibleChat.get();
        if (activity == null || !activity.activityResumed || !activity.pageLoaded || activity.webView == null) {
            done.accept(false);
            return;
        }
        String script = "(()=>{try{"
                + "if(document.hidden)return false;"
                + "const ov=document.getElementById('subPageOverlay');"
                + "if(ov&&ov.classList.contains('show'))return false;"
                + "return typeof window.getCurrentConversationId==='function'&&window.getCurrentConversationId()==="
                + org.json.JSONObject.quote(convId) + ";"
                + "}catch(e){return false;}})()";
        activity.mainHandler.post(() -> {
            if (!activity.activityResumed || !activity.pageLoaded || activity.webView == null) {
                done.accept(false);
                return;
            }
            activity.webView.evaluateJavascript(script, value -> done.accept(activity.activityResumed && "true".equals(value)));
        });
    }

    static String buildPauseWebMediaScript() {
        return "(function(){"
                + "function pauseWin(w){"
                + "if(!w)return;"
                + "try{w.AionMusicMutex?.pauseAllWebMusic?.('audio_becoming_noisy');}catch(e){}"
                + "try{w.document?.querySelectorAll?.('audio,video').forEach(function(el){"
                + "try{if(!el.paused)el.pause();}catch(e){}"
                + "});}catch(e){}"
                + "}"
                + "pauseWin(window);"
                + "try{document.querySelectorAll('iframe').forEach(function(f){pauseWin(f.contentWindow);});}catch(e){}"
                + "})();";
    }

    static void pausePlaybackOnAudioNoisy() {
        WebViewActivity activity = activeChat.get();
        if (activity == null) activity = visibleChat.get();
        if (activity == null) return;
        activity.pauseWebMediaOnAudioNoisy();
    }

    private void pauseWebMediaOnAudioNoisy() {
        mainHandler.post(() -> {
            if (webView == null || isDestroyed()) return;
            try { webView.evaluateJavascript(buildPauseWebMediaScript(), null); } catch (Exception ignored) {}
        });
    }

    static void notifyNativeMessages() {
        WebViewActivity activity = visibleChat.get();
        if (activity != null) activity.mainHandler.post(() -> {
            if (!activity.activityResumed || !activity.pageLoaded || activity.webView == null) return;
            activity.webView.evaluateJavascript(ForegroundResumeSyncScript.nativeMessages(), null);
        });
    }
    private boolean permissionsRequested = false;
    private int retryCount = 0;
    private static final int MAX_RETRY = 5;
    private static final long CLIENT_ASSET_CHECK_INTERVAL_MS = 30L * 60L * 1000L;
    private static final String CLIENT_ASSET_LAST_CHECK = "client_asset_last_check";
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private boolean clientAssetRefreshInFlight = false;
    private boolean pendingClientUpdateReady = false;
    private boolean cloudflareAuthManifestRetried = false;
    private final CloudflareReauthState cloudflareReauthState = new CloudflareReauthState();
    private ValueCallback<Uri[]> fileCallback;
    private PermissionRequest pendingPermRequest;
    private String configuredCloudflareUrl;
    private String pairedLanUrl;
    private boolean lanSessionReady;
    private volatile boolean preferCachedMainDocument = false;

    private final ActivityResultLauncher<Intent> fileChooserLauncher =
            registerForActivityResult(new ActivityResultContracts.StartActivityForResult(), result -> {
                if (fileCallback == null) return;
                Uri[] uris = null;
                if (result.getResultCode() == RESULT_OK && result.getData() != null) {
                    if (result.getData().getClipData() != null) {
                        int count = result.getData().getClipData().getItemCount();
                        uris = new Uri[count];
                        for (int i = 0; i < count; i++) {
                            uris[i] = result.getData().getClipData().getItemAt(i).getUri();
                        }
                    } else if (result.getData().getData() != null) {
                        uris = new Uri[]{result.getData().getData()};
                    }
                }
                fileCallback.onReceiveValue(uris);
                fileCallback = null;
            });

    private final ActivityResultLauncher<Intent> phoneScreenLauncher =
            registerForActivityResult(new ActivityResultContracts.StartActivityForResult(), result -> {
                if (result.getResultCode() == RESULT_OK && result.getData() != null) {
                    Intent serviceIntent = new Intent(this, AionPushService.class);
                    serviceIntent.putExtra("action", AionPushService.ACTION_START_PHONE_SCREEN);
                    serviceIntent.putExtra(AionPushService.EXTRA_RESULT_CODE, result.getResultCode());
                    serviceIntent.putExtra(AionPushService.EXTRA_RESULT_DATA, result.getData());
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                        startForegroundService(serviceIntent);
                    } else {
                        startService(serviceIntent);
                    }
                    getSharedPreferences("aion_prefs", MODE_PRIVATE)
                            .edit().putBoolean("phone_screen_supervision", true).apply();
                    Toast.makeText(this, "手机屏幕监督已开启", Toast.LENGTH_SHORT).show();
                } else {
                    Toast.makeText(this, "未开启手机屏幕监督", Toast.LENGTH_SHORT).show();
                }
            });

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        if (openOfflineShortcut(getIntent().getAction())) {
            finish();
            return;
        }

        SharedPreferences launchPrefs =
                getSharedPreferences("aion_prefs", MODE_PRIVATE);
        String launchUrl;
        if (BuildConfig.AION_ACCEPTANCE) {
            launchUrl = AcceptanceEndpoint.parse(getIntent().getStringExtra("url"));
            // 不允许旧缓存、日常地址或公开域名配置接管验收入口。
            if (!AcceptanceEndpoint.sameOrigin(launchPrefs.getString("saved_url", null), launchUrl)) {
                launchUrl = null;
            }
        } else {
            configuredCloudflareUrl = ConnectionEndpoint.resolveCloudflarePageUrl(
                    launchPrefs.getString(ConnectionEndpoint.PREF_CLOUDFLARE_URL, null),
                    BuildConfig.AION_CLOUDFLARE_HOST);
            pairedLanUrl = ConnectionEndpoint.parseHttpsPageUrl(
                    launchPrefs.getString(ConnectionEndpoint.PREF_LAN_HTTPS_URL, null));
            String savedUrl = launchPrefs.getString("saved_url", null);
            android.net.ConnectivityManager connectivity = getSystemService(android.net.ConnectivityManager.class);
            boolean reopenCached = savedUrl != null && connectivity != null && connectivity.getActiveNetwork() == null;
            launchUrl = WebViewLaunchPolicy.resolveUrl(
                    getIntent().getStringExtra("url"),
                    launchPrefs.getBoolean("auto_connect", false) || reopenCached,
                    launchPrefs.getString(
                            "saved_url", LauncherActivity.URL_HOME));
        }
        if (launchUrl == null) {
            Intent launcherIntent = new Intent(this, LauncherActivity.class);
            launcherIntent.putExtra(
                    LauncherActivity.EXTRA_FORCE_ADDRESS_PICKER, true);
            startActivity(launcherIntent);
            finish();
            return;
        }
        targetUrl = BuildConfig.AION_ACCEPTANCE
                ? WebViewLaunchPolicy.toShellUrl(launchUrl) : ConnectionEndpoint.normalizePageUrl(launchUrl);
        if (targetUrl == null || targetUrl.isEmpty()) {
            targetUrl = "http://192.168.3.39:8080/chat";
        }
        startPushService(targetUrl);

        // WebView 始终 edge-to-edge；子页面的状态栏避让由 chat.html 的 iframe 浮层处理
        WindowCompat.setDecorFitsSystemWindows(getWindow(), false);
        getWindow().setStatusBarColor(android.graphics.Color.TRANSPARENT);
        getWindow().setNavigationBarColor(android.graphics.Color.TRANSPARENT);

        // 开启 WebView 调试（Android Studio Logcat 可看 console.log）
        WebView.setWebContentsDebuggingEnabled(true);

        webView = new WebView(this);
        sharedAssetCache = new SharedAssetCache(this);
        mediaCacheStore = MediaCacheStore.shared(this);
        sharedJsonStore = new SharedJsonStore(this);
        webView.setBackgroundColor(android.graphics.Color.TRANSPARENT);
        setContentView(webView);
        installOfflineChatBridge();

        if (!BuildConfig.AION_ACCEPTANCE) {
            AppSupervisionRuntime.start(this);
            webView.addJavascriptInterface(
                    new AppSupervisionBridge(this, AppSupervisionRuntime.get()),
                    "AionAppSupervision");
            webView.addJavascriptInterface(new DeviceContextBridge(this), "AionDeviceContext");
            webView.addJavascriptInterface(new FloatingChatBridge(this), "AionFloatingChat");
        }
        privateMemoBridge = new PrivateMemoBridge(this, webView);
        webView.addJavascriptInterface(privateMemoBridge, "AionPrivateMemos");
        ttsAudioBridge = new TtsAudioBridge(this, webView);
        webView.addJavascriptInterface(ttsAudioBridge, "AionTtsAudio");

        // 状态栏图标样式桥接（让网页可以根据主题动态切换深色/浅色图标）
        webView.addJavascriptInterface(new Object() {
            @JavascriptInterface
            public void setBarStyle(String style) {
                mainHandler.post(() -> {
                    android.view.View dv = getWindow().getDecorView();
                    int flags = dv.getSystemUiVisibility();
                    if ("light".equals(style)) {
                        // 浅色背景 → 深色图标
                        flags |= android.view.View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR;
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                            flags |= android.view.View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
                        }
                    } else {
                        // 深色背景 → 浅色图标
                        flags &= ~android.view.View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR;
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                            flags &= ~android.view.View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR;
                        }
                    }
                    dv.setSystemUiVisibility(flags);
                });
            }
        }, "AionStatusBar");

        // 手机屏幕监督桥接：用户显式授权后，后台服务可在监控提示音后抓取一帧屏幕。
        if (!BuildConfig.AION_ACCEPTANCE) {
            webView.addJavascriptInterface(new Object() {
                @JavascriptInterface
                public void requestPermission() {
                    mainHandler.post(() -> {
                        MediaProjectionManager mpm = (MediaProjectionManager) getSystemService(MEDIA_PROJECTION_SERVICE);
                        if (mpm == null) {
                            Toast.makeText(WebViewActivity.this, "此设备不支持屏幕捕获", Toast.LENGTH_SHORT).show();
                            return;
                        }
                        phoneScreenLauncher.launch(mpm.createScreenCaptureIntent());
                    });
                }

                @JavascriptInterface
                public void stop() {
                    Intent serviceIntent = new Intent(WebViewActivity.this, AionPushService.class);
                    serviceIntent.putExtra("action", AionPushService.ACTION_STOP_PHONE_SCREEN);
                    startService(serviceIntent);
                    getSharedPreferences("aion_prefs", MODE_PRIVATE)
                            .edit().putBoolean("phone_screen_supervision", false).apply();
                    mainHandler.post(() -> Toast.makeText(WebViewActivity.this, "手机屏幕监督已关闭", Toast.LENGTH_SHORT).show());
                }

                @JavascriptInterface
                public boolean isEnabled() {
                    return getSharedPreferences("aion_prefs", MODE_PRIVATE)
                            .getBoolean("phone_screen_supervision", false);
                }

                @JavascriptInterface
                public void openAccessibilitySettings() {
                    mainHandler.post(() -> {
                        Intent intent = new Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS);
                        startActivity(intent);
                        Toast.makeText(WebViewActivity.this,
                                "请在无障碍里开启 " + getString(R.string.app_name),
                                Toast.LENGTH_LONG).show();
                    });
                }

                @JavascriptInterface
                public boolean isAccessibilityEnabled() {
                    return isAionAccessibilityEnabled();
                }

                @JavascriptInterface
                public void testAccessibilityCapture() {
                    Intent serviceIntent = new Intent(WebViewActivity.this, AionPushService.class);
                    serviceIntent.putExtra("action", AionPushService.ACTION_TEST_ACCESSIBILITY_SCREEN);
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                        startForegroundService(serviceIntent);
                    } else {
                        startService(serviceIntent);
                    }
                    mainHandler.post(() -> Toast.makeText(WebViewActivity.this, "已触发无障碍截图测试", Toast.LENGTH_SHORT).show());
                }
            }, "AionPhoneScreen");
        }

        // 原生麦克风桥接（绕过 getUserMedia 的 HTTPS 限制）
        AudioBridge audioBridge = new AudioBridge(webView);
        webView.addJavascriptInterface(audioBridge, "AionAudio");
        localAsrBridge = new LocalAsrBridge(this, webView, audioBridge);
        webView.addJavascriptInterface(localAsrBridge, "AionLocalAsr");

        // 原生摄像头桥接（绕过 getUserMedia 的 HTTPS 限制）
        cameraBridge = new CameraBridge(webView);
        webView.addJavascriptInterface(cameraBridge, "AionCamera");
        phoneCameraBridge = new PhoneCameraBridge(this);
        webView.addJavascriptInterface(phoneCameraBridge, "AionPhoneCamera");
        PhoneCameraPreviewCoordinator.shared().register(this);

        webView.addJavascriptInterface(
                new HugPillowInfraredBridge(this),
                "AionInfrared");

        // 原生视频录制桥接（复用摄像头+麦克风帧，MediaCodec+MediaMuxer 编码 MP4）
        VideoBridge videoBridge = new VideoBridge(webView, getCacheDir());
        audioBridge.setVideoBridge(videoBridge);
        cameraBridge.setVideoBridge(videoBridge);
        webView.addJavascriptInterface(videoBridge, "AionVideo");

        // 原生 BLE 桥接（绕过 WebView 不支持 Web Bluetooth API 的限制）
        webView.addJavascriptInterface(new BleBridge(webView, this), "AionBle");
        ringBleBridge = new AionRingBleBridge(webView, this);
        webView.addJavascriptInterface(ringBleBridge, "AionRingBle");
        miBandBleBridge = new AionMiBandBleBridge(webView, this);
        webView.addJavascriptInterface(miBandBleBridge, "AionMiBand");

        // 图片保存桥接（WebView 不支持 blob URL 下载，用原生方法写入相册）
        webView.addJavascriptInterface(new Object() {
            @JavascriptInterface
            public void save(String base64Data, String filename) {
                Uri inserted = null;
                try {
                    byte[] bytes = Base64.decode(base64Data, Base64.DEFAULT);
                    ImageSaveFormat.Resolved resolved = ImageSaveFormat.resolve(bytes, filename);
                    ContentValues values = new ContentValues();
                    values.put(MediaStore.Images.Media.DISPLAY_NAME, resolved.displayName);
                    values.put(MediaStore.Images.Media.MIME_TYPE, resolved.mimeType);
                    values.put(MediaStore.Images.Media.DATE_TAKEN, System.currentTimeMillis());
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                        values.put(MediaStore.Images.Media.RELATIVE_PATH, "Pictures/Aion");
                        values.put(MediaStore.Images.Media.IS_PENDING, 1);
                    }
                    inserted = getContentResolver().insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values);
                    if (inserted == null) throw new java.io.IOException("MediaStore insert returned null");
                    try (java.io.OutputStream os = getContentResolver().openOutputStream(inserted)) {
                        if (os == null) throw new java.io.IOException("openOutputStream returned null");
                        os.write(bytes);
                    }
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                        ContentValues done = new ContentValues();
                        done.put(MediaStore.Images.Media.IS_PENDING, 0);
                        getContentResolver().update(inserted, done, null, null);
                    }
                    mainHandler.post(() -> Toast.makeText(WebViewActivity.this, "图片已保存到相册", Toast.LENGTH_SHORT).show());
                } catch (Exception e) {
                    if (inserted != null) {
                        try { getContentResolver().delete(inserted, null, null); } catch (Exception ignored) {}
                    }
                    android.util.Log.w("AionImageSaver", "保存图片失败", e);
                    mainHandler.post(() -> Toast.makeText(WebViewActivity.this, "保存图片失败，请重试", Toast.LENGTH_SHORT).show());
                }
            }
        }, "AionImageSaver");
        activeChat = new java.lang.ref.WeakReference<>(this);
        becomingNoisyMonitor = new BecomingNoisyMonitor(this, () -> {
            TtsPlaybackCoordinator.shared.stopAll();
            pauseWebMediaOnAudioNoisy();
        });
        becomingNoisyMonitor.register();
        webView.addJavascriptInterface(new RepairFileBridge(this, targetUrl), "AionRepairFiles");

        webView.addJavascriptInterface(new Object() {
            @JavascriptInterface
            public void open(String url) {
                mainHandler.post(() -> handleNewWindowUrl(url));
            }
        }, "AionExternal");

        // Bounded replay cache controls. The settings page may call these
        // through the top-level WebView bridge without involving the server.
        webView.addJavascriptInterface(new Object() {
            @JavascriptInterface
            public String getInfo() {
                return mediaCacheStore.getInfo().toString();
            }

            @JavascriptInterface
            public void setLimitMb(int limitMb) {
                mediaCacheStore.setLimitMb(limitMb);
            }

            @JavascriptInterface
            public void clear() {
                mediaCacheStore.clear();
                OfflineVoiceLibrary.shared(WebViewActivity.this).clear();
            }
        }, "AppMediaCache");

        // Small JSON snapshots shared by every connection origin. This avoids
        // localStorage's LAN/Tailscale/Cloudflare origin isolation.
        webView.addJavascriptInterface(new Object() {
            @JavascriptInterface
            public String messageEvents() {
                return NativeMessageInbox.read(WebViewActivity.this, targetUrl);
            }

            @JavascriptInterface
            public String get(String key) {
                return sharedJsonStore.get(key);
            }

            @JavascriptInterface
            public void put(String key, String value) {
                sharedJsonStore.put(key, value);
            }
        }, "AppSharedData");

        // 权限请求延迟到页面加载完成后，避免系统弹窗阻塞 WebView 加载
        // 见 onPageFinished → requestPermissionsSequentially()

        WebSettings s = webView.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);               // localStorage
        s.setDatabaseEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false); // 允许自动播放音频（TTS / 闹铃）
        s.setAllowFileAccess(true);
        s.setJavaScriptCanOpenWindowsAutomatically(true);
        s.setSupportMultipleWindows(true);
        // HTTPS/Cloudflare 页面禁止降级加载 HTTP 子资源；纯 HTTP 的 LAN/Tailscale
        // 顶层页面不属于 mixed content，因此两条私网线路不受影响。
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        // Allow WebView to revalidate normal responses. Verified frontend and
        // visual assets use SharedAssetCache, which is independent of hostname.
        s.setCacheMode(WebSettings.LOAD_DEFAULT);
        s.setUserAgentString(s.getUserAgentString() + " AionChatApp/1.0");

        CookieManager cookieManager = CookieManager.getInstance();
        cookieManager.setAcceptCookie(true);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
            cookieManager.setAcceptThirdPartyCookies(webView, true);
        }

        // 让 WebView 的渲染和真实 Chrome 保持一致
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            webView.getSettings().setSafeBrowsingEnabled(true);
        }

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                String scheme = request.getUrl().getScheme();
                // 错误页按钮：重试 / 切换地址
                if ("aion".equals(scheme)) {
                    String host = request.getUrl().getHost();
                    if ("offline-chat".equals(host) && request.isForMainFrame()) {
                        startActivity(new Intent(WebViewActivity.this, OfflineChatActivity.class));
                    } else if ("offline-voice".equals(host) && request.isForMainFrame()) {
                        openOfflineVoice();
                    } else if ("retry".equals(host)) {
                        retryCount = 0;
                        pageLoaded = false;
                        preferCachedMainDocument = false;
                        webView.loadUrl(targetUrl);
                    } else if ("switch".equals(host)) {
                        SharedPreferences prefs = getSharedPreferences("aion_prefs", MODE_PRIVATE);
                        prefs.edit().putBoolean("auto_connect", false).apply();
                        Intent launcherIntent =
                                new Intent(WebViewActivity.this, LauncherActivity.class);
                        launcherIntent.putExtra(
                                LauncherActivity.EXTRA_FORCE_ADDRESS_PICKER, true);
                        startActivity(launcherIntent);
                        finish();
                    }
                    return true;
                }
                return handleExternalNavigation(request.getUrl());
            }

            @Override
            public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                String requestUrl = request.getUrl().toString();
                if (BuildConfig.AION_ACCEPTANCE
                        && ("http".equals(request.getUrl().getScheme()) || "https".equals(request.getUrl().getScheme()))
                        && !AcceptanceEndpoint.sameOrigin(targetUrl, requestUrl)) {
                    return new WebResourceResponse("text/plain", "UTF-8",
                            new java.io.ByteArrayInputStream(new byte[0]));
                }
                boolean offlineMode = isDeviceOffline() || preferCachedMainDocument;
                // 内网配对的顶层页面在线时要向服务器确认，别让缓存盖住首次配对或撤销提示；离线时回退本机已验证副本。
                if (!offlineMode && request.isForMainFrame() && ConnectionEndpoint.isPairedLanUrl(targetUrl, pairedLanUrl)
                        && ConnectionEndpoint.isPairedLanUrl(requestUrl, pairedLanUrl)) {
                    return super.shouldInterceptRequest(view, request);
                }
                if (!offlineMode && (cloudflareReauthState.shouldBypass(
                        targetUrl, requestUrl, request.isForMainFrame(), configuredCloudflareUrl)
                        || (ConnectionEndpoint.shouldBypassCloudflareMainDocument(
                                targetUrl, requestUrl, request.isForMainFrame(), configuredCloudflareUrl)
                                && !hasCloudflareSession(requestUrl)))) {
                    android.util.Log.i("AionWebView",
                            "Bypassing cached Cloudflare document for Access authentication");
                    return super.shouldInterceptRequest(view, request);
                }
                String path = request.getUrl().getPath();
                String host = request.getUrl().getHost();
                if (path == null) return super.shouldInterceptRequest(view, request);
                if (!isAionContentHost(host)) return super.shouldInterceptRequest(view, request);
                WebResourceResponse cached = sharedAssetCache.intercept(
                        request.getUrl(), request.getRequestHeaders(), !offlineMode);
                if (cached != null) return cached;
                WebResourceResponse media = mediaCacheStore.intercept(request, !offlineMode);
                if (media != null) return media;
                return super.shouldInterceptRequest(view, request);
            }

            @Override
            public void onPageStarted(WebView view, String url, Bitmap favicon) {
                super.onPageStarted(view, url, favicon);
                FloatingChatService.setVisiblePage(url == null ? "" : Uri.parse(url).getPath());
                pageLoaded = false;
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                super.onPageFinished(view, url);
                // 过滤掉错误页的 onPageFinished（data: URL）
                if (url != null && !url.startsWith("data:")) {
                    pageLoaded = true;
                    retryCount = 0;
                    // 页面加载成功后，延迟请求权限（串行，不阻塞页面）
                    if (!BuildConfig.AION_ACCEPTANCE && !permissionsRequested) {
                        permissionsRequested = true;
                        mainHandler.postDelayed(() -> requestPermissionsSequentially(0), 1500);
                    }
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.LOLLIPOP) {
                        CookieManager.getInstance().flush();
                    }
                    notifyCloudflareAuthReady(url);
                    updatePairedLanSession(url);
                    runForegroundResumeSync();
                    if (activityResumed) {
                        view.evaluateJavascript(
                                "window.onAionAppForegroundChanged?.(true)", null);
                    }
                    notifyClientUpdateReady();
                }
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                // 只处理主页面加载失败（非子资源）
                if (request.isForMainFrame()) {
                    pageLoaded = false;
                    cloudflareReauthState.reset();
                    if (!preferCachedMainDocument
                            && request.getUrl() != null
                            && isAionContentHost(request.getUrl().getHost())
                            && sharedAssetCache != null
                            && sharedAssetCache.hasCachedDocument(request.getUrl())) {
                        preferCachedMainDocument = true;
                        android.util.Log.i("AionWebView", "主页面连不上服务器，回退到本机缓存副本");
                        view.loadUrl(request.getUrl().toString());
                        return;
                    }
                    android.util.Log.e("AionWebView", "页面加载失败: " + error.getDescription());
                    showErrorPage(view, error.getDescription().toString());
                }
            }

            @Override
            public boolean onRenderProcessGone(WebView view, android.webkit.RenderProcessGoneDetail detail) {
                boolean didCrash = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && detail != null && detail.didCrash();
                android.util.Log.e("AionWebView", "WebView 渲染进程终止 didCrash=" + didCrash + "，尝试仅重建页面以保全推送服务");
                pageLoaded = false;
                if (view != null) {
                    if (view.getParent() instanceof android.view.ViewGroup) {
                        ((android.view.ViewGroup) view.getParent()).removeView(view);
                    }
                    try { view.destroy(); } catch (Exception ignored) {}
                    if (webView == view) webView = null;
                }
                long now = android.os.SystemClock.elapsedRealtime();
                if (now - lastRenderCrashAtMs > 10_000L) {
                    recentRenderCrashCount = 0;
                }
                lastRenderCrashAtMs = now;
                recentRenderCrashCount++;
                if (recentRenderCrashCount <= 2 && !isFinishing() && !isDestroyed()) {
                    mainHandler.post(() -> {
                        if (!isFinishing() && !isDestroyed()) recreate();
                    });
                } else {
                    mainHandler.post(() -> Toast.makeText(WebViewActivity.this, "页面渲染异常，请重新打开小家", Toast.LENGTH_SHORT).show());
                }
                return true;
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            // ── 麦克风+摄像头权限自动授予（给网页 getUserMedia 用） ──
            @Override
            public void onPermissionRequest(final PermissionRequest request) {
                String[] resources = request.getResources();
                boolean needAudio = false, needVideo = false;
                for (String res : resources) {
                    if (PermissionRequest.RESOURCE_AUDIO_CAPTURE.equals(res)) needAudio = true;
                    if (PermissionRequest.RESOURCE_VIDEO_CAPTURE.equals(res)) needVideo = true;
                }
                if (!needAudio && !needVideo) { request.deny(); return; }

                // 检查所需的 Android 权限
                boolean hasAudio = !needAudio || ContextCompat.checkSelfPermission(
                        WebViewActivity.this, Manifest.permission.RECORD_AUDIO)
                        == PackageManager.PERMISSION_GRANTED;
                boolean hasVideo = !needVideo || ContextCompat.checkSelfPermission(
                        WebViewActivity.this, Manifest.permission.CAMERA)
                        == PackageManager.PERMISSION_GRANTED;

                if (hasAudio && hasVideo) {
                    request.grant(resources);
                } else {
                    // 存下来，等权限回调后再授予
                    pendingPermRequest = request;
                    java.util.List<String> missing = new java.util.ArrayList<>();
                    if (!hasAudio) missing.add(Manifest.permission.RECORD_AUDIO);
                    if (!hasVideo) missing.add(Manifest.permission.CAMERA);
                    ActivityCompat.requestPermissions(WebViewActivity.this,
                            missing.toArray(new String[0]), REQ_AUDIO);
                }
            }

            // ── 文件上传（图片/视频/文档选择） ──
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback,
                                             FileChooserParams params) {
                if (fileCallback != null) {
                    try { fileCallback.onReceiveValue(null); } catch (Exception ignored) {}
                    fileCallback = null;
                }
                fileCallback = callback;
                FileChooserIntentFactory.Spec spec = FileChooserIntentFactory.resolve(
                        params != null ? params.getAcceptTypes() : null);
                Intent intent = new Intent(Intent.ACTION_GET_CONTENT);
                intent.addCategory(Intent.CATEGORY_OPENABLE);
                intent.setType(spec.primaryType);
                if (spec.extraMimeTypes != null && spec.extraMimeTypes.length > 0) {
                    intent.putExtra(Intent.EXTRA_MIME_TYPES, spec.extraMimeTypes);
                }
                intent.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
                try {
                    fileChooserLauncher.launch(intent);
                } catch (Exception e) {
                    fileCallback = null;
                    Toast.makeText(WebViewActivity.this, "无法打开文件选择器", Toast.LENGTH_SHORT).show();
                    return false;
                }
                return true;
            }

            @Override
            public boolean onCreateWindow(WebView view, boolean isDialog, boolean isUserGesture,
                                          Message resultMsg) {
                WebView.HitTestResult hit = view.getHitTestResult();
                String hitUrl = hit != null ? hit.getExtra() : null;
                if (handleNewWindowUrl(hitUrl)) {
                    return false;
                }

                WebView popup = new WebView(WebViewActivity.this);
                popup.setWebViewClient(new WebViewClient() {
                    @Override
                    public boolean shouldOverrideUrlLoading(WebView popupView, WebResourceRequest request) {
                        handleNewWindowUrl(request.getUrl() == null ? null : request.getUrl().toString());
                        popupView.destroy();
                        return true;
                    }

                    @SuppressWarnings("deprecation")
                    @Override
                    public boolean shouldOverrideUrlLoading(WebView popupView, String url) {
                        handleNewWindowUrl(url);
                        popupView.destroy();
                        return true;
                    }

                    @Override
                    public void onPageStarted(WebView popupView, String url, Bitmap favicon) {
                        if (handleNewWindowUrl(url)) {
                            popupView.stopLoading();
                            popupView.destroy();
                        }
                    }
                });
                WebView.WebViewTransport transport = (WebView.WebViewTransport) resultMsg.obj;
                transport.setWebView(popup);
                resultMsg.sendToTarget();
                return true;
            }

            // ── 控制台日志（方便调试） ──
            @Override
            public boolean onConsoleMessage(ConsoleMessage msg) {
                android.util.Log.d("AionWebView",
                        msg.message() + " -- line " + msg.lineNumber() + " of " + msg.sourceId());
                return true;
            }
        });

        // 加载目标 URL
        // Cached active documents render immediately. Version discovery and
        // staging happen in the background and never hold the first frame.
        loadTargetUrlOnce();
        maybeRefreshClientAssets(true);
    }

    private boolean isDeviceOffline() {
        android.net.ConnectivityManager connectivity = getSystemService(android.net.ConnectivityManager.class);
        return connectivity != null && connectivity.getActiveNetwork() == null;
    }

    private void loadTargetUrlOnce() {
        if (initialPageLoadStarted || webView == null) return;
        initialPageLoadStarted = true;
        sharedAssetCache.freezeForPageLoad();
        if (!isDeviceOffline() && !hasCloudflareSession(targetUrl)) {
            // 首次由页面进入登录，后台清单检查不要并发重开同一个登录页。
            cloudflareReauthState.begin(targetUrl, configuredCloudflareUrl);
        }
        webView.loadUrl(targetUrl);
    }

    private boolean isAionContentHost(String host) {
        return ConnectionEndpoint.isAllowedContentHost(host, targetUrl);
    }

    private boolean isAllowedInWebViewHost(String host) {
        return isAionContentHost(host)
                || (ConnectionEndpoint.isCloudflareUrl(targetUrl, configuredCloudflareUrl)
                    && ConnectionEndpoint.isCloudflareAccessHost(host));
    }

    private boolean handleExternalNavigation(Uri uri) {
        if (uri == null) return false;
        if (BuildConfig.AION_ACCEPTANCE) return !AcceptanceEndpoint.sameOrigin(targetUrl, uri.toString());
        if (isAllowedInWebViewHost(uri.getHost())) {
            return false;
        }
        openExternalUrl(uri);
        return true;
    }

    private boolean handleNewWindowUrl(String url) {
        if (url == null || url.trim().isEmpty()) return false;
        Uri uri;
        try {
            uri = Uri.parse(url);
        } catch (Exception e) {
            return false;
        }
        if (BuildConfig.AION_ACCEPTANCE) {
            if (AcceptanceEndpoint.sameOrigin(targetUrl, url)) webView.loadUrl(url);
            return true;
        }
        if (isAllowedInWebViewHost(uri.getHost())) {
            webView.loadUrl(uri.toString());
        } else {
            openExternalUrl(uri);
        }
        return true;
    }

    private void openExternalUrl(Uri uri) {
        try {
            Intent intent = new Intent(Intent.ACTION_VIEW, uri);
            intent.addCategory(Intent.CATEGORY_BROWSABLE);
            startActivity(intent);
        } catch (ActivityNotFoundException e) {
            Toast.makeText(this, "没有可打开此链接的应用", Toast.LENGTH_SHORT).show();
        } catch (Exception e) {
            Toast.makeText(this, "无法打开链接", Toast.LENGTH_SHORT).show();
        }
    }

    private boolean isAionAccessibilityEnabled() {
        return AionAccessibilityService.isEnabledInSettings(this);
    }

    /**
     * 加载失败时显示错误页：自动重试 + 手动按钮
     */
    private void showErrorPage(WebView view, String errorMsg) {
        String offlineButton = "<button onclick='window.location.href=\"aion://offline-voice\"'"
                + " style='padding:10px 28px;margin:12px 0;border-radius:10px'>最近听过 · 离线语音</button>"
                + "<button onclick='window.location.href=\"aion://offline-chat\"'"
                + " style='padding:10px 28px;margin:4px 0;border-radius:10px'>离线聊天</button>";
        if (retryCount < MAX_RETRY) {
            retryCount++;
            int delay = Math.min(retryCount * 2000, 8000); // 2s, 4s, 6s, 8s, 8s
            android.util.Log.i("AionWebView", "自动重试 " + retryCount + "/" + MAX_RETRY + "，" + delay + "ms 后重试");
            String retryHtml = "<html><body style='background:#1a1a2e;color:#e0e0e0;font-family:sans-serif;"
                    + "display:flex;flex-direction:column;align-items:center;justify-content:center;height:100vh;margin:0;'>"
                    + "<div style='font-size:48px;margin-bottom:16px'>📡</div>"
                    + "<div style='font-size:16px;margin-bottom:8px'>正在连接服务器...</div>"
                    + "<div style='font-size:13px;color:#888;margin-bottom:4px'>第 " + retryCount + " 次重试（最多 " + MAX_RETRY + " 次）</div>"
                    + "<div style='font-size:12px;color:#666'>" + errorMsg + "</div>"
                    + offlineButton
                    + "</body></html>";
            view.loadDataWithBaseURL(null, retryHtml, "text/html", "utf-8", null);
            mainHandler.postDelayed(() -> {
                if (webView != null && !pageLoaded) {
                    webView.loadUrl(targetUrl);
                }
            }, delay);
        } else {
            // 重试耗尽，显示手动操作页面
            String failHtml = "<html><body style='background:#1a1a2e;color:#e0e0e0;font-family:sans-serif;"
                    + "display:flex;flex-direction:column;align-items:center;justify-content:center;height:100vh;margin:0;'>"
                    + "<div style='font-size:48px;margin-bottom:16px'>😵</div>"
                    + "<div style='font-size:16px;margin-bottom:8px'>无法连接到服务器</div>"
                    + "<div style='font-size:13px;color:#888;margin-bottom:16px'>" + errorMsg + "</div>"
                    + "<div style='font-size:12px;color:#888;margin-bottom:20px'>" + targetUrl + "</div>"
                    + "<button onclick='window.location.href=\"aion://retry\"' style='padding:12px 32px;font-size:15px;"
                    + "border:none;border-radius:10px;background:#e07c5c;color:white;cursor:pointer;margin-bottom:10px'>🔄 重新连接</button>"
                    + "<button onclick='window.location.href=\"aion://switch\"' style='padding:10px 28px;font-size:14px;"
                    + "border:1px solid #555;border-radius:10px;background:transparent;color:#aaa;cursor:pointer'>切换地址</button>"
                    + offlineButton
                    + "</body></html>";
            view.loadDataWithBaseURL(null, failHtml, "text/html", "utf-8", null);
        }
    }

    // ── 串行权限请求链：页面加载后依次请求，每次只弹一个 ──
    private static final int PERM_STEP_NOTIFICATION = 0;
    private static final int PERM_STEP_AUDIO = 1;
    private static final int PERM_STEP_CAMERA = 2;
    private static final int PERM_STEP_LOCATION = 3;
    private static final int PERM_STEP_ACTIVITY_RECOGNITION = 4;
    private static final int PERM_STEP_BLUETOOTH = 5;
    private static final int PERM_STEP_BATTERY = 6;
    private static final int PERM_STEP_DONE = 7;
    private static final int REQ_BLUETOOTH = 4001;
    private static final int REQ_ACTIVITY_RECOGNITION = 4002;

    /**
     * 串行请求权限：step 0→通知, 1→麦克风, 2→定位, 3→蓝牙, 4→电池优化
     * 每一步完成后在 onRequestPermissionsResult 中调用下一步
     */
    private void requestPermissionsSequentially(int step) {
        if (step >= PERM_STEP_DONE) return;

        switch (step) {
            case PERM_STEP_NOTIFICATION:
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU
                        && ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                        != PackageManager.PERMISSION_GRANTED) {
                    ActivityCompat.requestPermissions(this,
                            new String[]{Manifest.permission.POST_NOTIFICATIONS}, 2001);
                    return; // 等回调
                }
                requestPermissionsSequentially(PERM_STEP_AUDIO);
                break;

            case PERM_STEP_AUDIO:
                if (ContextCompat.checkSelfPermission(this, Manifest.permission.RECORD_AUDIO)
                        != PackageManager.PERMISSION_GRANTED) {
                    ActivityCompat.requestPermissions(this,
                            new String[]{Manifest.permission.RECORD_AUDIO}, REQ_AUDIO);
                    return;
                }
                requestPermissionsSequentially(PERM_STEP_CAMERA);
                break;

            case PERM_STEP_CAMERA:
                if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA)
                        != PackageManager.PERMISSION_GRANTED) {
                    ActivityCompat.requestPermissions(this,
                            new String[]{Manifest.permission.CAMERA}, REQ_CAMERA);
                    return;
                }
                requestPermissionsSequentially(PERM_STEP_LOCATION);
                break;

            case PERM_STEP_LOCATION:
                if (ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION)
                        != PackageManager.PERMISSION_GRANTED) {
                    ActivityCompat.requestPermissions(this,
                            new String[]{
                                    Manifest.permission.ACCESS_FINE_LOCATION,
                                    Manifest.permission.ACCESS_COARSE_LOCATION
                            }, REQ_LOCATION);
                    return;
                }
                // 前台定位已有，尝试后台定位
                requestBackgroundLocationOrNext();
                break;

            case PERM_STEP_ACTIVITY_RECOGNITION:
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
                        && ContextCompat.checkSelfPermission(this, Manifest.permission.ACTIVITY_RECOGNITION)
                        != PackageManager.PERMISSION_GRANTED) {
                    ActivityCompat.requestPermissions(this,
                            new String[]{Manifest.permission.ACTIVITY_RECOGNITION}, REQ_ACTIVITY_RECOGNITION);
                    return;
                }
                requestPermissionsSequentially(PERM_STEP_BLUETOOTH);
                break;

            case PERM_STEP_BLUETOOTH:
                requestBluetoothOrNext();
                break;

            case PERM_STEP_BATTERY:
                requestBatteryOptimization();
                // 电池优化是 startActivity，没有回调，直接结束
                break;
        }
    }

    private void requestBackgroundLocationOrNext() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q
                && ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_BACKGROUND_LOCATION)
                != PackageManager.PERMISSION_GRANTED) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                new AlertDialog.Builder(this)
                        .setTitle("需要后台定位权限")
                        .setMessage("为了在后台持续上报位置信息，请在接下来的设置中选择「始终允许」")
                        .setPositiveButton("去设置", (d, w) -> {
                            ActivityCompat.requestPermissions(this,
                                    new String[]{Manifest.permission.ACCESS_BACKGROUND_LOCATION},
                                    REQ_BACKGROUND_LOCATION);
                        })
                        .setNegativeButton("跳过", (d, w) -> {
                            requestPermissionsSequentially(PERM_STEP_ACTIVITY_RECOGNITION);
                        })
                        .show();
                return;
            } else {
                ActivityCompat.requestPermissions(this,
                        new String[]{Manifest.permission.ACCESS_BACKGROUND_LOCATION},
                        REQ_BACKGROUND_LOCATION);
                return;
            }
        }
        requestPermissionsSequentially(PERM_STEP_ACTIVITY_RECOGNITION);
    }

    private void requestBluetoothOrNext() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            boolean needScan = ContextCompat.checkSelfPermission(this, "android.permission.BLUETOOTH_SCAN")
                    != PackageManager.PERMISSION_GRANTED;
            boolean needConnect = ContextCompat.checkSelfPermission(this, "android.permission.BLUETOOTH_CONNECT")
                    != PackageManager.PERMISSION_GRANTED;
            if (needScan || needConnect) {
                java.util.List<String> perms = new java.util.ArrayList<>();
                if (needScan) perms.add("android.permission.BLUETOOTH_SCAN");
                if (needConnect) perms.add("android.permission.BLUETOOTH_CONNECT");
                ActivityCompat.requestPermissions(this,
                        perms.toArray(new String[0]), REQ_BLUETOOTH);
                return;
            }
        }
        requestPermissionsSequentially(PERM_STEP_BATTERY);
    }

    // ── Android 权限回调：完成后继续下一步 ──
    @Override
    public void onRequestPermissionsResult(int code, @NonNull String[] perms, @NonNull int[] results) {
        super.onRequestPermissionsResult(code, perms, results);
        if (code == REQ_AUDIO && results.length > 0
                && results[0] == PackageManager.PERMISSION_GRANTED) {
            if (pendingPermRequest != null) {
                pendingPermRequest.grant(pendingPermRequest.getResources());
                pendingPermRequest = null;
            }
        }

        // 根据 requestCode 继续下一步
        switch (code) {
            case 2001: // POST_NOTIFICATIONS
                requestPermissionsSequentially(PERM_STEP_AUDIO);
                break;
            case REQ_AUDIO:
                requestPermissionsSequentially(PERM_STEP_CAMERA);
                break;
            case REQ_CAMERA:
                requestPermissionsSequentially(PERM_STEP_LOCATION);
                break;
            case REQ_LOCATION:
                if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) {
                    requestBackgroundLocationOrNext();
                } else {
                    requestPermissionsSequentially(PERM_STEP_BLUETOOTH);
                }
                break;
            case REQ_BACKGROUND_LOCATION:
                requestPermissionsSequentially(PERM_STEP_ACTIVITY_RECOGNITION);
                break;
            case REQ_ACTIVITY_RECOGNITION:
                requestPermissionsSequentially(PERM_STEP_BLUETOOTH);
                break;
            case REQ_BLUETOOTH:
                requestPermissionsSequentially(PERM_STEP_BATTERY);
                break;
        }
    }

    // ── 返回键 / 手势返回 ──
    @SuppressWarnings("deprecation")
    @Override
    public void onBackPressed() {
        // 统一由 JS 判断当前页面状态，决定导航到 Home 还是弹对话框
        webView.evaluateJavascript(
            "(function(){ if(typeof handleNativeBack==='function') return handleNativeBack(); return 'dialog'; })()",
            value -> runOnUiThread(() -> {
                if ("\"dialog\"".equals(value)) {
                    showExitDialog();
                }
                // "handled" = JS 已导航到 Home，无需额外操作
            })
        );
    }

    private void showExitDialog() {
        new AlertDialog.Builder(this, R.style.Theme_AionChat_Dialog)
            .setTitle(getString(R.string.app_name))
            .setMessage("要切换连接地址还是退出？")
            .setPositiveButton("切换地址", (d, w) -> {
                SharedPreferences prefs = getSharedPreferences("aion_prefs", MODE_PRIVATE);
                prefs.edit().putBoolean("auto_connect", false).apply();
                Intent launcherIntent = new Intent(this, LauncherActivity.class);
                launcherIntent.putExtra(
                        LauncherActivity.EXTRA_FORCE_ADDRESS_PICKER, true);
                startActivity(launcherIntent);
                finish();
            })
            .setNegativeButton("退出", (d, w) -> finish())
            .setNeutralButton("取消", null)
            .show();
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        if (BuildConfig.AION_ACCEPTANCE) {
            String requested = intent.getStringExtra("url");
            if (AcceptanceEndpoint.sameOrigin(
                    getSharedPreferences("aion_prefs", MODE_PRIVATE).getString("saved_url", null), requested)) {
                setIntent(intent);
                recreate();
            }
            return;
        }
        if (openOfflineShortcut(intent.getAction())) return;
        String stewardPath = intent.getStringExtra(StewardReminder.EXTRA);
        String stewardDestination = StewardReminder.destination(targetUrl, stewardPath);
        if (stewardDestination != null && webView != null) {
            navigateToNotificationDestination(stewardPath, stewardDestination);
            return;
        }
        String notifPath = intent.getStringExtra(NotificationRoutePolicy.EXTRA_PATH);
        String notifDestination = NotificationRoutePolicy.destination(targetUrl, notifPath);
        if (notifDestination != null && webView != null) {
            navigateToNotificationDestination(notifPath, notifDestination);
            return;
        }
        if (!intent.hasExtra(AttentionCall.EXTRA_MESSAGE)) return;
        setIntent(intent);
        String callUrl = intent.getStringExtra("url");
        if (callUrl != null && webView != null) {
            targetUrl = WebViewLaunchPolicy.toShellUrl(callUrl);
            pageLoaded = false;
            sharedAssetCache.freezeForPageLoad();
            webView.loadUrl(targetUrl);
        }
        if (attentionCallDialog != null) {
            attentionCallDialog.dismiss();
            attentionCallDialog = null;
        }
        if (activityResumed) showAttentionCall();
    }

    private void navigateToNotificationDestination(String path, String fallbackUrl) {
        if (webView == null) return;
        String script = pageLoaded ? NotificationRoutePolicy.inPageNavigationScript(path) : null;
        if (script != null) {
            webView.evaluateJavascript(script, value -> {
                if ("\"handled\"".equals(value)) return;
                reloadNotificationDestination(fallbackUrl);
            });
            return;
        }
        reloadNotificationDestination(fallbackUrl);
    }

    private void reloadNotificationDestination(String url) {
        if (webView == null || url == null || url.isEmpty()) return;
        targetUrl = url;
        pageLoaded = false;
        sharedAssetCache.freezeForPageLoad();
        webView.loadUrl(targetUrl);
    }

    private void openOfflineVoice() {
        startActivity(new Intent(this, OfflineVoiceActivity.class));
    }

    private boolean openOfflineShortcut(String action) {
        if (OfflineVoiceLibrary.SHORTCUT_ACTION.equals(action)) openOfflineVoice();
        else if (OfflineChatStore.ACTION.equals(action)) startActivity(new Intent(this, OfflineChatActivity.class));
        else return false;
        return true;
    }

    private void installOfflineChatBridge() {
        if (!androidx.webkit.WebViewFeature.isFeatureSupported(androidx.webkit.WebViewFeature.WEB_MESSAGE_LISTENER)) return;
        SharedPreferences prefs = getSharedPreferences("aion_prefs", MODE_PRIVATE);
        String archiveOrigin = prefs.getString("offline_chat_archive_origin", "");
        String normalizedOrigin = ConnectionEndpoint.normalizeBoundArchiveKey(
                archiveOrigin, configuredCloudflareUrl, pairedLanUrl);
        if (!normalizedOrigin.equals(archiveOrigin)) {
            archiveOrigin = normalizedOrigin;
            prefs.edit().putString("offline_chat_archive_origin", archiveOrigin).apply();
        }
        if (archiveOrigin.isEmpty()) {
            String saved = prefs.getString("saved_url", "");
            archiveOrigin = offlineArchiveKey(Uri.parse(saved));
            if (!archiveOrigin.isEmpty()) prefs.edit().putString("offline_chat_archive_origin", archiveOrigin).apply();
        }
        // 同一小家地址下的聊天 iframe 也要能写入；外部网页和跨站 iframe 不接受。
        androidx.webkit.WebViewCompat.addWebMessageListener(webView, "AionOfflineChatSink",
                java.util.Collections.singleton("*"), (view, message, origin, mainFrame, reply) -> {
                    if (!isOfflineChatOrigin(view, origin)) return;
                    if (message.getType() != androidx.webkit.WebMessageCompat.TYPE_STRING) return;
                    String payload = message.getData();
                    if (payload == null || payload.length() > 1_600_000) return;
                    String bound = ConnectionEndpoint.normalizeBoundArchiveKey(
                            prefs.getString("offline_chat_archive_origin", ""),
                            configuredCloudflareUrl, pairedLanUrl);
                    String key = offlineArchiveKey(origin);
                    if (!bound.isEmpty() && !bound.equals(key)) return;
                    if (!key.isEmpty() && !key.equals(prefs.getString("offline_chat_archive_origin", ""))) {
                        prefs.edit().putString("offline_chat_archive_origin", key).apply();
                    }
                    OfflineChatStore.IO.execute(() -> {
                        try { OfflineChatStore.shared(getApplicationContext()).apply(payload); }
                        catch (Exception error) { android.util.Log.w("OfflineChat", "保存离线聊天副本失败", error); }
                    });
                });
        androidx.webkit.WebViewCompat.WebMessageListener readArchive = (view, message, origin, mainFrame, reply) -> {
                    if (!isOfflineChatOrigin(view, origin) || message.getType() != androidx.webkit.WebMessageCompat.TYPE_STRING) return;
                    String payload = message.getData();
                    if (payload == null || payload.length() > 2048) return;
                    String boundKey = ConnectionEndpoint.normalizeBoundArchiveKey(
                            prefs.getString("offline_chat_archive_origin", ""),
                            configuredCloudflareUrl, pairedLanUrl);
                    boolean bound = !boundKey.isEmpty() && offlineArchiveKey(origin).equals(boundKey);
                    OfflineChatStore.IO.execute(() -> {
                        try {
                            org.json.JSONObject request = new org.json.JSONObject(payload);
                            org.json.JSONObject result = new org.json.JSONObject().put("requestId", request.optString("requestId"));
                            if (bound) {
                                try { result.put("rows", OfflineChatStore.shared(getApplicationContext()).read(request)); }
                                catch (Exception error) {
                                    result.put("error", "暂时读不到本机聊天副本");
                                    android.util.Log.w("OfflineChat", "读取离线聊天副本失败", error);
                                }
                            }
                            view.post(() -> {
                                if (!isFinishing() && isOfflineChatOrigin(view, origin)) reply.postMessage(result.toString());
                            });
                        } catch (Exception error) { android.util.Log.w("OfflineChat", "读取离线聊天副本失败", error); }
                    });
                };
        // 旧缓存的网页仍可读；新网页只在识别到新桥时发送向后翻页的游标。
        androidx.webkit.WebViewCompat.addWebMessageListener(webView, "AionOfflineChatRead",
                java.util.Collections.singleton("*"), readArchive);
        androidx.webkit.WebViewCompat.addWebMessageListener(webView, "AionOfflineChatReadV2",
                java.util.Collections.singleton("*"), readArchive);
    }

    private boolean isOfflineChatOrigin(WebView view, Uri origin) {
        String url = view.getUrl();
        String actual = offlineOrigin(origin);
        return url != null && !actual.isEmpty() && isAionContentHost(origin.getHost())
                && actual.equals(offlineOrigin(Uri.parse(url)));
    }

    private static String offlineOrigin(Uri uri) {
        int port = offlineOriginPort(uri);
        if (uri.getHost() == null || port < 0
                || !("http".equals(uri.getScheme()) || "https".equals(uri.getScheme()))) return "";
        return uri.getScheme() + "://" + uri.getHost().toLowerCase(java.util.Locale.ROOT) + ":" + port;
    }

    private String offlineArchiveKey(Uri uri) {
        return uri == null ? "" : ConnectionEndpoint.offlineArchiveKey(
                uri.toString(), configuredCloudflareUrl, pairedLanUrl);
    }

    private static int offlineOriginPort(Uri uri) {
        if (uri.getPort() >= 0) return uri.getPort();
        if ("https".equals(uri.getScheme())) return 443;
        if ("http".equals(uri.getScheme())) return 80;
        return -1;
    }

    private void showAttentionCall() {
        if (isFinishing() || attentionCallDialog != null) return;
        String message = getIntent().getStringExtra(AttentionCall.EXTRA_MESSAGE);
        if (message == null || message.trim().isEmpty()) return;
        attentionCallDialog = AttentionCallDialog.show(this, message, () -> {
            getIntent().removeExtra(AttentionCall.EXTRA_MESSAGE);
            attentionCallDialog = null;
        });
    }

    @Override
    protected void onResume() {
        super.onResume();
        if (ttsAudioBridge != null) ttsAudioBridge.setForeground(true);
        AppSupervisionRuntime runtime = AppSupervisionRuntime.get();
        if (runtime != null) runtime.onAionsHomeForegroundChanged(true);
        activityResumed = true;
        visibleChat = new java.lang.ref.WeakReference<>(this);
        FloatingChatService.setAppForeground(true);
        FloatingChatBridge.resume(this);
        showAttentionCall();
        setNativeCameraForeground(true);
        // 告诉推送服务：前台已打开，不需要弹通知
        notifyServiceForeground(true);
        if (ringBleBridge != null) {
            ringBleBridge.resumeHealthPageConnection();
        }
        // 回到前台：重连 WebSocket（如需要），并补拉当前会话，避免 WebView 后台冻结漏消息。
        if (webView != null && pageLoaded) {
            webView.evaluateJavascript(ForegroundResumeSyncScript.build(), null);
            webView.evaluateJavascript(
                    "window.onAionAppForegroundChanged?.(true)", null);
        }
        if (privateMemoBridge != null) privateMemoBridge.sync();
        if (!BuildConfig.AION_ACCEPTANCE) WidgetStateSyncClient.sync(this);
        maybeRefreshClientAssets(false);
    }

    @Override
    protected void onPause() {
        super.onPause();
        if (localAsrBridge != null) localAsrBridge.cancelActive();
        if (ttsAudioBridge != null) ttsAudioBridge.setForeground(false);
        AppSupervisionRuntime runtime = AppSupervisionRuntime.get();
        if (runtime != null) runtime.onAionsHomeForegroundChanged(false);
        activityResumed = false;
        if (visibleChat.get() == this) visibleChat.clear();
        FloatingChatService.setAppForeground(false);
        setNativeCameraForeground(false);
        if (webView != null) {
            webView.evaluateJavascript(
                    "window.onAionAppForegroundChanged?.(false)", null);
        }
        releasePhoneCameraPreview();
        if (ringBleBridge != null) {
            ringBleBridge.releaseForBackgroundSync();
        }
        // 告诉推送服务：前台已关闭，需要弹通知
        notifyServiceForeground(false);
    }

    @Override
    public void pauseForEvent(Runnable released) {
        runOnUiThread(() -> {
            try {
                releasePhoneCameraMonitorPreview();
                if (webView != null) {
                    webView.evaluateJavascript(
                            "window.onAionPhoneCameraCaptureState?.(true)", null);
                }
            } finally {
                released.run();
            }
        });
    }

    @Override
    public void resumeAfterEvent() {
        runOnUiThread(() -> {
            if (webView != null) {
                webView.evaluateJavascript(
                        "window.onAionPhoneCameraCaptureState?.(false)", null);
            }
        });
    }

    private void releasePhoneCameraPreview() {
        if (cameraBridge != null) cameraBridge.stop();
        if (phoneCameraBridge != null) phoneCameraBridge.pausePreview();
    }

    private void setNativeCameraForeground(boolean foreground) {
        if (cameraBridge != null) cameraBridge.setAppForeground(foreground);
        if (phoneCameraBridge != null) {
            phoneCameraBridge.setAppForeground(foreground);
        }
    }

    private void releasePhoneCameraMonitorPreview() {
        if (phoneCameraBridge == null || !phoneCameraBridge.isPreviewVisible()) return;
        releasePhoneCameraPreview();
    }

    private void runForegroundResumeSync() {
        if (webView != null && pageLoaded) {
            webView.evaluateJavascript(ForegroundResumeSyncScript.build(), null);
        }
    }

    private void notifyServiceForeground(boolean active) {
        if (BuildConfig.AION_ACCEPTANCE) return;
        Intent intent = new Intent(this, AionPushService.class);
        intent.putExtra("action", PushServiceStartPolicy.ACTION_SET_FOREGROUND);
        intent.putExtra("active", active);
        if (targetUrl != null) intent.putExtra("url", targetUrl);
        startService(intent);
    }

    private void startPushService(String url) {
        if (BuildConfig.AION_ACCEPTANCE) return;
        Intent serviceIntent = new Intent(this, AionPushService.class);
        serviceIntent.putExtra("url", url);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            startForegroundService(serviceIntent);
        } else {
            startService(serviceIntent);
        }
    }

    private boolean hasCloudflareSession(String pageUrl) {
        String cookieUrl = ConnectionEndpoint.cloudflareCookieUrl(pageUrl, configuredCloudflareUrl);
        if (cookieUrl == null) return false;
        try {
            return ConnectionEndpoint.hasCloudflareAccessCookie(
                    CookieManager.getInstance().getCookie(cookieUrl));
        } catch (RuntimeException ignored) {
            return false;
        }
    }

    private void updatePairedLanSession(String url) {
        if (!ConnectionEndpoint.isPairedLanUrl(targetUrl, pairedLanUrl)
                || !ConnectionEndpoint.isPairedLanUrl(url, pairedLanUrl)) return;
        String path = Uri.parse(url).getPath();
        if (path != null && path.startsWith("/device-access")) {
            lanSessionReady = false;
            return;
        }
        boolean authenticated = ConnectionEndpoint.hasLanSessionCookie(
                CookieManager.getInstance().getCookie(url));
        if (authenticated && !lanSessionReady) {
            lanSessionReady = true;
            startPushService(targetUrl);
            maybeRefreshClientAssets(true);
        }
    }

    private void notifyCloudflareAuthReady(String pageUrl) {
        try {
            if (!ConnectionEndpoint.isCloudflareUrl(targetUrl, configuredCloudflareUrl)
                    || !hasCloudflareSession(pageUrl)) return;
            cloudflareReauthState.reset();
            Intent intent = new Intent(this, AionPushService.class);
            intent.putExtra("action", AionPushService.ACTION_REFRESH_CLOUDFLARE_AUTH);
            intent.putExtra("url", targetUrl);
            startService(intent);
            // Retry at most once if the cold-start check raced the Access cookie.
            if (!cloudflareAuthManifestRetried) {
                cloudflareAuthManifestRetried = true;
                mainHandler.postDelayed(() -> maybeRefreshClientAssets(true), 1000);
            }
        } catch (Exception e) {
            android.util.Log.w("AionWebView", "Cloudflare auth sync failed: "
                    + e.getClass().getSimpleName());
        }
    }

    private void maybeRefreshClientAssets(boolean force) {
        if (sharedAssetCache == null || targetUrl == null || targetUrl.isEmpty()
                || clientAssetRefreshInFlight || isDeviceOffline()) return;
        SharedPreferences prefs = getSharedPreferences("aion_prefs", MODE_PRIVATE);
        long now = System.currentTimeMillis();
        long last = prefs.getLong(CLIENT_ASSET_LAST_CHECK, 0L);
        if (!force && now - last < CLIENT_ASSET_CHECK_INTERVAL_MS) return;
        clientAssetRefreshInFlight = true;
        sharedAssetCache.refreshManifest(targetUrl, configuredCloudflareUrl,
                result -> mainHandler.post(() -> {
                    clientAssetRefreshInFlight = false;
                    if (result == SharedAssetCache.RefreshResult.AUTH_REQUIRED) {
                        beginCloudflareReauthentication();
                        return;
                    }
                    if (result == SharedAssetCache.RefreshResult.REFRESHED
                            || result == SharedAssetCache.RefreshResult.UP_TO_DATE) {
                        prefs.edit().putLong(CLIENT_ASSET_LAST_CHECK, System.currentTimeMillis()).apply();
                        preferCachedMainDocument = false;
                    }
                    if (result == SharedAssetCache.RefreshResult.REFRESHED) {
                        pendingClientUpdateReady = true;
                        notifyClientUpdateReady();
                    }
                }));
    }

    private void beginCloudflareReauthentication() {
        if (webView == null || !cloudflareReauthState.begin(targetUrl, configuredCloudflareUrl)) return;
        android.util.Log.i("AionWebView", "Opening Cloudflare Access authentication");
        pageLoaded = false;
        webView.loadUrl(targetUrl);
    }

    private void notifyClientUpdateReady() {
        if (!pendingClientUpdateReady || webView == null || !pageLoaded) return;
        pendingClientUpdateReady = false;
        webView.evaluateJavascript(
                "window.dispatchEvent(new CustomEvent('aion-client-update-ready'));", null);
    }

    private void requestBatteryOptimization() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
            try {
                if (pm != null && !pm.isIgnoringBatteryOptimizations(getPackageName())) {
                    Intent intent = new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS);
                    intent.setData(Uri.parse("package:" + getPackageName()));
                    startActivity(intent);
                }
            } catch (Exception e) {
                android.util.Log.w("AionWebView", "电池优化引导失败: " + e.getMessage());
            }
        }
    }

    private static final int REQ_LOCATION = 3001;
    private static final int REQ_BACKGROUND_LOCATION = 3002;

    /** 根据文件扩展名推断 MIME 类型 */
    private String guessMimeType(String path) {
        if (path.endsWith(".png"))  return "image/png";
        if (path.endsWith(".jpg") || path.endsWith(".jpeg")) return "image/jpeg";
        if (path.endsWith(".svg"))  return "image/svg+xml";
        if (path.endsWith(".ico"))  return "image/x-icon";
        if (path.endsWith(".webp")) return "image/webp";
        if (path.endsWith(".js"))   return "application/javascript";
        if (path.endsWith(".css"))  return "text/css";
        if (path.endsWith(".json")) return "application/json";
        if (path.endsWith(".mp3"))  return "audio/mpeg";
        if (path.endsWith(".mp4"))  return "video/mp4";
        return "application/octet-stream";
    }

    @Override
    protected void onDestroy() {
        if (activeChat.get() == this) activeChat.clear();
        if (visibleChat.get() == this) visibleChat.clear();
        if (becomingNoisyMonitor != null) {
            becomingNoisyMonitor.unregister();
            becomingNoisyMonitor = null;
        }
        if (localAsrBridge != null) localAsrBridge.shutdown();
        if (attentionCallDialog != null) attentionCallDialog.dismiss();
        mainHandler.removeCallbacksAndMessages(null);
        PhoneCameraPreviewCoordinator.shared().unregister(this);
        releasePhoneCameraPreview();
        if (phoneCameraBridge != null) {
            phoneCameraBridge.close();
            phoneCameraBridge = null;
        }
        cameraBridge = null;
        if (ringBleBridge != null) {
            ringBleBridge.close();
            ringBleBridge = null;
        }
        if (miBandBleBridge != null) {
            miBandBleBridge.destroy();
            miBandBleBridge = null;
        }
        if (mediaCacheStore != null) mediaCacheStore.shutdown();
        if (ttsAudioBridge != null) {
            ttsAudioBridge.shutdown();
            ttsAudioBridge = null;
        }
        if (webView != null) {
            webView.destroy();
        }
        super.onDestroy();
    }
}
