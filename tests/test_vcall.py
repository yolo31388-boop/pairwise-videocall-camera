import pytest
import mobile.vcall as mod

CASES = [
    ("vcl_preopen_lens", (1,)),
    ("vcl_pip_render", (1,)),
    ("vcl_bitrate_recover", (1,)),
    ("vcl_audio_route", (1,)),
    ("vcl_aspect_fit", (1,)),
    ("vcl_device_callback", (1,)),
    ("load_vcall", (1,)),
    ("build_vcall", (1,)),
    ("render_vcall", (1,)),
    ("validate_vcall", (1,)),
    ("metrics_vcall", (1,)),
    ("audit_vcall", (1,)),
    ("fallback_vcall", (1,)),
    ("determinism_vcall", (1,)),
    ("replay_vcall", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
