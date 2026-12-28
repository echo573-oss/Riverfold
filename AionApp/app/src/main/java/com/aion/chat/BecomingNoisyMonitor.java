package com.aion.chat;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.media.AudioManager;
import android.util.Log;

import androidx.core.content.ContextCompat;

/** 监听耳机断开（ACTION_AUDIO_BECOMING_NOISY），防止私人语音/音乐直接切扬声器外放。 */
final class BecomingNoisyMonitor {
    private static final String TAG = "AionNoisyAudio";

    private final Context context;
    private final Runnable onBecomingNoisy;
    private boolean registered = false;

    private final BroadcastReceiver receiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context ctx, Intent intent) {
            if (intent != null && AudioManager.ACTION_AUDIO_BECOMING_NOISY.equals(intent.getAction())) {
                Log.i(TAG, "Audio becoming noisy (headphones disconnected), stopping playback");
                onBecomingNoisy.run();
            }
        }
    };

    BecomingNoisyMonitor(Context context, Runnable onBecomingNoisy) {
        this.context = context.getApplicationContext();
        this.onBecomingNoisy = onBecomingNoisy;
    }

    void register() {
        if (registered) return;
        try {
            ContextCompat.registerReceiver(
                    context,
                    receiver,
                    new IntentFilter(AudioManager.ACTION_AUDIO_BECOMING_NOISY),
                    ContextCompat.RECEIVER_NOT_EXPORTED
            );
            registered = true;
        } catch (Exception e) {
            Log.w(TAG, "Failed to register ACTION_AUDIO_BECOMING_NOISY receiver", e);
        }
    }

    void unregister() {
        if (!registered) return;
        registered = false;
        try {
            context.unregisterReceiver(receiver);
        } catch (Exception ignored) {}
    }
}
