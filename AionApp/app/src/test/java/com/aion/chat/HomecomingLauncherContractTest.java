package com.aion.chat;

import org.junit.Test;

import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

public class HomecomingLauncherContractTest {
    @Test
    public void launcherContainsFourthHomecomingButtonAndExactSubtitle() throws Exception {
        String xml = read("src/main/res/layout/activity_launcher.xml");
        assertTrue(xml.contains("@+id/btnHomecoming"));
        assertTrue(xml.contains("归巢模式"));
        assertTrue(xml.contains("家庭服务器不可用时使用"));
        assertFalse(xml.contains("手机本地灾备"));
    }

    @Test
    public void homecomingClickDoesNotUseNormalLaunchMethods() throws Exception {
        String source = read("src/main/java/com/aion/chat/LauncherActivity.java");
        String block = listenerBlock(source, "btnHomecoming");
        assertTrue(block.contains("HomecomingActivity.class"));
        assertFalse(block.contains("saveIfNeeded("));
        assertFalse(block.contains("launchWebView("));
        assertFalse(block.contains("startPushService("));
    }

    @Test
    public void normalThreeButtonsSaveTheirAddressAndLaunchThroughNotificationFallback() throws Exception {
        String source = read("src/main/java/com/aion/chat/LauncherActivity.java");
        String home = listenerBlock(source, "btnHome");
        assertTrue(home.contains("homeAddress(prefs)"));
        assertNormalLaunch(home, "url");
        assertTrue(source.contains("return saved != null ? saved : URL_HOME"));
        String cloudflare = listenerBlock(source, "btnCloudflare");
        assertTrue(cloudflare.contains("cloudflareAddress(prefs)"));
        assertTrue(cloudflare.contains("showCloudflareAddressEditor(prefs, tvCloudflare)"));
        assertTrue(cloudflare.indexOf("return;") > cloudflare.indexOf("showCloudflareAddressEditor("));
        assertTrue(cloudflare.contains("putString(ConnectionEndpoint.PREF_CLOUDFLARE_URL, url)"));
        assertNormalLaunch(cloudflare, "url");
        assertNormalLaunch(listenerBlock(source, "btnOutdoor"), "URL_OUTDOOR");
    }

    @Test
    public void normalEntryOpensNotificationTargetOnItsOwnHostOrFallsBackToItsAddress() {
        String home = LauncherActivity.URL_HOME;
        String outdoor = LauncherActivity.URL_OUTDOOR;
        String cloudflare = "https://chat.example.com/chat";
        String room = "/chatroom?room=room_g1&msg=cm_8";
        for (String entry : new String[]{home, cloudflare, outdoor}) {
            URI base = URI.create(entry);
            URI target = URI.create(NotificationRoutePolicy.launchUrl(entry, room));
            assertEquals(base.getScheme(), target.getScheme());
            assertEquals(base.getAuthority(), target.getAuthority());
            assertTrue(target.toString(), target.toString().contains("room_g1"));
            // 没有通知目标或目标不合法时，保持入口原地址。
            assertEquals(entry, NotificationRoutePolicy.launchUrl(entry, ""));
            assertEquals(entry, NotificationRoutePolicy.launchUrl(entry, null));
            assertEquals(entry, NotificationRoutePolicy.launchUrl(entry, "//evil.example/chat"));
            assertEquals(entry, NotificationRoutePolicy.launchUrl(entry, "/chat?conv=../etc/passwd"));
        }
        assertFalse(NotificationRoutePolicy.launchUrl(home, "/chat?conv=conv_1").equals(home));
    }

    @Test
    public void manifestKeepsHomecomingActivityPrivate() throws Exception {
        String manifest = read("src/main/AndroidManifest.xml");
        int start = manifest.indexOf("android:name=\".homecoming.HomecomingActivity\"");
        assertTrue(start >= 0);
        String block = manifest.substring(start, Math.min(manifest.length(), start + 250));
        assertTrue(block.contains("android:exported=\"false\""));
    }

    @Test
    public void pendingReturnOnlyDecoratesHomecomingEntry() throws Exception {
        String source = read("src/main/java/com/aion/chat/LauncherActivity.java");
        assertTrue(source.contains("pendingInSequence()"));
        assertTrue(source.contains("EXTRA_OPEN_RETURN"));
        assertFalse(listenerBlock(source, "btnHome").contains("pendingInSequence"));
        assertFalse(listenerBlock(source, "btnCloudflare").contains("pendingInSequence"));
        assertFalse(listenerBlock(source, "btnOutdoor").contains("pendingInSequence"));
    }

    /** 普通入口：保存所选地址、刷新归巢备份，再经通知回落规则打开该地址。 */
    private static void assertNormalLaunch(String block, String address) {
        String compact = block.replaceAll("\\s+", "");
        int save = compact.indexOf("saveIfNeeded(prefs,cbRemember.isChecked()," + address + ")");
        int backup = compact.indexOf("refreshHomecomingBackup(" + address + ",true)");
        int launch = compact.indexOf("launchWebView(NotificationRoutePolicy.launchUrl(" + address + ",notifPath))");
        assertTrue(block, save >= 0);
        assertTrue(block, backup > save);
        assertTrue(block, launch > backup);
    }

    private static String listenerBlock(String source, String variable) {
        String marker = variable + ".setOnClickListener";
        int start = source.indexOf(marker);
        if (start < 0) {
            return "";
        }
        int end = source.indexOf("});", start);
        return end < 0 ? source.substring(start) : source.substring(start, end + 3);
    }

    private static String read(String path) throws Exception {
        return new String(Files.readAllBytes(Paths.get(path)), StandardCharsets.UTF_8);
    }
}
