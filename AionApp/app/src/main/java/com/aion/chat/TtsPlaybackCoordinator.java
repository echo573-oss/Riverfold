package com.aion.chat;

import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.CopyOnWriteArrayList;

/** Main-thread speech ownership shared by the WebView and push service players. */
final class TtsPlaybackCoordinator {
    static final TtsPlaybackCoordinator shared = new TtsPlaybackCoordinator();

    interface AudioFocusController {
        boolean acquire();
        void abandon();
    }

    private static final class Pending {
        final Object owner;
        final Runnable start;
        final Runnable onDenied;
        Pending(Object owner, Runnable start, Runnable onDenied) {
            this.owner = owner;
            this.start = start;
            this.onDenied = onDenied;
        }
    }

    private Object active;
    private final ArrayDeque<Pending> pending = new ArrayDeque<>();
    private final CopyOnWriteArrayList<Runnable> stopListeners = new CopyOnWriteArrayList<>();
    private volatile AudioFocusController focusController;
    private boolean holdingFocus = false;

    void setAudioFocusController(AudioFocusController controller) {
        this.focusController = controller;
    }

    void ensureAndroidAudioFocus(android.content.Context context) {
        if (focusController == null && context != null) {
            focusController = new AndroidAudioFocusController(context);
        }
    }

    void registerStopListener(Runnable listener) {
        if (listener != null && !stopListeners.contains(listener)) {
            stopListeners.add(listener);
        }
    }

    void unregisterStopListener(Runnable listener) {
        if (listener != null) stopListeners.remove(listener);
    }

    void stopAll() {
        pending.clear();
        active = null;
        abandonFocusIfHeld();
        List<Runnable> snapshot = new ArrayList<>(stopListeners);
        for (Runnable listener : snapshot) {
            try { listener.run(); } catch (Exception ignored) {}
        }
    }

    void request(Object owner, Runnable start) {
        request(owner, start, null);
    }

    void request(Object owner, Runnable start, Runnable onDenied) {
        if (active == owner) {
            if (!acquireFocusIfNeeded()) {
                active = null;
                if (onDenied != null) onDenied.run();
                return;
            }
            start.run(); // Continue the same message without yielding between its clips.
            return;
        }
        for (Pending item : pending) if (item.owner == owner) return;
        pending.addLast(new Pending(owner, start, onDenied));
        startNext();
    }

    void release(Object owner) {
        pending.removeIf(item -> item.owner == owner);
        if (active == owner) active = null;
        startNext();
        if (active == null && pending.isEmpty()) {
            abandonFocusIfHeld();
        }
    }

    private void startNext() {
        while (active == null && !pending.isEmpty()) {
            Pending item = pending.removeFirst();
            if (!acquireFocusIfNeeded()) {
                if (item.onDenied != null) item.onDenied.run();
                continue;
            }
            active = item.owner;
            item.start.run();
            return;
        }
    }

    private boolean acquireFocusIfNeeded() {
        AudioFocusController ctrl = focusController;
        if (ctrl == null) return true;
        if (holdingFocus) return true;
        boolean granted = ctrl.acquire();
        holdingFocus = granted;
        return granted;
    }

    private void abandonFocusIfHeld() {
        if (!holdingFocus) return;
        holdingFocus = false;
        AudioFocusController ctrl = focusController;
        if (ctrl != null) ctrl.abandon();
    }
}
