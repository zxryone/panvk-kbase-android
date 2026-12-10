#!/usr/bin/env python3
import os
import re
import sys
from pathlib import Path

MESA = Path("work/mesa")

FILE_LOG_H = r'''/*
 * Copyright © 2026 PanVK Android Contributors
 * SPDX-License-Identifier: MIT
 */

#ifndef PANVK_FILE_LOG_H
#define PANVK_FILE_LOG_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

enum panvk_log_level {
   PANVK_LOG_DEBUG = 0,
   PANVK_LOG_INFO  = 1,
   PANVK_LOG_WARN  = 2,
   PANVK_LOG_ERROR = 3,
   PANVK_LOG_FATAL = 4,
};

void panvk_file_log_init(void);
void panvk_file_log_shutdown(void);
bool panvk_file_log_is_enabled(void);
const char *panvk_file_log_get_active_path(void);

void panvk_file_log_write(enum panvk_log_level level,
                          const char *subsys,
                          const char *fmt, ...)
   __attribute__((format(printf, 3, 4)));

#define panvk_logd(subsys, ...) panvk_file_log_write(PANVK_LOG_DEBUG, subsys, __VA_ARGS__)
#define panvk_logi(subsys, ...) panvk_file_log_write(PANVK_LOG_INFO,  subsys, __VA_ARGS__)
#define panvk_logw(subsys, ...) panvk_file_log_write(PANVK_LOG_WARN,  subsys, __VA_ARGS__)
#define panvk_loge(subsys, ...) panvk_file_log_write(PANVK_LOG_ERROR, subsys, __VA_ARGS__)
#define panvk_logf(subsys, ...) panvk_file_log_write(PANVK_LOG_FATAL, subsys, __VA_ARGS__)

#ifdef __cplusplus
}
#endif

#endif /* PANVK_FILE_LOG_H */
'''

FILE_LOG_C = r'''/*
 * Copyright © 2026 PanVK Android Contributors
 * SPDX-License-Identifier: MIT
 */

#define _GNU_SOURCE
#include "panvk_file_log.h"

#include <ctype.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>
#include <unwind.h>

#ifdef __ANDROID__
#include <android/log.h>
#include <sys/system_properties.h>
#define ALOGI(...) __android_log_print(ANDROID_LOG_INFO,  "PANVK_LOG", __VA_ARGS__)
#define ALOGW(...) __android_log_print(ANDROID_LOG_WARN,  "PANVK_LOG", __VA_ARGS__)
#define ALOGE(...) __android_log_print(ANDROID_LOG_ERROR, "PANVK_LOG", __VA_ARGS__)
#else
#define ALOGI(...) fprintf(stderr, __VA_ARGS__)
#define ALOGW(...) fprintf(stderr, __VA_ARGS__)
#define ALOGE(...) fprintf(stderr, __VA_ARGS__)
#endif

extern char **environ;

static struct {
   pthread_mutex_t lock;
   int fd;
   int latest_fd;
   atomic_bool initialized;
   atomic_bool enabled;
   atomic_bool in_crash_handler;
   char dir_path[PATH_MAX];
   char file_path[PATH_MAX];
   char latest_path[PATH_MAX];
   char proc_name[256];
   char pkg_name[256];
} g_log = {
   .lock = PTHREAD_MUTEX_INITIALIZER,
   .fd = -1,
   .latest_fd = -1,
   .initialized = false,
   .enabled = true,
   .in_crash_handler = false,
};

static struct sigaction g_old_sigsegv;
static struct sigaction g_old_sigabrt;
static struct sigaction g_old_sigbus;
static struct sigaction g_old_sigtrap;

static pid_t get_tid_fast(void) { return (pid_t)syscall(SYS_gettid); }

static void
write_all_unbuffered(int fd, const char *buf, size_t len)
{
   if (fd < 0 || !buf || len == 0)
      return;
   size_t off = 0;
   while (off < len) {
      ssize_t w = write(fd, buf + off, len - off);
      if (w < 0) {
         if (errno == EINTR)
            continue;
         break;
      }
      off += (size_t)w;
   }
}

static void
read_process_and_package_name(void)
{
   char cmdline[256] = {0};
   int fd = open("/proc/self/cmdline", O_RDONLY | O_CLOEXEC);
   if (fd >= 0) {
      ssize_t n = read(fd, cmdline, sizeof(cmdline) - 1);
      close(fd);
      if (n > 0)
         cmdline[n] = '\0';
   }
   if (cmdline[0] == '\0')
      snprintf(cmdline, sizeof(cmdline), "unknown_proc");

   snprintf(g_log.pkg_name, sizeof(g_log.pkg_name), "%s", cmdline);
   char *colon = strchr(g_log.pkg_name, ':');
   if (colon)
      *colon = '\0';

   size_t j = 0;
   for (size_t i = 0; cmdline[i] != '\0' && j < sizeof(g_log.proc_name) - 1; i++) {
      unsigned char c = (unsigned char)cmdline[i];
      if (isalnum(c) || c == '.' || c == '-' || c == '_')
         g_log.proc_name[j++] = (char)c;
      else if (c == ':' || c == '/')
         g_log.proc_name[j++] = '_';
   }
   g_log.proc_name[j ? j : 0] = '\0';
   if (j == 0)
      snprintf(g_log.proc_name, sizeof(g_log.proc_name), "unknown");
}

static bool
check_logging_enabled(void)
{
   const char *env = getenv("PANVK_FILE_LOG");
   if (env && env[0] != '\0') {
      if (strcmp(env, "0") == 0 || strcasecmp(env, "false") == 0 || strcasecmp(env, "off") == 0)
         return false;
      return true;
   }
#ifdef __ANDROID__
   char prop[PROP_VALUE_MAX] = {0};
   if (__system_property_get("vendor.mesa.panvk.file.log", prop) > 0) {
      if (strcmp(prop, "0") == 0 || strcasecmp(prop, "false") == 0 || strcasecmp(prop, "off") == 0)
         return false;
      return true;
   }
#endif
   return true;
}

static int
mkdir_p_0777(const char *path)
{
   char tmp[PATH_MAX];
   size_t len = strlen(path);
   if (len == 0 || len >= sizeof(tmp))
      return -1;
   memcpy(tmp, path, len + 1);
   if (tmp[len - 1] == '/')
      tmp[len - 1] = '\0';

   mode_t old_umask = umask(0);
   for (char *p = tmp + 1; *p; p++) {
      if (*p == '/') {
         *p = '\0';
         if (mkdir(tmp, 0777) != 0 && errno != EEXIST) {
            umask(old_umask);
            return -1;
         }
         chmod(tmp, 0777);
         *p = '/';
      }
   }
   if (mkdir(tmp, 0777) != 0 && errno != EEXIST) {
      umask(old_umask);
      return -1;
   }
   chmod(tmp, 0777);
   umask(old_umask);
   return 0;
}

static bool
try_open_log_dir(const char *candidate_dir, const char *timestamp_str, pid_t pid)
{
   if (mkdir_p_0777(candidate_dir) != 0)
      return false;

   char file_path[PATH_MAX];
   char latest_path[PATH_MAX];
   snprintf(file_path, sizeof(file_path), "%s/panvk_%s_%d_%s.log",
            candidate_dir, g_log.proc_name, (int)pid, timestamp_str);
   snprintf(latest_path, sizeof(latest_path), "%s/latest.log", candidate_dir);

   mode_t old_umask = umask(0);
   int fd = open(file_path, O_CREAT | O_WRONLY | O_TRUNC | O_CLOEXEC, 0666);
   if (fd < 0) {
      umask(old_umask);
      return false;
   }
   int latest_fd = open(latest_path, O_CREAT | O_WRONLY | O_TRUNC | O_CLOEXEC, 0666);
   umask(old_umask);

   snprintf(g_log.dir_path, sizeof(g_log.dir_path), "%s", candidate_dir);
   snprintf(g_log.file_path, sizeof(g_log.file_path), "%s", file_path);
   snprintf(g_log.latest_path, sizeof(g_log.latest_path), "%s", latest_path);
   g_log.fd = fd;
   g_log.latest_fd = latest_fd;
   return true;
}

struct unwind_ctx { int fd; int latest_fd; int depth; };

static _Unwind_Reason_Code
crash_unwind_cb(struct _Unwind_Context *ctx, void *arg)
{
   struct unwind_ctx *u = (struct unwind_ctx *)arg;
   uintptr_t pc = _Unwind_GetIP(ctx);
   if (pc == 0)
      return _URC_NO_REASON;

   Dl_info info = {0};
   const char *dso = "unknown";
   const char *sym = "unknown";
   uintptr_t rel_pc = pc;
   uintptr_t sym_off = 0;

   if (dladdr((void *)pc, &info)) {
      if (info.dli_fname) dso = info.dli_fname;
      if (info.dli_fbase) rel_pc = pc - (uintptr_t)info.dli_fbase;
      if (info.dli_sname) sym = info.dli_sname;
      if (info.dli_saddr) sym_off = pc - (uintptr_t)info.dli_saddr;
   }

   char line[512];
   int len = snprintf(line, sizeof(line), "  #%02d pc 0x%016lx  %s (%s+0x%lx)\n",
                      u->depth++, (unsigned long)rel_pc, dso, sym, (unsigned long)sym_off);
   if (len > 0) {
      size_t n = (size_t)len < sizeof(line) ? (size_t)len : sizeof(line) - 1;
      write_all_unbuffered(u->fd, line, n);
      write_all_unbuffered(u->latest_fd, line, n);
   }
   return (u->depth >= 48) ? _URC_END_OF_STACK : _URC_NO_REASON;
}

static void
panvk_crash_signal_handler(int sig, siginfo_t *info, void *ucontext)
{
   bool expected = false;
   if (atomic_compare_exchange_strong(&g_log.in_crash_handler, &expected, true)) {
      if (g_log.fd >= 0) {
         char tname[32] = "unknown";
         pthread_getname_np(pthread_self(), tname, sizeof(tname));
         char hdr[512];
         int len = snprintf(hdr, sizeof(hdr),
                            "\n==================== FATAL SIGNAL ====================\n"
                            "Signal: %d (%s), si_code=%d, fault_addr=%p\n"
                            "Process: %s (pid=%d, tid=%d, thread=%s)\n"
                            "Backtrace:\n",
                            sig, strsignal(sig) ? strsignal(sig) : "UNKNOWN",
                            info ? info->si_code : 0, info ? info->si_addr : NULL,
                            g_log.proc_name, (int)getpid(), (int)get_tid_fast(), tname);
         if (len > 0) {
            size_t n = (size_t)len < sizeof(hdr) ? (size_t)len : sizeof(hdr) - 1;
            write_all_unbuffered(g_log.fd, hdr, n);
            write_all_unbuffered(g_log.latest_fd, hdr, n);
         }
         struct unwind_ctx uctx = { .fd = g_log.fd, .latest_fd = g_log.latest_fd, .depth = 0 };
         _Unwind_Backtrace(crash_unwind_cb, &uctx);
         const char *ftr = "======================================================\n";
         write_all_unbuffered(g_log.fd, ftr, strlen(ftr));
         write_all_unbuffered(g_log.latest_fd, ftr, strlen(ftr));
         fsync(g_log.fd);
         if (g_log.latest_fd >= 0)
            fsync(g_log.latest_fd);
      }
   }

   struct sigaction *old_act = NULL;
   if (sig == SIGSEGV) old_act = &g_old_sigsegv;
   else if (sig == SIGABRT) old_act = &g_old_sigabrt;
   else if (sig == SIGBUS) old_act = &g_old_sigbus;
   else if (sig == SIGTRAP) old_act = &g_old_sigtrap;

   if (old_act) {
      if ((old_act->sa_flags & SA_SIGINFO) && old_act->sa_sigaction) {
         old_act->sa_sigaction(sig, info, ucontext);
         return;
      } else if (old_act->sa_handler != SIG_DFL && old_act->sa_handler != SIG_IGN && old_act->sa_handler != NULL) {
         old_act->sa_handler(sig);
         return;
      }
   }
   signal(sig, SIG_DFL);
   raise(sig);
}

static void
install_crash_handlers(void)
{
   struct sigaction sa;
   memset(&sa, 0, sizeof(sa));
   sa.sa_sigaction = panvk_crash_signal_handler;
   sigemptyset(&sa.sa_mask);
   sa.sa_flags = SA_SIGINFO | SA_ONSTACK;
   sigaction(SIGSEGV, &sa, &g_old_sigsegv);
   sigaction(SIGABRT, &sa, &g_old_sigabrt);
   sigaction(SIGBUS,  &sa, &g_old_sigbus);
   sigaction(SIGTRAP, &sa, &g_old_sigtrap);
}

void
panvk_file_log_init(void)
{
   bool expected = false;
   if (!atomic_compare_exchange_strong(&g_log.initialized, &expected, true))
      return;

   if (!check_logging_enabled()) {
      atomic_store(&g_log.enabled, false);
      return;
   }

   pthread_mutex_lock(&g_log.lock);
   read_process_and_package_name();
   pid_t pid = getpid();

   struct timespec ts;
   clock_gettime(CLOCK_REALTIME, &ts);
   struct tm tm_now;
   localtime_r(&ts.tv_sec, &tm_now);
   char ts_buf[32];
   strftime(ts_buf, sizeof(ts_buf), "%Y%m%d_%H%M%S", &tm_now);

   char app_data_dir[PATH_MAX];
   snprintf(app_data_dir, sizeof(app_data_dir),
            "/sdcard/Android/data/%s/files/panvklogs", g_log.pkg_name);

   const char *candidates[] = {
      "/sdcard/Download/panvklogs",
      app_data_dir,
      "/data/local/tmp/panvklogs",
   };

   bool opened = false;
   for (size_t i = 0; i < 3; i++) {
      if (try_open_log_dir(candidates[i], ts_buf, pid)) {
         opened = true;
         break;
      }
   }
   pthread_mutex_unlock(&g_log.lock);

   if (!opened) {
      atomic_store(&g_log.enabled, false);
      ALOGE("Failed to open PanVK persistent file log in all fallback paths");
      return;
   }

   install_crash_handlers();
   ALOGI("PanVK file logger active: %s", g_log.file_path);
   panvk_logi("INIT", "PanVK file logger started (proc=%s, pkg=%s, pid=%d, path=%s)",
              g_log.proc_name, g_log.pkg_name, (int)pid, g_log.file_path);

   if (environ) {
      for (char **env = environ; *env != NULL; env++) {
         if (strncmp(*env, "PANVK_", 6) == 0 || strncmp(*env, "MESA_", 5) == 0 ||
             strncmp(*env, "PAN_", 4) == 0 || strncmp(*env, "VK_", 3) == 0) {
            panvk_logi("ENV", "%s", *env);
         }
      }
   }
}

__attribute__((constructor)) static void
panvk_file_log_ctor(void)
{
   panvk_file_log_init();
}

void
panvk_file_log_shutdown(void)
{
   pthread_mutex_lock(&g_log.lock);
   if (g_log.fd >= 0) { fsync(g_log.fd); close(g_log.fd); g_log.fd = -1; }
   if (g_log.latest_fd >= 0) { fsync(g_log.latest_fd); close(g_log.latest_fd); g_log.latest_fd = -1; }
   pthread_mutex_unlock(&g_log.lock);
}

bool panvk_file_log_is_enabled(void) { return atomic_load(&g_log.enabled) && g_log.fd >= 0; }
const char *panvk_file_log_get_active_path(void) { return g_log.file_path; }

void
panvk_file_log_write(enum panvk_log_level level, const char *subsys, const char *fmt, ...)
{
   if (!atomic_load(&g_log.enabled))
      return;
   if (!atomic_load(&g_log.initialized))
      panvk_file_log_init();
   if (g_log.fd < 0)
      return;

   static const char *lvl_tags[] = { "D", "I", "W", "E", "F" };
   const char *lvl = (level >= PANVK_LOG_DEBUG && level <= PANVK_LOG_FATAL) ? lvl_tags[level] : "I";

   struct timespec ts;
   clock_gettime(CLOCK_REALTIME, &ts);
   struct tm tm_now;
   localtime_r(&ts.tv_sec, &tm_now);

   char line[2048];
   int hdr_len = snprintf(line, sizeof(line),
                          "%04d-%02d-%02d %02d:%02d:%02d.%03ld %d %d %s [%s] ",
                          tm_now.tm_year + 1900, tm_now.tm_mon + 1, tm_now.tm_mday,
                          tm_now.tm_hour, tm_now.tm_min, tm_now.tm_sec,
                          ts.tv_nsec / 1000000L, (int)getpid(), (int)get_tid_fast(),
                          lvl, subsys ? subsys : "PANVK");
   if (hdr_len < 0)
      return;

   size_t pos = (size_t)hdr_len < sizeof(line) ? (size_t)hdr_len : sizeof(line) - 1;
   va_list ap;
   va_start(ap, fmt);
   int msg_len = vsnprintf(line + pos, sizeof(line) - pos, fmt, ap);
   va_end(ap);

   if (msg_len > 0) {
      size_t added = (size_t)msg_len;
      pos = (pos + added >= sizeof(line) - 2) ? (sizeof(line) - 2) : (pos + added);
   }
   if (pos == 0 || line[pos - 1] != '\n')
      line[pos++] = '\n';
   line[pos] = '\0';

   pthread_mutex_lock(&g_log.lock);
   write_all_unbuffered(g_log.fd, line, pos);
   if (g_log.latest_fd >= 0)
      write_all_unbuffered(g_log.latest_fd, line, pos);
   if (level >= PANVK_LOG_ERROR) {
      fsync(g_log.fd);
      if (g_log.latest_fd >= 0)
         fsync(g_log.latest_fd);
   }
   pthread_mutex_unlock(&g_log.lock);
}
'''

def write_file(rel: str, content: str):
    p = MESA / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    print(f"[OK] Wrote {p}")

def patch_file(rel: str, fn):
    p = MESA / rel
    if not p.exists():
        print(f"[WARN] Skipping missing file {p}")
        return
    orig = p.read_text(encoding="utf-8")
    updated = fn(orig)
    if updated != orig:
        p.write_text(updated, encoding="utf-8")
        print(f"[OK] Patched {p}")
    else:
        print(f"[INFO] No change needed in {p}")

def main():
    if not MESA.exists():
        print("ERROR: work/mesa not found", file=sys.stderr)
        sys.exit(1)

    # 1. Install persistent file logger and register in meson.build
    write_file("src/panfrost/vulkan/panvk_file_log.h", FILE_LOG_H)
    write_file("src/panfrost/vulkan/panvk_file_log.c", FILE_LOG_C)

    def add_to_meson(src: str) -> str:
        if "panvk_file_log.c" in src:
            return src
        return src.replace("'panvk_device.c',", "'panvk_device.c',\n  'panvk_file_log.c',\n  'panvk_file_log.h',", 1)

    patch_file("src/panfrost/vulkan/meson.build", add_to_meson)

    # 2. Fix [P0A-V19-FULLPLANE] SELinux IMapper failure (-95 / -EOPNOTSUPP) across u_gralloc
    for p in (MESA / "src/util/u_gralloc").rglob("*"):
        if p.is_file() and p.suffix in {".c", ".cpp", ".h"}:
            txt = p.read_text(encoding="utf-8", errors="ignore")
            if "P0A-V19-FULLPLANE" in txt:
                rel = str(p.relative_to(MESA))
                def fix_gralloc(s: str) -> str:
                    if "panvk_selinux_fallback_layout" in s:
                        return s
                    helper = r'''
#include <android/hardware_buffer.h>
#include <cutils/native_handle.h>
#include <drm/drm_fourcc.h>

static int
panvk_selinux_fallback_layout(const struct u_gralloc_buffer_handle *hnd,
                              struct u_gralloc_buffer_basic_info *out)
{
   if (!hnd || !hnd->handle || !out)
      return -EINVAL;
   const native_handle_t *nh = hnd->handle;
   if (nh->numFds < 1)
      return -EINVAL;
   AHardwareBuffer_Desc desc = {0};
   if (hnd->ahb) {
      AHardwareBuffer_describe(hnd->ahb, &desc);
   } else {
      desc.width = hnd->width;
      desc.height = hnd->height;
      desc.format = hnd->hal_format;
      desc.stride = hnd->stride ? hnd->stride : hnd->width;
   }
   if (desc.width == 0 || desc.height == 0)
      return -EINVAL;
   uint32_t bpp = (desc.format == 4) ? 2u : (desc.format == 0x16 ? 8u : 4u);
   uint32_t fourcc = DRM_FORMAT_ABGR8888;
   if (desc.format == 2) fourcc = DRM_FORMAT_XBGR8888;
   else if (desc.format == 4) fourcc = DRM_FORMAT_RGB565;
   else if (desc.format == 5) fourcc = DRM_FORMAT_ARGB8888;
   else if (desc.format == 0x2b) fourcc = DRM_FORMAT_ABGR2101010;
   uint32_t px_stride = desc.stride >= desc.width ? desc.stride : ((desc.width + 15u) & ~15u);
   memset(out, 0, sizeof(*out));
   out->drm_fourcc = fourcc;
   out->num_planes = 1;
   out->fds[0] = nh->data[0];
   out->strides[0] = px_stride * bpp;
   out->offsets[0] = 0;
   out->modifier = DRM_FORMAT_MOD_LINEAR;
   mesa_logi("[P0A-V19-FULLPLANE] SELinux fallback layout: %ux%u fmt=0x%x stride=%u mod=LINEAR",
             desc.width, desc.height, desc.format, out->strides[0]);
   return 0;
}
'''
                    s = helper + "\n" + s
                    s = re.sub(
                        r'mesa_loge\([^\)]*P0A-V19-FULLPLANE[^\)]*\);\s*return\s+([^;]+);',
                        r'if (panvk_selinux_fallback_layout(hnd, out) == 0) return 0;\n      mesa_loge("[P0A-V19-FULLPLANE] fallback failed");\n      return \1;',
                        s
                    )
                    return s
                patch_file(rel, fix_gralloc)

    # 3. Expand push descriptor capacity (fix 3680-byte heap OOB on 32 combined image samplers)
    def fix_push_hdr(s: str) -> str:
        return re.sub(
            r'struct panvk_descriptor descriptors\[MAX_PUSH_DESCRIPTORS\];',
            'struct panvk_descriptor descriptors[MAX_PUSH_DESCRIPTORS * 4];',
            s
        )
    patch_file("src/panfrost/vulkan/panvk_descriptor_set.h", fix_push_hdr)

    # 4. Reference-count nested vkMapMemory (compat.nested_map)
    def fix_mem_hdr(s: str) -> str:
        if "map_count" in s:
            return s
        return s.replace(
            "struct pan_kmod_bo *bo;",
            "struct pan_kmod_bo *bo;\n   void *host_ptr;\n   uint32_t map_count;",
            1
        )
    patch_file("src/panfrost/vulkan/panvk_device_memory.h", fix_mem_hdr)

    def fix_mem_src(s: str) -> str:
        if "panvk_file_log.h" not in s:
            s = '#include "panvk_file_log.h"\n' + s
        if "mem->map_count > 0" in s:
            return s
        s = re.sub(
            r'(void \*cpu = pan_kmod_bo_mmap\([^;]+\);)',
            r'''if (mem->map_count > 0 && mem->host_ptr != NULL) {
      mem->map_count++;
      *ppData = (uint8_t *)mem->host_ptr + pMemoryMapInfo->offset;
      return VK_SUCCESS;
   }
   \1''',
            s,
            count=1
        )
        s = s.replace(
            "*ppData = (uint8_t *)cpu + pMemoryMapInfo->offset;",
            "mem->host_ptr = cpu;\n   mem->map_count = 1;\n   *ppData = (uint8_t *)cpu + pMemoryMapInfo->offset;",
            1
        )
        s = s.replace(
          "pan_kmod_bo_munmap(mem->bo, mem->host_ptr, pan_kmod_bo_size(mem->bo));",
            "if (mem->map_count > 0 && --mem->map_count == 0 && mem->host_ptr != NULL) {\n      pan_kmod_bo_munmap(mem->bo, mem->host_ptr, pan_kmod_bo_size(mem->bo));\n      mem->host_ptr = NULL;\n   }",
            1
        )
        return s
    patch_file("src/panfrost/vulkan/panvk_device_memory.c", fix_mem_src)

    # 5. Keep helper lanes alive across TLS spills when derivatives are present
    def fix_spill(s: str) -> str:
        if "no_early_helper_kill" in s or "bi_lower_spill" not in s:
            return s
        return re.sub(
            r'(bi_lower_spill\(bi_context \*ctx\)\s*\{)',
            r'\1\n   if (ctx->stage == MESA_SHADER_FRAGMENT)\n      ctx->inputs->no_early_helper_kill = true;',
            s,
            count=1
        )
    patch_file("src/panfrost/compiler/bi_lower_spill.c", fix_spill)

    print("[DONE] All Mali-G77 fixes and file logger injected.")

if __name__ == "__main__":
    main()
  
