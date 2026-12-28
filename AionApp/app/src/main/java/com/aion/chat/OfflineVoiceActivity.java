package com.aion.chat;

import android.media.AudioAttributes;
import android.media.MediaPlayer;
import android.media.audiofx.LoudnessEnhancer;
import android.os.Bundle;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import androidx.appcompat.app.AppCompatActivity;
import java.io.File;
import java.io.FileInputStream;
import java.text.DateFormat;
import java.util.Date;
import java.util.List;

/** 从手机文件直接播放；这个页面不加载网页，也没有网络回退。 */
public final class OfflineVoiceActivity extends AppCompatActivity {
    private final Object playbackOwner = new Object();
    private MediaPlayer player;
    private LoudnessEnhancer enhancer;
    private OfflineVoiceLibrary.Entry active;
    private Button activeButton;
    private String activeLabel;
    private TextView status;
    private LinearLayout rows;
    private int loadGeneration;

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_SECURE);
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        int padding = Math.round(20 * getResources().getDisplayMetrics().density);
        layout.setPadding(padding, padding, padding, padding);
        Button back = new Button(this);
        back.setText("返回");
        back.setOnClickListener(v -> finish());
        layout.addView(back);
        TextView title = new TextView(this);
        title.setText(R.string.offline_voice_title);
        title.setTextSize(24);
        layout.addView(title);
        status = new TextView(this);
        layout.addView(status);
        ScrollView scroll = new ScrollView(this);
        rows = new LinearLayout(this);
        rows.setOrientation(LinearLayout.VERTICAL);
        scroll.addView(rows);
        layout.addView(scroll, new LinearLayout.LayoutParams(-1, 0, 1));
        setContentView(layout);
    }

    private void showEntries(List<OfflineVoiceLibrary.Entry> entries) {
        rows.removeAllViews();
        status.setText(entries.isEmpty()
                ? "还没有可离线播放的语音。联网听完一条聊天语音后再来看看。"
                : "以下语音已缓存在这台手机，断网也能听。");
        DateFormat format = DateFormat.getDateTimeInstance(DateFormat.MEDIUM, DateFormat.SHORT);
        for (OfflineVoiceLibrary.Entry entry : entries) {
            Button button = new Button(this);
            String label = entry.label() + " · " + format.format(new Date(entry.playedAt));
            button.setText("播放  " + label);
            button.setOnClickListener(v -> {
                boolean stopping = active == entry;
                stopPlayback();
                if (stopping) return;
                active = entry;
                activeButton = button;
                activeLabel = label;
                button.setText("停止  " + label);
                TtsPlaybackCoordinator.shared.ensureAndroidAudioFocus(this);
                TtsPlaybackCoordinator.shared.request(playbackOwner, () -> playSegment(entry, 0),
                        () -> runOnUiThread(this::stopPlayback));
            });
            rows.addView(button);
        }
    }

    private void playSegment(OfflineVoiceLibrary.Entry entry, int index) {
        if (active != entry) return;
        if (index == entry.paths.size()) {
            OfflineVoiceLibrary.shared(this).remember(entry.id, entry.paths);
            stopPlayback();
            return;
        }
        File file = MediaCacheStore.shared(this).cachedAudio(entry.paths.get(index), true);
        if (file == null) { playbackFailed(); return; }
        MediaPlayer current = new MediaPlayer();
        player = current;
        try (FileInputStream input = new FileInputStream(file)) {
            current.setAudioAttributes(new AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build());
            current.setDataSource(input.getFD());
            current.setOnPreparedListener(ready -> {
                if (player != ready) return;
                try {
                    enhancer = PlaybackLoudness.attach(this, ready);
                    ready.start();
                } catch (RuntimeException error) { playbackFailed(); }
            });
            current.setOnCompletionListener(done -> {
                if (player != done) return;
                releasePlayer();
                playSegment(entry, index + 1);
            });
            current.setOnErrorListener((failed, what, extra) -> {
                if (player == failed) playbackFailed();
                return true;
            });
            current.prepareAsync();
        } catch (Exception error) { playbackFailed(); }
    }

    private void playbackFailed() {
        stopPlayback();
        status.setText("这条本地语音已被清理或无法播放，可联网回到聊天里重听。");
    }

    private void releasePlayer() {
        if (enhancer != null) { enhancer.release(); enhancer = null; }
        if (player != null) { player.release(); player = null; }
    }

    private void stopPlayback() {
        releasePlayer();
        TtsPlaybackCoordinator.shared.release(playbackOwner);
        if (activeButton != null) activeButton.setText("播放  " + activeLabel);
        activeButton = null;
        active = null;
    }

    private final Runnable noisyStopListener = () -> runOnUiThread(this::stopPlayback);

    @Override protected void onStart() {
        super.onStart();
        TtsPlaybackCoordinator.shared.ensureAndroidAudioFocus(this);
        TtsPlaybackCoordinator.shared.registerStopListener(noisyStopListener);
        int generation = ++loadGeneration;
        status.setText("正在读取本机语音…");
        new Thread(() -> {
            List<OfflineVoiceLibrary.Entry> entries = OfflineVoiceLibrary.shared(this).available();
            runOnUiThread(() -> { if (loadGeneration == generation && !isFinishing()) showEntries(entries); });
        }, "offline-voice-list").start();
    }

    @Override protected void onStop() {
        loadGeneration++;
        TtsPlaybackCoordinator.shared.unregisterStopListener(noisyStopListener);
        stopPlayback();
        super.onStop();
    }
}
