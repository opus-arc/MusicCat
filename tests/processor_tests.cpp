#include "musiccat.hpp"
#include "album.hpp"

#include <array>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <set>
#include <string>
#include <sys/stat.h>
#include <sys/xattr.h>
#include <unistd.h>

namespace {

void require(bool condition, const std::string& message) {
    if (!condition) {
        std::cerr << "FAILED: " << message << '\n';
        std::exit(EXIT_FAILURE);
    }
}

std::string quote(const std::filesystem::path& value) {
    std::string result = "'";
    for (const char character : value.string()) {
        if (character == '\'') result += "'\\''";
        else result.push_back(character);
    }
    return result + "'";
}

std::string command_output(const std::string& command) {
    FILE* pipe = popen(command.c_str(), "r");
    require(pipe != nullptr, "open command output pipe");
    std::string output;
    std::array<char, 256> buffer{};
    while (fgets(buffer.data(), static_cast<int>(buffer.size()), pipe)) output += buffer.data();
    require(pclose(pipe) == 0, "command producing test metadata succeeds");
    return output;
}

std::string read_file(const std::filesystem::path& file) {
    std::ifstream input(file, std::ios::binary);
    require(input.is_open(), "read " + file.string());
    return {std::istreambuf_iterator<char>(input), std::istreambuf_iterator<char>()};
}

void test_midi_only(const std::filesystem::path& root, const std::filesystem::path& source,
                    const std::filesystem::path& fake_bin, musiccat::Logger& logger) {
    musiccat::Config config{root / "midi-output", "unused", musiccat::RecordingMode::midi_only};
    const auto work = config.output / ".mcat-work";
    std::filesystem::create_directories(work);
    const auto art = root / "art.png";
    require(std::system(("ffmpeg -v error -y -f lavfi -i color=blue:s=32x32 -frames:v 1 " +
                         quote(art)).c_str()) == 0, "generate test artwork");

    const auto make_job = [&](const std::string& stem, const std::string& album) {
        musiccat::ProcessingJob job;
        job.metadata.title = "Piano";
        job.metadata.album = album;
        job.metadata.duration_seconds = 2.0;
        job.raw_flac = work / (stem + ".flac");
        std::filesystem::copy_file(source, job.raw_flac);
        std::ofstream(job.raw_flac.string() + ".sox.log") << "diagnostics\n";
        job.artwork = work / (stem + ".artwork.png");
        std::filesystem::copy_file(art, *job.artwork);
        job.leading_trim_seconds = 1.0;
        job.candidate_complete = true;
        return job;
    };

    const auto library = config.output / "Mcat Library";
    const auto existing = library / "Earlier album";
    std::filesystem::create_directories(existing / "flac");
    std::filesystem::create_directories(existing / "midi");
    std::ofstream(existing / "Piano.m4a") << "older M4A";
    std::ofstream(existing / "flac" / "Piano.flac") << "older FLAC";
    std::ofstream(existing / "midi" / "Piano.mid") << "earlier take";
    const auto score_calls = fake_bin / "midiscribe.calls";
    require(std::filesystem::remove(score_calls), "archive mode invoked midiscribe");

    musiccat::Processor processor(config, logger);
    auto interrupted = make_job("interrupted", "Rejected");
    interrupted.candidate_complete = false;
    interrupted.disposition_reason = "playback interrupted";
    processor.enqueue(std::move(interrupted));
    auto too_short = make_job("short", "Rejected");
    too_short.metadata.duration_seconds = 60.0;
    processor.enqueue(std::move(too_short));
    auto muted_tail = make_job("muted-tail", "Muted tail");
    muted_tail.metadata.duration_seconds = 72.0;
    require(std::system(("ffmpeg -v error -y -f lavfi -i sine=frequency=220:duration=4 "
                         "-af apad -t 74 " + quote(muted_tail.raw_flac)).c_str()) == 0,
            "generate a short audible introduction followed by digital silence");
    processor.enqueue(std::move(muted_tail));
    processor.enqueue(make_job("failed-model", "Failed conversion"));
    processor.enqueue(make_job("truncated", "Incomplete MIDI"));
    processor.enqueue(make_job("empty-model", "No played notes"));
    processor.enqueue(make_job("first", "New album"));
    processor.finish();

    const auto album = library / "New album";
    const auto midi_folder = album / "midi";
    const auto icon_revision = [](const std::filesystem::path& folder) {
        std::array<char, 64> stamp{};
        require(getxattr(folder.c_str(), "org.musiccat.cover-icon-v1", stamp.data(), stamp.size(), 0,
                         XATTR_NOFOLLOW) == static_cast<ssize_t>(stamp.size()), "read verified icon revision");
        return stamp;
    };
    const auto first_album_icon = icon_revision(album), first_midi_icon = icon_revision(midi_folder);
    musiccat::Processor repeat(config, logger);
    repeat.enqueue(make_job("repeat", "New album"));
    repeat.finish();
    require(icon_revision(album) == first_album_icon && icon_revision(midi_folder) == first_midi_icon,
            "reuse both Finder covers on subsequent takes");
    std::set<std::filesystem::path> outputs;
    for (const auto& entry : std::filesystem::recursive_directory_iterator(album)) {
        outputs.insert(entry.path().lexically_relative(album));
    }
    require(outputs == std::set<std::filesystem::path>{
                "album.json", "Icon\r", "midi", "midi/Piano.mid", "midi/Piano (1).mid", "midi/Cover.jpg", "midi/Icon\r"},
            "keep both MIDI takes, the cover and the album metadata");
    const auto cover = album / "midi" / "Cover.jpg";
    require(read_file(album / "album.json").find("\"channels\"") != std::string::npos,
            "record the actual Transkun input in the MIDI take");
    require(command_output("ffprobe -v error -show_entries stream=codec_name -of csv=p=0 " +
                           quote(cover)) == "mjpeg\n", "save actual JPEG artwork in the MIDI folder");
    const auto input = read_file(fake_bin / "transkun.input");
    require(input.find("codec_name=pcm_s16le") != std::string::npos &&
            input.find("sample_rate=44100") != std::string::npos &&
            input.find("channels=2") != std::string::npos &&
            input.find("duration=2.050000") != std::string::npos,
            "transcribe the duration-limited stereo WAV with position-alignment tail padding");
    require(!std::filesystem::exists(library / ".Rejected") && !std::filesystem::exists(library / "Rejected") &&
            !std::filesystem::exists(library / "Failed conversion") &&
            !std::filesystem::exists(library / "Incomplete MIDI") && !std::filesystem::exists(library / "Muted tail") &&
            !std::filesystem::exists(library / "No played notes"),
            "discard interrupted, QC-rejected and failed transcriptions before publishing");
    require(std::filesystem::is_empty(work), "clean all per-track audio, recorder logs and artwork");

    std::filesystem::copy_file(cover, existing / "Cover.jpg");
    auto no_artwork = make_job("use-album-cover", "Earlier album");
    std::filesystem::remove(*no_artwork.artwork);
    no_artwork.artwork.reset();
    musiccat::Processor next(config, logger);
    next.enqueue(std::move(no_artwork));
    next.finish();
    require(read_file(existing / "midi" / "Cover.jpg") == read_file(existing / "Cover.jpg"),
            "reuse an existing album cover if Apple Music supplies no artwork");
    require(read_file(existing / "Piano.m4a") == "older M4A" &&
            read_file(existing / "flac" / "Piano.flac") == "older FLAC",
            "preserve audio from earlier archive runs");
    require(read_file(existing / "midi" / "Piano.mid") == "earlier take" &&
            std::filesystem::is_regular_file(existing / "midi" / "Piano (1).mid"),
            "keep a pre-existing MIDI when a later recording has the same title");
    require(!std::filesystem::exists(score_calls), "skip both midiscribe status and score conversion");
    require(std::filesystem::is_empty(work), "clean work files after a capture without artwork");

    require(std::filesystem::remove(album / "Icon\r"), "remove just the album's Finder icon");
    musiccat::Processor repair_icon(config, logger);
    repair_icon.enqueue(make_job("repair-folder-icon", "New album"));
    repair_icon.finish();
    const auto repaired_album_icon = icon_revision(album);
    require(repaired_album_icon != first_album_icon && icon_revision(midi_folder) == first_midi_icon &&
            std::filesystem::exists(album / "Icon\r"),
            "restore the missing album icon while reusing the MIDI folder icon");
    require(std::filesystem::remove(cover.parent_path() / "Icon\r"), "remove the MIDI folder icon");
    std::filesystem::last_write_time(cover, std::filesystem::file_time_type::clock::now());
    musiccat::Processor refresh_icon(config, logger);
    refresh_icon.enqueue(make_job("refresh-folder-icon", "New album"));
    refresh_icon.finish();
    require(icon_revision(album) != repaired_album_icon && icon_revision(midi_folder) != first_midi_icon,
            "refresh both Finder folders when the source cover changes");

    musiccat::Processor native_icons(config, logger);
    native_icons.enqueue(make_job("native-folder-icon", "Native Finder Artwork"));
    native_icons.finish();
    const auto native_album = library / "Native Finder Artwork";
    for (const auto& folder : {native_album, native_album / "midi"}) {
        const auto resource = read_file(folder / "Icon\r" / "..namedfork" / "rsrc");
        require(resource.find("icns") != std::string::npos,
                "macOS creates an ICNS resource for each Finder folder");
    }
    require(!std::filesystem::exists(fake_bin / "fileicon.calls"),
            "valid artwork needs no external script");
    const auto fallback_album = library / "Fallback Artwork";
    std::filesystem::create_directories(fallback_album / "midi");
    std::ofstream(fallback_album / "midi" / "Cover.jpg") << "unreadable native image";
    musiccat::Processor fallback(config, logger);
    fallback.enqueue(make_job("fallback-icon", "Fallback Artwork"));
    fallback.finish();
    require(read_file(fake_bin / "fileicon.calls").find(fallback_album.string()) != std::string::npos &&
            std::filesystem::exists(fallback_album / "Icon\r"), "try fileicon after native decoding fails");

    auto first_release = make_job("first-release", "Schubert - Piano Works");
    first_release.metadata.id = "first-release";
    first_release.metadata.album_artist = "Gerhard Oppitz";
    first_release.metadata.catalog_details_json = R"({"collectionId":"1355103175"})";
    auto second_release = make_job("second-release", "Schubert - Piano Works");
    second_release.metadata.id = "second-release";
    second_release.metadata.album_artist = "Daniel Lebhardt";
    second_release.metadata.catalog_details_json = R"({"collectionId":"1539239976"})";
    require(std::system(("ffmpeg -v error -y -f lavfi -i color=red:s=32x32 -frames:v 1 " +
                         quote(*second_release.artwork)).c_str()) == 0, "generate the other release's artwork");
    musiccat::Processor releases(config, logger);
    releases.enqueue(std::move(first_release));
    releases.enqueue(std::move(second_release));
    releases.finish();
    const auto first_album = library / "Schubert - Piano Works";
    const auto second_album = library / "Schubert - Piano Works [1539239976]";
    for (const auto& folder : {first_album, second_album})
        require(std::filesystem::is_regular_file(folder / "midi" / "Piano.mid") &&
                std::filesystem::is_regular_file(folder / "midi" / "Cover.jpg"),
                "each same-title release keeps its own MIDI and cover");
    require(read_file(first_album / "midi" / "Cover.jpg") != read_file(second_album / "midi" / "Cover.jpg"),
            "each release retains the corresponding artwork");
    require(read_file(first_album / "album.json").find("second-release") == std::string::npos &&
            read_file(second_album / "album.json").find("first-release") == std::string::npos,
            "distinct releases keep separate take metadata");
    musiccat::Metadata reissue;
    reissue.album = "Schubert - Piano Works";
    reissue.album_artist = "Daniel Lebhardt";
    reissue.catalog_details_json = R"({"collectionId":1539239976})";
    require(musiccat::recording_album_folder(config, reissue) == second_album,
            "later tracks with the same release ID reuse the disambiguated folder");
    reissue.album_artist = "Gerhard Oppitz";
    reissue.catalog_details_json = R"({"collectionId":999})";
    require(musiccat::recording_album_folder(config, reissue) == library / "Schubert - Piano Works [999]",
            "an otherwise identical reissue has its own folder when catalog IDs differ");
    reissue.album_artist = "Another Pianist";
    reissue.catalog_details_json.clear();
    require(musiccat::recording_album_folder(config, reissue) == library / "Schubert - Piano Works [Another Pianist]",
            "the credited album artist distinguishes releases when Music has no store ID");
}

void test_checked_capture(const std::filesystem::path& root, const std::filesystem::path& sample,
                          const std::filesystem::path& cover, musiccat::Logger& logger) {
    namespace fs = std::filesystem;
    const std::string ident = "1234567890ABCDEF";
    for (const auto mode : {musiccat::RecordingMode::midi_only, musiccat::RecordingMode::archive}) {
        const bool midi = mode == musiccat::RecordingMode::midi_only;
        musiccat::Config config{root / (midi ? "queued-midi" : "queued-archive"), "unused", mode};
        const auto work = config.output / ".mcat-work" / "playlist-1" / "take-1";
        const auto queued = config.output / ".mcat-queues" / "pending" / ident;
        const auto album = config.output / "Mcat Library" / "Queue test";
        fs::create_directories(work);
        musiccat::ProcessingJob job;
        job.metadata.id = ident;
        job.metadata.album = "Queue test";
        job.metadata.title = "Movement";
        job.metadata.artist = "Pianist";
        job.metadata.duration_seconds = 4;
        job.metadata.catalog_details_json = R"({"trackId":12345})";
        job.raw_flac = work / "1.flac";
        job.artwork = work / "1.artwork.jpg";
        fs::copy_file(sample, job.raw_flac);
        fs::copy_file(cover, *job.artwork);
        job.candidate_complete = true;
        job.leading_trim_seconds = 0.0;
        job.checkpoint = queued;
        musiccat::Processor capture(config, logger);
        capture.enqueue(std::move(job));
        capture.finish();
        require(!fs::exists(work) && fs::exists(queued / "capture.json") && !fs::exists(album),
                "checked capture is durable outside the recorder scratch directory before conversion");
        bool refused = false;
        try { musiccat::finish_checked_capture(config, queued, "OTHER", logger); }
        catch (const std::exception&) { refused = true; }
        require(refused, "verify the take identity before converting");
        musiccat::finish_checked_capture(config, queued, ident, logger);
        const auto result = read_file(album / "album.json");
        require(result.find("Pianist") != std::string::npos && result.find("12345") != std::string::npos &&
                fs::is_regular_file(album / "midi" / "Movement.mid"), "recover metadata and validated output");
        require(fs::is_regular_file(midi ? album / "midi" / "Cover.jpg" : album / "Cover.jpg"),
                "the recovered take retains its cover");
        if (midi) require(!fs::exists(album / "flac") && !fs::exists(album / "Movement.m4a"), "MIDI-only archive");
        else fs::remove(album / "Movement.m4a"); // Interrupt publication after the FLAC is visible.
        musiccat::finish_checked_capture(config, queued, ident, logger);
        require(!fs::exists(album / "midi" / "Movement (1).mid") &&
                !fs::exists(album / "flac" / "Movement (1).flac") && !fs::exists(album / "Movement (1).m4a") &&
                (midi || fs::is_regular_file(album / "Movement.m4a")),
                "replaying a checked take completes missing outputs and reuses its published files");
        require(read_file(album / "album.json") == result, "replay preserves one indexed take");
        std::ofstream(queued / "1.flac", std::ios::app) << "corrupt";
        refused = false;
        try { musiccat::finish_checked_capture(config, queued, ident, logger); }
        catch (const std::exception&) { refused = true; }
        require(refused, "a changed checked recording cannot produce another publication");
    }
}


void test_silent_managed_capture(const std::filesystem::path& root, musiccat::Logger& logger) {
    namespace fs = std::filesystem;
    musiccat::Config config{root / "silent-output", "unused", musiccat::RecordingMode::midi_only};
    const auto work = config.output / ".mcat-work" / "take-1";
    fs::create_directories(work);
    const auto fixture = root / "silent-fixture.flac";
    require(std::system(("ffmpeg -v error -y -f lavfi -i anullsrc=r=48000:cl=stereo -t 1.40 -c:a flac " +
                         quote(fixture)).c_str()) == 0, "encode a short silent input");
    for (bool reported_clip : {false, true}) {
        musiccat::ProcessingJob job;
        job.metadata.id = "1122334455667788";
        job.metadata.title = "Short silent recording";
        job.metadata.duration_seconds = 1.28;
        job.checkpoint = config.output / ".mcat-queues" / "checked" / job.metadata.id;
        job.raw_flac = work / (reported_clip ? "2.flac" : "1.flac");
        job.candidate_complete = true;
        job.leading_trim_seconds = 0;
        fs::copy_file(fixture, job.raw_flac);
        if (reported_clip) std::ofstream(job.raw_flac.string() + ".sox.log") << "sox WARN gain: gain clipped 1 sample\n";
        const auto checkpoint = job.checkpoint;
        musiccat::Processor processor(config, logger);
        processor.enqueue(std::move(job));
        bool clipped = false, silent = false;
        try { processor.finish(); }
        catch (const musiccat::ClippedCapture&) { clipped = true; }
        catch (const musiccat::SilentCapture&) { silent = true; }
        require(clipped == reported_clip && silent != reported_clip && !fs::exists(checkpoint),
                "always reject a silent take and give a confirmed input overload priority");
    }
}

void test_clipping(const std::filesystem::path& root, musiccat::Logger& logger) {
    namespace fs = std::filesystem;
    const auto pcm = root / "clip-fixture.pcm", audio = root / "clip-fixture.flac";
    {
        std::ofstream stream(pcm, std::ios::binary);
        for (int i = 0; i < 3 * 48000; ++i) {
            std::array<int16_t, 2> frame{static_cast<int16_t>((i % 127 - 63) * 200), 2000};
            if (i < 1000) frame[0] = INT16_MIN;
            if (i == 48000 + 4000) frame[0] = INT16_MAX;
            if (i >= 48000 + 8192 - 4 && i < 48000 + 8192 + 10) frame[1] = INT16_MAX;
            stream.write(reinterpret_cast<const char*>(frame.data()), sizeof(frame));
        }
    }
    require(std::system(("ffmpeg -v error -y -f s16le -ar 48000 -ac 2 -i " + quote(pcm) +
                         " -c:a flac " + quote(audio)).c_str()) == 0, "encode clipping fixture");
    const auto diagnostics = audio.string() + ".sox.log";
    std::ofstream(diagnostics) << "sox WARN gain: clipped 0 samples\n";
    require(!musiccat::capture_clipping_issue(audio, 1.0, 0.12, -12.0), "zero clipped samples");
    std::ofstream(diagnostics) << "sox WARN gain: gain clipped 1 sample; decrease volume?\n";
    auto warning = musiccat::capture_clipping_issue(audio, 1.0, 0.12, -12.0);
    require(warning && warning->find("clipped samples: 1") != std::string::npos,
            "an explicit one-sample overload rejects even when the final peak is below full scale");
    fs::remove(diagnostics);
    require(!musiccat::capture_clipping_issue(audio, 1.0, 0.12),
            "ignore an isolated full-scale peak and clipping outside the aligned interval");
    auto issue = musiccat::capture_clipping_issue(audio, 1.0, 0.30);
    require(issue && issue->find("channel 2") != std::string::npos, "detect short right-only clipping across PCM blocks");
    require(musiccat::capture_clipping_issue(audio, 0, 0.1).has_value(), "detect negative rail clipping");

    for (auto mode : {musiccat::RecordingMode::midi_only, musiccat::RecordingMode::archive}) {
        const bool midi = mode == musiccat::RecordingMode::midi_only;
        musiccat::Config config{root / (midi ? "clip-midi" : "clip-archive"), "unused", mode};
        const auto work = config.output / ".mcat-work" / "take-1";
        const auto queued = config.output / ".mcat-queues" / "checked" / "1122334455667788";
        fs::create_directories(work);
        musiccat::ProcessingJob job;
        job.metadata.id = "1122334455667788";
        job.metadata.title = "Clipped";
        job.metadata.album = "Clipping test";
        job.metadata.duration_seconds = 2;
        job.raw_flac = work / "1.flac";
        fs::copy_file(audio, job.raw_flac);
        job.checkpoint = queued;
        job.candidate_complete = true;
        job.leading_trim_seconds = 1;
        musiccat::Processor processor(config, logger);
        processor.enqueue(std::move(job));
        bool rejected = false;
        try { processor.finish(); } catch (const musiccat::ClippedCapture&) { rejected = true; }
        require(rejected && !fs::exists(queued) && !fs::exists(config.output / "Mcat Library" / "Clipping test"),
                "reject before checkpointing or starting transcription");
        // Old checkpoints have a verified file hash and no record of a clipping check.
        musiccat::ProcessingJob legacy;
        legacy.metadata.id = "1122334455667788";
        legacy.metadata.title = "Legacy";
        legacy.metadata.album = "Clipping test";
        legacy.metadata.duration_seconds = 2;
        fs::create_directories(work);
        legacy.raw_flac = work / "1.flac";
        fs::copy_file(audio, legacy.raw_flac, fs::copy_options::overwrite_existing);
        legacy.checkpoint = queued;
        musiccat::save_checked_capture(config, legacy, 1, 2);
        rejected = false;
        try { musiccat::finish_checked_capture(config, queued, legacy.metadata.id, logger); }
        catch (const musiccat::ClippedCapture&) { rejected = true; }
        require(rejected && !fs::exists(config.output / "Mcat Library" / "Clipping test"),
                "recheck older staged audio before publishing any file");
    }
}

} // namespace

int main() {
    setenv("MUSICCAT_DISABLE_TRANSKUN", "1", 1);
    const auto root = std::filesystem::temp_directory_path() /
        ("musiccat-processor-test-" + std::to_string(getpid()));
    std::filesystem::create_directories(root);
    const auto diagnostics = root / "capture.sox.log";
    require(musiccat::capture_input_issue(diagnostics).has_value(), "missing capture diagnostics are reported");
    std::ofstream(diagnostics) << "sox WARN gain: clipped 1 sample\n";
    require(!musiccat::capture_input_issue(diagnostics), "unrelated SoX warnings do not mark an input gap");
    std::ofstream(diagnostics, std::ios::app) << "sox WARN coreaudio: coreaudio: unhandled buffer overrun.  Data discarded.\n";
    require(musiccat::capture_input_issue(diagnostics).has_value(), "reject a capture with discarded input samples");
    const auto source = root / "downloaded-source.flac";
    const auto raw = root / "candidate.flac";
    const std::string generate_source =
        "ffmpeg -v error -y -f lavfi -i sine=frequency=440:sample_rate=48000:duration=4 "
        "-af \"volume='0.2+0.8*t/4':eval=frame\" -c:a flac -sample_fmt s32 " + quote(source);
    require(std::system(generate_source.c_str()) == 0, "generate the downloaded reference FLAC");
    const std::string generate_capture =
        "ffmpeg -v error -y -i " + quote(source) +
        " -af 'adelay=1000:all=1,apad=pad_dur=1' -c:a flac -sample_fmt s32 " + quote(raw);
    require(std::system(generate_capture.c_str()) == 0,
            "generate a synthetic capture with head and tail padding");

    musiccat::Logger logger(root / "test.log");
    test_silent_managed_capture(root, logger);
    test_clipping(root, logger);
    musiccat::Config config{root / "output", "unused"};
    const auto seeded_album = config.output / "Mcat Library" / "Synthetic Album";
    const auto seeded_mirror = config.output / ".mcat-index" / "Synthetic Album.json";
    std::filesystem::create_directories(seeded_album);
    std::filesystem::create_directories(seeded_mirror.parent_path());
    std::ofstream(seeded_album / "album.json")
        << R"({"schema":1,"album":"Synthetic Album","tracks":{"visible-only":{"metadata":{"name":"First"}}}})";
    std::ofstream(seeded_mirror)
        << R"({"schema":1,"album":"Synthetic Album","tracks":{"mirror-only":{"metadata":{"name":"Second"}}}})";
    musiccat::Processor processor(config, logger);
    musiccat::ProcessingJob job;
    job.metadata.id = "synthetic-id";
    job.metadata.title = "Synthetic Track";
    job.metadata.artist = "MusicCat Tests";
    job.metadata.album = "Synthetic Album";
    job.metadata.duration_seconds = 4.0;
    job.metadata.source_path = source.string();
    job.raw_flac = raw;
    job.enrichment = std::async(std::launch::async, [] {
        musiccat::ProcessingJob::Enrichment result;
        result.metadata.id = "synthetic-id";
        result.metadata.title = "Synthetic Track";
        result.metadata.artist = "MusicCat Tests";
        result.metadata.album = "Synthetic Album";
        result.metadata.composer = "Background Metadata";
        result.metadata.duration_seconds = 4.0;
        return result;
    });
    job.candidate_complete = true;
    job.disposition_reason = "test";
    processor.enqueue(std::move(job));
    processor.finish();
    const auto merged = read_file(seeded_album / "album.json");
    require(merged.find("visible-only") != std::string::npos && merged.find("mirror-only") != std::string::npos &&
            merged == read_file(seeded_mirror), "publish both library and mirror recordings after a new capture");

    const auto album = config.output / "Mcat Library" / "Synthetic Album";
    require(std::filesystem::is_regular_file(album / "Synthetic Track.m4a"),
            "publish the M4A listening copy");
    require(std::filesystem::is_regular_file(album / "flac" / "Synthetic Track.flac"),
            "publish the FLAC archive");
    require(!std::filesystem::exists(album / "midi") &&
            !std::filesystem::exists(album / "score"),
            "do not create optional model folders when the pipeline is disabled");
    const auto composer = command_output(
        "ffprobe -v error -show_entries format_tags=composer -of default=nk=1:nw=1 " +
        quote(album / "flac" / "Synthetic Track.flac"));
    require(composer.find("Background Metadata") != std::string::npos,
            "apply metadata returned by the background enrichment task");

    const auto streaming_raw = root / "streaming-candidate.flac";
    require(std::system(("ffmpeg -v error -y -i " + quote(source) +
                         " -af 'adelay=1000:all=1,apad=pad_dur=1' -c:a flac -sample_fmt s32 " +
                         quote(streaming_raw)).c_str()) == 0,
            "generate a capture without a local source reference");
    musiccat::Processor streaming_processor(config, logger);
    musiccat::ProcessingJob streaming;
    streaming.metadata.id = "streaming-id";
    streaming.metadata.title = "Position Aligned Track";
    streaming.metadata.artist = "MusicCat Tests";
    streaming.metadata.album = "Synthetic Album";
    streaming.metadata.duration_seconds = 4.0;
    streaming.raw_flac = streaming_raw;
    streaming.candidate_complete = true;
    streaming.leading_trim_seconds = 1.0;
    streaming_processor.enqueue(std::move(streaming));
    streaming_processor.finish();
    require(std::filesystem::is_regular_file(album / "Position Aligned Track.m4a"),
            "publish streaming playback using player-position alignment");
    require(std::filesystem::is_regular_file(album / "flac" / "Position Aligned Track.flac"),
            "archive position-aligned streaming playback as FLAC");

    const auto rejected_raw = root / "rejected.flac";
    const auto rejected_log = std::filesystem::path(rejected_raw.string() + ".sox.log");
    std::filesystem::copy_file(album / "flac" / "Synthetic Track.flac", rejected_raw);
    {
        std::ofstream log(rejected_log);
        log << "synthetic recorder diagnostics\n";
    }
    musiccat::Processor rejection_processor(config, logger);
    musiccat::ProcessingJob rejected;
    rejected.metadata.title = "Interrupted Track";
    rejected.raw_flac = rejected_raw;
    rejected.candidate_complete = false;
    rejected.disposition_reason = "paused before completion";
    rejection_processor.enqueue(std::move(rejected));
    rejection_processor.finish();

    const auto rejected_folder = config.output / "Mcat Library" / ".Rejected";
    const auto retained_audio = rejected_folder / "Interrupted Track--paused-before-completion.flac";
    require(std::filesystem::is_regular_file(retained_audio),
            "retain an interrupted capture outside the album library");
    require(std::filesystem::is_regular_file(retained_audio.string() + ".sox.log"),
            "retain matching recorder diagnostics beside rejected audio");
    require(!std::filesystem::exists(rejected_log),
            "move rather than orphan recorder diagnostics in the work directory");

    const auto fake_bin = root / "fake-bin";
    std::filesystem::create_directories(fake_bin);
    const auto fake_transkun = fake_bin / "transkun";
    const auto fake_midiscribe = fake_bin / "midiscribe";
    const auto fake_fileicon = fake_bin / "fileicon";
    {
        std::ofstream script(fake_transkun);
        script << "#!/bin/sh\n"
                  "case \"$1\" in\n"
                  "  *failed-model.transkun.wav) printf partial > \"$2\"; exit 1;;\n"
                  "  *empty-model.transkun.wav) printf '\\115\\124\\150\\144\\000\\000\\000\\006\\000\\000\\000\\001\\000\\140\\115\\124\\162\\153\\000\\000\\000\\022\\000\\377\\001\\003\\220\\074\\144\\000\\220\\074\\000\\000\\074\\000\\000\\377\\057\\000' > \"$2\"; exit 0;;\n"
                  "  *truncated.transkun.wav) printf 'MThd\\000\\000\\000\\006\\000\\000\\000\\001\\000\\140"
                  "MTrk\\000\\000\\000\\004\\000' > \"$2\"; exit 0;;\n"
                  "esac\n"
                  "ffprobe -v error -show_entries stream=codec_name,sample_rate,channels:format=duration "
                  "-of default=nw=1 \"$1\" > \"$0.input\" || exit 1\n"
                  "printf 'MThd\\000\\000\\000\\006\\000\\000\\000\\001\\000\\140"
                  "MTrk\\000\\000\\000\\013\\000\\220\\074\\144\\060\\074\\000\\000\\377\\057\\000' > \"$2\"\n";
    }
    {
        std::ofstream script(fake_midiscribe);
        script << "#!/bin/sh\n"
                  "echo \"$1\" >> \"$0.calls\"\n"
                  "if [ \"$1\" = --status ]; then exit 0; fi\n"
                  "printf '<score-partwise version=\"4.0\"></score-partwise>' > \"$2\"\n";
    }
    {
        std::ofstream script(fake_fileicon);
        script << "#!/bin/sh\n"
                  "printf '%s\\n' \"$@\" >> \"$0.calls\"\n"
                  "icon=\"$2/Icon$(printf '\\r')\"\n"
                  "touch \"$icon\" && printf icon > \"$icon/..namedfork/rsrc\" || exit 1\n"
                  "/usr/bin/xattr -wx com.apple.FinderInfo "
                  "0000000000000000040000000000000000000000000000000000000000000000 \"$2\"\n";
    }
    chmod(fake_transkun.c_str(), 0755);
    chmod(fake_midiscribe.c_str(), 0755);
    chmod(fake_fileicon.c_str(), 0755);
    const std::string old_path = std::getenv("PATH") ? std::getenv("PATH") : "";
    const std::string test_path = fake_bin.string() + ":" + old_path;
    setenv("PATH", test_path.c_str(), 1);
    unsetenv("MUSICCAT_DISABLE_TRANSKUN");
    unsetenv("MUSICCAT_DISABLE_MIDISCRIBE");
    unsetenv("MUSICCAT_DISABLE_MIDI2SCORE");

    const auto model_raw = root / "model-pipeline.flac";
    std::filesystem::copy_file(album / "flac" / "Synthetic Track.flac", model_raw);
    require(std::system(("ffmpeg -v error -y -f lavfi -i color=green:s=32x32 -frames:v 1 " +
                         quote(album / "Cover.jpg")).c_str()) == 0, "seed an existing archive cover");
    require(!std::filesystem::exists(album / "Icon\r"), "the seeded archive has no Finder icon yet");
    musiccat::Processor model_processor(config, logger);
    musiccat::ProcessingJob model_job;
    model_job.metadata.title = "Optional Model Track";
    model_job.metadata.artist = "MusicCat Tests";
    model_job.metadata.album = "Synthetic Album";
    model_job.metadata.duration_seconds = 4.0;
    model_job.raw_flac = model_raw;
    model_job.candidate_complete = true;
    model_job.leading_trim_seconds = 0.0;
    model_processor.enqueue(std::move(model_job));
    model_processor.finish();
    require(std::filesystem::file_size(album / "Icon\r" / "..namedfork" / "rsrc") > 0,
            "archive mode restores the album icon from its saved cover when a track supplies no artwork");
    require(std::filesystem::is_regular_file(album / "midi" / "Optional Model Track.mid"),
            "publish optional Transkun MIDI only after a successful conversion");
    require(std::filesystem::is_regular_file(album / "score" / "Optional Model Track.musicxml"),
            "publish optional midiscribe MusicXML only after a successful conversion");
    test_checked_capture(root, source, album / "Cover.jpg", logger);
    test_midi_only(root, source, fake_bin, logger);
    setenv("PATH", old_path.c_str(), 1);
    setenv("MUSICCAT_DISABLE_TRANSKUN", "1", 1);

    const auto short_raw = root / "too-short.flac";
    std::filesystem::copy_file(album / "flac" / "Synthetic Track.flac", short_raw);
    musiccat::Processor duration_processor(config, logger);
    musiccat::ProcessingJob too_short;
    too_short.metadata.title = "Duration Mismatch";
    too_short.metadata.artist = "MusicCat Tests";
    too_short.metadata.album = "Synthetic Album";
    too_short.metadata.duration_seconds = 6.0;
    too_short.metadata.source_path = short_raw.string();
    too_short.raw_flac = short_raw;
    too_short.candidate_complete = true;
    duration_processor.enqueue(std::move(too_short));
    duration_processor.finish();
    bool retained_mismatch = false;
    for (const auto& entry : std::filesystem::directory_iterator(rejected_folder)) {
        if (entry.path().filename().string().starts_with("Duration Mismatch--duration-mismatch")) {
            retained_mismatch = true;
        }
    }
    require(retained_mismatch, "reject a candidate that is more than 1.25 seconds short");

    std::filesystem::remove_all(root);
    std::cout << "MusicCat processor tests passed.\n";
    return EXIT_SUCCESS;
}
