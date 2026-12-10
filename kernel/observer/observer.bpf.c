// SPDX-License-Identifier: GPL-2.0
/* CO-RE tracepoint collector for runnable latency and scheduler counters. */
#include "vmlinux.h"
#include <bpf/bpf_core_read.h>
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>

struct latency_event {
    __u64 latency_ns;
};

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 65536);
    __type(key, __u32);
    __type(value, __u64);
} wake_ts SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_PERCPU_ARRAY);
    __uint(max_entries, 2);
    __type(key, __u32);
    __type(value, __u64);
} counters SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_RINGBUF);
    __uint(max_entries, 1 << 24);
} latency_events SEC(".maps");

static __always_inline void count_event(__u32 index)
{
    __u64 *value = bpf_map_lookup_elem(&counters, &index);
    if (value)
        (*value)++;
}

static __always_inline int record_wakeup(struct task_struct *task)
{
    __u32 pid = BPF_CORE_READ(task, pid);
    __u64 now = bpf_ktime_get_ns();

    bpf_map_update_elem(&wake_ts, &pid, &now, BPF_ANY);
    count_event(0);
    return 0;
}

SEC("tp_btf/sched_wakeup")
int BPF_PROG(on_sched_wakeup, struct task_struct *task)
{
    return record_wakeup(task);
}

SEC("tp_btf/sched_wakeup_new")
int BPF_PROG(on_sched_wakeup_new, struct task_struct *task)
{
    return record_wakeup(task);
}

SEC("tp_btf/sched_switch")
int BPF_PROG(on_sched_switch, bool preempt, struct task_struct *prev,
             struct task_struct *next, unsigned int prev_state)
{
    __u32 pid = BPF_CORE_READ(next, pid);
    __u64 *started = bpf_map_lookup_elem(&wake_ts, &pid);
    __u64 now = bpf_ktime_get_ns();

    (void)preempt;
    (void)prev;
    (void)prev_state;

    count_event(1);
    if (started) {
        struct latency_event *event;

        event = bpf_ringbuf_reserve(&latency_events, sizeof(*event), 0);
        if (event) {
            event->latency_ns = now - *started;
            bpf_ringbuf_submit(event, 0);
        }
        bpf_map_delete_elem(&wake_ts, &pid);
    }
    return 0;
}

SEC("tp_btf/sched_process_exit")
int BPF_PROG(on_sched_process_exit, struct task_struct *task)
{
    __u32 pid = BPF_CORE_READ(task, pid);
    bpf_map_delete_elem(&wake_ts, &pid);
    return 0;
}

char LICENSE[] SEC("license") = "GPL";
