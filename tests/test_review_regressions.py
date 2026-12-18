# Copyright (c) TrackMe Limited, 2024-2026
#
# Focused regression tests for the SDK migration contracts called out in the
# upstream review: legacy action names, serialized result types, ingest cap
# fairness across overlapping polls, and literal SPL tenant matching.

import json

import pytest
from soar_sdk.exceptions import ActionFailure, AssetMisconfiguration
from soar_sdk.params import MAX_COUNT_VALUE, OnPollParams

from src.app import (
    AddExclusionPeriodParams,
    AiJobStatusOutput,
    Asset,
    GetAckStatusOutput,
    GetAssociationsInformationOutput,
    GetOutliersModelsOutput,
    ManageEntitiesParams,
    _build_lag_policy_request,
    _ingest_type_budgets,
    _tenant_clause,
    _validated_tenants,
    app,
    component_manage_entity,
    on_poll,
)
from src.trackme_rest_client import trackme_splunk_search


# Names and identifiers shipped in the 2.0.0 manifest for the 16 retained
# actions. phantom.act() dispatches on the name; the identifier is the function.
LEGACY_ACTIONS = {
    "ack_get": "get ack status",
    "ack_manage": "manage ack",
    "maintenance_status": "check maintenance status",
    "maintenance_enable": "enable maintenance mode",
    "maintenance_disable": "disable maintenance mode",
    "tenants_ops_status": "get tenants status",
    "remote_accounts_check_connectivity": "check connectivity",
    "ml_outliers_train_models": "request outlier models",
    "ml_outliers_run_monitor": "run outliers monitor",
    "ml_outliers_reset_models": "reset outliers models",
    "ml_outliers_get_models": "get outliers models",
    "ml_outliers_add_period_exclusion": "add exclusion period",
    "component_get_entity": "get entity data",
    "component_manage_entity": "manage entities",
    "logical_group_get_group_for_entity": "get associations information",
    "logical_group_manage": "manage logical groups",
}

REMOVED_LEGACY_ACTION = "smart_status"

OUTLIER_DATAPATHS = [
    "min_value_for_lowerbound_breached",
    "min_value_for_upperbound_breached",
    "ml_model_filename",
    "ml_model_filesize",
    "ml_model_gen_search",
    "ml_model_lookup_owner",
    "ml_model_lookup_share",
    "ml_model_render_search",
    "ml_model_summary_search",
    "rules_access_search",
    "time_factor",
]


def _asset(**overrides) -> Asset:
    values = {
        "splunk_url": "https://splunk.example:8089",
        "splunk_token": "token",
        "ingest_event_type": "both",
        "ingest_lookback": "-30m",
        "ingest_max_events": 1000,
    }
    values.update(overrides)
    asset = Asset(**values)
    asset._ingest_state = {}
    return asset


def _scheduled_params() -> OnPollParams:
    return OnPollParams(
        start_time=1_700_000_000_000,
        end_time=1_700_003_600_000,
        container_count=MAX_COUNT_VALUE,
    )


def _notable(event_id: str = "n1") -> dict:
    return {
        "_raw": json.dumps(
            {
                "event_id": event_id,
                "tenant_id": "acme",
                "object": "feed-a",
                "state": "red",
                "priority": "high",
                "status_message": "lag breached",
                "drilldown_url": "https://splunk.example/notable",
                "cmdb": {"owner": "ops", "tier": 1},
            }
        )
    }


def _stateful(event_id: str = "s1") -> dict:
    return {
        "_raw": json.dumps(
            {
                "event_id": event_id,
                "tenant_id": "acme",
                "object": "host-a",
                "object_state": "orange",
                "alert_status": "open",
                "status_message": "stateful open",
            }
        )
    }


def test_legacy_action_names_and_identifiers():
    actions = app.actions_manager.get_actions()
    for identifier, name in LEGACY_ACTIONS.items():
        action = actions[identifier]
        assert action.meta.identifier == identifier
        assert action.meta.action == name
    assert REMOVED_LEGACY_ACTION not in actions
    assert actions["test_connectivity"].meta.action == "test connectivity"


def test_declared_scalars_serialize_as_strings_and_lists_stay_lists():
    ack = GetAckStatusOutput(
        ack_is_enabled=0, ack_state="inactive", ack_expiration=1712917577.0
    )
    dumped = ack.model_dump()
    assert dumped["ack_is_enabled"] == "0"
    assert dumped["ack_expiration"] == "1712917577.0"
    assert dumped["ack_state"] == "inactive"

    groups = GetAssociationsInformationOutput(
        object_group_name="grp-linux",
        object_group_members=["ent-a", {"name": "ent-b"}],
    )
    dumped_groups = groups.model_dump()
    assert dumped_groups["object_group_members"] == ["ent-a", '{"name": "ent-b"}']
    assert isinstance(dumped_groups["object_group_members"], list)

    status = AiJobStatusOutput(
        status="complete", error=None, result={"summary": "ok", "n": 1}
    )
    assert json.loads(status.model_dump()["result"]) == {"summary": "ok", "n": 1}


def test_restored_output_datapaths_are_in_the_schema():
    outlier_paths = [
        spec["data_path"] for spec in GetOutliersModelsOutput._to_json_schema()
    ]
    for field in OUTLIER_DATAPATHS:
        assert any(path.endswith(f".{field}") for path in outlier_paths)

    association_paths = [
        spec["data_path"] for spec in GetAssociationsInformationOutput._to_json_schema()
    ]
    assert any(path.endswith(".object_group_members.*") for path in association_paths)

    status_paths = [spec["data_path"] for spec in AiJobStatusOutput._to_json_schema()]
    assert any(path.endswith(".result") for path in status_paths)


def test_add_exclusion_period_accepts_numeric_epochs():
    params = AddExclusionPeriodParams.model_validate(
        {
            "tenant_id": "acme",
            "component": "dsm",
            "object": "feed-a",
            "model_id": "model-1",
            "earliest": 1712917577,
            "latest": 1712917577.0,
        }
    )
    assert params.earliest == "1712917577"
    assert params.latest == "1712917577"

    relative = AddExclusionPeriodParams.model_validate(
        {
            "tenant_id": "acme",
            "component": "dsm",
            "object": "feed-a",
            "model_id": "model-1",
            "earliest": "-2d",
            "latest": "-1d",
        }
    )
    assert relative.earliest == "-2d"
    assert relative.latest == "-1d"


def test_lag_policy_builder_and_manage_entities_wiring(monkeypatch):
    body = {"tenant_id": "acme", "object_list": "feed-a"}
    endpoint = _build_lag_policy_request(
        body,
        "dsm",
        "update_lag_policy",
        {"allow_adaptive_delay": "true", "data_max_delay_allowed": 7200},
    )
    assert endpoint == "/services/trackme/v2/splk_dsm/write/ds_update_lag_policy"
    assert body["allow_adaptive_delay"] == "true"
    assert body["data_max_delay_allowed"] == 7200

    with pytest.raises(ActionFailure, match="integer"):
        _build_lag_policy_request(
            {"tenant_id": "acme"},
            "dhm",
            "update_lag_policy",
            {"data_max_lag_allowed": "900"},
        )

    captured = {}

    def fake_call(asset, endpoint, method="get", params=None, data=None):
        captured["endpoint"] = endpoint
        captured["data"] = json.loads(data)
        return {"updated": 1}

    monkeypatch.setattr("src.app.trackme_rest_call", fake_call)

    class _Soar:
        def set_summary(self, summary):
            self.summary = summary

    params = ManageEntitiesParams(
        tenant_id="acme",
        component="dhm",
        filter_object="host-a",
        action="update_lag_policy",
        extra_attributes=json.dumps({"future_tolerance": 900}),
    )
    component_manage_entity.__wrapped__(params, _Soar(), _asset())
    assert (
        captured["endpoint"]
        == "/services/trackme/v2/splk_dhm/write/dh_update_lag_policy"
    )
    assert captured["data"]["future_tolerance"] == 900
    assert captured["data"]["object_list"] == "host-a"


def test_tenant_identifiers_are_matched_literally():
    assert _tenant_clause(_validated_tenants("acme")) == ' tenant_id="acme"'
    assert _tenant_clause(_validated_tenants("acme, beta")) == (
        ' (tenant_id="acme" OR tenant_id="beta")'
    )
    with pytest.raises(AssetMisconfiguration, match="literal TrackMe"):
        _validated_tenants('acme" OR tenant_id="*"')
    with pytest.raises(AssetMisconfiguration, match="literal TrackMe"):
        _validated_tenants("acme, bad tenant")


def test_splunk_search_surfaces_malformed_results(monkeypatch):
    def fake_call(asset, endpoint, method="get", params=None, data=None):
        return fake_call.payload

    monkeypatch.setattr("src.trackme_rest_client.trackme_rest_call", fake_call)
    asset = _asset()

    fake_call.payload = {"results": []}
    assert trackme_splunk_search(asset, "search index=main") == []

    fake_call.payload = {"messages": [{"type": "INFO", "text": "note"}]}
    with pytest.raises(ActionFailure, match="results field"):
        trackme_splunk_search(asset, "search index=main")

    fake_call.payload = {
        "results": "nope",
        "messages": [{"type": "WARN", "text": "partial"}],
    }
    with pytest.raises(ActionFailure, match="not a list"):
        trackme_splunk_search(asset, "search index=main")

    fake_call.payload = {
        "results": [],
        "messages": [{"type": "FATAL", "text": "unknown index"}],
    }
    with pytest.raises(ActionFailure, match="unknown index"):
        trackme_splunk_search(asset, "search index=main")

    fake_call.payload = ["not-an-object"]
    with pytest.raises(ActionFailure, match="unexpected payload"):
        trackme_splunk_search(asset, "search index=main")


def _install_search(monkeypatch, rows_for):
    calls = []

    def fake_search(asset, spl, earliest, latest, max_count):
        calls.append(
            {"spl": spl, "earliest": earliest, "latest": latest, "max_count": max_count}
        )
        return rows_for(spl)

    monkeypatch.setattr("src.app.trackme_splunk_search", fake_search)
    return calls


def test_overlapping_polls_share_a_cap_of_one(monkeypatch):
    calls = _install_search(
        monkeypatch,
        lambda spl: [_notable()] if "trackme:notable" in spl else [_stateful()],
    )
    asset = _asset(ingest_max_events=1)
    first = list(on_poll.__wrapped__(_scheduled_params(), None, asset))
    second = list(on_poll.__wrapped__(_scheduled_params(), None, asset))

    assert [container.source_data_identifier for container in first] == ["n1"]
    assert [container.source_data_identifier for container in second] == ["s1"]
    assert [call["max_count"] for call in calls] == [1, 1]
    assert "trackme:notable" in calls[0]["spl"]
    assert "trackme:stateful_alerts" in calls[1]["spl"]
    # The duplicate notable is still in the lookback, but this poll spent its
    # only slot on the stateful search.
    assert all("trackme:notable" not in call["spl"] for call in calls[1:])


def test_omitted_cap_defaults_to_1000_and_poll_now_uses_bounds(monkeypatch):
    calls = _install_search(monkeypatch, lambda spl: [])
    asset = _asset(ingest_max_events=None, ingest_event_type="notable")
    # 1 Jan 2000 00:00 UTC and one hour later. These millisecond values are
    # below 1e12, so a magnitude heuristic would leave them as seconds.
    params = OnPollParams(
        start_time=946_684_800_000,
        end_time=946_688_400_000,
        container_count=25,
    )
    list(on_poll.__wrapped__(params, None, asset))
    assert calls[0]["max_count"] == 25
    assert calls[0]["earliest"] == "946684800"
    assert calls[0]["latest"] == "946688400"

    calls.clear()
    scheduled = list(on_poll.__wrapped__(_scheduled_params(), None, asset))
    assert scheduled == []
    assert calls[0]["earliest"] == "-30m"
    assert calls[0]["latest"] == "now"
    assert calls[0]["max_count"] == 1000


def test_explicit_zero_cap_is_unlimited_and_custom_index_is_searched(monkeypatch):
    calls = _install_search(monkeypatch, lambda spl: [])
    asset = _asset(
        ingest_max_events=0,
        ingest_event_type="notable",
        ingest_notable_index="custom_notable",
        ingest_tenant="acme",
    )
    list(on_poll.__wrapped__(_scheduled_params(), None, asset))
    assert calls[0]["max_count"] == 0
    assert "index=custom_notable" in calls[0]["spl"]
    assert 'tenant_id="acme"' in calls[0]["spl"]
    assert 'sourcetype="trackme:notable"' in calls[0]["spl"]


def test_bad_index_and_cef_mapping(monkeypatch):
    calls = _install_search(monkeypatch, lambda spl: [_notable()])
    asset = _asset(
        ingest_event_type="notable",
        ingest_max_events=10,
        ingest_notable_index='trackme_notable OR index="*"',
    )
    with pytest.raises(AssetMisconfiguration, match="literal Splunk index"):
        list(on_poll.__wrapped__(_scheduled_params(), None, asset))
    assert calls == []

    asset = _asset(ingest_event_type="notable", ingest_max_events=10)
    containers = list(on_poll.__wrapped__(_scheduled_params(), None, asset))
    artifact = containers[0].artifacts[0]
    assert artifact["cef"]["drilldown_url"] == "https://splunk.example/notable"
    assert artifact["cef_types"]["drilldown_url"] == ["url"]
    assert "cmdb" not in artifact["cef"]
    assert artifact["data"]["cmdb"] == {"owner": "ops", "tier": 1}
    assert containers[0].data["cmdb"]["owner"] == "ops"


def test_unused_budget_is_reallocated_and_cap_one_still_alternates(monkeypatch):
    notables = [_notable(f"n{index}") for index in range(8)]

    def rows_for(spl):
        if "trackme:notable" in spl:
            return notables
        return []

    calls = _install_search(monkeypatch, rows_for)
    asset = _asset(ingest_max_events=10)
    containers = list(on_poll.__wrapped__(_scheduled_params(), None, asset))
    assert [container.source_data_identifier for container in containers] == [
        f"n{index}" for index in range(8)
    ]
    notable_calls = [call for call in calls if "trackme:notable" in call["spl"]]
    assert [call["max_count"] for call in notable_calls] == [5, 10]
    assert sum("trackme:stateful_alerts" in call["spl"] for call in calls) == 1

    # The same asset's next polls still alternate a cap of 1. A notable that
    # fills the only slot does not get the stateful share in that poll.
    asset = _asset(ingest_max_events=1)
    calls.clear()

    def both(spl):
        return [_notable()] if "trackme:notable" in spl else [_stateful()]

    def fake_search(asset, spl, earliest, latest, max_count):
        calls.append({"spl": spl, "max_count": max_count})
        return both(spl)

    monkeypatch.setattr("src.app.trackme_splunk_search", fake_search)
    first = list(on_poll.__wrapped__(_scheduled_params(), None, asset))
    second = list(on_poll.__wrapped__(_scheduled_params(), None, asset))
    assert [container.source_data_identifier for container in first] == ["n1"]
    assert [container.source_data_identifier for container in second] == ["s1"]
    assert [call["max_count"] for call in calls] == [1, 1]
    assert "trackme:notable" in calls[0]["spl"]
    assert "trackme:stateful_alerts" in calls[1]["spl"]
    assert all("trackme:notable" not in call["spl"] for call in calls[1:])


def test_search_failure_still_ingests_the_healthy_source(monkeypatch):
    calls = []

    def fake_search(asset, spl, earliest, latest, max_count):
        calls.append(spl)
        if "trackme:notable" in spl:
            raise ActionFailure("notable search failed: unexpected payload")
        return [_stateful()]

    monkeypatch.setattr("src.app.trackme_splunk_search", fake_search)
    asset = _asset(ingest_max_events=10)
    produced = []

    def _ingest():
        for container in on_poll.__wrapped__(_scheduled_params(), None, asset):
            produced.append(container)

    with pytest.raises(ActionFailure, match="notable search failed"):
        _ingest()

    assert [container.source_data_identifier for container in produced] == ["s1"]
    assert any("trackme:notable" in spl for spl in calls)
    assert any("trackme:stateful_alerts" in spl for spl in calls)


def test_cap_budgets_cover_both_types_when_the_cap_allows_it():
    budgets = _ingest_type_budgets(["notable", "stateful"], 5)
    assert budgets == {"notable": 3, "stateful": 2}
    assert _ingest_type_budgets(["notable", "stateful"], 0) == {
        "notable": None,
        "stateful": None,
    }
