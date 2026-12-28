package com.aion.chat;

import java.util.Locale;

/** 按真实文件头字节识别图片格式并规范化保存文件名，避免 MediaStore 产生 .jpg.png 双后缀。 */
final class ImageSaveFormat {
    static final class Resolved {
        final String displayName;
        final String mimeType;
        final String extension;

        Resolved(String displayName, String mimeType, String extension) {
            this.displayName = displayName;
            this.mimeType = mimeType;
            this.extension = extension;
        }
    }

    private ImageSaveFormat() {}

    static Resolved resolve(byte[] bytes, String requestedFilename) {
        String mime = detectMime(bytes);
        String ext;
        if (mime != null) {
            ext = extensionForMime(mime);
        } else {
            ext = extensionFromName(requestedFilename);
            mime = mimeForExtension(ext);
        }
        String cleanName = normalizeDisplayName(requestedFilename, ext);
        return new Resolved(cleanName, mime, ext);
    }

    static String detectMime(byte[] bytes) {
        if (bytes == null || bytes.length < 4) return null;
        // JPEG: FF D8 FF
        if ((bytes[0] & 0xFF) == 0xFF && (bytes[1] & 0xFF) == 0xD8 && (bytes[2] & 0xFF) == 0xFF) {
            return "image/jpeg";
        }
        // PNG: 89 50 4E 47 0D 0A 1A 0A
        if (bytes.length >= 8
                && (bytes[0] & 0xFF) == 0x89 && bytes[1] == 0x50 && bytes[2] == 0x4E && bytes[3] == 0x47
                && bytes[4] == 0x0D && bytes[5] == 0x0A && bytes[6] == 0x1A && bytes[7] == 0x0A) {
            return "image/png";
        }
        // GIF: GIF87a / GIF89a
        if (bytes.length >= 6 && bytes[0] == 'G' && bytes[1] == 'I' && bytes[2] == 'F'
                && bytes[3] == '8' && (bytes[4] == '7' || bytes[4] == '9') && bytes[5] == 'a') {
            return "image/gif";
        }
        // WebP: RIFF....WEBP
        if (bytes.length >= 12 && bytes[0] == 'R' && bytes[1] == 'I' && bytes[2] == 'F' && bytes[3] == 'F'
                && bytes[8] == 'W' && bytes[9] == 'E' && bytes[10] == 'B' && bytes[11] == 'P') {
            return "image/webp";
        }
        // HEIC/HEIF: ....ftyp(heic|heix|mif1|msf1|hevc)
        if (bytes.length >= 12 && bytes[4] == 'f' && bytes[5] == 't' && bytes[6] == 'y' && bytes[7] == 'p') {
            String brand = new String(bytes, 8, 4, java.nio.charset.StandardCharsets.US_ASCII);
            if ("heic".equals(brand) || "heix".equals(brand) || "mif1".equals(brand)
                    || "msf1".equals(brand) || "hevc".equals(brand)) {
                return "image/heif";
            }
        }
        return null;
    }

    private static String extensionForMime(String mime) {
        switch (mime) {
            case "image/jpeg": return "jpg";
            case "image/webp": return "webp";
            case "image/gif": return "gif";
            case "image/heif": return "heic";
            default: return "png";
        }
    }

    private static String extensionFromName(String filename) {
        if (filename == null) return "png";
        String low = filename.trim().toLowerCase(Locale.ROOT);
        if (low.endsWith(".jpg") || low.endsWith(".jpeg")) return "jpg";
        if (low.endsWith(".webp")) return "webp";
        if (low.endsWith(".gif")) return "gif";
        if (low.endsWith(".heic") || low.endsWith(".heif")) return "heic";
        return "png";
    }

    private static String mimeForExtension(String ext) {
        switch (ext) {
            case "jpg": return "image/jpeg";
            case "webp": return "image/webp";
            case "gif": return "image/gif";
            case "heic": return "image/heif";
            default: return "image/png";
        }
    }

    private static String normalizeDisplayName(String requested, String targetExt) {
        String base = requested == null ? "" : requested.trim();
        int slash = Math.max(base.lastIndexOf('/'), base.lastIndexOf('\\'));
        if (slash >= 0) base = base.substring(slash + 1);
        // 剥离已知图片扩展名（包含历史上可能带上的双重后缀）
        while (true) {
            String low = base.toLowerCase(Locale.ROOT);
            int stripLen = 0;
            if (low.endsWith(".jpeg")) stripLen = 5;
            else if (low.endsWith(".webp")) stripLen = 5;
            else if (low.endsWith(".heic")) stripLen = 5;
            else if (low.endsWith(".heif")) stripLen = 5;
            else if (low.endsWith(".jpg")) stripLen = 4;
            else if (low.endsWith(".png")) stripLen = 4;
            else if (low.endsWith(".gif")) stripLen = 4;
            if (stripLen > 0 && base.length() > stripLen) {
                base = base.substring(0, base.length() - stripLen);
            } else {
                break;
            }
        }
        base = base.replaceAll("[\\r\\n\\t\\\\/:*?\"<>|]+", "_").trim();
        if (base.isEmpty()) base = "aion_" + System.currentTimeMillis();
        return base + "." + targetExt;
    }
}
