#include "snapshot_reader.hpp"

#include <array>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <crt_externs.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <spawn.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <thread>
#include <unistd.h>

namespace musiccat {
namespace {
using Clock = std::chrono::steady_clock;

// A request byte triggers one fresh observation. Byte lengths preserve UTF-8 and
// embedded newlines. Closing the socket makes the script leave its read loop.
constexpr char server[] = R"JS(
ObjC.import("Foundation");
function run(args) {
    const input = $.NSFileHandle.fileHandleWithStandardInput;
    const output = $.NSFileHandle.fileHandleWithStandardOutput;
    const script = $.NSAppleScript.alloc.initWithSource($(args[0]));
    if (!script.compileAndReturnError(null)) throw Error("cannot compile playback query");
    while (Number(input.readDataOfLength(1).length) > 0) {
        const result = script.executeAndReturnError(null);
        const value = result.isNil() ? "" : ObjC.unwrap(result.stringValue);
        const data = $(value).dataUsingEncoding($.NSUTF8StringEncoding);
        const bytes = Number(data.length);
        const header = ("00000000" + bytes.toString(16)).slice(-8);
        output.writeData($(header).dataUsingEncoding($.NSUTF8StringEncoding));
        if (bytes) output.writeData(data);
    }
}
)JS";

bool read_exact(int fd, char* dest, std::size_t size, Clock::time_point deadline) {
    while (size) {
        auto remaining = std::chrono::ceil<std::chrono::milliseconds>(deadline - Clock::now()).count();
        if (remaining <= 0) return false;
        pollfd input{fd, POLLIN, 0};
        int ready = poll(&input, 1, static_cast<int>(remaining));
        if (ready < 0 && errno == EINTR) continue;
        if (ready <= 0) return false;
        const ssize_t n = recv(fd, dest, size, 0);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return false;
        dest += n;
        size -= static_cast<std::size_t>(n);
    }
    return true;
}
} // namespace

bool SnapshotReader::start() {
    int sockets[2];
    if (socketpair(AF_UNIX, SOCK_STREAM, 0, sockets) < 0) return false;
    int enabled = 1;
    posix_spawn_file_actions_t actions;
    posix_spawnattr_t attrs;
    int err = posix_spawn_file_actions_init(&actions);
    bool have_actions = err == 0;
    if (!err) err = posix_spawnattr_init(&attrs);
    bool have_attrs = err == 0;
    if (!err && (fcntl(sockets[0], F_SETFD, FD_CLOEXEC) < 0 ||
                 fcntl(sockets[1], F_SETFD, FD_CLOEXEC) < 0 ||
                 setsockopt(sockets[0], SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled)) < 0)) err = errno;
    sigset_t empty;
    sigemptyset(&empty);
    if (!err) err = posix_spawnattr_setsigmask(&attrs, &empty);
    if (!err) err = posix_spawnattr_setflags(&attrs, POSIX_SPAWN_CLOEXEC_DEFAULT | POSIX_SPAWN_SETSIGMASK);
    if (!err) err = posix_spawn_file_actions_adddup2(&actions, sockets[1], STDIN_FILENO);
    if (!err) err = posix_spawn_file_actions_adddup2(&actions, sockets[1], STDOUT_FILENO);
    if (!err) err = posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0);
    const char* args[] = {"/usr/bin/osascript", "-l", "JavaScript", "-e", server, script_.c_str(), nullptr};
    if (!err) err = posix_spawn(&child_, args[0], &actions, &attrs, const_cast<char**>(args), *_NSGetEnviron());
    if (have_attrs) posix_spawnattr_destroy(&attrs);
    if (have_actions) posix_spawn_file_actions_destroy(&actions);
    close(sockets[1]);
    if (err) {
        close(sockets[0]);
        child_ = -1;
        return false;
    }
    socket_ = sockets[0];
    requests_ = 0;
    return true;
}

void SnapshotReader::close_session(bool graceful) {
    if (socket_ < 0) return;
    close(socket_);
    socket_ = -1;
    int status;
    const auto deadline = Clock::now() + std::chrono::milliseconds(150);
    for (;;) {
        const auto waited = waitpid(child_, &status, WNOHANG);
        if (waited == child_ || (waited < 0 && errno != EINTR)) break;
        if (!graceful || Clock::now() >= deadline) {
            kill(child_, SIGKILL);
            while (waitpid(child_, &status, 0) < 0 && errno == EINTR) {}
            break;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(5));
    }
    child_ = -1;
}

SnapshotReader::~SnapshotReader() { close_session(true); }

std::optional<std::string> SnapshotReader::unavailable() {
    if (failures_ < 5) ++failures_;
    if (failures_ >= 2) {
        retry_at_ = Clock::now() + std::chrono::milliseconds(500 << (failures_ - 2));
        if (failures_ == 3) close_session(false); // Rebind a disconnected Music target.
    }
    return std::nullopt;
}

std::optional<std::string> SnapshotReader::read(std::chrono::milliseconds timeout) {
    if (Clock::now() < retry_at_) return std::nullopt;
    // Bound scripting-engine memory in continuous, multi-day listening sessions.
    if (requests_ == 1024) close_session(true);
    if (socket_ < 0 && !start()) return unavailable();
    ++requests_;
    const auto deadline = Clock::now() + timeout;
    ssize_t sent;
    do { sent = send(socket_, "?", 1, 0); } while (sent < 0 && errno == EINTR);
    std::array<char, 8> header;
    if (sent == 1 && read_exact(socket_, header.data(), header.size(), deadline)) {
        unsigned size = 0;
        const auto end = header.data() + header.size();
        const auto parsed = std::from_chars(header.data(), end, size, 16);
        if (parsed.ec == std::errc{} && parsed.ptr == end && size <= 1024 * 1024) {
            if (!size) return unavailable();
            std::string reply(size, '\0');
            if (read_exact(socket_, reply.data(), reply.size(), deadline)) {
                failures_ = 0;
                return reply;
            }
        }
    }
    close_session(false);
    return unavailable();
}

} // namespace musiccat
