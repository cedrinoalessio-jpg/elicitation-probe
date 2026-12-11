from elicitation_probe.server import esempio_eco


def test_esempio_eco():
    assert esempio_eco("ciao") == "ciao"
