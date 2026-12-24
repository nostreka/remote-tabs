// SPDX-License-Identifier: MPL-2.0
// The EGL driver that Firefox finds instead of Mesa. It locks its process and
// only then loads Mesa, which compiles the shaders of web pages. There is no
// other way to Mesa, so a process that cannot be locked gets no WebGL.
//
// Landlock takes away files, TCP, signals and tracing. Seccomp allows only the
// system calls that drawing needs. Both must reach threads that already run,
// which Landlock can do since ABI 8 (Linux 7.0).
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

#define COUNT(array) (sizeof(array) / sizeof *(array))

// Older kernel headers lack these.
enum { CREATE_RULESET = 444, ADD_RULE, RESTRICT_SELF };
enum { ABI = 8, VERSION = 1, PATH_BENEATH = 1, ALL_THREADS = 1 << 3 };
enum { READ_FILE = 1 << 2, READ_DIR = 1 << 3, EVERY_FILE_RIGHT = (1 << 16) - 1, NAMED_SOCKETS = 1 << 16 };
struct ruleset { uint64_t files, tcp, scopes; };
struct __attribute__((packed)) rule { uint64_t allowed; int32_t parent; };

static void allow(int rules, const char *path) {
  struct rule rule = { READ_FILE, open(path, O_PATH | O_CLOEXEC) };
  struct stat info;
  if (rule.parent < 0) return;  // What is missing here stays out of reach.
  if (!fstat(rule.parent, &info)) {
    if (S_ISDIR(info.st_mode)) rule.allowed |= READ_DIR;
    syscall(ADD_RULE, rules, PATH_BENEATH, &rule, 0);
  }
  close(rule.parent);
}

static int lock_files(void) {
  long abi = syscall(CREATE_RULESET, NULL, 0, VERSION);
  if (abi < ABI) return 0;
  // Name every right, then allow only reading what Mesa and the fonts need.
  struct ruleset all = { EVERY_FILE_RIGHT | (abi > 8 ? NAMED_SOCKETS : 0), 3, 3 };
  int rules = syscall(CREATE_RULESET, &all, sizeof all, 0);
  if (rules < 0) return 0;
  static const char *const paths[] = {
    "/usr/lib", "/usr/lib64", "/lib", "/lib64", "/etc/ld.so.cache",
    "/usr/share/fonts", "/usr/local/share/fonts", "/usr/share/drirc.d",
    "/sys/devices/system/cpu", "/dev/null", "/dev/urandom",
  };
  for (size_t i = 0; i < COUNT(paths); i++) allow(rules, paths[i]);
  // Firefox brings a font of its own.
  char own[PATH_MAX];
  ssize_t size = readlink("/proc/self/exe", own, sizeof own - 8);
  if (size > 0) {
    own[size] = 0;
    strcpy(strrchr(own, '/'), "/fonts");
    allow(rules, own);
  }
  int done = !syscall(RESTRICT_SELF, rules, ALL_THREADS);
  close(rules);
  return done;
}

// The last one of Linux 7.0, rseq_slice_yield. Newer ones do not exist here.
enum { LAST_CALL = 471 };

// A trace of WebGL pages, maps and 3D scenes used 40 of these. The others do as
// little and serve another C library, Mesa or LLVM. The most frequent are first.
static const int allowed[] = {
  SYS_futex, SYS_recvmsg, SYS_mmap, SYS_madvise, SYS_gettid, SYS_epoll_wait, SYS_munmap, SYS_getpid,
  SYS_sendmsg, SYS_close, SYS_mprotect, SYS_poll, SYS_read, SYS_write,
  // Memory. Landlock keeps mmap() to files it may read.
  SYS_mremap, SYS_brk, SYS_mincore, SYS_msync, SYS_mlock, SYS_munlock, SYS_memfd_create, SYS_membarrier,
  453 /* map_shadow_stack */, 462 /* mseal */, SYS_get_mempolicy, SYS_set_mempolicy,
  // Threads and their end.
  449 /* futex_waitv */, 454 /* futex_wake */, 455 /* futex_wait */, 456 /* futex_requeue */,
  SYS_set_robust_list, SYS_rseq, SYS_set_tid_address, SYS_arch_prctl, SYS_sched_yield, SYS_getcpu,
  SYS_sched_getaffinity, SYS_sched_get_priority_min, SYS_sched_get_priority_max,
  SYS_exit, SYS_exit_group, SYS_restart_syscall,
  // Signals it gets.
  SYS_rt_sigaction, SYS_rt_sigprocmask, SYS_rt_sigreturn, SYS_rt_sigpending, SYS_rt_sigtimedwait, SYS_sigaltstack,
  // Time.
  SYS_clock_gettime, SYS_clock_getres, SYS_clock_nanosleep, SYS_nanosleep, SYS_gettimeofday, SYS_time, SYS_times,
  SYS_timerfd_create, SYS_timerfd_settime, SYS_timerfd_gettime,
  // Files. Landlock decides which can be opened, and only for reading.
  SYS_open, SYS_openat, SYS_stat, SYS_lstat, SYS_fstat, SYS_newfstatat, SYS_statx, SYS_statfs, SYS_fstatfs,
  SYS_access, SYS_faccessat, SYS_faccessat2, SYS_readlink, SYS_readlinkat, SYS_getdents64, SYS_getcwd,
  SYS_lseek, SYS_pread64, SYS_pwrite64, SYS_readv, SYS_writev, SYS_fadvise64, SYS_ftruncate, SYS_fallocate,
  SYS_dup, SYS_dup2, SYS_dup3, SYS_close_range,
  // Waiting and talking on what is open.
  SYS_ppoll, SYS_select, SYS_pselect6, SYS_epoll_create, SYS_epoll_create1, SYS_epoll_ctl, SYS_epoll_pwait,
  SYS_epoll_pwait2, SYS_eventfd2, SYS_pipe, SYS_pipe2,
  SYS_sendto, SYS_recvfrom, SYS_getsockopt, SYS_getsockname, SYS_getpeername, SYS_shutdown,
  // What it is and where it runs.
  SYS_getrandom, SYS_uname, SYS_sysinfo, SYS_getrusage, SYS_getrlimit, SYS_getppid,
  SYS_getuid, SYS_geteuid, SYS_getgid, SYS_getegid, SYS_getresuid, SYS_getresgid, SYS_getgroups,
};

#ifndef STEPS
#define STEPS 512  // The kernel takes up to 4096.
#endif
struct program { unsigned short size; int full; struct sock_filter steps[STEPS]; };

static void add(struct program *p, uint16_t code, uint32_t value, uint8_t yes, uint8_t no) {
  if (p->size == COUNT(p->steps)) p->full = 1;
  else p->steps[p->size++] = (struct sock_filter){ code, yes, no, value };
}
static void load(struct program *p, size_t field) { add(p, BPF_LD | BPF_W | BPF_ABS, field, 0, 0); }
static void answer(struct program *p, uint32_t value) { add(p, BPF_RET | BPF_K, value, 0, 0); }
static void skip_unless(struct program *p, uint16_t test, uint32_t value, uint8_t steps) {
  add(p, BPF_JMP | test | BPF_K, value, 0, steps);
}

static const uint32_t REFUSED = SECCOMP_RET_ERRNO | EPERM, UNKNOWN = SECCOMP_RET_ERRNO | ENOSYS;

// Allow a call only if the masked argument has one of these values. The kernel
// reads just the lower half of all arguments that are checked here.
static void allow_with(struct program *p, int call, int argument, uint32_t mask, const uint32_t *values, int count) {
  skip_unless(p, BPF_JEQ, call, 2 * count + 3);
  load(p, offsetof(struct seccomp_data, args[argument]));
  add(p, BPF_ALU | BPF_AND | BPF_K, mask, 0, 0);
  for (int i = 0; i < count; i++) {
    skip_unless(p, BPF_JEQ, values[i], 1);
    answer(p, SECCOMP_RET_ALLOW);
  }
  answer(p, REFUSED);
}
// Refuse a call unless this argument has this value. Go on with it otherwise.
static void require(struct program *p, int call, int argument, uint32_t value) {
  skip_unless(p, BPF_JEQ, call, 4);
  load(p, offsetof(struct seccomp_data, args[argument]));
  add(p, BPF_JMP | BPF_JEQ | BPF_K, value, 1, 0);
  answer(p, REFUSED);
  load(p, offsetof(struct seccomp_data, nr));
}
#define ALLOW_WITH(p, call, argument, mask, ...) \
  allow_with(p, call, argument, mask, (const uint32_t[]){ __VA_ARGS__ }, COUNT(((const uint32_t[]){ __VA_ARGS__ })))

static int lock_calls(void) {
  struct program program = { 0 }, *p = &program;
  const uint32_t any = ~0u, self = getpid();
  load(p, offsetof(struct seccomp_data, arch));
  // The 32-bit calls have other numbers.
  add(p, BPF_JMP | BPF_JEQ | BPF_K, AUDIT_ARCH_X86_64, 1, 0);
  answer(p, SECCOMP_RET_KILL_PROCESS);
  load(p, offsetof(struct seccomp_data, nr));
  // Also the x32 numbers of the same calls.
  skip_unless(p, BPF_JGT, LAST_CALL, 1);
  answer(p, UNKNOWN);
  for (size_t i = 0; i < COUNT(allowed); i++) {
    skip_unless(p, BPF_JEQ, allowed[i], 1);
    answer(p, SECCOMP_RET_ALLOW);
  }
  // Threads as pthread_create() makes them, and no processes. A filter cannot
  // see the flags of clone3(). glibc then falls back to clone().
  skip_unless(p, BPF_JEQ, SYS_clone3, 1);
  answer(p, UNKNOWN);
  ALLOW_WITH(p, SYS_clone, 0, any, CLONE_VM | CLONE_FS | CLONE_FILES | CLONE_SIGHAND | CLONE_THREAD |
             CLONE_SYSVSEM | CLONE_SETTLS | CLONE_PARENT_SETTID | CLONE_CHILD_CLEARTID);
  // Only itself.
  ALLOW_WITH(p, SYS_kill, 0, any, self);
  ALLOW_WITH(p, SYS_tgkill, 0, any, self);
  ALLOW_WITH(p, SYS_prlimit64, 0, any, 0, self);
  require(p, SYS_getpriority, 0, PRIO_PROCESS);
  ALLOW_WITH(p, SYS_getpriority, 1, any, 0, self);
  ALLOW_WITH(p, SYS_sched_getscheduler, 0, any, 0, self);
  ALLOW_WITH(p, SYS_sched_getparam, 0, any, 0, self);
  ALLOW_WITH(p, SYS_sched_getattr, 0, any, 0, self);
  ALLOW_WITH(p, SYS_prctl, 0, any, PR_SET_NAME, PR_GET_NAME, 0x53564d41 /* PR_SET_VMA */, PR_CAPBSET_READ,
             PR_GET_DUMPABLE, PR_GET_SECCOMP, PR_GET_NO_NEW_PRIVS);
  ALLOW_WITH(p, SYS_fcntl, 1, any, F_GETFD, F_SETFD, F_GETFL, F_SETFL, F_DUPFD, F_DUPFD_CLOEXEC,
             1033 /* F_ADD_SEALS */, 1034 /* F_GET_SEALS */, F_GETPIPE_SZ);
  ALLOW_WITH(p, SYS_ioctl, 1, any, TCGETS, FIONREAD, FIONBIO, FIOCLEX);
  // One end of a datagram pair could send to any other socket by its name. The
  // other kinds of AF_UNIX only reach their own other end.
  require(p, SYS_socketpair, 0, AF_UNIX);
  ALLOW_WITH(p, SYS_socketpair, 1, (uint32_t)~(SOCK_NONBLOCK | SOCK_CLOEXEC), SOCK_STREAM, SOCK_SEQPACKET);
  answer(p, REFUSED);
  if (p->full) return 0;
  struct sock_fprog filter = { p->size, p->steps };
  return !syscall(SYS_seccomp, SECCOMP_SET_MODE_FILTER, SECCOMP_FILTER_FLAG_TSYNC, &filter);
}

static int is_locked(const char *secret) {
  int file = open(secret, O_RDONLY | O_CLOEXEC), files = file < 0 && errno == EACCES;
  int link = socket(AF_INET, SOCK_STREAM, 0), calls = link < 0 && errno == EPERM;
  if (file >= 0) close(file);
  if (link >= 0) close(link);
  return files && calls;
}

// Lock every thread of this process for good. Then try the lock.
static int confine(const char *secret) {
  return !prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) && lock_files() && lock_calls() && is_locked(secret);
}

// Whether this system can do it, tried in a short-lived child.
int can_confine(const char *secret) {
  int status = 0;
  pid_t child = fork();
  if (!child) _exit(confine(secret) ? 42 : 1);
  if (child < 0) return 0;
  while (waitpid(child, &status, 0) < 0)
    if (errno != EINTR) return 0;
  return WIFEXITED(status) && WEXITSTATUS(status) == 42;
}

// Mesa has no business in any other process of Firefox.
static int is_gpu_process(void) {
  char line[65536];
  int fd = open("/proc/self/cmdline", O_RDONLY | O_CLOEXEC);
  ssize_t size = fd < 0 ? 0 : read(fd, line, sizeof line);
  if (fd >= 0) close(fd);
  while (size > 0 && (!line[size - 1] || line[size - 1] == ' ')) size--;
  return size > 4 && !memcmp(line + size - 3, "gpu", 3) && (!line[size - 4] || line[size - 4] == ' ');
}

static unsigned start_mesa(uint32_t version, const void *exports, void *vendor, void *imports) {
  void *mesa = dlopen("libEGL_mesa.so.0", RTLD_LAZY | RTLD_LOCAL);
  unsigned (*entry)(uint32_t, const void *, void *, void *) = NULL;
  if (mesa) *(void **)&entry = dlsym(mesa, "__egl_Main");
  return entry ? entry(version, exports, vendor, imports) : 0;
}

// Set once this process has been locked here. Firefox can let EGL go and load
// it again, so this library has to stay with its answer.
static int locked;

static int stay(void) {
  Dl_info own;
  return dladdr(&locked, &own) && dlopen(own.dli_fname, RTLD_LAZY | RTLD_NOLOAD | RTLD_NODELETE);
}

static unsigned start(uint32_t version, const void *exports, void *vendor, void *imports) {
  if (locked) return start_mesa(version, exports, vendor, imports);
  const char *home = getenv("HOME");
  char path[PATH_MAX];
  if (!home || snprintf(path, sizeof path, "%s/webgl", home) >= (int)sizeof path) return 0;
  // Tell the service how it ends: empty while it lasts, then 1 or 0, and no
  // file at all if even that fails. The lock leaves no way to open the file
  // again, and it is closed before a page draws.
  int result = open(path, O_WRONLY | O_TRUNC | O_CLOEXEC);
  if (result < 0) {
    unlink(path);
    return 0;
  }
  locked = is_gpu_process() && stay() && confine(home);
  unsigned works = locked && start_mesa(version, exports, vendor, imports);
  if (write(result, works ? "1" : "0", 1) != 1) works = 0;
  close(result);
  return works;
}

// libglvnd calls this in the process that wants EGL.
__attribute__((visibility("default")))
unsigned __egl_Main(uint32_t version, const void *exports, void *vendor, void *imports) {
  static pthread_mutex_t one = PTHREAD_MUTEX_INITIALIZER;
  pthread_mutex_lock(&one);
  unsigned works = start(version, exports, vendor, imports);
  pthread_mutex_unlock(&one);
  return works;
}
