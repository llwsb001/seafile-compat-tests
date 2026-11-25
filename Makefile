.PHONY: baseline-up baseline-down fixtures test-data test-api pin

IMPL ?= c-baseline

pin:
	scripts/pin_sources.sh versions.lock

baseline-up:
	docker compose up -d
	@echo "等待 seahub 就绪：http://localhost:$${SEAFILE_PORT:-8082}/"

baseline-down:
	docker compose down

fixtures:
	@echo "TODO: 第 2 周实现。调用 scripts/gen_fixtures.sh，产出 fixtures/v1 与 manifest.json"

test-data:
	@echo "TODO: 第 3 周实现。IMPL=$(IMPL)，读 fixtures/v1，校验对象 ID / CDC / 解密"

test-api:
	@echo "TODO: 第 3 周实现。IMPL=$(IMPL)，跑 seahub/tests/api 兼容用例"
