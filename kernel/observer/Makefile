# SPDX-License-Identifier: Apache-2.0
CC ?= cc
CLANG ?= clang
BPFTOOL ?= bpftool
PREFIX ?= /usr/local
DESTDIR ?=

MACHINE := $(shell uname -m)
ifeq ($(MACHINE),x86_64)
BPF_ARCH := x86
else ifeq ($(MACHINE),aarch64)
BPF_ARCH := arm64
else ifeq ($(MACHINE),ppc64le)
BPF_ARCH := powerpc
else
$(error Unsupported BPF target architecture: $(MACHINE))
endif

BPF_CFLAGS := -g -O2 -target bpf -D__TARGET_ARCH_$(BPF_ARCH) -Wall -Wno-unused-parameter
USER_CFLAGS := -O2 -g -Wall -Wextra -Werror
LIBBPF_CFLAGS := $(shell pkg-config --cflags libbpf 2>/dev/null)
LIBBPF_LIBS := $(shell pkg-config --libs libbpf 2>/dev/null)

.PHONY: all clean install
all: ace-observer

vmlinux.h:
	$(BPFTOOL) btf dump file /sys/kernel/btf/vmlinux format c > $@

observer.bpf.o: observer.bpf.c vmlinux.h
	$(CLANG) $(BPF_CFLAGS) -c $< -o $@

observer.skel.h: observer.bpf.o
	$(BPFTOOL) gen skeleton $< > $@

ace-observer: observer.c observer.skel.h
	$(CC) $(USER_CFLAGS) $(LIBBPF_CFLAGS) -o $@ observer.c $(LIBBPF_LIBS) -lelf -lz

install: ace-observer
	install -D -m 0755 ace-observer $(DESTDIR)$(PREFIX)/bin/ace-observer
	install -D -m 0644 ace-observer.service $(DESTDIR)/etc/systemd/system/ace-observer.service

clean:
	rm -f ace-observer observer.bpf.o observer.skel.h vmlinux.h
