# Included from the existing Makefile; preserves all cache test targets.
CLIENT_SOURCES = src/metrics.c src/cache.c src/workload.c src/client.c src/backend_tcp.c src/protocol.c src/backend_sd.c
CLIENT_HEADERS = include/metrics.h include/cache.h include/workload.h include/backend_tcp.h include/protocol.h include/backend_sd.h
SERVER_SOURCES = src/server.c src/protocol.c
SD_TEST_SOURCES = src/cache.c src/backend_sd.c tests/test_backend_sd.c
UBSAN_FLAGS = -std=c11 -Wall -Wextra -Wpedantic -Werror -O1 -g -fsanitize=undefined -fno-sanitize-recover=all -fno-omit-frame-pointer
LDLIBS += -lm
WORKLOAD_TEST_SOURCES = src/workload.c tests/test_workload.c

.PHONY: test-client sanitize-client clean-client test-tcp sanitize-tcp test-sd ubsan test-sd-ubsan

all: build/client build/server
test: test-client test-tcp
sanitize: sanitize-client sanitize-tcp
clean: clean-client

build/client: $(CLIENT_SOURCES) $(CLIENT_HEADERS) | build
	$(CC) $(CPPFLAGS) $(CFLAGS) $(CLIENT_SOURCES) -o $@ $(LDLIBS)

test-client: build/client
	python3 tests/test_client.py ./build/client

build/client_sanitize: $(CLIENT_SOURCES) $(CLIENT_HEADERS) | build
	$(CC) $(CPPFLAGS) -std=c11 -Wall -Wextra -Wpedantic -Werror -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer $(CLIENT_SOURCES) -o $@ $(LDLIBS)

sanitize-client: build/client_sanitize
	python3 tests/test_client.py ./build/client_sanitize

clean-client:
	rm -f build/client build/client_sanitize build/server build/server_sanitize
	rm -f build/client_ubsan build/server_ubsan build/test_cache_ubsan build/test_backend_sd build/test_backend_sd_ubsan
	rm -f build/test_workload build/test_workload_ubsan build/test_workload_sanitize

build/server: $(SERVER_SOURCES) include/protocol.h | build
	$(CC) $(CPPFLAGS) $(CFLAGS) $(SERVER_SOURCES) -o $@

test-tcp: build/client build/server
	python3 tests/test_tcp.py ./build/client ./build/server

build/server_sanitize: $(SERVER_SOURCES) include/protocol.h | build
	$(CC) $(CPPFLAGS) -std=c11 -Wall -Wextra -Wpedantic -Werror -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer $(SERVER_SOURCES) -o $@

sanitize-tcp: build/client_sanitize build/server_sanitize
	python3 tests/test_tcp.py ./build/client_sanitize ./build/server_sanitize

# SD checks are explicit: they require regular files on a filesystem that
# reports direct-I/O alignment. They are not silently skipped on other hosts.
build/test_backend_sd: $(SD_TEST_SOURCES) include/backend_sd.h include/cache.h | build
	$(CC) $(CPPFLAGS) $(CFLAGS) $(SD_TEST_SOURCES) -o $@

test-sd: build/client build/test_backend_sd
	python3 tests/test_sd.py ./build/client
	./build/test_backend_sd

build/client_ubsan: $(CLIENT_SOURCES) $(CLIENT_HEADERS) | build
	$(CC) $(CPPFLAGS) $(UBSAN_FLAGS) $(CLIENT_SOURCES) -o $@ $(LDLIBS)

build/server_ubsan: $(SERVER_SOURCES) include/protocol.h | build
	$(CC) $(CPPFLAGS) $(UBSAN_FLAGS) $(SERVER_SOURCES) -o $@

build/test_cache_ubsan: src/cache.c tests/test_cache.c include/cache.h | build
	$(CC) $(CPPFLAGS) $(UBSAN_FLAGS) src/cache.c tests/test_cache.c -o $@

ubsan: build/client_ubsan build/server_ubsan build/test_cache_ubsan
	./build/test_cache_ubsan
	python3 tests/test_client.py ./build/client_ubsan
	python3 tests/test_tcp.py ./build/client_ubsan ./build/server_ubsan

build/test_backend_sd_ubsan: $(SD_TEST_SOURCES) include/backend_sd.h include/cache.h | build
	$(CC) $(CPPFLAGS) $(UBSAN_FLAGS) $(SD_TEST_SOURCES) -o $@

test-sd-ubsan: build/client_ubsan build/test_backend_sd_ubsan
	python3 tests/test_sd.py ./build/client_ubsan
	./build/test_backend_sd_ubsan

.PHONY: test-workloads test-workloads-ubsan sanitize-workloads test-sd-patterns test-sd-patterns-ubsan
test: test-workloads
ubsan: test-workloads-ubsan
sanitize: sanitize-workloads
test-sd: test-sd-patterns
test-sd-ubsan: test-sd-patterns-ubsan

build/test_workload: $(WORKLOAD_TEST_SOURCES) include/workload.h | build
	$(CC) $(CPPFLAGS) $(CFLAGS) $(WORKLOAD_TEST_SOURCES) -o $@ $(LDLIBS)

test-workloads: build/test_workload build/client build/server
	./build/test_workload
	python3 tests/test_patterns.py ./build/client ./build/server

build/test_workload_ubsan: $(WORKLOAD_TEST_SOURCES) include/workload.h | build
	$(CC) $(CPPFLAGS) $(UBSAN_FLAGS) $(WORKLOAD_TEST_SOURCES) -o $@ $(LDLIBS)

test-workloads-ubsan: build/test_workload_ubsan build/client_ubsan build/server_ubsan
	./build/test_workload_ubsan
	python3 tests/test_patterns.py ./build/client_ubsan ./build/server_ubsan

build/test_workload_sanitize: $(WORKLOAD_TEST_SOURCES) include/workload.h | build
	$(CC) $(CPPFLAGS) -std=c11 -Wall -Wextra -Wpedantic -Werror -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer $(WORKLOAD_TEST_SOURCES) -o $@ $(LDLIBS)

sanitize-workloads: build/test_workload_sanitize build/client_sanitize build/server_sanitize
	./build/test_workload_sanitize
	python3 tests/test_patterns.py ./build/client_sanitize ./build/server_sanitize

test-sd-patterns: build/client
	python3 tests/test_patterns.py ./build/client ./build/server sd

test-sd-patterns-ubsan: build/client_ubsan
	python3 tests/test_patterns.py ./build/client_ubsan ./build/server_ubsan sd

# Exact latency summaries and byte-coverage instrumentation.

build/test_metrics: src/metrics.c tests/test_metrics.c include/metrics.h | build
	$(CC) $(CPPFLAGS) $(CFLAGS) src/metrics.c tests/test_metrics.c -o $@

build/test_cache_usage: src/cache.c tests/test_cache_usage.c include/cache.h | build
	$(CC) $(CPPFLAGS) $(CFLAGS) src/cache.c tests/test_cache_usage.c -o $@

.PHONY: test-metrics
test-metrics: build/test_metrics build/test_cache_usage build/client build/server
	./build/test_metrics
	./build/test_cache_usage
	python3 tests/test_instrumentation.py ./build/client ./build/server

build/test_metrics_ubsan: src/metrics.c tests/test_metrics.c include/metrics.h | build
	$(CC) $(CPPFLAGS) $(UBSAN_FLAGS) src/metrics.c tests/test_metrics.c -o $@

build/test_cache_usage_ubsan: src/cache.c tests/test_cache_usage.c include/cache.h | build
	$(CC) $(CPPFLAGS) $(UBSAN_FLAGS) src/cache.c tests/test_cache_usage.c -o $@

.PHONY: test-metrics-ubsan
test-metrics-ubsan: build/test_metrics_ubsan build/test_cache_usage_ubsan build/client_ubsan build/server_ubsan
	./build/test_metrics_ubsan
	./build/test_cache_usage_ubsan
	python3 tests/test_instrumentation.py ./build/client_ubsan ./build/server_ubsan

build/test_metrics_sanitize: src/metrics.c tests/test_metrics.c include/metrics.h | build
	$(CC) $(CPPFLAGS) -std=c11 -Wall -Wextra -Wpedantic -Werror -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer src/metrics.c tests/test_metrics.c -o $@

build/test_cache_usage_sanitize: src/cache.c tests/test_cache_usage.c include/cache.h | build
	$(CC) $(CPPFLAGS) -std=c11 -Wall -Wextra -Wpedantic -Werror -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer src/cache.c tests/test_cache_usage.c -o $@

.PHONY: sanitize-metrics
sanitize-metrics: build/test_metrics_sanitize build/test_cache_usage_sanitize build/client_sanitize build/server_sanitize
	./build/test_metrics_sanitize
	./build/test_cache_usage_sanitize
	python3 tests/test_instrumentation.py ./build/client_sanitize ./build/server_sanitize

test: test-metrics
ubsan: test-metrics-ubsan
sanitize: sanitize-metrics

.PHONY: test-sd-metrics test-sd-metrics-ubsan clean-metrics
test-sd: test-sd-metrics
test-sd-ubsan: test-sd-metrics-ubsan

test-sd-metrics: build/client
	python3 tests/test_instrumentation.py ./build/client ./build/server sd

test-sd-metrics-ubsan: build/client_ubsan
	python3 tests/test_instrumentation.py ./build/client_ubsan ./build/server_ubsan sd

clean: clean-metrics
clean-metrics:
	rm -f build/test_metrics build/test_metrics_ubsan build/test_metrics_sanitize
	rm -f build/test_cache_usage build/test_cache_usage_ubsan build/test_cache_usage_sanitize

build/test_b0: src/cache.c tests/test_b0.c include/cache.h | build
	$(CC) $(CPPFLAGS) $(CFLAGS) src/cache.c tests/test_b0.c -o $@

.PHONY: test-b0
test-b0: build/test_b0 build/client build/server
	./build/test_b0
	python3 tests/test_b0.py ./build/client ./build/server

build/test_b0_ubsan: src/cache.c tests/test_b0.c include/cache.h | build
	$(CC) $(CPPFLAGS) $(UBSAN_FLAGS) src/cache.c tests/test_b0.c -o $@

.PHONY: test-b0-ubsan
test-b0-ubsan: build/test_b0_ubsan build/client_ubsan build/server_ubsan
	./build/test_b0_ubsan
	python3 tests/test_b0.py ./build/client_ubsan ./build/server_ubsan

build/test_b0_sanitize: src/cache.c tests/test_b0.c include/cache.h | build
	$(CC) $(CPPFLAGS) -std=c11 -Wall -Wextra -Wpedantic -Werror -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer src/cache.c tests/test_b0.c -o $@

.PHONY: sanitize-b0
sanitize-b0: build/test_b0_sanitize build/client_sanitize build/server_sanitize
	./build/test_b0_sanitize
	python3 tests/test_b0.py ./build/client_sanitize ./build/server_sanitize

test: test-b0
ubsan: test-b0-ubsan
sanitize: sanitize-b0

.PHONY: test-sd-b0 test-sd-b0-ubsan clean-b0
test-sd: test-sd-b0
test-sd-ubsan: test-sd-b0-ubsan

test-sd-b0: build/client
	python3 tests/test_b0.py ./build/client ./build/server sd

test-sd-b0-ubsan: build/client_ubsan
	python3 tests/test_b0.py ./build/client_ubsan ./build/server_ubsan sd

clean: clean-b0
clean-b0:
	rm -f build/test_b0 build/test_b0_ubsan build/test_b0_sanitize

# Zipf 80/20: use the same workload generator as the client, without cache I/O.
build/zipf_probe: src/workload.c src/zipf_probe.c include/workload.h | build
	$(CC) $(CPPFLAGS) $(CFLAGS) src/workload.c src/zipf_probe.c -o $@ $(LDLIBS)

build/zipf_probe_ubsan: src/workload.c src/zipf_probe.c include/workload.h | build
	$(CC) $(CPPFLAGS) $(UBSAN_FLAGS) src/workload.c src/zipf_probe.c -o $@ $(LDLIBS)

build/zipf_probe_sanitize: src/workload.c src/zipf_probe.c include/workload.h | build
	$(CC) $(CPPFLAGS) -std=c11 -Wall -Wextra -Wpedantic -Werror -O1 -g -fsanitize=address,undefined -fno-omit-frame-pointer src/workload.c src/zipf_probe.c -o $@ $(LDLIBS)

.PHONY: test-zipf test-zipf-ubsan sanitize-zipf clean-zipf
test-zipf: build/zipf_probe build/client
	python3 tests/test_zipf_calibration.py ./build/zipf_probe ./build/client

test-zipf-ubsan: build/zipf_probe_ubsan build/client_ubsan
	python3 tests/test_zipf_calibration.py ./build/zipf_probe_ubsan ./build/client_ubsan

sanitize-zipf: build/zipf_probe_sanitize build/client_sanitize
	python3 tests/test_zipf_calibration.py ./build/zipf_probe_sanitize ./build/client_sanitize

test: test-zipf
ubsan: test-zipf-ubsan
sanitize: sanitize-zipf
clean: clean-zipf
clean-zipf:
	rm -f build/zipf_probe build/zipf_probe_ubsan build/zipf_probe_sanitize

.PHONY: test-plan
test: test-plan
test-plan:
	python3 tests/test_experiment_plan.py

.PHONY: test-batch
test: test-batch
test-batch:
	python3 tests/test_batch_runner.py

.PHONY: test-final-plan
test: test-final-plan
test-final-plan:
	python3 tests/test_final_plan.py

.PHONY: test-campaign
test: test-campaign
test-campaign:
	python3 tests/test_campaign.py
