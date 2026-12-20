import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import location
from routes import location as location_routes


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


class _FakeAsyncClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url, params=None):
        if url.endswith("/geocode/regeo"):
            return _FakeResponse({
                "status": "1",
                "regeocode": {
                    "formatted_address": "测试地址",
                    "addressComponent": {"adcode": "110101"},
                },
            })
        if url.endswith("/weather/weatherInfo") and params["extensions"] == "base":
            return _FakeResponse({"status": "1", "lives": [{"weather": "晴"}]})
        if url.endswith("/weather/weatherInfo"):
            return _FakeResponse({
                "status": "1",
                "forecasts": [{"casts": [{"date": "2026-08-25"}]}],
            })
        if url.endswith("/place/around"):
            return _FakeResponse({"status": "1", "pois": []})
        raise AssertionError(f"unexpected URL: {url}")


class AmapUsageCounterTest(unittest.IsolatedAsyncioTestCase):
    async def test_each_outbound_amap_request_is_counted_by_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            usage_path = Path(tmp) / "amap_usage.json"
            with (
                patch.object(location, "AMAP_USAGE_PATH", usage_path, create=True),
                patch.object(location.httpx, "AsyncClient", _FakeAsyncClient),
            ):
                await location.amap_regeo(116.3, 39.9, "test-key")
                await location.amap_weather("110101", "test-key")
                await location.amap_poi_search(116.3, 39.9, "050000", "test-key")

            usage = json.loads(usage_path.read_text(encoding="utf-8"))
            self.assertEqual(
                {"regeo": 1, "weather": 2, "poi": 1, "total": 4},
                usage["counts"],
            )

    async def test_usage_file_failure_does_not_block_the_amap_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing_parent_path = Path(tmp) / "missing" / "amap_usage.json"
            with (
                patch.object(location, "AMAP_USAGE_PATH", missing_parent_path),
                patch.object(location.httpx, "AsyncClient", _FakeAsyncClient),
            ):
                result = await location.amap_regeo(116.3, 39.9, "test-key")

        self.assertEqual("测试地址", result["address"])


class HeartbeatAmapPolicyTest(unittest.IsolatedAsyncioTestCase):
    async def test_moving_outside_refreshes_address_without_poi_or_fresh_weather(self):
        now = time.time()
        config = {
            **location.DEFAULT_LOCATION_CONFIG,
            "amap_key": "test-key",
            "enabled": True,
            "home_lng": 116.0,
            "home_lat": 39.9,
            "movement_threshold": 500,
            "quiet_hours_enabled": False,
        }
        status = {
            **location.DEFAULT_LOCATION_STATUS,
            "state": "outside",
            "lng": 116.3,
            "lat": 39.9,
            "last_api_lng": 116.3,
            "last_api_lat": 39.9,
            "address": "旧地址",
            "adcode": "110101",
            "weather": {"weather": "晴"},
            "forecast": [{"date": "2026-08-25"}],
            "weather_fetched_at": now - 60,
            "updated_at": now - 600,
        }

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "location_config.json"
            status_path = Path(tmp) / "location_status.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            status_path.write_text(json.dumps(status), encoding="utf-8")

            async def fail_weather(*args, **kwargs):
                raise AssertionError("fresh cached weather must not be queried")

            async def fail_poi(*args, **kwargs):
                raise AssertionError("automatic heartbeats must not query POIs")

            with (
                patch.object(location, "LOCATION_CONFIG_PATH", config_path),
                patch.object(location, "LOCATION_STATUS_PATH", status_path),
                patch.object(location, "amap_regeo", new=AsyncMock(return_value={
                    "address": "新地址",
                    "adcode": "110101",
                })),
                patch.object(location, "amap_weather", new=fail_weather),
                patch.object(location, "amap_poi_search", new=fail_poi),
                patch.object(location.manager, "broadcast", new=AsyncMock()),
            ):
                result = await location.process_heartbeat(
                    116.31,
                    39.9,
                    is_gcj02=True,
                    skip_sentinel=True,
                )

            saved = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertTrue(result["full_api"])
            self.assertEqual("新地址", saved["address"])
            self.assertEqual({"weather": "晴"}, saved["weather"])
            self.assertEqual([], saved["nearby_pois"].get("餐饮美食", []))
            self.assertEqual(status["weather_fetched_at"], saved["weather_fetched_at"])

    async def test_weather_refreshes_after_one_hour_without_a_poi_search(self):
        now = time.time()
        config = {
            **location.DEFAULT_LOCATION_CONFIG,
            "amap_key": "test-key",
            "enabled": True,
            "home_lng": 116.0,
            "home_lat": 39.9,
            "quiet_hours_enabled": False,
        }
        status = {
            **location.DEFAULT_LOCATION_STATUS,
            "state": "outside",
            "lng": 116.3,
            "lat": 39.9,
            "last_api_lng": 116.3,
            "last_api_lat": 39.9,
            "address": "测试地址",
            "adcode": "110101",
            "weather": {"weather": "雨"},
            "forecast": [],
            "weather_fetched_at": now - 61 * 60,
            "updated_at": now - 600,
        }

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "location_config.json"
            status_path = Path(tmp) / "location_status.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            status_path.write_text(json.dumps(status), encoding="utf-8")

            async def fail_poi(*args, **kwargs):
                raise AssertionError("weather refresh must not query POIs")

            with (
                patch.object(location, "LOCATION_CONFIG_PATH", config_path),
                patch.object(location, "LOCATION_STATUS_PATH", status_path),
                patch.object(location, "amap_weather", new=AsyncMock(return_value={
                    "live": {"weather": "晴"},
                    "forecast": [],
                })),
                patch.object(location, "amap_poi_search", new=fail_poi),
                patch.object(location.manager, "broadcast", new=AsyncMock()),
            ):
                await location.process_heartbeat(
                    116.3,
                    39.9,
                    is_gcj02=True,
                    skip_sentinel=True,
                )

            saved = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual({"weather": "晴"}, saved["weather"])
            self.assertGreater(saved["weather_fetched_at"], status["weather_fetched_at"])


class LocationConfigPrivacyTest(unittest.TestCase):
    def test_config_endpoint_never_returns_the_raw_amap_key(self):
        app = FastAPI()
        app.include_router(location_routes.router)
        with (
            patch.object(location_routes, "load_location_config", return_value={
                **location.DEFAULT_LOCATION_CONFIG,
                "amap_key": "1234567890abcdef",
            }),
            patch.object(location_routes, "load_amap_usage", return_value={
                "date": "2026-08-25",
                "counts": {"regeo": 1, "weather": 2, "poi": 3, "total": 6},
            }, create=True),
        ):
            payload = TestClient(app).get("/api/location/config").json()

        self.assertEqual("", payload["amap_key"])
        self.assertEqual("1234********cdef", payload["amap_key_masked"])
        self.assertTrue(payload["amap_key_configured"])
        self.assertEqual(6, payload["amap_usage_today"]["counts"]["total"])
        self.assertNotIn("1234567890abcdef", json.dumps(payload))


class LocationPromptFreshnessTest(unittest.IsolatedAsyncioTestCase):
    def _cfg(self):
        return {
            **location.DEFAULT_LOCATION_CONFIG,
            "enabled": True,
            "amap_key": "test-key",
            "home_lng": 120.0,
            "home_lat": 30.0,
        }

    def test_same_day_fresh_status_keeps_compact_format(self):
        now = time.mktime((2026, 11, 23, 13, 0, 0, 0, 0, -1))
        updated_at = now - 15 * 60
        status = {
            **location.DEFAULT_LOCATION_STATUS,
            "state": "at_home",
            "address": "测试家园",
            "distance_from_home": 120,
            "weather": {"weather": "晴", "temperature": "18", "humidity": "40", "winddirection": "东", "windpower": "2"},
            "weather_fetched_at": now - 20 * 60,
            "steps": 3456,
            "step_logical_date": "2026-11-23",
            "updated_at": updated_at,
        }
        with (
            patch.object(location, "load_location_config", return_value=self._cfg()),
            patch.object(location, "load_location_status", return_value=status),
            patch.object(location.time, "time", return_value=now),
        ):
            text = location.format_location_for_prompt()

        self.assertIn("天气：晴 18°C 湿度40% 东风2级", text)
        self.assertIn("今日运动步数：3456 步", text)
        self.assertIn("位置更新时间：12:45:00", text)
        self.assertNotIn("仅供参考", text)
        self.assertNotIn("历史缓存", text)

    def test_same_day_stale_status_marks_age_and_weather_cache_tier(self):
        now = time.mktime((2026, 11, 23, 15, 0, 0, 0, 0, -1))
        status_4h = {
            **location.DEFAULT_LOCATION_STATUS,
            "state": "at_home",
            "address": "测试家园",
            "weather": {"weather": "多云", "temperature": "16"},
            "weather_fetched_at": now - 4 * 3600,
            "steps": 1200,
            "step_logical_date": "2026-11-23",
            "updated_at": now - 4 * 3600,
        }
        with (
            patch.object(location, "load_location_config", return_value=self._cfg()),
            patch.object(location, "load_location_status", return_value=status_4h),
            patch.object(location.time, "time", return_value=now),
        ):
            text_4h = location.format_location_for_prompt()

        self.assertIn("天气（历史缓存）：多云 16°C", text_4h)
        self.assertIn("位置更新时间：11:00:00（距今约4小时，手机可能未及时上报，仅供参考）", text_4h)
        self.assertIn("今日运动步数：1200 步", text_4h)

        status_7h = {
            **status_4h,
            "weather_fetched_at": now - 7 * 3600,
            "updated_at": now - 7 * 3600,
        }
        with (
            patch.object(location, "load_location_config", return_value=self._cfg()),
            patch.object(location, "load_location_status", return_value=status_7h),
            patch.object(location.time, "time", return_value=now),
        ):
            text_7h = location.format_location_for_prompt()

        self.assertNotIn("天气", text_7h)
        self.assertIn("位置更新时间：08:00:00（距今约7小时，手机可能未及时上报，仅供参考）", text_7h)

    def test_cross_day_stale_status_shows_full_date_and_drops_yesterday_weather_and_steps(self):
        now = time.mktime((2026, 11, 23, 13, 0, 0, 0, 0, -1))
        yesterday_ts = time.mktime((2026, 11, 22, 20, 1, 26, 0, 0, -1))
        status = {
            **location.DEFAULT_LOCATION_STATUS,
            "state": "at_home",
            "address": "测试家园",
            "weather": {"weather": "晴", "temperature": "12"},
            "weather_fetched_at": yesterday_ts,
            "steps": 9254,
            "step_logical_date": "2026-11-22",
            "updated_at": yesterday_ts,
        }
        with (
            patch.object(location, "load_location_config", return_value=self._cfg()),
            patch.object(location, "load_location_status", return_value=status),
            patch.object(location.time, "time", return_value=now),
        ):
            text = location.format_location_for_prompt()

        self.assertIn("位置更新时间：2026-11-22 20:01:26（非今日，距今约16小时，手机未及时上报，仅供参考）", text)
        self.assertNotIn("天气", text)
        self.assertNotIn("今日运动步数", text)

    def test_step_logical_day_boundary_at_five_am(self):
        yesterday_ts = time.mktime((2026, 11, 22, 23, 30, 0, 0, 0, -1))
        status = {
            **location.DEFAULT_LOCATION_STATUS,
            "state": "at_home",
            "steps": 9254,
            "step_logical_date": "2026-11-22",
            "updated_at": yesterday_ts,
        }
        at_3am = time.mktime((2026, 11, 23, 3, 0, 0, 0, 0, -1))
        at_6am = time.mktime((2026, 11, 23, 6, 0, 0, 0, 0, -1))

        with (
            patch.object(location, "load_location_config", return_value=self._cfg()),
            patch.object(location, "load_location_status", return_value=status),
            patch.object(location.time, "time", return_value=at_3am),
        ):
            self.assertIn("今日运动步数：9254 步", location.format_location_for_prompt())

        with (
            patch.object(location, "load_location_config", return_value=self._cfg()),
            patch.object(location, "load_location_status", return_value=status),
            patch.object(location.time, "time", return_value=at_6am),
        ):
            self.assertNotIn("今日运动步数", location.format_location_for_prompt())

    async def test_process_heartbeat_persists_logical_date_and_drops_stale_steps_across_day(self):
        yesterday_ts = time.mktime((2026, 11, 22, 20, 1, 26, 0, 0, -1))
        today_noon = time.mktime((2026, 11, 23, 12, 0, 0, 0, 0, -1))
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "location_config.json"
            status_path = Path(tmp) / "location_status.json"
            config_path.write_text(json.dumps(self._cfg()), encoding="utf-8")
            status_path.write_text(
                json.dumps({
                    **location.DEFAULT_LOCATION_STATUS,
                    "state": "at_home",
                    "lng": 120.0,
                    "lat": 30.0,
                    "last_api_lng": 120.0,
                    "last_api_lat": 30.0,
                    "adcode": "330106",
                    "weather": {"weather": "晴"},
                    "weather_fetched_at": yesterday_ts,
                    "updated_at": yesterday_ts,
                    "steps": 9254,
                    "step_logical_date": "2026-11-22",
                }),
                encoding="utf-8",
            )
            with (
                patch.object(location, "LOCATION_CONFIG_PATH", config_path),
                patch.object(location, "LOCATION_STATUS_PATH", status_path),
                patch.object(location, "amap_weather", new=AsyncMock(return_value={"live": {"weather": "阴"}, "forecast": []})),
                patch.object(location.manager, "broadcast", new=AsyncMock()),
                patch.object(location.time, "time", return_value=today_noon),
            ):
                await location.process_heartbeat(120.0, 30.0, is_gcj02=True, skip_sentinel=True, steps=None)
                saved_dropped = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertNotIn("steps", saved_dropped)
                self.assertNotIn("step_logical_date", saved_dropped)

                await location.process_heartbeat(
                    120.0,
                    30.0,
                    is_gcj02=True,
                    skip_sentinel=True,
                    steps=512,
                    step_logical_date="2026-11-23",
                )
                saved_with_steps = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual(512, saved_with_steps["steps"])
                self.assertEqual("2026-11-23", saved_with_steps["step_logical_date"])

    async def test_slow_heartbeat_cannot_overwrite_newer_location_or_steps(self):
        import asyncio
        today = time.strftime("%Y-%m-%d", time.localtime())
        base_now = time.time()

        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "location_config.json"
            status_path = Path(tmp) / "location_status.json"
            config_path.write_text(json.dumps(self._cfg()), encoding="utf-8")
            status_path.write_text(
                json.dumps({
                    **location.DEFAULT_LOCATION_STATUS,
                    "state": "at_home",
                    "lng": 120.0,
                    "lat": 30.0,
                    "last_api_lng": 120.0,
                    "last_api_lat": 30.0,
                    "adcode": "330106",
                    "updated_at": base_now - 600,
                }),
                encoding="utf-8",
            )

            slow_entered = asyncio.Event()
            release_slow = asyncio.Event()
            regeo_calls = 0

            async def fake_regeo(lng, lat, key):
                nonlocal regeo_calls
                regeo_calls += 1
                if regeo_calls == 1:
                    slow_entered.set()
                    await release_slow.wait()
                    return {"address": "旧地点", "adcode": "330106"}
                return {"address": "新地点", "adcode": "330108"}

            broadcast = AsyncMock()
            on_change = AsyncMock()

            with (
                patch.object(location, "LOCATION_CONFIG_PATH", config_path),
                patch.object(location, "LOCATION_STATUS_PATH", status_path),
                patch.object(location, "amap_regeo", side_effect=fake_regeo),
                patch.object(location, "amap_weather", new=AsyncMock(return_value={"live": {"weather": "晴", "temperature": "20"}, "forecast": []})),
                patch.object(location, "_on_state_change", new=on_change),
                patch.object(location.manager, "broadcast", new=broadcast),
            ):
                # 请求 1（较早、较慢、10 步、采样较旧）卡在地理编码
                t1 = asyncio.create_task(
                    location.process_heartbeat(
                        120.05, 30.05, is_gcj02=True, steps=10, step_logical_date=today,
                        sampled_at=base_now - 120, sent_at=base_now - 60,
                    )
                )
                await asyncio.wait_for(slow_entered.wait(), timeout=2.0)

                # 请求 2（更新、更快、20 步）先完成落盘与广播
                r2 = await location.process_heartbeat(
                    120.20, 30.20, is_gcj02=True, steps=20, step_logical_date=today,
                    sampled_at=base_now - 20, sent_at=base_now - 20,
                )
                self.assertFalse(r2.get("stale"))

                # 放行慢请求 1，必须被拒绝，不得倒写 10 步或触发重复广播/哨兵
                release_slow.set()
                r1 = await asyncio.wait_for(t1, timeout=2.0)
                self.assertTrue(r1.get("stale"))

                saved = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual(20, saved["steps"])
                self.assertEqual("新地点", saved["address"])
                self.assertEqual(1, broadcast.await_count)
                self.assertEqual(1, on_change.await_count)

                # 随后到达一个携带 9 分钟前兜底位置缓存、但带了更新步数(35 步)的心跳：位置拒写、步数按序合并
                r3 = await location.process_heartbeat(
                    120.02, 30.02, is_gcj02=True, steps=35, step_logical_date=today,
                    sampled_at=base_now - 540, sent_at=base_now - 5, step_sampled_at=base_now - 5,
                )
                self.assertTrue(r3.get("stale"))
                saved_after_cache = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual("新地点", saved_after_cache["address"])
                self.assertEqual(35, saved_after_cache["steps"])
                self.assertEqual(1, broadcast.await_count)

                # 兼容旧客户端：不传 sampled_at 时按接收顺序 heartbeat_seq 拒绝慢请求覆盖
                regeo_calls = 0
                slow_entered = asyncio.Event()
                release_slow = asyncio.Event()
                legacy_slow = asyncio.create_task(
                    location.process_heartbeat(120.08, 30.08, is_gcj02=True, steps=18)
                )
                await asyncio.wait_for(slow_entered.wait(), timeout=2.0)
                legacy_fast = await location.process_heartbeat(120.25, 30.25, is_gcj02=True, steps=42)
                self.assertFalse(legacy_fast.get("stale"))
                release_slow.set()
                legacy_slow_res = await asyncio.wait_for(legacy_slow, timeout=2.0)
                self.assertTrue(legacy_slow_res.get("stale"))
                saved_legacy = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual(42, saved_legacy["steps"])
                self.assertEqual("新地点", saved_legacy["address"])
                self.assertEqual(2, broadcast.await_count)

    async def test_cross_city_weather_failure_drops_old_city_weather_and_retries_after_backoff(self):
        base_now = time.mktime((2026, 11, 23, 14, 0, 0, 0, 0, -1))
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "location_config.json"
            status_path = Path(tmp) / "location_status.json"
            config_path.write_text(json.dumps(self._cfg()), encoding="utf-8")
            status_path.write_text(
                json.dumps({
                    **location.DEFAULT_LOCATION_STATUS,
                    "state": "outside",
                    "lng": 120.1,
                    "lat": 30.1,
                    "last_api_lng": 120.1,
                    "last_api_lat": 30.1,
                    "address": "A市中心",
                    "adcode": "330100",
                    "weather": {"weather": "晴", "temperature": "25"},
                    "forecast": [{"date": "2026-11-23"}],
                    "weather_fetched_at": base_now - 120,
                    "weather_adcode": "330100",
                    "updated_at": base_now - 120,
                }),
                encoding="utf-8",
            )

            weather_mock = AsyncMock(side_effect=[
                {"live": {}, "forecast": []},  # 到达 B 市时查天气失败
                {"live": {"weather": "小雨", "temperature": "11"}, "forecast": []},  # 退避过后轻量心跳重试成功
            ])

            with (
                patch.object(location, "LOCATION_CONFIG_PATH", config_path),
                patch.object(location, "LOCATION_STATUS_PATH", status_path),
                patch.object(location, "amap_regeo", new=AsyncMock(return_value={"address": "B市车站", "adcode": "310100"})),
                patch.object(location, "amap_weather", new=weather_mock),
                patch.object(location.manager, "broadcast", new=AsyncMock()),
                patch.object(location, "save_chat_status"),
                patch.object(location.time, "time", return_value=base_now),
            ):
                # 1. 从 A 市显著移动到 B 市，B 市天气查询失败 -> 不得把 A 市 25°C 当成 B 市天气保存或展示
                await location.process_heartbeat(121.4, 31.2, is_gcj02=True, skip_sentinel=True)
                saved_b_fail = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual("310100", saved_b_fail["adcode"])
                self.assertEqual("", saved_b_fail["weather_adcode"])
                self.assertEqual({}, saved_b_fail["weather"])
                self.assertNotIn("25°C", location.format_location_for_prompt())
                self.assertEqual(1, weather_mock.await_count)

                # 2. 短退避窗口内再次轻量心跳：先不打爆接口
                with patch.object(location.time, "time", return_value=base_now + 10):
                    await location.process_heartbeat(121.4001, 31.2001, is_gcj02=True, skip_sentinel=True)
                self.assertEqual(1, weather_mock.await_count)

                # 3. 退避时间一到（远早于 1 小时缓存），即使仍是轻量心跳也立即重查 B 市天气并恢复
                with patch.object(location.time, "time", return_value=base_now + location.WEATHER_RETRY_BACKOFF_SECONDS + 5):
                    await location.process_heartbeat(121.4001, 31.2001, is_gcj02=True, skip_sentinel=True)
                self.assertEqual(2, weather_mock.await_count)
                saved_b_ok = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual("310100", saved_b_ok["weather_adcode"])
                self.assertEqual("小雨", saved_b_ok["weather"]["weather"])
                with patch.object(location.time, "time", return_value=base_now + 70):
                    self.assertIn("天气：小雨 11°C", location.format_location_for_prompt())

    async def test_legacy_heartbeat_accepted_after_process_restart_with_persisted_seq(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "location_config.json"
            status_path = root / "location_status.json"
            config_path.write_text(json.dumps({"enabled": True, "amap_key": ""}), encoding="utf-8")
            base_now = time.time() - 5.0
            status_path.write_text(
                json.dumps({
                    **location.DEFAULT_LOCATION_STATUS,
                    "lng": 100.0,
                    "lat": 30.0,
                    "heartbeat_seq": 40,
                    "updated_at": base_now,
                }),
                encoding="utf-8",
            )

            with (
                patch.object(location, "LOCATION_CONFIG_PATH", config_path),
                patch.object(location, "LOCATION_STATUS_PATH", status_path),
                patch.object(location, "_HEARTBEAT_SEQ", 0),
                patch.object(location.manager, "broadcast", new=AsyncMock()),
            ):
                # 模拟进程重启后内存序号从 0 恢复：首条不带 sampled_at 的旧客户端心跳必须推进至 41 并被接受
                res = await location.process_heartbeat(101.0, 30.0, is_gcj02=True, steps=25)
                self.assertFalse(res.get("stale"))
                saved = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual(101.0, saved["lng"])
                self.assertEqual(41, saved["heartbeat_seq"])

    async def test_late_post_commit_broadcast_reconciles_to_latest_and_skips_stale_sentinel(self):
        import asyncio
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "location_config.json"
            status_path = root / "location_status.json"
            config_path.write_text(
                json.dumps({
                    "enabled": True,
                    "amap_key": "mock-key",
                    "home_lng": 100.0,
                    "home_lat": 30.0,
                    "home_threshold": 500,
                }),
                encoding="utf-8",
            )
            status_path.write_text(
                json.dumps({
                    **location.DEFAULT_LOCATION_STATUS,
                    "state": "at_home",
                    "lng": 100.0,
                    "lat": 30.0,
                }),
                encoding="utf-8",
            )

            outside_bcast_paused = asyncio.Event()
            release_outside_bcast = asyncio.Event()
            published_states: list[str] = []
            sentinel_states: list[str] = []

            async def fake_broadcast(event: dict):
                st = ((event or {}).get("data") or {}).get("state")
                if st == "outside" and not outside_bcast_paused.is_set():
                    outside_bcast_paused.set()
                    await release_outside_bcast.wait()
                published_states.append(st)

            async def fake_state_change(old_s: str, new_s: str, status: dict, cfg: dict):
                sentinel_states.append(new_s)

            with (
                patch.object(location, "LOCATION_CONFIG_PATH", config_path),
                patch.object(location, "LOCATION_STATUS_PATH", status_path),
                patch.object(location, "_HEARTBEAT_SEQ", 0),
                patch.object(location, "amap_regeo", new=AsyncMock(return_value={"address": "模拟路", "adcode": "A"})),
                patch.object(location, "amap_weather", new=AsyncMock(return_value={"live": {"weather": "晴"}})),
                patch.object(location, "is_location_quiet_hours", return_value=False),
                patch.object(location.manager, "broadcast", side_effect=fake_broadcast),
                patch.object(location, "_on_state_change", side_effect=fake_state_change),
            ):
                task_outside = asyncio.create_task(location.process_heartbeat(101.0, 30.0, is_gcj02=True))
                await asyncio.wait_for(outside_bcast_paused.wait(), timeout=2.0)

                # 第二次回家心跳在外出广播挂起期间完成提交、广播与哨兵通知（不死锁）
                await asyncio.wait_for(
                    location.process_heartbeat(100.0, 30.0, is_gcj02=True),
                    timeout=2.0,
                )
                saved_mid = json.loads(status_path.read_text(encoding="utf-8"))
                self.assertEqual("at_home", saved_mid["state"])

                # 放行迟到的外出广播后：广播必须严格单调收敛到 at_home（不能出现回家→外出→回家），且过时外出不得再触发哨兵
                release_outside_bcast.set()
                await asyncio.wait_for(task_outside, timeout=2.0)

            self.assertEqual(["outside", "at_home"], published_states)
            self.assertEqual(["at_home"], sentinel_states)
            saved_final = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual("at_home", saved_final["state"])

    async def test_stale_sentinel_paused_on_model_skips_log_and_core_after_resume(self):
        import asyncio
        import camera
        import memory
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "location_config.json"
            status_path = root / "location_status.json"
            config_path.write_text(
                json.dumps({
                    "enabled": True,
                    "amap_key": "mock-key",
                    "home_lng": 100.0,
                    "home_lat": 30.0,
                    "home_threshold": 500,
                }),
                encoding="utf-8",
            )
            status_path.write_text(
                json.dumps({
                    **location.DEFAULT_LOCATION_STATUS,
                    "state": "at_home",
                    "lng": 100.0,
                    "lat": 30.0,
                }),
                encoding="utf-8",
            )

            sentinel_paused = asyncio.Event()
            release_sentinel = asyncio.Event()
            monitor_logs: list[str] = []
            core_wakeups: list[str] = []

            async def fake_sentinel_text(scfg: dict, prompt: str, timeout: int = 60) -> str:
                is_outside = "从家里出门了" in prompt
                if is_outside:
                    sentinel_paused.set()
                    await release_sentinel.wait()
                    return json.dumps({"monitoringlog": "outside", "call_core": True, "core_reason": "outside"})
                return json.dumps({"monitoringlog": "at_home", "call_core": True, "core_reason": "at_home"})

            async def fake_core(event_desc: str, status: dict, core_reason: str, *args):
                core_wakeups.append(status.get("state", ""))

            with (
                patch.object(location, "LOCATION_CONFIG_PATH", config_path),
                patch.object(location, "LOCATION_STATUS_PATH", status_path),
                patch.object(location, "_HEARTBEAT_SEQ", 0),
                patch.object(location, "save_chat_status"),
                patch.object(location, "amap_regeo", new=AsyncMock(return_value={"address": "模拟路", "adcode": "A"})),
                patch.object(location, "amap_weather", new=AsyncMock(return_value={"live": {"weather": "晴"}})),
                patch.object(location, "is_location_quiet_hours", return_value=False),
                patch.object(location, "get_sentinel_config", return_value={"ready": True}),
                patch.object(location.manager, "broadcast", new=AsyncMock()),
                patch.object(camera, "read_logs_since", return_value=[]),
                patch.object(camera, "append_monitor_log", side_effect=lambda entry: monitor_logs.append(entry["monitoringlog"])),
                patch.object(camera, "async_get_last_aion_timeline_user_msg_time", new=AsyncMock(return_value=0)),
                patch.object(camera, "async_get_recent_aion_timeline_text", new=AsyncMock(return_value="")),
                patch.object(memory, "_call_sentinel_text", side_effect=fake_sentinel_text),
                patch.object(location, "_call_core_location", side_effect=fake_core),
            ):
                task_outside = asyncio.create_task(location.process_heartbeat(101.0, 30.0, is_gcj02=True))
                await asyncio.wait_for(sentinel_paused.wait(), timeout=2.0)

                # 外出哨兵卡在模型等待期间，回家心跳已完成并写日志、唤醒 Core
                await asyncio.wait_for(location.process_heartbeat(100.0, 30.0, is_gcj02=True), timeout=2.0)

                # 放行迟到的外出哨兵后，不得再追加外出监控日志或再次唤醒 Core
                release_sentinel.set()
                await asyncio.wait_for(task_outside, timeout=2.0)

            self.assertEqual(["📍 at_home"], monitor_logs)
            self.assertEqual(["at_home"], core_wakeups)
            saved_final = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual("at_home", saved_final["state"])

    async def test_core_mid_stream_and_burst_broadcasts_respect_latest_commit(self):
        import asyncio
        import ai_providers
        import autonomy_state
        import camera
        import config
        import context_builder
        import database
        import memory
        import proactive_companionship
        import schedule
        from contextlib import ExitStack

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "location_config.json"
            status_path = root / "location_status.json"
            config_path.write_text(
                json.dumps({
                    "enabled": True,
                    "amap_key": "mock-key",
                    "home_lng": 100.0,
                    "home_lat": 30.0,
                    "home_threshold": 500,
                }),
                encoding="utf-8",
            )
            status_path.write_text(
                json.dumps({
                    **location.DEFAULT_LOCATION_STATUS,
                    "state": "at_home",
                    "lng": 100.0,
                    "lat": 30.0,
                }),
                encoding="utf-8",
            )

            # 1. 超过 16 次连续在广播内插入的新心跳，单飞补发循环必须最终送达 seq=18
            inserted = 0
            observed_seqs: list[tuple[int, str]] = []

            async def burst_broadcast(ev: dict):
                nonlocal inserted
                if ev.get("type") != "location_update":
                    return
                frame = ev["data"]
                if inserted < 17:
                    inserted += 1
                    await asyncio.wait_for(
                        location.process_heartbeat(
                            101.0 if inserted == 17 else 100.0,
                            30.0,
                            is_gcj02=True,
                            steps=20 + inserted,
                        ),
                        timeout=2.0,
                    )
                observed_seqs.append((frame.get("heartbeat_seq", 0), frame.get("state", "")))

            with (
                patch.object(location, "LOCATION_CONFIG_PATH", config_path),
                patch.object(location, "LOCATION_STATUS_PATH", status_path),
                patch.object(location, "_HEARTBEAT_SEQ", 0),
                patch.object(location, "save_chat_status"),
                patch.object(location, "amap_regeo", new=AsyncMock(return_value={"address": "模拟路", "adcode": "A"})),
                patch.object(location, "amap_weather", new=AsyncMock(return_value={"live": {"weather": "晴"}})),
                patch.object(location, "is_location_quiet_hours", return_value=False),
                patch.object(location, "_notify_sentinel", new=AsyncMock()),
                patch.object(location.manager, "broadcast", side_effect=burst_broadcast),
            ):
                await asyncio.wait_for(location.process_heartbeat(101.0, 30.0, is_gcj02=True), timeout=3.0)

            self.assertEqual(18, json.loads(status_path.read_text(encoding="utf-8"))["heartbeat_seq"])
            self.assertEqual((18, "outside"), observed_seqs[-1])

            # 2. Core 已进入流式生成阶段后被更新心跳超车：放行流式生成后必须跳过保存消息与追加/广播监控日志
            location._HEARTBEAT_SEQ = 0
            status_path.write_text(
                json.dumps({**location.DEFAULT_LOCATION_STATUS, "state": "at_home", "lng": 100.0, "lat": 30.0}),
                encoding="utf-8",
            )
            stream_entered = asyncio.Event()
            release_stream = asyncio.Event()
            room_writes: list[str] = []
            core_logs: list[str] = []
            log_broadcasts: list[str] = []

            async def gated_stream(*a, **kw):
                stream_entered.set()
                await release_stream.wait()
                yield "过时的外出回复"

            async def fake_save_chatroom(*a, **kw):
                room_writes.append("saved")

            async def core_broadcast(ev: dict):
                if ev.get("type") == "monitor_log":
                    log_broadcasts.append(ev["data"]["monitoringlog"])

            with ExitStack() as stack:
                enter = stack.enter_context
                db_path = str(root / "test.db")
                enter(patch.object(config, "DB_PATH", db_path))
                enter(patch.object(database, "DB_PATH", db_path))
                enter(patch.object(location, "LOCATION_CONFIG_PATH", config_path))
                enter(patch.object(location, "LOCATION_STATUS_PATH", status_path))
                enter(patch.object(location, "_HEARTBEAT_SEQ", 0))
                enter(patch.object(location, "load_worldbook", return_value={}))
                enter(patch.object(location, "save_chat_status"))
                enter(patch.object(location, "amap_regeo", new=AsyncMock(return_value={"address": "模拟路", "adcode": "A"})))
                enter(patch.object(location, "amap_weather", new=AsyncMock(return_value={"live": {"weather": "晴"}})))
                enter(patch.object(location, "is_location_quiet_hours", return_value=False))
                enter(patch.object(location, "_notify_sentinel", new=AsyncMock()))
                enter(patch.object(location.manager, "any_tts_enabled", return_value=False))
                enter(patch.object(location.manager, "broadcast", side_effect=core_broadcast))
                enter(patch.object(camera, "append_monitor_log", side_effect=lambda x: core_logs.append(x["monitoringlog"])))
                enter(patch.object(memory, "recall_memories", new=AsyncMock(return_value=([], None))))
                enter(patch.object(context_builder, "fetch_merged_timeline", new=AsyncMock(return_value=[])))
                enter(patch.object(proactive_companionship, "inject_proactive_ability", lambda *a: None))
                enter(patch.object(autonomy_state, "inject_autonomy_ability", new=AsyncMock()))
                enter(patch.object(ai_providers, "stream_ai", side_effect=gated_stream))
                enter(patch.object(schedule.schedule_mgr, "_resolve_target", return_value={"type": "chatroom", "room_id": "r1"}))
                enter(patch.object(schedule.schedule_mgr, "_save_to_chatroom", side_effect=fake_save_chatroom))
                enter(patch.object(schedule, "_process_background_reply_commands", new=AsyncMock(side_effect=lambda full_text, **kw: full_text)))

                await database.init_db()
                async with database.get_db() as db:
                    await db.execute(
                        "INSERT INTO conversations (id, title, model, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                        ("conv-loc-1", "test", "gemini-3-flash", 100.0, 100.0),
                    )
                    await db.execute("INSERT INTO chatroom_rooms(id,title,type,created_at,updated_at) VALUES('r1','测试','group',1,1)")
                    await db.commit()
                await location.process_heartbeat(101.0, 30.0, is_gcj02=True)
                old_outside = location.load_location_status()
                core_task = asyncio.create_task(location._call_core_location("外出", old_outside, "reason", [], 0))
                await asyncio.wait_for(stream_entered.wait(), timeout=2.0)

                await asyncio.wait_for(location.process_heartbeat(100.0, 30.0, is_gcj02=True), timeout=2.0)
                release_stream.set()
                await asyncio.wait_for(core_task, timeout=2.0)

            self.assertEqual([], room_writes)
            self.assertEqual([], core_logs)
            self.assertEqual([], log_broadcasts)


if __name__ == "__main__":
    unittest.main()
