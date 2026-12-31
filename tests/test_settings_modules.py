# SPDX-License-Identifier: Apache-2.0
"""计划只接收通过 mei 校验且装配时未改变的描述。"""

import json
from types import SimpleNamespace

import pytest
from mei.settings_modules import FILE, HOST, settings_modules

from ghrah_toolchain.errors import BuildError
from ghrah_toolchain.runtime_plan import _observer_plan


def test_module_changed_after_validation(tmp_path):
    selected, definitions, deliveries = {}, {}, {}
    for key in (HOST, "clock-panel"):
        assets = tmp_path / key
        assets.mkdir()
        (assets / "ui.js").write_text("export default {}")
        deliveries[key] = (tmp_path, {"artifacts": {"web": {"format": "web-assets", "path": key}}})
        selected[key] = {
            "feature": "web",
            "assets": {"component": key, "artifact": "web"},
            "target": "observer",
            "register_binding": "register",
        }
        feature = {"node": key, "module": "ui.js"}
        definitions[key] = {"id": key, "observer": {"web": feature}}
    definitions[HOST]["observer"]["web"].update(slots=["module-1"], routes={"module-catalog": {}})
    selected["clock-panel"]["placement"] = {"parent": HOST, "slot": "auto"}
    data = dict(
        contract="ghrah.settings.module",
        version=1,
        id="connections",
        node="clock-panel",
        module="ui.js",
        title="时钟",
        description="本机时间",
        group="time",
        order=1,
        keywords=[],
    )
    path = tmp_path / "clock-panel" / FILE
    path.write_text(json.dumps(data))
    graph = SimpleNamespace(
        data={"integrations": {"observer": selected}},
        definitions=definitions,
        deliveries=deliveries,
        settings_catalog=settings_modules(selected, definitions, deliveries),
    )
    plan = _observer_plan(graph, tmp_path)
    assert plan["clock-panel"]["placement"] == {"parent": HOST, "slot": "module-1"}
    path.write_text(json.dumps(data | {"title": "已更换"}))
    with pytest.raises(BuildError, match="发生变化"):
        _observer_plan(graph, tmp_path)
