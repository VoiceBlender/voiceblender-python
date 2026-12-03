"""The generator refuses specs it cannot map faithfully instead of skipping.

Each case here used to be dropped silently: an event, a method or a field type
would vanish from the SDK with a clean generator run.
"""

from __future__ import annotations

import copy
import re
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import generate  # noqa: E402

import voiceblender  # noqa: E402

OPENAPI = ROOT.parent / "VoiceBlender" / "openapi.yaml"
ASYNCAPI = ROOT.parent / "VoiceBlender" / "asyncapi.yaml"
needs_spec = pytest.mark.skipif(not OPENAPI.exists(), reason="VoiceBlender spec not available")


def normalized(node: Any) -> Any:
    node = copy.deepcopy(node)
    generate._normalize_nullable(node)
    return node


@pytest.mark.parametrize(
    ("schema", "want"),
    [
        ({"type": "object", "nullable": True}, "Optional[dict[str, Any]]"),
        ({"type": ["object", "null"]}, "Optional[dict[str, Any]]"),
        ({"type": ["null", "integer"]}, "Optional[int]"),
        ({"type": ["null"]}, "None"),
        ({"anyOf": [{"$ref": "#/components/schemas/Foo"}, {"type": "null"}]}, "Optional[Foo]"),
        ({"oneOf": [{"type": "null"}, {"$ref": "#/components/schemas/Foo"}]}, "Optional[Foo]"),
        ({"anyOf": [{"type": "integer"}, {"type": "null"}]}, "Optional[int]"),
        ({"type": "string"}, "str"),
    ],
)
def test_nullable_forms(schema: dict[str, Any], want: str) -> None:
    assert generate.py_type(normalized(schema)) == want


def test_union_keeps_outer_description() -> None:
    s = normalized(
        {
            "description": "outer",
            "anyOf": [{"type": "integer", "description": "inner"}, {"type": "null"}],
        }
    )
    assert s["description"] == "outer"


def test_unsupported_union_is_reported() -> None:
    generate.UNSUPPORTED_SCHEMAS.clear()
    s = normalized(
        {"oneOf": [{"$ref": "#/components/schemas/A"}, {"$ref": "#/components/schemas/B"}]}
    )
    assert generate.py_type(s) == "Any"
    assert generate.UNSUPPORTED_SCHEMAS


_HOOK = {
    "post": {
        "requestBody": {
            "content": {"application/json": {"schema": {"type": "object", "properties": {}}}}
        }
    }
}


@pytest.mark.parametrize(
    ("spec", "err"),
    [
        ({}, "no webhooks"),
        ({"webhooks": {"a.b": _HOOK}, "x-webhooks": {"a.b": _HOOK}}, "both"),
    ],
)
def test_spec_webhooks_errors(spec: dict[str, Any], err: str) -> None:
    with pytest.raises(generate.GenerationError, match=err):
        generate.spec_webhooks(spec)


def test_spec_webhooks_reads_either_key() -> None:
    assert list(generate.spec_webhooks({"webhooks": {"a.b": _HOOK}})) == ["a.b"]
    assert list(generate.spec_webhooks({"x-webhooks": {"a.b": _HOOK}})) == ["a.b"]


@pytest.mark.parametrize("version", ["3.0.3", "3.1.0", "3.1.1"])
def test_check_version_accepts(version: str) -> None:
    generate.check_version("openapi", version, "3", ("0", "1"))


@pytest.mark.parametrize("version", ["3.2.0", "4.0.0", "2.0", None])
def test_check_version_rejects(version: str | None) -> None:
    with pytest.raises(generate.GenerationError, match="not supported"):
        generate.check_version("openapi", version, "3", ("0", "1"))


def _payload(schema: dict[str, Any]) -> dict[str, Any]:
    return {"post": {"requestBody": {"content": {"application/json": {"schema": schema}}}}}


def test_gen_events_types_nested_objects_and_follows_refs() -> None:
    webhooks = normalized(
        {
            "leg.disconnected": _payload(
                {
                    "allOf": [
                        {"$ref": "#/components/schemas/WebhookEvent"},
                        {
                            "type": "object",
                            "properties": {
                                "sip_call_id": {"type": "string"},
                                "quality": {
                                    "type": ["object", "null"],
                                    "properties": {
                                        "outbound": {
                                            "type": ["object", "null"],
                                            "properties": {"rtt_ms": {"type": "number"}},
                                        }
                                    },
                                },
                            },
                        },
                    ]
                }
            ),
            "room.created": _payload({"$ref": "#/components/schemas/RoomCreated"}),
        }
    )
    schemas = {
        "RoomCreated": {
            "allOf": [
                {"$ref": "#/components/schemas/WebhookEvent"},
                {"type": "object", "properties": {"room_id": {"type": "string"}}},
            ]
        }
    }
    src = generate.gen_events(webhooks, schemas)
    for want in (
        "class LegDisconnectedEventQualityOutbound(BaseModel):",
        "outbound: Optional[LegDisconnectedEventQualityOutbound] = None",
        "quality: Optional[LegDisconnectedEventQuality] = None",
        "sip_call_id: Optional[str] = None",
        "class RoomCreatedEvent(Event):",
        "room_id: Optional[str] = None",
        "'room.created': RoomCreatedEvent,",
    ):
        assert want in src, f"missing {want!r}"


@pytest.mark.parametrize(
    ("hook", "schemas"),
    [
        ({"get": {}}, {}),
        (
            {"post": {"requestBody": {"content": {"text/plain": {"schema": {"type": "string"}}}}}},
            {},
        ),
        (_payload({"$ref": "#/components/schemas/Nope"}), {}),
        (_payload({"type": "string"}), {}),
    ],
    ids=["no POST", "no JSON body", "undefined ref", "unknown shape"],
)
def test_gen_events_rejects_unreadable_payload(
    hook: dict[str, Any], schemas: dict[str, Any]
) -> None:
    with pytest.raises(generate.GenerationError, match="'a.b'"):
        generate.gen_events({"a.b": hook}, schemas)


@pytest.mark.parametrize(
    ("paths", "err"),
    [
        ({"/things": {"get": {"operationId": "listThings", "tags": ["Things"]}}}, "tag 'Things'"),
        ({"/things": {"get": {"operationId": "listThings"}}}, "no tags"),
        ({"/legs": {"get": {"tags": ["Legs"]}}}, "no operationId"),
        ({"/legs": {"head": {"operationId": "headLegs", "tags": ["Legs"]}}}, "HEAD"),
        (
            {
                "/legs": {
                    "post": {
                        "operationId": "makeLeg",
                        "tags": ["Legs"],
                        "requestBody": {
                            "content": {"application/json": {"schema": {"type": "object"}}}
                        },
                    }
                }
            },
            "request body",
        ),
        (
            {
                "/legs": {
                    "get": {
                        "operationId": "legCount",
                        "tags": ["Legs"],
                        "responses": {
                            "200": {"content": {"application/json": {"schema": {"type": "object"}}}}
                        },
                    }
                }
            },
            "200 response",
        ),
    ],
    ids=[
        "unrouted tag",
        "untagged",
        "no operationId",
        "unmodelled method",
        "inline request",
        "inline response",
    ],
)
def test_extract_operations_strict(paths: dict[str, Any], err: str) -> None:
    with pytest.raises(generate.GenerationError, match=re.escape(err)):
        generate.extract_operations(paths)


def test_extract_operations_skips_ignored_tag() -> None:
    paths = {"/metrics": {"get": {"operationId": "scrapeMetrics", "tags": ["Observability"]}}}
    assert generate.extract_operations(paths) == []


def test_every_method_module_is_imported_and_relaxed_for_mypy() -> None:
    """Each TAG_FILE module must be imported by __init__ (or its methods never bind)
    and listed in pyproject's mypy override (or `make generate` fails typecheck)."""
    modules = {"voiceblender." + Path(f).stem for f in generate.TAG_FILE.values()}
    missing = {m for m in modules if m not in sys.modules}
    assert not missing, f"not imported by voiceblender/__init__.py: {sorted(missing)}"

    tomllib = pytest.importorskip("tomllib" if sys.version_info >= (3, 11) else "tomli")
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    relaxed: set[str] = set()
    for override in pyproject["tool"]["mypy"]["overrides"]:
        relaxed.update(override.get("module", []))
    assert modules <= relaxed, f"missing from [[tool.mypy.overrides]]: {sorted(modules - relaxed)}"
    assert voiceblender.Client.start_drain


@needs_spec
def test_generate_against_voiceblender_spec(tmp_path: Path) -> None:
    generate.generate(OPENAPI, ASYNCAPI, tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == generate.generated_files()
    events = (tmp_path / "_events.py").read_text(encoding="utf-8")
    spec = generate.load_yaml(OPENAPI)
    for name in generate.spec_webhooks(spec):
        assert f"class {generate._event_class_name(name)}(Event):" in events, name


@needs_spec
@pytest.mark.parametrize(
    ("old", "new", "err"),
    [
        (
            "operationId: deleteLeg\n",
            "operationId: hangupLeg\n",
            "METHOD_NAME_OVERRIDES['deleteLeg']",
        ),
        ("\nwebhooks:\n", "\nx-events:\n", "no webhooks"),
        ("openapi: 3.1.0", "openapi: 3.2.0", "not supported"),
    ],
    ids=["renamed operationId", "webhooks section renamed", "unsupported version"],
)
def test_generate_fails_on_spec_drift(tmp_path: Path, old: str, new: str, err: str) -> None:
    src = OPENAPI.read_text(encoding="utf-8")
    assert old in src, "mutation does not apply; update the test for the current spec"
    spec = tmp_path / "openapi.yaml"
    spec.write_text(src.replace(old, new, 1), encoding="utf-8")
    out = tmp_path / "out"
    with pytest.raises(generate.GenerationError, match=re.escape(err)):
        generate.generate(spec, ASYNCAPI, out)
    assert not out.exists() or not any(out.iterdir()), "generate wrote files despite failing"


def test_parse_event_new_fields() -> None:
    ev = voiceblender.parse_event(
        {
            "type": "leg.disconnected",
            "timestamp": "2026-12-03T12:00:00Z",
            "leg_id": "l1",
            "sip_call_id": "l1",
            "cdr": {"reason": "remote_bye", "duration_total": 3, "duration_answered": 2},
            "quality": {
                "mos_score": 4.2,
                "rtp_packets_received": 10,
                "rtp_packets_lost": 0,
                "rtp_jitter_ms": 1,
                "outbound": {
                    "rtp_packets_sent": 9,
                    "rtp_packets_lost": 1,
                    "rtp_jitter_ms": 2,
                    "rtt_ms": 40,
                },
            },
        }
    )
    assert ev.sip_call_id == "l1"  # type: ignore[attr-defined]
    assert ev.quality.outbound.rtt_ms == 40  # type: ignore[attr-defined]

    ev = voiceblender.parse_event(
        {
            "type": "instance.status_changed",
            "timestamp": "2026-12-03T12:00:00Z",
            "from": "ready",
            "to": "draining",
        }
    )
    assert type(ev).__name__ == "InstanceStatusChangedEvent"
