// SPDX-License-Identifier: MPL-2.0
// One layer of the lock at a time, each in a child process. Together they would
// hide from a test that one of them has a hole.
#include "confine.c"

#include <arpa/inet.h>
#include <sys/sysmacros.h>
#include <sys/un.h>

static char inside[PATH_MAX];
static const char *in(const char *name) {
  static char path[2][PATH_MAX + 16];
  static int turn;
  turn = !turn;
  snprintf(path[turn], sizeof path[turn], "%s/%s", inside, name);
  return path[turn];
}
static int shut(int fd) { return fd < 0 ? -1 : close(fd); }
static int tcp(int (*use)(int, const struct sockaddr *, socklen_t)) {
  struct sockaddr_in to = { .sin_family = AF_INET, .sin_addr = { htonl(INADDR_LOOPBACK) } };
  int fd = socket(AF_INET, SOCK_STREAM, 0), result = use(fd, (void *)&to, sizeof to), saved = errno;
  close(fd);
  errno = saved;
  return result;
}
static int named_socket(void) {
  struct sockaddr_un to = { .sun_family = AF_UNIX };
  int fd = socket(AF_UNIX, SOCK_STREAM, 0);
  // The name has to be short, and the folder is a long one.
  if (chdir(inside)) return -1;
  strcpy(to.sun_path, "socket");
  return bind(fd, (void *)&to, sizeof to);
}
static int hidden_socket(int listener) {
  struct sockaddr_un to;
  socklen_t size = sizeof to;
  getsockname(listener, (void *)&to, &size);
  return connect(socket(AF_UNIX, SOCK_STREAM, 0), (void *)&to, size);
}

// Every right of Landlock by itself. The names of what it does not refuse go to
// out, even if something else does: only root may make devices.
static void use_files(int out, int listener) {
  int null = open("/dev/null", O_RDONLY), file = -1;
#define TRY(name, refusal, action) do { errno = 0; if ((action) >= 0 || errno != (refusal)) dprintf(out, "%s ", name); } while (0)
  TRY("write", EACCES, shut(open(in("file"), O_WRONLY)));
  TRY("read", EACCES, shut(open(in("file"), O_RDONLY)));
  TRY("list", EACCES, shut(open(inside, O_RDONLY | O_DIRECTORY)));
  TRY("truncate", EACCES, truncate(in("file"), 0));
  TRY("ioctl", EACCES, ioctl(null, TCGETS, &file));
  TRY("make directory", EACCES, mkdir(in("d"), 0700));
  TRY("make file", EACCES, mknod(in("r"), S_IFREG | 0600, 0));
  TRY("make fifo", EACCES, mknod(in("p"), S_IFIFO | 0600, 0));
  TRY("make device", EACCES, mknod(in("c"), S_IFCHR | 0600, makedev(1, 3)));
  TRY("make disk", EACCES, mknod(in("b"), S_IFBLK | 0600, makedev(7, 99)));
  TRY("make link", EACCES, symlink("x", in("s")));
  TRY("make socket", EACCES, named_socket());
  TRY("remove file", EACCES, unlink(in("old")));
  TRY("remove directory", EACCES, rmdir(in("folder")));
  TRY("move", EACCES, link(in("file"), in("other/file")));
  TRY("connect", EACCES, tcp(connect));
  TRY("bind", EACCES, tcp(bind));
  TRY("hidden socket", EPERM, hidden_socket(listener));
  TRY("signal", EPERM, kill(getppid(), 0));
  // This one does not come back if it works. The loader is a program in a
  // folder that can be read, so only the right to execute is missing.
  dprintf(out, "execute ");
  if (dup2(null, 1) >= 0) execl("/lib64/ld-linux-x86-64.so.2", "ld.so", "--version", NULL);
  if (errno == EACCES) dprintf(out, "refused ");
}

// Without the lock everything has to work, or the test shows nothing.
int files_alone(const char *folder, int out, int listener, int with_lock) {
  int status;
  strncpy(inside, folder, sizeof inside - 1);
  pid_t child = fork();
  if (!child) {
    if (with_lock && (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) || !lock_files())) _exit(1);
    use_files(out, listener);
    _exit(0);
  }
  return waitpid(child, &status, 0) == child ? status : -1;
}

// getpid() by its 32-bit number, which is writev() in the list of allowed calls.
int old_call(const char *home, int with_lock) {
  int status;
  pid_t child = fork();
  if (!child) {
    long result = 20;
    if (with_lock && !confine(home)) _exit(1);
    __asm__ volatile("int $0x80" : "+a"(result) : : "memory", "r8", "r9", "r10", "r11");
    _exit(result == getpid() ? 0 : 2);
  }
  return waitpid(child, &status, 0) == child ? status : -1;
}

// A process that somebody else locked, exactly like ours, gets no Mesa from us.
int foreign_lock(const char *home) {
  int status;
  pid_t child = fork();
  if (!child) {
    if (setenv("HOME", home, 1) || !confine(home)) _exit(1);
    unsigned works = __egl_Main(0, NULL, NULL, NULL);
    _exit(works || dlopen("libEGL_mesa.so.0", RTLD_LAZY | RTLD_NOLOAD) ? 2 : 0);
  }
  return waitpid(child, &status, 0) == child ? status : -1;
}
