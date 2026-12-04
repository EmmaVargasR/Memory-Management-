#include "metrics.h"

#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int oracle_compare(const void *first, const void *second)
{
    uint64_t a = *(const uint64_t *)first, b = *(const uint64_t *)second;
    return (a > b) - (a < b);
}

static uint64_t next_word(uint64_t *state)
{
    *state = *state * UINT64_C(6364136223846793005) + UINT64_C(1442695040888963407);
    return *state;
}

static void check_sort_oracle(const latency_store_t *store)
{
    size_t bytes = store->count * sizeof(*store->samples);
    latency_sample_t *original = malloc(bytes);
    uint64_t *expected = malloc(store->count * sizeof(*expected));
    assert(original != NULL && expected != NULL);
    memcpy(original, store->samples, bytes);
    for (unsigned group = LATENCY_ALL; group <= LATENCY_BACKEND; group++) {
        size_t count = 0;
        long double sum = 0;
        for (size_t i = 0; i < store->count; i++) {
            const latency_sample_t *sample = &store->samples[i];
            int include = group == LATENCY_ALL ||
                (group == LATENCY_HIT ? sample->was_hit : !sample->was_hit);
            if (include) {
                uint64_t value = group == LATENCY_BACKEND ? sample->backend_ns : sample->access_ns;
                expected[count++] = value;
                sum += (long double)value;
            }
        }
        latency_summary_t summary;
        assert(latency_summarize(store, (latency_group_t)group, &summary) == 0);
        assert(summary.count == count && summary.sum_ns == sum);
        assert(memcmp(original, store->samples, bytes) == 0);
        if (count != 0) {
            qsort(expected, count, sizeof(*expected), oracle_compare);
            assert(summary.min_ns == expected[0] && summary.max_ns == expected[count - 1]);
            assert(summary.p50_ns == expected[(count * 50 + 99) / 100 - 1]);
            assert(summary.p95_ns == expected[(count * 95 + 99) / 100 - 1]);
            assert(summary.p99_ns == expected[(count * 99 + 99) / 100 - 1]);
            assert(summary.mean_ns == sum / (long double)count);
        }
    }
    free(original);
    free(expected);
}

static void test_radix_against_independent_sort(void)
{
    const size_t lengths[] = {1, 2, 3, 99, 100, 101, 257, 4096};
    uint64_t state = UINT64_C(0x53d10eeb582aa179);
    for (size_t item = 0; item < sizeof(lengths) / sizeof(lengths[0]); item++) {
        size_t n = lengths[item];
        for (unsigned shape = 0; shape < 8; shape++) {
            latency_store_t store;
            assert(latency_store_init(&store, n) == 0);
            for (size_t i = 0; i < n; i++) {
                uint64_t value;
                switch (shape) {
                case 0: value = next_word(&state); break;
                case 1: value = 0; break;
                case 2: value = UINT64_MAX; break;
                case 3: value = (uint64_t)i; break;
                case 4: value = UINT64_MAX - (uint64_t)i; break;
                case 5: value = next_word(&state) & UINT64_C(15); break;
                case 6: value = (i % 100 == 0) ? UINT64_MAX : UINT64_C(0x1122334455667700); break;
                default: value = UINT64_C(0x987654321abc0000) + (next_word(&state) & UINT64_C(65535)); break;
                }
                int hit = (i % 3 != 0);
                assert(latency_record(&store, value, hit, hit ? 0 : value / 2) == 0);
            }
            check_sort_oracle(&store);
            latency_store_destroy(&store);
        }
    }
    puts("Exact radix percentiles vs independent sort, uint64 edges and unchanged samples: OK");
}

static void test_known_percentiles(void)
{
    latency_store_t store;
    latency_summary_t summary;
    assert(latency_store_init(&store, 100) == 0);
    for (uint64_t i = 100; i > 0; i--)
        assert(latency_record(&store, i * 10, i % 2 == 0, i % 2 ? i * 5 : 0) == 0);
    assert(latency_summarize(&store, LATENCY_ALL, &summary) == 0);
    assert(summary.count == 100 && summary.sum_ns == 50500 && summary.mean_ns == 505);
    assert(summary.min_ns == 10 && summary.p50_ns == 500 && summary.p95_ns == 950 &&
           summary.p99_ns == 990 && summary.max_ns == 1000);
    assert(latency_summarize(&store, LATENCY_HIT, &summary) == 0);
    assert(summary.count == 50 && summary.mean_ns == 510 && summary.p50_ns == 500 &&
           summary.p95_ns == 960 && summary.p99_ns == 1000);
    assert(latency_summarize(&store, LATENCY_MISS, &summary) == 0);
    assert(summary.count == 50 && summary.mean_ns == 500 && summary.p50_ns == 490 &&
           summary.p95_ns == 950 && summary.p99_ns == 990);
    assert(latency_summarize(&store, LATENCY_BACKEND, &summary) == 0);
    assert(summary.count == 50 && summary.mean_ns == 250 && summary.p50_ns == 245 &&
           summary.p95_ns == 475 && summary.p99_ns == 495);
    assert(latency_record(&store, 1, 1, 0) == -1);
    latency_store_destroy(&store);
    puts("Known means and nearest-rank p50/p95/p99: OK");
}

static void test_empty_and_invalid(void)
{
    latency_store_t store = {0};
    latency_summary_t summary;
    assert(latency_store_init(NULL, 2) == -1);
    assert(latency_store_init(&store, 0) == -1);
    assert(latency_store_init(&store, SIZE_MAX) == -1);
    assert(latency_store_init(&store, 2) == 0);
    assert(latency_summarize(&store, LATENCY_ALL, &summary) == 0 && summary.count == 0);
    assert(latency_record(&store, 10, 2, 0) == -1);
    assert(latency_record(&store, 10, 0, 11) == -1);
    assert(latency_record(&store, 10, 1, 1) == -1);
    assert(latency_record(&store, 20, 1, 0) == 0);
    assert(latency_summarize(&store, LATENCY_MISS, &summary) == 0 && summary.count == 0);
    assert(latency_summarize(&store, LATENCY_BACKEND, &summary) == 0 && summary.count == 0);
    assert(latency_record(&store, 10, 1, 0) == 0);
    assert(latency_summarize(&store, LATENCY_ALL, &summary) == 0);
    assert(summary.p50_ns == 10 && summary.p95_ns == 20 && summary.p99_ns == 20);
    assert(latency_summarize(&store, (latency_group_t)-1, &summary) == -1);
    latency_store_destroy(&store);
    latency_store_destroy(&store);
    assert(store.samples == NULL && store.count == 0);
    puts("Empty groups, small samples and invalid records: OK");
}

static void test_clock_arithmetic(void)
{
    uint64_t ns;
    assert(metrics_elapsed_ns((struct timespec){10, 900000000L},
                             (struct timespec){11, 100000000L}, &ns) == 0);
    assert(ns == 200000000);
    assert(metrics_elapsed_ns((struct timespec){10, 20}, (struct timespec){10, 20}, &ns) == 0);
    assert(ns == 0);
    assert(metrics_elapsed_ns((struct timespec){10, 20}, (struct timespec){10, 19}, &ns) == -1);
    assert(metrics_elapsed_ns((struct timespec){10, 0}, (struct timespec){9, 0}, &ns) == -1);
    assert(metrics_elapsed_ns((struct timespec){10, -1}, (struct timespec){11, 0}, &ns) == -1);
    assert(metrics_elapsed_ns((struct timespec){0, 0},
                             (struct timespec){0, 1000000000L}, &ns) == -1);
    assert(metrics_elapsed_ns((struct timespec){0, 0}, (struct timespec){1, 0}, NULL) == -1);
    puts("Nanosecond arithmetic and second-boundary carry: OK");
}

int main(void)
{
    test_known_percentiles();
    test_empty_and_invalid();
    test_clock_arithmetic();
    test_radix_against_independent_sort();
    puts("All latency metrics tests passed");
    return 0;
}
