import pytest
import desktop.settingsapply as mod

CASES = [
    ("sha_broadcast", (1,)),
    ("sha_cache_invalidate", (1,)),
    ("sha_restart_hint", (1,)),
    ("sha_version_merge", (1,)),
    ("sha_rollback", (1,)),
    ("sha_retryable", (1,)),
    ("load_settingsapply", (1,)),
    ("build_settingsapply", (1,)),
    ("render_settingsapply", (1,)),
    ("validate_settingsapply", (1,)),
    ("metrics_settingsapply", (1,)),
    ("audit_settingsapply", (1,)),
    ("fallback_settingsapply", (1,)),
    ("determinism_settingsapply", (1,)),
    ("replay_settingsapply", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
