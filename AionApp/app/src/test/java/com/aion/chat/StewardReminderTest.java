package com.aion.chat;

import org.json.JSONObject;
import org.junit.Test;
import static org.junit.Assert.*;

public class StewardReminderTest {
    private JSONObject card() throws Exception {
        return new JSONObject().put("sender", "system").put("id", "cm_due_123").put("room_id", "cr_7");
    }

    @Test public void onlyDueCardsAreEligible() throws Exception {
        assertNull(StewardReminder.parse(card().put("sender", "user")));
        assertNull(StewardReminder.parse(card().put("id", "cm_receipt_123")));
        assertNull(StewardReminder.parse(card().put("room_id", "other&room=cr_7")));
        assertNotNull(StewardReminder.parse(card()));
    }

    @Test public void replayAndLiveSharePersistentDedup() throws Exception {
        String saved = StewardReminder.parse(card()).mark(null);
        assertNull(StewardReminder.parse(card()).mark(saved));
        assertNotNull(StewardReminder.parse(card().put("id", "cm_due_124")).mark(saved));
        // 超过 128 条时只保留最近 128 条，不无限膨胀。
        String rolling = "";
        for (int i = 1; i <= 140; i++) {
            rolling = StewardReminder.parse(card().put("id", "cm_due_" + i)).mark(rolling);
            assertNotNull(rolling);
        }
        assertNull(StewardReminder.parse(card().put("id", "cm_due_140")).mark(rolling));
        assertEquals(128, rolling.split(",").length);
    }

    @Test public void notificationUsesOriginalRoomAndCurrentServer() throws Exception {
        String path = StewardReminder.parse(card()).path();
        assertEquals("/chatroom?view=lumi&room=cr_7&msg=cm_due_123", path);
        assertEquals("https://example.org/chat?page=%2Fchatroom%3Fview%3Dlumi%26room%3Dcr_7%26msg%3Dcm_due_123",
                StewardReminder.destination("https://example.org/chat", path));
        assertEquals("https://example.org/chat?page=%2Fchatroom%3Fview%3Dlumi%26room%3Dcr_7%26msg%3Dcm_due_123",
                WebViewLaunchPolicy.resolveUrl("https://example.org" + path, false, "https://example.org/chat"));
        assertNull(StewardReminder.destination("https://example.org/chat", "//other.test" + path));
        assertNull(StewardReminder.destination("not a valid uri ://", path));
        assertNull(StewardReminder.destination("", path));
    }

    @Test public void notificationRespectsVisibilityPermissionAndChannel() {
        assertTrue(StewardReminder.shouldPost(false, true, true));
        assertFalse(StewardReminder.shouldPost(true, true, true));
        assertFalse(StewardReminder.shouldPost(false, false, true));
        assertFalse(StewardReminder.shouldPost(false, true, false));
    }
}
