.PHONY: baseline-up baseline-down fixtures test-data test-api pin

IMPL ?= c-baseline

pin:
	scripts/pin_sources.sh versions.lock

baseline-up:
	@echo "C baseline 不是 docker 起的。构建方式见 llwsb001/seafile-server 的 baseline/BUILD_NOTES.md"
	@echo "本机已完成：sqlite3 + c_fileserver，117 passed，见 results/baseline-report.md"

baseline-down:
	@echo "本机 baseline 无常驻进程，无需 down"

fixtures:
	@echo "TODO: 第 2 周实现。调用 scripts/gen_fixtures.sh，产出 fixtures/v1 与 manifest.json"

test-data:
	@echo "TODO: 第 3 周实现。IMPL=$(IMPL)，读 fixtures/v1，校验对象 ID / CDC / 解密"

test-api:
	@echo "TODO: 第 3 周实现。IMPL=$(IMPL)，跑 seahub/tests/api 兼容用例"
