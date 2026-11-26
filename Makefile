.PHONY: baseline-up baseline-down fixtures test-data test-api verify-fixtures

IMPL ?= c-baseline
FIXTURES_DIR ?= fixtures/v1
SEAFILE_SERVER_DIR ?= ../seafile-server
C_RPC_SOCKET ?=
GO_RPC_SOCKET ?=

pin:
	scripts/pin_sources.sh versions.lock

baseline-up:
	@echo "C baseline 不是 docker 起的。构建方式见 llwsb001/seafile-server 的 baseline/BUILD_NOTES.md"
	@echo "本机已完成：sqlite3 + c_fileserver，117 passed，见 results/baseline-report.md"

baseline-down:
	@echo "本机 baseline 无常驻进程，无需 down"

# 用 C baseline 真实跑一遍，重新生成 fixtures/v1
fixtures:
	scripts/gen_fixtures.py

# 纯静态校验：不依赖 C 服务端，只解包 storage.tar + 复算 id
verify-fixtures:
	uv run --script tests/verify_fixtures.py "$(FIXTURES_DIR)"

ifeq ($(IMPL),c-baseline)
test-data: verify-fixtures
else ifeq ($(IMPL),go)
test-data:
	uv run --script tests/verify_go_read_path.py "$(FIXTURES_DIR)" "$(SEAFILE_SERVER_DIR)"
else
test-data:
	@echo 'test-data 支持 IMPL=c-baseline 或 IMPL=go' >&2
	@exit 2
endif

test-api:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/compare_read_rpc.py "$(FIXTURES_DIR)" "$(C_RPC_SOCKET)" "$(GO_RPC_SOCKET)"

.PHONY: test-permissions fixtures-permissions
SCENARIO_SET ?=
BASELINE_RPC_SOCKET ?=
TARGET_RPC_SOCKET ?=
SEAFILE_BASELINE_SRC ?=
SEAFILE_BASELINE_PREFIX ?=

test-permissions:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/compare_permissions.py "$(FIXTURES_DIR)" "$(SCENARIO_SET)" compare "$(BASELINE_RPC_SOCKET)" "$(TARGET_RPC_SOCKET)"

fixtures-permissions:
	PYTHONPATH="$(SEAFILE_BASELINE_SRC)/python:tests$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script scripts/gen_permission_fixtures.py "$(SEAFILE_BASELINE_SRC)" "$(SEAFILE_BASELINE_PREFIX)" "$(FIXTURES_DIR)"

.PHONY: test-share-writes
SEAFILE_BASELINE_BIN ?=
SEAFILE_TARGET_IMPL ?= c
SEAFILE_TARGET_BIN ?=

test-share-writes:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/compare_share_writes.py "$(FIXTURES_DIR)" "$(SCENARIO_SET)" "$(SEAFILE_BASELINE_BIN)" "$(SEAFILE_TARGET_IMPL)" $(if $(SEAFILE_TARGET_BIN),"$(SEAFILE_TARGET_BIN)")

.PHONY: test-web-tokens

test-web-tokens:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/compare_web_tokens.py "$(FIXTURES_DIR)" "$(SEAFILE_BASELINE_BIN)" "$(SEAFILE_TARGET_IMPL)" $(if $(SEAFILE_TARGET_BIN),"$(SEAFILE_TARGET_BIN)")

.PHONY: test-stage4

test-stage4:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/compare_stage4.py "$(FIXTURES_DIR)" "$(SCENARIO_SET)" "$(SEAFILE_BASELINE_BIN)" "$(SEAFILE_TARGET_IMPL)" $(if $(SEAFILE_TARGET_BIN),"$(SEAFILE_TARGET_BIN)")

.PHONY: test-repo-create
test-repo-create:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/compare_repo_create.py "$(FIXTURES_DIR)" "$(SCENARIO_SET)" "$(SEAFILE_BASELINE_BIN)" "$(SEAFILE_TARGET_IMPL)" $(if $(SEAFILE_TARGET_BIN),"$(SEAFILE_TARGET_BIN)")

.PHONY: test-fileserver
SEAFILE_TARGET_CORE_BIN ?=
SEAFILE_TARGET_FILESERVER_BIN ?=

test-fileserver:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/compare_fileserver.py "$(FIXTURES_DIR)" "$(SCENARIO_SET)" "$(SEAFILE_BASELINE_BIN)" "$(SEAFILE_TARGET_IMPL)" $(if $(SEAFILE_TARGET_CORE_BIN),--go-core "$(SEAFILE_TARGET_CORE_BIN)") $(if $(SEAFILE_TARGET_FILESERVER_BIN),--go-fileserver "$(SEAFILE_TARGET_FILESERVER_BIN)")

.PHONY: test-sqlite-lifecycle
test-sqlite-lifecycle:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/compare_sqlite_lifecycle.py "$(FIXTURES_DIR)" "$(SCENARIO_SET)" "$(SEAFILE_BASELINE_BIN)" "$(SEAFILE_TARGET_IMPL)" $(if $(SEAFILE_TARGET_CORE_BIN),--go-core "$(SEAFILE_TARGET_CORE_BIN)") $(if $(SEAFILE_TARGET_FILESERVER_BIN),--go-fileserver "$(SEAFILE_TARGET_FILESERVER_BIN)")

.PHONY: test-sqlite-maintenance
SEAFILE_BASELINE_FSCK_BIN ?=
SEAFILE_BASELINE_GC_BIN ?=
SEAFILE_TARGET_FSCK_BIN ?=
SEAFILE_TARGET_GC_BIN ?=

test-sqlite-maintenance:
	uv run --script tests/compare_sqlite_maintenance.py "$(FIXTURES_DIR)" "$(SCENARIO_SET)" "$(SEAFILE_TARGET_IMPL)" $(if $(SEAFILE_BASELINE_FSCK_BIN),--c-fsck "$(SEAFILE_BASELINE_FSCK_BIN)") $(if $(SEAFILE_BASELINE_GC_BIN),--c-gc "$(SEAFILE_BASELINE_GC_BIN)") $(if $(SEAFILE_TARGET_FSCK_BIN),--go-fsck "$(SEAFILE_TARGET_FSCK_BIN)") $(if $(SEAFILE_TARGET_GC_BIN),--go-gc "$(SEAFILE_TARGET_GC_BIN)")

.PHONY: test-sqlite-fsck-repair
test-sqlite-fsck-repair:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/compare_sqlite_fsck_repair.py "$(FIXTURES_DIR)" "$(SEAFILE_TARGET_IMPL)" --c-fsck "$(SEAFILE_BASELINE_FSCK_BIN)" --c-core "$(SEAFILE_BASELINE_BIN)" $(if $(SEAFILE_TARGET_FSCK_BIN),--go-fsck "$(SEAFILE_TARGET_FSCK_BIN)") $(if $(SEAFILE_TARGET_CORE_BIN),--go-core "$(SEAFILE_TARGET_CORE_BIN)")

.PHONY: test-sqlite-lifecycle-ci
test-sqlite-lifecycle-ci:
	bash ci/test-sqlite-lifecycle.sh

.PHONY: test-sqlite-restore-handoff
test-sqlite-restore-handoff:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/check_sqlite_restore_handoff.py "$(FIXTURES_DIR)" "$(SEAFILE_BASELINE_BIN)" "$(SEAFILE_TARGET_CORE_BIN)" "$(SEAFILE_TARGET_FILESERVER_BIN)"

.PHONY: test-fileserver-ci
test-fileserver-ci:
	bash ci/test-sqlite-fileserver.sh

.PHONY: test-fileserver-sync-client
SEAFILE_SYNC_CLIENT_BIN ?=

test-fileserver-sync-client:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/check_fileserver_sync_client.py \
		--fixtures "$(FIXTURES_DIR)" --c "$(SEAFILE_BASELINE_BIN)" --go-core "$(SEAFILE_TARGET_CORE_BIN)" \
		--go-fileserver "$(SEAFILE_TARGET_FILESERVER_BIN)" --client "$(SEAFILE_SYNC_CLIENT_BIN)"

.PHONY: test-fileserver-sync-two-clients
test-fileserver-sync-two-clients:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/check_fileserver_sync_two_clients.py \
		--fixtures "$(FIXTURES_DIR)" --c "$(SEAFILE_BASELINE_BIN)" --go-core "$(SEAFILE_TARGET_CORE_BIN)" \
		--go-fileserver "$(SEAFILE_TARGET_FILESERVER_BIN)" --client "$(SEAFILE_SYNC_CLIENT_BIN)"

.PHONY: test-fileserver-notification
SEAFILE_NOTIFICATION_SERVER_BIN ?=

test-fileserver-notification:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/check_fileserver_notification.py \
		"$(FIXTURES_DIR)" "$(SEAFILE_TARGET_CORE_BIN)" "$(SEAFILE_TARGET_FILESERVER_BIN)" "$(SEAFILE_NOTIFICATION_SERVER_BIN)"

.PHONY: test-fileserver-seahub-clients
SEAHUB_DIR ?=
SEAHUB_PYTHON ?=
SEAHUB_DEPS ?=
SEAHUB_SQLITE_TEMPLATE ?=

test-fileserver-seahub-clients:
	PYTHONPATH="$(if $(SEAHUB_DEPS),$(SEAHUB_DEPS):)$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" \
		uv run --python "$(SEAHUB_PYTHON)" --script tests/check_fileserver_seahub.py \
		--fixtures "$(FIXTURES_DIR)" --baseline "$(SEAFILE_BASELINE_BIN)" --go-core "$(SEAFILE_TARGET_CORE_BIN)" \
		--go-fileserver "$(SEAFILE_TARGET_FILESERVER_BIN)" --client "$(SEAFILE_SYNC_CLIENT_BIN)" \
		--notification "$(SEAFILE_NOTIFICATION_SERVER_BIN)" --seahub "$(SEAHUB_DIR)" --seahub-python "$(SEAHUB_PYTHON)" \
		$(if $(SEAHUB_SQLITE_TEMPLATE),--seahub-db "$(SEAHUB_SQLITE_TEMPLATE)") \
		$(if $(SEAFILE_TARGET_FSCK_BIN),--v8-fsck "$(SEAFILE_TARGET_FSCK_BIN)") \
		$(if $(SEAFILE_TARGET_GC_BIN),--v8-gc "$(SEAFILE_TARGET_GC_BIN)")

.PHONY: test-fileserver-controller
SEAFILE_CONTROLLER_BIN ?=
SEAFILE_CONTROLLER_DAV ?=
test-fileserver-controller:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/check_fileserver_controller.py \
		--fixtures "$(FIXTURES_DIR)" --c "$(SEAFILE_BASELINE_BIN)" --go-core "$(SEAFILE_TARGET_CORE_BIN)" \
		--go-fileserver "$(SEAFILE_TARGET_FILESERVER_BIN)" --controller "$(SEAFILE_CONTROLLER_BIN)" $(if $(filter 1,$(SEAFILE_CONTROLLER_DAV)),--with-seafdav)

.PHONY: test-fileserver-objects
SEAFILE_TARGET_OBJECT_TEST_BIN ?=

test-fileserver-objects:
	PYTHONPATH="$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" uv run --script tests/check_fileserver_objects.py "$(FIXTURES_DIR)" "$(SEAFILE_BASELINE_BIN)" "$(SEAFILE_TARGET_OBJECT_TEST_BIN)"

.PHONY: test-sqlite-release
test-sqlite-release: FIXTURES_DIR = fixtures/v9
test-sqlite-release:
	PYTHONPATH="$(if $(SEAHUB_DEPS),$(SEAHUB_DEPS):)$(SEAFILE_SERVER_DIR)/python$${PYTHONPATH:+:$$PYTHONPATH}" \
		uv run --python "$(SEAHUB_PYTHON)" --script tests/check_sqlite_release.py \
		--fixtures "$(FIXTURES_DIR)" --archive "$(SEAFILE_RELEASE_ARCHIVE)" --sha256 "$(SEAFILE_RELEASE_SHA256)" \
		--c-dir "$(SEAFILE_RELEASE_C_DIR)" --seahub "$(SEAHUB_DIR)" --seahub-python "$(SEAHUB_PYTHON)" \
		--client "$(SEAFILE_SYNC_CLIENT_BIN)" --dav-python "$(SEAFILE_RELEASE_DAV_PYTHON)" \
		--dav-pythonpath "$(SEAFILE_RELEASE_DAV_PYTHONPATH)"
