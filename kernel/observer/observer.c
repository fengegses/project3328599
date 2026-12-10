// SPDX-License-Identifier: Apache-2.0
#define _GNU_SOURCE

#include <bpf/bpf.h>
#include <bpf/libbpf.h>
#include <errno.h>
#include <inttypes.h>
#include <linux/types.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include "observer.skel.h"

#define DEFAULT_OUTPUT "/var/lib/ace/observations.jsonl"
#define DEFAULT_CGROUP_ROOT "/sys/fs/cgroup/ace.slice"
#define WINDOW_MS 1000
#define SUBSAMPLES 10
#define SUBSAMPLE_NS 100000000L

struct latency_event {
    __u64 latency_ns;
};

struct latency_samples {
    __u64 *values;
    size_t length;
    size_t capacity;
};

struct proc_snapshot {
    __u64 total;
    __u64 idle;
    unsigned int procs_running;
};

static volatile sig_atomic_t running = 1;

static void stop_running(int signal_number)
{
    (void)signal_number;
    running = 0;
}

static __u64 timespec_ns(const struct timespec *value)
{
    return (__u64)value->tv_sec * 1000000000ULL + (__u64)value->tv_nsec;
}

static int compare_u64(const void *left, const void *right)
{
    const __u64 a = *(const __u64 *)left;
    const __u64 b = *(const __u64 *)right;
    return (a > b) - (a < b);
}

static int handle_latency(void *context, void *data, size_t size)
{
    struct latency_samples *samples = context;
    const struct latency_event *event = data;

    if (size < sizeof(*event))
        return 0;
    if (samples->length == samples->capacity) {
        size_t next = samples->capacity ? samples->capacity * 2 : 256;
        __u64 *values = realloc(samples->values, next * sizeof(*values));
        if (!values)
            return -ENOMEM;
        samples->values = values;
        samples->capacity = next;
    }
    samples->values[samples->length++] = event->latency_ns;
    return 0;
}

static __u64 percentile_99_us(struct latency_samples *samples)
{
    size_t index;

    if (!samples->length)
        return 0;
    qsort(samples->values, samples->length, sizeof(samples->values[0]), compare_u64);
    index = (samples->length * 99 + 99) / 100;
    if (index)
        index--;
    if (index >= samples->length)
        index = samples->length - 1;
    return samples->values[index] / 1000ULL;
}

static int read_proc_snapshot(struct proc_snapshot *snapshot)
{
    FILE *file = fopen("/proc/stat", "r");
    char line[512];
    unsigned long long user, nice, system, idle, iowait, irq, softirq, steal;
    int fields;

    if (!file)
        return -errno;
    if (!fgets(line, sizeof(line), file)) {
        fclose(file);
        return -EIO;
    }
    fields = sscanf(line, "cpu %llu %llu %llu %llu %llu %llu %llu %llu",
                    &user, &nice, &system, &idle, &iowait, &irq, &softirq, &steal);
    if (fields < 8) {
        fclose(file);
        return -EINVAL;
    }

    snapshot->total = user + nice + system + idle + iowait + irq + softirq + steal;
    snapshot->idle = idle + iowait;
    snapshot->procs_running = 0;
    while (fgets(line, sizeof(line), file)) {
        unsigned int value;
        if (sscanf(line, "procs_running %u", &value) == 1) {
            snapshot->procs_running = value;
            break;
        }
    }
    fclose(file);
    return 0;
}

static double read_psi_avg10(const char *path)
{
    FILE *file = fopen(path, "r");
    char line[256];
    double value = 0.0;

    if (!file)
        return 0.0;
    while (fgets(line, sizeof(line), file)) {
        char *field;
        if (strncmp(line, "some ", 5) != 0)
            continue;
        field = strstr(line, "avg10=");
        if (field)
            value = strtod(field + 6, NULL) / 100.0;
        break;
    }
    fclose(file);
    if (value < 0.0)
        return 0.0;
    if (value > 1.0)
        return 1.0;
    return value;
}

static int read_cgroup_usage(const char *root, char *name, size_t name_size,
                             unsigned int *weight, __u64 *usage)
{
    char stat_path[4096];
    char weight_path[4096];
    const char *base;
    FILE *file;
    char key[64];
    unsigned long long value;
    bool found_usage = false;

    if (!root || !*root)
        return 0;
    if (snprintf(stat_path, sizeof(stat_path), "%s/cpu.stat", root) >= (int)sizeof(stat_path) ||
        snprintf(weight_path, sizeof(weight_path), "%s/cpu.weight", root) >= (int)sizeof(weight_path))
        return -ENAMETOOLONG;

    file = fopen(stat_path, "r");
    if (!file)
        return 0;
    while (fscanf(file, "%63s %llu", key, &value) == 2) {
        if (strcmp(key, "usage_usec") == 0) {
            *usage = value;
            found_usage = true;
            break;
        }
    }
    fclose(file);
    if (!found_usage)
        return 0;

    file = fopen(weight_path, "r");
    if (!file)
        return 0;
    if (fscanf(file, "%u", weight) != 1) {
        fclose(file);
        return 0;
    }
    fclose(file);
    if (*weight < 1 || *weight > 10000)
        return 0;

    base = strrchr(root, '/');
    base = base ? base + 1 : root;
    if (snprintf(name, name_size, "%s", base) >= (int)name_size)
        return -ENAMETOOLONG;
    return 1;
}

static void write_json_string(FILE *file, const char *value)
{
    const unsigned char *cursor = (const unsigned char *)value;

    fputc('"', file);
    while (*cursor) {
        if (*cursor == '"' || *cursor == '\\') {
            fputc('\\', file);
            fputc(*cursor, file);
        } else if (*cursor < 0x20) {
            fprintf(file, "\\u%04x", *cursor);
        } else {
            fputc(*cursor, file);
        }
        cursor++;
    }
    fputc('"', file);
}

static int make_parent_directories(const char *path)
{
    char buffer[4096];
    char *cursor;
    char *slash;

    if (snprintf(buffer, sizeof(buffer), "%s", path) >= (int)sizeof(buffer))
        return -ENAMETOOLONG;
    slash = strrchr(buffer, '/');
    if (!slash)
        return 0;
    *slash = '\0';
    for (cursor = buffer + 1; *cursor; cursor++) {
        if (*cursor != '/')
            continue;
        *cursor = '\0';
        if (mkdir(buffer, 0755) != 0 && errno != EEXIST)
            return -errno;
        *cursor = '/';
    }
    if (mkdir(buffer, 0755) != 0 && errno != EEXIST)
        return -errno;
    return 0;
}

static int read_counter(int map_fd, __u32 key, int cpu_count,
                        __u64 *per_cpu, __u64 *total)
{
    int cpu;

    memset(per_cpu, 0, (size_t)cpu_count * sizeof(*per_cpu));
    if (bpf_map_lookup_elem(map_fd, &key, per_cpu) != 0)
        return -errno;
    *total = 0;
    for (cpu = 0; cpu < cpu_count; cpu++)
        *total += per_cpu[cpu];
    return 0;
}

static void add_100ms(struct timespec *deadline)
{
    deadline->tv_nsec += SUBSAMPLE_NS;
    if (deadline->tv_nsec >= 1000000000L) {
        deadline->tv_sec++;
        deadline->tv_nsec -= 1000000000L;
    }
}

static void usage(const char *program)
{
    fprintf(stderr,
            "Usage: %s [--output PATH] [--cgroup-root PATH]\n"
            "Defaults: --output %s --cgroup-root %s\n",
            program, DEFAULT_OUTPUT, DEFAULT_CGROUP_ROOT);
}

int main(int argc, char **argv)
{
    const char *output_path = DEFAULT_OUTPUT;
    const char *cgroup_root = DEFAULT_CGROUP_ROOT;
    struct observer_bpf *skeleton = NULL;
    struct ring_buffer *ring = NULL;
    struct latency_samples samples = {0};
    struct proc_snapshot previous_proc = {0}, current_proc = {0};
    struct timespec realtime, monotonic, deadline;
    __s64 epoch_offset_ns;
    __u64 previous_wakeups = 0, previous_switches = 0;
    __u64 current_wakeups = 0, current_switches = 0;
    __u64 previous_cgroup_usage = 0, current_cgroup_usage = 0;
    __u64 *per_cpu = NULL;
    unsigned int cgroup_weight = 0;
    char cgroup_name[256] = {0};
    bool have_cgroup = false;
    int cpu_count, counters_fd, option, result = 1;
    FILE *output = NULL;

    for (option = 1; option < argc; option++) {
        if (strcmp(argv[option], "--output") == 0 && option + 1 < argc) {
            output_path = argv[++option];
        } else if (strcmp(argv[option], "--cgroup-root") == 0 && option + 1 < argc) {
            cgroup_root = argv[++option];
        } else if (strcmp(argv[option], "--help") == 0) {
            usage(argv[0]);
            return 0;
        } else {
            usage(argv[0]);
            return 2;
        }
    }

    signal(SIGINT, stop_running);
    signal(SIGTERM, stop_running);

    if (make_parent_directories(output_path) != 0) {
        fprintf(stderr, "cannot create output directory for %s\n", output_path);
        goto cleanup;
    }
    output = fopen(output_path, "a");
    if (!output) {
        fprintf(stderr, "cannot open %s: %s\n", output_path, strerror(errno));
        goto cleanup;
    }

    skeleton = observer_bpf__open();
    if (!skeleton) {
        fprintf(stderr, "failed to open BPF skeleton\n");
        goto cleanup;
    }
    if (observer_bpf__load(skeleton) != 0) {
        fprintf(stderr, "failed to load CO-RE observer; check kernel BTF and BPF permissions\n");
        goto cleanup;
    }
    if (observer_bpf__attach(skeleton) != 0) {
        fprintf(stderr, "failed to attach sched_wakeup/sched_switch probes\n");
        goto cleanup;
    }

    ring = ring_buffer__new(bpf_map__fd(skeleton->maps.latency_events),
                            handle_latency, &samples, NULL);
    if (!ring) {
        fprintf(stderr, "failed to create latency ring buffer\n");
        goto cleanup;
    }

    cpu_count = libbpf_num_possible_cpus();
    if (cpu_count <= 0) {
        fprintf(stderr, "cannot determine possible CPU count\n");
        goto cleanup;
    }
    per_cpu = calloc((size_t)cpu_count, sizeof(*per_cpu));
    if (!per_cpu)
        goto cleanup;
    counters_fd = bpf_map__fd(skeleton->maps.counters);

    if (clock_gettime(CLOCK_REALTIME, &realtime) != 0 ||
        clock_gettime(CLOCK_MONOTONIC, &monotonic) != 0) {
        fprintf(stderr, "clock_gettime failed: %s\n", strerror(errno));
        goto cleanup;
    }
    epoch_offset_ns = (__s64)timespec_ns(&realtime) - (__s64)timespec_ns(&monotonic);

    if (read_proc_snapshot(&previous_proc) != 0)
        fprintf(stderr, "warning: cannot read /proc/stat; CPU utilization starts at zero\n");
    read_counter(counters_fd, 0, cpu_count, per_cpu, &previous_wakeups);
    read_counter(counters_fd, 1, cpu_count, per_cpu, &previous_switches);
    have_cgroup = read_cgroup_usage(cgroup_root, cgroup_name, sizeof(cgroup_name),
                                    &cgroup_weight, &previous_cgroup_usage) == 1;

    fprintf(stderr, "ace-observer attached; writing 1 Hz JSONL to %s\n", output_path);
    while (running) {
        __u64 running_sum = 0;
        unsigned int running_samples = 0;
        __u64 wakeup_delta, switch_delta, usage_delta;
        __u64 latency_p99;
        double util = 0.0, nr_running, psi_cpu, psi_io;
        double elapsed_seconds, wakeup_rate, ctx_switch_rate;
        struct timespec window_start;
        __u64 total_delta, idle_delta, ts_ms;
        char current_cgroup_name[256] = {0};
        unsigned int current_cgroup_weight = 0;
        bool current_has_cgroup;
        int sample;

        clock_gettime(CLOCK_MONOTONIC, &window_start);
        deadline = window_start;
        for (sample = 0; sample < SUBSAMPLES && running; sample++) {
            int sleep_result;
            add_100ms(&deadline);
            do {
                sleep_result = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &deadline, NULL);
            } while (sleep_result == EINTR && running);

            if (read_proc_snapshot(&current_proc) == 0) {
                running_sum += current_proc.procs_running;
                running_samples++;
            }
            ring_buffer__poll(ring, 0);
        }
        if (!running)
            break;

        if (read_proc_snapshot(&current_proc) != 0)
            current_proc = previous_proc;
        read_counter(counters_fd, 0, cpu_count, per_cpu, &current_wakeups);
        read_counter(counters_fd, 1, cpu_count, per_cpu, &current_switches);
        current_has_cgroup = read_cgroup_usage(cgroup_root, current_cgroup_name,
                                               sizeof(current_cgroup_name),
                                               &current_cgroup_weight,
                                               &current_cgroup_usage) == 1;

        total_delta = current_proc.total >= previous_proc.total
                          ? current_proc.total - previous_proc.total : 0;
        idle_delta = current_proc.idle >= previous_proc.idle
                         ? current_proc.idle - previous_proc.idle : 0;
        if (total_delta > 0 && idle_delta <= total_delta)
            util = (double)(total_delta - idle_delta) / (double)total_delta;
        if (util < 0.0)
            util = 0.0;
        if (util > 1.0)
            util = 1.0;

        nr_running = running_samples ? (double)running_sum / (double)running_samples : 0.0;
        wakeup_delta = current_wakeups >= previous_wakeups
                           ? current_wakeups - previous_wakeups : current_wakeups;
        switch_delta = current_switches >= previous_switches
                           ? current_switches - previous_switches : current_switches;
        usage_delta = 0;
        if (current_has_cgroup && have_cgroup) {
            usage_delta = current_cgroup_usage >= previous_cgroup_usage
                              ? current_cgroup_usage - previous_cgroup_usage
                              : current_cgroup_usage;
        }
        latency_p99 = percentile_99_us(&samples);
        psi_cpu = read_psi_avg10("/proc/pressure/cpu");
        psi_io = read_psi_avg10("/proc/pressure/io");

        clock_gettime(CLOCK_MONOTONIC, &monotonic);
        elapsed_seconds = (double)(timespec_ns(&monotonic) - timespec_ns(&window_start)) / 1000000000.0;
        if (elapsed_seconds <= 0.0)
            elapsed_seconds = 1.0;
        wakeup_rate = (double)wakeup_delta / elapsed_seconds;
        ctx_switch_rate = (double)switch_delta / elapsed_seconds;
        ts_ms = (uint64_t)((epoch_offset_ns + (__s64)timespec_ns(&monotonic)) / 1000000LL);

        fprintf(output,
                "{\"ts\":%" PRIu64 ",\"window_ms\":1000,\"util\":%.4f,"
                "\"nr_running\":%.3f,\"runq_p99_us\":%" PRIu64 ","
                "\"wakeup_rate\":%.1f,\"ctx_switch_rate\":%.1f,"
                "\"psi_cpu_some\":%.4f,\"psi_io_some\":%.4f,\"cgroups\":[",
                (uint64_t)ts_ms, util, nr_running, (uint64_t)latency_p99,
                wakeup_rate, ctx_switch_rate, psi_cpu, psi_io);

        if (current_has_cgroup) {
            fputs("{\"name\":", output);
            write_json_string(output, current_cgroup_name);
            fprintf(output, ",\"weight\":%u,\"usage_us\":%" PRIu64 "}",
                    current_cgroup_weight, (uint64_t)usage_delta);
        }
        fputs("]}\n", output);
        fflush(output);

        previous_proc = current_proc;
        previous_wakeups = current_wakeups;
        previous_switches = current_switches;
        if (current_has_cgroup) {
            previous_cgroup_usage = current_cgroup_usage;
            cgroup_weight = current_cgroup_weight;
            snprintf(cgroup_name, sizeof(cgroup_name), "%s", current_cgroup_name);
        }
        have_cgroup = current_has_cgroup;
        samples.length = 0;
    }

    result = 0;
    fprintf(stderr, "ace-observer stopped\n");

cleanup:
    ring_buffer__free(ring);
    if (skeleton)
        observer_bpf__destroy(skeleton);
    free(samples.values);
    free(per_cpu);
    if (output)
        fclose(output);
    return result;
}
