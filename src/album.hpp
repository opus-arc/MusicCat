#pragma once
#include "musiccat.hpp"
#include <map>

namespace musiccat {
using Artifacts = std::map<std::string, std::filesystem::path>;

std::string metadata_query(const Metadata& metadata);
bool set_native_folder_icon(const std::filesystem::path& folder, const std::filesystem::path& cover);
std::filesystem::path recording_album_folder(const Config& config, const Metadata& metadata);
void save_album(const Config& config, const std::filesystem::path& album, const Metadata& metadata,
                const Artifacts& artifacts, bool artwork_expected, const std::string& midi_input = {});
}
