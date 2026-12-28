"""The app opens without errors and with the main model of the analysis plan selected."""

import pytest
from streamlit.testing.v1 import AppTest

from greyzone_rf.config import ConfigError, load_config, validate_config


@pytest.mark.parametrize("lang", ["en", "pt"])
def test_app_opens_with_the_main_model(monkeypatch, lang):
    monkeypatch.setenv("GREYZONE_LANG", lang)
    app = AppTest.from_file("../app.py", default_timeout=90).run()
    assert not app.exception
    assert app.selectbox(key="model_type").value == "logistic_regression"
    app.selectbox(key="model_type").set_value("random_forest").run()          # the switch still works
    assert not app.exception and app.selectbox(key="model_type").value == "random_forest"


def test_unknown_preselected_model_is_refused():
    cfg = load_config()
    cfg["preselected_model"] = "neural_net"
    with pytest.raises(ConfigError, match="neural_net"):
        validate_config(cfg)
