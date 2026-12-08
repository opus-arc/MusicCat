#include "command.hpp"

#include <chrono>
#include <iostream>
#include <cerrno>
#include <stdexcept>
#include <string>
#include <sys/wait.h>
#include <thread>
#include <unistd.h>

using namespace std::chrono_literals;

namespace {
void require(bool value, const char* message) {
    if (!value) throw std::runtime_error(message);
}
int fixture(const std::string& name) {
    if (name == "output") {
        std::cout << std::string(350000, 'x');
        std::cerr << "finished";
        return 17;
    }
    if (name == "closed") {
        close(STDOUT_FILENO);
        close(STDERR_FILENO);
        std::this_thread::sleep_for(250ms);
        return 0;
    }
    if (name == "inherited-writer") {
        // The direct child has finished, but a descendant still has stdout open.
        if (fork() == 0) { std::this_thread::sleep_for(1s); _exit(0); }
        std::cout << "parent finished";
        return 0;
    }
    return 1;
}
} // namespace

int main(int argc, char** argv) {
    if (argc > 1) return fixture(argv[1]);
    auto full = musiccat::run_process({argv[0], "output"}, false);
    require(full.status == 17 && full.output == std::string(350000, 'x') + "finished", "full binary-safe output");
    auto tail = musiccat::run_process({argv[0], "output"}, false, 3s, musiccat::CommandOutput::diagnostic_tail);
    require(tail.status == 17 && tail.output.size() == 65536 && tail.output.ends_with("finished"), "bounded diagnostics");
    auto start = std::chrono::steady_clock::now();
    require(musiccat::run_process({argv[0], "closed"}).status == 0, "wait for a child with closed output");
    require(std::chrono::steady_clock::now() - start >= 200ms, "output EOF is not process exit");
    require(musiccat::run_process({argv[0], "inherited-writer"}, true, 500ms).output == "parent finished",
            "return when the direct child exits");
    bool timed_out = false;
    try { musiccat::run_process({"/bin/sleep", "5"}, true, 50ms); }
    catch (const std::runtime_error& err) { timed_out = std::string(err.what()).find("timed out") != std::string::npos; }
    require(timed_out, "enforce a silent child's deadline");
    require(waitpid(-1, nullptr, WNOHANG) == -1 && errno == ECHILD, "reap timed-out tools");
    require(musiccat::run_process({"/nonexistent/musiccat-tool"}, false).status == 127, "optional missing tool");
    std::cout << "MusicCat command lifecycle tests passed.\n";
}
