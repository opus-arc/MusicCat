#pragma once

#include <chrono>
#include <filesystem>
#include <string>
#include <sys/types.h>
#include <vector>

namespace musiccat {

struct CommandResult {
    int status;
    std::string output;
};

enum class CommandOutput { full, diagnostic_tail };

CommandResult run_process(const std::vector<std::string>& args, bool require_success = true,
                          std::chrono::milliseconds timeout = std::chrono::minutes(10),
                          CommandOutput output = CommandOutput::full);
pid_t start_recorder_process(const std::vector<std::string>& args, const std::filesystem::path& diagnostics);

} // namespace musiccat
