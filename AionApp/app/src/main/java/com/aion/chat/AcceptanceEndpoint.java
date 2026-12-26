package com.aion.chat;

import android.content.Context;

import java.net.URI;

/** 验收包只连接通过 USB reverse 提供的本机隔离实例，不回落日常地址。 */
final class AcceptanceEndpoint {
    private AcceptanceEndpoint() {}

    static String parse(String raw) {
        if (raw == null) return null;
        String value = raw.trim();
        try {
            URI uri = URI.create(value);
            int port = uri.getPort();
            if (!"http".equalsIgnoreCase(uri.getScheme()) || !"127.0.0.1".equals(uri.getHost())
                    || uri.getUserInfo() != null || port < 1024 || port > 65535 || port == 8080) {
                return null;
            }
            return value;
        } catch (IllegalArgumentException invalid) {
            return null;
        }
    }

    static boolean sameOrigin(String target, String candidate) {
        String from = parse(target);
        String to = parse(candidate);
        return from != null && to != null && URI.create(from).getPort() == URI.create(to).getPort();
    }

    static String cacheSuffix(Context context) {
        if (!BuildConfig.AION_ACCEPTANCE) return "";
        String target = parse(context.getSharedPreferences("aion_prefs", Context.MODE_PRIVATE)
                .getString("saved_url", ""));
        return target == null ? "-unconnected" : "-" + URI.create(target).getPort();
    }
}
