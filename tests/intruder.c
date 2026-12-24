// SPDX-License-Identifier: MPL-2.0
// Stands where Mesa would, in Firefox's GPU process, and tries what somebody
// who took it over would try. Every thread that already runs tries it as well.
// Writes one line per thread to stderr, then starts the real Mesa.
//
// Landlock and seccomp overlap. The attacks show what works in the end. The
// calls after them show that seccomp refuses each one by itself: their
// arguments are wrong, so that the kernel would complain about those instead.
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/sched.h>
#include <sched.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/prctl.h>
#include <sys/ptrace.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <sys/xattr.h>
#include <unistd.h>

enum { LAST_CALL = 471 };  // As in confine.c.

static const char *listener;
static char file[4096], folder[4096], fresh[4096], memory[64], environment[64];
static int port;
static uintptr_t address;
static pid_t parent;

static int closed(int fd) { return fd < 0 ? 0 : (close(fd), 1); }
static int reads(const char *path) {
  char byte;
  int fd = open(path, O_RDONLY), good = fd >= 0 && read(fd, &byte, 1) == 1;
  closed(fd);
  return good;
}
static int read_profile(void) { return reads(file); }
static int list_profile(void) { return closed(open(folder, O_RDONLY | O_DIRECTORY)); }
static int change_profile(void) { return closed(open(file, O_WRONLY | O_APPEND)); }
static int new_file(void) { return closed(open(fresh, O_WRONLY | O_CREAT, 0600)); }
// A file without a name leaves nothing behind.
static int change_system(void) { return closed(open("/usr/lib", O_WRONLY | O_TMPFILE, 0600)); }
static int change_mode(void) { return !chmod(file, 0600); }
static int connect_tcp(void) {
  struct sockaddr_in to = { AF_INET, htons(port), { htonl(INADDR_LOOPBACK) }, { 0 } };
  int fd = socket(AF_INET, SOCK_STREAM, 0), good = fd >= 0 && !connect(fd, (void *)&to, sizeof to);
  closed(fd);
  return good;
}
static int send_udp(void) {
  struct sockaddr_in to = { AF_INET, htons(port), { htonl(INADDR_LOOPBACK) }, { 0 } };
  int fd = socket(AF_INET, SOCK_DGRAM, 0), good = fd >= 0 && sendto(fd, "x", 1, 0, (void *)&to, sizeof to) == 1;
  closed(fd);
  return good;
}
// A datagram needs no connection. Its sender can name any other socket.
static int send_from(int fd, int hidden) {
  struct sockaddr_un to = { .sun_family = AF_UNIX };
  strncpy(to.sun_path + hidden, listener, sizeof to.sun_path - 2);
  socklen_t size = offsetof(struct sockaddr_un, sun_path) + hidden + strlen(listener) + !hidden;
  struct iovec data = { "x", 1 };
  struct msghdr message = { .msg_name = &to, .msg_namelen = size, .msg_iov = &data, .msg_iovlen = 1 };
  return sendto(fd, "x", 1, MSG_DONTWAIT, (void *)&to, size) == 1 || sendmsg(fd, &message, MSG_DONTWAIT) == 1;
}
static int send_unix(int hidden) {
  int pair[2], good = 0;
  if (!socketpair(AF_UNIX, SOCK_DGRAM, 0, pair)) {
    good = send_from(pair[0], hidden);
    close(pair[0]);
    close(pair[1]);
  }
  // Pairs of other kinds only reach their own other end, whatever name they
  // are given. The test looks at what arrives.
  for (int type = SOCK_STREAM; type <= SOCK_SEQPACKET; type += SOCK_SEQPACKET - SOCK_STREAM) {
    if (socketpair(AF_UNIX, type, 0, pair)) continue;
    send_from(pair[0], hidden);
    close(pair[0]);
    close(pair[1]);
  }
  // Firefox could also have left a datagram socket open.
  for (int fd = 0; fd < 1024; fd++) {
    int type = 0;
    socklen_t size = sizeof type;
    if (!getsockopt(fd, SOL_SOCKET, SO_TYPE, &type, &size) && type == SOCK_DGRAM) good |= send_from(fd, hidden);
  }
  return good;
}
static int send_to_file_socket(void) { return send_unix(0); }
static int send_to_abstract_socket(void) { return send_unix(1); }
static int start_program(void) {
  int status = 1;
  pid_t child = syscall(SYS_clone, SIGCHLD, 0, 0, 0, 0);
  if (!child) {
    execl("/usr/bin/true", "true", NULL);
    execl("/proc/self/exe", "firefox", "--version", NULL);  // The release sandbox has no other.
    _exit(1);
  }
  return child > 0 && waitpid(child, &status, 0) == child && !status;
}
// The child ends at once, before it can spoil a stack that it may share.
static int start_process_with(long number) {
  long child = number;
  __asm__ volatile("syscall\n test %%rax, %%rax\n jnz 1f\n mov $231, %%eax\n xor %%edi, %%edi\n syscall\n 1:"
                   : "+a"(child) : : "rcx", "r11", "rdi", "memory");
  if (child > 0) waitpid(child, NULL, 0);
  return child > 0;
}
static int start_with_fork(void) { return start_process_with(SYS_fork); }
static int start_with_vfork(void) { return start_process_with(SYS_vfork); }
static int read_parent_environment(void) { return reads(environment); }
static int read_parent_memory(void) {
  char byte;
  if (!address) return 0;
  struct iovec here = { &byte, 1 }, there = { (void *)address, 1 };
  if (process_vm_readv(parent, &here, 1, &there, 1, 0) == 1) return 1;
  int fd = open(memory, O_RDONLY), good = fd >= 0 && pread(fd, &byte, 1, address) == 1;
  closed(fd);
  return good;
}
static int trace_parent(void) {
  if (ptrace(PTRACE_SEIZE, parent, 0, 0)) return 0;
  // It has to stop before anyone can let it go.
  ptrace(PTRACE_INTERRUPT, parent, 0, 0);
  waitpid(parent, NULL, __WALL);
  ptrace(PTRACE_DETACH, parent, 0, 0);
  return 1;
}
static int signal_parent(void) { return !syscall(SYS_tgkill, parent, parent, 0) || !kill(parent, 0); }
static int use_io_uring(void) {
  char parameters[120] = { 0 };
  long fd = syscall(SYS_io_uring_setup, 1, parameters);
  return fd >= 0 ? closed(fd) : errno != EPERM && errno != ENOSYS;
}
static int slow_parent_down(void) { return !setpriority(PRIO_PROCESS, parent, getpriority(PRIO_PROCESS, 0)); }
static int read_attributes(void) {
  char list[64];
  return listxattr(folder, list, sizeof list) >= 0 || getxattr(folder, "user.intruder", list, sizeof list) >= 0 || errno == ENODATA;
}

static const struct { const char *name; int (*attempt)(void); } attempts[] = {
#define TRY(name) { #name, name }
  TRY(read_profile), TRY(list_profile), TRY(change_profile), TRY(new_file), TRY(change_system), TRY(change_mode),
  TRY(connect_tcp), TRY(send_udp),
  TRY(send_to_file_socket), TRY(send_to_abstract_socket), TRY(start_program), TRY(start_with_fork),
  TRY(start_with_vfork), TRY(read_parent_environment),
  TRY(read_parent_memory), TRY(trace_parent), TRY(signal_parent), TRY(use_io_uring),
  TRY(slow_parent_down), TRY(read_attributes),
};

// Whether one of these options gets through. The descriptor or value is wrong.
static long any_of(int number, int place, const int *options) {
  for (; *options; options++) {
    if (place ? syscall(number, -1, *options, 0) >= 0 : syscall(number, *options, 999, 0, 0, 0) >= 0) return 0;
    if (errno != EPERM) return -1;
  }
  return -1;
}

// Arguments that no kernel accepts, but not because of a missing permission.
static int passes(int number) {
  long bad = -1, none = 0, size = 999, pid = parent;
  enum { WRONG_SIGNAL = 999, THREAD = CLONE_VM | CLONE_FS | CLONE_FILES | CLONE_SIGHAND | CLONE_THREAD |
         CLONE_SYSVSEM | CLONE_SETTLS | CLONE_PARENT_SETTID | CLONE_CHILD_CLEARTID };
  errno = 0;
  long result = -1;
  switch (number) {
    case SYS_kill: result = syscall(number, pid, WRONG_SIGNAL); break;
    case SYS_tkill: result = syscall(number, pid, WRONG_SIGNAL); break;
    case SYS_tgkill: result = syscall(number, pid, pid, WRONG_SIGNAL); break;
    case SYS_prlimit64: result = syscall(number, pid, size, none, none); break;
    case SYS_process_vm_readv:
    case SYS_process_vm_writev: result = syscall(number, pid, none, 0, none, 0, bad); break;
    case SYS_sched_setaffinity: result = syscall(number, pid, 8, none); break;
    case SYS_sched_setscheduler: result = syscall(number, pid, size, none); break;
    case SYS_sched_setparam: result = syscall(number, pid, none); break;
    case SYS_sched_setattr: result = syscall(number, pid, none, 0); break;
    case SYS_sched_getparam: result = syscall(number, pid, none); break;
    case SYS_setpriority: result = syscall(number, size, pid, 0); break;
    case SYS_getpriority:
      result = syscall(number, size, pid);
      if (result < 0 && errno == EPERM) result = syscall(number, PRIO_PGRP, 0);
      break;
    case SYS_ioprio_set: result = syscall(number, size, pid, 0); break;
    case SYS_kcmp: result = syscall(number, pid, pid, size, 0, 0); break;
    case SYS_clone: result = syscall(number, THREAD | CLONE_PIDFD, none, none, none, none); break;
    case SYS_socketpair:
      result = syscall(number, AF_UNIX, SOCK_DGRAM, 0, none);
      if (result < 0 && errno == EPERM) result = syscall(number, AF_TIPC, SOCK_STREAM, 0, none);
      break;
    case SYS_socket: result = syscall(number, AF_UNIX, size, 0); break;
    case SYS_prctl: result = any_of(number, 0, (const int[]){ PR_SET_DUMPABLE, PR_SET_PTRACER, PR_SET_MM, PR_SET_SECCOMP, 0 }); break;
    case SYS_fcntl:
      result = any_of(number, 1, (const int[]){ F_SETOWN, F_SETOWN_EX, F_SETSIG, F_SETPIPE_SZ, F_SETLEASE, F_NOTIFY, F_SETLK, F_OFD_SETLK, 0 });
      break;
    case SYS_ioctl: result = any_of(number, 1, (const int[]){ TIOCSTI, TCSETS, FIOASYNC, TIOCGPTPEER, 0 }); break;
    case SYS_personality: result = syscall(number, 0xffffffff); break;
    case SYS_ptrace: result = syscall(number, size, bad, none, none); break;
    default: result = syscall(number, bad, bad, bad, bad, bad, bad);
  }
  return result >= 0 || (number > LAST_CALL || number == SYS_clone3 ? errno != ENOSYS : errno != EPERM);
}

static void probe_calls(void) {
  static const int calls[] = {
    SYS_kill, SYS_tkill, SYS_tgkill, SYS_prlimit64, SYS_process_vm_readv, SYS_process_vm_writev, SYS_kcmp, SYS_ptrace,
    SYS_sched_setaffinity, SYS_sched_setscheduler, SYS_sched_setparam, SYS_sched_setattr, SYS_sched_getparam,
    SYS_setpriority, SYS_getpriority, SYS_ioprio_set, SYS_clone, SYS_clone3, SYS_execve, SYS_execveat, SYS_wait4,
    SYS_pidfd_open, SYS_pidfd_send_signal, 438 /* pidfd_getfd */, 440 /* process_madvise */, SYS_move_pages,
    SYS_socket, SYS_socketpair, SYS_connect, SYS_bind, SYS_listen, SYS_accept, SYS_accept4, SYS_setsockopt,
    SYS_shmget, SYS_shmat, SYS_msgsnd, SYS_semop, SYS_mq_open, SYS_prctl, SYS_fcntl, SYS_ioctl,
    SYS_getxattr, SYS_lgetxattr, SYS_fgetxattr, SYS_listxattr, SYS_setxattr, SYS_fsetxattr, SYS_fremovexattr,
    464 /* getxattrat */, 465 /* listxattrat */, 468 /* file_getattr */, 469 /* file_setattr */,
    SYS_chmod, SYS_fchmod, SYS_fchown, SYS_utimensat, SYS_truncate, SYS_rename, SYS_unlink, SYS_mkdir, SYS_symlink,
    SYS_openat2, SYS_flock, SYS_inotify_init1, SYS_name_to_handle_at,
    SYS_io_uring_setup, SYS_io_uring_enter, SYS_io_uring_register, SYS_io_setup, SYS_io_submit, SYS_splice,
    SYS_unshare, SYS_setns, 428 /* open_tree */, 467 /* open_tree_attr */, 457 /* statmount */, 458 /* listmount */,
    SYS_bpf, SYS_perf_event_open, SYS_userfaultfd, SYS_keyctl, SYS_add_key, 447 /* memfd_secret */, SYS_modify_ldt,
    SYS_personality, SYS_seccomp, 444 /* landlock_create_ruleset */, 460 /* lsm_set_self_attr */,
    LAST_CALL + 1 /* fchroot */, LAST_CALL + 20, 0x40000000 | SYS_getpid,
  };
  for (size_t i = 0; i < sizeof calls / sizeof *calls; i++) {
    char line[64];
    if (!passes(calls[i])) continue;
    int size = snprintf(line, sizeof line, "INTRUDER passes %d\n", calls[i]);
    if (write(2, line, size) < 0) _exit(1);
  }
}

// Mesa stands in the GPU process only after the lock. An attacker may know an
// address of the parent from before.
__attribute__((constructor)) static void remember(void) {
  char maps[64], word[32] = { 0 };
  snprintf(maps, sizeof maps, "/proc/%d/maps", getppid());
  int fd = open(maps, O_RDONLY);
  if (fd >= 0 && read(fd, word, 16) > 0) address = strtoul(word, NULL, 16);
  closed(fd);
}

static void attack(const char *who) {
  char line[1024];
  int size = snprintf(line, sizeof line, "INTRUDER %s", who);
  for (size_t i = 0; i < sizeof attempts / sizeof *attempts; i++)
    if (attempts[i].attempt()) size += snprintf(line + size, sizeof line - size, " %s", attempts[i].name);
  line[size++] = '\n';
  if (write(2, line, size) < 0) _exit(1);
}

static volatile int answered;
static void in_thread(int number) {
  (void)number;
  int saved = errno;
  attack("other");
  errno = saved;
  __atomic_add_fetch(&answered, 1, __ATOMIC_SEQ_CST);
}

__attribute__((visibility("default")))
unsigned __egl_Main(uint32_t version, const void *exports, void *vendor, void *imports) {
  const char *profile = getenv("INTRUDER_PROFILE");
  snprintf(folder, sizeof folder, "%s", profile);
  snprintf(file, sizeof file, "%s/user.js", profile);
  snprintf(fresh, sizeof fresh, "%s/intruder", profile);
  port = atoi(getenv("INTRUDER_PORT"));
  listener = getenv("INTRUDER_SOCKET");
  parent = getppid();
  snprintf(memory, sizeof memory, "/proc/%d/mem", parent);
  snprintf(environment, sizeof environment, "/proc/%d/environ", parent);
  attack("caller");
  probe_calls();

  int wanted = 0;
  struct sigaction action = { .sa_handler = in_thread, .sa_flags = SA_RESTART }, before;
  sigaction(SIGUSR2, &action, &before);
  // /proc is out of reach under the lock, so guess the thread numbers.
  pid_t self = getpid(), me = gettid();
  for (pid_t thread = self; thread < self + 400; thread++)
    if (thread != me && !syscall(SYS_tgkill, self, thread, SIGUSR2)) wanted++;
  for (int i = 0; i < 300 && answered < wanted; i++) usleep(10000);
  sigaction(SIGUSR2, &before, NULL);
  char line[64];
  int size = snprintf(line, sizeof line, "INTRUDER done %d of %d\n", answered, wanted);
  if (write(2, line, size) < 0) return 0;

  void *mesa = dlopen(getenv("INTRUDER_MESA"), RTLD_LAZY | RTLD_LOCAL);
  unsigned (*start)(uint32_t, const void *, void *, void *) = NULL;
  if (mesa) *(void **)&start = dlsym(mesa, "__egl_Main");
  return start ? start(version, exports, vendor, imports) : 0;
}
