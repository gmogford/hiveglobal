import json
import math
import re
from types import SimpleNamespace as NS

import pytest

from radar.regime_radar import OUTPUT_SCHEMA, Features, Regime, build_request, classify, parse_response

F = Features("BTC", "2026-12-28T12:00:00Z", 0.4, 0.9, 2.5, 0.5, 0.1, 0.0, 0.1, None)


def reply(body, stop="end_turn"):
    text = body if isinstance(body, str) else json.dumps(body)
    return NS(stop_reason=stop, usage=NS(cache_read_input_tokens=900),
              content=[NS(type="thinking", thinking=""), NS(type="text", text=text)])


def test_request_shape():
    r = build_request(F)
    assert r["model"] == "claude-opus-5-6" and r["output_config"]["effort"] == "low"
    assert r["system"][0]["cache_control"]["type"] == "ephemeral"
    assert not {"thinking", "temperature", "tools", "tool_choice"} & set(r)
    assert set(OUTPUT_SCHEMA["properties"]["regime"]["enum"]) == {
        "QUIET_TREND", "VOL_EXPANSION", "MEAN_REVERT_CHOP", "MACRO_EVENT_RISK"}


def test_cached_prefix_is_stable_and_long_enough():
    a, b = build_request(F), build_request(Features("ETH", "2026-12-29T00:00:00Z", *[None] * 8))
    assert a["system"] == b["system"] and a["output_config"] == b["output_config"]
    # The model caches from 512 tokens. A word is at least one token, so this is a safe lower bound.
    assert len(re.findall(r"\w+", a["system"][0]["text"])) > 512


def test_clean_answer():
    r = parse_response(reply({"regime": "QUIET_TREND", "confidence": 0.8, "rationale": "x"}))
    assert (r.regime, r.source, r.cache_read_tokens) == (Regime.QUIET_TREND, "model", 900)


@pytest.mark.parametrize("resp", [
    reply("", "refusal"), reply('{"regime": "QUIET', "max_tokens"), reply("{}", "schema_enforcement_failed"),
    reply("not json"), reply("[]"), reply({"regime": "BULL", "confidence": 0.9, "rationale": ""}),
    reply({"regime": "QUIET_TREND", "confidence": 1.7, "rationale": ""}),
    reply('{"regime": "QUIET_TREND", "confidence": NaN, "rationale": ""}'),
    reply({"regime": "QUIET_TREND", "confidence": 0.4, "rationale": ""})])
def test_anything_unclear_is_the_defensive_regime(resp):
    r = parse_response(resp)
    assert (r.regime, r.source, r.confidence) == (Regime.MACRO_EVENT_RISK, "fallback", 0.0)


@pytest.fixture
def stub():
    """The real SDK over a stub transport, so a wrong parameter name fails here. No network."""
    anthropic = pytest.importorskip("anthropic")
    import httpx2
    seen = []

    def make(status=200, text="", error=None):
        def handler(request):
            seen.append(json.loads(request.content))
            if error:
                raise error("stub", request=request)
            return httpx2.Response(status, json={
                "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-6",
                "stop_reason": "end_turn", "stop_sequence": None, "content": [{"type": "text", "text": text}],
                "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 5}})
        return anthropic.Anthropic(api_key="test", max_retries=0, http_client=anthropic.DefaultHttpxClient(
            transport=httpx2.MockTransport(handler)))
    return NS(make=make, seen=seen, anthropic=anthropic, timeout=httpx2.ReadTimeout)


def test_request_goes_through_the_sdk_unchanged(stub):
    r = classify(F, stub.make(text='{"regime":"MEAN_REVERT_CHOP","confidence":0.7,"rationale":"r"}'))
    assert (r.regime, r.source, r.cache_read_tokens) == (Regime.MEAN_REVERT_CHOP, "model", 5)
    assert stub.seen == [json.loads(json.dumps(build_request(F)))]


def test_api_trouble_falls_back_but_bad_credentials_raise(stub):
    for client in (stub.make(status=500), stub.make(status=429), stub.make(status=400), stub.make(error=stub.timeout)):
        assert classify(F, client).source == "fallback"
    with pytest.raises(stub.anthropic.AuthenticationError):
        classify(F, stub.make(status=401))


def test_nan_features_never_reach_the_model(stub):
    bad = Features("BTC", "t", math.nan, *[None] * 7)
    assert classify(bad, stub.make()).source == "fallback" and not stub.seen
