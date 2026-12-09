#include "musiccat.hpp"

#include <AudioToolbox/AudioToolbox.h>
#include "album.hpp"
#include "command.hpp"
#include "scripts.hpp"
#include <mach-o/dyld.h>

#include <algorithm>
#include <array>
#include <cctype>
#include <cerrno>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <map>
#include <memory>
#include <numeric>
#include <regex>
#include <sstream>
#include <stdexcept>
#include <string_view>
#include <system_error>

#include <pthread.h>
#include <signal.h>
#include <strings.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <sys/xattr.h>
#include <unistd.h>

namespace musiccat {
namespace {

constexpr char kFieldSeparator = 30;
constexpr double kAlignmentSafetySeconds = 0.150;
constexpr double kPositionAlignedTailSeconds = 0.050;

std::filesystem::path home_path() {
    const char* value = std::getenv("HOME");
    if (!value || !*value) {
        throw std::runtime_error("HOME is not set");
    }
    return value;
}

std::string trim(std::string value) {
    const auto first = value.find_first_not_of(" \t\r\n");
    if (first == std::string::npos) return {};
    const auto last = value.find_last_not_of(" \t\r\n");
    return value.substr(first, last - first + 1);
}

std::vector<std::string> split(const std::string& value, char separator) {
    std::vector<std::string> fields;
    std::size_t begin = 0;
    while (true) {
        const std::size_t end = value.find(separator, begin);
        if (end == std::string::npos) {
            fields.push_back(value.substr(begin));
            break;
        }
        fields.push_back(value.substr(begin, end - begin));
        begin = end + 1;
    }
    return fields;
}

double parse_double(const std::string& value) {
    if (trim(value).empty()) return 0.0;
    try {
        std::size_t used = 0;
        const double parsed = std::stod(trim(value), &used);
        return used == trim(value).size() && std::isfinite(parsed) ? parsed : 0.0;
    } catch (...) {
        return 0.0;
    }
}

int parse_int(const std::string& value) {
    return static_cast<int>(std::lround(parse_double(value)));
}

std::string timestamp() {
    const auto now = std::chrono::system_clock::now();
    const std::time_t time = std::chrono::system_clock::to_time_t(now);
    std::tm local{};
    localtime_r(&time, &local);
    std::ostringstream out;
    out << std::put_time(&local, "%Y-%m-%d %H:%M:%S");
    return out.str();
}

std::string file_timestamp() {
    const auto now = std::chrono::system_clock::now();
    const std::time_t time = std::chrono::system_clock::to_time_t(now);
    std::tm local{};
    localtime_r(&time, &local);
    std::ostringstream out;
    out << std::put_time(&local, "%Y%m%d-%H%M%S");
    return out.str();
}

bool executable_exists(const std::string& name) {
    const char* raw_path = std::getenv("PATH");
    if (!raw_path) return false;
    for (const auto& folder : split(raw_path, ':')) {
        const auto candidate = std::filesystem::path(folder) / name;
        if (access(candidate.c_str(), X_OK) == 0) return true;
    }
    return false;
}

bool transkun_available() {
    const char* disabled = std::getenv("MUSICCAT_DISABLE_TRANSKUN");
    return (!disabled || std::string_view(disabled) != "1") && executable_exists("transkun");
}

std::vector<std::string> audio_device_names() {
    const auto result = run_process({"ffmpeg", "-hide_banner", "-f", "avfoundation",
                                     "-list_devices", "true", "-i", ""}, false,
                                    std::chrono::seconds(10));
    std::vector<std::string> devices;
    std::istringstream lines(result.output);
    std::string line;
    bool audio = false;
    while (std::getline(lines, line)) {
        if (line.find("AVFoundation audio devices") != std::string::npos) {
            audio = true;
            continue;
        }
        if (line.find("AVFoundation video devices") != std::string::npos) {
            audio = false;
            continue;
        }
        if (!audio) continue;
        const auto marker = line.find("] [");
        if (marker == std::string::npos) continue;
        const auto name_begin = line.find("] ", marker + 3);
        if (name_begin == std::string::npos) continue;
        std::string name = trim(line.substr(name_begin + 2));
        // FFmpeg may append the device UID after its display name.
        const auto uid = name.rfind("  [uid:");
        if (uid != std::string::npos && name.ends_with(']')) name.erase(uid);
        if (!name.empty()) devices.push_back(name);
    }
    return devices;
}

bool audio_device_available(const std::string& expected) {
    const auto devices = audio_device_names();
    return std::find(devices.begin(), devices.end(), expected) != devices.end();
}

bool apple_music_transitions_enabled() {
    const auto result = run_process(
        {"/usr/bin/defaults", "read", "com.apple.Music", "TransitionsEnabled"},
        false, std::chrono::seconds(3));
    if (result.status != 0) return false;
    std::string value = trim(result.output);
    std::transform(value.begin(), value.end(), value.begin(),
                   [](unsigned char character) { return static_cast<char>(std::tolower(character)); });
    return value == "1" || value == "true" || value == "yes";
}

void move_file(const std::filesystem::path& source, const std::filesystem::path& destination) {
    std::error_code error;
    std::filesystem::rename(source, destination, error);
    if (!error) return;
    std::filesystem::copy_file(source, destination, std::filesystem::copy_options::overwrite_existing, error);
    if (error) throw std::runtime_error("cannot move " + source.string() + " to " + destination.string() + ": " + error.message());
    std::filesystem::remove(source, error);
}

std::filesystem::path unique_path(const std::filesystem::path& requested) {
    if (!std::filesystem::exists(requested)) return requested;
    for (int index = 1; index < 10000; ++index) {
        const auto candidate = requested.parent_path() /
            (requested.stem().string() + " (" + std::to_string(index) + ")" + requested.extension().string());
        if (!std::filesystem::exists(candidate)) return candidate;
    }
    throw std::runtime_error("cannot allocate a unique path for " + requested.string());
}

std::string metadata_argument(const std::string& key, const std::string& value) {
    return key + "=" + value;
}

void append_metadata(std::vector<std::string>& args, const Metadata& metadata) {
    const auto add = [&args](const std::string& key, const std::string& value) {
        if (!value.empty()) {
            args.push_back("-metadata");
            args.push_back(metadata_argument(key, value));
        }
    };
    const auto add_number = [&add](const std::string& key, int value) {
        if (value > 0) add(key, std::to_string(value));
    };

    add("comment", "Captured and organized by MusicCat");
    add("title", metadata.title);
    add("artist", metadata.artist);
    add("album", metadata.album);
    add("album_artist", metadata.album_artist);
    add("composer", metadata.composer);
    add("genre", metadata.genre);
    add("lyrics", metadata.lyrics);
    add_number("date", metadata.year);
    add_number("bpm", metadata.bpm);
    if (metadata.track_number > 0) {
        add("track", std::to_string(metadata.track_number) +
            (metadata.track_count > 0 ? "/" + std::to_string(metadata.track_count) : ""));
    }
    if (metadata.disc_number > 0) {
        add("disc", std::to_string(metadata.disc_number) +
            (metadata.disc_count > 0 ? "/" + std::to_string(metadata.disc_count) : ""));
    }
}

double audio_duration(const std::filesystem::path& file) {
    const auto result = run_process({"ffprobe", "-v", "error", "-show_entries", "format=duration",
                                     "-of", "default=noprint_wrappers=1:nokey=1", file.string()});
    const double duration = parse_double(result.output);
    if (duration <= 0.0) throw std::runtime_error("ffprobe returned an invalid duration for " + file.string());
    return duration;
}

struct CaptureLevels {
    double mean_db;
    double peak_db;
    bool sustained_silence;
};

CaptureLevels audio_levels(const std::filesystem::path& file, double trim_seconds, double duration) {
    std::vector<std::string> args = {"ffmpeg", "-hide_banner", "-nostats"};
    if (trim_seconds > 0.0) {
        args.insert(args.end(), {"-ss", std::to_string(trim_seconds)});
    }
    const std::string filter = "silencedetect=noise=-85dB:d=" +
        std::to_string(std::max(60.0, 0.90 * duration)) + ",volumedetect";
    args.insert(args.end(), {"-i", file.string(), "-t", std::to_string(duration), "-af", filter, "-f", "null", "-"});
    const auto result = run_process(args, false);
    auto parse_level = [&result](const std::string& label) {
        const auto position = result.output.rfind(label);
        if (position == std::string::npos) return -std::numeric_limits<double>::infinity();
        const auto begin = position + label.size();
        const auto end = result.output.find(" dB", begin);
        if (end == std::string::npos) return -std::numeric_limits<double>::infinity();
        const std::string value = trim(result.output.substr(begin, end - begin));
        if (value == "-inf") return -std::numeric_limits<double>::infinity();
        return parse_double(value);
    };
    return {parse_level("mean_volume: "), parse_level("max_volume: "),
            result.output.find("silence_start:") != std::string::npos};
}

struct SourceAlignment {
    double leading_seconds = 0.0;
    double envelope_score = 0.0;
    double waveform_score = 0.0;
};

std::vector<float> decode_alignment_audio(const std::filesystem::path& file,
                                          std::optional<double> maximum_seconds = std::nullopt) {
    std::vector<std::string> args = {"ffmpeg", "-v", "error", "-i", file.string(),
                                     "-map", "0:a:0", "-ac", "1", "-ar", "8000"};
    if (maximum_seconds && *maximum_seconds > 0.0) {
        args.insert(args.end(), {"-t", std::to_string(*maximum_seconds)});
    }
    args.insert(args.end(), {"-f", "f32le", "-"});
    const auto decoded = run_process(args, true, std::chrono::minutes(3)).output;
    if (decoded.size() < sizeof(float) * 8000 || decoded.size() % sizeof(float) != 0) {
        throw std::runtime_error("decoded alignment audio is missing or malformed");
    }
    std::vector<float> samples(decoded.size() / sizeof(float));
    std::memcpy(samples.data(), decoded.data(), decoded.size());
    return samples;
}

std::vector<double> energy_envelope(const std::vector<float>& samples) {
    constexpr std::size_t frame_samples = 80; // 10 ms at 8 kHz.
    std::vector<double> result;
    result.reserve(samples.size() / frame_samples);
    for (std::size_t begin = 0; begin + frame_samples <= samples.size(); begin += frame_samples) {
        double energy = 0.0;
        for (std::size_t index = begin; index < begin + frame_samples; ++index) {
            energy += static_cast<double>(samples[index]) * samples[index];
        }
        result.push_back(std::log(std::sqrt(energy / frame_samples) + 1e-8));
    }
    return result;
}

SourceAlignment align_to_downloaded_source(const std::filesystem::path& source,
                                            const std::filesystem::path& capture,
                                            double expected_duration) {
    if (!std::filesystem::is_regular_file(source)) {
        throw std::runtime_error("downloaded source file is unavailable: " + source.string());
    }
    const auto reference_pcm = decode_alignment_audio(source);
    const auto capture_pcm = decode_alignment_audio(capture, expected_duration + 25.0);
    const auto reference = energy_envelope(reference_pcm);
    const auto observed = energy_envelope(capture_pcm);
    if (observed.size() < reference.size() || reference.size() < 100) {
        throw std::runtime_error("capture is too short to align with the downloaded source");
    }

    const double reference_mean = std::accumulate(reference.begin(), reference.end(), 0.0) /
                                  static_cast<double>(reference.size());
    double reference_energy = 0.0;
    for (const double value : reference) {
        reference_energy += (value - reference_mean) * (value - reference_mean);
    }
    if (reference_energy <= 0.0) throw std::runtime_error("downloaded source has no usable dynamics");

    const std::size_t maximum_lag = std::min<std::size_t>(
        observed.size() - reference.size(), 2000); // At most 20 seconds of armed pre-roll.
    double best_envelope_score = -std::numeric_limits<double>::infinity();
    std::size_t best_lag_frames = 0;
    for (std::size_t lag = 0; lag <= maximum_lag; ++lag) {
        double observed_mean = 0.0;
        for (std::size_t index = 0; index < reference.size(); ++index) {
            observed_mean += observed[lag + index];
        }
        observed_mean /= static_cast<double>(reference.size());
        double numerator = 0.0;
        double observed_energy = 0.0;
        for (std::size_t index = 0; index < reference.size(); ++index) {
            const double a = reference[index] - reference_mean;
            const double b = observed[lag + index] - observed_mean;
            numerator += a * b;
            observed_energy += b * b;
        }
        if (observed_energy <= 0.0) continue;
        const double score = numerator / std::sqrt(reference_energy * observed_energy);
        if (score > best_envelope_score) {
            best_envelope_score = score;
            best_lag_frames = lag;
        }
    }
    if (!std::isfinite(best_envelope_score) || best_envelope_score < 0.90) {
        throw std::runtime_error("captured output does not correlate with the downloaded source");
    }

    const std::size_t window_samples = std::min<std::size_t>(80000, reference_pcm.size());
    std::size_t reference_begin = 0;
    double strongest_energy = -1.0;
    const std::size_t window_step = 8000;
    for (std::size_t begin = 0; begin + window_samples <= reference_pcm.size();
         begin += window_step) {
        double energy = 0.0;
        for (std::size_t index = begin; index < begin + window_samples; ++index) {
            energy += static_cast<double>(reference_pcm[index]) * reference_pcm[index];
        }
        if (energy > strongest_energy) {
            strongest_energy = energy;
            reference_begin = begin;
        }
        if (reference_pcm.size() - begin < window_samples + window_step) break;
    }

    const std::size_t coarse_lag_samples = best_lag_frames * 80;
    const std::size_t first_lag = coarse_lag_samples > 240 ? coarse_lag_samples - 240 : 0;
    const std::size_t last_possible_lag =
        capture_pcm.size() - reference_begin - window_samples;
    const std::size_t last_lag = std::min(coarse_lag_samples + 240, last_possible_lag);
    double best_waveform_score = -std::numeric_limits<double>::infinity();
    std::size_t best_lag_samples = coarse_lag_samples;
    for (std::size_t lag = first_lag; lag <= last_lag; ++lag) {
        double numerator = 0.0;
        double reference_window_energy = 0.0;
        double observed_window_energy = 0.0;
        for (std::size_t index = 0; index < window_samples; ++index) {
            const double a = reference_pcm[reference_begin + index];
            const double b = capture_pcm[lag + reference_begin + index];
            numerator += a * b;
            reference_window_energy += a * a;
            observed_window_energy += b * b;
        }
        if (reference_window_energy <= 0.0 || observed_window_energy <= 0.0) continue;
        const double score = numerator /
            std::sqrt(reference_window_energy * observed_window_energy);
        if (score > best_waveform_score) {
            best_waveform_score = score;
            best_lag_samples = lag;
        }
    }
    if (!std::isfinite(best_waveform_score) || best_waveform_score < 0.70) {
        throw std::runtime_error("captured waveform cannot be precisely aligned to the downloaded source");
    }

    return {static_cast<double>(best_lag_samples) / 8000.0,
            best_envelope_score, best_waveform_score};
}

std::string reason_slug(std::string value) {
    for (char& character : value) {
        if (!std::isalnum(static_cast<unsigned char>(character))) character = '-';
    }
    while (value.find("--") != std::string::npos) value.replace(value.find("--"), 2, "-");
    return sanitize_component(value, 60);
}

const char* kLiveSnapshotScript = R"APPLESCRIPT(
property cachedID : ""
property cachedFields : {}

on safeText(v)
    try
        if v is missing value then return ""
        return v as text
    on error
        return ""
    end try
end safeText

on safePath(v)
    try
        if v is missing value then return ""
        return POSIX path of v
    on error
        return ""
    end try
end safePath

on joinFields(valuesList)
    set oldDelimiters to AppleScript's text item delimiters
    set AppleScript's text item delimiters to (ASCII character 30)
    set joined to valuesList as text
    set AppleScript's text item delimiters to oldDelimiters
    return joined
end joinFields

tell application "Music"
    if not running then
        set my cachedID to ""
        return my joinFields({"1", "0", "stopped"})
    end if
    set stateValue to player state as text
    set positionValue to "0"
    if stateValue is not "playing" and stateValue is not "paused" then
        set my cachedID to ""
        try
            set positionValue to player position as text
        end try
        return my joinFields({"1", "1", stateValue, positionValue})
    end if
    set t to current track
    set idValue to ""
    try
        set idValue to my safeText(persistent ID of t)
    end try
    if idValue is not "" and idValue is my cachedID then
        set fixedFields to my cachedFields
    else
        set titleValue to my safeText(name of t)
        set artistValue to my safeText(artist of t)
        set albumValue to my safeText(album of t)
        set durationValue to "0"
        try
            set durationValue to duration of t as text
        end try
        set locationValue to ""
        try
            set locationValue to my safePath(location of t)
        end try
        set fixedFields to {idValue, titleValue, artistValue, albumValue, durationValue, locationValue}
        set my cachedID to ""
        if idValue is not "" and titleValue is not "" and durationValue is not "0" then
            set my cachedFields to fixedFields
            set my cachedID to idValue
        end if
    end if
    set silentOutput to "0"
    if mute or sound volume is 0 then set silentOutput to "1"
    -- Read position last. Metadata access can take hundreds of milliseconds;
    -- pairing the final position with the query-completion timestamp keeps
    -- pre-roll alignment independent of that variable delay.
    try
        set positionValue to player position as text
    end try
    return my joinFields({"1", "1", stateValue, positionValue} & fixedFields & {silentOutput})
end tell
)APPLESCRIPT";

const char* kMetadataScript = R"APPLESCRIPT(
on safeText(v)
    try
        if v is missing value then return ""
        set s to v as text
        set oldDelimiters to AppleScript's text item delimiters
        set AppleScript's text item delimiters to (ASCII character 30)
        set pieces to text items of s
        set AppleScript's text item delimiters to " "
        set s to pieces as text
        set AppleScript's text item delimiters to oldDelimiters
        return s
    on error
        return ""
    end try
end safeText

on joinFields(valuesList)
    set oldDelimiters to AppleScript's text item delimiters
    set AppleScript's text item delimiters to (ASCII character 30)
    set joined to valuesList as text
    set AppleScript's text item delimiters to oldDelimiters
    return joined
end joinFields

tell application "Music"
    if not running then return my joinFields({"1", "0", "stopped"})
    set stateValue to player state as text
    set positionValue to "0"
    try
        set positionValue to player position as text
    end try
    if stateValue is not "playing" and stateValue is not "paused" then
        return my joinFields({"1", "1", stateValue, positionValue})
    end if
    set t to current track
    set idValue to ""
    set titleValue to ""
    set artistValue to ""
    set albumValue to ""
    set albumArtistValue to ""
    set composerValue to ""
    set genreValue to ""
    set lyricsValue to ""
    set durationValue to "0"
    set yearValue to "0"
    set trackNumberValue to "0"
    set trackCountValue to "0"
    set discNumberValue to "0"
    set discCountValue to "0"
    set bpmValue to "0"
    try
        set idValue to my safeText(persistent ID of t)
    end try
    try
        set titleValue to my safeText(name of t)
    end try
    try
        set artistValue to my safeText(artist of t)
    end try
    try
        set albumValue to my safeText(album of t)
    end try
    try
        set albumArtistValue to my safeText(album artist of t)
    end try
    try
        set composerValue to my safeText(composer of t)
    end try
    try
        set genreValue to my safeText(genre of t)
    end try
    try
        set lyricsValue to my safeText(lyrics of t)
    end try
    try
        set durationValue to duration of t as text
    end try
    try
        set yearValue to year of t as text
    end try
    try
        set trackNumberValue to track number of t as text
    end try
    try
        set trackCountValue to track count of t as text
    end try
    try
        set discNumberValue to disc number of t as text
    end try
    try
        set discCountValue to disc count of t as text
    end try
    try
        set bpmValue to bpm of t as text
    end try
    return my joinFields({"1", "1", stateValue, positionValue, idValue, titleValue, artistValue, albumValue, albumArtistValue, composerValue, genreValue, lyricsValue, durationValue, yearValue, trackNumberValue, trackCountValue, discNumberValue, discCountValue, bpmValue})
end tell
)APPLESCRIPT";

const char* kArtworkScript = R"APPLESCRIPT(
on run argv
    set targetPath to item 1 of argv
    set expectedId to item 2 of argv
    set targetFile to POSIX file targetPath
    tell application "Music"
        if not running then error "Music is not running"
        set t to current track
        set observedId to ""
        try
            set observedId to persistent ID of t as text
        end try
        if expectedId is not "" and observedId is not "" and observedId is not expectedId then error "track changed before artwork export"
        if (count of artworks of t) is 0 then error "track has no artwork"
        try
            close access targetFile
        end try
        try
            set fileRef to open for access targetFile with write permission
            set eof of fileRef to 0
            try
                set artworkBytes to raw data of artwork 1 of t
            on error
                set artworkBytes to data of artwork 1 of t
            end try
            write artworkBytes to fileRef starting at eof
            close access fileRef
        on error errorMessage number errorNumber
            try
                close access targetFile
            end try
            error errorMessage number errorNumber
        end try
        return targetPath
    end tell
end run
)APPLESCRIPT";

Decision finish_decision(DecisionKind kind, const std::string& reason, const std::optional<Metadata>& metadata) {
    return {kind, reason, metadata};
}

} // namespace

CaptureStateMachine::CaptureStateMachine(Policy policy) : policy_(policy) {}

bool capture_covers_track_beginning(double available_preroll_seconds,
                                    double player_position_seconds) noexcept {
    return player_position_seconds >= 0.0 &&
           available_preroll_seconds >= player_position_seconds + kAlignmentSafetySeconds;
}

Decision CaptureStateMachine::observe(const Snapshot& snapshot) {
    if (!snapshot.query_ok) {
        if (!unavailable_since_) unavailable_since_ = snapshot.observed_at;
        const double unavailable_seconds =
            std::chrono::duration<double>(snapshot.observed_at - *unavailable_since_).count();
        if (current_ && unavailable_seconds > policy_.unavailable_grace_seconds) {
            const auto metadata = current_;
            reset();
            return finish_decision(DecisionKind::reject, "Apple Music became unavailable", metadata);
        }
        return {};
    }
    unavailable_since_.reset();

    if (current_ && snapshot.state == PlayerState::playing && snapshot.metadata.id == current_->id &&
        snapshot.inaudible_music_output) {
        const auto metadata = current_;
        reset();
        return finish_decision(DecisionKind::reject, "Apple Music muted or playback volume reached zero", metadata);
    }

    if (!current_) {
        if (!snapshot.music_running || snapshot.state != PlayerState::playing) return {};
        const auto& metadata = snapshot.metadata;
        if (metadata.title.empty() || metadata.artist.empty() || metadata.album.empty() ||
            metadata.duration_seconds <= policy_.minimum_track_seconds ||
            snapshot.position_seconds < 0.0) {
            return {};
        }
        current_ = metadata;
        last_good_ = snapshot;
        stalled_seconds_ = 0.0;
        playback_advanced_ = snapshot.position_seconds > 0.2;
        paused_samples_ = 0;
        return finish_decision(DecisionKind::start, "clean track beginning detected", current_);
    }

    const auto complete_or_reject = [&](const std::string& rejection_reason) {
        const auto metadata = current_;
        const double last_position = last_good_ ? last_good_->position_seconds : 0.0;
        const bool reached_end = metadata->duration_seconds > 0.0 &&
            last_position >= metadata->duration_seconds - policy_.end_window_seconds;
        reset();
        return finish_decision(reached_end ? DecisionKind::complete : DecisionKind::reject,
                               reached_end ? "track reached its natural end" : rejection_reason,
                               metadata);
    };

    if (!snapshot.music_running) return complete_or_reject("Music was closed before the track ended");
    if (!snapshot.metadata.id.empty() && snapshot.metadata.id != current_->id) {
        return complete_or_reject("track changed before the previous track ended");
    }

    if (snapshot.state != PlayerState::playing) {
        ++paused_samples_;
        if (paused_samples_ >= policy_.paused_grace_samples) {
            return complete_or_reject("playback paused or stopped before the track ended");
        }
        return {};
    }
    paused_samples_ = 0;

    if (last_good_) {
        const double wall_delta = std::chrono::duration<double>(snapshot.observed_at - last_good_->observed_at).count();
        const double position_delta = snapshot.position_seconds - last_good_->position_seconds;
        const bool backward_seek = position_delta < -policy_.backward_seek_tolerance_seconds;
        const bool forward_seek = wall_delta > 0.0 &&
            position_delta - wall_delta > policy_.forward_seek_tolerance_seconds;
        if (backward_seek || forward_seek) {
            if (backward_seek && last_good_->position_seconds >=
                    current_->duration_seconds - policy_.end_window_seconds &&
                snapshot.position_seconds <= policy_.restart_window_seconds) {
                const auto metadata = current_;
                reset();
                return finish_decision(DecisionKind::complete,
                                       "track reached its natural end and restarted", metadata);
            }

            const int direction = backward_seek ? -1 : 1;
            if (pending_seek_direction_ == direction) {
                const auto metadata = current_;
                reset();
                return finish_decision(DecisionKind::reject,
                                       backward_seek ? "backward seek detected"
                                                     : "forward seek detected",
                                       metadata);
            }
            pending_seek_direction_ = direction;
            return {};
        }
        pending_seek_direction_ = 0;
        if (wall_delta > 0.0 && position_delta < std::min(0.1, wall_delta * 0.2)) {
            stalled_seconds_ += wall_delta;
        } else {
            stalled_seconds_ = 0.0;
        }
        if (position_delta > 0.1 || snapshot.position_seconds > 0.3) playback_advanced_ = true;
        const double stall_limit = playback_advanced_ ? policy_.stall_grace_seconds
                                                      : policy_.startup_buffer_grace_seconds;
        if (stalled_seconds_ > stall_limit) {
            const auto metadata = current_;
            reset();
            return finish_decision(DecisionKind::reject, "playback stalled beyond the grace period", metadata);
        }
    }

    last_good_ = snapshot;
    return {};
}

bool CaptureStateMachine::recording() const noexcept { return current_.has_value(); }
const std::optional<Metadata>& CaptureStateMachine::current_metadata() const noexcept { return current_; }

void CaptureStateMachine::reset() noexcept {
    current_.reset();
    last_good_.reset();
    stalled_seconds_ = 0.0;
    playback_advanced_ = false;
    unavailable_since_.reset();
    paused_samples_ = 0;
    pending_seek_direction_ = 0;
}

Logger::Logger(std::filesystem::path path) : path_(std::move(path)) {
    std::filesystem::create_directories(path_.parent_path());
}

void Logger::info(const std::string& message) { write("info", message); }
void Logger::warn(const std::string& message) { write("warn", message); }
void Logger::error(const std::string& message) { write("error", message); }

void Logger::write(const char* level, const std::string& message) {
    std::lock_guard lock(mutex_);
    const std::string line = "[" + timestamp() + "] [" + level + "] " + message;
    std::ofstream output(path_, std::ios::app);
    output << line << '\n';
    if (std::string(level) == "info") std::cout << message << std::endl;
    else std::cerr << "[" << level << "] " << message << '\n';
}

void Logger::print_tail(std::size_t lines) const {
    std::lock_guard lock(mutex_);
    std::ifstream input(path_);
    std::vector<std::string> content;
    std::string line;
    while (std::getline(input, line)) content.push_back(line);
    const std::size_t first = content.size() > lines ? content.size() - lines : 0;
    for (std::size_t index = first; index < content.size(); ++index) std::cout << content[index] << '\n';
}

AppleMusicClient::AppleMusicClient() : playback_(kLiveSnapshotScript) {}

Snapshot AppleMusicClient::snapshot() {
    Snapshot snapshot;
    try {
        const auto result = playback_.read();
        snapshot.observed_at = std::chrono::steady_clock::now();
        if (!result) return snapshot;
        const auto fields = split(trim(*result), kFieldSeparator);
        if (fields.size() < 3 || fields[0] != "1") return snapshot;
        snapshot.query_ok = true;
        snapshot.music_running = fields[1] == "1";
        const std::string state = fields[2];
        snapshot.state = state == "playing" ? PlayerState::playing :
                         state == "paused" ? PlayerState::paused : PlayerState::stopped;
        if (fields.size() > 3) snapshot.position_seconds = parse_double(fields[3]);
        if (fields.size() < 10) return snapshot;
        auto& metadata = snapshot.metadata;
        metadata.id = fields[4];
        metadata.title = fields[5];
        metadata.artist = fields[6];
        metadata.album = fields[7];
        metadata.duration_seconds = parse_double(fields[8]);
        metadata.source_path = fields[9];
        snapshot.inaudible_music_output = fields.size() > 10 && fields[10] == "1";
        if (metadata.id.empty()) {
            metadata.id = metadata.title + "\x1f" + metadata.artist + "\x1f" +
                          metadata.album + "\x1f" + std::to_string(static_cast<int>(metadata.duration_seconds));
        }
    } catch (...) {
        snapshot.observed_at = std::chrono::steady_clock::now();
        snapshot.query_ok = false;
    }
    return snapshot;
}

Metadata AppleMusicClient::enrich_metadata(const Metadata& base) const {
    try {
        const auto result = run_process({"/usr/bin/osascript", "-e", kMetadataScript}, true,
                                        std::chrono::seconds(10));
        const auto fields = split(trim(result.output), kFieldSeparator);
        if (fields.size() < 19 || fields[0] != "1" || fields[1] != "1") return base;
        Metadata metadata = base;
        const std::string observed_id = fields[4];
        if (!base.id.empty() && !observed_id.empty() && base.id != observed_id) return base;
        metadata.id = observed_id.empty() ? base.id : observed_id;
        metadata.title = fields[5].empty() ? base.title : fields[5];
        metadata.artist = fields[6].empty() ? base.artist : fields[6];
        metadata.album = fields[7].empty() ? base.album : fields[7];
        metadata.album_artist = fields[8];
        metadata.composer = fields[9];
        metadata.genre = fields[10];
        metadata.lyrics = fields[11];
        const double duration = parse_double(fields[12]);
        if (duration > 0.0) metadata.duration_seconds = duration;
        metadata.year = parse_int(fields[13]);
        metadata.track_number = parse_int(fields[14]);
        metadata.track_count = parse_int(fields[15]);
        metadata.disc_number = parse_int(fields[16]);
        metadata.disc_count = parse_int(fields[17]);
        metadata.bpm = parse_int(fields[18]);
        return metadata;
    } catch (...) {
        return base;
    }
}

std::optional<std::filesystem::path> AppleMusicClient::export_artwork(
    Metadata& expected, const std::filesystem::path& destination_base,
    std::string* error_message) const {
    std::error_code error;
    std::string last_error = "unknown artwork export error";
    std::filesystem::remove(destination_base, error);
    for (int attempt = 0; attempt < 5; ++attempt) {
        try {
            run_process({"/usr/bin/osascript", "-e", kArtworkScript,
                         destination_base.string(),
                         expected.id.find('\x1f') == std::string::npos ? expected.id : ""},
                        true, std::chrono::seconds(10));
            if (!std::filesystem::is_regular_file(destination_base) ||
                std::filesystem::file_size(destination_base) == 0) {
                throw std::runtime_error("Apple Music returned empty artwork");
            }

            const auto mime = trim(run_process({"/usr/bin/file", "-b", "--mime-type", destination_base.string()}).output);
            std::string extension = ".img";
            if (mime == "image/jpeg") extension = ".jpg";
            else if (mime == "image/png") extension = ".png";
            else if (mime == "image/tiff") extension = ".tiff";
            else if (mime == "image/gif") extension = ".gif";
            const auto final_path = destination_base.string() + extension;
            move_file(destination_base, final_path);
            return std::filesystem::path(final_path);
        } catch (const std::exception& exception) {
            last_error = exception.what();
            std::filesystem::remove(destination_base, error);
            if (attempt < 4) std::this_thread::sleep_for(std::chrono::milliseconds(500));
        } catch (...) {
            last_error = "unknown artwork export error";
            std::filesystem::remove(destination_base, error);
            if (attempt < 4) std::this_thread::sleep_for(std::chrono::milliseconds(500));
        }
    }
    if (expected.source_path.empty() || std::filesystem::is_directory(expected.source_path, error)) {
        try {
            const auto result = run_process({"/usr/bin/osascript", "-l", "JavaScript", "-e", kMusicAutomation,
                "catalogArtwork", metadata_query(expected), destination_base.string()}, true, std::chrono::seconds(20));
            if (std::filesystem::is_regular_file(destination_base) && std::filesystem::file_size(destination_base) > 0) {
                const auto mime = trim(run_process({"/usr/bin/file", "-b", "--mime-type", destination_base.string()}).output);
                if (mime == "image/jpeg" || mime == "image/png") {
                    const auto dest = destination_base.string() + (mime == "image/jpeg" ? ".jpg" : ".png");
                    move_file(destination_base, dest);
                    expected.catalog_details_json = result.output;
                    return dest;
                }
            }
        } catch (const std::exception& failure) {
            last_error = failure.what();
        }
    }
    std::filesystem::remove(destination_base, error);
    if (error_message) *error_message = last_error;
    return std::nullopt;
}

std::optional<std::string> capture_input_issue(const std::filesystem::path& diagnostics) {
    std::ifstream input(diagnostics);
    if (!input) return "recording diagnostics are unavailable";
    for (std::string line; std::getline(input, line);) {
        if (line.find("coreaudio: unhandled buffer overrun") != std::string::npos ||
            line.find("buffer size insufficient; buffered samples were dropped") != std::string::npos)
            return "CoreAudio input samples were dropped";
    }
    if (input.bad()) return "recording diagnostics could not be read";
    return std::nullopt;
}

Recorder::Recorder(Logger& logger) : logger_(logger) {}

Recorder::~Recorder() {
    try { stop(); } catch (...) {}
}

void Recorder::start(const std::string& device, const std::filesystem::path& output) {
    if (pid_ > 0) throw std::runtime_error("recorder is already running");
    std::filesystem::create_directories(output.parent_path());
    const auto log = output.string() + ".sox.log";
    pid_ = start_recorder_process({"sox", "--buffer", "131072", "--no-show-progress", "-V2", "-t", "coreaudio", device,
                                   "-b", "24", "-c", "2", "-G", output.string()}, log);
    std::this_thread::sleep_for(std::chrono::milliseconds(300));
    int status = 0;
    const pid_t result = waitpid(pid_, &status, WNOHANG);
    if (result == pid_) {
        pid_ = -1;
        std::ifstream diagnostics(log);
        std::string detail((std::istreambuf_iterator<char>(diagnostics)),
                           std::istreambuf_iterator<char>());
        if (detail.find("can not open audio device") != std::string::npos) {
            throw std::runtime_error(
                "CoreAudio device '" + device + "' could not be opened. If Loopback supplies "
                "this virtual device, open Loopback first, then run mcat --test. SoX log: " + log);
        }
        throw std::runtime_error("SoX could not open the configured device; see " + log);
    }
}

void Recorder::stop() {
    if (pid_ <= 0) return;
    const pid_t child = pid_;
    kill(child, SIGINT);
    int status = 0;
    for (int attempt = 0; attempt < 100; ++attempt) {
        const pid_t result = waitpid(child, &status, WNOHANG);
        if (result == child || (result < 0 && errno == ECHILD)) {
            pid_ = -1;
            return;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(50));
    }
    kill(child, SIGTERM);
    for (int attempt = 0; attempt < 20; ++attempt) {
        if (waitpid(child, &status, WNOHANG) == child) {
            pid_ = -1;
            logger_.warn("SoX required SIGTERM to stop");
            return;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(50));
    }
    kill(child, SIGKILL);
    waitpid(child, &status, 0);
    pid_ = -1;
    throw std::runtime_error("SoX did not stop cleanly and was killed");
}

bool Recorder::running() {
    if (pid_ <= 0) return false;
    int status = 0;
    const pid_t result = waitpid(pid_, &status, WNOHANG);
    if (result == 0) return true;
    pid_ = -1;
    return false;
}

int Recorder::pid() const noexcept { return pid_; }

Processor::Processor(Config config, Logger& logger)
    : config_(std::move(config)), logger_(logger), worker_([this](std::stop_token stop) { run(stop); }) {}

Processor::~Processor() {
    try { finish(); } catch (...) {}
}

void Processor::enqueue(ProcessingJob job) {
    std::lock_guard lock(mutex_);
    if (!accepting_) throw std::runtime_error("processor is no longer accepting jobs");
    if (jobs_.size() >= 8) throw std::runtime_error("post-processing queue is full");
    jobs_.push(std::move(job));
    cv_.notify_one();
}

void Processor::rethrow_if_failed() {
    std::lock_guard lock(mutex_);
    if (failure_) std::rethrow_exception(failure_);
}

void Processor::finish() {
    {
        std::lock_guard lock(mutex_);
        if (!accepting_ && !worker_.joinable()) {
            if (failure_) std::rethrow_exception(failure_);
            return;
        }
        accepting_ = false;
    }
    cv_.notify_all();
    if (worker_.joinable()) worker_.join();
    rethrow_if_failed();
}

void Processor::run(std::stop_token stop) {
    while (true) {
        ProcessingJob job;
        {
            std::unique_lock lock(mutex_);
            cv_.wait(lock, stop, [this] { return !jobs_.empty() || !accepting_; });
            if (jobs_.empty()) {
                if (!accepting_ || stop.stop_requested()) return;
                continue;
            }
            job = std::move(jobs_.front());
            jobs_.pop();
        }
        try {
            process(std::move(job));
        } catch (...) {
            std::lock_guard lock(mutex_);
            if (!failure_) failure_ = std::current_exception();
            accepting_ = false;
            return;
        }
    }
}

namespace {

class ScopeExit {
public:
    explicit ScopeExit(std::function<void()> cleanup) : cleanup_(std::move(cleanup)) {}
    ~ScopeExit() { cleanup_(); }
    ScopeExit(const ScopeExit&) = delete;
    ScopeExit& operator=(const ScopeExit&) = delete;

private:
    std::function<void()> cleanup_;
};

void remove_temporary_file(const std::filesystem::path& file, Logger& logger) {
    std::error_code error;
    std::filesystem::remove(file, error);
    if (error) logger.error("Could not remove " + file.string() + ": " + error.message());
}

// Link a completed file into the library without replacing an earlier take.
// Some removable volumes do not support hard links.
bool publish_if_absent(const std::filesystem::path& staged, const std::filesystem::path& destination) {
    std::error_code error;
    std::filesystem::create_hard_link(staged, destination, error);
    if (!error) return true;
    if (error == std::errc::file_exists) return false;
    return std::filesystem::copy_file(staged, destination, std::filesystem::copy_options::skip_existing);
}

enum class MidiContent { invalid, empty, notes };

MidiContent read_midi_track(std::istream& input, std::uint32_t remaining) {
    const auto byte = [&]() -> int {
        if (!remaining) return -1;
        --remaining;
        return input.get();
    };
    const auto variable = [&]() -> std::optional<unsigned> {
        unsigned value = 0;
        for (int i = 0; i < 4; ++i) {
            const int b = byte();
            if (b < 0) break;
            value = (value << 7) | (b & 127);
            if (b < 128) return value;
        }
        return std::nullopt;
    };
    int running = 0;
    bool found = false;
    while (remaining) {
        if (!variable()) break;
        int first = byte();
        if (first < 0) break;
        if (first == 0xff || first == 0xf0 || first == 0xf7) {
            running = 0;
            const auto meta = first == 0xff ? byte() : -1;
            if (first == 0xff && meta < 0) break;
            const auto size = variable();
            if (!size || *size > remaining) break;
            if (meta == 0x2f) {
                if (*size || remaining) break;
                return found ? MidiContent::notes : MidiContent::empty;
            }
            if (*size && !input.seekg(*size, std::ios::cur)) break;
            remaining -= *size;
            continue;
        }
        if (first >= 0x80) {
            if (first >= 0xf0) break;
            running = first;
            first = byte();
        }
        if (!running || first < 0 || first >= 128) break;
        const int kind = running >> 4;
        if (kind != 0xc && kind != 0xd) {
            const int second = byte();
            if (second < 0 || second >= 128) break;
            if (kind == 9 && second > 0) found = true;
        }
    }
    return MidiContent::invalid;
}

MidiContent midi_content(const std::filesystem::path& file) {
    std::ifstream input(file, std::ios::binary | std::ios::ate);
    const auto end = input.tellg();
    input.seekg(0);
    std::array<unsigned char, 14> header{};
    if (!input.read(reinterpret_cast<char*>(header.data()), header.size()) ||
        std::memcmp(header.data(), "MThd\0\0\0\6", 8) != 0 || header[8] || header[9] > 2 ||
        (!header[12] && !header[13])) return MidiContent::invalid;
    const unsigned tracks = (header[10] << 8) | header[11];
    bool found = false;
    for (unsigned i = 0; i < tracks; ++i) {
        std::array<unsigned char, 8> chunk{};
        if (!input.read(reinterpret_cast<char*>(chunk.data()), chunk.size()) ||
            std::memcmp(chunk.data(), "MTrk", 4) != 0) return MidiContent::invalid;
        std::uint32_t length = 0;
        for (unsigned j = 4; j < chunk.size(); ++j) length = (length << 8) | chunk[j];
        if (!length || length > end - input.tellg()) return MidiContent::invalid;
        const auto content = read_midi_track(input, length);
        if (content == MidiContent::invalid) return content;
        if (content == MidiContent::notes) found = true;
    }
    if (!tracks || input.tellg() != end) return MidiContent::invalid;
    return found ? MidiContent::notes : MidiContent::empty;
}

std::optional<PublishedFile> transcribe_midi(
    const ProcessingJob& job, const std::filesystem::path& audio, const std::filesystem::path& midi_folder,
    const std::string& name, Logger& logger, CaptureResult& result, double leading_trim = 0.0,
    std::optional<double> target_duration = std::nullopt) {
    const auto empty = [&]() -> std::optional<PublishedFile> {
        logger.warn("Transkun returned no played notes for " + job.metadata.title);
        result = CaptureResult::no_midi_notes;
        return std::nullopt;
    };
    if (auto saved = previous_publication(job, "midi", midi_folder)) {
        const auto content = midi_content(saved->path);
        if (content == MidiContent::notes) return saved;
        if (content == MidiContent::empty) return empty();
    }
    auto wav = job.raw_flac;
    wav.replace_extension(".transkun.wav");
    auto midi = job.raw_flac;
    midi.replace_extension(".transkun.mid");
    const ScopeExit cleanup([&] {
        remove_temporary_file(wav, logger);
        remove_temporary_file(midi, logger);
    });

    std::string settings;
    try {
        if (executable_exists("python3")) {
            const auto prepared = trim(run_process({"python3", "-c", kMidiInput, "prepare", audio.string(), wav.string(),
                std::to_string(leading_trim), target_duration ? std::to_string(*target_duration) : ""}, true,
                std::chrono::hours(1)).output);
            const auto newline = prepared.rfind('\n');
            if (newline == std::string::npos) throw std::runtime_error("missing MIDI input settings");
            logger.info(prepared.substr(0, newline));
            settings = prepared.substr(newline + 1);
        } else {
            const char* mode = std::getenv("MCAT_MIDI_INPUT");
            if ((mode && std::string_view(mode) == "center") || std::getenv("MCAT_MIDI_EQ_CURVE"))
                throw std::runtime_error("selected MIDI processing requires python3");
            std::vector<std::string> args{"ffmpeg", "-v", "error", "-nostdin", "-y"};
            if (leading_trim > 0) args.insert(args.end(), {"-ss", std::to_string(leading_trim)});
            args.insert(args.end(), {"-i", audio.string()});
            if (target_duration) args.insert(args.end(), {"-t", std::to_string(*target_duration)});
            args.insert(args.end(), {"-map", "0:a:0", "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le", wav.string()});
            run_process(args);
            logger.info("MIDI input: stereo, python3 unavailable");
            settings = R"({"channels":"stereo"})";
        }
        run_process({"transkun", wav.string(), midi.string()}, true, std::chrono::hours(1), CommandOutput::diagnostic_tail);
        const auto content = midi_content(midi);
        if (content == MidiContent::empty) return empty();
        if (content == MidiContent::invalid) throw std::runtime_error("missing or incomplete MIDI output");
    } catch (const std::exception& exception) {
        logger.warn("Transkun failed for " + job.metadata.title + ": " + exception.what());
        return std::nullopt;
    }

    std::filesystem::create_directories(midi_folder);
    for (int take = 0; take < 10000; ++take) {
        const auto stem = take == 0 ? name : name + " (" + std::to_string(take) + ")";
        const auto destination = midi_folder / (stem + ".mid");
        if (std::filesystem::exists(destination)) continue;
        remember_publication(job, "midi", midi, destination, settings);
        if (publish_if_absent(midi, destination)) {
            logger.info("MIDI transcription: " + destination.string());
            return PublishedFile{destination, settings};
        }
    }
    throw std::runtime_error("cannot allocate a MIDI filename for " + name);
}

void write_cover(const ProcessingJob& job, const std::filesystem::path& destination, Logger& logger) {
    const auto staged = std::filesystem::path(job.raw_flac.string() + ".cover.jpg");
    const ScopeExit cleanup([&] { remove_temporary_file(staged, logger); });
    run_process({"ffmpeg", "-v", "error", "-y", "-i", job.artwork.value().string(),
                 "-frames:v", "1", staged.string()});
    publish_if_absent(staged, destination);
}

using FileRevision = std::array<std::uint64_t, 4>;

std::optional<FileRevision> file_revision(const std::filesystem::path& path) {
    struct stat info{};
    if (::stat(path.c_str(), &info) != 0 || !S_ISREG(info.st_mode)) return std::nullopt;
    return FileRevision{static_cast<std::uint64_t>(info.st_dev), static_cast<std::uint64_t>(info.st_ino),
                        static_cast<std::uint64_t>(info.st_ctimespec.tv_sec),
                        static_cast<std::uint64_t>(info.st_ctimespec.tv_nsec)};
}

void apply_folder_icon(const std::filesystem::path& folder, const std::filesystem::path& cover,
                       Logger& logger) {
    const auto source = file_revision(cover);
    if (!source) return;
    const auto installed_icon = [&]() -> std::optional<FileRevision> {
        std::array<unsigned char, 32> finder_info{};
        if (getxattr(folder.c_str(), "com.apple.FinderInfo", finder_info.data(), finder_info.size(),
                     0, XATTR_NOFOLLOW) != static_cast<ssize_t>(finder_info.size()) ||
            !(finder_info[8] & 0x04)) return std::nullopt; // Finder's kHasCustomIcon flag.
        const auto icon = folder / "Icon\r";
        if (getxattr(icon.c_str(), "com.apple.ResourceFork", nullptr, 0, 0, XATTR_NOFOLLOW) <= 0)
            return std::nullopt;
        return file_revision(icon);
    };
    constexpr char stamp[] = "org.musiccat.cover-icon-v1";
    std::array<FileRevision, 2> saved{};
    const auto before = installed_icon();
    if (before) {
        const auto bytes = getxattr(folder.c_str(), stamp, saved.data(), sizeof(saved), 0, XATTR_NOFOLLOW);
        if (bytes == static_cast<ssize_t>(sizeof(saved)) && saved[0] == *source && saved[1] == *before)
            return;
    }
    auto after = set_native_folder_icon(folder, cover) ? installed_icon() : std::nullopt;
    if (!after && executable_exists("fileicon") &&
        run_process({"fileicon", "set", folder.string(), cover.string()}, false).status == 0)
        after = installed_icon();
    if (!after) {
        logger.warn("Could not apply the cover to " + folder.string());
        return;
    }
    // The cache is optional on volumes that cannot store extended attributes.
    if (file_revision(cover) == source) {
        saved = {*source, *after};
        setxattr(folder.c_str(), stamp, saved.data(), sizeof(saved), 0, XATTR_NOFOLLOW);
    }
}

void keep_midi_cover(const ProcessingJob& job, const std::filesystem::path& midi_folder, Logger& logger) {
    const auto cover = midi_folder / "Cover.jpg";
    try {
        if (!std::filesystem::exists(cover)) {
            const auto album_cover = midi_folder.parent_path() / "Cover.jpg";
            if (std::filesystem::is_regular_file(album_cover)) {
                std::filesystem::copy_file(album_cover, cover, std::filesystem::copy_options::skip_existing);
            } else if (job.artwork && std::filesystem::is_regular_file(*job.artwork)) {
                write_cover(job, cover, logger);
            }
        }
        apply_folder_icon(midi_folder.parent_path(), cover, logger);
        apply_folder_icon(midi_folder, cover, logger);
    } catch (const std::exception& exception) {
        logger.warn("Could not save MIDI folder artwork for " + job.metadata.title + ": " + exception.what());
    }
}

std::optional<std::filesystem::path> transcribe_score(const ProcessingJob& job, const std::filesystem::path& midi,
                      const std::filesystem::path& album, const std::string& name, Logger& logger) {
    const auto folder = album / "score";
    if (auto saved = previous_publication(job, "score", folder)) return saved->path;
    const char* disabled = std::getenv("MUSICCAT_DISABLE_MIDISCRIBE");
    if (!disabled) disabled = std::getenv("MUSICCAT_DISABLE_MIDI2SCORE");
    if ((disabled && std::string_view(disabled) == "1") || !executable_exists("midiscribe")) return std::nullopt;
    if (run_process({"midiscribe", "--status"}, false, std::chrono::seconds(15)).status != 0) return std::nullopt;

    auto score = job.raw_flac;
    score.replace_extension(".midiscribe.musicxml");
    const ScopeExit cleanup([&] { remove_temporary_file(score, logger); });
    try {
        run_process({"midiscribe", midi.string(), score.string(), "--title", job.metadata.title,
                     "--composer", job.metadata.composer, "--artist", job.metadata.artist},
                    true, std::chrono::hours(2), CommandOutput::diagnostic_tail);
        if (!std::filesystem::is_regular_file(score) || std::filesystem::file_size(score) == 0) {
            throw std::runtime_error("midiscribe did not create a MusicXML file");
        }
        std::filesystem::create_directories(folder);
        const auto destination = unique_path(folder / (name + ".musicxml"));
        remember_publication(job, "score", score, destination);
        move_file(score, destination);
        apply_folder_icon(folder, album / "Cover.jpg", logger);
        logger.info("Score transcription: " + destination.string());
        return destination;
    } catch (const std::exception& exception) {
        logger.warn("Optional midiscribe conversion failed: " + std::string(exception.what()));
        return std::nullopt;
    }
}

CaptureResult publish_capture(const Config& config, const ProcessingJob& job, Logger& logger,
                     double leading_trim, double target_duration) {
    auto result = CaptureResult::processed;
    const auto album_folder = recording_album_folder(config, job.metadata);
    const std::string requested_name = sanitize_component(job.metadata.title);
    const auto midi_folder = album_folder / "midi";
    if (config.mode == RecordingMode::midi_only) {
        if (auto midi = transcribe_midi(job, job.raw_flac, midi_folder, requested_name, logger, result, leading_trim, target_duration)) {
            keep_midi_cover(job, midi_folder, logger);
            Artifacts artifacts{{"midi", midi->path}};
            const auto cover = midi_folder / "Cover.jpg";
            if (std::filesystem::is_regular_file(cover)) artifacts["cover"] = cover;
            save_album(config, album_folder, job.metadata, artifacts, job.artwork.has_value() || artifacts.contains("cover"), midi->input);
        }
        return result;
    }

    const auto flac_folder = album_folder / "flac";
    std::filesystem::create_directories(flac_folder);

    const auto saved_flac = previous_publication(job, "flac", flac_folder);
    const auto saved_m4a = previous_publication(job, "m4a", album_folder);
    std::string final_name = requested_name;
    for (int suffix = 0; ; ++suffix) {
        if (suffix > 0) final_name = requested_name + " (" + std::to_string(suffix) + ")";
        const auto m4a = album_folder / (final_name + ".m4a");
        const auto flac = flac_folder / (final_name + ".flac");
        if ((!std::filesystem::exists(m4a) || (saved_m4a && saved_m4a->path == m4a)) &&
            (!std::filesystem::exists(flac) || (saved_flac && saved_flac->path == flac))) break;
    }

    const auto processed_flac = job.raw_flac.parent_path() / (job.raw_flac.stem().string() + ".metadata.flac");
    const auto processed_m4a = job.raw_flac.parent_path() / (job.raw_flac.stem().string() + ".metadata.m4a");
    const auto final_flac = flac_folder / (final_name + ".flac");
    const auto final_m4a = album_folder / (final_name + ".m4a");
    const bool write_flac = !saved_flac || saved_flac->path != final_flac;
    const bool write_m4a = !saved_m4a || saved_m4a->path != final_m4a;
    const bool has_artwork = job.artwork && std::filesystem::is_regular_file(*job.artwork);

    std::vector<std::string> flac_args = {"ffmpeg", "-v", "error", "-y"};
    if (leading_trim > 0.0) flac_args.insert(flac_args.end(), {"-ss", std::to_string(leading_trim)});
    flac_args.insert(flac_args.end(), {"-i", job.raw_flac.string()});
    if (has_artwork) {
        flac_args.insert(flac_args.end(), {"-i", job.artwork->string(), "-map", "0:a:0", "-map", "1:v:0"});
    } else {
        flac_args.insert(flac_args.end(), {"-map", "0:a:0"});
    }
    flac_args.insert(flac_args.end(), {"-t", std::to_string(target_duration)});
    flac_args.insert(flac_args.end(), {"-c:a", "flac"});
    if (has_artwork) flac_args.insert(flac_args.end(), {"-c:v", "mjpeg", "-disposition:v:0", "attached_pic"});
    append_metadata(flac_args, job.metadata);
    flac_args.push_back(processed_flac.string());
    if (write_flac) run_process(flac_args);

    std::vector<std::string> m4a_args = {"ffmpeg", "-v", "error", "-y"};
    if (leading_trim > 0.0) m4a_args.insert(m4a_args.end(), {"-ss", std::to_string(leading_trim)});
    m4a_args.insert(m4a_args.end(), {"-i", job.raw_flac.string()});
    if (has_artwork) {
        m4a_args.insert(m4a_args.end(), {"-i", job.artwork->string(), "-map", "0:a:0", "-map", "1:v:0"});
    } else {
        m4a_args.insert(m4a_args.end(), {"-map", "0:a:0"});
    }
    m4a_args.insert(m4a_args.end(), {"-t", std::to_string(target_duration)});
    m4a_args.insert(m4a_args.end(), {"-c:a", "aac", "-b:a", "256k"});
    if (has_artwork) m4a_args.insert(m4a_args.end(), {"-c:v", "mjpeg", "-disposition:v:0", "attached_pic"});
    append_metadata(m4a_args, job.metadata);
    m4a_args.push_back(processed_m4a.string());
    if (write_m4a) run_process(m4a_args);
    if (write_flac) {
        remember_publication(job, "flac", processed_flac, final_flac);
        if (!publish_if_absent(processed_flac, final_flac)) throw std::runtime_error("archive FLAC path already in use");
        remove_temporary_file(processed_flac, logger);
    }
    if (write_m4a) {
        remember_publication(job, "m4a", processed_m4a, final_m4a);
        if (!publish_if_absent(processed_m4a, final_m4a)) throw std::runtime_error("archive M4A path already in use");
        remove_temporary_file(processed_m4a, logger);
    }

    const auto cover = album_folder / "Cover.jpg";
    if (has_artwork && !std::filesystem::exists(cover)) write_cover(job, cover, logger);
    apply_folder_icon(album_folder, cover, logger);

    Artifacts artifacts{{"m4a", final_m4a}, {"flac", final_flac}};
    std::string midi_input;
    if (std::filesystem::is_regular_file(album_folder / "Cover.jpg")) artifacts["cover"] = album_folder / "Cover.jpg";
    if (transkun_available()) {
        try {
            const auto midi = transcribe_midi(job, final_flac, midi_folder, final_name, logger, result);
            if (midi) {
                artifacts["midi"] = midi->path;
                midi_input = midi->input;
                apply_folder_icon(midi_folder, album_folder / "Cover.jpg", logger);
                if (auto score = transcribe_score(job, midi->path, album_folder, final_name, logger)) artifacts["score"] = *score;
            }
        } catch (const std::exception& exception) {
            logger.warn("Optional Transkun transcription failed: " + std::string(exception.what()));
        }
    }

    save_album(config, album_folder, job.metadata, artifacts, has_artwork || artifacts.contains("cover"), midi_input);
    logger.info("Saved: " + final_m4a.string());
    logger.info("Lossless archive: " + final_flac.string());
    return result;
}

} // namespace

std::optional<std::string> capture_clipping_issue(const std::filesystem::path& audio, double trim,
                                                  double duration, double peak_db) {
    // A positive count from the recorder also catches a single truncated sample.
    const std::filesystem::path diagnostics = audio.string() + ".sox.log";
    if (std::filesystem::exists(diagnostics)) {
        std::ifstream input(diagnostics);
        static const std::regex clipped(R"( WARN [^:]+: .*?clipped ([1-9][0-9]*) samples?\b)");
        for (std::string line; std::getline(input, line);) {
            std::smatch match;
            if (std::regex_search(line, match, clipped))
                return "digital clipping reported by SoX (clipped samples: " + match[1].str() + ")";
        }
        if (!input.eof()) throw std::runtime_error("could not read the recording's SoX diagnostics");
    }
    // volumedetect rounds to 0.1 dB. Only its highest bin can contain a digital rail.
    if (!std::isfinite(peak_db) || peak_db < -0.05) return std::nullopt;

    // Inspect original channels at their native rate. Summing channels or resampling can hide rail plateaus.
    const auto* path = reinterpret_cast<const UInt8*>(audio.c_str());
    CFURLRef url = CFURLCreateFromFileSystemRepresentation(nullptr, path, audio.native().size(), false);
    if (!url) throw std::runtime_error("could not open capture for clipping inspection");
    const ScopeExit release_url([&] { CFRelease(url); });
    ExtAudioFileRef reader = nullptr;
    auto check = [](OSStatus status) {
        if (status != noErr)
            throw std::runtime_error("could not inspect captured PCM for clipping (Core Audio " +
                                     std::to_string(status) + ")");
    };
    check(ExtAudioFileOpenURL(url, &reader));
    const ScopeExit close_reader([&] { ExtAudioFileDispose(reader); });
    AudioStreamBasicDescription source{};
    UInt32 size = sizeof(source);
    check(ExtAudioFileGetProperty(reader, kExtAudioFileProperty_FileDataFormat, &size, &source));
    const auto channels = source.mChannelsPerFrame;
    const double rate = source.mSampleRate;
    if (!channels || channels > 64 || !std::isfinite(rate) || rate <= 0 || rate > 768000 ||
        !std::isfinite(trim) || trim < 0 || !std::isfinite(duration) || duration <= 0)
        throw std::runtime_error("invalid capture format or clipping inspection interval");
    AudioStreamBasicDescription pcm{};
    pcm.mSampleRate = rate;
    pcm.mFormatID = kAudioFormatLinearPCM;
    pcm.mFormatFlags = kAudioFormatFlagsNativeFloatPacked;
    pcm.mChannelsPerFrame = channels;
    pcm.mBitsPerChannel = 32;
    pcm.mFramesPerPacket = 1;
    pcm.mBytesPerPacket = pcm.mBytesPerFrame = channels * sizeof(float);
    check(ExtAudioFileSetProperty(reader, kExtAudioFileProperty_ClientDataFormat, sizeof(pcm), &pcm));
    if (trim > 0) check(ExtAudioFileSeek(reader, std::llround(trim * rate)));
    const auto limit = std::llround(duration * rate);
    // A rail plateau of at least 0.15 ms distinguishes hard saturation from a single full-scale peak.
    const unsigned minimum = std::max(3u, static_cast<unsigned>(std::ceil(rate * 0.00015)));
    constexpr float rail = 32767.0f / 32768.0f;  // Positive full scale of 16-bit PCM.
    std::vector<float> samples(8192 * channels), previous(channels);
    std::vector<unsigned> run(channels);
    std::vector<bool> sharp_entry(channels);
    long long read = 0;
    while (read < limit) {
        UInt32 frames = static_cast<UInt32>(std::min<long long>(8192, limit - read));
        AudioBufferList buffers{1, {{channels, frames * pcm.mBytesPerFrame, samples.data()}}};
        check(ExtAudioFileRead(reader, &frames, &buffers));
        if (!frames) break;
        for (UInt32 f = 0; f < frames; ++f) {
            for (UInt32 ch = 0; ch < channels; ++ch) {
                const float sample = samples[f * channels + ch];
                if (std::abs(sample) < rail) {
                    run[ch] = 0;
                } else {
                    if (run[ch] && sample == previous[ch]) {
                        ++run[ch];
                    } else {
                        run[ch] = 1;
                        sharp_entry[ch] = (read || f) && std::abs(sample - previous[ch]) > 0.001f;
                    }
                    // A hard corner followed by three identical rail samples also catches short clipped transients.
                    if (run[ch] >= minimum || (sharp_entry[ch] && run[ch] >= 3)) {
                        const double at = (read + f + 1 - run[ch]) / rate;
                        return "digital clipping on channel " + std::to_string(ch + 1) + " at " +
                               std::to_string(at) + " s (" + std::to_string(run[ch]) +
                               " consecutive full-scale samples)";
                    }
                }
                previous[ch] = sample;
            }
        }
        read += frames;
    }
    if (!read) throw std::runtime_error("empty capture during clipping inspection");
    return std::nullopt;
}

CaptureResult finish_checked_capture(const Config& config, const std::filesystem::path& checkpoint,
                            const std::string& id, Logger& logger) {
    double leading_trim = 0.0, target_duration = 0.0;
    auto job = load_checked_capture(config, checkpoint, id, leading_trim, target_duration);
    if (!job.clipping_checked) {
        if (auto issue = capture_clipping_issue(job.raw_flac, leading_trim, target_duration))
            throw ClippedCapture(*issue);
    }
    logger.info("Processing queued audio: " + id + " " + job.metadata.title);
    return publish_capture(config, job, logger, leading_trim, target_duration);
}

void Processor::process(ProcessingJob job) {
    const bool midi_only = config_.mode == RecordingMode::midi_only;
    const ScopeExit discard_midi_capture([&] {
        if (midi_only) {
            remove_temporary_file(job.raw_flac, logger_);
            remove_temporary_file(job.raw_flac.string() + ".sox.log", logger_);
            if (job.artwork) remove_temporary_file(*job.artwork, logger_);
        }
    });
    if (job.enrichment.valid()) {
        const std::string source_path = job.metadata.source_path;
        auto enrichment = job.enrichment.get();
        job.metadata = std::move(enrichment.metadata);
        if (job.metadata.source_path.empty()) job.metadata.source_path = source_path;
        job.artwork = std::move(enrichment.artwork);
        if (!job.artwork && !enrichment.artwork_error.empty()) {
            logger_.warn("Artwork unavailable: " + enrichment.artwork_error);
        }
    }
    if (!std::filesystem::is_regular_file(job.raw_flac)) {
        throw std::runtime_error("recording file is missing: " + job.raw_flac.string());
    }

    auto reject = [&](const std::string& reason) {
        if (midi_only) {
            logger_.warn("Discarded recording: " + job.metadata.title + " (" + reason + ")");
            return;
        }
        const auto folder = config_.output / "Mcat Library" / ".Rejected";
        std::filesystem::create_directories(folder);
        const std::string stem = sanitize_component(job.metadata.title) + "--" + reason_slug(reason);
        const auto destination = unique_path(folder / (stem + ".flac"));
        move_file(job.raw_flac, destination);
        const auto recorder_log = std::filesystem::path(job.raw_flac.string() + ".sox.log");
        if (std::filesystem::exists(recorder_log)) {
            move_file(recorder_log, destination.string() + ".sox.log");
        }
        if (job.artwork && std::filesystem::exists(*job.artwork)) {
            move_file(*job.artwork, destination.string() + job.artwork->extension().string());
        }
        logger_.warn("Rejected recording retained for inspection: " + destination.string() + " (" + reason + ")");
    };

    try {
    if (!job.candidate_complete) {
        reject(job.disposition_reason);
        return;
    }

    double leading_trim = 0.0;
    double target_duration = job.metadata.duration_seconds;
    bool source_correlated = false;
    const std::filesystem::path source(job.metadata.source_path);
    if (::strcasecmp(source.extension().c_str(), ".m4p") != 0 && std::filesystem::is_regular_file(source)) {
        try {
            const SourceAlignment alignment = align_to_downloaded_source(
                job.metadata.source_path, job.raw_flac, job.metadata.duration_seconds);
            leading_trim = alignment.leading_seconds;
            source_correlated = true;
            logger_.info("Source correlation: trim " + std::to_string(alignment.leading_seconds) +
                         " s, envelope " + std::to_string(alignment.envelope_score) +
                         ", waveform " + std::to_string(alignment.waveform_score));
        } catch (const std::exception& exception) {
            logger_.warn("Local source could not be decoded for correlation; using player-position alignment: " +
                         std::string(exception.what()));
        }
    }
    if (!source_correlated && job.leading_trim_seconds) {
        leading_trim = *job.leading_trim_seconds;
        target_duration += kPositionAlignedTailSeconds;
        logger_.info("Player-position alignment: trim " + std::to_string(leading_trim) +
                     " s with conservative tail padding");
    } else if (!source_correlated) {
        reject("playback beginning could not be aligned");
        return;
    }

    const double actual_duration = audio_duration(job.raw_flac);
    leading_trim = std::clamp(leading_trim, 0.0, std::max(0.0, actual_duration - 0.1));
    const double effective_duration = actual_duration - leading_trim;
    const double shortfall = job.metadata.duration_seconds - effective_duration;
    const double excess = effective_duration - job.metadata.duration_seconds;
    if (shortfall > 1.25 || excess > 5.0) {
        reject("duration mismatch: expected " + std::to_string(job.metadata.duration_seconds) +
                   "s, captured " + std::to_string(effective_duration) + "s after alignment");
        return;
    }
    const auto [mean_db, peak_db, sustained_silence] = audio_levels(job.raw_flac, leading_trim, target_duration);
    if (auto issue = capture_clipping_issue(job.raw_flac, leading_trim, target_duration, peak_db)) {
        reject(*issue);
        if (!job.checkpoint.empty()) throw ClippedCapture(*issue);
        return;
    }
    if (!std::isfinite(peak_db) || peak_db < -70.0) {
        const std::string reason = "captured audio is silent or below -70 dBFS";
        reject(reason);
        if (!job.checkpoint.empty()) throw SilentCapture(reason);
        return;
    }
    if (sustained_silence) {
        reject("near-silent interval covers at least 90% of the recording and 60 seconds");
        return;
    }
    job.clipping_checked = true;
    logger_.info("Audio QC: " + std::to_string(effective_duration) + " s, mean " +
                 std::to_string(mean_db) + " dBFS, peak " + std::to_string(peak_db) + " dBFS");

    if (!job.checkpoint.empty()) {
        save_checked_capture(config_, job, leading_trim, target_duration);
        logger_.info("Queued verified audio: " + job.metadata.id + " " + job.metadata.title);
        return;
    }
    publish_capture(config_, job, logger_, leading_trim, target_duration);
    if (!midi_only) {
        std::error_code error;
        std::filesystem::remove(job.raw_flac, error);
        std::filesystem::remove(job.raw_flac.string() + ".sox.log", error);
        if (job.artwork) std::filesystem::remove(*job.artwork, error);
    }
    } catch (const std::exception& exception) {
        if (!midi_only && std::filesystem::is_regular_file(job.raw_flac)) {
            try {
                reject("post-processing failed: " + std::string(exception.what()));
            } catch (...) {
                logger_.error("Post-processing failed and the raw capture could not be moved out of .mcat-work");
            }
        }
        throw;
    } catch (...) {
        if (!midi_only && std::filesystem::is_regular_file(job.raw_flac)) {
            try {
                reject("unknown post-processing failure");
            } catch (...) {
                logger_.error("Post-processing failed and the raw capture could not be moved out of .mcat-work");
            }
        }
        throw;
    }
}

std::filesystem::path config_path() {
    return home_path() / "Library" / "Application Support" / "MusicCat" / "config";
}

std::filesystem::path log_path() {
    return home_path() / "Library" / "Logs" / "MusicCat" / "musiccat.log";
}

Config load_config() {
    Config config{home_path() / "Music" / "MusicCat", "Apple Music Virtual Device"};
    std::filesystem::path source = config_path();
    if (!std::filesystem::exists(source)) {
        const auto legacy = home_path() / "Library" / "Caches" / "MusicCat" / "cache.txt";
        if (std::filesystem::exists(legacy)) source = legacy;
    }
    std::ifstream input(source);
    std::string line;
    while (std::getline(input, line)) {
        const auto equals = line.find('=');
        if (equals == std::string::npos) continue;
        const std::string key = trim(line.substr(0, equals));
        const std::string value = trim(line.substr(equals + 1));
        if ((key == "output" || key == "currOutputFolderPath") && !value.empty()) config.output = value;
        if ((key == "device" || key == "currVirtualDevice") && !value.empty()) config.device = value;
    }
    return config;
}

void save_config(const Config& config) {
    const auto path = config_path();
    std::filesystem::create_directories(path.parent_path());
    const auto temporary = path.string() + ".tmp";
    {
        std::ofstream output(temporary, std::ios::trunc);
        if (!output) throw std::runtime_error("cannot write MusicCat config");
        output << "output=" << config.output.string() << '\n';
        output << "device=" << config.device << '\n';
    }
    move_file(temporary, path);
}

std::filesystem::path make_work_path(const Config& config, const Metadata& metadata) {
    const auto folder = config.output / ".mcat-work";
    std::filesystem::create_directories(folder);
    return unique_path(folder / (file_timestamp() + "-" + std::to_string(getpid()) + "-" +
                                 sanitize_component(metadata.title, 100) + ".flac"));
}

std::string sanitize_component(const std::string& value, std::size_t max_bytes) {
    std::string result;
    result.reserve(std::min(value.size(), max_bytes));
    bool previous_space = false;
    const auto append = [&](std::string_view piece) {
        if (result.size() + piece.size() > max_bytes) return false;
        result.append(piece);
        return true;
    };
    for (std::size_t index = 0; index < value.size();) {
        const unsigned char character = static_cast<unsigned char>(value[index]);
        if (character < 0x80) {
            ++index;
            if (character < 32 || character == 127) continue;
            if (character == '/' || character == '\\' || character == ':' || character == '*' ||
                character == '?' || character == '"' || character == '<' || character == '>' || character == '|') {
                if (!result.empty() && result.back() != ' ' && !append(" - ")) break;
                previous_space = true;
                continue;
            }
            const bool space = std::isspace(character);
            if (space) {
                if (!previous_space && !result.empty() && !append(" ")) break;
            } else if (!append(std::string_view(value).substr(index - 1, 1))) {
                break;
            }
            previous_space = space;
            continue;
        }

        std::size_t sequence_length = character >= 0xF0 ? 4 : character >= 0xE0 ? 3 : 2;
        if ((sequence_length == 2 && character < 0xC2) || index + sequence_length > value.size()) {
            ++index;
            continue;
        }
        bool valid = true;
        for (std::size_t offset = 1; offset < sequence_length; ++offset) {
            const unsigned char continuation = static_cast<unsigned char>(value[index + offset]);
            if ((continuation & 0xC0) != 0x80) valid = false;
        }
        if (!valid) {
            ++index;
            continue;
        }
        if (!append(std::string_view(value).substr(index, sequence_length))) break;
        index += sequence_length;
        previous_space = false;
    }
    result = trim(result);
    while (!result.empty() && (result.back() == '.' || result.back() == ' ')) result.pop_back();
    return result.empty() ? "Untitled" : result;
}

void print_logo_and_version() {
    std::cout << R"( ╔╦╗┌─┐┌─┐┌┬┐    /\_/\
 ║║║│  ├─┤ │    ( •.• )
 ╩ ╩└─┘┴ ┴ ┴     / >🍪
for mac and apple music
  background recorder
)";
    std::cout << "mcat " << kVersion << "\n";
    std::cout << "designed by Ziyang Tan\n\n";
}

void configure_midi_input(const std::optional<std::string>& mode, const std::optional<std::string>& eq) {
    if (mode && setenv("MCAT_MIDI_INPUT", mode->c_str(), 1) != 0)
        throw std::system_error(errno, std::generic_category(), "setting MIDI input mode");
    if (eq) {
        const auto curve = run_process({"python3", "-c", kMidiInput, "eq", *eq});
        if (setenv("MCAT_MIDI_EQ_CURVE", trim(curve.output).c_str(), 1) != 0)
            throw std::system_error(errno, std::generic_category(), "setting MIDI EQ");
    }
}

void print_help() {
    std::cout << R"(
    mcat - Apple Music recording and dataset archiving CLI

    Usage:
      mcat <command>

    Recording:
      -r, --record              Monitor Apple Music and record clean tracks
      -m, --midi-only           Keep Transkun MIDI and its folder cover for each complete track
      -p, --playlist <name>     Record a playlist in order (MIDI and AAC when used alone)
          --buffer-size <n>     Maximum tracks in the rolling download buffer (default: 10)
          --download-quality <q>  system, aac, lossless or hi-res (system with explicit -m or -r)
          --midi-input <mode>   auto, stereo or center (default: auto)
          --midi-eq <file>      Apply a measured Hz/dB curve to the Transkun input
          --record-once         Stop after one completed or rejected attempt

    Configuration:
      -o, --output <folder>     Persistently set the output root
      -d, --device <name>       Persistently set the CoreAudio capture device
      -s, --status              Show current configuration and player state
          --models              Show optional transcription model readiness
          --list-devices        List AVFoundation audio input devices

    Diagnostics:
      -t, --test                Test tools, output, Apple Music access, and device
      -l, --log                 Print the recent MusicCat log

    General:
      -h, --help                Show this help and exit
      -v, --version             Show logo and version
          --zh                  Show Chinese help
          --ja                  Show Japanese help

    Compatibility:
      mcat ready, mcat log, mcat zh, and mcat ja remain supported.

    Notes:
      Specify exactly one command per invocation.
      For a playlist, leave Music stopped or paused. MusicCat downloads the
      tracks, starts playback and removes its downloads after verification.
      Disable Apple Music AutoMix/Crossfade before recording; overlapping
      transitions cannot be separated into complete individual tracks.
      Press Ctrl-C to stop the recording service cleanly.
      Incomplete captures go to Mcat Library/.Rejected in archive mode.
      MIDI-only mode discards the audio after each attempt and skips MusicXML.

)";
}

void print_help_zh() {
    std::cout << R"(
    mcat - Apple Music 录音与 DSP 数据集归档工具

    用法:
      mcat <命令>

    录制:
      -r, --record              监听 Apple Music 并录制完整、连续的曲目
      -m, --midi-only           逐曲用 Transkun 转录，只保存 MIDI 和 MIDI 文件夹封面
      -p, --playlist <歌单名>   按歌单顺序录制。单独使用时生成 MIDI，使用 AAC
          --buffer-size <数量>  滚动下载缓冲的曲数上限，默认 10 首
          --download-quality <档位>  system、aac、lossless 或 hi-res，显式使用 -m 或 -r 时默认 system
          --midi-input <模式>   auto、stereo 或 center，默认 auto
          --midi-eq <文件>      将测得的 Hz/dB 均衡曲线用于 Transkun 输入
          --record-once         完成或隔离一次录音后自动退出

    配置:
      -o, --output <目录>       持久设置输出根目录
      -d, --device <设备名>     持久设置 CoreAudio 录音设备
      -s, --status              显示配置与当前播放状态
          --models              显示可选转录模型是否可用
          --list-devices        列出 AVFoundation 音频输入设备

    诊断:
      -t, --test                检查工具、目录、Apple Music 权限与录音设备
      -l, --log                 显示最近日志

    通用:
      -h, --help                显示英文帮助
      -v, --version             显示 logo 与版本
          --zh                  显示中文帮助
          --ja                  显示日文帮助

    指定歌单时，让 Music 保持暂停或停止即可。mcat 会下载并开始播放，每首成品通过核验后移除本次下载。
    录制前必须关闭 Apple Music 的“歌曲过渡”（自动过渡/交叉渐入渐出），
    重叠播放的两首歌曲无法还原成完整、独立的单曲。
    每次只能指定一个命令。Ctrl-C 会安全结束服务。
    归档模式会将不完整录音移至 Mcat Library/.Rejected。
    MIDI 模式跳过乐谱转录，每次尝试结束后清理音频。

)";
}

void print_help_ja() {
    std::cout << R"(
    mcat - Apple Music 録音・DSP データセット整理 CLI

    使い方:
      mcat <command>

    -r, --record              Apple Music を監視して完全な曲を録音
    -m, --midi-only           曲ごとに Transkun で MIDI に変換し、MIDI とフォルダのカバー画像を保存
    -p, --playlist <名前>     プレイリストを順番に録音。単独指定では MIDI、AAC
        --buffer-size <曲数>  ダウンロード保持曲数の上限（既定は 10 曲）
        --download-quality <品質>  system、aac、lossless、hi-res（-m または -r を明示した場合は system）
        --midi-input <モード>  auto、stereo、center（既定は auto）
        --midi-eq <ファイル>   測定した Hz/dB の EQ カーブを Transkun 入力に適用
    -o, --output <folder>     出力フォルダを設定
    -d, --device <name>       CoreAudio 録音デバイスを設定
    -s, --status              設定と再生状態を表示
        --models              オプション推論モデルの状態を表示
        --list-devices        オーディオ入力デバイスを表示
    -t, --test                環境と録音デバイスを診断
    -l, --log                 最近のログを表示
    -h, --help                英語ヘルプを表示
    -v, --version             logo とバージョンを表示

    Music を停止または一時停止してからプレイリストを指定してください。
    曲は自動でダウンロード・再生され、録音の検証後に今回のダウンロードが削除されます。

)";
}

void print_status(const Config& config) {
    AppleMusicClient client;
    const Snapshot value = client.snapshot();
    std::cout << "Output: " << config.output << '\n';
    std::cout << "Device: " << config.device << '\n';
    std::cout << "Log:    " << log_path() << '\n';
    if (!value.query_ok) {
        std::cout << "Music:  unavailable (Music may be initializing, or Automation permission is missing)\n";
    } else if (!value.music_running) {
        std::cout << "Music:  not running\n";
    } else {
        const char* state = value.state == PlayerState::playing ? "playing" :
                            value.state == PlayerState::paused ? "paused" : "stopped";
        std::cout << "Music:  " << state << '\n';
        if (!value.metadata.title.empty()) {
            std::cout << "Track:  " << value.metadata.title << " — " << value.metadata.artist << '\n';
            std::cout << "At:     " << std::fixed << std::setprecision(2) << value.position_seconds
                      << " / " << value.metadata.duration_seconds << " s\n";
            const char* source_status = value.metadata.source_path.empty()
                ? "no (position alignment)"
                : std::filesystem::is_regular_file(value.metadata.source_path)
                    ? "decodable file (source correlation)"
                    : "protected/download package (position alignment)";
            std::cout << "Local source reference: " << source_status << '\n';
        }
    }
}

void print_model_status() {
    const bool transkun = executable_exists("transkun");
    bool midiscribe = false;
    if (executable_exists("midiscribe")) {
        midiscribe = run_process(
            {"midiscribe", "--status"}, false, std::chrono::seconds(15)).status == 0;
    }
    std::cout << "Transkun (WAV -> MIDI): " << (transkun ? "available" : "not installed") << '\n';
    std::cout << "midiscribe (MIDI -> MusicXML): "
              << (midiscribe ? "available" : "not installed or model missing") << '\n';
    std::cout << "Archive recording (-r) can run without either model. MIDI-only recording (-m) requires Transkun.\n";
}

void list_audio_devices() {
    const auto devices = audio_device_names();
    for (std::size_t index = 0; index < devices.size(); ++index) {
        std::cout << '[' << index << "] " << devices[index] << '\n';
    }
}

void preflight(const Config& config, Logger& logger, bool probe_device,
               bool require_music_access, bool managed_take) {
    if (config.mode == RecordingMode::midi_only && !transkun_available()) {
        throw std::runtime_error("MIDI-only mode requires transkun on PATH. If MUSICCAT_DISABLE_TRANSKUN=1, unset it first.");
    }
    const char* midi_input = std::getenv("MCAT_MIDI_INPUT");
    if (midi_input && std::string_view(midi_input) == "center" && !executable_exists("python3"))
        throw std::runtime_error("--midi-input center requires python3 on PATH");
    for (const std::string tool : {"sox", "ffmpeg", "ffprobe"}) {
        if (!executable_exists(tool)) throw std::runtime_error("required tool is not executable: " + tool);
    }
    if (!managed_take && !audio_device_available(config.device)) {
        throw std::runtime_error(
            "configured CoreAudio input device '" + config.device +
            "' is not currently registered. If it is a Loopback virtual device, open Loopback "
            "first. Then run mcat --list-devices and mcat --test");
    }
    std::filesystem::create_directories(config.output);
    auto probe = (config.output / ".mcat-write-XXXXXX").string();
    const int fd = mkstemp(probe.data());
    if (fd < 0) throw std::system_error(errno, std::generic_category(), "probe output " + config.output.string());
    const ScopeExit remove_probe([&] { unlink(probe.c_str()); });
    const bool wrote = write(fd, "ok", 2) == 2;
    if (close(fd) != 0 || !wrote) throw std::runtime_error("output is not writable: " + config.output.string());

    if (apple_music_transitions_enabled()) {
        throw std::runtime_error(
            "Apple Music song transitions are enabled; disable AutoMix/Crossfade in "
            "Music > Settings > Playback before recording complete tracks");
    }

    AppleMusicClient client;
    if (require_music_access && !client.snapshot().query_ok) {
        throw std::runtime_error(
            "cannot query Apple Music; wait for Music to finish initializing and grant Automation permission to the app that launches mcat");
    }

    if (probe_device) {
        Metadata metadata;
        metadata.title = "device-probe";
        const auto test_file = make_work_path(config, metadata);
        Recorder recorder(logger);
        recorder.start(config.device, test_file);
        std::this_thread::sleep_for(std::chrono::milliseconds(500));
        recorder.stop();
        if (!std::filesystem::is_regular_file(test_file) || std::filesystem::file_size(test_file) < 64) {
            throw std::runtime_error("device probe did not create a valid FLAC file");
        }
        static_cast<void>(audio_duration(test_file));
        std::error_code error;
        std::filesystem::remove(test_file, error);
        std::filesystem::remove(test_file.string() + ".sox.log", error);
    }
}

void run_diagnostics(const Config& config, Logger& logger) {
    print_logo_and_version();
    logger.info("Running MusicCat diagnostics...");
    preflight(config, logger, true, true);
    logger.info("Diagnostics passed: dependencies, output directory, Apple Music access, and capture device are usable.");
}

void run_playlist(const Config& config, Logger& logger, const std::string& name, int batch_size, const std::string& quality) {
    // The supervised source lookup also handles a temporarily unavailable Music session.
    preflight(config, logger, false, false);
    uint32_t size = 0;
    _NSGetExecutablePath(nullptr, &size);
    std::vector<char> executable(size);
    if (_NSGetExecutablePath(executable.data(), &size) != 0) throw std::runtime_error("cannot locate mcat executable");
    std::vector<std::string> args{"python3", "-c", kPlaylistSupervisor, kPlaylistController, std::filesystem::canonical(executable.data()).string(),
        std::filesystem::absolute(config.output).string(), config.device,
        config.mode == RecordingMode::midi_only ? "m" : "r", name, std::to_string(batch_size), quality, kMusicAutomation};
    std::vector<char*> argv;
    for (auto& arg : args) argv.push_back(arg.data());
    argv.push_back(nullptr);
    execvp(argv[0], argv.data());
    throw std::system_error(errno, std::generic_category(), "playlist mode requires python3");
}

bool run_service(const Config& config, Logger& logger, bool stop_after_first_attempt,
                 const std::string& expected_id, int ready_fd, const std::string& downloaded_path,
                 const std::filesystem::path& checkpoint) {
    bool input_complete = true;
    const pid_t controller_pid = expected_id.empty() ? 0 : getppid();
    if (controller_pid == 1) throw std::runtime_error("playlist controller exited");
    ::signal(SIGINT, SIG_DFL);
    ::signal(SIGTERM, SIG_DFL);
    ::signal(SIGUSR1, SIG_DFL);
    sigset_t signals;
    sigemptyset(&signals);
    sigaddset(&signals, SIGINT);
    sigaddset(&signals, SIGTERM);
    sigaddset(&signals, SIGUSR1);
    if (pthread_sigmask(SIG_BLOCK, &signals, nullptr) != 0) {
        throw std::runtime_error("failed to block process signals");
    }

    preflight(config, logger, false, false, !expected_id.empty());
    print_logo_and_version();
    if (expected_id.empty()) {
        logger.info("MusicCat is listening. Play an Apple Music track from its beginning (Ctrl-C exits).");
    } else {
        logger.info("Preparing the playlist recorder. MusicCat starts playback automatically.");
    }
    logger.info("Output: " + config.output.string());
    logger.info("Device: " + config.device);

    std::filesystem::path capture_workspace;
    const char* managed_work = expected_id.empty() ? nullptr : std::getenv("MCAT_PLAYLIST_WORK");
    if (managed_work || config.mode == RecordingMode::midi_only || !checkpoint.empty()) {
        const auto parent = managed_work ? std::filesystem::path(managed_work) : config.output / ".mcat-work";
        std::filesystem::create_directories(parent);
        auto pattern = (parent / "take-XXXXXX").string();
        if (!mkdtemp(pattern.data())) throw std::system_error(errno, std::generic_category(), "create recording workspace");
        capture_workspace = pattern;
    }
    if (config.mode == RecordingMode::midi_only)
        logger.info("MIDI-only recording: keeping each MIDI and its folder cover.");
    // A failed recorder or a full queue can leave files that never reach Processor.
    const ScopeExit discard_workspace([&] {
        if (!capture_workspace.empty()) {
            std::error_code error;
            std::filesystem::remove_all(capture_workspace, error);
            if (error) logger.error("Could not remove " + capture_workspace.string() + ": " + error.message());
        }
    });

    std::stop_source service_stop;
    std::jthread signal_waiter([signals, &service_stop](std::stop_token thread_stop) {
        const pthread_t own_thread = pthread_self();
        std::stop_callback wake(thread_stop, [own_thread] { static_cast<void>(pthread_kill(own_thread, SIGUSR1)); });
        int received = 0;
        if (sigwait(&signals, &received) == 0 && received != SIGUSR1) service_stop.request_stop();
    });

    AppleMusicClient music;
    Policy policy;
    if (!expected_id.empty()) policy.minimum_track_seconds = 0.0;
    CaptureStateMachine state(policy);
    Processor processor(config, logger);

    struct CaptureSlot {
        std::unique_ptr<Recorder> recorder;
        std::filesystem::path path;
        std::chrono::steady_clock::time_point started_at;
    };

    std::optional<CaptureSlot> capture;
    std::optional<CaptureSlot> reserve;
    std::optional<ProcessingJob> active_job;
    std::string advised_stream_id;
    std::string waiting_for_restart_id;
    std::exception_ptr service_error;

    unsigned long long capture_number = 0;
    const auto start_slot = [&]() {
        CaptureSlot slot;
        slot.recorder = std::make_unique<Recorder>(logger);
        if (capture_workspace.empty()) {
            Metadata standby;
            standby.title = "standby";
            slot.path = make_work_path(config, standby);
        } else {
            slot.path = capture_workspace / (std::to_string(++capture_number) + ".flac");
        }
        slot.started_at = std::chrono::steady_clock::now();
        slot.recorder->start(config.device, slot.path);
        return slot;
    };

    const auto discard_slot = [](CaptureSlot& slot) {
        if (slot.recorder && slot.recorder->running()) slot.recorder->stop();
        std::error_code error;
        std::filesystem::remove(slot.path, error);
        std::filesystem::remove(slot.path.string() + ".sox.log", error);
    };

    const auto prepare_job = [&](const Decision& decision, const CaptureSlot& slot,
                                 const Snapshot& snapshot) {
        if (!decision.metadata) throw std::runtime_error("track-start decision has no metadata");
        ProcessingJob job;
        job.metadata = *decision.metadata;
        if (!downloaded_path.empty() && job.metadata.id == expected_id) job.metadata.source_path = downloaded_path;
        job.raw_flac = slot.path;
        job.checkpoint = checkpoint;
        if (snapshot.state == PlayerState::playing &&
            snapshot.metadata.id == job.metadata.id && snapshot.position_seconds >= 0.0 &&
            capture_covers_track_beginning(
                std::chrono::duration<double>(snapshot.observed_at - slot.started_at).count(),
                snapshot.position_seconds)) {
            const double elapsed =
                std::chrono::duration<double>(snapshot.observed_at - slot.started_at).count();
            job.leading_trim_seconds = std::max(
                0.0, elapsed - snapshot.position_seconds - kAlignmentSafetySeconds);
        }
        const Metadata base_metadata = job.metadata;
        const auto artwork_path = std::filesystem::path(job.raw_flac.string() + ".artwork");
        job.enrichment = std::async(std::launch::async,
            [base_metadata, artwork_path, downloaded_path] {
                AppleMusicClient background_music;
                ProcessingJob::Enrichment result;
                result.metadata = background_music.enrich_metadata(base_metadata);
                result.artwork = background_music.export_artwork(
                    result.metadata, artwork_path, &result.artwork_error);
                if (result.metadata.catalog_details_json.empty() &&
                    std::filesystem::path(downloaded_path).extension() == ".m4p") {
                    try {
                        auto tags = run_process({"python3", "-c", kPlaylistController,
                            "--download-catalog", downloaded_path}, true, std::chrono::seconds(5));
                        if (tags.status == 0 && trim(tags.output) != "{}")
                            result.metadata.catalog_details_json = std::move(tags.output);
                    } catch (const std::exception&) {
                        // An unavailable store tag leaves native artist-based grouping available.
                    }
                }
                try {
                    result.metadata.album_details_json = run_process({"/usr/bin/osascript", "-l", "JavaScript",
                        "-e", kMusicAutomation, "metadata", metadata_query(result.metadata)}, true, std::chrono::seconds(20)).output;
                } catch (const std::exception&) {
                    // The live track tags are still available if the album has left the library.
                }
                return result;
            });
        return job;
    };

    try {
        capture = start_slot();
        logger.info("Capture device armed; waiting for a track beginning.");
        if (ready_fd >= 0) {
            if (write(ready_fd, "R", 1) != 1) throw std::runtime_error("playlist controller disconnected before playback");
        }
        while (!service_stop.stop_requested()) {
            if (controller_pid && getppid() != controller_pid) break;
            processor.rethrow_if_failed();
            if (!capture || !capture->recorder->running()) {
                throw std::runtime_error("SoX exited unexpectedly while capture was armed");
            }
            if (reserve && !reserve->recorder->running()) {
                throw std::runtime_error("SoX exited unexpectedly while the transition reserve was armed");
            }
            const Snapshot snapshot = music.snapshot();
            if (!expected_id.empty() && !active_job && snapshot.metadata.id != expected_id) {
                std::this_thread::sleep_for(std::chrono::milliseconds(150));
                continue;
            }
            if (active_job && capture &&
                snapshot.query_ok && snapshot.state == PlayerState::playing &&
                snapshot.metadata.id == active_job->metadata.id && snapshot.position_seconds >= 0.1) {
                const double elapsed =
                    std::chrono::duration<double>(snapshot.observed_at - capture->started_at).count();
                const double candidate = std::max(
                    0.0, elapsed - snapshot.position_seconds - kAlignmentSafetySeconds);
                if (!active_job->leading_trim_seconds ||
                    candidate < *active_job->leading_trim_seconds) {
                    active_job->leading_trim_seconds = candidate;
                }
            }
            if (!active_job && snapshot.query_ok && snapshot.state == PlayerState::playing &&
                !snapshot.metadata.id.empty() && snapshot.metadata.source_path.empty() &&
                snapshot.metadata.id != advised_stream_id) {
                advised_stream_id = snapshot.metadata.id;
                logger.warn("No local source reference for " + snapshot.metadata.title +
                            "; recording is allowed, but downloading first is recommended");
            } else if (!snapshot.metadata.source_path.empty()) {
                advised_stream_id.clear();
            }
            const Decision decision = state.observe(snapshot);

            if (decision.kind == DecisionKind::start && decision.metadata) {
                if (!capture) throw std::runtime_error("capture device was not armed at the track beginning");
                const double available_preroll =
                    std::chrono::duration<double>(snapshot.observed_at - capture->started_at).count();
                if (!capture_covers_track_beginning(available_preroll, snapshot.position_seconds)) {
                    state.reset();
                    if (snapshot.metadata.id != waiting_for_restart_id) {
                        waiting_for_restart_id = snapshot.metadata.id;
                        logger.info("Detected " + snapshot.metadata.title + " at " +
                                    std::to_string(snapshot.position_seconds) +
                                    " s, but its beginning is not in the armed pre-roll; "
                                    "waiting for the next track or a restart from the beginning");
                    }
                    std::this_thread::sleep_for(std::chrono::milliseconds(350));
                    continue;
                }
                if (ready_fd >= 0 && write(ready_fd, "P", 1) != 1)
                    throw std::runtime_error("playlist controller disconnected at track start");
                waiting_for_restart_id.clear();
                active_job = prepare_job(decision, *capture, snapshot);
                logger.info("Capturing: " + decision.metadata->title + " — " + decision.metadata->artist);
                if (expected_id.empty()) reserve = start_slot();
            } else if ((decision.kind == DecisionKind::complete || decision.kind == DecisionKind::reject) && active_job) {
                if (!capture || (!reserve && expected_id.empty())) {
                    throw std::runtime_error("transition reserve is unavailable at the track boundary");
                }

                std::optional<ProcessingJob> following_job;
                std::optional<Metadata> following_metadata;
                if (decision.metadata && snapshot.metadata.album == decision.metadata->album &&
                    snapshot.metadata.disc_number == decision.metadata->disc_number &&
                    decision.metadata->track_number > 0 &&
                    snapshot.metadata.track_number > decision.metadata->track_number + 1) {
                    logger.warn("Apple Music playback skipped album track number(s) " +
                                std::to_string(decision.metadata->track_number + 1) + "-" +
                                std::to_string(snapshot.metadata.track_number - 1) +
                                "; MusicCat can only capture tracks Apple Music actually plays");
                }
                // Music can briefly report the completed track at position zero before
                // publishing the next track's metadata. Do not interpret that transient
                // snapshot as an immediate repeat; the next poll still has the reserve's
                // complete pre-roll if repeat-one is genuinely enabled.
                if (!stop_after_first_attempt && decision.metadata &&
                    snapshot.metadata.id != decision.metadata->id) {
                    const Decision following = state.observe(snapshot);
                    if (following.kind == DecisionKind::start && following.metadata) {
                        const double available_preroll =
                            std::chrono::duration<double>(snapshot.observed_at - reserve->started_at).count();
                        if (capture_covers_track_beginning(available_preroll, snapshot.position_seconds)) {
                            following_job = prepare_job(following, *reserve, snapshot);
                            following_metadata = following.metadata;
                        } else {
                            state.reset();
                            waiting_for_restart_id = snapshot.metadata.id;
                            logger.info("Detected " + snapshot.metadata.title + " at " +
                                        std::to_string(snapshot.position_seconds) +
                                        " s, but its beginning is not in the armed pre-roll; "
                                        "waiting for a restart from the beginning");
                        }
                    }
                }

                if (stop_after_first_attempt && ready_fd >= 0) {
                    // Stop a Music AutoPlay transition while CoreAudio drains the track's tail.
                    std::string boundary = decision.kind == DecisionKind::complete ? "D" : "F";
                    if (decision.kind == DecisionKind::reject && snapshot.inaudible_music_output &&
                        snapshot.state == PlayerState::playing && snapshot.metadata.id == expected_id) boundary = "M";
                    if (decision.kind == DecisionKind::reject && snapshot.query_ok && snapshot.music_running &&
                        (snapshot.state == PlayerState::stopped ||
                         (snapshot.state == PlayerState::paused && snapshot.metadata.id == expected_id))) boundary = "I";
                    if (decision.kind == DecisionKind::complete && snapshot.state == PlayerState::playing &&
                        snapshot.metadata.id != expected_id && snapshot.metadata.id.size() == 16 &&
                        snapshot.metadata.id.find_first_not_of("0123456789ABCDEFabcdef") == std::string::npos) {
                        boundary += snapshot.metadata.id;
                    } else if (decision.kind == DecisionKind::complete && snapshot.query_ok &&
                               snapshot.state == PlayerState::stopped) {
                        boundary += "S";
                    } else if (decision.kind == DecisionKind::complete && snapshot.query_ok &&
                               snapshot.metadata.id == expected_id &&
                               decision.reason == "track reached its natural end and restarted") {
                        boundary += "R";
                    }
                    boundary += '\n';
                    if (write(ready_fd, boundary.data(), boundary.size()) != static_cast<ssize_t>(boundary.size()))
                        throw std::runtime_error("playlist controller disconnected");
                    close(ready_fd);
                    ready_fd = -1;
                }
                if (decision.kind == DecisionKind::complete) {
                    logger.info("Draining the CoreAudio output pipeline");
                    std::this_thread::sleep_for(std::chrono::milliseconds(600));
                }
                capture->recorder->stop();
                active_job->candidate_complete = decision.kind == DecisionKind::complete;
                active_job->disposition_reason = decision.reason;
                if (!expected_id.empty() && active_job->candidate_complete) {
                    if (auto issue = capture_input_issue(active_job->raw_flac.string() + ".sox.log")) {
                        active_job->candidate_complete = false;
                        active_job->disposition_reason = *issue;
                        input_complete = false;
                    }
                }
                logger.info("Processing: " + active_job->metadata.title);
                processor.enqueue(std::move(*active_job));
                active_job.reset();

                capture = std::move(reserve);
                reserve.reset();

                if (stop_after_first_attempt) {
                    service_stop.request_stop();
                } else if (following_job && following_metadata) {
                    waiting_for_restart_id.clear();
                    active_job = std::move(*following_job);
                    logger.info("Capturing: " + following_metadata->title + " — " +
                                following_metadata->artist);
                    reserve = start_slot();
                }
            }

            const bool near_boundary = !expected_id.empty() &&
                (!active_job || snapshot.state != PlayerState::playing || snapshot.position_seconds < 5.0 ||
                 snapshot.position_seconds + 5.0 >= snapshot.metadata.duration_seconds);
            std::this_thread::sleep_for(std::chrono::milliseconds(near_boundary ? 150 : 350));
        }
    } catch (...) {
        service_error = std::current_exception();
    }

    service_stop.request_stop();
    if (ready_fd >= 0) close(ready_fd);
    signal_waiter.request_stop();
    signal_waiter.join();

    try {
        if (active_job && capture) {
            if (capture->recorder->running()) capture->recorder->stop();
            active_job->candidate_complete = false;
            active_job->disposition_reason = "service stopped before track completion";
            processor.enqueue(std::move(*active_job));
            active_job.reset();
            capture.reset();
        } else if (capture) {
            discard_slot(*capture);
            capture.reset();
        }
        if (reserve) {
            discard_slot(*reserve);
            reserve.reset();
        }
        processor.finish();
    } catch (...) {
        if (!service_error) service_error = std::current_exception();
    }

    if (service_error) {
        logger.error(expected_id.empty() ? "MusicCat stopped because recording or post-processing failed."
                                         : "Recording or processing failed for playlist track " + expected_id + ".");
        std::rethrow_exception(service_error);
    }
    logger.info(expected_id.empty() ? "MusicCat stopped cleanly."
                                    : "Finished capture worker for playlist track " + expected_id + ".");
    return input_complete;
}

} // namespace musiccat
