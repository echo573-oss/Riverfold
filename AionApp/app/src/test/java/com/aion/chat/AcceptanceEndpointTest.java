package com.aion.chat;

import org.junit.Test;

import static org.junit.Assert.*;

public class AcceptanceEndpointTest {
    @Test public void onlyExplicitUsbLoopbackTestPortsAreAllowed() {
        String video = "http://127.0.0.1:18083/chat?conv=fixture";
        assertEquals(video, AcceptanceEndpoint.parse(" " + video + " "));
        assertNull(AcceptanceEndpoint.parse("http://127.0.0.1:8080/chat"));
        assertNull(AcceptanceEndpoint.parse("http://127.0.0.1/chat"));
        assertNull(AcceptanceEndpoint.parse("http://127.0.0.1:99999/chat"));
        assertNull(AcceptanceEndpoint.parse("http://user@127.0.0.1:18083/chat"));
        assertNull(AcceptanceEndpoint.parse("https://127.0.0.1:18083/chat"));
        assertNull(AcceptanceEndpoint.parse("http://127.0.0.1.example.org:18083/chat"));
        assertTrue(AcceptanceEndpoint.sameOrigin(video, "http://127.0.0.1:18083/api/example"));
        assertFalse(AcceptanceEndpoint.sameOrigin(video, "http://127.0.0.1:18084/api/example"));
    }
}
