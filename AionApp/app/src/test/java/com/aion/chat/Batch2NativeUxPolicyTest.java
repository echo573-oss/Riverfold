package com.aion.chat;

import org.json.JSONObject;
import org.junit.Test;

import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.concurrent.atomic.AtomicInteger;

import static org.junit.Assert.assertArrayEquals;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;

public class Batch2NativeUxPolicyTest {

    @Test
    public void notificationRouteBuildsAndValidatesPrivateLumiAndGroupPaths() throws Exception {
        JSONObject priv = new JSONObject().put("conv_id", "conv_1").put("id", "m_10");
        assertEquals("/chat?conv=conv_1&msg=m_10", NotificationRoutePolicy.conversationPath(priv));

        JSONObject lumi = new JSONObject().put("room_type", "connor_1v1").put("room_id", "room_lumi").put("id", "cm_9");
        assertEquals("/chatroom?view=lumi&room=room_lumi&msg=cm_9", NotificationRoutePolicy.conversationPath(lumi));

        JSONObject group = new JSONObject().put("room_type", "group").put("room_id", "room_g1").put("id", "cm_8");
        assertEquals("/chatroom?room=room_g1&msg=cm_8", NotificationRoutePolicy.conversationPath(group));

        assertTrue(NotificationRoutePolicy.isAllowedPath("/chat?conv=conv_1"));
        assertFalse(NotificationRoutePolicy.isAllowedPath("https://evil.example/chat"));
        assertFalse(NotificationRoutePolicy.isAllowedPath("/chat?conv=../etc/passwd"));

        String dest = NotificationRoutePolicy.destination("http://192.168.3.39:8080/chat", "/chatroom?view=lumi&room=room_lumi&msg=cm_9");
        assertNotNull(dest);
        assertTrue(dest.contains("192.168.3.39:8080/chat?page="));
        assertNull(NotificationRoutePolicy.destination("http://192.168.3.39:8080/chat", "//evil.com"));

        String jsRoom = NotificationRoutePolicy.inPageNavigationScript("/chatroom?view=lumi&room=room_lumi&msg=cm_9");
        assertNotNull(jsRoom);
        assertTrue(jsRoom.contains("openSubPage"));
        String jsConv = NotificationRoutePolicy.inPageNavigationScript("/chat?conv=conv_1&msg=m_10");
        assertNotNull(jsConv);
        assertTrue(jsConv.contains("selectConv"));
        assertTrue(jsConv.contains("closeSubPage"));
    }

    @Test
    public void notificationPreviewStripsInternalTagsAndMonologue() {
        String raw = "<meta>{\"x\":1}</meta>[心里嘀咕：偷偷想你] 晚安呀\u2063wish_fulfillment:w_1\u2063";
        assertEquals("晚安呀", PushServiceStartPolicy.messageNotificationPreview(raw));
        assertEquals("发来一条新消息", PushServiceStartPolicy.messageNotificationPreview("<autonomy_state>ok</autonomy_state>"));
    }

    @Test
    public void fileChooserResolvesMultiMimeForImagesVideosAndDocs() {
        FileChooserIntentFactory.Spec multi = FileChooserIntentFactory.resolve(
                new String[]{"image/*,video/*,.md,.txt,text/markdown,text/plain"});
        assertEquals("*/*", multi.primaryType);
        assertNotNull(multi.extraMimeTypes);
        List<String> mimes = Arrays.asList(multi.extraMimeTypes);
        assertTrue(mimes.contains("image/*"));
        assertTrue(mimes.contains("video/*"));
        assertTrue(mimes.contains("text/markdown"));
        assertTrue(mimes.contains("text/plain"));

        FileChooserIntentFactory.Spec single = FileChooserIntentFactory.resolve(new String[]{"image/*"});
        assertEquals("image/*", single.primaryType);
        assertNull(single.extraMimeTypes);

        FileChooserIntentFactory.Spec empty = FileChooserIntentFactory.resolve(null);
        assertEquals("*/*", empty.primaryType);
        assertNull(empty.extraMimeTypes);
    }

    @Test
    public void imageSaveFormatDetectsRealMagicAndAvoidsDoubleExtension() {
        byte[] jpegHeader = new byte[]{(byte) 0xFF, (byte) 0xD8, (byte) 0xFF, (byte) 0xE0, 0x00, 0x10};
        ImageSaveFormat.Resolved jpg = ImageSaveFormat.resolve(jpegHeader, "1798438590544.jpg");
        assertEquals("image/jpeg", jpg.mimeType);
        assertEquals("1798438590544.jpg", jpg.displayName);

        ImageSaveFormat.Resolved dup = ImageSaveFormat.resolve(jpegHeader, "1798438590544.jpg.png");
        assertEquals("image/jpeg", dup.mimeType);
        assertEquals("1798438590544.jpg", dup.displayName);

        byte[] pngHeader = new byte[]{(byte) 0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A};
        ImageSaveFormat.Resolved png = ImageSaveFormat.resolve(pngHeader, "photo.jpg");
        assertEquals("image/png", png.mimeType);
        assertEquals("photo.png", png.displayName);

        byte[] webpHeader = "RIFF\u0000\u0000\u0000\u0000WEBP".getBytes(StandardCharsets.US_ASCII);
        ImageSaveFormat.Resolved webp = ImageSaveFormat.resolve(webpHeader, "pic.webp");
        assertEquals("image/webp", webp.mimeType);
        assertEquals("pic.webp", webp.displayName);
    }

    @Test
    public void ttsCoordinatorAcquiresAbandonsDuckingFocusYieldsOnDenyAndStopsAll() {
        TtsPlaybackCoordinator coordinator = new TtsPlaybackCoordinator();
        AtomicInteger acquires = new AtomicInteger();
        AtomicInteger abandons = new AtomicInteger();
        final boolean[] allow = {true};
        coordinator.setAudioFocusController(new TtsPlaybackCoordinator.AudioFocusController() {
            @Override public boolean acquire() {
                acquires.incrementAndGet();
                return allow[0];
            }
            @Override public void abandon() {
                abandons.incrementAndGet();
            }
        });

        List<String> events = new ArrayList<>();
        Object ownerA = new Object();
        Object ownerB = new Object();
        coordinator.registerStopListener(() -> events.add("stopAll"));

        coordinator.request(ownerA, () -> events.add("startA"));
        coordinator.request(ownerB, () -> events.add("startB"));
        assertEquals(1, acquires.get());
        assertEquals(0, abandons.get());
        assertArrayEquals(new String[]{"startA"}, events.toArray());

        coordinator.release(ownerA);
        assertEquals(1, acquires.get());
        assertEquals(0, abandons.get());
        assertArrayEquals(new String[]{"startA", "startB"}, events.toArray());

        coordinator.release(ownerB);
        assertEquals(1, abandons.get());

        // 通话中焦点被拒：触发 onDenied，不启动播放
        allow[0] = false;
        Object ownerC = new Object();
        coordinator.request(ownerC, () -> events.add("startC"), () -> events.add("deniedC"));
        assertTrue(events.contains("deniedC"));
        assertFalse(events.contains("startC"));

        // 耳机断连或来电打断 stopAll：归还焦点并通知停播监听，之后仍可正常重新申请与释放
        allow[0] = true;
        Object ownerD = new Object();
        coordinator.request(ownerD, () -> events.add("startD"));
        assertTrue(coordinator.isHoldingFocus());
        coordinator.stopAll();
        assertFalse(coordinator.isHoldingFocus());
        assertTrue(events.contains("stopAll"));
        assertEquals(2, abandons.get());

        // 重新播放后主动停播释放（含 ownerC 被拒那次共 4 次 acquire）
        Object ownerE = new Object();
        coordinator.request(ownerE, () -> events.add("startE"));
        assertTrue(coordinator.isHoldingFocus());
        assertEquals(4, acquires.get());
        coordinator.release(ownerE);
        assertFalse(coordinator.isHoldingFocus());
        assertEquals(3, abandons.get());
    }

    @Test
    public void backgroundAudioNoisyScriptPausesMusicMutexAndHtmlMediaAcrossFrames() {
        String script = WebViewActivity.buildPauseWebMediaScript();
        assertTrue(script.contains("AionMusicMutex?.pauseAllWebMusic"));
        assertTrue(script.contains("audio,video"));
        assertTrue(script.contains("iframe"));
    }
}
