#pragma once
#include "musiccat.hpp"
#include <map>

namespace musiccat {
using Artifacts = std::map<std::string, std::filesystem::path>;

struct PublishedFile {
    std::filesystem::path path;
    std::string input;
};
void remember_publication(const ProcessingJob& job, const char* role, const std::filesystem::path& staged,
                          const std::filesystem::path& destination, const std::string& input = {});
std::optional<PublishedFile> previous_publication(const ProcessingJob& job, const char* role,
                                                 const std::filesystem::path& folder);
void save_checked_capture(const Config& config, const ProcessingJob& job, double trim, double duration);
ProcessingJob load_checked_capture(const Config& config, const std::filesystem::path& directory,
                                   const std::string& id, double& trim, double& duration);
std::string metadata_query(const Metadata& metadata);
bool set_native_folder_icon(const std::filesystem::path& folder, const std::filesystem::path& cover);
std::filesystem::path recording_album_folder(const Config& config, const Metadata& metadata);
void save_album(const Config& config, const std::filesystem::path& album, const Metadata& metadata,
                const Artifacts& artifacts, bool artwork_expected, const std::string& midi_input = {});
}
