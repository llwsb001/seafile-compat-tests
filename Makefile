.PHONY: baseline-up baseline-down fixtures test-data test-api verify-fixtures

IMPL ?= c-baseline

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
	tests/verify_fixtures.py fixtures/v1

test-data:
	@echo "第 3 周实现。IMPL=$(IMPL)：读 fixtures/v1，走完整 repo->commit->fs->block 链路 + 加密库解密"

test-api:
	@echo "第 3 周实现。IMPL=$(IMPL)：跑 seahub/tests/api 兼容用例"
