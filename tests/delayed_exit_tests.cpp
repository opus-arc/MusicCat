#include "command.hpp"

#include <cerrno>
#include <chrono>
#include <iostream>
#include <stdexcept>
#include <sys/wait.h>

using namespace std::chrono_literals;
using Clock = std::chrono::steady_clock;

namespace {
Clock::time_point visible_after;
}

// This test's copy of the command runner uses real processes and kqueue events.
// Leave a finished child waitable, but briefly hide its status from WNOHANG.
extern "C" pid_t mcat_test_waitpid(pid_t child, int* status, int options) {
    if (options == WNOHANG) {
        siginfo_t info{};
        if (waitid(P_PID, child, &info, WEXITED | WNOHANG | WNOWAIT) < 0) return -1;
        if (!info.si_pid) return 0;
        if (visible_after == Clock::time_point{}) visible_after = Clock::now() + 100ms;
        if (Clock::now() < visible_after) return 0;
    }
    return waitpid(child, status, options);
}

int main(int argc, char** argv) try {
    if (argc > 1) {
        std::cout << "570.112000\n";
        return 17;
    }
    const auto start = Clock::now();
    const auto result = musiccat::run_process({argv[0], "child"}, false, 3s);
    if (result.status != 17 || result.output != "570.112000\n")
        throw std::runtime_error("lost the child's status or output");
    if (visible_after == Clock::time_point{} || Clock::now() - start >= 2s)
        throw std::runtime_error("waited for the command deadline after the child exited");
    if (waitpid(-1, nullptr, WNOHANG) != -1 || errno != ECHILD)
        throw std::runtime_error("left the completed child unreaped");
} catch (const std::exception& error) {
    std::cerr << error.what() << '\n';
    return 1;
}
