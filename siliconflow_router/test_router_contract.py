"""Protect the routing behavior shared by the CLI and the MCP surface."""
import argparse
import asyncio
import contextlib
import io
import json
import unittest
from unittest.mock import patch

import router_cli
import router_core as core


class RecommendationTests(unittest.TestCase):

    def test_token_counts_are_nonnegative_json_integers_at_every_boundary(self):
        import server

        tools = asyncio.run(server.handle_list_tools())
        schema = next(tool.inputSchema for tool in tools if tool.name == "route_task")
        state = core.RouterState()
        for key in ("input_tokens", "output_tokens"):
            prop = schema["properties"]["estimated_" + key]
            self.assertEqual(prop.get("minimum"), 0)
            self.assertEqual(prop.get("maximum"), 2**53 - 1)
            for invalid in (-1, 1.25, None, "9", False, True, 2**53, 10**320):
                with self.subTest(key=key, value=invalid):
                    with self.assertRaises(ValueError):
                        core.recommend("hello", profile="siliconflow", state=state, **{key: invalid})
                    request = {"query": "hi", "estimated_" + key: invalid}
                    with self.assertRaises(ValueError):
                        asyncio.run(server.handle_call_tool("route_task", request))
            for invalid in ("-1", "1.25", "xyz", str(2**53)):
                flag = "--" + key.replace("_", "-")
                with patch("sys.argv", ["fixture", "route", "hi", flag, invalid]):
                    with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                        router_cli.main()
                    self.assertEqual(caught.exception.code, 2)
        both_zero = core.recommend("test", profile="siliconflow", state=state, input_tokens=0, output_tokens=0)
        self.assertEqual(both_zero.cost["total"], 0.0)

    def test_literal_query_is_separate_from_flags(self):
        for query in ["--help", "--image", "--profile=siliconflow", "-x", "--", "line one\nline two"]:
            argv = ["fixture", "route", "--profile", "moonshot", "--image", "--", query]
            with patch("sys.argv", argv), contextlib.redirect_stdout(io.StringIO()) as response:
                router_cli.main()
            data = json.loads(response.getvalue())
            self.assertEqual(data["router_profile"], "moonshot")
            self.assertTrue(data["openclaw_model_id"].startswith("moonshot/"))

    def test_precedence_and_length_boundary(self):
        for query, image, kind, complexity in (
            ("pipeline code", True, "vision", "normal"),
            ("analysis 图表", True, "vision", "high"),
            ("WORKFLOW code", False, "reasoning", "high"),
            ("code why", False, "coding", "normal"),
            ("x" * 8000, False, "general", "normal"),
            ("x" * 8001, False, "long-context", "high"),
            ("x" * 8001 + "Refactor", False, "coding", "normal"),
        ):
            with self.subTest(query_length=len(query), kind=kind):
                intent = core.analyze_intent(query, image)
                self.assertEqual((intent["type"], intent["complexity"]), (kind, complexity))

    def test_priority_and_explicit_override_stay_profile_local(self):
        for profile in core.VALID_PROFILES:
            registry = core.get_registry(profile)
            forced = next(reversed(registry))
            state = core.RouterState(mode="power", forced_model=forced)
            self.assertEqual(core.recommend("why", profile=profile, state=state).key, forced)
            automatic = core.RouterState(forced_model=forced)
            quality = core.recommend("hello", profile=profile, state=automatic)
            balanced = core.recommend("hello", profile=profile, state=automatic, priority="balanced")
            self.assertEqual(balanced, quality)
            self.assertTrue(balanced.model_ref.startswith(profile + "/"))
            self.assertIn(balanced.model_ref, balanced.route_tag)

    def test_cli_and_mcp_agree_with_local_fallback_contract(self):
        import server

        async def check():
            for profile in core.VALID_PROFILES:
                for query, image in (("hi", False), ("complex code", False), ("图表", True)):
                    options = argparse.Namespace(query=[query], profile=profile, image=image,
                                                 priority="quality", input_tokens=1611, output_tokens=75)
                    with contextlib.redirect_stdout(io.StringIO()) as stdout:
                        router_cli.cmd_route(options)
                    cli = json.loads(stdout.getvalue())
                    response = await server.handle_call_tool("route_task", {
                        "query": query, "profile": profile, "has_image": image,
                        "estimated_input_tokens": 1611, "estimated_output_tokens": 75,
                    })
                    mcp = json.loads(response[0].text)
                    for key in ("model_key", "openclaw_model_id", "openclaw_route_tag"):
                        self.assertEqual(cli[key], mcp["decision"][key])
                    self.assertEqual(cli["预估成本(CNY)"], mcp["cost_estimate"]["total"])
                    keys = core.fallback_keys(profile, cli["model_key"])
                    expected = [core.openclaw_model_ref(profile, core.get_registry(profile)[key]) for key in keys]
                    self.assertEqual(mcp["fallback_chain"], expected)

        with patch.object(server, "_router", server.ModelRouter()):
            asyncio.run(check())

    def test_returned_values_cannot_change_a_future_decision(self):
        for profile in core.VALID_PROFILES:
            state = core.RouterState()
            result = core.recommend("hello", profile=profile, state=state)
            ref = result.model_ref
            capabilities = list(result.model["capabilities"])
            result.model["id"] = "test-mutation"
            core.models_for_tier(profile, None)[result.key]["capabilities"].clear()
            again = core.recommend("hello", profile=profile, state=state)
            self.assertEqual(again.model_ref, ref)
            self.assertEqual(again.model["capabilities"], capabilities)

    def test_alternatives_exclude_the_primary_before_applying_the_limit(self):
        for profile in core.VALID_PROFILES:
            models = core.get_registry(profile)
            for primary, info in models.items():
                eligible = [key for key, value in models.items() if key != primary
                            and value["tier"] - info["tier"] in (0, 1)]
                for limit in (-1, 0, 1, 3, 99):
                    keys = core.fallback_keys(profile, primary, limit)
                    self.assertEqual(keys, eligible[:max(0, limit)])
                    self.assertNotIn(primary, keys)
                    refs = [core.openclaw_model_ref(profile, models[key]) for key in keys]
                    self.assertEqual(len(set(refs)), len(keys))
                    self.assertNotIn(core.openclaw_model_ref(profile, info), refs)
            self.assertEqual(core.fallback_keys(profile, "unknown"), [])

    def test_tier_selection_returns_an_independent_mapping(self):
        for profile in core.VALID_PROFILES:
            original = dict(core.get_registry(profile))
            for key, model in core.models_for_tier(profile, None).items():
                self.assertIsNot(model, original[key])
                for name, value in model.items():
                    if not isinstance(value, (str, int, float, bool, type(None))):
                        self.assertIsNot(value, original[key][name])
                        self.assertIsInstance(value, list)
                        self.assertTrue(all(isinstance(item, str) for item in value))
            for tier in (None, 1, 2, 3, 4, 5, 6):
                filtered = core.models_for_tier(profile, tier)
                self.assertEqual(list(filtered), [k for k, v in original.items() if tier is None or v["tier"] == tier])
                filtered.clear()
            self.assertEqual(core.get_registry(profile), original)


if __name__ == "__main__":
    unittest.main()
