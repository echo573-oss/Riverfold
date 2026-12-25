package com.aion.chat;

import org.json.JSONObject;
import java.net.URI;
import java.util.LinkedHashSet;

/** 只接受服务端到期卡；通知只携带坐标，不暴露私聊正文。 */
final class StewardReminder {
    static final String EXTRA = "steward_path";
    final String room, id;

    private StewardReminder(String room, String id) {
        this.room = room;
        this.id = id;
    }

    static StewardReminder parse(JSONObject data) {
        if (data == null || !"system".equals(data.optString("sender"))) return null;
        String room = data.optString("room_id", "");
        String id = data.optString("id", "");
        if (!room.matches("[a-zA-Z0-9_-]+") || !id.matches("cm_due_[0-9]+")) return null;
        return new StewardReminder(room, id);
    }

    String path() {
        return "/chatroom?view=lumi&room=" + room + "&msg=" + id;
    }

    static String destination(String current, String path) {
        if (current == null || current.isEmpty() || path == null ||
                !path.matches("/chatroom\\?view=lumi&room=[a-zA-Z0-9_-]+&msg=cm_due_[0-9]+")) return null;
        try {
            return WebViewLaunchPolicy.toShellUrl(URI.create(current).resolve(path).toString());
        } catch (IllegalArgumentException invalidCurrent) {
            return null;
        }
    }

    static boolean shouldPost(boolean visible, boolean notificationsEnabled, boolean channelEnabled) {
        return !visible && notificationsEnabled && channelEnabled;
    }

    // 实时和断线补读共用已处理集合；每次补读最多 64 条。
    String mark(String saved) {
        LinkedHashSet<String> seen = new LinkedHashSet<>();
        if (saved != null) {
            for (String entry : saved.split(",")) if (!entry.isEmpty()) seen.add(entry);
        }
        if (!seen.add(id)) return null;
        while (seen.size() > 128) seen.remove(seen.iterator().next());
        StringBuilder out = new StringBuilder();
        for (String entry : seen) out.append(entry).append(',');
        return out.toString();
    }
}
