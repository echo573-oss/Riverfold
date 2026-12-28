package com.aion.chat;

import android.content.Intent;
import android.content.SharedPreferences;
import android.os.Build;
import android.os.Bundle;
import android.text.InputType;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.TextView;

import androidx.appcompat.app.AlertDialog;
import androidx.appcompat.app.AppCompatActivity;

import com.aion.chat.homecoming.HomecomingActivity;
import com.aion.chat.homecoming.HomecomingBackupScheduler;
import com.aion.chat.homecoming.HomecomingModeStore;
import com.aion.chat.homecoming.HomecomingReturnPackageRepository;

/**
 * 启动页 — 选择连接地址（家庭WiFi / Cloudflare / 户外Tailscale）
 */
public class LauncherActivity extends AppCompatActivity {
    private HomecomingBackupScheduler homecomingBackupScheduler;

    public static final String EXTRA_FORCE_ADDRESS_PICKER = "force_address_picker";
    private static final String PREFS       = "aion_prefs";
    private static final String KEY_URL     = "saved_url";
    private static final String KEY_AUTO    = "auto_connect";

    // ★ 在这里修改你的连接地址
    static final String URL_HOME       = "http://192.168.3.39:8080/chat";
    static final String URL_OUTDOOR    = "http://100.66.80.37:8080/chat";

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        if (BuildConfig.AION_ACCEPTANCE) {
            showAcceptanceConnection();
            return;
        }

        boolean forceAddressPicker = getIntent().getBooleanExtra(
                EXTRA_FORCE_ADDRESS_PICKER, false);
        HomecomingModeStore homecomingMode = new HomecomingModeStore(this);
        if (homecomingMode.isActive()
                || homecomingMode.isFrozen()
                || homecomingMode.isFreezing()) {
            startActivity(new Intent(this, HomecomingActivity.class));
            finish();
            return;
        }
        String rawNotifPath = getIntent().getStringExtra(NotificationRoutePolicy.EXTRA_PATH);
        final String notifPath = NotificationRoutePolicy.isAllowedPath(rawNotifPath) ? rawNotifPath : "";

        if (LauncherResumePolicy.shouldFinishWithoutLaunching(
                isTaskRoot(), forceAddressPicker)) {
            if (!notifPath.isEmpty()) {
                Intent forward = new Intent(this, WebViewActivity.class);
                forward.addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
                forward.putExtra(NotificationRoutePolicy.EXTRA_PATH, notifPath);
                startActivity(forward);
            }
            finish();
            return;
        }

        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        prepareHomecomingBackup();

        // 如果上次勾选了"记住选择"，直接跳转
        if (!forceAddressPicker && prefs.getBoolean(KEY_AUTO, false)) {
            String savedUrl = ConnectionEndpoint.normalizePageUrl(
                    prefs.getString(KEY_URL, URL_HOME));
            prefs.edit().putString(KEY_URL, savedUrl).apply();
            refreshHomecomingBackup(savedUrl, false);
            String target = NotificationRoutePolicy.destination(savedUrl, notifPath);
            launchWebView(target != null ? target : savedUrl);
            return;
        }
        refreshHomecomingBackup(
                ConnectionEndpoint.normalizePageUrl(prefs.getString(KEY_URL, URL_HOME)),
                false);

        setContentView(R.layout.activity_launcher);

        TextView tvHome       = findViewById(R.id.tvHomeUrl);
        TextView tvCloudflare = findViewById(R.id.tvCloudflareUrl);
        TextView tvOutdoor    = findViewById(R.id.tvOutdoorUrl);
        TextView tvHomecomingHint = findViewById(R.id.tvHomecomingHint);
        Button   btnHome      = findViewById(R.id.btnHome);
        Button   btnCloudflare= findViewById(R.id.btnCloudflare);
        Button   btnOutdoor   = findViewById(R.id.btnOutdoor);
        Button   btnHomecoming= findViewById(R.id.btnHomecoming);
        Button   btnOfflineChat = findViewById(R.id.btnOfflineChat);
        Button   btnOfflineVoice = findViewById(R.id.btnOfflineVoice);
        CheckBox cbRemember   = findViewById(R.id.cbRemember);

        tvHome.setText(homeAddress(prefs) + "\n点击设置内网 HTTPS 地址");
        renderCloudflareAddress(tvCloudflare, cloudflareAddress(prefs));
        tvOutdoor.setText(URL_OUTDOOR);
        boolean pendingReturn = false;
        try {
            pendingReturn = !new HomecomingReturnPackageRepository(this)
                    .pendingInSequence().isEmpty();
        } catch (Exception ignored) {
            // The normal address picker must remain available.
        }
        final boolean hasPendingReturn = pendingReturn;
        if (hasPendingReturn) {
            btnHomecoming.setText("🏠  归巢模式 · 待回传");
            tvHomecomingHint.setText("有归巢数据等待手动回传");
        }

        btnHome.setOnClickListener(v -> {
            String url = homeAddress(prefs);
            saveIfNeeded(prefs, cbRemember.isChecked(), url);
            refreshHomecomingBackup(url, true);
            String target = NotificationRoutePolicy.destination(url, notifPath);
            launchWebView(target != null ? target : url);
        });
        tvHome.setOnClickListener(v -> showHttpsAddressEditor(prefs, tvHome, true));

        btnCloudflare.setOnClickListener(v -> {
            String url = cloudflareAddress(prefs);
            if (url == null) {
                showCloudflareAddressEditor(prefs, tvCloudflare);
                return;
            }
            // 用户选过的预填地址也要保留，下次更新 APK 不依赖打包参数。
            prefs.edit().putString(ConnectionEndpoint.PREF_CLOUDFLARE_URL, url).apply();
            saveIfNeeded(prefs, cbRemember.isChecked(), url);
            refreshHomecomingBackup(url, true);
            String target = NotificationRoutePolicy.destination(url, notifPath);
            launchWebView(target != null ? target : url);
        });
        tvCloudflare.setOnClickListener(v -> showCloudflareAddressEditor(prefs, tvCloudflare));

        btnOutdoor.setOnClickListener(v -> {
            saveIfNeeded(prefs, cbRemember.isChecked(), URL_OUTDOOR);
            refreshHomecomingBackup(URL_OUTDOOR, true);
            String target = NotificationRoutePolicy.destination(URL_OUTDOOR, notifPath);
            launchWebView(target != null ? target : URL_OUTDOOR);
        });

        btnHomecoming.setOnClickListener(v -> {
            Intent intent = new Intent(this, HomecomingActivity.class);
            intent.putExtra(HomecomingActivity.EXTRA_SHOW_CONFIRMATION, true);
            intent.putExtra(HomecomingActivity.EXTRA_OPEN_RETURN, hasPendingReturn);
            startActivity(intent);
        });

        btnOfflineChat.setOnClickListener(v -> startActivity(new Intent(this, OfflineChatActivity.class)));
        btnOfflineVoice.setOnClickListener(v -> startActivity(new Intent(this, OfflineVoiceActivity.class)));
    }

    private void showAcceptanceConnection() {
        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        EditText address = new EditText(this);
        address.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        address.setSingleLine(true);
        address.setContentDescription("隔离测试地址");
        address.setText(prefs.getString(KEY_URL, ""));
        address.setHint("http://127.0.0.1:18083/chat");
        FrameLayout wrapper = new FrameLayout(this);
        int padding = Math.round(24 * getResources().getDisplayMetrics().density);
        wrapper.setPadding(padding, 0, padding, 0);
        wrapper.addView(address);
        AlertDialog dialog = new AlertDialog.Builder(this, R.style.Theme_AionChat_Dialog)
                .setTitle("小家验收")
                .setMessage("输入已连接的隔离测试地址，不会连接日常小家。")
                .setView(wrapper)
                .setPositiveButton("连接", null)
                .setNegativeButton("退出", (d, w) -> finish())
                .create();
        dialog.setOnCancelListener(d -> finish());
        dialog.setOnShowListener(d -> dialog.getButton(AlertDialog.BUTTON_POSITIVE)
                .setOnClickListener(v -> {
                    String url = AcceptanceEndpoint.parse(address.getText().toString());
                    if (url == null) {
                        address.setError("请输入 127.0.0.1 的 HTTP 地址，带测试端口（不能用 8080）");
                        return;
                    }
                    prefs.edit().putString(KEY_URL, url).apply();
                    dialog.dismiss();
                    launchWebView(url);
                }));
        dialog.show();
    }

    private String cloudflareAddress(SharedPreferences prefs) {
        return ConnectionEndpoint.resolveCloudflarePageUrl(
                prefs.getString(ConnectionEndpoint.PREF_CLOUDFLARE_URL, null),
                BuildConfig.AION_CLOUDFLARE_HOST);
    }

    private String homeAddress(SharedPreferences prefs) {
        String saved = ConnectionEndpoint.parseHttpsPageUrl(
                prefs.getString(ConnectionEndpoint.PREF_LAN_HTTPS_URL, null));
        return saved != null ? saved : URL_HOME;
    }

    private void renderCloudflareAddress(TextView label, String url) {
        label.setText(url == null ? "点击设置 Cloudflare 地址" : url + "\n点击修改地址");
    }

    private void showCloudflareAddressEditor(SharedPreferences prefs, TextView label) {
        showHttpsAddressEditor(prefs, label, false);
    }

    private void showHttpsAddressEditor(SharedPreferences prefs, TextView label, boolean lan) {
        final EditText input = new EditText(this);
        input.setSingleLine(true);
        input.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        input.setHint("例如 chat.example.com");
        input.setText(lan ? prefs.getString(ConnectionEndpoint.PREF_LAN_HTTPS_URL, "") : cloudflareAddress(prefs));
        input.selectAll();
        FrameLayout wrapper = new FrameLayout(this);
        int margin = Math.round(24 * getResources().getDisplayMetrics().density);
        wrapper.setPadding(margin, 0, margin, 0);
        wrapper.addView(input);
        AlertDialog dialog = new AlertDialog.Builder(this)
                .setTitle(lan ? "家庭 Wi-Fi 安全地址" : "Cloudflare 地址")
                .setMessage(lan ? "填电脑上配置好的内网 HTTPS 地址，首次打开时需要配对。"
                        : "填已启用 Access 登录保护的小家 HTTPS 域名。")
                .setView(wrapper)
                .setNegativeButton("取消", null)
                .setPositiveButton("保存", null)
                .create();
        dialog.setOnShowListener(ignored -> dialog.getButton(AlertDialog.BUTTON_POSITIVE)
                .setOnClickListener(v -> {
                    String url = ConnectionEndpoint.parseHttpsPageUrl(input.getText().toString());
                    if (url == null) {
                        input.setError("请输入域名，或不带参数的 HTTPS 小家地址");
                        return;
                    }
                    prefs.edit().putString(lan ? ConnectionEndpoint.PREF_LAN_HTTPS_URL
                            : ConnectionEndpoint.PREF_CLOUDFLARE_URL, url).apply();
                    if (lan) label.setText(url + "\n点击设置内网 HTTPS 地址");
                    else renderCloudflareAddress(label, url);
                    dialog.dismiss();
                }));
        dialog.show();
    }

    private void prepareHomecomingBackup() {
        try {
            homecomingBackupScheduler = HomecomingBackupScheduler.create(this);
        } catch (RuntimeException ignored) {
            homecomingBackupScheduler = null;
        }
    }

    private void refreshHomecomingBackup(String url, boolean routeChanged) {
        try {
            if (homecomingBackupScheduler == null) {
                return;
            }
            if (routeChanged) {
                homecomingBackupScheduler.onNormalRouteSelected(url);
            } else {
                homecomingBackupScheduler.onLauncherForeground(url);
            }
        } catch (RuntimeException ignored) {
            // Homecoming backup is best-effort and never blocks normal launch.
        }
    }

    private void saveIfNeeded(SharedPreferences prefs, boolean remember, String url) {
        SharedPreferences.Editor editor = prefs.edit();
        editor.putString(KEY_URL, url);
        editor.putBoolean(KEY_AUTO, remember);
        editor.apply();
    }

    private void launchWebView(String url) {
        url = ConnectionEndpoint.normalizePageUrl(url);
        // 验收包只测独立 WebView，不启动手机后台推送。
        if (!BuildConfig.AION_ACCEPTANCE) startPushService(url);

        Intent intent = new Intent(this, WebViewActivity.class);
        intent.putExtra("url", url);
        startActivity(intent);
        finish();
    }

    private void startPushService(String url) {
        // 启动前台服务（权限请求移到 WebViewActivity，因为本 Activity 会立即 finish）
        Intent serviceIntent = new Intent(this, AionPushService.class);
        serviceIntent.putExtra("url", url);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            startForegroundService(serviceIntent);
        } else {
            startService(serviceIntent);
        }
    }
}
