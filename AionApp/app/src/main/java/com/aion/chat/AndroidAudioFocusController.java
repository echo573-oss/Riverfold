package com.aion.chat;

import android.content.Context;
import android.media.AudioAttributes;
import android.media.AudioFocusRequest;
import android.media.AudioManager;
import android.os.Build;
import android.util.Log;

/** 使用 Android 框架 AudioFocusRequest 实现朗读期间自动压低外部音乐（MAY_DUCK）与通话避让。 */
final class AndroidAudioFocusController implements TtsPlaybackCoordinator.AudioFocusController {
    private static final String TAG = "AionAudioFocus";

    private final AudioManager audioManager;
    private AudioFocusRequest focusRequest;
    private boolean focused = false;

    private final AudioManager.OnAudioFocusChangeListener listener = focusChange -> {
        if (focusChange == AudioManager.AUDIOFOCUS_LOSS
                || focusChange == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT) {
            Log.i(TAG, "Audio focus lost change=" + focusChange + ", stopping TTS and releasing focus");
            abandon();
            TtsPlaybackCoordinator.shared.stopAll();
        }
    };

    AndroidAudioFocusController(Context context) {
        this.audioManager = (AudioManager) context.getApplicationContext().getSystemService(Context.AUDIO_SERVICE);
    }

    @Override
    public synchronized boolean acquire() {
        if (audioManager == null) return true;
        // 通话中避让，不打断电话/语音通话
        int mode = audioManager.getMode();
        if (mode == AudioManager.MODE_IN_CALL
                || mode == AudioManager.MODE_IN_COMMUNICATION
                || mode == AudioManager.MODE_RINGTONE) {
            Log.i(TAG, "Skipping TTS playback during active call mode=" + mode);
            return false;
        }
        if (focused) return true;
        int result;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            AudioAttributes attrs = new AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build();
            focusRequest = new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
                    .setAudioAttributes(attrs)
                    .setOnAudioFocusChangeListener(listener)
                    .build();
            result = audioManager.requestAudioFocus(focusRequest);
        } else {
            @SuppressWarnings("deprecation")
            int legacy = audioManager.requestAudioFocus(
                    listener, AudioManager.STREAM_MUSIC, AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK);
            result = legacy;
        }
        focused = (result == AudioManager.AUDIOFOCUS_REQUEST_GRANTED);
        if (!focused) {
            focusRequest = null;
            Log.i(TAG, "Audio focus request denied result=" + result);
        }
        return focused;
    }

    @Override
    public synchronized void abandon() {
        if (audioManager == null) {
            focused = false;
            focusRequest = null;
            return;
        }
        if (!focused && focusRequest == null) return;
        AudioFocusRequest req = focusRequest;
        focused = false;
        focusRequest = null;
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && req != null) {
                audioManager.abandonAudioFocusRequest(req);
            } else {
                @SuppressWarnings("deprecation")
                int ignored = audioManager.abandonAudioFocus(listener);
            }
        } catch (Exception e) {
            Log.w(TAG, "Failed to abandon audio focus", e);
        }
    }
}
