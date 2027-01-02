"""推理档位能力一致性治理单元测试。"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import ai_providers
import config
import database
from persona_lab_autochat import normalize_auto_chat_config
import persona_lab_core
import reasoning_effort
import system_logs
from routes import settings as settings_route


class ReasoningEffortGovernanceTests(unittest.IsolatedAsyncioTestCase):
    def test_codex_dynamic_catalog_filters_non_chat_semantics_without_five_level_cap(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            catalog = {
                "models": [
                    {
                        "slug": "gpt-6.3-astra",
                        "default_reasoning_level": "low",
                        "supports_reasoning_effort_updates": True,
                        "supported_reasoning_levels": [
                            {"effort": "minimal", "description": "Ultra-fast minimal reasoning"},
                            {"effort": "low", "description": "Fast responses"},
                            {"effort": "medium", "description": "Balanced"},
                            {"effort": "high", "description": "Greater depth"},
                            {"effort": "xhigh", "description": "Extra high depth"},
                            {"effort": "max", "description": "Maximum depth"},
                            {"effort": "ultra", "description": "Maximum reasoning with automatic task delegation"},
                            {"effort": "persistent", "description": "Keep working on long-running tasks"},
                        ],
                    }
                ]
            }
            (home / "companion-models.json").write_text(json.dumps(catalog), encoding="utf-8")
            cap = reasoning_effort.get_model_effort_capability(
                "Codex-6.3-Astra",
                cfg={"provider": "codex_cli", "model": "gpt-6.3-astra"},
                codex_home=home,
                source_cache=home / "nonexistent.json",
            )
            self.assertEqual(cap["state"], "supported")
            self.assertEqual(cap["source"], "dynamic")
            # 保留 6 个对话级档位（不写死五档上限），仅按非对话语义过滤 ultra / persistent
            self.assertEqual(cap["supported_efforts"], ["minimal", "low", "medium", "high", "xhigh", "max"])
            self.assertEqual(cap["filtered_non_chat_efforts"], ["ultra", "persistent"])
            self.assertEqual(cap["default_effort"], "low")

    def test_three_state_capability_and_model_level_granularity(self):
        # 已知不支持
        cap_dt = reasoning_effort.get_model_effort_capability(
            "DTMaaS · Qwen4-Max", cfg={"provider": "dtmaas", "model": "qwen4-max"}
        )
        self.assertEqual(cap_dt["state"], "unsupported")
        self.assertEqual(cap_dt["supported_efforts"], [])
        self.assertEqual(cap_dt["configurable_efforts"], [])

        # 能力未知（custom_openai / siwc 不把手动选项宣称为实际支持）
        cap_custom = reasoning_effort.get_model_effort_capability(
            "自定义路由", cfg={"provider": "custom_openai", "model": "some-relay-model"}
        )
        self.assertEqual(cap_custom["state"], "unknown")
        self.assertEqual(cap_custom["supported_efforts"], [])
        self.assertTrue(len(cap_custom["configurable_efforts"]) >= 5)

        cap_siwc = reasoning_effort.get_model_effort_capability(
            "ChatGPT-6.1-Sol", cfg={"provider": "siwc", "model": "gpt-6.1-sol"}
        )
        self.assertEqual(cap_siwc["state"], "unknown")
        self.assertEqual(cap_siwc["supported_efforts"], [])

        # 同一供应商下不同模型细化能力：Kiro ACP 的 kimi-k3 与 claude-opus-5.5 不同
        cap_kimi = reasoning_effort.get_model_effort_capability(
            "Kiro ACP · Kimi K3", cfg={"provider": "kiro_acp", "model": "kimi-k3"}
        )
        cap_opus = reasoning_effort.get_model_effort_capability(
            "Kiro ACP · Claude Opus 5.5", cfg={"provider": "kiro_acp", "model": "claude-opus-5.5"}
        )
        self.assertEqual(cap_kimi["supported_efforts"], ["low", "high", "max"])
        self.assertEqual(cap_opus["supported_efforts"], ["low", "medium", "high", "xhigh", "max"])

        # DeepSeek 直连明确支持 none（关闭推理），区分未设置 / none / 具体档位
        with patch.object(config, "get_key", side_effect=lambda k: "ds-key" if k == "deepseek" else ""):
            cap_ds = reasoning_effort.get_model_effort_capability(
                "DeepSeek V4.1 Flash", cfg={"provider": "deepseek", "model": "deepseek-flash"}
            )
            self.assertTrue(cap_ds["supports_none"])
            self.assertEqual(cap_ds["supported_efforts"], ["none", "low", "high", "max"])

    def test_explicit_incompatible_blocked_while_implicit_global_default_safe(self):
        with patch.object(config, "get_key", side_effect=lambda k: "ds-key" if k == "deepseek" else ""):
            # 显式配置 medium 在直连 DeepSeek 上必须拦停，不静默降级
            res_explicit = reasoning_effort.validate_effort_for_model(
                "DeepSeek V4.1 Flash", "medium", explicit=True,
                cfg={"provider": "deepseek", "model": "deepseek-flash"},
            )
            self.assertIsNotNone(res_explicit["error"])
            self.assertIn("不支持推理档位", res_explicit["error"])
            self.assertIsNone(res_explicit["effective_effort"])

            # 隐式全局默认（如后台任务）不适用于 DeepSeek 时，改走模型默认并留 note，不崩溃
            res_implicit = reasoning_effort.validate_effort_for_model(
                "DeepSeek V4.1 Flash", "medium", explicit=False,
                cfg={"provider": "deepseek", "model": "deepseek-flash"},
            )
            self.assertIsNone(res_implicit["error"])
            self.assertEqual(res_implicit["effective_effort"], "high")
            self.assertIsNone(res_implicit["requested_effort"])
            self.assertIn("模型默认档位", res_implicit["note"])

            # 未设置（None / ""）与关闭推理（"none"）严格区分
            res_unset = reasoning_effort.validate_effort_for_model(
                "DeepSeek V4.1 Flash", "", explicit=True,
                cfg={"provider": "deepseek", "model": "deepseek-flash"},
            )
            self.assertIsNone(res_unset["requested_effort"])
            self.assertIsNone(res_unset["effective_effort"])

            res_none = reasoning_effort.validate_effort_for_model(
                "DeepSeek V4.1 Flash", "none", explicit=True,
                cfg={"provider": "deepseek", "model": "deepseek-flash"},
            )
            self.assertEqual(res_none["requested_effort"], "none")
            self.assertEqual(res_none["effective_effort"], "none")

    async def test_stream_ai_blocks_explicit_incompatible_effort_before_provider_call(self):
        with patch.object(config, "get_key", side_effect=lambda k: "ds-key" if k == "deepseek" else ""), \
             patch.object(ai_providers, "call_deepseek") as mock_ds:
            chunks = [
                c async for c in ai_providers.stream_ai(
                    [{"role": "user", "content": "hi"}],
                    "DeepSeek V4.1 Flash",
                    meta={"reasoning_effort": "medium"},
                    include_device_context=False,
                )
            ]
            self.assertEqual(mock_ds.call_count, 0)
            self.assertTrue(any("[配置错误]" in str(c) and "medium" in str(c) for c in chunks))

    def test_system_logs_generation_params_distinguishes_requested_and_actual_sent(self):
        params = system_logs.build_generation_params(
            actual_sent={"reasoning_effort": "HIGH"},
            requested={"reasoning_effort": "high"},
            field_aliases={"reasoning_effort": "thinkingConfig.thinkingLevel"},
            notes={"reasoning_effort": "Vertex 协议格式转换（大写发送，未改动推理档位）"},
        )
        self.assertEqual(params["requested"]["reasoning_effort"], "high")
        self.assertEqual(params["actual_sent"]["reasoning_effort"], "HIGH")
        self.assertEqual(params["fields"]["reasoning_effort"]["requested"], "high")
        self.assertEqual(params["fields"]["reasoning_effort"]["value"], "HIGH")
        self.assertIn("协议格式转换", params["fields"]["reasoning_effort"]["note"])

    def test_persona_lab_extract_usage_three_state_reasoning_and_nested_cache(self):
        # 1. 实测真实零值（无思考文本，上游明确报 0）
        u_zero = persona_lab_core.extract_lab_usage({
            "prompt_tokens": 7000,
            "completion_tokens": 100,
            "raw": {"cached_input_tokens": 6500, "reasoning_output_tokens": 0},
        }, duration_ms=1200)
        self.assertEqual(u_zero["cached_tokens"], 6500)
        self.assertTrue(u_zero["cache_hit"])
        self.assertEqual(u_zero["reasoning_tokens"], 0)
        self.assertEqual(u_zero["reasoning_tokens_status"], "measured")

        # 2. 实测非零推理 Token
        u_meas = persona_lab_core.extract_lab_usage({
            "prompt_tokens": 8000,
            "completion_tokens": 400,
            "raw": {"cached_input_tokens": 7000, "reasoning_output_tokens": 250},
        })
        self.assertEqual(u_meas["reasoning_tokens"], 250)
        self.assertEqual(u_meas["reasoning_tokens_status"], "measured")

        # 3. 无法可靠拆分（上游报 thoughtTokens=0，但流式收到非空 reasoning_content）
        u_merged = persona_lab_core.extract_lab_usage({
            "prompt_tokens": 12000,
            "completion_tokens": 500,
            "reasoning_content": "I am weighing which memory to pick...",
            "raw": {"cachedReadTokens": 9000, "thoughtTokens": 0},
        })
        self.assertEqual(u_merged["cached_tokens"], 9000)
        self.assertIsNone(u_merged["reasoning_tokens"])
        self.assertEqual(u_merged["reasoning_tokens_status"], "unreliable_merged")

        # 4. 字段缺失
        u_missing = persona_lab_core.extract_lab_usage({
            "prompt_tokens": 1000,
            "completion_tokens": 50,
        })
        self.assertIsNone(u_missing["reasoning_tokens"])
        self.assertEqual(u_missing["reasoning_tokens_status"], "missing")

    async def test_custom_route_keeps_its_own_effort_and_explicit_unset_is_not_inherited(self):
        sent = []

        async def transport(**kwargs):
            sent.append(kwargs["payload"])
            yield "已回复"

        key = "测试自定义线路"
        model = {"provider": "custom_openai", "model": "synthetic", "base_url": "http://127.0.0.1:9/v1",
                 "api_key": "fixture", "use_default_reasoning_effort": False, "reasoning_effort": "max"}
        with patch.dict(config.MODELS, {key: model}), patch.dict(config.SETTINGS, {
            "siwc_reasoning_effort": "medium",
            "window_reasoning_efforts": {"private:fixture": ""},
        }), patch.object(ai_providers, "_stream_openai_chat_completions", transport):
            messages = [{"role": "user", "content": "测试"}]
            for meta in ({}, {"_conv_id": "fixture"}):
                self.assertEqual(
                    [c async for c in ai_providers.stream_ai(messages, key, meta, include_device_context=False)],
                    ["已回复"],
                )
        self.assertEqual(sent[0]["reasoning_effort"], "max")
        self.assertNotIn("reasoning_effort", sent[1])

    def test_autochat_uses_capabilities_for_none_and_rejects_incompatible_effort(self):
        with patch.object(config, "get_key", return_value="fixture"):
            options = {"agent_model_key": "DeepSeek V4.1 Flash", "reasoning_effort": "none"}
            self.assertEqual(normalize_auto_chat_config(options)["reasoning_effort"], "none")
            with self.assertRaisesRegex(ValueError, "medium"):
                normalize_auto_chat_config({**options, "reasoning_effort": "medium"})

    async def test_historical_usage_reads_call_log_without_recomputing_total(self):
        await database.init_db()
        window = "usage-governance-fixture"
        async with database.get_db() as db:
            await db.execute(
                "INSERT INTO persona_lab_windows (id, persona_id, title, created_at, updated_at) VALUES (?, 'aion', '测试', 1, 1)",
                (window,),
            )
            await db.commit()
        msg = await persona_lab_core.save_lab_message(
            window, role="assistant", source="candidate_model", content="回复", reasoning_content="有思考",
            usage={"total_tokens": 110},
        )
        with tempfile.TemporaryDirectory() as folder, patch.object(
            system_logs, "LOG_DB_PATH", Path(folder) / "system_logs.db",
        ):
            with closing(sqlite3.connect(Path(folder) / "system_logs.db")) as db, db:
                db.execute("CREATE TABLE logs (id TEXT PRIMARY KEY, payload TEXT)")
                db.execute("INSERT INTO logs VALUES (?, ?)", ("real-shape", json.dumps({
                    "usage": {
                        "prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 999,
                        "raw": {"cachedReadTokens": 0, "thoughtTokens": 0},
                    },
                })))
            await persona_lab_core.record_lab_call_log(
                window, message_id=msg["id"], caller_role="candidate_model", provider="antigravity_acp",
                model_key="测试", system_log_id="real-shape", usage={"total_tokens": 110}, duration_ms=1,
                status="ok", error=None,
            )
            details = (await persona_lab_core.list_lab_messages(window))[0]["usage"]
            log = (await persona_lab_core.list_lab_logs(window))[0]["usage"]
            summary = (await persona_lab_core.get_window_usage_summary(window))["candidate_model"]
        for usage in (details, log):
            self.assertEqual(usage["total_tokens"], 110)
            self.assertEqual((usage["input_tokens"], usage["cached_tokens"], usage["uncached_input_tokens"]), (100, 0, 100))
            self.assertEqual(usage["reasoning_tokens_status"], "unreliable_merged")
            self.assertEqual(usage["visible_reply_chars"], 2)
        self.assertEqual((summary["cache_hit_calls"], summary["cache_hit_rate"]), (0, 0))
        self.assertEqual(summary["reasoning_tokens_unreliable_calls"], 1)

    async def test_settings_effort_endpoint_rejects_invalid_and_supports_unset(self):
        before = dict(config.SETTINGS)
        try:
            with patch.object(settings_route, "save_settings"), \
                 patch.object(config, "get_key", side_effect=lambda k: "ds-key" if k == "deepseek" else ""):
                # 拒绝不兼容档位，不静默改成 medium
                with self.assertRaises(settings_route.HTTPException) as ctx:
                    await settings_route.update_siwc_reasoning_effort(
                        settings_route.SiwcEffortUpdate(
                            reasoning_effort="medium",
                            model_key="DeepSeek V4.1 Flash",
                        )
                    )
                self.assertEqual(ctx.exception.status_code, 400)

                # 允许清空为未设置（""）
                res = await settings_route.update_siwc_reasoning_effort(
                    settings_route.SiwcEffortUpdate(reasoning_effort="")
                )
                self.assertEqual(res["siwc_reasoning_effort"], "")
        finally:
            config.SETTINGS.clear()
            config.SETTINGS.update(before)


if __name__ == "__main__":
    unittest.main()
