import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GATEWAY_OPS_WORKFLOW = REPO_ROOT / ".github/workflows/ib-gateway-ops.yml"
GATEWAY_OPS_RUNNER = REPO_ROOT / "ops/scripts/run_gateway_ops_workflow.py"
DIAG_HELPER = REPO_ROOT / "ops/scripts/diagnose_ib_gateway_runtime.py"
ENSURE_HELPER = REPO_ROOT / "ops/scripts/ensure_ibgateway_service.sh"
WAIT_HELPER = REPO_ROOT / "ops/scripts/wait_ib_gateway_2fa.py"


def _workflow() -> str:
    return GATEWAY_OPS_WORKFLOW.read_text(encoding="utf-8")


def _runner() -> str:
    return GATEWAY_OPS_RUNNER.read_text(encoding="utf-8")


def _load_gateway_runner():
    spec = importlib.util.spec_from_file_location("run_gateway_ops_workflow", GATEWAY_OPS_RUNNER)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_gateway_ops_workflow_delegates_to_python_runner() -> None:
    workflow = _workflow()

    assert "python3 ops/scripts/run_gateway_ops_workflow.py" in workflow
    assert "IB_GATEWAY_2FA_APPROVAL_TIMEOUT_SECONDS: 300" in workflow
    assert "IB_GATEWAY_SOCKET_POLL_SECONDS: 5" in workflow
    assert "IB_GATEWAY_LOGIN_PROGRESS_GRACE_SECONDS: 180" in workflow
    assert "IB_GATEWAY_MAX_TRADING_LOGIN_RESTARTS: 1" in workflow
    assert "IB_GATEWAY_IBKR_CHECK_TIMEOUT_SECONDS: 600" in workflow
    assert "IB_GATEWAY_RUNTIME_REPAIR_TIMEOUT_SECONDS: 1500" in workflow
    assert "Resolve broker login secrets" in workflow


def test_gateway_runner_checks_trading_readiness_and_startup_progress() -> None:
    runner = _runner()

    for snippet in (
        "Paper Gateway configure will verify API and trading readiness directly.",
        "VM-local socket/service wait attempt",
        "Running VM-local Gateway startup progress check",
        "Gateway startup stalled before opening the API socket; collecting diagnostics.",
        "poma-diagnose-ibgateway startup-check",
        "poma ibkr-check",
        "readiness timed out before the API",
        "TRADING_MODE=",
        "DATA_PROVIDER=fixture",
    ):
        assert snippet in runner


def test_gateway_readiness_uses_pulled_vm_image_and_bounded_restarts() -> None:
    runner = _runner()

    # Readiness what-if must reuse the deployed VM image (host-networked, pulled) instead of
    # rebuilding from source on the e2-micro or racing container-namespaced 127.0.0.1.
    assert "-f docker-compose.vm.yml" in runner
    assert "--env-file .compose.env" in runner
    assert "docker compose run --rm" not in runner
    # A forced trading-login restart must reset the per-login budget and be bounded, then fail fast
    # with an actionable read-only/permissions message instead of silently timing out.
    assert 'max_trading_login_restarts = int(env("IB_GATEWAY_MAX_TRADING_LOGIN_RESTARTS", "1"))' in runner
    assert "hard_deadline = started + (max_trading_login_restarts + 1) * timeout_seconds" in runner
    assert "'Read-Only API' disabled" in runner
    assert "classify_non_retriable_ibkr_check(check_output)" in runner


def test_gateway_readiness_retries_progressing_login_until_hard_deadline() -> None:
    runner = _runner()

    # A per-attempt socket-wait timeout (exit 1) with a progressing login must retry until the
    # overall hard deadline instead of failing immediately: a cold Gateway start on the
    # CPU-constrained free-tier VM can take longer than one per-attempt budget. Stalls are a
    # different exit code (2) and still fail fast.
    assert "if socket_status == 1:" in runner
    assert "expired while Gateway startup " in runner
    assert "was still progressing; retrying the socket wait" in runner


def test_gateway_market_data_entitlement_failures_skip_fresh_login_restart() -> None:
    module = _load_gateway_runner()

    for output in (
        "Error 10089: Requested market data requires additional subscription for API.",
        "Error 354: Requested market data is not subscribed.",
        "Error 10197: No market data during competing live session",
    ):
        classification = module.classify_non_retriable_ibkr_check(output)

        assert classification is not None
        reason, next_action = classification
        assert "market-data" in reason
        assert "rerun Gateway configure" in next_action

    assert module.classify_non_retriable_ibkr_check("TimeoutError connecting to IBKR API") is None


def test_gateway_passing_ibkr_check_output_is_never_classified_non_retriable() -> None:
    """A wrapper failure around a passing check must stay retriable.

    A delayed-only paper session always logs error 10089 while the market-data probe walks the
    ladder before soft-passing on delayed data, and the ssh/docker wrapper can still exit
    non-zero around a passing check (e.g. timed out pulling the freshly deployed image). That
    combination must not be misreported as a non-retriable IBKR entitlement problem.
    """
    module = _load_gateway_runner()

    output = (
        "command timed out after 300s: gcloud compute ssh poma-dev-free-tier\n"
        "ibkr ok: connected to 127.0.0.1:7497, accounts=['DU8047849'], stock_positions=33, "
        "market_data=received delayed tick for AAPL on IEX but real-time entitlement MISSING "
        "(best available: delayed); ibkr said: 10089: Requested market data requires additional "
        "subscription for API., market_data_type=delayed, realtime_entitlement=no"
    )

    assert module.classify_non_retriable_ibkr_check(output) is None


def test_gateway_ops_logs_stay_concise_and_error_specific() -> None:
    runner = _runner()

    # gcloud's per-invocation chatter (ssh metadata updates, key propagation waits, IAP NumPy
    # warnings) repeats on every poll attempt and buries the actionable failure lines.
    assert "--verbosity=error" in runner
    assert "--no-user-output-enabled" in runner
    # The fixed gcloud ssh boilerplate is echoed compactly; only the remote command varies.
    assert "_echo_command" in runner
    assert '"+ " + " ".join(command)' in runner


def test_gateway_ops_supports_read_only_market_data_verification() -> None:
    workflow = _workflow()
    runner = _runner()

    assert "verify-market-data" in workflow
    verify_block = runner.split('if action == "verify-market-data":', 1)[1].split("if action not in", 1)[0]
    # The entitlement check must observe the running Gateway session as-is: a restart or
    # repair would force a fresh login and hide what the deployed session actually serves.
    assert "ibkr_check_command" in verify_block
    assert "systemctl restart" not in verify_block
    assert "repair_runtime()" not in verify_block


def test_gateway_runtime_repair_installs_helpers_idempotently() -> None:
    runner = _runner()

    for snippet in (
        "revision = helper_revision()",
        "HELPER_ARCHIVE_NAME = \"poma-gateway-helpers.tar.gz\"",
        "def build_helper_archive()",
        "tarfile.open",
        "Upload gateway helper bundle",
        "timeout=240",
        "Gateway runtime preflight",
        "sudo tar -xzf /tmp/{HELPER_ARCHIVE_NAME} -C /tmp",
        "sudo install -m 755 /tmp/diagnose_ib_gateway_runtime.py",
        "/var/lib/poma/ib-gateway-runtime-revision",
        "poma-diagnose-ibgateway",
        "poma-wait-ibgateway-2fa",
        "Gateway runtime helpers already current",
        "Gateway runtime sentinel missing or stale; fail-open",
        "systemctl cat ibgateway",
        "runtime_repair_timeout_seconds",
        "runtime-repair",
        "Collect runtime repair diagnostics",
    ):
        assert snippet in runner


def test_gateway_socket_poll_combines_socket_and_service_checks() -> None:
    runner = _runner()

    assert "nc -z 127.0.0.1 7497" in runner
    assert "systemctl is-active --quiet ibgateway" in runner
    assert 'if [ \\"${stable}\\" -ge 2 ]; then exit 0; fi' in runner
    assert "Waiting on VM for two stable Gateway API socket polls." in runner


def test_gateway_wait_helper_runs_locally_on_vm_and_prints_progress() -> None:
    helper = WAIT_HELPER.read_text(encoding="utf-8")

    for snippet in (
        "configure_requires_authenticated_api=true",
        "Fresh 2FA startup classification",
        "Fresh IBKR mobile 2FA/login-auth evidence detected",
        "Gateway API socket opened before fresh IBKR mobile 2FA evidence",
        "No fresh IBKR mobile 2FA evidence appeared after configure",
        "--truncate-logs-only",
        "TWO_FA_HINTS",
    ):
        assert snippet in helper


def test_gateway_startup_check_prints_visible_failure_before_returning_status_2() -> None:
    helper = DIAG_HELPER.read_text(encoding="utf-8")

    assert "print_visible_startup_failure" in helper
    assert "::endgroup::" in helper
    assert "Visible gateway startup diagnostic" in helper
    assert "VISIBLE_STARTUP_CHECK_STATUS=failed" in helper
    assert "VISIBLE_STARTUP_STAGE=" in helper
    assert "VISIBLE_STARTUP_REASON=" in helper
    assert "return 2" in helper


def test_gateway_ops_preserves_diagnostics_and_hardening() -> None:
    runner = _runner()
    helper = DIAG_HELPER.read_text(encoding="utf-8")
    ensure = ENSURE_HELPER.read_text(encoding="utf-8")

    assert "poma-diagnose-ibgateway diagnose" in runner
    assert "ss" in helper
    for port in ("7497", "4001", "4002", "5900"):
        assert port in helper
    assert "Gateway/IBC likely has not reached the IBKR login/2FA stage" in helper
    assert "poma-ibc-gateway-engine" in ensure
    assert "refusing raw Gateway fallback" in ensure
    assert "gatewaystart.sh exited before Java/Gateway stayed alive" in ensure


def test_gateway_ops_emits_compact_failure_summary_before_verbose_diagnostics() -> None:
    runner = _runner()

    for snippet in (
        "GATEWAY_FAILURE_STAGE=",
        "GATEWAY_FAILURE_REASON=",
        "GATEWAY_NEXT_ACTION=",
        "::error title=",
        "Gateway configure failure",
        "Collect post-failure diagnostics",
        "Diagnostics collected successfully; original failure remains",
        "Full redacted diagnostics remain",
    ):
        assert snippet in runner
    assert "Collect gateway diagnostics" not in runner


def test_gateway_ops_keeps_bounded_timeouts() -> None:
    workflow = _workflow()
    runner = _runner()

    assert "timeout-minutes: 50" in workflow
    assert "IB_GATEWAY_RUNTIME_REPAIR_TIMEOUT_SECONDS: 1500" in workflow
    assert "IB_GATEWAY_2FA_APPROVAL_TIMEOUT_SECONDS: 300" in workflow
    assert "IB_GATEWAY_LOGIN_PROGRESS_GRACE_SECONDS: 180" in workflow
    assert "IB_GATEWAY_SOCKET_POLL_SECONDS: 5" in workflow
    assert "IB_GATEWAY_MAX_TRADING_LOGIN_RESTARTS" in workflow
    assert "IB_GATEWAY_IBKR_CHECK_TIMEOUT_SECONDS" in workflow
    assert "IB_GATEWAY_RUNTIME_REPAIR_TIMEOUT_SECONDS" in workflow
    assert "ibkr_check_timeout_seconds" in runner
    assert "timeout=runtime_repair_timeout_seconds" in runner

def test_gateway_future_preview_validation_error_is_not_a_login_failure() -> None:
    module = _load_gateway_runner()
    reason, next_action = module.classify_non_retriable_ibkr_check(
        "ibkr fail: API error: 10052: Invalid time in force:Empty, "
        "market_data=received delayed tick; ibkr said: error 10089 requested market data "
        "requires additional subscription"
    )
    assert "invalid time in force" in reason
    assert "client preview" in next_action


def test_gateway_socket_startup_does_not_consume_api_check_budget() -> None:
    runner = _runner()
    assert "timeout=min(ibkr_check_timeout_seconds, 300)" in runner
    assert "hard_deadline += time.monotonic() - check_started" in runner
    assert "ibkr-check-timeout" in runner
