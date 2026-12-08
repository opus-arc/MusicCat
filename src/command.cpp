#include "command.hpp"

#include <algorithm>
#include <array>
#include <cerrno>
#include <crt_externs.h>
#include <fcntl.h>
#include <signal.h>
#include <spawn.h>
#include <stdexcept>
#include <system_error>
#include <sys/event.h>
#include <sys/ioctl.h>
#include <sys/wait.h>
#include <unistd.h>
#include <utility>

namespace musiccat {
namespace {
using Clock = std::chrono::steady_clock;
constexpr std::size_t tail_limit = 64 * 1024;

void check(int code, const char* operation) {
    if (code != 0) throw std::system_error(code, std::generic_category(), operation);
}

struct Descriptor {
    int fd;
    explicit Descriptor(int value) : fd(value) {}
    ~Descriptor() { if (fd >= 0) close(fd); }
    Descriptor(const Descriptor&) = delete;
    Descriptor& operator=(const Descriptor&) = delete;
};

struct Actions {
    posix_spawn_file_actions_t value;
    Actions() { check(posix_spawn_file_actions_init(&value), "spawn file actions"); }
    ~Actions() { posix_spawn_file_actions_destroy(&value); }
};

struct Attributes {
    posix_spawnattr_t value;
    Attributes() { check(posix_spawnattr_init(&value), "spawn attributes"); }
    ~Attributes() { posix_spawnattr_destroy(&value); }
};

pid_t spawn(const std::vector<std::string>& args, int writer, const std::filesystem::path& diagnostics) {
    if (args.empty()) throw std::invalid_argument("empty process invocation");
    Actions files;
    Attributes attrs;
    sigset_t empty;
    sigemptyset(&empty);
    check(posix_spawnattr_setsigmask(&attrs.value, &empty), "spawn signal mask");
    check(posix_spawnattr_setpgroup(&attrs.value, 0), "spawn process group");
    check(posix_spawnattr_setflags(&attrs.value, POSIX_SPAWN_CLOEXEC_DEFAULT |
                                   POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETPGROUP), "spawn flags");
    if (writer >= 0) {
        check(posix_spawn_file_actions_adddup2(&files.value, writer, STDOUT_FILENO), "spawn stdout");
        check(posix_spawn_file_actions_adddup2(&files.value, STDOUT_FILENO, STDERR_FILENO), "spawn stderr");
    } else {
        check(posix_spawn_file_actions_addopen(&files.value, STDOUT_FILENO, "/dev/null", O_WRONLY, 0), "spawn stdout");
        check(posix_spawn_file_actions_addopen(&files.value, STDERR_FILENO, diagnostics.c_str(),
                                               O_WRONLY | O_CREAT | O_TRUNC, 0644), "spawn diagnostics");
    }
    check(posix_spawn_file_actions_addopen(&files.value, STDIN_FILENO, "/dev/null", O_RDONLY, 0), "spawn stdin");
    std::vector<char*> argv;
    argv.reserve(args.size() + 1);
    for (const auto& arg : args) argv.push_back(const_cast<char*>(arg.c_str()));
    argv.push_back(nullptr);
    pid_t pid;
    check(posix_spawnp(&pid, argv[0], &files.value, &attrs.value, argv.data(), *_NSGetEnviron()), argv[0]);
    return pid;
}

bool watch(int queue, uintptr_t id, short filter, unsigned flags) {
    struct kevent change;
    EV_SET(&change, id, filter, EV_ADD | EV_CLEAR, flags, 0, nullptr);
    int n;
    do { n = kevent(queue, &change, 1, nullptr, 0, nullptr); } while (n < 0 && errno == EINTR);
    if (n < 0 && filter == EVFILT_PROC && errno == ESRCH) return false;
    if (n < 0) check(errno, "register child event");
    return true;
}

void drain(int fd, std::string& output, CommandOutput mode) {
    // Only consume bytes available now. A noisy descendant cannot hold up the
    // timeout or keep the caller waiting after the immediate child has exited.
    int available = 0;
    if (ioctl(fd, FIONREAD, &available) < 0) check(errno, "measure child output");
    std::array<char, 16384> buffer;
    while (available > 0) {
        ssize_t n = read(fd, buffer.data(), std::min<std::size_t>(buffer.size(), available));
        if (n < 0 && errno == EINTR) continue;
        if (n < 0) check(errno, "read child output");
        if (!n) break;
        output.append(buffer.data(), static_cast<std::size_t>(n));
        if (mode == CommandOutput::diagnostic_tail && output.size() > 2 * tail_limit)
            output.erase(0, output.size() - tail_limit);
        available -= static_cast<int>(n);
    }
}
} // namespace

CommandResult run_process(const std::vector<std::string>& args, bool require_success,
                          std::chrono::milliseconds timeout, CommandOutput mode) {
    int pipes[2];
    if (pipe(pipes) < 0) check(errno, "child output pipe");
    Descriptor reader(pipes[0]), writer(pipes[1]);
    Descriptor events(kqueue());
    if (events.fd < 0) check(errno, "child event queue");
    watch(events.fd, reader.fd, EVFILT_READ, 0);
    pid_t child;
    try {
        child = spawn(args, writer.fd, {});
    } catch (const std::system_error& e) {
        if (!require_success && (e.code().value() == ENOENT || e.code().value() == EACCES)) return {127, e.what()};
        throw;
    }
    close(writer.fd);
    writer.fd = -1;
    int status = 0;
    std::string output;
    bool reaped = false;
    try {
        bool recheck_status = !watch(events.fd, static_cast<uintptr_t>(child), EVFILT_PROC, NOTE_EXIT);
        const auto deadline = Clock::now() + timeout;
        while (!reaped) {
            pid_t observed;
            do { observed = waitpid(child, &status, WNOHANG); } while (observed < 0 && errno == EINTR);
            if (observed < 0) {
                reaped = errno == ECHILD;
                check(errno, "wait for child");
            }
            reaped = observed == child;
            drain(reader.fd, output, mode);
            if (reaped) break;
            auto remaining = deadline - Clock::now();
            if (remaining <= Clock::duration::zero()) throw std::runtime_error(args.front() + " timed out");
            // Darwin can deliver the last exit or pipe EOF event before waitpid
            // exposes the status. An EV_CLEAR notification need not fire again.
            if (recheck_status)
                remaining = std::min(remaining, Clock::duration(std::chrono::milliseconds(250)));
            const auto ns = std::chrono::duration_cast<std::chrono::nanoseconds>(remaining).count();
            const timespec limit{static_cast<time_t>(ns / 1000000000), static_cast<long>(ns % 1000000000)};
            struct kevent event;
            const int n = kevent(events.fd, nullptr, 0, &event, 1, &limit);
            if (n < 0 && errno != EINTR) check(errno, "wait for child event");
            if (n > 0 && (event.filter == EVFILT_PROC || (event.flags & EV_EOF)))
                recheck_status = true;
        }
    } catch (...) {
        if (!reaped) {
            kill(-child, SIGKILL);
            kill(child, SIGKILL);
            while (waitpid(child, &status, 0) < 0 && errno == EINTR) {}
        }
        throw;
    }
    const int code = WIFEXITED(status) ? WEXITSTATUS(status) : 128;
    if ((mode == CommandOutput::diagnostic_tail || (require_success && code != 0)) && output.size() > tail_limit)
        output.erase(0, output.size() - tail_limit);
    if (require_success && code != 0)
        throw std::runtime_error(args.front() + " failed (exit " + std::to_string(code) + "): " + output);
    return {code, std::move(output)};
}

pid_t start_recorder_process(const std::vector<std::string>& args, const std::filesystem::path& diagnostics) {
    return spawn(args, -1, diagnostics);
}
} // namespace musiccat
