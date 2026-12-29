package com.aion.chat;

import org.json.JSONObject;

import java.net.URI;

/** 统一构造并校验通知直达会话路径（私聊 / Lumi 私聊 / 群聊），兼顾冷启动与热切不重载。 */
final class NotificationRoutePolicy {
    static final String EXTRA_PATH = "notification_path";

    private static final String ID_RE = "[a-zA-Z0-9_-]{1,128}";
    private static final String ALLOWED_PATH_RE =
            "(?:/chat\\?conv=" + ID_RE + "(?:&msg=" + ID_RE + ")?|"
                    + "/chatroom\\?(?:view=lumi&)?room=" + ID_RE + "(?:&msg=" + ID_RE + ")?)";

    private NotificationRoutePolicy() {}

    static String conversationPath(JSONObject data) {
        if (data == null) return "";
        String roomId = cleanId(data.optString("room_id", ""));
        String msgId = cleanId(data.optString("id", ""));
        if (!roomId.isEmpty()) {
            boolean lumi = "connor_1v1".equals(optTrim(data, "room_type"));
            StringBuilder sb = new StringBuilder("/chatroom?");
            if (lumi) sb.append("view=lumi&");
            sb.append("room=").append(roomId);
            if (!msgId.isEmpty()) sb.append("&msg=").append(msgId);
            return sb.toString();
        }
        String convId = cleanId(data.optString("conv_id", ""));
        if (!convId.isEmpty()) {
            StringBuilder sb = new StringBuilder("/chat?conv=").append(convId);
            if (!msgId.isEmpty()) sb.append("&msg=").append(msgId);
            return sb.toString();
        }
        return "";
    }

    static boolean isAllowedPath(String path) {
        return path != null && path.matches(ALLOWED_PATH_RE);
    }

    static String destination(String currentBaseUrl, String path) {
        if (currentBaseUrl == null || currentBaseUrl.isEmpty() || !isAllowedPath(path)) return null;
        try {
            return WebViewLaunchPolicy.toShellUrl(URI.create(currentBaseUrl).resolve(path).toString());
        } catch (IllegalArgumentException invalidBase) {
            return null;
        }
    }

    /** 启动页入口：通知目标合法时直达该会话，否则回落到所选入口的正常地址。 */
    static String launchUrl(String entryUrl, String path) {
        String target = destination(entryUrl, path);
        return target != null ? target : entryUrl;
    }
    /** 页面已加载时优先在前端热切换，避免整页 loadUrl 重载丢状态；不可用时返回 "fallback"。 */
    static String inPageNavigationScript(String path) {
        if (!isAllowedPath(path)) return null;
        if (path.startsWith("/chatroom?")) {
            return "(function(){try{if(typeof openSubPage==='function'){openSubPage("
                    + JSONObject.quote(path) + ");return 'handled';}}catch(e){}return 'fallback';})()";
        }
        if (path.startsWith("/chat?conv=")) {
            String convId = extractQueryParam(path, "conv");
            if (convId.isEmpty()) return null;
            return "(function(){try{"
                    + "if(typeof closeSubPage==='function')closeSubPage(true);"
                    + "if(typeof selectConv==='function'){selectConv(" + JSONObject.quote(convId) + ");return 'handled';}"
                    + "}catch(e){}return 'fallback';})()";
        }
        return null;
    }

    static String extractQueryParam(String path, String key) {
        if (path == null || key == null) return "";
        int q = path.indexOf('?');
        if (q < 0) return "";
        String prefix = key + "=";
        for (String part : path.substring(q + 1).split("&")) {
            if (part.startsWith(prefix)) return part.substring(prefix.length());
        }
        return "";
    }

    private static String cleanId(String raw) {
        if (raw == null) return "";
        String s = raw.trim();
        if ("null".equalsIgnoreCase(s)) return "";
        return s.matches(ID_RE) ? s : "";
    }

    private static String optTrim(JSONObject data, String key) {
        String raw = data.optString(key, "");
        return raw == null || "null".equalsIgnoreCase(raw.trim()) ? "" : raw.trim();
    }
}
