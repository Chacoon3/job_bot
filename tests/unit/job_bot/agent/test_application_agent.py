from job_bot.agent import application_agent
from job_bot.agent.application_agent import (
    ApplicationReadyAnswer,
    _application_ready_cache_key,
)
from job_bot.data.schemas import FormField, PageInspection
from job_bot.utils.redis_cache import RedisCache


class FakeModel:
    def __init__(self, name: str = "test-model") -> None:
        self._identifying_params = {"model_name": name}
        self.calls = 0

    def with_structured_output(self, _schema):
        return self

    def invoke(self, _messages):
        self.calls += 1
        return ApplicationReadyAnswer(status="ready")


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    def get(self, key: str):
        return self.values.get(key)

    def set(self, key: str, value: bytes, **_kwargs) -> None:
        self.values[key] = value


def _inspection(accessible_name: str = "First name") -> PageInspection:
    return PageInspection(
        url="https://example.com/apply",
        form_fields=[FormField(tag="input", accessible_name=accessible_name)],
    )


def _key(
    *,
    model: FakeModel | None = None,
    inspection: PageInspection | None = None,
) -> str:
    return _application_ready_cache_key(
        application_agent.agent_check_application_ready,
        (model or FakeModel(), inspection or _inspection()),
        {},
    )


def test_application_ready_cache_key_is_stable_for_equivalent_inputs() -> None:
    model = FakeModel()
    inspection = _inspection()
    positional = _application_ready_cache_key(
        application_agent.agent_check_application_ready,
        (model, inspection),
        {},
    )
    keyword = _application_ready_cache_key(
        application_agent.agent_check_application_ready,
        (),
        {"model": model, "inspection": inspection},
    )

    assert _key() == _key()
    assert positional == keyword


def test_application_ready_cache_key_changes_with_semantic_inputs() -> None:
    baseline = _key()

    assert _key(model=FakeModel("other-model")) != baseline
    assert _key(inspection=_inspection("Email")) != baseline
    assert (
        _key(inspection=_inspection().model_copy(update={"url": "https://example.com/other"}))
        != baseline
    )


def test_application_ready_cache_key_changes_with_inspection_schema(monkeypatch) -> None:
    baseline = _key()
    original = application_agent.model_schema_key

    monkeypatch.setattr(
        application_agent,
        "model_schema_key",
        lambda model: f"changed:{original(model)}" if model is PageInspection else original(model),
    )

    assert _key() != baseline


def test_application_ready_result_is_reused_from_cache() -> None:
    model = FakeModel()
    uncached = application_agent.agent_check_application_ready.__wrapped__
    cached = RedisCache(client=FakeRedis()).cached(
        uncached,
        key_builder=_application_ready_cache_key,
    )
    inspection = _inspection()

    first = cached(model, inspection)
    second = cached(model, inspection)

    assert first == ApplicationReadyAnswer(status="ready")
    assert second == first
    assert model.calls == 1
