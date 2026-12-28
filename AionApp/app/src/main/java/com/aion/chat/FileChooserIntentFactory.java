package com.aion.chat;

import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;

/** 将 WebView FileChooserParams 的 acceptTypes 规范化为支持多类型（图片/视频/文档）的 MIME 列表。 */
final class FileChooserIntentFactory {
    private FileChooserIntentFactory() {}

    static final class Spec {
        final String primaryType;
        final String[] extraMimeTypes;

        Spec(String primaryType, String[] extraMimeTypes) {
            this.primaryType = primaryType;
            this.extraMimeTypes = extraMimeTypes;
        }
    }

    static Spec resolve(String[] acceptTypes) {
        Set<String> mimes = new LinkedHashSet<>();
        boolean hasWildcard = false;
        if (acceptTypes != null) {
            for (String raw : acceptTypes) {
                if (raw == null) continue;
                for (String token : raw.split(",")) {
                    String item = token.trim().toLowerCase(Locale.ROOT);
                    if (item.isEmpty()) continue;
                    if ("*/*".equals(item) || "*".equals(item)) {
                        hasWildcard = true;
                        continue;
                    }
                    if (item.startsWith(".")) {
                        addExtensionMimes(item, mimes);
                    } else if (item.contains("/")) {
                        mimes.add(item);
                    }
                }
            }
        }
        if (hasWildcard || mimes.isEmpty()) {
            return new Spec("*/*", null);
        }
        List<String> list = new ArrayList<>(mimes);
        if (list.size() == 1) {
            return new Spec(list.get(0), null);
        }
        return new Spec("*/*", list.toArray(new String[0]));
    }

    private static void addExtensionMimes(String ext, Set<String> out) {
        switch (ext) {
            case ".md":
            case ".markdown":
                out.add("text/markdown");
                out.add("text/plain");
                break;
            case ".txt":
                out.add("text/plain");
                break;
            case ".pdf":
                out.add("application/pdf");
                break;
            case ".json":
                out.add("application/json");
                break;
            case ".csv":
                out.add("text/csv");
                break;
            case ".jpg":
            case ".jpeg":
                out.add("image/jpeg");
                break;
            case ".png":
                out.add("image/png");
                break;
            case ".webp":
                out.add("image/webp");
                break;
            case ".gif":
                out.add("image/gif");
                break;
            case ".mp4":
                out.add("video/mp4");
                break;
            case ".webm":
                out.add("video/webm");
                break;
            case ".mov":
                out.add("video/quicktime");
                break;
            case ".mp3":
                out.add("audio/mpeg");
                break;
            case ".wav":
                out.add("audio/wav");
                break;
            case ".m4a":
                out.add("audio/mp4");
                break;
            default:
                out.add("*/*");
                break;
        }
    }
}
