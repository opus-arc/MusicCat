#pragma once

#include <chrono>
#include <optional>
#include <string>
#include <sys/types.h>

namespace musiccat {

// One sequential client of a compiled AppleScript. The child is started on first use.
class SnapshotReader {
public:
    explicit SnapshotReader(const char* script) : script_(script) {}
    ~SnapshotReader();
    SnapshotReader(const SnapshotReader&) = delete;
    SnapshotReader& operator=(const SnapshotReader&) = delete;

    std::optional<std::string> read(std::chrono::milliseconds timeout = std::chrono::seconds(3));

private:
    bool start();
    void close_session(bool graceful);

    std::string script_;
    int socket_ = -1;
    pid_t child_ = -1;
    unsigned requests_ = 0;
};

} // namespace musiccat
