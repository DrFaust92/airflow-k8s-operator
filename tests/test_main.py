import inspect

import kopf

import main


def test_kubernetes_retries_outlast_a_control_plane_upgrade():
    settings = kopf.OperatorSettings()
    main.configure(settings=settings)
    assert sum(settings.networking.error_backoffs) >= 600


def test_liveness_probe_does_not_use_the_handler_threads():
    assert inspect.iscoroutinefunction(main.get_current_timestamp)
