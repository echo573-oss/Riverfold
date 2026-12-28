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

    private final Object lock = new Object();
    private Object active;
    private final ArrayDeque<Pending> pending = new ArrayDeque<>();
    private final CopyOnWriteArrayList<Runnable> stopListeners = new CopyOnWriteArrayList<>();
    private volatile AudioFocusController focusController;
    private boolean holdingFocus = false;

    void setAudioFocusController(AudioFocusController controller) {
        synchronized (lock) {
            this.focusController = controller;
        }
    }

    void ensureAndroidAudioFocus(android.content.Context context) {
        synchronized (lock) {
            if (focusController == null && context != null) {
                focusController = new AndroidAudioFocusController(context);
            }
        }
    }

    boolean isHoldingFocus() {
        synchronized (lock) {
            return holdingFocus;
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
        AudioFocusController toAbandon;
        synchronized (lock) {
            pending.clear();
            active = null;
            toAbandon = takeFocusToAbandonLocked();
        }
        if (toAbandon != null) toAbandon.abandon();
        List<Runnable> snapshot = new ArrayList<>(stopListeners);
        for (Runnable listener : snapshot) {
            try { listener.run(); } catch (Exception ignored) {}
        }
    }

    void request(Object owner, Runnable start) {
        request(owner, start, null);
    }

    void request(Object owner, Runnable start, Runnable onDenied) {
        Runnable actionToRun = null;
        synchronized (lock) {
            if (active == owner) {
                if (!acquireFocusLocked()) {
                    active = null;
                    actionToRun = onDenied;
                } else {
                    actionToRun = start; // Continue the same message without yielding between its clips.
                }
            } else {
                for (Pending item : pending) if (item.owner == owner) return;
                pending.addLast(new Pending(owner, start, onDenied));
                actionToRun = drainNextLocked();
            }
        }
        if (actionToRun != null) actionToRun.run();
    }

    void release(Object owner) {
        Runnable nextAction;
        AudioFocusController toAbandon = null;
        synchronized (lock) {
            pending.removeIf(item -> item.owner == owner);
            if (active == owner) active = null;
            nextAction = drainNextLocked();
            if (active == null && pending.isEmpty()) {
                toAbandon = takeFocusToAbandonLocked();
            }
        }
        if (toAbandon != null) toAbandon.abandon();
        if (nextAction != null) nextAction.run();
    }

    private Runnable drainNextLocked() {
        List<Runnable> deniedCallbacks = null;
        while (active == null && !pending.isEmpty()) {
            Pending item = pending.removeFirst();
            if (!acquireFocusLocked()) {
                if (item.onDenied != null) {
                    if (deniedCallbacks == null) deniedCallbacks = new ArrayList<>();
                    deniedCallbacks.add(item.onDenied);
                }
                continue;
            }
            active = item.owner;
            if (deniedCallbacks == null) return item.start;
            List<Runnable> batch = deniedCallbacks;
            Runnable start = item.start;
            return () -> {
                for (Runnable d : batch) d.run();
                start.run();
            };
        }
        if (deniedCallbacks == null) return null;
        List<Runnable> batch = deniedCallbacks;
        return () -> {
            for (Runnable d : batch) d.run();
        };
    }

    private boolean acquireFocusLocked() {
        AudioFocusController ctrl = focusController;
        if (ctrl == null) return true;
        if (holdingFocus) return true;
        boolean granted = ctrl.acquire();
        holdingFocus = granted;
        return granted;
    }

    private AudioFocusController takeFocusToAbandonLocked() {
        if (!holdingFocus) return null;
        holdingFocus = false;
        return focusController;
    }
}
